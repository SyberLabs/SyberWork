"""Why a search ended in error reaches the person who ran it: one scrubbed, bounded line after the code.

On 2026-11-20 two factory orders failed in seconds and all that was recorded was ``search s1 error
(provider_failed)``: the detail was composed and then dropped where the search ends (``Thread.propose``). Pinned here:

- a failed Claude Code run or provider command puts its detail on the line ``propose`` prints, after the code, so
  the old line is a prefix of the new one; a result event that marks an error adds what it says went wrong; a result
  that marks success is never read, because its text is the model's words;
- the detail is untrusted. The order (``syberlabs.providers``, above ``one_line``): read once with a read limit,
  normalised whole, the last token dropped if anything was left unread, scrubbed and judged whole, withheld whole
  if it names a credential, masked otherwise, and only then cut to what is printed;
- no rule says where a credential's value starts or ends. A free text that names a credential (a credential word
  anywhere in it, or a token with a URL's userinfo or an email address) is not shown at all: the line then holds
  only what this repository's own code wrote at its start (the exit code, a subtype the SDK defines, an integer
  API status) and a fixed sentence that names the words found. Any other free text is masked: an atom (letters,
  digits, underscores) is shown only as a word or a short number;
- what this cannot close is pinned too: a credential that is plain words, in a text that names no credential word;
- the detail is words only: ``stopped``, ``error``, the refusal reasons and the exit status are what they were.

The text is held unscrubbed on the thread (``Thread.search_failure``) and scrubbed where it is shown
(``cli.failure_words``): the Build Thread may not import the scrubber or the guard (``docs/architecture.declared.json``).

No model is called: ``claude`` is a stand-in script. Every credential is a fake built from a recipe; a text for the
stand-in names one as ``{NAME}`` and the stand-in builds the value, so no file a test writes holds one.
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
from syberlabs import providers, query_guard
from syberlabs.claude_code import BIN_ENV, RESULT_ERRORS_READ, RESULT_TEXT_CHARS, result_error_text
from syberlabs.cli import CREDENTIAL_WHOLE_WORDS, CREDENTIAL_WORDS, MASK, failure_words
from syberlabs.cli import main as cli
from syberlabs.factory.harness import scrub
from syberlabs.providers import (FAILURE_DETAIL_CHARS, FAILURE_READ_CHARS, HOST_WORDS, STDERR_HEAD_BYTES, CommandProvider,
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
    # What no pattern of the scrubber or the guard knows. The last four are plain words: nothing about them says
    # what they are, only a credential word in the text they stand in.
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
# What the scrubber and the guard have no rule for: texts that name a credential without saying where its value is,
# as (shape, template, the credential words the text names). Each is withheld whole. 6263f7d showed the first six
# whole; f1bc5bc showed all but the first word of the phrase in the next three.
NAMING = (
    ("a header with an opaque value", "x-api-key: {OPAQUE}", ("key",)),
    ("a Basic header", "Authorization: Basic {BASIC}", ("auth", "basic")),
    ("a query token", "https://api.example.test/v1/messages?beta=true&access_token={QUERY_WORD}", ("token",)),
    ("a URL password with a slash", "https://deploy:{SLASHED}@git.example.test/org/repo.git", ("@",)),
    ("a label and a word", "password: {SPACED_WORD}", ("passw",)),
    ("a spaced assignment", "ANTHROPIC_API_KEY = {EQUALS_WORD}", ("key",)),
    ("a quoted phrase", 'password: "{PHRASE}"', ("passw",)),  # the critical review's case on f1bc5bc
    ("a phrase in JSON", '{"error": "bad login", "password": "{PHRASE}"}', ("passw",)),
    ("an unquoted phrase", "password: {PHRASE}", ("passw",)),
    ("a word with no separator", "password is {PASSWORD}", ("passw",)),
    ("a value before its word", '"{PASSWORD}" is not a valid password', ("passw",)),
    ("a word inside a longer atom", "MY_SECRET_VALUE {KEY_VALUE}", ("secret",)),
    ("a word between hyphens", "x-auth-token {KEY_VALUE}", ("auth", "token")),
)
PHRASED = NAMING[6:9]
SHAPES += tuple((shape, template) for shape, template, _ in NAMING)
# The credential words, as the pull request lists them: ``WORDS`` anywhere, ``WHOLE`` with no letter on either side.
WORDS = ("auth", "basic", "bearer", "cookie", "credential", "extraheader", "hmac", "jwt", "key", "passcode", "passphrase",
         "passw", "pwd", "secret", "session", "signature", "token")
WHOLE = ("cred", "creds", "otp", "pass", "pat", "pin", "pw", "sig", "totp")
GUARD_SAYS = ("detail withheld: it looks like it contains a credential", WITHHELD_URL)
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
    number, nor part of the marker: the structural property of a masked line is that there are none. Written apart
    from ``cli._mask``: at most 40 characters, ASCII letters between underscores, in one case style: lower or UPPER
    groups of at most 15, or groups made of Capitalised pieces of 2 to 15 letters (``FileNotFoundError``)."""
    found = []
    for atom in re.findall(r"\w+", line.replace(MASK, " ")):
        groups = [group for group in atom.split("_") if group]
        letters = len(atom) <= 40 and all(group.isascii() and group.isalpha() for group in groups)
        short = all(len(group) <= 15 for group in groups)
        pieces = [re.findall("[A-Z][a-z]*", group) for group in groups]
        capitalised = all("".join(made) == group and all(2 <= len(piece) <= 15 for piece in made)
                          for group, made in zip(groups, pieces))
        word = letters and (capitalised or (short and (all(map(str.islower, groups)) or all(map(str.isupper, groups)))))
        if not (word or (atom.isascii() and atom.isdigit() and len(atom) <= 4)):
            found.append(atom)
    return found


