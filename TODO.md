# TODO

- [TODO](#todo)
  - [翻译脚本优化](#翻译脚本优化)
    - [line 宏插入优化](#line-宏插入优化)
    - [宏判断内存池单个块是否足够大](#宏判断内存池单个块是否足够大)
    - [不出让判断](#不出让判断)
  - [CTX 功能画饼](#ctx-功能画饼)
    - [delay until](#delay-until)
    - [协程控制块体积优化](#协程控制块体积优化)
    - [信号机制](#信号机制)
    - [安全取消/销毁](#安全取消销毁)
    - [互斥锁递归](#互斥锁递归)

## 翻译脚本优化

### line 宏插入优化

翻译前后代码长度不一，所以可能会单步执行时走过头，应该更密集地插入 `#line` 宏。  
不过翻译后状态机并没有变复杂多少，只是替换了用到异步关键字的代码，所以不要这个宏也不会难以调试代码，这个功能优先级并不需要很高。

### 宏判断内存池单个块是否足够大

翻译时额外插入如下内容：

```c
#ifdef 使用固定大小块的内存池分配
    #if (sizeof(struct _coval_函数名) > CO_MAX_PRVDATA_SIZE)
        #error "请增大内存池单个块的大小"
    #endif
#endif
```

编译时确保单个块足够使用，运行时超过大小会进入 `ctx_mem_run_out` 钩子，但是最好还是在编译期确定好内存大小。  
但是有些对象可能用户会静态创建不参与到内存池分配所以不用担心超过单个块大小，此时报错就不太好，哪怕 error 改成 warning 也会比较碍眼，而且脚本不可能遍历所有文件来确保这个对象只被静态创建使用。

### 不出让判断

有些简单的功能也许可以不必出让，或者说已经有结果的情况可以不用出让。  

比如等待事件组，如果事件组已经满足条件还是要先出让一下自己再回来读数据，增加了切换开销

但是需要大改翻译逻辑，翻译后 `_co_xxx` 不能再使用 void 返回，需要根据立即返回值判断是否需要出让

这点切换开销应该无所谓吧，真要扣的话用户直接 peek 一下事件组的值套一层 if 判断是否需要 _await 也能达到不出让的效果。

## CTX 功能画饼

### delay until

如果有多个周期任务同时触发并且任务执行时间超过 1 个 tick，那么会导致还没执行的任务的定时稍微拖迟，用户层面可以自己实现 delay until，是否需要 ctx 直接提供 api？

也许挤占是一个优点，可以自动均衡负载，例如：

```
不使用 delay until:
|---------|---------|---------|---------|---------|---------|---------|
0tick     1         2         3         4         5         6         7
|t1|                |t1偶然耗时太久|     |t1|                |t1|
    |t2|                           |t2|           |t2|                |t2|

使用 delay until：
|---------|---------|---------|---------|---------|---------|---------|
0tick     1         2         3         4         5         6         7
|t1|                |t1偶然耗时太久|     |t1|                |t1|
    |t2|                           |t2|     |t2|                |t2|
```

t1 和 t2 都是每两个 tick 执行一次，本来是同时创建的紧接执行的，  
但是经过 t1 的挤压，导致 t2 被临时推迟将近 1 个 tick，后续不会再推迟，而且和 t1 的执行时机错开了，所以负载也许会更均衡；t2 的执行时机会更稳定，因为不需要考虑 t1 可能每次执行耗时不同导致 t2 每次执行间隔会有所增减。  
不过可能会导致 tickless 功耗增加

### 协程控制块体积优化

目前协程控制块 CCB 的体积和一般 RTOS 线程的任务控制块 TCB 差不多，都在 100 字节左右的量级，但是会有一个问题，每个协程都会有完整的协程控制块，例如：

在 a 函数中 `_await` b 函数，b 函数中 `_await` c 函数，那么此时就会创建三个 CCB。（部分内置函数不会创建 CCB，比如 delay_ticks，详细查看 [开销计算.md](./docs/开销计算.md)）

目前每个 CCB 对象都会有一个软件定时器和一个事件订阅者的实例，但是只有最内层的协程才会用到这些。  
所以，预想状态下，调用链上的协程只需要记住父子关系即可，不需要有完整的控制块，减小内存消耗。  
那么需要考虑如何实现这一能力，以下是目前的几种想法：

* 仅最外层的协程创建有软件定时器和事件订阅者实例，内层的协程借用即可
* 使用时再动态创建软件定时器或事件订阅者实例

### 信号机制

外界应当通过传递信号要求协程处理某些内容或者在销毁该协程时要求它自己打扫收尾，如果由外部越俎代庖，那么可能会不太方便，以及可能会有危险

```c
// 宏定义，使翻译前函数不会将信号处理内容编译进去
#define ctx_sig     if(0) switch(0)

void co_xxx(struct coro_stu *co){

    // 新增信号处理
    if(co->sig){ // sig 不为 0
        // 负值为特殊信号，外部不建议使用
        if(co->sig == -1){ // -1 为直接跳转到程序终止处释放协程内存
            goto step_return;
        }
        // 跳至信号处理
        goto lable_ctx_sig;
    }

    // 一般的状态流转跳转
    switch(step){
        case 1: goto step_1;
        case 2: goto step_2;
        // ...
    }

    xxx();
    step = 1;
    return ; // 一般出让点
    step_1:

    xx();
    step = 2;
    return ; // 一般出让点
    step_2:

    xxxxx();
    // ....

    // 函数默认结尾，回收协程内存
    step_return:
    free(xxx);
    return ;

    // 增加外部信号处理
    // ctx_sig 块可以放在任意位置，一般放在在函数末尾
    // ctx_sig 块执行完后不会执行程序后续的内容
    // 即使没有写 break、return，也会直接退出函数
    // 除非写了 goto 跑到外面
    ctx_sig {
        case 1:
            printf("外界向本协程发送了信号 1\n");
            break;

        case 2:
            printf("外界向本协程发送了信号 2\n");
            // ...
            // 不写 break，后面的 sig 会被接连执行

        case 3:
            printf("外界向本协程发送了信号 3\n");
            // ...
    }
}
```

好像只有销毁某一协程的时候能用到，其它方面似乎可以用别的方式实现功能  

```c
// ctx_sig 翻译结果

if(0){
    lable_ctx_sig:
    // 用 if 0 包起来，确保一般不会进入这里，除非信号跳转
    // 并且避免用户不小心写 default 捕获了信号 0
    int8_t __sig_copy = co->sig;
    co->sig = 0;
    switch(__sig_copy){
        // 用户编写的内容
        case 1:
        // ...
    }
    return ; // 确保处理完信号之后不会其它执行用户代码
}
```

### 安全取消/销毁

> 历史设计记录：该方向已由 [docs/任务安全取消.md](./docs/任务安全取消.md) 与 [docs/任务安全取消_实现说明.md](./docs/任务安全取消_实现说明.md) 取代；下面保留早期思路（包括 `(level << 8) | seq` 编码与重复标签示例），实际实现使用 `ctx_clean_num` 的 15 位 clean id + 高位取消标志及 `_ctxgen_clean_<func>_<path>` 标签，请以实现说明为准。

目前没有提供销毁任务的 api，只有暂停任务的 api，让用户暂停时手动清理现场。  
这样并不安全也并不好写，其它任务并不知道被销毁的任务执行到哪里以及执行到多深，容易造成死锁以及引发内存安全问题。  
但是没有 raii 没办法逆向调用析构，那么前面的信号机制比较刚需，让程序自己去逆向清理，一整条协程链由内到外挨个触发其清理信号。并且支持异步、同步处理信号。

感觉还是很麻烦，还是拆成了额外的状态机，清理操作依旧被分散了，而且要写多次，应该以线性逻辑编写，并且能复用代码

```c
#define _clean      if(1)

void task_xxx(struct coro_stu *co){

    _await xxx();

    {   // 大括号确定锁作用域，避免和前面的代码同级别，
        // 前面锁还没申请，不能进这里的 _clean
        // 获取显示屏锁
        _await mutex_take(&lock_lcd);

        buf = malloc(123);
        if(buf != NULL){
            // 总之就是绘制显存
            memset(buf, 0xff, 123);

            _await spi_tx(&data, 1000);

            _clean {
                free(buf);
            }
        }

        printf("123\n");

        _clean {
            mutex_give(&lock_lcd);
        }
    }
}

void spi_tx(uint8_t data, uint32_t size){
    // 获取 spi 锁
    _await mutex_take(&lock_spi);

    // spi 发送...
    spi_dma_send(data, size);
    _await wait_topic(&spi_tx_over, -1);

    // 释放 spi 锁
    _clean {
        spi_tx_stop(); // 停止 spi 发送
        mutex_give(&lock_spi);
    }
}
```

这个 task 例程就是先获取 lcd 显示屏 锁，然后申请一块显存进行绘制，绘制完后异步 spi 发送刷屏，spi 函数内部会获取 spi 锁，成功后使用 dma 发送，通过等待 spi 传输完成事件来异步等待发送完成，而后释放锁。

**_clean** 中的内容会正常顺序执行，被括起来也和一般代码一样。 

当任务被外部终止，此时会由内而外跳跃执行 **_clean** 中的代码，例如此时正在 spi_tx 内部，异步等待 wait_topic，外部调用终止程序 api，此时会暂停 spi_tx 协程，并且检查出让点同层级的 _clean 是否存在，存在则跳入执行，执行完后跳到函数外层下面的 _clean，这里 spi_tx 外层已经没有额外的 _clean 了，则找到它的父协程也就是 task_xxx 的同层级的 _clean，这里是 free，调用完 free 后不会打印 123，而是会跳入下面的 mutex_give。

相当于把析构函数串行写在函数体内。不需要额外的状态机，只需在原有的清理操作外添加一层 _clean 包围，并且必要时用大括号确定作用域。

```c
// _clean 翻译逻辑

// 标签后缀为 层_序号
lable_clean_1_1:
if(1){
    // 用户自定义 clean 内容
    xxx();
    if(__is_clean_mode) goto lable_clean_下一个clean层号_下个clean序号;
}
```

层号与序号均为 1 起。
跳转的下一个 clean 层号必须是大于等于当前 clean 层号，如果同层，那么下个 clean 序号必须大于当前序号。

对于前面的显示屏例子，相关部分大概可以翻译为如下：

```c
void task_xxx(struct coro_stu *co){

    // 增加判断是否外部要求进入清理模式
    if(co->clean & 0x8000){
        switch(co->clean){
            case (0x8000 | (2 << 8) | 1): goto lable_clean_2_1;
            case (0x8000 | (3 << 8) | 1): goto lable_clean_3_1;
            default: goto lable_step_return;
        }
    }

    // 一般的步骤跳转
    switch(co->step){
        case 1: goto lable_step_1;
        case 2: goto lable_step_2;
        // ...
    }

    _await xxx();

    {   // 大括号确定锁作用域，避免和前面的代码同级别，
        // 前面锁还没申请，不能进这里的 _clean
        // ！作用域起始处标记当前 clean 序号
        co->clean = (2 << 8) | 1; // 第 2 层第 1 个

        // 获取显示屏锁
        _await mutex_take(&lock_lcd);

        buf = malloc(123);
        if(buf != NULL){
            // ！作用域起始处标记当前 clean 序号
            co->clean = (3 << 8) | 1; // 第 3 层第 1 个
            
            // 总之就是绘制显存
            memset(buf, 0xff, 123);

            _await spi_tx(&data, 1000);

            // clean 展开
            lable_clean_3_1:
            if(1){
                free(buf);
                // 最高位作为 clean 模式判断标志
                if(co->clean & 0x8000) goto lable_clean_2_1;
            }
        }

        printf("123\n");

        // clean 展开
        lable_clean_3_1:
        if(1){
            mutex_give(&lock_lcd);
            // 最后一个 clean，不生成跳转
        }
    }
}

void spi_tx(uint8_t data, uint32_t size){

    // 增加判断是否外部要求进入清理模式
    if(co->clean & 0x8000){
        switch(co->clean){
            case (0x8000 | (1 << 8) | 1): goto lable_clean_1_1;
            default: goto lable_step_return;
        }
    }

    // 一般的步骤跳转
    switch(co->step){
        case 1: goto lable_step_1;
        case 2: goto lable_step_2;
        // ...
    }

    // ！作用域起始处标记当前 clean 序号
    co->clean = (1 << 8) | 1; // 第 1 层第 1 个

    // 获取 spi 锁
    _await mutex_take(&lock_spi);

    // spi 发送...
    spi_dma_send(data, size);
    _await wait_topic(&spi_tx_over, -1);

    // 释放 spi 锁
    // clean 展开
    lable_clean_1_1:
    if(1){
        spi_tx_stop(); // 停止 spi 发送
        mutex_give(&lock_spi);
        // 最后一个 clean，不生成跳转
    }
}
```


### 互斥锁递归

目前互斥锁暂不支持递归，感觉实现起来应该不难，额外性能开销不大，只需要多加几个字节存储状态
