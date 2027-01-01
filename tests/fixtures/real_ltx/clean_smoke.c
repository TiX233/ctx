/*
 * clean_smoke.c - real-ltx integration fixture for _scope/_clean cancellation.
 *
 * Compiled with the REAL examples/ltx/ltx.c + ctx/ctx.c and the test-only
 * virtual-clock platform layer in tests/support/ltx_test_config, driven by
 * tests/support/real_ltx_clean_main.c.  The fixture is NOT self-contained: the
 * driver owns virtual time, the idle hook (longjmp at the end) and the pool
 * drain, and calls real_ltx_clean_start(phase) / real_ltx_clean_verify(phase)
 * for each phase.  Phases run sequentially with monotonically increasing
 * virtual tick; all dynamic coroutines must be gone before the next phase.
 *
 * Phases:
 *   0  normal nested/sequential scopes + dynamic child (static root object):
 *      clean order, return value, ctx_clean_num reset to 0 on completion.
 *   1  pause then destroy a dynamic parent -> dynamic child chain while both
 *      are suspended inside nested scopes: pause removes the chain from the
 *      ltx queues, destroy runs leaf->root clean ('d' child, 'm' inner, 'a'
 *      outer) with no post-await/post-clean business; the child delay(10) is
 *      gone so the scheduler ends at tick +4.
 *   2  pause then destroy a task that has NO _scope while it is suspended in
 *      delay(50): pause removes the stale 50-tick alarm, destroy skips the
 *      cleanup callback because the low clean bits are 0 (no-scope tasks have
 *      no clean state), and post-await business never runs.
 *   3  pause then destroy a task suspended in wait_topic(timeout=100) inside a
 *      scope, then publish the topic: pause removes the subscription and
 *      timeout alarm, no stale wake-up, destroy runs clean once, scheduler ends
 *      at tick +1.
 *   4  pause then destroy a READY parent whose child already completed
 *      (fast_child completed inline and is still linked as parent->son).
 *      Exercises round-3 pause/destroy separation: pause removes the READY
 *      parent topic and the completed child from scheduling (ltx queues are
 *      already quiescent before destroy); destroy cleans the still-active
 *      parent scope, skips the completed child's callback (low clean bits 0),
 *      frees the whole chain, and the freed pool blocks can be reused by a new
 *      task that runs exactly once.
 *   5  pause then destroy via the static child handle of an _await_static call
 *      while the dynamic parent chain is suspended: pause climbs child ->
 *      dynamic parent and removes the child's alarm; destroy cleans static
 *      child then parent, clears the static object's links and leaves its frame
 *      intact. A repeated pause/destroy is a safe no-op (low clean bits are 0,
 *      so the callback is skipped).
 *
 * Direct ltx-internal assertions (topic queue / alarm list) are used inside the
 * cancel drivers to prove the physical detach performed by ctx_coro_pause
 * BEFORE ctx_coro_destroy; destroy no longer detaches scheduling. They are
 * valid for the single-core ltx build used by this test config.
 */
#include "ltx.h"
#include "ctx.h"

#include <stdio.h>
#include <string.h>

#if (ltx_cfg_CORE_NUM != 1)
#error "clean_smoke.c requires the single-core ltx test configuration"
#endif

#include "clean_smoke.c.coro.h"

/* ltx.c single-core globals (not in ltx.h); used only for detach assertions. */
extern struct ltx_Topic_stu ltx_sys_topic_queue;
extern struct ltx_Topic_stu *ltx_sys_topic_queue_tail;
extern struct ltx_Alarm_stu ltx_sys_alarm_list;

/* ------------------------------------------------------------------------- */
/* Trace and check helpers                                                    */
/* ------------------------------------------------------------------------- */

#define TRACE_CAP 64
static char g_trace[TRACE_CAP];
static int g_trace_len;
static int g_failures;
static int g_phase;

static void mark(char ch)
{
    if (g_trace_len < TRACE_CAP - 1) {
        g_trace[g_trace_len] = ch;
        g_trace_len++;
        g_trace[g_trace_len] = '\0';
    }
}

static void expect_impl(int ok, const char *text, int line)
{
    if (!ok) {
        printf("FAIL clean_smoke phase %d line %d: %s\n", g_phase, line, text);
        g_failures++;
    }
}

