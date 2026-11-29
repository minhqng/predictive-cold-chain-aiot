/*
 * ColdGuard firmware - DS18B20 acquisition (Member A, W02).
 */
#include "cg_ds18b20.h"

#include <string.h>
#include <stdio.h>
#include <math.h>

#include "coldguard_config.h"
#include "cg_fault_inject.h"
#include "cg_log.h"
#include "cg_onewire.h"

#define DS18B20_CMD_CONVERT_T 0x44
#define DS18B20_CMD_WRITE_SCRATCHPAD 0x4E
#define DS18B20_CMD_READ_SCRATCHPAD 0xBE
#define DS18B20_CMD_MATCH_ROM 0x55
#define DS18B20_CMD_SKIP_ROM 0xCC

#define DS18B20_SCRATCHPAD_LEN 9
#define DS18B20_ALARM_HIGH 0x7F /* +127 C, alarm search not used in W02 */
#define DS18B20_ALARM_LOW 0xC9  /* -55 C */
#define DS18B20_CONFIG_12BIT 0x7F
#define DS18B20_TRANSIENT_MAX_ATTEMPTS 3u

const char *cg_quality_name(cg_thermal_quality_t quality)
{
    switch (quality) {
        case CG_QUALITY_VALID:
            return "VALID";
        case CG_QUALITY_DEGRADED:
            return "DEGRADED";
        case CG_QUALITY_INVALID:
            return "INVALID";
        case CG_QUALITY_UNKNOWN:
        default:
            /* An out-of-range value is not a detected sensor failure; it is a
             * state the firmware cannot name. docs/01 2302-2306 requires that
             * this stay UNKNOWN rather than defaulting to a definite verdict. */
            return "UNKNOWN";
    }
}

bool cg_ds18b20_init(void)
{
    bool all_ok = true;

    cg_onewire_init(CG_ONEWIRE_PIN);

    if (!cg_onewire_reset()) {
        cg_log_error("ds18b20=NO_PRESENCE pin=%d", CG_ONEWIRE_PIN);
        return false;
    }

    /* Deterministic 12-bit resolution for every frozen ROM: the scratchpad
     * configuration is volatile across power loss (it survives reset only
     * when copied to EEPROM), so it is written on every boot. */
    for (size_t i = 0; i < cg_rom_map_size(); i++) {
        const cg_rom_entry_t *entry = &cg_rom_map_entries()[i];
        uint8_t cmd[4] = {DS18B20_CMD_WRITE_SCRATCHPAD, DS18B20_ALARM_HIGH,
                          DS18B20_ALARM_LOW, DS18B20_CONFIG_12BIT};

        if (!cg_onewire_reset()) {
            cg_log_error("ds18b20=NO_PRESENCE during config role=%s", entry->name);
            all_ok = false;
            break;
        }
        cg_onewire_write_byte(DS18B20_CMD_MATCH_ROM);
        cg_onewire_write_bytes(entry->rom, 8);
        cg_onewire_write_bytes(cmd, 4);
        (void)cg_onewire_reset(); /* release the bus */
    }

    return all_ok;
}

static void read_scratchpad(const uint8_t rom[8], uint8_t out[DS18B20_SCRATCHPAD_LEN])
{
    cg_onewire_write_byte(DS18B20_CMD_MATCH_ROM);
    cg_onewire_write_bytes(rom, 8);
    cg_onewire_write_byte(DS18B20_CMD_READ_SCRATCHPAD);
    cg_onewire_read_bytes(out, DS18B20_SCRATCHPAD_LEN);
}

