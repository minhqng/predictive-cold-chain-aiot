/* Offline driver fault injection only; never opens a device or affects TEC. */
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "driver/i2c_master.h"
#include "freertos/FreeRTOS.h"
#include "../../main/cg_bme280_idf.c"

static int bus_alive, dev_alive, addr, available_addr, resets, probes;
static int fail_new, fail_add, fail_rm, fail_del, fail_reset;
static esp_err_t read_error;
static int bus_tag, dev_tag;
static uint8_t chip_id = 0x60;

void cg_log_line(const char *fmt, ...) { (void)fmt; }
const char *esp_err_to_name(esp_err_t err) { (void)err; return "test-error"; }
int gpio_get_level(int pin) { assert(pin == 21 || pin == 34); return 1; }
int64_t esp_timer_get_time(void) { return 1000000; }
void vTaskDelay(TickType_t ticks) { assert(ticks > 0); }
esp_err_t i2c_new_master_bus(const i2c_master_bus_config_t *cfg, i2c_master_bus_handle_t *out)
{
    assert(!bus_alive); assert(cfg->sda_io_num == 21 && cfg->scl_io_num == 34);
    if (fail_new) { fail_new = 0; return ESP_FAIL; }
    bus_alive = 1; *out = &bus_tag; return ESP_OK;
}
esp_err_t i2c_del_master_bus(i2c_master_bus_handle_t b)
{
    assert(b == &bus_tag && bus_alive && !dev_alive);
    if (fail_del) { fail_del = 0; return ESP_FAIL; }
    bus_alive = 0; return ESP_OK;
}
esp_err_t i2c_master_probe(i2c_master_bus_handle_t b, uint16_t a, int timeout)
{
    assert(b == &bus_tag && bus_alive); assert(timeout == 40);
    assert(a == 0x76 || a == 0x77); probes++;
    return a == available_addr ? ESP_OK : ESP_ERR_NOT_FOUND;
}
esp_err_t i2c_master_bus_add_device(i2c_master_bus_handle_t b, const i2c_device_config_t *cfg, i2c_master_dev_handle_t *out)
{
    assert(b == &bus_tag && bus_alive && !dev_alive); assert(cfg->scl_speed_hz == 100000);
    if (fail_add) { fail_add = 0; return ESP_FAIL; }
    dev_alive = 1; addr = cfg->device_address; *out = &dev_tag; return ESP_OK;
}
esp_err_t i2c_master_bus_rm_device(i2c_master_dev_handle_t d)
{
    assert(d == &dev_tag && dev_alive);
    if (fail_rm) { fail_rm = 0; return ESP_FAIL; }
    dev_alive = 0; return ESP_OK;
}
esp_err_t i2c_master_bus_reset(i2c_master_bus_handle_t b)
{
    assert(b == &bus_tag && bus_alive); resets++;
    if (fail_reset) { fail_reset = 0; return ESP_ERR_TIMEOUT; }
    return ESP_OK;
}
esp_err_t i2c_master_transmit_receive(i2c_master_dev_handle_t d, const uint8_t *tx, size_t txlen, uint8_t *rx, size_t rxlen, int timeout)
{
    assert(d == &dev_tag && dev_alive && tx && txlen == 1 && timeout == 40);
    if (read_error) return read_error;
    if (addr != available_addr) return ESP_ERR_INVALID_RESPONSE;
    memset(rx, 0, rxlen);
    if (tx[0] == 0xD0) rx[0] = chip_id;
    if (tx[0] == 0x88 && rxlen == 24) {
        const uint8_t trim[6] = {0x70, 0x6B, 0x43, 0x67, 0x18, 0xFC};
        memcpy(rx, trim, sizeof(trim));
    }
    if (tx[0] == 0xA1) rx[0] = 0x64;
    if (tx[0] == 0xE1 && rxlen == 7) {
        const uint8_t trim[7] = {0x41, 0x01, 0x0E, 0x00, 0xC8, 0x0C, 0x9C};
        memcpy(rx, trim, sizeof(trim));
    }
    if (tx[0] == 0xF7 && rxlen == 8) {
        const uint32_t t = 518500u, h = 20000u;
        rx[3] = (uint8_t)(t >> 12); rx[4] = (uint8_t)(t >> 4); rx[5] = (uint8_t)(t << 4);
        rx[6] = (uint8_t)(h >> 8); rx[7] = (uint8_t)h;
    }
    return ESP_OK;
}
esp_err_t i2c_master_transmit(i2c_master_dev_handle_t d, const uint8_t *tx, size_t len, int timeout)
{
    assert(d == &dev_tag && dev_alive && tx && len == 2 && timeout == 40);
    return read_error;
}

