#ifndef CTX_CO_MAIN_C_CORO_H_
#define CTX_CO_MAIN_C_CORO_H_

// Auto-generated private data structures for async coroutines

struct _coval_data_send {
    // 参数
    uint8_t data;
    TickType_t timeout;

    // 需要持久化的局部变量
    // (无)

    // 返回值
    int _coretval_;
};

struct coro_stu* _co_data_send(struct coro_stu *father, struct coro_stu *co, uint8_t data, TickType_t timeout);

struct _coval_task_normal {
    // 参数
    int task_id;

    // 需要持久化的局部变量
    // (无)

    // 返回值
    int _coretval_;
};

struct coro_stu* _co_task_normal(struct coro_stu *father, struct coro_stu *co, int task_id);

struct _coval_task_destoryer {
    // 参数
    // (无)

    // 需要持久化的局部变量
    // (无)

    // 返回值
    int _coretval_;
};

struct coro_stu* _co_task_destoryer(struct coro_stu *father, struct coro_stu *co);

#endif // CTX_CO_MAIN_C_CORO_H_
