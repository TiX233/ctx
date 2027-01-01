// 新版（V2）与旧版（V1）的区别：
//      1、业务上兼容旧版，也就是基本不需要修改业务代码
//      2、减少了一层函数调用，减少了不必要的重复传参，提高运行效率
//      3、_start_async 宏现在可以获取返回值（struct coro_stu*）了，也就是动态创建的任务可以获取到句柄，便于业务控制
// 
// V2.1 更新内容：2026年9月6日
//      增加用户自定义返回值宏(__ctx_customize_retval_被调用函数名)。用于在不大改 ctx 以及不增加额外开销的情况下适配 ltx V4 多核支持
//      增加用户自定义 _await 后是否释放子对象内存宏(__ctx_customize_no_free_被调用函数名)。用于拉满内置组件性能，不建议用户使用
//      适配 ltx v4 回调返回值
//
// V2.2 更新内容：2026年9月7日
//      增加多核下暂停/恢复任务标志位
//
// V2.3 更新内容：2027年1月1日
//      增加 _scope { ... } _clean { ... } 任务安全取消翻译
//      运行时字段为 co->ctx_clean_num（不是 co->clean）
//      仅 has_suspend=true 的 scope 参与取消状态机；标签为 _ctxgen_clean_<函数名>_<路径>
//      支持 return / 跨 scope break、continue / 离开 scope 的 goto 的 finally 清理
//      无任何 has_suspend scope 的函数不再生成 clean 头部（无 if(high){ return 0; }、无 switch），
//        生成器不再在 callback 中引用/写入 ctx_clean_num（用户代码读取公开字段不受影响）；
//        有 has_suspend scope 的函数保持 high-bit switch 前缀
//      callback 正常结束不再生成有效 co->ctx_clean_num = 0;，改为注释行（与 step=0 复位注释同风格）；
//        wrapper 仍初始化 co->ctx_clean_num = 0；scope 正常出口/早退内联清理的复位逻辑不变
//      详细规则、限制与设计讨论见 docs/任务安全取消_实现说明.md
//
// clean 规则摘要：
//      _scope { ... } _clean { ... } 必须成对带花括号，且不能直接作为 if/else/while/do/for/switch 的无花括号子语句；
//      只有 body 子树含挂起（has_suspend）的 scope 写 ctx_clean_num、生成 clean label/prologue case/末尾分支；
//      无挂起 scope 仍正常生成并执行 clean，但不参与取消状态机；
//      函数内没有任何 has_suspend scope 时完全不生成 clean 头部（生成器不引用/写入 ctx_clean_num，用户可读公开字段）；
//      callback 正常结束只保留注释 // co->ctx_clean_num = 0; // 复位清理状态，wrapper 仍初始化 0；
//      _clean 必须同步：禁止 _await/_yield/_async、嵌套 scope/clean、return/goto/用户标签/static/extern/_var_*、越界 break/continue；
//      本地 if/循环/switch（含自己的 case/default）允许；
//      可取消 scope 的 clean 引用的入口可见局部强制提升；被 clean 引用的 _var_local 报 E3007；带初始化器的数组强制提升报 E3011；
//      clean 看到的是挂起时的值；异步获取资源到进入 _scope 之间的 ready 取消窗口见实现说明第 4 节。


// _async 函数样例：

_async 返回类型 函数名(函数参数...){
    业务代码();
    _await 业务函数(参数...);
    _yield();
    float data  = _await_static(&obj) 业务函数2(参数...);

    return xxx;
}

// 翻译后模板
/**
 * 识别到 _async 关键字
 * 函数名称: xxx
 * 返回类型: xxx
 * 起始行号: 
 * 终止行号:
 * 
 * 参数: type1 xxx1
 *       type2 xxx2
 *       ....
 * 
 * 需要提升生命周期的局部变量: 
 *      typex xxx
 *      ...
 * 
 * 出让点行号:
 *      12, 16, ...
 * 
 * 局部变量生命周期:
 *      type5 name1: 生命周期=(起始行号, 终止行号], 是否跨越出让点=True/False
 *      ...
 */
