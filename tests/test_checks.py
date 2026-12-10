"""The check runner on a repository that is not Python: setup, caps, consoles, caches, process trees.

These are the Flyspace findings (a Node consumer on Windows, 2026-10-18): a check named by a
bare ``npm`` cannot start, a fresh worktree has no ``node_modules``, a 64 KB cap turns a
passing vitest run into ``error``, a cp1252 console crashes on a tick after the verdict is
recorded, and a timeout leaves npm's children alive. ``docs/CONSUMERS.md`` is the user's side.
"""

import contextlib
import hashlib
import io
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from syberlabs import checks as runner
from syberlabs.build import Kit, default_contract, detect_checks
from syberlabs import cli as cli_module
from syberlabs.cli import main as cli
from syberlabs.evolution import DEFAULTS, MAX_TAIL_CHARS

PY = sys.executable
GIT_ENV = {"GIT_AUTHOR_NAME": "dev", "GIT_AUTHOR_EMAIL": "dev@example.test",
           "GIT_COMMITTER_NAME": "dev", "GIT_COMMITTER_EMAIL": "dev@example.test"}
# A test script that writes more than the old 65,536-byte default and succeeds, like vitest does.
LOUD_PACKAGE = {"name": "loud", "version": "1.0.0", "private": True,
                "scripts": {"test": "node -e \"process.stdout.write('x'.repeat(120000))\""}}


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def alive(pid: int) -> bool:
    if runner.WINDOWS:
        # ``os.kill(pid, 0)`` terminates on Windows; ask the task list instead.
        listed = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in listed
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Fixture(unittest.TestCase):
    """A one-file repository with no ``tests/`` directory, so detection is not Python's."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "project"
        self.root.mkdir()
        (self.root / "README.md").write_text("# fixture\n")

    def commit(self):
        git(self.root.parent, "init", "-q", "-b", "main", str(self.root))
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "initial")

    def kit(self, contract, actor="dev@example.test"):
        home = self.root / ".syberlabs"
        (home / "contracts").mkdir(parents=True, exist_ok=True)
        (home / "contracts" / f"{contract['id']}.v{contract['version']}.json").write_text(json.dumps(contract))
        kit = Kit.local(home, self.root, actor=actor)
        self.addCleanup(kit.close)
        return kit

    def contract(self, checks, **evaluation):
        doc = default_contract(self.root)
        doc["evolution"]["evaluation"] = {"checks": checks, "required": sorted(checks), **evaluation}
        return doc

    def verdict(self, contract, version=1):
        contract["version"] = version
        thread = self.kit(contract).start("Touch the README", contract=f"{contract['id']}.v{version}")
        thread.propose(changes={"README.md": f"# fixture\n\nedit {version}\n"})
        return thread.check("c1")


class NodeRepository(Fixture):
    def setUp(self):
        super().setUp()
        (self.root / "package.json").write_text(json.dumps(LOUD_PACKAGE))
        self.commit()
        self.found = detect_checks(self.root)
        if "install" not in self.found:
            self.skipTest("no npm on PATH; detect_checks wrote no Node check")

    def test_the_default_cap_fits_a_real_test_runner_and_a_declared_cap_still_binds(self):
        """120 KB of passing output is ``passed`` by default and ``error`` under an explicit 65,536."""
        self.assertEqual(DEFAULTS["max_output_bytes"], 1_048_576)
        self.assertTrue(Path(self.found["tests"]["argv"][0]).is_absolute())
        self.assertEqual(self.found["install"]["argv"][1], "install")  # no lockfile, so not ``npm ci``
        verdict = self.verdict(self.contract(self.found))
        self.assertEqual([(c.name, c.state) for c in verdict.checks], [("install", "passed"), ("tests", "passed")],
                         [c.output_tail for c in verdict.checks])
        self.assertTrue(verdict.acceptable)
        strict = self.verdict(self.contract(self.found, max_output_bytes=65_536), version=2)
        states = {c.name: c.state for c in strict.checks}
        self.assertEqual(states["tests"], "error")
        self.assertIn("output exceeded 65536 bytes", [c for c in strict.checks if c.name == "tests"][0].output_tail)


class SetupConvention(Fixture):
    GENERATE = [PY, "-c", "open('generated.txt', 'w').write('made by setup')"]
    NEEDS = [PY, "-c", "import sys; sys.exit(0 if open('generated.txt').read() == 'made by setup' else 3)"]

    def setUp(self):
        super().setUp()
        self.commit()

    def test_a_check_named_setup_runs_first_whatever_the_declaration_order(self):
        """Contracts are stored canonical, and the runner sorts: ``setup`` precedes ``tests``."""
        verdict = self.verdict(self.contract({"tests": {"argv": self.NEEDS}, "setup": {"argv": self.GENERATE}}))
        self.assertEqual([(c.name, c.state) for c in verdict.checks], [("setup", "passed"), ("tests", "passed")])
        self.assertTrue(verdict.acceptable)

    def test_without_setup_the_dependent_check_fails_on_its_own(self):
        verdict = self.verdict(self.contract({"tests": {"argv": self.NEEDS}}))
        self.assertEqual([(c.name, c.state) for c in verdict.checks], [("tests", "failed")])

    def test_a_failing_setup_marks_every_later_check_setup_failed_without_running_it(self):
        ran = self.root.parent / "ran.txt"
        checks = {"install": {"argv": [PY, "-c", "import sys; print('no lockfile'); sys.exit(1)"]},
                  "tests": {"argv": [PY, "-c", f"open({str(ran)!r}, 'w').write('ran')"]},
                  "typecheck": {"argv": [PY, "-c", "pass"]}}
        verdict = self.verdict(self.contract(checks))
        self.assertEqual([(c.name, c.state) for c in verdict.checks],
                         [("install", "failed"), ("tests", "error"), ("typecheck", "error")])
        self.assertEqual([c.output_tail for c in verdict.checks[1:]], ["setup_failed", "setup_failed"])
        self.assertEqual([c.duration_ms for c in verdict.checks[1:]], [0, 0])
        self.assertFalse(ran.exists(), "a check after a failed setup must not start")
        self.assertFalse(verdict.acceptable)
        self.assertEqual(verdict.reason, "candidate_check_failed:install")


class Runner(unittest.TestCase):
    def test_timeout_ends_the_whole_process_tree(self):
        """A check that spawned a grandchild leaves nothing behind after ``timed_out``."""
        script = textwrap.dedent("""\
            import subprocess, sys
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            print(child.pid, flush=True)
            child.wait()
            """)
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "check.log"
            result = runner.run_check([PY, "-c", script], Path(folder), dict(os.environ), 1, 1_000_000, log)
            self.assertEqual(result["state"], "timed_out")
            grandchild = int(log.read_text().split()[0])
        deadline = time.monotonic() + 10
        while alive(grandchild) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(alive(grandchild), f"grandchild {grandchild} survived the timeout")

    def test_the_scrubbed_environment_keeps_the_package_caches_and_nothing_else(self):
        fake = {"PATH": "p", "APPDATA": "a", "LOCALAPPDATA": "l", "USERPROFILE": "u", "XDG_CACHE_HOME": "x",
                "GOPATH": "g", "CARGO_HOME": "c", "npm_config_cache": "n", "HOME": "/real/home",
                "AWS_SECRET_ACCESS_KEY": "no", "NODE_AUTH_TOKEN": "no", "SSH_AUTH_SOCK": "no"}
        with patch.dict(os.environ, fake, clear=True):
            env = runner._environment(Path("/tmp/home"), "c1")
        self.assertEqual(env["HOME"], str(Path("/tmp/home")))
        self.assertEqual((env["GOPATH"], env["CARGO_HOME"], env["npm_config_cache"]), ("g", "c", "n"))
        if runner.WINDOWS:
            self.assertEqual((env["APPDATA"], env["LOCALAPPDATA"], env["USERPROFILE"]), ("a", "l", "u"))
            self.assertNotIn("XDG_CACHE_HOME", env)
        else:
            self.assertEqual(env["XDG_CACHE_HOME"], "x")
            self.assertTrue({"APPDATA", "LOCALAPPDATA", "USERPROFILE"}.isdisjoint(env))
        self.assertTrue({"AWS_SECRET_ACCESS_KEY", "NODE_AUTH_TOKEN", "SSH_AUTH_SOCK"}.isdisjoint(env))

    def test_the_operator_allow_list_reaches_a_critic_check_and_no_other(self):
        """``SYBERLABS_CHECK_ENV`` names what a critic may see; a set name passes, an unset one does not."""
        listed = "ANTHROPIC_API_KEY, SYBERLABS_CRITIC_MODEL,SYBERLABS_CRITIC_EFFORT,HOME,PATH,SYBERLABS_CHECK_ENV,,"
        fake = {"PATH": "p", "HOME": "/real/home", "ANTHROPIC_API_KEY": "sk-test-not-a-key",
                "SYBERLABS_CRITIC_MODEL": "claude-x", "SYBERLABS_CHECK_ENV": listed, "AWS_SECRET_ACCESS_KEY": "no"}
        with patch.dict(os.environ, fake, clear=True):
            base = runner._environment(Path("/tmp/home"), "c1")
            seen = {name: runner._passthrough(name, base) for name in ("critic", "critic.model", "tests", "critical", "setup")}
        self.assertEqual(seen["critic.model"], {"ANTHROPIC_API_KEY": "sk-test-not-a-key", "SYBERLABS_CRITIC_MODEL": "claude-x"})
        self.assertEqual(seen["critic"], seen["critic.model"])
        self.assertEqual((seen["tests"], seen["critical"], seen["setup"]), ({}, {}, {}))
        # the base environment is untouched, and a listed name cannot replace a scrubbed value
        self.assertNotIn("ANTHROPIC_API_KEY", base)
        self.assertEqual({**base, **seen["critic"]}["HOME"], str(Path("/tmp/home")))
        self.assertNotIn("SYBERLABS_CHECK_ENV", {**base, **seen["critic"]})

    def test_without_the_allow_list_a_critic_sees_the_scrubbed_environment_only(self):
        for fake in ({"PATH": "p", "ANTHROPIC_API_KEY": "sk-test-not-a-key"},
                     {"PATH": "p", "ANTHROPIC_API_KEY": "sk-test-not-a-key", "SYBERLABS_CHECK_ENV": ""},
                     {"PATH": "p", "ANTHROPIC_API_KEY": "sk-test-not-a-key", "SYBERLABS_CHECK_ENV": " , "}):
            with patch.dict(os.environ, fake, clear=True):
                base = runner._environment(Path("/tmp/home"), "c1")
                self.assertEqual(runner._passthrough("critic.model", base), {}, fake)
            self.assertNotIn("ANTHROPIC_API_KEY", base)


class CredentialPassthrough(Fixture):
    """Through the host: a critic check sees an allow-listed variable, ``tests`` does not, the record never does."""

    SECRET = "sk-test-not-a-real-key-7f3a"
    PROBE = textwrap.dedent("""\
        import json, os, sys
        name = "ANTHROPIC_" + "API_KEY"   # spelled apart so the name is not in this program's text either
        open(sys.argv[1], "w").write(os.environ.get(name, "<unset>") + "|" + os.environ.get("SYBERLABS_CRITIC_EFFORT", "<unset>"))
        if sys.argv[2] == "critic":
            json.load(sys.stdin)
            print(json.dumps({"version": 1, "reviewer": {"name": "probe", "revision": "1"}, "findings": [], "summary": "probed"}))
        """)

    def test_a_critic_sees_the_credential_and_tests_does_not_and_nothing_is_recorded(self):
        self.commit()
        outside = self.root.parent
        probe = outside / "probe.py"          # named by an absolute path outside the scope, as docs/CRITIC.md requires
        probe.write_text(self.PROBE)
        critic_saw, tests_saw = outside / "critic_saw.txt", outside / "tests_saw.txt"
        checks = {"critic.probe": {"argv": [PY, str(probe), str(critic_saw), "critic"]},
                  "tests": {"argv": [PY, str(probe), str(tests_saw), "tests"]}}
        listed = {"SYBERLABS_CHECK_ENV": "ANTHROPIC_API_KEY,SYBERLABS_CRITIC_EFFORT", "ANTHROPIC_API_KEY": self.SECRET}
        with patch.dict(os.environ, listed):
            os.environ.pop("SYBERLABS_CRITIC_EFFORT", None)
            verdict = self.verdict(self.contract(checks))
        self.assertEqual([(c.name, c.state) for c in verdict.checks], [("critic.probe", "passed"), ("tests", "passed")],
                         [c.output_tail for c in verdict.checks])
        self.assertTrue(verdict.acceptable)
        self.assertEqual(critic_saw.read_text(), self.SECRET + "|<unset>")   # listed and set: passed; listed and unset: not
        self.assertEqual(tests_saw.read_text(), "<unset>|<unset>")
        for check in verdict.checks:
            self.assertNotIn(self.SECRET, check.output_tail)
        recorded = [path for path in (self.root / ".syberlabs").rglob("*") if path.is_file()]
        self.assertTrue(recorded)
        for path in recorded:
            data = path.read_bytes()
            self.assertNotIn(self.SECRET.encode(), data, path)
            self.assertNotIn(b"ANTHROPIC_API_KEY", data, path)
            self.assertNotIn(b"SYBERLABS_CHECK_ENV", data, path)


class FailureNames(unittest.TestCase):
    """A failed check's tail names the tests that failed, even when the runner printed them long before its summary.

    The Build Thread that found this: three candidates each failed ``tests`` with ``# tests 986 / # pass 965 /
    # fail 1`` in the tail and no record of which test failed, because node:test printed the ``not ok`` line
    early and thousands of lines came after it.
    """

    FILLER = "".join(f"ok {n} - passes case {n}\n" for n in range(2, 600))  # far more than 4,096 characters

    def run_output(self, text, exit_code=1, binary=None):
        """Run a check that prints ``text`` (or writes the file ``binary``) and exits ``exit_code``."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "output.bin"
        if binary is None:
            source.write_bytes(text.encode())
        else:
            binary(source)
        script = ("import shutil, sys; shutil.copyfileobj(open(sys.argv[1], 'rb'), sys.stdout.buffer); "
                  "sys.stdout.flush(); sys.exit(int(sys.argv[2]))")
        log = Path(folder.name) / "check.log"
        result = runner.run_check([PY, "-c", script, str(source), str(exit_code)], Path(folder.name), dict(os.environ),
                                  120, 64 * 1024 * 1024, log)
        data = log.read_bytes()
        self.assertEqual(data, source.read_bytes(), "the check printed exactly the fixture")
        self.assertEqual(result["output_digest"], hashlib.sha256(data).hexdigest(),
                         "the digest is still of the whole real output")
        self.assertLessEqual(len(result["output_tail"]), MAX_TAIL_CHARS, "the record's bound, evolution.MAX_TAIL_CHARS")
        return result, data.decode(errors="replace")

    def test_a_node_test_failure_printed_early_is_named_before_the_tail(self):
        text = ("TAP version 13\n# Subtest: dates\n    not ok 1 - formats a leap day\n      ---\n      ...\n"
                "not ok 1 - dates\nok 2 - parses\nnot ok 3 - pending feature # TODO\n" + self.FILLER
                + "1..986\n# tests 986\n# pass 965\n# fail 1\n")
        self.assertNotIn("formats a leap day", text[-MAX_TAIL_CHARS:], "the plain tail would not name it")
        result, whole = self.run_output(text)
        self.assertEqual(result["state"], "failed")
        tail = result["output_tail"]
        self.assertTrue(tail.startswith("failures:\nnot ok 1 - formats a leap day\nnot ok 1 - dates\n--- output tail ---\n"),
                        tail[:300])
        self.assertNotIn("pending feature", tail, "a TAP TODO is not a failure")
        self.assertTrue(whole.endswith(tail.split("--- output tail ---\n", 1)[1]), "the rest is the real tail")
        self.assertTrue(tail.endswith("# tests 986\n# pass 965\n# fail 1\n"))
        self.assertEqual(len(tail), MAX_TAIL_CHARS)

    def test_pytest_failed_and_error_lines_are_named(self):
        text = ("============================= test session starts ==============================\n"
                "FAILED tests/test_money.py::test_rounds_half_even - assert 3 == 2\n"
                "ERROR tests/test_db.py::test_connects - RuntimeError: no database\n"
                "ERROR: usage message from a tool, not a test\n"
                + "".join(f"tests/test_case_{n}.py::test_ok PASSED\n" for n in range(400))
                + "==================== 1 failed, 399 passed, 1 error in 2.31s ====================\n")
        result, _ = self.run_output(text)
        head = result["output_tail"].split("--- output tail ---\n", 1)[0]
        self.assertEqual(head, "failures:\nFAILED tests/test_money.py::test_rounds_half_even - assert 3 == 2\n"
                               "ERROR tests/test_db.py::test_connects - RuntimeError: no database\n")
        self.assertTrue(result["output_tail"].endswith("1 failed, 399 passed, 1 error in 2.31s ====================\n"))

    def test_unittest_fail_and_error_blocks_are_named_and_its_summary_line_is_not(self):
        sep, dash = "=" * 70, "-" * 70
        text = (f"{sep}\nERROR: test_reads_config (tests.test_config.Config.test_reads_config)\n{dash}\n"
                "Traceback (most recent call last):\nOSError: missing\n\n"
                f"{sep}\nFAIL: test_totals (tests.test_report.Report.test_totals)\n{dash}\n"
                "AssertionError: 4 != 5\n" + "ERROR: a message not after a separator\n" + "x" * 5000 + "\n"
                f"{dash}\nRan 120 tests in 3.002s\n\nFAILED (failures=1, errors=1)\n")
        result, _ = self.run_output(text)
        head = result["output_tail"].split("--- output tail ---\n", 1)[0]
        self.assertEqual(head, "failures:\nERROR: test_reads_config (tests.test_config.Config.test_reads_config)\n"
                               "FAIL: test_totals (tests.test_report.Report.test_totals)\n")
        self.assertTrue(result["output_tail"].endswith("FAILED (failures=1, errors=1)\n"))

    def test_a_passing_check_is_unchanged_byte_for_byte(self):
        """Exit 0: the plain last 4,096 characters, even when the output has lines that look like failures."""
        text = "not ok 1 - flaky, retried\nFAILED tests/a.py::b\n" + self.FILLER + "# fail 0\n"
        result, whole = self.run_output(text, exit_code=0)
        self.assertEqual(result["state"], "passed")
        self.assertEqual(result["output_tail"], whole[-MAX_TAIL_CHARS:])
        short, whole = self.run_output("not ok 1 - x\nall fine\n", exit_code=0)
        self.assertEqual(short["output_tail"], "not ok 1 - x\nall fine\n")

    def test_a_failed_check_with_no_failure_line_keeps_the_plain_tail(self):
        result, whole = self.run_output("npm ERR! missing script: test\n" + self.FILLER, exit_code=1)
        self.assertEqual(result["output_tail"], whole[-MAX_TAIL_CHARS:])

    def test_the_caps_hold_for_a_million_failures_and_a_line_with_no_newline(self):
        def million(path):
            with open(path, "wb") as out:
                out.write(b"not ok 1 - " + b"n" * 300 + b"\n")
                out.write(b"not ok 2 - short\n" * 999_999)
                out.write(b"# fail 1000000\n")
        result, _ = self.run_output(None, binary=million)
        lines = result["output_tail"].split("\n")
        self.assertEqual(lines[0], "failures:")
        names = lines[1:1 + runner.MAX_FAILURES]
        self.assertEqual(len(names[0]), runner.MAX_FAILURE_CHARS)
        self.assertTrue(names[0].startswith("not ok 1 - nnn") and names[0].endswith("..."))
        self.assertEqual(names[1:], ["not ok 2 - short"] * (runner.MAX_FAILURES - 1))
        self.assertEqual(lines[1 + runner.MAX_FAILURES], "... and 999980 more")
        self.assertTrue(result["output_tail"].endswith("not ok 2 - short\n# fail 1000000\n"))

        def endless(path):
            with open(path, "wb") as out:
                out.write(b"not ok 7 - " + b"y" * (8 * 1024 * 1024))  # 8 MB, no newline at all
        result, whole = self.run_output(None, binary=endless)
        name, rest = result["output_tail"].split("\n--- output tail ---\n", 1)
        self.assertEqual(name, "failures:\nnot ok 7 - " + "y" * (runner.MAX_FAILURE_CHARS - 14) + "...")
        self.assertEqual(len(result["output_tail"]), MAX_TAIL_CHARS)
        self.assertEqual(rest, "y" * len(rest))

    def test_the_collector_keeps_bounded_memory_whatever_it_is_fed(self):
        found = runner._Failures()
        for _ in range(64):
            found.feed(b"z" * 65536)  # 4 MB of one line
            self.assertLessEqual(len(found._line), runner.FAILURE_LINE_BYTES)
        found.feed(b"\n" + b"not ok 1 - a\n" * 10_000)
        found.close()
        self.assertEqual((len(found.names), found.count), (runner.MAX_FAILURES, 10_000))

    def test_a_todo_or_skip_directive_past_the_kept_bytes_is_not_a_failure(self):
        """The directive of a long ``not ok`` line can come after the 1,024 bytes the collector keeps."""
        late = runner.FAILURE_LINE_BYTES + 500
        text = ("not ok 5 - " + "d" * late + " # TODO later\n"
                + "not ok 6 - " + "s" * (3 * late) + " # skip flaky on Windows\n"
                + "not ok 7 - real failure\n" + self.FILLER + "# fail 1\n")
        result, _ = self.run_output(text)
        self.assertEqual(result["output_tail"].split("--- output tail ---\n", 1)[0], "failures:\nnot ok 7 - real failure\n")

    def test_a_directive_split_across_a_chunk_boundary_is_found(self):
        """Through run_check, ``# TO`` ends the first 65,536-byte read and ``DO`` starts the next."""
        def straddle(path):
            head = b"not ok 5 - "
            with open(path, "wb") as out:
                out.write(head + b"d" * (65536 - len(head) - len(b"# TO")) + b"# TO")
                out.write(b"DO later\nnot ok 6 - real failure\n# fail 1\n")
        result, _ = self.run_output(None, binary=straddle)
        self.assertEqual(result["output_tail"].split("--- output tail ---\n", 1)[0], "failures:\nnot ok 6 - real failure\n")

    def test_the_directive_carry_at_the_kept_boundary_and_between_feeds(self):
        keep = runner.FAILURE_LINE_BYTES
        cases = {
            # split between the kept part and the discarded part: a directive
            b"not ok 1 - " + b"k" * (keep - 11 - 4) + b"# TO" + b"DO\n": False,
            # the kept part ends with a whole ``# TODO`` and the discarded part goes on with a word byte: no directive
            b"not ok 2 - " + b"k" * (keep - 11 - 6) + b"# TODO" + b"x and more\n": True,
            # past the kept part, ``# TODO`` then ``x`` in the next feed: no directive
            b"not ok 3 - " + b"k" * (keep + 100) + b" # TODO" + b"|" + b"xyz\n": True,
            # past the kept part, ``# SK`` in one feed and ``IP`` in the next: a directive
            b"not ok 4 - " + b"k" * (keep + 100) + b" # SK" + b"|" + b"IP slow\n": False,
        }
        for line, counted in cases.items():
            found = runner._Failures()
            for piece in line.split(b"|"):
                found.feed(piece)
                self.assertLessEqual(len(found._line), keep)
                if found._rest is not None:  # the state between feeds: a word and a count, never bytes of the line
                    self.assertIn(found._rest.word, (None, b"", b"todo", b"skip"))
                    self.assertLessEqual(found._rest.matched, 4)
            found.close()
            self.assertEqual(found.count, int(counted), line[:12] + b"..." + line[-16:])

    def straddle_read(self, first_end: bytes, second: bytes):
        """A ``not ok`` line whose first 65,536 bytes, one read of ``run_check``, end with ``first_end`` and whose
        rest is ``second``; then a real failure. Returns the recorded preface."""
        def write(path):
            head = b"not ok 5 - "
            with open(path, "wb") as out:
                out.write(head + b"d" * (65536 - len(head) - len(first_end)) + first_end)
                out.write(second + b"\nnot ok 6 - real failure\n# fail 1\n")
        result, _ = self.run_output(None, binary=write)
        return result["output_tail"].split("--- output tail ---\n", 1)[0]

    def test_a_directive_with_a_hundred_spaces_across_the_read_boundary_is_found(self):
        self.assertEqual(self.straddle_read(b"#" + b" " * 100, b"TODO later"), "failures:\nnot ok 6 - real failure\n")

    def test_a_directive_with_seventy_thousand_spaces_across_two_reads_is_found(self):
        """``#`` ends the first read; 70,000 spaces fill the second read and start the third; then ``SKIP``."""
        self.assertEqual(self.straddle_read(b"#", b" " * 70_000 + b"SKIP"), "failures:\nnot ok 6 - real failure\n")

    def test_a_directive_split_inside_its_word_at_the_read_boundary_is_found(self):
        self.assertEqual(self.straddle_read(b"# TO", b"DO later"), "failures:\nnot ok 6 - real failure\n")

    def test_the_streaming_directive_search_agrees_with_the_whole_line_pattern(self):
        """Random lines of directive-like tokens, split at random points and kept to 16 bytes: a line counts as a
        failure exactly when the pattern finds no directive in the whole line (seeded, so it is repeatable)."""
        import random
        rng = random.Random(186)
        tokens = [b"#", b" ", b"  ", b"\t", b" " * 70, b"todo", b"TODO", b"To", b"do", b"skip", b"SK", b"ip", b"x", b"_",
                  b"-", b"#x"]
        with patch.object(runner, "FAILURE_LINE_BYTES", 16):
            for _ in range(3000):
                line = b"not ok 1 - " + b"".join(rng.choice(tokens) for _ in range(rng.randint(0, 14)))
                cuts = sorted(rng.sample(range(1, len(line)), min(rng.randint(0, 4), len(line) - 1)))
                found = runner._Failures()
                for start, end in zip([0, *cuts], [*cuts, len(line)]):
                    found.feed(line[start:end])
                found.feed(b"\n")
                expected = 0 if runner._TAP_DIRECTIVE_BYTES.search(line + b"\n") else 1
                self.assertEqual(found.count, expected, (line, cuts))

    def test_an_escaped_hash_in_a_tap_description_is_no_directive(self):
        """Round 8, finding 1 of the outside review at ``82f05b2``: in TAP, ``\\#`` in a description is a literal
        ``#`` and ``\\\\`` a literal backslash. So ``not ok 1 - renders \\# TODO literally`` is a failure, written by
        the collector and read back by ``failure_names``; a ``#`` after an escaped backslash is still a directive,
        and so is a real one after an escaped one. At ``82f05b2`` the escaped ``# TODO`` was taken for a directive."""
        text = ("not ok 1 - renders \\# TODO literally\n"
                "not ok 2 - an escaped backslash, then a directive \\\\# TODO\n"
                "not ok 3 - an escaped backslash, then an escaped hash \\\\\\# SKIP\n"
                "not ok 4 - renders \\# TODO, then a real one # TODO\n"
                + self.FILLER + "# fail 2\n")
        result, _ = self.run_output(text)
        names = ["not ok 1 - renders \\# TODO literally", "not ok 3 - an escaped backslash, then an escaped hash \\\\\\# SKIP"]
        self.assertEqual(result["output_tail"].split("--- output tail ---\n", 1)[0],
                         "failures:\n" + "\n".join(names) + "\n")
        self.assertEqual(runner.failure_names(result["output_tail"]), names)

    def test_an_escaped_hash_across_the_read_boundary_and_the_kept_boundary(self):
        """The backslash ends one 65,536-byte read of ``run_check`` and the ``#`` starts the next: still escaped, so
        the line is a failure; after an escaped backslash, the same ``# TODO`` is a directive. Then the same at the
        1,024 kept bytes and between feeds, with a backslash pair split across two feeds."""
        preface = self.straddle_read(b"\\", b"# TODO literally")
        self.assertTrue(preface.startswith("failures:\nnot ok 5 - ddd"), preface[:80])
        self.assertTrue(preface.endswith("\nnot ok 6 - real failure\n"), preface[-80:])
        self.assertEqual(self.straddle_read(b"\\\\", b"# TODO later"), "failures:\nnot ok 6 - real failure\n")
        keep = runner.FAILURE_LINE_BYTES
        cases = {
            # the kept part ends with the backslash, the not-kept part starts with ``#``: escaped
            b"not ok 1 - " + b"k" * (keep - 11 - 1) + b"\\" + b"# TODO\n": True,
            # the kept part ends with an escaped backslash: a directive
            b"not ok 2 - " + b"k" * (keep - 11 - 2) + b"\\\\" + b"# TODO\n": False,
            # past the kept part, the backslash ends one feed and ``#`` starts the next: escaped
            b"not ok 3 - " + b"k" * (keep + 100) + b" \\" + b"|" + b"# SKIP\n": True,
            # past the kept part, a pair, then ``#`` in the next feed: a directive
            b"not ok 4 - " + b"k" * (keep + 100) + b" \\\\" + b"|" + b"# SKIP\n": False,
            # a pair split across two feeds, then ``#``: a directive
            b"not ok 5 - " + b"k" * (keep + 100) + b" \\" + b"|" + b"\\" + b"|" + b"# SKIP\n": False,
            # three backslashes split across two feeds, then ``#``: escaped
            b"not ok 6 - " + b"k" * (keep + 100) + b" \\" + b"|" + b"\\\\" + b"|" + b"# SKIP\n": True,
        }
        for line, counted in cases.items():
            found = runner._Failures()
            for piece in line.split(b"|"):
                found.feed(piece)
            found.close()
            self.assertEqual(found.count, int(counted), line[:12] + b"..." + line[-16:])

    def test_the_streaming_directive_search_agrees_with_the_whole_line_pattern_with_backslashes(self):
        """As the test above, with backslashes and escaped hashes among the tokens: a line counts as a failure exactly
        when the whole-line pattern finds no unescaped directive (seeded, so it is repeatable)."""
        rng = random.Random(82)
        tokens = [b"#", b" ", b"\\", b"\\\\", b"\\#", b"todo", b"SKIP", b"To", b"do", b"x", b" " * 40]
        with patch.object(runner, "FAILURE_LINE_BYTES", 16):
            for _ in range(3000):
                line = b"not ok 1 - " + b"".join(rng.choice(tokens) for _ in range(rng.randint(0, 14)))
                cuts = sorted(rng.sample(range(1, len(line)), min(rng.randint(0, 4), len(line) - 1)))
                found = runner._Failures()
                for start, end in zip([0, *cuts], [*cuts, len(line)]):
                    found.feed(line[start:end])
                found.feed(b"\n")
                expected = 0 if runner._TAP_DIRECTIVE_BYTES.search(line + b"\n") else 1
                self.assertEqual(found.count, expected, (line, cuts))

    def test_colourised_pytest_failed_and_error_lines_are_named(self):
        """Round 8, finding 2 of the outside review at ``82f05b2``: pytest with colour on marks up its short summary
        as ``<ESC>[31mFAILED<ESC>[0m path::<ESC>[1mname<ESC>[0m``, a sequence before the word and a reset between the
        word and its space. Those lines are named, shown with their escapes, and read back. The fixture follows
        pytest's markup; it is not captured from a pytest run. At ``82f05b2`` neither line was named."""
        text = ("\x1b[36m\x1b[1m=========================== short test summary info ============================\x1b[0m\n"
                "\x1b[31mFAILED\x1b[0m tests/test_money.py::\x1b[1mtest_rounds_half_even\x1b[0m - assert 3 == 2\n"
                "\x1b[31m\x1b[1mERROR\x1b[0m tests/test_db.py::\x1b[1mtest_connects\x1b[0m - RuntimeError: no database\n"
                "\x1b[31mFAILED\x1b[0m (failures=1)\n"
                + "\x1b[0m" * 30 + "FAILED tests/test_late.py::test_word_past_the_cut\n"
                + "".join(f"tests/test_case_{n}.py::test_ok \x1b[32mPASSED\x1b[0m\n" for n in range(300))
                + "\x1b[31m==================== 1 failed, 299 passed, 1 error in 2.31s ====================\x1b[0m\n")
        result, _ = self.run_output(text)
        names = ["\\x1b[31mFAILED\\x1b[0m tests/test_money.py::\\x1b[1mtest_rounds_half_even\\x1b[0m - assert 3 == 2",
                 "\\x1b[31m\\x1b[1mERROR\\x1b[0m tests/test_db.py::\\x1b[1mtest_connects\\x1b[0m - RuntimeError: no database"]
        # unittest's ``FAILED (`` is not pytest's, coloured or not; a line whose thirty resets (210 characters once
        # escaped) push ``FAILED`` past the 200-character cut is not named, since the written line could not show it
        self.assertEqual(result["output_tail"].split("--- output tail ---\n", 1)[0],
                         "failures:\n" + "\n".join(names) + "\n")
        self.assertEqual(runner.failure_names(result["output_tail"]), names)

    def test_todo_followed_by_a_word_byte_across_the_read_boundary_is_not_a_directive(self):
        """``# TODO`` ends the first read and ``x`` starts the next: ``# TODOx`` is no directive, so it is a failure."""
        preface = self.straddle_read(b"# TODO", b"x is not a directive")
        self.assertTrue(preface.startswith("failures:\nnot ok 5 - ddd"), preface[:80])
        self.assertTrue(preface.endswith("\nnot ok 6 - real failure\n"), preface[-80:])

    def test_full_length_names_fill_the_list_and_the_rest_are_counted(self):
        text = "".join(f"not ok {n} - " + "w" * 400 + "\n" for n in range(25)) + self.FILLER + "# fail 25\n"
        result, whole = self.run_output(text)
        tail = result["output_tail"]
        head, rest = tail.split("--- output tail ---\n", 1)
        self.assertEqual(head.count("\n"), 1 + 5 + 1, "header, the five names that fit in 1,024 characters, the count line")
        self.assertIn("\n... and 20 more\n", head)
        self.assertEqual(len(tail), MAX_TAIL_CHARS)
        self.assertGreater(len(rest), MAX_TAIL_CHARS - runner.MAX_FAILURE_LIST_CHARS - 64)
        self.assertTrue(whole.endswith(rest) and rest.endswith("# fail 25\n"))

    def test_twenty_maximum_width_names_leave_the_real_end_of_the_output(self):
        """Twenty failure lines of the full 200 characters used to take 4,050 of the 4,096 characters and leave 46
        of the real tail, so the error printed near the end of the output was lost. The list is now capped at
        ``MAX_FAILURE_LIST_CHARS``; the lines past the cap are counted, and the end of the output survives."""
        text = ("".join(f"not ok {n} - " + "w" * 400 + "\n" for n in range(1, 21)) + self.FILLER
                + "  ---\n  error: |-\n    Error: boom\n  ...\n# tests 20\n# pass 0\n# fail 20\n# duration_ms 41.5\n")
        result, whole = self.run_output(text)
        tail = result["output_tail"]
        head, rest = tail.split("--- output tail ---\n", 1)
        names = runner.failure_names(tail)
        self.assertEqual(names[-1], "... and 15 more")
        listed = names[:-1]
        self.assertEqual(len(listed), 5)
        self.assertTrue(all(len(name) == runner.MAX_FAILURE_CHARS for name in listed))
        self.assertLessEqual(sum(len(name) + 1 for name in listed), runner.MAX_FAILURE_LIST_CHARS)
        self.assertIn("    Error: boom\n", rest)
        self.assertTrue(whole.endswith(rest) and rest.endswith("# duration_ms 41.5\n"))
        self.assertEqual(len(tail), MAX_TAIL_CHARS)

    def test_control_characters_in_a_failure_line_are_written_as_escapes(self):
        """A failure line that carries an ESC sequence or a carriage return is recorded with every control character
        but tab written as ``\\xNN``, before it is cut, so the record and the views cannot replay it on a terminal."""
        text = ("not ok 1 - \x1b[31mred\x1b[0m name\rcovered\tafter a tab\n"
                "not ok 2 - " + "\x07" * 100 + "\nok 3 - fine\n# fail 2\n")
        result, _ = self.run_output(text)
        tail = result["output_tail"]
        names = runner.failure_names(tail)
        self.assertEqual(names[0], "not ok 1 - \\x1b[31mred\\x1b[0m name\\x0dcovered\tafter a tab")
        self.assertTrue(names[1].startswith("not ok 2 - \\x07\\x07") and names[1].endswith("..."), names[1])
        self.assertEqual(len(names[1]), runner.MAX_FAILURE_CHARS, "escaped first, then cut")
        head = tail.split("--- output tail ---\n", 1)[0]
        self.assertFalse([c for c in head if ord(c) < 32 and c not in "\t\n"], repr(head))

    def test_the_4096_boundary(self):
        """A failing output of exactly 4,096 characters: preface plus the end of it, exactly 4,096 in all."""
        start = "not ok 1 - boundary\n"
        text = start + "b" * (MAX_TAIL_CHARS - len(start) - 1) + "\n"
        self.assertEqual(len(text), MAX_TAIL_CHARS)
        result, _ = self.run_output(text)
        preface = "failures:\nnot ok 1 - boundary\n--- output tail ---\n"
        self.assertEqual(result["output_tail"], preface + text[len(preface):])
        self.assertEqual(len(result["output_tail"]), MAX_TAIL_CHARS)
        # the listed lines, each with its newline, take at most MAX_FAILURE_LIST_CHARS: a line that fits exactly is
        # kept, and a longer one is left out and counted, so the preface stays far below the 4,096
        fits = "x" * (runner.MAX_FAILURE_LIST_CHARS - 1)
        self.assertEqual(runner._with_failures("the tail", [fits], 1),
                         "failures:\n" + fits + "\n--- output tail ---\nthe tail")
        self.assertEqual(runner._with_failures("the tail", [fits + "y"], 1),
                         "failures:\n... and 1 more\n--- output tail ---\nthe tail")
        self.assertEqual(runner._with_failures("the tail", [], 0), "the tail")


