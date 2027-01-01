/**
 * @file ctx_test_runtime.c
 * @brief Deterministic single-threaded scheduler + memory pools for
 *        ctx_test_runtime.h. See that header for scope and limitations.
 */
#include "ctx_test_runtime.h"

#ifndef CTX_TEST_MAX_TASKS
#define CTX_TEST_MAX_TASKS 64
#endif
#ifndef CTX_TEST_READY_CAPACITY
#define CTX_TEST_READY_CAPACITY 128
#endif

/* Frame blocks are padded to 8 bytes so returned pointers are suitably aligned
 * for any struct generated code may place in a coroutine frame. */
#define CTX_TEST_DATA_STRIDE (((CO_MAX_PRVDATA_SIZE + 7u) / 8u) * 8u)

enum rt_state {
    RT_STATE_FREE = 0,
    RT_STATE_IDLE,           /* allocated/registered, waiting for wake or child */
    RT_STATE_READY,          /* present in the ready queue */
    RT_STATE_RUNNING,        /* callback currently executing */
    RT_STATE_TIMER_DELAY,    /* delayed until deadline */
    RT_STATE_TIMER_WAKE,     /* ctx_coro_wake(co, ticks > 0) */
    RT_STATE_TIMER_TOPIC,    /* waiting on topic with a timeout */
    RT_STATE_WAIT_TOPIC,     /* waiting on topic without a timeout */
    RT_STATE_PAUSED,
    RT_STATE_DESTROYING      /* removed from scheduling, cleanup in progress */
};

struct rt_task {
    struct coro_stu *co;
    uint8_t used;
    uint8_t state;
    uint8_t timer_active;
    uint8_t reserved;
    TickType_t deadline;
    struct ltx_Topic_stu *wait_topic;
};

static struct rt_task g_tasks[CTX_TEST_MAX_TASKS];
static struct coro_stu *g_ready[CTX_TEST_READY_CAPACITY];
static uint32_t g_ready_head;
static uint32_t g_ready_tail;
static uint32_t g_ready_count;

static struct coro_stu *g_current;
static TickType_t g_now;
static uint32_t g_steps;

/* Object and frame pools. Simple first-free-block allocation is deterministic
 * and avoids intrusive free-list stores in unaligned byte storage. */
static union {
    struct coro_stu co;
    uint64_t align;
} g_obj_pool[CO_MAX_POOL_COUNT];

static union {
    uint8_t bytes[CTX_TEST_DATA_STRIDE];
    uint64_t align;
} g_data_pool[CO_MAX_POOL_COUNT];

static uint8_t g_obj_used[CO_MAX_POOL_COUNT];
static uint8_t g_data_used[CO_MAX_POOL_COUNT];

static uint32_t g_alloc_obj;
static uint32_t g_free_obj;
static uint32_t g_alloc_data;
static uint32_t g_free_data;
static uint32_t g_run_out;
static uint32_t g_errors;

/* Poison stack bytes that the next callback will reuse. The indirect call via
 * a volatile function pointer keeps this in a separate frame at -O2 (a plain
 * static helper could be inlined into ctx_test_run, leaving the poisoned
 * buffer above the callback's stack pointer where it could not overlap the
 * callback's locals). */
#if CTX_TEST_STACK_CLOBBER_BYTES > 0
static void rt_clobber_stack(void)
{
    volatile unsigned char junk[CTX_TEST_STACK_CLOBBER_BYTES];
    size_t i;
    for (i = 0; i < sizeof(junk); i++) {
        junk[i] = 0xA5u;
    }
}

static void (*volatile g_clobber_stack)(void) = rt_clobber_stack;
#endif

/* ------------------------------------------------------------------------- */
/* Internal helpers                                                           */
/* ------------------------------------------------------------------------- */

static struct rt_task *rt_find(struct coro_stu *co)
{
    uint32_t i;
    if (co == NULL) {
        return NULL;
    }
    for (i = 0; i < CTX_TEST_MAX_TASKS; i++) {
        if (g_tasks[i].used && g_tasks[i].co == co) {
            return &g_tasks[i];
        }
    }
    return NULL;
}

