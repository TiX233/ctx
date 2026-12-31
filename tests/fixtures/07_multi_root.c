/*
 * 07_multi_root.c - several independent root coroutines scheduled together.
 *
 * Two _start_async roots run with different delay/yield patterns. The trace
 * checks FIFO dispatch, yield re-queueing, timer ordering and self-freeing of
 * dynamic root objects.
 *
 * Self-checking: exit 0 + "PASS 07_multi_root".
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

static char g_trace[16];
static int g_trace_len;
static int g_total;

static void mark(char ch)
{
    if (g_trace_len < (int)sizeof(g_trace) - 1) {
        g_trace[g_trace_len] = ch;
        g_trace_len++;
        g_trace[g_trace_len] = '\0';
    }
}

#include "07_multi_root.c.coro.h"

_async void root_a(int value)
{
    mark('A');
    g_total += value;
    _await delay_ticks(2);
    mark('a');
    _await delay_ticks(3);
    mark('x');
    return;
}

_async void root_b(int value)
{
    mark('B');
    g_total += value;
    _yield();
    mark('b');
    _await delay_ticks(1);
    mark('c');
    _yield();
    mark('y');
    return;
}

int main(void)
{
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, root_a, 10);
    _start_async(NULL, root_b, 20);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(strcmp(g_trace, "ABbcyax") == 0);
    CHECK(g_total == 30);
    CHECK(s.now == 5);
    CHECK(s.steps == 7);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 2 && s.free_obj == 2);
    CHECK(s.alloc_data == 2 && s.free_data == 2);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 07_multi_root\n");
    return 0;
}

#include "07_multi_root.c.coro"
