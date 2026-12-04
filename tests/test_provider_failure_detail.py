"""Why a search ended in error reaches the person who ran it: one scrubbed, bounded line after the code.

On 2026-11-20 two factory orders failed in under ten seconds and all that was recorded was
``search s1 error (provider_failed)``: the failure's detail was composed (``claude_code``, ``providers.run_json``) and
then dropped where the search ends (``Thread.propose``). These tests pin what is shown now and what is not:

- a failed Claude Code run (non-zero exit with stderr, no result event, a result with an error subtype) and a failed
  provider command each put their detail on the line ``propose`` prints, after the code, so the old line is a prefix
  of the new one;
- a result event that marks an error (``is_error`` true, or a subtype other than ``success``) adds what it says went
  wrong, which is where Claude Code reports an API refusal when stderr is empty; a result that marks success is
  never read, because its text is the model's words;
- the detail is untrusted text: a credential in it (an Anthropic-style key, a GitHub token, a bearer header, a URL
  with a user and password) never reaches the printed line or the journal, the line is one line with no control
  character or terminal escape, and it is cut at ``FAILURE_DETAIL_CHARS``;
- the detail is words only: ``stopped``, ``error``, the refusal reasons and the exit status are what they were.

The text is held unscrubbed on the thread (read through ``Thread.search_failure``) and scrubbed where it is shown
(``cli.failure_words``): the scrubber and the query guard belong to components the Build Thread may not import
(``docs/architecture.declared.json``).

No model is called and no Claude Code runs here: ``claude`` is a stand-in script that prints what its configuration
says and exits. The credentials below are built from repeated letters; none is real.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import textwrap
import unittest
from unittest import mock

import tests.test_claude_code as cc
import tests.test_syber_line0_contract as line0
from syberlabs import claude_code
from syberlabs import cli as cli_module
from syberlabs import providers
from syberlabs.claude_code import BIN_ENV, RESULT_ERRORS_READ, result_error_text
from syberlabs.cli import failure_words
from syberlabs.cli import main as cli
from syberlabs.providers import (FAILURE_DETAIL_CHARS, STDERR_HEAD_BYTES, CommandProvider, FunctionProvider, one_line,
                                 stderr_head)

PY = sys.executable
ANTHROPIC_KEY = "sk-ant-api03-" + "Ab3" * 12
GITHUB_TOKEN = "ghp_" + "Zq7" * 12
BEARER = "eyJ" + "Qw9" * 14  # the token of an ``Authorization: Bearer`` header
PASSWORD = "hunter2" + "Xy5" * 3  # the password of a URL's userinfo: no known shape
URL = f"https://deploy:{PASSWORD}@git.example.test/org/repo.git"
SECRETS = (ANTHROPIC_KEY, GITHUB_TOKEN, BEARER, PASSWORD)
WITHHELD_URL = "detail withheld: it contains a URL with a user name or password"
MODEL_WORDS = "MODEL-WORDS the assistant wrote as its answer"  # a success result's text: never read
# What Syber's builder runs (tests/test_syber_line0_contract.py, SYBER_ARGV): the consumer of the printed line.
SYBER_PROPOSE = line0.SYBER_ARGV["propose"]

FAILING = r'''
import json, sys
config = json.loads(open(CONFIG, encoding="utf-8").read())
if "--version" in sys.argv:
    print("2.1.309 (Claude Code)", flush=True)
    sys.exit(0)
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "claude_code_version": "2.1.309", "session_id": "x"}), flush=True)
if config["result"] is not None:
    print(json.dumps({"type": "result", **config["result"]}), flush=True)
sys.stderr.buffer.write(config["stderr"].encode("utf-8"))
sys.stderr.flush()
sys.exit(config["exit"])
'''


class Words(unittest.TestCase):
    """``cli.failure_words``, ``providers.one_line`` and ``providers.stderr_head`` on their own."""

    def test_each_credential_shape_is_removed(self):
        for name, text, secret in (
                ("an Anthropic-style key", f"API Error: 401 invalid x-api-key {ANTHROPIC_KEY} (request req_1)", ANTHROPIC_KEY),
                ("a GitHub token", f"remote: bad credentials for token {GITHUB_TOKEN}", GITHUB_TOKEN),
                ("a bearer header", f"> Authorization: Bearer {BEARER}\n< HTTP/1.1 401", BEARER),
                ("a URL with a user and password", f"fatal: unable to access '{URL}': 403", PASSWORD),
                ("a KEY=value pair inside a line", "env was ANTHROPIC_API_KEY=" + "n0shape" * 3 + " and it failed", "n0shape")):
            with self.subTest(name):
                shown = failure_words("exit 1: " + text)
                self.assertNotIn(secret, shown)
                self.assertTrue(shown)
        together = failure_words(f"exit 1: {ANTHROPIC_KEY} {GITHUB_TOKEN} Authorization: Bearer {BEARER} {URL}")
        for secret in SECRETS:
            self.assertNotIn(secret, together)

    def test_what_the_scrubber_rewrites_stays_readable_and_a_url_with_credentials_is_withheld_whole(self):
        self.assertEqual(failure_words(f"exit 1: API Error: 401 invalid x-api-key {ANTHROPIC_KEY} (request req_1)"),
                         "exit 1: API Error: 401 invalid x-api-key <redacted> (request req_1)")
        self.assertEqual(failure_words(f"exit 1: Authorization: Bearer {BEARER} was refused"),
                         "exit 1: Authorization: Bearer <redacted> was refused")
        # The scrubber has no rule for a URL's userinfo; the query guard recognizes it, so nothing of the line is shown.
        self.assertEqual(failure_words(f"exit 128: fatal: unable to access '{URL}': 403"), WITHHELD_URL)
        # The guard reports the first rule broken; an email address beside the URL does not hide the URL from it.
        self.assertEqual(failure_words(f"exit 128: ask ops@example.test about {URL}"), WITHHELD_URL)

    def test_a_key_that_only_reads_as_one_is_withheld(self):
        """A key no pattern matches as typed (fullwidth letters) is one to the guard's folded reading; a zero-width
        space inside a key goes with every other non-printable character, and the key is whole again."""
        fullwidth = "".join(chr(ord(ch) + 0xFEE0) if ch.isalnum() else ch for ch in ANTHROPIC_KEY)
        self.assertEqual(failure_words("exit 1: key " + fullwidth), "detail withheld: it looks like it contains a credential")
        zero_width = ANTHROPIC_KEY[:5] + "\u200b" + ANTHROPIC_KEY[5:]
        self.assertEqual(failure_words("exit 1: key " + zero_width), "exit 1: key <redacted>")

    def test_it_is_one_printable_line_without_escapes(self):
        text = ("exit 2: \x1b[31merror\x1b[0m: first line\r\n\tsecond line\x07\n\n\x1b]0;window title\x07third\x00 line"
                "\u2028fourth \u202eline\x9b31m")
        for shape in (one_line, failure_words):
            shown = shape(text)
            self.assertEqual(shown, "exit 2: error: first line second line third line fourth line31m")
            self.assertTrue(shown.isprintable())
        # Colour codes printed around, or inside, a key do not keep it from the scrubber.
        painted = f"exit 1: \x1b[1m{ANTHROPIC_KEY[:9]}\x1b[0m{ANTHROPIC_KEY[9:]}\x1b[0m end"
        self.assertEqual(failure_words(painted), "exit 1: <redacted> end")

    def test_one_line_gives_a_shape_and_scrubs_nothing(self):
        """The Build Thread's half: what it keeps is not safe to show, and says so (``Thread.search_failure``)."""
        self.assertEqual(one_line(f"exit 1:\n key {ANTHROPIC_KEY}\n at {URL}"), f"exit 1: key {ANTHROPIC_KEY} at {URL}")
        self.assertEqual(one_line("word " * 400), ("word " * 240).strip(), "only the first 1,200 characters are read")

    def test_a_long_detail_is_cut_after_it_is_scrubbed(self):
        long = "exit 1: " + "word " * 200
        shown = failure_words(long)
        self.assertEqual(len(shown), FAILURE_DETAIL_CHARS)
        self.assertTrue(shown.endswith("..."))
        self.assertEqual(failure_words("exit 1: short"), "exit 1: short")
        # A key that straddles the cut is scrubbed first, so the cut never leaves a piece of it.
        for lead in range(FAILURE_DETAIL_CHARS - len(ANTHROPIC_KEY) - 2, FAILURE_DETAIL_CHARS + 2):
            shown = failure_words("x" * lead + " " + ANTHROPIC_KEY + " tail")
            self.assertLessEqual(len(shown), FAILURE_DETAIL_CHARS)
            self.assertNotIn("sk-", shown, lead)
        # Text past four times the bound is not read, and the word that first cut lands in is not kept: here a
        # private key block shrinks to one word, which would bring a token cut short of its shape into view.
        read = 4 * FAILURE_DETAIL_CHARS
        block = "-----BEGIN PRIVATE KEY----- " + "M" * 40
        block += " " * (read - 10 - len(block) - len(" -----END PRIVATE KEY-----")) + " -----END PRIVATE KEY-----"
        self.assertEqual(len(block), read - 10)
        text = block + " " + GITHUB_TOKEN + " and more"
        self.assertEqual(text[:read][-9:], GITHUB_TOKEN[:9], "the first cut leaves nine characters of the token")
        self.assertEqual(failure_words(text), "<redacted>")

    def test_what_is_not_text_gives_no_words(self):
        for value in (None, 3, b"bytes", ["a"], ""):
            self.assertEqual(one_line(value), "")
            self.assertEqual(failure_words(value), "")

    def test_the_stderr_head_never_ends_inside_a_word_it_cut(self):
        self.assertEqual(stderr_head(io.BytesIO(b"short and whole")), "short and whole")
        exact = b"a" * (STDERR_HEAD_BYTES - 6) + b" whole"
        self.assertEqual(stderr_head(io.BytesIO(exact)), exact.decode(), "exactly the limit: nothing was cut")
        for secret, text in ((GITHUB_TOKEN, GITHUB_TOKEN), (PASSWORD, URL), (BEARER, "Bearer " + BEARER)):
            for lead in range(STDERR_HEAD_BYTES - len(text) - 2, STDERR_HEAD_BYTES + 2):
                raw = (b"e" * lead + b" " + text.encode() + b" and more words after it")
                head = stderr_head(io.BytesIO(raw))
                self.assertLessEqual(len(head.encode()), STDERR_HEAD_BYTES)
                shown = failure_words("exit 1: " + head, limit=2 * STDERR_HEAD_BYTES)  # a bound that cuts nothing
                # Whole, the secret is the scrubber's or the guard's; cut, the piece is dropped with its word.
                self.assertNotIn(secret[:6], shown, (text, lead))
        self.assertEqual(stderr_head(io.BytesIO(b"n" * (STDERR_HEAD_BYTES + 50))), "", "one cut word: nothing is kept")


