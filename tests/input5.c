// v0.11 版本翻译脚本会把第 11 行翻译为 _prv_data->btn_new_val = btn_last_val; 正确翻译应为 _prv_data->btn_new_val = _prv_data->btn_last_val;
// 且第 62 行 len 也会出现如此情况

// 异步按键处理任务
_async void btn_process(void){

    // 消抖
    _await btn_debounce();
    
    uint8_t btn_last_val = btn_read_b();
    uint8_t btn_new_val = btn_last_val;

    uint8_t flag_pressing = 0;

    while(1){
        // 按键变化，消抖
        _await btn_debounce();
        btn_new_val = btn_read_b();

        if(btn_last_val){
            if(!btn_new_val){ // 按键由松开变按下
                // 按下超过 1.5s 判定为长按
                _var_local uint8_t flag_is_timeout = _await wait_topic(&topic_btn_b, 1500);
                if(flag_is_timeout){
                    // ltx_Topic_publish(&topic_btn_b_longpress);
                    ctx_Events_publish(&events_disp, EVENTS_BTN_B_LONG_PRESS);
                    flag_pressing = 1;
                }else {
                    // 这里有点偷懒了，可能会在按压期间高电平尖刺干扰后将单击事件变为长按事件，不过一般没这么倒霉
                    continue;
                }
            }
        }else {
            if(btn_new_val){ // 按键由按下变松开
                if(flag_pressing){ // 长按后的松开
                    flag_pressing = 0;
                }else { // 1.5s 内的松开
                    // ltx_Topic_publish(&topic_btn_b_click_1);
                    ctx_Events_publish(&events_disp, EVENTS_BTN_B_CLICK_1);
                }
            }else { // 保持按下
                // ltx_Topic_publish(&topic_btn_b_longpress); // 长按
                ctx_Events_publish(&events_disp, EVENTS_BTN_B_LONG_PRESS);
                flag_pressing = 1;
            }
        }

        btn_last_val = btn_new_val;
        // 无限等待按键变化
        _await wait_topic(&topic_btn_b, LTX_INFINITE_TICK);
    }
}

_async void process_commands(void){

    while(1){
        // 读取命令
        if(SEGGER_RTT_HasData(0)){
            int len = SEGGER_RTT_Read(0, cmd_buffer, CMD_BUF_SIZE - 1);
            if (len > 0) {
                cmd_buffer[len] = '\0'; // 添加字符串终止符
                for(uint8_t i = len - 1; i > 0; i --){ // 去除尾追回车
                    if(cmd_buffer[i] == '\n' || cmd_buffer[i] == '\r'){
                        cmd_buffer[i] = 0;
                    }else {
                        break;
                    }
                }

                // LOG_FMT(PRINT_DEBUG"cmd len: %d\n", len);
                ltx_Cmd_process((char *)cmd_buffer); // 处理命令
            }
        }
        _await delay_ticks(200);
    }
}