class FailureNamesInTheRecord(Fixture):
    def test_the_named_failures_pass_the_records_own_validation(self):
        """Through a Build Thread: the evaluation record (``evolution.evaluation_record``) accepts the tail."""
        self.commit()
        script = ("import sys; sys.stdout.write(''.join('not ok %d - ' % n + 'v' * 300 + chr(10) for n in range(30))"
                  " + 'ok' * 5000 + chr(10) + '# fail 30' + chr(10)); sys.exit(1)")
        verdict = self.verdict(self.contract({"tests": {"argv": [PY, "-c", script]}}))
        tail = verdict.checks[0].output_tail
        self.assertEqual(verdict.checks[0].state, "failed")
        self.assertTrue(tail.startswith("failures:\nnot ok 0 - vvv"), tail[:100])
        self.assertIn("\n... and 25 more\n", tail, "five lines of 200 characters fill the 1,024-character list")
        self.assertTrue(tail.rstrip().endswith("# fail 30"), tail[-50:])  # text-mode stdout: CRLF on Windows
        self.assertLessEqual(len(tail), MAX_TAIL_CHARS)


class Console(Fixture):
    def test_a_check_tail_with_a_tick_prints_on_a_cp1252_console(self):
        """The verdict is recorded before the tail is printed; printing must not raise."""
        self.commit()
        tick = [PY, "-c", "import sys; sys.stdout.buffer.write('\\u2713 2 passed, 1 failed\\n'.encode()); sys.exit(1)"]
        contract = self.contract({"tests": {"argv": tick}})
        kit = self.kit(contract)
        thread = kit.start("Touch the README", contract="repo-change.v1")
        thread.propose(changes={"README.md": "# fixture\n\nedit\n"})
        kit.close()
        console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
        with contextlib.redirect_stdout(console):
            code = cli(["--home", str(self.root / ".syberlabs"), "--repo", str(self.root), "--actor", "dev@example.test",
                        "--thread", thread.id, "check", "c1"])
        console.flush()
        shown = console.buffer.getvalue().decode("cp1252")
        self.assertEqual(code, 1)
        self.assertIn("tests output (tail)", shown)
        self.assertIn("? 2 passed, 1 failed", shown)

    def run_check_command(self, script, *extra, checks=None):
        self.commit()
        contract = self.contract(checks or {"tests": {"argv": [PY, "-c", script]}})
        kit = self.kit(contract)
        thread = kit.start("Touch the README", contract="repo-change.v1")
        thread.propose(changes={"README.md": "# fixture\n\nedit\n"})
        kit.close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli(["--home", str(self.root / ".syberlabs"), "--repo", str(self.root), "--actor", "dev@example.test",
                        "--thread", thread.id, "check", "c1", *extra])
        return code, out.getvalue()

    # node:test style: two failures early, then far more than 4,096 characters of passing lines and the summary.
    LONG_FAILING = ("import sys; w = sys.stdout.write; w('not ok 1 - formats a leap day' + chr(10)); "
                    "w('not ok 2 - ' + 'q' * 300 + chr(10)); "
                    "w(''.join('ok %d - passes case %d' % (n, n) + chr(10) for n in range(3, 900))); "
                    "w('# tests 900' + chr(10) + '# pass 898' + chr(10) + '# fail 2' + chr(10)); sys.exit(1)")

    def test_the_failure_names_end_the_check_view_so_its_last_800_characters_name_them(self):
        """A reader that keeps the end of the output (Syber keeps 800 characters) sees which tests failed."""
        code, shown = self.run_check_command(self.LONG_FAILING)
        self.assertEqual(code, 1)
        tail_view = shown.split("--- tests output (tail) ---\n", 1)[1].split("--- failures (runner-reported) ---", 1)[0]
        self.assertNotIn("formats a leap day", tail_view, "the 1,500-character tail view alone does not show it")
        block = shown.rsplit("--- failures (runner-reported) ---\n", 1)[1]
        self.assertEqual(block, "tests: not ok 1 - formats a leap day\n"
                                "tests: not ok 2 - " + "q" * (runner.MAX_FAILURE_CHARS - 21) + "...\n")
        self.assertIn("tests: not ok 1 - formats a leap day", shown[-800:])
        self.assertLess(shown.index("--- tests output (tail) ---"), shown.index("--- failures (runner-reported) ---"))

    def test_one_summary_after_every_tail_block_survives_a_later_noisy_check(self):
        """Two failing checks: ``a_tests`` names its failures, ``b_lint`` (sorted after it) prints a long tail and no
        failure line. The summary comes after both tail blocks, so the end of the output still names the tests."""
        noisy = "import sys; sys.stdout.write(('lint: style problem in line' + chr(10)) * 400); sys.exit(1)"
        code, shown = self.run_check_command(None, checks={"a_tests": {"argv": [PY, "-c", self.LONG_FAILING]},
                                                           "b_lint": {"argv": [PY, "-c", noisy]}})
        self.assertEqual(code, 1)
        self.assertEqual(shown.count("--- failures (runner-reported) ---"), 1)
        self.assertLess(shown.index("--- b_lint output (tail) ---"), shown.index("--- failures (runner-reported) ---"))
        self.assertEqual(shown.rsplit("--- failures (runner-reported) ---\n", 1)[1].splitlines()[0], "a_tests: not ok 1 - formats a leap day")
        self.assertIn("a_tests: not ok 1 - formats a leap day", shown[-800:])
        self.assertNotIn("b_lint:", shown.rsplit("--- failures (runner-reported) ---\n", 1)[1], "a check with no failure line lists none")

    def test_the_json_view_is_unchanged_and_a_tail_without_failures_prints_no_block(self):
        code, shown = self.run_check_command(self.LONG_FAILING, "--json")
        verdict = json.loads(shown)
        self.assertEqual(set(verdict), {"candidate", "acceptable", "status", "reason", "rule", "checks", "untested",
                                        "base_current", "hint"})
        self.assertNotIn("--- failures (runner-reported) ---", shown)
        self.assertTrue(verdict["checks"][0]["output_tail"].startswith("failures:\nnot ok 1 - formats a leap day\n"))

    def test_a_failed_check_with_no_failure_line_prints_no_failures_block(self):
        code, shown = self.run_check_command("import sys; print('npm ERR! missing script: test'); sys.exit(1)")
        self.assertEqual(code, 1)
        self.assertIn("npm ERR! missing script: test", shown)
        self.assertNotIn("--- failures", shown)

    @staticmethod
    def writes(data: bytes) -> dict:
        """A check that writes ``data`` exactly (no newline translation) and fails."""
        return {"argv": [PY, "-c", f"import sys; sys.stdout.buffer.write({data!r}); sys.exit(1)"]}

    def test_colourised_pytest_failure_lines_end_both_views(self):
        """Round 8, finding 2 of the outside review at ``82f05b2``, through both views of one thread: ``syberlabs
        check`` ends with the colourised pytest ``FAILED`` and ``ERROR`` lines, and so does ``syberlabs propose``'s
        final block, each shown with its colour sequences written as ``\\x1b``. The fixture follows pytest's markup;
        it is not captured from a pytest run. At ``82f05b2`` neither view named either line."""
        coloured = (b"\x1b[31mFAILED\x1b[0m t.py::\x1b[1mtest_a\x1b[0m - assert 0\n"
                    b"\x1b[31m\x1b[1mERROR\x1b[0m t.py::\x1b[1mtest_b\x1b[0m - OSError\n"
                    b"\x1b[31m==== 1 failed, 1 error in 0.01s ====\x1b[0m\n")
        names = ["\\x1b[31mFAILED\\x1b[0m t.py::\\x1b[1mtest_a\\x1b[0m - assert 0",
                 "\\x1b[31m\\x1b[1mERROR\\x1b[0m t.py::\\x1b[1mtest_b\\x1b[0m - OSError"]
        self.commit()
        kit = self.kit(self.contract({"tests": self.writes(coloured)}))
        thread = kit.start("Touch the README", contract="repo-change.v1")
        thread.propose(changes={"README.md": "# fixture\n\nedit\n"})
        kit.close()

        def run(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli(["--home", str(self.root / ".syberlabs"), "--repo", str(self.root),
                            "--actor", "dev@example.test", "--thread", thread.id, *args])
            return code, out.getvalue()

        code, shown = run("check", "c1")
        self.assertEqual(code, 1, shown)
        self.assertEqual(shown.rsplit("--- failures (runner-reported) ---\n", 1)[1],
                         "".join(f"tests: {name}\n" for name in names))
        (self.root / "README.md").write_text("# fixture\n\nanother edit\n")
        code, shown = run("propose", "--from-worktree")
        self.assertEqual(code, 0, shown)
        self.assertEqual(shown[shown.index(cli_module.PROPOSE_FAILURES_HEADING):],
                         cli_module.PROPOSE_FAILURES_HEADING + "\nc1: tests\n"
                         + "".join(f"  tests: {name}\n" for name in names))

    def test_propose_does_not_replay_a_raw_preface_shaped_tail(self):
        """Through ``syberlabs propose``: one failed candidate. Three of its checks printed no line the collector
        counts, so the host kept their raw tails, as it did for every record before the preface existed; the fourth
        printed a real failure line.

        - ``a_raw`` printed a preface-shaped text with terminal escapes, a carriage return, a 300-character line and
          ``... and 999999999999 more``. The writer could not have written it, so it names nothing.
        - ``b_escaped`` printed a preface of the writer's shape and bounds whose line holds raw control characters
          and is no failure line, and a count. The collector writes neither (round 7), so it names nothing; until
          round 7 its line was shown escaped, with its count.
        - ``c_legacy`` printed a plain failing tail with no preface. It names nothing.
        - ``d_genuine`` printed a TAP ``not ok`` line with the same control characters. The collector named it in a
          preface it wrote, and its line is shown with them written as ``\\xNN``.

        The final block, from the candidate's header to the end, stays within the 800 characters Syber quotes."""
        raw = (b"failures:\n"
               b"evil \x1b]0;pwned\x07\x1b[2J name\rcovered\n"
               b"long " + b"L" * 300 + b"\n"
               b"... and 999999999999 more\n"
               b"--- output tail ---\n"
               b"raw end\n")
        # A unittest ``FAIL:`` line counts only right after a line of '=', so the collector skips this one.
        escaped = (b"failures:\n"
                   b"FAIL: bad \x1b[31mred\xc2\x9b2J name\n"
                   b"--- output tail ---\n"
                   b"end\n")
        legacy = b"npm ERR! \x1b[31mmissing script: test\x1b[0m\n"
        genuine = b"not ok 1 - \x1b[31mred\xc2\x9b2J name\n# fail 1\n"
        count_only = b"failures:\n... and 3 more\n--- output tail ---\nend\n"
        self.commit()
        contract = self.contract({"a_raw": self.writes(raw), "b_escaped": self.writes(escaped),
                                  "c_legacy": self.writes(legacy), "d_genuine": self.writes(genuine),
                                  "e_count": self.writes(count_only)})
        kit = self.kit(contract)
        thread = kit.start("Touch the README", contract="repo-change.v1")
        thread.propose(changes={"README.md": "# fixture\n\nedit\n"})
        verdict = thread.check("c1")
        kit.close()
        self.assertEqual([(r.name, r.state) for r in verdict.checks],
                         [("a_raw", "failed"), ("b_escaped", "failed"), ("c_legacy", "failed"),
                          ("d_genuine", "failed"), ("e_count", "failed")])
        self.assertTrue(verdict.checks[0].output_tail.startswith("failures:\nevil \x1b]0;pwned"),
                        "the host kept a_raw's raw tail: no line of it is a failure line")
        self.assertTrue(verdict.checks[1].output_tail.startswith("failures:\nFAIL: bad \x1b[31m"),
                        "the host kept b_escaped's raw tail, raw control characters and all")
        self.assertTrue(verdict.checks[3].output_tail.startswith("failures:\nnot ok 1 - \\x1b[31mred\\x9b2J name\n"
                                                                 "--- output tail ---\n"),
                        "the collector wrote d_genuine's preface, its line escaped")
        self.assertEqual(verdict.checks[4].output_tail, count_only.decode(), "the host kept e_count's raw tail")
        (self.root / "README.md").write_text("# fixture\n\nanother edit\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli(["--home", str(self.root / ".syberlabs"), "--repo", str(self.root), "--actor", "dev@example.test",
                        "--thread", thread.id, "propose", "--from-worktree"])
        shown = out.getvalue()
        self.assertEqual(code, 0, shown)
        final = shown[shown.index("\nc1: a_raw, b_escaped, c_legacy, d_genuine, e_count\n") + 1:]
        self.assertEqual(final, "c1: a_raw, b_escaped, c_legacy, d_genuine, e_count\n"
                                "  d_genuine: not ok 1 - \\x1b[31mred\\x9b2J name\n")
        self.assertLessEqual(len(final), 800)
        self.assertIn(final.strip(), shown.strip()[-800:], "Syber's quote holds the whole final block")
        block = shown[shown.index(cli_module.PROPOSE_FAILURES_HEADING):]
        self.assertFalse([c for c in block if (ord(c) < 32 and c not in "\t\n") or 0x7f <= ord(c) <= 0x9f], repr(block))
        for absent in ("evil", "pwned", "LLLL", "999999999999", "raw end", "npm ERR!", "a_raw:", "c_legacy:",
                       "b_escaped:", "FAIL: bad", "e_count:", "... and 3 more"):
            self.assertNotIn(absent, block)


