"""Why a search ended in error reaches the person who ran it: one bounded line of numbers and fixed words after the code.

On 2026-11-20 two factory orders failed in seconds and all that was recorded was ``search s1 error
(provider_failed)``: the detail was composed and then dropped where the search ends (``Thread.propose``). Pinned here:

- a failed Claude Code run or provider command says why on the line ``propose`` prints, after the code, so the old
  line is a prefix of the new one;
- the reason comes from fields whose values the Claude Agent SDK gives as fixed lists (``sdk.d.ts`` of
  ``@anthropic-ai/claude-agent-sdk`` 0.3.316): the result's subtype, ``api_error_status``, ``terminal_reason`` and
  ``startup_failure_reason``, an assistant event's ``error``, and a rejected ``rate_limit_event``. A value is
  written as its list spells it, and anything else as ``other``. No text a failing program or the API wrote is read
  for the line: a result event's ``errors`` and ``result`` are not read at all, and a command's stderr and an
  exception's message stay in the exception, past what ``providers.failure_words`` reads;
- the thread keeps the line and ``Thread.search_failure`` returns it; ``propose`` prints it as it is. Tested
  directly: the line is the same whatever text the failure carries; each line is made of the grammar's own words
  and digits; and nothing reachable from the ``Thread`` object after a failed search holds a planted credential;
- ``stopped``, ``error``, the refusal reasons and the exit status are what they were.

No model is called: ``claude`` is a stand-in script. Every credential is a fake built from a recipe; a text for the
stand-in names one as ``{NAME}`` and the stand-in builds the value, so no file a test writes holds one.
"""

from __future__ import annotations

import builtins
import contextlib
import io
import json
import os
import random
import re
import shlex
import sys
import textwrap
import types
import unittest
from unittest import mock

import tests.test_claude_code as cc
import tests.test_syber_line0_contract as line0
from syberlabs import build
from syberlabs.claude_code import BIN_ENV, Transcript, failure_fields, host_word
from syberlabs.cli import main as cli
from syberlabs.errors import Rejected
from syberlabs.providers import (BUILTIN_EXCEPTIONS, FAILURE_DETAIL_CHARS, FAILURE_READ_CHARS, FIELDS, HOST_WORDS, OTHER,
                                 STDERR_HEAD_BYTES, STDERR_LABEL, UNREAD, CommandProvider, FunctionProvider, exception_word,
                                 failure_words, field_word, one_line, split_command, stderr_head)

PY = sys.executable
# name -> (prefix, unit, how many times the unit repeats). The value is ``prefix + unit * times``.
RECIPES = {
    "ANTHROPIC_KEY": ("sk-ant-api03-", "Ab3", 12),
    "GITHUB_TOKEN": ("ghp_", "Zq7", 12),
    "OAUTH_TOKEN": ("gho_", "Rt4", 10),
    "SERVER_TOKEN": ("ghs_", "Lm8", 10),
    "FINE_GRAINED_TOKEN": ("github_pat_", "Vb6", 10),
    "OTHER_KEY": ("sk-", "Kd1Pq", 8),
    "SLACK_TOKEN": ("xoxb-", "Hn2", 10),
    "AWS_KEY_ID": ("AKIA", "J7QX", 4),
    "BEARER": ("eyJ", "Qw9", 14),           # the token of an ``Authorization: Bearer`` header
    "PEM_BODY": ("MIIEvQ", "Gc9w", 16),     # the body of a private key block
    "KEY_VALUE": ("n0shape", "Wz4", 5),     # the value of a ``KEY=value`` whose key names a credential: no shape
    "PASSWORD": ("hunter2", "Xy5", 3),      # the password of a URL's userinfo: no shape
    # What no pattern knows. The last four are plain words: nothing about them says what they are.
    "OPAQUE": ("opaqueCustomer", "Value123", 1),       # an opaque value after ``x-api-key:`` (the review of 6263f7d)
    "BASIC": ("dXNlcjpw", "YXNz", 4),
    "SLASHED": ("pa/ss", "Wd7/", 3),        # a URL password with a slash
    "QUERY_WORD": ("staple", "horse", 1),
    "SPACED_WORD": ("correct", "horse", 1),
    "EQUALS_WORD": ("battery", "staple", 1),
    "PHRASE": ("correct horse ", "battery staple", 1),  # the critical review's value on f1bc5bc: words and spaces
}
VALUES = {name: prefix + unit * times for name, (prefix, unit, times) in RECIPES.items()}
ANTHROPIC_KEY, GITHUB_TOKEN, BEARER, PASSWORD = (VALUES[name] for name in ("ANTHROPIC_KEY", "GITHUB_TOKEN", "BEARER", "PASSWORD"))
SECRETS = (ANTHROPIC_KEY, GITHUB_TOKEN, BEARER, PASSWORD)
URL = "https://deploy:{PASSWORD}@git.example.test/org/repo.git"  # a template: see ``say``
MODEL_WORDS = "MODEL-WORDS the assistant wrote as its answer"  # a success result's text: never read
# What Syber's builder runs (tests/test_syber_line0_contract.py, SYBER_ARGV): the consumer of the printed line.
SYBER_PROPOSE = line0.SYBER_ARGV["propose"]
RUN = 8  # no run of this many consecutive characters of a credential may be journaled or held; on the line, no run of 4
# The fixed lists, copied here from ``sdk.d.ts`` of ``@anthropic-ai/claude-agent-sdk`` 0.3.316 apart from ``providers``.
SUBTYPES = ("success", "error_during_execution", "error_max_turns", "error_max_budget_usd",
            "error_max_structured_output_retries")  # lines 6027 and 5960
