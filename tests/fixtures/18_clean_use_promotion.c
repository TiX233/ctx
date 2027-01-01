/*
 * 18_clean_use_promotion.c - a clean block reads locals that were declared
 * outside the scope, so the translator must force those locals into the
 * coroutine frame even when ordinary liveness alone would not.
 *
 * The target is suspended at an await inside its scope, then paused and
 * destroyed from an independent driver task. The runtime poisons the stack
 * before every actual cleanup callback; reading an un-promoted
 * scalar/array/struct/pointer would therefore see poisoned bytes (or crash when
 * dereferencing a poisoned pointer) at -O0.
 *
 * Covered clean-referenced locals:
 *   - int reassigned = 1; ... reassigned = 2; _await ...; reassigned = 3;
 *     clean must observe 2 (the value at suspend time), not 1, 3, or poison;
 *   - local int arr[3], filled element-wise before the await;
 *   - local struct info_t info, filled before the await;
 *   - local int *ptr, assigned to a global buffer and dereferenced in clean.
 *
 * Also cancels a task with NO scope while it is suspended at an await: the
 * task has no active clean state, so pause removes its timer and destroy skips
 * the callback entirely (no cleanup step is counted) and post-await business
 * code never runs.
 * Unsafe _var_local rejection is intentionally left to unit tests.
 *
 * Self-checking: exit 0 + "PASS 18_clean_use_promotion".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

typedef struct info {
    int code;
    int slots[2];
} info_t;

#include "18_clean_use_promotion.c.coro.h"

static int g_clean_values[4];
static int g_clean_called;
static int g_started;
static int g_after_await;
static int g_after_clean;
static int g_noscope_before;
static int g_noscope_after;
static int g_buffer[4];

static struct coro_stu *g_promote_handle;
static struct coro_stu *g_noscope_handle;
static int g_steps_before_destroy;
static int g_steps_after_promote;
static int g_steps_after_noscope;

_async void promote_target(int id)
{
    int reassigned = 1;
    int arr[3];
    info_t info;
    int *ptr;

    g_started = 1;
    reassigned = 2;

    _scope {
        arr[0] = id;
        arr[1] = id + 1;
        arr[2] = id + 2;

        info.code = id * 10;
        info.slots[0] = id + 3;
        info.slots[1] = id + 4;

        ptr = &g_buffer[1];
        *ptr = id + 5;

        _await delay_ticks(10);

        /* Post-await business code: must NOT run after cancellation. */
        reassigned = 3;
        g_after_await++;
    } _clean {
        /* All four locals are read here after the original stack is gone. */
        g_clean_values[0] = arr[0] + arr[1] + arr[2];
        g_clean_values[1] = info.code + info.slots[0] + info.slots[1];
        g_clean_values[2] = *ptr;
        g_clean_values[3] = reassigned;
        g_clean_called = 1;
    }

    g_after_clean++; /* post-clean business: must NOT run after cancellation */
    return;
}

_async void noscope_task(int id)
{
    g_noscope_before = id;
    _await delay_ticks(20);
    g_noscope_after = id; /* must NOT run when destroyed during the await */
    return;
}

_async void promotion_driver(int wait_ticks)
{
    _await delay_ticks(wait_ticks);

    g_steps_before_destroy = (int)ctx_test_get_stats().steps;
    ctx_coro_pause(g_promote_handle);
    ctx_coro_destroy(g_promote_handle);
    g_steps_after_promote = (int)ctx_test_get_stats().steps;
    ctx_coro_pause(g_noscope_handle);
    ctx_coro_destroy(g_noscope_handle);
    g_steps_after_noscope = (int)ctx_test_get_stats().steps;
    g_promote_handle = NULL;
    g_noscope_handle = NULL;
    return;
}

int main(void)
{
    int rc;
    int i;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    for (i = 0; i < 4; i++) {
        g_clean_values[i] = -1;
        g_buffer[i] = 0;
    }
    g_clean_called = 0;
    g_started = 0;
    g_after_await = 0;
    g_after_clean = 0;
    g_noscope_before = 0;
    g_noscope_after = 0;
    g_promote_handle = NULL;
    g_noscope_handle = NULL;
    g_steps_before_destroy = 0;
    g_steps_after_promote = 0;
    g_steps_after_noscope = 0;

    g_promote_handle = _start_async(NULL, promote_target, 7);
    g_noscope_handle = _start_async(NULL, noscope_task, 5);
    _start_async(NULL, promotion_driver, 3);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_promote_handle == NULL);
    CHECK(g_noscope_handle == NULL);
    CHECK(g_started == 1);
    CHECK(g_clean_called == 1);
    CHECK(g_clean_values[0] == 24);  /* 7 + 8 + 9 */
    CHECK(g_clean_values[1] == 91);  /* 70 + 10 + 11 */
    CHECK(g_clean_values[2] == 12);  /* *ptr == g_buffer[1] == 7 + 5 */
    CHECK(g_clean_values[3] == 2);   /* value at suspend time, not 1/3/poison */
    CHECK(g_after_await == 0);
    CHECK(g_after_clean == 0);
    CHECK(g_noscope_before == 5);
    CHECK(g_noscope_after == 0);
    CHECK(g_steps_after_promote - g_steps_before_destroy == 1);
    CHECK(g_steps_after_noscope - g_steps_after_promote == 0);
    CHECK(s.now == 3);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 3 && s.free_obj == 3);
    CHECK(s.alloc_data == 3 && s.free_data == 3);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 18_clean_use_promotion\n");
    return 0;
}

#include "18_clean_use_promotion.c.coro"
