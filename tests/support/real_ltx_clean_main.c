/*
 * real_ltx_clean_main.c - multi-phase real-ltx driver for the clean/cancel
 * integration fixture tests/fixtures/real_ltx/clean_smoke.c.
 *
 * It runs the REAL examples/ltx/ltx.c scheduler + ctx/ctx.c state machine with
 * the deterministic virtual clock from tests/support/ltx_test_config.  The
 * scheduler never returns: when both the topic queue and the alarm list are
 * empty it calls ltx_hook_idle_in(core_id, LTX_INFINITE_TICK), at which point
 * we longjmp back to main, check the virtual tick and let the fixture verify
 * trace/state, then start the next phase.  Dynamic pools are NOT reinitialised
 * between phases; after the last phase the driver drains all
 * CO_MAX_POOL_COUNT objects and frames to prove that no dynamic coroutine or
 * frame leaked (a leak would block in ctx_mem_run_out and hit the test
 * timeout instead of passing silently).
 */
#include "ltx.h"
#include "ctx.h"

#include <stdio.h>
#include <setjmp.h>

#if (ltx_cfg_CORE_NUM != 1)
#error "real_ltx_clean_main.c requires the single-core ltx test configuration"
#endif

int real_ltx_clean_phase_count(void);
void real_ltx_clean_start(int phase);
int real_ltx_clean_verify(int phase);
TickType_t real_ltx_clean_expected_tick(int phase);

static TickType_t g_virtual_tick;
static jmp_buf g_done_env;
static int g_done_env_valid;

TickType_t ltx_test_get_tick(void)
{
    return g_virtual_tick;
}

void ltx_test_idle_in(uint8_t core_id, TickType_t sleep_ticks)
{
    (void)core_id;
    if (sleep_ticks == LTX_INFINITE_TICK) {
        if (g_done_env_valid) {
            longjmp(g_done_env, 1);
        }
        /* Should not happen in normal tests; avoid spinning forever. */
        g_virtual_tick += 1;
        return;
    }
    if (sleep_ticks == 0) {
        g_virtual_tick += 1;
    } else {
        g_virtual_tick += sleep_ticks;
    }
}

/* Allocate every pool block at once; with no leaks this must succeed.  A
 * leaked block makes one of the allocations call ctx_mem_run_out(), which in
 * production ctx spins forever; the Python test timeout then reports a hang
 * together with the already-printed phase lines. */
static int drain_pools(void)
{
    void *objects[CO_MAX_POOL_COUNT];
    void *frames[CO_MAX_POOL_COUNT];
    int i;

    printf("real-ltx clean: draining pools (%d objects + %d frames)\n",
           CO_MAX_POOL_COUNT, CO_MAX_POOL_COUNT);
    for (i = 0; i < CO_MAX_POOL_COUNT; i++) {
        objects[i] = ctx_mem_alloc((uint32_t)sizeof(struct coro_stu));
        if (objects[i] == NULL) {
            printf("FAIL real-ltx clean: ctx_mem_alloc returned NULL at object %d\n", i);
            return 1;
        }
    }
    for (i = 0; i < CO_MAX_POOL_COUNT; i++) {
        frames[i] = ctx_mem_data_alloc((uint32_t)CO_MAX_PRVDATA_SIZE);
        if (frames[i] == NULL) {
            printf("FAIL real-ltx clean: ctx_mem_data_alloc returned NULL at frame %d\n", i);
            return 1;
        }
    }
    for (i = 0; i < CO_MAX_POOL_COUNT; i++) {
        ctx_mem_free(objects[i]);
        ctx_mem_data_free(frames[i]);
    }
    return 0;
}

int main(void)
{
    int phases = real_ltx_clean_phase_count();
    int phase;

    if (phases < 1) {
        printf("FAIL real-ltx clean: no phases configured\n");
        return 1;
    }

    ctx_mem_pool_init();
    g_virtual_tick = 0;

    for (phase = 0; phase < phases; phase++) {
        TickType_t expected;
        int verify_rc;

        real_ltx_clean_start(phase);

        g_done_env_valid = 1;
        if (setjmp(g_done_env) == 0) {
            ltx_Sys_scheduler(0);
            /* The real scheduler is an infinite loop. */
            g_done_env_valid = 0;
            printf("FAIL real-ltx clean: ltx_Sys_scheduler returned unexpectedly in phase %d\n",
                   phase);
            return 30;
        }
        g_done_env_valid = 0;

        expected = real_ltx_clean_expected_tick(phase);
        printf("real-ltx clean phase %d virtual tick: %u (expected %u)\n",
               phase, (unsigned)g_virtual_tick, (unsigned)expected);
        if (g_virtual_tick != expected) {
            printf("FAIL real-ltx clean phase %d final tick: %u (expected %u)\n",
                   phase, (unsigned)g_virtual_tick, (unsigned)expected);
            return 31;
        }

        verify_rc = real_ltx_clean_verify(phase);
        if (verify_rc != 0) {
            printf("FAIL real-ltx clean phase %d verify returned %d\n", phase, verify_rc);
            return 40 + phase;
        }
    }

    if (drain_pools() != 0) {
        return 50;
    }

    printf("PASS real_ltx_clean (real ltx+ctx, %d phases, virtual tick=%u)\n",
           phases, (unsigned)g_virtual_tick);
    return 0;
}