SDK = {
    "API error": ("authentication_failed oauth_org_not_allowed account_on_hold verification_required billing_error rate_limit "
                  "overloaded invalid_request model_not_found server_error unknown max_output_tokens cloud_credential_error"),  # 3800
    "terminal reason": ("blocking_limit rapid_refill_breaker prompt_too_long image_error model_error api_error "
                        "malformed_tool_use_exhausted aborted_streaming aborted_tools stop_hook_prevented hook_stopped "
                        "tool_deferred max_turns background_requested completed budget_exhausted "
                        "structured_output_retry_exhausted tool_deferred_unavailable turn_setup_failed"),  # 10151
    "startup failure": ("org_pin_api_key_conflict provider_not_allowed org_verify_failed org_pin_mismatch managed_settings_invalid "
                        "remote_settings_required_unavailable gateway_signin_required gateway_access_denied proxy_invalid "
                        "temp_dir_unusable cwd_unavailable shell_tool_missing session_held_by_background worktree_resume_refused "
                        "worktree_unverified cli_version_too_old bypass_root org_config_required_unavailable org_config_refused "
                        "sandbox_required_unavailable"),  # 6213
    "rate limit": "allowed allowed_warning rejected",  # 5932
    "rate limit type": "five_hour seven_day seven_day_opus seven_day_sonnet seven_day_overage_included overage",  # 5934
    "overage disabled": ("overage_not_provisioned org_level_disabled org_level_disabled_until out_of_credits "
                         "seat_tier_level_disabled member_level_disabled seat_tier_zero_credit_limit group_zero_credit_limit "
                         "member_zero_credit_limit org_service_level_disabled no_limits_configured fetch_error unknown"),  # 5939
    "spend limit": "service channel group_pool",  # 5950
    "rate limit error": "credits_required",  # 5951
}
SDK = {label: tuple(values.split()) for label, values in SDK.items()}


def say(template: str) -> str:
    """The text ``template`` stands for: each ``{NAME}`` of a recipe replaced by its fake credential."""
    for name, value in VALUES.items():
        template = template.replace("{" + name + "}", value)
    return template


def named(template: str) -> list[str]:
    """The fake credentials ``template`` names."""
    return [value for name, value in VALUES.items() if "{" + name + "}" in template]


def shows(text, secrets, size: int = RUN) -> list[str]:
    """The runs of ``size`` characters of any of ``secrets`` that ``text`` (``str`` or ``bytes``) holds."""
    found = []
    for secret in secrets:
        for at in range(len(secret) - size + 1):
            run = secret[at:at + size]
            if (run.encode() if isinstance(text, bytes) else run) in text:
                found.append(run)
    return found


# The stand-in ``claude``. Its one argument before Claude Code's own is the path of its configuration.
FAILING = r'''
import json, sys
config = json.loads(open(sys.argv[1], encoding="utf-8").read())


def built(value):
    """``value`` with each ``{NAME}`` of a recipe replaced by the fake credential built from it, here."""
    if isinstance(value, str):
        for name, (prefix, unit, times) in config["recipes"].items():
            value = value.replace("{" + name + "}", prefix + unit * times)
        return value
    if isinstance(value, list):
        return [built(item) for item in value]
    if isinstance(value, dict):
        return {key: built(item) for key, item in value.items()}
    return value


if "--version" in sys.argv:
    print("2.1.309 (Claude Code)", flush=True)
    sys.exit(0)
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "claude_code_version": "2.1.309", "session_id": "x"}), flush=True)
for event in config["events"]:
    print(json.dumps(built(event)), flush=True)
if config["result"] is not None:
    print(json.dumps({"type": "result", **built(config["result"])}), flush=True)
sys.stderr.buffer.write(built(config["stderr"]).encode("utf-8"))
sys.stderr.flush()
sys.exit(config["exit"])
'''


def assistant(error, text="API Error: the request failed"):
    """The assistant event Claude Code writes for a failed API call (``SDKAssistantMessage``, ``sdk.d.ts`` line 3711),
    with ``error`` as its ``error`` field."""
    return {"type": "assistant", "error": error, "session_id": "x",
            "message": {"id": "m1", "model": "<synthetic>", "content": [{"type": "text", "text": text}]}}


