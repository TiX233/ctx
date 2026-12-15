// v0.11 版本翻译脚本对 case 翻译不准确

_async void disp_init(void){
    // 准备复位
    LTX_LOG_INFO("Start init LCD...\n");
    myLCD.is_initialized = 0;
    myLCD.write_cs(1);
    myLCD.write_rst(1);

    // 10ms 后复位
    _await delay_ticks(10);
    myLCD.write_rst(0);

    // 10ms 后释放
    _await delay_ticks(10);
    myLCD.write_rst(1);

    // 10ms 后初始化
    _await delay_ticks(10);

    // 拉低片选
    myLCD.write_cs(0);

    // 初始化显示屏
    
    for(uint32_t i = 0; ;i ++){
        switch(st7305_init_table[i].ctrl){
            case LCD_CTRL_WRITE_CMD:
                st7305_write_cmd(&myLCD, st7305_init_table[i].data_buf[0]);
                // __yield();
                break;
                
            case LCD_CTRL_WRITE_DATA:
                st7305_write_data(&myLCD, st7305_init_table[i].data_buf, st7305_init_table[i].data_len);
                // __yield();
                break;
                
            case LCD_CTRL_DELAY:
                _await delay_ticks(st7305_init_table[i].delay_ms);
                break;
                
            case LCD_CTRL_OVER:
                // 初始化完成
                myLCD.is_initialized = 1;
                LTX_LOG_INFO("LCD init Okay at step: %d, at %dms\n", i, ltx_Sys_get_tick());
                
                // 清屏
                _await disp_clear();
                // 显示 logo
                _await disp_logo();
                // 清屏
                _await disp_clear();
                // 启动业务
                ltx_App_init(&app_display);
                ltx_App_resume(&app_display);

                break;

            default: // 未知步骤类型
                LTX_LOG_ERRO("LCD init Error at step: %d, case: %d\n", i, st7305_init_table[i].ctrl);

                break;
        }
    }
}