static struct rt_task *rt_get_or_create(struct coro_stu *co)
{
    uint32_t i;
    struct rt_task *t = rt_find(co);
    if (t != NULL) {
        return t;
    }
    for (i = 0; i < CTX_TEST_MAX_TASKS; i++) {
        if (!g_tasks[i].used) {
            g_tasks[i].used = 1;
            g_tasks[i].co = co;
            g_tasks[i].state = RT_STATE_IDLE;
            g_tasks[i].timer_active = 0;
            g_tasks[i].reserved = 0;
            g_tasks[i].deadline = 0;
            g_tasks[i].wait_topic = NULL;
            return &g_tasks[i];
        }
    }
    g_errors++;
    return NULL;
}

static void rt_forget(struct coro_stu *co)
{
    struct rt_task *t = rt_find(co);
    if (t != NULL) {
        t->used = 0;
        t->co = NULL;
        t->state = RT_STATE_FREE;
        t->timer_active = 0;
        t->deadline = 0;
        t->wait_topic = NULL;
    }
}

static void rt_clear_wait(struct rt_task *t)
{
    t->timer_active = 0;
    t->deadline = 0;
    t->wait_topic = NULL;
}

/* Make a task runnable. A callback that wakes itself is allowed while it is
 * still executing (ctx_coro_wake(co, 0) from generated _yield code). */
static void rt_enqueue(struct coro_stu *co, struct rt_task *t)
{
    if (t == NULL || !t->used) {
        return;
    }
    if (t->state == RT_STATE_READY) {
        return;
    }
    if (t->state == RT_STATE_DESTROYING) {
        /* A cleanup callback must not put a task being destroyed back into
         * the scheduler queues. */
        return;
    }
    if (t->state == RT_STATE_RUNNING && co != g_current) {
        g_errors++;
        return;
    }
    if (g_ready_count >= CTX_TEST_READY_CAPACITY) {
        g_errors++;
        return;
    }
    rt_clear_wait(t);
    t->state = RT_STATE_READY;
    g_ready[g_ready_tail] = co;
    g_ready_tail = (g_ready_tail + 1u) % CTX_TEST_READY_CAPACITY;
    g_ready_count++;
}

static struct coro_stu *rt_pop(void)
{
    struct coro_stu *co;
    if (g_ready_count == 0) {
        return NULL;
    }
    co = g_ready[g_ready_head];
    g_ready_head = (g_ready_head + 1u) % CTX_TEST_READY_CAPACITY;
    g_ready_count--;
    return co;
}

/* Physically remove every ready-queue entry for co, preserving FIFO order.
 * Marking the task record alone would be unsafe: after its pool block is freed
 * and reused, a stale pointer could match a new task and dispatch it twice. */
static void rt_ready_remove(struct coro_stu *co)
{
    struct coro_stu *kept[CTX_TEST_READY_CAPACITY];
    uint32_t i;
    uint32_t kept_count = 0;

    if (co == NULL || g_ready_count == 0) {
        return;
    }
    for (i = 0; i < g_ready_count; i++) {
        struct coro_stu *entry = g_ready[(g_ready_head + i) % CTX_TEST_READY_CAPACITY];
        if (entry != co) {
            kept[kept_count++] = entry;
        }
    }
    if (kept_count == g_ready_count) {
        return;
    }
    for (i = 0; i < kept_count; i++) {
        g_ready[i] = kept[i];
    }
    g_ready_head = 0;
    g_ready_tail = kept_count % CTX_TEST_READY_CAPACITY;
    g_ready_count = kept_count;
}

/* Wake all timers that are due at the earliest pending deadline, advancing the
 * virtual tick to that deadline. Returns 1 if there was a timer to advance to. */
