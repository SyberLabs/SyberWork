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
- the detail is untrusted text, and no part of a credential the scrubber or the query guard knows reaches the
  printed line or the journal, wherever a limit falls. The order carries that (``syberlabs.providers``, above
  ``one_line``): the text is read once with a read limit, normalised whole, loses its last token if anything was
  left unread, is scrubbed and judged whole, is masked, and only then is cut to what is printed;
- the mask does not ask whether a text is a credential but whether it is plainly a word: an atom (letters, digits,
  underscores) is shown only as a word or a short number, and a value after a credential label or a scheme word, or
  a token with a URL's userinfo or an email address, is not shown whatever it is;
- the detail is words only: ``stopped``, ``error``, the refusal reasons and the exit status are what they were.

The text is held unscrubbed on the thread (read through ``Thread.search_failure``) and scrubbed where it is shown
(``cli.failure_words``): the scrubber and the query guard belong to components the Build Thread may not import
(``docs/architecture.declared.json``).

No model is called and no Claude Code runs here: ``claude`` is a stand-in script that prints what its configuration
says and exits. Every credential here is a fake, built from a recipe (a prefix and a repeated unit). A text that
goes to the stand-in names one as ``{NAME}``, and the stand-in builds the value itself from the same recipe, so no
file a test writes holds a credential's value.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import sys
import textwrap
import unittest
from unittest import mock

import tests.test_claude_code as cc
import tests.test_syber_line0_contract as line0
from syberlabs import claude_code
from syberlabs import cli as cli_module
from syberlabs import providers
from syberlabs.claude_code import BIN_ENV, RESULT_ERRORS_READ, RESULT_TEXT_CHARS, result_error_text
from syberlabs.cli import MASK, failure_words
from syberlabs.cli import main as cli
from syberlabs.providers import (FAILURE_DETAIL_CHARS, FAILURE_READ_CHARS, STDERR_HEAD_BYTES, CommandProvider,
                                 FunctionProvider, one_line, split_command, stderr_head)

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
    # What no pattern of the scrubber or the guard knows. The last three are plain words: only where they stand
    # (after a label and a separator) says what they are.
    "OPAQUE": ("opaqueCustomer", "Credential123", 1),  # the critical review's value after ``x-api-key:``
    "BASIC": ("dXNlcjpw", "YXNz", 4),
    "SLASHED": ("pa/ss", "Wd7/", 3),        # a URL password with a slash: not a URL with credentials to the guard
    "QUERY_WORD": ("staple", "horse", 1),
    "SPACED_WORD": ("correct", "horse", 1),
    "EQUALS_WORD": ("battery", "staple", 1),
}
VALUES = {name: prefix + unit * times for name, (prefix, unit, times) in RECIPES.items()}
ANTHROPIC_KEY, GITHUB_TOKEN, BEARER, PASSWORD = (VALUES[name] for name in ("ANTHROPIC_KEY", "GITHUB_TOKEN", "BEARER", "PASSWORD"))
SECRETS = (ANTHROPIC_KEY, GITHUB_TOKEN, BEARER, PASSWORD)
URL = "https://deploy:{PASSWORD}@git.example.test/org/repo.git"  # a template: see ``say``
WITHHELD_URL = "detail withheld: it contains a URL with a user name or password"
MODEL_WORDS = "MODEL-WORDS the assistant wrote as its answer"  # a success result's text: never read
# What Syber's builder runs (tests/test_syber_line0_contract.py, SYBER_ARGV): the consumer of the printed line.
SYBER_PROPOSE = line0.SYBER_ARGV["propose"]
RUN = 8  # no run of this many consecutive characters of a credential may be shown or journaled


def say(template: str) -> str:
    """The text ``template`` stands for: each ``{NAME}`` of a recipe replaced by its fake credential."""
    for name, value in VALUES.items():
        template = template.replace("{" + name + "}", value)
    return template


def named(template: str) -> list[str]:
    """The fake credentials ``template`` names."""
    return [value for name, value in VALUES.items() if "{" + name + "}" in template]


def shows(text, secrets) -> list[str]:
    """The runs of ``RUN`` characters of any of ``secrets`` that ``text`` (``str`` or ``bytes``) holds."""
    found = []
    for secret in secrets:
        for at in range(len(secret) - RUN + 1):
            run = secret[at:at + RUN]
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

