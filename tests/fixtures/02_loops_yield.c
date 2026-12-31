/*
 * 02_loops_yield.c - loops, for declarations, yields and a loop-carried counter.
 *
 * Covers:
 *   - an automatic for counter (`int i; for (i = ...; i++)`) whose only
 *     post-suspend references are its for header. It MUST be promoted; the
 *     runtime's pre-dispatch stack clobber makes an un-promoted counter fail
 *     deterministically at -O0;
 *   - a C99 for-init declaration (`for (int j = ...)`) with an await in the
 *     loop body (for-init variables must be promoted for loop-scoped awaits);
 *   - a while loop with `_yield()` as its last statement;
 *   - `_yield()` at the end of the for body (C99 label-at-end edge case).
 *
 * Self-checking: exit 0 + "PASS 02_loops_yield".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#define ORDER_CAP 32
static int g_order[ORDER_CAP];
static int g_order_len;

static void note(int value)
{
    if (g_order_len < ORDER_CAP) {
        g_order[g_order_len] = value;
    }
    g_order_len++;
}

#include "02_loops_yield.c.coro.h"

_async int loop_task(int limit, int *out)
{
    int sum = 0;
    int i;

    /* i is intentionally NOT referenced after _yield(): only the for header
     * uses it after resume. The translator must promote it. */
    for (i = 0; i < limit; i++) {
        note(i);
        sum += i;
        _yield();
    }

    for (int j = 0; j < 3; j++) {
        note(200 + j);
        sum += j * 10;
        _await delay_ticks(1);
    }

    int k = 0;
    while (k < 2) {
        note(300 + k);
        k++;
        sum += k;
        _yield();
    }

    *out = sum;
    return sum;
}

int main(void)
{
    static const int expected[] = { 0, 1, 2, 200, 201, 202, 300, 301 };
    int out = -1;
    int rc;
    int i;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, loop_task, 3, &out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out == 36);
    CHECK(g_order_len == (int)(sizeof(expected) / sizeof(expected[0])));
    for (i = 0; i < g_order_len && i < (int)(sizeof(expected) / sizeof(expected[0])); i++) {
        CHECK(g_order[i] == expected[i]);
    }
    CHECK(s.now == 3);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 1 && s.free_obj == 1);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 02_loops_yield\n");
    return 0;
}

#include "02_loops_yield.c.coro"
