# ColdGuard — công cụ host firmware

Thư mục này chứa **công cụ host** đi kèm firmware sản phẩm (`firmware/main/`) và
bộ kiểm tra tự động chạy được **không cần phần cứng, không cần cài thêm gói**
(ngoài `pyserial` khi đọc cổng COM thật bằng `cg_capture.py`).

## 1. Chạy toàn bộ kiểm tra (một lệnh)

```powershell
cd <repo>
py firmware/tools/run_all_checks.py
```

Chạy bốn lớp: unittest của công cụ, năm lớp kiểm tra tĩnh hợp đồng firmware
(nền tảng cảm biến, nguồn/RS-485/PZEM, commissioning TEC, telemetry,
command/ACK), và replay hồ sơ phần cứng lịch sử đã lưu trữ theo revision ghim
`15026bb`. Exit code 0 chỉ khi tất cả PASS. Không lớp nào biên dịch firmware
hay chạm phần cứng.

## 2. Kiểm tra tĩnh hợp đồng firmware

| Lệnh | Hợp đồng kiểm tra |
|---|---|
| `py firmware/tools/cg_check_firmware.py` | Nền tảng cảm biến: ROM map ↔ `coldguard_config.h` ↔ `firmware/tools/fixtures/sensor-rom-map.yaml`, CRC8, chuyển đổi chung, không đoán polarity |
| `py firmware/tools/cg_check_firmware_power.py` | Nguồn/RS-485/PZEM: chân bật/tắt, thời gian chờ, giới hạn đo |
| `py firmware/tools/cg_check_firmware_tec.py` | Commissioning TEC: thang duty, chốt an toàn, từ chối kích hoạt ngoài lề |
| `py firmware/tools/cg_check_firmware_telemetry.py` | Telemetry: khung dữ liệu, trạng thái quality, staleness, danh tính thiết bị |
| `py firmware/tools/cg_check_firmware_commands.py` | Command/ACK: chuỗi xác thực, idempotency, ACK, freshness fail-closed |

## 3. Công cụ phân tích log (chạy trên bản ghi thật)

| Lệnh | Việc | Đầu ra |
|---|---|---|
| `py firmware/tools/cg_capture.py --port COM4 --out run.log --seconds 900` | Ghi log Serial Monitor nguyên bản + metadata (giờ, cổng, host) | serial log kiểm chứng được |
| `py firmware/tools/cg_verify_reboots.py <log> --min-boots 5 --json reboot-report.json` | Xác minh ROM → vai trò giữ nguyên qua ≥5 reboot, `boot_id` phân biệt, `boot_count` tăng | `reboot-report.json` |
| `py firmware/tools/cg_build_sensor_csv.py <log> --out sensor-consistency.csv --min-samples 600` | Dựng CSV nhất quán cảm biến + mean/SD/pairwise/max disagreement | CSV + summary |
| `py firmware/tools/cg_build_door_csv.py <log> --out door-test.csv --open-level <0\|1> --require-cycles 20` | Dựng CSV chu kỳ cửa + bằng chứng dội tiếp điểm | CSV + thống kê |
| `py firmware/tools/cg_command_trace.py <log>` | Trích vết command/ACK, đối chiếu trạng thái applied | báo cáo |
| `py firmware/tools/cg_telemetry_schema.py <log>` | Kiểm tra/kết xuất schema khung telemetry | báo cáo |
| `py firmware/tools/cg_probe_roles.py <log>` | Đối chiếu vai trò đầu dò theo as-built | báo cáo |
| `py firmware/tools/cg_modbus.py` / `cg_pzem_readback.py` / `cg_serial.py` | Đọc PZEM-017 qua TTL485, xác thực transport | số đo / chẩn đoán |

Các công cụ build CSV còn lại (`cg_build_boot_default_off_csv.py`,
`cg_build_cooling_trace_csv.py`, `cg_build_pzem_off_csv.py`,
`cg_build_telemetry.py`, `cg_build_sensor_csv.py`) dựng bộ dữ liệu kiểm chứng
từ bản ghi thật cho các chứng từ commissioning.

### Quy tắc chống tự lừa dối (được kiểm tra tự động)

* `nan` trong log → ô CSV rỗng, không bao giờ thành `0.0`.
* `--min-samples` không đạt → exit code 1 và in `WINDOW NOT USABLE`.
* Không có `--open-level` → mọi dòng CSV có `state` = `UNVERIFIED`; công cụ
  không đoán polarity (docs/01 §8.2).
* `cg_verify_reboots.py` chỉ PASS khi ≥5 boot thật: `boot_id` đôi một phân biệt
  và `boot_count` tăng nghiêm ngặt.
* Capture cửa trải nhiều boot → từ chối (exit 1); chọn `--boot N` để phân tích
  đúng một boot.
* `cg_check_firmware.py` đối chiếu ROM trong `coldguard_config.h` với
  `firmware/tools/fixtures/sensor-rom-map.yaml` và từ chối khi lệch.

## 4. Harness C trên host

`firmware/tools/tests/` chứa các harness C biên dịch bằng trình biên dịch host
(không cần ESP-IDF) và chạy trực tiếp nguồn firmware thật:

* `cg_telemetry_foundation_harness.c` — quy tắc telemetry: từ vựng quality,
  staleness, producer liveness, ages/sequences, danh tính thiết bị.
* `cg_command_foundation_harness.c` — quy tắc command/ACK: chuỗi xác thực,
  idempotency, freshness fail-closed, tải ACK.
* `cg_bme280_recovery_harness.c`, `cg_ds18b20_retry_harness.c`,
  `power-transaction-harness.c`, `uart-event-harness.c` — phục hồi cảm biến,
  retry DS18B20, giao dịch nguồn, chẩn đoán UART.
* `test_commissioning_build.py` — kiểm tra generator bản build commissioning
  giám sát (`firmware/tools/commissioning_build.py`), nguồn
  `firmware/commissioning/supervised-demo/`.

## 5. Replay hồ sơ lịch sử

Hồ sơ chứng cứ phát triển (cảm biến, nguồn/RS-485/PZEM) đã được lưu trữ ngoài
cây sản phẩm. `replay_dossier_validation.py` materialize đúng byte theo revision
ghim `15026bb`, chạy validator hồ sơ gốc không sửa đổi, rồi dọn sạch. Đây là
cơ chế xác minh lịch sử; nó không xác thực phần cứng hiện tại.