struct _coval_函数名 {
    // 参数
    函数参数...

    // 局部变量，对于作用域没有跨域挂起点（_await、_await_static和_yield关键字）的局部变量不需要提升，static 变量不需要提升
    // 生命周期以行号起止左开右闭进行判断，如果最后出现在循环体则以循环体末尾行号作为自己的终止行号
    // 用户手动标注 _var_frame 的变量则必须提升生命周期，标注 _var_local 的变量则必须不提升生命周期
    局部变量...

    // 返回值，如果该函数是 void 返回，则使用一个 int 变量占位，名称固定为 _coretval_
    返回类型 _coretval_;
};


/* 
内部块不允许重名局部变量！例如：
void xxx(void){
    int a = 1;
    {
        int a = 9;
        printf("aa: %d\n", a);
    }

    printf("a: %d\n", a);
}
这种写法在 c 语言是合规的，但是我   **不允许**   出现这种情况
你 为什么 要使用 相同的名字？平常来讲这也会导致业务代码比较混乱
总之我的翻译器不会帮你擦屁股，它们会都翻译成同一个变量，翻译结果大概如下：
    _prv_data->a = 1;
    {
        _prv_data->a = 9;
        printf("aa: %d\n", _prv_data->a);
    }
    printf("a: %d\n", _prv_data->a);

也就是你的代码会出 bug，这是你应得的
*/

