/*
 * ColdGuard firmware - PZEM-017 polling task and serial log lines
 * (Member A, W03).
 */
#include "cg_power.h"

#include <stdio.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "esp_timer.h"
#include "esp_system.h"

#include "coldguard_config.h"
#include "cg_crc16.h"
#include "cg_fault_inject.h"
#include "cg_health.h"
#include "cg_log.h"
#include "cg_pzem.h"
#include "cg_rs485.h"
#include "cg_snapshot.h"

#define CG_POWER_STACK_WORDS 4096
#define CG_POWER_TASK_PRIORITY 4

static uint32_t s_seq;
static uint32_t s_ok_count;
static uint32_t s_fail_count;
static bool s_range_read_done;
static int64_t s_last_range_try_us;

typedef struct {
    cg_pzem_status_t status;
    uint8_t attempts;
    uint8_t rx_len;
    uint8_t frame_offset;
    uint8_t frame_len;
    uint8_t rx[CG_PZEM_RX_MAX];
} cg_link_result_t;

/* Bounded storage: no diagnostic serial writes occur during RX or before
 * the power validity observation has been published. One owner: power_task. */
typedef struct {
    int64_t start_us, end_us;
    uint32_t chunk_ms[8];
    uint8_t chunk_len[8], chunks, chunks_dropped;
    cg_rs485_diag_t before, after;
    cg_link_result_t link;
    const char *end;
} cg_attempt_diag_t;
static cg_attempt_diag_t s_trace[CG_PZEM_MAX_ATTEMPTS];
static uint8_t s_trace_count;

static void diagnostic_end(cg_attempt_diag_t *trace, const cg_link_result_t *link,
                           const char *end)
{
    trace->end_us = esp_timer_get_time();
    trace->link = *link;
    trace->end = end;
    cg_rs485_get_diag(&trace->after);
}

static void hex_encode(const uint8_t *data, size_t len, char *out, size_t cap)
{
    static const char digits[] = "0123456789ABCDEF";
    size_t written = 0;

    if (out == NULL || cap == 0U) {
        return;
    }
    for (size_t i = 0; i < len && written + 2U < cap; i++) {
        out[written++] = digits[(data[i] >> 4) & 0x0F];
        out[written++] = digits[data[i] & 0x0F];
    }
    out[written] = '\0';
}

static void framing_string(char *out, size_t cap)
{
    const char parity = (CG_RS485_PARITY == 1) ? 'E' : ((CG_RS485_PARITY == 2) ? 'O' : 'N');
    (void)snprintf(out, cap, "%d%c%d", CG_RS485_DATA_BITS, parity, CG_RS485_STOP_BITS);
}

static void diagnostic_log(const uint8_t *tx, size_t tx_len, uint8_t function)
{
    for (uint8_t i = 0; i < s_trace_count; i++) {
        const cg_attempt_diag_t *t = &s_trace[i];
        char tx_hex[17], rx_hex[CG_PZEM_RX_MAX * 2 + 1];
        hex_encode(tx, tx_len, tx_hex, sizeof(tx_hex));
        hex_encode(t->link.rx, t->link.rx_len, rx_hex, sizeof(rx_hex));
        cg_log_line("#CG PZEM_DIAG fc=%u poll=%lu attempt=%u start_us=%lld duration_us=%lld end=%s status=%s chunks_dropped=%u",
                    function, (unsigned long)s_seq, i + 1, (long long)t->start_us,
                    (long long)(t->end_us - t->start_us), t->end,
                    cg_pzem_status_name(t->link.status), t->chunks_dropped);
        cg_log_line("#CG PZEM_DIAG_RAW start_us=%lld tx=%s rx=%s echo_prefix_exact=%u rx_len=%u cap=%u",
                    (long long)t->start_us, tx_hex, rx_hex,
                    t->link.rx_len >= tx_len && memcmp(tx, t->link.rx, tx_len) == 0,
                    t->link.rx_len, (unsigned)sizeof(t->link.rx));
        cg_log_line("#CG UART_DIAG start_us=%lld frame=%lu parity=%lu fifo=%lu full=%lu break=%lu qfull=%lu read_err=%lu driver_err=%lu",
                    (long long)t->start_us,
                    (unsigned long)(t->after.frame_err - t->before.frame_err),
                    (unsigned long)(t->after.parity_err - t->before.parity_err),
                    (unsigned long)(t->after.fifo_ovf - t->before.fifo_ovf),
                    (unsigned long)(t->after.buffer_full - t->before.buffer_full),
                    (unsigned long)(t->after.breaks - t->before.breaks),
                    (unsigned long)(t->after.queue_full - t->before.queue_full),
                    (unsigned long)(t->after.read_err - t->before.read_err),
                    (unsigned long)(t->after.driver_err - t->before.driver_err));
        cg_log_line("#CG UART_DIAG_IO start_us=%lld written=%d tx_wait=%d stale=%u buffered=%u first_read_us=%lld last_read_us=%lld",
                    (long long)t->start_us, t->after.written, t->after.tx_wait,
                    (unsigned)t->before.buffered, (unsigned)t->after.buffered,
                    (long long)t->after.first_read_us, (long long)t->after.last_read_us);
        for (uint8_t c = 0; c < t->chunks && c < 8; c++)
            cg_log_line("#CG PZEM_DIAG_CHUNK start_us=%lld index=%u returned_ms=%lu len=%u",
                        (long long)t->start_us, c, (unsigned long)t->chunk_ms[c], t->chunk_len[c]);
    }
}

