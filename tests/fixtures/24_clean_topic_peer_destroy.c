/*
 * 24_clean_topic_peer_destroy.c - two tasks wait on the same topic; after a
 * publisher wakes both, the first woken waiter pauses and destroys the second
 * waiter before it gets to run. Best-effort model of "destroy another waiter
 * while handling a topic-triggered activation" in the deterministic test
 * runtime.
 *
 * The test runtime's ltx_Topic_publish() enqueues all current waiters (there is
 * no production ltx subscriber-callback dispatch to run destroy inside). The
 * scenario therefore exercises the closest equivalent:
 *   - both waiters are READY after the publish; waiter A is dispatched first;
 *   - A calls ctx_coro_pause(waiter B handle) then ctx_coro_destroy(B) while B
 *     is READY with an active scope; pause removes B's ready-queue entry and
 *     destroy runs B's clean (exactly one cleanup step), while B's post-wait
 *     business code does not execute;
 *   - A then finishes its own scope/clean normally. No timer at tick 100 remains
 *     (final tick 3), waiting_topics == 0, all roots freed.
 *
 * The production ltx same-subscriber-callback UAF case cannot be reproduced
 * in this runtime and is documented as a limitation; see the runtime header.
 *
 * Self-checking: exit 0 + "PASS 24_clean_topic_peer_destroy".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "24_clean_topic_peer_destroy.c.coro.h"

static struct ltx_Topic_stu g_topic;
static struct coro_stu *g_waiter_b_handle;

static int g_a_started;
static int g_a_woke;
static int g_a_clean;
static int g_a_done;
static int g_b_started;
static int g_b_woke;
static int g_b_clean;
static int g_b_done;
static int g_a_destroyed_b;
static int g_ready_before_pause;
static int g_ready_after_pause;
static int g_steps_before_destroy;
static int g_steps_after_destroy;

_async void waiter_a(int id)
{
    g_a_started = id;

    _scope {
        _await wait_topic(&g_topic, 100);
        g_a_woke = id;

        /* B is READY (woken by the same publish) but not dispatched yet. */
        g_ready_before_pause = (int)ctx_test_ready_count();
        g_steps_before_destroy = (int)ctx_test_get_stats().steps;
        ctx_coro_pause(g_waiter_b_handle);
        g_ready_after_pause = (int)ctx_test_ready_count();
        ctx_coro_destroy(g_waiter_b_handle);
        g_steps_after_destroy = (int)ctx_test_get_stats().steps;
        g_waiter_b_handle = NULL;
        g_a_destroyed_b = 1;
    } _clean {
        g_a_clean++;
    }

    g_a_done = id;
    return;
}

_async void waiter_b(int id)
{
    g_b_started = id;

    _scope {
        _await wait_topic(&g_topic, 100);
        g_b_woke = id; /* must not run: destroyed while READY */
    } _clean {
        g_b_clean++;
    }

    g_b_done = id; /* post-clean business: must not run after destroy */
    return;
}

_async void publisher(int wait_ticks)
{
    _await delay_ticks(wait_ticks);
    ltx_Topic_publish(&g_topic);
    return;
}

int main(void)
{
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    g_waiter_b_handle = NULL;
    g_a_started = 0;
    g_a_woke = 0;
    g_a_clean = 0;
    g_a_done = 0;
    g_b_started = 0;
    g_b_woke = 0;
    g_b_clean = 0;
    g_b_done = 0;
    g_a_destroyed_b = 0;
    g_ready_before_pause = -1;
    g_ready_after_pause = -1;
    g_steps_before_destroy = 0;
    g_steps_after_destroy = 0;

    /* Start order makes waiter A run first after the shared publish. */
    _start_async(NULL, waiter_a, 1);
    g_waiter_b_handle = _start_async(NULL, waiter_b, 2);
    _start_async(NULL, publisher, 3);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_waiter_b_handle == NULL);
    CHECK(g_a_started == 1);
    CHECK(g_b_started == 2);
    CHECK(g_a_woke == 1);
    CHECK(g_a_destroyed_b == 1);
    CHECK(g_a_clean == 1);
    CHECK(g_a_done == 1);
    CHECK(g_b_woke == 0);
    CHECK(g_b_clean == 1);
    CHECK(g_b_done == 0);
    CHECK(g_ready_before_pause == 1);
    CHECK(g_ready_after_pause == 0);
    CHECK(g_steps_after_destroy - g_steps_before_destroy == 1);
    CHECK(s.now == 3);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 3 && s.free_obj == 3);
    CHECK(s.alloc_data == 3 && s.free_data == 3);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 24_clean_topic_peer_destroy\n");
    return 0;
}

#include "24_clean_topic_peer_destroy.c.coro"