static int rt_advance_to_next_timer(void)
{
    uint32_t i;
    int found = 0;
    TickType_t best = 0;

    for (i = 0; i < CTX_TEST_MAX_TASKS; i++) {
        struct rt_task *t = &g_tasks[i];
        if (t->used && t->timer_active) {
            if (!found || (int32_t)(t->deadline - best) < 0) {
                best = t->deadline;
                found = 1;
            }
        }
    }
    if (!found) {
        return 0;
    }

    g_now = best;
    for (i = 0; i < CTX_TEST_MAX_TASKS; i++) {
        struct rt_task *t = &g_tasks[i];
        if (!t->used || !t->timer_active) {
            continue;
        }
        if ((int32_t)(t->deadline - g_now) > 0) {
            continue;
        }
        t->timer_active = 0;
        t->deadline = 0;
        if (t->state == RT_STATE_TIMER_TOPIC) {
            /* Timeout: generated __ctx_customize_retval_wait_topic() turns a
             * non-zero co->something into 1. */
            t->co->something = 1;
            t->co->topic_wait_for = NULL;
            t->wait_topic = NULL;
        }
        rt_enqueue(t->co, t);
    }
    return 1;
}

static int rt_obj_index(const void *ptr, uint32_t *index)
{
    uintptr_t base = (uintptr_t)&g_obj_pool[0];
    uintptr_t p = (uintptr_t)ptr;
    size_t stride = sizeof(g_obj_pool[0]);
    size_t total = sizeof(g_obj_pool);
    if (p < base || p >= base + total) {
        return 0;
    }
    if (((p - base) % stride) != 0) {
        return 0;
    }
    *index = (uint32_t)((p - base) / stride);
    return 1;
}

static int rt_data_index(const void *ptr, uint32_t *index)
{
    uintptr_t base = (uintptr_t)&g_data_pool[0];
    uintptr_t p = (uintptr_t)ptr;
    size_t stride = sizeof(g_data_pool[0]);
    size_t total = sizeof(g_data_pool);
    if (p < base || p >= base + total) {
        return 0;
    }
    if (((p - base) % stride) != 0) {
        return 0;
    }
    *index = (uint32_t)((p - base) / stride);
    return 1;
}

static int rt_is_dynamic_object(const struct coro_stu *co)
{
    uint32_t index;
    return rt_obj_index(co, &index);
}

/* Invoke one actual cleanup callback from ctx_coro_destroy(). Destroy calls
 * this only when the node has active clean low bits (ctx_clean_num & 0x7FFF)
 * and a non-NULL callback, so both skipped and unstarted callbacks contribute
 * nothing to stats.steps. The stack poison runs in a separate frame
 * (g_clobber_stack) just like the scheduler path, so reading a variable that
 * was left on the dead callback stack can be detected. */
static void rt_invoke_cleanup_callback(struct coro_stu *co)
{
    struct coro_stu *saved_current;
    if (co->callback == NULL) {
        /* Uninitialised/partially built object: there is no cleanup code to
         * invoke. Do not count it as an error or as a callback step. */
        return;
    }
    saved_current = g_current;
    g_current = co;
#if CTX_TEST_STACK_CLOBBER_BYTES > 0
    g_clobber_stack();
#endif
    (void)co->callback(co);
    g_steps++;
    g_current = saved_current;
}

/* ------------------------------------------------------------------------- */
/* ctx API                                                                    */
/* ------------------------------------------------------------------------- */

void ctx_coro_init(struct coro_stu *co, uint8_t (*callback)(struct coro_stu *co))
{
    struct rt_task *t;
    if (co == NULL || callback == NULL) {
        g_errors++;
        return;
    }
    co->callback = callback;
    co->topic_wait_for = NULL;
    co->son = NULL;
    co->something = 0;
    co->ctx_clean_num = 0;

    t = rt_get_or_create(co);
    if (t != NULL) {
        rt_clear_wait(t);
        t->state = RT_STATE_IDLE;
    }
}

void ctx_coro_wake(struct coro_stu *co, TickType_t ticks)
{
    struct rt_task *t;
    if (co == NULL) {
        return;
    }
    t = rt_get_or_create(co);
    if (t == NULL) {
        return;
    }
    if (t->state == RT_STATE_DESTROYING) {
        /* Destructors must not restart a task that is being torn down. */
        return;
    }
    rt_clear_wait(t);
    co->topic_wait_for = NULL;

    if (ticks == 0) {
        if (t->state == RT_STATE_READY) {
            return;
        }
        /* Leave RUNNING state alone here: rt_enqueue accepts a self-wake from
         * the current callback. */
        if (t->state != RT_STATE_RUNNING) {
            t->state = RT_STATE_IDLE;
        }
        rt_enqueue(co, t);
    } else {
        t->timer_active = 1;
        t->deadline = g_now + ticks;
        t->state = RT_STATE_TIMER_WAKE;
    }
}

