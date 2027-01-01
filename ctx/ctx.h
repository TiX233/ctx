/**
 * @file ctx.h
 * @author realTiX
 * @brief c 无栈协程管理器，需要搭配 co_trans.py 做源到源翻译使用，目前暂时与 ltx 调度器紧耦合
 * @version 2.0
 * @date 2026-06-28 (0.1, 初步完成设计)
 *       2026-06-29 (0.2, 补充内存分配的判断；修复 delay 用错对象的 bug)
 *       2026-06-30 (0.3, 启动调度器管理的协程可以动态创建了；增加对整条异步任务链的启停管理)
 *       2026-07-07 (0.4, 将指针变量由 uint32_t 改为 uintptr_t 兼容 64 位设备)
 *       2026-07-30 (0.5, 闹钟回调增加超时返回值置零操作，提高拓展性)
 *       2026-08-14 (0.6, 增加内存耗尽钩子函数)
 *       2026-08-31 (0.7, 增加手动声明变量生命周期的关键字)
 * 
 *       2026-09-05 (0.8, 增加 __ctx_customize 宏拉满内置组件性能，且用于适配 ltx V4 多核。一定要使用 V0.9 及以上版本的翻译脚本！)
 *       2026-09-07 (0.9, 完成多核下暂停与恢复任务的 api，需要 V0.10 及以上版本的翻译脚本；修复 sub 回调没有清除 topic_wait_for 的 bug)
 *       2026-09-08 (0.10, 配合 ltx 增加多核下启动调度信号置于临界区外以及 tickless 适配)
 *       2026-09-08 (0.11, 修复多核下额外的持有自旋锁导致死锁)
 *       2026-09-10 (0.12, 适配 ltx 删除话题标志位)
 * 
 *       2027-01-01 (2.0, 新增 scope clean 关键字，用于任务安全取消资源清理；
 *                          增加任务销毁 api)
 * 
 * @copyright Copyright (c) 2026-2027, realTiX
 * @license Apache-2.0
 *
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __CTX_H__
#define __CTX_H__

#include "ctx_config.h"

// 异步关键字
#define _async
#define _await
#define _yield()

// 已经静态创建好了 co 对象的话可以使用这个进行静态 await
#define _await_static(obj_ptr)

// 资源析构关键字，成对使用
#define _scope      do
#define _clean      while(0);

// 用于手动标记变量生命周期的关键字
// co_trans.py 会用 CFG 活跃性与地址逃逸分析自动判断变量是否提升到协程帧
// _var_frame 强制提升；_var_local 强制留栈，但翻译器仍会校验其确实不跨挂起/不地址逃逸，
// 校验失败会报错而不是生成不安全的代码。详见 docs/翻译脚本安全与验证.md
#define _var_frame
#define _var_local

// 静态创建对象结构体与私有数据结构体的宏，不需要转译脚本参与，会自动创建如下内容：
// 一个 struct _coval_obj _prvdata_obj = {xxx}; 的全局变量
// 一个 struct coro_stu obj = {xxx}; 的全局变量，内部的 prv_data 指针会指向 _prvdata_obj
#define _co_static_obj(obj, func)           struct _coval_##func _prvdata_##obj;struct coro_stu obj = {.prv_data = &_prvdata_##obj}

// 非 _async 函数启动 _async 函数需要使用此宏，或者 _async 函数启动一个与自己无关的任务
// obj_ptr 传入 NULL 表示动态创建，执行完毕后会自动释放
// 使用 co_trans.py（或 V0.6 及以上版本的 coro_translater.py）作为翻译脚本时，
// 该宏可以获取返回值，也就是 co 对象指针，便于操作动态创建的对象
#define _start_async(obj_ptr, func, ...)    _co_##func(NULL, obj_ptr, ##__VA_ARGS__)


// 协程对象
// 也许应该叫协程控制块（CCB 说是
struct coro_stu {
    uint16_t step;
    uint16_t ctx_clean_num;
    #if (ltx_cfg_CORE_NUM > 1)
    uint32_t flag_is_paused;                                // 多核下任务可能在运行期间被其它任务暂停，然后又被自己恢复，所以增加标志位
    #endif
    uintptr_t something;                                    // 总之就是提高拓展性用的

    uint8_t (*callback)(struct coro_stu *co);               // 自定义回调

    struct coro_stu *father;
    struct coro_stu *son;

    // 感觉这些东西都该丢到协程帧里面根据实际情况判断是否需要创建
    struct ltx_Topic_stu *topic_wait_for;                   // 某一步骤所等待事件的话题指针
    struct ltx_Topic_subscriber_stu subscriber_topic;       // 管理协程等待事件的订阅者
    struct ltx_Alarm_stu alarm_next_run;                    // 管理协程下次运行/超时时间的闹钟
    struct ltx_Topic_subscriber_stu subscriber_alarm;       // 管理协程闹钟事件的订阅者

    // 似乎更应该叫协程帧
    void *prv_data;                                         // 私有数据，包含参数、需要保存的局部变量以及返回值
};

// 初始化协程
void ctx_coro_init(struct coro_stu *co, uint8_t (*callback)(struct coro_stu *co));
// 直接恢复 某协程 的执行，不关心父子关系，ticks 传入 0 则代表尽快唤醒，不建议用户调用！
void ctx_coro_wake(struct coro_stu *co, TickType_t ticks);

// 暂停 某协程任务链 的执行
void ctx_coro_pause(struct coro_stu *co);
// 恢复 某协程任务链 的执行
void ctx_coro_resume(struct coro_stu *co, TickType_t ticks);
// 销毁 某协程任务链，由内而外逆序调用活动的 _clean 块
// 注意：
//   - 调用前必须先 ctx_coro_pause(co)；
//   - 仅当节点 ctx_clean_num 的低 15 位非 0（有活动可取消 scope）时才进入 callback；
//     无活动 clean 的节点直接摘链释放，不执行业务代码
//   - 多核实现为实验性（编译时会出现 #warning）：调用者必须确保整条链已暂停且
//     所有运行中的 callback 已退出，否则仍可能并发访问被释放对象
//   - co 必须是已启动/初始化过的对象；不能销毁当前正在执行的任务或其父链
//   - 建议传入任务链根句柄；传入活动子句柄会连同父链一起被销毁；销毁后句柄失效
//   - 链上所有任务都应使用支持 _scope/_clean 的翻译器生成；旧翻译产物不会响应取消
//   - 不要在正在派发的话题回调中销毁同一话题的其他订阅者（ltx 派发迭代不支持）
//   - 静态对象不会被内存池释放，只会执行清理并解除任务登记
void ctx_coro_destroy(struct coro_stu *co);

// 预设的 delay 函数实现
void delay_ticks(TickType_t ticks);                                         // *可以使用 _awiat/_await_static 调用
void _co_delay_ticks(struct coro_stu *father, struct coro_stu *co, TickType_t ticks);
#define __ctx_customize_no_free_delay_ticks

// 预设的等待事件话题实现，可设置超时时间，timeout 如果为 0 则以最大计时时间进行等待
// 返回 1 代表等待事件超时
uint8_t wait_topic(struct ltx_Topic_stu *topic, TickType_t time_out);       // *可以使用 _awiat/_await_static 调用
void _co_wait_topic(struct coro_stu *father, struct coro_stu *co, struct ltx_Topic_stu *topic, TickType_t time_out);
#define __ctx_customize_retval_wait_topic(co)   (co->something ? 1 : 0); co->something = 0
#define __ctx_customize_no_free_wait_topic


// 内存相关函数都是弱定义，用户可替换为自己的实现。如果程序中全程没有使用到 _await 而是只使用 _await_static，那么可以不需要以下内容
// (ctx 自带组件即便使用 _await 调用也不会产生动态分配)

// 整个系统运行前调用一次，初始化内存池
void ctx_mem_pool_init(void);
// 默认使用对象池分配，所以 size 参数此时无意义
void* ctx_mem_alloc(uint32_t size);         // 分配协程控制块 CCB，适合使用固定大小内存块
void* ctx_mem_data_alloc(uint32_t size);    // 分配协程帧，也就是局部变量，默认是固定大小内存块，其实比较适合 malloc 分配不定大小，但是没这个快

void ctx_mem_free(void *ptr);
void ctx_mem_data_free(void *ptr);

// 内存耗尽会调用此函数，用户可在这里处理异常
void* ctx_mem_run_out(uint32_t size);


// 其它
uint8_t _co_alarm_cb(void *param);
uint8_t _co_subscriber_cb(void *param);

#endif // __CTX_H__
