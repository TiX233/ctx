/*
 * 10_array_address_escape.c - local array and scalar address escape across
 * awaits; both must be promoted to the coroutine frame.
 *
 * `buf` is passed as `&buf[2]` and `scalar` as `&scalar` to an async helper
 * that writes through the pointer only after a delay. If the translator leaves
 * either object on the C stack, the deferred write targets a dead/poisoned
 * stack slot and the post-await checks fail (the runtime poisons the stack
 * before each dispatch).
 *
 * Self-checking: exit 0 + "PASS 10_array_address_escape".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

static int g_checked;

#include "10_array_address_escape.c.coro.h"

_async void write_after_delay(int *p, int value)
{
    _await delay_ticks(2);
    *p = value;
    return;
}

_async void array_task(int *ok_out)
{
    int buf[4];
    int scalar = 1;
    int i;

    for (i = 0; i < 4; i++) {
        buf[i] = i;
    }

    _await write_after_delay(&buf[2], 99);
    _await write_after_delay(&scalar, 77);

    for (i = 0; i < 4; i++) {
        if (i == 2) {
            if (buf[i] != 99) {
                *ok_out = 0;
                return;
            }
        } else if (buf[i] != i) {
            *ok_out = 0;
            return;
        }
    }
    if (scalar != 77) {
        *ok_out = 0;
        return;
    }

    g_checked = 1;
    *ok_out = 1;
    return;
}

int main(void)
{
    int ok = 0;
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, array_task, &ok);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(ok == 1);
    CHECK(g_checked == 1);
    CHECK(s.now == 4);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 3 && s.free_obj == 3);
    CHECK(s.alloc_data == 3 && s.free_data == 3);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 10_array_address_escape\n");
    return 0;
}

#include "10_array_address_escape.c.coro"
