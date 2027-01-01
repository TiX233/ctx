/*
 * 23_clean_static_child_completed.c - destroy a static _await_static child
 * AFTER that child has completed, while its dynamic parent is still alive.
 *
 * At the pause/destroy point the static child's `father` still points at the
 * parent, but the parent has already resumed from `_await_static` and set
 * `parent->son = NULL`. The link is therefore non-reciprocal/stale:
 *   - ctx_coro_pause(&child) and ctx_coro_destroy(&child) must both treat the
 *     child as the effective root and must NOT follow the stale father link
 *     (which would pause or destroy the still running parent);
 *   - the completed child's low clean bits are 0, so its cleanup callback is
 *     skipped (no high bit, no cleanup step); the static object/frame stays
 *     intact; its task-table record is removed;
 *   - child->father/son links are cleared so the static object no longer points
 *     at a later-freed parent;
 *   - the parent then resumes its own await delay, runs its clean normally and
 *     completes (scheduler ends at tick 11).
 *
 * Self-checking: exit 0 + "PASS 23_clean_static_child_completed".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "23_clean_static_child_completed.c.coro.h"

_co_static_obj(g_static_child, child_task);

static int g_parent_started;
static int g_parent_result;
static int g_parent_after_delay;
static int g_parent_after_clean;
static int g_parent_clean;
static int g_child_clean;
static int g_child_completed;
static int g_driver_destroyed;
static int g_steps_before_destroy;
static int g_steps_after_destroy;

_async int child_task(int v)
{
    int result = 0;

    _scope {
        _await delay_ticks(1);
        g_child_completed = v;
        result = v + 10;
    } _clean {
        g_child_clean++;
    }
    return result;
}

_async void parent_task(int id)
{
    g_parent_started = id;

    _scope {
        int value = _await_static(&g_static_child) child_task(id + 1);
        g_parent_result = value;

        /* Parent stays suspended here after the static child has completed and
         * after generated await_static resume code cleared parent->son. */
        _await delay_ticks(10);
        g_parent_after_delay = value;
    } _clean {
        g_parent_clean++;
    }

    g_parent_after_clean = g_parent_result;
    return;
}

_async void driver(int wait_ticks)
{
    _await delay_ticks(wait_ticks);
    g_steps_before_destroy = (int)ctx_test_get_stats().steps;
    ctx_coro_pause(&g_static_child);   /* must not follow stale father link */
    ctx_coro_destroy(&g_static_child); /* effective root = child; skips callback */
    g_steps_after_destroy = (int)ctx_test_get_stats().steps;
    g_driver_destroyed = 1;
    return;
}

int main(void)
{
    void *frame_before;
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    g_parent_started = 0;
    g_parent_result = 0;
    g_parent_after_delay = 0;
    g_parent_after_clean = 0;
    g_parent_clean = 0;
    g_child_clean = 0;
    g_child_completed = 0;
    g_driver_destroyed = 0;
    g_steps_before_destroy = 0;
    g_steps_after_destroy = 0;

    frame_before = g_static_child.prv_data;
    CHECK(frame_before != NULL);

    _start_async(NULL, parent_task, 7);
    _start_async(NULL, driver, 2);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_parent_started == 7);
    CHECK(g_child_completed == 8);
    CHECK(g_parent_result == 18);
    CHECK(g_parent_after_delay == 18);
    CHECK(g_parent_after_clean == 18);
    CHECK(g_parent_clean == 1);
    CHECK(g_child_clean == 1); /* only the normal completion clean; not rerun */
    CHECK(g_driver_destroyed == 1);
    CHECK(g_steps_after_destroy - g_steps_before_destroy == 0); /* callback skipped */
    CHECK(g_static_child.prv_data == frame_before);
    CHECK(g_static_child.father == NULL);
    CHECK(g_static_child.son == NULL);
    CHECK(s.now == 11);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 2 && s.free_obj == 2); /* parent + driver roots */
    CHECK(s.alloc_data == 2 && s.free_data == 2);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 23_clean_static_child_completed\n");
    return 0;
}

#include "23_clean_static_child_completed.c.coro"
