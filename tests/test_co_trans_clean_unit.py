#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit, diagnostic, state-machine and compile-only tests for ``_scope``/``_clean``.

Implements the internal contract in ``works/clean/design_contract.md`` on top of
the public ``ctx/co_trans.py`` API (``translate_source`` / ``TranslationError`` /
``FunctionPlan`` / ``CleanScopeInfo``) and the generated C text.  The tests are
kept in a separate module so the large pre-existing ``test_co_trans_unit.py``
stays untouched and the new coverage is easy to count.

Coverage:

* pairing syntax and diagnostics E3012/E3013/E3014/E3015 with source positions;
* clean scope IDs (source pre-order), nesting paths (``1``, ``1_1``, ``1_2``,
  ``2``, ``2_1``), labels ``_ctxgen_clean_<func>_<path>``, ``parent_id``,
  ``has_suspend`` and ``forced_promoted``;
* round 3 clean-state optimization: only functions with at least one
  ``has_suspend=true`` scope keep the cancellation prologue (before the step
  switch, case id -> that scope's own label); functions with no scope or only
  non-suspending scopes emit no clean header and never reference
  ``ctx_clean_num`` in their callback; wrapper init stays;
* normal execution state transitions (enter id, restore parent/0, top-level
  high-bit sets ``0x8000`` + ``return 0``, nested high-bit jumps to the parent);
  callback-end reset is comment-only (no effective store), while normal clean
  exits and early-exit inline cleanup keep restoring the proper state;
* early ``return``/``break``/``continue``/``goto`` cleanup inlining (inner to
  outer, independent blocks, no duplicated comments/labels/steps);
* forced promotion of locals referenced by a clean block of a suspending scope,
  ``_var_local`` rejection, ``_var_frame``/parameters, clean-local declarations,
  array-initializer E3011;
* comments and string/char literals inside scope/clean bodies;
* reserved ``_scope``/``_clean`` names and source-macro collisions; and
* strict ``gcc -std=c99 -Wall -Wextra -Werror -pedantic`` compilation of
  generated code (compile-only, using a small standalone stub ``ctx.h``).

Run directly or through discovery::

    python tests/test_co_trans_clean_unit.py
    python -m unittest discover -s tests -p "test_co_trans_clean_unit.py"
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SUPPORT_DIR = TESTS_DIR / "support"
REPO_ROOT = TESTS_DIR.parent

if str(SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(SUPPORT_DIR))

from co_testlib import (  # noqa: E402  (import after sys.path bootstrap)
    expected_outputs,
    find_c_compiler,
    load_translator,
    run_cli,
    run_command,
    temp_workspace,
    write_source,
)

FRAME = "_ctxgen_priv"
_ACTIVE_RE = re.compile(r"\b(_async|_await_static|_await|_yield|_var_local|_var_frame)\b")
_LABEL_LINE_RE = re.compile(r"^[ \t]*([A-Za-z_]\w*)[ \t]*:[ \t]*(.*)$")
_DECL_START_RE = re.compile(
    r"^(?:(?:const|volatile|static|extern|auto|register|signed|unsigned|short|long|"
    r"int|char|float|double|void|struct|union|enum|typedef|_Bool)\b|[A-Za-z_]\w*_t\b)"
)

# Minimal standalone header used only for compile-only checks of generated code.
# It defines the clean/scope macros and the ctx/coro fields the generated code
# touches, so gcc can type-check generated C without the full ltx toolchain.
STUB_CTX_H = """\
#ifndef CTX_CLEAN_TEST_STUB_H
#define CTX_CLEAN_TEST_STUB_H

#include <stdint.h>
#include <stddef.h>

#define _async
#define _await
#define _yield()
#define _await_static(obj_ptr)
#define _scope      do
#define _clean      while(0);
#define _var_local
#define _var_frame

#define ltx_cfg_CORE_NUM 1
#define _LTX_CRITICAL_INTO()
#define _LTX_CRITICAL_OUTO()

typedef uint32_t TickType_t;

struct ltx_Topic_subscriber_stu {
    uint8_t (*callback_func)(void *param);
    struct ltx_Topic_subscriber_stu *prev;
    struct ltx_Topic_subscriber_stu *next;
};
struct ltx_Topic_stu {
    struct ltx_Topic_subscriber_stu subscriber_head;
    struct ltx_Topic_stu *next;
};
struct ltx_Alarm_stu {
    TickType_t diff_tick;
    struct ltx_Topic_stu topic;
    struct ltx_Alarm_stu *prev;
    struct ltx_Alarm_stu *next;
};

struct coro_stu {
    uint16_t step;
    uint16_t ctx_clean_num;
    uintptr_t something;
    uint8_t (*callback)(struct coro_stu *co);
    struct coro_stu *father;
    struct coro_stu *son;
    struct ltx_Topic_stu *topic_wait_for;
    struct ltx_Topic_subscriber_stu subscriber_topic;
    struct ltx_Alarm_stu alarm_next_run;
    struct ltx_Topic_subscriber_stu subscriber_alarm;
    void *prv_data;
};

void ctx_coro_init(struct coro_stu *co, uint8_t (*callback)(struct coro_stu *co));
void ctx_coro_wake(struct coro_stu *co, TickType_t ticks);
void *ctx_mem_alloc(uint32_t size);
void *ctx_mem_data_alloc(uint32_t size);
void ctx_mem_free(void *ptr);
void ctx_mem_data_free(void *ptr);
void delay_ticks(TickType_t ticks);
void _co_delay_ticks(struct coro_stu *father, struct coro_stu *co, TickType_t ticks);
uint8_t wait_topic(struct ltx_Topic_stu *topic, TickType_t time_out);
void _co_wait_topic(struct coro_stu *father, struct coro_stu *co,
                    struct ltx_Topic_stu *topic, TickType_t time_out);

#define __ctx_customize_no_free_wait_topic
#define __ctx_customize_no_free_delay_ticks
#define __ctx_customize_retval_wait_topic(co) ((co)->something ? 1 : 0); (co)->something = 0

#endif /* CTX_CLEAN_TEST_STUB_H */
"""

COMPILE_HELPERS = """\
#include "ctx.h"
#include <stdint.h>

struct record { int value; };

#define use(x) ((void)(x))
int compute(int a, int b) { return a + b; }
void clean_body_marker(void) {}
void clean_inner(void) {}
void clean_outer(void) {}
void clean_retval(void) {}
void clean_break(void) {}
void clean_continue(void) {}
void clean_switch(void) {}
void clean_goto(void) {}
void clean_twice(int v) { (void)v; }
void clean_one(void) {}
void clean_two(void) {}
void clean_a(void) {}
void clean_b(void) {}
void clean_once(void) {}
void clean_after(void) {}
void clean_skipped(void) {}
"""


# ---------------------------------------------------------------------------
# Self-contained test helpers (public-API / generated-text level only)
# ---------------------------------------------------------------------------

def norm(text: str) -> str:
    """Collapse all whitespace runs so formatting does not matter."""
    return " ".join(str(text).split())


def clean_scopes(plan) -> list:
    scopes = getattr(plan, "clean_scopes", None)
    if scopes is None:
        raise AssertionError(
            "FunctionPlan has no clean_scopes attribute; _scope/_clean support is missing"
        )
    return list(scopes)


def clean_attr(info, name: str):
    """Read a CleanScopeInfo field whether the implementation uses objects or dicts."""
    if isinstance(info, dict):
        return info[name]
    return getattr(info, name)


def step_attr(step, name: str):
    if isinstance(step, dict):
        return step[name]
    return getattr(step, name)


def step_numbers(plan) -> list[int]:
    return [int(step_attr(step, "step")) for step in plan.steps]


def frame_field_texts(plan) -> list[str]:
    return [norm(field).rstrip(";").strip() for field in plan.frame_fields]


def frame_field_names(plan) -> list[str]:
    names = []
    for text in frame_field_texts(plan):
        match = re.search(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*$", text)
        if not match:
            raise AssertionError(f"cannot parse frame field: {text!r}")
        name = match.group(1)
        if name == "_coretval_":
            continue
        names.append(name)
    return names


def promoted_locals(plan) -> set[str]:
    return set(plan.promoted) - set(plan.parameters)


def position(source: str, needle: str, occurrence: int = 1) -> tuple[int, int]:
    """1-based (line, column) of the ``occurrence``-th ``needle`` in ``source``."""
    index = -1
    for _ in range(occurrence):
        index = source.index(needle, index + 1)
    line = source.count("\n", 0, index) + 1
    column = index - (source.rfind("\n", 0, index) + 1) + 1
    return line, column


def active_c_text(text: str) -> str:
    """Blank comments, string/char literal contents and preprocessor lines."""
    out: list[str] = []
    i = 0
    n = len(text)
    line_start = True
    while i < n:
        ch = text[i]
        if ch == "\n":
            out.append("\n")
            i += 1
            line_start = True
            continue
        if line_start and ch in " \t\r":
            out.append(ch)
            i += 1
            continue
        if line_start and ch == "#":
            j = i
            while j < n:
                if text[j] == "\\" and j + 1 < n and text[j + 1] == "\n":
                    out.append("\n")
                    j += 2
                    continue
                if text[j] == "\n":
                    break
                j += 1
            i = j
            line_start = False
            continue
        line_start = False
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = i + 2
            while j < n:
                if text[j] == "\\" and j + 1 < n and text[j + 1] == "\n":
                    out.append("\n")
                    j += 2
                    continue
                if text[j] == "\n":
                    break
                j += 1
            out.append(" ")
            i = j
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = i + 2
            while j + 1 < n and not (text[j] == "*" and text[j + 1] == "/"):
                if text[j] == "\n":
                    out.append("\n")
                j += 1
            i = min(j + 2, n)
            out.append(" ")
            continue
        if ch in "\"'":
            quote = ch
            out.append(quote)
            j = i + 1
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    if text[j + 1] == "\n":
                        out.append("\n")
                    j += 2
                    continue
                if c == quote:
                    out.append(quote)
                    j += 1
                    break
                if c == "\n":
                    out.append("\n")
                    j += 1
                    break
                j += 1
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def label_followed_by(output: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Return (all labels, [(label, first token after it)] violations)."""
    cleaned = active_c_text(output)
    lines = cleaned.splitlines()
    labels: list[str] = []
    violations: list[tuple[str, str]] = []
    for index, line in enumerate(lines):
        match = _LABEL_LINE_RE.match(line)
        if not match:
            continue
        name, rest = match.group(1), match.group(2).strip()
        if name in {"case", "default"}:
            continue
        labels.append(name)
        if rest:
            first = rest
        else:
            first = ""
            for following in lines[index + 1:]:
                candidate = following.strip()
                if candidate:
                    first = candidate
                    break
        if not first or re.match(r"^(?:\}|case\b|default\b|else\b)", first):
            violations.append((name, first or "<end of file>"))
        elif _DECL_START_RE.match(first):
            violations.append((name, first))
    return labels, violations


def callback_body(coro_source: str, name: str) -> str:
    """Body text of ``_cocb_<name>`` (without the outer braces)."""
    match = re.search(
        rf"uint8_t\s+_cocb_{re.escape(name)}\s*\([^)]*\)\s*\{{(.*?)\n\}}",
        coro_source,
        re.S,
    )
    if not match:
        raise AssertionError(f"callback body for {name!r} not found in generated implementation")
    return match.group(1)


def wrapper_definition(coro_source: str, name: str) -> tuple[str, str]:
    match = re.search(
        rf"(?m)^([ \t]*(?:static\s+)?struct\s+coro_stu\s*\*\s*_co_{re.escape(name)}\s*\([^)]*\)\s*)\{{(.*?)\n\}}",
        coro_source,
        re.S,
    )
    if not match:
        raise AssertionError(f"wrapper definition for {name!r} not found in generated implementation")
    return match.group(1), match.group(2)


def co_var_of(coro_source: str, name: str) -> str:
    """The coroutine pointer parameter name used by ``_cocb_<name>``."""
    match = re.search(
        rf"uint8_t\s+_cocb_{re.escape(name)}\s*\(\s*struct\s+coro_stu\s*\*\s*([A-Za-z_]\w*)\s*\)",
        coro_source,
    )
    if not match:
        raise AssertionError(f"cannot find _cocb_{name} signature")
    return match.group(1)


def frame_var_of(coro_source: str, name: str) -> str:
    """The frame pointer local name used inside ``_cocb_<name>``."""
    match = re.search(
        rf"uint8_t\s+_cocb_{re.escape(name)}\s*\([^)]*\)\s*\{{\s*"
        rf"struct\s+_coval_{re.escape(name)}\s*\*\s*([A-Za-z_]\w*)\s*=",
        coro_source,
    )
    if not match:
        return FRAME
    return match.group(1)


def _switch_index(text: str, co: str) -> int | None:
    match = re.search(rf"switch\s*\(\s*{re.escape(co)}->step\s*\)", text)
    return match.start() if match else None


def prologue_region(coro_source: str, name: str) -> str:
    """Callback text before the ``switch(co->step)`` (or the declaration part)."""
    body = callback_body(coro_source, name)
    co = co_var_of(coro_source, name)
    index = _switch_index(body, co)
    if index is not None:
        return body[:index]
    return body


def clean_case_pairs(coro_source: str, name: str) -> list[tuple[int, str]]:
    """``[(id, goto_label)]`` from the clean cancellation switch in the prologue."""
    region = active_c_text(prologue_region(coro_source, name))
    return [
        (int(number), label)
        for number, label in re.findall(
            r"case\s+(\d+)\s*:\s*goto\s+(_ctxgen_clean_[A-Za-z0-9_]+)\s*;", region
        )
    ]


def clean_case_numbers(coro_source: str, name: str) -> list[int]:
    return [number for number, _label in clean_case_pairs(coro_source, name)]


def label_definition_count(text: str, label: str) -> int:
    return len(re.findall(rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:", active_c_text(text)))


def clean_switch_region(coro_source: str, name: str) -> str:
    """The clean high-bit prologue block from ``if (... & 0x8000)`` to its end."""
    region = prologue_region(coro_source, name)
    co = co_var_of(coro_source, name)
    match = re.search(
        rf"if\s*\(\s*{re.escape(co)}->ctx_clean_num\s*&\s*0x8000\s*\)",
        region,
    )
    if not match:
        return ""
    return active_c_text(region[match.start():])


def _clean_void(
    body: str,
    *,
    ret: str = "void",
    params: str = "void",
    scope_body: str = "        use(0);\n",
) -> str:
    """Build an async function whose only scope has the given ``_clean`` body."""
    return (
        f"_async {ret} task({params})\n"
        "{\n"
        "    _scope {\n"
        f"{scope_body}"
        "    } _clean {\n"
        f"{body}"
        "    }\n"
        "}\n"
    )


def find_all(text: str, needle: str) -> list[int]:
    """All start offsets of *needle* in *text* (non-overlapping)."""
    result: list[int] = []
    start = 0
    while True:
        index = text.find(needle, start)
        if index < 0:
            return result
        result.append(index)
        start = index + len(needle)


def brace_block_end(text: str, open_index: int) -> int:
    """Index of the ``}`` matching the ``{`` at *open_index* in active C text."""
    depth = 0
    for index in range(open_index, len(text)):
        ch = text[index]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return index
    raise AssertionError(f"unbalanced braces starting at offset {open_index}")


def block_span(text: str, header_pattern: str) -> tuple[int, int]:
    """Return (open-brace, close-brace) offsets for a block matching *header_pattern*."""
    match = re.search(header_pattern, text)
    if not match:
        raise AssertionError(f"block header {header_pattern!r} not found")
    open_index = text.find("{", match.start())
    if open_index < 0:
        raise AssertionError(f"block header {header_pattern!r} has no opening brace")
    return open_index, brace_block_end(text, open_index)


def goto_label_names(text: str, kind: str, func: str) -> list[str]:
    """Generated goto targets ``_ctxgen_<kind>_<func>_<n>`` referenced in *text*."""
    return re.findall(
        rf"goto\s+(_ctxgen_{kind}_{re.escape(func)}_\d+)\s*;", active_c_text(text)
    )


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------

class CleanTestCase(unittest.TestCase):
    """Loads the translator once and offers clean-focused assertion helpers."""

    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.translator = load_translator()
        cls.TranslationError = cls.translator.TranslationError

    def translate(self, source: str, filename: str = "<memory>", enable_line: bool = False):
        return self.translator.translate_source(source, filename, enable_line=enable_line)

    def assert_ok(self, source: str, filename: str = "<memory>", enable_line: bool = False):
        result = self.translate(source, filename, enable_line)
        self.assertTrue(result.generated, "successful translation must set generated=True")
        self.assertIsInstance(result.coro_source, str)
        self.assertIsInstance(result.header_source, str)
        self.assertEqual(result.source_name, filename)
        return result

    def plan(self, result, name: str | None = None):
        if name is None:
            self.assertEqual(
                len(result.functions), 1,
                f"expected exactly one function plan, got {[p.name for p in result.functions]}",
            )
            return result.functions[0]
        matches = [item for item in result.functions if item.name == name]
        self.assertEqual(len(matches), 1, f"expected one plan named {name!r}")
        return matches[0]

    def assert_error_any(
        self, source: str, codes, *, filename: str = "<memory>", line=None, column=None,
        message_contains=None,
    ):
        if isinstance(codes, str):
            codes = {codes}
        else:
            codes = set(codes)
        with self.assertRaises(self.TranslationError) as caught:
            self.translate(source, filename)
        diagnostics = list(caught.exception.diagnostics)
        self.assertTrue(diagnostics, "TranslationError must carry at least one Diagnostic")
        for diag in diagnostics:
            self.assertIsInstance(diag.code, str)
            self.assertTrue(diag.message.strip(), "diagnostic message must not be empty")
            self.assertEqual(diag.file, filename)
            self.assertEqual(diag.severity, "error")
            self.assertGreaterEqual(diag.line, 1)
            self.assertGreaterEqual(diag.column, 1)
        matching = [diag for diag in diagnostics if diag.code in codes]
        self.assertTrue(
            matching,
            f"expected diagnostic code in {sorted(codes)}, got "
            f"{[(d.code, d.line, d.column, d.message) for d in diagnostics]}",
        )
        target = matching[0]
        if line is not None:
            self.assertEqual(
                target.line, line,
                f"{target.code} at {target.file}:{target.line}:{target.column}: {target.message}",
            )
        if column is not None:
            self.assertEqual(
                target.column, column,
                f"{target.code} at {target.file}:{target.line}:{target.column}: {target.message}",
            )
        if message_contains is not None:
            self.assertIn(
                message_contains, target.message,
                f"{target.code} diagnostic message does not mention {message_contains!r}: {target.message}",
            )
        return caught.exception

    def assert_error(self, source: str, code: str, **kwargs):
        return self.assert_error_any(source, {code}, **kwargs)

    def assert_promoted(self, plan, expected, *, context: str = ""):
        expected_set = set(expected)
        actual = promoted_locals(plan)
        self.assertEqual(
            actual, expected_set,
            f"promoted locals mismatch{(' (' + context + ')') if context else ''}: "
            f"expected {sorted(expected_set)}, got {sorted(actual)} (plan.promoted={list(plan.promoted)})",
        )

    def assert_frame_access(self, output: str, name: str):
        code = active_c_text(output)
        self.assertRegex(
            code,
            rf"{re.escape(FRAME)}\s*->\s*{re.escape(name)}\b",
            f"expected frame access {FRAME}->{name} in generated code",
        )
        bare = re.findall(rf"(?<!->)(?<!\.)\b{re.escape(name)}\b", code)
        self.assertEqual(
            bare, [],
            f"{name!r} still appears outside a frame access: {bare[:5]} "
            f"(expected only {FRAME}->{name})",
        )

    def assert_no_frame_access(self, output: str, name: str):
        code = active_c_text(output)
        self.assertNotRegex(
            code,
            rf"{re.escape(FRAME)}\s*->\s*{re.escape(name)}\b",
            f"{name!r} must not be promoted/rewritten to {FRAME}->{name}",
        )
        self.assertRegex(code, rf"(?<!->)(?<!\.)\b{re.escape(name)}\b")

    def assert_label_statements(self, output: str):
        _labels, violations = label_followed_by(output)
        self.assertEqual(
            violations, [],
            "generated labels must be followed by a C statement; violations: " + repr(violations),
        )

    def assert_steps_invariants(self, result, plan, *, user_label_count: int = 0):
        """Existing step invariants, adapted to ignore clean case/labels."""
        output = result.coro_source
        cleaned = active_c_text(output)
        steps = step_numbers(plan)
        count = plan.suspension_count
        self.assertEqual(len(plan.steps), count, "suspension_count must equal len(steps)")
        self.assertEqual(steps, list(range(1, count + 1)))
        co = co_var_of(output, plan.name)
        switch_match = re.search(rf"switch\s*\(\s*{re.escape(co)}->step\s*\)\s*\{{", cleaned)
        if count == 0:
            self.assertIsNone(switch_match, "no suspension must not emit a step switch")
        else:
            self.assertIsNotNone(switch_match, "suspension requires a step switch")
        for number in range(1, count + 1):
            self.assertRegex(
                cleaned,
                rf"\b{re.escape(co)}->step\s*=\s*{number}\s*;",
                f"missing {co}->step = {number}; before suspension",
            )
        # Step case labels are distinct from clean labels and defined once.
        for scope in clean_scopes(plan):
            label = clean_attr(scope, "label")
            if clean_attr(scope, "has_suspend"):
                self.assertTrue(label, "a suspending scope must have a clean label")
                self.assertEqual(label_definition_count(output, label), 1,
                                 f"clean label {label} must be defined exactly once")
            elif label:
                self.assertEqual(
                    label_definition_count(output, label), 0,
                    f"non-suspending scope label {label} must not be emitted",
                )
        cancelling_labels = [
            clean_attr(s, "label") for s in clean_scopes(plan) if clean_attr(s, "has_suspend")
        ]
        self.assertEqual(len(cancelling_labels), len(set(cancelling_labels)),
                         "cancelling clean labels must be unique")
        self.assert_label_statements(output)

    def assert_scope_definitions(self, result, plan):
        """Each scope's enter id, own label, and normal-clean ending logic."""
        coro = result.coro_source
        name = plan.name
        co = co_var_of(coro, name)
        cleaned = active_c_text(coro)
        scopes = clean_scopes(plan)
        for scope in scopes:
            sid = clean_attr(scope, "id")
            label = clean_attr(scope, "label")
            parent_id = clean_attr(scope, "parent_id")
            has_suspend = bool(clean_attr(scope, "has_suspend"))
            if not has_suspend:
                # Non-suspending scopes never participate in cancellation: no
                # ctx_clean_num assignment, no label/prologue case, no ending logic.
                self.assertNotRegex(
                    cleaned,
                    rf"(?m)^[ \t]*{re.escape(co)}->ctx_clean_num\s*=\s*{sid}\s*;",
                    f"non-suspending scope {sid} must not write ctx_clean_num = {sid}",
                )
                if label:
                    self.assertEqual(
                        label_definition_count(coro, label), 0,
                        f"non-suspending scope {sid} label {label} must not be emitted",
                    )
                continue
            self.assertRegex(
                cleaned,
                rf"(?m)^[ \t]*{re.escape(co)}->ctx_clean_num\s*=\s*{sid}\s*;",
                f"scope {sid} must set ctx_clean_num = {sid} at its body start",
            )
            self.assertEqual(label_definition_count(coro, label), 1,
                             f"scope {sid} label {label} must be defined exactly once")
            self.assertRegex(
                cleaned,
                rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:[ \t]*;",
                f"scope {sid} normal clean block must start with `{label}: ;`",
            )
            if parent_id == 0:
                self.assertRegex(
                    cleaned,
                    rf"if\s*\(\s*{re.escape(co)}->ctx_clean_num\s*&\s*0x8000\s*\)\s*\{{\s*"
                    rf"{re.escape(co)}->ctx_clean_num\s*=\s*0x8000\s*;\s*return\s+0\s*;\s*\}}\s*"
                    rf"else\s*(?:\{{\s*)?{re.escape(co)}->ctx_clean_num\s*=\s*0\s*;",
                    f"top-level scope {sid} normal clean end must handle high-bit return 0 and restore 0",
                )
            else:
                parent = next(s for s in scopes if clean_attr(s, "id") == parent_id)
                self.assertTrue(
                    clean_attr(parent, "has_suspend"),
                    f"parent {parent_id} of suspending scope {sid} must itself be suspending",
                )
                parent_label = clean_attr(parent, "label")
                self.assertRegex(
                    cleaned,
                    rf"if\s*\(\s*{re.escape(co)}->ctx_clean_num\s*&\s*0x8000\s*\)\s*"
                    rf"(?:\{{\s*)?goto\s+{re.escape(parent_label)}\s*;\s*(?:\}}\s*)?"
                    rf"else\s*(?:\{{\s*)?{re.escape(co)}->ctx_clean_num\s*=\s*{parent_id}\s*;",
                    f"nested scope {sid} normal clean end must jump to parent {parent_label} "
                    f"or restore parent id {parent_id}",
                )

    def assert_prologue(self, result, plan):
        """Cancelling callbacks keep the clean prologue; others must not reference ctx_clean_num.

        Round 3: a function with NO has_suspend scope (no scope at all, or only
        non-suspending scopes) cannot be cancelled mid-scope, so the callback
        must not emit any clean header (`if(...ctx_clean_num & 0x8000)` or a
        clean switch) and must not reference ctx_clean_num at all.  Functions
        with a has_suspend scope retain the high-bit switch prologue.
        """
        coro = result.coro_source
        name = plan.name
        co = co_var_of(coro, name)
        body = callback_body(coro, name)
        scopes = clean_scopes(plan)
        cancelling = [s for s in scopes if clean_attr(s, "has_suspend")]
        body_active = active_c_text(body)
        if cancelling:
            switch_index = _switch_index(body, co)
            highbit = re.search(
                rf"if\s*\(\s*{re.escape(co)}->ctx_clean_num\s*&\s*0x8000\s*\)", body
            )
            self.assertIsNotNone(
                highbit,
                f"_cocb_{name} has a has_suspend scope and must start with "
                f"`if ({co}->ctx_clean_num & 0x8000)`",
            )
            assert highbit is not None
            if switch_index is not None:
                self.assertLess(
                    highbit.start(), switch_index,
                    "clean high-bit prologue must appear before switch(co->step)",
                )
            self.assertRegex(
                clean_switch_region(coro, name),
                rf"switch\s*\(\s*{re.escape(co)}->ctx_clean_num\s*&\s*0x7FFF\s*\)",
                "a function with cancelling scopes must switch on ctx_clean_num & 0x7FFF",
            )
            self.assertRegex(
                clean_switch_region(coro, name),
                r"default\s*:\s*return\s+0\s*;",
                "cancellation switch must end with default: return 0;",
            )
            pairs = clean_case_pairs(coro, name)
            expected = [
                (clean_attr(scope, "id"), clean_attr(scope, "label")) for scope in cancelling
            ]
            self.assertEqual(
                pairs, expected,
                "clean prologue cases must map each source-order id to that scope's own label",
            )
            # Non-suspending scopes must NOT get a prologue case (their id is
            # still allocated in source order).
            non_suspending_ids = {
                clean_attr(s, "id") for s in scopes if not clean_attr(s, "has_suspend")
            }
            self.assertTrue(
                non_suspending_ids.isdisjoint({n for n, _ in pairs}),
                "non-suspending scope ids must not appear as clean prologue cases",
            )
        else:
            self.assertNotIn(
                "ctx_clean_num", body_active,
                f"_cocb_{name} has no has_suspend scope and must not contain any "
                f"ctx_clean_num reference (including the old clean prologue):\n{body_active[:800]}",
            )
            self.assertNotIn(
                "0x8000", body_active,
                f"_cocb_{name} must not emit a clean high-bit prologue",
            )
            self.assertEqual(clean_case_pairs(coro, name), [])

    def assert_callback_end_comment_only(self, result, plan):
        """Normal callback completion documents the reset as a comment, not an effective store."""
        coro = result.coro_source
        name = plan.name
        co = co_var_of(coro, name)
        raw = callback_body(coro, name)
        active = active_c_text(raw)
        self.assertRegex(
            raw,
            r"//[^\n]*ctx_clean_num\s*=\s*0\s*;",
            f"_cocb_{name} normal end must document the ctx_clean_num reset as a comment",
        )
        father = re.search(
            rf"if\s*\(\s*{re.escape(co)}->father\s*==\s*NULL\s*\)", active
        )
        self.assertIsNotNone(father, f"_cocb_{name} lacks the normal completion block")
        assert father is not None
        before = active[:father.start()].rstrip()
        self.assertNotRegex(
            before,
            r"ctx_clean_num\s*=\s*0\s*;\s*$",
            f"_cocb_{name} must not end with an effective `ctx_clean_num = 0;` store "
            f"(only a comment is allowed)",
        )


# ---------------------------------------------------------------------------
# Plan / generated structure (contract sections: 语法与结构, 正常/取消执行, 自检)
# ---------------------------------------------------------------------------

class CleanPlanStructureTests(CleanTestCase):
    SIMPLE = (
        "_async void task(void)\n"
        "{\n"
        "    int x = 0;\n"
        "    _scope {\n"
        "        x = 1;\n"
        "    } _clean {\n"
        "        use(x);\n"
        "    }\n"
        "}\n"
    )
    SUSPENDING_SIMPLE = (
        "_async void task(void)\n"
        "{\n"
        "    _scope {\n"
        "        _await tick();\n"
        "    } _clean {\n"
        "        use(1);\n"
        "    }\n"
        "}\n"
    )

    def test_simple_scope_clean_plan_fields(self):
        result = self.assert_ok(self.SIMPLE, "clean_basic.c")
        plan = self.plan(result)
        scopes = clean_scopes(plan)
        self.assertEqual(len(scopes), 1)
        scope = scopes[0]
        self.assertEqual(clean_attr(scope, "id"), 1)
        self.assertEqual(clean_attr(scope, "path"), "1")
        self.assertIn(
            clean_attr(scope, "label"), ("", "_ctxgen_clean_task_1"),
            "non-suspending scope labels may be empty or the canonical (unemitted) name",
        )
        self.assertEqual(clean_attr(scope, "parent_id"), 0)
        self.assertFalse(clean_attr(scope, "has_suspend"))
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        line, column = position(self.SIMPLE, "_scope")
        self.assertEqual(clean_attr(scope, "line"), line)
        self.assertEqual(clean_attr(scope, "column"), column)
        # No suspension: no steps, no forced promotion, x stays on the stack.
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(plan.steps, [])
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "x")
        self.assertRegex(result.coro_source, r"\b_scope\s*\{", "_scope macro form must be preserved")
        self.assertRegex(result.coro_source, r"\b_clean\s*\{", "_clean macro form must be preserved")
        self.assertNotRegex(active_c_text(result.coro_source), r"\b(?:_async|_await|_yield|_var_local)\b")
        metadata = result.coro_source.split("*/", 1)[0]
        self.assertRegex(
            metadata, r"id=1 path=1 .*has_suspend=false",
            "metadata/explain still lists non-suspending clean scopes",
        )

    def test_simple_scope_clean_state_machine_structure(self):
        result = self.assert_ok(self.SUSPENDING_SIMPLE, "clean_suspending.c")
        plan = self.plan(result)
        coro = result.coro_source
        co = co_var_of(coro, "task")
        self.assert_prologue(result, plan)
        self.assert_callback_end_comment_only(result, plan)
        self.assert_scope_definitions(result, plan)
        # Entering the scope sets clean id 1 inside the scope body.
        cleaned = active_c_text(coro)
        self.assertRegex(
            cleaned,
            rf"_scope\s*\{{\s*{re.escape(co)}->ctx_clean_num\s*=\s*1\s*;",
            "`_scope {` must set ctx_clean_num to the scope id at block start",
        )
        self.assertRegex(
            cleaned,
            r"_clean\s*\{\s*_ctxgen_clean_task_1\s*:\s*;\s*use\s*\(\s*1\s*\)\s*;",
            "normal fallthrough enters the _clean block, whose label precedes the clean body",
        )
        # Normal top-level clean ending restores 0.
        self.assertRegex(
            cleaned,
            rf"if\s*\(\s*{re.escape(co)}->ctx_clean_num\s*&\s*0x8000\s*\)\s*\{{\s*"
            rf"{re.escape(co)}->ctx_clean_num\s*=\s*0x8000\s*;\s*return\s+0\s*;\s*\}}\s*"
            rf"else\s*(?:\{{\s*)?{re.escape(co)}->ctx_clean_num\s*=\s*0\s*;",
        )
        self.assertEqual(clean_case_numbers(coro, "task"), [1])
        self.assertEqual(clean_case_pairs(coro, "task"), [(1, "_ctxgen_clean_task_1")])
        self.assertIn("_scope {", coro)
        self.assertIn("} _clean {", coro)
        self.assert_label_statements(coro)

    def test_non_suspending_scope_does_not_enter_cancel_state_machine(self):
        """Only has_suspend scopes get ids, labels, cases and ending logic.

        A scope with no suspension cannot be active when the task is destroyed;
        emitting an unreachable cancellation entry would also trigger O2
        may-be-uninitialized warnings in the runtime.  The clean block still
        runs normally with the _scope/_clean macros.
        """
        result = self.assert_ok(self.SIMPLE, "clean_nonsusp.c")
        plan = self.plan(result)
        coro = result.coro_source
        co = co_var_of(coro, "task")
        active = active_c_text(coro)
        callback_active = active_c_text(callback_body(coro, "task"))
        scope = clean_scopes(plan)[0]
        self.assertFalse(clean_attr(scope, "has_suspend"))
        self.assert_prologue(result, plan)
        self.assertEqual(clean_case_pairs(coro, "task"), [])
        self.assertNotIn("ctx_clean_num & 0x7FFF", active)
        label = clean_attr(scope, "label")
        if label:
            self.assertEqual(label_definition_count(coro, label), 0,
                             "non-suspending scope label must not be emitted")
        self.assertNotRegex(
            active,
            rf"{re.escape(co)}->ctx_clean_num\s*=\s*1\s*;",
            "non-suspending scope must not write its id into ctx_clean_num",
        )
        # The scope enters directly and its clean block runs without a label or
        # any trailing cancellation-state branch.
        self.assertRegex(
            active,
            r"_scope\s*\{\s*x\s*=\s*1\s*;\s*\}\s*_clean\s*\{\s*use\s*\(\s*x\s*\)\s*;\s*\}",
            "non-suspending scope keeps plain _scope/_clean bodies without state code",
        )
        self.assertNotIn(
            "ctx_clean_num", callback_active,
            "a function whose only scope is non-suspending must not reference ctx_clean_num in its callback",
        )
        self.assertEqual(
            active.count("ctx_clean_num = 0;"), 1,
            "only the wrapper initializes ctx_clean_num = 0; the callback has no ctx_clean_num store",
        )
        self.assert_callback_end_comment_only(result, plan)
        # Plan and --explain still list the non-suspending clean point.
        metadata = coro.split("*/", 1)[0]
        self.assertRegex(metadata, r"id=1 path=1 .*has_suspend=false")
        with temp_workspace(prefix="co_trans_clean_explain_nonsusp_") as workspace:
            path = write_source(workspace, "nonsusp.c", self.SIMPLE)
            proc = run_cli([str(path), "--explain", "--quiet"], cwd=workspace, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertRegex(
                proc.stdout, r"- id=1 path=1 .*has_suspend=false",
                f"--explain must still list non-suspending clean scopes:\n{proc.stdout}",
            )

    def test_await_resume_clears_stale_son_father_before_freeing(self):
        """Resumed child links must not keep a dangling father pointer."""
        result = self.assert_ok(self.SUSPENDING_SIMPLE, "resume_guard.c")
        coro = result.coro_source
        co = co_var_of(coro, "task")
        active = active_c_text(coro)
        self.assertEqual(
            len(re.findall(
                rf"if\s*\(\s*{re.escape(co)}->son\s*!=\s*NULL\s*\)\s*"
                rf"{re.escape(co)}->son->father\s*=\s*NULL\s*;",
                active,
            )),
            1,
            "every await resume must clear the child's father pointer",
        )
        self.assertRegex(
            active,
            rf"(?s)if\s*\(\s*{re.escape(co)}->son\s*!=\s*NULL\s*\)\s*"
            rf"{re.escape(co)}->son->father\s*=\s*NULL\s*;.{{0,300}}?"
            rf"ctx_mem_data_free\s*\(\s*{re.escape(co)}->son->prv_data\s*\)",
            "the father guard must run before freeing the resumed child",
        )
        self.assert_prologue(result, self.plan(result))
        self.assert_scope_definitions(result, self.plan(result))

    def test_wrapper_init_and_callback_end_reset_is_comment_only(self):
        """Wrapper still initializes ctx_clean_num; callback end only documents the reset."""
        result = self.assert_ok(self.SUSPENDING_SIMPLE, "clean_basic.c")
        coro = result.coro_source
        co = co_var_of(coro, "task")
        _sig, wrapper = wrapper_definition(coro, "task")
        self.assertRegex(
            wrapper, r"->ctx_clean_num\s*=\s*0\s*;",
            "wrapper must initialize ctx_clean_num = 0",
        )
        self.assertRegex(wrapper, r"->step\s*=\s*0\s*;", "wrapper must still reset step")
        self.assert_callback_end_comment_only(result, self.plan(result))
        # The callback still restores ctx_clean_num = 0 on the normal clean path
        # of the top-level cancelling scope (only the callback-end store moved
        # into a comment); the normal completion block itself remains intact.
        active = active_c_text(callback_body(coro, "task"))
        self.assertEqual(
            len(re.findall(r"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*0\s*;", active)),
            1,
            "the only effective ctx_clean_num = 0 store in the callback is the "
            "top-level clean normal-exit restore",
        )
        self.assertRegex(
            active,
            rf"if\s*\(\s*{re.escape(co)}->father\s*==\s*NULL\s*\)",
            "callback normal completion block must remain",
        )

    def test_user_locals_named_co_or_father_use_fresh_object_in_clean_state(self):
        for variable in ("co", "father"):
            with self.subTest(variable=variable):
                source = (
                    "_async void task(void)\n"
                    "{\n"
                    f"    int {variable} = 1;\n"
                    "    _scope {\n"
                    "        _await tick();\n"
                    f"        {variable} = 2;\n"
                    "    } _clean {\n"
                    f"        use({variable});\n"
                    "    }\n"
                    "}\n"
                )
                result = self.assert_ok(source, f"fresh_{variable}.c")
                plan = self.plan(result)
                coro = result.coro_source
                co = co_var_of(coro, "task")
                self.assertNotEqual(
                    co, variable,
                    "user local name collides with the generated coroutine pointer; a fresh name is required",
                )
                self.assert_promoted(plan, {variable})
                self.assert_frame_access(coro, variable)
                self.assert_prologue(result, plan)
                self.assert_scope_definitions(result, plan)
                self.assert_steps_invariants(result, plan)
                _sig, wrapper = wrapper_definition(coro, "task")
                self.assertRegex(wrapper, r"->ctx_clean_num\s*=\s*0\s*;")
                self.assertRegex(
                    active_c_text(coro),
                    rf"_scope\s*\{{\s*{re.escape(co)}->ctx_clean_num\s*=\s*1\s*;",
                    "clean state must use the fresh coroutine pointer name",
                )

    def test_no_scope_function_has_no_clean_prologue(self):
        source = (
            "_async void plain(void)\n"
            "{\n"
            "    _await tick();\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "plain.c")
        plan = self.plan(result)
        self.assertEqual(clean_scopes(plan), [])
        co = co_var_of(result.coro_source, "plain")
        body = callback_body(result.coro_source, "plain")
        active_body = active_c_text(body)
        self.assertNotIn(
            "ctx_clean_num", active_body,
            "a no-scope function must not emit a clean prologue or reference ctx_clean_num",
        )
        self.assertNotIn("0x8000", active_body)
        switch_index = _switch_index(body, co)
        self.assertIsNotNone(switch_index)
        self.assert_prologue(result, plan)
        self.assertEqual(clean_case_pairs(result.coro_source, "plain"), [])
        _sig, wrapper = wrapper_definition(result.coro_source, "plain")
        self.assertRegex(wrapper, r"->ctx_clean_num\s*=\s*0\s*;",
                         "wrapper keeps its ctx_clean_num = 0 initialization")
        self.assertEqual(
            active_c_text(result.coro_source).count("ctx_clean_num = 0;"), 1,
            "only the wrapper writes ctx_clean_num = 0; the callback has no clean state at all",
        )
        self.assert_callback_end_comment_only(result, plan)

    def test_prologue_only_for_cancelling_functions_wrappers_reset_all(self):
        source = (
            "_async void with_scope(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(1);\n"
            "    }\n"
            "}\n"
            "\n"
            "_async void without_scope(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
            "\n"
            "_async void no_suspend(void)\n"
            "{\n"
            "    _scope {\n"
            "        use(2);\n"
            "    } _clean {\n"
            "        use(3);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "multi.c")
        self.assertEqual(len(result.functions), 3)
        for plan in result.functions:
            with self.subTest(function=plan.name):
                self.assert_prologue(result, plan)
                self.assert_callback_end_comment_only(result, plan)
                _sig, wrapper = wrapper_definition(result.coro_source, plan.name)
                self.assertRegex(wrapper, r"->ctx_clean_num\s*=\s*0\s*;")
        with_scope = self.plan(result, "with_scope")
        without_scope = self.plan(result, "without_scope")
        no_suspend = self.plan(result, "no_suspend")
        self.assertTrue(
            any(clean_attr(s, "has_suspend") for s in clean_scopes(with_scope))
        )
        self.assertIn("ctx_clean_num & 0x8000",
                      active_c_text(callback_body(result.coro_source, "with_scope")))
        for plan in (without_scope, no_suspend):
            self.assertNotIn(
                "ctx_clean_num",
                active_c_text(callback_body(result.coro_source, plan.name)),
                f"{plan.name} has no has_suspend scope and must have no clean prologue/state",
            )
        self.assertEqual(
            [clean_attr(s, "id") for s in clean_scopes(self.plan(result, "with_scope"))], [1]
        )
        self.assertEqual(
            [clean_attr(s, "id") for s in clean_scopes(self.plan(result, "no_suspend"))], [1]
        )
        self.assertEqual(clean_scopes(self.plan(result, "without_scope")), [])

    def test_callback_end_has_no_effective_clean_reset_store(self):
        """Callback-end ctx_clean_num reset is comment-only for every function kind."""
        cases = [
            (
                "no-scope",
                "_async void task(void)\n{\n    _await tick();\n}\n",
                False,
            ),
            (
                "only-non-suspending-scope",
                self.SIMPLE,
                False,
            ),
            (
                "suspending-scope",
                self.SUSPENDING_SIMPLE,
                True,
            ),
        ]
        for name, source, has_cancelling in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source, f"end_{name}.c")
                plan = self.plan(result)
                coro = result.coro_source
                co = co_var_of(coro, "task")
                raw = callback_body(coro, "task")
                active = active_c_text(raw)
                self.assertRegex(
                    raw,
                    r"//[^\n]*ctx_clean_num\s*=\s*0\s*;",
                    "normal callback end must document the ctx_clean_num reset as a comment",
                )
                father = re.search(
                    rf"if\s*\(\s*{re.escape(co)}->father\s*==\s*NULL\s*\)", active
                )
                self.assertIsNotNone(father)
                assert father is not None
                before = active[: father.start()].rstrip()
                self.assertNotRegex(
                    before,
                    r"ctx_clean_num\s*=\s*0\s*;\s*$",
                    "callback normal end must not end with an effective ctx_clean_num = 0 store",
                )
                _sig, wrapper = wrapper_definition(coro, "task")
                self.assertRegex(wrapper, r"->ctx_clean_num\s*=\s*0\s*;")
                if has_cancelling:
                    # The top-level normal clean exit still restores 0; no store
                    # exists at the callback end after the clean block.
                    self.assertEqual(
                        len(re.findall(
                            r"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*0\s*;",
                            active,
                        )),
                        1,
                        "only the top-level clean normal exit may store ctx_clean_num = 0",
                    )
                else:
                    self.assertNotIn(
                        "ctx_clean_num", active,
                        "non-cancellable callback must not reference ctx_clean_num at all",
                    )

    def test_destroy_skip_optimization_static_contract(self):
        """Generated contract behind destroy's clean-low15==0 skip optimization.

        A task whose functions have only non-suspending scopes keeps
        ctx_clean_num = 0 (wrapper init) and its callback never references
        ctx_clean_num; destroying it when clean low-15 bits are 0 can therefore
        skip the callback safely.  A cancelling function still exposes the
        high-bit prologue so destroy must call it while a scope is active.
        """
        source = (
            "_async void no_scope(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
            "\n"
            "_async void only_nonsuspending(void)\n"
            "{\n"
            "    _scope {\n"
            "        use(1);\n"
            "    } _clean {\n"
            "        use(2);\n"
            "    }\n"
            "}\n"
            "\n"
            "_async void cancellable(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(3);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "destroy_skip_static.c")
        for name in ("no_scope", "only_nonsuspending"):
            with self.subTest(function=name):
                plan = self.plan(result, name)
                active_cb = active_c_text(callback_body(result.coro_source, name))
                self.assertNotIn(
                    "ctx_clean_num", active_cb,
                    f"{name} must not expose any clean state; destroy can skip its callback",
                )
                self.assertFalse(
                    any(clean_attr(s, "has_suspend") for s in clean_scopes(plan))
                )
                _sig, wrapper = wrapper_definition(result.coro_source, name)
                self.assertRegex(wrapper, r"->ctx_clean_num\s*=\s*0\s*;")
                self.assert_callback_end_comment_only(result, plan)
        cancellable = self.plan(result, "cancellable")
        self.assertTrue(
            any(clean_attr(s, "has_suspend") for s in clean_scopes(cancellable))
        )
        self.assertIn(
            "ctx_clean_num & 0x8000",
            active_c_text(callback_body(result.coro_source, "cancellable")),
            "a cancellable function must keep its high-bit prologue for destroy cleanup",
        )
        self.assert_callback_end_comment_only(result, cancellable)

    def test_nested_ids_paths_labels_parents_and_has_suspend(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {                         // id 1, path 1, has_suspend via nested await\n"
            "        _scope {                     // id 2, path 1_1\n"
            "            _await tick();\n"
            "        } _clean {\n"
            "            use(1);\n"
            "        }\n"
            "        _scope {                     // id 3, path 1_2, no suspend\n"
            "            use(2);\n"
            "        } _clean {\n"
            "            use(3);\n"
            "        }\n"
            "    } _clean {\n"
            "        use(4);\n"
            "    }\n"
            "    _scope {                         // id 4, path 2\n"
            "        _await tick();\n"
            "        _scope {                     // id 5, path 2_1\n"
            "            use(5);\n"
            "        } _clean {\n"
            "            use(6);\n"
            "        }\n"
            "    } _clean {\n"
            "        use(7);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "nested.c")
        plan = self.plan(result)
        scopes = clean_scopes(plan)
        self.assertEqual([clean_attr(s, "id") for s in scopes], [1, 2, 3, 4, 5])
        self.assertEqual(
            [clean_attr(s, "path") for s in scopes],
            ["1", "1_1", "1_2", "2", "2_1"],
        )
        expected_labels = [
            "_ctxgen_clean_task_1",
            "_ctxgen_clean_task_1_1",
            "_ctxgen_clean_task_1_2",
            "_ctxgen_clean_task_2",
            "_ctxgen_clean_task_2_1",
        ]
        for scope, expected_label in zip(scopes, expected_labels):
            if clean_attr(scope, "has_suspend"):
                self.assertEqual(clean_attr(scope, "label"), expected_label)
            else:
                self.assertIn(
                    clean_attr(scope, "label"), ("", expected_label),
                    "non-suspending scope labels may be empty or the canonical unemitted name",
                )
        self.assertEqual(
            [clean_attr(s, "parent_id") for s in scopes], [0, 1, 1, 0, 4],
            "parent_id is the direct outer scope id (id 5's parent is id 4, not path segment 2)",
        )
        self.assertEqual(
            [bool(clean_attr(s, "has_suspend")) for s in scopes],
            [True, True, False, True, False],
        )
        for scope in scopes:
            self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        # Only has_suspend scopes participate in the cancellation switch.  IDs
        # remain source-order (1..5); cases are 1, 2 and 4, each jumping to that
        # scope's own label.  (The all-suspending template-like test below
        # covers the 4->2 / 5->2_1 mapping that catches a 4/5 swap.)
        pairs = clean_case_pairs(result.coro_source, "task")
        self.assertEqual(
            pairs,
            [
                (1, "_ctxgen_clean_task_1"),
                (2, "_ctxgen_clean_task_1_1"),
                (4, "_ctxgen_clean_task_2"),
            ],
        )
        self.assertEqual(clean_case_numbers(result.coro_source, "task"), [1, 2, 4])
        self.assert_prologue(result, plan)
        self.assert_callback_end_comment_only(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)
        # Scope positions are reported at their own _scope tokens.
        expected_positions = [
            position(source, "_scope", n) for n in range(1, 6)
        ]
        self.assertEqual(
            [(clean_attr(s, "line"), clean_attr(s, "column")) for s in scopes],
            expected_positions,
        )
        # Normal clean endings exist only for cancelling scopes: id 2 restores
        # parent id 1; top-level ids 1 and 4 restore 0 with the high-bit branch.
        # Ids 3 and 5 are non-suspending and get no state code at all.
        cleaned = active_c_text(result.coro_source)
        self.assertEqual(len(re.findall(r"if\s*\([^)]*ctx_clean_num\s*&\s*0x8000\)\s*\{\s*[^}]*ctx_clean_num\s*=\s*0x8000\s*;\s*return\s+0\s*;", cleaned)), 2)
        self.assertEqual(len(re.findall(r"if\s*\([^)]*ctx_clean_num\s*&\s*0x8000\)\s*(?:\{\s*)?goto\s+_ctxgen_clean_task_1\s*;", cleaned)), 1)
        self.assertEqual(len(re.findall(r"else\s*(?:\{\s*)?(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*1\s*;", cleaned)), 1)
        self.assertEqual(len(re.findall(
            r"if\s*\([^)]*ctx_clean_num\s*&\s*0x8000\)\s*(?:\{\s*)?"
            r"goto\s+_ctxgen_clean_task_2\s*;", cleaned,
        )), 0)
        self.assertEqual(len(re.findall(r"else\s*(?:\{\s*)?(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*4\s*;", cleaned)), 0)
        for sid in (1, 2, 4):
            self.assertEqual(
                len(re.findall(
                    rf"(?m)^[ \t]*(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*{sid}\s*;",
                    cleaned,
                )), 1,
                f"cancelling scope {sid} must write its own id once at entry",
            )
        for sid in (3, 5):
            self.assertEqual(
                len(re.findall(
                    rf"(?m)^[ \t]*(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*{sid}\s*;",
                    cleaned,
                )), 0,
                f"non-suspending scope {sid} must not write ctx_clean_num",
            )
        self.assertEqual(cleaned.count("use(3);"), 1,
                         "non-suspending clean body still runs normally")
        self.assertEqual(cleaned.count("use(6);"), 1,
                         "non-suspending nested clean body still runs normally")
        # All labels are unique and each is followed by a legal C statement.
        labels, violations = label_followed_by(result.coro_source)
        self.assertEqual(violations, [])
        self.assertEqual(len(labels), len(set(labels)), f"duplicate labels: {labels}")
        for label in (
            "_ctxgen_clean_task_1",
            "_ctxgen_clean_task_1_1",
            "_ctxgen_clean_task_2",
        ):
            self.assertIn(label, labels)
        for label in ("_ctxgen_clean_task_1_2", "_ctxgen_clean_task_2_1"):
            self.assertNotIn(label, labels, "non-suspending scope labels must not be emitted")

    def test_nested_outer_has_suspend_when_only_inner_suspends(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int outer_value = 0;\n"
            "    _scope {\n"
            "        int inner_value = 0;\n"
            "        _scope {\n"
            "            _await tick();\n"
            "        } _clean {\n"
            "            use(inner_value);\n"
            "        }\n"
            "    } _clean {\n"
            "        use(outer_value);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "nested_suspend.c")
        plan = self.plan(result)
        scopes = clean_scopes(plan)
        self.assertEqual(len(scopes), 2)
        self.assertEqual([clean_attr(s, "path") for s in scopes], ["1", "1_1"])
        self.assertEqual([bool(clean_attr(s, "has_suspend")) for s in scopes], [True, True])
        # Both outer values are read in a clean block of a suspending scope and
        # are therefore persisted in the frame.
        self.assert_promoted(plan, {"outer_value", "inner_value"})
        self.assertIn("outer_value", clean_attr(scopes[0], "forced_promoted"))
        self.assertIn("inner_value", clean_attr(scopes[1], "forced_promoted"))
        self.assert_frame_access(result.coro_source, "outer_value")
        self.assert_frame_access(result.coro_source, "inner_value")
        self.assert_steps_invariants(result, plan)

    def test_case_mapping_source_order_with_top_level_4_and_5(self):
        # Mirrors the template's second top-level scope: id 4/5 must NOT map to
        # 2_1/2; id 4 is the top-level scope and id 5 is its nested child.
        source = (
            "_async void fun1(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        _scope {\n"
            "            _await tick();\n"
            "        } _clean {\n"
            "            use(1);\n"
            "        }\n"
            "        _scope {\n"
            "            _await tick();\n"
            "        } _clean {\n"
            "            use(2);\n"
            "        }\n"
            "    } _clean {\n"
            "        use(3);\n"
            "    }\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        _scope {\n"
            "            _await tick();\n"
            "        } _clean {\n"
            "            use(4);\n"
            "        }\n"
            "    } _clean {\n"
            "        use(5);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "template_like.c")
        plan = self.plan(result)
        self.assertEqual(
            [clean_attr(s, "path") for s in clean_scopes(plan)],
            ["1", "1_1", "1_2", "2", "2_1"],
        )
        self.assertEqual(
            clean_case_pairs(result.coro_source, "fun1"),
            [
                (1, "_ctxgen_clean_fun1_1"),
                (2, "_ctxgen_clean_fun1_1_1"),
                (3, "_ctxgen_clean_fun1_1_2"),
                (4, "_ctxgen_clean_fun1_2"),
                (5, "_ctxgen_clean_fun1_2_1"),
            ],
        )
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assertEqual(plan.suspension_count, 5)
        self.assert_steps_invariants(result, plan)

    def test_metadata_comment_lists_clean_scopes_and_forced_promoted(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int guarded = 0;\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(guarded);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "metadata.c")
        plan = self.plan(result)
        metadata = result.coro_source.split("*/", 1)[0]
        self.assertIn("函数名称: task", metadata)
        self.assertIn("清理点:", metadata, "metadata must document clean scopes")
        scope_line = next(
            (line for line in metadata.splitlines() if "清理点" not in line and "id=1" in line),
            "",
        )
        self.assertIn(
            "id=1 path=1 label=_ctxgen_clean_task_1 parent=0 line=4 column=5 "
            "has_suspend=true forced_promoted=guarded",
            scope_line,
            f"metadata clean line mismatch: {scope_line!r}\n{metadata}",
        )
        self.assertIn("guarded", clean_attr(clean_scopes(plan)[0], "forced_promoted"))

    def test_metadata_and_explain_show_none_for_functions_without_clean_scopes(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source, "no_clean.c")
        metadata = result.coro_source.split("*/", 1)[0]
        self.assertRegex(
            metadata,
            r"清理点:\s*\n\s*\*\s*\(无\)",
            f"metadata must explicitly show no clean scopes:\n{metadata}",
        )
        with temp_workspace(prefix="co_trans_clean_explain_none_") as workspace:
            path = write_source(workspace, "no_clean.c", source)
            proc = run_cli([str(path), "--explain", "--quiet"], cwd=workspace, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertRegex(
                proc.stdout,
                r"clean_scopes:\s*\n\s*\(none\)",
                f"--explain must show clean_scopes: (none):\n{proc.stdout}",
            )

    def test_explain_output_shows_clean_scopes(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int guarded = 0;\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(guarded);\n"
            "    }\n"
            "}\n"
        )
        with temp_workspace(prefix="co_trans_clean_explain_") as workspace:
            path = write_source(workspace, "explain.c", source)
            proc = run_cli([str(path), "--explain", "--quiet"], cwd=workspace, timeout=120)
            self.assertEqual(
                proc.returncode, 0,
                f"--explain failed\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )
            out = proc.stdout
            self.assertIn("function: task", out)
            self.assertIn("clean_scopes:", f"--explain must mention clean scopes:\n{out}")
            self.assertIn("_ctxgen_clean_task_1", out)
            self.assertIn("guarded", out)
            self.assertRegex(
                out,
                r"- id=1 path=1 label=_ctxgen_clean_task_1 parent=0 line=4 column=5 "
                r"has_suspend=true forced_promoted=guarded",
                f"--explain clean line mismatch:\n{out}",
            )


# ---------------------------------------------------------------------------
# Syntax / pairing diagnostics (E3012)
# ---------------------------------------------------------------------------

class CleanPairingDiagnosticsTests(CleanTestCase):
    def test_missing_or_malformed_pair_is_e3012(self):
        cases = [
            (
                "scope-without-clean",
                "_async void task(void)\n{\n    _scope {\n        use(1);\n    }\n}\n",
                "}",  # the missing _clean is reported at the token after the scope block
                2,
            ),
            (
                "clean-without-block",
                "_async void task(void)\n{\n    _scope {\n        use(1);\n    } _clean\n}\n",
                "}",  # the missing `{` block is reported at the token after _clean
                2,
            ),
            (
                "scope-without-block",
                "_async void task(void)\n{\n    _scope\n    _clean {\n        use(1);\n    }\n}\n",
                "_clean",  # the missing `{` block is reported at the token after _scope
                1,
            ),
            (
                "semicolon-between-scope-and-clean",
                "_async void task(void)\n{\n    _scope {\n        use(1);\n    }; _clean {\n        use(2);\n    }\n}\n",
                "};",
                1,
            ),
            (
                "standalone-clean-block",
                "_async void task(void)\n{\n    _clean {\n        use(1);\n    }\n}\n",
                "_clean",
                1,
            ),
            (
                "extra-clean-after-pair",
                "_async void task(void)\n{\n    _scope {\n        use(1);\n    } _clean {\n        use(2);\n    } _clean {\n        use(3);\n    }\n}\n",
                "_clean",
                2,
            ),
            (
                "scope-statement-without-block",
                "_async void task(void)\n{\n    _scope;\n}\n",
                "_scope",
                1,
            ),
            (
                "clean-statement-without-block",
                "_async void task(void)\n{\n    _clean;\n}\n",
                "_clean",
                1,
            ),
            (
                "clean-at-eof-without-block",
                "_async void task(void)\n{\n    _scope {\n        use(1);\n    } _clean",
                "_clean",
                1,
            ),
        ]
        for name, source, needle, occurrence in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle, occurrence)[0]
                self.assert_error(source, "E3012", line=expected_line)

    def test_reserved_keywords_in_expressions_or_declarations_are_e3012(self):
        cases = [
            ("scope-in-initializer", "_async void task(void)\n{\n    int x = _scope;\n}\n", "_scope"),
            ("clean-in-initializer", "_async void task(void)\n{\n    int x = _clean;\n}\n", "_clean"),
            ("scope-in-call", "_async void task(void)\n{\n    use(_scope);\n}\n", "_scope"),
            ("clean-in-call", "_async void task(void)\n{\n    use(_clean);\n}\n", "_clean"),
            ("scope-in-await-arg", "_async void task(void)\n{\n    _await fill(_scope);\n}\n", "_scope"),
            ("clean-in-await-arg", "_async void task(void)\n{\n    _await fill(_clean);\n}\n", "_clean"),
            ("scope-in-binary-expression", "_async void task(void)\n{\n    int x = _scope + 1;\n}\n", "_scope"),
            ("clean-in-return", "_async int task(void)\n{\n    return _clean;\n}\n", "_clean"),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3012", line=expected_line)

    def test_unbraced_control_flow_substatement_requires_braces(self):
        """A direct unbraced if/else/while/do/for substatement cannot hold scope+clean.

        Without braces the ``_scope``/``_clean`` macros expand to two separate
        statements, so the clean block would escape the control statement.
        """
        clean = (
            "_scope {\n"
            "            use(1);\n"
            "        } _clean {\n"
            "            use(2);\n"
            "        }"
        )
        cases = [
            ("if", "if (c)\n        " + clean),
            ("if-else-else-branch", "if (c) {\n        } else\n        " + clean),
            ("while", "while (c)\n        " + clean),
            ("for", "for (; c; )\n        " + clean),
            ("switch", "switch (c)\n        " + clean),
            ("do-while", "do\n        " + clean + "\n    while (c);"),
            ("label-under-if", "if (c)\n        retry:\n        " + clean),
            ("label-under-while", "while (c)\n        retry:\n        " + clean),
        ]
        for name, body in cases:
            with self.subTest(case=name):
                source = "_async void task(int c)\n{\n    " + body + "\n}\n"
                expected_line = position(source, "_scope")[0]
                self.assert_error(source, "E3012", line=expected_line)

    def test_braced_control_flow_substatements_are_allowed(self):
        clean = (
            "{\n"
            "            _scope {\n"
            "                use(1);\n"
            "            } _clean {\n"
            "                use(2);\n"
            "            }\n"
            "        }"
        )
        cases = [
            ("if", "if (c) " + clean),
            ("else", "if (c) {\n        } else " + clean),
            ("while", "while (c) " + clean),
            ("for", "for (; c; ) " + clean),
            ("do-while", "do " + clean + " while (c);"),
        ]
        for name, body in cases:
            with self.subTest(case=name):
                source = "_async void task(int c)\n{\n    " + body + "\n}\n"
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assertEqual(len(clean_scopes(plan)), 1)
                self.assertEqual(clean_attr(clean_scopes(plan)[0], "path"), "1")

    def test_valid_pairing_variants_are_accepted(self):
        bodies = {
            "empty-blocks": "_scope { } _clean { }",
            "empty-clean": "_scope { use(1); } _clean { }",
            "trailing-empty-statement": "_scope { use(1); } _clean { use(2); };",
            "comment-between-blocks": "_scope { use(1); } /* between */ _clean { use(2); }",
            "one-line-pair": "_scope { use(1); } _clean { use(2); }",
            "nested-pairs": "_scope { use(1); _scope { use(2); } _clean { use(3); } } _clean { use(4); }",
            "normal-code-around": "use(0); _scope { use(1); } _clean { use(2); } use(3);",
            "scope-inside-plain-block": "{ _scope { use(1); } _clean { use(2); } }",
        }
        for name, body in bodies.items():
            with self.subTest(case=name):
                source = "_async void task(void)\n{\n    " + body + "\n}\n"
                result = self.assert_ok(source)
                self.assertGreaterEqual(len(clean_scopes(self.plan(result))), 1)
                active = active_c_text(result.coro_source)
                self.assertRegex(active, r"\b_scope\s*\{")
                self.assertRegex(active, r"\b_clean\s*\{")
                self.assert_label_statements(result.coro_source)


# ---------------------------------------------------------------------------
# _clean content diagnostics (E3013)
# ---------------------------------------------------------------------------

class CleanContentDiagnosticsTests(CleanTestCase):
    def test_suspension_tokens_in_clean_are_e3013(self):
        cases = [
            ("await", "        _await tick();\n", "_await"),
            (
                "await-static",
                "        _await_static(obj) tick();\n",
                "_await_static",
            ),
            ("yield", "        _yield();\n", "_yield"),
        ]
        for name, body, needle in cases:
            with self.subTest(case=name):
                source = _clean_void(body)
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3013", line=expected_line)

    def test_async_function_inside_clean_is_e3013(self):
        source = _clean_void(
            "        _async void inner(void)\n"
            "        {\n"
            "            use(1);\n"
            "        }\n"
        )
        expected_line = position(source, "_async void inner")[0]
        self.assert_error(source, "E3013", line=expected_line)

    def test_return_goto_and_user_labels_in_clean_are_e3013(self):
        cases = [
            (
                "return-void",
                "_async void task(void)\n{\n    _scope {\n        use(0);\n    } _clean {\n        return;\n    }\n}\n",
                "return",
            ),
            (
                "return-value",
                "_async int task(void)\n{\n    _scope {\n        use(0);\n    } _clean {\n        return 1;\n    }\n}\n",
                "return",
            ),
            (
                "goto",
                "_async void task(void)\n{\n    _scope {\n        use(0);\n    } _clean {\n        goto after;\n    }\n    after:\n    use(1);\n}\n",
                "goto",
            ),
            (
                "user-label",
                "_async void task(void)\n{\n    _scope {\n        use(0);\n    } _clean {\n    here:\n        use(1);\n    }\n}\n",
                "here",
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3013", line=expected_line)

    def test_static_extern_and_var_markers_in_clean_are_e3013(self):
        cases = [
            ("static-local", "        static int saved = 0;\n        use(saved);\n", "static"),
            ("extern-local", "        extern int external_value;\n        use(external_value);\n", "extern"),
            ("var-local", "        _var_local int local = 0;\n        use(local);\n", "_var_local"),
            ("var-frame", "        _var_frame int framed = 0;\n        use(framed);\n", "_var_frame"),
        ]
        for name, body, needle in cases:
            with self.subTest(case=name):
                source = _clean_void(body)
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3013", line=expected_line)

    def test_nested_scope_or_clean_inside_clean_is_e3013(self):
        cases = [
            (
                "nested-scope-clean",
                "        _scope {\n            use(1);\n        } _clean {\n            use(2);\n        }\n",
                "_scope",
                2,
            ),
            (
                "nested-clean-only",
                "        _clean {\n            use(1);\n        }\n",
                "_clean",
                2,
            ),
        ]
        for name, body, needle, occurrence in cases:
            with self.subTest(case=name):
                source = _clean_void(body)
                expected_line = position(source, needle, occurrence)[0]
                self.assert_error(source, "E3013", line=expected_line)

    def test_out_of_range_break_continue_in_clean_is_e3013(self):
        cases = [
            (
                "break-in-clean-inside-while",
                "_async void task(int c)\n{\n    while (c) {\n        _scope {\n            _await tick();\n        } _clean {\n            break;\n        }\n    }\n}\n",
                "break",
            ),
            (
                "continue-in-clean-inside-while",
                "_async void task(int c)\n{\n    while (c) {\n        _scope {\n            _await tick();\n        } _clean {\n            continue;\n        }\n    }\n}\n",
                "continue",
            ),
            (
                "break-in-clean-inside-switch",
                "_async void task(int c)\n{\n    switch (c) {\n    case 0:\n        _scope {\n            _await tick();\n        } _clean {\n            break;\n        }\n        break;\n    default:\n        break;\n    }\n}\n",
                "break",
            ),
            (
                "break-in-clean-inside-do",
                "_async void task(int c)\n{\n    do {\n        _scope {\n            _await tick();\n        } _clean {\n            break;\n        }\n    } while (c);\n}\n",
                "break",
            ),
            (
                "break-in-clean-if-without-local-loop",
                "_async void task(int c)\n{\n    while (c) {\n        _scope {\n            _await tick();\n        } _clean {\n            if (c) {\n                break;\n            }\n        }\n    }\n}\n",
                "break",
            ),
            (
                "continue-in-clean-local-switch",
                "_async void task(int c)\n{\n    while (c) {\n        _scope {\n            _await tick();\n        } _clean {\n            switch (c) {\n            default:\n                continue;\n            }\n        }\n    }\n}\n",
                "continue",
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3013", line=expected_line)

    def test_clean_allows_its_own_sync_control_flow(self):
        """Local if/loops/switch and break/continue inside them are legal in _clean."""
        body = (
            "        int local = 0;\n"
            "        switch (v) {\n"
            "        case 0:\n"
            "            local = 1;\n"
            "            break;\n"
            "        case 1:\n"
            "            local = 2;\n"
            "            break;\n"
            "        default:\n"
            "            local = 3;\n"
            "            break;\n"
            "        }\n"
            "        while (local > 0) {\n"
            "            if (local == 2) {\n"
            "                break;\n"
            "            }\n"
            "            local--;\n"
            "            continue;\n"
            "        }\n"
            "        for (int i = 0; i < 2; i++) {\n"
            "            if (i) {\n"
            "                continue;\n"
            "            }\n"
            "            use(i);\n"
            "        }\n"
            "        do {\n"
            "            local++;\n"
            "            if (local > 4) {\n"
            "                break;\n"
            "            }\n"
            "        } while (local < 3);\n"
            "        use(local);\n"
        )
        source = _clean_void(body, params="int v")
        result = self.assert_ok(source, "clean_control.c")
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(plan.steps, [])
        self.assert_promoted(plan, set())
        scope = clean_scopes(plan)[0]
        self.assertFalse(clean_attr(scope, "has_suspend"))
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assert_no_frame_access(result.coro_source, "local")
        self.assert_no_frame_access(result.coro_source, "i")
        self.assert_label_statements(result.coro_source)

    def test_clean_allows_await_and_scope_words_in_comments_and_strings(self):
        body = (
            "        // _await fake(); _scope { } _clean { } return; goto x;\n"
            "        /* _async void fake(void) { _yield(); } */\n"
            '        const char *text = "_await _scope _clean _yield";\n'
            "        char quote = '\\'';\n"
            "        use(text, quote);\n"
        )
        source = _clean_void(body)
        result = self.assert_ok(source, "clean_text.c")
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(plan.steps, [])
        self.assertIn("_await fake(); _scope { } _clean { } return; goto x;", result.coro_source)
        self.assertIn('"_await _scope _clean _yield"', result.coro_source)
        self.assertIn("'\\''", result.coro_source)
        self.assertNotRegex(active_c_text(result.coro_source), r"\b(?:_await|_async|_yield)\b")


# ---------------------------------------------------------------------------
# goto / case control-flow across clean scopes (E3014)
# ---------------------------------------------------------------------------

class CleanControlFlowDiagnosticsTests(CleanTestCase):
    def test_goto_into_scope_is_e3014(self):
        cases = [
            (
                "outside-to-scope",
                "_async void task(int c)\n"
                "{\n"
                "    if (c) {\n"
                "        goto inside;\n"
                "    }\n"
                "    _scope {\n"
                "        _await tick();\n"
                "    inside:\n"
                "        use(1);\n"
                "    } _clean {\n"
                "        use(2);\n"
                "    }\n"
                "}\n",
                "goto",
            ),
            (
                "outer-scope-to-inner-scope",
                "_async void task(int c)\n"
                "{\n"
                "    _scope {\n"
                "        _await tick();\n"
                "        if (c) {\n"
                "            goto inner;\n"
                "        }\n"
                "        _scope {\n"
                "            _await tick();\n"
                "        inner:\n"
                "            use(1);\n"
                "        } _clean {\n"
                "            use(2);\n"
                "        }\n"
                "    } _clean {\n"
                "        use(3);\n"
                "    }\n"
                "}\n",
                "goto",
            ),
            (
                "sibling-scope",
                "_async void task(int c)\n"
                "{\n"
                "    _scope {\n"
                "        _await tick();\n"
                "        if (c) {\n"
                "            goto sibling;\n"
                "        }\n"
                "    } _clean {\n"
                "        use(1);\n"
                "    }\n"
                "    _scope {\n"
                "        _await tick();\n"
                "    sibling:\n"
                "        use(2);\n"
                "    } _clean {\n"
                "        use(3);\n"
                "    }\n"
                "}\n",
                "goto",
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3014", line=expected_line)

    def test_case_default_at_different_clean_depth_is_e3014(self):
        cases = [
            (
                "case-inside-scope-switch-outside",
                "_async void task(int c)\n"
                "{\n"
                "    switch (c) {\n"
                "    case 0:\n"
                "        _scope {\n"
                "            _await tick();\n"
                "        case 1:\n"
                "            use(1);\n"
                "        } _clean {\n"
                "            use(2);\n"
                "        }\n"
                "        break;\n"
                "    default:\n"
                "        break;\n"
                "    }\n"
                "}\n",
                "case 1:",
            ),
            (
                "default-inside-scope-switch-outside",
                "_async void task(int c)\n"
                "{\n"
                "    switch (c) {\n"
                "    case 0:\n"
                "        _scope {\n"
                "            _await tick();\n"
                "        default:\n"
                "            use(1);\n"
                "        } _clean {\n"
                "            use(2);\n"
                "        }\n"
                "        break;\n"
                "    }\n"
                "}\n",
                "default:",
            ),
            (
                "case-in-inner-scope-switch-in-outer-scope",
                "_async void task(int c)\n"
                "{\n"
                "    _scope {\n"
                "        _await tick();\n"
                "        switch (c) {\n"
                "        case 0:\n"
                "            _scope {\n"
                "                _await tick();\n"
                "            case 1:\n"
                "                use(1);\n"
                "            } _clean {\n"
                "                use(2);\n"
                "            }\n"
                "            break;\n"
                "        default:\n"
                "            break;\n"
                "        }\n"
                "    } _clean {\n"
                "        use(3);\n"
                "    }\n"
                "}\n",
                "case 1:",
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3014", line=expected_line)

    def test_outer_switch_case_or_default_inside_clean_is_rejected(self):
        cases = [
            (
                "case",
                "_async void task(int c)\n"
                "{\n"
                "    switch (c) {\n"
                "    case 0:\n"
                "        _scope {\n"
                "            _await tick();\n"
                "        } _clean {\n"
                "        case 1:\n"
                "            use(1);\n"
                "        }\n"
                "        break;\n"
                "    default:\n"
                "        break;\n"
                "    }\n"
                "}\n",
                "case 1:",
            ),
            (
                "default",
                "_async void task(int c)\n"
                "{\n"
                "    switch (c) {\n"
                "    case 0:\n"
                "        _scope {\n"
                "            _await tick();\n"
                "        } _clean {\n"
                "        default:\n"
                "            use(1);\n"
                "        }\n"
                "        break;\n"
                "    }\n"
                "}\n",
                "default:",
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3014", line=expected_line)

    def test_switch_and_cases_at_the_same_clean_depth_are_allowed(self):
        cases = [
            (
                "switch-outside-scope-inside-case",
                "_async void task(int c)\n"
                "{\n"
                "    switch (c) {\n"
                "    case 0: {\n"
                "        _scope {\n"
                "            _await tick();\n"
                "            use(1);\n"
                "        } _clean {\n"
                "            use(2);\n"
                "        }\n"
                "        break;\n"
                "    }\n"
                "    default:\n"
                "        break;\n"
                "    }\n"
                "}\n",
            ),
            (
                "switch-inside-scope-cases-inside-same-scope",
                "_async void task(int c)\n"
                "{\n"
                "    _scope {\n"
                "        _await tick();\n"
                "        switch (c) {\n"
                "        case 0:\n"
                "            use(1);\n"
                "            break;\n"
                "        default:\n"
                "            break;\n"
                "        }\n"
                "    } _clean {\n"
                "        use(2);\n"
                "    }\n"
                "}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                self.assertEqual(len(clean_scopes(self.plan(result))), 1)
                self.assert_label_statements(result.coro_source)


    def test_case_default_in_clean_without_local_switch_is_e3013(self):
        cases = [
            (
                "case-without-any-switch",
                "_async void task(int c)\n"
                "{\n"
                "    _scope {\n"
                "        _await tick();\n"
                "    } _clean {\n"
                "    case 1:\n"
                "        use(1);\n"
                "    }\n"
                "}\n",
                "case 1:",
            ),
            (
                "default-without-any-switch",
                "_async void task(int c)\n"
                "{\n"
                "    _scope {\n"
                "        _await tick();\n"
                "    } _clean {\n"
                "    default:\n"
                "        use(1);\n"
                "    }\n"
                "}\n",
                "default:",
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3013", line=expected_line)


# ---------------------------------------------------------------------------
# Reserved names, preprocessor collisions and the scope-count limit
# ---------------------------------------------------------------------------

class CleanReservedAndLimitTests(CleanTestCase):
    def test_scope_clean_as_local_or_parameter_names_is_e3008(self):
        cases = [
            (
                "local-scope",
                "_async void task(void)\n{\n    int _scope = 1;\n    use(_scope);\n}\n",
                "int _scope",
            ),
            (
                "local-clean",
                "_async void task(void)\n{\n    int _clean = 1;\n    use(_clean);\n}\n",
                "int _clean",
            ),
            (
                "parameter-scope",
                "_async void task(int _scope)\n{\n    use(_scope);\n}\n",
                "int _scope",
            ),
            (
                "parameter-clean",
                "_async void task(int _clean)\n{\n    use(_clean);\n}\n",
                "int _clean",
            ),
            (
                "async-function-name-scope",
                "_async void _scope(void)\n{\n    use(1);\n}\n",
                "_scope",
            ),
            (
                "async-function-name-clean",
                "_async void _clean(void)\n{\n    use(1);\n}\n",
                "_clean",
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3008", line=expected_line)

    def test_scope_clean_as_user_label_is_e3008(self):
        cases = [
            ("label-scope", "_async void task(void)\n{\n_scope:\n    use(1);\n}\n", "_scope:"),
            (
                "label-clean",
                "_async void task(void)\n{\n_clean:\n    use(1);\n}\n",
                "_clean:",
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                expected_line = position(source, needle)[0]
                self.assert_error(source, "E3008", line=expected_line)

    def test_goto_target_using_reserved_name_is_e3012(self):
        for name in ("_scope", "_clean"):
            with self.subTest(name=name):
                source = (
                    "_async void task(void)\n"
                    "{\n"
                    f"    goto {name};\n"
                    "}\n"
                )
                self.assert_error(source, "E3012", line=3)

    def test_user_labels_colliding_with_clean_generated_labels_are_rejected(self):
        for label in (
            "_ctxgen_clean_task_1",
            "_ctxgen_break_task_1",
            "_ctxgen_continue_task_1",
        ):
            with self.subTest(label=label):
                source = (
                    "_async void task(int c)\n"
                    "{\n"
                    f"{label}:\n"
                    "    _await tick();\n"
                    f"    goto {label};\n"
                    "}\n"
                )
                self.assert_error(source, "E3008", line=3)

    def test_preprocessor_mentioning_scope_or_clean_keyword_is_e3006(self):
        cases = [
            ("define-scope", "#define _scope if(1)\n", 1),
            ("define-clean", "#define _clean while(0);\n", 1),
            ("macro-body-mentions-scope", "#define MY_SCOPE _scope\n", 1),
            ("macro-body-mentions-clean", "#define MY_CLEAN _clean\n", 1),
        ]
        for name, prefix, line in cases:
            with self.subTest(case=name):
                source = prefix + "_async void task(void)\n{\n    use(1);\n}\n"
                self.assert_error(source, "E3006", line=line)

    def test_preprocessor_colliding_with_ctx_clean_num_is_e3008(self):
        cases = [
            ("define-ctx-clean-num", "#define ctx_clean_num 0\n"),
            ("macro-body-ctx-clean-num", "#define MY_CLEAN_NUM ctx_clean_num\n"),
        ]
        for name, prefix in cases:
            with self.subTest(case=name):
                source = prefix + "_async void task(void)\n{\n    use(1);\n}\n"
                self.assert_error(source, "E3008", line=1)

    def test_ordinary_non_async_function_may_use_scope_macros_untouched(self):
        source = (
            "void plain(void)\n"
            "{\n"
            "    _scope {\n"
            "        use(1);\n"
            "    } _clean {\n"
            "        use(2);\n"
            "    }\n"
            "}\n"
            "\n"
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(3);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "mix.c")
        plan = self.plan(result)
        self.assertEqual(plan.name, "task")
        self.assertEqual(len(clean_scopes(plan)), 1)
        # Non-async functions are not emitted into the generated implementation;
        # their source text is simply left alone and must not raise.
        self.assertNotIn("void plain", result.coro_source)
        self.assert_prologue(result, plan)

    def test_clean_scope_count_limit_uses_e3015(self):
        limit_name = "MAX_CLEAN_SCOPES"
        self.assertTrue(
            hasattr(self.translator, limit_name),
            f"translator must expose module constant {limit_name} for the 0x7FFF limit",
        )
        original = getattr(self.translator, limit_name)
        self.assertEqual(original, 0x7FFF, "clean scope limit constant must default to 0x7FFF")
        two_scopes = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        use(0);\n"
            "    } _clean {\n"
            "        use(1);\n"
            "    }\n"
            "    _scope {\n"
            "        use(2);\n"
            "    } _clean {\n"
            "        use(3);\n"
            "    }\n"
            "}\n"
        )
        three_scopes = two_scopes.replace(
            "    }\n}\n",
            "    }\n"
            "    _scope {\n"
            "        use(4);\n"
            "    } _clean {\n"
            "        use(5);\n"
            "    }\n"
            "}\n",
            1,
        )
        try:
            setattr(self.translator, limit_name, 2)
            ok = self.assert_ok(two_scopes, "limit_ok.c")
            self.assertEqual(
                [clean_attr(s, "id") for s in clean_scopes(self.plan(ok))], [1, 2]
            )
            line = position(three_scopes, "_scope", 3)[0]
            self.assert_error(three_scopes, "E3015", line=line)
        finally:
            setattr(self.translator, limit_name, original)


# ---------------------------------------------------------------------------
# Early exits: inline cleanup (finally semantics) and goto-replaced jumps
# ---------------------------------------------------------------------------

class CleanEarlyExitTests(CleanTestCase):
    def _inline_regex(self, call: str, state: str, tail: str) -> str:
        return (
            rf"\{{\s*{re.escape(call)}\s*\(\s*\)\s*;\s*\}}\s*"
            rf"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*{re.escape(state)}\s*;\s*"
            rf"{re.escape(tail)}"
        )

    def test_return_void_in_scope_inlines_clean_then_goto_end(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        return;\n"
            "    } _clean {\n"
            "        clean_return_a();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "ret_void.c")
        plan = self.plan(result)
        coro = result.coro_source
        co = co_var_of(coro, "task")
        active = active_c_text(coro)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assertEqual(len(find_all(active, "clean_return_a();")), 2,
                         "clean body must appear once inline and once in the normal _clean block")
        self.assertRegex(
            active,
            self._inline_regex("clean_return_a", "0", "goto _ctxgen_end_task;"),
            "return inside a scope must run an inline clean copy, reset ctx_clean_num to 0, "
            "then jump to the normal end label",
        )
        self.assertRegex(
            active,
            rf"_clean\s*\{{\s*_ctxgen_clean_task_1\s*:\s*;\s*clean_return_a\s*\(\s*\)\s*;",
            "normal _clean block must keep its own label and body",
        )
        self.assertRegex(
            active,
            r"(?s)_ctxgen_end_task\s*:\s*;.{0,600}?"
            r"if\s*\(\s*co->father\s*==\s*NULL\s*\)",
            "early return must target the normal end label",
        )
        end_region = re.search(
            r"_ctxgen_end_task\s*:\s*;(.*?)if\s*\(\s*co->father\s*==\s*NULL",
            active, re.S,
        )
        self.assertIsNotNone(end_region)
        assert end_region is not None
        self.assertNotRegex(
            end_region.group(1),
            rf"{re.escape(co)}->ctx_clean_num\s*=\s*0\s*;",
            "callback normal end must not contain an effective ctx_clean_num = 0 store "
            "(round 3: comment-only)",
        )
        raw = coro
        raw_end = re.search(
            r"_ctxgen_end_task\s*:\s*;(.*?)if\s*\(\s*" + re.escape(co) + r"->father\s*==\s*NULL",
            raw, re.S,
        )
        self.assertIsNotNone(raw_end)
        assert raw_end is not None
        self.assertRegex(
            raw_end.group(1),
            r"//[^\n]*ctx_clean_num\s*=\s*0\s*;",
            "callback normal end must document the ctx_clean_num reset as a comment",
        )
        self.assert_steps_invariants(result, plan)
        labels, violations = label_followed_by(coro)
        self.assertEqual(violations, [])
        self.assertEqual(len(labels), len(set(labels)), f"duplicate labels: {labels}")

    def test_return_value_is_evaluated_before_inline_cleanup(self):
        source = (
            "_async int task(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        return compute(1, 2);\n"
            "    } _clean {\n"
            "        clean_retval();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "ret_value.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        self.assertEqual(len(find_all(active, "clean_retval();")), 2)
        self.assertRegex(
            active,
            r"_coretval_\s*=\s*compute\s*\(\s*1\s*,\s*2\s*\)\s*;\s*"
            + self._inline_regex("clean_retval", "0", "goto _ctxgen_end_task;"),
            "non-void return must store the return value BEFORE running inline cleanups",
        )
        self.assertRegex(
            active,
            r"_clean\s*\{\s*_ctxgen_clean_task_1\s*:\s*;\s*clean_retval\s*\(\s*\)\s*;",
        )
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_return_in_nested_scopes_inlines_cleans_inner_to_outer(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            return;\n"
            "        } _clean {\n"
            "            clean_inner();\n"
            "        }\n"
            "    } _clean {\n"
            "        clean_outer();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "ret_nested.c")
        plan = self.plan(result)
        scopes = clean_scopes(plan)
        self.assertEqual([clean_attr(s, "path") for s in scopes], ["1", "1_1"])
        self.assertEqual([bool(clean_attr(s, "has_suspend")) for s in scopes], [True, True])
        active = active_c_text(result.coro_source)
        self.assertEqual(len(find_all(active, "clean_inner();")), 2)
        self.assertEqual(len(find_all(active, "clean_outer();")), 2)
        inner_positions = find_all(active, "clean_inner();")
        outer_positions = find_all(active, "clean_outer();")
        self.assertLess(inner_positions[0], outer_positions[0],
                        "inline cleanup must run inner scope before outer scope")
        self.assertLess(outer_positions[0], inner_positions[1],
                        "inline copies must precede the normal _clean blocks")
        self.assertRegex(
            active,
            r"\{\s*clean_inner\s*\(\s*\)\s*;\s*\}\s*"
            r"\{\s*clean_outer\s*\(\s*\)\s*;\s*\}\s*"
            r"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*0\s*;\s*goto\s+_ctxgen_end_task\s*;",
            "nested return must inline every active clean block inner-to-outer, then "
            "reset ctx_clean_num to 0 and goto end",
        )
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)
        labels, violations = label_followed_by(result.coro_source)
        self.assertEqual(violations, [])
        self.assertEqual(len(labels), len(set(labels)))

    def test_return_outside_scope_does_not_inline_cleanup(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    if (c) {\n"
            "        return;\n"
            "    }\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        clean_after();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "ret_outside.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        self.assertEqual(
            len(find_all(active, "clean_after();")), 1,
            "a return outside every scope must not execute/inline clean bodies",
        )
        self.assertNotRegex(
            active,
            r"\{\s*clean_after\s*\(\s*\)\s*;\s*\}",
            "return outside a scope must not create an inline clean block",
        )
        goto_end = active.find("goto _ctxgen_end_task;")
        self.assertGreaterEqual(goto_end, 0)
        self.assertLess(
            goto_end, active.find("clean_after();"),
            "early return before the scope must jump to end before the normal clean block",
        )
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_break_crossing_scope_uses_generated_goto_after_loop(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            break;\n"
            "        } _clean {\n"
            "            clean_break();\n"
            "        }\n"
            "    }\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "break_scope.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        gotos = goto_label_names(coro, "break", "task")
        self.assertEqual(len(gotos), 1, f"expected one generated break goto, got {gotos}\n{active}")
        label = gotos[0]
        self.assertRegex(label, r"^_ctxgen_break_task_\d+$")
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertRegex(active, rf"{re.escape(label)}\s*:\s*;")
        self.assertEqual(len(find_all(active, "clean_break();")), 2)
        self.assertRegex(
            active,
            self._inline_regex("clean_break", "0", f"goto {label};"),
            "cross-scope break must inline clean, restore ctx_clean_num=0, then goto the label",
        )
        self.assertNotRegex(active, r"\bbreak\s*;",
                            "the cross-scope break must not remain a literal break captured by do-while")
        _open, close = block_span(active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{")
        label_pos = active.find(f"{label}:")
        use_after_pos = active.find("use(1);")
        self.assertGreater(label_pos, close, "break label must be emitted after the target loop")
        self.assertLess(label_pos, use_after_pos,
                        "break label must be placed before code following the target loop")
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_continue_crossing_scope_uses_goto_at_loop_body_end(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            continue;\n"
            "        } _clean {\n"
            "            clean_continue();\n"
            "        }\n"
            "    }\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "continue_scope.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        gotos = goto_label_names(coro, "continue", "task")
        self.assertEqual(len(gotos), 1, f"expected one generated continue goto, got {gotos}\n{active}")
        label = gotos[0]
        self.assertRegex(label, r"^_ctxgen_continue_task_\d+$")
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertEqual(len(find_all(active, "clean_continue();")), 2)
        self.assertRegex(
            active,
            self._inline_regex("clean_continue", "0", f"goto {label};"),
            "cross-scope continue must inline clean, restore ctx_clean_num=0, then goto the label",
        )
        self.assertNotRegex(active, r"\bcontinue\s*;",
                            "the cross-scope continue must not remain a literal continue")
        open_index, close = block_span(active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{")
        label_pos = active.find(f"{label}:")
        self.assertGreater(label_pos, open_index)
        self.assertLess(label_pos, close,
                        "continue label must be at the end of the target loop body, before '}'")
        self.assertLess(label_pos, active.find("use(1);"))
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_break_across_two_scopes_inlines_inner_then_outer(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            _scope {\n"
            "                _await tick();\n"
            "                break;\n"
            "            } _clean {\n"
            "                clean_inner();\n"
            "            }\n"
            "        } _clean {\n"
            "            clean_outer();\n"
            "        }\n"
            "    }\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "break_two.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        self.assertEqual([clean_attr(s, "path") for s in clean_scopes(plan)], ["1", "1_1"])
        self.assertEqual(len(find_all(active, "clean_inner();")), 2)
        self.assertEqual(len(find_all(active, "clean_outer();")), 2)
        gotos = goto_label_names(coro, "break", "task")
        self.assertEqual(len(gotos), 1)
        label = gotos[0]
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertRegex(
            active,
            r"\{\s*clean_inner\s*\(\s*\)\s*;\s*\}\s*"
            r"\{\s*clean_outer\s*\(\s*\)\s*;\s*\}\s*"
            rf"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*0\s*;\s*goto\s+{re.escape(label)}\s*;",
            "break crossing two scopes must inline inner then outer clean, restore 0, then goto",
        )
        self.assertNotRegex(active, r"\bbreak\s*;")
        _open, close = block_span(active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{")
        self.assertGreater(active.find(f"{label}:"), close)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_break_with_target_loop_inside_outer_scope_restores_outer_id(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        while (c) {\n"
            "            _scope {\n"
            "                _await tick();\n"
            "                break;\n"
            "            } _clean {\n"
            "                clean_inner();\n"
            "            }\n"
            "        }\n"
            "        use(1);\n"
            "    } _clean {\n"
            "        clean_outer();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "break_outer.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        scopes = clean_scopes(plan)
        self.assertEqual([clean_attr(s, "path") for s in scopes], ["1", "1_1"])
        gotos = goto_label_names(coro, "break", "task")
        self.assertEqual(len(gotos), 1)
        label = gotos[0]
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertEqual(len(find_all(active, "clean_inner();")), 2)
        self.assertEqual(
            len(find_all(active, "clean_outer();")), 1,
            "breaking only the inner scope must not inline the outer clean block",
        )
        self.assertRegex(
            active,
            r"\{\s*clean_inner\s*\(\s*\)\s*;\s*\}\s*"
            rf"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*1\s*;\s*goto\s+{re.escape(label)}\s*;",
            "target loop inside the outer scope requires restoring ctx_clean_num to the outer id",
        )
        self.assertNotRegex(active, r"\bbreak\s*;")
        _open, close = block_span(active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{")
        label_pos = active.find(f"{label}:")
        self.assertGreater(label_pos, close)
        self.assertLess(label_pos, active.find("use(1);"))
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_continue_with_target_loop_inside_outer_scope_restores_outer_id(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        while (c) {\n"
            "            _scope {\n"
            "                _await tick();\n"
            "                continue;\n"
            "            } _clean {\n"
            "                clean_inner();\n"
            "            }\n"
            "        }\n"
            "        use(1);\n"
            "    } _clean {\n"
            "        clean_outer();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "continue_outer.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        gotos = goto_label_names(coro, "continue", "task")
        self.assertEqual(len(gotos), 1)
        label = gotos[0]
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertEqual(len(find_all(active, "clean_inner();")), 2)
        self.assertEqual(len(find_all(active, "clean_outer();")), 1)
        self.assertRegex(
            active,
            r"\{\s*clean_inner\s*\(\s*\)\s*;\s*\}\s*"
            rf"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*1\s*;\s*goto\s+{re.escape(label)}\s*;",
        )
        self.assertNotRegex(active, r"\bcontinue\s*;")
        open_index, close = block_span(active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{")
        label_pos = active.find(f"{label}:")
        self.assertGreater(label_pos, open_index)
        self.assertLess(label_pos, close)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_break_targeting_switch_outside_scope_gets_label_after_switch(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    switch (c) {\n"
            "    case 0:\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            break;\n"
            "        } _clean {\n"
            "            clean_switch();\n"
            "        }\n"
            "        break;\n"
            "    default:\n"
            "        break;\n"
            "    }\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "break_switch.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        gotos = goto_label_names(coro, "break", "task")
        self.assertEqual(len(gotos), 1, f"only the cross-scope break becomes a goto: {gotos}")
        label = gotos[0]
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertEqual(len(find_all(active, "clean_switch();")), 2)
        self.assertRegex(
            active,
            self._inline_regex("clean_switch", "0", f"goto {label};"),
        )
        # The break after the scope and the default break target the switch
        # without leaving a scope, so they stay literal.
        self.assertEqual(
            len(re.findall(r"\bbreak\s*;", active)), 2,
            "non-cross-scope breaks must remain literal",
        )
        _open, close = block_span(active, r"switch\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{")
        label_pos = active.find(f"{label}:")
        self.assertGreater(label_pos, close, "break label must be after the target switch")
        self.assertLess(label_pos, active.find("use(1);"))
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_non_crossing_break_continue_stay_literal(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        while (c) {\n"
            "            if (c) {\n"
            "                break;\n"
            "            }\n"
            "        }\n"
            "        for (int i = 0; i < 2; i++) {\n"
            "            if (i) {\n"
            "                continue;\n"
            "            }\n"
            "            use(i);\n"
            "        }\n"
            "    } _clean {\n"
            "        use(1);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "local_break.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        self.assertEqual(goto_label_names(result.coro_source, "break", "task"), [])
        self.assertEqual(goto_label_names(result.coro_source, "continue", "task"), [])
        self.assertNotIn("_ctxgen_break_task_", active)
        self.assertNotIn("_ctxgen_continue_task_", active)
        self.assertRegex(active, r"\bbreak\s*;")
        self.assertRegex(active, r"\bcontinue\s*;")
        self.assertEqual(len(find_all(active, "use(1);")), 1)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_goto_leaving_scope_inlines_clean_before_user_goto(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        goto after;\n"
            "    } _clean {\n"
            "        clean_goto();\n"
            "    }\n"
            "after:\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "goto_leave.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        self.assertEqual(len(find_all(active, "clean_goto();")), 2)
        self.assertRegex(
            active,
            self._inline_regex("clean_goto", "0", "goto after;"),
            "goto leaving a scope must inline clean, restore ctx_clean_num=0, then goto the user label",
        )
        self.assertEqual(label_definition_count(result.coro_source, "after"), 1)
        self.assertEqual(goto_label_names(result.coro_source, "break", "task"), [])
        self.assertEqual(goto_label_names(result.coro_source, "continue", "task"), [])
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan, user_label_count=1)

    def test_goto_from_inner_to_outer_label_restores_outer_id(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            goto next;\n"
            "        } _clean {\n"
            "            clean_inner();\n"
            "        }\n"
            "    next:\n"
            "        use(1);\n"
            "    } _clean {\n"
            "        clean_outer();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "goto_inner.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        self.assertEqual(len(find_all(active, "clean_inner();")), 2)
        self.assertEqual(len(find_all(active, "clean_outer();")), 1)
        self.assertRegex(
            active,
            self._inline_regex("clean_inner", "1", "goto next;"),
            "goto from inner to an outer-scope label must inline only the exited clean "
            "and restore the outer scope id",
        )
        self.assertEqual(label_definition_count(result.coro_source, "next"), 1)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan, user_label_count=1)

    def test_goto_leaving_non_suspending_scope_restores_nearest_suspending_id(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        _scope {\n"
            "            goto next;\n"
            "        } _clean {\n"
            "            clean_inner_ns();\n"
            "        }\n"
            "    next:\n"
            "        use(1);\n"
            "    } _clean {\n"
            "        clean_outer();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "goto_ns_outer.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        scopes = clean_scopes(plan)
        self.assertEqual(
            [bool(clean_attr(s, "has_suspend")) for s in scopes], [True, False]
        )
        self.assertEqual(len(find_all(active, "clean_inner_ns();")), 2)
        self.assertEqual(len(find_all(active, "clean_outer();")), 1)
        self.assertRegex(
            active,
            r"\{\s*clean_inner_ns\s*\(\s*\)\s*;\s*\}\s*"
            r"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*1\s*;\s*goto\s+next\s*;",
            "goto out of a non-suspending inner scope restores the suspending outer id 1",
        )
        self.assertEqual(label_definition_count(result.coro_source, "next"), 1)
        self.assertEqual(goto_label_names(result.coro_source, "break", "task"), [])
        self.assertEqual(goto_label_names(result.coro_source, "continue", "task"), [])
        inner_label = clean_attr(scopes[1], "label")
        if inner_label:
            self.assertEqual(label_definition_count(result.coro_source, inner_label), 0)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan, user_label_count=1)

    def test_goto_within_same_scope_keeps_clean_only_in_normal_block(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        if (c) {\n"
            "            goto again;\n"
            "        }\n"
            "        use(1);\n"
            "    again:\n"
            "        use(2);\n"
            "    } _clean {\n"
            "        use(3);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "goto_same.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        self.assertEqual(
            len(find_all(active, "use(3);")), 1,
            "goto that stays in the same scope must not inline the clean block",
        )
        self.assertNotRegex(active, r"\{\s*use\(3\);\s*\}")
        self.assertIn("goto again;", active)
        self.assertNotRegex(active, r"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*0\s*;\s*goto again;")
        self.assertEqual(label_definition_count(result.coro_source, "again"), 1)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan, user_label_count=1)

    def test_goto_over_scope_does_not_inline_clean(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    if (c) {\n"
            "        goto after;\n"
            "    }\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        clean_skipped();\n"
            "    }\n"
            "after:\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "goto_over.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        self.assertEqual(len(find_all(active, "clean_skipped();")), 1)
        self.assertNotRegex(active, r"\{\s*clean_skipped\s*\(\s*\)\s*;\s*\}")
        self.assertIn("goto after;", active)
        self.assertEqual(label_definition_count(result.coro_source, "after"), 1)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan, user_label_count=1)

    def test_multiple_breaks_to_same_target_share_one_generated_label(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            break;\n"
            "        } _clean {\n"
            "            clean_a();\n"
            "        }\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            break;\n"
            "        } _clean {\n"
            "            clean_b();\n"
            "        }\n"
            "    }\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "break_shared.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        gotos = goto_label_names(coro, "break", "task")
        self.assertEqual(len(gotos), 2)
        self.assertEqual(gotos[0], gotos[1], "breaks to the same target must share one label")
        label = gotos[0]
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertRegex(
            active,
            self._inline_regex("clean_a", "0", f"goto {label};"),
        )
        self.assertRegex(
            active,
            self._inline_regex("clean_b", "0", f"goto {label};"),
        )
        self.assertNotRegex(active, r"\bbreak\s*;")
        _open, close = block_span(active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{")
        self.assertGreater(active.find(f"{label}:"), close)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_break_and_continue_to_same_loop_share_target_number(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            if (c) {\n"
            "                continue;\n"
            "            }\n"
            "            break;\n"
            "        } _clean {\n"
            "            clean_once();\n"
            "        }\n"
            "    }\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "break_continue.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        breaks = goto_label_names(coro, "break", "task")
        continues = goto_label_names(coro, "continue", "task")
        self.assertEqual(len(breaks), 1)
        self.assertEqual(len(continues), 1)
        self.assertRegex(breaks[0], r"^_ctxgen_break_task_(\d+)$")
        self.assertRegex(continues[0], r"^_ctxgen_continue_task_(\d+)$")
        break_n = re.search(r"_(\d+)$", breaks[0]).group(1)
        continue_n = re.search(r"_(\d+)$", continues[0]).group(1)
        self.assertEqual(break_n, continue_n,
                         "break and continue targeting the same loop must share the target number")
        self.assertEqual(label_definition_count(coro, breaks[0]), 1)
        self.assertEqual(label_definition_count(coro, continues[0]), 1)
        self.assertEqual(len(find_all(active, "clean_once();")), 3)
        self.assertRegex(
            active,
            self._inline_regex("clean_once", "0", f"goto {breaks[0]};"),
        )
        self.assertRegex(
            active,
            self._inline_regex("clean_once", "0", f"goto {continues[0]};"),
        )
        open_index, close = block_span(active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{")
        self.assertGreater(active.find(f"{breaks[0]}:"), close)
        cont_pos = active.find(f"{continues[0]}:")
        self.assertGreater(cont_pos, open_index)
        self.assertLess(cont_pos, close)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_two_loop_targets_get_distinct_numbers_in_source_order(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            break;\n"
            "        } _clean {\n"
            "            clean_one();\n"
            "        }\n"
            "    }\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            break;\n"
            "        } _clean {\n"
            "            clean_two();\n"
            "        }\n"
            "    }\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "two_targets.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        gotos = goto_label_names(coro, "break", "task")
        self.assertEqual(
            gotos,
            ["_ctxgen_break_task_1", "_ctxgen_break_task_2"],
            "target control structures are numbered in source order",
        )
        for label, call in zip(
            gotos, ("clean_one", "clean_two")
        ):
            self.assertEqual(label_definition_count(coro, label), 1)
            self.assertRegex(active, self._inline_regex(call, "0", f"goto {label};"))
        self.assertEqual(len(find_all(active, "clean_one();")), 2)
        self.assertEqual(len(find_all(active, "clean_two();")), 2)
        self.assertNotRegex(active, r"\bbreak\s*;")
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_multiple_returns_repeat_independent_inline_blocks(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        if (c) {\n"
            "            return;\n"
            "        }\n"
            "        return;\n"
            "    } _clean {\n"
            "        // CLEAN_TWO_RETURNS_MARKER\n"
            "        int tmp = 0;\n"
            "        tmp++;\n"
            "        clean_twice(tmp);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "two_returns.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        self.assertEqual(
            len(find_all(active, "clean_twice(tmp);")), 3,
            "two returns + normal clean must each contain a clean copy",
        )
        self.assertEqual(
            len(find_all(active, "int tmp = 0;")), 3,
            "each inline clean copy must be its own block and redeclare clean-local variables",
        )
        self.assertEqual(
            result.coro_source.count("CLEAN_TWO_RETURNS_MARKER"), 1,
            "comments must stay only in the normal _clean block, not inline copies",
        )
        self.assertRegex(
            active,
            r"\{\s*int\s+tmp\s*=\s*0\s*;\s*tmp\+\+\s*;\s*clean_twice\s*\(\s*tmp\s*\)\s*;\s*\}\s*"
            r"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*0\s*;\s*goto\s+_ctxgen_end_task\s*;",
            "each inline clean copy must be wrapped in its own `{ ... }` block",
        )
        self.assertEqual(active.count("goto _ctxgen_end_task;"), 2)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)
        labels, violations = label_followed_by(result.coro_source)
        self.assertEqual(violations, [])
        self.assertEqual(len(labels), len(set(labels)))

    def test_return_in_non_suspending_scope_still_inlines_clean(self):
        """Finally semantics are independent of cancellation: return always inlines clean."""
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        return;\n"
            "    } _clean {\n"
            "        clean_no_suspend();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "ret_nonsusp.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        scope = clean_scopes(plan)[0]
        self.assertFalse(clean_attr(scope, "has_suspend"))
        self.assertEqual(len(find_all(active, "clean_no_suspend();")), 2)
        self.assertRegex(
            active,
            r"\{\s*clean_no_suspend\s*\(\s*\)\s*;\s*\}\s*goto\s+_ctxgen_end_task\s*;",
            "return inside a non-suspending scope must still inline its clean body; "
            "with no cancelling scope the callback must not write ctx_clean_num",
        )
        self.assertRegex(
            active,
            r"_clean\s*\{\s*clean_no_suspend\s*\(\s*\)\s*;\s*\}",
            "non-suspending clean block has no label and no trailing cancellation branch",
        )
        self.assertEqual(clean_case_pairs(coro, "task"), [])
        label = clean_attr(scope, "label")
        if label:
            self.assertEqual(label_definition_count(coro, label), 0)
        self.assertNotIn(
            "ctx_clean_num", active_c_text(callback_body(coro, "task")),
            "return/cleanup in a function with no has_suspend scope must not reference ctx_clean_num",
        )
        self.assertEqual(
            active.count("ctx_clean_num = 0;"), 1,
            "only the wrapper initializes ctx_clean_num in a non-cancellable function",
        )
        self.assert_prologue(result, plan)
        self.assert_callback_end_comment_only(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)
        labels, violations = label_followed_by(coro)
        self.assertEqual(violations, [])
        self.assertEqual(len(labels), len(set(labels)))

    def test_break_out_of_non_suspending_scope_still_uses_generated_goto(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            break;\n"
            "        } _clean {\n"
            "            clean_ns_break();\n"
            "        }\n"
            "    }\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source, "break_nonsusp.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        self.assertFalse(clean_attr(clean_scopes(plan)[0], "has_suspend"))
        self.assertEqual(plan.suspension_count, 0)
        gotos = goto_label_names(coro, "break", "task")
        self.assertEqual(len(gotos), 1)
        label = gotos[0]
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertEqual(len(find_all(active, "clean_ns_break();")), 2)
        self.assertRegex(
            active,
            rf"\{{\s*clean_ns_break\s*\(\s*\)\s*;\s*\}}\s*goto\s+{re.escape(label)}\s*;",
            "break leaving a non-suspending scope must inline clean then goto the break label "
            "without a ctx_clean_num store (no has_suspend scope exists)",
        )
        self.assertNotRegex(active, r"\bbreak\s*;")
        _open, close = block_span(
            active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{"
        )
        self.assertGreater(active.find(f"{label}:"), close)
        self.assertLess(active.find(f"{label}:"), active.find("use(1);"))
        self.assertNotIn(
            "ctx_clean_num", active_c_text(callback_body(coro, "task")),
            "non-cancellable callback must not reference ctx_clean_num",
        )
        self.assertEqual(
            active.count("ctx_clean_num = 0;"), 1,
            "only the wrapper initializes ctx_clean_num in a non-cancellable function",
        )
        clean_label = clean_attr(clean_scopes(plan)[0], "label")
        if clean_label:
            self.assertEqual(label_definition_count(coro, clean_label), 0)
        self.assert_prologue(result, plan)
        self.assert_callback_end_comment_only(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_break_exiting_non_suspending_scope_restores_nearest_suspending_id(self):
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        while (c) {\n"
            "            _scope {\n"
            "                break;\n"
            "            } _clean {\n"
            "                clean_inner_ns();\n"
            "            }\n"
            "        }\n"
            "        use(1);\n"
            "    } _clean {\n"
            "        clean_outer();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "break_ns_outer.c")
        plan = self.plan(result)
        coro = result.coro_source
        active = active_c_text(coro)
        scopes = clean_scopes(plan)
        self.assertEqual([clean_attr(s, "path") for s in scopes], ["1", "1_1"])
        self.assertEqual(
            [bool(clean_attr(s, "has_suspend")) for s in scopes], [True, False],
            "outer scope has a suspension after the loop; the inner scope has none",
        )
        self.assertEqual([clean_attr(s, "parent_id") for s in scopes], [0, 1])
        gotos = goto_label_names(coro, "break", "task")
        self.assertEqual(len(gotos), 1)
        label = gotos[0]
        self.assertEqual(label_definition_count(coro, label), 1)
        self.assertEqual(len(find_all(active, "clean_inner_ns();")), 2)
        self.assertEqual(
            len(find_all(active, "clean_outer();")), 1,
            "breaking the inner scope must not inline the still-active outer clean",
        )
        self.assertRegex(
            active,
            r"\{\s*clean_inner_ns\s*\(\s*\)\s*;\s*\}\s*"
            r"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*1\s*;\s*"
            rf"goto\s+{re.escape(label)}\s*;",
            "the target loop is inside the suspending outer scope; restore its id 1",
        )
        self.assertNotRegex(active, r"\bbreak\s*;")
        self.assertNotRegex(active, r"ctx_clean_num\s*=\s*2\s*;")
        _open, close = block_span(
            active, r"while\s*\(\s*(?:[A-Za-z_]\w*\s*->\s*)?c\s*\)\s*\{"
        )
        label_pos = active.find(f"{label}:")
        self.assertGreater(label_pos, close)
        self.assertLess(label_pos, active.find("use(1);"))
        self.assertLess(label_pos, active.find("_ctxgen_clean_task_1:"))
        inner_label = clean_attr(scopes[1], "label")
        if inner_label:
            self.assertEqual(label_definition_count(coro, inner_label), 0)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_return_in_nested_non_suspending_scope_inlines_all_exited_cleans(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        _scope {\n"
            "            return;\n"
            "        } _clean {\n"
            "            clean_inner();\n"
            "        }\n"
            "    } _clean {\n"
            "        clean_outer();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "ret_nested_ns.c")
        plan = self.plan(result)
        active = active_c_text(result.coro_source)
        scopes = clean_scopes(plan)
        self.assertEqual(
            [bool(clean_attr(s, "has_suspend")) for s in scopes], [True, False]
        )
        self.assertEqual(len(find_all(active, "clean_inner();")), 2)
        self.assertEqual(len(find_all(active, "clean_outer();")), 2)
        self.assertRegex(
            active,
            r"\{\s*clean_inner\s*\(\s*\)\s*;\s*\}\s*"
            r"\{\s*clean_outer\s*\(\s*\)\s*;\s*\}\s*"
            r"(?:[A-Za-z_]\w*\s*->\s*)?ctx_clean_num\s*=\s*0\s*;\s*"
            r"goto\s+_ctxgen_end_task\s*;",
            "return inside a non-suspending inner scope must inline inner then outer clean",
        )
        inner_label = clean_attr(scopes[1], "label")
        if inner_label:
            self.assertEqual(label_definition_count(result.coro_source, inner_label), 0)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)


# ---------------------------------------------------------------------------
# Forced promotion of locals referenced by a clean block (contract section 5)
# ---------------------------------------------------------------------------

class CleanPromotionTests(CleanTestCase):
    def test_clean_reads_and_writes_force_outer_auto_locals_into_frame(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int counter = 0;\n"
            "    int cleaned = 0;\n"
            "    _scope {\n"
            "        counter = 1;\n"
            "        _await tick();\n"
            "        counter = 2;\n"
            "    } _clean {\n"
            "        use(counter);\n"
            "        cleaned = 1;\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "promote_rw.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertTrue(clean_attr(scope, "has_suspend"))
        self.assertEqual(
            set(clean_attr(scope, "forced_promoted")), {"counter", "cleaned"},
            "clean reads AND writes of outer auto locals must be forced into the frame",
        )
        self.assert_promoted(plan, {"counter", "cleaned"})
        self.assertEqual(set(frame_field_names(plan)), {"counter", "cleaned"})
        self.assert_frame_access(result.coro_source, "counter")
        self.assert_frame_access(result.coro_source, "cleaned")
        fv = frame_var_of(result.coro_source, "task")
        active = active_c_text(result.coro_source)
        self.assertRegex(
            active,
            rf"use\s*\(\s*{re.escape(fv)}->counter\s*\)\s*;\s*"
            rf"{re.escape(fv)}->cleaned\s*=\s*1\s*;",
            "clean body must access the frame fields, including a write-only local",
        )
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_parameter_used_by_clean_is_frame_but_not_forced_promoted(self):
        source = (
            "_async void task(int value)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(value);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "promote_param.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertEqual(list(plan.parameters), ["value"])
        self.assertEqual(frame_field_names(plan), ["value"])
        self.assertEqual(
            list(clean_attr(scope, "forced_promoted")), [],
            "parameters are already in the frame and must not be listed as forced auto locals",
        )
        fv = frame_var_of(result.coro_source, "task")
        self.assertRegex(
            active_c_text(result.coro_source),
            rf"use\s*\(\s*{re.escape(fv)}->value\s*\)\s*;",
            "clean body must read the parameter through its frame field",
        )
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_clean_local_declaration_is_not_promoted_or_forced(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int outer = 0;\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        outer = 1;\n"
            "    } _clean {\n"
            "        int local = 7;\n"
            "        use(local);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "clean_local.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "local")
        self.assert_no_frame_access(result.coro_source, "outer")
        self.assertRegex(
            active_c_text(result.coro_source),
            r"int\s+local\s*=\s*7\s*;\s*use\s*\(\s*local\s*\)\s*;",
            "clean-local auto variables stay stack locals",
        )
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_forced_arrays_structs_pointers_and_reassigned_locals(self):
        source = (
            "struct record { int value; };\n"
            "_async void task(int c)\n"
            "{\n"
            "    int arr[3];\n"
            "    struct record s;\n"
            "    int target = 0;\n"
            "    int *ptr = 0;\n"
            "    int value = 1;\n"
            "    _scope {\n"
            "        value = 2;\n"
            "        _await tick();\n"
            "        value = 3;\n"
            "        if (c) {\n"
            "            value = 4;\n"
            "        }\n"
            "    } _clean {\n"
            "        arr[0] = value;\n"
            "        s.value = value;\n"
            "        ptr = &target;\n"
            "        use(ptr);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "promote_complex.c")
        plan = self.plan(result)
        expected = {"arr", "s", "target", "ptr", "value"}
        scope = clean_scopes(plan)[0]
        self.assertTrue(clean_attr(scope, "has_suspend"))
        self.assertEqual(set(clean_attr(scope, "forced_promoted")), expected)
        self.assert_promoted(plan, expected)
        self.assertEqual(
            set(frame_field_names(plan)), expected | {"c"},
            "frame fields include the parameter c plus the forced auto locals",
        )
        for name in expected:
            self.assert_frame_access(result.coro_source, name)
        fv = frame_var_of(result.coro_source, "task")
        active = active_c_text(result.coro_source)
        self.assertRegex(active, rf"{re.escape(fv)}->arr\s*\[\s*0\s*\]\s*=\s*{re.escape(fv)}->value\s*;")
        self.assertRegex(active, rf"{re.escape(fv)}->s\.value\s*=\s*{re.escape(fv)}->value\s*;")
        self.assertRegex(active, rf"{re.escape(fv)}->ptr\s*=\s*&\s*{re.escape(fv)}->target\s*;")
        self.assertRegex(active, rf"use\s*\(\s*{re.escape(fv)}->ptr\s*\)\s*;")
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_forced_array_with_initializer_is_e3011(self):
        cases = [
            (
                "initializer-list",
                "_async void task(void)\n"
                "{\n"
                "    int buf[2] = {1, 2};\n"
                "    _scope {\n"
                "        _await tick();\n"
                "    } _clean {\n"
                "        use(buf[0]);\n"
                "    }\n"
                "}\n",
            ),
            (
                "string-initializer",
                "_async void task(void)\n"
                "{\n"
                '    char text[] = "hi";\n'
                "    _scope {\n"
                "        _await tick();\n"
                "    } _clean {\n"
                "        use(text[0]);\n"
                "    }\n"
                "}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                self.assert_error(source, "E3011", line=3)

    def test_initialized_array_in_suspend_free_scope_is_not_forced(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "    int buf[2] = {1, 2};\n"
            "    _scope {\n"
            "        use(buf[0]);\n"
            "    } _clean {\n"
            "        use(buf[1]);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "array_no_force.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertFalse(clean_attr(scope, "has_suspend"))
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "buf")
        self.assertIn("{1, 2}", result.coro_source)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_var_local_used_by_clean_of_suspending_scope_is_e3007(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int local = 0;\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(local);\n"
            "    }\n"
            "}\n"
        )
        error = self.assert_error(source, "E3007")
        diag = next(d for d in error.diagnostics if d.code == "E3007")
        self.assertIn("_clean", diag.message,
                      f"E3007 message must mention the _clean forced-read reason: {diag.message}")

    def test_var_local_used_by_suspend_free_clean_is_safe(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int local = 0;\n"
            "    _scope {\n"
            "        use(1);\n"
            "    } _clean {\n"
            "        use(local);\n"
            "    }\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source, "varlocal_clean_safe.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertFalse(clean_attr(scope, "has_suspend"))
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assert_promoted(plan, set())
        self.assertIn("local", plan.liveness_safe_locals)
        self.assert_no_frame_access(result.coro_source, "local")
        self.assertNotIn("_var_local", active_c_text(result.coro_source))
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_var_frame_used_by_clean_is_promoted_and_forced(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_frame int framed = 0;\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(framed);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "var_frame_clean.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertIn("framed", clean_attr(scope, "forced_promoted"))
        self.assert_promoted(plan, {"framed"})
        self.assert_frame_access(result.coro_source, "framed")
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_static_and_global_referenced_by_clean_are_not_promoted(self):
        source = (
            "int global_value = 0;\n"
            "_async void task(void)\n"
            "{\n"
            "    static int static_value = 0;\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        use(global_value, static_value);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "static_clean.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "global_value")
        self.assert_no_frame_access(result.coro_source, "static_value")
        self.assertIn("static int static_value = 0;", result.coro_source)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_outer_local_read_by_clean_is_not_forced_when_scope_has_no_suspend(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value = 0;\n"
            "    _scope {\n"
            "        value = 1;\n"
            "    } _clean {\n"
            "        use(value);\n"
            "    }\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source, "no_force_later_await.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertFalse(clean_attr(scope, "has_suspend"),
                         "a suspend after the scope does not make the scope cancellable")
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "value")
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_has_suspend_ignores_keywords_in_comments_and_strings(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int value = 0;\n"
            "    _scope {\n"
            "        // _await fake(); _yield();\n"
            '        const char *text = "_await _yield _await_static";\n'
            "        use(text);\n"
            "    } _clean {\n"
            "        use(value);\n"
            "    }\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source, "has_suspend_text.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertFalse(clean_attr(scope, "has_suspend"),
                         "comment/string suspension words must not mark the scope as suspending")
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assert_promoted(plan, set())
        self.assertIn("value", plan.liveness_safe_locals)
        self.assert_no_frame_access(result.coro_source, "value")
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_clean_local_arrays_structs_and_pointers_stay_stack_locals(self):
        source = (
            "struct record { int value; };\n"
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        int local_arr[2];\n"
            "        local_arr[0] = 1;\n"
            "        struct record r;\n"
            "        r.value = 2;\n"
            "        int *p = &local_arr[0];\n"
            "        use(local_arr[0]);\n"
            "        use(r.value);\n"
            "        use(p);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "clean_local_complex.c")
        plan = self.plan(result)
        scope = clean_scopes(plan)[0]
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assert_promoted(plan, set())
        for name in ("local_arr", "r", "p"):
            self.assert_no_frame_access(result.coro_source, name)
        self.assertIn("int local_arr[2];", result.coro_source)
        self.assertIn("struct record r;", result.coro_source)
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)


# ---------------------------------------------------------------------------
# Comments, string/char literals and inline-copy text handling
# ---------------------------------------------------------------------------

class CleanCommentAndStringTests(CleanTestCase):
    @staticmethod
    def _enclosing_block_raw(text: str, index: int) -> str:
        start = text.rfind("{", 0, index)
        depth = 0
        for pos in range(start, len(text)):
            if text[pos] == "{":
                depth += 1
            elif text[pos] == "}":
                depth -= 1
                if depth == 0:
                    return text[start:pos + 1]
        raise AssertionError("could not locate enclosing inline clean block")

    def test_clean_comments_stay_in_normal_block_and_not_inline_copies(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        // SCOPE_BODY_MARKER\n"
            "        _await tick();\n"
            "        return;\n"
            "    } _clean {\n"
            "        // CLEAN_BODY_MARKER\n"
            "        clean_body_marker();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "clean_comments.c")
        plan = self.plan(result)
        raw = result.coro_source
        active = active_c_text(raw)
        self.assertEqual(raw.count("SCOPE_BODY_MARKER"), 1,
                         "scope-body comment must be preserved exactly once")
        self.assertEqual(raw.count("CLEAN_BODY_MARKER"), 1,
                         "clean comment must stay only in the normal _clean block")
        self.assertRegex(
            raw,
            r"_clean\s*\{\s*_ctxgen_clean_task_1\s*:\s*;\s*// CLEAN_BODY_MARKER",
            "normal _clean block must retain its label, then the original comment",
        )
        positions = find_all(active, "clean_body_marker();")
        self.assertEqual(len(positions), 2)
        self.assertLess(positions[0], positions[1],
                        "inline copy must precede the normal _clean block")
        inline_block = self._enclosing_block_raw(raw, raw.find("clean_body_marker();"))
        self.assertNotIn("CLEAN_BODY_MARKER", inline_block,
                         "inline clean copies must not repeat comments")
        self.assertNotIn("SCOPE_BODY_MARKER", inline_block)
        self.assertNotIn("//", inline_block)
        self.assertNotIn("CLEAN_BODY_MARKER", active)
        self.assertNotIn("SCOPE_BODY_MARKER", active)
        self.assertNotRegex(active, r"\b(?:_await|_async|_yield)\b")
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_scope_comments_with_suspend_words_create_no_steps(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value = 0;\n"
            "    _scope {\n"
            "        // _await fake(); _yield(); _await_static(obj) tick();\n"
            "        /* _async void fake(void) { _await ghost(); } */\n"
            "        use(value);\n"
            "    } _clean {\n"
            "        // _await fake_clean();\n"
            "        use(1);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "comment_no_steps.c")
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(plan.steps, [])
        scope = clean_scopes(plan)[0]
        self.assertFalse(clean_attr(scope, "has_suspend"))
        self.assertEqual(list(clean_attr(scope, "forced_promoted")), [])
        self.assertIn("_await fake(); _yield(); _await_static(obj) tick();", result.coro_source)
        self.assertIn("_await fake_clean();", result.coro_source)
        self.assertNotRegex(active_c_text(result.coro_source), r"\b(?:_await|_await_static|_yield|_async)\b")
        self.assertEqual(
            clean_case_pairs(result.coro_source, "task"), [],
            "a scope with only comment/string suspension words is non-suspending",
        )
        self.assertEqual(label_definition_count(result.coro_source, "_ctxgen_clean_task_1"), 0)
        self.assert_prologue(result, plan)
        self.assert_callback_end_comment_only(result, plan)
        self.assertNotIn(
            "ctx_clean_num", active_c_text(callback_body(result.coro_source, "task")),
            "comment-only suspension words must not make the callback emit clean state",
        )

    def test_clean_strings_and_chars_are_not_rewritten(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value = 1;\n"
            "    _scope {\n"
            "        _await tick();\n"
            "    } _clean {\n"
            "        // value must not be rewritten inside this comment\n"
            '        use(value, "value _clean _scope", \'v\');\n'
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "clean_strings.c")
        plan = self.plan(result)
        raw = result.coro_source
        fv = frame_var_of(raw, "task")
        self.assertIn("// value must not be rewritten inside this comment", raw)
        self.assertIn('"value _clean _scope"', raw)
        self.assertIn("'v'", raw)
        self.assertRegex(
            raw,
            rf"use\s*\(\s*{re.escape(fv)}->value\s*,\s*\"value _clean _scope\"\s*,\s*'v'\s*\)\s*;",
        )
        self.assertNotIn("/* value", raw)
        self.assert_frame_access(raw, "value")
        self.assert_prologue(result, plan)
        self.assert_scope_definitions(result, plan)
        self.assert_steps_invariants(result, plan)

    def test_line_mode_inline_copy_suppresses_comments_and_line_directives(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        // LINE_SCOPE_MARKER\n"
            "        _await tick();\n"
            "        return;\n"
            "    } _clean {\n"
            "        // LINE_CLEAN_MARKER\n"
            "        clean_body_marker();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "clean_line.c", enable_line=True)
        raw = result.coro_source
        self.assertEqual(raw.count("LINE_SCOPE_MARKER"), 1)
        self.assertEqual(raw.count("LINE_CLEAN_MARKER"), 1,
                         "line mode must also keep clean comments only in the normal block")
        self.assertRegex(raw, r'#line\s+\d+\s+"clean_line\.c"')
        inline_call_raw = raw.find("clean_body_marker();")
        inline_block = self._enclosing_block_raw(raw, inline_call_raw)
        self.assertNotIn("#line", inline_block,
                         "inline clean copies must suppress #line directives")
        self.assertNotIn("LINE_CLEAN_MARKER", inline_block)
        self.assertIn("clean_body_marker();", raw)
        self.assert_prologue(result, self.plan(result))
        self.assert_scope_definitions(result, self.plan(result))
        self.assert_steps_invariants(result, self.plan(result))

    def test_active_output_keeps_scope_macros_but_no_async_keywords(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value = 0;\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        value = 1;\n"
            "    } _clean {\n"
            "        use(value);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source, "active.c")
        active = active_c_text(result.coro_source)
        self.assertNotRegex(active, r"\b(?:_async|_await|_await_static|_yield|_var_local|_var_frame)\b")
        self.assertRegex(active, r"\b_scope\s*\{")
        self.assertRegex(active, r"\b_clean\s*\{")
        self.assertIn("value", result.functions[0].promoted)


# ---------------------------------------------------------------------------
# Strict compile-only checks (gcc -std=c99 -Wall -Wextra -Werror -pedantic)
# ---------------------------------------------------------------------------

class CleanCompileTests(CleanTestCase):
    def _compile(self, source: str, *, filename: str = "clean_compile.c",
                 enable_line: bool = False):
        cc = find_c_compiler()
        if cc is None:
            self.skipTest("no C compiler found (set CC or install gcc/clang/cc)")
        result = self.translate(source, filename, enable_line=enable_line)
        self.assertTrue(result.generated)
        with temp_workspace(prefix="co_trans_clean_compile_") as workspace:
            write_source(workspace, "ctx.h", STUB_CTX_H)
            write_source(workspace, filename, source)
            write_source(workspace, filename + ".coro", result.coro_source)
            write_source(workspace, filename + ".coro.h", result.header_source)
            driver = "compile_driver.c"
            write_source(
                workspace,
                driver,
                COMPILE_HELPERS + "\n" + f'#include "{filename}.coro"\n',
            )
            obj = workspace / "compile_driver.o"
            proc = run_command(
                [
                    cc, "-std=c99", "-Wall", "-Wextra", "-Werror", "-pedantic",
                    f"-I{workspace}", "-c", str(workspace / driver), "-o", str(obj),
                ],
                cwd=workspace,
                timeout=120,
            )
            self.assertEqual(
                proc.returncode, 0,
                "strict compile of generated clean code failed\n"
                "----- stderr -----\n" + proc.stderr + "\n"
                "----- generated head -----\n" + result.coro_source[:4000],
            )
            self.assertTrue(obj.is_file())
        return result

    def test_compile_basic_return_with_clean_local_declaration(self):
        source = (
            "_async void tick(void)\n"
            "{\n"
            "    _yield();\n"
            "}\n"
            "\n"
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        return;\n"
            "    } _clean {\n"
            "        int local = 0;\n"
            "        local++;\n"
            "        clean_body_marker();\n"
            "        use(local);\n"
            "    }\n"
            "}\n"
        )
        result = self._compile(source)
        self.assertEqual(len(clean_scopes(self.plan(result, "task"))), 1)

    def test_compile_nested_goto_replaced_break_continue_and_clean_switch(self):
        source = (
            "_async void tick(void)\n"
            "{\n"
            "    _yield();\n"
            "}\n"
            "\n"
            "_async void task(int c)\n"
            "{\n"
            "    while (c) {\n"
            "        _scope {\n"
            "            _await tick();\n"
            "            _scope {\n"
            "                _await tick();\n"
            "                if (c) {\n"
            "                    continue;\n"
            "                }\n"
            "                break;\n"
            "            } _clean {\n"
            "                clean_inner();\n"
            "            }\n"
            "        } _clean {\n"
            "            clean_outer();\n"
            "        }\n"
            "    }\n"
            "    _scope {\n"
            "        _await tick();\n"
            "        switch (c) {\n"
            "        case 0:\n"
            "            clean_switch();\n"
            "            break;\n"
            "        default:\n"
            "            break;\n"
            "        }\n"
            "        if (c) {\n"
            "            goto done;\n"
            "        }\n"
            "        return;\n"
            "    } _clean {\n"
            "        int local = c;\n"
            "        local++;\n"
            "        switch (local) {\n"
            "        case 0:\n"
            "            clean_body_marker();\n"
            "            break;\n"
            "        default:\n"
            "            break;\n"
            "        }\n"
            "    }\n"
            "done:\n"
            "    c = 0;\n"
            "    use(c);\n"
            "}\n"
        )
        result = self._compile(source)
        plan = self.plan(result, "task")
        self.assertEqual(len(clean_scopes(plan)), 3)
        self.assertTrue(goto_label_names(result.coro_source, "break", "task"))
        self.assertTrue(goto_label_names(result.coro_source, "continue", "task"))

    def test_compile_forced_promotion_array_struct_pointer(self):
        source = (
            "struct record { int value; };\n"
            "_async void tick(void)\n"
            "{\n"
            "    _yield();\n"
            "}\n"
            "\n"
            "_async void task(void)\n"
            "{\n"
            "    int arr[3];\n"
            "    struct record s;\n"
            "    int target = 0;\n"
            "    int *ptr = 0;\n"
            "    int value = 1;\n"
            "    _scope {\n"
            "        value = 2;\n"
            "        _await tick();\n"
            "        value = 3;\n"
            "    } _clean {\n"
            "        arr[0] = value;\n"
            "        s.value = value;\n"
            "        ptr = &target;\n"
            "        use(ptr);\n"
            "    }\n"
            "}\n"
        )
        result = self._compile(source)
        self.assertEqual(
            set(clean_attr(clean_scopes(self.plan(result, "task"))[0], "forced_promoted")),
            {"arr", "s", "target", "ptr", "value"},
        )

    def test_compile_line_mode_early_return_with_comments(self):
        source = (
            "_async void tick(void)\n"
            "{\n"
            "    _yield();\n"
            "}\n"
            "\n"
            "_async void task(void)\n"
            "{\n"
            "    _scope {\n"
            "        // SCOPE_LINE_COMMENT\n"
            "        _await tick();\n"
            "        return;\n"
            "    } _clean {\n"
            "        // CLEAN_LINE_COMMENT\n"
            "        clean_body_marker();\n"
            "    }\n"
            "}\n"
        )
        result = self._compile(source, filename="clean_line_compile.c", enable_line=True)
        self.assertEqual(result.coro_source.count("CLEAN_LINE_COMMENT"), 1)
        self.assertEqual(result.coro_source.count("SCOPE_LINE_COMMENT"), 1)
        self.assertRegex(result.coro_source, r'#line\s+\d+\s+"clean_line_compile\.c"')

    def test_compile_suspend_free_scope_with_initialized_array_and_var_local(self):
        source = (
            "_async void tick(void)\n"
            "{\n"
            "    _yield();\n"
            "}\n"
            "\n"
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "    _var_local int safe_local = 0;\n"
            "    int buf[2] = {1, 2};\n"
            "    _scope {\n"
            "        use(buf[0]);\n"
            "        use(safe_local);\n"
            "    } _clean {\n"
            "        use(buf[1]);\n"
            "        use(safe_local);\n"
            "    }\n"
            "}\n"
        )
        result = self._compile(source)
        plan = self.plan(result, "task")
        self.assertFalse(clean_attr(clean_scopes(plan)[0], "has_suspend"))
        self.assert_promoted(plan, set())

    def test_compile_no_scope_function_clean_prefix(self):
        source = (
            "_async void tick(void)\n"
            "{\n"
            "    _yield();\n"
            "}\n"
        )
        result = self._compile(source)
        self.assertEqual(clean_scopes(self.plan(result, "tick")), [])
        self.assert_prologue(result, self.plan(result, "tick"))


class CleanFailurePoisonTests(CleanTestCase):
    """Clean diagnostics (e.g. _await inside _clean -> E3013) also poison outputs."""

    BAD_CLEAN = (
        "_async void task(void)\n"
        "{\n"
        "    _scope {\n"
        "        use(1);\n"
        "    } _clean {\n"
        "        _await tick();\n"
        "    }\n"
        "}\n"
    )
    POISON_PREFIX = "/* CTX_CO_TRANSLATION_FAILED"

    def _assert_clean_poison(self, source_path, *, old=()):
        coro, header = expected_outputs(source_path)
        for path in (coro, header):
            self.assertTrue(path.is_file(), f"expected poison output: {path}")
            text = path.read_text(encoding="utf-8")
            self.assertTrue(
                text.startswith(self.POISON_PREFIX),
                f"{path.name} must start with the poison marker:\n{text[:300]}",
            )
            self.assertIn("#error", text, f"{path.name} must contain #error:\n{text[:800]}")
            self.assertIn("E3013", text, f"{path.name} must mention E3013")
            error_lines = [line for line in text.splitlines() if line.lstrip().startswith("#error")]
            self.assertTrue(error_lines, f"{path.name} has no #error line")
            self.assertTrue(
                any("E3013" in line for line in error_lines),
                f"{path.name} #error line must carry E3013:\n" + "\n".join(error_lines),
            )
            self.assertRegex(
                text,
                r"previous output has been replaced|old generated output|replaced|替换",
                f"{path.name} must explain that the old output was replaced",
            )
            self.assertIn("_await", text, f"{path.name} must mention the offending _await")
            self.assertRegex(
                text, r"clean|_clean",
                f"{path.name} must contain the clean-context reason",
            )
            for stale in old:
                self.assertNotIn(stale, text)
        return coro, header

    def test_clean_await_e3013_poisons_with_code_and_clean_reason(self):
        with temp_workspace(prefix="co_trans_clean_poison_") as workspace:
            source = write_source(workspace, "clean_bad.c", self.BAD_CLEAN)
            original = source.read_bytes()
            coro, header = expected_outputs(source)
            coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
            header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            with self.assertRaises(self.TranslationError) as caught:
                self.translator.translate_file(str(source))
            diags = list(caught.exception.diagnostics)
            matching = [d for d in diags if d.code == "E3013"]
            self.assertTrue(matching, f"expected E3013, got {[(d.code, d.message) for d in diags]}")
            msg = " ".join(d.message for d in matching)
            self.assertIn("_clean", msg, "E3013 message must explain the _clean restriction")
            self.assertIn("_await", msg, "E3013 message must name the offending _await")
            self._assert_clean_poison(source, old=("OLD CORO", "OLD HEADER"))
            self.assertEqual(source.read_bytes(), original, "source must never be modified")
            leftovers = [
                p.name for p in workspace.rglob("*")
                if p.is_file() and (p.name.endswith(".tmp") or ".tmp." in p.name)
            ]
            self.assertEqual(leftovers, [])

    def test_clean_await_e3013_cli_reports_and_poisons(self):
        with temp_workspace(prefix="co_trans_clean_poison_cli_") as workspace:
            source = write_source(workspace, "clean_bad_cli.c", self.BAD_CLEAN)
            coro, header = expected_outputs(source)
            coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
            header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            proc = run_cli([str(source)], cwd=workspace, timeout=120)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(proc.stdout.strip(), "", "single-file failure must keep stdout empty")
            self.assertIn("E3013", proc.stderr)
            self.assertIn("_clean", proc.stderr)
            self.assertIn("_await", proc.stderr)
            self._assert_clean_poison(source, old=("OLD CORO", "OLD HEADER"))

    def test_poison_outputs_are_rejected_by_real_c_compiler(self):
        cc = find_c_compiler()
        if cc is None:
            self.skipTest("no C compiler found (set CC or install gcc/clang/cc)")
        with temp_workspace(prefix="co_trans_clean_poison_cc_") as workspace:
            source = write_source(workspace, "clean_bad_cc.c", self.BAD_CLEAN)
            with self.assertRaises(self.TranslationError):
                self.translator.translate_file(str(source))
            coro, header = expected_outputs(source)
            for path in (coro, header):
                with self.subTest(output=path.name):
                    obj = workspace / (path.name + ".o")
                    proc = run_command(
                        [cc, "-std=c99", "-x", "c", "-c", str(path), "-o", str(obj)],
                        cwd=workspace, timeout=120,
                    )
                    self.assertNotEqual(
                        proc.returncode, 0,
                        f"real compiler must reject poison output {path.name} "
                        f"without relying on the translator exit code:\n{proc.stdout}\n{proc.stderr}",
                    )
                    self.assertFalse(obj.exists(), "poison output must not produce an object file")
                    self.assertIn("E3013", proc.stderr,
                                  f"compiler diagnostic must include E3013:\n{proc.stderr}")
                    self.assertIn("_await", proc.stderr,
                                  f"compiler diagnostic must include the offending _await:\n{proc.stderr}")
                    self.assertRegex(
                        proc.stderr, r"clean|_clean",
                        f"compiler diagnostic must include the clean-context reason:\n{proc.stderr}",
                    )


if __name__ == "__main__":
    unittest.main(verbosity=2)
