/*
 * smoke.c - optional real-ltx integration fixture.
 *
 * Compiled with the REAL examples/ltx/ltx.c + ctx/ctx.c and the test-only
 * virtual-clock platform layer in tests/support/ltx_test_config. The driver
 * tests/support/real_ltx_main.c advances virtual time from the ltx idle hook
 * and longjmps out when both task queues are empty.
 *
 * Workload: parameters and locals across awaits, a dynamic nested call with a
 * return value, _await_static with a static object, _yield inside a loop, and
 * one wait_topic that receives a publication plus one that times out.
 *
 * The independent-runtime compile tests live in tests/test_co_trans_compile.py;
 * this file is only used by the optional real-ltx layer.
 */
#include "ltx.h"
#include "ctx.h"

#include <stdio.h>

#include "smoke.c.coro.h"

/* ------------------------------------------------------------------------- */
/* Trace log shared by both backends                                          */
/* ------------------------------------------------------------------------- */

enum trace_event {
    EV_ROOT_START = 1,
    EV_ROOT_YIELD,
    EV_PUB_START,
    EV_HELPER_START,
    EV_HELPER_DONE,
    EV_ROOT_GOT_HELPER,
    EV_PUB_PUBLISH,
    EV_ROOT_PING_DONE,
    EV_ROOT_NEVER_DONE,
    EV_ROOT_GOT_STATIC,
    EV_ROOT_DONE
};

#define SAMPLE_TRACE_CAP 32
int g_trace[SAMPLE_TRACE_CAP];
int g_trace_len;

static void trace_event(int event)
{
    if (g_trace_len < SAMPLE_TRACE_CAP) {
        g_trace[g_trace_len] = event;
    }
    g_trace_len++;
    printf("[tick %u] trace %d\n", (unsigned)ltx_Sys_get_tick(), event);
}

/* One topic driven by publisher_task and one topic that is never published. */
struct ltx_Topic_stu topic_ping;
struct ltx_Topic_stu topic_never;

/* Static coroutine object + static frame, exactly the shape expected by the
 * generated _co_helper_add(father, &static_helper_obj, ...) call. */
_co_static_obj(static_helper_obj, helper_add);

/* ------------------------------------------------------------------------- */
/* Observable results                                                         */
/* ------------------------------------------------------------------------- */

int g_helper_dynamic_calls;
int g_helper_static_calls;
int g_root_done;
int g_publisher_done;
int g_yield_count;
int g_last_yield_i;
int g_root_sum;
uint8_t g_ping_timeout = 0xAA;
uint8_t g_never_timeout = 0xAA;
TickType_t g_final_tick;

/* ------------------------------------------------------------------------- */
/* Coroutine functions                                                        */
/* ------------------------------------------------------------------------- */

_async int helper_add(int tag, int a, int b)
{
    trace_event(EV_HELPER_START);
    if (tag == 1) {
        g_helper_dynamic_calls++;
    } else {
        g_helper_static_calls++;
    }

    /* Crosses an await boundary: tests that the child resumes at the right
     * state and that its return value is read from the child frame. */
    _await delay_ticks(5);

    trace_event(EV_HELPER_DONE);
    return a + b;
}

_async void publisher_task(TickType_t wait_ticks)
{
    trace_event(EV_PUB_START);
    _await delay_ticks(wait_ticks);
    trace_event(EV_PUB_PUBLISH);
    ltx_Topic_publish(&topic_ping);
    g_publisher_done = 1;
    return;
}

