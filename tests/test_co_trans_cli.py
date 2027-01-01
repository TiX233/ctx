#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Subprocess-level tests for the ``ctx/co_trans.py`` CLI.

Covered contract (``docs/翻译脚本安全与验证.md`` and the CLI contract):

* single-file mode: naming, stdout ``Generated:`` lines, exit codes, UTF-8/CRLF,
  BOM handling, non-ASCII paths, ``--line``, ``--check``, ``--explain``,
  ``--quiet``;
* ``-L`` list mode: BOM/CRLF comments, quoted paths (including spaces and ``#``),
  relative-to-list resolution, duplicate removal preserving order, all-or-nothing
  batches, diagnostics aggregation;
* translation failures poison ``.coro``/``.coro.h`` with a
  ``/* CTX_CO_TRANSLATION_FAILED`` marker, ``#error`` and the full diagnostics
  (single-file and batch), while ``--check`` stays read-only;
* read/decode/missing-source/output-conflict/I-O failures never poison or
  delete existing outputs;
* batch ``-L`` translation failures commit successful outputs, clean no-async
  stale outputs, poison each failed file, aggregate diagnostics and exit 1;
* stale output cleanup for files without ``_async`` (and no deletion for
  ``--check``);
* output path conflicts (``foo.c``/``foo.h``, self-overwriting inputs), illegal
  basenames; failed runs leave no temporary files behind and either poison the
  two outputs (translation failure) or leave them untouched (read/conflict/I-O);
* atomic two-output writes: if one target cannot be replaced, neither output is
  changed and no temporary files remain;
* read/decode/write errors -> E1001, diagnostics on stderr with
  ``file:line:column``, error code and source excerpt, usage errors -> exit 2.

All files are created in per-test temporary directories; the repository is never
written to (the child process runs with bytecode writing disabled).
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

SUPPORT_DIR = Path(__file__).resolve().parent / "support"
if str(SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(SUPPORT_DIR))

from co_testlib import (  # noqa: E402  (import after sys.path bootstrap)
    expected_outputs,
    list_tree,
    read_text,
    run_cli,
    snapshot_tree,
    write_source,
)

SIMPLE_SOURCE = (
    "_async void task(void)\n"
    "{\n"
    "    _await tick();\n"
    "}\n"
)

PLAN_SOURCE = (
    "_async void planned(void)\n"
    "{\n"
    "    _var_local int safe_flag = _await take();\n"
    "    use(safe_flag);\n"
    "    int carried_value = _await fetch();\n"
    "    _await after();\n"
    "    use(carried_value);\n"
    "}\n"
)

BAD_AWAIT_SOURCE = (
    "_async void task(void)\n"
    "{\n"
    "    if (_await tick()) {\n"
    "        return;\n"
    "    }\n"
    "}\n"
)

# The stable prefix of the poisoned-output marker (see POISON_MARKER in co_trans.py).
POISON_PREFIX = "/* CTX_CO_TRANSLATION_FAILED"


def no_async_source(return_value: int = 1) -> str:
    return f"int plain(void)\n{{\n    return {return_value};\n}}\n"


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="co_trans_cli_")
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name).resolve()

    # -- setup helpers -------------------------------------------------------

    def write(self, name: str, source: str, *, encoding: str = "utf-8") -> Path:
        return write_source(self.workspace, name, source, encoding=encoding)

    def write_bytes(self, name: str, data: bytes) -> Path:
        path = self.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def cli(self, *args, cwd: Path | None = None):
        return run_cli(list(args), cwd=self.workspace if cwd is None else cwd, timeout=120)

    def list_workspace(self) -> list[str]:
        return sorted(p.name for p in self.workspace.iterdir())

    def generated_paths(self, proc) -> list[str]:
        """Extract the paths from ``Generated: <path>`` lines, preserving order."""
        paths = []
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith("Generated:"):
                paths.append(stripped.split("Generated:", 1)[1].strip())
        return paths

    @staticmethod
    def basename(path_text: str) -> str:
        return path_text.replace("\\", "/").rsplit("/", 1)[-1]

    # -- assertion helpers ---------------------------------------------------

    def assert_cli_ok(self, proc):
        self.assertEqual(
            proc.returncode,
            0,
            f"CLI failed with exit code {proc.returncode}\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}",
        )
        self.assertNotIn("Traceback (most recent call last)", proc.stderr)

    def assert_cli_fail(
        self, proc, *, code: str | None = None, rc: int = 1,
        allow_generated: bool = False,
    ):
        self.assertEqual(
            proc.returncode,
            rc,
            f"expected exit code {rc}, got {proc.returncode}\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}",
        )
        self.assertNotIn("Traceback (most recent call last)", proc.stderr, "CLI must report diagnostics, not crash")
        if rc == 1:
            self.assertTrue(proc.stderr.strip(), "translation/usage errors must be reported on stderr")
            if not allow_generated:
                self.assertNotIn(
                    "Generated:", proc.stdout,
                    "failed runs must not report generated outputs unless a batch committed successes",
                )
        if code is not None:
            self.assertIn(code, proc.stderr, f"expected diagnostic code {code} in stderr")

    def assert_no_outputs(self, source_path: Path):
        coro, header = expected_outputs(source_path)
        self.assertFalse(coro.exists(), f"unexpected output: {coro}")
        self.assertFalse(header.exists(), f"unexpected output: {header}")

    def assert_poisoned(self, source_path: Path, *, code: str | None = None,
                        extra=(), stale_texts=()):
        """Both outputs must be poison files carrying the marker, #error and diagnostics."""
        coro, header = expected_outputs(source_path)
        for path in (coro, header):
            self.assertTrue(
                path.is_file(),
                f"translation failure must write a poison output: {path}",
            )
            text = read_text(path)
            self.assertTrue(
                text.startswith(POISON_PREFIX),
                f"{path.name} must start with the poison marker {POISON_PREFIX!r}; got:\n{text[:400]}",
            )
            self.assertIn(
                "#error", text,
                f"{path.name} poison output must contain at least one #error:\n{text[:800]}",
            )
            error_lines = [line for line in text.splitlines() if line.lstrip().startswith("#error")]
            self.assertTrue(error_lines, f"{path.name} has no #error line")
            self.assertRegex(
                text,
                r"previous output has been replaced|old generated output|replaced|替换",
                f"{path.name} must explain that the old output was replaced",
            )
            if code is not None:
                self.assertIn(code, text, f"{path.name} poison output must mention {code}")
                self.assertTrue(
                    any(code in line for line in error_lines),
                    f"{path.name} #error line must carry the primary diagnostic code {code}:\n"
                    + "\n".join(error_lines),
                )
            for needle in extra:
                self.assertIn(needle, text, f"{path.name} poison output must mention {needle!r}")
            for stale in stale_texts:
                self.assertNotIn(stale, text, f"{path.name} still contains old output text {stale!r}")

    def assert_no_temp_files(self):
        leftovers = [
            p.relative_to(self.workspace)
            for p in self.workspace.rglob("*")
            if p.is_file() and (p.name.endswith(".tmp") or ".tmp." in p.name or p.name.startswith("."))
        ]
        self.assertEqual(leftovers, [], f"temporary files left behind: {leftovers}")


class CliSingleFileTests(CliTestCase):
    def test_single_file_success_outputs_stdout_and_clean_workspace(self):
        source_path = self.write("hello.c", SIMPLE_SOURCE)
        original = source_path.read_bytes()
        proc = self.cli("hello.c")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        coro, header = expected_outputs(source_path)
        self.assertTrue(coro.is_file())
        self.assertTrue(header.is_file())
        self.assertEqual(source_path.read_bytes(), original, "source file must never be modified")

        coro_text = read_text(coro)
        header_text = read_text(header)
        self.assertEqual(coro_text.splitlines()[0], '#include "hello.c.coro.h"')
        for path, text in ((coro, coro_text), (header, header_text)):
            self.assertNotIn("\r", text, f"{path.name} must use LF line endings")
            self.assertFalse(path.read_bytes().startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a BOM")
        guard = re.search(r"^#ifndef (CTX_CO_[A-Za-z0-9_]+)$", header_text, re.M)
        self.assertIsNotNone(guard, "header guard must start with CTX_CO_ and be a legal identifier")

        self.assertIn("Generated:", proc.stdout)
        self.assertEqual(proc.stdout.count("Generated:"), 2, proc.stdout)
        self.assertIn("hello.c.coro", proc.stdout)
        self.assertIn("hello.c.coro.h", proc.stdout)
        self.assertEqual(
            sorted(p.name for p in self.workspace.iterdir()),
            ["hello.c", "hello.c.coro", "hello.c.coro.h"],
            "only the source and the two outputs may exist (no temp files)",
        )

    def test_relative_subdirectory_and_absolute_input_paths(self):
        source_path = self.write("nested/dir/thing.c", SIMPLE_SOURCE)
        original = source_path.read_bytes()
        relative = os.path.join("nested", "dir", "thing.c")
        proc = self.cli(relative)
        self.assert_cli_ok(proc)
        coro, header = expected_outputs(source_path)
        self.assertTrue(coro.is_file())
        self.assertTrue(header.is_file())
        self.assertIn("thing.c.coro", proc.stdout)
        self.assertIn("thing.c.coro.h", proc.stdout)
        self.assertEqual(source_path.read_bytes(), original)

        # Absolute input path works from the same cwd and overwrites atomically.
        proc = self.cli(str(source_path))
        self.assert_cli_ok(proc)
        self.assertIn("thing.c.coro", proc.stdout)
        self.assertEqual(
            sorted(p.name for p in source_path.parent.iterdir()),
            ["thing.c", "thing.c.coro", "thing.c.coro.h"],
        )

    def test_success_overwrites_existing_outputs_and_leaves_no_temp_files(self):
        source_path = self.write("replace.c", SIMPLE_SOURCE)
        coro, header = expected_outputs(source_path)
        coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
        header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
        proc = self.cli("replace.c")
        self.assert_cli_ok(proc)
        self.assertNotIn("OLD", read_text(coro))
        self.assertNotIn("OLD", read_text(header))
        self.assertEqual(
            sorted(p.name for p in self.workspace.iterdir()),
            ["replace.c", "replace.c.coro", "replace.c.coro.h"],
        )

    def test_utf8_bom_and_crlf_source_produce_utf8_lf_outputs(self):
        source = (
            "// 中文注释 _await 不应触发翻译\r\n"
            "_async void task(void)\r\n"
            "{\r\n"
            '    const char *text = "中文 _await";\r\n'
            "    _await tick();\r\n"
            "    use(text);\r\n"
            "}\r\n"
        )
        source_path = self.write("bom.c", source, encoding="utf-8-sig")
        self.assertTrue(source_path.read_bytes().startswith(b"\xef\xbb\xbf"))
        proc = self.cli("bom.c")
        self.assert_cli_ok(proc)
        coro, header = expected_outputs(source_path)
        for path in (coro, header):
            data = path.read_bytes()
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"), f"{path.name} must not keep the source BOM")
            self.assertNotIn(b"\r", data, f"{path.name} must use LF even for a CRLF source")
            data.decode("utf-8")  # strict UTF-8 validation
        coro_text = read_text(coro)
        self.assertEqual(coro_text.splitlines()[0], '#include "bom.c.coro.h"')
        # Chinese text in a string literal survives as UTF-8; the Chinese
        # comment containing `_await` was read without triggering translation
        # (the run succeeded and generated only the real suspension).
        self.assertIn('"中文 _await"', coro_text)
        self.assertEqual(coro_text.count("co->step = 1;"), 1, "only the real `_await tick()` may create a step")
        header_text = read_text(header)
        self.assertRegex(header_text, r"(?m)^#ifndef CTX_CO_[A-Za-z0-9_]+$")

    def test_non_ascii_and_space_paths_work(self):
        source_path = self.write("中文 目录/任务 文件.c", SIMPLE_SOURCE)
        proc = self.cli(str(source_path))
        self.assert_cli_ok(proc)
        coro, header = expected_outputs(source_path)
        self.assertTrue(coro.is_file())
        self.assertTrue(header.is_file())
        self.assertEqual(read_text(coro).splitlines()[0], '#include "任务 文件.c.coro.h"')
        self.assertIn("任务 文件.c.coro", proc.stdout)
        self.assertRegex(read_text(header), r"(?m)^#ifndef CTX_CO_[A-Za-z0-9_]+$")

        proc = self.cli(str(source_path), "--line")
        self.assert_cli_ok(proc)
        directives = re.findall(r'^[ \t]*#line (\d+) "([^"]*)"$', read_text(coro), re.M)
        self.assertTrue(directives, "--line must emit directives for non-ASCII paths too")
        for number, filename in directives:
            self.assertGreater(int(number), 0)
            self.assertEqual(filename, "任务 文件.c")

    def test_line_option_emits_valid_directives_only_when_requested(self):
        source_path = self.write("lined.c", SIMPLE_SOURCE)
        coro, header = expected_outputs(source_path)

        plain = self.cli("lined.c")
        self.assert_cli_ok(plain)
        self.assertNotIn("#line", read_text(coro), "#line is opt-in")

        proc = self.cli("lined.c", "--line")
        self.assert_cli_ok(proc)
        coro_text = read_text(coro)
        directives = re.findall(r'^[ \t]*#line (\d+) "([^"]*)"$', coro_text, re.M)
        self.assertTrue(directives, "--line must emit #line directives in the implementation")
        for number, filename in directives:
            self.assertGreater(int(number), 0)
            self.assertLessEqual(int(number), 4, "directive line numbers must refer to lines of the 4-line source")
            self.assertEqual(filename, "lined.c", "#line must quote the source basename")
        self.assertTrue({int(number) for number, _ in directives} & {3, 4}, "no directive refers to user code lines")
        self.assertNotIn("#line", read_text(header), "#line belongs to the implementation, not the header")
        self.assertEqual(coro_text.splitlines()[0], '#include "lined.c.coro.h"')
        self.assertEqual(
            sorted(p.name for p in self.workspace.iterdir()),
            ["lined.c", "lined.c.coro", "lined.c.coro.h"],
        )

    def test_line_basename_with_spaces(self):
        source_path = self.write("my task.c", SIMPLE_SOURCE)
        proc = self.cli("my task.c", "--line")
        self.assert_cli_ok(proc)
        coro, _ = expected_outputs(source_path)
        text = read_text(coro)
        directives = re.findall(r'^[ \t]*#line (\d+) "([^"]*)"$', text, re.M)
        self.assertTrue(directives)
        for _, filename in directives:
            self.assertEqual(filename, "my task.c")
        self.assertEqual(text.splitlines()[0], '#include "my task.c.coro.h"')

    def test_check_option_writes_nothing(self):
        source_path = self.write("checked.c", SIMPLE_SOURCE)
        before = snapshot_tree(self.workspace)
        proc = self.cli("checked.c", "--check")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(snapshot_tree(self.workspace), before, "--check must not write any file")
        self.assert_no_outputs(source_path)
        self.assertNotIn("Generated:", proc.stdout)
        self.assertIn("Checked:", proc.stdout, "non-quiet --check reports what it checked")

        # --check --line also stays read-only.
        proc = self.cli("checked.c", "--check", "--line")
        self.assert_cli_ok(proc)
        self.assertEqual(snapshot_tree(self.workspace), before)

    def test_check_never_overwrites_or_deletes_existing_outputs(self):
        source_path = self.write("existing.c", SIMPLE_SOURCE)
        coro, header = expected_outputs(source_path)
        coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
        header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
        before = snapshot_tree(self.workspace)
        proc = self.cli("existing.c", "--check")
        self.assert_cli_ok(proc)
        self.assertEqual(snapshot_tree(self.workspace), before, "--check must leave existing outputs untouched")

        plain_path = self.write("plain.c", no_async_source())
        p_coro, p_header = expected_outputs(plain_path)
        p_coro.write_text("STALE CORO\n", encoding="utf-8", newline="")
        p_header.write_text("STALE HEADER\n", encoding="utf-8", newline="")
        before = snapshot_tree(self.workspace)
        proc = self.cli("plain.c", "--check")
        self.assert_cli_ok(proc)
        self.assertEqual(snapshot_tree(self.workspace), before, "--check must not delete stale outputs")
        self.assertEqual(p_coro.read_text(encoding="utf-8"), "STALE CORO\n")
        self.assertEqual(p_header.read_text(encoding="utf-8"), "STALE HEADER\n")

    def test_quiet_suppresses_success_messages_but_still_writes(self):
        source_path = self.write("quiet.c", SIMPLE_SOURCE)
        proc = self.cli("quiet.c", "--quiet")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stdout.strip(), "", "--quiet must suppress Generated/summary output")
        self.assertEqual(proc.stderr, "")
        coro, header = expected_outputs(source_path)
        self.assertTrue(coro.is_file())
        self.assertTrue(header.is_file())

        proc = self.cli("quiet.c", "--quiet", "--check")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertEqual(proc.stderr, "")

    def test_quiet_failure_still_reports_diagnostics_on_stderr(self):
        bad_path = self.write("bad_quiet.c", BAD_AWAIT_SOURCE)
        proc = self.cli("bad_quiet.c", "--quiet")
        self.assert_cli_fail(proc, code="E3005")
        self.assertEqual(proc.stdout.strip(), "", "--quiet must not print anything to stdout on failure")
        self.assert_poisoned(bad_path, code="E3005")
        self.assert_no_temp_files()

    def test_explain_with_check_prints_plan_without_writing(self):
        source_path = self.write("plan.c", PLAN_SOURCE)
        before = snapshot_tree(self.workspace)
        proc = self.cli("plan.c", "--explain", "--check")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(snapshot_tree(self.workspace), before, "--explain --check must not write files")
        stdout = proc.stdout
        for token in ("planned", "carried_value", "safe_flag", "take", "fetch", "after"):
            self.assertIn(token, stdout, f"--explain output should describe {token!r}:\n{stdout}")
        self.assertIn("promoted", stdout.lower())
        self.assertIn("steps", stdout.lower())
        self.assertIn("var_local_safe", stdout)
        self.assertNotIn("Generated:", stdout)

    def test_explain_prints_plan_alongside_generation(self):
        source_path = self.write("plan2.c", PLAN_SOURCE)
        proc = self.cli("plan2.c", "--explain")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        stdout = proc.stdout
        for token in ("planned", "carried_value", "safe_flag", "take", "fetch", "after"):
            self.assertIn(token, stdout)
        self.assertIn("promoted", stdout.lower())
        self.assertIn("steps", stdout.lower())
        self.assertIn("var_local_safe", stdout)
        self.assertIn("Generated:", stdout, "--explain is an additional report; normal outputs are still generated")
        coro, header = expected_outputs(source_path)
        self.assertTrue(coro.is_file())
        self.assertTrue(header.is_file())

    def test_quiet_explain_still_prints_explain_but_not_generated(self):
        self.write("plan3.c", PLAN_SOURCE)
        proc = self.cli("plan3.c", "--explain", "--quiet")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        stdout = proc.stdout
        self.assertIn("planned", stdout)
        self.assertIn("carried_value", stdout)
        self.assertIn("var_local_safe", stdout)
        self.assertNotIn("Generated:", stdout)
        self.assertNotIn("Summary", stdout)

    def test_no_async_removes_stale_outputs_by_default(self):
        source_path = self.write("plain.c", no_async_source())
        coro, header = expected_outputs(source_path)
        coro.write_text("STALE CORO\n", encoding="utf-8", newline="")
        header.write_text("STALE HEADER\n", encoding="utf-8", newline="")
        proc = self.cli("plain.c")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        self.assertFalse(coro.exists(), "stale .coro must be removed when the source has no _async")
        self.assertFalse(header.exists(), "stale .coro.h must be removed when the source has no _async")
        self.assertNotIn("Generated:", proc.stdout)
        self.assertEqual(self.list_workspace(), ["plain.c"])

    def test_no_async_removes_a_single_stale_output(self):
        source_path = self.write("half.c", no_async_source())
        coro, header = expected_outputs(source_path)
        coro.write_text("STALE CORO\n", encoding="utf-8", newline="")
        proc = self.cli("half.c")
        self.assert_cli_ok(proc)
        self.assertFalse(coro.exists())
        self.assertFalse(header.exists())
        self.assertEqual(self.list_workspace(), ["half.c"])

    def test_no_async_without_stale_outputs_is_a_clean_noop(self):
        source_path = self.write("clean.c", no_async_source())
        before = snapshot_tree(self.workspace)
        proc = self.cli("clean.c")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        self.assertNotIn("Generated:", proc.stdout)
        self.assertEqual(snapshot_tree(self.workspace), before)
        self.assertEqual(self.list_workspace(), ["clean.c"])

    def test_failure_overwrites_existing_outputs_with_poison(self):
        bad_path = self.write("bad.c", BAD_AWAIT_SOURCE)
        original = bad_path.read_bytes()
        coro, header = expected_outputs(bad_path)
        coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
        header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
        proc = self.cli("bad.c")
        self.assert_cli_fail(proc, code="E3005")
        self.assertEqual(proc.stdout, "", "a single-file translation failure must not print to stdout")
        self.assert_poisoned(
            bad_path, code="E3005",
            extra=("bad.c:3:9",),
            stale_texts=("OLD CORO", "OLD HEADER"),
        )
        self.assertEqual(bad_path.read_bytes(), original, "source file must never be modified")
        self.assert_no_temp_files()
        self.assertNotIn("Generated:", proc.stdout)

    def test_failure_creates_poison_outputs_when_none_or_empty_exist(self):
        for name, initial in (("bad_new.c", None), ("bad_empty.c", "")):
            with self.subTest(case=name):
                bad_path = self.write(name, BAD_AWAIT_SOURCE)
                coro, header = expected_outputs(bad_path)
                if initial is not None:
                    coro.write_text(initial, encoding="utf-8", newline="")
                    header.write_text(initial, encoding="utf-8", newline="")
                proc = self.cli(name)
                self.assert_cli_fail(proc, code="E3005")
                self.assertEqual(proc.stdout, "")
                self.assert_poisoned(
                    bad_path, code="E3005",
                    extra=(name,), stale_texts=("OLD CORO", "OLD HEADER"),
                )
                self.assert_no_temp_files()

    def test_failure_diagnostics_include_position_code_and_source_excerpt(self):
        bad_path = self.write("diag.c", BAD_AWAIT_SOURCE)
        proc = self.cli("diag.c")
        self.assert_cli_fail(proc, code="E3005")
        stderr = proc.stderr
        self.assertIn("diag.c:3:9", stderr, f"diagnostic must contain file:line:column token start:\n{stderr}")
        self.assertIn("if (_await tick())", stderr, "diagnostic must include a source line excerpt")
        self.assert_poisoned(
            bad_path, code="E3005",
            extra=("diag.c:3:9",),
        )

        # --check reports the same error without writing/deleting/poisoning anything
        # (the poison outputs already written by the default run stay byte-identical).
        before = snapshot_tree(self.workspace)
        proc = self.cli("diag.c", "--check")
        self.assert_cli_fail(proc, code="E3005")
        self.assertIn("diag.c:3:9", proc.stderr)
        self.assertEqual(proc.stdout.strip(), "", "--check failure must not print Generated/summary")
        self.assertEqual(snapshot_tree(self.workspace), before)

        # A fresh --check failure creates no outputs at all.
        check_bad = self.write("check_bad.c", BAD_AWAIT_SOURCE)
        before = snapshot_tree(self.workspace)
        proc = self.cli("check_bad.c", "--check")
        self.assert_cli_fail(proc, code="E3005")
        self.assertEqual(proc.stdout.strip(), "")
        self.assertEqual(snapshot_tree(self.workspace), before, "--check failure must be read-only")
        self.assert_no_outputs(check_bad)
        self.assert_no_temp_files()

    def test_read_error_missing_input_reports_e1001(self):
        proc = self.cli("missing.c")
        self.assert_cli_fail(proc, code="E1001")
        self.assertIn("missing.c", proc.stderr)
        self.assertEqual(list_tree(self.workspace), [])

    def test_decode_error_reports_e1001_without_outputs(self):
        source_path = self.write_bytes(
            "binary.c",
            b"_async void task(void)\n{\n    /* \xff\xfe invalid utf-8 */\n}\n",
        )
        before = snapshot_tree(self.workspace)
        proc = self.cli("binary.c")
        self.assert_cli_fail(proc, code="E1001")
        self.assertEqual(snapshot_tree(self.workspace), before, "decoding failure must not write outputs or temp files")
        self.assert_no_outputs(source_path)
        self.assert_no_temp_files()

    def test_read_and_decode_errors_preserve_existing_outputs_without_poison(self):
        # A missing source must not overwrite/delete pre-existing outputs or poison them.
        missing = self.workspace / "missing_existing.c"
        m_coro, m_header = expected_outputs(missing)
        m_coro.write_text("OLD MISSING CORO\n", encoding="utf-8", newline="")
        m_header.write_text("OLD MISSING HEADER\n", encoding="utf-8", newline="")
        proc = self.cli("missing_existing.c")
        self.assert_cli_fail(proc, code="E1001")
        self.assertEqual(m_coro.read_text(encoding="utf-8"), "OLD MISSING CORO\n")
        self.assertEqual(m_header.read_text(encoding="utf-8"), "OLD MISSING HEADER\n")
        self.assertNotIn(POISON_PREFIX, m_coro.read_text(encoding="utf-8"))
        self.assertNotIn(POISON_PREFIX, m_header.read_text(encoding="utf-8"))

        # An unreadable/invalid-UTF-8 source with pre-existing outputs likewise
        # must not poison or replace them.
        binary = self.write_bytes(
            "binary_existing.c",
            b"_async void task(void)\n{\n    /* \xff\xfe invalid utf-8 */\n}\n",
        )
        b_coro, b_header = expected_outputs(binary)
        b_coro.write_text("OLD BINARY CORO\n", encoding="utf-8", newline="")
        b_header.write_text("OLD BINARY HEADER\n", encoding="utf-8", newline="")
        before = snapshot_tree(self.workspace)
        proc = self.cli("binary_existing.c")
        self.assert_cli_fail(proc, code="E1001")
        self.assertEqual(snapshot_tree(self.workspace), before,
                         "decode failure must not poison or touch existing outputs")
        self.assertNotIn(POISON_PREFIX, b_coro.read_text(encoding="utf-8"))
        self.assertNotIn(POISON_PREFIX, b_header.read_text(encoding="utf-8"))
        self.assert_no_temp_files()

    def test_output_target_conflict_with_a_directory_is_atomic(self):
        # First sub-case: the .coro target is a directory, a previous header exists.
        source1 = self.write("victim1.c", SIMPLE_SOURCE)
        coro1, header1 = expected_outputs(source1)
        coro1.mkdir()  # cannot be replaced by a file
        header1.write_text("OLD HEADER\n", encoding="utf-8", newline="")
        before1 = snapshot_tree(self.workspace)
        tree_before1 = list_tree(self.workspace)
        proc = self.cli("victim1.c")
        self.assert_cli_fail(proc, code="E1001")
        self.assertEqual(snapshot_tree(self.workspace), before1, "no output may be replaced when one target fails")
        self.assertEqual(list_tree(self.workspace), tree_before1, "temporary files must be cleaned up")
        self.assertTrue(coro1.is_dir())
        self.assertEqual(header1.read_text(encoding="utf-8"), "OLD HEADER\n")

        # Second sub-case: the .coro.h target is a directory, a previous .coro exists.
        source2 = self.write("victim2.c", SIMPLE_SOURCE)
        coro2, header2 = expected_outputs(source2)
        coro2.write_text("OLD CORO\n", encoding="utf-8", newline="")
        header2.mkdir()
        before2 = snapshot_tree(self.workspace)
        tree_before2 = list_tree(self.workspace)
        proc = self.cli("victim2.c")
        self.assert_cli_fail(proc, code="E1001")
        self.assertEqual(snapshot_tree(self.workspace), before2, "the other output must not be replaced when the header target fails")
        self.assertEqual(list_tree(self.workspace), tree_before2, "temporary files must be cleaned up")
        self.assertTrue(header2.is_dir())
        self.assertEqual(coro2.read_text(encoding="utf-8"), "OLD CORO\n")

    def test_output_of_a_previous_translation_cannot_be_used_as_input(self):
        # Inputs whose basename already ends with .coro/.coro.h would either
        # overwrite themselves or alias the header output; both are rejected.
        for name in ("self.c.coro", "self.c.coro.h"):
            with self.subTest(name=name):
                source_path = self.write(name, SIMPLE_SOURCE)
                original = source_path.read_bytes()
                before = snapshot_tree(self.workspace)
                tree_before = list_tree(self.workspace)
                proc = self.cli(name)
                self.assert_cli_fail(proc, code="E1001")
                self.assertEqual(source_path.read_bytes(), original, "the input file must not be overwritten")
                self.assertEqual(snapshot_tree(self.workspace), before, "no output or temp file may be created")
                self.assertEqual(list_tree(self.workspace), tree_before)
                self.assertNotIn("Generated:", proc.stdout)

    def test_usage_errors_exit_with_code_2(self):
        source_path = self.write("usage.c", SIMPLE_SOURCE)
        cases = [
            (),
            ("--bogus", "usage.c"),
            ("usage.c", "extra.c"),
            ("usage.c", "-L", "list.txt"),
            ("-L",),
        ]
        for args in cases:
            with self.subTest(args=args):
                proc = self.cli(*args)
                self.assertEqual(proc.returncode, 2, f"argparse usage error expected exit 2, got {proc.returncode}: {proc.stderr}")
                self.assertTrue(proc.stderr.strip(), "usage errors must be reported on stderr")
                self.assertNotIn("Traceback (most recent call last)", proc.stderr)
                self.assert_no_outputs(source_path)

    def test_quote_in_path_is_rejected_without_writing(self):
        # On Windows a quote cannot appear in a real file name, so use a path
        # that does not exist; either basename validation or the read error must
        # produce E1001 and no output. On POSIX the stronger real-file test
        # below covers actual illegal basenames.
        bad_path = self.workspace / 'bad"name.c'
        proc = self.cli(str(bad_path))
        self.assert_cli_fail(proc, code="E1001")
        self.assertEqual(list_tree(self.workspace), [])

    @unittest.skipIf(os.name == "nt", "Windows forbids quotes/backslashes/newlines in file names")
    def test_illegal_basenames_are_rejected(self):
        for name in ('bad"quote.c', "back\\slash.c", "line\nbreak.c"):
            with self.subTest(name=name):
                source_path = self.write(os.path.join("illegal", name), SIMPLE_SOURCE)
                before = snapshot_tree(self.workspace)
                tree_before = list_tree(self.workspace)
                proc = self.cli(str(source_path))
                self.assert_cli_fail(proc, code="E1001")
                self.assertEqual(snapshot_tree(self.workspace), before, "illegal basename must not create any output")
                self.assertEqual(list_tree(self.workspace), tree_before, "illegal basename must not leave temp files")
                self.assertNotIn("Generated:", proc.stdout)


