/*
 * 14_static_async.c - `_async static` linkage propagation.
 *
 * Contract (co_trans design section 6/7): `_async` must be the first token of
 * the declaration, while `static` is a supported declaration specifier. A
 * `static` async function must produce `static` definitions for both
 * `_cocb_<fn>` and `_co_<fn>` and a `static` prototype in the generated header,
 * so no external symbols leak from the translation unit. `extern` must not be
 * propagated and `inline` is stripped; this fixture locks down the static case.
 *
 * Self-checking: exit 0 + "PASS 14_static_async".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "14_static_async.c.coro.h"

_async static int static_helper(int v)
{
    _await delay_ticks(1);
    return v * 2 + 1;
}

_async static void static_root(int *out)
{
    int a = _await static_helper(4);
    int b = _await static_helper(a);

    *out = b;
    return;
}

int main(void)
{
    int out = -1;
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, static_root, &out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out == 19);
    CHECK(s.now == 2);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 3 && s.free_obj == 3);
    CHECK(s.alloc_data == 3 && s.free_data == 3);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 14_static_async\n");
    return 0;
}

#include "14_static_async.c.coro"