def credential_words(text: str) -> list[str]:
    """The credential words ``text`` names, as typed or as a reader sees it. Written apart from ``cli._named``: a
    word of ``WORDS`` anywhere, a word of ``WHOLE`` as a whole run of letters, ``@`` for a whitespace token that
    holds one in a URL or after a letter or digit."""
    found = set()
    for form in {text, text if text.isascii() else query_guard.fold(text)}:
        runs = set(re.findall("[a-z]+", form.lower()))
        found |= {word for word in WORDS if word in form.lower()} | {word for word in WHOLE if word in runs}
        if any(re.search(r"://.*@|@.*://|\w@", token) for token in form.split()):
            found.add("@")
    return sorted(found, key=(WORDS + WHOLE + ("@",)).index)


def sentence(words) -> str:
    """The fixed sentence in place of a free text that names ``words``."""
    return "detail withheld: it names " + ", ".join(f'"{word}"' for word in words)


def free_text(channel: str, held: str) -> tuple[str, str]:
    """``held`` after the scrubber, as (what the host wrote at its start, the free text after it). The test's own
    split: by the start the channel is known to write, not by reading the line."""
    line = " ".join(scrub(word) for word in scrub(held).split())
    start = "" if channel == "exception" else CHANNELS[channel][0]
    if line == start.rstrip("; "):
        return line, ""
    assert line.startswith(start), (channel, line[:80])
    return start, line[len(start):]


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
    """The fixed list: ``(shape, channel, limit kind, padded lead, coloured, mark, template)``. ``read``: the channel's
    read limit falls ``mark`` characters into the construct. ``print``: the bound on what is printed does."""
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

    def test_what_the_scrubber_rewrites_stays_readable_and_a_url_with_credentials_is_withheld_whole(self):
        self.assertEqual(failure_words(say("exit 1: API Error: 401 for {ANTHROPIC_KEY} (request req_1)")),
                         "exit 1: API Error: 401 for <redacted> (request <redacted>)")
        # What the scrubber leaves of a header still names a credential, so the mask is not asked.
        self.assertEqual(failure_words(say("exit 1: Authorization: Bearer {BEARER} was refused")), "exit 1: " + sentence(["auth", "bearer"]))
        # The scrubber has no rule for a URL's userinfo; the query guard recognizes it, so nothing of the line is shown.
        self.assertEqual(failure_words(say(f"exit 128: fatal: unable to access '{URL}': 403")), WITHHELD_URL)
        # The guard reports the first rule broken; an email address beside the URL does not hide the URL from it.
        self.assertEqual(failure_words(say(f"exit 128: ask ops@example.test about {URL}")), WITHHELD_URL)

    def test_a_key_that_only_reads_as_one_is_withheld(self):
        """A key no pattern matches as typed (fullwidth letters) is one to the guard's folded reading; a zero-width
        space inside a key goes with every other non-printable character, and the key is whole again."""
        fullwidth = "".join(chr(ord(ch) + 0xFEE0) if ch.isalnum() else ch for ch in ANTHROPIC_KEY)
        self.assertEqual(failure_words("exit 1: sent " + fullwidth), GUARD_SAYS[0])
        zero_width = ANTHROPIC_KEY[:5] + "\u200b" + ANTHROPIC_KEY[5:]
        self.assertEqual(failure_words("exit 1: sent " + zero_width), "exit 1: sent <redacted>")
        # A credential word is read the same way: as typed, and as a reader sees it (a Cyrillic letter, fullwidth).
        # ASCII text is read once: the fold changes none of it.
        ascii_text = "".join(map(chr, range(128)))
        self.assertEqual(query_guard.fold(ascii_text), ascii_text)
        for text in ("p\u0430ssword hunter", "\uff54\uff4f\uff4b\uff45\uff4e hunter", "pass\u200bword hunter"):
            self.assertIn(failure_words("exit 1: " + text), ("exit 1: " + sentence(["passw"]), "exit 1: " + sentence(["token"])))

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

    def test_what_is_not_text_gives_no_words(self):
        for value in (None, 3, b"bytes", ["a"], ""):
            self.assertEqual(one_line(value), "")
            self.assertEqual(failure_words(value), "")

    def test_a_text_that_names_a_credential_is_withheld_whole(self):
        """Step 5. No rule says where a value starts or ends: nothing of the free text is shown."""
        for shape, template, words in NAMING:
            with self.subTest(shape):
                shown = failure_words(say("exit 1: no result event; it said " + template + " and stopped"))
                self.assertEqual(shown, "exit 1: no result event; " + sentence(words))
                self.assertEqual(credential_words(say(template)), list(words), "the test's own reading agrees")
        # The list is what the pull request says it is: a change to it is a change to this line.
        self.assertEqual((CREDENTIAL_WORDS, CREDENTIAL_WHOLE_WORDS), (WORDS, WHOLE))
        # Each word in each case: with no separator, after its value, between hyphens, before ``=`` and as a JSON
        # key. Inside a longer atom a word of ``WORDS`` still names a credential; a word of ``WHOLE`` does not.
        for word in WORDS + WHOLE:
            for form in (word, word.upper(), word.title()):
                for text in (f"the {form} was hunter", f"hunter is not the {form}", f"x-{form}-id hunter", f"{form}=hunter",
                             f'{{"{form}": "hunter"}}'):
                    self.assertEqual(failure_words("exit 1: " + text), "exit 1: " + sentence([word]), text)
            inside = failure_words(f"exit 1: the x{word}y9 and my{word.title()}Id")
            self.assertEqual(inside, "exit 1: " + (sentence([word]) if word in WORDS else f"the {MASK} and {MASK}"), word)
        for text, words in (
                ("mail ops@example.test or deploy@host:path", ["@"]),
                ("ftp://host/a@b", ["@"]),
                ("mail ops\uff20example.test", ["@"]),  # a fullwidth ``@``: as a reader sees it
                ("Set-Cookie: sid=hunter; Path=/", ["cookie"]),
                ("token Bearer hunter stays", ["bearer", "token"]),
                ("KeyError: 'model'", ["key"]),  # what leaning broad costs: see the nine lines below
                ("prompt is too long: 250000 tokens > 200000 maximum", ["token"])):
            self.assertEqual(failure_words(text), sentence(words), text)
        for text in ("it passed and the mapping held", "SIGTERM after a hotplug footprint", "Credit balance is too low",
                     "'@scope/pkg' in node_modules/@scope/pkg"):
            self.assertEqual(failure_words(text), text, "no credential word: these read as they are")

    def test_only_what_this_repository_wrote_at_the_start_of_the_line_stays(self):
        """The exit code, a subtype the SDK defines (or that there was no result event) and an integer API status: a
        closed grammar read from the line's first character. All else is free text, so imitating it gains nothing."""
        said = sentence(["passw"])
        for line, shown in (
                ("exit 1: no result event; password hunter", "exit 1: no result event; " + said),
                ("exit -9: error_max_turns; API status 529; password hunter", "exit -9: error_max_turns; API status 529; " + said),
                ("exit 1: success with is_error; API status 401; password hunter", "exit 1: success with is_error; API status 401; " + said),
                ("exit 2: password hunter", "exit 2: " + said),  # a provider command: its exit code, then its stderr
                # A subtype the SDK does not define is free text, judged with the rest.
                ("exit 1: error_password_hunter; API status 401; boom", "exit 1: " + said),
                ("exit 1: error_new_kind; API status 401; boom", "exit 1: error_new_kind; API status 401; boom"),
                ("exit 1: success with is_error; API status 4011; password hunter", "exit 1: success with is_error; " + said),
                ("exit 1: success with is_error; API status 401 hunter; password", "exit 1: success with is_error; " + said),
                ("exit 12345678901: password hunter", said),
                ("RuntimeError: password hunter", said),
                ("exit 1: no result event; exit 7: success; API status 200; password hunter", "exit 1: no result event; " + said),
                ("exit 1: success; API status 200; password hunter", "exit 1: success; API status 200; " + said)):
            self.assertEqual(failure_words(line), shown, line)
            self.assertEqual(failure_words(shown), shown, line)
        self.assertEqual(HOST_WORDS, ("no result event", "success with is_error", "success", "error_during_execution",
                                      "error_max_turns", "error_max_budget_usd", "error_max_structured_output_retries"))
        self.assertEqual([word for word in HOST_WORDS if credential_words(word)], [], "no part that stays names a credential")

    def test_the_bound_holds_for_the_sentence_and_a_second_pass_changes_nothing(self):
        start = "exit 1: success with is_error; API status 401; "
        line, whole, short = start + say(PHRASED[0][1]), start + sentence(["passw"]), start + "detail withheld"
        for limit, shown in ((FAILURE_DETAIL_CHARS, whole), (len(whole), whole), (len(whole) - 1, short), (len(short), short),
                             (len(short) - 1, "detail withheld"), (15, "detail withheld"), (14, ""), (1, ""), (0, ""), (-1, "")):
            self.assertEqual(failure_words(line, limit), shown, limit)
        for limit in range(len(whole) + 2):
            shown = failure_words(line, limit)
            self.assertLessEqual(len(shown), limit)
            self.assertEqual([word for word in VALUES["PHRASE"].split() if word in shown], [], limit)
            self.assertEqual((failure_words(shown, limit), failure_words(shown)), (shown, shown), limit)
        # Every sentence made here is read as itself, after any start; all the words at once still fit the bound.
        every = sentence(WORDS + WHOLE + ("@",))
        for said in (sentence(["key"]), every, "detail withheld", *GUARD_SAYS):
            for before in ("", "exit 1: ", "exit 1: no result event; API status 401; "):
                self.assertEqual(failure_words(before + said, 1000), before + said)
        named_all = "exit 1: " + " ".join(WORDS + WHOLE) + " a@b"
        self.assertEqual(failure_words(named_all), "exit 1: " + every)
        longest = "exit -1234567890: error_max_structured_output_retries; API status 599; "
        self.assertEqual(failure_words(longest + named_all), longest + "detail withheld", "too long with every word: the short form")

    def test_a_text_that_names_no_credential_is_masked(self):
        """Step 6. An atom is shown only as a word or a short number; a Python exception's name is a word."""
        for text, shown in (
                ("ftp://host/a/b and \uff53\uff45\uff43 and caf\u00e9", f"ftp://host/a/b and {MASK} and {MASK}"),
                ("hash 9f86d081884c7d65, id req_011CS, v2", f"hash {MASK}, id {MASK}"),
                ("aGVsbG8 abcdefghijklmnop abcdefghijklmno", f"{MASK} abcdefghijklmno"),
                ("codes 12345 1234 0 and 4111-1111-1111-11111", f"codes {MASK} 1234 0 and 4111-1111-1111-{MASK}"),
                ("max_turns: 4096 of error_max_structured_output_retries", "max_turns: 4096 of error_max_structured_output_retries"),
                ("ZeroDivisionError: division by zero", "ZeroDivisionError: division by zero"),
                ("Not_Found__Error and _PrivateName_", "Not_Found__Error and _PrivateName_"),
                # Not names: capitals in a row, a lower-case start, a digit, a piece of 16 letters, 41 characters.
                ("OSError: bad, JSONDecodeError: worse", f"{MASK}: bad, {MASK}: worse"),
                ("camelCase or Ab1 or XmlHTTP or Abcdefghijklmnop", f"{MASK} or {MASK} or {MASK} or {MASK}"),
                ("Abcdefghij" * 4 + " then " + "Abcdefghij" * 4 + "A", "Abcdefghij" * 4 + f" then {MASK}")):
            with self.subTest(text):
                self.assertEqual(failure_words(text), shown)
                self.assertEqual(odd_atoms(shown), [])
                self.assertEqual(failure_words(shown), shown, "masking a masked line changes nothing")

    def test_no_listed_credential_is_shown_as_a_word_and_what_is_not_closed(self):
        """Each fake of the fixed list in a text that names no credential word: not shown, with the Capitalised rule
        as without it, unless it is plain words. Those four are shown: the limit this pull request states."""
        plain = ("QUERY_WORD", "SPACED_WORD", "EQUALS_WORD", "PHRASE")
        for name, value in VALUES.items():
            shown = failure_words(f"exit 1: it sent {value} and stopped")
            if name in plain:
                self.assertEqual(shown, f"exit 1: it sent {value} and stopped", name)
            else:
                self.assertEqual(shows(shown, [value]), [], name)
        # So is a credential made only of Capitalised pieces, which f1bc5bc masked, and a short number.
        self.assertEqual(failure_words("exit 1: it sent OpaqueCustomerValue 1234"), "exit 1: it sent OpaqueCustomerValue 1234")
        # The sentence names a listed word wherever it stands, inside a value too: one yes or no for each word.
        self.assertEqual(failure_words("exit 1: it sent opaqueCustomerSignature123"), "exit 1: " + sentence(["signature"]))

    def test_what_nine_realistic_failure_lines_print(self):
        """What the rule costs: a line that names a credential word says only that it does, after the host's own
        parts. The others read in full, the Python exception's name included."""
        for line, shown in (
                ("exit 1: success with is_error; API status 401; Invalid API key \u00b7 Fix external API key",
                 "exit 1: success with is_error; API status 401; " + sentence(["key"])),
                ("exit 1: error_during_execution; Credit balance is too low", None),
                ("exit 1: no result event; Error: Cannot find module '@anthropic-ai/claude-code/cli.js'", None),
                ("exit 127: no result event; /bin/sh: 1: claude: not found", None),
                ("exit 3: no result event; error: unknown option '--restricted' (Did you mean --restrict?)", None),
                ('exit 1: error_during_execution; API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}',
                 None),
                ('exit 1: no result event; API Error: 401 {"type":"error","error":{"type":"authentication_error",'
                 '"message":"invalid x-api-key"},"request_id":"req_011CSHoEeqs5C35K2UUqR7Fy"}',
                 "exit 1: no result event; " + sentence(["auth", "key"])),
                ("FileNotFoundError: [Errno 2] No such file or directory: 'claude'", None),
                ("exit 1: no result event; OAuth token has expired. Please run /login",
                 "exit 1: no result event; " + sentence(["auth", "token"]))):
            self.assertEqual(failure_words(line), shown or line)
            self.assertEqual(failure_words(shown or line), shown or line)

    def test_the_stderr_head_is_normalised_and_loses_its_last_token_when_more_was_written(self):
        self.assertEqual(stderr_head(io.BytesIO(b"short\r\n and \x1b[1mwhole\x1b[0m\n")), "short and whole")
        exact = b"a" * (STDERR_HEAD_BYTES - 6) + b" whole"
        self.assertEqual(stderr_head(io.BytesIO(exact)), exact.decode(), "exactly the limit: nothing was left unread")
        self.assertEqual(stderr_head(io.BytesIO(exact + b" more")), "a" * (STDERR_HEAD_BYTES - 6),
                         "more was written: the last token read goes, though the cut fell after it")
        self.assertEqual(stderr_head(io.BytesIO(b"n" * (STDERR_HEAD_BYTES + 50))), "", "one cut token: nothing is kept")


