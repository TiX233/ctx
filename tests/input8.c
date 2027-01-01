_async void test(void){
    _scope {
        printf("1");
        _await test1();

        for(uint8_t i = 0; i < 100; i ++){
            if(x > 10){
                break;
            }
        }

        printf("2");
        if(1)
        goto tag;
        printf("3");
    } _clean {
        // uint8_t x = _await test2();
    }

    tag:
    printf("hello");
}