static void log_config_line(void)
{
    char framing[8];
    framing_string(framing, sizeof(framing));
    cg_log_line("%s %s slave=%d baud=%d framing=%s dir=%s read_only=1", CG_LOG_PREFIX,
                CG_LOG_PZEM_CFG, CG_PZEM_SLAVE_ADDRESS, CG_RS485_BAUD, framing,
                cg_rs485_dir_mode() == CG_RS485_MODE_MANUAL ? "MANUAL" : "AUTO");
    cg_log_line("#CG UART_DIAG_CFG build=uart-pzem-diag-20261125-v1 reset_reason=%d event_queue=64 supply_adc=NONE",
                (int)esp_reset_reason());
}

/* Sends one request and reads until the expected frame (or exception) is
 * present, the per-attempt deadline expires, or the RX buffer is full. The
 * tail frame is extracted; raw RX is preserved for the log, and the parser
 * only receives the extracted frame. */
static cg_link_result_t link_transaction(const uint8_t *request, size_t request_len,
                                         uint8_t expected_function, size_t expected_len)
{
    cg_link_result_t result;

    memset(&result, 0, sizeof(result));
    result.status = CG_PZEM_TIMEOUT;
    s_trace_count = 0;

#if CG_FAULT_INJECTION
    /* A-W21-03: disable the PZEM communication path at the transport boundary.
     * No request is transmitted and no response is read, so the producer gets a
     * bounded communication-unavailable result with frame_len==0. It is reported
     * as INJECT_DISABLED - never as a natural TIMEOUT and never as a physical
     * link failure - and no stale bytes are left for a later parse. */
    if (cg_fault_inject_pzem_down()) {
        cg_rs485_flush_input();
        result.status = CG_PZEM_INJECT_DISABLED;
        result.attempts = 0;
        return result;
    }
#endif

    for (uint8_t attempt = 1; attempt <= CG_PZEM_MAX_ATTEMPTS; attempt++) {
        result.attempts = attempt;
        result.rx_len = 0;
        result.frame_offset = 0;
        result.frame_len = 0;
        cg_attempt_diag_t *trace = &s_trace[s_trace_count++];
        memset(trace, 0, sizeof(*trace));
        trace->start_us = esp_timer_get_time();
        cg_rs485_get_diag(&trace->before);
        const char *end = "DEADLINE";

        cg_rs485_flush_input();
        if (!cg_rs485_write(request, request_len)) {
            result.status = CG_PZEM_UART_ERR;
            diagnostic_end(trace, &result, "TX_ERROR");
            continue;
        }

        const int64_t deadline_us =
            esp_timer_get_time() + (int64_t)CG_PZEM_RESPONSE_TIMEOUT_MS * 1000LL;
        size_t rx_len = 0U;
        cg_pzem_status_t last_extract = CG_PZEM_TIMEOUT;
        bool uart_error = false;

        while (rx_len < sizeof(result.rx)) {
            const int64_t now_us = esp_timer_get_time();
            if (now_us >= deadline_us) {
                break;
            }
            const uint32_t remaining_ms =
                (uint32_t)((deadline_us - now_us + 999LL) / 1000LL);
            const int received = cg_rs485_read(result.rx + rx_len,
                                               sizeof(result.rx) - rx_len, remaining_ms);
            if (received < 0) {
                uart_error = true;
                result.frame_offset = 0;
                result.frame_len = 0;
                break;
            }
            if (received == 0) {
                end = "READ_EMPTY";
                break;
            }

            rx_len += (size_t)received;
            if (trace->chunks < 8) {
                trace->chunk_ms[trace->chunks] = (uint32_t)((esp_timer_get_time() - trace->start_us) / 1000);
                trace->chunk_len[trace->chunks++] = (uint8_t)received;
            } else trace->chunks_dropped++;
            const uint8_t *frame = NULL;
            size_t frame_len = 0U;
            last_extract = cg_pzem_extract_response(result.rx, rx_len, &frame, &frame_len);
            if (frame != NULL) {
                result.frame_offset = (uint8_t)(frame - result.rx);
                result.frame_len = (uint8_t)frame_len;
            } else {
                /* A later chunk can invalidate an earlier tail candidate.
                 * Never leave a stale frame available to the parser. */
                result.frame_offset = 0;
                result.frame_len = 0;
            }

            const uint8_t expected_byte_count =
                (uint8_t)(expected_len - CG_PZEM_EXCEPTION_FRAME_LEN);
            const bool expected_frame =
                frame != NULL &&
                ((frame_len == expected_len && frame[0] == CG_PZEM_SLAVE_ADDRESS &&
                  frame[1] == expected_function && frame[2] == expected_byte_count) ||
                 (frame_len == CG_PZEM_EXCEPTION_FRAME_LEN &&
                  frame[0] == CG_PZEM_SLAVE_ADDRESS &&
                  frame[1] == (uint8_t)(expected_function | 0x80U)));
            if (expected_frame) {
                end = "EXPECTED_FRAME";
                break;
            }
            /* Echo, prefix, a wrong slave/function, a bad CRC, or a partial
             * frame may still be followed by the real response. Keep reading
             * until the per-attempt deadline; only an expected frame ends the
             * read early. */
        }

        result.rx_len = (uint8_t)rx_len;
        if (uart_error) {
            result.status = CG_PZEM_UART_ERR;
            diagnostic_end(trace, &result, "READ_ERROR");
            continue;
        }
        if (rx_len == 0U) {
            result.status = CG_PZEM_TIMEOUT;
            diagnostic_end(trace, &result, end);
            continue;
        }
        result.status = last_extract;
        diagnostic_end(trace, &result, rx_len == sizeof(result.rx) ? "RX_CAP" : end);
        return result; /* valid frame -> parser; otherwise the extractor result */
    }

    return result;
}