class Matrix(unittest.TestCase):
    """Wherever a limit falls: no part of a credential is shown; a free text that names a credential leaves on the
    line only the host's own start and the fixed sentence; in any other, every atom shown is plainly a word."""

    def test_no_run_of_a_known_credential_is_shown_wherever_a_limit_falls(self):
        listed = cases()
        counts, kinds = {}, {"guard": 0, "named": 0, "masked": 0}
        for shape, channel, kind, padded, coloured, mark, template in listed:
            counts[(channel, kind)] = counts.get((channel, kind), 0) + 1
            held = detail(channel, say(template))
            shown = failure_words(held)
            where = (shape, channel, kind, padded, coloured, mark)
            start, free = free_text(channel, held)
            words = credential_words(free)
            if shown in GUARD_SAYS:  # the query guard's verdict on the whole line, as before
                kinds["guard"] += 1
            elif words:  # the property: no atom of the free text, only the host's start and the fixed sentence
                self.assertEqual(shown, start + sentence(words), where)
                kinds["named"] += 1
            else:  # the property: only words, short numbers and the marker, and still no credential word
                self.assertEqual((odd_atoms(shown), credential_words(shown)), ([], []), where)
                kinds["masked"] += 1
            self.assertEqual(shows(shown, named(template)), [], where)
            if shape == "a URL with an escape in its userinfo":  # the token a cut reached is gone, not only its password
                self.assertNotIn("deploy:", shown, where)
            if "{PHRASE}" in template:
                self.assertEqual([word for word in VALUES["PHRASE"].split() if word in shown], [], where)
            self.assertEqual(failure_words(shown), shown, where)
            self.assertLessEqual(len(shown), FAILURE_DETAIL_CHARS, where)
            self.assertTrue(shown.isprintable() and shown == " ".join(shown.split()), where)
            self.assertEqual(one_line(held), held, where)
        # The list is fixed: these are its sizes, by where the text is read and which limit is placed.
        self.assertEqual(counts, {("stderr", "read"): 1582, ("errors", "read"): 1582, ("result", "read"): 1582,
                                  ("exception", "read"): 1582, ("stderr", "print"): 1248, ("errors", "print"): 1248,
                                  ("exception", "print"): 1248})
        self.assertEqual(len(listed), 10072)
        self.assertEqual(kinds, {"guard": 320, "named": 3536, "masked": 6216})

