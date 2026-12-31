#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deterministic generator of self-contained C programs for differential tests.

Every generated program is written in the C subset of
the supported statement/suspension subset described in
``docs/翻译脚本安全与验证.md`` and is *dual-mode*:

* **Synchronous reference** (``-DCTX_TEST_SYNC``): the runtime header's empty
  ``_async``/``_await``/``_yield``/``_await_static``/``_var_*`` macros turn the
  async functions into ordinary C; ``main`` calls ``root()`` directly and the
  generated ``.coro``/``.coro.h`` are not included.
* **Coroutine build**: the source includes the generated ``.coro.h``/``.coro``
  and ``main`` launches the single ``_async void root(void)`` root through the
  deterministic ``ctx_test_runtime`` scheduler.  Because
  ``_start_async(NULL, root)`` would need a variadic argument under
  ``-pedantic`` (GNU ``##__VA_ARGS__``), the driver calls
  ``_co_root(NULL, NULL)`` -- the same expansion without the GNU extension.
  The ``_start_async`` path with parameters is covered by ``tests/fixtures``.

Both builds execute exactly the same sequential program, so they must produce
byte-identical stdout and exit code 0.  The coroutine build additionally checks
that the runtime finished cleanly (no step-limit hit, no pool run-out, no
runtime errors, no leaked dynamic coroutine, one live static object).

Generator guarantees (by construction, not by search):

* only one root task, ``_async void root(void)``; helpers are
  ``_async int helper0/1/2(...)`` and calls only go to lower-numbered helpers
  (``helper2 -> helper1 -> helper0``; root may call all three);
* deterministic output only (no time, pointers, addresses or unspecified
  order); every loop is bounded by a small constant; no arrays/VLA/pointer
  arithmetic/division or modulo by zero/signed overflow; every local is
  initialised at its declaration and every expression read is defined;
* all local and parameter names are unique within a function (the spec forbids
  shadowing/redeclaration); some locals and parameters deliberately share
  their spelling with struct members (``val``/``tag``/``cnt``) to exercise
  identifier rewriting vs. member/designator names;
* no ``static`` locals in async functions, no ``_var_local`` (the safe but
  subtle cases live in fixtures/unit tests), no local arrays or aggregate
  promotion initialisers, no preprocessing directives in async bodies;
* optional features (const await receiver, ``_await_static`` reuse, address
  escape, pointer/member lvalues, global subscripts, built-in ``delay_ticks``,
  root early return) are spread deterministically over seeds so every default
  seed still covers the required core and the union covers the extras.

Public API::

    spec = generate_case(seed, source_name="case_1.c")
    spec.source        # complete C source, UTF-8 text, LF endings
    spec.source_name   # name used in the generated #include lines
    spec.compile_flags # extra compiler flags for the coroutine build
    spec.sync_compile_flags  # extra compiler flags for the sync build
    spec.features      # tuple of feature tags (see CORE_FEATURES)

Command line helper (dump one case for reproduction)::

    python tests/support/program_gen.py 7 --out <dir> --name case_7.c
"""

from __future__ import annotations

import argparse
import hashlib
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Iterable, Iterator

DEFAULT_SOURCE_NAME = "prog.c"
SYNC_DEFINE = "-DCTX_TEST_SYNC"
DEFAULT_CASE_COUNT = 50
DEFAULT_BASE_SEED = 0

# Async functions declared by every program.  ``root`` is the only root task.
ASYNC_FUNCTIONS = ("helper0", "helper1", "helper2", "root")

# Features present in every generated program.
CORE_FEATURES = frozenset(
    {
        "single_root_task",
        "void_root",
        "int_helpers",
        "nested_helper_chain",
        "helper_calls_lower_index_only",
        "local_live_across_await",
        "for_loop_with_variable",
        "for_init_declaration",
        "while_loop_with_variable",
        "do_while_loop_with_variable",
        "if_else",
        "switch_case",
        "switch_default",
        "switch_fallthrough",
        "switch_across_await",
        "switch_with_yield",
        "break_in_loop",
        "break_in_switch",
        "continue_in_for",
        "continue_in_while",
        "await_declaration_initializer",
        "await_simple_assignment_local",
        "await_simple_assignment_member",
        "await_discard",
        "yield",
        "yield_at_end_of_if_block",
        "nested_await",
        "early_return_in_helper",
        "root_tail_return",
        "string_literal",
        "member_access",
        "designated_initializer",
        "local_member_same_name",
        "keyword_text_in_string_and_comment",
        "non_async_helper_calls",
        "struct_parameter",
        "global_array",
        "global_struct",
    }
)

# Features present only for the seeds selected by ``_profile_for``.  The
# default contiguous seed set covers every one of them.
OPTIONAL_FEATURES = frozenset(
    {
        "const_await_declaration",
        "await_static_reuse",
        "address_escape_promotion",
        "pointer_member_lvalue",
        "global_member_and_subscript_lvalues",
        "builtin_delay_ticks",
        "root_early_return",
    }
)

ALL_FEATURES = CORE_FEATURES | OPTIONAL_FEATURES


@dataclass(frozen=True)
class ProgramSpec:
    """One generated differential test case.

    ``compile_flags`` are extra flags for the coroutine build (none by
    default); ``sync_compile_flags`` are the flags for the synchronous
    reference (just ``-DCTX_TEST_SYNC``).  ``source_name`` is the basename the
    source uses in its generated ``#include`` lines; callers that write the
    source under another name must write generated outputs under
    ``<source_name>.coro`` / ``<source_name>.coro.h`` in the same directory.
    """

    seed: int
    name: str
    source: str
    source_name: str = DEFAULT_SOURCE_NAME
    compile_flags: tuple[str, ...] = ()
    sync_compile_flags: tuple[str, ...] = (SYNC_DEFINE,)
    features: tuple[str, ...] = ()
    async_functions: tuple[str, ...] = ASYNC_FUNCTIONS

    @property
    def coro_name(self) -> str:
        return self.source_name + ".coro"

    @property
    def header_name(self) -> str:
        return self.source_name + ".coro.h"

    @property
    def source_sha256(self) -> str:
        return hashlib.sha256(self.source.encode("utf-8")).hexdigest()

    def write_to(self, directory: str | Path, *, name: str | None = None) -> Path:
        """Write the source into *directory* and return its path."""
        target = Path(directory) / (name or self.source_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="") as handle:
            handle.write(self.source)
        return target


@dataclass(frozen=True)
class _Profile:
    """Optional feature selection for one seed (deterministic, seed-derived)."""

    use_const_await: bool
    use_static_await: bool
    use_address_escape: bool
    use_pointer: bool
    use_global_lvalues: bool
    use_delay_ticks: bool
    root_early_return: bool


def _profile_for(seed: int) -> _Profile:
    """Pick optional features from the seed.

    Conditions use small moduli so any contiguous run of seeds (and therefore
    any default/base-seed + count configuration) hits every option.
    """
    return _Profile(
        use_const_await=seed % 3 == 0,
        use_static_await=seed % 2 == 0,
        use_address_escape=seed % 2 == 1,
        use_pointer=seed % 3 != 2,
        use_global_lvalues=seed % 2 == 0,
        use_delay_ticks=seed % 5 != 0,
        root_early_return=seed % 3 == 1,
    )


def _features_for(profile: _Profile) -> tuple[str, ...]:
    enabled = set(CORE_FEATURES)
    if profile.use_const_await:
        enabled.add("const_await_declaration")
    if profile.use_static_await:
        enabled.add("await_static_reuse")
    if profile.use_address_escape:
        enabled.add("address_escape_promotion")
    if profile.use_pointer:
        enabled.add("pointer_member_lvalue")
    if profile.use_global_lvalues:
        enabled.add("global_member_and_subscript_lvalues")
    if profile.use_delay_ticks:
        enabled.add("builtin_delay_ticks")
    if profile.root_early_return:
        enabled.add("root_early_return")
    return tuple(sorted(enabled))


# ---------------------------------------------------------------------------
# Identifier allocation
# ---------------------------------------------------------------------------

# Names that may be used for parameters/locals.  They intentionally include
# the struct member names (val/tag/cnt) so some locals share a member's
# spelling; the per-function allocator guarantees uniqueness anyway.
_LOCAL_NAME_POOL = (
    "val",
    "tag",
    "cnt",
    "acc",
    "idx",
    "tmp",
    "aux",
    "seedv",
    "step",
    "sum",
    "lim",
    "cur",
    "next",
    "rem",
    "base",
    "hold",
    "carry",
    "note",
    "mark",
    "key",
    "slot",
    "item",
    "first",
    "kept",
    "bufv",
    "mixv",
    "tickv",
    "flip",
    "mode",
    "pick",
)

# Program-level names a local/parameter must never shadow: called normal
# functions, globals, async entry points and the static object.  Struct tags
# are a separate namespace; "rec" is avoided only to keep generated code
# obviously unambiguous for readers and simple analyzers.
_RESERVED_NAMES = frozenset(
    {
        "rec",
        "root",
        "helper0",
        "helper1",
        "helper2",
        "main",
        "emit_int",
        "emit_str",
        "emit_nl",
        "mix",
        "bump",
        "g_buf",
        "g_rec",
        "static_helper_obj",
        "_prvdata_static_helper_obj",
    }
)


class _NameAllocator:
    """Allocate unique local/parameter names for one async function."""

    def __init__(self, rng: random.Random) -> None:
        self._rng = rng
        self._used: set[str] = set(_RESERVED_NAMES)
        self._pool: list[str] = list(_LOCAL_NAME_POOL)
        rng.shuffle(self._pool)

    def take(self, forced: str | None = None) -> str:
        if forced is not None:
            if forced in self._used:
                raise AssertionError(f"duplicate forced identifier: {forced}")
            self._used.add(forced)
            return forced
        while self._pool:
            candidate = self._pool.pop()
            if candidate not in self._used:
                self._used.add(candidate)
                return candidate
        raise AssertionError("local name pool exhausted; enlarge _LOCAL_NAME_POOL")


# ---------------------------------------------------------------------------
# C templates
# ---------------------------------------------------------------------------

_PROLOGUE = Template(
    r"""/*
 * Generated by tests/support/program_gen.py -- seed=$SEED, do not edit.
 *
 * Dual-mode differential program: this file is compiled twice from the same
 * bytes.  With -DCTX_TEST_SYNC the runtime header's empty _async/_await/_yield
 * macros make root() an ordinary function and no generated file is included.
 * Without it, the generated .coro.h/.coro are included and root runs on the
 * deterministic ctx_test_runtime scheduler.
 *
 * The root is _async void root(void).  It is launched with _co_root(NULL, NULL)
 * instead of _start_async(NULL, root): the latter expands to
 * _co_root(NULL, NULL, ##__VA_ARGS__) and -pedantic rejects an empty __VA_ARGS__
 * in that GNU extension.  _start_async with parameters is covered by fixtures.
 *
 * Inert keyword spellings in comments/strings must never be rewritten or
 * rejected: _async _await _await_static _yield _var_local _var_frame.
 * Profile: $PROFILE
 */
#include "ctx_test_runtime.h"
#include <stdio.h>

static void emit_int(int v) { printf("%d", v); }
static void emit_str(const char *s) { fputs(s, stdout); }
static void emit_nl(void) { putchar('\n'); }

/* Ordinary (non-async) functions called from the generated coroutine bodies. */
static int mix(int a, int b) { return (a * 3 + b * 5 + 1) % 17; }
$BUMP

/* Member names val/tag/cnt are deliberately shared with active locals. */
struct rec {
    int val;
    int tag;
    int cnt;
};

static int g_buf[4] = { 3, 7, 11, 13 };
static struct rec g_rec = { 2, 4, 6 };
"""
)

_BUMP_DEFINITION = """static void bump(int *p) { *p = *p + 1; }
"""

_HEADER_INCLUDE = Template(
    """
#ifndef CTX_TEST_SYNC
#include "$HEADER_NAME"
$STATIC_OBJECT#endif
"""
)

_STATIC_OBJECT = "_co_static_obj(static_helper_obj, helper0);\n"

_HELPER0 = Template(
    r"""
_async int helper0(int $P0, int $P1)
{
    int $ACC = mix($P0, $P1);
    int $IT = 0;

    emit_str("h0:in ");
    emit_int($P0);
    emit_str(" ");
    emit_int($P1);
    emit_nl();
    while ($IT < 2) {
        $ACC = $ACC + $P0 + $IT;
        $IT = $IT + 1;
    }
$DELAY    if ($ACC > $THRESHOLD) {
        emit_str("h0:hi ");
        emit_int($ACC);
        emit_nl();
        return $ACC - $THRESHOLD;
    } else {
        emit_str("h0:lo ");
        emit_int($ACC);
        emit_nl();
    }
    _yield();
    return $ACC + $P1;
}
"""
)

_HELPER1 = Template(
    r"""
_async int helper1(int $P0, int $P1)
{
    int $ACC = 0;
    int $FIRST = 0;

    emit_str("h1:in ");
    emit_int($P0);
    emit_str(" ");
    emit_int($P1);
    emit_nl();
    $FIRST = _await helper0($P0 + 1, $P1);
    $ACC = $ACC + $FIRST;
    ${CONST}int $KEPT = _await helper0($P0, $P1 + 2);
    _yield();
    $ACC = $ACC + $KEPT;
    if (($P0 % 2) == 1) {
        emit_str("h1:odd ");
        emit_int($ACC);
        emit_nl();
        return $ACC + 1;
    } else {
        emit_str("h1:even ");
        emit_int($ACC);
        emit_nl();
    }
    _await helper0($P0 + 3, $P1);
    return $ACC + $P1;
}
"""
)

_HELPER2 = Template(
    r"""
_async int helper2(struct rec $REC_ARG, int $VAL)
{
    int $TAG = $REC_ARG.tag + $VAL;
    int $CNT = 0;
    int $SWSEL = 0;

    emit_str("h2:in ");
    emit_int($REC_ARG.val);
    emit_str(" ");
    emit_int($VAL);
    emit_str(" ");
    emit_int($TAG);
    emit_nl();
    while ($CNT < 2) {
        $CNT = $CNT + 1;
        int $GOT = _await helper1($REC_ARG.val + $CNT, $TAG);
        $TAG = $TAG + $GOT;
        if ($CNT == 1) {
            emit_str("h2:cont\n");
            continue;
        }
        emit_str("h2:step ");
        emit_int($TAG);
        emit_nl();
    }
    while ($SWSEL < 4) {
        switch (($VAL + $SWSEL) % 4) {
        case 0:
            emit_str("h2:case0 ");
            emit_int($SWSEL);
            emit_nl();
            $REC_ARG.cnt = _await helper0($REC_ARG.val + $SWSEL, $TAG);
            /* fall through */
        case 1:
            emit_str("h2:case1 ");
            emit_int($SWSEL);
            emit_nl();
            break;
        case 2:
            emit_str("h2:case2 ");
            emit_int($SWSEL);
            emit_nl();
            $REC_ARG.cnt = $REC_ARG.cnt + 1;
            break;
        default:
            emit_str("h2:default ");
            emit_int($SWSEL);
            emit_nl();
            break;
        }
        $SWSEL = $SWSEL + 1;
    }
    return $TAG + $REC_ARG.cnt;
}
"""
)

_ROOT = Template(
    r"""
_async void root(void)
{
    int $VAL = $V0;
    int $TAG = $T1;
    int $CNT = $C0;
    int $ACC = mix($VAL, $TAG);
    int $X = 0;
    int $Y = $Y0;
    int $SW = 0;
    int $ADDR = 0;
    int $WI = 0;
    int $DI = 0;
    struct rec $REC = { .val = $VAL, .tag = $TAG, .cnt = $CNT };
$POINTER_DECL
    emit_str("root:start val=");
    emit_int($VAL);
    emit_str(" tag=");
    emit_int($TAG);
    emit_str(" rec=");
    emit_int($REC.val);
    emit_str(",");
    emit_int($REC.tag);
    emit_str(",");
    emit_int($REC.cnt);
    emit_nl();
    /* Inert comment: _await helper0(9, 9); _yield(); _async void fake(void); */
    // Another inert comment: _await_static(&x) helper0(1, 2); _var_local int z;
    emit_str("kw:_async:_await:_await_static:_yield:_var_local:_var_frame\n");

    if (($TAG % 2) == 0) {
        emit_str("root:even\n");
        $ACC = $ACC + $TAG;
    } else {
        emit_str("root:odd\n");
        $ACC = $ACC - $TAG;
    }

    int $H2 = _await helper2($REC, $VAL);
    $ACC = $ACC + $H2;

$POINTER_ASSIGN
    $Y = _await helper1($TAG, $VAL);
    $ACC = $ACC + $Y;

    $REC.val = _await helper0($VAL, $TAG);
$GLOBAL_ASSIGN$STATIC_ASSIGN
    _await helper0(3, 6);
    _await helper0(0, 1);
$DELAY_CALL
    $ADDR = mix($VAL, $TAG);
$BUMP    _yield();
    $ACC = $ACC + $ADDR;

    for (int $FI = 0; $FI < 3; $FI++) {
        emit_str("for:");
        emit_int($FI);
        emit_nl();
        $Y = _await helper0($FI + $VAL, $TAG);
        _yield();
        $ACC = $ACC + $Y;
        if ($FI == 1) {
            emit_str("for:continue\n");
            continue;
        }
        emit_str("for:value ");
        emit_int($ACC);
        emit_nl();
    }

    $WI = 0;
    while ($WI < 5) {
        $WI = $WI + 1;
        emit_str("while:");
        emit_int($WI);
        emit_nl();
        g_buf[2] = _await helper1($WI, $VAL);
        if ($WI >= 2) {
            break;
        }
    }

    $DI = 0;
    do {
        $DI = $DI + 1;
        emit_str("do:");
        emit_int($DI);
        emit_nl();
        if ($DI == 1) {
            $X = _await helper0($DI, $VAL);
            if (($VAL % 2) == 0) {
                _yield();
            }
        }
        $ACC = $ACC + $X;
    } while ($DI < 2);

    $SW = ($VAL + $TAG) % 4;
    switch ($SW) {
    case 0:
        emit_str("sw:0\n");
        $ACC = _await helper1($VAL + 2, $TAG);
        /* fall through */
    case 1:
        emit_str("sw:1\n");
        _yield();
        break;
    case 2:
        emit_str("sw:2\n");
        $REC.val = _await helper0($VAL + 1, $TAG + 1);
        break;
    default:
        emit_str("sw:default\n");
        break;
    }

    emit_str("root:acc ");
    emit_int($ACC);
    emit_str(" gbuf ");
    emit_int(g_buf[1]);
    emit_str(" ");
    emit_int(g_buf[2]);
    emit_str(" rec ");
    emit_int($REC.val);
    emit_str(" ");
    emit_int($REC.tag);
    emit_str(" ");
    emit_int($REC.cnt);
    emit_str(" grec ");
    emit_int(g_rec.val);
    emit_str(" addr ");
    emit_int($ADDR);
    emit_str(" wi ");
    emit_int($WI);
    emit_str(" di ");
    emit_int($DI);
    emit_str(" sw ");
    emit_int($SW);
    emit_nl();

$EARLY    emit_str("root:tail\n");
    return;
}
"""
)

_POINTER_DECL = "    struct rec *$RP = &$REC;\n"
_POINTER_ASSIGN = Template(
    """    $RP->tag = _await helper1($VAL + 1, $TAG);
    $ACC = $ACC + $REC.tag;
"""
)
_MEMBER_ASSIGN = Template(
    """    $REC.tag = _await helper1($VAL + 1, $TAG);
    $ACC = $ACC + $REC.tag;
"""
)
_GLOBAL_ASSIGN = Template(
    """    g_buf[1] = _await helper1($VAL, $CNT);
    g_rec.val = _await helper0($VAL + 2, $TAG + 1);
"""
)
_STATIC_ASSIGN = Template(
    """    int $B = _await_static(&static_helper_obj) helper0($VAL + 2, $TAG + 1);
    $ACC = $ACC + $B;
"""
)
_DELAY_CALL = "    _await delay_ticks(2);\n"
_DELAY_IN_HELPER0 = "    _await delay_ticks($D0);\n"
_BUMP_CALL = "    bump(&$ADDR);\n"
_EARLY_RETURN = (
    "    if (($VAL % 2) == 0) {\n"
    '        emit_str("root:early-return\\n");\n'
    "        return;\n"
    "    }\n"
)

_MAIN = Template(
    r"""
int main(void)
{
#ifdef CTX_TEST_SYNC
    root();
    return 0;
#else
    int rc;
    struct ctx_test_stats stats;

    ctx_test_reset();
    _co_root(NULL, NULL);
    rc = ctx_test_run(20000);
    stats = ctx_test_get_stats();
    if (rc != 0 || stats.run_out != 0 || stats.errors != 0 ||
        stats.waiting_topics != 0 || stats.live_dynamic != 0 ||
        stats.live_static != $EXPECTED_LIVE_STATIC ||
        stats.alloc_obj != stats.free_obj ||
        stats.alloc_data != stats.free_data || stats.alloc_obj == 0) {
        fprintf(stderr,
                "runtime failure: rc=%d run_out=%u errors=%u waiting=%u "
                "live_dynamic=%u live_static=%u alloc_obj=%u free_obj=%u "
                "alloc_data=%u free_data=%u\n",
                rc, (unsigned)stats.run_out, (unsigned)stats.errors,
                (unsigned)stats.waiting_topics, (unsigned)stats.live_dynamic,
                (unsigned)stats.live_static, (unsigned)stats.alloc_obj,
                (unsigned)stats.free_obj, (unsigned)stats.alloc_data,
                (unsigned)stats.free_data);
        return 3;
    }
    return 0;
#endif
}

#ifndef CTX_TEST_SYNC
#include "$CORO_NAME"
#endif
"""
)


# ---------------------------------------------------------------------------
# Program builder
# ---------------------------------------------------------------------------

def generate_case(seed: int, *, source_name: str = DEFAULT_SOURCE_NAME) -> ProgramSpec:
    """Generate the deterministic differential program for *seed*.

    The same seed and ``source_name`` always produce byte-identical source.
    ``source_name`` is only used in the generated ``#include`` lines and must
    be a plain file name (e.g. ``case_7.c``); no path separators are added.
    """
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise TypeError("seed must be an int")
    if not source_name or "/" in source_name or "\\" in source_name:
        raise ValueError("source_name must be a plain file name")
    if not source_name.endswith(".c"):
        raise ValueError("source_name must end with '.c'")

    rng = random.Random(seed)
    profile = _profile_for(seed)

    # --- names -----------------------------------------------------------
    h0 = _NameAllocator(rng)
    h0_p0 = h0.take()
    h0_p1 = h0.take()
    h0_acc = h0.take()
    h0_it = h0.take()

    h1 = _NameAllocator(rng)
    h1_p0 = h1.take()
    h1_p1 = h1.take()
    h1_acc = h1.take()
    h1_first = h1.take()
    h1_kept = h1.take()

    h2 = _NameAllocator(rng)
    h2_val = h2.take("val")
    h2_tag = h2.take("tag")
    h2_cnt = h2.take("cnt")
    h2_rec = h2.take()
    h2_swsel = h2.take()
    h2_got = h2.take()

    root = _NameAllocator(rng)
    root_val = root.take("val")
    root_tag = root.take("tag")
    root_cnt = root.take("cnt")
    root_acc = root.take()
    root_x = root.take()
    root_y = root.take()
    root_sw = root.take()
    root_addr = root.take()
    root_wi = root.take()
    root_di = root.take()
    root_rec = root.take()
    root_rp = root.take()
    root_h2 = root.take()
    root_b = root.take()
    root_fi = root.take()
    if len({root_val, root_tag, root_cnt, root_acc, root_x, root_y, root_sw,
            root_addr, root_wi, root_di, root_rec, root_rp, root_h2, root_b,
            root_fi}) != 15:
        raise AssertionError("root identifier allocator returned a duplicate")

    # --- constants (small, bounded; no UB, no unbounded loops) ------------
    v0 = rng.randint(1, 6)           # root val; positive so % stays non-negative
    t1 = rng.randint(1, 6)           # root tag
    c0 = rng.randint(0, 5)           # root cnt member initial value
    y0 = rng.randint(0, 5)           # initial y before its first await assignment
    threshold = rng.randint(7, 12)   # helper0 early-return threshold
    delay0 = rng.randint(1, 3)       # helper0 delay_ticks argument

    flags = {
        "SEED": str(seed),
        "PROFILE": (
            f"const_await={int(profile.use_const_await)}, "
            f"static_await={int(profile.use_static_await)}, "
            f"address_escape={int(profile.use_address_escape)}, "
            f"pointer={int(profile.use_pointer)}, "
            f"global_lvalues={int(profile.use_global_lvalues)}, "
            f"delay_ticks={int(profile.use_delay_ticks)}, "
            f"root_early_return={int(profile.root_early_return)}"
        ),
        "HEADER_NAME": source_name + ".coro.h",
        "CORO_NAME": source_name + ".coro",
        # A used static coroutine object stays registered for the whole run, so
        # the runtime reports exactly one live static object iff this seed
        # exercises _await_static; otherwise none.
        "EXPECTED_LIVE_STATIC": "1" if profile.use_static_await else "0",
    }

    parts: list[str] = []
    parts.append(_PROLOGUE.substitute(flags, BUMP=_BUMP_DEFINITION if profile.use_address_escape else ""))
    parts.append(
        _HEADER_INCLUDE.substitute(
            flags,
            STATIC_OBJECT=_STATIC_OBJECT if profile.use_static_await else "",
        )
    )

    parts.append(
        _HELPER0.substitute(
            P0=h0_p0,
            P1=h0_p1,
            ACC=h0_acc,
            IT=h0_it,
            THRESHOLD=str(threshold),
            DELAY=(
                Template(_DELAY_IN_HELPER0).substitute(D0=str(delay0))
                if profile.use_delay_ticks
                else ""
            ),
        )
    )

    parts.append(
        _HELPER1.substitute(
            P0=h1_p0,
            P1=h1_p1,
            ACC=h1_acc,
            FIRST=h1_first,
            KEPT=h1_kept,
            CONST="const " if profile.use_const_await else "",
        )
    )

    parts.append(
        _HELPER2.substitute(
            REC_ARG=h2_rec,
            VAL=h2_val,
            TAG=h2_tag,
            CNT=h2_cnt,
            SWSEL=h2_swsel,
            GOT=h2_got,
        )
    )

    root_flags = {
        "VAL": root_val,
        "TAG": root_tag,
        "CNT": root_cnt,
        "ACC": root_acc,
        "X": root_x,
        "Y": root_y,
        "SW": root_sw,
        "ADDR": root_addr,
        "WI": root_wi,
        "DI": root_di,
        "REC": root_rec,
        "RP": root_rp,
        "H2": root_h2,
        "B": root_b,
        "FI": root_fi,
        "V0": str(v0),
        "T1": str(t1),
        "C0": str(c0),
        "Y0": str(y0),
    }
    if profile.use_pointer:
        pointer_decl = Template(_POINTER_DECL).substitute(root_flags)
        pointer_assign = _POINTER_ASSIGN.substitute(root_flags)
    else:
        pointer_decl = ""
        pointer_assign = _MEMBER_ASSIGN.substitute(root_flags)
    global_assign = (
        _GLOBAL_ASSIGN.substitute(root_flags) if profile.use_global_lvalues else ""
    )
    static_assign = (
        _STATIC_ASSIGN.substitute(root_flags) if profile.use_static_await else ""
    )

    parts.append(
        _ROOT.substitute(
            root_flags,
            POINTER_DECL=pointer_decl,
            POINTER_ASSIGN=pointer_assign,
            GLOBAL_ASSIGN=global_assign,
            STATIC_ASSIGN=static_assign,
            DELAY_CALL=_DELAY_CALL if profile.use_delay_ticks else "",
            BUMP=(Template(_BUMP_CALL).substitute(root_flags) if profile.use_address_escape else ""),
            EARLY=(
                Template(_EARLY_RETURN).substitute(root_flags)
                if profile.root_early_return
                else ""
            ),
        )
    )
    parts.append(_MAIN.substitute(flags))

    # Normalise trailing whitespace and guarantee LF-only ASCII bytes.
    source = "\n".join(line.rstrip() for line in "".join(parts).splitlines()) + "\n"
    source.encode("ascii")

    return ProgramSpec(
        seed=seed,
        name=f"seed_{seed}",
        source=source,
        source_name=source_name,
        compile_flags=(),
        sync_compile_flags=(SYNC_DEFINE,),
        features=_features_for(profile),
        async_functions=ASYNC_FUNCTIONS,
    )


def generate_cases(
    seeds: Iterable[int], *, source_name: str | None = None
) -> Iterator[ProgramSpec]:
    """Yield specs for *seeds*.

    When *source_name* is ``None`` each case uses ``prog.c``; pass a template
    like ``"case_{seed}.c"`` to give each case a unique file name.
    """
    for seed in seeds:
        name = source_name.format(seed=seed) if source_name is not None else DEFAULT_SOURCE_NAME
        yield generate_case(seed, source_name=name)


def default_seeds(count: int = DEFAULT_CASE_COUNT, base_seed: int = DEFAULT_BASE_SEED) -> list[int]:
    """Return the default fixed seed set (contiguous from *base_seed*)."""
    if count < 1:
        raise ValueError("count must be >= 1")
    return [base_seed + offset for offset in range(count)]


def coverage_of(specs: Iterable[ProgramSpec]) -> dict[str, list[int]]:
    """Map every feature to the seeds that exercise it (handy for reports)."""
    coverage: dict[str, list[int]] = {}
    for spec in specs:
        for feature in spec.features:
            coverage.setdefault(feature, []).append(spec.seed)
    return coverage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("seeds", nargs="+", type=int, help="seed(s) to generate")
    parser.add_argument("--out", type=Path, default=None, help="directory to write source into")
    parser.add_argument(
        "--name",
        default=None,
        help="source file name (default: case_<seed>.c; only valid with one seed)",
    )
    args = parser.parse_args(argv)
    if args.name is not None and len(args.seeds) != 1:
        parser.error("--name requires exactly one seed")
    for seed in args.seeds:
        name = args.name or f"case_{seed}.c"
        spec = generate_case(seed, source_name=name)
        if args.out is None:
            sys.stdout.write(spec.source)
        else:
            path = spec.write_to(args.out, name=name)
            print(f"wrote {path} (seed={seed}, {len(spec.source.splitlines())} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
