#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <stdlib.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"

#include "esp_err.h"
#include "esp_timer.h"

#include "driver/i2s_std.h"
#include "driver/uart.h"
#include "driver/gpio.h"

// =====================================================
// 1. SYSTEM CONFIGURATION
// =====================================================

#define SAMPLE_RATE       16000

#define I2S_BCLK          GPIO_NUM_4
#define I2S_WS            GPIO_NUM_5
#define I2S_DIN           GPIO_NUM_6

#define UART_PORT         UART_NUM_0
#define UART_TX_PIN       GPIO_NUM_43
#define UART_RX_PIN       GPIO_NUM_44
#define UART_BAUDRATE     921600

#define BLOCK_SAMPLES     1024
#define RAW_SAMPLES       256

#define QUEUE_LENGTH      8
#define UART_RX_BUFFER    256
#define UART_TX_BUFFER    8192

// Protocol configuration
#define MAGIC             0xAA55
#define HEADER_SIZE       10
#define CRC_SIZE          2
#define MAX_PAYLOAD       4096

// =====================================================
// 2. DATA STRUCTURE
// =====================================================

typedef struct {
    uint16_t sequence;
    uint32_t timestamp_us;
    uint16_t sample_count;
    int16_t samples[BLOCK_SAMPLES];
} pcm_block_t;

static QueueHandle_t pcm_queue = NULL;
static i2s_chan_handle_t rx_handle = NULL;

// =====================================================
// 3. CRC16 - CRC-16/CCITT
// Matches Python binascii.crc_hqx(data, 0xFFFF)
// Polynomial: 0x1021
// Initial value: 0xFFFF
// =====================================================

static uint16_t crc16_ccitt(const uint8_t *data, size_t length)
{
    uint16_t crc = 0xFFFF;

    for (size_t i = 0; i < length; i++) {
        crc ^= ((uint16_t)data[i] << 8);

        for (int bit = 0; bit < 8; bit++) {
            if (crc & 0x8000) {
                crc = (crc << 1) ^ 0x1021;
            } else {
                crc <<= 1;
            }
        }
    }

    return crc;
}

// =====================================================
// 4. I2S + DMA INITIALIZATION
// INMP441:
// VDD  -> 3.3V
// GND  -> GND
// SCK  -> GPIO4
// WS   -> GPIO5
// SD   -> GPIO6
// L/R  -> GND (LEFT channel)
// =====================================================

static void i2s_dma_init(void)
{
    i2s_chan_config_t chan_cfg =
        I2S_CHANNEL_DEFAULT_CONFIG(
            I2S_NUM_0,
            I2S_ROLE_MASTER
        );

    chan_cfg.dma_desc_num = 8;
    chan_cfg.dma_frame_num = 256;

    ESP_ERROR_CHECK(
        i2s_new_channel(
            &chan_cfg,
            NULL,
            &rx_handle
        )
    );

    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(
            SAMPLE_RATE
        ),

        .slot_cfg =
            I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(
                I2S_DATA_BIT_WIDTH_32BIT,
                I2S_SLOT_MODE_MONO
            ),

        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = I2S_BCLK,
            .ws = I2S_WS,
            .dout = I2S_GPIO_UNUSED,
            .din = I2S_DIN,

            .invert_flags = {
                .mclk_inv = false,
                .bclk_inv = false,
                .ws_inv = false,
            },
        },
    };

    // INMP441 L/R connected to GND -> LEFT slot
    std_cfg.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;

    ESP_ERROR_CHECK(
        i2s_channel_init_std_mode(
            rx_handle,
            &std_cfg
        )
    );

    ESP_ERROR_CHECK(
        i2s_channel_enable(rx_handle)
    );
}

// =====================================================
// 5. UART INITIALIZATION
// UART0 -> CH343 USB-UART
//
// IMPORTANT:
// Disable UART0 console output in menuconfig.
// UART0 is carrying binary packets, not text logs.
// =====================================================

static void uart_init(void)
{
    uart_config_t uart_config = {
        .baud_rate = UART_BAUDRATE,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };

    ESP_ERROR_CHECK(
        uart_param_config(
            UART_PORT,
            &uart_config
        )
    );

    // Explicitly route ESP32-S3 UART0 default IOMUX pins (TX=GPIO43, RX=GPIO44)
    // Required when CONFIG_ESP_CONSOLE_NONE=y because startup does not configure UART0 pins.
    ESP_ERROR_CHECK(
        uart_set_pin(
            UART_PORT,
            UART_TX_PIN,
            UART_RX_PIN,
            UART_PIN_NO_CHANGE,
            UART_PIN_NO_CHANGE
        )
    );

    ESP_ERROR_CHECK(
        uart_driver_install(
            UART_PORT,
            UART_RX_BUFFER,
            UART_TX_BUFFER,
            0,
            NULL,
            0
        )
    );
}

// =====================================================
// 6. CAPTURE TASK
// I2S DMA -> PCM16 -> Queue
// =====================================================