class FailingCase(cc.ClaudeCodeCase):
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
        # ... and a person is shown it only through failure_words: here it names a credential, so none of it.
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "exit 1: no result event; " + sentence(["auth", "bearer", "key"]))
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
                          "sys.stderr.write('Traceback: adapters/anthropic_adapter.py not found\\nsent ' + 'sk-ant-api03-' + 'Ab3' * 12 + '\\n')\n"
                          "sys.exit(2)\n", encoding="utf-8")
        self.assertEqual(thread.propose(CommandProvider([PY, str(script)], name="command", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_failed", []))
        self.assertIn(ANTHROPIC_KEY, thread.search_failure("s1"))
        self.assertEqual(failure_words(thread.search_failure("s1")),
                         "exit 2: Traceback: adapters/anthropic_adapter.py not found sent <redacted>")

    def test_a_provider_that_raises_anything_else_is_provider_error_with_its_text(self):
        kit = self.kit()
        thread = kit.start("Add a CSV export", paths=["src/", "tests/"])

        def broken(space):
            raise RuntimeError(f"adapter state lost\nwhile holding {GITHUB_TOKEN}")

        self.assertEqual(thread.propose(FunctionProvider(broken, name="broken", revision="1")), [])
        self.assertEqual(self.outcome(thread), ("error", "provider_error", []))
        self.assertTrue(thread.search_failure("s1").startswith("RuntimeError: adapter state lost while holding ghp_"))
        self.assertEqual(failure_words(thread.search_failure("s1")), "RuntimeError: adapter state lost while holding <redacted>")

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

    def test_a_result_that_marks_an_error_says_what_went_wrong(self):
        """The two failed orders of 2026-11-20 were over in seconds with no turn. Claude Code reports an API refusal
        in the result event, not always on stderr (``SDKResultMessage`` in ``sdk.d.ts`` of the Agent SDK 0.3.316)."""
        kit = self.kit()
        for number, (name, result, expected, shown) in enumerate((
                ("errors", {"subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                            "errors": ["Credit balance is too low", "second\nline"]},
                 "exit 1: error_during_execution; Credit balance is too low; second line", None),
                # What the API said names a credential: the status still reaches the line, the words do not.
                ("api", {"subtype": "success", "is_error": True, "api_error_status": 401, "num_turns": 0,
                         "result": "Invalid API key\nFix external API key"},
                 "exit 1: success with is_error; API status 401; Invalid API key Fix external API key",
                 "exit 1: success with is_error; API status 401; " + sentence(["key"])),
                # An error subtype without the flag: its errors are read, a ``result`` text beside them is not.
                ("subtype", {"subtype": "error_during_execution", "is_error": False, "num_turns": 0,
                             "errors": ["startup failed"], "result": MODEL_WORDS},
                 "exit 1: error_during_execution; startup failed", None)), 1):
            with self.subTest(name):
                thread = kit.start(f"Add a CSV export, attempt {number}", paths=["src/", "tests/"])
                claude = self.failing(name, exit=1, stderr="", result=result)
                self.assertEqual(thread.propose(self.provider(kit, thread, claude, max_calls=3)), [])
                self.assertEqual(self.outcome(thread), ("error", "provider_failed", ["provider_error"]),
                                 "the codes and the refusal are what they were")
                self.assertEqual(thread.search_failure("s1"), expected)
                self.assertEqual(failure_words(expected), shown or expected)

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
        for result in ({"subtype": "error_during_execution", "is_error": True, "errors": {"a": 1}, "result": 5, "api_error_status": True},
                       {"subtype": "error_during_execution", "is_error": True, "errors": [None, 3, ["x"], {"y": 1}], "result": ["z"]}):
            self.assertEqual(result_error_text(result), "")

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

    def test_real_runs_across_each_limit_show_and_journal_no_credential_and_end_as_before(self):
        """A sample of ``cases()`` through real runs, on one thread: every shape the scrubber or the guard knows and
        every second one of ``NAMING``, in turn on stderr, in ``errors``, in ``result`` and in an exception's
        message, the read limit in the middle of the credential or three characters before its end. Each run must
        leave on the thread exactly what ``detail`` computes, so ``Matrix`` speaks for real runs too."""
        listed = cases()
        chosen = []
        for number, (shape, template) in enumerate(SHAPES[:-len(NAMING)] + SHAPES[-len(NAMING)::2]):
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
        self.assertEqual(kept, "search s1 error (provider_failed): exit 1: no result event; "
                               + sentence(["auth", "bearer", "token"]) + "\n")
        self.assertEqual(shows(out + err, SECRETS), [])
        self.assertEqual(shows(self.journal_bytes(), SECRETS), [])

    def test_a_url_with_credentials_is_withheld_from_the_line(self):
        self.started()
        env = {BIN_ENV: self.claude_bin("url", exit=128, stderr=f"fatal: unable to access '{URL}': 403\n")}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env=env)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"search s1 error (provider_failed): {WITHHELD_URL}\n")
        self.assertNotIn(PASSWORD, out)

    def test_the_phrase_case_prints_no_word_of_the_value(self):
        """The critical review's case on f1bc5bc through the command Syber runs: ``password:`` and a quoted phrase,
        its JSON form and the unquoted form in turn, on stderr and in a result event's ``errors``, with the read
        limit and then the print bound before, inside and after the value. Each run prints what the functions give;
        ``Matrix`` holds every form on every channel at function level."""
        self.started()
        value = VALUES["PHRASE"]

        def placed(channel, kind, where, form):
            text = say(form)
            mark = {"before": text.index(value), "inside": text.index(value) + len(value) // 2, "after": len(text) + 3}[where]
            ahead = (lead(CHANNELS[channel][1] - mark, True) if kind == "read"
                     else lead(FAILURE_DETAIL_CHARS - len(CHANNELS[channel][0]) - mark, False))
            return ahead + form + TAIL

        number = 0
        for channel in ("stderr", "errors"):
            for kind in ("read", "print"):
                for where in ("before", "inside", "after"):
                    number += 1
                    shape, form, words = PHRASED[(number - 1) % len(PHRASED)]
                    template = placed(channel, kind, where, form)
                    options = {"stderr": template} if channel == "stderr" else {"result": {
                        "subtype": "error_during_execution", "is_error": True, "num_turns": 0, "errors": [template]}}
                    with self.subTest(channel=channel, limit=kind, value=where, form=shape):
                        expected = failure_words(detail(channel, say(template)))
                        self.assertEqual(expected, CHANNELS[channel][0] + sentence(words), "none of the free text is shown")
                        claude = self.claude_bin(f"phrase-{number}", exit=1, **options)
                        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: claude})
                        self.assertEqual((code, out, err), (0, f"search s{number} error (provider_failed): {expected}\n", ""))
                        self.assertEqual([word for word in value.split() if word in out], [])
        self.assertEqual((number, shows(self.journal_bytes(), [value])), (12, []))

    def test_an_api_refusal_in_the_result_event_reaches_the_line_and_a_success_text_never_does(self):
        """Nothing on stderr, no turn, an error only in the result event: the line now says what the API said."""
        self.started()
        refused = {"subtype": "success", "is_error": True, "api_error_status": 401, "num_turns": 0, "duration_ms": 900,
                   "result": "Invalid API key {ANTHROPIC_KEY}\nFix external API key"}
        code, out, err = self.run_cli(*SYBER_PROPOSE, env={BIN_ENV: self.claude_bin("refused", exit=1, result=refused)})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "search s1 error (provider_failed): exit 1: success with is_error; API status 401; "
                              + sentence(["key"]) + "\n", "what the API said names a credential: its status is shown, its words are not")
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