class FailureNamesReader(unittest.TestCase):
    def test_failure_names_reads_the_preface_and_is_bounded_whatever_the_tail_holds(self):
        names = ["not ok 1 - a", "FAILED t.py::b"] + [f"not ok {n} - c" for n in range(3, runner.MAX_FAILURES + 1)]
        tail = runner._with_failures("x" * 5000, names, runner.MAX_FAILURES + 1)
        self.assertEqual(runner.failure_names(tail), names + ["... and 1 more"])
        self.assertEqual(runner.failure_names("plain tail\nnot ok 1 - x\n"), [])
        self.assertEqual(runner.failure_names("failures:\nno marker after it"), [])
        # A preface the writer could not have written (50 lines of 900 characters) names nothing; until round 6 its
        # lines were cut to 20 of 200 characters and listed.
        forged = "failures:\n" + "\n".join("n" * 900 for _ in range(50)) + "\n--- output tail ---\n"
        self.assertEqual(runner.failure_names(forged), [])

    def test_a_preface_the_writer_could_not_have_written_names_nothing(self):
        """``failure_names`` reads a preface only when it has the writer's grammar and bounds; any other tail that
        starts with ``failures:`` (a raw tail kept because no failure line matched, or a record made before the
        preface existed) names nothing."""
        def preface(*lines):
            return "failures:\n" + "\n".join(lines) + "\n--- output tail ---\nthe real tail\n"

        # Round 7: every line here is one the collector can write, so only the bound under test refuses a preface.
        width = "not ok 1 - " + "n" * (runner.MAX_FAILURE_CHARS - len("not ok 1 - "))
        short = "FAIL: t"
        self.assertEqual(runner.failure_names(preface(width)), [width], "a line of exactly 200 characters is read")
        self.assertEqual(runner.failure_names(preface(width + "n")), [], "a line of 201 characters is not")
        self.assertEqual(runner.failure_names(preface(*[width] * 5)), [width] * 5, "5 x 201 = 1,005 characters fit")
        self.assertEqual(runner.failure_names(preface(*[width] * 6)), [], "6 x 201 = 1,206 characters do not")
        self.assertEqual(runner.failure_names(preface(*[short] * runner.MAX_FAILURES)), [short] * runner.MAX_FAILURES)
        self.assertEqual(runner.failure_names(preface(*[short] * (runner.MAX_FAILURES + 1))), [], "21 lines")
        self.assertEqual(runner.failure_names(preface("not ok 1 - a", "", "not ok 2 - b")), [], "an empty line")
        self.assertEqual(runner.failure_names(preface()), [], "no line at all")
        self.assertEqual(runner.failure_names(preface(*[width] * 5, "... and 999999999 more")),
                         [width] * 5 + ["... and 999999999 more"], "the largest count that is read")
        for count in ("999999999999", "1000000000", "0", "01", "-1", "3 ", " 3", "٣", "3\x1b[2J"):
            self.assertEqual(runner.failure_names(preface(*[width] * 5, f"... and {count} more")), [], repr(count))
        self.assertEqual(runner.failure_names(preface("... and 2 more", "not ok 1 - a")), [],
                         "the count line is only ever the last line")
        self.assertEqual(runner.failure_names(preface(*[width] * 5, "... and 1 more", "... and 1 more")), [])
        # A raw tail with no preface, as records made before the preface have it, names nothing, whatever it holds.
        self.assertEqual(runner.failure_names("not ok 1 - \x1b[31mred\nFAILED t.py::x\n... and 5 more\n"), [])

    def test_a_preface_with_raw_control_characters_names_nothing(self):
        """A preface of the writer's shape whose lines hold raw control characters. The writer escapes every control
        character but tab, so it did not write this, and since round 7 it names nothing (until then it was read with
        them escaped). The same lines as the writer records them are read, and written back, unchanged."""
        tail = ("failures:\nnot ok 1 - \x1b[31mred\x1b[0m\x9b2J\rcover\tafter a tab\n"
                "not ok 2 - " + "\x07" * 150 + "\n--- output tail ---\nthe real tail\n")
        self.assertEqual(runner.failure_names(tail), [])
        escaped = ["not ok 1 - \\x1b[31mred\\x1b[0m\\x9b2J\\x0dcover\tafter a tab",
                   runner._cut_name(runner.escape_controls("not ok 2 - " + "\x07" * 150))]
        self.assertTrue(escaped[1].startswith("not ok 2 - \\x07\\x07") and escaped[1].endswith("..."), escaped[1])
        self.assertEqual(len(escaped[1]), runner.MAX_FAILURE_CHARS)
        written = runner._with_failures("x" * 5000, escaped, 2)
        self.assertEqual(runner.failure_names(written), escaped)
        self.assertEqual(runner._with_failures("x" * 5000, runner.failure_names(written), 2), written,
                         "what is read is written back unchanged")

    def test_only_lines_the_collector_can_write_are_read(self):
        """Round 7, finding 1 of the outside review at ``e0bdf67``: ``failure_names`` read any line within the size and
        placement bounds, and a count with no line. It now reads a line only when ``_Failures`` could have collected
        it and ``escape_controls`` and ``_cut_name`` written it, and a count only where ``_with_failures`` could have
        written one. Every refused preface below was read at ``e0bdf67``."""
        def preface(*lines):
            return "failures:\n" + "\n".join(lines) + "\n--- output tail ---\nthe real tail\n"

        def named(length):
            return "not ok 1 - " + "n" * (length - len("not ok 1 - "))

        width = named(runner.MAX_FAILURE_CHARS)
        refused = {
            "bad name": "no runner's failure line",
            "n" * 20: "no runner's failure line",
            "not ok 1 - \x1b[31mred": "a raw ESC: the writer escapes it",
            "not ok 1 - a\rb": "a raw carriage return",
            "not ok 1 - \x9b2J": "a raw C1 control",
            "not ok 1 - \x7f": "a raw DEL",
            "not ok 1 - \ud83d": "a lone surrogate: decoding with errors='replace' never makes one",
            " not ok 1 - a": "leading whitespace: the collector strips the line",
            "not ok 1 - a ": "trailing whitespace",
            "not ok 1 - a\u00a0": "trailing Unicode whitespace",
            "not okay 1": "``not ok`` ends at a word boundary",
            "FAILED (failures=1)": "unittest's summary line, not a pytest failure",
            "FAILED  t.py::x": "pytest's name follows one space",
            "FAIL:t": "unittest's ``FAIL:`` is followed by a space",
            "ERROR:  t": "and then by a name",
            "not ok 1 - a # TODO later": "a TAP TODO is not a failure",
            "not ok 1 - a #skip: no network": "nor a SKIP, with no space and a colon after it",
            "not ok 1 - a\t# Todo\tx": "nor a TODO after a tab, in any case",
            "not ok 1 - " + "w" * 179 + "# todo " + "...": "a directive the cut left whole, with the space after it",
        }
        for line, why in refused.items():
            self.assertEqual(runner.failure_names(preface(line)), [], why)
            self.assertEqual(runner.failure_names(preface("not ok 2 - fine", line)), [], why)
        accepted = [
            width,
            "not ok 1 - \\x1b[31mred\\x9b2J\\x0dcover\tafter a tab",  # the writer's escapes, and a tab
            "FAILED tests/test_x.py::test_y - AssertionError: 1 != 2",
            "ERROR tests/test_x.py",
            "FAIL: test_y (tests.test_x.T.test_y)",
            "ERROR: test_z (tests.test_x.T.test_z)",
            "not ok 1",
            "not ok 2 - \U0001F600 caf\u00e9 \ufffd",
            "not ok 1 - a # TODO",  # the byte after the word may be past the 1,024 the collector kept
            "not ok 1 - a # todos",  # ``todos`` is no directive
            "FAILED t.py::x # TODO y",  # a directive is a TAP rule only
            "not ok 1 - " + "w" * 180 + "# todo" + "...",  # the cut dropped the byte after the word
        ]
        for line in accepted:
            self.assertEqual(runner.failure_names(preface(line)), [line], repr(line))
        self.assertEqual(runner.failure_names(preface("... and 3 more")), [],
                         "a count and no line: the writer always lists the first line collected")
        self.assertEqual(runner.failure_names(preface("not ok 1 - a", "... and 1 more")), [],
                         "a count after one short line: the writer would have listed the next one")
        self.assertEqual(runner.failure_names(preface(*[width] * 4, named(19), "... and 1 more")),
                         [width] * 4 + [named(19), "... and 1 more"],
                         "824 characters listed: a next line of 200 would not have fitted")
        self.assertEqual(runner.failure_names(preface(*[width] * 4, named(18), "... and 1 more")), [],
                         "823 characters listed: any next line would have fitted")
        short = [f"FAIL: t{n}" for n in range(runner.MAX_FAILURES)]
        self.assertEqual(runner.failure_names(preface(*short, "... and 7 more")), short + ["... and 7 more"],
                         "twenty short lines and a count: the writer lists twenty at most")
        self.assertEqual(runner.failure_names(preface(*short[:-1], "... and 7 more")), [], "nineteen short lines")
        # the writer itself: the 824-character list ends in a count, the 823-character one takes the next line
        self.assertEqual(runner._with_failures("the real tail\n", [*[width] * 4, named(19), width], 6),
                         preface(*[width] * 4, named(19), "... and 1 more"))
        self.assertEqual(runner._with_failures("the real tail\n", [*[width] * 4, named(18), width], 6),
                         preface(*[width] * 4, named(18), width))

    def test_escaped_hashes_and_colour_sequences_in_lines_the_reader_reads(self):
        """Round 8, both findings, on the reader's side: ``_writable_name`` takes ``\\#`` for a literal, as the
        collector now does, and judges a pytest line with its colour sequences removed, as the collector now does."""
        def preface(line):
            return "failures:\n" + line + "\n--- output tail ---\nthe real tail\n"

        accepted = [
            "not ok 1 - renders \\# TODO literally",
            "not ok 1 - three backslashes \\\\\\# skip x",
            "\\x1b[31mFAILED\\x1b[0m tests/test_x.py::\\x1b[1mtest_y\\x1b[0m - assert 0",
            "\\x1b[31m\\x1b[1mERROR\\x1b[0m t.py",
        ]
        for line in accepted:
            self.assertEqual(runner.failure_names(preface(line)), [line], repr(line))
        # The TAP lines refused here go on past the directive's word. A name that ends with the word is read (as
        # ``not ok 1 - a # TODO`` is in ``test_only_lines_the_collector_can_write_are_read``): the byte after the word
        # may have been past the 1,024 bytes the collector kept, and then the name alone cannot say.
        refused = {
            "not ok 1 - an escaped backslash \\\\# TODO later": "a ``#`` after an escaped backslash is a directive",
            "not ok 1 - \\# TODO then # TODO later": "a real directive after an escaped one",
            "\\x1b[31mFAILED\\x1b[0m (failures=1)": "unittest's summary line, coloured",
            "\\x1b[31mFAILED\\x1b[0m  t.py::x": "two spaces once the colours are removed",
            "\\x1b[31mFAILED": "no name after the word",
        }
        for line, why in refused.items():
            self.assertEqual(runner.failure_names(preface(line)), [], why)

    def test_whatever_the_collector_writes_is_read_back_line_for_line(self):
        """The other half of round 7's finding 1: every preface the collector and the writer produce is read, line for
        line, so the tighter reader refuses no real record. Fixed cases at the edges of ``_writable_name`` first, then
        300 seeded random outputs fed in random chunk sizes."""
        def written(data, step=4096):
            failures = runner._Failures()
            for at in range(0, len(data), step):
                failures.feed(data[at:at + step])
            failures.close()
            return runner._with_failures("the real tail\n", failures.names, failures.count)

        def listed(tail):
            return tail.split("\n--- output tail ---\n", 1)[0].split("\n")[1:]

        edge = (b" " * (runner.FAILURE_LINE_BYTES - len(b"not ok 1 # todo")) + b"not ok 1 # todo" + b"x" * 10 + b"\n"
                + b"not ok 2 - " + b"w" * 180 + b"# todo" + b"x" * 50 + b"\n"
                + b"not ok 3 - \x1b[31mred\xc2\x9b2J\rcover\tafter a tab \xf0\x9f\x98\x80 \xff\n"
                + b"=" * 70 + b"\nFAIL: test_y (t.T.test_y)\x1b[0m\n"
                + b"FAILED t.py::x # TODO y\r\n")
        tail = written(edge)
        self.assertEqual(listed(tail), ["not ok 1 # todo", "not ok 2 - " + "w" * 180 + "# todo...",
                                        "not ok 3 - \\x1b[31mred\\x9b2J\\x0dcover\tafter a tab \U0001F600 \ufffd",
                                        "FAIL: test_y (t.T.test_y)\\x1b[0m", "FAILED t.py::x # TODO y"])
        self.assertEqual(runner.failure_names(tail), listed(tail))
        rng = random.Random(7)
        heads = ["not ok 1 - ", "not ok 22 ", "FAILED t.py::", "ERROR t.py - ", "FAIL: test_", "ERROR: test_",
                 "ok 3 - ", "# fail 1", "not okay ", "FAILED (", ""]
        pieces = ["a", "Z", "_", " ", "\t", "#", "# TODO", "# skip", "#todo", "todo", "\x1b[31m", "\r", "\x07",
                  "\x9b", "\x85", "\u00a0", "\u2028", "\U0001F600", "\u00e9", "\ufffd", "\\x1b", "...",
                  "w" * 150, " " * 300, "x" * 1100]
        for case in range(300):
            lines = []
            for _ in range(rng.randrange(1, 30)):
                if rng.random() < 0.1:
                    lines.append("=" * 70)
                lines.append(rng.choice(["", " ", "  "]) + rng.choice(heads)
                             + "".join(rng.choice(pieces) for _ in range(rng.randrange(0, 12))))
            data = "\n".join(lines).encode("utf-8")
            if rng.random() < 0.2:
                data += b"\xff\xc3"  # an invalid byte and a cut sequence
            tail = written(data, rng.choice([3, 64, 1000, 4096]))
            expected = [] if tail == "the real tail\n" else listed(tail)
            self.assertEqual(runner.failure_names(tail), expected, (case, data[:300]))

    def test_the_omission_line_is_bounded_whatever_the_counts_add_up_to(self):
        """Each record states at most 999,999,999 more; the views add them up across checks, and the line they print
        stays at most ``OMITTED_CHARS`` characters."""
        names = [f"not ok {n} - a" for n in range(runner.MAX_FAILURES)]
        record = runner._with_failures("x" * 5000, names, runner.MAX_FAILURES + 999_999_999)
        self.assertEqual(runner.failure_names(record), names + ["... and 999999999 more"])
        checks = [{"name": f"t{n}", "state": "failed", "output_tail": record} for n in range(3)]
        block = cli_module.check_failures_block(checks)
        self.assertEqual(block[-1], "... and 999999999+ more")
        view = {"id": "c1", "evaluation": {"state": "failed", "checks": checks}}
        last = cli_module.failed_candidates_block([view])[-1]
        self.assertEqual(last, "  ... and 999999999+ more")
        self.assertLessEqual(len(last), cli_module.OMITTED_CHARS)

    @staticmethod
    def tail_naming(prefix, n, count=None, width=40):
        names = [f"not ok {i} - {prefix} " + "w" * width for i in range(n)]
        return runner._with_failures("x" * 5000, names[:runner.MAX_FAILURES], count or n)

    def test_the_check_summary_holds_twenty_lines_across_checks(self):
        checks = [{"name": "a_tests", "state": "failed", "output_tail": self.tail_naming("alpha", 15)},
                  {"name": "b_more", "state": "timed_out", "output_tail": self.tail_naming("beta", 20, count=30, width=150)},
                  {"name": "c_fine", "state": "passed", "output_tail": self.tail_naming("gamma", 3)}]
        block = cli_module.check_failures_block(checks)
        self.assertEqual(block[0], "--- failures (runner-reported) ---")
        listed = block[1:-1]
        self.assertEqual(len(listed), cli_module.CHECK_FAILURES)
        self.assertTrue(all(len(line) <= runner.MAX_FAILURE_CHARS for line in listed))
        self.assertEqual([line.split(":")[0] for line in listed], ["a_tests"] * 15 + ["b_more"] * 5)
        self.assertEqual(block[-1], "... and 25 more",
                         "1 of the 6 lines b_more's record listed within 1,024 characters, and the 24 it counted")
        self.assertFalse([line for line in block if "gamma" in line], "a passing check lists nothing")
        self.assertEqual(cli_module.check_failures_block([{"name": "t", "state": "failed", "output_tail": "plain"}]), [])

    @staticmethod
    def view(cid, state, checks):
        return {"id": cid, "evaluation": {"state": state, "checks": checks}}

    def test_the_propose_block_is_bounded_and_ends_with_the_last_candidates_names(self):
        views = [self.view(f"c{n}", "failed",
                           [{"name": f"tests_{k}_" + "n" * 50, "state": "failed",
                             "output_tail": self.tail_naming(f"cand{n}", 20, count=99, width=150)} for k in range(6)]
                           + [{"name": "lint", "state": "timed_out", "output_tail": ""}])
                 for n in range(1, 13)]
        block = cli_module.failed_candidates_block(views)
        self.assertEqual(block[0], "no candidate passed; failing checks and runner-reported failure names, as recorded:")
        self.assertEqual(block[1], "... 4 earlier failed candidates not listed")
        self.assertEqual(sum(1 for line in block if not line.startswith(" ") and line.startswith("c")),
                         cli_module.PROPOSE_CANDIDATES)
        last = block[block.index(next(line for line in block if line.startswith("c12: "))):]
        self.assertEqual(len([line for line in last if line.startswith("  tests_")]), cli_module.PROPOSE_FAILURES)
        self.assertTrue(last[-1].startswith("  ... and "))
        self.assertLessEqual(len("\n".join(last)), 800, "one candidate's lines fit in Syber's 800 characters")
        self.assertLessEqual(len(last[0]), cli_module.PROPOSE_HEAD_CHARS)
        self.assertIn("not ok 0 - cand12", "\n".join(block)[-800:])
        self.assertEqual(cli_module.failed_candidates_block(views + [self.view("c13", "passed", [])]), [])
        self.assertEqual(cli_module.failed_candidates_block([self.view("c1", "none", [])]), [])

    @staticmethod
    def utf16(text):
        """``text.length`` in JavaScript: UTF-16 code units."""
        return len(text.encode("utf-16-le", "surrogatepass")) // 2

    @staticmethod
    def js_quote(text):
        """``text.trim().slice(-800)`` in JavaScript, as Syber's builder quotes ``propose``: the last 800 UTF-16 code
        units, where the slice may leave half a surrogate pair at its start."""
        return text.strip().encode("utf-16-le", "surrogatepass")[-1600:].decode("utf-16-le", "surrogatepass")

    def test_cut_measures_utf16_code_units_and_keeps_surrogate_pairs_whole(self):
        """Round 7, finding 2: ``_cut`` counted Python code points, but the 800 characters Syber quotes are UTF-16 code
        units, and a character past U+FFFF takes two of them."""
        smile = "\U0001F600"
        cut = cli_module._cut
        self.assertEqual(cut("a" * 8, 8), "a" * 8)
        self.assertEqual(cut(smile * 4, 8), smile * 4, "four pairs are exactly eight units")
        self.assertEqual(cut(smile * 5, 8), smile * 2 + "...", "five pairs are ten units; five are left for the text")
        self.assertEqual(cut("a" + smile * 10, 8), "a" + smile * 2 + "...", "1 + 2 x 2 = 5 units, then the dots")
        self.assertEqual(cut(smile * 10, 8), smile * 2 + "...", "a third pair would need units 5 and 6 of 5")
        for limit in range(3, 40):
            for text in (smile * 30, "a" + smile * 30, "ab" + smile * 30 + "a"):
                shown = cut(text, limit)
                self.assertLessEqual(self.utf16(shown), limit, (limit, text))
                self.assertTrue(shown.endswith("...") and text.startswith(shown[:-3]), (limit, shown))
                shown.encode("utf-16-le")  # strict: a split pair would leave a lone surrogate and raise

    def test_the_last_candidate_survives_javascripts_800_units_with_emoji_failure_lines(self):
        """Round 7, finding 2: five failure lines of characters past U+FFFF, and a header of them. Cut by code points
        they took over 1,300 UTF-16 code units, and Syber's ``.slice(-800)`` lost the last candidate's header. Cut by
        units, its block fits, and the quote, computed here and by Node where it is installed, holds all of it."""
        smile, tube = "\U0001F600", "\U0001F9EA"
        names = [runner._cut_name(f"not ok {i} - " + smile * 300) for i in range(runner.MAX_FAILURES)]
        tail = runner._with_failures("x" * 5000, names, 30)
        self.assertEqual(runner.failure_names(tail), names[:5] + ["... and 25 more"],
                         "the record lists five lines of 200 characters, 386 UTF-16 code units each")
        views = [self.view(f"c{n}", "failed", [{"name": "tests", "state": "failed", "output_tail": tail},
                                               {"name": tube * 100, "state": "failed", "output_tail": ""}])
                 for n in (1, 2, 3)]
        block = cli_module.failed_candidates_block(views)
        last = block[block.index(next(line for line in block if line.startswith("c3: "))):]
        self.assertEqual(len(last), 1 + cli_module.PROPOSE_FAILURES + 1, last)
        self.assertTrue(last[0].startswith("c3: tests, " + tube) and last[0].endswith("..."), last[0])
        limits = ([cli_module.PROPOSE_HEAD_CHARS] + [cli_module.PROPOSE_LINE_CHARS] * cli_module.PROPOSE_FAILURES
                  + [cli_module.OMITTED_CHARS])
        for line, limit in zip(last, limits):
            self.assertLessEqual(self.utf16(line), limit, line)
        self.assertTrue(all(line.startswith("  tests: not ok ") for line in last[1:-1]), last)
        self.assertEqual(last[-1], "  ... and 25 more")
        self.assertLessEqual(self.utf16("\n".join(last)), 788)
        printed = "\n".join(block) + "\n"  # what print() writes
        quote = self.js_quote(printed)
        self.assertIn("\n" + "\n".join(last), "\n" + quote, "the quote holds the last candidate's header and lines")
        node = shutil.which("node")
        if node:  # the real JavaScript slice, where Node is installed (GitHub's hosted runners have it)
            script = ("const t = require('fs').readFileSync(0, 'utf8');"
                      "process.stdout.write(JSON.stringify(t.trim().slice(-800)));")
            done = subprocess.run([node, "-e", script], input=printed.encode("utf-8"), capture_output=True,
                                  timeout=60, check=True)
            self.assertEqual(json.loads(done.stdout.decode("utf-8")), quote)

    def test_the_propose_block_lists_no_hidden_check(self):
        """A SyberEval hidden check (``hidden.<name>``) is not named in the propose block, nor are its failure lines."""
        views = [self.view("c1", "failed",
                           [{"name": "hidden.secret", "state": "failed", "output_tail": self.tail_naming("secret", 2)},
                            {"name": "tests", "state": "failed", "output_tail": self.tail_naming("open", 1)}]),
                 self.view("c2", "failed",
                           [{"name": "hidden.secret", "state": "failed", "output_tail": self.tail_naming("secret", 2)}])]
        shown = "\n".join(cli_module.failed_candidates_block(views))
        self.assertNotIn("secret", shown)
        self.assertIn("\nc1: tests\n  tests: not ok 0 - open ", shown)
        self.assertTrue(shown.endswith("\nc2: failed"), shown)


if __name__ == "__main__":
    unittest.main()