int main(void)
{
    cg_bme280_port_t port = {0}; uint8_t address = 0, id = 0;
    uint64_t next = 0;
    fail_new = 1;
    assert(!cg_bme280_idf_open(&port, &address));
    assert(!cg_bme280_idf_bus_ready());
    assert(cg_bme280_idf_recover(&port, &address));
    assert(address == 0x76 && port.read(port.ctx, 0xD0, &id, 1) == CG_BME_PORT_NACK);
    available_addr = 0x77;
    assert(cg_bme280_idf_recover(&port, &address));
    assert(address == 0x77 && port.read(port.ctx, 0xD0, &id, 1) == CG_BME_PORT_OK && id == 0x60);
    read_error = ESP_ERR_TIMEOUT;
    assert(port.read(port.ctx, 0xD0, &id, 1) == CG_BME_PORT_TIMEOUT);
    assert(port.write(port.ctx, 0xF2, 1) == CG_BME_PORT_TIMEOUT);
    read_error = 0;
    available_addr = 0x76;
    assert(cg_bme280_idf_recover(&port, &address) && address == 0x76);
    fail_rm = 1;
    assert(!cg_bme280_idf_recover(&port, &address));
    assert(!port.read && !port.ctx && !cg_bme280_idf_bus_ready());
    assert(cg_bme280_idf_recover(&port, &address));
    fail_del = 1;
    assert(!cg_bme280_idf_recover(&port, &address) && !port.read);
    assert(cg_bme280_idf_recover(&port, &address));
    fail_add = 1;
    assert(!cg_bme280_idf_recover(&port, &address) && !port.read);
    assert(cg_bme280_idf_recover(&port, &address));
    fail_reset = 1;
    assert(cg_bme280_idf_recover(&port, &address));
    {
        cg_bme280_t sensor;
        cg_bme280_obs_t obs;
        uint32_t old_seq;
        uint8_t old_chip_id;
        cg_bme280_reset(&sensor);
        assert(cg_bme280_sample(&port, &sensor, &obs) == CG_BME_READ_OK && obs.valid);
        old_seq = sensor.seq;
        old_chip_id = sensor.chip_id;
        read_error = ESP_ERR_TIMEOUT;
        assert(cg_bme280_sample(&port, &sensor, &obs) == CG_BME_READ_TIMEOUT && !obs.valid);
        assert(sensor.seq == old_seq);
        available_addr = 0x77; read_error = 0;
        assert(cg_bme280_idf_recover(&port, &address) && address == 0x77);
        cg_bme280_reset(&sensor); sensor.seq = old_seq; sensor.chip_id = old_chip_id;
        assert(cg_bme280_is_present(&sensor));
        assert(cg_bme280_sample(&port, &sensor, &obs) == CG_BME_READ_OK && obs.valid);
        assert(sensor.seq == old_seq + 1);
        chip_id = 0x58;
        cg_bme280_reset(&sensor);
        assert(cg_bme280_sample(&port, &sensor, &obs) != CG_BME_READ_OK && !obs.valid);
        assert(sensor.state == CG_BME_STATE_IDENTITY_BAD);
        chip_id = 0x60;
    }
    assert(cg_bme280_idf_recover(NULL, NULL) == false);
    assert(!cg_bme280_recovery_due(CG_BME_READ_OK, true, 0, &next));
    assert(cg_bme280_recovery_due(CG_BME_READ_NACK, true, 0, &next));
    assert(!cg_bme280_recovery_due(CG_BME_READ_ABSENT, true, 9999, &next));
    assert(cg_bme280_recovery_due(CG_BME_READ_TIMEOUT, true, 10000, &next));
    assert(!cg_bme280_recovery_due(CG_BME_READ_SHORT, true, 10001, &next));
    assert(!cg_bme280_recovery_due(CG_BME_READ_OUT_OF_RANGE, true, 20000, &next));
    assert(!cg_bme280_recovery_due(CG_BME_READ_TRIM_UNCONFIRMED, true, 20000, &next));
    assert(cg_bme280_recovery_due(CG_BME_READ_NOT_READY, false, 20000, &next));
    assert(!cg_bme280_recovery_due(CG_BME_READ_NACK, true, 30000, NULL));
    assert(resets > 0 && probes > 0);
    puts("BME RECOVERY: ALL SCENARIOS PASS");
    return 0;
}