/* Pause a whole effective task chain. The argument may be the root, a child, or
 * an await_static object: the effective leaf is found through reciprocal,
 * tracked son links, then every node up to the effective root is removed from
 * the deterministic ready queue, its timer/topic wait is cleared, and its
 * state becomes RT_STATE_PAUSED. This is the mandatory precondition for
 * ctx_coro_destroy(): destroy itself no longer removes anything from the
 * scheduler.
 *
 * Tracked nodes are paused idempotently. Untracked objects (forgotten static
 * roots/children, never-started callback == NULL objects) have no scheduler
 * state and are skipped; a chain with only untracked nodes is a safe no-op.
 * Pausing the caller's own chain is rejected and counted in errors, as are
 * cycles, overflow and chains already in RT_STATE_DESTROYING. Links are
 * followed only when reciprocal and tracked, exactly like destroy. */
void ctx_coro_pause(struct coro_stu *co)
{
    struct coro_stu *chain[CTX_TEST_MAX_TASKS];
    struct coro_stu *leaf;
    struct coro_stu *node;
    struct coro_stu *up;
    uint32_t count = 0;
    uint32_t i;
    uint32_t traversed = 0;

    if (co == NULL || co->callback == NULL) {
        return;
    }

    leaf = co;
    while (leaf->son != NULL) {
        struct coro_stu *child = leaf->son;
        if (rt_find(child) == NULL || child->father != leaf) {
            break;
        }
        leaf = child;
        traversed++;
        if (traversed >= CTX_TEST_MAX_TASKS) {
            g_errors++;
            return;
        }
    }

    node = leaf;
    while (node != NULL) {
        if (count >= CTX_TEST_MAX_TASKS) {
            g_errors++;
            return;
        }
        for (i = 0; i < count; i++) {
            if (chain[i] == node) {
                g_errors++;
                return;
            }
        }
        if (g_current != NULL && node == g_current) {
            g_errors++;
            return;
        }
        chain[count++] = node;
        up = node->father;
        if (up == NULL) {
            break;
        }
        if (rt_find(up) == NULL || up->son != node) {
            break; /* stale/inconsistent parent link: current node is root */
        }
        node = up;
    }

    /* Pre-scan before mutating anything: never pause a chain being destroyed. */
    for (i = 0; i < count; i++) {
        struct rt_task *t = rt_find(chain[i]);
        if (t != NULL && t->state == RT_STATE_DESTROYING) {
            g_errors++;
            return;
        }
    }

    for (i = 0; i < count; i++) {
        struct rt_task *t = rt_find(chain[i]);
        if (t == NULL) {
            continue; /* untracked object: no scheduler state to pause */
        }
        rt_ready_remove(chain[i]);
        rt_clear_wait(t);
        chain[i]->topic_wait_for = NULL;
        t->state = RT_STATE_PAUSED;
    }
}

void ctx_coro_resume(struct coro_stu *co, TickType_t ticks)
{
    struct coro_stu *leaf = co;
    struct coro_stu *node;
    if (leaf == NULL || leaf->callback == NULL) {
        return;
    }
    while (leaf->son != NULL && rt_find(leaf->son) != NULL &&
           leaf->son->father == leaf) {
        leaf = leaf->son;
    }
    /* Pause marks the whole chain PAUSED; resume wakes the effective leaf and
     * lifts PAUSED from every ancestor so a later child->parent wake is not
     * mistaken for a paused task. Resuming a completed-child transition before
     * the parent resumes remains the pre-existing leaf-only limitation. */
    for (node = leaf; node != NULL; ) {
        struct rt_task *t = rt_find(node);
        if (t != NULL && t->state == RT_STATE_PAUSED) {
            t->state = RT_STATE_IDLE;
        }
        if (node->father == NULL || rt_find(node->father) == NULL ||
            node->father->son != node) {
            break;
        }
        node = node->father;
    }
    ctx_coro_wake(leaf, ticks);
}