class FailingCase(cc.ClaudeCodeCase):
    def failing(self, name, *, exit=1, stderr="", result=None):
        """A stand-in ``claude`` that prints an init event, then ``result`` as a result event when given, writes
        ``stderr`` and exits with ``exit``. Returns the argv prefix that runs it."""
        config = self.root.parent / f"{name}.json"
        config.write_text(json.dumps({"exit": exit, "stderr": stderr, "result": result}), encoding="utf-8")
        script = self.root.parent / f"{name}.py"
        script.write_text(f"CONFIG = {str(config)!r}\n" + textwrap.dedent(FAILING), encoding="utf-8")
        return [PY, str(script)]

    def outcome(self, thread):
        history = thread.history()
        search = [e["body"] for e in history if e["kind"] == "search_finished"][-1]
        refused = [e["body"]["value"]["reason"] for e in history
                   if e["kind"] == "observed" and e["body"]["key"] == "proposal_refused"]
        return search["stopped"], search["error"], refused


class Search(FailingCase):
    """What a failed search leaves on the thread, and the journal as it was."""

    def test_each_way_a_claude_code_run_fails_says_why(self):
        kit = self.kit()
        for number, (name, options, expected) in enumerate((
                ("stderr", {"exit": 3, "stderr": "error: unknown option '--restricted'\n(Did you mean --restrict?)\n"},
                 "exit 3: no result event; error: unknown option '--restricted' (Did you mean --restrict?)"),
                ("silent", {"exit": 0}, "exit 0: no result event"),
                ("subtype", {"exit": 1, "stderr": "API Error: 529 overloaded\n",
                             "result": {"subtype": "error_during_execution", "is_error": True, "num_turns": 0}},
                 "exit 1: error_during_execution; API Error: 529 overloaded")), 1):
            with self.subTest(name):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                found = thread.propose(self.provider(kit, thread, self.failing(name, **options), max_calls=3))
                self.assertEqual(found, [])
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]),
                                 "the codes and the refusal are what they were")
                self.assertEqual(thread.search_failure("s1"), expected)
                self.assertEqual(failure_words(expected), expected, "nothing in it to scrub: shown as it is")

    def test_a_result_that_ended_on_max_turns_is_still_not_a_failure(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        claude = self.failing("turns", exit=1, stderr="ran out of turns\n",
                              result={"subtype": "error_max_turns", "is_error": True, "num_turns": 4})
        self.assertEqual(thread.propose(self.provider(kit, thread, claude, max_calls=1)), [])
        self.assertEqual(self.outcome(thread), ("completed", None, ["no_change"]))
        self.assertEqual(thread.search_failure("s1"), "", "a search that did not end in error leaves no failure text")

    def test_a_credential_on_stderr_is_scrubbed_when_shown_and_never_journaled(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        stderr = (f"API Error: 401 for key {ANTHROPIC_KEY}\nretrying with {GITHUB_TOKEN}\n"
                  f"> Authorization: Bearer {BEARER}\n")
        self.assertEqual(thread.propose(self.provider(kit, thread, self.failing("leaky", exit=1, stderr=stderr))), [])
        # The thread holds what the failure said, unscrubbed (the Build Thread may not import the scrubber) ...
        self.assertEqual(thread.search_failure("s1"),
                         f"exit 1: no result event; API Error: 401 for key {ANTHROPIC_KEY} retrying with {GITHUB_TOKEN} "
                         f"> Authorization: Bearer {BEARER}")
        # ... and a person is shown it only through failure_words.
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "exit 1: no result event; API Error: 401 for key <redacted> retrying with <redacted> "
                         "> Authorization: Bearer <redacted>")
        other = kit.start("Add a CSV export, with a remote", paths=["src/", "tests/"])
        stderr = f"fatal: unable to access '{URL}': The requested URL returned error: 403\n"
        self.assertEqual(other.propose(self.provider(kit, other, self.failing("remote", exit=128, stderr=stderr))), [])
        self.assertEqual(failure_words(other.search_failure("s1")), WITHHELD_URL)
        journal = self.journal_bytes()
        for secret in SECRETS:
            self.assertNotIn(secret.encode(), journal)
        for text in (b"API Error", b"no result event", b"detail withheld", b"unable to access"):
            self.assertNotIn(text, journal, "the journal holds the code, never the text")

    def test_a_failing_provider_command_says_why(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        script = self.root.parent / "adapter.py"
        script.write_text("import sys\nsys.stdin.read()\n"
                          f"sys.stderr.write('Traceback: adapters/anthropic_adapter.py not found\\nkey {ANTHROPIC_KEY}\\n')\n"
                          "sys.exit(2)\n", encoding="utf-8")
        self.assertEqual(thread.propose(CommandProvider([PY, str(script)], name="command", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_failed", []))
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "exit 2: Traceback: adapters/anthropic_adapter.py not found key <redacted>")

    def test_a_provider_that_raises_anything_else_is_provider_error_with_its_text(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])

        def broken(space):
            raise RuntimeError(f"adapter state lost\nwhile holding {GITHUB_TOKEN}")

        self.assertEqual(thread.propose(FunctionProvider(broken, name="broken", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "RuntimeError: adapter state lost while holding <redacted>")

    def test_text_that_cannot_be_made_changes_nothing(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])

        class Unprintable(Exception):
            def __str__(self):
                raise ValueError("no words")

        def broken(space):
            raise Unprintable()

        self.assertEqual(thread.propose(FunctionProvider(broken, name="broken", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertEqual(thread.search_failure("s1"), "")
        with mock.patch.object(providers, "_ESCAPE", None):  # giving the text its shape fails: still the same ending
            self.assertEqual(thread.propose(FunctionProvider(lambda space: 1 / 0, name="broken", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertEqual((thread.search_failure("s1"), thread.search_failure("s2")), ("", ""))

    def test_the_failure_text_is_read_only_through_one_documented_way(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        self.assertEqual(thread.propose(FunctionProvider(lambda space: 1 / 0, name="broken", revision="1")), [])
        self.assertEqual(thread.search_failure("s1"), "ZeroDivisionError: division by zero")
        for unknown in ("s2", "", None, 1, ["s1"]):
            self.assertEqual(thread.search_failure(unknown), "", "a search this object did not run, or no search id")
        # In memory only: the same thread opened again has the code in its journal and no text.
        again = kit.open(thread.id)
        self.assertEqual(self.outcome(again), ("error", "provider_error", []))
        self.assertEqual(again.search_failure("s1"), "")

    def test_a_result_that_marks_an_error_says_what_went_wrong(self):
        """The two failed orders of 2026-11-20 were over in seconds with no turn. Claude Code reports an API refusal
        in the result event, not always on stderr (``SDKResultMessage`` in ``sdk.d.ts`` of the Agent SDK 0.3.316)."""
        kit = self.kit()
        for number, (name, result, expected) in enumerate((
                ("errors", {"subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                            "errors": ["Credit balance is too low", "second\nline"]},
                 "exit 1: error_during_execution; Credit balance is too low; second line"),
                ("api", {"subtype": "success", "is_error": True, "api_error_status": 401, "num_turns": 0,
                         "result": "Invalid API key\nFix external API key"},
                 "exit 1: success with is_error; API status 401; Invalid API key Fix external API key"),
                # An error subtype without the flag: its errors are read, a ``result`` text beside them is not.
                ("subtype", {"subtype": "error_during_execution", "is_error": False, "num_turns": 0,
                             "errors": ["startup failed"], "result": MODEL_WORDS},
                 "exit 1: error_during_execution; startup failed")), 1):
            with self.subTest(name):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                claude = self.failing(name, exit=1, stderr="", result=result)
                self.assertEqual(thread.propose(self.provider(kit, thread, claude, max_calls=3)), [])
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]),
                                 "the codes and the refusal are what they were")
                self.assertEqual(thread.search_failure("s1"), expected)
                self.assertEqual(failure_words(expected), expected)

    def test_a_result_that_marks_success_is_never_read(self):
        """A success result's ``result`` is the model's words: not a reason, and not the host's to print."""
        kit = self.kit()
        for number, (name, result) in enumerate((
                ("flag false", {"subtype": "success", "is_error": False, "num_turns": 1, "result": MODEL_WORDS,
                                "errors": [MODEL_WORDS], "api_error_status": 500}),
                ("flag not a boolean", {"subtype": "success", "is_error": "true", "num_turns": 1, "result": MODEL_WORDS}),
                ("no flag", {"subtype": "success", "num_turns": 1, "result": MODEL_WORDS})), 1):
            with self.subTest(name):
                self.assertEqual(result_error_text(result), "")
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                claude = self.failing(f"success-{number}", exit=1, stderr="boom\n", result=result)
                self.assertEqual(thread.propose(self.provider(kit, thread, claude, max_calls=3)), [])
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]))
                self.assertEqual(thread.search_failure("s1"), "exit 1: success; boom")
        # The text decides nothing: a run that exits 0 with an error-marking result ends as it always did.
        thread = kit.start("Add a CSV export, exit 0", paths=["src/", "tests/"])
        claude = self.failing("zero", exit=0, result={"subtype": "success", "is_error": True, "num_turns": 0,
                                                      "result": "Invalid API key"})
        self.assertEqual(thread.propose(self.provider(kit, thread, claude, max_calls=1)), [])
        self.assertEqual(self.outcome(thread), ("completed", None, ["no_change"]))
        self.assertEqual(thread.search_failure("s1"), "")

    def test_a_malformed_or_long_error_result_changes_nothing(self):
        for value in (None, "text", 3, ["result"], {}, {"is_error": True}, {"subtype": 7, "is_error": True, "errors": "no"}):
            self.assertEqual(result_error_text(value), "")
        long = result_error_text({"subtype": "error_during_execution", "errors": ["word " * 2000] + ["next"] * 9})
        self.assertLessEqual(len(long), STDERR_HEAD_BYTES)
        self.assertEqual(set(long.split()), {"word"}, "one bounded line; the second error is past the bound")
        many = result_error_text({"subtype": "error_during_execution", "errors": [f"e{n}" for n in range(9)]})
        self.assertEqual(many, "; ".join(f"e{n}" for n in range(RESULT_ERRORS_READ)))
        with mock.patch.object(claude_code, "one_line", side_effect=RuntimeError("no shape")):
            self.assertEqual(result_error_text({"subtype": "error_during_execution", "errors": ["x"]}), "")
        kit = self.kit()
        for number, result in enumerate((
                {"subtype": "error_during_execution", "is_error": True, "errors": {"a": 1}, "result": 5, "api_error_status": True},
                {"subtype": "error_during_execution", "is_error": True, "errors": [None, 3, ["x"], {"y": 1}], "result": ["z"]}), 1):
            with self.subTest(number):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                claude = self.failing(f"malformed-{number}", exit=1, result=result)
                self.assertEqual(thread.propose(self.provider(kit, thread, claude, max_calls=3)), [])
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]))
                self.assertEqual(thread.search_failure("s1"), "exit 1: error_during_execution")

    def test_a_credential_in_a_result_error_is_scrubbed_or_withheld_and_never_journaled(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        result = {"subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                  "errors": [f"401 for key {ANTHROPIC_KEY}", f"sent Authorization: Bearer {BEARER}", f"and {GITHUB_TOKEN}"]}
        self.assertEqual(thread.propose(self.provider(kit, thread, self.failing("keys", exit=1, result=result))), [])
        self.assertIn(ANTHROPIC_KEY, thread.search_failure("s1"), "unscrubbed on the thread, as its docstring says")
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "exit 1: error_during_execution; 401 for key <redacted>; sent Authorization: Bearer <redacted>; "
                         "and <redacted>")
        other = kit.start("Add a CSV export, with a remote", paths=["src/", "tests/"])
        result = {"subtype": "success", "is_error": True, "num_turns": 0, "result": f"fatal: unable to access '{URL}': 403"}
        self.assertEqual(other.propose(self.provider(kit, other, self.failing("userinfo", exit=1, result=result))), [])
        self.assertEqual(failure_words(other.search_failure("s1")), WITHHELD_URL)
        journal = self.journal_bytes()
        for secret in SECRETS:
            self.assertNotIn(secret.encode(), journal)
        for text in (b"401 for key", b"unable to access", b"with is_error", b"detail withheld"):
            self.assertNotIn(text, journal, "the journal holds the code, never the text")


class ProposeLine(FailingCase):
    """The line ``syberlabs propose`` prints, which is what Syber's builder keeps of a failed order."""

    def run_cli(self, *args, env=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, env or {}):
            code = cli(["--repo", str(self.root), "--home", str(self.root / ".syberlabs"),
                        "--actor", "dev@example.test", *args])
        return code, out.getvalue(), err.getvalue()

    def started(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        self.assertEqual(self.run_cli("start", "Add a CSV export for report rows", "--paths", "src", "tests")[0], 0)

    def test_the_old_line_is_a_prefix_of_the_new_one(self):
        self.started()
        stderr = "error: unknown option '--restricted'\n"
        env = {BIN_ENV: " ".join(self.failing("cli", exit=3, stderr=stderr))}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, err), (0, ""), "the exit status and stderr are what they were")
        self.assertEqual(out, "search s1 error (provider_failed): exit 3: no result event; error: unknown option "
                              "'--restricted'\n")
        self.assertTrue(out.startswith("search s1 error (provider_failed)"), "what matched the old line still matches")
        # Words that cannot be made leave the old line and the old exit status.
        with mock.patch.object(cli_module, "scrub", side_effect=RuntimeError("no scrubber")):
            code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, out, err), (0, "search s2 error (provider_failed)\n", ""))

    def test_syber_keeps_the_reason_and_no_credential(self):
        """Syber's builder runs this argv as a subprocess and keeps the last 800 characters of its stderr, or of its
        stdout when stderr is empty, as the order's failure reason."""
        home = self.root.parent / "job-home"
        home.mkdir()
        env = line0.minimal_env(home)
        for args in (line0.SYBER_ARGV["init"], line0.SYBER_ARGV["start"]):
            self.assertEqual(line0.run_step([*line0.SYBERLABS, *args], self.root, env)[0], 0)
        stderr = (f"API Error: 401 authentication_error for {ANTHROPIC_KEY}\n\x1b[2mtoken {GITHUB_TOKEN}\x1b[0m\n"
                  f"Authorization: Bearer {BEARER}\n" + "trace line\n" * 60)
        claude = line0.wrapper([str(a) for a in self.failing("order", exit=1, stderr=stderr)], self.root.parent)
        code, out, err = line0.run_step([*line0.SYBERLABS, *SYBER_PROPOSE], self.root, {**env, BIN_ENV: str(claude)})
        self.assertEqual(code, 0, out + err)
        kept = (err or out)[-800:]
        self.assertTrue(kept.startswith("search s1 error (provider_failed): exit 1: no result event; API Error: 401 "
                                        "authentication_error for <redacted> token <redacted> Authorization: Bearer "
                                        "<redacted> trace line"), kept)
        self.assertEqual(kept.count("\n"), 1, "one line")
        self.assertLessEqual(len(kept), len("search s1 error (provider_failed): ") + FAILURE_DETAIL_CHARS + 1)
        for secret in SECRETS:
            self.assertNotIn(secret, out + err)
            self.assertNotIn(secret.encode(), self.journal_bytes())

    def test_a_url_with_credentials_is_withheld_from_the_line(self):
        self.started()
        stderr = f"fatal: unable to access '{URL}': 403\n"
        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: " ".join(self.failing("url", exit=128, stderr=stderr))})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"search s1 error (provider_failed): {WITHHELD_URL}\n")
        self.assertNotIn(PASSWORD, out)

    def test_an_api_refusal_in_the_result_event_reaches_the_line_and_a_success_text_never_does(self):
        """Nothing on stderr, no turn, an error only in the result event: the line now says what the API said."""
        self.started()
        refused = {"subtype": "success", "is_error": True, "api_error_status": 401, "num_turns": 0, "duration_ms": 900,
                   "result": f"Invalid API key {ANTHROPIC_KEY}\nFix external API key"}
        code, out, err = self.run_cli(*SYBER_PROPOSE,
                                      env={BIN_ENV: " ".join(self.failing("refused", exit=1, result=refused))})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "search s1 error (provider_failed): exit 1: success with is_error; API status 401; "
                              "Invalid API key <redacted> Fix external API key\n")
        startup = {"subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                   "errors": ["Credit balance is too low"]}
        code, out, err = self.run_cli(*SYBER_PROPOSE,
                                      env={BIN_ENV: " ".join(self.failing("startup", exit=1, result=startup))})
        self.assertEqual((code, out, err), (0, "search s2 error (provider_failed): exit 1: error_during_execution; "
                                               "Credit balance is too low\n", ""))
        answered = {"subtype": "success", "is_error": False, "num_turns": 1, "result": MODEL_WORDS}
        code, out, err = self.run_cli(*SYBER_PROPOSE,
                                      env={BIN_ENV: " ".join(self.failing("answered", exit=1, result=answered))})
        self.assertEqual((code, out, err), (0, "search s3 error (provider_failed): exit 1: success\n", ""))
        for text in (ANTHROPIC_KEY.encode(), b"Invalid API key", b"Credit balance", b"MODEL-WORDS"):
            self.assertNotIn(text, self.journal_bytes())

    def test_a_failing_command_and_a_passing_search_print_as_before(self):
        self.started()
        script = self.root.parent / "adapter.py"
        script.write_text("import sys\nsys.stdin.read()\nsys.stderr.write('no such model: claude-opus-9\\n')\nsys.exit(4)\n",
                          encoding="utf-8")
        code, out, err = self.run_cli("propose", "--command", f"{PY} {script}")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "search s1 error (provider_failed): exit 4: no such model: claude-opus-9\n")
        code, out, err = self.run_cli("propose", "--claude-code", "--trusted-tree", "--max-calls", "1",
                                      env={BIN_ENV: " ".join(self.stand_in("passing", lookups=[]))})
        self.assertEqual(code, 0, out + err)
        self.assertIn("search s2 completed; provider recommends c1 (a signal, not a verdict)\n", out)


if __name__ == "__main__":
    unittest.main()
