/*
 * 01_args_returns.c - parameters, return values and all await receiver forms.
 *
 * Covers:
 *   - integer, pointer and struct-valued parameters/returns;
 *   - declaration initializer receiver (int/struct/pointer);
 *   - simple assignment receiver (`y = _await ...`);
 *   - ignored return value of an ordinary async function;
 *   - address of a local scalar escaping across an await (must be promoted).
 *
 * The fixture is self-checking: exit 0 + "PASS 01_args_returns" on success.
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

typedef struct pair {
    int a;
    int b;
} pair;

#include "01_args_returns.c.coro.h"

_async int sum3(int a, int b, int c)
{
    _await delay_ticks(1);
    return a + b + c;
}

_async pair make_pair(int a, int b)
{
    pair p;
    p.a = a;
    p.b = b;
    _await delay_ticks(2);
    return p;
}

_async int *add_to(int *p, int v)
{
    _await delay_ticks(1);
    *p += v;
    return p;
}

_async int pair_sum(pair v)
{
    _await delay_ticks(1);
    return v.a + v.b;
}

_async int receiver_task(int seed, int *out)
{
    int x = _await sum3(seed, 1, 2);
    int y;
    y = _await sum3(x, 3, 4);
    pair p = _await make_pair(y, seed);
    int target = 10;
    int *q = _await add_to(&target, p.a + p.b);
    int extra = _await pair_sum(p);
    _await sum3(1, 2, 3); /* ordinary async call, return value ignored */
    int answer = *q + target + (q == &target ? 1 : 0) + extra;

    *out = answer;
    return answer;
}

int main(void)
{
    int result = 0;
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, receiver_task, 5, &result);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(result == 81);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 7 && s.free_obj == 7);
    CHECK(s.alloc_data == 7 && s.free_data == 7);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 01_args_returns\n");
    return 0;
}

#include "01_args_returns.c.coro"
