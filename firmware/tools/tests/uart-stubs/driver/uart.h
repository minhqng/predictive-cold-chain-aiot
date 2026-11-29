#pragma once
#include <stddef.h>
#include "freertos/queue.h"
typedef int uart_port_t;
typedef struct { int baud_rate, data_bits, parity, stop_bits, flow_ctrl, source_clk; } uart_config_t;
typedef struct { int type; } uart_event_t;
enum { UART_DATA_8_BITS, UART_PARITY_EVEN, UART_PARITY_ODD, UART_PARITY_DISABLE,
 UART_STOP_BITS_1, UART_STOP_BITS_2, UART_HW_FLOWCTRL_DISABLE, UART_SCLK_DEFAULT,
 UART_FRAME_ERR, UART_PARITY_ERR, UART_FIFO_OVF, UART_BUFFER_FULL, UART_BREAK, UART_DATA };
#define UART_PIN_NO_CHANGE -1
#define ESP_OK 0
int uart_param_config(uart_port_t, const uart_config_t *);
int uart_set_pin(uart_port_t,int,int,int,int);
int uart_driver_install(uart_port_t,int,int,int,QueueHandle_t*,int);
int uart_flush_input(uart_port_t);
int uart_write_bytes(uart_port_t,const void*,size_t);
int uart_wait_tx_done(uart_port_t,unsigned);
int uart_get_buffered_data_len(uart_port_t,size_t*);
int uart_read_bytes(uart_port_t,void*,unsigned,unsigned);
