# ESP32-S3 INMP441 Binary PCM16 Streamer

Dự án thu âm từ micro I2S **INMP441** trên **ESP32-S3** (16 kHz, Mono, PCM16) và truyền luồng gói tin nhị phân có kiểm tra **CRC-16/CCITT** qua **UART0** (921600 baud, 8N1) về máy tính.

## 1. Phần cứng & đấu nối

| INMP441 | ESP32-S3 | Ghi chú |
| --- | --- | --- |
| `VDD` | `3.3V` | Nguồn 3.3V |
| `GND` | `GND` | Mass chung |
| `SCK` (BCLK) | `GPIO4` | I2S bit clock |
| `WS` (LRCLK) | `GPIO5` | I2S word select |
| `SD` (DIN) | `GPIO6` | Dữ liệu I2S |
| `L/R` | `GND` | Chọn kênh LEFT (`I2S_SLOT_MODE_MONO` + `I2S_STD_SLOT_LEFT`) |

- **UART0 (USB-UART CH343):** `TX = GPIO43`, `RX = GPIO44`, baudrate `921600`, `8N1`.
- **Flash:** `16 MB`.

## 2. Giao thức gói tin nhị phân

Mỗi khung tin dài **2060 byte** (mỗi `64 ms`, tương ứng `1024` mẫu PCM16 @ `16 kHz`):

| Thành phần | Kích thước | Định dạng |
| --- | --- | --- |
| Header | 10 byte | `<HHIH`: `magic = 0xAA55` (`55 AA` trên wire), `seq` (`uint16`), `timestamp_us` (`uint32`), `length = 2048` (`uint16`) |
| Payload | 2048 byte | `int16[1024]` little-endian (`raw_buffer[i] >> 16`) |
| Checksum | 2 byte | `CRC-16/CCITT` (poly `0x1021`, init `0xFFFF`, little-endian) tính trên Header + Payload |

## 3. Cấu trúc dự án

- [CMakeLists.txt](CMakeLists.txt): Cấu hình project `inmp441_project`.
- [main/inmp441_project_main.c](main/inmp441_project_main.c): Firmware ESP32-S3 (I2S DMA + FreeRTOS queue + UART0 binary tx).
- [main/key_audio.h](main/key_audio.h): Header dữ liệu âm thanh đi kèm trong `main/`.
- [pc_pcm_receiver.py](pc_pcm_receiver.py): Script PC nhận luồng UART, đo packet loss/CRC, xuất `.bin`, `.pcm`, `.wav`, `.csv`.
- [record_keys.py](record_keys.py): Script thu và ghép dataset âm thanh phím bấm (`a`, `k`, `l`, `s`, `space`) vào `key_dataset/`.
- [pytest_inmp441_project.py](pytest_inmp441_project.py): Script test tự động theo mẫu ESP-IDF.

## 4. Build & nạp firmware (ESP-IDF v6.1.1)

1. Mở môi trường ESP-IDF (`v6.1.1`) và chọn chip:
   ```powershell
   idf.py set-target esp32s3
   ```
2. **Cấu hình `idf.py menuconfig`** để log text không làm hỏng gói tin nhị phân trên UART0:
   - `Serial flasher config` → `Flash size` → **`16 MB`** (`CONFIG_ESPTOOLPY_FLASHSIZE="16MB"`).
   - `Component config` → `ESP System Settings` → `Channel for console output` → **`None`** (`CONFIG_ESP_CONSOLE_NONE=y`, `CONFIG_ESP_CONSOLE_UART_NUM=-1`).
   - `Bootloader config` → `Bootloader log verbosity` → **`No output`** (`CONFIG_BOOTLOADER_LOG_LEVEL=0`).
   > Lưu ý khi sửa code: giữ nguyên thứ tự `uart_param_config()` → `uart_set_pin(UART_NUM_0, GPIO_NUM_43, GPIO_NUM_44, ...)` → `uart_driver_install()` với `rx_buffer_size > 128` (`UART_RX_BUFFER = 256`), và giữ các buffer lớn ở dạng `static`.
3. Build và nạp (thay `COM8` bằng cổng thực tế):
   ```powershell
   idf.py build
   idf.py -p COM8 flash
   ```

## 5. Sử dụng script thu dữ liệu trên PC

### Yêu cầu trước khi chạy
- Cài `pyserial`:
  ```powershell
  pip install pyserial
  ```
- Có module `protocol.py` (`PacketParser`, `build_packet`, `MAGIC = 0xAA55`, header `<HHIH`, `CRC-16/CCITT`).

### Nhận luồng & kiểm tra packet loss (`pc_pcm_receiver.py`)
```powershell
# Tự kiểm tra parser (offline)
python pc_pcm_receiver.py --self-test

# Thu trực tiếp từ ESP32-S3 (mặc định 10 giây; đặt --duration 0 để thu đến khi Ctrl+C)
python pc_pcm_receiver.py --port COM8 --baud 921600 --duration 10

# Kiểm tra lại file stream thô và dựng lại file WAV
python pc_pcm_receiver.py --verify-raw raw_esp32_stream.bin --rebuild-wav rebuilt.wav
```

### Thu & ghép dataset phím bấm (`record_keys.py`)
```powershell
# Thu từng phím: a, k, l, s, space
python record_keys.py --key a --port COM8 --baud 921600 --duration 6
python record_keys.py --key k --port COM8 --baud 921600 --duration 6
python record_keys.py --key l --port COM8 --baud 921600 --duration 6
python record_keys.py --key s --port COM8 --baud 921600 --duration 6
python record_keys.py --key space --port COM8 --baud 921600 --duration 6

# Ghép 5 phím thành all_keys_stream.bin / all_keys.pcm / all_keys.wav / manifest
python record_keys.py --merge
```