_async void root_task(int seed)
{
    int sum = 0;
    int i;

    trace_event(EV_ROOT_START);

    for (i = 0; i < 3; i++) {
        g_yield_count++;
        trace_event(EV_ROOT_YIELD);
        _yield();
        /* Reference i after the yield. This is what makes the translator's
         * lifetime analysis promote the loop counter; without it the
         * generated state machine would keep i as an uninitialized stack
         * local after resume (a translator bug, see audit report). */
        g_last_yield_i = i;
    }

    /* Dynamic child, return value received via _await. */
    int a = _await helper_add(1, seed, 5);
    trace_event(EV_ROOT_GOT_HELPER);
    sum += a;

    /* Event is published at tick 12, so the 20-tick wait succeeds. */
    g_ping_timeout = _await wait_topic(&topic_ping, 20);
    trace_event(EV_ROOT_PING_DONE);

    /* Nothing publishes topic_never, so this must time out at tick 17. */
    g_never_timeout = _await wait_topic(&topic_never, 5);
    trace_event(EV_ROOT_NEVER_DONE);

    /* Static child, return value received via _await_static. */
    int b = _await_static(&static_helper_obj) helper_add(2, seed, 7);
    trace_event(EV_ROOT_GOT_STATIC);
    sum += b;

    g_root_sum = sum;
    g_final_tick = ltx_Sys_get_tick();
    g_root_done = 1;
    trace_event(EV_ROOT_DONE);
    return;
}

/* ------------------------------------------------------------------------- */
/* Helpers called by the real-ltx driver                                      */
/* ------------------------------------------------------------------------- */

void real_ltx_smoke_start(void)
{
    int i;
    for (i = 0; i < SAMPLE_TRACE_CAP; i++) {
        g_trace[i] = 0;
    }
    g_trace_len = 0;
    g_helper_dynamic_calls = 0;
    g_helper_static_calls = 0;
    g_root_done = 0;
    g_publisher_done = 0;
    g_yield_count = 0;
    g_last_yield_i = -1;
    g_root_sum = 0;
    g_ping_timeout = 0xAA;
    g_never_timeout = 0xAA;
    g_final_tick = 0;

    _start_async(NULL, root_task, 42);
    _start_async(NULL, publisher_task, 12);
}

/* Returns 0 on success, non-zero on the first failed expectation. */
int real_ltx_smoke_verify(void)
{
    static const int expected_trace[] = {
        EV_ROOT_START, EV_ROOT_YIELD, EV_PUB_START, EV_ROOT_YIELD, EV_ROOT_YIELD,
        EV_HELPER_START, EV_HELPER_DONE, EV_ROOT_GOT_HELPER, EV_PUB_PUBLISH,
        EV_ROOT_PING_DONE, EV_ROOT_NEVER_DONE, EV_HELPER_START, EV_HELPER_DONE,
        EV_ROOT_GOT_STATIC, EV_ROOT_DONE
    };
    const int expected_len = (int)(sizeof(expected_trace) / sizeof(expected_trace[0]));
    int i;

    if (g_trace_len != expected_len) {
        printf("FAIL trace length: got %d, expected %d\n", g_trace_len, expected_len);
        return 1;
    }
    for (i = 0; i < expected_len; i++) {
        if (g_trace[i] != expected_trace[i]) {
            printf("FAIL trace[%d]: got %d, expected %d\n", i, g_trace[i], expected_trace[i]);
            return 2;
        }
    }
    if (g_yield_count != 3) {
        printf("FAIL yield count: got %d\n", g_yield_count);
        return 3;
    }
    if (g_last_yield_i != 2) {
        printf("FAIL last yield index: got %d\n", g_last_yield_i);
        return 11;
    }
    if (g_helper_dynamic_calls != 1 || g_helper_static_calls != 1) {
        printf("FAIL helper calls: dynamic=%d static=%d\n",
               g_helper_dynamic_calls, g_helper_static_calls);
        return 4;
    }
    if (g_ping_timeout != 0) {
        printf("FAIL ping wait: timeout=%u, expected 0\n", (unsigned)g_ping_timeout);
        return 5;
    }
    if (g_never_timeout != 1) {
        printf("FAIL never wait: timeout=%u, expected 1\n", (unsigned)g_never_timeout);
        return 6;
    }
    if (g_root_sum != 96) {
        printf("FAIL sum: got %d, expected 96\n", g_root_sum);
        return 7;
    }
    if (g_root_done != 1 || g_publisher_done != 1) {
        printf("FAIL completion: root=%d publisher=%d\n", g_root_done, g_publisher_done);
        return 8;
    }
    if (g_final_tick != 22) {
        printf("FAIL final tick: got %u, expected 22\n", (unsigned)g_final_tick);
        return 9;
    }
    return 0;
}

#include "smoke.c.coro"
