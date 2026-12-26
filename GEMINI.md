# Project Context: ESP32-S3 Binary PCM16 Streamer

## Hardware & Environment
- **Target:** ESP32-S3 (16 MB Flash, `CONFIG_ESPTOOLPY_FLASHSIZE="16MB"`), USB-UART CH343 on `COM8` (`921600` baud 8N1).
- **Mic:** INMP441 I2S (`BCLK=GPIO4`, `WS=GPIO5`, `DIN=GPIO6`, `L/R=GND` → `I2S_SLOT_MODE_MONO` + `I2S_STD_SLOT_LEFT`), 16 kHz, PCM16 (`raw_buffer[i] >> 16`).
- **ESP-IDF:** `v6.1.1` at `C:\esp\v6.1.1\esp-idf`; Python venv at `C:\Espressif\tools\python\v6.1.1\venv\Scripts\python.exe`.

## Critical Firmware Rules (`main/inmp441_project_main.c` & `sdkconfig`)
- **UART0 Binary Mode:** `sdkconfig` sets `CONFIG_ESP_CONSOLE_NONE=y` and `CONFIG_BOOTLOADER_LOG_LEVEL=0` so text logs do not corrupt binary packets.
- **UART0 Pin & Init Order:** Because `CONFIG_ESP_CONSOLE_UART_NUM=-1`, startup does not configure UART0 pins. Always explicitly call `uart_param_config()` → `uart_set_pin(UART_NUM_0, GPIO_NUM_43, GPIO_NUM_44, ...)` → `uart_driver_install()`.
- **UART RX Buffer:** `rx_buffer_size` in `uart_driver_install()` must be `> 128` (`UART_RX_BUFFER = 256`) or it aborts with `uart rx buffer length error`.
- **Task Memory:** Keep large buffers (`raw_buffer`, `block`, `packet`) `static` to avoid overflowing FreeRTOS task stacks.

## Binary Protocol (`D:\protocol.py`) & PC Tools
- **Frame (2060 B @ 64 ms):** `0xAA55` (`55 AA`) + `<HHIH` (`magic, seq, timestamp_us, length=2048`) + `int16[1024]` + `CRC-16/CCITT` (`0xFFFF`, little-endian, over header+payload).
- **PC Receiver:** `pc_pcm_receiver.py` (live capture, `--verify-raw`, `--self-test`).
- **Keystroke Dataset Tool:** `record_keys.py` (`--key a|k|l|s|space`, `--merge`) outputs to `D:\ESP\inmp441_project\key_dataset\`.
- **Reference Report:** `Bao_Cao_ESP32S3_Stream_PCM_Packet_Loss_v2.docx`.
