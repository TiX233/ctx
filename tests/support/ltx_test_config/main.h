/*
 * Test-only main.h for building the REAL examples/ltx + ctx in tests.
 *
 * Replacements for the Windows example's main.h:
 *   - no <windows.h> dependency
 *   - ltx_config.h is provided next to this file and selects a virtual clock
 *     plus an idle hook that advances that clock (see ../real_ltx_main.c)
 */
#ifndef __MAIN_H__
#define __MAIN_H__

#include <stdint.h>
#include <stddef.h>
#include <stdio.h>

#endif /* __MAIN_H__ */