def rate_limited(**info):
    return {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", **info}, "session_id": "x"}


# What a failing program may write, as templates (``say``): the credential shapes of the earlier heads, the case each
# of the four critical reviews of the printed line named, and text that imitates the host's own words.
PLANTED = (
    "{ANTHROPIC_KEY}", "{GITHUB_TOKEN}", "{OAUTH_TOKEN}", "{SERVER_TOKEN}", "{FINE_GRAINED_TOKEN}", "{OTHER_KEY}", "{SLACK_TOKEN}",
    "{AWS_KEY_ID}", "Authorization: Bearer {BEARER}", "-----BEGIN PRIVATE KEY-----\n{PEM_BODY}\n-----END PRIVATE KEY-----",
    "ANTHROPIC_API_KEY={KEY_VALUE}", URL, "Authorization: Basic {BASIC}", "https://deploy:{SLASHED}@git.example.test/org/repo.git",
    "https://api.example.test/v1/messages?beta=true&access_token={QUERY_WORD}", "password: {SPACED_WORD}",
    "ANTHROPIC_API_KEY = {EQUALS_WORD}", "password is {PASSWORD}", '"{PASSWORD}" is not a valid password',
    "https://deploy:{PASSWORD}\x1b[0 m@git.example.test/org/repo.git", "x-api-key: {OPAQUE}", 'password: "{PHRASE}"',
    "{PHRASE} " + "failed " * 600 + "is not a valid password",
    "API status 200; API error billing_error; rate limit rejected; spend limit group_pool {ANTHROPIC_KEY}")
# Where a failure's text stands -> the line the thread keeps, whatever that text is.
CHANNELS = {"stderr": "exit 1: no result event", "errors": "exit 1: error_during_execution",
            "result": "exit 1: success with is_error; API status 401", "exception": "exception RuntimeError"}
STATUS = re.compile(r"API status [0-9]{1,3}")


def mains(stderr: str) -> str:
    """What ``main`` put of a Claude Code run's stderr in the detail when the result had no subtype: the first 400
    bytes, decoded, then the first 300 characters (``claude_code.run_stream`` and ``_call`` on ``main``)."""
    return stderr.encode("utf-8")[:400].decode(errors="replace")[:300]


def narrower(ours: str, theirs: str) -> bool:
    """Whether ``ours`` shows nothing ``theirs`` does not: with whitespace removed from both, ``ours`` is a
    subsequence of ``theirs``. ``providers.one_line`` only removes characters and turns whitespace into spaces."""
    rest = iter("".join(theirs.split()))
    return all(ch in rest for ch in "".join(ours.split()))


def raised(channel: str, text: str) -> BaseException:
    """The exception that reaches the Build Thread when a run fails with ``text`` on ``channel``, as the providers
    compose it. ``Search`` checks that real runs raise the same."""
    if channel == "exception":
        return RuntimeError(text)
    head = one_line(mains(text)) if channel == "stderr" else ""  # stderr only without a subtype, as on main
    return Rejected("provider_failed", CHANNELS[channel] + (f"; {STDERR_LABEL}{head}" if head else ""))


def said(exc: BaseException) -> str:
    """What an exception says: the text that stays in the exception, and that the thread neither reads nor keeps."""
    return exc.detail if isinstance(exc, Rejected) else f"{type(exc).__name__}: {exc}"


def kept(channel: str, text: str) -> str:
    """What the thread keeps of that failure: what its ``propose`` calls where it catches the exception."""
    return build._failure_words(raised(channel, text))


def grammatical(line: str) -> bool:
    """Whether every part of ``line`` is a word of the grammar, written apart from ``providers``: ``exit`` and an
    integer, one of the host's words, ``API status`` and at most three digits, a label and a value of the SDK's list
    or ``other``, in that order; or ``exception`` and one of Python's own exception classes or ``other``."""
    if line == "":
        return True
    if line.startswith("exception "):
        name = line[len("exception "):]
        return name == OTHER or isinstance(getattr(builtins, name, None), type) and issubclass(getattr(builtins, name), BaseException)
    found = re.fullmatch(r"exit -?[0-9]{1,10}(?:: (.+))?", line)
    if not found:
        return False
    words = [("no result event", "success with is_error", *SUBTYPES[1:], "success", "subtype other")]
    words += [[f"{label} {value}" for value in values + (OTHER,)] for label, values in SDK.items()]
    at = -1
    for part in (found[1] or "").split("; ") if found[1] else []:
        where = 0 if part in words[0] else 1 if STATUS.fullmatch(part) else next(
            (2 + index for index, group in enumerate(words[1:]) if part in group), None)
        if where is None or where <= at:
            return False
        at = where
    return True


def reachable(root, depth: int = 8) -> list:
    """Every ``str`` and ``bytes`` reachable from ``root`` through attributes, mappings and sequences, ``depth``
    steps deep: what an object holds, wherever it holds it."""
    found, seen, todo = [], set(), [(root, 0)]
    while todo:
        value, level = todo.pop()
        if isinstance(value, (str, bytes)):
            found.append(value)
        elif level < depth and id(value) not in seen and not isinstance(value, (types.ModuleType, type, types.FunctionType,
                                                                                types.MethodType, types.BuiltinFunctionType)):
            seen.add(id(value))
            if isinstance(value, dict):
                parts = [*value.keys(), *value.values()]
            elif isinstance(value, (list, tuple, set, frozenset)):
                parts = list(value)
            else:
                parts = [*getattr(value, "__dict__", {}).values(),
                         *(getattr(value, name, None) for name in getattr(type(value), "__slots__", ()))]
            todo += [(part, level + 1) for part in parts]
    return found


class Line(unittest.TestCase):
    """``providers.failure_words`` and the words the host writes into a detail, on their own."""

    def test_each_value_the_sdk_lists_is_written_as_the_sdk_spells_it(self):
        self.assertEqual(dict(FIELDS), SDK, "the lists are the SDK's, field by field and in its order")
        self.assertEqual([label for label, _ in FIELDS], list(SDK))
        start = "exit 1: success with is_error; API status 529"
        for label, values in SDK.items():
            for value in values:
                written = field_word(label, value)
                self.assertEqual(written, f"{label} {value}")
                self.assertEqual(failure_words(f"{start}; {written}; {STDERR_LABEL}boom"), f"{start}; {written}")
                self.assertEqual(build._failure_words(Rejected("provider_failed", f"{start}; {written}")), f"{start}; {written}")
        for subtype in SUBTYPES[1:]:
            self.assertEqual(host_word({"subtype": subtype, "is_error": True}), subtype)
            self.assertEqual(failure_words(f"exit 1: {subtype}"), f"exit 1: {subtype}")
        self.assertEqual([host_word(None), host_word({"subtype": "success", "is_error": True}), host_word({"subtype": "success"})],
                         ["no result event", "success with is_error", "success"])
        self.assertEqual(HOST_WORDS, ("no result event", "success with is_error", "success", *SUBTYPES[1:], "subtype other"))
        every = "exit 1: success with is_error; API status 401; " + "; ".join(f"{label} {values[0]}" for label, values in SDK.items())
        self.assertEqual(failure_words(every), every)

    def test_anything_not_on_a_list_is_other(self):
        for label, values in SDK.items():
            for value in ("billing", values[0].upper(), values[0] + " ", " " + values[0], values[0] + "; x", "", "{ANTHROPIC_KEY}",
                          say("{ANTHROPIC_KEY}"), 3, True, 1.5, [values[0]], {values[0]: 1}):
                self.assertEqual(field_word(label, value), f"{label} other", (label, value))
            self.assertEqual(failure_words(f"exit 1: {label} other"), f"exit 1: {label} other")
            # What the host never writes is not one of its words: the parse stops there.
            self.assertEqual(failure_words(f"exit 1: {label} billing; {label} {values[0]}"), "exit 1")
        for result in ({"subtype": "error_credit_low"}, {"subtype": "Success"}, {"subtype": 7}, {}, {"subtype": say("{ANTHROPIC_KEY}")},
                       {"subtype": "success with is_error"}, {"subtype": "subtype other"}, {"subtype": "no result event"}):
            self.assertEqual(host_word(result), "subtype other", result)
        self.assertEqual(failure_words("exit 1: error_credit_low; API status 401"), "exit 1")

        class ValueError(Exception):  # the name of one of Python's own, in another module
            pass

        class Spent(KeyError):
            pass

        for exc, word in ((RuntimeError("x"), "RuntimeError"), (FileNotFoundError(2, "no such file", "claude"), "FileNotFoundError"),
                          (ZeroDivisionError(), "ZeroDivisionError"), (KeyboardInterrupt(), "KeyboardInterrupt"),
                          (ValueError("x"), OTHER), (Spent("x"), OTHER), (Rejected("provider_failed", "x"), OTHER)):
            self.assertEqual(exception_word(exc), f"exception {word}")
            self.assertEqual(failure_words(exception_word(exc)), f"exception {word}")
        self.assertIn("RuntimeError", BUILTIN_EXCEPTIONS)
        self.assertEqual(failure_words("exception Spent"), "", "a name the host never writes")

    def test_only_the_host_s_own_words_are_read(self):
        for detail, shown in (
                ("exit -9: error_max_turns; API status 529; boom", "exit -9: error_max_turns; API status 529"),
                ("exit 0: no result event", "exit 0: no result event"), ("exit 1:", "exit 1"), ("", ""),
                ("exit 2: " + STDERR_LABEL + "no result event; API error billing_error", "exit 2"),
                ("exit 1: no result event; " + STDERR_LABEL + "API status 200; API error billing_error", "exit 1: no result event"),
                ("exit 1: success; API status 4011; API error rate_limit", "exit 1: success"),
                ("exit 12345678901: no result event", ""), ("RuntimeError: boom", ""), ("exception RuntimeError: boom", ""),
                # Out of order, or twice: the parse stops at the first part that is not the next in the grammar.
                ("exit 1: API error rate_limit; API status 429", "exit 1: API error rate_limit"),
                ("exit 1: API error rate_limit; API error billing_error", "exit 1: API error rate_limit"),
                ("exit 1: rate limit rejected; rate limit type seven_day; terminal reason api_error",
                 "exit 1: rate limit rejected; rate limit type seven_day")):
            self.assertEqual(failure_words(detail), shown, detail)
            self.assertTrue(grammatical(shown), shown)
        for value in (None, 3, b"exit 1", ["exit 1"]):
            self.assertEqual(failure_words(value), "")

    def test_the_bound_holds_at_every_limit(self):
        parts = ["error_max_structured_output_retries", "API status 999"]
        parts += [f"{label} {max(values, key=len)}" for label, values in SDK.items()]
        detail = "exit -2147483648: " + "; ".join(parts)
        forms = ["exit -2147483648: " + "; ".join(parts[:kept]) for kept in range(len(parts), 0, -1)] + ["exit -2147483648", ""]
        self.assertEqual(failure_words(detail, 10_000), detail)
        for limit in range(-1, len(detail) + 2):
            shown = failure_words(detail, limit)
            self.assertEqual(shown, next(form for form in forms if len(form) <= max(limit, 0)), limit)
            self.assertTrue(grammatical(shown))
        self.assertLessEqual(len(failure_words(detail)), FAILURE_DETAIL_CHARS)
        self.assertEqual([failure_words("exception KeyboardInterrupt", limit) for limit in (27, 26, 0)], ["exception KeyboardInterrupt", "", ""])

    def test_one_line_reads_once_marks_what_it_left_unread_and_scrubs_nothing(self):
        text = ("exit 2: \x1b[31merror\x1b[0m: first line\r\n\tsecond\x07\n\n"
                "\x1b]0;window title\x07third\x00 line\u2028fourth \u202eline\x85fifth\x1b[3")
        self.assertEqual(one_line(text), "exit 2: error: first line second third line fourth line fifth[3")
        self.assertEqual(one_line(say("key {ANTHROPIC_KEY}\n at " + URL)), say("key {ANTHROPIC_KEY} at " + URL), "not scrubbed")
        self.assertEqual(one_line("one two three", cut=True), "one two three " + UNREAD)
        whole = FAILURE_READ_CHARS // len("word ")
        self.assertEqual(one_line("word " * whole), " ".join(["word"] * whole), "all of it was read")
        self.assertEqual(one_line("word " * (whole + 1)), " ".join(["word"] * whole) + " " + UNREAD)
        exact = b"a" * (STDERR_HEAD_BYTES - 6) + b" whole"
        self.assertEqual(stderr_head(io.BytesIO(exact)), exact.decode(), "exactly the limit: nothing was left unread")
        self.assertEqual(stderr_head(io.BytesIO(exact + b" more")), exact.decode() + " " + UNREAD)
        for value in (None, 3, b"bytes", ["a"], ""):
            self.assertEqual(one_line(value), "")

    def test_the_line_is_the_same_whatever_text_the_failure_carries(self):
        """Each planted text on each channel, alone and with colour codes around it, then seeded random text with
        planted values, escape sequences and pieces of the grammar in it: the line is the channel's, every time."""
        values, count = list(VALUES.values()), 0
        for template in PLANTED:
            for channel, line in CHANNELS.items():
                for text in (template, "\x1b[1;31m" + template + "\x1b[0m"):
                    count += 1
                    text = say("it said " + text + " and stopped")
                    self.assertEqual(kept(channel, text), line, (template[:30], channel))
                    if channel in ("stderr", "exception"):
                        self.assertTrue(shows(said(raised(channel, text)), named(template)) or UNREAD in said(raised(channel, text)),
                                        "the text stays in the exception, unread by the thread")
        self.assertEqual(count, 2 * len(PLANTED) * len(CHANNELS))
        rng = random.Random(20261204)
        pieces = values + [f"{label} {value}" for label, group in SDK.items() for value in group[:2]] + list(HOST_WORDS) + [
            "\x1b[0m", "\x1b]0;", "\n", "\x00", "\u200b", " ", "; ", ": ", "exit 9: ", "exit 9", "API status 200", "other",
            "exception RuntimeError", STDERR_LABEL, UNREAD, "-", "_"]
        for number in range(600):
            text = "".join(rng.choice(pieces) if rng.random() < 0.6 else chr(rng.randrange(32, 127)) for _ in range(rng.randrange(1, 60)))
            for channel, line in CHANNELS.items():
                self.assertEqual(kept(channel, text), line, (number, ascii(text)))
                self.assertEqual(failure_words(f"{line}; {STDERR_LABEL}{text}"), line, (number, ascii(text)))
            shown = build._failure_words(Rejected("provider_failed", text))
            self.assertTrue(grammatical(shown), (number, ascii(text), shown))
            self.assertEqual(shows(re.sub(STATUS, "", shown), values, 4), [], (number, ascii(text)))


class FailingCase(cc.ClaudeCodeCase):
    def caught(self, thread, provider) -> str:
        """Runs a search on ``thread`` that submits nothing. Returns what the exception that ended it said, read
        where the thread catches it (``""`` if none did): the thread itself keeps none of that."""
        with mock.patch.object(build, "_failure_words", wraps=build._failure_words) as made:
            self.assertEqual(thread.propose(provider), [])
        return said(made.call_args.args[0]) if made.called else ""

    def keeps_nothing_read(self, thread, line):
        """Nothing reachable from the ``Thread`` object holds a run of ``RUN`` characters of any planted credential."""
        strings = reachable(thread)
        self.assertIn(line, strings, "the walk reaches what the thread keeps")
        self.assertEqual([run for text in strings for run in shows(text, VALUES.values())], [])

    def failing(self, name, *, exit=1, stderr="", result=None, events=(), directory=None):
        """A stand-in ``claude`` that prints an init event, then ``events``, then ``result`` as a result event when
        given, writes ``stderr`` and exits with ``exit``. Returns the argument list that runs it. The strings are
        templates (``say``): the file written here names a fake credential, the stand-in builds it."""
        directory = directory or self.root.parent
        written = json.dumps({"exit": exit, "stderr": stderr, "result": result, "events": list(events), "recipes": RECIPES})
        self.assertEqual([value for value in VALUES.values() if value in written], [], "a template, not a value")
        config = directory / f"{name}.json"
        config.write_text(written, encoding="utf-8")
        script = directory / "claude_stand_in.py"
        script.write_text(textwrap.dedent(FAILING), encoding="utf-8")
        return [PY, str(script), str(config)]

    def claude_bin(self, name, *, directory=None, **options):
        """The stand-in as ``SYBERLABS_CLAUDE_BIN`` takes it when a path may hold a space: one executable file
        (``line0.wrapper``). A command line in that variable cannot carry such a path on Windows."""
        directory = directory or self.root.parent / f"bin-{name}"
        directory.mkdir(exist_ok=True)
        return str(line0.wrapper(self.failing(name, directory=directory, **options), directory))

    def outcome(self, thread):
        history = thread.history()
        search = [e["body"] for e in history if e["kind"] == "search_finished"][-1]
        refused = [e["body"]["value"]["reason"] for e in history
                   if e["kind"] == "observed" and e["body"]["key"] == "proposal_refused"]
        return search["stopped"], search["error"], refused


# A refused key, an exhausted balance, a spending cap, a startup failure, a prompt too long, and values that are not
# on the SDK's lists: (events, result, the line). No stderr, so the detail is the line itself.
REASONS = {
    "refused key": ([assistant("authentication_failed", "Invalid API key {ANTHROPIC_KEY}")],
                    {"subtype": "success", "is_error": True, "api_error_status": 401, "result": "Invalid API key {ANTHROPIC_KEY}"},
                    "exit 1: success with is_error; API status 401; API error authentication_failed"),
    "balance": ([assistant("billing_error")], {"subtype": "error_during_execution", "is_error": True,
                                               "errors": ["Credit balance is too low"], "terminal_reason": "api_error"},
                "exit 1: error_during_execution; API error billing_error; terminal reason api_error"),
    "spending cap": ([rate_limited(rateLimitType="seven_day", overageStatus="rejected", overageDisabledReason="member_zero_credit_limit",
                                   limitScope="group_pool", errorCode="credits_required"), assistant("rate_limit", "Spending cap exceeded")],
                     {"subtype": "success", "is_error": True, "api_error_status": 429, "result": "Spending cap exceeded"},
                     "exit 1: success with is_error; API status 429; API error rate_limit; rate limit rejected; rate limit type "
                     "seven_day; overage disabled member_zero_credit_limit; spend limit group_pool; rate limit error credits_required"),
    "startup": ([], {"subtype": "error_during_execution", "is_error": True, "startup_failure_reason": "cwd_unavailable",
                     "errors": ["the working directory {ANTHROPIC_KEY} is gone"]},
                "exit 1: error_during_execution; startup failure cwd_unavailable"),
    "too long": ([assistant("invalid_request")], {"subtype": "success", "is_error": True, "api_error_status": 400,
                                                  "terminal_reason": "prompt_too_long", "result": "Prompt is too long"},
                 "exit 1: success with is_error; API status 400; API error invalid_request; terminal reason prompt_too_long"),
    "not listed": ([rate_limited(rateLimitType="{ANTHROPIC_KEY}", limitScope=["service"]), assistant("spending_cap_exceeded")],
                   {"subtype": "error_spending_cap", "is_error": True, "terminal_reason": 7, "startup_failure_reason": "Cwd_Unavailable",
                    "errors": ["Spending cap exceeded"]},
                   "exit 1: subtype other; API error other; terminal reason other; startup failure other; rate limit rejected; "
                   "rate limit type other; spend limit other"),
}


class Search(FailingCase):
    """What a failed search leaves on the thread: numbers and fixed words, and the journal as it was."""

    def test_each_way_a_claude_code_run_fails_says_why(self):
        kit = self.kit()
        for number, (name, options, expected, shown) in enumerate((
                ("stderr", {"exit": 3, "stderr": "error: unknown option '--restricted'\n(Did you mean --restrict?)\n"},
                 "exit 3: no result event; stderr: error: unknown option '--restricted' (Did you mean --restrict?)",
                 "exit 3: no result event"),
                ("silent", {"exit": 0}, "exit 0: no result event", "exit 0: no result event"),
                ("subtype", {"exit": 1, "stderr": "API Error: 529 overloaded\n",
                             "result": {"subtype": "error_during_execution", "is_error": True, "num_turns": 0}},
                 "exit 1: error_during_execution", "exit 1: error_during_execution")), 1):
            with self.subTest(name):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                self.assertEqual(self.caught(thread, self.provider(kit, thread, self.failing(name, **options), max_calls=3)), expected)
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]),
                                 "the codes and the refusal are what they were")
                self.assertEqual(thread.search_failure("s1"), shown)

    def test_the_fields_the_sdk_lists_say_why_and_nothing_else_of_the_events_is_read(self):
        kit = self.kit()
        for number, (name, (events, result, shown)) in enumerate(REASONS.items(), 1):
            with self.subTest(name):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                claude = self.failing(f"reason-{number}", events=events, result={"num_turns": 0, **result})
                self.assertEqual(self.caught(thread, self.provider(kit, thread, claude, max_calls=3)), shown,
                                 "the detail holds the host's words and no text of an event")
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]))
                self.assertEqual(thread.search_failure("s1"), shown)
                self.assertTrue(grammatical(shown))
        # A rate limit event that did not reject is not written; nor is one whose status the SDK does not list.
        for info in ({"status": "allowed_warning", "rateLimitType": "five_hour"}, {"status": "Rejected"}, {"rateLimitType": "overage"}):
            transcript = Transcript([("t", json.dumps({"type": "rate_limit_event", "rate_limit_info": info}))])
            self.assertEqual(failure_fields(transcript), [], info)
        self.assertEqual(failure_fields(types.SimpleNamespace()), [], "words for a reader only: never raises")

    def test_the_line_is_the_same_whatever_text_the_events_carry(self):
        """The spending cap again, with every string of every event replaced: credentials, the host's own words,
        escapes, an unread marker. The line does not change, and none of that text reaches the detail."""
        events, result, shown = REASONS["spending cap"]
        kit = self.kit()
        for number, text in enumerate(PLANTED[:6] + PLANTED[-5:] + (MODEL_WORDS, ""), 1):
            with self.subTest(text=text[:30]):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                noisy = [rate_limited(**events[0]["rate_limit_info"], note=text), assistant("rate_limit", text)]
                claude = self.failing(f"noisy-{number}", events=noisy, result={
                    **result, "num_turns": 0, "result": text, "errors": [text, text], "stop_reason": text, "uuid": text})
                detail = self.caught(thread, self.provider(kit, thread, claude, max_calls=3))
                self.assertEqual((detail, thread.search_failure("s1")), (shown, shown))
                self.assertEqual(shows(re.sub(STATUS, "", detail), named(text), 4), [], "API status is the grammar's own")
        # With stderr as well: the result has a subtype, so stderr is not in the detail, as on main.
        thread = kit.start("Add a CSV export, with stderr", paths=["src/", "tests/"])
        claude = self.failing("noisy-stderr", events=events, result={**result, "num_turns": 0},
                              stderr="API status 200; API error billing_error {ANTHROPIC_KEY}\n")
        self.assertEqual(self.caught(thread, self.provider(kit, thread, claude, max_calls=3)), shown)
        self.assertEqual(thread.search_failure("s1"), shown)
        self.keeps_nothing_read(thread, shown)

    def test_the_detail_carries_stderr_only_where_main_did_and_never_more_of_it(self):
        """The critical review of 78954d2: a result with a subtype left stderr out of the detail on ``main``, and
        must still. Without a subtype, the detail holds at most what ``main``'s held: its first 300 characters."""
        kit = self.kit()
        stderr = "API Error: 401 for key {ANTHROPIC_KEY}\n"
        subtyped = (({"subtype": "error_during_execution", "is_error": True}, "error_during_execution"),
                    ({"subtype": "success", "is_error": True, "api_error_status": 401}, "success with is_error; API status 401"),
                    ({"subtype": "success", "is_error": False}, "success"),
                    ({"subtype": "error_max_budget_usd", "is_error": True}, "error_max_budget_usd"),
                    ({"subtype": "error_credit_low", "is_error": True}, "subtype other"))  # main showed the subtype
        for number, (result, words) in enumerate(subtyped, 1):
            with self.subTest(result=result):
                thread = kit.start(f"Add a CSV export, subtype {number}", paths=["src/", "tests/"])
                claude = self.failing(f"subtyped-{number}", stderr=stderr, result={"num_turns": 0, **result})
                detail = self.caught(thread, self.provider(kit, thread, claude, max_calls=3))
                self.assertEqual(detail, f"exit 1: {words}")
                self.assertEqual(shows(detail, [ANTHROPIC_KEY], 4), [], "no stderr in the detail")
        # No subtype: main's first 300 characters, as one line. Colour codes before the key put it across main's
        # cut, and one_line's removing them must not bring more of it into view.
        stderr = "\x1b[31mwarn\x1b[0m\n" * 18 + "key {ANTHROPIC_KEY}\n" + "tail {GITHUB_TOKEN}\n" * 20
        for number, (result, words) in enumerate(((None, "no result event"), ({"num_turns": 0}, "subtype other"),
                                                  ({"subtype": 7, "num_turns": 0}, "subtype other"),
                                                  ({"subtype": "e" * 65, "num_turns": 0}, "subtype other")), 1):
            with self.subTest(result=result):
                thread = kit.start(f"Add a CSV export, no subtype {number}", paths=["src/", "tests/"])
                claude = self.failing(f"bare-{number}", stderr=stderr, result=result)
                detail = self.caught(thread, self.provider(kit, thread, claude, max_calls=3))
                main_part = mains(say(stderr))
                self.assertEqual(detail, f"exit 1: {words}; {STDERR_LABEL}{one_line(main_part)}")
                self.assertTrue(narrower(detail.split(STDERR_LABEL, 1)[1], main_part), "never more than main showed")
                self.assertIn(ANTHROPIC_KEY[:20], main_part)
                self.assertNotIn(ANTHROPIC_KEY, main_part, "the key stands across main's cut")
                self.assertNotIn(ANTHROPIC_KEY, detail)
                self.assertEqual(shows(detail, [GITHUB_TOKEN], 4), [], "past main's cut")
                self.assertEqual(thread.search_failure("s1"), f"exit 1: {words}")
        self.assertTrue(narrower("a b", "a\n\tb") and not narrower("ab c", "a b"))

    def test_a_result_that_ended_on_max_turns_is_still_not_a_failure(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        claude = self.failing("turns", exit=1, stderr="ran out of turns\n",
                              result={"subtype": "error_max_turns", "is_error": True, "num_turns": 4})
        self.assertEqual(self.caught(thread, self.provider(kit, thread, claude, max_calls=1)), "")
        self.assertEqual(self.outcome(thread), ("completed", None, ["no_change"]))
        self.assertEqual(thread.search_failure("s1"), "", "a search that did not end in error leaves no words")

    def test_a_credential_on_stderr_is_neither_kept_nor_journaled(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        stderr = "API Error: 401 for key {ANTHROPIC_KEY}\nretrying with {GITHUB_TOKEN}\n> Authorization: Bearer {BEARER}\n"
        # The exception that reaches the thread says what stderr said, unscrubbed, after the label ...
        self.assertEqual(self.caught(thread, self.provider(kit, thread, self.failing("leaky", exit=1, stderr=stderr))),
                         say("exit 1: no result event; stderr: API Error: 401 for key {ANTHROPIC_KEY} retrying with {GITHUB_TOKEN} "
                             "> Authorization: Bearer {BEARER}"))
        # ... and the thread keeps only this, here and anywhere on the object.
        self.assertEqual(thread.search_failure("s1"), "exit 1: no result event")
        self.keeps_nothing_read(thread, thread.search_failure("s1"))
        journal = self.journal_bytes()
        self.assertEqual(shows(journal, SECRETS), [])
        for text in (b"API Error", b"no result event", STDERR_LABEL.encode()):
            self.assertNotIn(text, journal, "the journal holds the code, never the text or the words")

    def test_a_failing_provider_command_says_its_exit_code(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        script = self.root.parent / "adapter.py"
        script.write_text("import sys\nsys.stdin.read()\n"
                          "sys.stderr.write('no result event; API error billing_error ' + 'sk-ant-api03-' + 'Ab3' * 12 + '\\n')\n"
                          "sys.exit(2)\n", encoding="utf-8")
        detail = self.caught(thread, CommandProvider([PY, str(script)], name="command", revision="1"))
        self.assertEqual(detail, f"exit 2: {STDERR_LABEL}no result event; API error billing_error {ANTHROPIC_KEY}")
        self.assertEqual(self.outcome(thread), ("error", "provider_failed", []))
        self.assertEqual(thread.search_failure("s1"), "exit 2", "what stderr imitates is not read")
        self.keeps_nothing_read(thread, thread.search_failure("s1"))

    def test_a_provider_that_raises_anything_else_says_which_of_python_s_exceptions(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])

        class ValueError(Exception):
            def __str__(self):
                raise AssertionError("an exception's message is not read")

        def broken(space):
            raise RuntimeError(f"adapter state lost\nwhile holding {GITHUB_TOKEN}")

        def named_like_a_builtin(space):
            raise ValueError()

        self.assertEqual(self.caught(thread, FunctionProvider(broken, name="broken", revision="1")),
                         f"RuntimeError: adapter state lost\nwhile holding {GITHUB_TOKEN}")
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertEqual(thread.search_failure("s1"), "exception RuntimeError")
        self.assertEqual(thread.propose(FunctionProvider(named_like_a_builtin, name="broken", revision="1")), [])
        self.assertEqual((self.outcome(thread), thread.search_failure("s2")), (("error", "provider_error", []), "exception other"))
        self.keeps_nothing_read(thread, thread.search_failure("s1"))

    def test_words_that_cannot_be_made_change_nothing(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        with mock.patch.object(build, "failure_words", side_effect=RuntimeError("no words")):
            self.assertEqual(thread.propose(FunctionProvider(lambda space: 1 / 0, name="broken", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertEqual(thread.search_failure("s1"), "")

    def test_the_words_are_read_only_through_one_documented_way(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        self.assertEqual(self.caught(thread, FunctionProvider(lambda space: 1 / 0, name="broken", revision="1")),
                         "ZeroDivisionError: division by zero")
        self.assertEqual(thread.search_failure("s1"), "exception ZeroDivisionError")
        for unknown in ("s2", "", None, 1, ["s1"]):
            self.assertEqual(thread.search_failure(unknown), "", "a search this object did not run, or no search id")
        # In memory only: the same thread opened again has the code in its journal and no words.
        again = kit.open(thread.id)
        self.assertEqual(self.outcome(again), ("error", "provider_error", []))
        self.assertEqual(again.search_failure("s1"), "")

    def test_a_result_that_marks_success_is_never_read(self):
        """A success result's ``result`` is the model's words: not a reason, and not the host's to read."""
        kit = self.kit()
        for number, (name, result) in enumerate((
                ("flag false", {"subtype": "success", "is_error": False, "num_turns": 1, "result": MODEL_WORDS,
                                "errors": [MODEL_WORDS], "api_error_status": 500}),
                ("flag not a boolean", {"subtype": "success", "is_error": "true", "num_turns": 1, "result": MODEL_WORDS}),
                ("no flag", {"subtype": "success", "num_turns": 1, "result": MODEL_WORDS})), 1):
            with self.subTest(name):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                claude = self.failing(f"success-{number}", exit=1, stderr="boom\n", result=result)
                self.assertEqual(self.caught(thread, self.provider(kit, thread, claude, max_calls=3)), "exit 1: success")
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]))
                self.assertEqual(thread.search_failure("s1"), "exit 1: success")
        # Nothing of a result decides anything new: a run that exits 0 with an error-marking result ends as it did.
        thread = kit.start("Add a CSV export, exit 0", paths=["src/", "tests/"])
        claude = self.failing("zero", exit=0, events=[assistant("authentication_failed")],
                              result={"subtype": "success", "is_error": True, "num_turns": 0, "result": "Invalid API key"})
        self.assertEqual(self.caught(thread, self.provider(kit, thread, claude, max_calls=1)), "")
        self.assertEqual(self.outcome(thread), ("completed", None, ["no_change"]))
        self.assertEqual(thread.search_failure("s1"), "")

    def test_real_runs_raise_what_the_line_tests_compose_and_reach_no_journal(self):
        """Each run raises to the thread exactly what ``raised`` composes, so ``Line`` speaks for real runs too."""
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        expected = []
        for text in PLANTED[-5:]:
            for channel in CHANNELS:
                number = len(expected) + 1
                if channel == "exception":
                    def broken(space, text=say(text)):
                        raise RuntimeError(text)
                    provider = FunctionProvider(broken, name="broken", revision="1")
                    expected.append(("error", "provider_error"))
                else:
                    result = {"errors": {"subtype": "error_during_execution", "is_error": True, "num_turns": 0, "errors": [text]},
                              "result": {"subtype": "success", "is_error": True, "api_error_status": 401, "num_turns": 0,
                                         "result": text}}.get(channel)
                    claude = self.failing(f"case-{number}", exit=1, stderr=text if channel == "stderr" else "", result=result)
                    provider = self.provider(kit, thread, claude, max_calls=1)
                    expected.append(("error", "provider_failed"))
                self.assertEqual(self.caught(thread, provider), said(raised(channel, say(text))), (text[:30], channel))
                self.assertEqual(thread.search_failure(f"s{number}"), CHANNELS[channel], (text[:30], channel))
        history = thread.history()
        self.assertEqual([(e["body"]["stopped"], e["body"]["error"]) for e in history if e["kind"] == "search_finished"], expected)
        refused = [e["body"]["value"]["reason"] for e in history if e["kind"] == "observed" and e["body"]["key"] == "proposal_refused"]
        self.assertEqual(refused, ["provider_error"] * expected.count(("error", "provider_failed")))
        self.keeps_nothing_read(thread, thread.search_failure("s1"))
        journal = self.journal_bytes()
        self.assertEqual(shows(journal, VALUES.values()), [], "no run of any credential in the journal")
        for text in (b"no result event", b"API error", UNREAD.encode()):
            self.assertNotIn(text, journal, "the journal holds the code, never the detail or the words")

    def test_no_planted_credential_is_kept_or_returned_on_any_channel(self):
        """Each planted text reaches one thread as the exception each channel raises. What the thread keeps and what
        ``search_failure`` returns is the channel's line; and when all have failed, nothing reachable from the
        ``Thread`` object holds a run of 8 characters of any of them."""
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        searches = [(template, channel) for template in PLANTED for channel in CHANNELS]
        for number, (template, channel) in enumerate(searches, 1):
            def broken(space, exc=raised(channel, say(template))):
                raise exc
            detail = self.caught(thread, FunctionProvider(broken, name="broken", revision="1"))
            line = thread.search_failure(f"s{number}")
            self.assertEqual((line, thread._search_failures[f"s{number}"]), (CHANNELS[channel],) * 2, (template[:30], channel))
        self.assertEqual((len(searches), len(thread._search_failures)), (len(PLANTED) * 4, len(PLANTED) * 4))
        self.keeps_nothing_read(thread, line)
        self.assertTrue(shows(detail, named(PLANTED[-1])), "the last exception said it")
        thread._search_failures["control"] = detail  # the scan does see a text put where the words are kept
        self.assertNotEqual([run for text in reachable(thread) for run in shows(text, VALUES.values())], [])
        del thread._search_failures["control"]
        self.assertEqual(shows(self.journal_bytes(), VALUES.values()), [], "no run of any credential in the journal")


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
        env = {BIN_ENV: self.claude_bin("cli", exit=3, stderr="error: unknown option '--restricted'\n")}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, err), (0, ""), "the exit status and stderr are what they were")
        self.assertEqual(out, "search s1 error (provider_failed): exit 3: no result event\n")
        self.assertTrue(out.startswith("search s1 error (provider_failed)"), "what matched the old line still matches")
        # Words that cannot be made leave the old line and the old exit status.
        with mock.patch.object(build, "failure_words", side_effect=RuntimeError("no words")):
            code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, out, err), (0, "search s2 error (provider_failed)\n", ""))

    def test_the_stand_in_runs_from_a_directory_whose_name_has_a_space(self):
        """The fixtures carry their commands as argument lists and one executable file, never as a joined string."""
        self.started()
        directory = self.root.parent / "claude with a space"
        env = {BIN_ENV: self.claude_bin("spaced", directory=directory, exit=3, events=[assistant("model_not_found")],
                                        result={"subtype": "success", "is_error": True, "api_error_status": 404, "num_turns": 0})}
        self.assertIn(" ", env[BIN_ENV])
        code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, out, err), (0, "search s1 error (provider_failed): exit 3: success with is_error; API status 404; "
                                               "API error model_not_found\n", ""))

    def test_syber_keeps_the_reason_and_no_credential(self):
        """Syber's builder runs this argv as a subprocess and keeps the last 800 characters of its stderr, or of its
        stdout when stderr is empty, as the order's failure reason."""
        home = self.root.parent / "job-home"
        home.mkdir()
        env = line0.minimal_env(home)
        for args in (line0.SYBER_ARGV["init"], line0.SYBER_ARGV["start"]):
            self.assertEqual(line0.run_step([*line0.SYBERLABS, *args], self.root, env)[0], 0)
        events, result, shown = REASONS["spending cap"]
        stderr = ("API Error: 401 authentication_error for {ANTHROPIC_KEY}\n\x1b[2mtoken {GITHUB_TOKEN}\x1b[0m\n"
                  "Authorization: Bearer {BEARER}\n" + "trace line\n" * 60)
        claude = self.claude_bin("order", exit=1, stderr=stderr, events=events,
                                 result={**result, "num_turns": 0, "result": "Spending cap exceeded for {ANTHROPIC_KEY}"})
        code, out, err = line0.run_step([*line0.SYBERLABS, *SYBER_PROPOSE], self.root, {**env, BIN_ENV: claude})
        self.assertEqual(code, 0, out + err)
        self.assertEqual((err or out)[-800:], f"search s1 error (provider_failed): {shown}\n")
        self.assertEqual(shows(out + err, SECRETS), [])
        self.assertEqual(shows(self.journal_bytes(), SECRETS), [])

    def test_each_reason_prints_as_the_thread_keeps_it(self):
        """Through the command Syber runs: the reasons of ``REASONS``, and the reviewed texts on stderr and in a
        result event's ``errors`` in turn."""
        self.started()
        number = 0
        for name, (events, result, shown) in REASONS.items():
            number += 1
            with self.subTest(name):
                env = {BIN_ENV: self.claude_bin(f"reason-{number}", exit=1, events=events, result={**result, "num_turns": 0})}
                self.assertEqual(self.run_cli(*SYBER_PROPOSE, env=env), (0, f"search s{number} error (provider_failed): {shown}\n", ""))
        for text in PLANTED[-5:]:
            number += 1
            channel = ("stderr", "errors")[number % 2]
            options = {"stderr": text} if channel == "stderr" else {"result": {
                "subtype": "error_during_execution", "is_error": True, "num_turns": 0, "errors": [text]}}
            code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin(f"reviewed-{number}", exit=1, **options)})
            self.assertEqual((code, out, err), (0, f"search s{number} error (provider_failed): {CHANNELS[channel]}\n", ""))
        answered = {"subtype": "success", "is_error": False, "num_turns": 1, "result": MODEL_WORDS}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin("answered", exit=1, result=answered)})
        self.assertEqual((code, out, err), (0, f"search s{number + 1} error (provider_failed): exit 1: success\n", ""))
        journal = self.journal_bytes()
        self.assertEqual(shows(journal, VALUES.values()), [])
        for text in (b"Invalid API key", b"Credit balance", b"Spending cap", b"MODEL-WORDS", b"API error"):
            self.assertNotIn(text, journal)

    def test_a_failing_command_prints_its_exit_code(self):
        self.started()
        script = self.root.parent / "adapter.py"
        script.write_text("import sys\nsys.stdin.read()\nsys.stderr.write('no such model: claude-opus-9\\n')\nsys.exit(4)\n",
                          encoding="utf-8")
        argv = [PY, str(script)]
        line = shlex.join(argv) if os.name != "nt" else " ".join(argv)
        if split_command(line) != argv:
            self.skipTest("--command is one command line, and on Windows it cannot carry a path with a space in it "
                          "(providers.split_command); the same failure is tested without one in Search")
        code, out, err = self.run_cli("propose", "--command", line)
        self.assertEqual((code, out, err), (0, "search s1 error (provider_failed): exit 4\n", ""))

    def test_a_passing_search_prints_as_before(self):
        self.started()
        directory = self.root.parent / "bin-passing"
        directory.mkdir()
        passing = str(line0.wrapper(self.stand_in("passing", lookups=[]), directory))
        code, out, err = self.run_cli("propose", "--claude-code", "--trusted-tree", "--max-calls", "1", env={BIN_ENV: passing})
        self.assertEqual(code, 0, out + err)
        self.assertIn("search s1 completed; provider recommends c1 (a signal, not a verdict)\n", out)


if __name__ == "__main__":
    unittest.main()
