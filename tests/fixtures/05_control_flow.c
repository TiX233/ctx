/*
 * 05_control_flow.c - nested if/else, do-while, continue, break, yield and
 * early return.
 *
 * The do-while body contains a nested if/else-if/else. `continue` skips the
 * rest of the iteration; `break` exits the do-while; one branch ends with
 * `_yield()` (suspend label at the end of a compound statement); a nested
 * `if` returns early for limit == 4; another call returns before any
 * suspension; a final return follows the loop.
 *
 * Self-checking: exit 0 + "PASS 05_control_flow".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "05_control_flow.c.coro.h"

_async int nested_flow(int limit)
{
    int total = 0;
    int i = 0;

    if (limit < 0) {
        return -7;
    }

    do {
        i++;
        if (i == 2) {
            total += 20;
            continue;
        } else if (i == 4) {
            if (limit == 4) {
                return -4;
            }
            total += 40;
            _yield();
        } else {
            total += 1;
        }

        if (i == limit) {
            total += 100;
            break;
        }
        total += 2;
    } while (i < limit);

    if (total > 1000) {
        return -9;
    }
    return total;
}

_async void root(int *out)
{
    out[0] = _await nested_flow(-3);
    out[1] = _await nested_flow(5);
    out[2] = _await nested_flow(4);
    return;
}

int main(void)
{
    int out[3] = { 0, 0, 0 };
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, root, out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out[0] == -7);
    CHECK(out[1] == 169);
    CHECK(out[2] == -4);
    CHECK(s.now == 0);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 4 && s.free_obj == 4);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 05_control_flow\n");
    return 0;
}

#include "05_control_flow.c.coro"
