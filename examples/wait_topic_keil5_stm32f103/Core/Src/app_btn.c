#include "app_btn.h"
#include "ltx.h"
#include "app_led_blink.h"

struct ltx_Topic_stu topic_btn_click;

_async void btn_check(void){
    uint8_t flag_wait_topic_timeout = 0;

    while(1){
        // 无限等待按键单击事件
        _await wait_topic(&topic_btn_click, LTX_INFINITE_TICK);
        // 等待成功，开始消抖
        do{
            flag_wait_topic_timeout = _await wait_topic(&topic_btn_click, 15);
        } while(!flag_wait_topic_timeout);
        // 等待按键事件如果 15ms 没有超时说明期间产生了新的按键事件，也就是抖动，那么进下一轮循环重新等待 15ms
        // 超时 15ms 没有新的事件触发说明消抖完毕，开始按键处理

        // 快速闪烁三次 led2，动态创建
        _await led_blink(2, 150, 3);
    }
}

// 按键中断服务函数
void HAL_GPIO_EXTI_Callback(uint16_t GPIO_Pin){
    if(HAL_GPIO_ReadPin(GPIOB, GPIO_PIN_12) == 0){
        // 下降沿才会发布按键单击事件
        ltx_Topic_publish(&topic_btn_click);
    }
}

#include "app_btn.c.coro"