static const char *value_token(bool valid, float value, const char *format, char *buffer,
                               size_t buffer_len)
{
    if (!valid) {
        return CG_INVALID_VALUE_TOKEN;
    }
    (void)snprintf(buffer, buffer_len, format, (double)value);
    return buffer;
}

static void poll_once(void)
{
    uint8_t request[8];
    char tx_hex[17];
    char rx_hex[CG_PZEM_RX_MAX * 2 + 1];
    char v_buf[16];
    char i_buf[16];
    char p_buf[16];
    char e_buf[16];
    uint16_t regs[6] = {0};
    cg_pzem_values_t values = {0};
    bool values_valid = false;
    uint8_t exception_code = 0;

    const size_t request_len = cg_pzem_build_read_input(CG_PZEM_SLAVE_ADDRESS, request);
    const cg_link_result_t link =
        link_transaction(request, request_len, CG_PZEM_FC_READ_INPUT, CG_PZEM_INPUT_FRAME_LEN);

    cg_pzem_status_t status = link.status;
    if (link.frame_len > 0U) {
        const uint8_t *frame = link.rx + link.frame_offset;
        status = cg_pzem_parse_input(frame, (size_t)link.frame_len, CG_PZEM_SLAVE_ADDRESS, regs);
        if (status == CG_PZEM_OK) {
            cg_pzem_decode_input(regs, &values);
            values_valid = true;
        } else if (status == CG_PZEM_EXCEPTION && link.frame_len >= 3U) {
            exception_code = frame[2];
        }
    }

    bool crc_ok =
        link.frame_len >= 4U &&
        cg_crc16_check(link.rx + link.frame_offset, (size_t)link.frame_len);

    hex_encode(request, request_len, tx_hex, sizeof(tx_hex));
    hex_encode(link.rx, link.rx_len, rx_hex, sizeof(rx_hex));

    s_seq++;
    if (status == CG_PZEM_OK) {
        s_ok_count++;
    } else {
        s_fail_count++;
    }

    /* Publish the observation with its own timestamp. A failed poll remains
     * invalid; no previous value is carried forward. The sequence number and
     * the energy register travel with it (W05): energy_wh was decoded and
     * logged since W03 but never reached the snapshot, so the experiment
     * stream could not carry accumulated energy. */
    {
        const uint64_t obs_ms = (uint64_t)(esp_timer_get_time() / 1000);
        cg_snapshot_publish_power(values_valid, values_valid ? values.voltage_v : 0.0f,
                                  values_valid ? values.current_a : 0.0f,
                                  values_valid ? values.power_w : 0.0f,
                                  values_valid ? values.energy_wh : 0.0f, s_seq, obs_ms);
        cg_health_registry_beat(CG_PRODUCER_POWER, obs_ms);
    }

    diagnostic_log(request, request_len, CG_PZEM_FC_READ_INPUT);
    cg_log_line(
        "%s %s uptime_ms=%lld seq=%lu status=%s slave=%d v=%s i=%s p=%s e=%s crc_ok=%d "
        "attempts=%d exc=%d ok=%lu fail=%lu tx=%s rx=%s",
        CG_LOG_PREFIX, CG_LOG_PZEM, (long long)(esp_timer_get_time() / 1000LL),
        (unsigned long)s_seq, cg_pzem_status_name(status), CG_PZEM_SLAVE_ADDRESS,
        value_token(values_valid, values.voltage_v, "%.2f", v_buf, sizeof(v_buf)),
        value_token(values_valid, values.current_a, "%.2f", i_buf, sizeof(i_buf)),
        value_token(values_valid, values.power_w, "%.1f", p_buf, sizeof(p_buf)),
        value_token(values_valid, values.energy_wh, "%.0f", e_buf, sizeof(e_buf)), crc_ok ? 1 : 0,
        link.attempts, exception_code, (unsigned long)s_ok_count, (unsigned long)s_fail_count,
        tx_hex, rx_hex);
}

