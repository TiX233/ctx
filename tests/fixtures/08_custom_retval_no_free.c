/*
 * 08_custom_retval_no_free.c - custom retval / no-free macros on an async
 * callee, including consumption/cleanup when the return value is ignored.
 *
 * Contract under test (co_trans design, section 7):
 *   - receiver form:       `int a = _await custom_step(...);`
 *     uses `__ctx_customize_retval_custom_step(co)` instead of the default
 *     frame-field read;
 *   - ignored-return form: `_await custom_step(...);`
 *     MUST still call the retval macro once so state can be consumed/cleared;
 *   - with `__ctx_customize_no_free_custom_step` defined, the generated code
 *     must NOT free co->son itself.
 *
 * The custom retval macro below frees the child manually and records calls.
 * If the ignored-return cleanup or no-free rule is wrong, either the recorded
 * count is wrong, or the pool accounting / double-free check below fails.
 *
 * Self-checking: exit 0 + "PASS 08_custom_retval_no_free".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "08_custom_retval_no_free.c.coro.h"

static int g_retval_calls;
static int g_retval_freed;
static int g_retval_values[4];
static int g_last_step_value;

static int custom_retval(struct coro_stu *co)
{
    int value = g_last_step_value;

    if (g_retval_calls < (int)(sizeof(g_retval_values) / sizeof(g_retval_values[0]))) {
        g_retval_values[g_retval_calls] = value;
    }
    g_retval_calls++;

    /* The generated code skips its own free because of the no-free macro. */
    ctx_mem_data_free(co->son->prv_data);
    ctx_mem_free(co->son);
    g_retval_freed++;
    return value;
}

#define __ctx_customize_retval_custom_step(co) custom_retval(co)
#define __ctx_customize_no_free_custom_step

_async int custom_step(int value)
{
    _await delay_ticks(1);
    g_last_step_value = value * 10;
    return value * 10;
}

_async void root(int seed, int *out)
{
    int a = _await custom_step(seed);
    _await custom_step(seed + 1); /* return value ignored: retval macro must run */
    int b = _await custom_step(seed + 2);

    *out = a + b;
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
    CHECK(out == 60);
    CHECK(g_retval_calls == 3);
    CHECK(g_retval_freed == 3);
    CHECK(g_retval_values[0] == 20);
    CHECK(g_retval_values[1] == 30);
    CHECK(g_retval_values[2] == 40);
    CHECK(s.now == 3);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 4 && s.free_obj == 4);
    CHECK(s.alloc_data == 4 && s.free_data == 4);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 08_custom_retval_no_free\n");
    return 0;
}

#include "08_custom_retval_no_free.c.coro"
