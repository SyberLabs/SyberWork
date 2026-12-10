"""Run a contract's checks against one candidate commit.

Each candidate gets a detached temporary worktree outside the repository.
Checks run in canonical name order (contracts are stored as canonical JSON, so
this is sorted order), as argv lists without a shell, with a scrubbed
environment, a per-check timeout, and an output cap. Output goes to a file,
not memory; the record keeps a SHA-256 of all of it and a short tail.

A test runner prints its summary last, so the tail of a long failing run holds
the counts but not the names of the tests that failed. When a check does not
pass, the runner's own failure lines (TAP and ``node:test`` ``not ok``, pytest
``FAILED`` and ``ERROR``, unittest ``FAIL:`` and ``ERROR:``) are collected line
by line while the output file is read for its digest, and the recorded tail
starts with a ``failures:`` preface of at most 20 of them, each cut to 200
characters (control characters other than tab written as ``\\xNN`` first) and
at most 1,024 characters of them in all, then as much of the real tail as
still fits in the same 4,096 characters. Nothing is added when no such line
was printed, and a passing check's tail is the plain tail.

A check named ``setup`` or ``install`` prepares the worktree (``npm ci``,
``cargo fetch``, a code generator): the fresh worktree has no ``node_modules``
or build output, and name order runs it before ``tests``. When it does not
pass, the checks after it are not started and are recorded ``error`` with the
tail ``setup_failed``, so a missing dependency tree is one failure, not one per
check. The frozen ``v0alpha1`` evaluation schema has no ``setup`` field, which
is why the step is a check by name (``spec/GAPS.md``, 32).

The scrubbed environment keeps the variables package managers use to find
their caches (``APPDATA``, ``LOCALAPPDATA`` and ``USERPROFILE`` on Windows,
``XDG_CACHE_HOME`` on POSIX, and the explicit ``npm_config_cache``,
``CARGO_HOME``, ``RUSTUP_HOME``, ``GOPATH``, ``GOCACHE`` and ``GOMODCACHE``
when set), so a candidate does not re-download every package. ``HOME`` is
still the temporary home. Every check also gets ``SYBERLABS_CANDIDATE`` (the
candidate's id) and ``SYBERLABS_BASE`` (the thread's base commit, when the
candidate names one), so a check can compare the candidate with its base:
``scripts/run_shards.py`` refuses a test set that shrank against it
(``docs/TESTING.md``). Both are the host's values, never the candidate's.

A critic check may additionally receive the variables the operator names in
``SYBERLABS_CHECK_ENV`` in the host's own environment (comma-separated, for
example ``ANTHROPIC_API_KEY,SYBERLABS_CRITIC_MODEL``), each only when it is set.
The list is host policy and never contract data: the contract cannot name a
variable and a candidate cannot change the list, because it lives in the
operator's shell and not in the repository or the journal. A check that is not
a critic (``tests``, ``setup``) never sees them, the scrubbed values above
cannot be replaced through the list, and nothing about the pass-through enters
the evaluation record: no name, no value, no count.

A check whose name is ``critic`` or starts with ``critic.`` is a critic
(``syberlabs.critic``): it reads a JSON request on stdin, its stdout must be a
findings document, and the host parses that document, checks that the reviewer
is not the candidate's provider, and hands the parsed documents back through
``documents`` so the Build Thread can record them as observations.

This is a controlled environment, not a sandbox. The commands are the
project's own and run with the developer's permissions against candidate code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from syberlabs import critic
from syberlabs.evolution import MAX_TAIL_CHARS
from syberlabs.gitspace import Repo

EVALUATOR = "syberlabs.checks/1"
WINDOWS = os.name == "nt"
# The cache allowance: where npm, cargo, rustup and go keep downloads. Passed through only when
# set; HOME, TMP and TEMP still point at the temporary home.
CACHE_ENV = ("npm_config_cache", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOCACHE", "GOMODCACHE")
PASS_ENV = (("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR")
            + (("APPDATA", "LOCALAPPDATA", "USERPROFILE") if WINDOWS else ("XDG_CACHE_HOME",)) + CACHE_ENV)
# A check with one of these names prepares the worktree; the checks after it depend on it.
SETUP_NAMES = ("setup", "install")
# The operator's allow-list of variable names a critic check additionally receives (host policy, read
# from the host's own environment; never from the contract, the candidate or the journal).
CHECK_ENV = "SYBERLABS_CHECK_ENV"
EMPTY_DIGEST = hashlib.sha256(b"").hexdigest()
# The failures preface of a check that did not pass: at most this many failure lines, each cut to this many
# characters, and a count of the ones left out. The preface and the tail after it stay within MAX_TAIL_CHARS.
MAX_FAILURES = 20
MAX_FAILURE_CHARS = 200
# The listed lines, each with its newline, take at most this many characters of the preface; the lines past it are
# left out and counted, so at least about 3,000 characters of the real tail always follow the preface.
MAX_FAILURE_LIST_CHARS = 1024
# Control characters other than tab, written as ``\xNN`` in a kept line before it is cut, so a failure line cannot
# carry a terminal escape sequence or a carriage return into the record or the views.
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]")
# The largest N a preface's ``... and N more`` line may state; ``failure_names`` refuses a preface with a larger one.
# A check's output is capped at 1,048,576 bytes (checked every 50 ms) and a counted line takes at least seven bytes,
# so a count the writer records stays far below it: a billion would need over 7 GB written between two checks.
# N is written in ASCII digits with no leading zero, at most nine of them.
MAX_FAILURE_COUNT = 999_999_999
_OMITTED = re.compile(r"\.\.\. and ([1-9][0-9]{0,8}) more")
# Bytes of one output line kept for matching; the rest of a longer line is skipped, so a line with no newline
# costs this much memory however long it is.
FAILURE_LINE_BYTES = 1024
_TAP_FAILURE = re.compile(r"not ok\b")                      # TAP and node:test: ``not ok 3 - name``
_PYTEST_FAILURE = re.compile(r"(?:FAILED|ERROR) [^\s(]")     # ``FAILED path::name``; not unittest's ``FAILED (``
_UNITTEST_FAILURE = re.compile(r"(?:FAIL|ERROR): \S")         # ``FAIL: name (module.Class.name)``
_UNITTEST_SEPARATOR = re.compile(r"={20,}")                  # unittest prints a line of '=' before each one
# A colour sequence as a failure line holds it once ``escape_controls`` has run: ESC, written as ``\x1b``, then ``[``,
# parameter bytes, intermediate bytes and a final byte (an ECMA-48 control sequence, CSI; SGR, which sets colours, is
# the one ending in ``m``). Every byte after ESC is printable, so escaping leaves it as it was. ``_pytest_failure``
# removes these before it matches ``_PYTEST_FAILURE``.
_CSI_TEXT = re.compile(r"\\x1b\[[0-?]*[ -/]*[@-~]")
# ``not ok ... # TODO`` and ``# SKIP`` are not failures in TAP. The directive is looked for in the kept part of a
# line and in the part past FAILURE_LINE_BYTES, which is not kept (``_Directive``). The byte after the word must
# have arrived and not be a word byte, so ``# TODO`` cut from ``x`` by a chunk boundary is not taken for a
# directive; the end of the line is a boundary too (``_end_line`` feeds the newline). As the TAP specification
# says, ``\#`` in a description is a literal ``#`` and ``\\`` a literal backslash, so a directive's ``#`` is one
# with an even number of backslashes (none, or pairs) right before it. Every search starts where no run of
# backslashes is cut, so the look-behind sees the whole run (``_Directive`` carries an odd run's escape itself).
_TAP_DIRECTIVE_BYTES = re.compile(rb"(?<!\\)(?:\\\\)*#\s*(?:todo|skip)(?=[^A-Za-z0-9_])", re.I)
# The end of a piece that may be the start of a directive: an unescaped ``#``, a whitespace run of any length, and a
# prefix of ``todo`` or ``skip`` (possibly the whole word, still waiting for the byte after it).
_DIRECTIVE_PARTIAL = re.compile(rb"(?<!\\)(?:\\\\)*#\s*(t(?:o(?:d(?:o)?)?)?|s(?:k(?:i(?:p)?)?)?)?\Z", re.I)
_SPACES = re.compile(rb"\s*")
_WORD_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


class _Directive:
    """Whether a TAP directive occurs in the not-kept part of one line, fed piece by piece, in constant memory.

    The state between pieces is one of: idle (``word`` None); after ``#``, in a whitespace run of any length
    (``word`` empty); ``matched`` bytes into ``todo`` or ``skip`` (``word`` that word), which with all four
    matched waits for the byte after it. A directive is ``found`` when that byte is not a word byte. Inside a
    piece the search is the compiled pattern; only a match cut by the piece's end is carried, as this state.
    Idle, ``escaped`` says the piece ended in an odd run of backslashes, so the next piece's first byte is escaped:
    a ``#`` there is a literal, and a backslash there completes a pair.
    """

    def __init__(self, before: bytes = b""):
        self.found = False
        self.word: bytes | None = None
        self.matched = 0
        self.escaped = False
        self._partial(before)  # the kept part of the line: a directive it ends in the middle of, or an open escape

    def feed(self, piece: bytes) -> None:
        if self.found or not piece:
            return
        start = self._resume(piece)
        if start is None:
            return
        # Searched as a slice, so the look-behind of the patterns cannot see the byte before ``start``: that byte is
        # never an unpaired backslash (an escaped byte, a letter, whitespace, or the carried state).
        rest = piece[start:]
        if _TAP_DIRECTIVE_BYTES.search(rest):
            self.found = True
        else:
            self._partial(rest)

    def _partial(self, piece: bytes) -> None:
        cut = _DIRECTIVE_PARTIAL.search(piece)
        if cut is None:
            self.word = None
            self.escaped = (len(piece) - len(piece.rstrip(b"\\"))) % 2 == 1
            return
        self.escaped = False
        prefix = (cut.group(1) or b"").lower()
        self.word = b"" if not prefix else b"todo" if prefix[:1] == b"t" else b"skip"
        self.matched = len(prefix)

    def _resume(self, piece: bytes) -> int | None:
        """Carry the state through the start of ``piece``. The index to search from when the state fell back to
        idle; None when the piece ended inside the state or a directive was found."""
        if self.word is None:
            if self.escaped:  # the first byte is escaped by the backslash that ended the last piece
                self.escaped = False
                return 1
            return 0
        at = 0
        if self.word == b"":
            at = _SPACES.match(piece).end()
            if at == len(piece):
                return None
            first = piece[at:at + 1].lower()
            if first not in (b"t", b"s"):
                self.word = None
                return at
            self.word, self.matched = (b"todo" if first == b"t" else b"skip"), 0
        while self.matched < len(self.word):
            if at == len(piece):
                return None
            if piece[at:at + 1].lower() != self.word[self.matched:self.matched + 1]:
                self.word = None
                return at
            self.matched += 1
            at += 1
        if at == len(piece):
            return None
        self.word = None
        if piece[at] in _WORD_BYTES:
            return at
        self.found = True
        return None


class _Failures:
    """The failure lines of one output stream, fed in chunks, kept in bounded memory.

    ``names`` holds the first ``MAX_FAILURES`` matching lines, stripped and cut to ``MAX_FAILURE_CHARS``;
    ``count`` is how many matched in all. A unittest ``FAIL:`` or ``ERROR:`` line counts only right after a
    line of '=', which is how unittest introduces one, so a tool's own ``ERROR: ...`` message does not.

    Only the first ``FAILURE_LINE_BYTES`` of a line are kept. The rest of it is still searched for a TAP
    ``# TODO`` or ``# SKIP`` directive by ``_Directive``, so a long ``not ok`` line whose directive comes late,
    however it is split, is not counted as a failure.
    """

    def __init__(self):
        self.names: list[str] = []
        self.count = 0
        self._line = bytearray()
        self._after_separator = False
        self._rest: _Directive | None = None  # the directive search of this line's not-kept part, once it has one

    def feed(self, chunk: bytes) -> None:
        pieces = chunk.split(b"\n")
        for piece in pieces[:-1]:
            self._keep(piece)
            self._end_line()
        self._keep(pieces[-1])

    def close(self) -> None:
        if self._line:
            self._end_line()

    def _keep(self, piece: bytes) -> None:
        room = FAILURE_LINE_BYTES - len(self._line)
        if room > 0:
            self._line += piece[:room]
        rest = piece[max(room, 0):]
        if not rest:
            return
        if self._rest is None:
            self._rest = _Directive(bytes(self._line))
        self._rest.feed(rest)

    def _end_line(self) -> None:
        overflow = self._rest is not None
        if overflow:
            self._rest.feed(b"\n")  # the end of the line is the byte after a word that ended the line
        # The kept part: whole, with its newline, when the line fitted; when it did not, a directive cut by its
        # end was carried into ``_Directive`` and judged there.
        directive = ((overflow and self._rest.found)
                     or bool(_TAP_DIRECTIVE_BYTES.search(bytes(self._line) + (b"" if overflow else b"\n"))))
        self._rest = None
        line = self._line.decode(errors="replace").strip()
        self._line.clear()
        after, self._after_separator = self._after_separator, bool(_UNITTEST_SEPARATOR.fullmatch(line))
        # The line as it would be written. A pytest line is judged on it, colour sequences removed, so a colourised
        # ``FAILED`` counts, the line is shown with its escapes, and ``_writable_name`` asks the same of what it reads.
        name = _cut_name(escape_controls(line))
        if ((_TAP_FAILURE.match(line) and not directive)
                or _pytest_failure(name) or (after and _UNITTEST_FAILURE.match(line))):
            self.count += 1
            if len(self.names) < MAX_FAILURES:
                self.names.append(name)


def _pytest_failure(name: str) -> bool:
    """Whether ``name``, a line as the collector writes it (escaped by ``escape_controls``, cut by ``_cut_name``), is
    a pytest ``FAILED`` or ``ERROR`` line once its colour sequences (``_CSI_TEXT``) are removed. pytest with colour on
    writes ``<ESC>[31mFAILED<ESC>[0m path::<ESC>[1mname<ESC>[0m``: a sequence before the word, and a reset between
    the word and its space. The collector and the reader ask this of the same written line, so they agree on every
    one, a cut line and a line whose text spells ``\\x1b[`` with no ESC included. A line whose sequences push the
    word past the cut is not counted: the written line could not show it."""
    return bool(_PYTEST_FAILURE.match(_CSI_TEXT.sub("", name)))


def escape_controls(text: str) -> str:
    """``text`` with every control character but tab (C0, DEL and C1) written as ``\\xNN``. Applying it twice gives
    what applying it once gives: the escapes it writes hold no control character."""
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


def _cut_name(name: str) -> str:
    return name if len(name) <= MAX_FAILURE_CHARS else name[:MAX_FAILURE_CHARS - 3] + "..."


def _with_failures(tail: str, names: list[str], count: int) -> str:
    """``tail`` with a ``failures:`` preface naming the first of ``names`` that fit in ``MAX_FAILURE_LIST_CHARS``
    (and how many of ``count`` are left out), the whole cut to ``MAX_TAIL_CHARS`` by dropping the start of
    ``tail``. ``tail`` itself when nothing matched."""
    if not count:
        return tail
    kept, used = [], 0
    for name in names:
        used += len(name) + 1
        if used > MAX_FAILURE_LIST_CHARS:
            break
        kept.append(name)
    lines = ["failures:", *kept]
    if count > len(kept):
        lines.append(f"... and {count - len(kept)} more")
    preface = ("\n".join(lines) + "\n--- output tail ---\n")[:MAX_TAIL_CHARS]
    room = MAX_TAIL_CHARS - len(preface)
    return preface + (tail[-room:] if room > 0 else "")


# A TAP directive in a failure line as the record holds it. The collector looks for ``_TAP_DIRECTIVE_BYTES`` in the
# raw line; once its control characters are written as ``\xNN``, the only whitespace left between ``#`` and the word
# is space and tab, and an escape starts with ``\``, which is not a word byte, as the control character was not.
# The ``#`` must be unescaped here too. Escaping adds no backslash right before a ``#`` (each escape ends in a hex
# digit) and removes none, so the run of backslashes before a ``#`` is the same in the raw line and in the name.
_TAP_DIRECTIVE_TEXT = re.compile(r"(?<!\\)(?:\\\\)*#[ \t]*(?:todo|skip)(?=[^A-Za-z0-9_])", re.I | re.A)
# Decoding with ``errors="replace"`` never yields a surrogate code point; a record's JSON can still hold one.
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _writable_name(name: str) -> bool:
    """Whether the collector could have written ``name`` as a failure line of a preface.

    ``_Failures._end_line`` keeps a line only when it starts as one of the runner patterns say (``not ok`` at a word
    boundary; ``FAILED`` or ``ERROR``, a space and neither whitespace nor ``(``, judged on the written line with its
    colour sequences removed, ``_pytest_failure``; ``FAIL:`` or ``ERROR:``, a space and no whitespace), and a TAP line
    only when it has no ``# TODO`` or ``# SKIP`` directive with an unescaped ``#``. It strips the line, so the
    name neither starts nor ends with whitespace; ``escape_controls`` leaves no control character but tab; the decode
    leaves no surrogate; ``_cut_name`` leaves at most ``MAX_FAILURE_CHARS`` characters. A directive is looked for only
    where the character after its word is in the name and was not added by the cut: the collector may have kept the
    line's first 1,024 bytes only, or the cut may have dropped that character, and then the name alone cannot say."""
    if not name or len(name) > MAX_FAILURE_CHARS or name != name.strip():
        return False
    if _CONTROL.search(name) or _SURROGATE.search(name):
        return False
    if _TAP_FAILURE.match(name):
        cut = len(name) == MAX_FAILURE_CHARS and name.endswith("...")
        return not _TAP_DIRECTIVE_TEXT.search(name[:MAX_FAILURE_CHARS - 3] if cut else name)
    return bool(_pytest_failure(name) or _UNITTEST_FAILURE.match(name))


def failure_names(tail: str) -> list[str]:
    """The lines of a recorded tail's ``failures:`` preface: the failure lines, then ``... and N more`` when
    some were left out. ``[]`` for a tail without one, and for a tail whose preface ``_with_failures`` could not
    have written from what ``_Failures`` collects.

    A failed check whose output matched no failure line keeps its raw tail, as every record made before the preface
    existed does, and that output can start with ``failures:``. So the preface is checked against what the writer
    produces before any line of it is used: ``failures:`` first; then from 1 to ``MAX_FAILURES`` lines, each one the
    collector could have written (``_writable_name``), that take at most ``MAX_FAILURE_LIST_CHARS`` characters with
    their newlines; then, optionally, exactly ``... and N more`` with N from 1 to ``MAX_FAILURE_COUNT``; then the
    first ``--- output tail ---`` line. The writer always lists the first collected line, since one line of at most
    ``MAX_FAILURE_CHARS`` fits, so a preface with a count and no line is refused. It leaves a collected line out only
    when ``MAX_FAILURES`` are listed or the next one does not fit, so a count after fewer lines is refused when a line
    of ``MAX_FAILURE_CHARS`` would still have fitted. Any difference gives ``[]``. A raw tail that imitates writer
    output exactly is still read: the record format cannot tell the two apart."""
    if not tail.startswith("failures:\n") or "\n--- output tail ---\n" not in tail:
        return []
    lines = tail[len("failures:\n"):tail.index("\n--- output tail ---\n")].split("\n")
    names, more = lines, []
    counted = _OMITTED.fullmatch(lines[-1])
    if counted:
        if int(counted.group(1)) > MAX_FAILURE_COUNT:
            return []
        names, more = lines[:-1], [lines[-1]]
    used = sum(len(name) + 1 for name in names)
    if not names or len(names) > MAX_FAILURES or used > MAX_FAILURE_LIST_CHARS:
        return []
    if more and len(names) < MAX_FAILURES and used + MAX_FAILURE_CHARS + 1 <= MAX_FAILURE_LIST_CHARS:
        return []
    if not all(_writable_name(name) for name in names):
        return []
    return names + more


def _environment(home: Path, candidate: str, base: str | None = None) -> dict:
    env = {key: os.environ[key] for key in PASS_ENV if key in os.environ}
    env.update({"HOME": str(home), "TMPDIR": str(home), "TEMP": str(home), "TMP": str(home),
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "CI": "1",
                "SYBERLABS_CANDIDATE": candidate})
    if base:
        env["SYBERLABS_BASE"] = base
    return env


def _passthrough(name: str, env: dict) -> dict:
    """The variables named in ``SYBERLABS_CHECK_ENV`` that a critic check receives on top of ``env``.

    ``{}`` for any check that is not a critic, when the list is unset or empty, and for every listed
    name that is not set. A name already in ``env`` (``HOME``, ``PATH``, ``SYBERLABS_CANDIDATE``, ...)
    keeps the scrubbed value, and the list's own name is never passed.
    """
    if not critic.is_critic(name):
        return {}
    names = dict.fromkeys(item.strip() for item in os.environ.get(CHECK_ENV, "").split(","))
    return {key: os.environ[key] for key in names if key and key != CHECK_ENV and key not in env and key in os.environ}


def _stop(proc: subprocess.Popen) -> None:
    """End the check and everything it started: the session on POSIX, the process tree on Windows."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        elif WINDOWS:
            # ``proc.kill`` ends one process; npm, cargo and go leave their children running.
            taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
            subprocess.run([str(taskkill) if taskkill.exists() else "taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=30, check=False)
            proc.kill()
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError, subprocess.TimeoutExpired):
        pass
    proc.wait()


# The two routines another host-side runner reuses (the factory's harness and its tests runner), under public
# names: the scrubbed environment a check runs under, and the stop of a check's whole process tree.
scrubbed_environment = _environment
stop_tree = _stop


def run_check(argv: list[str], cwd: Path, env: dict, timeout: int, max_output: int, log: Path,
              stdin: Path | None = None) -> dict:
    """Run one check. ``stdin`` is a file handed to the command's standard input; without one it reads nothing."""
    started = time.monotonic()
    state, code = "error", None
    with open(log, "wb") as out, (open(stdin, "rb") if stdin else open(os.devnull, "rb")) as feed:
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=feed, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=hasattr(os, "setsid"))
        except OSError as exc:
            out.write(f"could not start {argv[0]!r}: {exc.strerror or exc}\n".encode())
        else:
            deadline = started + timeout
            while True:
                try:
                    code = proc.wait(timeout=0.05)
                    state = "passed" if code == 0 else "failed"
                    break
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() > deadline:
                    _stop(proc)
                    state, code = "timed_out", None
                    break
                if log.stat().st_size > max_output:
                    _stop(proc)
                    break
            if state != "timed_out" and log.stat().st_size > max_output:
                # Checked while running and again at exit: a fast writer can finish between polls.
                state, code = "error", None
                out.write(f"\n[syberlabs] output exceeded {max_output} bytes; the check does not count\n".encode())
    sha = hashlib.sha256()
    failures = _Failures() if state != "passed" else None
    size = log.stat().st_size
    with open(log, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            sha.update(chunk)
            if failures is not None:
                failures.feed(chunk)
        handle.seek(max(0, size - MAX_TAIL_CHARS * 4))
        tail = handle.read().decode(errors="replace")[-MAX_TAIL_CHARS:]
    if failures is not None:
        failures.close()
        tail = _with_failures(tail, failures.names, failures.count)
    return {"state": state, "exit_code": code, "duration_ms": int((time.monotonic() - started) * 1000),
            "output_digest": sha.hexdigest(), "output_tail": tail}


def _review(log: Path, found: dict, candidate: dict) -> tuple | None:
    """Judge a critic's output. Returns ``(bytes, document)`` to observe, or None after marking the result."""
    if found["state"] != "passed":
        return None
    raw = log.read_bytes()
    try:
        document = critic.parse(raw)
    except critic.Invalid as exc:
        found.update(state="error", output_tail=exc.code)
        return None
    if not critic.independent(document, candidate["provider"]):
        found.update(state="error", output_tail="reviewer_not_independent")
        return None
    return raw, document


def evaluate(repo: Repo, candidate: dict, evaluation: dict, *, context: dict | None = None,
             documents: list | None = None) -> dict:
    """Return an evaluation record body for ``Session.record_evaluation``.

    ``context`` (objective, acceptance, scope) goes to critic checks on stdin. ``documents``, when
    given, receives ``(check name, stdout bytes, parsed document)`` for every critic whose document
    the host accepted; the caller records them (``critic.observe``). Callers that pass neither get
    today's behaviour, and a critic's result is still recorded like any check's.
    """
    results = []
    diff = None
    setup_failed = False
    with tempfile.TemporaryDirectory(prefix="syberlabs-home-") as home, repo.worktree(candidate["commit"]) as tree:
        env = _environment(Path(home), candidate["id"], candidate.get("base"))
        for name, check in sorted(evaluation["checks"].items()):
            if setup_failed:
                results.append({"name": name, "state": "error", "exit_code": None, "duration_ms": 0,
                                "output_digest": EMPTY_DIGEST, "output_tail": "setup_failed"})
                continue
            log = Path(home) / f"{name}.log"
            feed = None
            if critic.is_critic(name):
                if diff is None:
                    text, size, _digest = repo.diff(candidate["base"], candidate["commit"], max_bytes=critic.MAX_DIFF_BYTES)
                    diff = text if size <= critic.MAX_DIFF_BYTES else text + f"\n[diff truncated: {size} bytes total]\n"
                feed = Path(home) / f"{name}.request.json"
                feed.write_bytes(json.dumps(critic.request(candidate, results, diff, context)).encode())
            found = run_check(check["argv"], tree, {**env, **_passthrough(name, env)}, check["timeout_seconds"],
                              evaluation["max_output_bytes"], log, stdin=feed)
            if critic.is_critic(name):
                reviewed = _review(log, found, candidate)
                if reviewed is not None and documents is not None:
                    documents.append((name, *reviewed))
            results.append({"name": name, **found})
            if name in SETUP_NAMES and found["state"] != "passed":
                setup_failed = True
    return {"candidate": candidate["id"], "commit": candidate["commit"], "tree": candidate["tree"],
            "evaluator": EVALUATOR, "checks": results}

