#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Specification-driven unit and diagnostic tests for ``ctx/co_trans.py``.

These tests exercise the public Python API only (``translate_source``,
``TranslationError``/``Diagnostic``, ``FunctionPlan``, ``output_paths`` and
``main``).  They never inspect private helpers, never compare complete output
snapshots and never require a C compiler; real C compilation/execution lives in
``test_co_trans_compile.py``.

What is asserted here mirrors the translator contract documented in
``docs/翻译脚本安全与验证.md``:

* lexing and top-level recognition (comments, strings, line splicing, BOM/CRLF
  via CLI, conditionals, macro rejection);
* supported signatures, statements and the four suspension forms;
* identifier rewriting protections (members, tags, labels, type names,
  strings/comments, global shadowing);
* conservative promotion decisions and CFG liveness (loop back edges,
  switch/goto, await receivers, address escape, arrays);
* ``_var_local`` safe and rejected samples;
* name/symbol conflicts, error codes and diagnostic positions;
* observable invariants of generation/self-check (no active async keywords,
  step/case/label bijection, restore labels followed by legal C statements,
  promoted locals not redeclared, ``#line`` validity).

Run directly or through discovery::

    python tests/test_co_trans_unit.py
    python -m unittest discover -s tests -p "test_co_trans_*.py"
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import re
import sys
import unittest
from pathlib import Path

SUPPORT_DIR = Path(__file__).resolve().parent / "support"
if str(SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(SUPPORT_DIR))

from co_testlib import (  # noqa: E402  (import after sys.path bootstrap)
    TESTS_DIR,
    compile_c,
    expected_outputs,
    find_c_compiler,
    load_translator,
    snapshot_tree,
    temp_workspace,
    translate_code,
    write_source,
)

# The frame-access prefix mandated by the design document (sections 5 and 8.5).
FRAME = "_ctxgen_priv"

_ASYNC_TOKENS = ("_async", "_await_static", "_await", "_yield", "_var_local", "_var_frame")
_LABEL_LINE_RE = re.compile(r"^[ \t]*([A-Za-z_]\w*)[ \t]*:[ \t]*(.*)$")
_DECL_START_RE = re.compile(
    r"^(?:(?:const|volatile|static|extern|auto|register|signed|unsigned|short|long|"
    r"int|char|float|double|void|struct|union|enum|typedef|_Bool)\b|[A-Za-z_]\w*_t\b)"
)
_CASE_RE = re.compile(r"\bcase\s+(\d+)\s*:\s*goto\s+([A-Za-z_]\w*)\s*;")
_LINE_DIRECTIVE_RE = re.compile(r"^[ \t]*#[ \t]*line[ \t]+(\d+)[ \t]+\"((?:[^\"\\]|\\.)*)\"[ \t]*$", re.M)


# ---------------------------------------------------------------------------
# Small pure helpers shared by the test classes
# ---------------------------------------------------------------------------

def norm(text: str) -> str:
    """Collapse all whitespace runs so formatting does not matter."""
    return " ".join(str(text).split())


def frame_ref(name: str) -> str:
    return f"{FRAME}->{name}"


def promoted_locals(plan) -> set[str]:
    """Locals promoted into the frame (parameters are tracked separately)."""
    return set(plan.promoted) - set(plan.parameters)


def frame_field_texts(plan) -> list[str]:
    return [norm(field).rstrip(";").strip() for field in plan.frame_fields]


def frame_field_names(plan) -> list[str]:
    """Names of parameter/local frame fields (the `_coretval_` slot is excluded).

    ``frame_fields`` carries full field texts including the return-value slot
    (e.g. ``int _coretval_``), so the slot is filtered by its parsed name.
    """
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


def step_attr(step, name: str):
    """Read a plan step field whether the implementation uses objects or dicts."""
    if isinstance(step, dict):
        return step[name]
    return getattr(step, name)


def step_receiver(step):
    """Return the receiver name/var of a step using the documented aliases."""
    for attr in ("receiver_name", "receiver", "var", "receiver_var"):
        if isinstance(step, dict):
            if attr in step and step[attr] is not None:
                return step[attr]
        elif getattr(step, attr, None) is not None:
            return getattr(step, attr)
    return None


def step_kinds(plan) -> list[str]:
    return [str(step_attr(step, "kind")).lower() for step in plan.steps]


def step_numbers(plan) -> list[int]:
    return [int(step_attr(step, "step")) for step in plan.steps]


def position(source: str, needle: str, occurrence: int = 1) -> tuple[int, int]:
    """1-based (line, column) of the ``occurrence``-th ``needle`` in ``source``."""
    index = -1
    for _ in range(occurrence):
        index = source.index(needle, index + 1)
    line = source.count("\n", 0, index) + 1
    column = index - (source.rfind("\n", 0, index) + 1) + 1
    return line, column


def active_c_text(text: str) -> str:
    """Blank comments, string/char literal contents and preprocessor lines.

    C99 translation phases delete backslash-newline continuations before
    comments/strings are recognised; this scanner honours that so generated
    ``#line`` directives, ``//`` comments and string literals cannot hide (or
    fake) active keywords or labels.  Newlines are preserved, so line numbers
    remain meaningful.  This is deliberately a test-side conservative scanner,
    not a full C lexer.
    """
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
            # Whole directive (including continuations) is removed; keep line count.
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
    """Return (all label names, [(label, first token after it)] violations).

    Every C label must be followed by a statement.  Generated code must never
    produce ``LABEL: }``, ``LABEL: case ...``, ``LABEL: else`` or a declaration
    directly after the label (C99 requires a statement, and declarations are not
    statements).  Preprocessor lines and comments are skipped.  Only usable on
    functions without user labels (otherwise user labels are included too).
    """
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
    """Return the body text of ``_cocb_<name>`` (without the outer braces)."""
    match = re.search(
        rf"uint8_t\s+_cocb_{re.escape(name)}\s*\([^)]*\)\s*\{{(.*?)\n\}}",
        coro_source,
        re.S,
    )
    if not match:
        raise AssertionError(f"callback body for {name!r} not found in generated implementation")
    return match.group(1)


def wrapper_definition(coro_source: str, name: str) -> tuple[str, str]:
    """Return (signature, body) for the ``_co_<name>`` wrapper definition.

    The signature starts at the beginning of its line so that a leading
    ``static`` (internal linkage propagation) is preserved in the result.
    """
    match = re.search(
        rf"(?m)^([ \t]*(?:static\s+)?struct\s+coro_stu\s*\*\s*_co_{re.escape(name)}\s*\([^)]*\)\s*)\{{(.*?)\n\}}",
        coro_source,
        re.S,
    )
    if not match:
        raise AssertionError(f"wrapper definition for {name!r} not found in generated implementation")
    return match.group(1), match.group(2)


def has_macro_guard(text: str, macro: str) -> bool:
    """True when ``text`` conditionally compiles code based on ``macro``.

    Accepts ``#ifdef``/``#ifndef``/``#if defined(...)``/``#if !defined(...)``
    spellings so tests do not depend on the translator's preferred style.
    """
    name = re.escape(macro)
    return re.search(rf"#[ \t]*if(?:n?def)?\b[^\n]*\b{name}\b", text) is not None


def has_macro_call(text: str, macro: str, *, allow_void_cast: bool = False) -> bool:
    """True when ``macro(co)`` is invoked as a statement (optional ``(void)`` cast)."""
    name = re.escape(macro)
    prefix = r"(?:\(\s*void\s*\)\s*)?" if allow_void_cast else ""
    return re.search(rf"{prefix}\b{name}\s*\(\s*co\s*\)\s*;", text) is not None


def find_lines(text: str, pattern: str) -> list[str]:
    """Return stripped non-comment lines matching ``pattern``."""
    regex = re.compile(pattern)
    result = []
    for line in text.splitlines():
        if line.lstrip().startswith(("//", "*", "/*", "#")):
            continue
        if regex.search(line):
            result.append(line.strip())
    return result


# ---------------------------------------------------------------------------
# Base class with translator/plan/error helpers
# ---------------------------------------------------------------------------

class CoTransTestCase(unittest.TestCase):
    """Loads ctx/co_trans.py once and offers spec-oriented assertion helpers."""

    @classmethod
    def setUpClass(cls):
        cls.translator = load_translator()
        cls.TranslationError = cls.translator.TranslationError

    # -- translation wrappers ------------------------------------------------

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
            self.assertEqual(len(result.functions), 1, f"expected exactly one function plan, got {[p.name for p in result.functions]}")
            return result.functions[0]
        matches = [item for item in result.functions if item.name == name]
        self.assertEqual(len(matches), 1, f"expected one plan named {name!r}, got {[p.name for p in result.functions]}")
        return matches[0]

    # -- diagnostics ---------------------------------------------------------

    def assert_error_any(self, source: str, codes, *, filename: str = "<memory>", line=None, column=None):
        if isinstance(codes, str):
            codes = {codes}
        else:
            codes = set(codes)
        with self.assertRaises(self.TranslationError) as caught:
            self.translate(source, filename)
        error = caught.exception
        self.assertIsInstance(error, Exception)
        diagnostics = list(error.diagnostics)
        self.assertTrue(diagnostics, "TranslationError must carry at least one Diagnostic")
        for diag in diagnostics:
            self.assertIsInstance(diag.code, str)
            self.assertTrue(diag.code, "diagnostic code must not be empty")
            self.assertIsInstance(diag.message, str)
            self.assertTrue(diag.message.strip(), "diagnostic message must not be empty")
            self.assertEqual(diag.file, filename)
            self.assertEqual(diag.severity, "error")
            self.assertIsInstance(diag.line, int)
            self.assertIsInstance(diag.column, int)
            self.assertGreaterEqual(diag.line, 1, "diagnostic line is 1-based")
            self.assertGreaterEqual(diag.column, 1, "diagnostic column is 1-based")
        matching = [diag for diag in diagnostics if diag.code in codes]
        self.assertTrue(
            matching,
            f"expected diagnostic code in {sorted(codes)}, got {[diag.code for diag in diagnostics]}",
        )
        target = matching[0]
        if line is not None:
            self.assertEqual(target.line, line, f"{target.code} diagnostic at {target.file}:{target.line}:{target.column}: {target.message}")
        if column is not None:
            self.assertEqual(target.column, column, f"{target.code} diagnostic at {target.file}:{target.line}:{target.column}: {target.message}")
        return error

    def assert_error(self, source: str, code: str, **kwargs):
        return self.assert_error_any(source, {code}, **kwargs)

    # -- plan assertions -----------------------------------------------------

    def assert_promoted(self, plan, expected, *, context: str = ""):
        expected_set = set(expected)
        actual = promoted_locals(plan)
        self.assertEqual(
            actual,
            expected_set,
            f"promoted locals mismatch{(' (' + context + ')') if context else ''}: "
            f"expected {sorted(expected_set)}, got {sorted(actual)} (plan.promoted={list(plan.promoted)})",
        )

    def assert_frame_access(self, output: str, name: str):
        """Assert every code occurrence of a promoted local is a frame access.

        Comments/strings/preprocessor lines are ignored, and member names
        (``.name``/``->name``) are not counted as references to the local.
        Only use this for locals (wrapper parameter declarations/arguments
        legitimately mention parameter names outside the frame).
        """
        code = active_c_text(output)
        # Word boundary matters: ``a`` is a prefix of ``arr``.
        self.assertRegex(
            code,
            rf"{re.escape(FRAME)}\s*->\s*{re.escape(name)}\b",
            f"expected frame access {frame_ref(name)} in generated code",
        )
        bare = re.findall(rf"(?<!->)(?<!\.)\b{re.escape(name)}\b", code)
        self.assertEqual(
            bare,
            [],
            f"{name!r} still appears outside a frame access: {bare[:5]} (expected only {frame_ref(name)})",
        )

    def assert_no_frame_access(self, output: str, name: str):
        code = active_c_text(output)
        self.assertNotRegex(
            code,
            rf"{re.escape(FRAME)}\s*->\s*{re.escape(name)}\b",
            f"{name!r} must not be promoted/rewritten to {frame_ref(name)}",
        )
        self.assertRegex(code, rf"(?<!->)(?<!\.)\b{re.escape(name)}\b")

    # -- generation invariants ----------------------------------------------

    def assert_label_statements(self, output: str):
        """No generated label may be followed by '}', 'case', 'default', 'else' or a declaration."""
        _, violations = label_followed_by(output)
        self.assertEqual(
            violations,
            [],
            "generated labels must be followed by a C statement (e.g. `LABEL: ;`); violations: " + repr(violations),
        )

    def assert_steps_invariants(self, result, plan, *, expect_end_label: bool = False, user_label_count: int = 0):
        """Observable self-check invariants: steps, switch cases, restore labels.

        The generated object pointer is normally named ``co`` (template V2.2),
        but it may be renamed to any fresh identifier when user code uses
        ``co``/``father``; the name is discovered from the dispatch switch.
        """
        output = result.coro_source
        cleaned = active_c_text(output)
        steps = step_numbers(plan)
        count = plan.suspension_count
        self.assertEqual(len(plan.steps), count, "suspension_count must equal len(steps)")
        self.assertEqual(steps, list(range(1, count + 1)), "steps must be 1-based and consecutive per function")

        co_match = re.search(r"switch\s*\(\s*([A-Za-z_]\w*)\s*->\s*step\s*\)", cleaned)
        co_name = co_match.group(1) if co_match else "co"
        step_assign_re = re.compile(rf"\b{re.escape(co_name)}->step\s*=\s*(\d+)\s*;")

        cases = _CASE_RE.findall(cleaned)
        case_numbers = [int(number) for number, _ in cases]
        goto_labels = [label for _, label in cases]
        self.assertEqual(
            case_numbers,
            list(range(1, count + 1)),
            f"switch({co_name}->step) must contain exactly case 1..N in order",
        )
        for number in range(1, count + 1):
            self.assertRegex(
                cleaned,
                rf"\b{re.escape(co_name)}->step\s*=\s*{number}\s*;",
                f"missing {co_name}->step = {number}; before suspension",
            )
        assigned = {int(value) for value in step_assign_re.findall(cleaned)}
        self.assertTrue(
            set(range(1, count + 1)).issubset(assigned),
            f"{co_name}->step assignments found: {sorted(assigned)}, expected 1..{count}",
        )
        for number in range(1, count + 1):
            matches = re.findall(rf"\b{re.escape(co_name)}->step\s*=\s*{number}\s*;", cleaned)
            self.assertEqual(len(matches), 1, f"{co_name}->step = {number}; must be emitted exactly once in the callback")

        # Every case's goto target must be defined exactly once in the callback.
        # The label must be followed by at least one C statement (checked below
        # by assert_label_statements, which rejects '}', 'case', 'default',
        # 'else' and declarations directly after a label).
        self.assertEqual(len(goto_labels), len(set(goto_labels)), "restore labels must be unique per function")
        for label in goto_labels:
            definitions = re.findall(rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:[ \t]*", cleaned)
            self.assertEqual(len(definitions), 1, f"restore label {label} must be defined exactly once")
        # No case may jump to a label that is not defined; no unused *generated* step label.
        all_labels, _ = label_followed_by(output)
        self.assertTrue(set(goto_labels).issubset(set(all_labels)))
        generated_label_count = len(all_labels) - user_label_count
        expected_labels = count + (1 if expect_end_label else 0)
        self.assertEqual(
            generated_label_count,
            expected_labels,
            f"generated labels {all_labels} (user labels={user_label_count}) do not match "
            f"{count} step labels + {'1 end label' if expect_end_label else 'no end label'}",
        )
        self.assert_label_statements(output)


# ---------------------------------------------------------------------------
# Public API and result/plan contract (design section 2)
# ---------------------------------------------------------------------------

class PublicApiTests(CoTransTestCase):
    GOOD_SOURCE = (
        "_async int add_one(int value)\n"
        "{\n"
        "    int tmp = value + 1;\n"
        "    _await tick();\n"
        "    return tmp;\n"
        "}\n"
    )

    def test_translate_source_result_and_plan_shape(self):
        result = self.translate(self.GOOD_SOURCE, "src/add_one.c")
        self.assertEqual(result.source_name, "src/add_one.c")
        self.assertTrue(result.generated)
        self.assertEqual(len(result.functions), 1)
        plan = result.functions[0]
        self.assertEqual(plan.name, "add_one")
        self.assertEqual(plan.line, 1)
        self.assertEqual(norm(plan.return_type), "int")
        self.assertEqual(list(plan.parameters), ["value"])
        self.assertIsInstance(plan.promoted, list)
        self.assertIn("tmp", plan.promoted)
        self.assertIsInstance(plan.frame_fields, list)
        self.assertEqual(frame_field_names(plan), ["value", "tmp"])
        self.assertIsInstance(plan.steps, list)
        self.assertEqual(plan.suspension_count, 1)
        self.assertEqual(len(plan.steps), 1)
        self.assertEqual(step_numbers(plan), [1])
        self.assertEqual(step_kinds(plan), ["await"])
        self.assertEqual(step_attr(plan.steps[0], "line"), 4)
        self.assertEqual(step_attr(plan.steps[0], "callee"), "tick")
        self.assertIsInstance(plan.used_conservative_analysis, bool)
        self.assertIsInstance(plan.liveness_safe_locals, list)
        self.assertIsInstance(result.coro_source, str)
        self.assertIsInstance(result.header_source, str)
        self.assertTrue(result.coro_source.startswith('#include "add_one.c.coro.h"'))

    def test_translate_source_does_not_write_files(self):
        source = self.GOOD_SOURCE
        with temp_workspace() as workspace:
            result = self.translator.translate_source(source, str(workspace / "probe.c"))
            self.assertTrue(result.generated)
            self.assertEqual(snapshot_tree(workspace), {})
            self.assertEqual(
                [p.name for p in workspace.iterdir()],
                [],
                "translate_source must never create output or temporary files",
            )
        # translate_code is the same API and must also stay side-effect free.
        with temp_workspace() as workspace:
            translate_code(source, str(workspace / "probe.c"))
            self.assertEqual(snapshot_tree(workspace), {})

    def test_output_paths_follow_old_naming_contract(self):
        for name in ("foo.c", "dir/foo.c", "foo.h", "foo.c.coro"):
            with self.subTest(name=name):
                actual = tuple(Path(p) for p in self.translator.output_paths(Path(name)))
                self.assertEqual(actual, expected_outputs(name))
        self.assertEqual(
            expected_outputs("foo.c"),
            (Path("foo.c.coro"), Path("foo.c.coro.h")),
        )
        # foo.c and foo.h collide under the old naming contract.
        self.assertEqual(expected_outputs("foo.c"), expected_outputs("foo.h"))

    def test_source_without_async_generates_nothing(self):
        for source in ("", "/* only a comment */\n", "int plain(void) { return 1; }\n"):
            with self.subTest(source=source):
                result = self.translate(source, "plain.c")
                self.assertFalse(result.generated)
                self.assertEqual(result.functions, [])
                self.assertIsNone(result.coro_source)
                self.assertIsNone(result.header_source)

    def test_diagnostic_dataclass_and_error_contract(self):
        source = "_async void task(void)\n{\n    if (_await tick()) {\n    }\n}\n"
        error = self.assert_error(source, "E3005", filename="probe.c", line=3, column=9)
        self.assertIsInstance(error, Exception)
        diag = next(item for item in error.diagnostics if item.code == "E3005")
        self.assertTrue(dataclasses.is_dataclass(diag))
        self.assertEqual(diag.code, "E3005")
        self.assertEqual(diag.file, "probe.c")
        self.assertEqual(diag.line, 3)
        self.assertEqual(diag.column, 9)
        self.assertEqual(diag.severity, "error")
        self.assertTrue(diag.message)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            diag.code = "E0000"  # type: ignore[misc]

    def test_translate_source_propagates_filename_to_diagnostics(self):
        source = "_async void task(void)\n{\n    if (_await tick()) { }\n}\n"
        error = self.assert_error(source, "E3005", filename="src/中文 目录/probe.c")
        self.assertEqual([d.file for d in error.diagnostics], ["src/中文 目录/probe.c"])

    def test_main_api_returns_zero_and_writes_outputs(self):
        with temp_workspace() as workspace:
            source_path = write_source(workspace, "api.c", self.GOOD_SOURCE)
            original = source_path.read_bytes()
            returncode, stdout, stderr = run_main_in_process(self.translator, [str(source_path)])
            self.assertEqual(returncode, 0, f"main() returned {returncode}; stderr={stderr!r}")
            self.assertEqual(source_path.read_bytes(), original, "source file must never be modified")
            coro_path, header_path = expected_outputs(source_path)
            self.assertTrue(coro_path.is_file(), f"missing {coro_path}")
            self.assertTrue(header_path.is_file(), f"missing {header_path}")
            self.assertIn("Generated:", stdout)
            self.assertIn(coro_path.name, stdout)
            self.assertIn(header_path.name, stdout)

    def test_main_api_returns_one_on_translation_error(self):
        bad_source = "_async void task(void)\n{\n    if (_await tick()) { }\n}\n"
        with temp_workspace() as workspace:
            source_path = write_source(workspace, "bad.c", bad_source)
            original = source_path.read_bytes()
            coro_path, header_path = expected_outputs(source_path)
            coro_path.write_text("OLD CORO\n", encoding="utf-8", newline="")
            header_path.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            returncode, stdout, stderr = run_main_in_process(self.translator, [str(source_path)])
            self.assertEqual(returncode, 1)
            self.assertEqual(stdout.strip(), "", "single-file failure must keep stdout empty")
            self.assertNotIn("Generated:", stdout)
            self.assertIn("E3005", stderr)
            self.assertEqual(source_path.read_bytes(), original, "source file must never be modified")
            for path in (coro_path, header_path):
                text = path.read_text(encoding="utf-8")
                self.assertTrue(text.startswith("/* CTX_CO_TRANSLATION_FAILED"),
                                f"{path.name} must be a poison output:\n{text[:300]}")
                self.assertIn("#error", text)
                self.assertIn("E3005", text)
                self.assertNotIn("OLD CORO", text)
                self.assertNotIn("OLD HEADER", text)
            self.assertEqual(
                sorted(p.name for p in workspace.iterdir()),
                ["bad.c", "bad.c.coro", "bad.c.coro.h"],
                "failed translation must leave only the source and the two poison outputs",
            )

    def test_main_api_check_mode_writes_nothing(self):
        with temp_workspace() as workspace:
            source_path = write_source(workspace, "check.c", self.GOOD_SOURCE)
            returncode, _, stderr = run_main_in_process(self.translator, [str(source_path), "--check"])
            self.assertEqual(returncode, 0, f"stderr={stderr!r}")
            coro_path, header_path = expected_outputs(source_path)
            self.assertFalse(coro_path.exists())
            self.assertFalse(header_path.exists())


class FailurePoisonTests(CoTransTestCase):
    """Translation-stage failures poison both outputs; read/check paths stay read-only."""

    BAD_SOURCE = "_async void task(void)\n{\n    if (_await tick()) {\n        return;\n    }\n}\n"
    GOOD_SOURCE = (
        "_async void task(void)\n"
        "{\n"
        "    _var_frame int value = _await fetch();\n"
        "    use(value);\n"
        "}\n"
    )
    POISON_PREFIX = "/* CTX_CO_TRANSLATION_FAILED"

    def _file_error(self, callable_, code: str):
        with self.assertRaises(self.TranslationError) as caught:
            callable_()
        diags = list(caught.exception.diagnostics)
        self.assertTrue(
            any(d.code == code for d in diags),
            f"expected {code}, got {[(d.code, d.line, d.message[:80]) for d in diags]}",
        )
        return diags

    def _assert_poisoned(self, source_path, *, code=None, extras=(), old=()):
        coro, header = expected_outputs(source_path)
        for path in (coro, header):
            self.assertTrue(path.is_file(), f"expected poison output: {path}")
            text = path.read_text(encoding="utf-8")
            self.assertTrue(
                text.startswith(self.POISON_PREFIX),
                f"{path.name} must start with the poison marker:\n{text[:300]}",
            )
            self.assertIn("#error", text, f"{path.name} must contain #error:\n{text[:800]}")
            error_lines = [line for line in text.splitlines() if line.lstrip().startswith("#error")]
            self.assertTrue(error_lines, f"{path.name} has no #error line")
            self.assertRegex(
                text,
                r"previous output has been replaced|old generated output|replaced|替换",
                f"{path.name} must explain that the old output was replaced",
            )
            if code is not None:
                self.assertIn(code, text, f"{path.name} must mention {code}")
                self.assertTrue(
                    any(code in line for line in error_lines),
                    f"{path.name} #error line must carry the primary diagnostic code {code}",
                )
            for needle in extras:
                self.assertIn(needle, text, f"{path.name} must mention {needle!r}")
            for stale in old:
                self.assertNotIn(stale, text, f"{path.name} still contains {stale!r}")

    def _assert_no_temp(self, workspace):
        leftovers = [
            p.name for p in workspace.rglob("*")
            if p.is_file() and (p.name.endswith(".tmp") or ".tmp." in p.name)
        ]
        self.assertEqual(leftovers, [], f"temporary files left behind: {leftovers}")

    def test_poison_marker_constant_is_public(self):
        marker = getattr(self.translator, "POISON_MARKER", None)
        self.assertIsInstance(marker, str, "co_trans must expose a public POISON_MARKER constant")
        self.assertTrue(
            marker == "CTX_CO_TRANSLATION_FAILED"
            or marker.startswith("/* CTX_CO_TRANSLATION_FAILED"),
            f"POISON_MARKER must identify the CTX_CO_TRANSLATION_FAILED poison marker, got {marker!r}",
        )
        self.assertIn("POISON_MARKER", getattr(self.translator, "__all__", []),
                      "POISON_MARKER must be part of the public API (__all__)")

    def test_translate_file_failure_poisons_outputs_and_raises(self):
        with temp_workspace() as workspace:
            bad = write_source(workspace, "bad.c", self.BAD_SOURCE)
            original = bad.read_bytes()
            coro, header = expected_outputs(bad)
            coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
            header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            diags = self._file_error(lambda: self.translator.translate_file(str(bad)), "E3005")
            self.assertTrue(any("bad.c" in d.file for d in diags), diags)
            self._assert_poisoned(
                bad, code="E3005",
                extras=("bad.c:3:9",), old=("OLD CORO", "OLD HEADER"),
            )
            self.assertEqual(bad.read_bytes(), original, "source file must never be modified")
            self.assertEqual(
                sorted(p.name for p in workspace.iterdir()),
                ["bad.c", "bad.c.coro", "bad.c.coro.h"],
            )
            self._assert_no_temp(workspace)

    def test_translate_file_check_failure_is_read_only(self):
        with temp_workspace() as workspace:
            bad = write_source(workspace, "check_bad.c", self.BAD_SOURCE)
            coro, header = expected_outputs(bad)
            coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
            header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            before = snapshot_tree(workspace)
            self._file_error(
                lambda: self.translator.translate_file(str(bad), check=True), "E3005"
            )
            self.assertEqual(snapshot_tree(workspace), before,
                             "check=True failure must not write/poison/delete anything")
            self.assertEqual(coro.read_text(encoding="utf-8"), "OLD CORO\n")
            self.assertEqual(header.read_text(encoding="utf-8"), "OLD HEADER\n")

            fresh = write_source(workspace, "fresh_bad.c", self.BAD_SOURCE)
            f_coro, f_header = expected_outputs(fresh)
            before = snapshot_tree(workspace)
            self._file_error(
                lambda: self.translator.translate_file(str(fresh), check=True), "E3005"
            )
            self.assertEqual(snapshot_tree(workspace), before)
            self.assertFalse(f_coro.exists())
            self.assertFalse(f_header.exists())
            self._assert_no_temp(workspace)

    def test_translate_file_read_and_decode_errors_never_poison(self):
        with temp_workspace() as workspace:
            missing = workspace / "missing.c"
            m_coro, m_header = expected_outputs(missing)
            m_coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
            m_header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            before = snapshot_tree(workspace)
            self._file_error(
                lambda: self.translator.translate_file(str(missing)), "E1001"
            )
            self.assertEqual(snapshot_tree(workspace), before,
                             "missing input must not poison or delete existing outputs")
            self.assertNotIn(self.POISON_PREFIX, m_coro.read_text(encoding="utf-8"))
            self.assertNotIn(self.POISON_PREFIX, m_header.read_text(encoding="utf-8"))

            binary = workspace / "binary.c"
            binary.write_bytes(b"_async void task(void)\n{\n    /* \xff\xfe */\n}\n")
            b_coro, b_header = expected_outputs(binary)
            b_coro.write_text("OLD BINARY CORO\n", encoding="utf-8", newline="")
            b_header.write_text("OLD BINARY HEADER\n", encoding="utf-8", newline="")
            before = snapshot_tree(workspace)
            self._file_error(
                lambda: self.translator.translate_file(str(binary)), "E1001"
            )
            self.assertEqual(snapshot_tree(workspace), before,
                             "decode error must not poison or delete existing outputs")
            self.assertNotIn(self.POISON_PREFIX, b_coro.read_text(encoding="utf-8"))
            self.assertNotIn(self.POISON_PREFIX, b_header.read_text(encoding="utf-8"))
            self._assert_no_temp(workspace)

    def test_translate_file_success_replaces_poison_outputs(self):
        with temp_workspace() as workspace:
            source = write_source(workspace, "recover.c", self.BAD_SOURCE)
            self._file_error(lambda: self.translator.translate_file(str(source)), "E3005")
            self._assert_poisoned(source, code="E3005")
            write_source(workspace, "recover.c", self.GOOD_SOURCE)
            result = self.translator.translate_file(str(source))
            self.assertTrue(result.generated)
            coro, header = expected_outputs(source)
            coro_text = coro.read_text(encoding="utf-8")
            header_text = header.read_text(encoding="utf-8")
            self.assertNotIn(self.POISON_PREFIX, coro_text)
            self.assertNotIn("#error", coro_text)
            self.assertNotIn(self.POISON_PREFIX, header_text)
            self.assertNotIn("#error", header_text)
            self.assertTrue(coro_text.startswith('#include "recover.c.coro.h"'))
            self.assertRegex(header_text, r"^#ifndef CTX_CO_")
            self._assert_no_temp(workspace)

    def test_process_wrapper_poisons_on_failure(self):
        with temp_workspace() as workspace:
            bad = write_source(workspace, "legacy.c", self.BAD_SOURCE)
            coro, header = expected_outputs(bad)
            coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
            header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            self._file_error(lambda: self.translator.process(str(bad)), "E3005")
            self._assert_poisoned(
                bad, code="E3005", old=("OLD CORO", "OLD HEADER")
            )
            self._assert_no_temp(workspace)

    def test_translate_source_failure_writes_no_files_or_poison(self):
        with temp_workspace() as workspace:
            snapshot = snapshot_tree(workspace)
            self._file_error(
                lambda: self.translator.translate_source(self.BAD_SOURCE, "source_only.c"),
                "E3005",
            )
            self.assertEqual(snapshot_tree(workspace), snapshot,
                             "translate_source is pure and must not poison/write files")
            self.assertEqual(list(workspace.iterdir()), [])

    def test_main_api_check_failure_is_read_only(self):
        with temp_workspace() as workspace:
            bad = write_source(workspace, "main_check_bad.c", self.BAD_SOURCE)
            coro, header = expected_outputs(bad)
            coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
            header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            before = snapshot_tree(workspace)
            returncode, stdout, stderr = run_main_in_process(
                self.translator, [str(bad), "--check"]
            )
            self.assertEqual(returncode, 1)
            self.assertEqual(stdout.strip(), "")
            self.assertIn("E3005", stderr)
            self.assertEqual(snapshot_tree(workspace), before,
                             "main --check failure must leave poison/old outputs untouched")
            self.assertNotIn(self.POISON_PREFIX, coro.read_text(encoding="utf-8"))

    def test_main_api_quiet_failure_poisons_with_empty_stdout(self):
        with temp_workspace() as workspace:
            bad = write_source(workspace, "main_quiet_bad.c", self.BAD_SOURCE)
            coro, header = expected_outputs(bad)
            coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
            header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
            returncode, stdout, stderr = run_main_in_process(
                self.translator, [str(bad), "--quiet"]
            )
            self.assertEqual(returncode, 1)
            self.assertEqual(stdout, "", "--quiet failure must keep stdout empty")
            self.assertIn("E3005", stderr)
            self._assert_poisoned(
                bad, code="E3005", extras=("main_quiet_bad.c:3:9",),
                old=("OLD CORO", "OLD HEADER"),
            )
            self._assert_no_temp(workspace)


def run_main_in_process(translator, argv: list[str]) -> tuple[int, str, str]:
    """Call ``translator.main(argv)`` capturing text and binary stdout/stderr."""
    stdout_raw, stderr_raw = io.BytesIO(), io.BytesIO()
    stdout = io.TextIOWrapper(stdout_raw, encoding="utf-8", newline="")
    stderr = io.TextIOWrapper(stderr_raw, encoding="utf-8", newline="")
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            returncode = translator.main(list(argv))
            stdout.flush()
            stderr.flush()
    finally:
        stdout.detach()
        stderr.detach()
    return returncode, stdout_raw.getvalue().decode("utf-8", "replace"), stderr_raw.getvalue().decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Lexing, line splicing, preprocessor and top-level recognition (section 4)
# ---------------------------------------------------------------------------

class LexicalTests(CoTransTestCase):
    def test_comments_and_strings_do_not_trigger_async_keywords(self):
        source = (
            "/* _async void fake(void) { _await ghost(); _yield(); _var_local int z; } */\n"
            "// _await ghost(); _yield(); _async _await_static\n"
            "_async void task(void)\n"
            "{\n"
            "    const char *text = \"_await ghost(); _yield(); _async _var_local _var_frame\";\n"
            "    char slash = '/';\n"
            "    char quote = '\"';\n"
            "    use(text, slash, quote);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(plan.steps, [])
        # The string literal is user data: it must survive verbatim and must not
        # be treated as active tokens.  (Comments are not emitted into the
        # generated implementation at all, so only their non-semantics matter:
        # neither fake `_async` function nor fake suspensions may appear.)
        self.assertIn(
            '"_await ghost(); _yield(); _async _var_local _var_frame"',
            result.coro_source,
        )
        self.assertNotRegex(active_c_text(result.coro_source), r"\b(?:_async|_await|_yield|_var_local)\b")
        self.assertNotIn("fake", active_c_text(result.coro_source))
        # Source comments (including fake async functions/suspensions in them)
        # are omitted from the generated implementation.
        self.assertNotIn("/* _async void fake", result.coro_source)
        self.assertNotIn("// _await ghost(); _yield(); _async _await_static", result.coro_source)

    def test_source_comments_outside_async_body_are_omitted_inside_body_preserved(self):
        source = (
            "/* TOP_COMMENT_MARKER: _async void fake_top(void) { _await ghost_top(); } */\n"
            "// TOP_LINE_MARKER: _await ghost_line();\n"
            "// ORDINARY_FUNCTION_MARKER\n"
            "int normal(void)\n"
            "{\n"
            "    /* ORDINARY_BODY_MARKER */\n"
            "    return 0;\n"
            "}\n"
            "/* MAIN_COMMENT_MARKER */\n"
            "int main(void)\n"
            "{\n"
            "    // MAIN_BODY_MARKER\n"
            "    return 0;\n"
            "}\n"
            "_async /* SIGNATURE_MARKER */ void task(void)\n"
            "{\n"
            "    /* BODY_BLOCK_MARKER: _await phantom_block(); _var_local int z; */\n"
            "    // BODY_LINE_MARKER: _yield(); _async _await_static\n"
            '    const char *text = "STRING_MARKER: _await _yield _async _var_local";\n'
            "    char ch = 'Q';\n"
            "    _await tick();\n"
            "    use(text, ch);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        header = result.header_source
        callback = callback_body(raw, "task")
        self.assertEqual(plan.suspension_count, 1)
        self.assertEqual(step_attr(plan.steps[0], "callee"), "tick")
        self.assert_promoted(plan, {"text", "ch"})

        # Comments outside the async body (file top, ordinary functions/main,
        # async signature) are not copied into the generated files.
        outside_markers = (
            "TOP_COMMENT_MARKER",
            "TOP_LINE_MARKER",
            "ORDINARY_FUNCTION_MARKER",
            "ORDINARY_BODY_MARKER",
            "MAIN_COMMENT_MARKER",
            "MAIN_BODY_MARKER",
            "SIGNATURE_MARKER",
            "fake_top",
            "ghost_top",
            "ghost_line",
        )
        for marker in outside_markers:
            self.assertNotIn(marker, raw, f"outside-body comment text {marker!r} must not be copied into .coro")
            self.assertNotIn(marker, header, f"outside-body comment text {marker!r} must not appear in .coro.h")

        # Comments inside the async body are preserved verbatim in the callback.
        body_block = "/* BODY_BLOCK_MARKER: _await phantom_block(); _var_local int z; */"
        body_line = "// BODY_LINE_MARKER: _yield(); _async _await_static"
        self.assertIn(body_block, raw)
        self.assertIn(body_line, raw)
        self.assertIn(body_block, callback)
        self.assertIn(body_line, callback)
        self.assertNotIn("BODY_BLOCK_MARKER", header)
        self.assertNotIn("BODY_LINE_MARKER", header)
        self.assertNotIn("_co_phantom_block", raw)
        # Preserved body comments are still comments: they do not count as
        # active tokens for keyword/step/macro/rewrite analysis.
        active = active_c_text(raw)
        for marker in ("BODY_BLOCK_MARKER", "BODY_LINE_MARKER", "phantom_block"):
            self.assertNotIn(marker, active)
        self.assertNotRegex(active, r"\b(?:_async|_await_static|_await|_yield|_var_local)\b")

        self.assertIn(
            '"STRING_MARKER: _await _yield _async _var_local"',
            raw,
            "string literals must be preserved verbatim",
        )
        self.assertIn("'Q'", raw, "character literals must be preserved verbatim")
        self.assertRegex(raw, r"/\*.*?\*/", "generated metadata comments must be kept")
        self.assert_steps_invariants(result, plan)

    def test_comments_containing_await_are_preserved_but_create_no_steps_or_symbols(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    /* _await fake_block(); _yield(); _async void ghost(void) { } */\n"
            "    // _await fake_line(); _var_local int hidden = 1;\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    use(x);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        callback = callback_body(raw, "task")
        self.assertEqual(plan.suspension_count, 1)
        self.assertEqual(step_numbers(plan), [1])
        self.assertEqual(step_kinds(plan), ["await"])
        self.assertEqual(step_attr(plan.steps[0], "callee"), "tick")
        for token in ("fake_block", "fake_line", "hidden"):
            self.assertIn(token, raw, f"body comment text {token!r} must be preserved verbatim")
        self.assertIn("fake_block", callback)
        self.assertIn("hidden", callback)
        for symbol in ("_co_fake_block", "_co_fake_line", "_co_ghost"):
            self.assertNotIn(symbol, raw, f"comment-only token {symbol!r} must not become a generated symbol")
        self.assertRegex(active_c_text(raw), r"_co_tick\s*\(\s*co\s*,\s*NULL\s*\)\s*;")
        self.assertNotRegex(active_c_text(raw), r"\b(?:_await|_yield|_var_local)\b")
        self.assert_steps_invariants(result, plan)

        # Comments with fake suspensions only: preserved, but no step is created.
        no_await = (
            "_async void task(void)\n"
            "{\n"
            "    /* _await fake(); _yield(); */\n"
            "    // _await fake_again();\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(no_await)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(plan.steps, [])
        self.assertIn("_await fake(); _yield();", result.coro_source)
        self.assertIn("_await fake_again();", result.coro_source)
        self.assertNotIn("_co_fake", result.coro_source)
        self.assertNotIn("_co_fake_again", result.coro_source)
        self.assertNotRegex(active_c_text(result.coro_source), r"\b(?:_await|_yield)\b")

    def test_string_escapes_and_character_constants(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    const char *s = \"a \\\" // not a comment _await\";\n"
            "    char a = '\\'';\n"
            "    char b = '\"';\n"
            "    char c = '\\\\';\n"
            "    char d = '/';\n"
            "    _await next();\n"
            "    use(s, a, b, c, d);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 1)
        self.assertEqual(step_kinds(plan), ["await"])
        self.assertEqual(step_attr(plan.steps[0], "callee"), "next")
        self.assertIn('"a \\" // not a comment _await"', result.coro_source)
        # All locals are used after the suspension, so they are promoted and
        # their character constants appear in frame assignments.
        self.assertIn("_ctxgen_priv->a = '\\'';", result.coro_source)
        self.assertIn("_ctxgen_priv->b = '\"';", result.coro_source)
        self.assertIn("_ctxgen_priv->c = '\\\\';", result.coro_source)
        self.assertIn("_ctxgen_priv->d = '/';", result.coro_source)

    def test_line_comment_continuation_swallows_next_line(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int keep = 1;\n"
            "    // this comment swallows the next line: \\\n"
            "    _await ghost(); keep = 2;\n"
            "    use(keep);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0, "a spliced // comment line must stay a comment")
        self.assertNotRegex(active_c_text(result.coro_source), r"\b_await\b")
        # The comment is inside the async body, so it is preserved verbatim and
        # its spliced second line remains comment text.
        self.assertIn("// this comment swallows the next line: \\\n    _await ghost(); keep = 2;", result.coro_source)
        self.assertIn("swallows the next line", callback_body(result.coro_source, "task"))
        self.assert_promoted(plan, set())

    def test_string_line_continuation_is_swallowed(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    const char *s = \"hello \\\n"
            "world _await\";\n"
            "    use(s);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertIn("world _await", result.coro_source)
        self.assertNotRegex(active_c_text(result.coro_source), r"\b_await\b")

    def test_pp_numbers_and_multi_character_operators(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    double value = 0x1.8p1;\n"
            "    int bits = 0x1p+2;\n"
            "    int shifted = 1 << 2;\n"
            "    shifted <<= 1;\n"
            "    _await tick();\n"
            "    use(value, bits, shifted);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 1)
        self.assert_promoted(plan, {"value", "bits", "shifted"})
        self.assertIn("0x1.8p1", result.coro_source)
        self.assertIn("0x1p+2", result.coro_source)
        self.assertIn("<<=", result.coro_source)

    def test_macro_definitions_with_async_keywords_are_rejected(self):
        # A preprocessor directive is one token including its continuation
        # lines, so E3006 points at the directive start (line 1, column 1).
        cases = [
            ("#define WAIT_CALL(x) _await x\n", "_await"),
            ("#define STATIC_WAIT(x) _await_static(x) x\n", "_await_static"),
            ("#define YEILD_ME() _yield()\n", "_yield"),
            ("#define ASYNC_ME _async\n", "_async"),
        ]
        for macro, keyword in cases:
            with self.subTest(keyword=keyword):
                self.assert_error(macro, "E3006", filename="macro.h", line=1, column=1)

    def test_macro_continuation_with_await_is_rejected(self):
        source = (
            "#define WAIT_CALL(x) do { \\\n"
            "    _await x; \\\n"
            "} while (0)\n"
            "_async void task(void)\n"
            "{\n"
            "    WAIT_CALL(tick());\n"
            "}\n"
        )
        self.assert_error(source, "E3006", filename="macro.c", line=1, column=1)

    def test_async_function_inside_conditional_compilation_is_rejected(self):
        source = (
            "#if defined(FEATURE)\n"
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
            "#endif\n"
        )
        self.assert_error(source, "E3001", line=2, column=1)

    def test_nested_conditional_compilation_is_rejected(self):
        source = (
            "#ifdef A\n"
            "#ifdef B\n"
            "_async void task(void) { }\n"
            "#endif\n"
            "#endif\n"
        )
        self.assert_error(source, "E3001", line=3)

    def test_async_outside_conditional_compilation_is_allowed(self):
        source = (
            "#ifdef UNUSED\n"
            "int global_value;\n"
            "#endif\n"
            "#if 1\n"
            "static int enabled_value;\n"
            "#endif\n"
            "\n"
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 1)

    def test_preprocessor_directive_inside_async_body_is_rejected(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    #define LOCAL_FLAG 1\n"
            "    _await tick();\n"
            "}\n"
        )
        self.assert_error(source, "E3006", line=3, column=5)

    def test_unclosed_block_comment_is_lexical_error(self):
        source = "_async void task(void)\n{\n    /* never closed\n}\n"
        self.assert_error(source, "E2001", line=3, column=5)

    def test_unclosed_string_literal_is_lexical_error(self):
        source = "_async void task(void)\n{\n    const char *text = \"never closed;\n}\n"
        line, column = position(source, '"')
        self.assert_error(source, "E2001", line=line, column=column)

    def test_ordinary_code_line_splice_is_rejected(self):
        """A raw splice in ordinary code is rejected instead of being mislocated."""
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 1; \\\n"
            "    int y = 2;\n"
            "    _await tick();\n"
            "    use(x, y);\n"
            "}\n"
        )
        error = self.assert_error(source, "E2001", filename="splice.c")
        matching = [diag for diag in error.diagnostics if diag.code == "E2001"]
        self.assertTrue(
            any(diag.line in {3, 4} for diag in matching),
            "ordinary-code line-splice diagnostics must point at the splice lines",
        )

    def test_crlf_source_keeps_line_and_column_positions(self):
        source = "_async void task(void)\r\n{\r\n    if (_await tick()) {\r\n    }\r\n}\r\n"
        line, column = position(source, "_await")
        self.assertEqual((line, column), (3, 9))
        self.assert_error(source, "E3005", filename="crlf.c", line=3, column=9)

    def test_async_prototype_is_rejected(self):
        # Position may name the offending `_async`/declarator or the token where
        # the missing body is detected; the diagnostic must stay on line 1.
        self.assert_error("_async void task(void);\n", "E3001", line=1)

    def test_nested_async_definition_is_rejected(self):
        source = (
            "_async void outer(void)\n"
            "{\n"
            "    _async void inner(void)\n"
            "    {\n"
            "    }\n"
            "}\n"
        )
        self.assert_error(source, "E3001", line=3, column=5)

    def test_async_inside_plain_function_is_rejected(self):
        source = (
            "void outer(void)\n"
            "{\n"
            "    _async void inner(void) { }\n"
            "}\n"
        )
        self.assert_error(source, "E3001", line=3, column=5)

    def test_async_not_first_token_is_rejected(self):
        self.assert_error("static _async void task(void) { }\n", "E3001", line=1)
        self.assert_error("void task(void) { int x = _async; (void)x; }\n", "E3001", line=1)
        self.assert_error("int global_value = _async;\n", "E3001", line=1)

    def test_await_or_yield_in_plain_function_is_rejected(self):
        for keyword, statement in (
            ("_await", "    _await tick();\n"),
            ("_await_static", "    _await_static(&obj) tick();\n"),
            ("_yield", "    _yield();\n"),
        ):
            with self.subTest(keyword=keyword):
                source = "void plain(void)\n{\n" + statement + "}\n"
                line, column = position(source, keyword)
                self.assert_error(source, "E3005", line=line, column=column)

    def test_async_keywords_in_identifiers_are_not_keywords(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int await_count = 1;\n"
            "    int yield_count = 2;\n"
            "    int async_flag = 3;\n"
            "    int _awaiting = 4;\n"
            "    use(await_count, yield_count, async_flag, _awaiting);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(plan.parameters, [])

    def test_multiline_signature_with_storage_classes_is_supported(self):
        source = (
            "_async\n"
            "static inline\n"
            "int\n"
            "task(int first,\n"
            "     int second)\n"
            "{\n"
            "    _await tick(first);\n"
            "    return second;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.name, "task")
        self.assertEqual(norm(plan.return_type), "int")
        self.assertEqual(list(plan.parameters), ["first", "second"])
        self.assertEqual(plan.suspension_count, 1)
        self.assertEqual(step_attr(plan.steps[0], "line"), 7)
        self.assertEqual(step_attr(plan.steps[0], "callee"), "tick")
        # `static inline` propagates `static` (internal linkage) and drops `inline`.
        callback = find_lines(result.coro_source, r"^(?:static\s+)?uint8_t\s+_cocb_task\s*\(")
        wrapper = find_lines(result.coro_source, r"^(?:static\s+)?struct\s+coro_stu\s*\*\s*_co_task\s*\(")
        header_proto = find_lines(result.header_source, r"^(?:static\s+)?struct\s+coro_stu\s*\*\s*_co_task\s*\(")
        self.assertEqual(len(callback), 1)
        self.assertEqual(len(wrapper), 1)
        self.assertEqual(len(header_proto), 1)
        self.assertRegex(callback[0], r"^static\s+uint8_t\s+_cocb_task\s*\(")
        self.assertRegex(wrapper[0], r"^static\s+struct\s+coro_stu\s*\*\s*_co_task\s*\(")
        self.assertRegex(header_proto[0], r"^static\s+struct\s+coro_stu\s*\*\s*_co_task\s*\(")
        for line in callback + wrapper + header_proto:
            self.assertNotIn("inline", line)

    def test_unknown_typedef_names_are_supported(self):
        source = (
            "_async mytype_t convert(mytype_t input)\n"
            "{\n"
            "    mytype_t copy = input;\n"
            "    _await tick();\n"
            "    return copy;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(norm(plan.return_type), "mytype_t")
        self.assertEqual(list(plan.parameters), ["input"])
        self.assert_promoted(plan, {"copy"})
        self.assertEqual(frame_field_names(plan), ["input", "copy"])

    def test_top_level_includes_are_allowed(self):
        source = (
            '#include <stdio.h>\n'
            '#include "local_header.h"\n'
            "\n"
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        self.assertEqual(self.plan(result).suspension_count, 1)


# ---------------------------------------------------------------------------
# Function signatures, return types, parameters and frame fields (section 5)
# ---------------------------------------------------------------------------

class SignatureTests(CoTransTestCase):
    def test_supported_return_types(self):
        cases = [
            ("void", lambda t: t == "void"),
            ("int", lambda t: t == "int"),
            ("unsigned long", lambda t: t == "unsigned long"),
            ("struct node *", lambda t: "struct node" in t and "*" in t),
            ("const char *", lambda t: "const" in t and "char" in t and "*" in t),
            ("mytype_t", lambda t: t == "mytype_t"),
        ]
        for return_type, predicate in cases:
            with self.subTest(return_type=return_type):
                source = f"_async {return_type} probe(void)\n{{\n}}\n"
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assertEqual(plan.name, "probe")
                actual = norm(plan.return_type)
                self.assertTrue(predicate(actual), f"unexpected plan.return_type for {return_type!r}: {actual!r}")
                signature_lines = [line for line in result.coro_source.splitlines() if "_co_probe(" in line and not line.lstrip().startswith(("//", "*", "/*"))]
                self.assertTrue(signature_lines, "wrapper definition _co_probe(...) not found")
                for line in signature_lines:
                    self.assertNotIn("static", line, f"storage class leaked into wrapper signature: {line!r}")
                    self.assertNotIn("inline", line, f"inline leaked into wrapper signature: {line!r}")

    def test_static_storage_class_propagates_to_generated_symbols(self):
        """`_async static inline` functions keep internal linkage in generated code.

        `static` must appear on the callback definition, the wrapper definition
        and the `.coro.h` prototype so each translation unit can include the
        header without multiple-definition conflicts; `inline` is stripped.
        """
        source = (
            "_async static inline int probe(int value)\n"
            "{\n"
            "    _await tick(value);\n"
            "    return value;\n"
            "}\n"
        )
        result = self.assert_ok(source, "probe.c")
        plan = self.plan(result)
        self.assertEqual(norm(plan.return_type), "int")
        self.assertTrue(result.coro_source.splitlines()[0].startswith('#include "probe.c.coro.h"'))
        callback = find_lines(result.coro_source, r"^(?:static\s+)?uint8_t\s+_cocb_probe\s*\(")
        wrapper = find_lines(result.coro_source, r"^(?:static\s+)?struct\s+coro_stu\s*\*\s*_co_probe\s*\(")
        header_proto = find_lines(result.header_source, r"^(?:static\s+)?struct\s+coro_stu\s*\*\s*_co_probe\s*\(")
        self.assertEqual(len(callback), 1, f"expected one _cocb_probe definition, got {callback}")
        self.assertEqual(len(wrapper), 1, f"expected one _co_probe definition, got {wrapper}")
        self.assertEqual(len(header_proto), 1, f"expected one _co_probe prototype in header, got {header_proto}")
        self.assertRegex(callback[0], r"^static\s+uint8_t\s+_cocb_probe\s*\(")
        self.assertRegex(wrapper[0], r"^static\s+struct\s+coro_stu\s*\*\s*_co_probe\s*\(")
        self.assertRegex(header_proto[0], r"^static\s+struct\s+coro_stu\s*\*\s*_co_probe\s*\(")
        for line in callback + wrapper + header_proto:
            self.assertNotIn("inline", line, f"inline must be stripped: {line!r}")

    def test_extern_storage_class_is_accepted_but_not_propagated(self):
        source = (
            "_async extern int probe(void)\n"
            "{\n"
            "    _await tick();\n"
            "    return 1;\n"
            "}\n"
        )
        result = self.assert_ok(source, "probe.c")
        plan = self.plan(result)
        self.assertEqual(norm(plan.return_type), "int")
        wrapper = find_lines(result.coro_source, r"^(?:static\s+)?struct\s+coro_stu\s*\*\s*_co_probe\s*\(")
        header_proto = find_lines(result.header_source, r"^(?:static\s+)?struct\s+coro_stu\s*\*\s*_co_probe\s*\(")
        self.assertEqual(len(wrapper), 1)
        self.assertEqual(len(header_proto), 1)
        for line in wrapper + header_proto:
            self.assertNotRegex(line, r"\bextern\b", f"extern must not propagate to generated code: {line!r}")
            self.assertNotRegex(line, r"\bstatic\b")

    def test_conflicting_storage_classes_are_rejected(self):
        for specifiers in ("static extern", "extern static", "static inline extern"):
            with self.subTest(specifiers=specifiers):
                source = f"_async {specifiers} int probe(void) {{ return 1; }}\n"
                self.assert_error(source, "E3002", line=1)

    def test_top_level_const_is_stripped_but_pointed_to_const_is_kept(self):
        source = "_async const int probe(void)\n{\n    return 1;\n}\n"
        result = self.assert_ok(source)
        fields = retval_field_lines(result.header_source)
        self.assertEqual(len(fields), 1)
        field = fields[0]
        self.assertIn("int", field)
        self.assertNotIn("const", field, "top-level const on the return type must be stripped from _coretval_")

        source = "_async const char *probe(void)\n{\n    return 0;\n}\n"
        result = self.assert_ok(source)
        fields = retval_field_lines(result.header_source)
        self.assertEqual(len(fields), 1)
        field = fields[0]
        self.assertIn("const", field, "const on the pointed-to object must be retained")
        self.assertIn("char", field)
        self.assertIn("*", field)

    def test_invalid_return_types_are_rejected(self):
        cases = [
            "_async _Noreturn void probe(void) { }\n",
            "_async struct S { int x; } probe(void) { return; }\n",
            "_async int probe(void)[4] { return 0; }\n",
            "_async int probe(void)(void) { return 0; }\n",
        ]
        for source in cases:
            with self.subTest(source=source.splitlines()[0]):
                self.assert_error(source, "E3002", line=1)

    def test_parameter_forms_and_frame_fields(self):
        source = (
            "_async void task(const int a, char * const b, const char *c,\n"
            "                 struct node *d, mytype_t e)\n"
            "{\n"
            "    use(a, b, c, d, e);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(list(plan.parameters), ["a", "b", "c", "d", "e"])
        self.assertEqual(frame_field_names(plan), ["a", "b", "c", "d", "e"])
        fields = {name: text for name, text in zip(frame_field_names(plan), frame_field_texts(plan))}
        self.assertIn("int", fields["a"])
        self.assertNotIn("const", fields["a"], "top-level const on a value parameter must be stripped in the frame")
        self.assertIn("char", fields["b"])
        self.assertIn("*", fields["b"])
        self.assertNotIn("const", fields["b"], "top-level const on a pointer parameter must be stripped in the frame")
        self.assertIn("const", fields["c"], "const on the pointed-to object must be kept")
        self.assertIn("char", fields["c"])
        self.assertIn("*", fields["c"])
        self.assertIn("struct node", fields["d"])
        self.assertIn("*", fields["d"])
        self.assertIn("mytype_t", fields["e"])

        # Parameters legitimately appear by name in the wrapper signature and in
        # the parameter-copy statements, so assert the two required properties
        # separately: the wrapper copies every parameter into the frame, and the
        # callback body only refers to them through the frame.
        for name in ("a", "b", "c", "d", "e"):
            self.assertEqual(
                result.coro_source.count(f"{FRAME}->{name} = {name};"),
                1,
                f"wrapper must copy parameter {name} into the frame exactly once",
            )
        self.assertRegex(
            active_c_text(result.coro_source),
            r"use\s*\(\s*_ctxgen_priv->a\s*,\s*_ctxgen_priv->b\s*,\s*_ctxgen_priv->c\s*,\s*"
            r"_ctxgen_priv->d\s*,\s*_ctxgen_priv->e\s*\)\s*;",
            "callback body must access parameters through the frame",
        )

    def test_void_and_empty_parameter_lists(self):
        for signature in ("(void)", "()"):
            with self.subTest(signature=signature):
                source = "_async void probe" + signature + "\n{\n    _await tick();\n}\n"
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assertEqual(list(plan.parameters), [])
                self.assertEqual(frame_field_names(plan), [])
                wrapper_re = re.compile(
                    r"struct\s+coro_stu\s*\*\s*_co_probe\s*\(\s*struct\s+coro_stu\s*\*\s*father\s*,\s*struct\s+coro_stu\s*\*\s*co\s*\)"
                )
                self.assertRegex(result.coro_source, wrapper_re)
                header_re = re.compile(
                    r"struct\s+coro_stu\s*\*\s*_co_probe\s*\(\s*struct\s+coro_stu\s*\*\s*father\s*,\s*struct\s+coro_stu\s*\*\s*co\s*\)\s*;"
                )
                self.assertRegex(result.header_source, header_re)

    def test_variadic_and_unnamed_parameters_are_rejected(self):
        cases = [
            "_async void task(int a, ...) { }\n",
            "_async void task(int) { }\n",
            "_async void task(int a, int) { }\n",
            "_async void task(void) { }\n_async void second(int a, ...) { }\n",
        ]
        for source in cases:
            with self.subTest(source=source.splitlines()[0]):
                line = 2 if "second" in source else 1
                self.assert_error(source, "E3003", line=line)

    def test_unsupported_parameter_types_are_rejected(self):
        cases = [
            "_async void task(int values[4]) { }\n",
            "_async void task(void (*callback)(void)) { }\n",
            "_async void task(void callback(void)) { }\n",
            "_async void task(_Atomic(int) counter) { }\n",
            "_async void task(int n, int values[n]) { }\n",
            "_async void task(struct S { int x; } value) { }\n",
        ]
        for source in cases:
            with self.subTest(source=source.splitlines()[0]):
                self.assert_error(source, "E3003", line=1)

    def test_duplicate_parameter_names_are_rejected(self):
        source = "_async void task(int value, int value) { }\n"
        self.assert_error(source, "E3003", line=1)

    def test_parameter_and_local_names_must_be_unique(self):
        param_local = (
            "_async void task(int value)\n"
            "{\n"
            "    int value = 1;\n"
            "    use(value);\n"
            "}\n"
        )
        self.assert_error(param_local, "E3008", line=3)

        nested_local = (
            "_async void task(void)\n"
            "{\n"
            "    int value = 1;\n"
            "    {\n"
            "        int value = 2;\n"
            "        use(value);\n"
            "    }\n"
            "    use(value);\n"
            "}\n"
        )
        self.assert_error(nested_local, "E3008", line=5)

        for_init_shadow = (
            "_async void task(void)\n"
            "{\n"
            "    int i = 0;\n"
            "    for (int i = 0; i < 2; i++) {\n"
            "        use(i);\n"
            "    }\n"
            "    use(i);\n"
            "}\n"
        )
        self.assert_error(for_init_shadow, "E3008", line=4)

    def test_multiple_async_functions_are_planned_and_emitted_together(self):
        source = (
            "_async int first(int a)\n"
            "{\n"
            "    _await tick();\n"
            "    return a;\n"
            "}\n"
            "\n"
            "_async void second(void)\n"
            "{\n"
            "    _yield();\n"
            "    _await tock();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        self.assertEqual([plan.name for plan in result.functions], ["first", "second"])
        first = self.plan(result, "first")
        second = self.plan(result, "second")
        self.assertEqual(first.line, 1)
        self.assertEqual(second.line, 7)
        self.assertEqual(step_kinds(first), ["await"])
        self.assertEqual(step_kinds(second), ["yield", "await"])
        self.assertEqual(step_numbers(second), [1, 2])
        self.assertEqual(list(first.parameters), ["a"])
        self.assertEqual(list(second.parameters), [])

        header = result.header_source
        for name in ("first", "second"):
            struct_match = re.search(rf"\bstruct\s+_coval_{name}\b", header)
            proto_match = re.search(rf"\b_co_{name}\s*\(", header)
            self.assertIsNotNone(struct_match, f"missing struct _coval_{name} in header")
            self.assertIsNotNone(proto_match, f"missing _co_{name} prototype in header")
            self.assertLess(struct_match.start(), proto_match.start(), f"struct for {name} must be defined before its prototype")
            self.assertEqual(
                len(re.findall(rf"\bstruct\s+_coval_{name}\b", header)),
                1,
                f"struct _coval_{name} must be emitted exactly once",
            )
            self.assertEqual(len(re.findall(rf"\b_co_{name}\s*\(", header)), 1, f"_co_{name} prototype must be emitted exactly once")
        guard = header_guard(result.header_source)
        self.assertRegex(guard, r"^CTX_CO_[A-Za-z0-9_]+$")

        coro = result.coro_source
        self.assertEqual(len(re.findall(r"\b_cocb_first\s*\(\s*struct\s+coro_stu\s*\*\s*co\s*\)\s*\{", coro)), 1)
        self.assertEqual(len(re.findall(r"\b_cocb_second\s*\(\s*struct\s+coro_stu\s*\*\s*co\s*\)\s*\{", coro)), 1)
        self.assertEqual(len(re.findall(r"\bstruct\s+coro_stu\s*\*\s*_co_first\s*\(", coro)), 1)
        self.assertEqual(len(re.findall(r"\bstruct\s+coro_stu\s*\*\s*_co_second\s*\(", coro)), 1)

    def test_named_union_and_enum_tags_are_supported(self):
        source = (
            "union payload { int i; };\n"
            "enum mode { MODE_A, MODE_B };\n"
            "_async enum mode task(union payload *p)\n"
            "{\n"
            "    enum mode m = MODE_A;\n"
            "    _await tick(p);\n"
            "    use(p, m);\n"
            "    return m;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(norm(plan.return_type), "enum mode")
        self.assertEqual(list(plan.parameters), ["p"])
        self.assertEqual(frame_field_names(plan), ["p", "m"])
        self.assertRegex(frame_field_texts(plan)[0], r"union\s+payload\s*\*\s*p$")
        self.assertRegex(frame_field_texts(plan)[1], r"enum\s+mode\s+m$")
        self.assert_promoted(plan, {"m"})
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"_coretval_\s*=\s*_ctxgen_priv->m\s*;")
        field = retval_field_lines(result.header_source)
        self.assertEqual(len(field), 1)
        self.assertIn("enum mode", field[0])
        self.assert_steps_invariants(result, plan, expect_end_label=True)

    def test_header_guard_is_legal_and_prefixed(self):
        for filename in ("dir/hello.c", "dir/hello-world.c", "dir/中文 名称.c"):
            with self.subTest(filename=filename):
                source = "_async void task(void)\n{\n    _await tick();\n}\n"
                result = self.assert_ok(source, filename)
                guard = header_guard(result.header_source)
                self.assertRegex(guard, r"^CTX_CO_[A-Za-z0-9_]+$")
                self.assertIn(f"#ifndef {guard}", result.header_source)
                self.assertIn(f"#define {guard}", result.header_source)
                self.assertRegex(result.header_source, r"#endif")


def retval_field_lines(header_source: str) -> list[str]:
    lines = []
    for line in header_source.splitlines():
        stripped = line.strip()
        if "_coretval_" in stripped and stripped.endswith(";") and not stripped.startswith(("//", "*", "/*", "#")):
            lines.append(norm(stripped).rstrip(";").strip())
    return lines


def header_guard(header_source: str) -> str:
    match = re.search(r"^[ \t]*#[ \t]*ifndef[ \t]+([A-Za-z_]\w*)[ \t]*$", header_source, re.M)
    if not match:
        raise AssertionError("header guard #ifndef not found")
    guard = match.group(1)
    if not re.search(rf"^[ \t]*#[ \t]*define[ \t]+{re.escape(guard)}[ \t]*$", header_source, re.M):
        raise AssertionError(f"header guard {guard} is not #define'd")
    return guard


# ---------------------------------------------------------------------------
# Supported statements and control flow (section 6)
# ---------------------------------------------------------------------------

class StatementTests(CoTransTestCase):
    def test_empty_statement_and_nested_blocks(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    ;\n"
            "    {\n"
            "        ;\n"
            "    }\n"
            "    _await tick();\n"
            "    ;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 1)
        self.assert_steps_invariants(result, plan)

    def test_multiple_declarators_pointers_and_initializers(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int a = 1, b, *p = &a;\n"
            "    b = 2;\n"
            "    *p = 3;\n"
            "    _await tick();\n"
            "    use(a, b, p);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"a", "b", "p"})
        self.assertEqual(frame_field_names(plan), ["a", "b", "p"])
        fields = frame_field_texts(plan)
        self.assertRegex(fields[0], r"\bint\s+a$")
        self.assertRegex(fields[1], r"\bint\s+b$")
        self.assertRegex(fields[2], r"\bint\s*\*\s*p$")
        self.assertRegex(result.coro_source, r"_ctxgen_priv->p\s*=\s*&\s*_ctxgen_priv->a\s*;")
        self.assertRegex(result.coro_source, r"\*\s*_ctxgen_priv->p\s*=\s*3\s*;")
        for name in ("a", "b", "p"):
            self.assert_frame_access(result.coro_source, name)
        self.assert_steps_invariants(result, plan)

    def test_mixed_declaration_preserves_initializer_order(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int a = side(1), b = side(2);\n"
            "    _await tick();\n"
            "    use(a);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"a"})
        cleaned = active_c_text(result.coro_source)
        first = cleaned.index("side(1)")
        second = cleaned.index("side(2)")
        suspend = cleaned.index("co->step = 1;")
        self.assertLess(first, second, "declarator order must be preserved")
        self.assertLess(second, suspend, "side effects must stay before the suspension")
        self.assertIn("int b = side(2);", cleaned)
        self.assertNotIn(frame_ref("b"), cleaned)

    def test_brace_initializer_for_promoted_struct(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_frame struct pair p = {1, 2};\n"
            "    _await tick();\n"
            "    use(p);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"p"})
        self.assertEqual(frame_field_names(plan), ["p"])
        self.assertRegex(frame_field_texts(plan)[0], r"struct\s+pair\s+p$")
        self.assertRegex(result.coro_source, r"\{\s*1\s*,\s*2\s*\}")
        self.assert_frame_access(result.coro_source, "p")
        self.assertNotRegex(result.coro_source, r"\bstruct\s+pair\s+p\s*=")
        self.assert_steps_invariants(result, plan)

    def test_unpromoted_struct_brace_initializer_is_preserved(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    struct pair p = {1, 2};\n"
            "    use(p);\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "p")
        self.assertRegex(result.coro_source, r"struct\s+pair\s+p\s*=\s*\{\s*1\s*,\s*2\s*\}\s*;")
        self.assert_steps_invariants(result, plan)

    def test_un_initialized_promoted_array(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int buf[4];\n"
            "    buf[0] = 1;\n"
            "    _await tick();\n"
            "    use(buf);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"buf"})
        self.assertEqual(frame_field_names(plan), ["buf"])
        self.assertRegex(frame_field_texts(plan)[0], r"\bint\s+buf\s*\[\s*4\s*\]$")
        self.assert_frame_access(result.coro_source, "buf")
        self.assertNotRegex(result.coro_source, r"\bint\s+buf\s*\[\s*4\s*\]\s*;")
        self.assert_steps_invariants(result, plan)

    def test_array_size_may_use_external_constant(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int buf[BUF_SIZE];\n"
            "    _await tick();\n"
            "    use(buf);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"buf"})
        self.assertIn("BUF_SIZE", frame_field_texts(plan)[0])
        self.assert_steps_invariants(result, plan)

    def test_vla_array_is_rejected(self):
        cases = [
            "_async void task(int n)\n{\n    int buf[n];\n    _await tick();\n    use(buf);\n}\n",
            "_async void task(void)\n{\n    int n = 4;\n    int buf[n];\n    _await tick();\n    use(buf);\n}\n",
            "_async void task(void)\n{\n    int n = 4;\n    int buf[n + 1];\n    use(buf);\n}\n",
        ]
        for source in cases:
            with self.subTest(source=source):
                decl_line = next(
                    line_no for line_no, line in enumerate(source.splitlines(), 1) if "int buf[" in line
                )
                self.assert_error(source, "E3009", line=decl_line)

    def test_promoted_array_with_initializer_is_rejected(self):
        cases = [
            "_async void task(void)\n{\n    int buf[2] = {1, 2};\n    _await tick();\n    use(buf);\n}\n",
            '_async void task(void)\n{\n    char text[] = "hi";\n    _await tick();\n    use(text);\n}\n',
            '_async void task(void)\n{\n    char text[3] = "hi";\n    _await tick();\n    use(text);\n}\n',
        ]
        for source in cases:
            with self.subTest(source=source.splitlines()[2].strip()):
                self.assert_error(source, "E3011", line=3)

    def test_unpromoted_array_with_initializer_in_suspend_free_scope_is_allowed(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    {\n"
            "        int buf[2] = {1, 2};\n"
            '        char text[] = "hi";\n'
            "        use(buf, text);\n"
            "    }\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertIn("{1, 2}", result.coro_source)
        self.assertIn('"hi"', result.coro_source)
        self.assert_steps_invariants(result, plan)

    def test_static_local_is_not_promoted_and_keeps_its_declaration(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int local = 1;\n"
            "    static int counter = 0;\n"
            "    counter = counter + 1;\n"
            "    _await tick();\n"
            "    use(local, counter);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"local"})
        self.assertEqual(frame_field_names(plan), ["local"])
        self.assert_frame_access(result.coro_source, "local")
        self.assert_no_frame_access(result.coro_source, "counter")
        self.assertRegex(result.coro_source, r"static\s+int\s+counter\s*=\s*0\s*;")
        self.assertRegex(result.coro_source, r"\bcounter\s*=\s*counter\s*\+\s*1\s*;")

    def test_static_local_initializer_with_await_is_rejected(self):
        cases = [
            "    static int counter = _await tick();\n",
            "    static int counter = _await_static(&obj) tick();\n",
            "    static int counter = 1 + _await tick();\n",
        ]
        for declaration in cases:
            with self.subTest(declaration=declaration.strip()):
                source = "_async void task(void)\n{\n" + declaration + "    use(counter);\n}\n"
                self.assert_error(source, "E3009", line=3)

    def test_extern_local_is_not_promoted(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    extern int global_counter;\n"
            "    _await tick();\n"
            "    global_counter++;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "global_counter")
        self.assertIn("extern int global_counter;", result.coro_source)
        self.assertRegex(result.coro_source, r"global_counter\s*\+\+\s*;")

    def test_register_and_auto_storage_classes(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    register int kept = 1;\n"
            "    auto int temporary = 2;\n"
            "    use(temporary);\n"
            "    _await tick();\n"
            "    use(kept);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"kept"})
        field = frame_field_texts(plan)[0]
        self.assertIn("int", field)
        self.assertNotIn("register", field, "storage class must be stripped from promoted frame fields")
        self.assertRegex(result.coro_source, r"auto\s+int\s+temporary\s*=\s*2\s*;")
        self.assert_frame_access(result.coro_source, "kept")
        self.assert_no_frame_access(result.coro_source, "temporary")

    def test_var_marker_and_storage_conflicts_are_rejected(self):
        cases = [
            "    _var_local static int x = 0;\n",
            "    _var_frame static int x = 0;\n",
            "    _var_local extern int x;\n",
            "    _var_frame extern int x;\n",
            "    _var_local _var_frame int x = 0;\n",
            "    _var_frame _var_local int x = 0;\n",
        ]
        for declaration in cases:
            with self.subTest(declaration=declaration.strip()):
                source = "_async void task(void)\n{\n" + declaration + "    use(x);\n}\n"
                self.assert_error(source, "E3009", line=3)

    def test_local_type_declarations_are_rejected(self):
        cases = [
            "    typedef int myint;\n",
            "    struct inner { int x; };\n",
            "    union inner { int a; float b; };\n",
            "    enum mode { MODE_A, MODE_B };\n",
            '    _Static_assert(1, "ok");\n',
        ]
        for declaration in cases:
            with self.subTest(declaration=declaration.strip()):
                source = "_async void task(void)\n{\n" + declaration + "    _await tick();\n}\n"
                self.assert_error(source, "E3004", line=3)

    def test_unsupported_statements_are_rejected(self):
        cases = [
            "    int (*callback)(int) = 0;\n",
            '    __asm__("nop");\n',
            '    _Pragma("once");\n',
            "    int choice = _Generic(1, int: 1, default: 0);\n",
            "    void inner(void) { }\n",
        ]
        for statement in cases:
            with self.subTest(statement=statement.strip()):
                source = "_async void task(void)\n{\n" + statement + "    _await tick();\n}\n"
                self.assert_error(source, "E3004", line=3)

    def test_braceless_if_else_gets_braces(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    if (flag)\n"
            "        _await tick();\n"
            "    else\n"
            "        _await tock();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(step_kinds(plan), ["await", "await"])
        self.assertEqual([step_attr(s, "callee") for s in plan.steps], ["tick", "tock"])
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"if\s*\(\s*_ctxgen_priv->flag\s*\)\s*\{")
        self.assertRegex(cleaned, r"else\s*\{")
        self.assert_steps_invariants(result, plan)

    def test_dangling_else_is_braced_safely(self):
        source = (
            "_async void task(int outer, int inner)\n"
            "{\n"
            "    if (outer)\n"
            "        if (inner)\n"
            "            _await tick();\n"
            "        else\n"
            "            _await tock();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(step_kinds(plan), ["await", "await"])
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"if\s*\(\s*_ctxgen_priv->inner\s*\)\s*\{")
        self.assertRegex(cleaned, r"else\s*\{")
        self.assert_steps_invariants(result, plan)

    def test_loops_and_braceless_bodies(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    int count = 0;\n"
            "    while (flag)\n"
            "        _await tick();\n"
            "    do {\n"
            "        count++;\n"
            "        _await tock();\n"
            "    } while (flag);\n"
            "    for (int i = 0; i < 3; i++)\n"
            "        _await tick();\n"
            "    use(count);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 3)
        self.assertEqual(step_kinds(plan), ["await", "await", "await"])
        self.assertEqual([step_attr(s, "callee") for s in plan.steps], ["tick", "tock", "tick"])
        self.assert_promoted(plan, {"count", "i"})
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"while\s*\(\s*_ctxgen_priv->flag\s*\)\s*\{")
        self.assertRegex(cleaned, r"do\s*\{")
        self.assertRegex(cleaned, r"while\s*\(\s*_ctxgen_priv->flag\s*\)\s*;")
        self.assertRegex(cleaned, r"for\s*\([^{}]*\)\s*\{")
        self.assertNotRegex(cleaned, r"\bint\s+i\s*=")
        self.assert_frame_access(result.coro_source, "i")
        self.assert_frame_access(result.coro_source, "count")
        self.assert_steps_invariants(result, plan)

    def test_switch_case_default_and_nested_case_labels(self):
        source = (
            "_async void task(int mode)\n"
            "{\n"
            "    int result = 0;\n"
            "    switch (mode) {\n"
            "    case 1:\n"
            "        result = 1;\n"
            "        break;\n"
            "    case 2: {\n"
            "        _await tick();\n"
            "        case 3:\n"
            "        _await tock();\n"
            "        break;\n"
            "    }\n"
            "    default:\n"
            "        result = 9;\n"
            "        break;\n"
            "    }\n"
            "    use(result);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 2)
        self.assertEqual(step_numbers(plan), [1, 2])
        self.assert_promoted(plan, {"result"})
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"switch\s*\(\s*_ctxgen_priv->mode\s*\)")
        for label in (r"case\s+1\s*:", r"case\s+2\s*:", r"case\s+3\s*:", r"default\s*:"):
            self.assertRegex(cleaned, label)
        self.assert_steps_invariants(result, plan)

    def test_switch_fallthrough_liveness(self):
        source = (
            "_async void task(int mode)\n"
            "{\n"
            "    int x = 1;\n"
            "    switch (mode) {\n"
            "    case 1:\n"
            "        _await tick();\n"
            "    case 2:\n"
            "        use(x);\n"
            "        break;\n"
            "    default:\n"
            "        break;\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"}, context="x crosses the await through switch fallthrough into case 2")
        self.assert_steps_invariants(result, plan)

    def test_break_and_continue_in_valid_contexts(self):
        source = (
            "_async void task(int n)\n"
            "{\n"
            "    int i = 0;\n"
            "    while (i < n) {\n"
            "        i++;\n"
            "        if (i == 2) {\n"
            "            continue;\n"
            "        }\n"
            "        switch (i) {\n"
            "        case 3:\n"
            "            break;\n"
            "        default:\n"
            "            break;\n"
            "        }\n"
            "        _await tick();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"i"})
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"continue\s*;")
        self.assertRegex(cleaned, r"break\s*;")
        self.assert_steps_invariants(result, plan)

    def test_break_and_continue_outside_valid_contexts_are_rejected(self):
        cases = [
            ("_async void task(void)\n{\n    break;\n}\n", 3),
            ("_async void task(void)\n{\n    continue;\n}\n", 3),
            (
                "_async void task(int mode)\n"
                "{\n"
                "    switch (mode) {\n"
                "    case 1:\n"
                "        continue;\n"
                "    default:\n"
                "        break;\n"
                "    }\n"
                "}\n",
                5,
            ),
            (
                "_async void task(int flag)\n"
                "{\n"
                "    if (flag) {\n"
                "        break;\n"
                "    }\n"
                "}\n",
                4,
            ),
        ]
        for source, line in cases:
            with self.subTest(line=line, source=source):
                self.assert_error(source, "E3010", line=line)

    def test_return_forms_and_end_label(self):
        void_return = (
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "    return;\n"
            "}\n"
        )
        result = self.assert_ok(void_return)
        plan = self.plan(result)
        self.assert_steps_invariants(result, plan, expect_end_label=True)
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"\bgoto\s+[A-Za-z_]\w*\s*;")
        self.assertNotRegex(cleaned, r"\breturn\s*;")
        self.assertIn("ctx_mem_data_free(co->prv_data);", cleaned)
        self.assertIn("ctx_mem_free(co);", cleaned)

        value_return = (
            "_async int task(void)\n"
            "{\n"
            "    int value = 7;\n"
            "    _await tick();\n"
            "    return value;\n"
            "}\n"
        )
        result = self.assert_ok(value_return)
        plan = self.plan(result)
        self.assert_promoted(plan, {"value"})
        self.assert_steps_invariants(result, plan, expect_end_label=True)
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"_ctxgen_priv->_coretval_\s*=\s*_ctxgen_priv->value\s*;")

    def test_no_end_label_when_there_is_no_return(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_steps_invariants(result, plan, expect_end_label=False)
        self.assertNotRegex(active_c_text(result.coro_source), r"_coretval_\s*=")

    def test_return_type_mismatches_are_rejected(self):
        cases = [
            ("_async void task(void)\n{\n    return 1;\n}\n", 3),
            ("_async int task(void)\n{\n    return;\n}\n", 3),
            ("_async int task(void)\n{\n    _await tick();\n    return _await tock();\n}\n", 4),
        ]
        for source, line in cases:
            with self.subTest(source=source.splitlines()[2].strip()):
                codes = {"E3010"} if "return _await" not in source else {"E3005"}
                self.assert_error_any(source, codes, line=line)

    def test_goto_and_user_labels_survive_with_cfg_liveness(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    int count = 0;\n"
            "    goto start;\n"
            "retry:\n"
            "    count = count + 1;\n"
            "start:\n"
            "    _await tick();\n"
            "    if (flag)\n"
            "        goto retry;\n"
            "    use(count);\n"
            "    goto done;\n"
            "done:\n"
            "    return;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"count"}, context="goto retry reads count after the suspension")
        self.assert_steps_invariants(result, plan, expect_end_label=True, user_label_count=3)
        cleaned = active_c_text(result.coro_source)
        for label in ("retry", "start", "done"):
            self.assertRegex(cleaned, rf"(?m)^[ \t]*{label}[ \t]*:[ \t]*")
            self.assertIn(f"goto {label};", cleaned)
        self.assert_frame_access(result.coro_source, "count")
        self.assertNotIn("goto _ctxgen_priv->", cleaned)
        self.assertNotIn("goto _ctxgen_priv->count", cleaned)

    def test_goto_missing_target_is_rejected(self):
        source = "_async void task(void)\n{\n    goto nowhere;\n}\n"
        self.assert_error(source, "E3010", line=3)

    def test_goto_target_in_another_function_is_rejected(self):
        source = (
            "_async void one(void)\n"
            "{\n"
            "    goto shared;\n"
            "}\n"
            "\n"
            "_async void two(void)\n"
            "{\n"
            "shared:\n"
            "    return;\n"
            "}\n"
        )
        error = self.assert_error(source, "E3010")
        self.assertTrue(
            any(diag.line in {3, 8} for diag in error.diagnostics if diag.code == "E3010"),
            "diagnostic should point at the goto or the foreign label",
        )

    def test_duplicate_user_labels_are_rejected(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "again:\n"
            "    _await tick();\n"
            "again:\n"
            "    return;\n"
            "}\n"
        )
        error = self.assert_error(source, "E3010")
        matching = [diag for diag in error.diagnostics if diag.code == "E3010"]
        self.assertTrue(any(diag.line in {3, 5} for diag in matching))


# ---------------------------------------------------------------------------
# Suspension forms and generated state-machine pieces (section 7)
# ---------------------------------------------------------------------------

class SuspensionFormTests(CoTransTestCase):
    def test_await_expression_statement_generates_dynamic_call_and_free(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _await tick(1, (2, 3));\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assertEqual(step_numbers(plan), [1])
        self.assertEqual(step_kinds(plan), ["await"])
        self.assertEqual(step_attr(plan.steps[0], "line"), 3)
        self.assertEqual(step_attr(plan.steps[0], "callee"), "tick")
        self.assertIsNone(step_receiver(plan.steps[0]))

        self.assertRegex(cleaned, r"_co_tick\s*\(\s*co\s*,\s*NULL\s*,\s*1\s*,\s*\(\s*2\s*,\s*3\s*\)\s*\)\s*;")
        # Order: set step, call child, return 0, restore label.
        label = _CASE_RE.findall(cleaned)[0][1]
        label_pos = re.search(rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:", cleaned).start()
        step_pos = cleaned.index("co->step = 1;")
        call_pos = cleaned.index("_co_tick(")
        return_pos = cleaned.index("return 0;", call_pos)
        self.assertLess(step_pos, call_pos)
        self.assertLess(call_pos, return_pos)
        self.assertLess(return_pos, label_pos)

        # Dynamic await frees the child unless the user opted out.
        self.assertTrue(
            has_macro_guard(raw, "__ctx_customize_no_free_tick"),
            "the free block must be guarded by __ctx_customize_no_free_tick",
        )
        self.assertIn("ctx_mem_data_free(co->son->prv_data);", raw)
        self.assertIn("ctx_mem_free(co->son);", raw)
        self.assertIn("co->son = NULL;", raw)
        self.assertLess(raw.index("__ctx_customize_no_free_tick"), raw.index("ctx_mem_free(co->son);"))
        self.assertLess(raw.index("ctx_mem_free(co->son);"), raw.index("co->son = NULL;"))
        # A no-receiver await still consumes a user-customised retval macro.
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_retval_tick"))
        self.assertTrue(has_macro_call(raw, "__ctx_customize_retval_tick", allow_void_cast=True))
        self.assert_steps_invariants(result, plan)

    def test_await_static_does_not_free_the_child(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _await_static(&g_ctx) tick(7);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assertEqual(step_kinds(plan), ["await_static"])
        self.assertEqual(step_attr(plan.steps[0], "callee"), "tick")
        self.assertEqual(step_attr(plan.steps[0], "line"), 3)
        self.assertIsNone(step_receiver(plan.steps[0]))
        self.assertRegex(cleaned, r"_co_tick\s*\(\s*co\s*,\s*&\s*g_ctx\s*,\s*7\s*\)\s*;")
        self.assertIn("co->son = NULL;", raw)
        self.assertNotIn("ctx_mem_free(co->son)", raw)
        self.assertNotIn("ctx_mem_data_free(co->son->prv_data)", raw)
        self.assertNotIn("__ctx_customize_no_free_tick", raw)
        self.assert_steps_invariants(result, plan)

    def test_await_static_balances_obj_expr_and_argument_tokens(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            '    _await_static(pick_ctx(1, 2)) tick(1, (3, 4), "a,b)");\n'
            "    int value = _await_static(&(ctxs[0])) tock(g(5, 6));\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assertEqual(step_kinds(plan), ["await_static", "await_static"])
        self.assertEqual([step_attr(s, "callee") for s in plan.steps], ["tick", "tock"])
        self.assertEqual([step_attr(s, "line") for s in plan.steps], [3, 4])
        self.assertIsNone(step_receiver(plan.steps[0]))
        self.assertEqual(step_receiver(plan.steps[1]), "value")
        # The string literal argument is part of the call text, so match the raw
        # output here (active_c_text blanks string contents).
        self.assertRegex(
            raw,
            r'_co_tick\s*\(\s*co\s*,\s*pick_ctx\s*\(\s*1\s*,\s*2\s*\)\s*,\s*1\s*,\s*\(\s*3\s*,\s*4\s*\)\s*,\s*"a,b\)"\s*\)\s*;',
        )
        self.assertRegex(
            cleaned,
            r"_co_tock\s*\(\s*co\s*,\s*&\s*\(\s*ctxs\s*\[\s*0\s*\]\s*\)\s*,\s*g\s*\(\s*5\s*,\s*6\s*\)\s*\)\s*;",
        )
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(raw, "value")
        self.assertRegex(cleaned, r"\bint\s+value\s*=")
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_retval_tock"))
        self.assertTrue(has_macro_call(raw, "__ctx_customize_retval_tock"))
        self.assertNotIn("ctx_mem_free(co->son)", raw)
        self.assertNotIn("__ctx_customize_no_free_", raw)
        self.assert_steps_invariants(result, plan)

    def test_await_assignment_to_simple_local(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value;\n"
            "    value = _await tick(5);\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assertEqual(step_kinds(plan), ["await"])
        self.assertEqual(step_receiver(plan.steps[0]), "value")
        self.assertEqual(step_attr(plan.steps[0], "receiver_var"), "value")
        self.assert_promoted(plan, set(), context="a receiver assignment defines the local at the post-await node")
        self.assert_no_frame_access(raw, "value")
        self.assertRegex(cleaned, r"_co_tick\s*\(\s*co\s*,\s*NULL\s*,\s*5\s*\)\s*;")
        label = _CASE_RE.findall(cleaned)[0][1]
        label_pos = re.search(rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:", cleaned).start()
        assign_pos = cleaned.index("value =", label_pos)
        self.assertGreater(assign_pos, label_pos, "the LHS assignment must be evaluated after the restore label")
        self.assertLess(cleaned.index("int value;"), cleaned.index("co->step = 1;"), "unpromoted declaration stays in place")
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_retval_tick"))
        self.assertIn("_coretval_", raw)
        self.assertTrue(has_macro_call(raw, "__ctx_customize_retval_tick"))
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_no_free_tick"))
        self.assertIn("co->son = NULL;", raw)
        self.assert_steps_invariants(result, plan)

    def test_await_receiver_overwrite_is_a_definition_not_a_use(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value = 1;\n"
            "    value = _await tick();\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set(), context="old value is killed by the await receiver definition and never read")
        self.assert_no_frame_access(result.coro_source, "value")
        cleaned = active_c_text(result.coro_source)
        self.assertLess(cleaned.index("int value = 1;"), cleaned.index("co->step = 1;"))
        self.assertRegex(cleaned, r"\bvalue\s*=")
        self.assert_steps_invariants(result, plan)

    def test_await_assignment_lhs_forms_are_evaluated_after_resume(self):
        cases = [
            (
                "member",
                (
                    "_async void task(void)\n"
                    "{\n"
                    "    struct record rec;\n"
                    "    rec.value = _await tick();\n"
                    "    use(rec);\n"
                    "}\n"
                ),
                {"rec"},
                r"_ctxgen_priv->rec\s*\.\s*value\s*=",
            ),
            (
                "deref",
                (
                    "_async void task(void)\n"
                    "{\n"
                    "    int *ptr = 0;\n"
                    "    *ptr = _await tick();\n"
                    "    use(ptr);\n"
                    "}\n"
                ),
                {"ptr"},
                r"\*\s*_ctxgen_priv->ptr\s*=",
            ),
            (
                "subscript",
                (
                    "_async void task(void)\n"
                    "{\n"
                    "    int buffer[4];\n"
                    "    int index = 0;\n"
                    "    buffer[index] = _await tick();\n"
                    "    use(buffer);\n"
                    "}\n"
                ),
                {"buffer", "index"},
                r"_ctxgen_priv->buffer\s*\[\s*_ctxgen_priv->index\s*\]\s*=",
            ),
            (
                "member-chain",
                (
                    "_async void task(void)\n"
                    "{\n"
                    "    struct outer_data outer;\n"
                    "    outer.inner.value = _await tick();\n"
                    "    use(outer);\n"
                    "}\n"
                ),
                {"outer"},
                r"_ctxgen_priv->outer\s*\.\s*inner\s*\.\s*value\s*=",
            ),
        ]
        for name, source, expected_promoted, lhs_pattern in cases:
            with self.subTest(lhs=name):
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, expected_promoted, context=f"{name} LHS is a post-await use")
                self.assertRegex(active_c_text(result.coro_source), lhs_pattern)
                for variable in expected_promoted:
                    self.assert_frame_access(result.coro_source, variable)
                self.assertNotIn("._ctxgen_priv", result.coro_source)
                self.assert_steps_invariants(result, plan)

    def test_await_declaration_initializer_unpromoted_is_placed_after_restore_label(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value = _await tick(1);\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assertEqual(step_receiver(plan.steps[0]), "value")
        self.assert_promoted(plan, set(), context="receiver is only used after resume and never crosses another await")
        self.assert_no_frame_access(raw, "value")
        label = _CASE_RE.findall(cleaned)[0][1]
        label_pos = re.search(rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:", cleaned).start()
        decl_pos = cleaned.index("int value =", label_pos)
        self.assertGreater(decl_pos, label_pos, "unpromoted await declaration must be initialised after the restore label")
        self.assertRegex(cleaned, r"\bint\s+value\s*=")
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_retval_tick"))
        self.assertIn("_coretval_", raw)
        self.assertTrue(has_macro_call(raw, "__ctx_customize_retval_tick"))
        self.assert_steps_invariants(result, plan)

    def test_await_declaration_with_const_unpromoted_uses_direct_initialisation(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    const int value = _await tick();\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "value")
        self.assertRegex(cleaned, r"\bconst\s+int\s+value\s*=", "const receiver must use direct initialisation after resume")
        self.assertNotRegex(cleaned, r"\bconst\s+int\s+value\s*;")
        self.assert_steps_invariants(result, plan)

    def test_await_declaration_receiver_is_promoted_when_it_crosses_another_await(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value = _await tick();\n"
            "    _await tock();\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"value"})
        self.assertEqual(step_receiver(plan.steps[0]), "value")
        self.assertIsNone(step_receiver(plan.steps[1]))
        self.assert_frame_access(result.coro_source, "value")
        cleaned = active_c_text(result.coro_source)
        self.assertNotRegex(cleaned, r"\bint\s+value\b", "promoted receiver must not keep a stack declaration")
        self.assertRegex(cleaned, r"_ctxgen_priv->value\s*=")
        self.assert_steps_invariants(result, plan)

    def test_await_declaration_with_var_frame_and_var_local(self):
        framed = (
            "_async void task(void)\n"
            "{\n"
            "    _var_frame int value = _await tick();\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(framed)
        plan = self.plan(result)
        self.assert_promoted(plan, {"value"})
        self.assertEqual(step_receiver(plan.steps[0]), "value")
        self.assert_frame_access(result.coro_source, "value")
        self.assertRegex(active_c_text(result.coro_source), r"_ctxgen_priv->value\s*=")

        local = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int value = _await tick();\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(local)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertIn("value", plan.liveness_safe_locals)
        self.assert_no_frame_access(result.coro_source, "value")
        self.assertRegex(active_c_text(result.coro_source), r"\bint\s+value\s*=")

    def test_yield_generation(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _yield();\n"
            "    use(1);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assertEqual(step_numbers(plan), [1])
        self.assertEqual(step_kinds(plan), ["yield"])
        self.assertIsNone(step_attr(plan.steps[0], "callee"))
        self.assertIsNone(step_receiver(plan.steps[0]))
        self.assertEqual(step_attr(plan.steps[0], "line"), 3)
        self.assertIn("ctx_coro_wake(co, 0);", cleaned)
        self.assertRegex(cleaned, r"co->step\s*=\s*1\s*;")
        self.assertNotIn("__ctx_customize_", raw)
        self.assertNotIn("ctx_mem_free(co->son", raw)
        self.assertNotIn("ctx_mem_data_free(co->son", raw)
        self.assert_steps_invariants(result, plan)

    def test_step_numbering_and_macro_guards_across_all_forms(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _await first();\n"
            "    _yield();\n"
            "    _await_static(&g_ctx) second(1);\n"
            "    int value = _await third();\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        self.assertEqual(plan.suspension_count, 4)
        self.assertEqual(step_numbers(plan), [1, 2, 3, 4])
        self.assertEqual(step_kinds(plan), ["await", "yield", "await_static", "await"])
        self.assertEqual([step_attr(s, "callee") for s in plan.steps], ["first", None, "second", "third"])
        self.assertEqual([step_attr(s, "line") for s in plan.steps], [3, 4, 5, 6])
        self.assertEqual([step_receiver(s) for s in plan.steps], [None, None, None, "value"])
        self.assert_promoted(plan, set())

        cleaned = active_c_text(raw)
        self.assertRegex(cleaned, r"_co_first\s*\(\s*co\s*,\s*NULL\s*\)\s*;")
        self.assertRegex(cleaned, r"_co_second\s*\(\s*co\s*,\s*&\s*g_ctx\s*,\s*1\s*\)\s*;")
        self.assertRegex(cleaned, r"_co_third\s*\(\s*co\s*,\s*NULL\s*\)\s*;")
        self.assertEqual(len(re.findall(r"ctx_coro_wake\s*\(\s*co\s*,\s*0\s*\)\s*;", cleaned)), 2)

        # Dynamic awaits (first, third) free the child; static await (second) does not; yield never does.
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_no_free_first"))
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_no_free_third"))
        self.assertNotIn("__ctx_customize_no_free_second", raw)
        self.assertNotIn("__ctx_customize_no_free_yield", raw)
        self.assertEqual(raw.count("ctx_mem_data_free(co->son->prv_data);"), 2)
        self.assertEqual(raw.count("ctx_mem_free(co->son);"), 2)
        self.assertEqual(raw.count("co->son = NULL;"), 3)

        # Receiver retval branch and no-receiver custom retval consumption.
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_retval_third"))
        self.assertTrue(has_macro_call(raw, "__ctx_customize_retval_third"))
        self.assertTrue(has_macro_guard(raw, "__ctx_customize_retval_first"))
        self.assertTrue(has_macro_call(raw, "__ctx_customize_retval_first", allow_void_cast=True))
        self.assert_steps_invariants(result, plan)

    def test_await_lhs_and_expression_restrictions(self):
        snippets = [
            "a = b = _await tick();",
            "a += _await tick();",
            "a = _await tick() + 1;",
            "a = 1 + _await tick();",
            "a = (_await tick(), 1);",
            "int x = (int)_await tick();",
            "a = _await tick() ? 1 : 2;",
            "int a = 1, b = _await tick();",
            "int a[2] = _await tick();",
            "a, b = _await tick();",
        ]
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                source = "_async void task(void)\n{\n    " + snippet + "\n    use(a);\n}\n"
                self.assert_error(source, "E3005", line=3)

    def test_invalid_suspension_positions_are_rejected(self):
        snippets = [
            "if (_await tick()) { }",
            "while (_await tick()) { }",
            "do { } while (_await tick());",
            "for (; _await tick(); ) { }",
            "for (int i = _await tick(); ; ) { }",
            "for (; ; i = _await tick()) { }",
            "switch (_await tick()) { default: break; }",
            "if (1) { } else if (_await tick()) { }",
            "return _await tick();",
            "return (int)_await tick();",
            "g(_await tick());",
            "int x = 1 + _await tick();",
            "_await tick() + 1;",
            "_await tick() ? 1 : 2;",
            "_await tick(_await tock());",
            "_await _await tick();",
        ]
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                source = "_async void task(void)\n{\n    " + snippet + "\n}\n"
                self.assert_error(source, "E3005", line=3)

    def test_yield_misuse_is_rejected(self):
        snippets = [
            "_yield(1);",
            "int x = _yield();",
            "_yield;",
            "if (_yield()) { }",
            "_await _yield();",
            "_yield() + 1;",
        ]
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                source = "_async void task(void)\n{\n    " + snippet + "\n}\n"
                self.assert_error(source, "E3005", line=3)

    def test_await_callee_must_be_a_simple_identifier(self):
        snippets = [
            "_await (*fp)(1);",
            "_await obj.fn(1);",
            "_await (tick)(1);",
            "_await ns->fn(1);",
            "_await f;",
            "_await;",
            "_await_static(&obj) (*fp)(1);",
            "_await_static(&obj) f;",
        ]
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                source = "_async void task(void)\n{\n    " + snippet + "\n}\n"
                self.assert_error(source, "E3005", line=3)

    def test_await_static_operands_must_not_contain_suspend_keywords(self):
        snippets = [
            "_await_static(_await next()) tick();",
            "_await_static(&obj) tick(_yield());",
            "_await_static(&obj) tick(_await next());",
            "_yield(_await next());",
            "_await _await_static(&obj) tick();",
        ]
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                source = "_async void task(void)\n{\n    " + snippet + "\n}\n"
                self.assert_error(source, "E3005", line=3)

    def test_suspension_diagnostic_points_at_the_suspend_keyword(self):
        source = "_async void task(void)\n{\n    if (_await tick()) { }\n}\n"
        line, column = position(source, "_await")
        self.assertEqual((line, column), (3, 9))
        error = self.assert_error(source, "E3005", line=3, column=9)
        self.assertEqual(error.diagnostics[0].code, "E3005")


# ---------------------------------------------------------------------------
# Identifier rewriting protections (section 8.1)
# ---------------------------------------------------------------------------

class IdentifierRewritingTests(CoTransTestCase):
    def test_member_names_are_not_rewritten(self):
        source = (
            "_async void task(struct box *box_ptr, int len)\n"
            "{\n"
            "    int total = item.len + box_ptr->len + len;\n"
            "    _await tick();\n"
            "    use(total, box_ptr->len, item.len);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assert_promoted(plan, {"total"})
        self.assert_frame_access(raw, "total")
        self.assertIn("_ctxgen_priv->len", cleaned)
        self.assertIn("_ctxgen_priv->box_ptr->len", cleaned)
        self.assertRegex(cleaned, r"item\.len\s*\+\s*_ctxgen_priv->box_ptr->len\s*\+\s*_ctxgen_priv->len")
        self.assertIn("item.len", cleaned)
        self.assertNotIn("._ctxgen_priv", raw)
        self.assertNotIn("->_ctxgen_priv", raw)
        self.assertNotIn("box_ptr.len", cleaned)

    def test_designated_initializer_field_is_not_rewritten(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int len = 2;\n"
            "    struct pair p = { .len = len };\n"
            "    _await tick();\n"
            "    use(p.len, len);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"len", "p"})
        self.assertRegex(cleaned, r"\.len\s*=\s*_ctxgen_priv->len")
        self.assertIn("_ctxgen_priv->p.len", cleaned)
        self.assertNotIn("._ctxgen_priv", result.coro_source)
        self.assert_frame_access(result.coro_source, "len")
        self.assert_frame_access(result.coro_source, "p")

    def test_struct_tag_and_member_names_are_not_rewritten(self):
        source = (
            "struct tag { int value; };\n"
            "struct box { int tag; };\n"
            "_async void task(void)\n"
            "{\n"
            "    int tag = 2;\n"
            "    struct tag item;\n"
            "    struct box box;\n"
            "    item.value = tag;\n"
            "    box.tag = tag;\n"
            "    _await tick();\n"
            "    use(item.value, box.tag, tag);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"tag", "item", "box"})
        self.assertRegex(result.header_source, r"struct\s+tag\s+item\s*;")
        self.assertRegex(result.header_source, r"struct\s+box\s+box\s*;")
        self.assertIn("_ctxgen_priv->box.tag", cleaned)
        self.assertIn("_ctxgen_priv->item.value", cleaned)
        self.assertRegex(cleaned, r"_ctxgen_priv->item\.value\s*=\s*_ctxgen_priv->tag\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->box\.tag\s*=\s*_ctxgen_priv->tag\s*;")
        self.assertNotIn("._ctxgen_priv", cleaned)
        self.assertNotIn("struct _ctxgen_priv", cleaned)
        self.assert_frame_access(result.coro_source, "tag")
        self.assert_frame_access(result.coro_source, "item")
        self.assert_frame_access(result.coro_source, "box")

    def test_goto_labels_are_not_rewritten_when_a_local_shares_the_name(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int done = 0;\n"
            "    _await tick();\n"
            "    if (done)\n"
            "        goto done;\n"
            "    return;\n"
            "done:\n"
            "    done = 2;\n"
            "    return;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assert_promoted(plan, {"done"}, context="the post-await `if (done)` reads the value produced before the suspension")
        self.assertIn("goto done;", cleaned)
        self.assertRegex(cleaned, r"(?m)^[ \t]*done[ \t]*:[ \t]*")
        self.assertNotIn("goto _ctxgen_priv->done", cleaned)
        self.assertRegex(cleaned, r"_ctxgen_priv->done\s*=\s*2\s*;")
        self.assertRegex(cleaned, r"if\s*\(\s*_ctxgen_priv->done\s*\)")
        self.assert_steps_invariants(result, plan, expect_end_label=True, user_label_count=1)

    def test_cast_type_name_is_not_rewritten(self):
        source = (
            "typedef int myint;\n"
            "_async myint task(void)\n"
            "{\n"
            "    int value = 3;\n"
            "    _await tick();\n"
            "    return (myint)value;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"value"})
        self.assertRegex(cleaned, r"\(\s*myint\s*\)\s*_ctxgen_priv->value")

    def test_sizeof_type_tag_is_not_rewritten(self):
        source = (
            "struct tag { int x; };\n"
            "_async void task(void)\n"
            "{\n"
            "    int tag = 1;\n"
            "    unsigned long size = sizeof(struct tag);\n"
            "    _await tick();\n"
            "    use(size, tag);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"tag", "size"})
        self.assertRegex(cleaned, r"sizeof\s*\(\s*struct\s+tag\s*\)")
        self.assertIn("_ctxgen_priv->tag", cleaned)
        self.assertNotIn("struct _ctxgen_priv", cleaned)

    def test_strings_char_literals_and_comments_are_not_rewritten(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int value = 1;\n"
            '    const char *plain = "value _await _yield";\n'
            '    const wchar_t *wide = L"value";\n'
            '    const char *utf8 = u8"value";\n'
            "    /* comment: value _await */\n"
            "    // another value _await\n"
            "    _await tick();\n"
            "    use(value, plain, wide, utf8);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        self.assert_promoted(plan, {"value", "plain", "wide", "utf8"})
        self.assertIn('"value _await _yield"', raw)
        self.assertIn('L"value"', raw)
        self.assertIn('u8"value"', raw)
        # Comments inside the async body are preserved verbatim and are never
        # rewritten as identifiers.
        callback = callback_body(raw, "task")
        self.assertIn("/* comment: value _await */", raw, "body comments must be preserved verbatim")
        self.assertIn("// another value _await", raw, "body comments must be preserved verbatim")
        self.assertIn("/* comment: value _await */", callback)
        self.assertIn("// another value _await", callback)
        self.assertNotIn("_ctxgen_priv->value _await", raw)
        self.assertNotIn("/* comment: _ctxgen_priv->value", raw)
        self.assertNotIn("// another _ctxgen_priv->value", raw)
        self.assert_frame_access(raw, "value")
        self.assert_frame_access(raw, "plain")
        cleaned = active_c_text(raw)
        # Preserved comments must not leak into active code / keyword analysis.
        self.assertNotIn("value _await", cleaned)
        self.assertNotIn("comment:", cleaned)
        self.assertNotRegex(cleaned, r"\b_await\b")
        self.assertRegex(cleaned, r"use\s*\(\s*_ctxgen_priv->value\s*,\s*_ctxgen_priv->plain\s*,\s*_ctxgen_priv->wide\s*,\s*_ctxgen_priv->utf8\s*\)")

    def test_local_shadowing_global_rewrites_only_uses_after_declaration(self):
        source = (
            "int val = 5;\n"
            "_async void task(void)\n"
            "{\n"
            "    int a = val;\n"
            "    int val = 1;\n"
            "    _await tick();\n"
            "    use(a, val);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"a", "val"})
        self.assert_frame_access(result.coro_source, "a")
        self.assertRegex(cleaned, r"_ctxgen_priv->a\s*=\s*val\s*;")
        self.assertRegex(cleaned, r"use\s*\(\s*_ctxgen_priv->a\s*,\s*_ctxgen_priv->val\s*\)")
        self.assertNotIn("_ctxgen_priv->a = _ctxgen_priv->val", cleaned)
        bare_val = re.findall(r"(?<!->)(?<!\.)\bval\b", cleaned)
        self.assertEqual(len(bare_val), 1, f"the only unrewritten `val` must be the global read before the local declaration: {bare_val}")

    def test_await_arguments_are_rewritten_before_the_suspension(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    int y = 2;\n"
            "    _await tick(x, &y);\n"
            "    use(x, y);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"x", "y"})
        self.assertRegex(
            cleaned,
            r"_co_tick\s*\(\s*co\s*,\s*NULL\s*,\s*_ctxgen_priv->x\s*,\s*&\s*_ctxgen_priv->y\s*\)\s*;",
        )
        self.assert_frame_access(result.coro_source, "x")
        self.assert_frame_access(result.coro_source, "y")

    def test_sizeof_expression_local_is_rewritten(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int len = 4;\n"
            "    unsigned long size = sizeof(len);\n"
            "    _await tick();\n"
            "    use(size, len);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"len", "size"})
        self.assertRegex(cleaned, r"sizeof\s*\(\s*_ctxgen_priv->len\s*\)")
        self.assertNotRegex(cleaned, r"sizeof\s*\(\s*len\s*\)")
        self.assert_frame_access(result.coro_source, "len")
        self.assert_frame_access(result.coro_source, "size")

    def test_member_and_array_base_rewriting(self):
        source = (
            "struct record { int value; };\n"
            "_async void task(void)\n"
            "{\n"
            "    struct record items[2];\n"
            "    int index = 1;\n"
            "    items[index].value = 2;\n"
            "    _await tick();\n"
            "    use(items[index].value, index);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"items", "index"})
        self.assertRegex(
            cleaned,
            r"_ctxgen_priv->items\s*\[\s*_ctxgen_priv->index\s*\]\s*\.\s*value\s*=\s*2\s*;",
        )
        self.assertRegex(
            cleaned,
            r"use\s*\(\s*_ctxgen_priv->items\s*\[\s*_ctxgen_priv->index\s*\]\s*\.\s*value\s*,\s*_ctxgen_priv->index\s*\)",
        )
        self.assertNotIn("._ctxgen_priv", result.coro_source)
        self.assert_frame_access(result.coro_source, "items")
        self.assert_frame_access(result.coro_source, "index")

    def test_parameters_are_rewritten_in_body_and_copied_once(self):
        source = (
            "_async void task(int count)\n"
            "{\n"
            "    count = count + 1;\n"
            "    _await tick(count);\n"
            "    use(count);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        raw = result.coro_source
        cleaned = active_c_text(raw)
        self.assertEqual(plan.parameters, ["count"])
        self.assertRegex(cleaned, r"_ctxgen_priv->count\s*=\s*_ctxgen_priv->count\s*\+\s*1\s*;")
        self.assertRegex(cleaned, r"_co_tick\s*\(\s*co\s*,\s*NULL\s*,\s*_ctxgen_priv->count\s*\)\s*;")
        self.assertRegex(cleaned, r"use\s*\(\s*_ctxgen_priv->count\s*\)\s*;")
        self.assertEqual(raw.count("_ctxgen_priv->count = count;"), 1, "wrapper must copy the parameter into the frame exactly once")
        self.assertRegex(
            cleaned,
            r"struct\s+coro_stu\s*\*\s*_co_task\s*\((?:[^)]|\n)*\bint\s+count\b",
            "the wrapper keeps the user parameter declaration",
        )


# ---------------------------------------------------------------------------
# Promotion decisions and CFG liveness (sections 8.2 and 8.3)
# ---------------------------------------------------------------------------

class PromotionLivenessTests(CoTransTestCase):
    def test_scalar_crossing_await_is_promoted(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    use(x);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"})
        self.assertEqual(frame_field_names(plan), ["x"])
        self.assert_frame_access(result.coro_source, "x")
        self.assertRegex(active_c_text(result.coro_source), r"_ctxgen_priv->x\s*=\s*1\s*;")
        self.assert_steps_invariants(result, plan)

    def test_scalar_used_only_before_await_is_not_promoted(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    use(x);\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set(), context="x is neither live across the await nor address-taken")
        self.assert_no_frame_access(result.coro_source, "x")
        self.assertRegex(active_c_text(result.coro_source), r"\bint\s+x\s*=\s*1\s*;")
        self.assertRegex(active_c_text(result.coro_source), r"use\s*\(\s*x\s*\)\s*;")
        self.assert_steps_invariants(result, plan)

    def test_unused_local_is_not_promoted(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int unused = 1;\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assert_no_frame_access(result.coro_source, "unused")
        self.assertRegex(active_c_text(result.coro_source), r"\bint\s+unused\s*=\s*1\s*;")

    def test_await_receiver_used_before_any_next_await_stays_on_stack(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int state = _await get_state();\n"
            "    if (state) {\n"
            "        use(state);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(step_receiver(plan.steps[0]), "state")
        self.assert_promoted(plan, set(), context="declaration receiver only needs to survive until its immediate uses")
        self.assert_no_frame_access(result.coro_source, "state")
        cleaned = active_c_text(result.coro_source)
        label = _CASE_RE.findall(cleaned)[0][1]
        label_pos = re.search(rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:", cleaned).start()
        self.assertGreater(cleaned.index("int state =", label_pos), label_pos)
        self.assert_steps_invariants(result, plan)

    def test_address_taken_local_is_promoted_conservatively(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int sensor = 0;\n"
            "    _await read_sensor(&sensor);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"sensor"}, context="address passed to a child across a suspension may outlive the stack frame")
        self.assertIn("sensor", plan.address_escaped)
        self.assertEqual(frame_field_names(plan), ["sensor"])
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"_co_read_sensor\s*\(\s*co\s*,\s*NULL\s*,\s*&\s*_ctxgen_priv->sensor\s*\)\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->sensor\s*=\s*0\s*;")
        self.assert_frame_access(result.coro_source, "sensor")
        self.assert_steps_invariants(result, plan)

    def test_address_of_member_and_array_promotes_base(self):
        cases = [
            (
                "member",
                "struct record rec;\n    _await fill(&rec.value);\n",
                {"rec"},
                r"&\s*_ctxgen_priv->rec\s*\.\s*value",
            ),
            (
                "subscript",
                "int array[4];\n    _await fill(&array[2]);\n",
                {"array"},
                r"&\s*_ctxgen_priv->array\s*\[\s*2\s*\]",
            ),
            (
                "array-decay",
                "int buffer[4];\n    _await fill(buffer);\n",
                {"buffer"},
                r"_co_fill\s*\(\s*co\s*,\s*NULL\s*,\s*_ctxgen_priv->buffer\s*\)",
            ),
        ]
        for name, body, expected_promoted, pattern in cases:
            with self.subTest(case=name):
                source = "_async void task(void)\n{\n    " + body + "}\n"
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, expected_promoted)
                cleaned = active_c_text(result.coro_source)
                self.assertRegex(cleaned, pattern)
                for variable in expected_promoted:
                    self.assert_frame_access(result.coro_source, variable)
                    self.assertIn(variable, plan.address_escaped)
                self.assert_steps_invariants(result, plan)

    def test_address_taken_without_suspend_in_lexical_scope_is_not_promoted(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    {\n"
            "        int local = 0;\n"
            "        use(&local);\n"
            "    }\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set(), context="the address-taken local's scope ends before the suspension")
        self.assert_no_frame_access(result.coro_source, "local")
        self.assertRegex(active_c_text(result.coro_source), r"use\s*\(\s*&\s*local\s*\)\s*;")

    def test_pointer_aliasing_before_await_promotes_the_target(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int target = 0;\n"
            "    int *alias = &target;\n"
            "    use(alias);\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertIn("target", promoted_locals(plan), "taking &target with a suspension in scope must promote target")
        self.assertIn("target", plan.address_escaped)
        self.assertRegex(active_c_text(result.coro_source), r"&\s*_ctxgen_priv->target")
        self.assert_steps_invariants(result, plan)

    def test_loop_back_edge_read_keeps_value_live_across_await(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    int x = 0;\n"
            "    while (flag) {\n"
            "        use(x);\n"
            "        x = 1;\n"
            "        _await tick();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"}, context="the next iteration reads x before reassigning it")
        self.assert_frame_access(result.coro_source, "x")
        self.assert_steps_invariants(result, plan)

    def test_loop_pure_assignment_before_await_is_not_live_across(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    int x = 0;\n"
            "    while (flag) {\n"
            "        x = 1;\n"
            "        _await tick();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set(), context="simple-local assignment LHS is a definition; x is dead after the await")
        self.assert_no_frame_access(result.coro_source, "x")
        self.assert_steps_invariants(result, plan)

    def test_loop_increment_keeps_old_value_live_across_await(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    int x = 0;\n"
            "    while (flag) {\n"
            "        x++;\n"
            "        _await tick();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"}, context="x++ reads the value produced in the previous iteration")
        self.assert_frame_access(result.coro_source, "x")
        self.assert_steps_invariants(result, plan)

    def test_do_while_condition_after_await_keeps_value_live(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 0;\n"
            "    do {\n"
            "        x = x + 1;\n"
            "        _await tick();\n"
            "    } while (x < 3);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"})
        self.assert_frame_access(result.coro_source, "x")
        self.assert_steps_invariants(result, plan)

    def test_if_else_merge_keeps_value_live(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    int x = 0;\n"
            "    if (flag) {\n"
            "        x = 1;\n"
            "    } else {\n"
            "        x = 2;\n"
            "    }\n"
            "    _await tick();\n"
            "    use(x);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"})
        self.assert_frame_access(result.coro_source, "x")
        self.assert_steps_invariants(result, plan)

    def test_for_init_variables_are_promoted_when_the_loop_has_a_suspension(self):
        # C99: for-init variables are in scope only inside the for statement, so
        # they are used inside the loop; `total` is declared outside and read
        # after the loop.
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int total = 0;\n"
            "    for (int i = 0, j = 0; i < 2; i++) {\n"
            "        total += j;\n"
            "        j++;\n"
            "        _await tick();\n"
            "    }\n"
            "    use(total);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(
            plan,
            {"total", "i", "j"},
            context="all for-init auto variables must enter the frame when the loop suspends; total is live across the loop back edge",
        )
        self.assertEqual(frame_field_names(plan), ["total", "i", "j"])
        cleaned = active_c_text(result.coro_source)
        self.assertNotRegex(cleaned, r"\bint\s+i\b")
        self.assertNotRegex(cleaned, r"\bint\s+j\b")
        self.assertRegex(cleaned, r"for\s*\(\s*_ctxgen_priv->i\s*=\s*0\s*,\s*_ctxgen_priv->j\s*=\s*0\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->total\s*\+=\s*_ctxgen_priv->j\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->j\s*\+\+\s*;")
        self.assertRegex(cleaned, r"use\s*\(\s*_ctxgen_priv->total\s*\)\s*;")
        for variable in ("total", "i", "j"):
            self.assert_frame_access(result.coro_source, variable)
        self.assert_steps_invariants(result, plan)

    def test_var_frame_for_init_forces_promotion_without_suspension(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    for (_var_frame int i = 0; i < 2; i++) {\n"
            "        use(i);\n"
            "    }\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"i"})
        cleaned = active_c_text(result.coro_source)
        self.assertNotRegex(cleaned, r"\bint\s+i\b")
        # The initializer may be rewritten as `_ctxgen_priv->i = 0` or omitted;
        # both keep the condition/iteration in frame access form.
        self.assertRegex(cleaned, r"for\s*\(\s*(?:_ctxgen_priv->i\s*=\s*0\s*)?;\s*_ctxgen_priv->i\s*<\s*2\s*;")
        self.assert_frame_access(result.coro_source, "i")
        self.assert_steps_invariants(result, plan)

    def test_for_init_declaration_is_kept_when_no_suspension_in_scope(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    for (int i = 0; i < 2; i++) {\n"
            "        use(i);\n"
            "    }\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set(), context="the for statement's own scope contains no suspension")
        self.assert_no_frame_access(result.coro_source, "i")
        self.assertRegex(active_c_text(result.coro_source), r"for\s*\(\s*int\s+i\s*=\s*0\s*;")
        self.assert_steps_invariants(result, plan)

    def test_loop_await_declaration_receiver_is_not_promoted(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    while (flag) {\n"
            "        int state = _await get_state();\n"
            "        if (state) {\n"
            "            use(state);\n"
            "            _await blink();\n"
            "        }\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(
            plan,
            set(),
            context="each iteration re-declares and re-initialises state before reading it",
        )
        self.assertEqual([step_receiver(step) for step in plan.steps], ["state", None])
        self.assert_no_frame_access(result.coro_source, "state")
        cleaned = active_c_text(result.coro_source)
        labels = [label for _, label in _CASE_RE.findall(cleaned)]
        self.assertEqual(len(labels), 2)
        self.assertRegex(cleaned, r"\bint\s+state\s*=")
        self.assert_steps_invariants(result, plan)

    def test_switch_suspension_path_keeps_value_live(self):
        source = (
            "_async void task(int mode)\n"
            "{\n"
            "    int x = 0;\n"
            "    switch (mode) {\n"
            "    case 0:\n"
            "        x = 1;\n"
            "        _await tick();\n"
            "        break;\n"
            "    default:\n"
            "        x = 2;\n"
            "        break;\n"
            "    }\n"
            "    use(x);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"}, context="after the switch case resumes it breaks out and reads x")
        self.assert_frame_access(result.coro_source, "x")
        self.assert_steps_invariants(result, plan)

    def test_parameters_always_enter_the_frame_even_without_any_await(self):
        source = (
            "_async void task(int p)\n"
            "{\n"
            "    use(p);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(frame_field_names(plan), ["p"])
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"_ctxgen_priv->p")
        self.assertRegex(cleaned, r"_ctxgen_priv->p\s*=\s*p\s*;")
        self.assertNotRegex(cleaned, r"switch\s*\(\s*co->step\s*\)")
        self.assert_steps_invariants(result, plan)

    def test_multiple_functions_have_independent_liveness(self):
        source = (
            "_async void promoted(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    use(x);\n"
            "}\n"
            "\n"
            "_async void unpromoted(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    use(x);\n"
            "    _await tock();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        promoted_plan = self.plan(result, "promoted")
        unpromoted_plan = self.plan(result, "unpromoted")
        self.assert_promoted(promoted_plan, {"x"})
        self.assert_promoted(unpromoted_plan, set())
        self.assertEqual(frame_field_names(promoted_plan), ["x"])
        self.assertEqual(frame_field_names(unpromoted_plan), [])


# ---------------------------------------------------------------------------
# _var_local validation and _var_frame (sections 8.2 and 8.4)
# ---------------------------------------------------------------------------

class VarLocalTests(CoTransTestCase):
    def test_mutex_style_flag_pattern_is_safe(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local uint8_t flag;\n"
            "    while (1) {\n"
            "        flag = _await take();\n"
            "        if (!flag) {\n"
            "            break;\n"
            "        }\n"
            "        _await give();\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertIn("flag", plan.liveness_safe_locals)
        self.assertEqual([step_receiver(step) for step in plan.steps], ["flag", None])
        self.assert_no_frame_access(result.coro_source, "flag")
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"uint8_t\s+flag\s*;")
        self.assertNotIn("_var_local", cleaned)
        self.assertNotIn("_var_frame", cleaned)
        self.assert_steps_invariants(result, plan)

    def test_declaration_receiver_var_local_is_safe(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int state = _await tick();\n"
            "    use(state);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertIn("state", plan.liveness_safe_locals)
        self.assert_no_frame_access(result.coro_source, "state")
        cleaned = active_c_text(result.coro_source)
        label = _CASE_RE.findall(cleaned)[0][1]
        label_pos = re.search(rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:", cleaned).start()
        self.assertGreater(cleaned.index("int state =", label_pos), label_pos)
        self.assertNotIn("_var_local", cleaned)

    def test_assignment_receiver_var_local_is_safe(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int state;\n"
            "    state = _await tick();\n"
            "    use(state);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertIn("state", plan.liveness_safe_locals)
        self.assertEqual(step_receiver(plan.steps[0]), "state")
        self.assert_no_frame_access(result.coro_source, "state")
        self.assertNotIn("_var_local", active_c_text(result.coro_source))

    def test_var_local_value_live_across_await_is_rejected(self):
        cases = [
            "_async void task(void)\n{\n    _var_local int x = 1;\n    _await tick();\n    use(x);\n}\n",
            "_async void task(void)\n{\n    _var_local int x;\n    x = 1;\n    _await tick();\n    use(x);\n}\n",
            "_async void task(void)\n{\n    _var_local int x = 1;\n    _await tick();\n    x + 1;\n}\n",
        ]
        for source in cases:
            with self.subTest(source=source.splitlines()[2].strip()):
                self.assert_error(source, "E3007")

    def test_var_local_loop_back_edge_and_cfg_paths_are_rejected(self):
        cases = [
            (
                "loop-read-before-assign",
                "_async void task(int flag)\n{\n    _var_local int x = 0;\n    while (flag) {\n        use(x);\n        x = 1;\n        _await tick();\n    }\n}\n",
            ),
            (
                "loop-condition",
                "_async void task(void)\n{\n    _var_local int i = 0;\n    while (i < 2) {\n        _await tick();\n        i++;\n    }\n}\n",
            ),
            (
                "goto-back-edge",
                "_async void task(int flag)\n{\n    _var_local int x = 1;\nretry:\n    _await tick();\n    use(x);\n    if (flag)\n        goto retry;\n}\n",
            ),
            (
                "switch-merge",
                "_async void task(int mode)\n{\n    _var_local int x = 1;\n    switch (mode) {\n    case 0:\n        _await tick();\n        break;\n    default:\n        break;\n    }\n    use(x);\n}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                self.assert_error(source, "E3007")

    def test_var_local_address_escape_is_rejected(self):
        cases = [
            (
                "address-in-await-arg",
                "_async void task(void)\n{\n    _var_local int x = 0;\n    _await fill(&x);\n    use(x);\n}\n",
            ),
            (
                "array-decay",
                "_async void task(void)\n{\n    _var_local int buffer[4];\n    _await fill(buffer);\n    use(buffer);\n}\n",
            ),
            (
                "address-of-member",
                "_async void task(void)\n{\n    _var_local struct record rec;\n    int *p = &rec.value;\n    _await tick();\n    use(p);\n}\n",
            ),
            (
                "address-stored-before-await",
                "_async void task(void)\n{\n    _var_local int x = 1;\n    int *p = &x;\n    use(p);\n    _await tick();\n}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                self.assert_error(source, "E3007")

    def test_var_local_lhs_base_used_after_resume_is_rejected(self):
        cases = [
            (
                "member-lhs",
                "_async void task(void)\n{\n    _var_local struct record rec;\n    rec.value = _await tick();\n}\n",
            ),
            (
                "subscript-lhs",
                "_async void task(void)\n{\n    _var_local int buffer[4];\n    int index = 0;\n    buffer[index] = _await tick();\n}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                self.assert_error(source, "E3007")

    def test_var_local_never_live_after_await_is_safe(self):
        cases = [
            (
                "assigned-before-dead-after",
                "_async void task(void)\n{\n    _var_local int x = 1;\n    _await tick();\n}\n",
                "x",
            ),
            (
                "inner-scope-before-outer-await",
                "_async void task(void)\n{\n    {\n        _var_local int x = 1;\n        use(x);\n    }\n    _await tick();\n}\n",
                "x",
            ),
            (
                "no-suspension-at-all",
                "_async void task(void)\n{\n    _var_local int x = 1;\n    use(x);\n}\n",
                "x",
            ),
            (
                "unused-array-no-decay-event",
                "_async void task(void)\n{\n    _var_local int buffer[4];\n    _await tick();\n}\n",
                "buffer",
            ),
        ]
        for name, source, variable in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, set())
                self.assert_no_frame_access(result.coro_source, variable)
                self.assertIn(variable, plan.liveness_safe_locals)
                self.assertNotIn("_var_local", active_c_text(result.coro_source))

    def test_liveness_safe_locals_lists_only_safe_var_locals(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int safe = _await tick();\n"
            "    use(safe);\n"
            "    int auto_state = _await tock();\n"
            "    use(auto_state);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertIn("safe", plan.liveness_safe_locals)
        self.assertNotIn("auto_state", plan.liveness_safe_locals)
        self.assert_no_frame_access(result.coro_source, "safe")
        self.assert_no_frame_access(result.coro_source, "auto_state")
        self.assertEqual([step_receiver(step) for step in plan.steps], ["safe", "auto_state"])
        self.assert_steps_invariants(result, plan)

    def test_var_frame_forces_promotion_even_without_await(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _var_frame int forced = 1;\n"
            "    _var_frame int buffer[4];\n"
            "    use(forced, buffer);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"forced", "buffer"})
        self.assertEqual(frame_field_names(plan), ["forced", "buffer"])
        self.assertRegex(frame_field_texts(plan)[0], r"\bint\s+forced$")
        self.assertRegex(frame_field_texts(plan)[1], r"\bint\s+buffer\s*\[\s*4\s*\]$")
        self.assert_frame_access(result.coro_source, "forced")
        self.assert_frame_access(result.coro_source, "buffer")
        self.assertNotIn("_var_frame", active_c_text(result.coro_source))
        self.assertEqual(plan.suspension_count, 0)


# ---------------------------------------------------------------------------
# Name/symbol conflicts and reserved identifiers (sections 4 and 8.1)
# ---------------------------------------------------------------------------

class NameConflictTests(CoTransTestCase):
    def test_duplicate_async_function_names_are_rejected(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
            "\n"
            "_async void task(void)\n"
            "{\n"
            "    _await tock();\n"
            "}\n"
        )
        self.assert_error(source, "E3008", line=6)

    def test_generated_symbol_conflicts_with_source_identifiers(self):
        for symbol in ("_co_foo", "_cocb_foo", "_coval_foo"):
            with self.subTest(symbol=symbol):
                source = (
                    f"int {symbol};\n"
                    "_async void foo(void)\n"
                    "{\n"
                    "    _await tick();\n"
                    "}\n"
                )
                error = self.assert_error(source, "E3008")
                matching = [diag for diag in error.diagnostics if diag.code == "E3008"]
                self.assertTrue(any(diag.line in {1, 2} for diag in matching))
        for declaration in ("void _co_foo(void);\n", "void _cocb_foo(void);\n", "void _coval_foo(void);\n"):
            with self.subTest(declaration=declaration.strip()):
                source = declaration + "_async void foo(void)\n{\n    _await tick();\n}\n"
                self.assert_error(source, "E3008")

    def test_generated_symbol_conflicts_with_another_async_function_name(self):
        source = (
            "_async void _co_foo(void)\n"
            "{\n"
            "    _await tick();\n"
            "}\n"
            "\n"
            "_async void foo(void)\n"
            "{\n"
            "    _await tock();\n"
            "}\n"
        )
        self.assert_error(source, "E3008")

    def test_core_val_identifier_used_by_user_is_rejected(self):
        param_source = "_async void task(int _coretval_)\n{\n    use(_coretval_);\n}\n"
        self.assert_error(param_source, "E3008", line=1)
        local_source = "_async void task(void)\n{\n    int _coretval_ = 0;\n    use(_coretval_);\n}\n"
        self.assert_error(local_source, "E3008", line=3)

    def test_reserved_ctxgen_prefix_is_rejected(self):
        cases = [
            ("local", "_async void task(void)\n{\n    int _ctxgen_counter = 1;\n    use(_ctxgen_counter);\n}\n"),
            ("parameter", "_async void task(int _ctxgen_p)\n{\n    use(_ctxgen_p);\n}\n"),
            ("global", "int _ctxgen_global;\n_async void task(void)\n{\n    _await tick();\n}\n"),
            (
                "user-label",
                "_async void task(void)\n{\n    _await tick();\n_colabel_like:\n    return;\n}\n".replace("_colabel_like", "_ctxgen_user_label"),
            ),
            (
                "goto-reserved",
                "_async void task(void)\n{\n    goto _ctxgen_label_task_1;\n    _await tick();\n_ctxgen_label_task_1:\n    return;\n}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                self.assert_error(source, "E3008")
        # Only the reserved *prefix* is forbidden; a mere substring is fine.
        allowed = (
            "_async void task(void)\n"
            "{\n"
            "    int my_ctxgen_value = 1;\n"
            "    use(my_ctxgen_value);\n"
            "}\n"
        )
        self.assert_ok(allowed)

    def test_colabel_user_label_is_not_reserved(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    _await tick();\n"
            "    goto _colabel_1;\n"
            "_colabel_1:\n"
            "    return;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertNotIn("_colabel_1", frame_field_names(plan))
        cleaned = active_c_text(result.coro_source)
        self.assertIn("goto _colabel_1;", cleaned)
        self.assertRegex(cleaned, r"(?m)^[ \t]*_colabel_1[ \t]*:[ \t]*")
        self.assert_steps_invariants(result, plan, expect_end_label=True, user_label_count=1)

    def test_co_and_father_user_identifiers_are_supported(self):
        cases = [
            (
                "parameters",
                "_async void task(int co, int father)\n{\n    _await tick(co);\n    use(father, co);\n}\n",
            ),
            (
                "locals",
                "_async void task(void)\n{\n    int co = 1;\n    int father = 2;\n    _await tick(co, father);\n    use(co, father);\n}\n",
            ),
            (
                "globals",
                "int co = 1;\nint father = 2;\n_async void task(void)\n{\n    _await tick(co, father);\n    use(co, father);\n}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assertEqual(plan.suspension_count, 1)
                self.assert_steps_invariants(result, plan)
        # Parameter case: user identifiers stay user identifiers and live in the
        # frame; the generated template-parameter names are an implementation
        # detail (the translator may pick any fresh names), so they are not bound.
        result = self.assert_ok(cases[0][1])
        plan = self.plan(result)
        self.assertEqual(frame_field_names(plan), ["co", "father"])
        raw = result.coro_source
        self.assertEqual(raw.count("_ctxgen_priv->co = co;"), 1)
        self.assertEqual(raw.count("_ctxgen_priv->father = father;"), 1)
        self.assertRegex(
            active_c_text(raw),
            r"_co_tick\s*\(\s*[A-Za-z_]\w*\s*,\s*NULL\s*,\s*_ctxgen_priv->co\s*\)\s*;",
            "the child-object argument may use any fresh name, but the user argument must be the frame field",
        )


# ---------------------------------------------------------------------------
# Observable post-generation/self-check invariants (section 10)
# ---------------------------------------------------------------------------

class SelfCheckObservableTests(CoTransTestCase):
    def test_generated_code_has_no_active_async_or_var_keywords(self):
        source = (
            "_async void task(int arg)\n"
            "{\n"
            "    _var_frame int framed = 1;\n"
            "    _await_static(&g_ctx) second(arg);\n"
            "    _yield();\n"
            "    _var_local int local_state = _await first();\n"
            "    use(local_state, framed);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"framed"})
        self.assertEqual(step_kinds(plan), ["await_static", "yield", "await"])
        self.assertEqual(step_receiver(plan.steps[2]), "local_state")
        for label, text in (("coro", result.coro_source), ("header", result.header_source)):
            code = active_c_text(text)
            for token in _ASYNC_TOKENS:
                with self.subTest(stream=label, token=token):
                    self.assertNotRegex(code, rf"\b{re.escape(token)}\b", f"active {token} leaked into generated {label}")
        self.assert_steps_invariants(result, plan)

    def test_step_case_and_label_bijection_for_all_forms(self):
        source = (
            "_async void task(int flag)\n"
            "{\n"
            "    _await first();\n"
            "    if (flag) {\n"
            "        _await second();\n"
            "    }\n"
            "    _yield();\n"
            "    int value = _await_static(&g_ctx) third();\n"
            "    use(value);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 4)
        self.assertEqual(step_kinds(plan), ["await", "await", "yield", "await_static"])
        self.assert_steps_invariants(result, plan)
        self.assertRegex(active_c_text(result.coro_source), r"switch\s*\(\s*co->step\s*\)")

    def test_zero_suspension_function_has_no_switch_labels_or_step_assignments(self):
        source = (
            "_async void task(int arg)\n"
            "{\n"
            "    int local = arg + 1;\n"
            "    use(local);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 0)
        self.assertEqual(plan.steps, [])
        cleaned = active_c_text(result.coro_source)
        self.assertNotRegex(cleaned, r"switch\s*\(\s*co->step\s*\)")
        self.assertNotRegex(cleaned, r"co->step\s*=\s*[1-9]")
        labels, violations = label_followed_by(result.coro_source)
        self.assertEqual(labels, [], "a function without suspensions or user labels must not generate any label")
        self.assertEqual(violations, [])
        self.assert_steps_invariants(result, plan)

    def test_promoted_local_is_not_redeclared_in_implementation(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    use(x);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, {"x"})
        self.assertRegex(result.header_source, r"\bint\s+x\s*;")
        self.assertNotRegex(cleaned, r"\bint\s+x\b", "promoted local must no longer be declared in the implementation")
        self.assertRegex(cleaned, r"_ctxgen_priv->x\s*=\s*1\s*;")
        self.assertRegex(cleaned, r"use\s*\(\s*_ctxgen_priv->x\s*\)\s*;")
        self.assert_frame_access(result.coro_source, "x")
        self.assert_steps_invariants(result, plan)

    def test_unpromoted_declarations_stay_in_their_original_blocks(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int before = 1;\n"
            "    use(before);\n"
            "    _await tick();\n"
            "    int after = _await tock();\n"
            "    use(after);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        cleaned = active_c_text(result.coro_source)
        self.assert_promoted(plan, set())
        self.assertEqual([step_receiver(step) for step in plan.steps], [None, "after"])
        self.assertLess(cleaned.index("int before = 1;"), cleaned.index("co->step = 1;"))
        labels = [label for _, label in _CASE_RE.findall(cleaned)]
        self.assertEqual(len(labels), 2)
        second_label_pos = re.search(rf"(?m)^[ \t]*{re.escape(labels[1])}[ \t]*:", cleaned).start()
        self.assertGreater(cleaned.index("int after =", second_label_pos), second_label_pos)
        self.assert_no_frame_access(result.coro_source, "before")
        self.assert_no_frame_access(result.coro_source, "after")
        self.assert_steps_invariants(result, plan)

    def test_line_directives_are_valid_escaped_and_only_emitted_with_line(self):
        source = (
            "_async int task(int value)\n"
            "{\n"
            "    int tmp = value + 1;\n"
            "    _await tick();\n"
            "    return tmp;\n"
            "}\n"
        )
        result = self.assert_ok(source, "src/demo.c", enable_line=True)
        directives = _LINE_DIRECTIVE_RE.findall(result.coro_source)
        self.assertTrue(directives, "enable_line=True must emit at least one #line directive in the implementation")
        for number_text, filename in directives:
            number = int(number_text)
            self.assertGreater(number, 0, "#line numbers must be > 0")
            self.assertLessEqual(number, 6, "#line numbers must refer to source lines")
            self.assertEqual(filename, "demo.c", "#line must use the escaped source basename")
        self.assertTrue({int(number) for number, _ in directives} & {3, 4, 5}, "no directive refers to user source lines")
        self.assertNotIn("#line", result.header_source)

        plain = self.assert_ok(source, "src/demo.c")
        self.assertNotIn("#line", plain.coro_source)

    def test_restore_labels_are_legal_in_tail_positions(self):
        cases = [
            (
                "while-last",
                "_async void task(void)\n{\n    while (1) {\n        _await tick();\n    }\n}\n",
            ),
            (
                "for-last",
                "_async void task(void)\n{\n    for (;;) {\n        _await tick();\n    }\n}\n",
            ),
            (
                "do-while-last",
                "_async void task(void)\n{\n    do {\n        _await tick();\n    } while (0);\n}\n",
            ),
            (
                "if-last",
                "_async void task(int flag)\n{\n    if (flag) {\n        _await tick();\n    }\n}\n",
            ),
            (
                "else-last",
                "_async void task(int flag)\n{\n    if (flag) {\n        use(0);\n    } else {\n        _await tick();\n    }\n}\n",
            ),
            (
                "if-else-last",
                "_async void task(int flag)\n{\n    if (flag) {\n        _await tick();\n    } else {\n        _await tock();\n    }\n}\n",
            ),
            (
                "nested-block-last",
                "_async void task(void)\n{\n    {\n        _await tick();\n    }\n}\n",
            ),
            (
                "switch-default-last",
                "_async void task(int mode)\n{\n    switch (mode) {\n    case 1:\n        _await tick();\n        break;\n    default:\n        _await tock();\n    }\n}\n",
            ),
            (
                "await-before-next-case",
                "_async void task(int mode)\n{\n    switch (mode) {\n    case 1:\n        _await tick();\n    case 2:\n        break;\n    default:\n        break;\n    }\n}\n",
            ),
            (
                "braceless-if-last",
                "_async void task(int flag)\n{\n    if (flag)\n        _await tick();\n}\n",
            ),
            (
                "braceless-if-else-last",
                "_async void task(int flag)\n{\n    if (flag)\n        _await tick();\n    else\n        _await tock();\n}\n",
            ),
            (
                "function-body-last",
                "_async void task(void)\n{\n    _await tick();\n}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                plan = self.plan(result)
                # No user labels exist in these functions, so every label found is
                # generated; the helper rejects '}', 'case', 'default', 'else' and
                # declarations directly after any label.
                self.assert_steps_invariants(result, plan)
                self.assert_label_statements(result.coro_source)

    def test_restore_labels_are_legal_in_tail_positions_with_line_option(self):
        cases = [
            "_async void task(void)\n{\n    while (1) {\n        _await tick();\n    }\n}\n",
            "_async void task(int flag)\n{\n    if (flag) {\n        _await tick();\n    }\n}\n",
            "_async void task(int mode)\n{\n    switch (mode) {\n    case 1:\n        _await tick();\n    case 2:\n        break;\n    }\n}\n",
        ]
        for source in cases:
            with self.subTest(source=source.splitlines()[3].strip()):
                result = self.assert_ok(source, "lined.c", enable_line=True)
                plan = self.plan(result)
                self.assert_steps_invariants(result, plan)
                self.assert_label_statements(result.coro_source)


# ---------------------------------------------------------------------------
# Regression tests from the independent security review (task-7)
# ---------------------------------------------------------------------------

class ReviewRegressionTests(CoTransTestCase):
    """Regressions for the four findings fixed under task-7.

    A) postfix ++/-- followed by a binary operator (or glued ``i+++j``) used to
       be rejected with E3004; malformed ``i++ j`` must still be rejected.
    B) ``_ctxgen_priv`` appearing only in comments/strings used to suppress the
       ``(void)_ctxgen_priv;`` cast in a void callback, making the self-check
       fail with E4001 and the generated C warn under -Werror.
    C) generated-symbol conflict detection used to reject struct member names
       and locals of unrelated normal functions (and to reject legitimate
       ``_co_f(...)`` calls / ``struct _coval_f`` type references); real
       declarations/definitions of generated symbols must still be rejected.
    D) ``offsetof(struct S, x)`` / ``__builtin_offsetof`` member designators
       were rewritten to ``_ctxgen_priv->x`` when a promoted local was also
       named ``x``.
    """

    def test_postfix_increment_and_decrement_expressions_are_accepted(self):
        source = (
            "_async int f(int i, int j)\n"
            "{\n"
            "    int r = i++ + 1;\n"
            "    r = i++ - 1;\n"
            "    r = i++ * 2;\n"
            "    r = i++ & 3;\n"
            "    r = i+++j;\n"
            "    r = ++i + 1;\n"
            "    r = i + ++j;\n"
            "    r = i-- - 1;\n"
            "    _await k();\n"
            "    return r;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.suspension_count, 1)
        self.assertEqual(step_kinds(plan), ["await"])
        self.assertEqual(step_attr(plan.steps[0], "callee"), "k")
        self.assert_promoted(plan, {"r"})
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"_ctxgen_priv->r\s*=\s*_ctxgen_priv->i\+\+\s*\+\s*1\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->r\s*=\s*_ctxgen_priv->i\+\+\s*-\s*1\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->r\s*=\s*_ctxgen_priv->i\+\+\s*\*\s*2\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->r\s*=\s*_ctxgen_priv->i\+\+\s*&\s*3\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->r\s*=\s*_ctxgen_priv->i\+\+\s*\+\s*_ctxgen_priv->j\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->r\s*=\s*\+\+_ctxgen_priv->i\s*\+\s*1\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->r\s*=\s*_ctxgen_priv->i\s*\+\s*\+\+_ctxgen_priv->j\s*;")
        self.assertRegex(cleaned, r"_ctxgen_priv->r\s*=\s*_ctxgen_priv->i--\s*-\s*1\s*;")
        self.assert_steps_invariants(result, plan, expect_end_label=True)

    def test_postfix_operator_followed_by_identifier_is_still_rejected(self):
        for statement in ("i++ j;", "i-- j;"):
            with self.subTest(statement=statement):
                source = "_async void f(void)\n{\n    int i = 0;\n    " + statement + "\n}\n"
                self.assert_error(source, "E3004", line=4)

    def test_ctxgen_priv_only_in_comments_or_strings_keeps_void_cast(self):
        cases = [
            (
                "block-comment",
                "_async void f(void)\n{\n    /* _ctxgen_priv */\n    _await tick();\n}\n",
                "/* _ctxgen_priv */",
            ),
            (
                "line-comment",
                "_async void f(void)\n{\n    // _ctxgen_priv\n    _await tick();\n}\n",
                "// _ctxgen_priv",
            ),
            (
                "string-literal",
                '_async void f(void)\n{\n    "_ctxgen_priv";\n    _await tick();\n}\n',
                '"_ctxgen_priv"',
            ),
        ]
        for name, source, needle in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assertEqual(plan.suspension_count, 1)
                self.assertEqual(step_attr(plan.steps[0], "callee"), "tick")
                body = callback_body(result.coro_source, "f")
                self.assertIn(
                    "(void)_ctxgen_priv;",
                    body,
                    "void callback with no real frame use must still cast the frame pointer",
                )
                self.assertNotIn("_ctxgen_priv->", body, "comments/strings must not count as frame accesses")
                self.assertIn(
                    needle,
                    result.coro_source,
                    "body comments and string literals must be preserved verbatim",
                )
                self.assertIn(needle, body, "callback body should retain the comment/string verbatim")
                self.assert_steps_invariants(result, plan)

    def test_generated_symbol_conflicts_allow_members_other_locals_calls_and_type_refs(self):
        cases = [
            (
                "struct-member",
                "struct S { int _co_f; };\n_async void f(void)\n{\n    _await tick();\n}\n",
            ),
            (
                "local-in-other-function",
                "void g(void)\n{\n    int _co_f = 0;\n    use(_co_f);\n}\n_async void f(void)\n{\n    _await tick();\n}\n",
            ),
            (
                "call-generated-wrapper",
                "void starter(void)\n{\n    _co_f(NULL, NULL);\n}\n_async void f(void)\n{\n    _await tick();\n}\n",
            ),
            (
                "type-reference",
                "struct _coval_f *coval_ptr;\n_async void f(void)\n{\n    _await tick();\n}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                self.assertEqual(self.plan(result).suspension_count, 1)

    def test_generated_symbol_conflicts_still_reject_declarations_and_tags(self):
        cases = [
            ("global-variable", "int _co_f;\n_async void f(void)\n{\n    _await tick();\n}\n"),
            ("multi-declarator-global", "int a, _co_f;\n_async void f(void)\n{\n    _await tick();\n}\n"),
            ("function-prototype", "void _co_f(void);\n_async void f(void)\n{\n    _await tick();\n}\n"),
            (
                "local-in-async",
                "_async void f(void)\n{\n    int _co_f = 0;\n    _await tick();\n}\n",
            ),
            (
                "parameter-in-async",
                "_async void f(int _co_f)\n{\n    _await tick();\n}\n",
            ),
            ("tag-definition", "struct _coval_f { int a; };\n_async void f(void)\n{\n    _await tick();\n}\n"),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                self.assert_error(source, "E3008")

    def test_offsetof_member_designators_are_not_rewritten(self):
        source = (
            "struct S { int x; };\n"
            "_async void f(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    use(x, offsetof(struct S, x), __builtin_offsetof(struct S, x));\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"})
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(
            cleaned,
            r"use\s*\(\s*_ctxgen_priv->x\s*,\s*offsetof\s*\(\s*struct\s+S\s*,\s*x\s*\)\s*,\s*"
            r"__builtin_offsetof\s*\(\s*struct\s+S\s*,\s*x\s*\)\s*\)\s*;",
            "only the expression occurrences of x may be rewritten; offsetof member designators must stay verbatim",
        )
        # The substring check catches both offsetof and __builtin_offsetof forms.
        self.assertNotIn("offsetof(struct S, _ctxgen_priv->x)", result.coro_source)
        self.assertIn("_ctxgen_priv->x", cleaned)
        self.assert_steps_invariants(result, plan)


# ---------------------------------------------------------------------------
# Regression tests from the independent security audit, P0/P1 findings (task-9)
# ---------------------------------------------------------------------------

class SecurityAuditRegressionTests(CoTransTestCase):
    """Regressions for report.md P0-1, P1-2 and P1-3.

    P0-2 / P1-1 macro-boundary regressions live in
    ``MacroSafetyRegressionTests`` below.

    * P0-1: with a file-local ``typedef int T;`` the forms ``T (x) = 1;``,
      ``T (x); x = 1;``, ``T (x), y;`` and ``T *(*p);`` are unsupported
      parenthesized declarators and must be rejected with E3004 instead of
      being parsed as expressions (which leaks variables out of the symbol
      table).  Unknown (header) typedef fallbacks ``T (x) = 1;``, ``T *(*p);``
      and ``foo() = 1;`` are rejected too.  Ordinary calls ``use(x);`` /
      ``f(x);`` and ordinary lvalues ``(x) = 1;`` / ``a[i] = 1;`` / ``*p = 1;``
      stay accepted.
    * P1-2: a ``static`` async function whose parameter has the same name as the
      function must keep a reference to the static function from an unshadowed
      scope.  The implementation moves ``(void)<fn>;`` to the top of the
      callback (whose object parameter is not named ``fn``), keeps the wrapper
      free of the shadowed cast, and the callback uses the frame copy of the
      parameter.  This is what allows strict ``-Werror`` builds without
      ``-Wunused-function``.
    * P1-3: preprocessor ``#define``/``#undef`` operations on generated
      ``_co_<f>``/``_cocb_<f>``/``_coval_<f>`` symbol names are rejected with
      E3008; includes, string literals, conditional probes, names of symbols not
      generated in this file and ordinary macros are not false positives.
    """

    def test_typedef_parenthesized_declarators_are_rejected_with_e3004(self):
        cases = [
            (
                "int-typedef-init",
                "typedef int T;\n",
                "    T (x) = 1;\n    _await delay_ticks(1);\n    return x + 1;\n",
            ),
            (
                "int-typedef-noinit",
                "typedef int T;\n",
                "    T (x);\n    x = 1;\n    _await delay_ticks(1);\n    return x + 1;\n",
            ),
            (
                "int-typedef-multi",
                "typedef int T;\n",
                "    T (x), y;\n    _await delay_ticks(1);\n    return x + y;\n",
            ),
            (
                "int-typedef-pointer-parenthesized",
                "typedef int T;\n",
                "    T *(*p);\n    _await delay_ticks(1);\n    use(p);\n    return 0;\n",
            ),
            (
                "struct-typedef",
                "typedef struct { int v; } pair;\n",
                "    pair (x);\n    _await delay_ticks(1);\n    return 0;\n",
            ),
            (
                "multi-declarator-typedef",
                "typedef int T, U;\n",
                "    U (x) = 1;\n    _await delay_ticks(1);\n    return x + 1;\n",
            ),
        ]
        for name, prefix, tail in cases:
            with self.subTest(case=name):
                source = prefix + "_async int f(void)\n{\n" + tail + "}\n"
                self.assert_error(source, "E3004")

    def test_unknown_typedef_call_like_declarators_fail_closed(self):
        cases = [
            (
                "paren-decl-assignment",
                "_async int f(void)\n"
                "{\n"
                "    T (x) = 1;\n"
                "    _await delay_ticks(1);\n"
                "    return x + 1;\n"
                "}\n",
            ),
            (
                "pointer-parenthesized",
                "_async void f(void)\n"
                "{\n"
                "    T *(*p);\n"
                "    _await delay_ticks(1);\n"
                "    use(p);\n"
                "}\n",
            ),
            (
                "call-assignment-lhs",
                "_async int f(void)\n"
                "{\n"
                "    foo() = 1;\n"
                "    _await tick();\n"
                "    return 0;\n"
                "}\n",
            ),
            (
                "for-init-call-lhs",
                "_async int f(void)\n"
                "{\n"
                "    for (foo() = 1; ; ) { }\n"
                "    _await tick();\n"
                "    return 0;\n"
                "}\n",
            ),
            (
                "if-condition-call-lhs",
                "_async int f(void)\n"
                "{\n"
                "    if (foo() = 1) { }\n"
                "    _await tick();\n"
                "    return 0;\n"
                "}\n",
            ),
            (
                "return-call-lhs",
                "_async int f(void)\n"
                "{\n"
                "    _await tick();\n"
                "    return foo() = 1;\n"
                "}\n",
            ),
            (
                "for-init-typedef-paren",
                "_async int f(void)\n"
                "{\n"
                "    for (T (x) = 1; ; ) { }\n"
                "    _await tick();\n"
                "    return 0;\n"
                "}\n",
            ),
            (
                "return-typedef-paren",
                "_async int f(void)\n"
                "{\n"
                "    _await tick();\n"
                "    return T (x) = 1;\n"
                "}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                self.assert_error(source, "E3004")

    def test_normal_calls_and_ordinary_lvalues_are_still_accepted(self):
        typedef_control = (
            "typedef int T;\n"
            "int f(int v);\n"
            "_async int task(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    int a[2];\n"
            "    int *p = &a[0];\n"
            "    (x) = 1;\n"
            "    a[0] = 2;\n"
            "    *p = 3;\n"
            "    use(x);\n"
            "    f(x);\n"
            "    _await tick();\n"
            "    return x + a[0] + *p;\n"
            "}\n"
        )
        result = self.assert_ok(typedef_control)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x", "a", "p"})
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"use\s*\(\s*_ctxgen_priv->x\s*\)\s*;")
        self.assertRegex(cleaned, r"f\s*\(\s*_ctxgen_priv->x\s*\)\s*;")

        no_typedef_control = (
            "int f(int v);\n"
            "_async int task(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    use(x);\n"
            "    f(x);\n"
            "    _await tick();\n"
            "    return x + 1;\n"
            "}\n"
        )
        result = self.assert_ok(no_typedef_control)
        self.assert_promoted(self.plan(result), {"x"})
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"use\s*\(\s*_ctxgen_priv->x\s*\)\s*;")
        self.assertRegex(cleaned, r"f\s*\(\s*_ctxgen_priv->x\s*\)\s*;")

    def test_static_async_parameter_named_like_function_keeps_static_reference(self):
        source = (
            "_async static void g(int g)\n"
            "{\n"
            "    (void)g;\n"
            "}\n"
            "\n"
            "int starter(void)\n"
            "{\n"
            "    return _co_g(NULL, NULL, 1) != NULL;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assertEqual(plan.name, "g")
        self.assertEqual(frame_field_names(plan), ["g"])
        code = active_c_text(result.coro_source)
        callback = callback_body(code, "g")
        self.assertRegex(code, r"static\s+uint8_t\s+_cocb_g\s*\(", "static linkage propagates to the callback")
        signature, wrapper_inner = wrapper_definition(code, "g")
        self.assertRegex(
            signature.strip(),
            r"^static\s+struct\s+coro_stu\s*\*\s*_co_g\s*\(",
            "static linkage propagates to the wrapper",
        )
        self.assertRegex(
            callback,
            r"\(\s*void\s*\)\s*_ctxgen_priv->g\s*;",
            "the user's (void)g must become a frame access inside the callback",
        )
        self.assertNotRegex(
            wrapper_inner,
            r"\(\s*void\s*\)\s*g\s*;",
            "the keep-alive reference must not sit inside the wrapper where the int g parameter shadows the static function",
        )
        keep_match = re.search(r"\(\s*void\s*\)\s*g\s*;", callback)
        self.assertIsNotNone(
            keep_match,
            "the callback (whose object parameter is co) must reference the static function g so -Wunused-function cannot fire",
        )
        user_match = re.search(r"\(\s*void\s*\)\s*_ctxgen_priv->g\s*;", callback)
        self.assertIsNotNone(user_match)
        priv_match = re.search(r"_ctxgen_priv\s*=", callback)
        self.assertIsNotNone(priv_match)
        # Keep-alive cast sits after the frame-pointer prologue and before user code.
        self.assertLess(priv_match.start(), keep_match.start(), "keep-alive cast must follow the frame pointer declaration")
        self.assertLess(keep_match.start(), user_match.start(), "keep-alive cast must precede user code")

    def test_macros_operating_on_generated_symbol_names_are_rejected(self):
        prefixes = [
            ("define-generated-macro", "#define _co_f helper\n", "_co_f"),
            ("define-generated-functionlike", "#define _co_f(x) (x)\n", "_co_f"),
            ("define-body-references-generated", "#define helper _co_f\n", "_co_f"),
            ("define-functionlike-body", "#define helper(x) _co_f(x)\n", "_co_f"),
            ("undef-generated", "#undef _co_f\n", "_co_f"),
            ("define-generated-cocb", "#define _cocb_f helper\n", "_cocb_f"),
            ("define-generated-coval", "#define _coval_f helper\n", "_coval_f"),
            ("define-body-references-cocb", "#define helper _cocb_f\n", "_cocb_f"),
            ("define-body-references-coval", "#define helper _coval_f\n", "_coval_f"),
            ("undef-generated-cocb", "#undef _cocb_f\n", "_cocb_f"),
            ("undef-generated-coval", "#undef _coval_f\n", "_coval_f"),
        ]
        for name, prefix, symbol in prefixes:
            with self.subTest(case=name):
                source = prefix + "_async void f(void)\n{\n    _await tick();\n}\n"
                error = self.assert_error(source, "E3008", line=1)
                message = "\n".join(diag.message for diag in error.diagnostics if diag.code == "E3008")
                self.assertIn(symbol, message, "E3008 diagnostic should name the generated symbol")

    def test_includes_strings_conditionals_and_ordinary_macros_are_not_false_positives(self):
        cases = [
            ("include-generated-name", '#include "_co_f.h"\n'),
            ("include-angle-generated-name", "#include <_cocb_f.h>\n"),
            ("ordinary-macro", "#define HELPER 2\n"),
            ("string-in-macro-body", '#define MSG "_co_f"\n'),
            ("other-symbol-prefix", "#define _co_other 1\n"),
            ("other-body-prefix", "#define helper _co_other\n"),
            ("undef-other-symbol", "#undef _co_other\n"),
            ("ifdef-generated", "#ifdef _co_f\n#endif\n"),
            ("ifndef-generated", "#ifndef _co_f\n#endif\n"),
            ("if-defined-generated", "#if defined(_cocb_f)\n#endif\n"),
        ]
        for name, prefix in cases:
            with self.subTest(case=name):
                source = prefix + "_async void f(void)\n{\n    _await tick();\n}\n"
                result = self.assert_ok(source)
                self.assertEqual(self.plan(result).suspension_count, 1)


class MacroSafetyRegressionTests(CoTransTestCase):
    """P0-2 and P1-1 macro-boundary regressions from report.md."""

    def test_macro_body_referencing_active_local_or_parameter_is_rejected(self):
        cases = [
            (
                "direct-local",
                "int x = 10;\n"
                "#define X x\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return X + x;\n"
                "}\n",
                {2},
                ("X",),
                "x",
                7,
            ),
            (
                "expression-body-local",
                "int x = 10;\n"
                "#define ADD(a) ((a) + x)\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return ADD(1) + x;\n"
                "}\n",
                {2},
                ("ADD",),
                "x",
                7,
            ),
            (
                "macro-chain",
                "int x = 10;\n"
                "#define X x\n"
                "#define Y (X + 1)\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return Y + x;\n"
                "}\n",
                {2, 3},
                ("X", "Y"),
                "x",
                8,
            ),
            (
                "parameter",
                "int p = 10;\n"
                "#define P p\n"
                "_async int f(int p)\n"
                "{\n"
                "    _await tick();\n"
                "    return P + p;\n"
                "}\n",
                {2},
                ("P",),
                "p",
                6,
            ),
        ]
        for name, source, expected_lines, macro_names, variable, call_line in cases:
            with self.subTest(case=name):
                error = self.assert_error(source, "E3006")
                matching = [diag for diag in error.diagnostics if diag.code == "E3006"]
                self.assertTrue(
                    any(diag.line in expected_lines for diag in matching),
                    f"E3006 should point at the #define directive line {sorted(expected_lines)}: "
                    f"{[(d.line, d.message) for d in matching]}",
                )
                message = "\n".join(diag.message for diag in matching)
                self.assertTrue(any(macro in message for macro in macro_names), message)
                self.assertIn(variable, message)
                self.assertIn(str(call_line), message, "diagnostic should mention the macro call line")

    def test_macro_parameters_unused_macros_and_global_only_macros_are_allowed(self):
        cases = [
            (
                "macro-parameter-same-name",
                "#define M(x) (x + 1)\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return M(x);\n"
                "}\n",
            ),
            (
                "unused-macro",
                "int x = 10;\n"
                "#define X x\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return x + 1;\n"
                "}\n",
            ),
            (
                "macro-used-only-in-normal-function",
                "int x = 10;\n"
                "#define X x\n"
                "int normal(void)\n"
                "{\n"
                "    int x = 5;\n"
                "    return X + x;\n"
                "}\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return x + 1;\n"
                "}\n",
            ),
            (
                "global-only-macro",
                "int g = 5;\n"
                "#define G g\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return G + x;\n"
                "}\n",
            ),
            (
                "macro-defined-after-function",
                "int X = 5;\n"
                "int x = 10;\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return X + x;\n"
                "}\n"
                "#define X x\n",
            ),
            (
                "macro-undefined-before-function",
                "int X = 5;\n"
                "int x = 10;\n"
                "#define X x\n"
                "#undef X\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return X + x;\n"
                "}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                self.assert_promoted(self.plan(result), {"x"})
                cleaned = active_c_text(result.coro_source)
                self.assertNotIn("_ctxgen_priv->G", cleaned)
                self.assertNotIn("_ctxgen_priv->X", cleaned)
        # The normal-macro case must still rewrite the macro argument expression.
        result = self.assert_ok(cases[0][1])
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"M\s*\(\s*_ctxgen_priv->x\s*\)")

    def test_stringize_and_token_paste_on_frame_resident_arguments_are_rejected(self):
        cases = [
            (
                "direct-stringize",
                "#define STR(x) #x\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    use(STR(x));\n"
                "    return x;\n"
                "}\n",
                {1},
                ("STR",),
                "x",
                6,
            ),
            (
                "indirect-stringize",
                "#define STR_(a) #a\n"
                "#define STR(a) STR_(a)\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    use(STR(x));\n"
                "    return x;\n"
                "}\n",
                {1, 2},
                ("STR", "STR_"),
                "x",
                7,
            ),
            (
                "token-paste",
                "#define JOIN(a, b) a ## b\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    int y = 2;\n"
                "    _await tick();\n"
                "    return JOIN(x, y) + x + y;\n"
                "}\n",
                {1},
                ("JOIN",),
                "x",
                7,
            ),
        ]
        for name, source, expected_lines, macro_names, variable, call_line in cases:
            with self.subTest(case=name):
                error = self.assert_error(source, "E3006")
                matching = [diag for diag in error.diagnostics if diag.code == "E3006"]
                self.assertTrue(
                    any(diag.line in expected_lines for diag in matching),
                    f"E3006 should point at the #define directive line {sorted(expected_lines)}: "
                    f"{[(d.line, d.message) for d in matching]}",
                )
                message = "\n".join(diag.message for diag in matching)
                self.assertTrue(any(macro in message for macro in macro_names), message)
                self.assertIn(variable, message)
                self.assertIn(str(call_line), message, "diagnostic should mention the macro call line")

    def test_stringize_paste_controls_allow_non_frame_arguments_and_unused_macros(self):
        cases = [
            (
                "non-frame-local-argument",
                "#define STR(x) #x\n"
                "_async int f(void)\n"
                "{\n"
                "    int local = 1;\n"
                "    use(STR(local));\n"
                "    _await tick();\n"
                "    return 0;\n"
                "}\n",
                "local",
            ),
            (
                "global-argument",
                "int global_x = 1;\n"
                "#define STR(x) #x\n"
                "_async int f(void)\n"
                "{\n"
                "    use(STR(global_x));\n"
                "    _await tick();\n"
                "    return global_x;\n"
                "}\n",
                "global_x",
            ),
        ]
        for name, source, variable in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                cleaned = active_c_text(result.coro_source)
                self.assertIn(f"STR({variable})", cleaned, "non-frame stringize arguments must stay verbatim")
                self.assertNotIn(f"_ctxgen_priv->{variable}", cleaned)
                self.assert_promoted(self.plan(result), set())
        for name, source in [
            (
                "literal-argument",
                "#define STR(x) #x\n"
                "_async int f(void)\n"
                "{\n"
                "    use(STR(1));\n"
                "    _await tick();\n"
                "    return 0;\n"
                "}\n",
            ),
            (
                "unused-stringize-macro",
                "#define STR(x) #x\n"
                "_async int f(void)\n"
                "{\n"
                "    int x = 1;\n"
                "    _await tick();\n"
                "    return x;\n"
                "}\n",
            ),
        ]:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                self.assertEqual(self.plan(result).suspension_count, 1)

    def test_token_paste_with_non_frame_arguments_is_allowed(self):
        source = (
            "#define JOIN(a, b) a ## b\n"
            "int g_ab = 1;\n"
            "_async int f(void)\n"
            "{\n"
            "    use(JOIN(g_, ab));\n"
            "    _await tick();\n"
            "    return 0;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        cleaned = active_c_text(result.coro_source)
        self.assertIn("JOIN(g_, ab)", cleaned)
        self.assert_promoted(self.plan(result), set())

    def test_stringize_activity_is_resolved_at_the_call_site(self):
        # Safe `x` definition, then an unsafe `#x` redefinition before the call:
        # the macro active at the call site is dangerous -> E3006.
        unsafe_active = (
            "#define STR(x) x\n"
            "#undef STR\n"
            "#define STR(x) #x\n"
            "_async int f(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    return STR(x) + x;\n"
            "}\n"
        )
        error = self.assert_error(unsafe_active, "E3006")
        matching = [diag for diag in error.diagnostics if diag.code == "E3006"]
        self.assertTrue(any(diag.line == 3 for diag in matching), [(d.line, d.message) for d in matching])
        message = "\n".join(diag.message for diag in matching)
        self.assertIn("STR", message)
        self.assertIn("x", message)
        self.assertIn("8", message, "diagnostic should mention the macro call line")

        # Unsafe `#x` definition, then a safe `x` redefinition before the call:
        # the macro active at the call site is harmless -> allowed, and the
        # frame-resident argument is rewritten in place.
        safe_active = (
            "#define STR(x) #x\n"
            "#undef STR\n"
            "#define STR(x) x\n"
            "_async int f(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    return STR(x) + x;\n"
            "}\n"
        )
        result = self.assert_ok(safe_active)
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(
            cleaned,
            r"_coretval_\s*=\s*STR\s*\(\s*_ctxgen_priv->x\s*\)\s*\+\s*_ctxgen_priv->x\s*;",
        )
        self.assert_promoted(self.plan(result), {"x"})

        # A stringize definition that only appears after the call is not active
        # at the call site, so the earlier safe definition applies.
        safe_then_unsafe_after_call = (
            "#define STR(x) x\n"
            "_async int f(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    return STR(x) + x;\n"
            "}\n"
            "#define STR(x) #x\n"
        )
        result = self.assert_ok(safe_then_unsafe_after_call)
        self.assertRegex(active_c_text(result.coro_source), r"STR\s*\(\s*_ctxgen_priv->x\s*\)")

    def test_gnu_comma_elision_variadic_macro_is_not_token_paste(self):
        # GNU `, ##__VA_ARGS__` elides the comma instead of pasting tokens; it
        # must not be classified as a dangerous ## paste of the frame variable.
        source = (
            "#define LOG(fmt, ...) printf(fmt, ##__VA_ARGS__)\n"
            "_async int f(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            '    LOG("%d", x);\n'
            "    return x;\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"})
        raw = result.coro_source
        self.assertRegex(raw, r'LOG\s*\(\s*"%d"\s*,\s*_ctxgen_priv->x\s*\)\s*;')
        self.assert_steps_invariants(result, plan, expect_end_label=True)

    def test_higher_order_macro_forwarding_to_stringize_is_rejected(self):
        unsafe = (
            "#define STR(x) #x\n"
            "#define CALL(M, x) M(x)\n"
            "_async int f(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    return CALL(STR, x) + x;\n"
            "}\n"
        )
        error = self.assert_error(unsafe, "E3006")
        matching = [diag for diag in error.diagnostics if diag.code == "E3006"]
        self.assertTrue(any(diag.line in {1, 2} for diag in matching), [(d.line, d.message) for d in matching])
        message = "\n".join(diag.message for diag in matching)
        self.assertIn("CALL", message)
        self.assertIn("STR", message)
        self.assertIn("x", message)
        self.assertIn("7", message, "diagnostic should mention the macro call line")

        safe = (
            "#define SAFE(x) (x + 1)\n"
            "#define CALL(M, x) M(x)\n"
            "_async int f(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    return CALL(SAFE, x) + x;\n"
            "}\n"
        )
        result = self.assert_ok(safe)
        self.assertRegex(active_c_text(result.coro_source), r"CALL\s*\(\s*SAFE\s*,\s*_ctxgen_priv->x\s*\)")
        self.assert_promoted(self.plan(result), {"x"})

        global_arg = (
            "#define STR(x) #x\n"
            "#define CALL(M, x) M(x)\n"
            "int g = 1;\n"
            "_async int f(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    _await tick();\n"
            "    return CALL(STR, g) + x;\n"
            "}\n"
        )
        result = self.assert_ok(global_arg)
        cleaned = active_c_text(result.coro_source)
        self.assertIn("CALL(STR, g)", cleaned)
        self.assertNotIn("_ctxgen_priv->g", cleaned)
        self.assert_promoted(self.plan(result), {"x"})


# ---------------------------------------------------------------------------
# Template-identifier macro collisions (backup comparison, task-10/task-11)
# ---------------------------------------------------------------------------

class TemplateMacroCollisionTests(CoTransTestCase):
    """Source macros must not silently expand generated template identifiers.

    Rationale: the original source keeps ``#include "x.c.coro"`` at the end, so
    any macro defined before that include stays active while the generated
    implementation is preprocessed.  ``#define co 42`` previously expanded the
    generated ``struct coro_stu *co`` parameter and produced C that failed to
    compile under strict flags (``#define father 7`` similarly broke
    ``co->father``).  The translator must either reject the source macro with
    E3008 or fall back safely so the generated translation unit still compiles
    with ``-std=c99 -Wall -Wextra -Werror -pedantic``.

    The collision set covers template parameters/locals (``co``, ``father``),
    ``struct coro_stu`` fields used by the template (``son``, ``prv_data``,
    ``step``, ``something``, ``flag_is_paused``), the generated type name
    (``coro_stu``) and the runtime entry points called by the wrapper
    (``ctx_mem_*``, ``ctx_coro_*``).  Ordinary user macros, includes, strings
    and comments that merely mention these words must not be rejected, and the
    pre-existing E3008 rules for generated symbols / reserved prefixes remain.
    """

    COLLISION_CASES = [
        ("co", "co 42"),
        ("father", "father 7"),
        ("son", "son 1"),
        ("prv_data", "prv_data 1"),
        ("step", "step 1"),
        ("something", "something 1"),
        ("flag_is_paused", "flag_is_paused 1"),
        ("coro_stu", "coro_stu 1"),
        ("uint8_t", "uint8_t 1"),
        ("ctx_mem_alloc", "ctx_mem_alloc 1"),
        ("ctx_mem_data_alloc", "ctx_mem_data_alloc 1"),
        ("ctx_mem_free", "ctx_mem_free 1"),
        ("ctx_mem_data_free", "ctx_mem_data_free 1"),
        ("ctx_coro_init", "ctx_coro_init 1"),
        ("ctx_coro_wake", "ctx_coro_wake 1"),
        ("_LTX_CRITICAL_INTO", "_LTX_CRITICAL_INTO() ((void)0)"),
        ("_LTX_CRITICAL_OUTO", "_LTX_CRITICAL_OUTO() ((void)0)"),
        ("ltx_cfg_CORE_NUM", "ltx_cfg_CORE_NUM 1"),
    ]

    def assert_template_macro_safe(self, macro: str, *, func: str = "t"):
        """Assert ``#define <macro>`` is rejected with E3008 or safely handled.

        "Safely handled" means the complete translation unit (source + generated
        header + generated implementation + runtime) still compiles under the
        strict C99 flags.  When no compiler is available, a structural fallback
        requires the colliding macro to be ``#undef``'d or absent from active
        generated code.
        """
        name = f"{func}.c"
        source = (
            '#include "ctx_test_runtime.h"\n'
            f'#include "{name}.coro.h"\n'
            f"#define {macro}\n"
            f"_async void {func}(void)\n"
            "{\n"
            "    _await delay_ticks(1);\n"
            "}\n"
            "int main(void)\n"
            "{\n"
            f"    _co_{func}(NULL, NULL);\n"
            "    return 0;\n"
            "}\n"
            f'#include "{name}.coro"\n'
        )
        macro_name = macro.split()[0].split("(")[0]
        try:
            result = self.translate(source, name)
        except self.TranslationError as error:
            codes = [diag.code for diag in error.diagnostics]
            self.assertIn(
                "E3008",
                codes,
                f"macro {macro!r} must be rejected with E3008 or safely handled; got {codes}",
            )
            matching = [diag for diag in error.diagnostics if diag.code == "E3008"]
            self.assertTrue(
                any(diag.line == 3 for diag in matching),
                f"E3008 for macro {macro!r} should point at its #define line (3): "
                f"{[(d.line, d.message) for d in matching]}",
            )
            message = "\n".join(diag.message for diag in matching)
            self.assertIn(macro_name, message, "the E3008 diagnostic should name the colliding macro")
            return
        # Safe fallback: generated translation unit must still compile strictly.
        self.assertTrue(result.generated)
        self.assertIsInstance(result.coro_source, str)
        self.assertIsInstance(result.header_source, str)
        with temp_workspace(prefix="co_trans_macro_collision_") as workspace:
            src_path = write_source(workspace, name, source)
            coro_path, header_path = expected_outputs(src_path)
            coro_path.write_text(result.coro_source, encoding="utf-8", newline="\n")
            header_path.write_text(result.header_source, encoding="utf-8", newline="\n")
            if find_c_compiler() is None:
                active = active_c_text(result.coro_source) + "\n" + active_c_text(result.header_source)
                undef = re.search(
                    rf"(?m)^[ \t]*#[ \t]*undef[ \t]+{re.escape(macro_name)}\b",
                    result.coro_source,
                )
                bare = re.search(rf"(?<![\w>]){re.escape(macro_name)}(?![\w])", active)
                self.assertTrue(
                    undef is not None or bare is None,
                    f"{macro_name!r} remains active in generated code and no C compiler is available to verify the fallback",
                )
                return
            compile_c(
                [src_path, TESTS_DIR / "support" / "ctx_test_runtime.c"],
                workspace / "macro_collision_probe.exe",
                include_dirs=[workspace, TESTS_DIR / "support"],
            )

    def test_template_identifier_macros_are_rejected_or_safely_handled(self):
        for label, macro in self.COLLISION_CASES:
            with self.subTest(case=label, macro=macro):
                self.assert_template_macro_safe(macro)

    def test_ordinary_macros_includes_strings_and_comments_are_not_template_collisions(self):
        source = (
            '#include "ctx_test_runtime.h"\n'
            '#include "co.h"\n'
            "#include <step.h>\n"
            "#define MAX(a, b) ((a) > (b) ? (a) : (b))\n"
            "#define MAX_VALUE 10\n"
            "#define co_value 42\n"
            "#define my_step 1\n"
            '#define father_name "father"\n'
            "#define FATHER father\n"
            "#define NULL 0\n"
            "#define ctx_coro_alloc 1\n"
            "#define __ctx_customize_retval_get_value(co) 1\n"
            "#ifdef co\n#endif\n"
            "#ifndef father\n#endif\n"
            "#if defined(step)\n#endif\n"
            "/* #define co 42 ; father 7 ; step 1 */\n"
            "// #define co 42 ; #define father 7\n"
            "_async int t(void)\n"
            "{\n"
            "    int x = _await get_value();\n"
            "    _await second();\n"
            '    const char *text = "co father step son prv_data something flag_is_paused";\n'
            "    use(text);\n"
            "    return MAX(x, MAX_VALUE) + co_value + my_step;\n"
            "}\n"
        )
        result = self.assert_ok(source, "t.c")
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"})
        self.assertEqual(plan.suspension_count, 2)
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"MAX\s*\(\s*_ctxgen_priv->x\s*,\s*MAX_VALUE\s*\)")
        self.assertIn("co_value", cleaned)
        self.assertIn("my_step", cleaned)
        self.assertNotIn("_ctxgen_priv->MAX_VALUE", cleaned)
        self.assertIn('"co father step son prv_data something flag_is_paused"', result.coro_source)

    def test_template_macros_cleared_before_generated_include_are_allowed(self):
        # Header include is before the definitions; the implementation include
        # comes after `#undef` (the generation point where macros matter).
        source = (
            '#include "ctx_test_runtime.h"\n'
            '#include "t.c.coro.h"\n'
            "#define co 42\n"
            "#define father 7\n"
            "#define step 1\n"
            "#undef co\n"
            "#undef father\n"
            "#undef step\n"
            "_async void t(void)\n"
            "{\n"
            "    _await delay_ticks(1);\n"
            "}\n"
            "int main(void)\n"
            "{\n"
            "    _co_t(NULL, NULL);\n"
            "    return 0;\n"
            "}\n"
            '#include "t.c.coro"\n'
        )
        result = self.assert_ok(source, "t.c")
        self.assertEqual(self.plan(result).suspension_count, 1)

    def test_template_macros_defined_after_generated_include_are_allowed(self):
        source = (
            '#include "ctx_test_runtime.h"\n'
            '#include "t.c.coro.h"\n'
            "_async void t(void)\n"
            "{\n"
            "    _await delay_ticks(1);\n"
            "}\n"
            "int main(void)\n"
            "{\n"
            "    _co_t(NULL, NULL);\n"
            "    return 0;\n"
            "}\n"
            '#include "t.c.coro"\n'
            "#define co 42\n"
            "#define father 7\n"
            "#define step 1\n"
        )
        result = self.assert_ok(source, "t.c")
        self.assertEqual(self.plan(result).suspension_count, 1)

    def test_standalone_undef_and_conditional_probes_are_allowed(self):
        source = (
            '#include "ctx_test_runtime.h"\n'
            '#include "t.c.coro.h"\n'
            "#undef co\n"
            "#ifdef co\n#endif\n"
            "#ifndef father\n#endif\n"
            "#if defined(step)\n#endif\n"
            "_async void t(void)\n"
            "{\n"
            "    _await delay_ticks(1);\n"
            "}\n"
            "int main(void)\n"
            "{\n"
            "    _co_t(NULL, NULL);\n"
            "    return 0;\n"
            "}\n"
            '#include "t.c.coro"\n'
        )
        result = self.assert_ok(source, "t.c")
        self.assertEqual(self.plan(result).suspension_count, 1)

    def test_template_macro_without_generated_include_falls_back_to_eof_point(self):
        for macro in ("co 42", "father 7", "step 1"):
            with self.subTest(macro=macro):
                source = (
                    "#define " + macro + "\n"
                    "_async void t(void)\n"
                    "{\n"
                    "    _await tick();\n"
                    "}\n"
                )
                error = self.assert_error(source, "E3008", line=1)
                message = "\n".join(diag.message for diag in error.diagnostics if diag.code == "E3008")
                self.assertIn(macro.split()[0], message)

    def test_template_macro_redefined_after_undef_before_include_is_rejected(self):
        source = (
            '#include "ctx_test_runtime.h"\n'
            '#include "t.c.coro.h"\n'
            "#define co 42\n"
            "#undef co\n"
            "#define co 43\n"
            "_async void t(void)\n"
            "{\n"
            "    _await delay_ticks(1);\n"
            "}\n"
            "int main(void)\n"
            "{\n"
            "    _co_t(NULL, NULL);\n"
            "    return 0;\n"
            "}\n"
            '#include "t.c.coro"\n'
        )
        error = self.assert_error_any(source, {"E3008"})
        matching = [diag for diag in error.diagnostics if diag.code == "E3008"]
        self.assertTrue(any(diag.line in {3, 5} for diag in matching), [(d.line, d.message) for d in matching])
        message = "\n".join(diag.message for diag in matching)
        self.assertIn("co", message)

    def test_non_template_alias_macro_still_uses_macro_body_safety(self):
        # `FATHER` is not a template identifier; its body references `father`,
        # which becomes a frame-resident local -> P0-2 E3006 (not E3008).
        source = (
            "int father = 10;\n"
            "#define FATHER father\n"
            "_async int f(void)\n"
            "{\n"
            "    int father = 1;\n"
            "    _await tick();\n"
            "    return FATHER + father;\n"
            "}\n"
        )
        self.assert_error(source, "E3006")

    def test_existing_generated_and_reserved_macro_rejections_are_preserved(self):
        macros = [
            "_co_f 1",
            "_cocb_f 1",
            "_coval_f 1",
            "_ctxgen_priv 1",
            "_ctxgen_anything 1",
            "_coretval_ 1",
        ]
        for macro in macros:
            with self.subTest(macro=macro):
                source = f"#define {macro}\n_async void f(void)\n{{\n    _await tick();\n}}\n"
                self.assert_error(source, "E3008", line=1)


# ---------------------------------------------------------------------------
# Precise unary-& address escape analysis (task-12/task-13)
# ---------------------------------------------------------------------------

class AddressEscapePrecisionRegressionTests(CoTransTestCase):
    """Binary bitwise ``&`` must not mark every local in the expression as escaped.

    Acceptance feedback: the events example's ``events_wait_for & (~events_get)``
    over-promoted the await receiver ``events_get`` because any expression
    containing ``&`` marked all its locals as address-taken.  Only the base
    object of a *unary* ``&`` (parentheses/casts/member/index chains), plus
    arrays conservatively, may be marked as address-escaped.
    """

    def test_binary_bitwise_and_does_not_mark_events_style_receiver(self):
        cases = [
            (
                "events-not",
                "_async void task(uint32_t flags)\n"
                "{\n"
                "    uint32_t ev = _await g();\n"
                "    if (flags & (~ev)) {\n"
                "        use(1);\n"
                "    }\n"
                "    use(ev);\n"
                "}\n",
                r"_ctxgen_priv->flags\s*&\s*\(\s*~\s*ev\s*\)",
                {"ev"},
                set(),
            ),
            (
                "events-plain",
                "_async void task(uint32_t flags)\n"
                "{\n"
                "    uint32_t ev = _await g();\n"
                "    if (flags & ev) {\n"
                "        use(1);\n"
                "    }\n"
                "    use(ev);\n"
                "}\n",
                r"_ctxgen_priv->flags\s*&\s*ev\b",
                {"ev"},
                set(),
            ),
            (
                "bitand-mask",
                "_async void task(void)\n"
                "{\n"
                "    int p = 3;\n"
                "    int r = p & 3;\n"
                "    _await tick();\n"
                "    use(r);\n"
                "}\n",
                r"\bp\s*&\s*3\b",
                {"p"},
                {"r"},
            ),
        ]
        for name, source, pattern, unescaped_locals, expected_promoted in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, expected_promoted, context="binary & must not make operands live/address-escaped")
                escaped = set(plan.address_escaped)
                for variable in unescaped_locals:
                    self.assertNotIn(variable, escaped, f"binary & must not mark {variable!r} address-escaped")
                self.assertRegex(active_c_text(result.coro_source), pattern)
                if name == "bitand-mask":
                    self.assert_no_frame_access(result.coro_source, "p")
                    self.assertRegex(active_c_text(result.coro_source), r"\bint\s+p\s*=\s*3\s*;")
                else:
                    self.assert_no_frame_access(result.coro_source, "ev")
                    self.assertRegex(active_c_text(result.coro_source), r"uint32_t\s+ev\s*=")
                    self.assertRegex(active_c_text(result.coro_source), r"use\s*\(\s*ev\s*\)\s*;")
                self.assert_steps_invariants(result, plan)

    def test_unary_address_of_forms_still_promote_and_report_escape(self):
        cases = [
            ("take-call", "int ev = 1;\n    take(&ev);\n    _await tick();\n", {"ev"}, {"ev"}),
            ("await-argument", "int ev = 1;\n    _await f(&ev);\n", {"ev"}, {"ev"}),
            ("parenthesized", "int x = 1;\n    take(&(x));\n    _await tick();\n", {"x"}, {"x"}),
            (
                "cast-unsigned",
                "int x = 1;\n    unsigned a = (unsigned)&x;\n    _await tick();\n    use(a);\n",
                {"x", "a"},
                {"x"},
            ),
            (
                "cast-pointer",
                "int x = 1;\n    int *p = (int*)&x;\n    _await tick();\n    use(p);\n",
                {"x", "p"},
                {"x"},
            ),
            (
                "deref-address",
                "int x = 1;\n    int v = *&x;\n    _await tick();\n    use(v);\n",
                {"x", "v"},
                {"x"},
            ),
        ]
        for name, body, expected_promoted, expected_escaped in cases:
            with self.subTest(case=name):
                source = "_async void task(void)\n{\n    " + body + "}\n"
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, expected_promoted)
                escaped = set(plan.address_escaped)
                self.assertTrue(
                    expected_escaped.issubset(escaped),
                    f"unary & base {sorted(expected_escaped)} must be reported in address_escaped, got {sorted(escaped)}",
                )
                for variable in expected_promoted - expected_escaped:
                    self.assertNotIn(variable, escaped, "only the address base object may be marked address-escaped")
                self.assert_steps_invariants(result, plan)

    def test_address_of_member_array_and_buffer_promote_base(self):
        cases = [
            ("member", "struct S s;\n    _await fill(&s.f);\n", "s", r"&\s*_ctxgen_priv->s\s*\.\s*f"),
            ("subscript", "int arr[4];\n    _await fill(&arr[2]);\n", "arr", r"&\s*_ctxgen_priv->arr\s*\[\s*2\s*\]"),
            ("array-address", "int buf[4];\n    _await fill(&buf);\n", "buf", r"&\s*_ctxgen_priv->buf\b"),
        ]
        for name, body, base, pattern in cases:
            with self.subTest(case=name):
                source = "_async void task(void)\n{\n    " + body + "}\n"
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, {base})
                self.assertIn(base, plan.address_escaped)
                self.assertRegex(active_c_text(result.coro_source), pattern)
                self.assert_frame_access(result.coro_source, base)
                self.assert_steps_invariants(result, plan)

    def test_await_mixed_address_argument_does_not_escape_other_locals(self):
        unused = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    int y = 2;\n"
            "    _await f(&x, y);\n"
            "}\n"
        )
        result = self.assert_ok(unused)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"}, context="y is not used after the await and is not address-taken")
        self.assertIn("x", plan.address_escaped)
        self.assertNotIn("y", plan.address_escaped)
        self.assertRegex(
            active_c_text(result.coro_source),
            r"_co_f\s*\(\s*co\s*,\s*NULL\s*,\s*&\s*_ctxgen_priv->x\s*,\s*y\s*\)\s*;",
        )
        self.assert_no_frame_access(result.coro_source, "y")
        self.assertRegex(active_c_text(result.coro_source), r"\bint\s+y\s*=\s*2\s*;")
        self.assert_steps_invariants(result, plan)

        used = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 1;\n"
            "    int y = 2;\n"
            "    _await f(&x, y);\n"
            "    use(y);\n"
            "}\n"
        )
        result = self.assert_ok(used)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x", "y"})
        self.assertIn("x", plan.address_escaped)
        self.assertNotIn("y", plan.address_escaped, "y is promoted by liveness, not by address escape")
        self.assert_frame_access(result.coro_source, "y")
        self.assert_steps_invariants(result, plan)

    def test_var_local_binary_and_is_safe_while_real_address_and_liveness_still_rejected(self):
        safe_events = (
            "_async void task(uint32_t flags)\n"
            "{\n"
            "    _var_local uint32_t ev = _await g();\n"
            "    if (flags & (~ev)) {\n"
            "        use(ev);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(safe_events)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertIn("ev", plan.liveness_safe_locals)
        self.assertNotIn("ev", plan.address_escaped)
        self.assert_no_frame_access(result.coro_source, "ev")
        self.assertNotIn("_var_local", active_c_text(result.coro_source))
        self.assertRegex(active_c_text(result.coro_source), r"_ctxgen_priv->flags\s*&\s*\(\s*~\s*ev\s*\)")
        self.assert_steps_invariants(result, plan)

        safe_mask = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int p = 3;\n"
            "    int r = p & 3;\n"
            "    _await tick();\n"
            "    use(r);\n"
            "}\n"
        )
        result = self.assert_ok(safe_mask)
        plan = self.plan(result)
        self.assert_promoted(plan, {"r"})
        self.assertIn("p", plan.liveness_safe_locals)
        self.assertNotIn("p", plan.address_escaped)
        self.assert_no_frame_access(result.coro_source, "p")
        self.assert_frame_access(result.coro_source, "r")
        self.assert_steps_invariants(result, plan)

        rejected = [
            (
                "binary-and-still-live",
                "_async void task(void)\n"
                "{\n"
                "    _var_local int x = 1;\n"
                "    int r = x & 3;\n"
                "    _await tick();\n"
                "    use(x, r);\n"
                "}\n",
            ),
            (
                "take-address",
                "_async void task(void)\n"
                "{\n"
                "    _var_local int x = 1;\n"
                "    take(&x);\n"
                "    _await tick();\n"
                "}\n",
            ),
            (
                "cast-address",
                "_async void task(void)\n"
                "{\n"
                "    _var_local int x = 1;\n"
                "    _await f((unsigned)&x);\n"
                "}\n",
            ),
            (
                "member-address",
                "_async void task(void)\n"
                "{\n"
                "    _var_local struct record rec;\n"
                "    _await fill(&rec.value);\n"
                "}\n",
            ),
        ]
        for name, source in rejected:
            with self.subTest(case=name):
                self.assert_error(source, "E3007")


# ---------------------------------------------------------------------------
# Address escape only when the address can cross a suspension (task-14/task-15)
# ---------------------------------------------------------------------------

class AddressCrossSuspendRegressionTests(CoTransTestCase):
    """Taking an address after the last suspension must not promote the object.

    User feedback on ``tests/input7.c``: ``flag = _await ...; if(flag)...;
    int a=&flag;`` (a pure address expression stored into a never-read automatic
    local) and ``def = &abc;`` (address taken after the last await) must stay
    on the stack; ``i`` (address passed in an await argument) is promoted and
    reported in ``plan.address_escaped``; ``j`` (by value) is not promoted.
    Addresses that can outlive a suspension (await arguments/object expressions,
    addresses read anywhere, loop back edges, addresses taken between awaits)
    are still promoted conservatively.
    """

    # Mirrors tests/input7.c: `int a = &flag;` comes before the get_data await;
    # `a` and `def` are never read afterwards (dead address stores).
    INPUT7_EQUIVALENT = (
        "_async void test(void)\n"
        "{\n"
        "    uint8_t flag = _await wait_topic(&topic, 123);\n"
        "    if (flag) {\n"
        '        printf("timeout\\n");\n'
        "    }\n"
        "    int a = &flag;\n"
        "\n"
        "    uint32_t i;\n"
        "    uint8_t j = 0;\n"
        "    _await get_data(j, &i);\n"
        "\n"
        "    int abc = 0;\n"
        "    int *def;\n"
        "    def = &abc;\n"
        "\n"
        '    printf("over\\n");\n'
        "}\n"
    )

    def test_input7_equivalence_addresses_after_last_await_stay_on_stack(self):
        result = self.assert_ok(self.INPUT7_EQUIVALENT, "input7.c")
        plan = self.plan(result)
        # Only `i` has its address passed into an await call argument.  The
        # dead address stores `a = &flag` and `def = &abc` are never read and
        # do not escape across the get_data suspension.
        self.assert_promoted(plan, {"i"})
        self.assertEqual(
            set(plan.address_escaped),
            {"i"},
            "address_escaped must only list objects whose address can cross a suspension",
        )
        self.assertEqual(frame_field_names(plan), ["i"])
        for name in ("flag", "a", "j", "abc", "def"):
            self.assert_no_frame_access(result.coro_source, name)
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(
            cleaned,
            r"_co_get_data\s*\(\s*co\s*,\s*NULL\s*,\s*j\s*,\s*&\s*_ctxgen_priv->i\s*\)\s*;",
            "i is passed by address into the await call; j is passed by value and stays on the stack",
        )
        self.assertRegex(cleaned, r"uint8_t\s+flag\s*=")
        self.assertRegex(cleaned, r"int\s+a\s*=\s*&\s*flag\s*;")
        self.assertRegex(cleaned, r"uint8_t\s+j\s*=\s*0\s*;")
        self.assertRegex(cleaned, r"int\s+abc\s*=\s*0\s*;")
        self.assertRegex(cleaned, r"int\s*\*\s*def\s*;")
        self.assertRegex(cleaned, r"def\s*=\s*&\s*abc\s*;")
        self.assert_steps_invariants(result, plan)

    def test_user_fixture_input7_translates_without_overpromoting(self):
        """Translate the user's tests/input7.c read-only; it must match the contract."""
        fixture = TESTS_DIR / "input7.c"
        self.assertTrue(fixture.is_file(), "user fixture tests/input7.c must exist")
        source = fixture.read_text(encoding="utf-8")
        result = self.assert_ok(source, "input7.c")
        plan = self.plan(result)
        self.assert_promoted(plan, {"i"})
        self.assertEqual(set(plan.address_escaped), {"i"})
        self.assertEqual(frame_field_names(plan), ["i"])
        for name in ("flag", "a", "j", "abc", "def"):
            self.assert_no_frame_access(result.coro_source, name)
        self.assertEqual([step_attr(step, "callee") for step in plan.steps], ["wait_topic", "get_data"])
        self.assertEqual(step_numbers(plan), [1, 2])
        # Comments inside the async body stay verbatim in the implementation.
        for comment in (
            "// flag 不应该被提升",
            "// i 应该被提升，j 不应该被提升",
            "// abc 不应该被提升",
        ):
            self.assertIn(comment, result.coro_source)
            self.assertIn(comment, callback_body(result.coro_source, "test"))
        self.assert_steps_invariants(result, plan)

    def test_dead_address_store_to_never_read_pointer_does_not_escape(self):
        # A pointer initialized with &x but never read is a dead store: the
        # address cannot escape, so x stays on the stack.  Reading the pointer
        # anywhere keeps the conservative escape (covered by
        # test_pointer_aliasing_before_await_promotes_the_target).
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 0;\n"
            "    int *p = &x;\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertEqual(set(plan.address_escaped), set())
        self.assert_no_frame_access(result.coro_source, "x")
        self.assert_no_frame_access(result.coro_source, "p")
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"int\s+x\s*=\s*0\s*;")
        self.assertRegex(cleaned, r"int\s*\*\s*p\s*=\s*&\s*x\s*;")
        self.assert_steps_invariants(result, plan)

    @staticmethod
    def _get_data_source(before: list[str], after: list[str]) -> str:
        """Build a task shaped like input7: flag await, carrier, get_data(j,&i)."""
        lines = [
            "_async void task(void)",
            "{",
            "    uint8_t flag = _await wait_topic(&topic, 123);",
        ]
        lines.extend("    " + line for line in before)
        lines.extend(
            [
                "    uint32_t i;",
                "    uint8_t j = 0;",
                "    _await get_data(j, &i);",
            ]
        )
        lines.extend("    " + line for line in after)
        lines.append("}")
        return "\n".join(lines) + "\n"

    def test_read_address_carriers_keep_conservative_escape(self):
        # Dead-store refinement only applies to address values that are never
        # read.  Reading the carrier (directly, by-value, or by dereference)
        # keeps the conservative escape event, so flag is promoted.
        cases = [
            (
                "pointer-read-after-await",
                ["uint8_t *p = &flag;"],
                ["use(p);"],
                {"flag", "p", "i"},
                {"flag", "i"},
                ["j"],
            ),
            (
                "integer-carrier-read-by-value",
                ["int a = &flag;", "use(a);"],
                [],
                {"flag", "i"},
                {"flag", "i"},
                ["a", "j"],
            ),
            (
                "pointer-subscript-read",
                ["uint8_t *p = &flag;", "p[0] = 1;"],
                [],
                {"flag", "i"},
                {"flag", "i"},
                ["p", "j"],
            ),
        ]
        for name, before, after, expected_promoted, expected_escaped, not_promoted in cases:
            with self.subTest(case=name):
                source = self._get_data_source(before, after)
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, expected_promoted)
                self.assertEqual(
                    set(plan.address_escaped),
                    expected_escaped,
                    "a read address carrier keeps the conservative escape of the target",
                )
                for variable in expected_promoted:
                    self.assert_frame_access(result.coro_source, variable)
                for variable in not_promoted:
                    self.assert_no_frame_access(result.coro_source, variable)
                self.assert_steps_invariants(result, plan)

    def test_unread_dead_address_values_do_not_escape(self):
        cases = [
            ("pointer-never-read", ["uint8_t *p = &flag;"], ["flag", "p", "j"]),
            ("integer-cast-never-read", ["int a = (int)&flag;"], ["flag", "a", "j"]),
        ]
        for name, before, dead_locals in cases:
            with self.subTest(case=name):
                source = self._get_data_source(before, [])
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, {"i"})
                self.assertEqual(set(plan.address_escaped), {"i"})
                self.assert_frame_access(result.coro_source, "i")
                for variable in dead_locals:
                    self.assert_no_frame_access(result.coro_source, variable)
                self.assert_steps_invariants(result, plan)

    def test_subscript_side_effect_address_events_are_not_swallowed(self):
        # The dead-store refinement must not suppress address events when the
        # subscript itself has side effects (calls, assignments, increments).
        cases = [
            (
                "call-in-subscript",
                "int arr[4];\n    int a = &arr[side(&arr)];\n    _await tick();\n",
                ["a"],
            ),
            (
                "assignment-comma-in-subscript",
                "int arr[4];\n    int *gp = 0;\n    int a = &arr[(gp = &arr, 0)];\n    _await tick();\n",
                ["a", "gp"],
            ),
            (
                "postincrement-in-subscript",
                "int arr[4];\n    int i = 0;\n    int a = &arr[i++];\n    _await tick();\n",
                ["a", "i"],
            ),
        ]
        for name, body, other_locals in cases:
            with self.subTest(case=name):
                source = "_async void task(void)\n{\n    " + body + "}\n"
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, {"arr"})
                self.assertEqual(set(plan.address_escaped), {"arr"})
                self.assert_frame_access(result.coro_source, "arr")
                self.assertRegex(active_c_text(result.coro_source), r"&\s*_ctxgen_priv->arr\s*\[")
                for variable in other_locals:
                    self.assert_no_frame_access(result.coro_source, variable)
                self.assert_steps_invariants(result, plan)

    def test_address_taken_after_last_await_is_not_promoted_or_escaped(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    unsigned char flag = _await wait_topic();\n"
            "    if (flag) {\n"
            "        use(1);\n"
            "    }\n"
            "    unsigned char *p = &flag;\n"
            "    use(p);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertEqual(set(plan.address_escaped), set(), "no address crosses a suspension here")
        self.assert_no_frame_access(result.coro_source, "flag")
        self.assert_no_frame_access(result.coro_source, "p")
        cleaned = active_c_text(result.coro_source)
        self.assertRegex(cleaned, r"unsigned\s+char\s+flag\s*=")
        self.assertRegex(cleaned, r"unsigned\s+char\s*\*\s*p\s*=\s*&\s*flag\s*;")
        self.assertRegex(cleaned, r"use\s*\(\s*p\s*\)\s*;")
        self.assert_steps_invariants(result, plan)

    def test_loop_back_edge_bare_address_is_discarded_but_call_argument_escapes(self):
        # A bare address expression statement discards the value: even though a
        # loop back edge crosses a suspension, no address can be observed later.
        for body in ("&x;", "(void)&x;"):
            with self.subTest(body=body):
                source = (
                    "_async void task(int c)\n"
                    "{\n"
                    "    int x;\n"
                    "    while (c) {\n"
                    "        _await f();\n"
                    "        " + body + "\n"
                    "    }\n"
                    "}\n"
                )
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(
                    plan,
                    set(),
                    context="a discarded bare &x; value cannot escape across the loop back edge",
                )
                self.assertEqual(set(plan.address_escaped), set())
                self.assert_no_frame_access(result.coro_source, "x")
                self.assertRegex(active_c_text(result.coro_source), r"int\s+x\s*;")
                self.assertRegex(active_c_text(result.coro_source), r"&\s*x")
                self.assert_steps_invariants(result, plan)

        # Passing &x to a function may let the callee retain it; because the loop
        # back edge suspends, the address can outlive the stack frame.
        source = (
            "_async void task(int c)\n"
            "{\n"
            "    int x;\n"
            "    while (c) {\n"
            "        _await f();\n"
            "        use(&x);\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(
            plan,
            {"x"},
            context="&x passed to a call can escape across the loop back-edge suspension",
        )
        self.assertEqual(set(plan.address_escaped), {"x"})
        self.assertRegex(active_c_text(result.coro_source), r"&\s*_ctxgen_priv->x")
        self.assert_steps_invariants(result, plan)

        # Dereferencing &x reads x; it is not a dead pure-address expression.
        deref = (
            "_async void task(int c)\n"
            "{\n"
            "    int x = 0;\n"
            "    while (c) {\n"
            "        _await f();\n"
            "        *&x;\n"
            "    }\n"
            "}\n"
        )
        result = self.assert_ok(deref)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"})
        self.assertEqual(set(plan.address_escaped), {"x"})
        self.assertRegex(active_c_text(result.coro_source), r"&\s*_ctxgen_priv->x")
        self.assert_steps_invariants(result, plan)

    def test_address_taken_between_awaits_is_promoted(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int x = 0;\n"
            "    _await tick();\n"
            "    x = 1;\n"
            "    int *p = &x;\n"
            "    use(p);\n"
            "    _await second();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"x"}, context="address taken after the first await can cross the second await")
        self.assertIn("x", plan.address_escaped)
        self.assertNotIn("p", plan.address_escaped)
        self.assert_frame_access(result.coro_source, "x")
        self.assert_steps_invariants(result, plan)

    def test_var_local_address_after_last_await_is_safe(self):
        cases = [
            (
                "assigned-after-await",
                "_async void task(void)\n"
                "{\n"
                "    _var_local int x = 0;\n"
                "    _await tick();\n"
                "    x = 1;\n"
                "    int *p = &x;\n"
                "    use(p);\n"
                "}\n",
                "x",
            ),
            (
                "receiver-address-after-last-await",
                "_async void task(void)\n"
                "{\n"
                "    _var_local uint8_t flag = _await wait_topic();\n"
                "    if (flag) {\n"
                "        use(1);\n"
                "    }\n"
                "    uint8_t *p = &flag;\n"
                "    use(p);\n"
                "}\n",
                "flag",
            ),
            (
                "bare-address-in-loop",
                "_async void task(int c)\n"
                "{\n"
                "    _var_local int x = 0;\n"
                "    while (c) {\n"
                "        _await f();\n"
                "        &x;\n"
                "    }\n"
                "}\n",
                "x",
            ),
            (
                "void-cast-address-in-loop",
                "_async void task(int c)\n"
                "{\n"
                "    _var_local int x = 0;\n"
                "    while (c) {\n"
                "        _await f();\n"
                "        (void)&x;\n"
                "    }\n"
                "}\n",
                "x",
            ),
            (
                "call-argument-after-last-await",
                "_async void task(void)\n"
                "{\n"
                "    _var_local int x = 0;\n"
                "    _await tick();\n"
                "    x = 1;\n"
                "    use(&x);\n"
                "}\n",
                "x",
            ),
        ]
        for name, source, safe_local in cases:
            with self.subTest(case=name):
                result = self.assert_ok(source)
                plan = self.plan(result)
                self.assert_promoted(plan, set())
                self.assertIn(safe_local, plan.liveness_safe_locals)
                self.assertEqual(set(plan.address_escaped), set(), "address taken after the last await cannot cross a suspension")
                self.assert_no_frame_access(result.coro_source, safe_local)
                self.assertNotIn("_var_local", active_c_text(result.coro_source))
                self.assert_steps_invariants(result, plan)

    def test_var_local_real_cross_suspend_address_still_rejected(self):
        cases = [
            (
                "before-later-await",
                "_async void task(void)\n"
                "{\n"
                "    _var_local int x = 1;\n"
                "    int *p = &x;\n"
                "    use(p);\n"
                "    _await tick();\n"
                "}\n",
            ),
            (
                "in-await-argument",
                "_async void task(void)\n"
                "{\n"
                "    _var_local int x = 1;\n"
                "    _await fill(&x);\n"
                "}\n",
            ),
            (
                "loop-back-edge",
                "_async void task(int c)\n"
                "{\n"
                "    _var_local int x = 0;\n"
                "    while (c) {\n"
                "        _await f();\n"
                "        use(&x);\n"
                "    }\n"
                "}\n",
            ),
            (
                "between-awaits",
                "_async void task(void)\n"
                "{\n"
                "    _var_local int x = 0;\n"
                "    _await tick();\n"
                "    x = 1;\n"
                "    int *p = &x;\n"
                "    use(p);\n"
                "    _await second();\n"
                "}\n",
            ),
        ]
        for name, source in cases:
            with self.subTest(case=name):
                self.assert_error(source, "E3007")


# ---------------------------------------------------------------------------
# Array address escape follows the cross-suspension event model (task-14/task-15)
# ---------------------------------------------------------------------------

class ArrayAddressEscapePrecisionTests(CoTransTestCase):
    """Array decay/subscript is an escape event only when it can cross a suspend.

    Per task-14: an array used (subscript/decay/address) before a later await is
    promoted (E3007 for ``_var_local``); an unused array, an array only used
    after the last await, and ``sizeof(array)`` are not address-escaped.  An
    array used only by liveness after an await is promoted without being listed
    in ``address_escaped``.
    """

    def test_array_used_before_await_decays_and_escapes(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int buf[4];\n"
            "    buf[0] = 1;\n"
            "    _await tick();\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"buf"})
        self.assertEqual(set(plan.address_escaped), {"buf"})
        self.assertEqual(frame_field_names(plan), ["buf"])
        self.assert_frame_access(result.coro_source, "buf")
        self.assertRegex(active_c_text(result.coro_source), r"_ctxgen_priv->buf\s*\[\s*0\s*\]\s*=\s*1\s*;")
        self.assert_steps_invariants(result, plan)

        varlocal = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int buffer[4];\n"
            "    buffer[0] = 1;\n"
            "    _await tick();\n"
            "}\n"
        )
        self.assert_error(varlocal, "E3007")

    def test_unused_and_after_await_array_usage_do_not_escape(self):
        unused = "_async void task(void)\n{\n    int buf[4];\n    _await tick();\n}\n"
        result = self.assert_ok(unused)
        plan = self.plan(result)
        self.assert_promoted(plan, set())
        self.assertEqual(set(plan.address_escaped), set())
        self.assert_no_frame_access(result.coro_source, "buf")
        self.assertRegex(active_c_text(result.coro_source), r"\bint\s+buf\s*\[\s*4\s*\]\s*;")
        self.assert_steps_invariants(result, plan)

        used_after = "_async void task(void)\n{\n    int buf[4];\n    _await tick();\n    use(buf);\n}\n"
        result = self.assert_ok(used_after)
        plan = self.plan(result)
        self.assert_promoted(
            plan,
            {"buf"},
            context="used after the await, so promoted by liveness although the decay is after the last await",
        )
        self.assertEqual(
            set(plan.address_escaped),
            set(),
            "decay after the last await does not make the array address-escaped",
        )
        self.assert_frame_access(result.coro_source, "buf")
        self.assert_steps_invariants(result, plan)

        sizeof_case = (
            "_async void task(void)\n"
            "{\n"
            "    int buf[4];\n"
            "    int n = sizeof(buf);\n"
            "    _await tick();\n"
            "    use(n);\n"
            "}\n"
        )
        result = self.assert_ok(sizeof_case)
        plan = self.plan(result)
        self.assert_promoted(plan, {"n"})
        self.assertEqual(set(plan.address_escaped), set(), "sizeof(array) is not an address-escape event")
        self.assert_no_frame_access(result.coro_source, "buf")
        self.assertRegex(active_c_text(result.coro_source), r"\bint\s+buf\s*\[\s*4\s*\]\s*;")
        self.assertRegex(active_c_text(result.coro_source), r"sizeof\s*\(\s*buf\s*\)")
        self.assert_frame_access(result.coro_source, "n")
        self.assert_steps_invariants(result, plan)

        varlocal_sizeof = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int buffer[4];\n"
            "    int n = sizeof(buffer);\n"
            "    _await tick();\n"
            "    use(n);\n"
            "}\n"
        )
        result = self.assert_ok(varlocal_sizeof)
        plan = self.plan(result)
        self.assert_promoted(plan, {"n"})
        self.assertIn("buffer", plan.liveness_safe_locals)
        self.assertEqual(set(plan.address_escaped), set())
        self.assert_no_frame_access(result.coro_source, "buffer")
        self.assertNotIn("_var_local", active_c_text(result.coro_source))
        self.assert_steps_invariants(result, plan)

    def test_array_address_in_await_argument_still_escapes(self):
        source = (
            "_async void task(void)\n"
            "{\n"
            "    int buf[4];\n"
            "    _await fill(buf);\n"
            "}\n"
        )
        result = self.assert_ok(source)
        plan = self.plan(result)
        self.assert_promoted(plan, {"buf"})
        self.assertIn("buf", plan.address_escaped)
        self.assertRegex(
            active_c_text(result.coro_source),
            r"_co_fill\s*\(\s*co\s*,\s*NULL\s*,\s*_ctxgen_priv->buf\s*\)\s*;",
        )
        self.assert_steps_invariants(result, plan)

        varlocal = (
            "_async void task(void)\n"
            "{\n"
            "    _var_local int buffer[4];\n"
            "    _await fill(buffer);\n"
            "    use(buffer);\n"
            "}\n"
        )
        self.assert_error(varlocal, "E3007")


if __name__ == "__main__":
    unittest.main()
