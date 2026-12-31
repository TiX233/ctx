/*
 * 09_identifier_protection.c - identifier rewriting must not touch member
 * names, tags/types, strings, char constants, labels or goto targets.
 *
 * Deliberate name collisions:
 *   - parameter/local `len` vs struct member `.len` and `->len`;
 *   - tag `struct len` vs parameter `len`;
 *   - local variable `done` vs user label `done` (C keeps labels in a
 *     separate namespace; the translator must too);
 *   - words "len", "done", "record", "struct" inside string/char literals;
 *   - a normal (non-async) helper function name used in an expression.
 *
 * Self-checking: exit 0 + "PASS 09_identifier_protection".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

typedef struct record {
    int len;
    int count;
} record;

struct len {
    int len;
};

#include "09_identifier_protection.c.coro.h"

static record g_rec;
static int g_sum;

static int helper(int v)
{
    return v + 1;
}

_async int ident_task(int len)
{
    record r;
    struct len tag_value;
    int done = 0;
    const char *s = "len done record struct";
    record *rp;
    int from_helper = helper(len);

    r.len = len;
    r.count = 0;
    tag_value.len = len + 1;

    while (!done) {
        _await delay_ticks(1);
        r.count++;
        if (r.count >= 2) {
            done = 1;
        }
    }

    if (s[0] == 'l') {
        r.len += tag_value.len;
    }
    r.len += from_helper;

    rp = &g_rec;
    rp->len = r.len;
    g_sum = rp->len + r.count;
    if (g_sum < 0) {
        goto done;
    }
    g_sum += 1;

done:
    return g_sum;
}

int main(void)
{
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    _start_async(NULL, ident_task, 5);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_sum == 20);
    CHECK(g_rec.len == 17);
    CHECK(s.now == 2);
    CHECK(s.live_dynamic == 0);
    CHECK(s.live_static == 0);
    CHECK(s.waiting_topics == 0);
    CHECK(s.alloc_obj == 1 && s.free_obj == 1);
    CHECK(s.alloc_data == 1 && s.free_data == 1);
    CHECK(s.errors == 0 && s.run_out == 0);

    printf("PASS 09_identifier_protection\n");
    return 0;
}

#include "09_identifier_protection.c.coro"
