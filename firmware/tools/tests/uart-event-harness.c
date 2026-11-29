#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "cg_rs485.c"
static int events[64], head, tail, flushes, short_write, wait_error, waits, buffered_error;
static size_t available;
static TickType_t tick;
unsigned uxQueueMessagesWaiting(QueueHandle_t q) { (void)q; return (unsigned)(tail-head); }
int xQueueReceive(QueueHandle_t q, void *out, unsigned timeout) {
    (void)q; assert(timeout==0);
    if (head==tail) return 0;
    ((uart_event_t*)out)->type=events[head++]; return 1;
}
TickType_t xTaskGetTickCount(void) { return tick; }
void vTaskDelay(TickType_t n) { tick+=n; }
int64_t esp_timer_get_time(void) { return (int64_t)tick*1000; }
int uart_param_config(uart_port_t p,const uart_config_t *c) { (void)p; assert(c->baud_rate==9600); return 0; }
int uart_set_pin(uart_port_t p,int tx,int rx,int a,int b) { (void)p;(void)a;(void)b; assert(tx==36 && rx==37);return 0; }
int uart_driver_install(uart_port_t p,int rx,int tx,int len,QueueHandle_t *q,int flags) {
    (void)p;(void)flags;assert(rx==256 && tx==256 && len==64);*q=(void*)1;return 0;
}
int uart_flush_input(uart_port_t p) { (void)p;flushes++;available=0;return 0; }
int uart_write_bytes(uart_port_t p,const void *d,size_t n) { (void)p;(void)d;return (int)n-short_write; }
int uart_wait_tx_done(uart_port_t p,unsigned n) { (void)p;assert(n==50);waits++;return wait_error; }
int uart_get_buffered_data_len(uart_port_t p,size_t *n) { (void)p;*n=available;return buffered_error ? -1 : 0; }
int uart_read_bytes(uart_port_t p,void *d,unsigned n,unsigned timeout) {
    (void)p; assert(timeout==0 && n<=available);memset(d,0xAA,n);available-=n;return (int)n;
}
int main(void) {
    cg_rs485_diag_t d;uint8_t data[32]={0};
    assert(cg_rs485_init());assert(flushes==1);
    int kinds[]={UART_FRAME_ERR,UART_PARITY_ERR,UART_FIFO_OVF,UART_BUFFER_FULL,UART_BREAK,UART_DATA};
    memcpy(events,kinds,sizeof(kinds));tail=6;available=17;
    cg_rs485_get_diag(&d);
    assert(d.frame_err==1 && d.parity_err==1 && d.fifo_ovf==1 && d.buffer_full==1 && d.breaks==1);
    assert(d.buffered==17 && available==17 && flushes==1);
    head=0;tail=64;for(int i=0;i<64;i++) events[i]=UART_DATA;
    cg_rs485_get_diag(&d);assert(d.queue_full==1 && head==64);
    assert(cg_rs485_write(data,8));assert(waits==1);
    cg_rs485_get_diag(&d);assert(d.written==8 && d.tx_wait==0);
    short_write=1;assert(!cg_rs485_write(data,8));assert(waits==1);
    cg_rs485_get_diag(&d);assert(d.written==7 && d.tx_wait==-1);
    short_write=0;wait_error=123;assert(!cg_rs485_write(data,8));
    cg_rs485_get_diag(&d);assert(d.tx_wait==123);
    tick=100;assert(cg_rs485_read(data,sizeof(data),250)==17);
    cg_rs485_get_diag(&d);assert(d.first_read_us==100000 && d.last_read_us==100000);
    assert(data[0]==0xAA && data[16]==0xAA && available==0 && flushes==1);
    assert(cg_rs485_read(data,sizeof(data),250)==0);
    buffered_error=1;assert(cg_rs485_read(data,sizeof(data),250)==-1);
    buffered_error=0;cg_rs485_get_diag(&d);assert(d.driver_err==1);
    puts("PASS UART event flags, queue saturation, non-consuming sample, TX errors, RX timing/timeout, single driver-error count");return 0;
}