/* 函数参数与部分局部变量（作用域跨越出让点的，非static的）都需要替换为 _prv_data->局部变量... 的形式，有类型的要去除类型，例如 int a = 1; 替换为 _prv_data->a = 1; */
// 调度器回调，也就是翻译后的状态机代码
uint8_t _cocb_函数名(struct coro_stu *co){
    struct _coval_函数名 *_prv_data = (struct _coval_函数名 *)co->prv_data;

    // 仅当函数至少有一个 has_suspend=true 的 scope 时生成以下 clean 取消前缀（位于 step switch 之前）；
    // 无 has_suspend scope 的函数（无 scope 或仅无挂起 scope）完全不生成 clean 头部：
    // 既无下面的 if/switch，也无 if(co->ctx_clean_num & 0x8000){ return 0; }；
    // 生成器不在 callback 中经 co 访问 ctx_clean_num（用户代码读取公开字段不受影响）。
    if(co->ctx_clean_num & 0x8000){ // 外界要求清理（仅 cancellable 函数生成）
        switch(co->ctx_clean_num & 0x7FFF){
            // 翻译脚本按源码先序 id 与嵌套路径生成；仅 has_suspend=true 的 scope 出现
            case 1: goto _ctxgen_clean_函数名_1;
            case 2: goto _ctxgen_clean_函数名_1_1;
            case 3: goto _ctxgen_clean_函数名_1_2;
            case 4: goto _ctxgen_clean_函数名_2;
            case 5: goto _ctxgen_clean_函数名_2_1;
            // 未在 _scope 块内则直接退出
            default: return 0;
        }
    }

    switch(co->step){
        // xxx 由 1 起
        /* BEGIN: 根据实际情况生成跳转标签 */
        case xxx: goto _ctxgen_label_函数名_xxx;
        /* END: 根据实际情况生成跳转标签 */
    }

    /* 以下开始是用户代码，普通代码保持原样，检测到关键字则替换 */

    /* BEGIN: 检测到 _await 关键字，替换 */
    co->step = 下一步骤编号;
    _co_被调用函数名(co, NULL, 被调用函数参数...);
    return 0; // 出让
    // label 必须顶格，便于区分
_ctxgen_label_函数名_下一步骤编号: ;
    /* BEGIN: 如果用户接收返回值，那么生成这部分 */
    #ifndef __ctx_customize_retval_被调用函数名
    用户接收返回值的变量 = ((struct _coval_被调用函数名 *)(co->son->prv_data))->_coretval_;
    #else
    用户接收返回值的变量 = __ctx_customize_retval_被调用函数名(co);
    #endif
    /* END: 如果用户接收返回值，那么生成这部分 */

    if(co->son != NULL) co->son->father = NULL; // 必须在 free/no_free 判断之前清除，避免静态/no-free 子对象留下 stale father
    #ifndef __ctx_customize_no_free_被调用函数名
    // free 子协程对象
    ctx_mem_data_free(co->son->prv_data);
    ctx_mem_free(co->son);
    #endif
    co->son = NULL;
    /* END: 检测到 _await 关键字，替换 */


    /* BEGIN: 检测到 _await_static 关键字，替换 */
    co->step = 下一步骤编号;
    _co_被调用函数名(co, 已静态创建好的对象指针, 被调用函数参数...);
    return 0; // 出让
_ctxgen_label_函数名_下一步骤编号: ;
    /* BEGIN: 如果用户接收返回值，那么生成这部分 */
    #ifndef __ctx_customize_retval_被调用函数名
    用户接收返回值的变量 = ((struct _coval_被调用函数名 *)(co->son->prv_data))->_coretval_;
    #else
    用户接收返回值的变量 = __ctx_customize_retval_被调用函数名(co);
    #endif
    /* END: 如果用户接收返回值，那么生成这部分 */
    if(co->son != NULL) co->son->father = NULL;
    co->son = NULL;
    /* END: 检测到 _await_static 关键字，替换 */

    /* BEGIN: 检测到 _yield 关键字，替换 */
    co->step = 下一步骤编号;
    ctx_coro_wake(co, 0); // 0 代表 0 tick 后唤醒，也就是告诉调度器尽快唤醒
    return 0; // 出让
_ctxgen_label_函数名_下一步骤编号: ;
    /* END: 检测到 _yield 关键字，替换 */

    _scope {
        /* BEGIN: _scope 块起始 */
        // 仅 has_suspend scope 写取消状态；起始处插入 clean 编号
        co->ctx_clean_num = 1;
        /* END: _scope 块起始 */
        
        _scope {
            /* BEGIN: _scope 块起始 */
            // 起始处插入 clean 编号
            co->ctx_clean_num = 2;
            /* END: _scope 块起始 */
            
            用户代码();

        } _clean {
            /* BEGIN: _clean 块起始 */
            // _clean 块起始插入 lable
            _ctxgen_clean_函数名_1_1: ;
            /* END: _clean 块起始 */

            用户代码();

            /* BEGIN: _clean 块结尾 */
            // _clean 块结尾插入 goto
            // 跳到外层 _clean 块
            if(co->ctx_clean_num & 0x8000) goto _ctxgen_clean_函数名_1;
            else co->ctx_clean_num = 1; // 设置为父 _scope 块 clean 编号
            /* END: _clean 块结尾 */
        }

        用户其它代码();

    } _clean {
        /* BEGIN: _clean 块起始 */
        // _clean 块起始插入 lable
        _ctxgen_clean_函数名_1: ;
        /* END: _clean 块起始 */

        用户代码();

        /* BEGIN: _clean 块结尾 */
        // _clean 块结尾插入 goto
        // 跳到外层 _clean 块
        if(co->ctx_clean_num & 0x8000){
            co->ctx_clean_num = 0x8000;
            return 0;
        }
        else co->ctx_clean_num = 0; // 设置为父 _scope 块 clean 编号
        /* END: _clean 块结尾 */
    }

    // 无挂起 scope：不写 ctx_clean_num、无 label/case/high-bit 分支，但正常/早退仍执行 clean。
    // 早退 finally（return / 跨 scope break、continue / 离开 scope 的 goto）先内联被退出
    // scope 的 clean（内→外，独立 { } 包裹）；仅包含 has_suspend scope 的函数再写
    // ctx_clean_num 复位/恢复（非 cancellable 函数状态恒 0，不写冗余状态）。
    // 跨 scope 的 break/continue 因 _scope 宏(do...while(0))会捕获字面 break/continue，
    // 改写为 goto _ctxgen_break_<函数名>_<n> / _ctxgen_continue_<函数名>_<n>（仅被引用时输出）。

    /* 如果本函数是 void 类型：*/
    /* BEGIN: 检测到用户 return，替换 */
    goto _ctxgen_end_函数名;
    /* END: 检测到用户 return，替换 */

    /* 如果本函数是非 void 返回类型：*/
    /* BEGIN: 检测到用户 return xxx; 替换 */
    _prv_data->_coretval_ = xxx;
    goto _ctxgen_end_函数名;
    /* END: 检测到用户 return xxx; 替换 */


    // 在函数最后插入收尾操作
_ctxgen_end_函数名: ;
    // co->ctx_clean_num = 0; // 复位清理状态
    // co->step = 0; // 复位状态机
    if(co->father == NULL){ // 没有父协程则自己 free 自己
        ctx_mem_data_free(co->prv_data);
        ctx_mem_free(co);
        return 1;
    }else {
        // 唤醒父协程
        ctx_coro_wake(co->father, 0); // 0 代表 0 tick 后唤醒
        return 0;
    }
}

