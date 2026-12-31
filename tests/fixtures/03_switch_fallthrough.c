/*
 * 03_switch_fallthrough.c - switch/case/default, fallthrough and break with
 * awaits/yields inside the switch.
 *
 * Covers:
 *   - case 0 falling through into case 1 before a _yield();
 *   - case 2 with an _await delay inside the case;
 *   - case 3 ending with `_await delay_ticks(1);` and falling through directly
 *     into case 4 (the suspend label is immediately followed by a case label;
 *     the generated C must still be valid C99);
 *   - default branch;
 *   - break and return after the switch.
 *
 * Self-checking: exit 0 + "PASS 03_switch_fallthrough".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "03_switch_fallthrough.c.coro.h"

_async int classify(int which)
{
    int acc = 0;

    switch (which) {
        case 0:
            acc = 1;
            /* fall through */
        case 1:
            acc += 10;
            _yield();
            acc += 100;
            break;
        case 2:
            acc = 7;
            _await delay_ticks(2);
            acc *= 3;
            break;
        case 3:
            acc = 5;
            _await delay_ticks(1);
            /* fall through */
        case 4:
            acc += 1000;
            break;
        default:
            acc = -5;
            break;
    }
    return acc;
}

_async void root(int *out)
{
    out[0] = _await classify(0);
    out[1] = _await classify(1);
    out[2] = _await classify(2);
    out[3] = _await classify(3);
    out[4] = _await classify(9);
    return;
}

int main(void)
{
    int out[5] = { 0, 0, 0, 0, 0 };
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, root, out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out[0] == 111);
    CHECK(out[1] == 110);
    CHECK(out[2] == 21);
    CHECK(out[3] == 1005);
    CHECK(out[4] == -5);
    CHECK(s.now == 3);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 6 && s.free_obj == 6);
    CHECK(s.alloc_data == 6 && s.free_data == 6);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 03_switch_fallthrough\n");
    return 0;
}

#include "03_switch_fallthrough.c.coro"
