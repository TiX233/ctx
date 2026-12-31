/*
 * 13_wait_topic.c - built-in wait_topic success and timeout paths.
 *
 * The waiter starts first and registers on both topics before the publisher
 * fires. The runtime's topics are edge-triggered: topic_ping is published at
 * tick 12 (so the 20-tick wait succeeds -> 0), while topic_never is never
 * published (so the 5-tick wait times out -> 1).
 *
 * This also exercises the runtime-provided retval/no-free customization macros
 * for wait_topic (no child is allocated for built-in waits).
 *
 * Self-checking: exit 0 + "PASS 13_wait_topic".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "13_wait_topic.c.coro.h"

static struct ltx_Topic_stu g_ping;
static struct ltx_Topic_stu g_never;

_async void publisher(int delay)
{
    _await delay_ticks(delay);
    ltx_Topic_publish(&g_ping);
    return;
}

_async void waiter(int *out)
{
    uint8_t ping_timeout = _await wait_topic(&g_ping, 20);
    uint8_t never_timeout = _await wait_topic(&g_never, 5);

    out[0] = (int)ping_timeout;
    out[1] = (int)never_timeout;
    return;
}

int main(void)
{
    int out[2] = { -1, -1 };
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, waiter, out);
    _start_async(NULL, publisher, 12);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out[0] == 0);
    CHECK(out[1] == 1);
    CHECK(s.now == 17);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 2 && s.free_obj == 2);
    CHECK(s.alloc_data == 2 && s.free_data == 2);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 13_wait_topic\n");
    return 0;
}

#include "13_wait_topic.c.coro"