// 外界调用 _start_async 宏会转换为调用此函数，用以初始化，该函数相较旧版会返回对象指针，便于操作动态创建的对象
struct coro_stu* _co_函数名(struct coro_stu *father, struct coro_stu *co, 函数参数...){
    struct _coval_函数名 *_prv_data;

    // 如果传进来的对象是空，那么代表外界期望动态创建这个协程的对象
    if(co == NULL){
        // 动态分配
        // co 对象和 私有数据 分开分配，因为 co 的大小是固定的，更适合对象池分配
        co = (struct coro_stu *)ctx_mem_alloc(sizeof(struct coro_stu));
        if(co == NULL){ // 分配失败
            // ctx_mem_alloc 函数内部会发布错误事件，不在这里重复处理
            return NULL;
        }
        co->prv_data = (struct _coval_函数名 *)ctx_mem_data_alloc(sizeof(struct _coval_函数名));
        if(co->prv_data == NULL){ // 分配失败
            // free 对象
            ctx_mem_free(co);
            // ctx_mem_data_alloc 函数内部会发布错误事件，不在这里重复处理
            return NULL;
        }
    }
    _prv_data = (struct _coval_函数名 *)co->prv_data;

    // 初始化协程对象
    co->father = father;
    // if(father != NULL) father->son = co;
    // 配置状态机回调
    ctx_coro_init(co, _cocb_函数名);

    /* BEGIN: 根据实际情况生成不同的初始化参数变量内容 */
    _prv_data->函数参数... = 函数参数...;
    /* END: 根据实际情况生成不同的初始化参数和局部变量内容 */

    // 运行/启动该任务
    co->step = 0;
    co->ctx_clean_num = 0; // wrapper 仍初始化清理状态（callback 正常结束不再写回）
    co->something = 0;
    #if (ltx_cfg_CORE_NUM > 1)
    co->flag_is_paused = 0;
    #endif
    if(father != NULL){
        #if (ltx_cfg_CORE_NUM == 1)
        father->son = co;
        // 如果是 _async 函数使用 _await/_await_static 调用，那么就地运行到出让点，不必等调度器调度，减少调度切换次数
        _cocb_函数名(co);
        #else
        _LTX_CRITICAL_INTO();
        father->son = co;
        // 如果是被另一颗核心暂停，那么不启动子协程。
        if(father->flag_is_paused){
            father->flag_is_paused = 0;
            _LTX_CRITICAL_OUTO();
            return co;
        }
        _LTX_CRITICAL_OUTO();

        _cocb_函数名(co);
        #endif
    }else {
        // 如果是非 _async 函数调用 _start_async 创建异步任务，那么不立即执行内容，而是等调度器调度，利于业务启停控制
        ctx_coro_wake(co, 0); // 0 代表 0 tick 后唤醒，也就是告诉调度器尽快唤醒
    }

    return co;
}
