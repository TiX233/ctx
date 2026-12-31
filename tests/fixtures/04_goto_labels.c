/*
 * 04_goto_labels.c - user labels and goto across awaits (back edge + forward).
 *
 * Covers:
 *   - a backward goto used as a loop with an await inside it;
 *   - a forward goto to the exit label;
 *   - loop-carried locals (total, i) that must live in the coroutine frame;
 *   - user label names must survive translation unchanged.
 *
 * Self-checking: exit 0 + "PASS 04_goto_labels".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "04_goto_labels.c.coro.h"

_async int count_with_goto(int limit)
{
    int total = 0;
    int i = 0;

loop:
    if (i >= limit) {
        goto done;
    }
    total += i;
    i++;
    _await delay_ticks(1);
    goto loop;

done:
    return total;
}

_async void root(int limit, int *out)
{
    out[0] = _await count_with_goto(limit);
    return;
}

int main(void)
{
    int out = -1;
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, root, 5, &out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out == 10);
    CHECK(s.now == 5);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 2 && s.free_obj == 2);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 04_goto_labels\n");
    return 0;
}

#include "04_goto_labels.c.coro"