/* Destroy an already-paused task chain. The passed pointer may be the root, a
 * child, or an await_static object: the whole effective root<->leaf chain is
 * cleaned leaf->root.
 *
 * Round-3 contract: ctx_coro_pause() owns removing the chain from the scheduler
 * (ready queue, timers, topic waits, state PAUSED). Destroy performs NO
 * scheduling detach. Every tracked node in the effective chain must already be
 * in RT_STATE_PAUSED; otherwise the call is rejected (g_errors++, nothing freed)
 * so tests enforce "pause first, then destroy". Untracked nodes are allowed:
 * a forgotten static object (repeated destroy) has no scheduling state, and a
 * node with clean low bits == 0 simply skips the callback. Never-started
 * objects (callback == NULL) are a safe no-op.
 *
 * Link safety: a son/father link is followed only when the neighbour is a
 * tracked coroutine AND the pointer is reciprocal
 * (parent->son == child && child->father == parent). An invalid link makes the
 * current node the end/root of the effective chain instead of dereferencing
 * stale memory. Links are cleared before frames/objects are released.
 *
 * Cleanup callback rule: a node runs its callback only when
 * (ctx_clean_num & 0x7FFF) != 0 and callback != NULL. Only then is the high bit
 * set and the callback invoked; a zero low field means there is no active
 * cancellable scope, so no high bit is set and no callback runs. steps counts
 * only these actual cleanup callback executions.
 *
 * Known limitations (documented in header/docs):
 *   - destroying the caller's own chain is not supported (it would free the
 *     frame still executing); it is detected and counted in errors;
 *   - the test runtime has no ltx subscriber-callback dispatch, so it cannot
 *     reproduce "destroy another subscriber during the same topic callback";
 *     destroying a peer waiter after a topic wakes tasks is supported. */
void ctx_coro_destroy(struct coro_stu *co)
{
    struct coro_stu *chain[CTX_TEST_MAX_TASKS]; /* leaf -> root */
    struct coro_stu *leaf;
    struct coro_stu *node;
    struct coro_stu *up;
    uint32_t count = 0;
    uint32_t i;
    uint32_t traversed = 0;

    if (co == NULL) {
        return;
    }
    /* Unstarted/uninitialised static object (production ctx does the same):
     * nothing was scheduled and there is no cleanup callback. Safe no-op
     * without mutating its fields or task-table state. */
    if (co->callback == NULL) {
        return;
    }

    /* 1. Follow only reciprocal, tracked son links. An inconsistent or stale
     *    link ends the effective chain at the current node. */
    leaf = co;
    while (leaf->son != NULL) {
        struct coro_stu *child = leaf->son;
        if (rt_find(child) == NULL || child->father != leaf) {
            break;
        }
        leaf = child;
        traversed++;
        if (traversed >= CTX_TEST_MAX_TASKS) {
            g_errors++;
            return;
        }
    }

    /* 2. Collect leaf -> root using only reciprocal, tracked father links; an
     *    inconsistent/stale parent link makes the current node the root.
     *    Cycles and destruction of the caller's own chain are rejected. */
    node = leaf;
    while (node != NULL) {
        if (count >= CTX_TEST_MAX_TASKS) {
            g_errors++;
            return;
        }
        for (i = 0; i < count; i++) {
            if (chain[i] == node) {
                g_errors++;
                return;
            }
        }
        if (g_current != NULL && node == g_current) {
            g_errors++;
            return;
        }
        chain[count++] = node;
        up = node->father;
        if (up == NULL) {
            break;
        }
        if (rt_find(up) == NULL || up->son != node) {
            break; /* stale/inconsistent parent link: current node is root */
        }
        node = up;
    }

    /* Refuse re-entrant destruction of a chain already being torn down. */
    for (i = 0; i < count; i++) {
        struct rt_task *t = rt_find(chain[i]);
        if (t != NULL && t->state == RT_STATE_DESTROYING) {
            g_errors++;
            return;
        }
    }

    /* 3. Every tracked node must have been paused first. READY / RUNNING /
     *    IDLE / timer-waiting nodes make destroy a contract violation: count an
     *    error and release nothing (pause owns the detach). */
    for (i = 0; i < count; i++) {
        struct rt_task *t = rt_find(chain[i]);
        if (t != NULL && t->state != RT_STATE_PAUSED) {
            g_errors++;
            return;
        }
    }

    /* Mark tracked nodes DESTROYING so cleanup callbacks cannot enqueue them.
     * There is deliberately no ready-queue removal, timer disarm or topic
     * unsubscribe here: pause did all of that before destroy was called. */
    for (i = 0; i < count; i++) {
        struct rt_task *t = rt_find(chain[i]);
        if (t != NULL) {
            t->state = RT_STATE_DESTROYING;
        }
    }

    /* 4. leaf -> root: clear the parent/child links, run cleanup only for an
     *    active cleanup state, then release the child frame/object before
     *    invoking its parent. Static/off-pool objects are not physically freed
     *    by ctx_mem_*; rt_forget removes their task-table entry unconditionally.
     *    Root fields are cleared last, after the root cleanup step. */
    for (i = 0; i < count; i++) {
        node = chain[i];
        if (i + 1u < count) {
            struct coro_stu *parent = chain[i + 1u];
            if (parent->son == node) {
                parent->son = NULL;
            }
            node->father = NULL;
            node->son = NULL;
        }
        /* Field cleanup only; unsubscription/queue removal belongs to pause. */
        node->topic_wait_for = NULL;
        if ((node->ctx_clean_num & 0x7FFFu) != 0 && node->callback != NULL) {
            node->ctx_clean_num = (uint16_t)(node->ctx_clean_num | 0x8000u);
            rt_invoke_cleanup_callback(node);
        }

        if (i + 1u < count) {
            ctx_mem_data_free(node->prv_data);
            ctx_mem_free(node);
            rt_forget(node);
        } else {
            node->son = NULL;
            node->father = NULL;
            ctx_mem_data_free(node->prv_data);
            ctx_mem_free(node);
            rt_forget(node);
        }
    }
}

