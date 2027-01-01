/*
 * 16_clean_cancel_nested.c - cancel a suspended parent/child chain from another
 * running task while both coroutines are inside nested scopes.
 *
 * Covers:
 *   - ctx_coro_pause() then ctx_coro_destroy() called from a driver callback on
 *     an independent chain (destroy itself no longer detaches scheduling);
 *   - the parent has two nested scopes and the active chain (parent -> child)
 *     is cleaned leaf-to-root: child clean ('d'), parent inner clean ('m'),
 *     then parent outer clean ('a');
 *   - clean blocks run only for scopes active at the suspend point, and code
 *     after the await/after the scope never executes after cancellation;
 *   - resources held outside the scopes are released by clean (flags return 0);
 *   - child timer at tick 10 is detached by pause: the scheduler goes idle at
 *     tick 4 instead of waking a stale child;
 *   - destroy executes exactly two cleanup callbacks (child + parent), counted
 *     by the runtime's steps statistic;
 *   - dynamic pool objects/frames are all freed and no task-table leftovers
 *     remain (live_dynamic == 0, errors == 0).
 *
 * Self-checking: exit 0 + "PASS 16_clean_cancel_nested".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>
#include <string.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#define TRACE_CAP 64
static char g_trace[TRACE_CAP];
static int g_trace_len;

static void mark(char ch)
{
    if (g_trace_len < TRACE_CAP - 1) {
        g_trace[g_trace_len] = ch;
        g_trace_len++;
        g_trace[g_trace_len] = '\0';
    }
}

#include "16_clean_cancel_nested.c.coro.h"

static int g_parent_res;
static int g_child_res;
static int g_parent_after_child;
static int g_parent_after_clean;
static int g_child_after_await;
static int g_child_after_clean;
static struct coro_stu *g_parent_handle;
static int g_steps_before_destroy;
static int g_steps_after_destroy;

_async void child_worker(int id)
{
    mark('C');
    g_child_res = id;

    _scope {
        mark('D');
        _await delay_ticks(10);
        mark('E'); /* must not run after cancellation */
        g_child_after_await++;
    } _clean {
        mark('d');
        g_child_res = 0;
    }

    mark('F'); /* post-clean business, must not run after cancellation */
    g_child_after_clean++;
    return;
}

_async void parent_task(int id)
{
    mark('A');
    g_parent_res = id;

    _scope {
        mark('B');
        _scope {
            mark('N');
            _await child_worker(id + 1);
            mark('X'); /* must not run after cancellation */
            g_parent_after_child++;
        } _clean {
            mark('m'); /* parent inner clean before outer clean */
        }
        mark('O'); /* skipped after cancellation */
    } _clean {
        mark('a');
        g_parent_res = 0;
    }

    mark('Y'); /* post-clean business, must not run after cancellation */
    g_parent_after_clean++;
    return;
}

_async void driver(int wait_ticks)
{
    mark('T');
    _await delay_ticks(wait_ticks);

    mark('K');
    g_steps_before_destroy = (int)ctx_test_get_stats().steps;
    ctx_coro_pause(g_parent_handle);
    ctx_coro_destroy(g_parent_handle);
    g_steps_after_destroy = (int)ctx_test_get_stats().steps;
    g_parent_handle = NULL;

    mark('Q');
    _await delay_ticks(1);
    mark('R');
    return;
}

int main(void)
{
    static const char expected[] = "ABNCDTKdmaQR";
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    g_parent_res = 0;
    g_child_res = 0;
    g_parent_after_child = 0;
    g_parent_after_clean = 0;
    g_child_after_await = 0;
    g_child_after_clean = 0;
    g_parent_handle = NULL;
    g_steps_before_destroy = 0;
    g_steps_after_destroy = 0;
    g_trace_len = 0;
    g_trace[0] = '\0';

    g_parent_handle = _start_async(NULL, parent_task, 1);
    _start_async(NULL, driver, 3);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_parent_handle == NULL);
    CHECK(strcmp(g_trace, expected) == 0);
    CHECK(strlen(g_trace) == strlen(expected));
    CHECK(g_parent_res == 0);
    CHECK(g_child_res == 0);
    CHECK(g_parent_after_child == 0);
    CHECK(g_parent_after_clean == 0);
    CHECK(g_child_after_await == 0);
    CHECK(g_child_after_clean == 0);
    CHECK(g_steps_after_destroy - g_steps_before_destroy == 2);
    CHECK(s.now == 4);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 3 && s.free_obj == 3);
    CHECK(s.alloc_data == 3 && s.free_data == 3);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 16_clean_cancel_nested\n");
    return 0;
}

#include "16_clean_cancel_nested.c.coro"
