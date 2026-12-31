_async void test(void){

    // flag 不应该被提升
    uint8_t flag = _await wait_topic(&topic, 123);
    if(flag){
        printf("timeout\n");
    }
    int a = &flag;
    
    // i 应该被提升，j 不应该被提升
    uint32_t i;
    uint8_t j = 0;
    _await get_data(j, &i);

    // abc 不应该被提升
    int abc = 0;
    int *def;
    def = &abc;
    
    printf("over\n");
}