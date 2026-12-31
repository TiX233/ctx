/*
 * 12_line_mapping.c - small fixture compiled both without and with the
 * translator's --line option.
 *
 * The test asserts that --line emits #line directives that survive the C
 * compiler, and that the emitted program keeps the same behavior as the
 * non-line build.
 *
 * Self-checking: exit 0 + "PASS 12_line_mapping".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "12_line_mapping.c.coro.h"

_async int line_helper(int v)
{
    _yield();
    return v + 2;
}

_async void line_root(int *out)
{
    int a = 1;
    int b = _await line_helper(a);

    out[0] = b;
    _yield();
    out[1] = (int)ltx_Sys_get_tick();
    return;
}

int main(void)
{
    int out[2] = { -1, -1 };
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, line_root, out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out[0] == 3);
    CHECK(out[1] == 0);
    CHECK(s.now == 0);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 2 && s.free_obj == 2);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 12_line_mapping\n");
    return 0;
}

#include "12_line_mapping.c.coro"