class CliBatchTests(CliTestCase):
    def make_list(self, name: str, lines: list[str], *, encoding: str = "utf-8-sig") -> Path:
        content = "\r\n".join(lines) + "\r\n"
        return self.write(name, content, encoding=encoding)

    def test_list_features_bom_crlf_comments_quotes_relative_paths_and_dedup(self):
        first = self.write("src/first.c", SIMPLE_SOURCE)
        second = self.write("src/second file.c", SIMPLE_SOURCE)
        third = self.write("src/third # hash.c", SIMPLE_SOURCE)
        quoted = self.write("src/quote's file.c", SIMPLE_SOURCE)
        list_path = self.make_list(
            "lists/files.txt",
            [
                "# files for translation",
                "",
                "../src/first.c",
                '"../src/second file.c"',
                "'../src/third # hash.c'",
                '"../src/quote\'s file.c"',
                "../src/./first.c",
                "   # indented comment",
                "",
            ],
        )
        self.assertTrue(list_path.read_bytes().startswith(b"\xef\xbb\xbf"))
        originals = {path: path.read_bytes() for path in (first, second, third, quoted)}

        # Run from the repository root with an absolute list path: entries must
        # resolve relative to the list file, never relative to the cwd.
        proc = self.cli("-L", str(list_path), cwd=Path(__file__).resolve().parent.parent)
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        for path in (first, second, third, quoted):
            coro, header = expected_outputs(path)
            self.assertTrue(coro.is_file(), f"missing output for {path.name}")
            self.assertTrue(header.is_file(), f"missing header for {path.name}")
            self.assertEqual(path.read_bytes(), originals[path], "batch translation must not modify sources")
            self.assertEqual(read_text(coro).splitlines()[0], f'#include "{header.name}"')
        unique_sources = [first, second, third, quoted]
        generated = [self.basename(text) for text in self.generated_paths(proc)]
        self.assertEqual(len(generated), 2 * len(unique_sources), f"unexpected Generated lines:\n{proc.stdout}")
        expected_names = []
        for path in unique_sources:
            coro, header = expected_outputs(path)
            expected_names.extend([coro.name, header.name])
        for name in expected_names:
            self.assertEqual(generated.count(name), 1, f"{name} must be reported exactly once (dedup): {generated}")
        self.assertEqual(sorted(generated), sorted(expected_names))
        self.assertRegex(proc.stdout, r"(?i)summary")
        coro_positions = [generated.index(expected_outputs(path)[0].name) for path in unique_sources]
        self.assertEqual(coro_positions, sorted(coro_positions), "first occurrence order must follow the list order")
        # first.c is listed twice but appears exactly once in the output.
        self.assertEqual(generated.count(expected_outputs(first)[0].name), 1)

        # Running with a relative list path from the workspace also works.
        proc = self.cli("-L", os.path.join("lists", "files.txt"))
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")

    def test_list_with_no_async_cleans_stale_outputs_and_generates_others(self):
        good = self.write("src/good.c", SIMPLE_SOURCE)
        plain = self.write("src/plain.c", no_async_source())
        p_coro, p_header = expected_outputs(plain)
        p_coro.write_text("STALE CORO\n", encoding="utf-8", newline="")
        p_header.write_text("STALE HEADER\n", encoding="utf-8", newline="")
        list_path = self.make_list("files.txt", ["src/good.c", "src/plain.c"])
        proc = self.cli("-L", str(list_path))
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        good_coro, good_header = expected_outputs(good)
        self.assertTrue(good_coro.is_file())
        self.assertTrue(good_header.is_file())
        self.assertFalse(p_coro.exists(), "successful batch must clean stale outputs of no-async files")
        self.assertFalse(p_header.exists())
        self.assertEqual(self.list_workspace(), ["files.txt", "src"])
        self.assertEqual(sorted(p.name for p in (self.workspace / "src").iterdir()), ["good.c", "good.c.coro", "good.c.coro.h", "plain.c"])

    def test_batch_translation_failures_commit_successes_and_poison_failures(self):
        good = self.write("src/good.c", SIMPLE_SOURCE)
        bad_await = self.write("src/bad_await.c", BAD_AWAIT_SOURCE)
        bad_typedef = self.write(
            "src/bad_typedef.c",
            "_async void task(void)\n{\n    typedef int local_t;\n    _await tick();\n}\n",
        )
        plain = self.write("src/plain.c", no_async_source())
        p_coro, p_header = expected_outputs(plain)
        p_coro.write_text("STALE CORO\n", encoding="utf-8", newline="")
        p_header.write_text("STALE HEADER\n", encoding="utf-8", newline="")
        good_coro, good_header = expected_outputs(good)
        good_coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
        good_header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
        list_path = self.make_list(
            "files.txt",
            ["src/good.c", "src/plain.c", "src/bad_await.c", "src/bad_typedef.c"],
        )
        originals = {path: path.read_bytes() for path in (good, plain, bad_await, bad_typedef)}
        bad_await_coro, bad_await_header = expected_outputs(bad_await)
        bad_typedef_coro, bad_typedef_header = expected_outputs(bad_typedef)
        proc = self.cli("-L", str(list_path))
        self.assert_cli_fail(proc, allow_generated=True)
        # Successful entries are reported normally, in list order; failed entries
        # are never reported as Generated.
        generated = [self.basename(text) for text in self.generated_paths(proc)]
        self.assertEqual(
            sorted(generated),
            sorted([good_coro.name, good_header.name]),
            f"only the successful file may be reported as Generated:\n{proc.stdout}",
        )
        self.assertRegex(proc.stdout, r"No async functions:[^\n]*plain\.c")
        self.assertLess(
            proc.stdout.find("Generated:"), proc.stdout.find("No async functions:"),
            "successful outputs must be reported in list order",
        )
        self.assertIn("Summary", proc.stdout, f"batch summary missing:\n{proc.stdout}")
        self.assertRegex(proc.stdout, r"\b2 failed\b", f"summary must report 2 failures:\n{proc.stdout}")
        self.assertRegex(proc.stdout, r"\b2 poisoned\b", f"summary must report 2 poisoned outputs:\n{proc.stdout}")
        self.assertNotIn("0 failed", proc.stdout)

        # Aggregated diagnostics mention every failing file and its code.
        for token in ("bad_await.c", "bad_typedef.c", "E3005", "E3004"):
            self.assertIn(token, proc.stderr, f"batch stderr should aggregate diagnostics ({token} missing):\n{proc.stderr}")

        # Successful outputs are regenerated; no-async stale outputs are removed.
        self.assertTrue(good_coro.is_file())
        self.assertTrue(good_header.is_file())
        self.assertEqual(
            read_text(good_coro).splitlines()[0], '#include "good.c.coro.h"',
            "successful batch entries must be committed normally",
        )
        self.assertNotIn("OLD CORO", read_text(good_coro))
        self.assertNotIn("OLD HEADER", read_text(good_header))
        self.assertNotIn(POISON_PREFIX, read_text(good_coro))
        self.assertFalse(p_coro.exists(), "no-async stale .coro must be cleaned in a failing batch")
        self.assertFalse(p_header.exists(), "no-async stale .coro.h must be cleaned in a failing batch")

        # Each failed file gets its own poison pair instead of its old output.
        self.assert_poisoned(bad_await, code="E3005", extra=("bad_await.c",))
        self.assert_poisoned(bad_typedef, code="E3004", extra=("bad_typedef.c",))
        self.assertFalse(bad_await_coro.read_text(encoding="utf-8").startswith("#include"))
        self.assertFalse(bad_typedef_header.read_text(encoding="utf-8").startswith("#ifndef"))
        for path, original in originals.items():
            self.assertEqual(path.read_bytes(), original, f"batch modified source {path.name}")
        self.assert_no_temp_files()

    def test_batch_quiet_failure_poisons_with_empty_stdout(self):
        good = self.write("src/good.c", SIMPLE_SOURCE)
        bad = self.write("src/bad.c", BAD_AWAIT_SOURCE)
        list_path = self.make_list("files.txt", ["src/good.c", "src/bad.c"])
        proc = self.cli("-L", str(list_path), "--quiet")
        self.assert_cli_fail(proc, code="E3005", allow_generated=True)
        self.assertEqual(proc.stdout.strip(), "", "--quiet batch failure must keep stdout empty")
        good_coro, good_header = expected_outputs(good)
        self.assertTrue(good_coro.is_file() and good_header.is_file(),
                        "successful entries must still be committed with --quiet")
        self.assert_poisoned(bad, code="E3005")
        self.assert_no_temp_files()

    def test_batch_success_plus_poison_commit_io_failure_rolls_back(self):
        """If the combined success/poison transaction cannot commit, nothing is written."""
        good = self.write("src/good.c", SIMPLE_SOURCE)
        bad = self.write("src/bad.c", BAD_AWAIT_SOURCE)
        good_coro, good_header = expected_outputs(good)
        b_coro, b_header = expected_outputs(bad)
        good_coro.write_text("OLD GOOD CORO\n", encoding="utf-8", newline="")
        good_header.mkdir()  # target cannot be replaced by a file
        b_coro.write_text("OLD BAD CORO\n", encoding="utf-8", newline="")
        b_header.write_text("OLD BAD HEADER\n", encoding="utf-8", newline="")
        list_path = self.make_list("files.txt", ["src/good.c", "src/bad.c"])
        before = snapshot_tree(self.workspace)
        tree_before = list_tree(self.workspace)
        proc = self.cli("-L", str(list_path))
        self.assert_cli_fail(proc, code="E1001")
        self.assertNotIn("Generated:", proc.stdout,
                         "a failed commit must not report successful outputs")
        self.assertEqual(snapshot_tree(self.workspace), before,
                         "failed combined commit must roll back every success/poison write")
        self.assertEqual(list_tree(self.workspace), tree_before,
                         "failed combined commit must not leave temporary files")
        self.assertTrue(good_header.is_dir())
        self.assertEqual(good_coro.read_text(encoding="utf-8"), "OLD GOOD CORO\n")
        self.assertEqual(b_coro.read_text(encoding="utf-8"), "OLD BAD CORO\n")
        self.assertEqual(b_header.read_text(encoding="utf-8"), "OLD BAD HEADER\n")
        self.assertNotIn(POISON_PREFIX, b_coro.read_text(encoding="utf-8"))
        self.assertNotIn(POISON_PREFIX, b_header.read_text(encoding="utf-8"))
        self.assert_no_temp_files()

    def test_failure_poison_write_io_error_reports_e1001_and_preserves_old_outputs(self):
        """A translation failure whose poison write hits a directory target still exits 1 with E1001."""
        cases = [
            ("coro-target-dir", "bad_coro_dir.c", "coro"),
            ("header-target-dir", "bad_header_dir.c", "header"),
        ]
        for name, filename, target_kind in cases:
            with self.subTest(case=name):
                bad = self.write(filename, BAD_AWAIT_SOURCE)
                coro, header = expected_outputs(bad)
                if target_kind == "coro":
                    coro.mkdir()
                    header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
                else:
                    coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
                    header.mkdir()
                before = snapshot_tree(self.workspace)
                tree_before = list_tree(self.workspace)
                proc = self.cli(filename)
                self.assert_cli_fail(proc, code="E1001")
                self.assertEqual(proc.stdout, "", "failed poison write must not print to stdout")
                self.assertEqual(snapshot_tree(self.workspace), before,
                                 "failed poison write must preserve/roll back old outputs")
                self.assertEqual(list_tree(self.workspace), tree_before,
                                 "failed poison write must not leave temporary files")
                if target_kind == "coro":
                    self.assertTrue(coro.is_dir())
                    self.assertEqual(header.read_text(encoding="utf-8"), "OLD HEADER\n")
                    self.assertNotIn(POISON_PREFIX, header.read_text(encoding="utf-8"))
                else:
                    self.assertEqual(coro.read_text(encoding="utf-8"), "OLD CORO\n")
                    self.assertNotIn(POISON_PREFIX, coro.read_text(encoding="utf-8"))
                    self.assertTrue(header.is_dir())
                self.assert_no_temp_files()

    def test_batch_relative_entries_resolve_against_list_directory(self):
        src = self.write("deep/tree/target.c", SIMPLE_SOURCE)
        list_path = self.make_list("conf/files.txt", ["../deep/tree/target.c"])
        proc = self.cli("-L", "conf/files.txt")
        self.assert_cli_ok(proc)
        coro, header = expected_outputs(src)
        self.assertTrue(coro.is_file())
        self.assertTrue(header.is_file())

    def test_batch_line_option_applies_to_all_outputs(self):
        one = self.write("one.c", SIMPLE_SOURCE)
        two = self.write("two.c", SIMPLE_SOURCE)
        list_path = self.make_list("files.txt", ["one.c", "two.c"])
        proc = self.cli("-L", str(list_path), "--line")
        self.assert_cli_ok(proc)
        for source_path in (one, two):
            coro, _ = expected_outputs(source_path)
            directives = re.findall(r'^[ \t]*#line (\d+) "([^"]*)"$', read_text(coro), re.M)
            self.assertTrue(directives, f"missing #line directives in {coro.name}")
            for number, filename in directives:
                self.assertGreater(int(number), 0)
                self.assertEqual(filename, source_path.name)

    def test_batch_quiet_and_check_options(self):
        src = self.write("src/one.c", SIMPLE_SOURCE)
        list_path = self.make_list("files.txt", ["src/one.c"])

        proc = self.cli("-L", str(list_path), "--quiet")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stdout.strip(), "", "--quiet must suppress per-file Generated and Summary output")
        self.assertTrue(expected_outputs(src)[0].is_file())

        other = self.write("src/two.c", SIMPLE_SOURCE)
        list_path2 = self.make_list("files2.txt", ["src/two.c"])
        before = snapshot_tree(self.workspace)
        proc = self.cli("-L", str(list_path2), "--check")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        self.assertIn("Checked", proc.stdout)
        self.assertFalse(expected_outputs(other)[0].exists(), "--check batch must not write")
        self.assertEqual(snapshot_tree(self.workspace), before)

        proc = self.cli("-L", str(list_path2), "--check", "--quiet")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stdout.strip(), "")

    def test_batch_explain_with_check_prints_all_plans_without_writing(self):
        one = self.write("one.c", PLAN_SOURCE.replace("planned", "first_plan"))
        two = self.write("two.c", PLAN_SOURCE.replace("planned", "second_plan"))
        list_path = self.make_list("files.txt", ["one.c", "two.c"])
        before = snapshot_tree(self.workspace)
        proc = self.cli("-L", str(list_path), "--explain", "--check")
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(snapshot_tree(self.workspace), before, "--explain --check must not write anything")
        for token in ("first_plan", "second_plan", "carried_value", "safe_flag", "var_local_safe"):
            self.assertIn(token, proc.stdout)
        self.assertNotIn("Generated:", proc.stdout)
        self.assertFalse(expected_outputs(one)[0].exists())
        self.assertFalse(expected_outputs(two)[0].exists())

    def test_batch_failure_in_check_mode_writes_nothing(self):
        good = self.write("good.c", SIMPLE_SOURCE)
        bad = self.write("bad.c", BAD_AWAIT_SOURCE)
        list_path = self.make_list("files.txt", ["good.c", "bad.c"])
        before = snapshot_tree(self.workspace)
        proc = self.cli("-L", str(list_path), "--check")
        self.assert_cli_fail(proc, code="E3005")
        self.assertEqual(proc.stdout.strip(), "", "--check batch failure must not print Generated/summary")
        self.assertEqual(snapshot_tree(self.workspace), before)
        self.assert_no_outputs(good)
        self.assert_no_outputs(bad)
        self.assert_no_temp_files()

    def test_batch_output_conflict_between_foo_c_and_foo_h(self):
        foo_c = self.write("foo.c", SIMPLE_SOURCE)
        foo_h = self.write("foo.h", SIMPLE_SOURCE)
        # Preexisting target: conflict detection must happen before any write.
        existing_coro, existing_header = expected_outputs(foo_c)
        existing_coro.write_text("OLD CORO\n", encoding="utf-8", newline="")
        existing_header.write_text("OLD HEADER\n", encoding="utf-8", newline="")
        list_path = self.make_list("files.txt", ["foo.c", "foo.h"])
        before = snapshot_tree(self.workspace)
        tree_before = list_tree(self.workspace)
        proc = self.cli("-L", str(list_path))
        self.assert_cli_fail(proc, code="E1001")
        stderr = proc.stderr
        self.assertTrue(
            "conflict" in stderr.lower() or "冲突" in stderr,
            f"stderr should explain the output path conflict:\n{stderr}",
        )
        self.assertIn("foo.c.coro", stderr)
        self.assertEqual(snapshot_tree(self.workspace), before, "conflicting batch must not write or delete anything")
        self.assertEqual(list_tree(self.workspace), tree_before)
        self.assertEqual(existing_coro.read_text(encoding="utf-8"), "OLD CORO\n")
        self.assertEqual(existing_header.read_text(encoding="utf-8"), "OLD HEADER\n")

    def test_batch_different_directories_do_not_conflict(self):
        foo_c = self.write("dir_a/foo.c", SIMPLE_SOURCE)
        foo_h = self.write("dir_b/foo.h", SIMPLE_SOURCE)
        list_path = self.make_list("files.txt", ["dir_a/foo.c", "dir_b/foo.h"])
        proc = self.cli("-L", str(list_path))
        self.assert_cli_ok(proc)
        coro_a, header_a = expected_outputs(foo_c)
        coro_b, header_b = expected_outputs(foo_h)
        for path in (coro_a, header_a, coro_b, header_b):
            self.assertTrue(path.is_file(), f"missing {path}")
        self.assertNotEqual(coro_a, coro_b)
        self.assertEqual(read_text(coro_a).splitlines()[0], '#include "foo.c.coro.h"')
        self.assertEqual(read_text(coro_b).splitlines()[0], '#include "foo.c.coro.h"')

    def test_missing_list_file_is_e1001(self):
        proc = self.cli("-L", "no_such_list.txt")
        self.assert_cli_fail(proc, code="E1001")
        self.assertIn("no_such_list.txt", proc.stderr)
        self.assertEqual(list_tree(self.workspace), [])

    def test_list_referencing_missing_source_is_all_or_nothing(self):
        good = self.write("good.c", SIMPLE_SOURCE)
        good_coro, good_header = expected_outputs(good)
        good_coro.write_text("OLD GOOD CORO\n", encoding="utf-8", newline="")
        good_header.write_text("OLD GOOD HEADER\n", encoding="utf-8", newline="")
        list_path = self.make_list("files.txt", ["good.c", "no_such_source.c"])
        before = snapshot_tree(self.workspace)
        proc = self.cli("-L", str(list_path))
        self.assert_cli_fail(proc, code="E1001")
        self.assertIn("no_such_source.c", proc.stderr)
        self.assertEqual(snapshot_tree(self.workspace), before,
                         "no output may be written, poisoned or deleted when a list entry is missing")
        self.assertEqual(good_coro.read_text(encoding="utf-8"), "OLD GOOD CORO\n")
        self.assertEqual(good_header.read_text(encoding="utf-8"), "OLD GOOD HEADER\n")
        self.assertNotIn(POISON_PREFIX, good_coro.read_text(encoding="utf-8"))
        self.assertNotIn("Generated:", proc.stdout)
        self.assert_no_temp_files()

    def test_empty_or_comment_only_list_is_a_noop(self):
        empty = self.make_list("empty.txt", [])
        proc = self.cli("-L", str(empty))
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(list_tree(self.workspace), ["empty.txt"])

        comments = self.make_list("comments.txt", ["# only comments", "", "   # another"])
        proc = self.cli("-L", str(comments))
        self.assert_cli_ok(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(list_tree(self.workspace), ["comments.txt", "empty.txt"])

    def test_undecodable_list_file_is_e1001(self):
        list_path = self.write_bytes("bad_list.txt", b"good.c\n\xff\xfe\n")
        proc = self.cli("-L", str(list_path))
        self.assert_cli_fail(proc, code="E1001")
        self.assertIn("bad_list.txt", proc.stderr)


if __name__ == "__main__":
    unittest.main()
