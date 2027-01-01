/*
 * 15_clean_normal_nested.c - normal (non-cancelled) nested/sequential scopes.
 *
 * Covers:
 *   - nested _scope/_clean blocks whose bodies suspend at awaits;
 *   - sequential scopes in one async task;
 *   - a child coroutine that has its own scope and clean block;
 *   - normal clean order (inner clean before outer clean), and no clean running
 *     before its scope body has finished;
 *   - ctx_clean_num reset to 0 on normal completion, observed on a static
 *     coroutine object after the scheduler is idle.
 *
 * Self-checking: exit 0 + "PASS 15_clean_normal_nested".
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

#include "15_clean_normal_nested.c.coro.h"

/* Static root so its ctx_clean_num / frame remain observable after completion. */
_co_static_obj(g_normal_obj, normal_task);

_async int child_clean(int v)
{
    _scope {
        mark('c');
        _await delay_ticks(1);
        mark('C');
    } _clean {
        mark('d');
    }
    return v + 1;
}

_async void normal_task(int *out)
{
    int value = 0;

    mark('A');
    _scope {
        mark('B');
        value = _await child_clean(4);
        mark('G');

        _scope {
            mark('x');
            _await delay_ticks(2);
            mark('y');
        } _clean {
            mark('z');
        }

        mark('D');
    } _clean {
        mark('e');
    }

    _scope {
        mark('p');
        _await delay_ticks(1);
        mark('r');
    } _clean {
        mark('q');
    }

    mark('F');
    *out = value;
    return;
}

int main(void)
{
    static const char expected[] = "ABcCdGxyzDeprqF";
    int out = -1;
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(&g_normal_obj, normal_task, &out);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(out == 5);
    CHECK(strcmp(g_trace, expected) == 0);
    CHECK(strlen(g_trace) == strlen(expected));
    CHECK(s.now == 4);
    CHECK(ctx_test_coro_clean_num(&g_normal_obj) == 0);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 1); /* the static root object is intentionally retained */
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 1 && s.free_obj == 1);
    CHECK(s.alloc_data == 1 && s.free_data == 1);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 15_clean_normal_nested\n");
    return 0;
}

#include "15_clean_normal_nested.c.coro"