void delay_ticks(TickType_t ticks)
{
    /* Real ctx busy-waits for the platform tick. Outside a coroutine the test
     * runtime simply advances its virtual clock. */
    g_now += ticks;
}

void _co_delay_ticks(struct coro_stu *father, struct coro_stu *co, TickType_t ticks)
{
    /* The generated call is _co_delay_ticks(co, NULL, ticks), where the first
     * argument is always the coroutine that yields. When a child coroutine is
     * started inline from its parent's callback, g_current is still the
     * parent, so prefer father. */
    struct coro_stu *target = (father != NULL) ? father : g_current;
    (void)co;
    if (target == NULL) {
        delay_ticks(ticks);
        return;
    }
    ctx_coro_wake(target, ticks);
}

uint8_t wait_topic(struct ltx_Topic_stu *topic, TickType_t time_out)
{
    /* Real ctx's synchronous placeholder always reports timeout; generated
     * async code never calls this function. */
    (void)topic;
    (void)time_out;
    return 1;
}

void _co_wait_topic(struct coro_stu *father, struct coro_stu *co,
                    struct ltx_Topic_stu *topic, TickType_t time_out)
{
    struct coro_stu *target = (father != NULL) ? father : g_current;
    struct rt_task *t;
    (void)co;
    if (target == NULL) {
        return;
    }
    target->topic_wait_for = topic;
    target->something = 0;

    t = rt_get_or_create(target);
    if (t == NULL) {
        return;
    }
    rt_clear_wait(t);
    t->wait_topic = topic;

    if (time_out == 0 || time_out == LTX_INFINITE_TICK) {
        /* time_out == 0 is "maximum timeout" in ctx; treated as no timeout in
         * this deterministic runtime. */
        t->timer_active = 0;
        t->state = RT_STATE_WAIT_TOPIC;
    } else {
        t->timer_active = 1;
        t->deadline = g_now + time_out;
        t->state = RT_STATE_TIMER_TOPIC;
    }
}

