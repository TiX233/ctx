/*
 * 21_clean_topic_detach.c - pause then destroy a task that is suspended on
 * wait_topic inside an active scope.
 *
 * The target waits on g_topic with a long timeout (tick 100). The driver
 * pauses it at tick 3 (pause removes the topic waiter and timeout; destroy no
 * longer detaches scheduling), destroys it, publishes g_topic afterwards (there
 * must be no stale waiter to wake), waits one more tick and finishes. The
 * scheduler must end at tick 4, not tick 100, with waiting_topics == 0, clean
 * having run once and exactly one cleanup step counted.
 *
 * Self-checking: exit 0 + "PASS 21_clean_topic_detach".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "21_clean_topic_detach.c.coro.h"

static struct ltx_Topic_stu g_topic;
static struct coro_stu *g_target_handle;

static int g_target_started;
static int g_clean_calls;
static int g_after_await;
static int g_after_clean;
static int g_driver_done;
static int g_waiting_before_pause;
static int g_waiting_after_pause;
static int g_steps_before_destroy;
static int g_steps_after_destroy;

_async void topic_target(int id)
{
    g_target_started = id;

    _scope {
        _await wait_topic(&g_topic, 100);
        g_after_await = id; /* must not run: destroyed while waiting */
    } _clean {
        g_clean_calls++;
    }

    g_after_clean = id; /* post-clean, must not run after destroy */
    return;
}

_async void driver(int wait_ticks)
{
    _await delay_ticks(wait_ticks);
    g_waiting_before_pause = (int)ctx_test_get_stats().waiting_topics;
    g_steps_before_destroy = (int)ctx_test_get_stats().steps;
    ctx_coro_pause(g_target_handle);
    g_waiting_after_pause = (int)ctx_test_get_stats().waiting_topics;
    ctx_coro_destroy(g_target_handle);
    g_steps_after_destroy = (int)ctx_test_get_stats().steps;
    g_target_handle = NULL;

    /* Pause must already have removed the waiter/subscription. */
    ltx_Topic_publish(&g_topic);
    _await delay_ticks(1);
    g_driver_done = 1;
    return;
}

int main(void)
{
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    g_target_started = 0;
    g_clean_calls = 0;
    g_after_await = 0;
    g_after_clean = 0;
    g_driver_done = 0;
    g_target_handle = NULL;
    g_waiting_before_pause = -1;
    g_waiting_after_pause = -1;
    g_steps_before_destroy = 0;
    g_steps_after_destroy = 0;

    g_target_handle = _start_async(NULL, topic_target, 5);
    _start_async(NULL, driver, 3);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_target_handle == NULL);
    CHECK(g_target_started == 5);
    CHECK(g_clean_calls == 1);
    CHECK(g_after_await == 0);
    CHECK(g_after_clean == 0);
    CHECK(g_driver_done == 1);
    CHECK(g_waiting_before_pause == 1);
    CHECK(g_waiting_after_pause == 0);
    CHECK(g_steps_after_destroy - g_steps_before_destroy == 1);
    CHECK(s.now == 4);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 2 && s.free_obj == 2);
    CHECK(s.alloc_data == 2 && s.free_data == 2);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 21_clean_topic_detach\n");
    return 0;
}

#include "21_clean_topic_detach.c.coro"
