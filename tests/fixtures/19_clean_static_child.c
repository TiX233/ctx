/*
 * 19_clean_static_child.c - a static coroutine object used through
 * _await_static owns an active scope; destroy the static handle while it is
 * suspended.
 *
 * Covers:
 *   - ctx_coro_pause(&g_static_child) then ctx_coro_destroy(&g_static_child)
 *     passed a CHILD handle: pause and destroy must both climb to the dynamic
 *     parent root and cover the whole parent->child chain, while static objects
 *     can never be physically freed by ctx_mem_free;
 *   - the static child's clean and the dynamic parent's clean both run, child
 *     first, and post-await/post-clean business code is skipped;
 *   - the static object's priv_data/frame remains intact after destruction;
 *   - the static object's task-table record is still removed (live_static == 0),
 *     dynamic parent and driver roots are freed, and no timer for the child's
 *     delay remains (scheduler ends at tick 3);
 *   - both active scopes run their cleanup callback (steps delta 2).
 *
 * Self-checking: exit 0 + "PASS 19_clean_static_child".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "19_clean_static_child.c.coro.h"

/* Provides g_static_child (struct coro_stu) and its static frame. */
_co_static_obj(g_static_child, static_child);

static int g_parent_started;
static int g_child_started;
static int g_parent_clean_calls;
static int g_child_clean_calls;
static int g_parent_after_child;
static int g_parent_after_clean;
static int g_child_after_await;
static int g_child_after_clean;
static int g_clean_order[2];
static int g_clean_order_len;
static int g_steps_before_destroy;
static int g_steps_after_destroy;

_async void static_child(int v)
{
    g_child_started = v;

    _scope {
        _await delay_ticks(10);
        g_child_after_await = v; /* must not run after cancellation */
    } _clean {
        if (g_clean_order_len < 2) {
            g_clean_order[g_clean_order_len] = 1; /* child clean runs first */
        }
        g_clean_order_len++;
        g_child_clean_calls++;
    }

    g_child_after_clean = v; /* post-clean business, must not run on cancel */
    return;
}

_async void static_parent(int v)
{
    g_parent_started = v;

    _scope {
        _await_static(&g_static_child) static_child(v + 1);
        g_parent_after_child = v; /* must not run after cancellation */
    } _clean {
        if (g_clean_order_len < 2) {
            g_clean_order[g_clean_order_len] = 2; /* parent clean runs second */
        }
        g_clean_order_len++;
        g_parent_clean_calls++;
    }

    g_parent_after_clean = v; /* post-clean business, must not run on cancel */
    return;
}

_async void driver(int wait_ticks)
{
    _await delay_ticks(wait_ticks);
    g_steps_before_destroy = (int)ctx_test_get_stats().steps;
    ctx_coro_pause(&g_static_child);   /* child handle -> pauses parent chain */
    ctx_coro_destroy(&g_static_child); /* climbs to dynamic root; destroys chain */
    g_steps_after_destroy = (int)ctx_test_get_stats().steps;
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
    g_child_started = 0;
    g_parent_clean_calls = 0;
    g_child_clean_calls = 0;
    g_parent_after_child = 0;
    g_parent_after_clean = 0;
    g_child_after_await = 0;
    g_child_after_clean = 0;
    g_clean_order[0] = 0;
    g_clean_order[1] = 0;
    g_clean_order_len = 0;
    g_steps_before_destroy = 0;
    g_steps_after_destroy = 0;

    frame_before = g_static_child.prv_data;
    CHECK(frame_before != NULL);

    _start_async(NULL, static_parent, 7);
    _start_async(NULL, driver, 3);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_parent_started == 7);
    CHECK(g_child_started == 8);
    CHECK(g_parent_clean_calls == 1);
    CHECK(g_child_clean_calls == 1);
    CHECK(g_clean_order_len == 2);
    CHECK(g_clean_order[0] == 1);
    CHECK(g_clean_order[1] == 2);
    CHECK(g_parent_after_child == 0);
    CHECK(g_parent_after_clean == 0);
    CHECK(g_child_after_await == 0);
    CHECK(g_child_after_clean == 0);
    CHECK(g_steps_after_destroy - g_steps_before_destroy == 2);
    CHECK(g_static_child.prv_data == frame_before);
    CHECK(g_static_child.prv_data != NULL);
    CHECK(g_static_child.father == NULL);
    CHECK(g_static_child.son == NULL);
    CHECK(s.now == 3);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0); /* static task-table record was removed */
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 2 && s.free_obj == 2); /* dynamic parent + driver */
    CHECK(s.alloc_data == 2 && s.free_data == 2);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 19_clean_static_child\n");
    return 0;
}

#include "19_clean_static_child.c.coro"