static cg_read_status_t read_probe_once(const uint8_t rom[8], cg_probe_t *out,
                                        uint8_t sp[DS18B20_SCRATCHPAD_LEN], bool *sp_read)
{
    int16_t raw;
    float celsius;
    out->valid = false;
    *sp_read = false;

    if (!cg_onewire_reset()) {
        out->present = false;
        return CG_READ_NO_PRESENCE;
    }

    read_scratchpad(rom, sp);
    *sp_read = true;

    if (cg_onewire_crc8(sp, 8) != sp[8]) {
        return CG_READ_CRC_FAIL;
    }

    out->present = true;
    raw = (int16_t)(((uint16_t)sp[1] << 8) | sp[0]);
    celsius = (float)raw / 16.0f;

    if ((uint16_t)raw == (uint16_t)CG_DS18B20_POWER_ON_RAW) {
        /* Documented power-on reset value: a real chamber at 85.0 C is not
         * a plausible bench condition, and reporting it would be worse
         * than reporting a missing sample. */
        out->celsius = celsius;
        return CG_READ_POWER_ON_RESET;
    }

    if (celsius < CG_DS18B20_MIN_C || celsius > CG_DS18B20_MAX_C) {
        out->celsius = celsius;
        return CG_READ_OUT_OF_RANGE;
    }

    out->valid = true;
    out->celsius = celsius;
    return CG_READ_OK;
}

static const char *read_status_name(cg_read_status_t status)
{
    switch (status) {
        case CG_READ_OK: return "OK";
        case CG_READ_NO_PRESENCE: return "NO_PRESENCE";
        case CG_READ_CRC_FAIL: return "CRC_FAIL";
        case CG_READ_POWER_ON_RESET: return "POWER_ON_RESET";
        case CG_READ_OUT_OF_RANGE: return "OUT_OF_RANGE";
        default: return "UNKNOWN";
    }
}

static void log_probe_attempt(cg_role_t role, const uint8_t rom[8],
                              unsigned attempt, unsigned max_attempts,
                              cg_read_status_t status, const char *outcome,
                              const uint8_t sp[DS18B20_SCRATCHPAD_LEN], bool sp_read)
{
    char rom_hex[17];
    cg_log_rom_hex(rom, rom_hex);
    if (sp_read) {
        char hex[DS18B20_SCRATCHPAD_LEN * 2u + 1u];
        for (size_t i = 0; i < DS18B20_SCRATCHPAD_LEN; i++) {
            (void)snprintf(&hex[i * 2u], 3u, "%02X", (unsigned)sp[i]);
        }
        cg_log_line("%s TEC event=DS18B20_READ role=%s rom=%s attempt=%u/%u "
                    "status=%s outcome=%s sp=%s crc_calc=%02X crc_rx=%02X",
                    CG_LOG_PREFIX, cg_role_name(role), rom_hex, attempt, max_attempts,
                    read_status_name(status), outcome, hex,
                    (unsigned)cg_onewire_crc8(sp, 8), (unsigned)sp[8]);
    } else {
        cg_log_line("%s TEC event=DS18B20_READ role=%s rom=%s attempt=%u/%u "
                    "status=%s outcome=%s sp=UNREAD crc_calc=UNREAD crc_rx=UNREAD",
                    CG_LOG_PREFIX, cg_role_name(role), rom_hex, attempt, max_attempts,
                    read_status_name(status), outcome);
    }
}

void cg_ds18b20_read_probe(cg_role_t role, cg_probe_t *out)
{
    uint8_t rom[8];
    const unsigned max_attempts = (role == CG_ROLE_T3 || role == CG_ROLE_SPARE)
        ? DS18B20_TRANSIENT_MAX_ATTEMPTS : 1u;
    cg_rom_map_bytes(role, rom);
    out->valid = false;
    for (unsigned attempt = 1u; attempt <= max_attempts; attempt++) {
        uint8_t sp[DS18B20_SCRATCHPAD_LEN] = {0};
        bool sp_read;
        const cg_read_status_t status = read_probe_once(rom, out, sp, &sp_read);
        out->status = (uint8_t)status;
        if (status == CG_READ_OK) {
            out->fail_count = 0;
            if (attempt > 1u) {
                log_probe_attempt(role, rom, attempt, max_attempts, status, "RECOVERED", sp, sp_read);
            }
            return;
        }
        const bool retry = attempt < max_attempts &&
            (status == CG_READ_NO_PRESENCE || status == CG_READ_CRC_FAIL);
        log_probe_attempt(role, rom, attempt, max_attempts, status,
                          retry ? "RETRY" : "INVALID", sp, sp_read);
        if (!retry) {
            out->fail_count++; /* Failed measurement cycles, not individual reads. */
            return;
        }
    }
}

