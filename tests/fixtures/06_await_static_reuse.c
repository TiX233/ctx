/*
 * 06_await_static_reuse.c - reuse one static coroutine object via _await_static.
 *
 * The same static object/frame is awaited three times in sequence. The
 * translator must not free it (unlike _await dynamic), must reuse it safely
 * after the previous child completed, and the last frame contents must remain
 * readable after the task completes.
 *
 * Self-checking: exit 0 + "PASS 06_await_static_reuse".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "06_await_static_reuse.c.coro.h"

/* Provides g_static_step_obj (struct coro_stu) with its static frame. */
_co_static_obj(g_static_step_obj, static_step);

static int g_static_calls;

_async int static_step(int seed)
{
    _await delay_ticks(2);
    g_static_calls++;
    return seed * 3;
}

_async void root(int seed, int *out)
{
    int a = _await_static(&g_static_step_obj) static_step(seed);
    int b = _await_static(&g_static_step_obj) static_step(a);
    int c = _await_static(&g_static_step_obj) static_step(b);

    *out = a + b + c;
    return;
}

int main(void)
{
    int out = -1;
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, root, 2, &out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out == 78);
    CHECK(g_static_calls == 3);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 1);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 1 && s.free_obj == 1);
    CHECK(s.alloc_data == 1 && s.free_data == 1);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 06_await_static_reuse\n");
    return 0;
}

#include "06_await_static_reuse.c.coro"
