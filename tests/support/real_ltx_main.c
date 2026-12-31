/*
 * real_ltx_main.c - optional real-ltx integration driver.
 *
 * Runs tests/fixtures/real_ltx/smoke.c on the REAL examples/ltx/ltx.c +
 * ctx/ctx.c implementation, with the deterministic virtual tick from
 * tests/support/ltx_test_config. The scheduler never returns; when its queues
 * are empty it calls ltx_hook_idle_in with LTX_INFINITE_TICK, at which point
 * we longjmp back to main and verify the fixture's expectations.
 */
#include "ltx.h"
#include "ctx.h"

#include <stdio.h>
#include <setjmp.h>

void real_ltx_smoke_start(void);
int real_ltx_smoke_verify(void);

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

int main(void)
{
    int verify_rc;

    ctx_mem_pool_init();
    g_virtual_tick = 0;
    real_ltx_smoke_start();

    g_done_env_valid = 1;
    if (setjmp(g_done_env) == 0) {
        ltx_Sys_scheduler(0);
        /* The real scheduler is an infinite loop. */
        g_done_env_valid = 0;
        printf("FAIL: ltx_Sys_scheduler returned unexpectedly\n");
        return 30;
    }
    g_done_env_valid = 0;

    printf("real-ltx virtual tick: %u\n", (unsigned)g_virtual_tick);
    verify_rc = real_ltx_smoke_verify();
    if (verify_rc != 0) {
        return verify_rc;
    }
    if (g_virtual_tick != 22) {
        printf("FAIL real-ltx final tick: %u (expected 22)\n", (unsigned)g_virtual_tick);
        return 31;
    }

    printf("PASS real_ltx_smoke (real ltx+ctx, virtual tick=22)\n");
    return 0;
}
