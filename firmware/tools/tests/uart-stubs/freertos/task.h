#pragma once
#include "FreeRTOS.h"
void vTaskDelay(TickType_t);
void vTaskDelete(void*);
int xTaskCreate(void (*fn)(void*),const char*,unsigned,void*,unsigned,void*);
TickType_t xTaskGetTickCount(void);
