/*
 * 17_clean_early_exit.c - normal control-flow exits from _scope blocks must
 * execute the exited scopes' clean blocks (inner to outer) before transferring
 * control.
 *
 * Covers:
 *   - non-void return from two nested scopes (clean order d, e; return value
 *     preserved; code after the return/scope skipped);
 *   - void return from an if nested inside a scope (clean q);
 *   - break and continue crossing two nested scopes inside a loop (inner d then
 *     outer e before the loop jump; loop sum/exit correct);
 *   - goto leaving two nested scopes to a label outside (clean k, l then jump to
 *     'after'; statements skipped by the jump never execute);
 *   - no cancellation is involved here: clean blocks run because the scope
 *     exits early. All tasks are dynamic and fully accounted.
 *
 * Self-checking: exit 0 + "PASS 17_clean_early_exit".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>
#include <string.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#define TRACE_CAP 64
static char g_trace[TRACE_CAP];
static int g_trace_len;

static void mark(char ch)
{
    if (g_trace_len < TRACE_CAP - 1) {
        g_trace[g_trace_len] = ch;
        g_trace_len++;
        g_trace[g_trace_len] = '\0';
    }
}

#include "17_clean_early_exit.c.coro.h"

_async int early_return(int v)
{
    int result = 0;

    mark('A');
    _scope {
        mark('B');
        _scope {
            mark('C');
            _await delay_ticks(1);
            result = v + 10;
            mark('D');
            return result;
        } _clean {
            mark('d');
        }
        mark('X'); /* must not run after return */
    } _clean {
        mark('e');
    }
    mark('Y'); /* must not run after return */
    return -1;
}

_async void early_void(int v)
{
    mark('V');
    _scope {
        mark('W');
        _await delay_ticks(1);
        mark('Z');
        if (v > 0) {
            return; /* must run clean q first */
        }
        mark('P'); /* not reached for v > 0 */
    } _clean {
        mark('q');
    }
    mark('R'); /* post-clean, must not run after return */
    return;
}

_async int loop_breaks(int limit)
{
    int sum = 0;

    for (int i = 0; i < limit; i++) {
        mark((char)('0' + i));
        _scope {
            mark('A');
            _scope {
                mark('B');
                sum += i;
                if (i == 1) {
                    mark('b');
                    break; /* clean inner d, outer e, then exit loop */
                }
                if (i == 0) {
                    mark('c');
                    continue; /* clean inner d, outer e, then continue */
                }
                mark('x'); /* skipped by break/continue paths */
            } _clean {
                mark('d');
            }
            mark('x'); /* skipped by break/continue */
        } _clean {
            mark('e');
        }
        mark('p'); /* skipped by break/continue */
    }

    mark('F');
    return sum;
}

_async int goto_out(int *out)
{
    int value = 0;

    mark('g');
    _scope {
        mark('h');
        _scope {
            mark('i');
            _await delay_ticks(1);
            value = 42;
            mark('j');
            goto after; /* leaves both scopes: clean k, l first */
        } _clean {
            mark('k');
        }
        mark('x'); /* skipped by goto */
    } _clean {
        mark('l');
    }
    mark('y'); /* skipped by goto */
after:
    mark('z');
    *out = value;
    return value;
}

_async void early_driver(int *out)
{
    int r1 = _await early_return(3);
    _await early_void(1);
    int r2 = _await loop_breaks(3);
    int r3 = _await goto_out(&out[3]);

    out[0] = r1;
    out[1] = r2;
    out[2] = r3;
    return;
}

int main(void)
{
    static const char expected[] = "ABCDdeVWZq0ABcde1ABbdeFghijklz";
    int out[4] = { -1, -1, -1, -1 };
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, early_driver, out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(strcmp(g_trace, expected) == 0);
    CHECK(strlen(g_trace) == strlen(expected));
    CHECK(out[0] == 13);
    CHECK(out[1] == 1);
    CHECK(out[2] == 42);
    CHECK(out[3] == 42);
    CHECK(s.now == 3);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 5 && s.free_obj == 5);
    CHECK(s.alloc_data == 5 && s.free_data == 5);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 17_clean_early_exit\n");
    return 0;
}

#include "17_clean_early_exit.c.coro"
