"""Why a search ended in error reaches the person who ran it: one bounded line of numbers and fixed words after the code.

On 2026-11-20 two factory orders failed in seconds and all that was recorded was ``search s1 error
(provider_failed)``: the detail was composed and then dropped where the search ends (``Thread.propose``). Pinned here:

- a failed Claude Code run or provider command says why on the line ``propose`` prints, after the code, so the old
  line is a prefix of the new one; a result event that marks an error adds what it says went wrong; a result that
  marks success is never read, because its text is the model's words;
- what the failure said is untrusted, and nothing of it is kept. Where the Build Thread catches the exception that
  ended the search, ``providers.failure_words`` parses its text into numbers and booleans and writes one line from
  those: the exit code, a subtype the SDK defines and an integer API status (what this repository's own code wrote
  at its start), which words of two fixed lists occur in the rest (``mentions:``), and how many characters the rest
  has and whether a read limit cut it (``text:``). Every character of the line is a digit or a character of a
  constant in the code;
- the thread keeps that line and ``Thread.search_failure`` returns it; ``propose`` prints it as it is. No rule
  decides whether a piece of the text is safe to keep or show. The property is tested directly: a line taken apart
  by its grammar and written again from its numbers and the listed words is the same line; and nothing reachable
  from the ``Thread`` object after a failed search holds a planted credential;
- the detail is words only: ``stopped``, ``error``, the refusal reasons and the exit status are what they were.

No model is called: ``claude`` is a stand-in script. Every credential is a fake built from a recipe; a text for the
stand-in names one as ``{NAME}`` and the stand-in builds the value, so no file a test writes holds one.
"""

from __future__ import annotations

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
from syberlabs import build, claude_code, providers
from syberlabs.claude_code import BIN_ENV, RESULT_ERRORS_READ, RESULT_TEXT_CHARS, result_error_text
from syberlabs.cli import main as cli
from syberlabs.errors import Rejected
from syberlabs.providers import (CREDENTIAL_WHOLE_WORDS, CREDENTIAL_WORDS, DIAGNOSTIC_PHRASES, DIAGNOSTIC_WORDS, FAILURE_DETAIL_CHARS,
                                 FAILURE_READ_CHARS, FLAGS, HOST_WORDS, STDERR_HEAD_BYTES, UNREAD, CommandProvider, FunctionProvider,
                                 failure_words, one_line, split_command, stderr_head)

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
    "SLASHED": ("pa/ss", "Wd7/", 3),        # a URL password with a slash: not a URL with credentials to the guard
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
# The two lists, as the pull request gives them: matched anywhere in a word, or only as whole words.
PHRASES = ("balance", "rate limit", "usage limit", "too long", "login", "expired", "forbidden", "invalid", "model", "not found",
           "no such file", "cannot find module", "command not found", "permission denied", "read-only", "no space",
           "unknown option", "usage", "timed out", "bwrap", "mount", "enoent", "eacces", "etimedout", "enotfound", "econnreset")
ANYWHERE = ("billing", "certificate", "connect", "credit", "namespace", "overloaded", "quota", "refused", "resolve", "timeout",
            "unauthorized")
WORDS = ("auth", "basic", "bearer", "cookie", "credential", "extraheader", "hmac", "jwt", "key", "passcode", "passphrase",
         "passw", "pwd", "secret", "session", "signature", "token")
WHOLE = ("cred", "creds", "otp", "pass", "pat", "pin", "pw", "sig", "totp")
ALL = PHRASES + ANYWHERE + WORDS + WHOLE


def lead(length: int) -> str:
    """``length`` characters of plain words that end a token, to put a read limit where a test wants it."""
    return ("notwithstanding " * length)[-length:] if length > 0 else ""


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
if config["result"] is not None:
    print(json.dumps({"type": "result", **built(config["result"])}), flush=True)
