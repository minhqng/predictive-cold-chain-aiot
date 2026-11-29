#include <assert.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _MSC_VER
#define __attribute__(x)
#endif
#include "cg_power.c"

static int scenario, writes, reads, published, enforce_publish;
static int64_t clock_us;
static uint8_t request_copy[8];
static char output[8192];
static size_t output_len;
int64_t esp_timer_get_time(void) { return clock_us; }
int esp_reset_reason(void) { return 1; }
void vTaskDelay(TickType_t x) { clock_us += x * 1000; }
void vTaskDelete(void *x) { (void)x; }
int xTaskCreate(void (*fn)(void*), const char *n, unsigned s, void *a, unsigned p, void *h)
{ (void)fn; (void)n; (void)s; (void)a; (void)p; (void)h; return 1; }
bool cg_rs485_init(void) { return true; }
void cg_rs485_flush_input(void) {}
cg_rs485_dir_mode_t cg_rs485_dir_mode(void) { return CG_RS485_MODE_AUTO; }
#ifdef DIAGNOSTIC
void cg_rs485_get_diag(cg_rs485_diag_t *d) {
    if (d) { memset(d, 0, sizeof(*d)); d->frame_err = (uint32_t)reads;
        d->written = 8; d->first_read_us = clock_us; d->last_read_us = clock_us; }
}
#endif
bool cg_rs485_write(const uint8_t *p, size_t n) {
    assert(n == 8); memcpy(request_copy, p, n); writes++;
    return scenario != 5;
}
int cg_rs485_read(uint8_t *p, size_t n, uint32_t ms) {
    uint8_t frame[17] = {1,4,12,4,138,3,102,3,242,0,0,0,202,0,0,0,0};
    uint8_t all[32]; size_t len;
    reads++; clock_us += 10000;
    if (scenario == 4 || (scenario != 7 && reads > 1 && scenario != 6)) {
        clock_us += ms * 1000; return 0;
    }
    if (scenario == 6 && reads == 1) return -1;
    cg_crc16_append(frame, 15, sizeof(frame));
    if (scenario == 2) frame[5] ^= 0x20;
    if (scenario == 3) frame[2] ^= 0x02;
    len = sizeof(frame);
    if (scenario == 1 || scenario == 2 || scenario == 3 || scenario == 9 || scenario == 10) {
        memcpy(all, request_copy, 8); memcpy(all + 8, frame, 17); len = 25;
        if (scenario == 9) all[4] ^= 0x20;
        if (scenario == 10) len = 8;
    } else memcpy(all, frame, 17);
    if (scenario == 8) { memset(all, 0xFF, sizeof(all)); len = 32; }
    if (scenario == 7) {
        if (reads == 1) { assert(n >= 8); memcpy(p, frame, 8); return 8; }
        if (reads == 2) { assert(n >= 9); memcpy(p, frame + 8, 9); return 9; }
        return 0;
    }
    assert(n >= len); memcpy(p, all, len); return (int)len;
}
void cg_log_line(const char *fmt, ...) {
    char line[1024]; va_list a; va_start(a, fmt);
    int n = vsnprintf(line, sizeof(line), fmt, a); va_end(a);
    assert(n >= 0 && n < 256);
    if (strstr(line, "DIAG")) {
        if (enforce_publish) assert(published);
        assert(output_len + n + 2 < sizeof(output));
        memcpy(output + output_len, line, (size_t)n); output_len += n;
        output[output_len++] = '\n'; output[output_len] = 0;
    }
}
void cg_log_error(const char *fmt, ...) { (void)fmt; }
void cg_snapshot_publish_power(bool valid, float v, float i, float p, float e, uint32_t seq, uint64_t ms)
{ (void)v; (void)i; (void)p; (void)e; (void)seq; (void)ms;
  assert(valid == (scenario == 0 || scenario == 1 || scenario == 6 || scenario == 7 || scenario == 9)); published++; }
void cg_health_registry_beat(cg_producer_id_t id, uint64_t ms) { (void)id; (void)ms; }

int main(void) {
    for (scenario = 0; scenario < 11; scenario++) {
        uint8_t tx[8]; writes = reads = published = 0; clock_us = 1000000;
        output_len = 0; output[0] = 0; enforce_publish = 0;
        size_t len = cg_pzem_build_read_input(1, tx);
        cg_link_result_t r = link_transaction(tx, len, 4, 17);
        static const cg_pzem_status_t expected[] = {CG_PZEM_OK, CG_PZEM_OK,
            CG_PZEM_CRC_ERR, CG_PZEM_BAD_LENGTH, CG_PZEM_TIMEOUT,
            CG_PZEM_UART_ERR, CG_PZEM_OK, CG_PZEM_OK, CG_PZEM_CRC_ERR, CG_PZEM_OK, CG_PZEM_BAD_LENGTH};
        if (r.status != expected[scenario]) fprintf(stderr, "case=%d got=%s expected=%s\n", scenario,
            cg_pzem_status_name(r.status), cg_pzem_status_name(expected[scenario]));
        assert(r.status == expected[scenario]);
        assert(r.attempts == ((scenario >= 4 && scenario <= 6) ? 2 : 1));
        assert(writes == r.attempts);
        printf("case=%d status=%s attempts=%u rx=%u frame=%u writes=%d\n", scenario,
            cg_pzem_status_name(r.status), r.attempts, r.rx_len, r.frame_len, writes);
        writes = reads = 0; enforce_publish = 1; poll_once(); assert(published == 1);
#ifdef DIAGNOSTIC
        assert(strstr(output, "PZEM_DIAG_RAW"));
        if (scenario >= 4 && scenario <= 6) assert(strstr(output, "attempt=2"));
#endif
    }
    puts("PASS: 11 transaction cases, publication-before-log, bounded lines");
    return 0;
}