static void maybe_read_range(void)
{
    uint8_t request[8];
    char tx_hex[17];
    char rx_hex[CG_PZEM_RX_MAX * 2 + 1];
    char value_hex[7] = "nan";
    const char *profile = "nan";
    uint16_t raw_value = 0;
    uint8_t exception_code = 0;

    if (s_range_read_done) {
        return;
    }

    const int64_t now_us = esp_timer_get_time();
    if (s_last_range_try_us != 0 &&
        now_us - s_last_range_try_us < (int64_t)CG_PZEM_RANGE_RETRY_MS * 1000LL) {
        return;
    }
    s_last_range_try_us = now_us;

    const size_t request_len = cg_pzem_build_read_range(CG_PZEM_SLAVE_ADDRESS, request);
    const cg_link_result_t link =
        link_transaction(request, request_len, CG_PZEM_FC_READ_HOLDING, CG_PZEM_RANGE_FRAME_LEN);
    diagnostic_log(request, request_len, CG_PZEM_FC_READ_HOLDING);

    cg_pzem_status_t status = link.status;
    if (link.frame_len > 0U) {
        const uint8_t *frame = link.rx + link.frame_offset;
        status = cg_pzem_parse_range(frame, (size_t)link.frame_len, CG_PZEM_SLAVE_ADDRESS,
                                     &raw_value);
        if (status == CG_PZEM_OK) {
            cg_pzem_range_hex(raw_value, value_hex);
            profile = cg_pzem_profile_name(raw_value);
            /* A valid readback is evidence even when the profile is not the
             * expected 50 A one: retrying cannot change the register, and a
             * mismatch is a finding, not a link problem. */
            s_range_read_done = true;
        } else if (status == CG_PZEM_EXCEPTION && link.frame_len >= 3U) {
            exception_code = frame[2];
        }
    }

    const bool crc_ok =
        link.frame_len >= 4U &&
        cg_crc16_check(link.rx + link.frame_offset, (size_t)link.frame_len);

    hex_encode(request, request_len, tx_hex, sizeof(tx_hex));
    hex_encode(link.rx, link.rx_len, rx_hex, sizeof(rx_hex));

    cg_log_line("%s %s uptime_ms=%lld status=%s value=%s profile=%s crc_ok=%d exc=%d tx=%s rx=%s",
                CG_LOG_PREFIX, CG_LOG_PZEM_RANGE, (long long)(esp_timer_get_time() / 1000LL),
                cg_pzem_status_name(status), value_hex, profile, crc_ok ? 1 : 0, exception_code,
                tx_hex, rx_hex);
}

static void power_task(void *arg)
{
    int64_t next_deadline_us;

    (void)arg;

    if (!cg_rs485_init()) {
        cg_log_error("pzem=RS485_INIT_FAIL poll=disabled");
        vTaskDelete(NULL);
        return;
    }

    log_config_line();
    maybe_read_range();

    next_deadline_us = esp_timer_get_time();

    while (true) {
        poll_once();
        maybe_read_range();

        /* Deadline pacing like the sensor task: uptime_ms in each line is
         * the real observation time. */
        next_deadline_us += (int64_t)CG_PZEM_POLL_PERIOD_MS * 1000LL;
        const int64_t now_us = esp_timer_get_time();
        if (next_deadline_us > now_us) {
            TickType_t ticks = pdMS_TO_TICKS((uint32_t)((next_deadline_us - now_us + 999) / 1000));
            vTaskDelay(ticks > 0 ? ticks : 1);
        } else {
            next_deadline_us = now_us;
        }
    }
}

void cg_power_start(void)
{
    (void)xTaskCreate(power_task, "cg_power", CG_POWER_STACK_WORDS, NULL, CG_POWER_TASK_PRIORITY,
                      NULL);
}
