#include "main.h"

#include "ltx.h"

#include "ctx.h"
#include "ctx_mutex.h"

#include "main.c.coro.h"

struct ltx_Topic_stu topic_data_send_ok;
struct ctx_mutex_stu mutex_bus;

// 子协程样例
_async void data_send(uint8_t data, TickType_t timeout){

    uint8_t flag_is_timeout = _await ctx_mutex_take(&mutex_bus, 1000);

    if(!flag_is_timeout){
        _scope {
            printf("start dma send...\n");
            // 假装这里是 dma 发送并等待发送完成事件
            _await wait_topic(&topic_data_send_ok, timeout);
        } _clean {
            // 发送完成，关闭总线，释放互斥锁
            // send_stop();
            printf("data send over\n");
            ctx_mutex_give(&mutex_bus); // clean 中不能使用异步操作，所以这里不用 _await 调用 give
        }
        // 因为前面释放锁没有使用 _await 出让
        // 所以这里用 yield 短暂出让，让调度器能尽快处理其它等待锁的任务，效果和使用 _await 调用一致
        _yield();
        // 也可以不调用，只是能让其他等待锁的任务尽快执行而已
    }
}

// 会被销毁的任务
_async void task_normal(int task_id){
    
    printf("Task %d start\n", task_id);

    // 1、申请资源
    printf("Task %d create res a\n", task_id);

    _scope {
        // 2、使用资源
        printf("Task %d use res a\n", task_id);
        _await delay_ticks(1000);
    } _clean {
        // 3、释放资源
        printf("Task %d clean res a\n", task_id);
    }

    // 1、申请资源
    printf("Task %d create res b\n", task_id);

    _scope {
        // 2、使用资源
        printf("Task %d use res b\n", task_id);
        _await delay_ticks(1000);

        printf("Task %d create res c\n", task_id);
        _scope {
            printf("Task %d use res c\n", task_id);
            _await data_send(0xff, 1000);

        } _clean {
            printf("Task %d clean res c\n", task_id);
        }
    } _clean {
        // 3、释放资源
        printf("Task %d clean res b\n", task_id);
    }

    printf("Task %d over\n", task_id);
}

// task1 动态创建
struct coro_stu *task1_obj_ptr;
// task2 静态创建
_co_static_obj(task2_obj, task_normal);
// task3 动态创建
struct coro_stu *task3_obj_ptr;

// 任务销毁者
_async void task_destoryer(void){
    
    // 启动任务 1
    task1_obj_ptr = _start_async(NULL, task_normal, 1); // task1 动态创建
    // 任务 1 不销毁，用于查看完整流程

    // 4 秒后启动任务 2
    _await delay_ticks(4000);
    task1_obj_ptr = NULL;
    _start_async(&task2_obj, task_normal, 2); // task2 静态创建
    // 在 task2 进入第一个 scope 的时候 kill，观察是否会额外执行后续无关 clean
    _await delay_ticks(500);
    printf("===kill task2===\n");
    // 需要先暂停再 kill
    ctx_coro_pause(&task2_obj);
    ctx_coro_destroy(&task2_obj);
    _yield();

    // 启动任务 3
    task3_obj_ptr = _start_async(NULL, task_normal, 3); // task3 动态创建
    // 过 2.5 秒后销毁任务 3
    _await delay_ticks(2500);
    // 此时 task3 还持有互斥锁
    printf("  peek mutex: %d\n", mutex_bus.flag_is_locked);
    printf("===kill task3===\n");
    // 需要先暂停再 kill
    ctx_coro_pause(task3_obj_ptr);
    ctx_coro_destroy(task3_obj_ptr);
    task3_obj_ptr = NULL;
    // 观察 clean 后 mutex 是否被释放
    printf("  peek mutex: %d\n", mutex_bus.flag_is_locked);
}

// ---------- 主线程（调度器 + 任务执行） ----------
int main(void) {
    // 初始化临界区
    InitializeCriticalSection(&__g_spin_lock);

    // 初始化内存池
    ctx_mem_pool_init();

    // 启动异步函数

    // 任务管理者
    _start_async(NULL, task_destoryer);

    // 运行调度器
    ltx_Sys_scheduler(0);
    // 后续代码不会被执行

    while(1);

    DeleteCriticalSection(&__g_spin_lock);
    return 0;
}

#include "main.c.coro"