#define EXPECT(cond) expect_impl((cond) ? 1 : 0, #cond, __LINE__)

#define VCHECK(cond) do { \
    if (!(cond)) { \
        printf("FAIL clean_smoke phase %d line %d: %s\n", g_phase, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

/* After pause removed every stale timer/topic entry, and while the current
 * driver callback is running, both ltx queues must be empty. ctx_coro_destroy()
 * must not be needed for (and must not perform) this detach. */
static void expect_ltx_quiescent(void)
{
    EXPECT(ltx_sys_topic_queue.next == NULL);
    EXPECT(ltx_sys_topic_queue_tail == &ltx_sys_topic_queue);
    EXPECT(ltx_sys_alarm_list.next == NULL);
}

/* ------------------------------------------------------------------------- */
/* Static coroutine objects (frames remain readable after cancellation)       */
/* ------------------------------------------------------------------------- */

_co_static_obj(g_normal_obj, normal_task);
_co_static_obj(g_static_child, static_child_task);

/* ------------------------------------------------------------------------- */
/* Phase 0: normal nested scopes                                              */
/* ------------------------------------------------------------------------- */

static int g_normal_out;
static void *g_normal_frame;

_async int clean_child(int v)
{
    mark('c');
    _scope {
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
        value = _await clean_child(4);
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

/* ------------------------------------------------------------------------- */
/* Phase 1: nested scopes cancelled with a dynamic parent -> child chain      */
/* ------------------------------------------------------------------------- */

static struct coro_stu *g_cancel_parent_handle;
static int g_cancel_parent_res;
static int g_cancel_child_res;
static int g_cancel_parent_after_child;
static int g_cancel_parent_after_clean;
static int g_cancel_child_after_await;
static int g_cancel_child_after_clean;

_async void cancel_child(int id)
{
    mark('C');
    g_cancel_child_res = id;

    _scope {
        mark('D');
        _await delay_ticks(10);
        mark('E'); /* must not run after cancellation */
        g_cancel_child_after_await++;
    } _clean {
        mark('d');
        g_cancel_child_res = 0;
    }

    mark('F'); /* post-clean business, must not run after cancellation */
    g_cancel_child_after_clean++;
    return;
}

_async void cancel_parent(int id)
{
    mark('A');
    g_cancel_parent_res = id;

    _scope {
        mark('B');
        _scope {
            mark('N');
            _await cancel_child(id + 1);
            mark('X'); /* must not run after cancellation */
            g_cancel_parent_after_child++;
        } _clean {
            mark('m'); /* inner parent clean before outer clean */
        }
        mark('O'); /* skipped after cancellation */
    } _clean {
        mark('a');
        g_cancel_parent_res = 0;
    }

    mark('Y'); /* post-clean business, must not run after cancellation */
    g_cancel_parent_after_clean++;
    return;
}

_async void cancel_driver(int wait_ticks)
{
    mark('T');
    _await delay_ticks(wait_ticks);

    mark('K');
    EXPECT(g_cancel_parent_handle != NULL);
    if (g_cancel_parent_handle != NULL) {
        /* Before cancel: parent is in inner scope 2, child in scope 1, the
         * child is linked and its delay(10) alarm is armed. */
        EXPECT(g_cancel_parent_handle->son != NULL);
        EXPECT(g_cancel_parent_handle->ctx_clean_num == 2);
        EXPECT(g_cancel_parent_handle->son != NULL &&
               g_cancel_parent_handle->son->father == g_cancel_parent_handle);
        EXPECT(g_cancel_parent_handle->son != NULL &&
               g_cancel_parent_handle->son->ctx_clean_num == 1);
        EXPECT(ltx_sys_topic_queue.next == NULL);
        EXPECT(ltx_sys_alarm_list.next != NULL);
    }
    ctx_coro_pause(g_cancel_parent_handle);
    /* pause removed the child's delay(10) alarm and any queued topic. */
    expect_ltx_quiescent();
    ctx_coro_destroy(g_cancel_parent_handle);
    g_cancel_parent_handle = NULL;
    expect_ltx_quiescent();

    mark('Q');
    _await delay_ticks(1);
    mark('R');
    return;
}

/* ------------------------------------------------------------------------- */
/* Phase 2: task with no scope cancelled while suspended                      */
/* ------------------------------------------------------------------------- */

static struct coro_stu *g_noscope_handle;
static int g_noscope_before;
static int g_noscope_after;

_async void noscope_target(int id)
{
    mark('n');
    g_noscope_before = id;
    _await delay_ticks(50);
    mark('N'); /* must not run when destroyed during the await */
    g_noscope_after = id;
    return;
}

_async void noscope_driver(int wait_ticks)
{
    mark('d');
    _await delay_ticks(wait_ticks);

    mark('K');
    EXPECT(g_noscope_handle != NULL);
    /* The target's 50-tick alarm is the only armed timer right now. */
    EXPECT(ltx_sys_alarm_list.next != NULL);
    ctx_coro_pause(g_noscope_handle);
    /* pause removed the 50-tick alarm; destroy only releases the task. */
    expect_ltx_quiescent();
    ctx_coro_destroy(g_noscope_handle);
    g_noscope_handle = NULL;
    expect_ltx_quiescent();

    mark('Q');
    _await delay_ticks(1);
    mark('R');
    return;
}

/* ------------------------------------------------------------------------- */
/* Phase 3: task waiting on a topic with a long timeout is destroyed          */
/* ------------------------------------------------------------------------- */

static struct ltx_Topic_stu g_clean_topic;
static struct coro_stu *g_topic_handle;
static int g_topic_started;
static int g_topic_clean;
static int g_topic_after_await;
static int g_topic_after_clean;

_async void topic_target(int id)
{
    mark('w');
    g_topic_started = id;

    _scope {
        _await wait_topic(&g_clean_topic, 100);
        g_topic_after_await = id; /* must not run: destroyed while waiting */
        mark('W');
    } _clean {
        mark('c');
        g_topic_clean++;
    }

    mark('X'); /* post-clean business, must not run after destroy */
    g_topic_after_clean = id;
    return;
}

_async void topic_driver(int unused)
{
    (void)unused;
    mark('d');
    EXPECT(g_topic_handle != NULL);
    /* Before cancel: the target is subscribed to g_clean_topic and its
     * 100-tick timeout alarm is armed. */
    EXPECT(g_clean_topic.subscriber_head.next != NULL);
    EXPECT(ltx_sys_alarm_list.next != NULL);
    ctx_coro_pause(g_topic_handle);
    /* pause must detach the timeout alarm AND the topic subscription before
     * destroy is called; destroy itself does no scheduling detach. */
    expect_ltx_quiescent();
    EXPECT(g_clean_topic.subscriber_head.next == NULL);
    ctx_coro_destroy(g_topic_handle);
    g_topic_handle = NULL;
    expect_ltx_quiescent();
    EXPECT(g_clean_topic.subscriber_head.next == NULL);

    mark('D');
    ltx_Topic_publish(&g_clean_topic); /* no stale waiter may react */
    mark('P');

    _await delay_ticks(1);
    mark('R');
    return;
}

/* ------------------------------------------------------------------------- */
/* Phase 4: READY parent with an already-completed child is destroyed         */
/* ------------------------------------------------------------------------- */

static struct coro_stu *g_ready_handle;
static int g_target_started;
static int g_target_clean;
static int g_after_child;
static int g_after_clean;
static int g_child_ran;
static int g_child_clean;
static int g_reuse_runs;
static int g_reuse_id;
static int g_reuse_clean;
static int g_reuse_after_await;
static int g_reuse_after_clean;

_async void fast_child(int v)
{
    /* No suspension inside this child/scope: it completes inline while the
     * parent awaits it, so the parent becomes READY with this object still
     * linked as parent->son. */
    mark('f');
    g_child_ran = v;
    _scope {
        g_child_ran = v;
    } _clean {
        mark('c');
        g_child_clean++;
    }
    return;
}

_async void ready_target(int id)
{
    mark('T');
    g_target_started = id;

    _scope {
        _await fast_child(id + 1);
        g_after_child = id; /* must not run after destroy */
        mark('a');
    } _clean {
        mark('x');
        g_target_clean++;
    }

    mark('A'); /* post-clean business, must not run after destroy */
    g_after_clean = id;
    return;
}

_async void reuse_task(int id)
{
    mark('R');
    g_reuse_runs++;
    g_reuse_id = id;

    _scope {
        mark('r');
        _await delay_ticks(1);
        g_reuse_after_await = id;
        mark('A');
    } _clean {
        mark('q');
        g_reuse_clean++;
    }

    mark('F');
    g_reuse_after_clean = id;
    return;
}

_async void ready_driver(int unused)
{
    struct coro_stu *target = g_ready_handle;
    int child_father_ok;
    int child_done;

    (void)unused;
    mark('D');
    EXPECT(target != NULL);
    if (target == NULL) {
        return;
    }

    /* The target ran first: it is READY (its own alarm topic is the only
     * queued event) and its child completed inline, still linked. */
    child_father_ok = (target->son != NULL && target->son->father == target);
    child_done = (target->son != NULL && target->son->ctx_clean_num == 0);
    EXPECT(child_father_ok);
    EXPECT(child_done);
    EXPECT(target->ctx_clean_num == 1);            /* active scope id */
    EXPECT(target->son != NULL);                    /* completed child held */
    EXPECT(ltx_sys_topic_queue.next == &target->alarm_next_run.topic);
    EXPECT(ltx_sys_topic_queue_tail == &target->alarm_next_run.topic);
    EXPECT(ltx_sys_alarm_list.next == NULL);

    ctx_coro_pause(target);
    g_ready_handle = NULL;
    /* pause must physically unlink the READY parent topic and pause the
     * completed child before destroy; no stale queue entry may survive. */
    expect_ltx_quiescent();
    ctx_coro_destroy(target);
    expect_ltx_quiescent();
    mark('E');

    /* Pool blocks freed by the destroy are normally reused here; the new task
     * must run exactly once. */
    _start_async(NULL, reuse_task, 9);
    return;
}

/* ------------------------------------------------------------------------- */
/* Phase 5: static _await_static child cancelled through its static handle    */
/* ------------------------------------------------------------------------- */

static void *g_static_child_frame;
static int g_static_parent_res;
static int g_static_child_res;
static int g_static_parent_clean;
static int g_static_child_clean;
static int g_static_parent_after_child;
static int g_static_parent_after_clean;
static int g_static_child_after_await;
static int g_static_child_after_clean;

_async int static_child_task(int v)
{
    mark('S');
    g_static_child_res = v;

    _scope {
        mark('s');
        _await delay_ticks(10);
        g_static_child_after_await = v; /* must not run after cancellation */
        mark('X');
    } _clean {
        mark('c');
        g_static_child_clean++;
        g_static_child_res = 0;
    }

    mark('Y'); /* post-clean business, must not run after cancellation */
    g_static_child_after_clean = v;
    return v + 1;
}

_async void static_parent_task(int id)
{
    mark('P');
    g_static_parent_res = id;

    _scope {
        mark('p');
        int got = _await_static(&g_static_child) static_child_task(id + 1);
        g_static_parent_after_child = got; /* must not run after cancellation */
        mark('A');
    } _clean {
        mark('C');
        g_static_parent_clean++;
        g_static_parent_res = 0;
    }

    mark('Z'); /* post-clean business, must not run after cancellation */
    g_static_parent_after_clean = id;
    return;
}

_async void static_driver(int wait_ticks)
{
    mark('d');
    _await delay_ticks(wait_ticks);

    mark('K');
    /* Child handle: pause and destroy must both climb the valid parent<->son
     * links to the dynamic parent root; destroy cleans the static child first. */
    EXPECT(g_static_child.father != NULL);
    EXPECT(g_static_child.son == NULL);
    EXPECT(g_static_child.ctx_clean_num == 1);
    EXPECT(ltx_sys_alarm_list.next != NULL); /* static child's delay(10) */
    ctx_coro_pause(&g_static_child);
    expect_ltx_quiescent();
    ctx_coro_destroy(&g_static_child);
    expect_ltx_quiescent();
    EXPECT(g_static_child.father == NULL);
    EXPECT(g_static_child.son == NULL);
    EXPECT(g_static_child.prv_data == g_static_child_frame);
    EXPECT((g_static_child.ctx_clean_num & 0x8000) != 0);
    EXPECT((g_static_child.ctx_clean_num & 0x7FFF) == 0);
    EXPECT(g_static_parent_clean == 1);
    EXPECT(g_static_child_clean == 1);

    /* Repeating pause/destroy on the already-cleaned static object must be a
     * safe no-op: low clean bits are 0, so the callback is skipped; no second
     * clean, links stay clear, frame stays intact. */
    ctx_coro_pause(&g_static_child);
    expect_ltx_quiescent();
    ctx_coro_destroy(&g_static_child);
    expect_ltx_quiescent();
    EXPECT(g_static_parent_clean == 1);
    EXPECT(g_static_child_clean == 1);
    EXPECT(g_static_child.father == NULL);
    EXPECT(g_static_child.son == NULL);
    EXPECT(g_static_child.prv_data == g_static_child_frame);

    mark('Q');
    _await delay_ticks(1);
    mark('R');
    return;
}

/* ------------------------------------------------------------------------- */
/* Phase dispatch                                                             */
/* ------------------------------------------------------------------------- */

static void reset_common(int phase)
{
    int i;
    g_phase = phase;
    g_failures = 0;
    g_trace_len = 0;
    for (i = 0; i < TRACE_CAP; i++) {
        g_trace[i] = '\0';
    }
}

static void reset_phase0(void)
{
    g_normal_out = -1;
    g_normal_frame = g_normal_obj.prv_data;
}

static void reset_phase1(void)
{
    g_cancel_parent_handle = NULL;
    g_cancel_parent_res = 0;
    g_cancel_child_res = 0;
    g_cancel_parent_after_child = 0;
    g_cancel_parent_after_clean = 0;
    g_cancel_child_after_await = 0;
    g_cancel_child_after_clean = 0;
}

static void reset_phase2(void)
{
    g_noscope_handle = NULL;
    g_noscope_before = 0;
    g_noscope_after = 0;
}

static void reset_phase3(void)
{
    g_topic_handle = NULL;
    g_topic_started = 0;
    g_topic_clean = 0;
    g_topic_after_await = 0;
    g_topic_after_clean = 0;
    memset(&g_clean_topic, 0, sizeof(g_clean_topic));
}

static void reset_phase4(void)
{
    g_ready_handle = NULL;
    g_target_started = 0;
    g_target_clean = 0;
    g_after_child = 0;
    g_after_clean = 0;
    g_child_ran = 0;
    g_child_clean = 0;
    g_reuse_runs = 0;
    g_reuse_id = 0;
    g_reuse_clean = 0;
    g_reuse_after_await = 0;
    g_reuse_after_clean = 0;
}

static void reset_phase5(void)
{
    g_static_child_frame = g_static_child.prv_data;
    g_static_parent_res = 0;
    g_static_child_res = 0;
    g_static_parent_clean = 0;
    g_static_child_clean = 0;
    g_static_parent_after_child = 0;
    g_static_parent_after_clean = 0;
    g_static_child_after_await = 0;
    g_static_child_after_clean = 0;
    g_static_child.ctx_clean_num = 0;
    g_static_child.father = NULL;
    g_static_child.son = NULL;
    g_static_child.step = 0;
}

int real_ltx_clean_phase_count(void)
{
    return 6;
}

TickType_t real_ltx_clean_expected_tick(int phase)
{
    static const TickType_t expected[] = { 4, 8, 11, 12, 13, 16 };
    if (phase < 0 || phase >= 6) {
        return 0;
    }
    return expected[phase];
}

void real_ltx_clean_start(int phase)
{
    reset_common(phase);
    switch (phase) {
    case 0:
        reset_phase0();
        _start_async(&g_normal_obj, normal_task, &g_normal_out);
        break;
    case 1:
        reset_phase1();
        g_cancel_parent_handle = _start_async(NULL, cancel_parent, 1);
        _start_async(NULL, cancel_driver, 3);
        break;
    case 2:
        reset_phase2();
        g_noscope_handle = _start_async(NULL, noscope_target, 5);
        _start_async(NULL, noscope_driver, 2);
        break;
    case 3:
        reset_phase3();
        g_topic_handle = _start_async(NULL, topic_target, 6);
        _start_async(NULL, topic_driver, 0);
        break;
    case 4:
        reset_phase4();
        g_ready_handle = _start_async(NULL, ready_target, 7);
        _start_async(NULL, ready_driver, 0);
        break;
    case 5:
        reset_phase5();
        _start_async(NULL, static_parent_task, 11);
        _start_async(NULL, static_driver, 2);
        break;
    default:
        break;
    }
}

int real_ltx_clean_verify(int phase)
{
    static const char *const expected_trace[] = {
        "ABcCdGxyzDeprqF",
        "ABNCDTKdmaQR",
        "ndKQR",
        "wdcDPR",
        "TfcDxERrAqF",
        "PpSsdKcCQR"
    };

    if (phase < 0 || phase >= 6) {
        return 2;
    }

    printf("real-ltx clean phase %d trace: %s (expected %s)\n",
           phase, g_trace, expected_trace[phase]);

    VCHECK(g_failures == 0);
    VCHECK(strcmp(g_trace, expected_trace[phase]) == 0);
    VCHECK(strlen(g_trace) == strlen(expected_trace[phase]));
    VCHECK(ltx_sys_topic_queue.next == NULL);
    VCHECK(ltx_sys_topic_queue_tail == &ltx_sys_topic_queue);
    VCHECK(ltx_sys_alarm_list.next == NULL);

    switch (phase) {
    case 0:
        VCHECK(g_normal_out == 5);
        VCHECK(g_normal_obj.ctx_clean_num == 0);
        VCHECK(g_normal_obj.father == NULL);
        VCHECK(g_normal_obj.son == NULL);
        VCHECK(g_normal_obj.prv_data == g_normal_frame);
        VCHECK(g_normal_obj.prv_data != NULL);
        break;
    case 1:
        VCHECK(g_cancel_parent_handle == NULL);
        VCHECK(g_cancel_parent_res == 0);
        VCHECK(g_cancel_child_res == 0);
        VCHECK(g_cancel_parent_after_child == 0);
        VCHECK(g_cancel_parent_after_clean == 0);
        VCHECK(g_cancel_child_after_await == 0);
        VCHECK(g_cancel_child_after_clean == 0);
        break;
    case 2:
        VCHECK(g_noscope_handle == NULL);
        VCHECK(g_noscope_before == 5);
        VCHECK(g_noscope_after == 0);
        break;
    case 3:
        VCHECK(g_topic_handle == NULL);
        VCHECK(g_topic_started == 6);
        VCHECK(g_topic_clean == 1);
        VCHECK(g_topic_after_await == 0);
        VCHECK(g_topic_after_clean == 0);
        VCHECK(g_clean_topic.subscriber_head.next == NULL);
        VCHECK(g_clean_topic.next == NULL);
        break;
    case 4:
        VCHECK(g_ready_handle == NULL);
        VCHECK(g_target_started == 7);
        VCHECK(g_child_ran == 8);
        VCHECK(g_child_clean == 1);      /* completed normally; not rerun on destroy */
        VCHECK(g_target_clean == 1);     /* destroyed while scope active */
        VCHECK(g_after_child == 0);
        VCHECK(g_after_clean == 0);
        VCHECK(g_reuse_runs == 1);
        VCHECK(g_reuse_id == 9);
        VCHECK(g_reuse_clean == 1);
        VCHECK(g_reuse_after_await == 9);
        VCHECK(g_reuse_after_clean == 9);
        break;
    case 5:
        VCHECK(g_static_parent_res == 0);
        VCHECK(g_static_child_res == 0);
        VCHECK(g_static_parent_clean == 1);
        VCHECK(g_static_child_clean == 1); /* one clean from cancel; second destroy is no-op */
        VCHECK(g_static_parent_after_child == 0);
        VCHECK(g_static_parent_after_clean == 0);
        VCHECK(g_static_child_after_await == 0);
        VCHECK(g_static_child_after_clean == 0);
        VCHECK(g_static_child.prv_data == g_static_child_frame);
        VCHECK(g_static_child.prv_data != NULL);
        VCHECK(g_static_child.father == NULL);
        VCHECK(g_static_child.son == NULL);
        VCHECK((g_static_child.ctx_clean_num & 0x8000) != 0);
        VCHECK((g_static_child.ctx_clean_num & 0x7FFF) == 0);
        break;
    default:
        return 2;
    }

    return 0;
}

#include "clean_smoke.c.coro"
