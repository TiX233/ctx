/*
 * Test-only ltx_config.h for tests/test_co_trans_real_ltx.py.
 *
 * It keeps the real ltx V4 scheduler, ctx state machine, pools and wait
 * primitives, but replaces the platform layer with:
 *   - a virtual tick owned by real_ltx_main.c
 *   - no-op critical sections (single core, single thread)
 *   - ltx_cfg_USE_IDLE_SLEEP + an idle hook that advances virtual time
 *
 * Deliberately separate from the example ltx_config directories so published
 * examples remain untouched; no Windows/thread dependency.
 */
#ifndef __LTX_CONFIG_H__
#define __LTX_CONFIG_H__

#include <stdint.h>

typedef uint32_t TickType_t;
#define LTX_MAX_TICK                    ((TickType_t)-2)
#define LTX_INFINITE_TICK               ((TickType_t)-1)

#define ltx_cfg_CORE_NUM                1

/* Single-threaded test harness. */
typedef int spin_type_t;
#define _LTX_CRITICAL_INTO()            do { } while (0)
#define _LTX_CRITICAL_OUTO()            do { } while (0)

/* The scheduler calls ltx_hook_idle_in(core_id, sleep_ticks) when its queues
 * are empty. The harness advances the virtual tick (or jumps out at the end). */
#define ltx_cfg_USE_IDLE_SLEEP
void ltx_test_idle_in(uint8_t core_id, TickType_t sleep_ticks);
#define ltx_hook_idle_in(core_id, sleep_ticks)   ltx_test_idle_in((core_id), (sleep_ticks))
#define _LTX_SET_SCHEDULE_FLAG()        do { } while (0)

/* Virtual tick from real_ltx_main.c. */
TickType_t ltx_test_get_tick(void);
#define ltx_Sys_get_tick()              ltx_test_get_tick()

/* The real code is compiled with GCC on the host; keep the same conventions as
 * the MinGW configuration used by the example projects. */
#define ltx_section(x)                  __attribute__((section(x)))
#define ltx_used                        __attribute__((used))
#define ltx_align(n)                    __attribute__((aligned(n)))
#define ltx_weak
#define ltx_inline                      static __inline
#define LTX_API

#endif /* __LTX_CONFIG_H__ */