static void capture_task(void *arg)
{
    static int32_t raw_buffer[RAW_SAMPLES];

    static pcm_block_t block = {0};

    uint16_t sequence = 0;

    size_t bytes_read = 0;

    while (1) {

        esp_err_t ret = i2s_channel_read(
            rx_handle,
            raw_buffer,
            sizeof(raw_buffer),
            &bytes_read,
            portMAX_DELAY
        );

        if (ret != ESP_OK || bytes_read == 0) {
            continue;
        }

        size_t received_samples =
            bytes_read / sizeof(int32_t);

        for (size_t i = 0; i < received_samples; i++) {

            // INMP441: 24-bit data in a 32-bit I2S slot.
            // Keep the upper 16 bits as PCM16.
            int16_t sample =
                (int16_t)(raw_buffer[i] >> 16);

            block.samples[block.sample_count] = sample;
            block.sample_count++;

            // A complete block contains 1024 PCM samples.
            if (block.sample_count >= BLOCK_SAMPLES) {

                block.sequence = sequence++;

                // Timestamp unit: microseconds.
                block.timestamp_us =
                    (uint32_t)esp_timer_get_time();

                // Non-blocking send:
                // if Queue is full, this block is dropped.
                // Sequence still advances so the PC can detect
                // the missing packet.
                if (xQueueSend(
                        pcm_queue,
                        &block,
                        0
                    ) != pdPASS) {
                    // Queue drop.
                    // Do not print logs to binary UART0.
                }

                block.sample_count = 0;
            }
        }
    }
}

// =====================================================
// 7. BUILD AND SEND PACKET
//
// Header format: <HHIH
// magic      : uint16
// seq        : uint16
// timestamp  : uint32
// length     : uint16
// payload    : PCM16 bytes
// CRC        : uint16
//
// All fields are little-endian.
// CRC covers header + payload.
// =====================================================

static void send_task(void *arg)
{
    static pcm_block_t block;

    static uint8_t packet[
        HEADER_SIZE + BLOCK_SAMPLES * sizeof(int16_t) + CRC_SIZE
    ];

    while (1) {

        if (xQueueReceive(
                pcm_queue,
                &block,
                portMAX_DELAY
            ) != pdPASS) {
            continue;
        }

        size_t payload_size =
            block.sample_count * sizeof(int16_t);

        if (payload_size > MAX_PAYLOAD) {
            continue;
        }

        // -----------------------------
        // Header: 10 bytes
        // -----------------------------

        // Magic: 0xAA55 -> wire bytes 55 AA
        packet[0] = 0x55;
        packet[1] = 0xAA;

        // Sequence: uint16
        packet[2] = (uint8_t)(block.sequence & 0xFF);
        packet[3] = (uint8_t)(block.sequence >> 8);

        // Timestamp: uint32, microseconds
        packet[4] = (uint8_t)(block.timestamp_us & 0xFF);
        packet[5] = (uint8_t)((block.timestamp_us >> 8) & 0xFF);
        packet[6] = (uint8_t)((block.timestamp_us >> 16) & 0xFF);
        packet[7] = (uint8_t)((block.timestamp_us >> 24) & 0xFF);

        // Payload length: uint16, measured in bytes
        packet[8] = (uint8_t)(payload_size & 0xFF);
        packet[9] = (uint8_t)(payload_size >> 8);

        // -----------------------------
        // PCM payload
        // -----------------------------

        memcpy(
            &packet[HEADER_SIZE],
            block.samples,
            payload_size
        );

        // -----------------------------
        // CRC16
        // CRC covers header + payload
        // -----------------------------

        size_t body_size = HEADER_SIZE + payload_size;

        uint16_t crc = crc16_ccitt(
            packet,
            body_size
        );

        // CRC little-endian
        packet[body_size] = (uint8_t)(crc & 0xFF);
        packet[body_size + 1] = (uint8_t)(crc >> 8);

        size_t packet_size = body_size + CRC_SIZE;

        // -----------------------------
        // UART transmission
        // -----------------------------

        size_t sent = 0;

        while (sent < packet_size) {

            int ret = uart_write_bytes(
                UART_PORT,
                (const char *)&packet[sent],
                packet_size - sent
            );

            if (ret <= 0) {
                // UART transmission error.
                break;
            }

            sent += (size_t)ret;
        }
    }
}

// =====================================================
// 8. MAIN
// Real microphone -> DMA -> Capture Task
// -> Queue -> Send Task -> UART
// =====================================================

void app_main(void)
{
    // Initialize I2S and DMA.
    i2s_dma_init();

    // Initialize UART0.
    uart_init();

    // Create Queue.
    pcm_queue = xQueueCreate(
        QUEUE_LENGTH,
        sizeof(pcm_block_t)
    );

    if (pcm_queue == NULL) {
        abort();
    }

    // Capture Task has higher priority than Send Task.
    BaseType_t capture_result = xTaskCreate(
        capture_task,
        "capture_task",
        6144,
        NULL,
        10,
        NULL
    );

    BaseType_t send_result = xTaskCreate(
        send_task,
        "send_task",
        6144,
        NULL,
        9,
        NULL
    );

    if (capture_result != pdPASS ||
        send_result != pdPASS) {
        abort();
    }
}