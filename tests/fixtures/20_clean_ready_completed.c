/*
 * 20_clean_ready_completed.c - pause then destroy a chain whose root is READY
 * and whose child has already completed (but is still linked as parent->son).
 *
 * Timing in the single-threaded runtime:
 *   1. target starts, enters its scope, awaits fast_child(); the child has no
 *      suspension, so it completes inline and wakes the parent. The parent is
 *      therefore READY with an active scope while its completed child is still
 *      allocated and linked as target->son.
 *   2. The driver root is dispatched next (it was queued after target) and calls
 *      ctx_coro_pause(target): pause must remove the READY root from the queue
 *      and pause both the root and the completed child. ctx_coro_destroy(target)
 *      then cleans only the root's active scope (the completed child's low clean
 *      bits are 0, so its callback is skipped) with no post-await code of the
 *      target executing.
 *   3. The driver then starts a new task; its allocation reuses the freed pool
 *      block of the destroyed root. This exercises physical removal of the
 *      READY-queue entry by pause (destroy never touches the queue): the new
 *      task must run exactly once and reach its own await/clean normally.
 *
 * Self-checking: exit 0 + "PASS 20_clean_ready_completed".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "20_clean_ready_completed.c.coro.h"

static int g_target_started;
static int g_target_clean;
static int g_after_child;
static int g_after_clean;
static int g_child_ran;
static int g_driver_id;
static int g_reuse_runs;
static int g_reuse_id;
static int g_reuse_clean;
static int g_reuse_after_await;
static int g_reuse_after_clean;
static int g_ready_before_pause;
static int g_ready_after_pause;
static int g_ready_after_destroy;
static int g_steps_before_destroy;
static int g_steps_after_destroy;

static struct coro_stu *g_target_handle;

_async void fast_child(int v)
{
    g_child_ran = v;
    return;
}

_async void ready_target(int id)
{
    g_target_started = id;

    _scope {
        _await fast_child(id + 1);
        g_after_child = id; /* must not run after destroy */
    } _clean {
        g_target_clean++;
    }

    g_after_clean = id; /* post-clean, must not run after destroy */
    return;
}

_async void reuse_task(int id)
{
    g_reuse_runs++;
    g_reuse_id = id;

    _scope {
        _await delay_ticks(1);
        g_reuse_after_await = id;
    } _clean {
        g_reuse_clean++;
    }

    g_reuse_after_clean = id;
    return;
}

_async void driver(int id)
{
    g_driver_id = id;

    /* Target root is READY here; child is completed and still linked. */
    g_ready_before_pause = (int)ctx_test_ready_count();
    g_steps_before_destroy = (int)ctx_test_get_stats().steps;
    ctx_coro_pause(g_target_handle);
    g_ready_after_pause = (int)ctx_test_ready_count();
    ctx_coro_destroy(g_target_handle);
    g_target_handle = NULL;
    g_steps_after_destroy = (int)ctx_test_get_stats().steps;
    g_ready_after_destroy = (int)ctx_test_ready_count();

    /* Likely reuses the destroyed root's pool block. */
    _start_async(NULL, reuse_task, 9);
    return;
}

int main(void)
{
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    g_target_started = 0;
    g_target_clean = 0;
    g_after_child = 0;
    g_after_clean = 0;
    g_child_ran = 0;
    g_driver_id = 0;
    g_reuse_runs = 0;
    g_reuse_id = 0;
    g_reuse_clean = 0;
    g_reuse_after_await = 0;
    g_reuse_after_clean = 0;
    g_ready_before_pause = -1;
    g_ready_after_pause = -1;
    g_ready_after_destroy = -1;
    g_steps_before_destroy = 0;
    g_steps_after_destroy = 0;
    g_target_handle = NULL;

    g_target_handle = _start_async(NULL, ready_target, 1);
    _start_async(NULL, driver, 3);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_target_handle == NULL);
    CHECK(g_target_started == 1);
    CHECK(g_child_ran == 2);
    CHECK(g_driver_id == 3);
    CHECK(g_target_clean == 1);
    CHECK(g_after_child == 0);
    CHECK(g_after_clean == 0);
    CHECK(g_reuse_runs == 1);
    CHECK(g_reuse_id == 9);
    CHECK(g_reuse_clean == 1);
    CHECK(g_reuse_after_await == 9);
    CHECK(g_reuse_after_clean == 9);
    CHECK(g_ready_before_pause == 1);
    CHECK(g_ready_after_pause == 0);
    CHECK(g_ready_after_destroy == 0);
    CHECK(g_steps_after_destroy - g_steps_before_destroy == 1); /* child skipped */
    CHECK(s.now == 1);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 4 && s.free_obj == 4);
    CHECK(s.alloc_data == 4 && s.free_data == 4);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 20_clean_ready_completed\n");
    return 0;
}

#include "20_clean_ready_completed.c.coro"