sys.stderr.buffer.write(built(config["stderr"]).encode("utf-8"))
sys.stderr.flush()
sys.exit(config["exit"])
'''

# What a failing program may write, as templates (``say``): the credential shapes of the earlier heads, and the case
# each of the four critical reviews of the printed line named. No character of any of it may be kept or shown.
PLANTED = (
    "{ANTHROPIC_KEY}", "{GITHUB_TOKEN}", "{OAUTH_TOKEN}", "{SERVER_TOKEN}", "{FINE_GRAINED_TOKEN}", "{OTHER_KEY}", "{SLACK_TOKEN}",
    "{AWS_KEY_ID}", "Authorization: Bearer {BEARER}", "-----BEGIN PRIVATE KEY-----\n{PEM_BODY}\n-----END PRIVATE KEY-----",
    "ANTHROPIC_API_KEY={KEY_VALUE}", URL, "Authorization: Basic {BASIC}", "https://deploy:{SLASHED}@git.example.test/org/repo.git",
    "https://api.example.test/v1/messages?beta=true&access_token={QUERY_WORD}", "password: {SPACED_WORD}",
    "ANTHROPIC_API_KEY = {EQUALS_WORD}", "password is {PASSWORD}", '"{PASSWORD}" is not a valid password')
REVIEWED = {  # the head a critical review read -> (the text it named, the flags the line gives for it)
    "95800b8": ("https://deploy:{PASSWORD}\x1b[0 m@git.example.test/org/repo.git", ""),      # a cut inside an escape
    "6263f7d": ("x-api-key: {OPAQUE}", "mentions: key; "),                                    # an opaque header value
    "f1bc5bc": ('password: "{PHRASE}"', "mentions: passw; "),                                 # a phrase after a label
    "b82ef12": ("{PHRASE} " + "failed " * 600 + "is not a valid password", ""),               # the label past the read limit
}
EVERY = PLANTED + tuple(text for text, _ in REVIEWED.values())
CHANNELS = {  # where a failure text is read -> what the host writes before it
    "stderr": "exit 1: no result event; ", "errors": "exit 1: error_during_execution; ", "exception": "RuntimeError: "}
# The whole grammar of a line, written apart from ``providers``.
LINE = re.compile(r"(?:exit (-?[0-9]+))?(?:: )?(no result event|success with is_error|success|error_during_execution|error_max_turns"
                  r"|error_max_budget_usd|error_max_structured_output_retries)?(?:; )?(?:API status ([0-9]{1,3}))?(?:; )?"
                  r"(?:mentions: ([a-z, -]+?))?(?:; )?(?:text: ([0-9]+) characters(, more unread)?)?")


def raised(channel: str, text: str) -> BaseException:
    """The exception that reaches the Build Thread when a provider fails with ``text`` on ``channel``, composed by
    the functions the providers call, in their order. ``Search`` checks that a real run raises the same."""
    if channel == "exception":
        return RuntimeError(text)
    read = (stderr_head(io.BytesIO(text.encode("utf-8"))) if channel == "stderr"
            else result_error_text({"is_error": True, "subtype": "error_during_execution", "errors": [text]}))
    return Rejected("provider_failed", "; ".join(part for part in (CHANNELS[channel].rstrip("; "), read) if part))


def said(exc: BaseException) -> str:
    """What an exception says: the text the thread's ``propose`` reduces where it catches it, and never keeps."""
    return exc.detail if isinstance(exc, Rejected) else f"{type(exc).__name__}: {exc}"


def kept(channel: str, text: str) -> str:
    """What the thread keeps of that failure: what its ``propose`` calls where it catches the exception."""
    return build._failure_words(raised(channel, text))


def flags_of(line: str) -> list[str]:
    return (LINE.fullmatch(line)[4] or "").split(", ") if "mentions: " in line else []


def rebuilt(line: str) -> str:
    """``line`` taken apart by ``LINE`` and written again from its numbers and the listed words, in the list's order.
    Equal to ``line`` only if every character of it is the grammar's, a digit, or a listed word's."""
    code, host, status, named, count, unread = LINE.fullmatch(line).groups()
    flags = [flag for flag in ALL if flag in (named or "").split(", ")]
    parts = [host, status and f"API status {int(status)}", flags and "mentions: " + ", ".join(flags),
             count and f"text: {int(count)} characters" + (unread or "")]
    parts = [part for part in parts if part]
    start = f"exit {int(code)}" if code else ""
    return start + ": " * bool(start and parts) + "; ".join(parts)


def holds_nothing_read(case, shown, values=(), where=None):
    """The property: the line is its own grammar, numbers and listed words, and no run of 4 characters of a
    planted value is on it outside the listed words (and ``API status``, the grammar's own, which shares four
    characters with a planted phrase); and it is bounded."""
    case.assertIsInstance(shown, str, where)
    case.assertIsNotNone(LINE.fullmatch(shown), where)
    case.assertEqual(rebuilt(shown), shown, where)
    case.assertEqual(shows(re.sub("mentions: [a-z, -]+|API status", "", shown), values, 4), [], where)
    case.assertLessEqual(len(shown), FAILURE_DETAIL_CHARS, where)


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
    """``providers.failure_words``, ``one_line`` and ``stderr_head`` on their own, and what the thread's catch
    (``build._failure_words``) makes of an exception."""

    def test_what_nine_realistic_failure_lines_say(self):
        for line, shown in (
                ("exit 1: success with is_error; API status 401; Invalid API key \u00b7 Fix external API key",
                 "exit 1: success with is_error; API status 401; mentions: invalid, key; text: 38 characters"),
                ("exit 1: error_during_execution; Credit balance is too low",
                 "exit 1: error_during_execution; mentions: balance, credit; text: 25 characters"),
                ("exit 1: no result event; Error: Cannot find module '@anthropic-ai/claude-code/cli.js'",
                 "exit 1: no result event; mentions: cannot find module; text: 60 characters"),
                ("exit 127: no result event; /bin/sh: 1: claude: not found",
                 "exit 127: no result event; mentions: not found; text: 29 characters"),
                ("exit 3: no result event; error: unknown option '--restricted' (Did you mean --restrict?)",
                 "exit 3: no result event; mentions: unknown option; text: 63 characters"),
                ('exit 1: error_during_execution; API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}',
                 "exit 1: error_during_execution; mentions: overloaded; text: 90 characters"),
                ('exit 1: no result event; API Error: 401 {"type":"error","error":{"type":"authentication_error",'
                 '"message":"invalid x-api-key"},"request_id":"req_011CSHoEeqs5C35K2UUqR7Fy"}',
                 "exit 1: no result event; mentions: invalid, auth, key; text: 145 characters"),
                ("FileNotFoundError: [Errno 2] No such file or directory: 'claude'", "mentions: no such file; text: 64 characters"),
                ("exit 1: no result event; OAuth token has expired. Please run /login",
                 "exit 1: no result event; mentions: login, expired, auth, token; text: 42 characters")):
            self.assertEqual(failure_words(line), shown)
            self.assertEqual(build._failure_words(Rejected("provider_failed", line)), shown, "what the thread keeps of it")
            holds_nothing_read(self, shown)

    def test_only_the_host_s_own_start_is_parsed_and_imitating_the_line_gains_only_its_fixed_words(self):
        for line, shown in (
                ("exit -9: error_max_turns; API status 529; boom", "exit -9: error_max_turns; API status 529; text: 4 characters"),
                ("exit 2: boom", "exit 2: text: 4 characters"),  # a provider command: its exit code, then its stderr
                ("exit 0: no result event", "exit 0: no result event"), ("exit 1:", "exit 1"), ("", ""),
                # A subtype the SDK does not define, a status of four digits, an exit code of eleven: text like any other.
                ("exit 1: error_credit_low; API status 401; boom", "exit 1: mentions: credit; text: 38 characters"),
                ("exit 1: success; API status 4011; boom", "exit 1: success; text: 21 characters"),
                ("exit 12345678901: boom", "text: 22 characters"),
                ("RuntimeError: boom", "text: 18 characters"),
                # Text that imitates the line is text, wherever it stands: nothing reads a line back.
                ("exit 1: no result event; exit 9: success; API status 200; mentions: credit",
                 "exit 1: no result event; mentions: credit; text: 49 characters"),
                ("mentions: key, credit; text: 12 characters, more unread", "mentions: credit, key; text: 55 characters"),
                ("mentions: key, hunter; text: 12 characters", "mentions: key; text: 42 characters"),
                # What a failing program can state straight after the host's start: a status of three digits at most,
                # and that more was left unread.
                ("exit 1: no result event; API status 200; boom", "exit 1: no result event; API status 200; text: 4 characters"),
                ("exit 2: boom " + UNREAD, "exit 2: text: 4 characters, more unread")):
            self.assertEqual(failure_words(line), shown, line)
            holds_nothing_read(self, shown, ["hunter"], line)
        self.assertEqual(HOST_WORDS, ("no result event", "success with is_error", "success", "error_during_execution", "error_max_turns",
                                      "error_max_budget_usd", "error_max_structured_output_retries"))
        self.assertEqual([word for word in HOST_WORDS if flags_of(failure_words("exit 1: zz; " + word))], [], "no host word is a flag")

    def test_each_listed_word_is_one_bit_and_is_written_as_the_list_spells_it(self):
        self.assertEqual((DIAGNOSTIC_PHRASES, DIAGNOSTIC_WORDS, CREDENTIAL_WORDS, CREDENTIAL_WHOLE_WORDS), (PHRASES, ANYWHERE, WORDS, WHOLE))
        self.assertEqual((FLAGS, len(set(FLAGS))), (ALL, len(ALL)))
        implied = {"command not found": ["not found"], "usage limit": ["usage"], "unauthorized": ["auth"]}  # a word in a word
        for flag in ALL:
            for form in (flag, flag.upper(), flag.title(), flag.replace(" ", "_").replace("-", " ")):
                for text in (f"zz {form} zz", f"zz;{form}=zz", f'{{"{form}": "zz"}}'):
                    shown = failure_words("exit 1: " + text)
                    self.assertEqual(shown, f"exit 1: mentions: {', '.join(f for f in ALL if f in [flag] + implied.get(flag, []))}; "
                                            f"text: {len(text)} characters", text)
            inside = flags_of(failure_words(f"exit 1: zz x{flag.replace(' ', '')}y zz"))
            self.assertEqual(flag in inside, flag in ANYWHERE + WORDS, flag)
        # A word that a zero-width space or colour codes run through is the word: ``one_line`` removes them.
        for text in ("pass\u200bword", "pass\x1b[1mword\x1b[0m"):
            self.assertEqual(flags_of(failure_words("exit 1: zz " + text)), ["passw"], ascii(text))
        # The fold is plain, ASCII letters and digits only: a Cyrillic letter or fullwidth letters make it another
        # word, and it is not flagged. A limit of usefulness.
        for text in ("p\u0430ssword", "\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44"):
            self.assertEqual(failure_words("exit 1: zz " + text), f"exit 1: text: {len('zz ' + text)} characters", ascii(text))
        # A value that is a listed word, or holds one, gives the flag and nothing else of it.
        for text, named in (("token", "token"), ("it sent secretSauce99 to /mnt/creditcard", "credit, secret"), ("hunter", "")):
            shown = failure_words("exit 1: " + text)
            self.assertEqual(shown, "exit 1: " + (f"mentions: {named}; " if named else "") + f"text: {len(text)} characters")
            holds_nothing_read(self, shown, ["secretSauce99", "/mnt/creditcard", "hunter"])

    def test_the_bound_holds_at_every_limit(self):
        start = "exit 1: success with is_error; API status 401"
        line = start + "; " + " ".join(ALL)
        count = f"; text: {len(' '.join(ALL))} characters"
        # Too long for the limit: the last flags go first, then the count, then the subtype and status, then all of it.
        forms = [f"{start}; mentions: {', '.join(ALL[:kept])}{count}" for kept in range(len(ALL), 0, -1)]
        forms += [start + count, start, "exit 1", ""]
        self.assertEqual(failure_words(line, 10_000), forms[0])
        for limit in range(-1, len(forms[0]) + 2):
            shown = failure_words(line, limit)
            self.assertEqual((shown, rebuilt(shown)), (next(form for form in forms if len(form) <= max(limit, 0)),) * 2, limit)
        self.assertEqual([failure_words(line, limit) for limit in (len(start + count), len(start), len(start) - 1, 6, 5, 0, -1)],
                         [start + count, start, "exit 1", "exit 1", "", "", ""])
        self.assertIn(failure_words(line), forms[1:len(ALL)], "the default limit: some flags, the count kept")

    def test_one_line_reads_once_marks_what_it_left_unread_and_scrubs_nothing(self):
        text = ("exit 2: \x1b[31merror\x1b[0m: first line\r\n\tsecond\x07\n\n"
                "\x1b]0;window title\x07third\x00 line\u2028fourth \u202eline\x85fifth\x1b[3")
        self.assertEqual(one_line(text), "exit 2: error: first line second third line fourth line fifth[3")
        self.assertEqual(one_line(say("key {ANTHROPIC_KEY}\n at " + URL)), say("key {ANTHROPIC_KEY} at " + URL), "not scrubbed")
        self.assertEqual(one_line("one two three", cut=True), "one two three " + UNREAD)
        whole = FAILURE_READ_CHARS // len("word ")
        self.assertEqual(one_line("word " * whole), " ".join(["word"] * whole), "all of it was read")
        self.assertEqual(one_line("word " * (whole + 1)), " ".join(["word"] * whole) + " " + UNREAD)
        self.assertEqual(failure_words("word " * (whole + 1)), f"text: {FAILURE_READ_CHARS - 1} characters, more unread")
        exact = b"a" * (STDERR_HEAD_BYTES - 6) + b" whole"
        self.assertEqual(stderr_head(io.BytesIO(exact)), exact.decode(), "exactly the limit: nothing was left unread")
        self.assertEqual(stderr_head(io.BytesIO(exact + b" more")), exact.decode() + " " + UNREAD)
        for value in (None, 3, b"bytes", ["a"], ""):
            self.assertEqual((one_line(value), failure_words(value)), ("", ""))

    def test_no_character_of_what_an_exception_said_is_in_what_the_thread_keeps(self):
        """The fixed list: each planted text on each channel, alone, with colour codes around it, and with a read
        limit in its middle. Then random text, seeded: printable and not, with planted values, escape sequences and
        pieces of the line's own grammar in it."""
        values, count = list(VALUES.values()), 0
        for template in EVERY:
            for channel in CHANNELS:
                limit = FAILURE_READ_CHARS if channel == "exception" else STDERR_HEAD_BYTES
                for text in (template, "\x1b[1;31m" + template + "\x1b[0m", lead(limit - len(say(template)) // 2) + template):
                    count += 1
                    text = say("it said " + text + " and stopped")
                    held = said(raised(channel, text))
                    self.assertTrue(shows(held, named(template)) or UNREAD in held, "the exception says what was read")
                    holds_nothing_read(self, kept(channel, text), values, (template[:30], channel))
        self.assertEqual(count, 207)
        rng = random.Random(20261204)
        pieces = values + list(ALL) + ["\x1b[0m", "\x1b[0 ", "\x1b]0;", "\n", "\t", "\x00", "\u200b", "\u0430", "\uff4b", " ", "; ", ": ", ", ",
                                       "=", '"', "exit 9: ", "success", "API status 200", "mentions: ", "text: 5 characters",
                                       "more unread", UNREAD, "@", "://", "-", "_"]
        for number in range(600):
            text = "".join(rng.choice(pieces) if rng.random() < 0.6 else chr(rng.randrange(32, 127)) for _ in range(rng.randrange(1, 60)))
            for line in (build._failure_words(Rejected("provider_failed", text)), *(kept(channel, text) for channel in CHANNELS)):
                holds_nothing_read(self, line, values, (number, ascii(text)))

    def test_the_four_reviewed_cases_on_each_channel(self):
        for head, (text, flags) in REVIEWED.items():
            for channel, start in CHANNELS.items():
                with self.subTest(head=head, channel=channel):
                    shown = kept(channel, say(text))
                    start, end = "" if channel == "exception" else start, ", more unread" if head == "b82ef12" else ""
                    self.assertRegex(shown, "^" + re.escape(start + flags) + "text: [0-9]+ characters" + end + "$")
                    holds_nothing_read(self, shown, named(text))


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

    def failing(self, name, *, exit=1, stderr="", result=None, directory=None):
        """A stand-in ``claude`` that prints an init event, then ``result`` as a result event when given, writes
        ``stderr`` and exits with ``exit``. Returns the argument list that runs it. ``stderr`` and the strings in
        ``result`` are templates (``say``): the file written here names a fake credential, the stand-in builds it."""
        directory = directory or self.root.parent
        written = json.dumps({"exit": exit, "stderr": stderr, "result": result, "recipes": RECIPES})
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


class Search(FailingCase):
    """What a failed search leaves on the thread: numbers and fixed words, and the journal as it was."""

    def test_each_way_a_claude_code_run_fails_says_why(self):
        kit = self.kit()
        for number, (name, options, expected, shown) in enumerate((
                ("stderr", {"exit": 3, "stderr": "error: unknown option '--restricted'\n(Did you mean --restrict?)\n"},
                 "exit 3: no result event; error: unknown option '--restricted' (Did you mean --restrict?)",
                 "exit 3: no result event; mentions: unknown option; text: 63 characters"),
                ("silent", {"exit": 0}, "exit 0: no result event", "exit 0: no result event"),
                ("subtype", {"exit": 1, "stderr": "API Error: 529 overloaded\n",
                             "result": {"subtype": "error_during_execution", "is_error": True, "num_turns": 0}},
                 "exit 1: error_during_execution; API Error: 529 overloaded",
                 "exit 1: error_during_execution; mentions: overloaded; text: 25 characters")), 1):
            with self.subTest(name):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                self.assertEqual(self.caught(thread, self.provider(kit, thread, self.failing(name, **options), max_calls=3)), expected)
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]),
                                 "the codes and the refusal are what they were")
                self.assertEqual(thread.search_failure("s1"), shown)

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
        # The exception that reaches the thread says what the failure said, unscrubbed ...
        self.assertEqual(self.caught(thread, self.provider(kit, thread, self.failing("leaky", exit=1, stderr=stderr))),
                         say("exit 1: no result event; API Error: 401 for key {ANTHROPIC_KEY} retrying with {GITHUB_TOKEN} "
                             "> Authorization: Bearer {BEARER}"))
        # ... and the thread keeps only this of it, here and anywhere on the object.
        self.assertEqual(thread.search_failure("s1"), "exit 1: no result event; mentions: auth, bearer, key; text: 197 characters")
        self.keeps_nothing_read(thread, thread.search_failure("s1"))
        other = kit.start("Add a CSV export, with a remote", paths=["src/", "tests/"])
        stderr = f"fatal: unable to access '{URL}': The requested URL returned error: 403\n"
        self.assertIn(PASSWORD, self.caught(other, self.provider(kit, other, self.failing("remote", exit=128, stderr=stderr))))
        self.assertEqual(other.search_failure("s1"), "exit 128: no result event; text: 126 characters")
        self.keeps_nothing_read(other, other.search_failure("s1"))
        journal = self.journal_bytes()
        self.assertEqual(shows(journal, SECRETS), [])
        for text in (b"API Error", b"no result event", b"mentions:", b"unable to access"):
            self.assertNotIn(text, journal, "the journal holds the code, never the text or the words")

    def test_a_failing_provider_command_says_why(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        script = self.root.parent / "adapter.py"
        script.write_text("import sys\nsys.stdin.read()\n"
                          "sys.stderr.write('Traceback: adapters/anthropic_adapter.py not found\\nsent ' + 'sk-ant-api03-' + 'Ab3' * 12 + '\\n')\n"
                          "sys.exit(2)\n", encoding="utf-8")
        self.assertIn(ANTHROPIC_KEY, self.caught(thread, CommandProvider([PY, str(script)], name="command", revision="1")))
        self.assertEqual(self.outcome(thread), ("error", "provider_failed", []))
        self.assertEqual(thread.search_failure("s1"), "exit 2: mentions: not found; text: 105 characters")
        self.keeps_nothing_read(thread, thread.search_failure("s1"))

    def test_a_provider_that_raises_anything_else_is_provider_error_with_its_words(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])

        def broken(space):
            raise RuntimeError(f"adapter state lost\nwhile holding {GITHUB_TOKEN}")

        self.assertEqual(self.caught(thread, FunctionProvider(broken, name="broken", revision="1")),
                         f"RuntimeError: adapter state lost\nwhile holding {GITHUB_TOKEN}")
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertEqual(thread.search_failure("s1"), "text: 87 characters", "an exception's name is text too")
        self.keeps_nothing_read(thread, thread.search_failure("s1"))

    def test_words_that_cannot_be_made_change_nothing(self):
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
        with mock.patch.object(providers, "_SEQUENCE", None):  # reading the text fails: still the same ending
            self.assertEqual(thread.propose(FunctionProvider(lambda space: 1 / 0, name="broken", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertEqual((thread.search_failure("s1"), thread.search_failure("s2")), ("", ""))

    def test_the_words_are_read_only_through_one_documented_way(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        self.assertEqual(self.caught(thread, FunctionProvider(lambda space: 1 / 0, name="broken", revision="1")),
                         "ZeroDivisionError: division by zero")
        self.assertEqual(thread.search_failure("s1"), "text: 35 characters")
        for unknown in ("s2", "", None, 1, ["s1"]):
            self.assertEqual(thread.search_failure(unknown), "", "a search this object did not run, or no search id")
        # In memory only: the same thread opened again has the code in its journal and no words.
        again = kit.open(thread.id)
        self.assertEqual(self.outcome(again), ("error", "provider_error", []))
        self.assertEqual(again.search_failure("s1"), "")

    def test_a_result_that_marks_an_error_says_what_went_wrong(self):
        """The two failed orders of 2026-11-20 were over in seconds with no turn. Claude Code reports an API refusal
        in the result event, not always on stderr (``SDKResultMessage`` in ``sdk.d.ts`` of the Agent SDK 0.3.316)."""
        kit = self.kit()
        for number, (name, result, expected, shown) in enumerate((
                ("errors", {"subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                            "errors": ["Credit balance is too low", "second\nline"]},
                 "exit 1: error_during_execution; Credit balance is too low; second line",
                 "exit 1: error_during_execution; mentions: balance, credit; text: 38 characters"),
                ("api", {"subtype": "success", "is_error": True, "api_error_status": 401, "num_turns": 0,
                         "result": "Invalid API key\nFix external API key"},
                 "exit 1: success with is_error; API status 401; Invalid API key Fix external API key",
                 "exit 1: success with is_error; API status 401; mentions: invalid, key; text: 36 characters"),
                # An error subtype without the flag: its errors are read, a ``result`` text beside them is not.
                ("subtype", {"subtype": "error_during_execution", "is_error": False, "num_turns": 0,
                             "errors": ["startup failed"], "result": MODEL_WORDS},
                 "exit 1: error_during_execution; startup failed", "exit 1: error_during_execution; text: 14 characters")), 1):
            with self.subTest(name):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                claude = self.failing(name, exit=1, stderr="", result=result)
                self.assertEqual(self.caught(thread, self.provider(kit, thread, claude, max_calls=3)), expected)
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]),
                                 "the codes and the refusal are what they were")
                self.assertEqual(thread.search_failure("s1"), shown)

    def test_a_result_that_marks_success_is_never_read(self):
        """A success result's ``result`` is the model's words: not a reason, and not the host's to read."""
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
                self.assertEqual(self.caught(thread, self.provider(kit, thread, claude, max_calls=3)), "exit 1: success; boom")
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]))
                self.assertEqual(thread.search_failure("s1"), "exit 1: success; text: 4 characters")
        # The text decides nothing: a run that exits 0 with an error-marking result ends as it always did.
        thread = kit.start("Add a CSV export, exit 0", paths=["src/", "tests/"])
        claude = self.failing("zero", exit=0, result={"subtype": "success", "is_error": True, "num_turns": 0,
                                                      "result": "Invalid API key"})
        self.assertEqual(self.caught(thread, self.provider(kit, thread, claude, max_calls=1)), "")
        self.assertEqual(self.outcome(thread), ("completed", None, ["no_change"]))
        self.assertEqual(thread.search_failure("s1"), "")

    def test_a_malformed_or_long_error_result_changes_nothing(self):
        for value in (None, "text", 3, ["result"], {}, {"is_error": True}, {"subtype": 7, "is_error": True, "errors": "no"},
                      {"is_error": True, "api_error_status": 10 ** 40}, {"is_error": True, "api_error_status": True}):
            self.assertEqual(result_error_text(value), "")
        long = result_error_text({"subtype": "error_during_execution", "errors": ["word " * 2000] + ["next"] * 9})
        words = RESULT_TEXT_CHARS // len("word ")
        self.assertEqual(long, " ".join(["word"] * words) + " " + UNREAD + "; next" * (RESULT_ERRORS_READ - 1),
                         "each string is read once, is marked if it is longer, and is not cut again")
        many = result_error_text({"subtype": "error_during_execution", "errors": [f"e{n}" for n in range(9)]})
        self.assertEqual(many, "; ".join(f"e{n}" for n in range(RESULT_ERRORS_READ)))
        with mock.patch.object(claude_code, "one_line", side_effect=RuntimeError("no shape")):
            self.assertEqual(result_error_text({"subtype": "error_during_execution", "errors": ["x"]}), "")
        for result in ({"subtype": "error_during_execution", "is_error": True, "errors": {"a": 1}, "result": 5, "api_error_status": True},
                       {"subtype": "error_during_execution", "is_error": True, "errors": [None, 3, ["x"], {"y": 1}], "result": ["z"]}):
            self.assertEqual(result_error_text(result), "")

    def test_the_longest_detail_a_run_can_make_is_not_cut_again(self):
        """Every part at its read limit: the whole is still shorter than what ``failure_words`` reads, so the thread
        marks nothing unread that was read. A subtype the SDK does not define is text like the rest."""
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        full = "f" * (RESULT_TEXT_CHARS - 2) + " g"
        result = {"subtype": "s" * 64, "is_error": True, "api_error_status": 599, "num_turns": 0,
                  "errors": [full] * (RESULT_ERRORS_READ + 3), "result": full}
        claude = self.failing("longest", exit=1, stderr="b" * (STDERR_HEAD_BYTES - 2) + " c", result=result)
        detail = self.caught(thread, self.provider(kit, thread, claude, max_calls=3))
        self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]))
        self.assertEqual(detail, "exit 1: " + "s" * 64 + "; API status 599; " + (full + "; ") * (RESULT_ERRORS_READ + 1)
                         + "b" * (STDERR_HEAD_BYTES - 2) + " c")
        self.assertLess(len(detail), FAILURE_READ_CHARS)
        self.assertEqual(thread.search_failure("s1"), f"exit 1: text: {len(detail) - len('exit 1: ')} characters")

    def test_the_four_reviewed_cases_through_real_runs_end_as_before_and_reach_no_journal(self):
        """Each run raises to the thread exactly what ``raised`` composes, so ``Line`` speaks for real runs too."""
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        expected = []
        for head, (text, _) in REVIEWED.items():
            for channel in CHANNELS:
                number = len(expected) + 1
                if channel == "exception":
                    def broken(space, text=say(text)):
                        raise RuntimeError(text)
                    provider = FunctionProvider(broken, name="broken", revision="1")
                    expected.append(("error", "provider_error"))
                else:
                    result = {"subtype": "error_during_execution", "is_error": True, "num_turns": 0, "errors": [text]}
                    claude = self.failing(f"case-{number}", exit=1, stderr=text if channel == "stderr" else "",
                                          result=result if channel == "errors" else None)
                    provider = self.provider(kit, thread, claude, max_calls=1)
                    expected.append(("error", "provider_failed"))
                self.assertEqual(self.caught(thread, provider), said(raised(channel, say(text))), (head, channel))
                self.assertEqual(thread.search_failure(f"s{number}"), kept(channel, say(text)), (head, channel))
        history = thread.history()
        self.assertEqual([(e["body"]["stopped"], e["body"]["error"]) for e in history if e["kind"] == "search_finished"], expected)
        refused = [e["body"]["value"]["reason"] for e in history if e["kind"] == "observed" and e["body"]["key"] == "proposal_refused"]
        self.assertEqual(refused, ["provider_error"] * expected.count(("error", "provider_failed")))
        self.keeps_nothing_read(thread, thread.search_failure("s1"))
        journal = self.journal_bytes()
        self.assertEqual(shows(journal, VALUES.values()), [], "no run of any credential in the journal")
        for text in (b"mentions:", b"no result event", UNREAD.encode()):
            self.assertNotIn(text, journal, "the journal holds the code, never the detail or the words")

    def test_no_planted_credential_is_kept_or_returned_on_any_channel(self):
        """Each planted text reaches one thread as the exception each channel raises. What the thread keeps and what
        ``search_failure`` returns is the line, with no run of 4 characters of the credential; and when all have
        failed, nothing reachable from the ``Thread`` object holds a run of 8."""
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        searches = [(template, channel) for template in EVERY for channel in CHANNELS]
        for number, (template, channel) in enumerate(searches, 1):
            def broken(space, exc=raised(channel, say(template))):
                raise exc
            detail = self.caught(thread, FunctionProvider(broken, name="broken", revision="1"))
            self.assertTrue(shows(detail, named(template)), "the exception said it")
            line = thread.search_failure(f"s{number}")
            self.assertEqual((line, thread._search_failures[f"s{number}"]), (kept(channel, say(template)),) * 2, (template[:30], channel))
            holds_nothing_read(self, line, VALUES.values(), (template[:30], channel))
        self.assertEqual((len(searches), len(thread._search_failures)), (69, 69))
        self.keeps_nothing_read(thread, line)
        thread._search_failures["control"] = detail  # the scan does see a text put where the words are kept
        self.assertNotEqual([run for text in reachable(thread) for run in shows(text, VALUES.values())], [])
        del thread._search_failures["control"]
        history = thread.history()
        self.assertEqual({(e["body"]["stopped"], e["body"]["error"]) for e in history if e["kind"] == "search_finished"},
                         {("error", "provider_failed"), ("error", "provider_error")})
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
        self.assertEqual(out, "search s1 error (provider_failed): exit 3: no result event; mentions: unknown option; "
                              "text: 36 characters\n")
        self.assertTrue(out.startswith("search s1 error (provider_failed)"), "what matched the old line still matches")
        # Words that cannot be made leave the old line and the old exit status.
        with mock.patch.object(build, "failure_words", side_effect=RuntimeError("no words")):
            code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, out, err), (0, "search s2 error (provider_failed)\n", ""))

    def test_the_stand_in_runs_from_a_directory_whose_name_has_a_space(self):
        """The fixtures carry their commands as argument lists and one executable file, never as a joined string."""
        self.started()
        directory = self.root.parent / "claude with a space"
        env = {BIN_ENV: self.claude_bin("spaced", directory=directory, exit=3, stderr="error: no such \x1b[1mmodel\x1b[0m\n")}
        self.assertIn(" ", env[BIN_ENV])
        code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, out, err), (0, "search s1 error (provider_failed): exit 3: no result event; mentions: model; "
                                               "text: 20 characters\n", ""))

    def test_syber_keeps_the_reason_and_no_credential(self):
        """Syber's builder runs this argv as a subprocess and keeps the last 800 characters of its stderr, or of its
        stdout when stderr is empty, as the order's failure reason."""
        home = self.root.parent / "job-home"
        home.mkdir()
        env = line0.minimal_env(home)
        for args in (line0.SYBER_ARGV["init"], line0.SYBER_ARGV["start"]):
            self.assertEqual(line0.run_step([*line0.SYBERLABS, *args], self.root, env)[0], 0)
        stderr = ("API Error: 401 authentication_error for {ANTHROPIC_KEY}\n\x1b[2mtoken {GITHUB_TOKEN}\x1b[0m\n"
                  "Authorization: Bearer {BEARER}\n" + "trace line\n" * 60)
        claude = self.claude_bin("order", exit=1, stderr=stderr)
        code, out, err = line0.run_step([*line0.SYBERLABS, *SYBER_PROPOSE], self.root, {**env, BIN_ENV: claude})
        self.assertEqual(code, 0, out + err)
        kept = (err or out)[-800:]
        self.assertEqual(kept, "search s1 error (provider_failed): exit 1: no result event; mentions: auth, bearer, token; "
                               "text: 391 characters, more unread\n")
        self.assertEqual(shows(out + err, SECRETS), [])
        self.assertEqual(shows(self.journal_bytes(), SECRETS), [])

    def test_the_four_reviewed_cases_print_numbers_and_listed_words(self):
        """Through the command Syber runs, on stderr and in a result event's ``errors`` in turn."""
        self.started()
        for number, (head, (text, _)) in enumerate(REVIEWED.items(), 1):
            channel = ("stderr", "errors")[number % 2]
            options = {"stderr": text} if channel == "stderr" else {"result": {
                "subtype": "error_during_execution", "is_error": True, "num_turns": 0, "errors": [text]}}
            with self.subTest(head=head, channel=channel):
                code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin(f"reviewed-{number}", exit=1, **options)})
                self.assertEqual((code, out, err), (0, f"search s{number} error (provider_failed): {kept(channel, say(text))}\n", ""))
                self.assertEqual(shows(out, named(text), 4), [])
        self.assertEqual(shows(self.journal_bytes(), VALUES.values()), [])

    def test_an_api_refusal_in_the_result_event_reaches_the_line_and_a_success_text_never_does(self):
        """Nothing on stderr, no turn, an error only in the result event: the line now says what the API said."""
        self.started()
        refused = {"subtype": "success", "is_error": True, "api_error_status": 401, "num_turns": 0, "duration_ms": 900,
                   "result": "Invalid API key {ANTHROPIC_KEY}\nFix external API key"}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin("refused", exit=1, result=refused)})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "search s1 error (provider_failed): exit 1: success with is_error; API status 401; "
                              "mentions: invalid, key; text: 86 characters\n")
        startup = {"subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                   "errors": ["Credit balance is too low"]}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin("startup", exit=1, result=startup)})
        self.assertEqual((code, out, err), (0, "search s2 error (provider_failed): exit 1: error_during_execution; "
                                               "mentions: balance, credit; text: 25 characters\n", ""))
        answered = {"subtype": "success", "is_error": False, "num_turns": 1, "result": MODEL_WORDS}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin("answered", exit=1, result=answered)})
        self.assertEqual((code, out, err), (0, "search s3 error (provider_failed): exit 1: success\n", ""))
        for text in (ANTHROPIC_KEY.encode(), b"Invalid API key", b"Credit balance", b"MODEL-WORDS"):
            self.assertNotIn(text, self.journal_bytes())

    def test_a_failing_command_prints_why(self):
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
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "search s1 error (provider_failed): exit 4: mentions: model; text: 28 characters\n")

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