bool cg_ds18b20_convert_all(void)
{
    if (!cg_onewire_reset()) {
        return false;
    }
    cg_onewire_write_byte(DS18B20_CMD_SKIP_ROM);
    cg_onewire_write_byte(DS18B20_CMD_CONVERT_T);
    return true;
}

void cg_ds18b20_invalidate_conversion(cg_thermal_snapshot_t *out)
{
    for (size_t i = 0; i < cg_rom_map_size(); i++) {
        cg_probe_t *probe = &out->probe[cg_rom_map_entries()[i].role];
        probe->valid = false;
        probe->status = CG_READ_NO_PRESENCE;
        probe->celsius = NAN;
        probe->fail_count++;
    }
    out->quality = CG_QUALITY_INVALID;
    out->measurement_ok = 0;
    out->measurement_expected = 0;
    for (size_t i = 0; i < cg_rom_map_size(); i++) {
        if (cg_rom_map_entries()[i].is_measurement_role) {
            out->measurement_expected++;
        }
    }
}

void cg_ds18b20_enumerate(cg_thermal_snapshot_t *out)
{
    out->required_present = 0;
    out->known_present = 0;

    for (size_t i = 0; i < cg_rom_map_size(); i++) {
        const cg_rom_entry_t *entry = &cg_rom_map_entries()[i];
        bool present = cg_onewire_reset();

        if (present) {
            uint8_t sp[DS18B20_SCRATCHPAD_LEN];
            read_scratchpad(entry->rom, sp);
            present = (cg_onewire_crc8(sp, 8) == sp[8]);
        }

        out->probe[entry->role].present = present;
        out->probe[entry->role].valid = false;
        out->probe[entry->role].status = present ? CG_READ_OK : CG_READ_NO_PRESENCE;

        if (present) {
            out->known_present++;
            if (entry->is_measurement_role) {
                out->required_present++;
            }
        }

        cg_log_rom(entry->name, entry->rom, present, CG_ROM_STATUS);
    }

    cg_log_rom_summary(out->required_present, out->known_present);
}

void cg_ds18b20_read_all(cg_thermal_snapshot_t *snap)
{
    int invalid_roles = 0;

    for (size_t i = 0; i < cg_rom_map_size(); i++) {
        const cg_rom_entry_t *entry = &cg_rom_map_entries()[i];
        cg_ds18b20_read_probe(entry->role, &snap->probe[entry->role]);
    }

#if CG_FAULT_INJECTION
    /* A-W21-02: force exactly one selected ROM to report unavailable, at the
     * per-probe result boundary, after the real shared conversion. The role map
     * and every other probe are untouched, and the selected probe's celsius is
     * marked invalid so no value reaches the snapshot as a fresh measurement. */
    for (size_t i = 0; i < cg_rom_map_size(); i++) {
        const cg_rom_entry_t *entry = &cg_rom_map_entries()[i];
        if (cg_fault_inject_ds_active((int)entry->role)) {
            snap->probe[entry->role].present = false;
            snap->probe[entry->role].valid = false;
            snap->probe[entry->role].status = CG_READ_NO_PRESENCE;
        }
    }
#endif

    for (size_t i = 0; i < cg_rom_map_size(); i++) {
        const cg_rom_entry_t *entry = &cg_rom_map_entries()[i];
        if (entry->is_measurement_role && !snap->probe[entry->role].valid) {
            invalid_roles++;
        }
    }

    /* Same loop, reported as counts so the telemetry can state how many
     * chamber-air probes backed this frame instead of leaving the reader to
     * infer it from the quality word. */
    snap->measurement_expected = 0;
    snap->measurement_ok = 0;
    for (size_t i = 0; i < cg_rom_map_size(); i++) {
        const cg_rom_entry_t *entry = &cg_rom_map_entries()[i];
        if (!entry->is_measurement_role) {
            continue;
        }
        snap->measurement_expected++;
        if (snap->probe[entry->role].valid) {
            snap->measurement_ok++;
        }
    }

    if (invalid_roles == 0) {
        snap->quality = CG_QUALITY_VALID;
    } else if (invalid_roles == 1) {
        snap->quality = CG_QUALITY_DEGRADED;
    } else {
        snap->quality = CG_QUALITY_INVALID;
    }
}