void ltx_Topic_publish(struct ltx_Topic_stu *topic)
{
    uint32_t i;
    if (topic == NULL) {
        return;
    }
    for (i = 0; i < CTX_TEST_MAX_TASKS; i++) {
        struct rt_task *t = &g_tasks[i];
        if (!t->used) {
            continue;
        }
        if ((t->state == RT_STATE_WAIT_TOPIC || t->state == RT_STATE_TIMER_TOPIC) &&
            t->wait_topic == topic) {
            t->timer_active = 0;
            t->deadline = 0;
            t->wait_topic = NULL;
            t->co->topic_wait_for = NULL;
            t->co->something = 0;
            /* rt_enqueue() moves the task to READY and clears wait fields. */
            t->state = RT_STATE_IDLE;
            rt_enqueue(t->co, t);
        }
    }
}

void ltx_Topic_publish_high_priority(struct ltx_Topic_stu *topic)
{
    /* The test runtime does not model event priority; behave like publish. */
    ltx_Topic_publish(topic);
}

uint8_t _co_alarm_cb(void *param)
{
    struct coro_stu *co = (struct coro_stu *)((char *)param - offsetof(struct coro_stu, subscriber_alarm));
    if (co->topic_wait_for != NULL) {
        co->topic_wait_for = NULL;
        co->something = 1;
    }
    ctx_coro_wake(co, 0);
    return 0;
}

uint8_t _co_subscriber_cb(void *param)
{
    struct coro_stu *co = (struct coro_stu *)((char *)param - offsetof(struct coro_stu, subscriber_topic));
    co->topic_wait_for = NULL;
    co->something = 0;
    ctx_coro_wake(co, 0);
    return 0;
}

/* ------------------------------------------------------------------------- */
/* Memory pools                                                               */
/* ------------------------------------------------------------------------- */

void ctx_mem_pool_init(void)
{
    uint32_t i;
    for (i = 0; i < CO_MAX_POOL_COUNT; i++) {
        g_obj_used[i] = 0;
        g_data_used[i] = 0;
    }
}

void *ctx_mem_alloc(uint32_t size)
{
    uint32_t i;
    (void)size; /* default ctx pool ignores size */
    for (i = 0; i < CO_MAX_POOL_COUNT; i++) {
        if (!g_obj_used[i]) {
            g_obj_used[i] = 1;
            g_alloc_obj++;
            return &g_obj_pool[i].co;
        }
    }
    return ctx_mem_run_out(size);
}

void *ctx_mem_data_alloc(uint32_t size)
{
    uint32_t i;
    if (size > CO_MAX_PRVDATA_SIZE) {
        return ctx_mem_run_out(size);
    }
    for (i = 0; i < CO_MAX_POOL_COUNT; i++) {
        if (!g_data_used[i]) {
            g_data_used[i] = 1;
            g_alloc_data++;
            return g_data_pool[i].bytes;
        }
    }
    return ctx_mem_run_out(size);
}

void ctx_mem_free(void *ptr)
{
    uint32_t index;
    if (ptr == NULL) {
        return;
    }
    if (!rt_obj_index(ptr, &index)) {
        /* Static objects or foreign pointers: real ctx ignores them too. */
        return;
    }
    if (!g_obj_used[index]) {
        g_errors++;
        return;
    }
    g_obj_used[index] = 0;
    g_free_obj++;
    rt_forget((struct coro_stu *)ptr);
}

void ctx_mem_data_free(void *ptr)
{
    uint32_t index;
    if (ptr == NULL) {
        return;
    }
    if (!rt_data_index(ptr, &index)) {
        return;
    }
    if (!g_data_used[index]) {
        g_errors++;
        return;
    }
    g_data_used[index] = 0;
    g_free_data++;
}

void *ctx_mem_run_out(uint32_t size)
{
    /* Real ctx spins forever here. Deterministic tests need an observable
     * failure instead, so return NULL and count it. Generated wrappers already
     * handle NULL from ctx_mem_alloc()/ctx_mem_data_alloc(). */
    (void)size;
    g_run_out++;
    return NULL;
}

/* ------------------------------------------------------------------------- */
/* Test driver                                                                */
/* ------------------------------------------------------------------------- */

