/*
 * 22_clean_static_lifecycle.c - static-object lifecycle edge cases.
 *
 * Contract: ctx_coro_pause() must precede ctx_coro_destroy() (destroy no longer
 * detaches scheduling), including repeated destroy calls.
 *
 * Covers:
 *   - pausing/destroying a never-started static object (callback == NULL, no
 *     task-table entry): both are safe no-ops, leave the object/links untouched
 *     and do not run any cleanup or count a cleanup step;
 *   - a static root that completes normally (its clean runs once, ctx_clean_num
 *     resets to 0), then pause/destroy(&obj): the low clean bits are 0, so the
 *     cleanup callback is skipped (no high bit set, no cleanup step), the
 *     static frame remains intact, and the task-table record is removed
 *     (live_static 0);
 *   - repeating pause/destroy(&obj) on the now-forgotten static root: pause is
 *     a safe no-op for an untracked object, destroy skips the callback (low
 *     clean bits 0), no crash, no double free, no additional clean execution;
 *     links stay NULL and the static storage remains readable.
 *
 * Self-checking: exit 0 + "PASS 22_clean_static_lifecycle".
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

#include "22_clean_static_lifecycle.c.coro.h"

_co_static_obj(g_never_started, never_started_task);
_co_static_obj(g_completed_obj, completed_task);

static int g_uninit_clean;
static int g_completed_clean;
static int g_completed_done;
static int g_completed_value;
static int g_steps_after_completion;
static int g_steps_after_destroy1;
static int g_steps_after_destroy2;

_async void never_started_task(int id)
{
    _scope {
        g_uninit_clean += id;
        _await delay_ticks(1);
    } _clean {
        g_uninit_clean += 100;
    }
    return;
}

_async int completed_task(int id)
{
    int value = 0;

    _scope {
        _await delay_ticks(1);
        value = id + 5;
    } _clean {
        g_completed_clean++;
    }

    g_completed_value = value;
    g_completed_done = 1;
    return value;
}

int main(void)
{
    void *uninit_frame;
    void *completed_frame;
    int rc;
    struct ctx_test_stats s;

    ctx_test_reset();
    ctx_mem_pool_init();

    g_uninit_clean = 0;
    g_completed_clean = 0;
    g_completed_done = 0;
    g_completed_value = 0;
    g_steps_after_completion = 0;
    g_steps_after_destroy1 = 0;
    g_steps_after_destroy2 = 0;

    /* 1. Never-started static object: no callback, no task record. */
    uninit_frame = g_never_started.prv_data;
    CHECK(uninit_frame != NULL);
    ctx_coro_pause(&g_never_started);
    ctx_coro_destroy(&g_never_started);
    CHECK(g_uninit_clean == 0);
    CHECK(ctx_test_coro_clean_num(&g_never_started) == 0);
    CHECK(g_never_started.prv_data == uninit_frame);
    CHECK(g_never_started.father == NULL);
    CHECK(g_never_started.son == NULL);
    s = ctx_test_get_stats();
    CHECK(s.live_static == 0);
    CHECK(s.live_dynamic == 0);
    CHECK(s.alloc_obj == 0 && s.free_obj == 0);
    CHECK(s.errors == 0);

    /* 2. Static root completes normally; clean runs once and state resets. */
    completed_frame = g_completed_obj.prv_data;
    CHECK(completed_frame != NULL);

    _start_async(&g_completed_obj, completed_task, 7);
    rc = ctx_test_run(10000);
    s = ctx_test_get_stats();

    CHECK(rc == 0);
    CHECK(g_completed_done == 1);
    CHECK(g_completed_value == 12);
    CHECK(g_completed_clean == 1);
    CHECK(ctx_test_coro_clean_num(&g_completed_obj) == 0);
    CHECK(g_completed_obj.prv_data == completed_frame);
    CHECK(s.now == 1);
    CHECK(s.live_static == 1); /* completed static root still tracked */
    CHECK(s.live_dynamic == 0);
    CHECK(s.alloc_obj == 0 && s.free_obj == 0);
    CHECK(s.alloc_data == 0 && s.free_data == 0);
    CHECK(s.errors == 0);
    g_steps_after_completion = (int)s.steps;

    /* 3. Pause/destroy completed static root. Low clean bits are 0, so the
     *    callback is skipped: no cleanup step, no clean rerun, no high bit. */
    ctx_coro_pause(&g_completed_obj);
    ctx_coro_destroy(&g_completed_obj);
    g_steps_after_destroy1 = (int)ctx_test_get_stats().steps;
    CHECK(g_completed_clean == 1);
    CHECK(g_completed_done == 1);
    CHECK(g_completed_value == 12);
    CHECK(g_completed_obj.prv_data == completed_frame);
    CHECK(g_completed_obj.father == NULL);
    CHECK(g_completed_obj.son == NULL);
    CHECK(ctx_test_coro_clean_num(&g_completed_obj) == 0);
    s = ctx_test_get_stats();
    CHECK(s.live_static == 0); /* task-table entry removed */
    CHECK(s.live_dynamic == 0);
    CHECK(s.alloc_obj == 0 && s.free_obj == 0);
    CHECK(s.errors == 0);
    CHECK(g_steps_after_destroy1 == g_steps_after_completion);

    /* 4. Repeated pause/destroy of the forgotten static root: safe, no clean
     *    rerun and no cleanup step. */
    ctx_coro_pause(&g_completed_obj);
    ctx_coro_destroy(&g_completed_obj);
    g_steps_after_destroy2 = (int)ctx_test_get_stats().steps;
    CHECK(g_completed_clean == 1);
    CHECK(g_completed_obj.prv_data == completed_frame);
    CHECK(g_completed_obj.father == NULL);
    CHECK(g_completed_obj.son == NULL);
    s = ctx_test_get_stats();
    CHECK(s.live_static == 0);
    CHECK(s.live_dynamic == 0);
    CHECK(s.alloc_obj == 0 && s.free_obj == 0);
    CHECK(s.errors == 0);
    CHECK(g_steps_after_destroy2 == g_steps_after_completion);

    printf("PASS 22_clean_static_lifecycle\n");
    return 0;
}

#include "22_clean_static_lifecycle.c.coro"
