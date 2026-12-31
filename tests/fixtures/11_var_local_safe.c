/*
 * 11_var_local_safe.c - supported _var_local patterns (must NOT be rejected,
 * and must keep executing correctly on the C stack).
 *
 *   - `_var_local int flag;` assigned from an await at the top of a loop and
 *     consumed before the next suspend (the mutex-example pattern);
 *   - `_var_local int value = _await next_token(5);` declared-and-initialized
 *     by an await and used immediately.
 *
 * Unsafe _var_local forms belong to negative/unit tests; they must be
 * rejected rather than compiled.
 *
 * Self-checking: exit 0 + "PASS 11_var_local_safe".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "11_var_local_safe.c.coro.h"

_async int next_token(int v)
{
    _await delay_ticks(1);
    return v;
}

_async void var_local_task(int *out)
{
    _var_local int flag;
    int count = 0;
    int sum = 0;

    while (1) {
        flag = _await next_token(count + 1);
        if (flag >= 3) {
            break;
        }
        sum += flag;
        count++;
    }

    out[0] = flag;
    out[1] = count;
    out[2] = sum;

    _var_local int value = _await next_token(5);
    out[3] = value * 2;
    return;
}

int main(void)
{
    int out[4] = { -1, -1, -1, -1 };
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, var_local_task, out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out[0] == 3);
    CHECK(out[1] == 2);
    CHECK(out[2] == 3);
    CHECK(out[3] == 10);
    CHECK(s.now == 4);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 5 && s.free_obj == 5);
    CHECK(s.alloc_data == 5 && s.free_data == 5);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 11_var_local_safe\n");
    return 0;
}

#include "11_var_local_safe.c.coro"