void ctx_test_reset(void)
{
    uint32_t i;
    for (i = 0; i < CTX_TEST_MAX_TASKS; i++) {
        g_tasks[i].co = NULL;
        g_tasks[i].used = 0;
        g_tasks[i].state = RT_STATE_FREE;
        g_tasks[i].timer_active = 0;
        g_tasks[i].reserved = 0;
        g_tasks[i].deadline = 0;
        g_tasks[i].wait_topic = NULL;
    }
    for (i = 0; i < CTX_TEST_READY_CAPACITY; i++) {
        g_ready[i] = NULL;
    }
    for (i = 0; i < CO_MAX_POOL_COUNT; i++) {
        g_obj_used[i] = 0;
        g_data_used[i] = 0;
    }
    g_ready_head = 0;
    g_ready_tail = 0;
    g_ready_count = 0;
    g_current = NULL;
    g_now = 0;
    g_steps = 0;
    g_alloc_obj = 0;
    g_free_obj = 0;
    g_alloc_data = 0;
    g_free_data = 0;
    g_run_out = 0;
    g_errors = 0;
}

TickType_t ctx_test_tick(void)
{
    return g_now;
}

uint16_t ctx_test_coro_clean_num(const struct coro_stu *co)
{
    return (co != NULL) ? co->ctx_clean_num : 0;
}

uint32_t ctx_test_ready_count(void)
{
    return g_ready_count;
}

int ctx_test_run(uint32_t max_steps)
{
    for (;;) {
        if (g_ready_count > 0) {
            struct coro_stu *co;
            struct rt_task *t;
            if (g_steps >= max_steps) {
                return 1;
            }
            co = rt_pop();
            if (co == NULL) {
                continue;
            }
            t = rt_find(co);
            if (t == NULL || t->state != RT_STATE_READY) {
                /* Stale queue entry left by a task that was re-timed or paused. */
                continue;
            }
            t->state = RT_STATE_RUNNING;
            g_current = co;
#if CTX_TEST_STACK_CLOBBER_BYTES > 0
            /* Re-poison the stack region the callback is about to use. A
             * correct translation keeps all cross-suspend state in the frame
             * (co->prv_data), so this cannot affect it. */
            g_clobber_stack();
#endif
            (void)co->callback(co);
            g_current = NULL;

            /* If the callback neither yielded, delayed, nor freed itself, it is
             * waiting for a child/event to wake it (or is a static done task). */
            t = rt_find(co);
            if (t != NULL && t->state == RT_STATE_RUNNING) {
                t->state = RT_STATE_IDLE;
            }
            g_steps++;
            continue;
        }

        if (rt_advance_to_next_timer()) {
            continue;
        }
        break;
    }
    return 0;
}

struct ctx_test_stats ctx_test_get_stats(void)
{
    struct ctx_test_stats s;
    uint32_t i;
    uint32_t live_dynamic = 0;
    uint32_t live_data = 0;
    uint32_t live_static = 0;
    uint32_t waiting_topics = 0;

    for (i = 0; i < CO_MAX_POOL_COUNT; i++) {
        if (g_obj_used[i]) {
            live_dynamic++;
        }
        if (g_data_used[i]) {
            live_data++;
        }
    }
    for (i = 0; i < CTX_TEST_MAX_TASKS; i++) {
        struct rt_task *t = &g_tasks[i];
        if (!t->used) {
            continue;
        }
        if (!rt_is_dynamic_object(t->co)) {
            live_static++;
        }
        if (t->state == RT_STATE_WAIT_TOPIC || t->state == RT_STATE_TIMER_TOPIC) {
            waiting_topics++;
        }
    }

    s.now = g_now;
    s.steps = g_steps;
    s.alloc_obj = g_alloc_obj;
    s.free_obj = g_free_obj;
    s.alloc_data = g_alloc_data;
    s.free_data = g_free_data;
    s.live_dynamic = live_dynamic;
    s.live_static = live_static;
    s.waiting_topics = waiting_topics;
    s.run_out = g_run_out;
    s.errors = g_errors;
    (void)live_data;
    return s;
}