# The credential shapes the scrubber (``factory.harness.scrub``) or the query guard knows, as templates.
SHAPES = (
    ("an Anthropic-style key", "{ANTHROPIC_KEY}"),
    ("a GitHub token", "{GITHUB_TOKEN}"),
    ("a GitHub OAuth token", "{OAUTH_TOKEN}"),
    ("a GitHub server token", "{SERVER_TOKEN}"),
    ("a fine-grained GitHub token", "{FINE_GRAINED_TOKEN}"),
    ("an sk- key", "{OTHER_KEY}"),
    ("a Slack token", "{SLACK_TOKEN}"),
    ("an AWS key id", "{AWS_KEY_ID}"),
    ("a bearer header", "Authorization: Bearer {BEARER}"),
    ("a private key block", "-----BEGIN PRIVATE KEY-----\n{PEM_BODY}\n-----END PRIVATE KEY-----"),
    ("a KEY=value pair", "ANTHROPIC_API_KEY={KEY_VALUE}"),
    ("a URL with a user and password", URL),
    # The critical review's case on 95800b8: an escape sequence that holds a space, inside the URL's userinfo.
    ("a URL with an escape in its userinfo", "https://deploy:{PASSWORD}\x1b[0 m@git.example.test/org/repo.git"),
)
REVIEWED = SHAPES[-1][1]
# What the mask closes (each was shown on 6263f7d): template -> what is shown of it.
MASKED = {
    "x-api-key: {OPAQUE}": "x-api-key: " + MASK,  # the critical review's case on 6263f7d
    "Authorization: Basic {BASIC}": "Authorization: " + MASK,
    "https://api.example.test/v1/messages?beta=true&access_token={QUERY_WORD}":
        f"https://api.example.test/{MASK}/messages?beta=true&access_token={MASK}",
    "https://deploy:{SLASHED}@git.example.test/org/repo.git": MASK,
    "password: {SPACED_WORD}": "password: " + MASK,
    "ANTHROPIC_API_KEY = {EQUALS_WORD}": "ANTHROPIC_API_KEY = " + MASK,
}
HEADER = next(iter(MASKED))
SHAPES += tuple((template.split("{")[0], template) for template in MASKED)
TAIL = " and more words after it"
SEQUENCE = re.compile(r"\x1b\[[0-9; ]*m")
CHANNELS = {  # where a failure text is read -> (what the line says before it, the read limit on the text)
    "stderr": ("exit 1: no result event; ", STDERR_HEAD_BYTES),
    "errors": ("exit 1: error_during_execution; ", RESULT_TEXT_CHARS),
    "result": ("exit 1: success with is_error; ", RESULT_TEXT_CHARS),
    "exception": ("RuntimeError: ", FAILURE_READ_CHARS - len("RuntimeError: ")),
}


def detail(channel: str, text: str) -> str:
    """What the thread holds for ``text`` read through ``channel``: the functions the provider and the Build Thread
    call, in their order. ``Matrix`` checks every case on this; ``Search`` checks that a real run gives the same."""
    if channel == "exception":
        return one_line("RuntimeError: " + text)
    if channel == "stderr":
        read = stderr_head(io.BytesIO(text.encode("utf-8")))
    else:
        field = {"errors": {"subtype": "error_during_execution", "errors": [text]}, "result": {"subtype": "success", "result": text}}
        read = result_error_text({"is_error": True, **field[channel]})
    return one_line("; ".join(part for part in (CHANNELS[channel][0].rstrip("; "), read) if part))


def lead(length: int, padded: bool) -> str:
    """``length`` characters of plain words that end a token. ``padded``: nearly all of them colour codes, which
    normalising removes, so what follows lands at the start of the printed line however far into the read it is."""
    if length <= 0:
        return ""
    pads = (length - 12) // 4 if padded and length >= 12 else 0
    return "\x1b[0m" * pads + ("notwithstanding " * length)[4 * pads - length:]


def odd_atoms(line: str) -> list[str]:
    """The atoms of ``line`` (runs of letters, digits and underscores) that are neither plainly a word, nor a short
    number, nor part of the marker: the structural property of a printed line is that there are none. Written apart
    from ``cli._mask``: letters in groups of at most 15 between underscores, one case style, 40 characters."""
    found = []
    for atom in re.findall(r"\w+", line.replace(MASK, " ")):
        groups = [group for group in atom.split("_") if group]
        word = len(atom) <= 40 and all(group.isascii() and group.isalpha() and len(group) <= 15 for group in groups) and (
            all(map(str.islower, groups)) or all(map(str.isupper, groups)) or all(map(str.istitle, groups)))
        if not (word or (atom.isascii() and atom.isdigit() and len(atom) <= 4)):
            found.append(atom)
    return found


def marks(construct: str) -> list[int]:
    """Where a limit is put, counted from the start of ``construct``: before it, across it, at its end, just after
    it, well after it (the construct and what follows it are in full view), and at every position inside and just
    after each escape sequence it holds."""
    n = len(construct)
    found = {0, 1, 3, RUN, n // 3, n // 2, 2 * n // 3, n - 3, n - 1, n, n + 1, n + 40}
    for match in SEQUENCE.finditer(construct):
        found |= set(range(match.start() + 1, match.end() + 2))
    return sorted(at for at in found if 0 <= at <= n + 40)


def cases() -> list[tuple]:
    """The fixed list: ``(shape, channel, limit kind, padded lead, coloured, mark, template)``. No randomness.

    ``read``: the channel's read limit falls ``mark`` characters into the construct. ``print``: the bound on what is
    printed does, counted on the normalised line.
    """
    found = []
    for shape, template in SHAPES:
        for coloured in (False, True):
            construct = "\x1b[1;31m" + template + "\x1b[0m" if coloured else template
            for channel, (before, limit) in CHANNELS.items():
                for padded in (False, True):
                    for mark in marks(say(construct)):
                        found.append((shape, channel, "read", padded, coloured, mark, lead(limit - mark, padded) + construct + TAIL))
            shown = one_line(say(construct))
            for channel in ("stderr", "errors", "exception"):
                for padded in (False, True):
                    for mark in marks(shown):
                        plain = lead(FAILURE_DETAIL_CHARS - len(CHANNELS[channel][0]) - mark, False)
                        found.append((shape, channel, "print", padded, coloured, mark,
                                      ("\x1b[0m" * 8 if padded else "") + plain + construct + TAIL))
    return found


class Words(unittest.TestCase):
    """``cli.failure_words``, ``providers.one_line`` and ``providers.stderr_head`` on their own."""

    def test_each_credential_shape_is_removed(self):
        for shape, template in SHAPES:
            with self.subTest(shape):
                shown = failure_words("exit 1: failed with " + say(template) + " (request req_1)")
                self.assertEqual(shows(shown, named(template)), [])
                self.assertTrue(shown)
        together = failure_words(say("exit 1: {ANTHROPIC_KEY} {GITHUB_TOKEN} Authorization: Bearer {BEARER} " + URL))
        self.assertEqual(shows(together, SECRETS), [])

    def test_what_the_scrubber_rewrites_stays_readable_and_a_url_with_credentials_is_withheld_whole(self):
        self.assertEqual(failure_words(say("exit 1: API Error: 401 invalid x-api-key {ANTHROPIC_KEY} (request req_1)")),
                         "exit 1: API Error: 401 invalid x-api-key <redacted> (request <redacted>)")
        self.assertEqual(failure_words(say("exit 1: Authorization: Bearer {BEARER} was refused")),
                         "exit 1: Authorization: <redacted> was refused")
        # The scrubber has no rule for a URL's userinfo; the query guard recognizes it, so nothing of the line is shown.
        self.assertEqual(failure_words(say(f"exit 128: fatal: unable to access '{URL}': 403")), WITHHELD_URL)
        # The guard reports the first rule broken; an email address beside the URL does not hide the URL from it.
        self.assertEqual(failure_words(say(f"exit 128: ask ops@example.test about {URL}")), WITHHELD_URL)

    def test_a_key_that_only_reads_as_one_is_withheld(self):
        """A key no pattern matches as typed (fullwidth letters) is one to the guard's folded reading; a zero-width
        space inside a key goes with every other non-printable character, and the key is whole again."""
        fullwidth = "".join(chr(ord(ch) + 0xFEE0) if ch.isalnum() else ch for ch in ANTHROPIC_KEY)
        self.assertEqual(failure_words("exit 1: key " + fullwidth), "detail withheld: it looks like it contains a credential")
        zero_width = ANTHROPIC_KEY[:5] + "\u200b" + ANTHROPIC_KEY[5:]
        self.assertEqual(failure_words("exit 1: key " + zero_width), "exit 1: key <redacted>")

    def test_it_is_one_printable_line_without_escapes(self):
        text = ("exit 2: \x1b[31merror\x1b[0m: first line\r\n\tsecond line\x07\n\n\x1b]0;window title\x07third\x00 line"
                "\u2028fourth \u202eline\x9b31m\x85fifth")
        for shape in (one_line, failure_words):
            shown = shape(text)
            self.assertEqual(shown, "exit 2: error: first line second line third line fourth line fifth",
                             "the 8-bit CSI (U+009B) reads as ESC [, and U+0085 is a line end")
            self.assertTrue(shown.isprintable())
        # Colour codes printed around, or inside, a key do not keep it from the scrubber.
        painted = f"exit 1: \x1b[1m{ANTHROPIC_KEY[:9]}\x1b[0m{ANTHROPIC_KEY[9:]}\x1b[0m end"
        self.assertEqual(failure_words(painted), "exit 1: <redacted> end")

    def test_an_escape_without_its_end_is_where_the_text_ends(self):
        """A terminal swallows what follows an escape sequence it cannot read to its end; so does the host, and the
        token the sequence is attached to goes too, as at a cut."""
        self.assertEqual(one_line("one two\x1b[31"), "one")
        self.assertEqual(one_line("one two \x1b]0;a title with no end"), "one")
        self.assertEqual(one_line("one two\x1b"), "one")
        self.assertEqual(one_line("title \x1b]0;window\x07shown \x1b(Bhere"), "title shown here", "read to its end: removed")
        hidden = say("see https://deploy:{PASSWORD}\x1b]0;@git.example.test/ and more")
        self.assertEqual(one_line(hidden), "see")
        self.assertEqual(shows(failure_words(hidden), [PASSWORD]), [])

    def test_one_line_reads_once_and_scrubs_nothing(self):
        """The Build Thread's half: what it keeps is not safe to show, and says so (``Thread.search_failure``)."""
        self.assertEqual(one_line(say(f"exit 1:\n key {{ANTHROPIC_KEY}}\n at {URL}")), say(f"exit 1: key {{ANTHROPIC_KEY}} at {URL}"))
        whole = FAILURE_READ_CHARS // len("word ")
        self.assertEqual(one_line("word " * whole), " ".join(["word"] * whole), "all of it was read: nothing is dropped")
        self.assertEqual(one_line("word " * (whole + 1)), " ".join(["word"] * (whole - 1)),
                         "more than the read limit: the last token read goes, whole or not")
        self.assertEqual(one_line("one two three", cut=True), "one two", "the caller left text unread")
        for text in ("exit 1: short", "word " * 2000, say(REVIEWED) * 90, "\x1b[0m" * 999 + "a b"):
            once = one_line(text)
            self.assertEqual(one_line(once), once, "a text that was read is not cut again")
            self.assertLess(len(once), FAILURE_READ_CHARS)

    def test_a_long_detail_is_cut_last_and_at_a_token_boundary(self):
        shown = failure_words("exit 1: " + "word " * 200)
        self.assertLessEqual(len(shown), FAILURE_DETAIL_CHARS)
        self.assertGreater(len(shown), FAILURE_DETAIL_CHARS - len("word "))
        self.assertEqual(shown.split(), ["exit", "1:"] + ["word"] * (len(shown.split()) - 3) + ["..."])
        self.assertEqual(failure_words("exit 1: short"), "exit 1: short")
        self.assertEqual(failure_words("-" * 3000), "...", "one token longer than the bound: none of it")
        exact = "exit 1: " + lead(FAILURE_DETAIL_CHARS - len("exit 1: ") + 1, False).rstrip()
        self.assertEqual((failure_words(exact), len(exact)), (exact, FAILURE_DETAIL_CHARS), "exactly the bound: nothing is cut")
        # The bound holds for every answer, a withheld detail's included: the longest fixed form that fits, or nothing.
        for limit, shown in ((63, WITHHELD_URL), (62, "detail withheld"), (15, "detail withheld"), (14, ""), (0, ""), (-1, "")):
            self.assertEqual(failure_words(say("exit 128: " + URL), limit), shown, limit)
        for limit in (0, 1, 3, 4, 8, 20):
            self.assertLessEqual(len(failure_words("exit 1: " + "word " * 200, limit)), limit)
        self.assertEqual(failure_words("exit 1: " + "word " * 200, 20), "exit 1: word ...")
        # A key that straddles the bound is scrubbed first, so the cut never leaves a piece of it.
        for before in range(FAILURE_DETAIL_CHARS - len(ANTHROPIC_KEY) - 2, FAILURE_DETAIL_CHARS + 2):
            shown = failure_words("x" * before + " " + ANTHROPIC_KEY + " tail")
            self.assertLessEqual(len(shown), FAILURE_DETAIL_CHARS)
            self.assertEqual(shows(shown, [ANTHROPIC_KEY]), [], before)

    def test_what_is_not_text_gives_no_words(self):
        for value in (None, 3, b"bytes", ["a"], ""):
            self.assertEqual(one_line(value), "")
            self.assertEqual(failure_words(value), "")

    def test_what_no_pattern_knew_is_masked(self):
        """The shapes the scrubber and the guard have no rule for. Each was shown whole on 6263f7d."""
        for template, masked in MASKED.items():
            with self.subTest(template):
                shown = failure_words(say("exit 1: " + template + " was refused"))
                self.assertEqual(shown, "exit 1: " + masked + " was refused")
                self.assertEqual(shows(shown, named(template)), [])
        # A value is masked for where it stands, plain word or not, and one that is itself a label or a scheme word
        # does not hide the next. An atom is shown only as a word or a short number.
        for text, shown in (
                ("the password=hunter next", f"the password={MASK} next"),
                ('{"password": "hunter"} next', '{"password": ' + MASK + " next"),
                ("Set-Cookie: sid=hunter; Path=/", f"Set-Cookie: {MASK} Path=/"),
                ("token Bearer hunter stays", f"token {MASK} stays"),
                ("password: token: hunter stays", f"password: {MASK} stays"),
                ("basic hunter, then Token hunter.", f"basic {MASK} then Token {MASK}"),
                ("mail ops@example.test or deploy@host:path", f"mail {MASK} or {MASK}"),
                ("'@scope/pkg' in node_modules/@scope/pkg", "'@scope/pkg' in node_modules/@scope/pkg"),
                ("ftp://host/a@b and \uff53\uff45\uff43 and caf\u00e9", f"{MASK} and {MASK} and {MASK}"),
                ("hash 9f86d081884c7d65, id req_011CS, v2", f"hash {MASK}, id {MASK}"),
                ("OpaqueCustomerValue aGVsbG8 abcdefghijklmnop abcdefghijklmno", f"{MASK} abcdefghijklmno"),
                ("codes 12345 1234 0 and 4111-1111-1111-11111", f"codes {MASK} 1234 0 and 4111-1111-1111-{MASK}"),
                ("max_tokens: 4096 of error_max_structured_output_retries", f"max_tokens: {MASK} of error_max_structured_output_retries"),
                ("password: ... and Bearer ...", "password: ... and Bearer ...")):
            with self.subTest(text):
                self.assertEqual(failure_words(text), shown)
                self.assertEqual(odd_atoms(shown), [])
                self.assertEqual(failure_words(shown), shown, "masking a masked line changes nothing")

    def test_a_realistic_failure_line_stays_readable(self):
        for line in (
                "exit 1: success with is_error; API status 401; Invalid API key \u00b7 Fix external API key",
                "exit 1: error_during_execution; Credit balance is too low",
                "exit 1: no result event; Error: Cannot find module '@anthropic-ai/claude-code/cli.js'",
                "exit 127: no result event; /bin/sh: 1: claude: not found",
                "exit 3: no result event; error: unknown option '--restricted' (Did you mean --restrict?)",
                'exit 1: error_during_execution; API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'):
            self.assertEqual(failure_words(line), line)
        # What over-removal costs: a request id, a CamelCase name, the word after "token".
        for line, shown in (
                ('exit 1: no result event; API Error: 401 {"type":"error","error":{"type":"authentication_error",'
                 '"message":"invalid x-api-key"},"request_id":"req_011CSHoEeqs5C35K2UUqR7Fy"}',
                 'exit 1: no result event; API Error: 401 {"type":"error","error":{"type":"authentication_error",'
                 '"message":"invalid x-api-key"},"request_id":"' + MASK + '"}'),
                ("FileNotFoundError: [Errno 2] No such file or directory: 'claude'",
                 MASK + ": [Errno 2] No such file or directory: 'claude'"),
                ("exit 1: no result event; OAuth token has expired. Please run /login",
                 f"exit 1: no result event; {MASK} token {MASK} expired. Please run /login")):
            self.assertEqual(failure_words(line), shown)
            self.assertEqual(failure_words(shown), shown)

    def test_the_stderr_head_is_normalised_and_loses_its_last_token_when_more_was_written(self):
        self.assertEqual(stderr_head(io.BytesIO(b"short\r\n and \x1b[1mwhole\x1b[0m\n")), "short and whole")
        exact = b"a" * (STDERR_HEAD_BYTES - 6) + b" whole"
        self.assertEqual(stderr_head(io.BytesIO(exact)), exact.decode(), "exactly the limit: nothing was left unread")
        self.assertEqual(stderr_head(io.BytesIO(exact + b" more")), "a" * (STDERR_HEAD_BYTES - 6),
                         "more was written: the last token read goes, though the cut fell after it")
        self.assertEqual(stderr_head(io.BytesIO(b"n" * (STDERR_HEAD_BYTES + 50))), "", "one cut token: nothing is kept")


class Matrix(unittest.TestCase):
    """No part of a credential is shown and every atom shown is plainly a word, wherever a limit falls."""

    def test_no_run_of_a_known_credential_is_shown_wherever_a_limit_falls(self):
        listed = cases()
        counts = {}
        for shape, channel, kind, padded, coloured, mark, template in listed:
            counts[(channel, kind)] = counts.get((channel, kind), 0) + 1
            held = detail(channel, say(template))
            shown = failure_words(held)
            where = (shape, channel, kind, padded, coloured, mark)
            self.assertEqual(shows(shown, named(template)), [], where)
            self.assertEqual(odd_atoms(shown), [], where)  # the property itself: only words, short numbers, the marker
            self.assertEqual(failure_words(shown), shown, where)
            self.assertLessEqual(len(shown), FAILURE_DETAIL_CHARS, where)
            self.assertTrue(shown.isprintable() and shown == " ".join(shown.split()), where)
            self.assertEqual(one_line(held), held, where)
        # The list is fixed: these are its sizes, by where the text is read and which limit is placed.
        self.assertEqual(counts, {("stderr", "read"): 1162, ("errors", "read"): 1162, ("result", "read"): 1162,
                                  ("exception", "read"): 1162, ("stderr", "print"): 912, ("errors", "print"): 912,
                                  ("exception", "print"): 912})
        self.assertEqual(len(listed), 7384)

    def test_the_reviewed_case_at_each_limit(self):
        """A URL whose userinfo holds an escape sequence with a space in it. The read limit, then the print bound,
        falls inside the password, inside the escape (each position, the one after its space included), and just
        after it; colour codes ahead of the URL keep what is left of it inside the printed bound."""
        url = say(REVIEWED)
        escape = SEQUENCE.search(url)
        inside = [url.index(PASSWORD) + len(PASSWORD) // 2, *range(escape.start() + 1, escape.end()), escape.end(), escape.end() + 1]
        self.assertIn(url.index("\x1b[0 ") + len("\x1b[0 "), inside, "the cut the review named: just after the space")
        for channel, (before, limit) in CHANNELS.items():
            for mark in inside:
                with self.subTest(channel=channel, limit="read", mark=mark):
                    shown = failure_words(detail(channel, lead(limit - mark, True) + url + TAIL))
                    self.assertEqual(shows(shown, [PASSWORD]), [])
                    self.assertNotIn("deploy:", shown, "the token the cut reached is gone, not only its password")
        shown_url = one_line(url)
        for mark in (shown_url.index(PASSWORD) + len(PASSWORD) // 2, shown_url.index("@"), shown_url.index("@") + 1):
            for channel in ("stderr", "errors", "exception"):
                with self.subTest(channel=channel, limit="print", mark=mark):
                    text = "\x1b[0m" * 8 + lead(FAILURE_DETAIL_CHARS - len(CHANNELS[channel][0]) - mark, False) + url + TAIL
                    self.assertEqual(failure_words(detail(channel, text)), WITHHELD_URL)


class FailingCase(cc.ClaudeCodeCase):
    def failing(self, name, *, exit=1, stderr="", result=None, directory=None):
        """A stand-in ``claude`` that prints an init event, then ``result`` as a result event when given, writes
        ``stderr`` and exits with ``exit``. Returns the argv prefix that runs it: an argument list, so a path with a
        space in it survives. ``stderr`` and the strings in ``result`` are templates (``say``): the file written
        here names a fake credential and the stand-in builds it."""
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
        stderr = "API Error: 401 for key {ANTHROPIC_KEY}\nretrying with {GITHUB_TOKEN}\n> Authorization: Bearer {BEARER}\n"
        self.assertEqual(thread.propose(self.provider(kit, thread, self.failing("leaky", exit=1, stderr=stderr))), [])
        # The thread holds what the failure said, unscrubbed (the Build Thread may not import the scrubber) ...
        self.assertEqual(thread.search_failure("s1"),
                         say("exit 1: no result event; API Error: 401 for key {ANTHROPIC_KEY} retrying with {GITHUB_TOKEN} "
                             "> Authorization: Bearer {BEARER}"))
        # ... and a person is shown it only through failure_words.
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "exit 1: no result event; API Error: 401 for key <redacted> retrying with <redacted> "
                         "> Authorization: <redacted>")
        other = kit.start("Add a CSV export, with a remote", paths=["src/", "tests/"])
        stderr = f"fatal: unable to access '{URL}': The requested URL returned error: 403\n"
        self.assertEqual(other.propose(self.provider(kit, other, self.failing("remote", exit=128, stderr=stderr))), [])
        self.assertEqual(failure_words(other.search_failure("s1")), WITHHELD_URL)
        journal = self.journal_bytes()
        self.assertEqual(shows(journal, SECRETS), [])
        for text in (b"API Error", b"no result event", b"detail withheld", b"unable to access"):
            self.assertNotIn(text, journal, "the journal holds the code, never the text")

    def test_a_failing_provider_command_says_why(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        script = self.root.parent / "adapter.py"
        script.write_text("import sys\nsys.stdin.read()\n"
                          "sys.stderr.write('Traceback: adapters/anthropic_adapter.py not found\\nkey ' + 'sk-ant-api03-' + 'Ab3' * 12 + '\\n')\n"
                          "sys.exit(2)\n", encoding="utf-8")
        self.assertEqual(thread.propose(CommandProvider([PY, str(script)], name="command", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_failed", []))
        self.assertIn(ANTHROPIC_KEY, thread.search_failure("s1"))
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "exit 2: Traceback: adapters/anthropic_adapter.py not found key <redacted>")

    def test_a_provider_that_raises_anything_else_is_provider_error_with_its_text(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])

        def broken(space):
            raise RuntimeError(f"adapter state lost\nwhile holding {GITHUB_TOKEN}")

        self.assertEqual(thread.propose(FunctionProvider(broken, name="broken", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertTrue(thread.search_failure("s1").startswith("RuntimeError: adapter state lost while holding ghp_"))
        self.assertEqual(failure_words(thread.search_failure("s1")),  # a CamelCase name is not plainly a word
                         "<redacted>: adapter state lost while holding <redacted>")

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
        with mock.patch.object(providers, "_C1", None):  # giving the text its shape fails: still the same ending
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

    def test_an_argument_list_with_a_space_in_a_path_runs(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        directory = self.root.parent / "claude with a space"
        directory.mkdir()
        claude = self.failing("spaced", directory=directory, exit=2, stderr="as an argument list\n")
        self.assertTrue(all(" " in part for part in claude[1:]))
        self.assertEqual(thread.propose(self.provider(kit, thread, claude, max_calls=1)), [])
        self.assertEqual(thread.search_failure("s1"), "exit 2: no result event; as an argument list")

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
        for value in (None, "text", 3, ["result"], {}, {"is_error": True}, {"subtype": 7, "is_error": True, "errors": "no"},
                      {"is_error": True, "api_error_status": 10 ** 40}, {"is_error": True, "api_error_status": True}):
            self.assertEqual(result_error_text(value), "")
        long = result_error_text({"subtype": "error_during_execution", "errors": ["word " * 2000] + ["next"] * 9})
        words = RESULT_TEXT_CHARS // len("word ") - 1
        self.assertEqual(long, " ".join(["word"] * words) + "; next" * (RESULT_ERRORS_READ - 1),
                         "each string is read once, loses its last token if it is longer, and is not cut again")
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

    def test_the_longest_detail_a_run_can_make_is_never_cut_before_it_is_scrubbed(self):
        """Every part at its read limit: the whole is still shorter than what ``one_line`` reads, so the Build Thread
        and the CLI pass it on uncut, and the scrubber sees all of it."""
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        full = "f" * (RESULT_TEXT_CHARS - 2) + " g"
        result = {"subtype": "s" * 64, "is_error": True, "api_error_status": 599, "num_turns": 0,
                  "errors": [full] * (RESULT_ERRORS_READ + 3), "result": full}
        claude = self.failing("longest", exit=1, stderr="b" * (STDERR_HEAD_BYTES - 2) + " c", result=result)
        self.assertEqual(thread.propose(self.provider(kit, thread, claude, max_calls=3)), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]))
        held = thread.search_failure("s1")
        self.assertEqual(held, "exit 1: " + "s" * 64 + "; API status 599; " + (full + "; ") * (RESULT_ERRORS_READ + 1)
                         + "b" * (STDERR_HEAD_BYTES - 2) + " c")
        self.assertLess(len(held), FAILURE_READ_CHARS)
        self.assertEqual(one_line(held), held)

    def test_a_credential_in_a_result_error_is_scrubbed_or_withheld_and_never_journaled(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        result = {"subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                  "errors": ["401 for key {ANTHROPIC_KEY}", "sent Authorization: Bearer {BEARER}", "and {GITHUB_TOKEN}"]}
        self.assertEqual(thread.propose(self.provider(kit, thread, self.failing("keys", exit=1, result=result))), [])
        self.assertIn(ANTHROPIC_KEY, thread.search_failure("s1"), "unscrubbed on the thread, as its docstring says")
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "exit 1: error_during_execution; 401 for key <redacted>; sent Authorization: <redacted> "
                         "and <redacted>")
        other = kit.start("Add a CSV export, with a remote", paths=["src/", "tests/"])
        result = {"subtype": "success", "is_error": True, "num_turns": 0, "result": f"fatal: unable to access '{URL}': 403"}
        self.assertEqual(other.propose(self.provider(kit, other, self.failing("userinfo", exit=1, result=result))), [])
        self.assertEqual(failure_words(other.search_failure("s1")), WITHHELD_URL)
        journal = self.journal_bytes()
        self.assertEqual(shows(journal, SECRETS), [])
        for text in (b"401 for key", b"unable to access", b"with is_error", b"detail withheld"):
            self.assertNotIn(text, journal, "the journal holds the code, never the text")

    def test_real_runs_across_each_limit_show_and_journal_no_credential_and_end_as_before(self):
        """A sample of ``cases()`` through real runs of the stand-in, on one thread: every shape once, in turn on
        stderr, in ``errors``, in ``result`` and in an exception's message, with the read limit in the middle of the
        credential (plain) or three characters before its end (colour codes around it and ahead of it). Each run
        must leave on the thread exactly what ``detail`` computes, so ``Matrix`` speaks for real runs too: what a
        channel does to a text does not depend on the shape in it, so each place and each kind is run, not each
        pair of them with each shape."""
        listed = cases()
        chosen = []
        for number, (shape, template) in enumerate(SHAPES):
            channel, padded = tuple(CHANNELS)[number % 4], number // 4 % 2 == 1
            mark = len(say("\x1b[1;31m" + template + "\x1b[0m")) - 3 if padded else len(say(template)) // 2
            chosen.append(next(case for case in listed if case[:6] == (shape, channel, "read", padded, padded, mark)))
        self.assertEqual({(case[1], case[3]) for case in chosen}, {(channel, padded) for channel in CHANNELS for padded in (False, True)})
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])
        expected = []
        for number, (shape, channel, kind, padded, coloured, mark, template) in enumerate(chosen, 1):
            where = (number, shape, channel, padded, coloured, mark)
            if channel == "exception":
                def broken(space, text=say(template)):
                    raise RuntimeError(text)
                provider = FunctionProvider(broken, name="broken", revision="1")
                expected.append(("error", "provider_error"))
            else:
                result = {"errors": {"subtype": "error_during_execution", "is_error": True, "num_turns": 0, "errors": [template]},
                          "result": {"subtype": "success", "is_error": True, "num_turns": 0, "result": template}}.get(channel)
                claude = self.failing(f"case-{number}", exit=1, stderr=template if channel == "stderr" else "", result=result)
                provider = self.provider(kit, thread, claude, max_calls=1)
                expected.append(("error", "provider_failed"))
            self.assertEqual(thread.propose(provider), [], where)
            held = thread.search_failure(f"s{number}")
            self.assertEqual(held, detail(channel, say(template)), where)
            self.assertEqual(shows(failure_words(held), named(template)), [], where)
            self.assertEqual(odd_atoms(failure_words(held)), [], where)
        history = thread.history()
        self.assertEqual([(e["body"]["stopped"], e["body"]["error"]) for e in history if e["kind"] == "search_finished"], expected)
        refused = [e["body"]["value"]["reason"] for e in history if e["kind"] == "observed" and e["body"]["key"] == "proposal_refused"]
        self.assertEqual(refused, ["provider_error"] * expected.count(("error", "provider_failed")))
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
        self.assertEqual(out, "search s1 error (provider_failed): exit 3: no result event; error: unknown option "
                              "'--restricted'\n")
        self.assertTrue(out.startswith("search s1 error (provider_failed)"), "what matched the old line still matches")
        # Words that cannot be made leave the old line and the old exit status.
        with mock.patch.object(cli_module, "scrub", side_effect=RuntimeError("no scrubber")):
            code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, out, err), (0, "search s2 error (provider_failed)\n", ""))

    def test_the_stand_in_runs_from_a_directory_whose_name_has_a_space(self):
        """The fixtures carry their commands as argument lists and one executable file, never as a joined string."""
        self.started()
        directory = self.root.parent / "claude with a space"
        env = {BIN_ENV: self.claude_bin("spaced", directory=directory, exit=3, stderr="error: no such \x1b[1mmodel\x1b[0m\n")}
        self.assertIn(" ", env[BIN_ENV])
        code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, out, err), (0, "search s1 error (provider_failed): exit 3: no result event; error: no such "
                                               "model\n", ""))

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
        self.assertTrue(kept.startswith("search s1 error (provider_failed): exit 1: no result event; API Error: 401 "
                                        "authentication_error for <redacted> token <redacted> Authorization: "
                                        "<redacted> trace line"), kept)
        self.assertEqual(kept.count("\n"), 1, "one line")
        self.assertLessEqual(len(kept), len("search s1 error (provider_failed): ") + FAILURE_DETAIL_CHARS + 1)
        self.assertEqual(shows(out + err, SECRETS), [])
        self.assertEqual(shows(self.journal_bytes(), SECRETS), [])

    def test_a_url_with_credentials_is_withheld_from_the_line(self):
        self.started()
        env = {BIN_ENV: self.claude_bin("url", exit=128, stderr=f"fatal: unable to access '{URL}': 403\n")}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"search s1 error (provider_failed): {WITHHELD_URL}\n")
        self.assertNotIn(PASSWORD, out)

    def test_the_reviewed_case_prints_no_part_of_the_password(self):
        """The critical review's case through the command Syber runs: the escape with a space inside the URL's
        userinfo. The stderr read limit, then the result event's, then the print bound, each falls inside the
        password, inside the escape (just after its space, the cut the review named) and just after the escape. The
        print bound is counted on the normalised line, which holds no escape: there it falls where the escape stood."""
        self.started()
        url, shown_url = say(REVIEWED), one_line(say(REVIEWED))
        read_marks = {"inside the password": url.index(PASSWORD) + len(PASSWORD) // 2,
                      "inside the escape": url.index("\x1b[0 ") + len("\x1b[0 "),
                      "just after the escape": SEQUENCE.search(url).end()}
        print_marks = {"inside the password": shown_url.index(PASSWORD) + len(PASSWORD) // 2,
                       "where the escape stood": shown_url.index("@"),
                       "just after it": shown_url.index("@") + 1}
        runs = []
        for where, mark in read_marks.items():
            before = lead(STDERR_HEAD_BYTES - mark, True)
            runs.append((f"the stderr read limit {where}", {"stderr": before + REVIEWED + TAIL},
                         "exit 1: no result event; " + one_line(before)))
        for where, mark in read_marks.items():
            before = lead(RESULT_TEXT_CHARS - mark, True)
            result = {"subtype": "error_during_execution", "is_error": True, "num_turns": 0, "errors": [before + REVIEWED + TAIL]}
            runs.append((f"the result read limit {where}", {"result": result},
                         "exit 1: error_during_execution; " + one_line(before)))
        for where, mark in print_marks.items():
            before = lead(FAILURE_DETAIL_CHARS - len("exit 1: no result event; ") - mark, False)
            runs.append((f"the print bound {where}", {"stderr": before + REVIEWED + TAIL}, WITHHELD_URL))
        self.assertEqual(len(runs), 9)
        for number, (name, options, expected) in enumerate(runs, 1):
            with self.subTest(name):
                code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin(f"reviewed-{number}", exit=1, **options)})
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(out, f"search s{number} error (provider_failed): {expected}\n")
                self.assertEqual(shows(out, [PASSWORD]), [])
                self.assertNotIn("deploy:", out)
        self.assertEqual(shows(self.journal_bytes(), [PASSWORD]), [])

    def test_the_header_case_prints_no_part_of_the_value(self):
        """The critical review's case on 6263f7d through the command Syber runs: an opaque value after
        ``x-api-key:``, on stderr and in a result event's ``errors``, with the read limit and then the print bound
        before, inside and after the value. Each printed line is also what the functions give (``detail``, then
        ``failure_words``), so this is the case at function level too."""
        self.started()
        text, value = say(HEADER), VALUES["OPAQUE"]
        marks = {"before": text.index(value), "inside": text.index(value) + len(value) // 2, "after": len(text) + 3}
        number = 0
        for channel in ("stderr", "errors"):
            for kind in ("read", "print"):
                for where, mark in marks.items():
                    number += 1
                    ahead = (lead(CHANNELS[channel][1] - mark, True) if kind == "read"
                             else lead(FAILURE_DETAIL_CHARS - len(CHANNELS[channel][0]) - mark, False))
                    template = ahead + HEADER + TAIL
                    options = {"stderr": template} if channel == "stderr" else {"result": {
                        "subtype": "error_during_execution", "is_error": True, "num_turns": 0, "errors": [template]}}
                    with self.subTest(channel=channel, limit=kind, value=where):
                        expected = failure_words(detail(channel, say(template)))
                        claude = self.claude_bin(f"header-{number}", exit=1, **options)
                        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: claude})
                        self.assertEqual((code, out, err), (0, f"search s{number} error (provider_failed): {expected}\n", ""))
                        self.assertEqual(shows(out, [value]), [])
                        self.assertNotIn("opaque", out)
                        self.assertEqual(odd_atoms(expected), [])
                        # The value is read whole only when the limit falls after it, and is the marker then.
                        self.assertEqual(out.count("x-api-key: " + MASK), int(where == "after"))
        self.assertEqual((number, shows(self.journal_bytes(), [value])), (12, []))

    def test_an_api_refusal_in_the_result_event_reaches_the_line_and_a_success_text_never_does(self):
        """Nothing on stderr, no turn, an error only in the result event: the line now says what the API said."""
        self.started()
        refused = {"subtype": "success", "is_error": True, "api_error_status": 401, "num_turns": 0, "duration_ms": 900,
                   "result": "Invalid API key {ANTHROPIC_KEY}\nFix external API key"}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin("refused", exit=1, result=refused)})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "search s1 error (provider_failed): exit 1: success with is_error; API status 401; "
                              "Invalid API key <redacted> Fix external API key\n")
        startup = {"subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                   "errors": ["Credit balance is too low"]}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin("startup", exit=1, result=startup)})
        self.assertEqual((code, out, err), (0, "search s2 error (provider_failed): exit 1: error_during_execution; "
                                               "Credit balance is too low\n", ""))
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
        self.assertEqual(out, "search s1 error (provider_failed): exit 4: no such model: claude-opus-9\n")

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
