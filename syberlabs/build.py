"""The Build Thread: governed, Git-lineaged changes to one local repository.

    kit = Kit.local(".syberlabs")
    thread = kit.start("Add a CSV export", contract="repo-change.v1", paths=["src/", "tests/"])
    [candidate] = thread.propose(PatchProvider({"src/export.py": "..."}))
    verdict = thread.check(candidate.id)
    if verdict.acceptable:
        receipt = thread.accept(candidate.id)

A thread is a durable case pinned to a contract with an ``evolution`` section.
Providers submit provisional candidates; the host writes each as a commit under
``refs/syberlabs/candidates/`` without touching the working tree, runs the
contract's checks on it, and records everything in the thread's hash chain.
Accepting is an ordinary admitted action whose only effect is an atomic
compare-and-swap of the thread's target branch. It does not push, merge, or
publish anything. Reopening a thread rebuilds it from its journal.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from syberlabs import checks as runner
from syberlabs import critic
from syberlabs import metrics
from syberlabs.clock import as_seconds, stamp
from syberlabs.errors import Rejected
from syberlabs.evidence import verified_reconciliation
from syberlabs.economic import dollars, price_usage
from syberlabs.evolution import clean_path, in_scope, latest_evaluation, priced, settings, spend_total
from syberlabs.gitspace import CANDIDATE_REFS, MAX_FILE_BYTES, GitError, Repo
from syberlabs.journal import Journal
from syberlabs import retention
from syberlabs.canonical import canonical
from syberlabs.providers import PatchProvider, exception_word, failure_words, metered, model_usage
from syberlabs.retrieval import Excerpt, context_digest, select
from syberlabs.search import REFUSAL_REASONS, Budget, Candidate, CheckResult, Evaluation, MergeResult, SearchProvider
from syberlabs.session import NoWrite, Session

HOST = "syberlabs.host"
TEMPLATE = "repo-change"
PROMOTE = "accept_change"
MAX_CHANGE_BYTES = 4 * 1024 * 1024
# Act classes, from the organization's authority rule: R reversible, C canonical,
# P public claim, X external effect. A thread records one, and a publishing effect
# states it, so a reader can tell a reversible change from a keyed one.
ACT_CLASSES = ("R", "C", "P", "X")
THREAD_INPUTS = frozenset({"objective", "act_class"})
# A program that does not exist: the check it names fails to start, and its name says what to do.
UNNAMED_CHECK = "name-your-checks-in-the-syberlabs-contract"
_NAME = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
PUBLISH_EFFECTS = ("git_push", "github_pull_request", "command", "intervention")
# A thread started ``--unattended`` carries this verified host observation; ``syberlabs run`` accepts
# an acceptable candidate only on such a thread. It is an observation, not a case input, because
# the contract inputs are objective and act_class and a new input would be a contract change.
UNATTENDED = "unattended"
BASE_EVALUATION = "base_evaluation"  # observed: the host's checks on the thread's base tree, versioned by the base commit
PROPOSAL_REFUSED = "proposal_refused"  # observed: a proposal discarded before candidate_registered, versioned by the search id
PROVIDER_FACTS = ("lookup",)  # observed keys a provider may write through GitSearchSpace.observe (claude_code.LOOKUP)
MAX_PROVIDER_FACT_BYTES = 4096
# The host's own refusal codes, as the closed reason set names them. Any other code ends the search and is not a refusal.
_REFUSAL_CODES = {"no_change": "no_change", "duplicate": "duplicate", "invalid_change": "unparsable", "zero_usage": "zero_usage",
                  "already_imported": "duplicate", "migration_base_mismatch": "out_of_scope",
                  "migration_unavailable": "provider_error"}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def zero_usage(usage: Any) -> bool:
    """A declared ``model_usage`` that names a model and zero tokens of every kind, and is not simulated.

    Such a call bought nothing from a metered model: the proposal it carries is refused (``zero_usage``), not
    registered. A simulated adapter's usage (``simulated: true``) is exempt; the contract has no field that marks a
    provider unmetered (the ``v0alpha1`` evolution schema is frozen), so the simulated flag is the only exemption.
    """
    if not isinstance(usage, Mapping) or not isinstance(usage.get("model"), str) or usage.get("simulated") is True:
        return False
    tokens = [usage.get("input_tokens"), usage.get("output_tokens")]
    cached = [usage.get("cache_read_input_tokens"), usage.get("cache_creation_input_tokens")]
    return (all(type(n) is int and n == 0 for n in tokens)
            and all(n is None or (type(n) is int and n == 0) for n in cached))


def _refused(code: str, detail: str, repo, parent: str, commit: str) -> Rejected:
    """A host refusal of a proposal that parsed and was committed: the exception carries the diff's digest and size,
    against the tree the proposal edited, so the refusal record can name the proposal without its content."""
    exc = Rejected(code, detail)
    _, size, sha = repo.diff(parent, commit, max_bytes=0)
    exc.diff = {"digest": sha, "bytes": size}
    return exc


def _failure_words(exc: BaseException) -> str:
    """Why the exception that ended a search did, as one line of numbers and fixed words (``providers.failure_words``):
    of a ``Rejected``, what the host wrote at the start of its detail; of any other exception, the name of its class
    when that is one of Python's own (``providers.exception_word``). No text a failing program wrote is read: the
    rest of a detail and an exception's message stay where they are. Words for a reader only: they never change how
    a search ends, so anything that goes wrong in making them leaves none."""
    try:
        return failure_words(exc.detail if isinstance(exc, Rejected) else exception_word(exc))
    except Exception:
        return ""


# The runner re-runs a check whose evidence would have less than this many seconds of life left
# at accept time (bounded by half the contract's max_age_seconds), rather than trip the kernel's
# candidate_evidence_stale refusal on an acceptance it could see coming.
FRESHNESS_MARGIN_SECONDS = 60

HINTS = {
    "candidate_not_evaluated": "Run its checks: syberlabs check {cid}",
    "candidate_evidence_stale": "Its evaluation is older than the contract allows. Run syberlabs check {cid} again.",
    "candidate_check_failed": "A required check failed on this exact tree. Read the output with syberlabs check {cid}, then propose a fix.",
    "candidate_check_missing": "A required check has no result. Run syberlabs check {cid} again.",
    "candidate_out_of_scope": "The change touches paths outside the contract's mutable scope or exceeds its size limits. Narrow it, or publish a new contract version.",
    "candidate_promotion_origin": "Only a person can accept a candidate. Models and search providers only propose.",
    "candidate_promotion_role": "Your roles do not include one of this contract's promotion roles.",
    "approval_required": "This contract needs an independent approver: syberlabs approve {cid} --actor NAME --role ROLE",
    "action_already_completed": "This thread already accepted a change. Start a new thread for the next one.",
    "effect_unresolved": "An earlier effect of this action has no known outcome. Run syberlabs recover first.",
    "action_not_in_global_policy": "The active policy does not allow this action.",
    "actor_role_missing": "The policy does not let your roles propose this action.",
    "target_moved": "The target branch no longer matches this thread's base. Start a new thread from the current commit.",
    "target_checked_out": "The target branch is checked out; SyberLabs will not move a branch under a working tree.",
    "not_accepted": "Accept a candidate first: syberlabs accept CANDIDATE. Publishing never accepts.",
    "required_prior_effect_missing": "The contract orders these actions; run the earlier one first (for example push before a pull request).",
    "remote_moved": "The remote branch exists or moved; nothing was written. Inspect it before publishing under this name.",
    "duplicate": "An identical candidate already exists in this thread; check that one instead.",
    "budget_exhausted": "The thread used its contract budget. Start a new thread or publish a contract with a larger budget.",
    "over_budget": "The thread's host-observed spend exceeds the contract's max_dollars. Start a new thread or publish a contract with a larger budget.",
    "search_over_budget": "This candidate was produced over the contract's budget, by the host's own measurement. Propose within budget in a new thread.",
    "spend_unrecorded": "This contract prices usage but the host that registered the candidate recorded no spend. Propose it again through this host.",
    "unknown_spend": "A model the contract does not price was used and budget.strict is set. Add its price in a new contract version.",
    "invalid_act_class": "Classify the change as R (reversible), C (canonical), P (public claim) or X (external effect).",
    "act_class_undeclared": "This contract cannot record an act class. Publish a new version whose inputs add "
                            "\"act_class\": \"string\", then start again.",
}


def hint(reason: str | None, candidate: str | None = None) -> str | None:
    if not reason:
        return None
    found = HINTS.get(reason.split(":", 1)[0])
    return found.format(cid=candidate or "CANDIDATE") if found else None


@dataclass(frozen=True)
class Verdict:
    """Whether a candidate may be accepted now, and the evidence behind that answer."""

    candidate: str
    acceptable: bool
    status: str
    reason: str
    rule: str
    checks: tuple[CheckResult, ...]
    untested: tuple[str, ...]
    scope_violations: tuple[str, ...]
    limit_violations: tuple[str, ...]
    base_current: bool
    signal: Mapping[str, Any] | None
    hint: str | None

    def summary(self) -> str:
        marks = {"passed": "pass", "failed": "FAIL", "timed_out": "TIMEOUT", "error": "ERROR", "not_run": "not run"}
        lines = [f"{self.candidate}: {'acceptable' if self.acceptable else 'not acceptable'} "
                 f"({self.status}: {self.reason}; rule {self.rule})"]
        lines += [f"  {marks.get(c.state, c.state):8} {c.name}" + (f"  exit {c.exit_code}" if c.exit_code not in (None, 0) else "")
                  for c in self.checks]
        if self.untested:
            lines.append("  untested required checks: " + ", ".join(self.untested))
        if self.scope_violations or self.limit_violations:
            lines.append("  outside contract: " + ", ".join(self.scope_violations + self.limit_violations))
        if not self.base_current:
            lines.append("  target branch moved since the thread started")
        if self.signal:
            lines.append("  provider says (unverified): " + json.dumps(self.signal, sort_keys=True)[:200])
        if self.hint:
            lines.append("  next: " + self.hint)
        return "\n".join(lines)


@dataclass(frozen=True)
class Receipt:
    """What an accept, approve, or recover call actually did."""

    status: str
    candidate: str | None
    proposal_id: str | None = None
    reason: str | None = None
    ref: str | None = None
    commit: str | None = None
    event: str | None = None
    hint: str | None = None
    external_id: str | None = None
    url: str | None = None


class SearchStopped(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class SpendBudget(Budget):
    """``Budget`` plus the dollars left under ``evolution.budget.max_dollars``.

    None when the contract prices nothing or sets no dollar bound. ``providers.run_json``
    is the only place the host observes usage, so this counts that usage and nothing else.
    """

    max_dollars: float | None = None


class GitRefEffect:
    """Compare-and-swap of a thread's target branch. The only authoritative write."""

    def __init__(self, kit: "Kit"):
        self.kit = kit

    def _target(self, case_id: str) -> tuple[str, bool]:
        return self.kit._target(case_id)

    def apply(self, case_id: str, args: dict, key: str) -> dict:
        repo = self.kit.repo
        ref, create = self._target(case_id)
        if repo.checked_out(ref):
            raise NoWrite(409, "target_checked_out")
        expected = None if create else args["base"]
        current = repo.read_ref(ref)
        if current != expected:
            raise NoWrite(412, "target_moved")
        try:
            repo.update_ref(ref, args["commit"], expected, f"syberlabs accept {args['candidate']} ({key})")
        except GitError:
            after = repo.read_ref(ref)
            if after != args["commit"]:
                if after == current:
                    raise NoWrite(412, "target_moved") from None
                raise
        return {"ref": ref, "old": expected, "new": args["commit"]}

    def status(self, case_id: str, args: dict, key: str) -> tuple[str, dict]:
        repo = self.kit.repo
        ref, _ = self._target(case_id)
        current = repo.read_ref(ref)
        if current and (current == args["commit"] or repo.is_ancestor(args["commit"], current)):
            return "applied", {"external_id": args["commit"], "ref": ref, "current": current}
        return "not_applied", {"ref": ref, "current": current}


class GitSearchSpace:
    """The ``SearchSpace`` a provider sees. Reads stay in the read scope; every write is a candidate."""

    def __init__(self, thread: "Thread", provider: SearchProvider, budget: Budget, excerpts: list[Excerpt], seed: int,
                 prior_dollars: float = 0.0, search_id: str = "s0"):
        self._thread, self._provider, self.search_id = thread, provider, search_id
        self.refused: dict[str, int] = {}  # proposals discarded before registration in this search, counted by reason
        self.objective, self.base = thread.objective, thread.base
        self.scope = tuple(thread.read_scope()["paths"])
        self.budget, self.seed = budget, seed
        self.context = tuple({"path": e.path, "lines": [e.start, e.end], "reason": e.reason, "text": e.text} for e in excerpts)
        self._started = time.monotonic()
        self._deadline = self._started + budget.max_seconds
        self.submitted: list[str] = []
        self.evaluations = 0
        self.base_evaluation: Evaluation | None = None  # set by ``evaluate("base")``; read by ``evolve.mutation_feedback``
        self._commits = {view["id"]: view["commit"] for view in thread._views()}
        # The host's spend ledger. ``observed`` is every usage that crossed ``providers.run_json`` in this
        # search; ``_pending`` the part not yet attributed to a candidate; ``dollars`` the priced part that
        # is. ``prior_dollars`` is what the thread's earlier searches cost. All measured here, none declared.
        budget_config = thread.config["budget"]
        self.prices, self.max_dollars = budget_config["prices"], budget_config["max_dollars"]
        self.prior_dollars = prior_dollars
        self.observed: list[dict] = []
        self._pending: list[dict] = []
        self.dollars = 0.0
        self.calls = 0

    def _time(self) -> None:
        if time.monotonic() > self._deadline:
            raise SearchStopped("deadline")

    # The usage meter ``providers.run_json`` calls inside ``metered(space)``.

    def _pending_dollars(self) -> float:
        return dollars(u["dollars"] for u in self._pending if u.get("dollars") is not None)

    def _spent(self, *, pending: bool) -> float:
        return dollars([self.prior_dollars, self.dollars] + ([self._pending_dollars()] if pending else []))

    def _afford(self, *, pending: bool) -> None:
        if self.max_dollars is not None and self._spent(pending=pending) > self.max_dollars:
            raise SearchStopped("budget_exhausted")

    def permit(self) -> None:
        """Before a model command runs: nothing more is bought once the ledger, pending usage included, is over budget."""
        self._afford(pending=True)

    def measure(self, usage: dict | None) -> None:
        """After a model command ran: the adapter's reduced usage, priced under the contract's table."""
        self.calls += 1
        if usage is None:
            return
        entry = dict(usage)
        if self.prices is not None:
            entry["dollars"] = price_usage(usage, self.prices)
        self.observed.append(entry)
        self._pending.append(entry)

    def _candidate_spend(self) -> dict | None:
        """The spend record for the next registration: pending usage and seconds since the search started."""
        if self.prices is None:
            return None
        unknown = any(u.get("dollars") is None for u in self._pending)
        return {"dollars": None if unknown else self._pending_dollars(),
                "seconds": round(time.monotonic() - self._started, 3), "host_observed": bool(self._pending)}

    def _settle(self) -> None:
        """A candidate was registered: its pending usage is now attributed and counts against the budget."""
        self.dollars = dollars([self.dollars, self._pending_dollars()])
        self._pending = []

    @property
    def over_budget(self) -> bool:
        return self.max_dollars is not None and self._spent(pending=True) > self.max_dollars

    def spend_record(self, elapsed: float) -> dict | None:
        """The ``search_finished.spend`` body, or None when the contract prices nothing."""
        if self.prices is None:
            return None
        unknown = sorted({u.get("model") or "unnamed" for u in self.observed if u.get("dollars") is None})
        return {"dollars": dollars(u["dollars"] for u in self.observed if u.get("dollars") is not None),
                "seconds": round(elapsed, 3), "evaluations": self.evaluations, "candidates": len(self.submitted),
                "host_observed": bool(self.observed), "unknown_models": unknown}

    def _commit_of(self, ref: str) -> str:
        if ref == "base":
            return self.base
        if ref not in self._commits:
            self._commits[ref] = self._thread._view(ref)["commit"]
        return self._commits[ref]

    def files(self) -> list[str]:
        scope = self._thread.read_scope()
        return [path for path in self._thread.kit.repo.files(self.base) if in_scope(scope, path)]

    def read(self, ref: str, path: str) -> str | None:
        if not in_scope(self._thread.read_scope(), path):
            return None
        data = self._thread.kit.repo.read(self._commit_of(ref), path)
        if data is None or b"\0" in data[:8000]:
            return None
        try:
            return data.decode()
        except UnicodeDecodeError:
            return None  # a lossy decode would silently change the file if the provider wrote it back

    def candidate(self, candidate: str) -> Candidate:
        return Candidate.from_view(self._thread._view(candidate))

    def merge_base(self, a: str, b: str) -> str:
        found = self._thread.kit.repo.merge_base(self._commit_of(a), self._commit_of(b))
        by_commit = {commit: cid for cid, commit in self._commits.items()}
        return by_commit.get(found, "base")

    def merge_text(self, base: str, ours: str, theirs: str) -> MergeResult:
        text, conflicts = self._thread.kit.repo.merge_text(base, ours, theirs)
        return MergeResult(text, conflicts)

    def refuse(self, reason: str, *, operator: str, parents: Sequence[str] = (), diff: Mapping[str, Any] | None = None,
               usage: Mapping[str, Any] | None = None) -> None:
        """Record one discarded proposal as the verified host observation ``proposal_refused``.

        The event kind enumeration and the ``search_finished`` shape are frozen (``spec/event.schema.json``,
        ``spec/candidate.schema.json``, the golden traces), so the record is an ``observed`` event: key
        ``proposal_refused``, source ``syberlabs.host``, version this search's id, value ``{search, operator,
        parents, reason, diff, model_usage, spend}``. ``diff`` is the digest and size of the proposal's diff
        against the tree it edited, when it parsed; ``model_usage`` the declared usage reduced to its known
        fields; ``spend`` the host's spend observation at that moment (pending host-observed usage, seconds),
        under a priced contract. The pending usage stays attributed to the next registration, as before.
        The count by reason is ``refused``; the evolutionary provider copies it into the trace entry before its stop.
        """
        if reason not in REFUSAL_REASONS:
            raise Rejected("invalid_refusal", "reason must be one of " + ", ".join(REFUSAL_REASONS))
        if not isinstance(operator, str) or not _NAME.match(operator):
            raise Rejected("invalid_refusal", "operator must be a short lowercase name")
        parents = list(parents)
        if len(parents) > 8 or any(not isinstance(p, str) or not _ID.match(p) for p in parents):
            raise Rejected("invalid_refusal", "parents must be at most 8 candidate ids")
        value: dict[str, Any] = {"search": self.search_id, "operator": operator, "parents": parents, "reason": reason,
                                 "diff": None, "model_usage": model_usage({"usage": usage}), "spend": self._candidate_spend()}
        if diff is not None:
            if (not isinstance(diff, Mapping) or not isinstance(diff.get("digest"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", diff["digest"]) or type(diff.get("bytes")) is not int or diff["bytes"] < 0):
                raise Rejected("invalid_refusal", "diff must be {digest: sha256 hex, bytes: count}")
            value["diff"] = {"digest": diff["digest"], "bytes": diff["bytes"]}
        self.refused[reason] = self.refused.get(reason, 0) + 1
        self._thread.kit.session.observe(self._thread.id, PROPOSAL_REFUSED, value, HOST, self.search_id, HOST, verified=True)

    def observe(self, key: str, value: Mapping[str, Any], version: str) -> dict:
        """A provider's own measurement as a verified host observation (``SearchSpace.observe``).

        Written through ``Session.observe`` with source and actor ``syberlabs.host``, the route ``proposal_refused``
        uses, so a provider built in Python keeps its facts without a callback from the CLI. Only the keys in
        ``PROVIDER_FACTS`` (``lookup``: one GitHits or web tool call of a Claude Code run) may be written; the value
        is an object of at most ``MAX_PROVIDER_FACT_BYTES`` in canonical JSON; the version is a short name
        (``<search>.<call>.<n>``). The provider runs in the host's process: this is not a boundary against a
        hostile provider, it keeps an honest one inside a closed set of keys.
        """
        if key not in PROVIDER_FACTS:
            raise Rejected("invalid_fact", "a provider may record only " + ", ".join(PROVIDER_FACTS))
        try:
            size = len(canonical(dict(value)).encode()) if isinstance(value, Mapping) else None
        except (TypeError, ValueError):
            size = None
        if size is None or size > MAX_PROVIDER_FACT_BYTES:
            raise Rejected("invalid_fact", f"the value must be a JSON object of at most {MAX_PROVIDER_FACT_BYTES} bytes")
        if not isinstance(version, str) or not _ID.match(version):
            raise Rejected("invalid_fact", "the version must be a short name")
        return self._thread.kit.session.observe(self._thread.id, key, dict(value), HOST, version, HOST, verified=True)

    def _admit(self, operator: str, parents: Sequence[str], usage) -> None:
        """The host's limits on one more registration; a proposal they stop is refused with reason ``limit``."""
        try:
            self._time()
            # Attributed spend only: the call that crossed the dollar line still gets its candidate recorded,
            # with that spend on it; the next registration is refused.
            self._afford(pending=False)
            if len(self.submitted) >= self.budget.max_candidates:
                raise SearchStopped("budget_exhausted")
        except SearchStopped:
            self.refuse("limit", operator=operator, parents=parents, usage=usage)
            raise

    def submit(self, changes: Mapping[str, str | None], *, parents: Sequence[str] = (), operator: str,
               message: str = "", signal: Mapping[str, Any] | None = None) -> Candidate:
        if operator not in self._provider.operators:
            raise Rejected("operator_not_permitted", f"{self._provider.name} did not declare {operator!r}")
        usage = signal.get("model_usage") if isinstance(signal, Mapping) else None
        self._admit(operator, list(parents) or ["base"], usage)
        try:
            found = self._thread._submit(changes, parents, operator, message, signal, self._provider, self.submitted,
                                         spend=self._candidate_spend())
        except Rejected as exc:
            if exc.code in _REFUSAL_CODES:  # a proposal without parents edited the base: say so
                self.refuse(_REFUSAL_CODES[exc.code], operator=operator, parents=list(parents) or ["base"],
                            diff=getattr(exc, "diff", None), usage=usage)
            raise
        self._settle()
        self._commits[found.id] = found.commit
        return found

    def migrate(self, commit: str, *, origin: Mapping[str, str]) -> Candidate:
        if "migration" not in self._provider.operators:
            raise Rejected("operator_not_permitted", f"{self._provider.name} did not declare 'migration'")
        self._admit("migration", (), None)
        try:
            found = self._thread._migrate(commit, origin, self._provider, self.submitted, spend=self._candidate_spend())
        except Rejected as exc:
            if exc.code in _REFUSAL_CODES:
                self.refuse(_REFUSAL_CODES[exc.code], operator="migration")
            raise
        self._settle()
        self._commits[found.id] = found.commit
        return found

    def evaluate(self, candidate: str) -> Evaluation:
        """Run the checks on a candidate, or on the base tree for ``"base"``. A fresh record of this base on the
        thread (``Thread._base_evaluation``) is answered without running anything and costs no evaluation."""
        self._time()
        self._afford(pending=True)
        reused = candidate == "base" and self._thread._base_evaluation() is not None
        if not reused and self.evaluations >= self.budget.max_evaluations:
            raise SearchStopped("budget_exhausted")
        found, ran = self._thread._evaluate_base() if candidate == "base" else self._thread._evaluate(candidate)
        self.evaluations += ran
        if candidate == "base":
            self.base_evaluation = found
        return found

    def remaining(self) -> Budget:
        """Budget left. ``max_dollars`` counts spend attributed to registered candidates (None: no dollar bound)."""
        left = None if self.max_dollars is None else max(0.0, dollars([self.max_dollars, -self._spent(pending=False)]))
        return SpendBudget(self.budget.max_candidates - len(self.submitted),
                           self.budget.max_evaluations - self.evaluations,
                           max(0, int(self._deadline - time.monotonic())), left)


def detect_checks(root: Path) -> dict:
    """Guess the project's test command. Unknown projects get a check that fails until named."""
    # Name the interpreter that is running SyberLabs, by absolute path. ``shutil.which("python3")``
    # is a false positive on Windows, where an App Execution Alias on PATH is not a runnable
    # interpreter: every check exited 9009 and no candidate could ever be acceptable. Checks also
    # run with a scrubbed environment, so a bare name is resolved against a PATH the caller did
    # not choose. If the project's interpreter later moves, publish a new contract version.
    python = sys.executable
    tests = root / "tests"
    if python and tests.is_dir() and any(tests.glob("test*.py")):
        return {"tests": {"argv": [python, "-m", "unittest", "discover", "-s", "tests", "-q"], "timeout_seconds": 600}}

    def resolve(tool: str, marker: str) -> str | None:
        # Other toolchains are resolved the same way, now, by absolute path: checks run as argv
        # without a shell, so a bare ``npm`` cannot start on Windows, where it is ``npm.cmd``. On
        # Windows the ``.cmd`` and ``.exe`` spellings are tried first, since an older ``shutil.which``
        # can return the extensionless POSIX launcher that sits beside ``npm.cmd``. An unresolved
        # tool writes no check at all, with a note, rather than a check that can never start.
        spellings = (tool + ".cmd", tool + ".exe", tool) if os.name == "nt" else (tool,)
        for spelling in spellings:
            found = shutil.which(spelling)
            if found:
                return found
        print(f"note: {marker} found but no {tool} on PATH; no {tool} check written. "
              "Name one in .syberlabs/contracts/repo-change.v1.json.", file=sys.stderr)
        return None

    package = root / "package.json"
    if package.exists():
        try:
            if "test" in json.loads(package.read_text()).get("scripts", {}):
                npm = resolve("npm", "package.json")
                if npm:
                    # A fresh worktree has no node_modules; ``install`` runs first (name order) and
                    # the checks after it are ``setup_failed`` when it does not pass. ``npm ci``
                    # needs a lockfile; without one, ``npm install``. ``--ignore-scripts`` keeps a
                    # candidate's dependency tree from running lifecycle scripts inside the check;
                    # a project whose build needs them removes the flag in a new contract version.
                    locked = (root / "package-lock.json").exists() or (root / "npm-shrinkwrap.json").exists()
                    return {"install": {"argv": [npm, "ci" if locked else "install", "--no-audit", "--no-fund",
                                                 "--ignore-scripts"],
                                        "timeout_seconds": 1200},
                            "tests": {"argv": [npm, "test", "--silent"], "timeout_seconds": 600}}
        except (ValueError, AttributeError):
            pass
    if (root / "Cargo.toml").exists():
        cargo = resolve("cargo", "Cargo.toml")
        if cargo:
            return {"tests": {"argv": [cargo, "test", "--quiet"], "timeout_seconds": 900}}
    if (root / "go.mod").exists():
        go = resolve("go", "go.mod")
        if go:
            return {"tests": {"argv": [go, "test", "./..."], "timeout_seconds": 900}}
    if not python:
        # An embedded interpreter can report no executable path. Guessing a bare "python" would bring
        # back the Windows alias failure, so write a check that cannot start until a person names one.
        return {"configure": {"argv": [UNNAMED_CHECK]}}
    return {"configure": {"argv": [python, "-c", "import sys; sys.exit('name your checks in .syberlabs/contracts/repo-change.v1.json')"]}}


def default_contract(root: Path) -> dict:
    found = detect_checks(root)
    return {
        "id": TEMPLATE, "version": 1, "title": "Change this repository",
        "inputs": {"objective": "string", "act_class": "string"},
        "actions": {PROMOTE: {}},
        "acceptance": [{"id": "accepted", "kind": "effect", "action": PROMOTE}],
        "evolution": {
            "scope": {"paths": ["."], "exclude": [], "max_files": 20, "max_diff_bytes": 200_000},
            "operators": ["patch"],
            "budget": {"max_candidates": 12, "max_evaluations": 24, "max_seconds": 900},
            "evaluation": {"checks": found, "required": sorted(found), "max_age_seconds": 3600},
            "promotion": {"action": PROMOTE, "roles": ["developer"]},
        },
    }


DEFAULT_POLICY = {"version": 1, "actions": {PROMOTE: {"roles": ["developer"]}}}


def parse_contract(name: str) -> tuple[str, int | None]:
    for separator in (".v", "@"):
        head, found, tail = name.rpartition(separator)
        if found and head and tail.isdigit():
            return head, int(tail)
    return name, None


class Kit:
    """A local SyberLabs home for one repository: journal, contracts, policy, and threads."""

    def __init__(self, home: Path, repo: Repo, session: Session, journal: Journal, actor: str, roles: Sequence[str]):
        self.home, self.repo, self.session, self.journal = home, repo, session, journal
        self.actor, self.roles = actor, list(roles)
        self._effect = GitRefEffect(self)

    @classmethod
    def local(cls, home: str | Path = ".syberlabs", repo: str | Path = ".", *, actor: str | None = None,
              roles: Sequence[str] = ("developer",)) -> "Kit":
        repo = Repo(repo)
        home = Path(home)
        home = home if home.is_absolute() else repo.root / home
        home.mkdir(parents=True, exist_ok=True)
        cls._exclude(repo, home)
        journal = Journal(home / "journal")
        try:
            session = Session(journal=journal)
            if actor is None:
                actor = repo.git("config", "user.email", ok=(0, 1)).decode().strip() or "developer"
            kit = cls(home, repo, session, journal, actor, roles)
            kit._install_files()
        except BaseException:
            journal.close()
            raise
        return kit

    def close(self) -> None:
        self.journal.close()

    @staticmethod
    def _exclude(repo: Repo, home: Path) -> None:
        try:
            relative = home.resolve().relative_to(repo.root)
        except ValueError:
            return
        common = Path(repo.git("rev-parse", "--git-common-dir").decode().strip())
        common = common if common.is_absolute() else repo.root / common
        exclude = common / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        line = "/" + relative.as_posix().rstrip("/") + "/"
        existing = exclude.read_text().splitlines() if exclude.exists() else []
        if line not in existing:
            with open(exclude, "a") as handle:
                handle.write(("\n" if existing and existing[-1] else "") + line + "\n")

    def _install_files(self) -> None:
        contracts = self.home / "contracts"
        contracts.mkdir(exist_ok=True)
        if not any(contracts.glob("*.json")):
            (contracts / f"{TEMPLATE}.v1.json").write_text(json.dumps(default_contract(self.repo.root), indent=2) + "\n")
        policy = self.home / "policy.json"
        if not policy.exists():
            policy.write_text(json.dumps(DEFAULT_POLICY, indent=2) + "\n")
        for path in sorted(contracts.glob("*.json")):
            doc = json.loads(path.read_text())
            try:
                self.session.install_contract(doc)
            except Rejected as exc:
                if exc.code == "immutable_contract":
                    raise Rejected("immutable_contract", f"{path.name} changed after {doc['id']}@{doc['version']} was "
                                   f"published. Save it as {doc['id']}.v{doc['version'] + 1}.json with version "
                                   f"{doc['version'] + 1} instead.") from None
                raise Rejected(exc.code, f"{path.name}: {exc.detail}") from None
            config = settings(self.session.contracts[(doc["id"], doc["version"])])
            if config and config["promotion"]["action"] not in self.session.actions:
                self.session.install_action(config["promotion"]["action"], {
                    "kind": "local", "effect": "git_ref",
                    "title": "Move the thread's target branch to the accepted candidate (compare-and-swap)"})
        doc = json.loads(policy.read_text())
        known = self.session.policies.get(doc.get("version"))
        if known is None or known != doc:
            try:
                self.session.install_policy(doc)
            except Rejected as exc:
                raise Rejected(exc.code, f"policy.json: {exc.detail}; bump its version to publish a change") from None
        actions = self.home / "actions.json"
        if actions.exists():
            from syberlabs import publish
            for name, doc in json.loads(actions.read_text()).items():
                try:
                    publish.validate(doc)
                    self.session.install_action(name, doc)
                except Rejected as exc:
                    raise Rejected(exc.code, f"actions.json {name}: {exc.detail}"
                                   + ("; use a new action name to change it" if exc.code == "immutable_action" else "")) from None
        for name, action in self.session.actions.items():
            if action.get("effect") == "git_ref":
                self.session.bind_effect(name, self._effect)
            elif action.get("effect") in PUBLISH_EFFECTS:
                from syberlabs import publish
                self.session.bind_effect(name, publish.executor(self, action))

    def _target(self, case_id: str) -> tuple[str, bool]:
        row = self.session.cases[case_id]
        template = settings(self.session.contracts[(row["contract_id"], row["contract_version"])])["promotion"]["target_ref"]
        return template.replace("{thread}", case_id[:8]), "{thread}" in template

    def _resolve(self, name: str | None) -> tuple[str, int]:
        cid, version = parse_contract(name or TEMPLATE)
        versions = sorted(v for c, v in self.session.contracts if c == cid)
        if not versions or (version is not None and version not in versions):
            raise Rejected("unknown_contract", f"{name}: installed are " +
                           ", ".join(f"{c}.v{v}" for c, v in sorted(self.session.contracts)))
        return cid, version if version is not None else versions[-1]

    def start(self, objective: str, contract: str | None = None, *, paths: Sequence[str] | None = None,
              actor: str | None = None, act_class: str | None = None, unattended: bool = False) -> "Thread":
        """Start a thread from HEAD.

        A contract that declares an ``act_class`` input records one on every thread: the class
        given, or R. A class given to a contract that cannot record it is refused, never dropped.
        ``unattended`` records a verified host observation (key ``unattended``) that lets
        ``syberlabs run`` accept an acceptable candidate on this thread without a person present.
        """
        if not isinstance(objective, str) or not objective.strip():
            raise Rejected("invalid_objective", "describe the change in a sentence")
        if act_class is not None and act_class not in ACT_CLASSES:
            raise Rejected("invalid_act_class", "act class must be one of " + ", ".join(ACT_CLASSES))
        cid, version = self._resolve(contract)
        doc = self.session.contracts[(cid, version)]
        if ("evolution" not in doc or doc["inputs"].get("objective") != "string"
                or set(doc["inputs"]) - THREAD_INPUTS or doc["inputs"].get("act_class", "string") != "string"):
            raise Rejected("invalid_contract", f"{cid}.v{version} needs an evolution section, an objective string "
                           "input, and no input other than an optional act_class string")
        records_class = "act_class" in doc["inputs"]
        if act_class is not None and not records_class:
            raise Rejected("act_class_undeclared", f"{cid}.v{version} has no act_class input, so class {act_class} "
                           "would not be recorded")
        base = self.repo.rev("HEAD")
        if base is None:
            raise Rejected("empty_repository", "commit something first; a thread starts from HEAD")
        inputs = {"objective": objective.strip()}
        if records_class:
            inputs["act_class"] = act_class or "R"
        case = self._interrupted(cid, version, inputs)
        if case is None:
            case = self.session.create_case(cid, version, inputs, actor or self.actor)
        self.session.observe(case, "base", {"commit": base, "tree": self.repo.tree(base), "branch": self.repo.current_branch()},
                             "git", base, HOST, verified=True)
        thread = Thread(self, case)
        if paths:
            thread.attach_source("repository", paths=paths)
        if unattended:
            self.session.observe(case, UNATTENDED, {"unattended": True, "by": actor or self.actor}, HOST, "1", HOST,
                                 verified=True)
        return thread

    def open(self, thread_id: str) -> "Thread":
        """Open a thread by id or unique prefix.

        A thread whose ``start`` died before the base observation is refused with
        ``thread_incomplete``: ``start`` again with the same objective completes it, or ``forget`` it.
        """
        case_id = self._find(thread_id)
        self.session.inspect(case_id)
        return Thread(self, case_id)

    def _find(self, thread_id: str) -> str:
        matches = [t for t in self.journal.thread_ids() if t.startswith(thread_id)] if thread_id else []
        if len(matches) != 1:
            raise Rejected("unknown_thread", f"{thread_id!r} matches {len(matches)} threads")
        return matches[0]

    def _incomplete(self, case_id: str) -> bool:
        """True when ``start`` was interrupted after ``case_created`` and before the base observation.

        Reads the thread's records from the first line until that observation (the second event of a completed
        start) instead of loading the thread, so listing threads costs one short read each, not their whole
        histories. Opening the thread still verifies its chain.

        These records are not verified here. One that is not a well-formed event (a body that is not an object, a
        missing key) is an altered journal, not an interrupted start: the thread lists as started, the listing of
        every other thread is unaffected, and opening this one refuses ``journal_corrupt``."""
        records = self.journal.records(case_id)
        try:
            return not any(record.get("t") == "event" and latest_observation([record["event"]], "base") is not None
                           for record in records)
        except (AttributeError, KeyError, TypeError):
            return False
        finally:
            records.close()

    def _interrupted(self, contract_id: str, version: int, inputs: dict) -> str | None:
        """The most recent thread, when its start was interrupted and it was started with exactly these inputs."""
        rows = [row for row in map(self.journal.first, self.journal.thread_ids()) if row]
        if not rows:
            return None
        latest = max(rows, key=lambda row: row["created"])
        if latest["inputs"] != inputs or (latest["contract_id"], latest["contract_version"]) != (contract_id, version):
            return None
        return latest["id"] if self._incomplete(latest["id"]) else None

    def threads(self) -> list[dict]:
        """Every thread the journal lists; ``state`` is ``incomplete`` for an interrupted start, else ``started``."""
        rows = []
        for case_id in self.journal.thread_ids():
            row = self.journal.first(case_id)
            if row:
                rows.append({"id": case_id, "objective": row["inputs"].get("objective"),
                             "contract": f"{row['contract_id']}.v{row['contract_version']}", "created": row["created"],
                             "state": "incomplete" if self._incomplete(case_id) else "started"})
        return sorted(rows, key=lambda r: r["created"])

    def contract_diff(self, a: str, b: str) -> list[dict]:
        """Field-level differences between two installed contract versions."""
        left = self.session.contracts[self._resolve(a)]
        right = self.session.contracts[self._resolve(b)]
        changes: list[dict] = []

        def walk(x, y, path):
            if isinstance(x, dict) and isinstance(y, dict):
                for key in sorted(set(x) | set(y)):
                    walk(x.get(key, _MISSING), y.get(key, _MISSING), f"{path}.{key}" if path else key)
            elif x != y:
                changes.append({"path": path, "before": None if x is _MISSING else x, "after": None if y is _MISSING else y})

        walk(left, right, "")
        return [c for c in changes if c["path"] not in ("version",)]

    def memory(self) -> dict:
        """What this kit keeps, why, and how it goes away."""
        refs = self.repo.refs(CANDIDATE_REFS)
        return {
            "thread_records": {"threads": len(self.journal.thread_ids()), "bytes": self.journal.size(),
                               "where": str(self.journal.home),
                               "why": "hash-chained history of decisions, evidence, and effects; needed to verify an accepted change",
                               "removal": "syberlabs forget THREAD --reason ...: allowed by policy.json retention; "
                                          "history proving an effect is kept retention.effect_history_days and leaves a receipt",
                               "retention": retention.check(self.session._policy()),
                               "forgotten": len(self.journal.forgotten())},
            "context": {"stored": "paths, blob ids, line ranges, and a digest; excerpt text is re-read from Git for a provider call and not kept"},
            "candidate_refs": {"count": len(refs), "where": CANDIDATE_REFS,
                               "removal": "syberlabs prune deletes refs of unaccepted candidates in finished threads"},
            "project_knowledge": "none: not implemented",
            "personal_preferences": "none: not implemented",
        }

    def prune(self, thread_id: str | None = None) -> int:
        """Delete candidate refs that were not accepted, for finished threads (or one named thread)."""
        removed = 0
        for case_id in ([self.open(thread_id).id] if thread_id else self.journal.thread_ids()):
            inspected = self.session.inspect(case_id)
            if thread_id is None and inspected["status"] == "in_progress":
                continue
            keep = {view["commit"] for view in inspected.get("candidates", []) if view["authoritative"]}
            for ref, commit in self.repo.refs(f"{CANDIDATE_REFS}/{case_id[:8]}/").items():
                if commit not in keep:
                    self.repo.delete_ref(ref)
                    removed += 1
        return removed

    def exchange(self, remote: str, *, host: str, topic: str):
        """Share evolutionary populations with other hosts through a Git remote."""
        from syberlabs.exchange import Exchange
        return Exchange(self.repo, remote, host, topic)

    def forget(self, thread_id: str, *, reason: str, actor: str | None = None) -> dict:
        """Delete a thread's history and its candidate refs, as the policy's retention rule allows.

        The target branch and anything published stay: forgetting never undoes an effect.
        """
        case_id = self._find(thread_id)  # not open(): an interrupted start may be forgotten too
        target_ref, _ = self._target(case_id)
        result = self.session.forget(case_id, actor or self.actor, reason)
        removed = 0
        for ref in self.repo.refs(f"{CANDIDATE_REFS}/{case_id[:8]}/"):
            self.repo.delete_ref(ref)
            removed += 1
        current = self.home / "current"
        if current.exists() and current.read_text().strip() == case_id:
            current.unlink()
        return {**result, "candidate_refs_removed": removed, "kept": target_ref}

    def export(self, thread_id: str) -> dict:
        thread = self.open(thread_id)
        inspected = self.session.inspect(thread.id)
        return {"status": thread.status(), "contract": inspected["contract"], "events": inspected["events"],
                "side": self.session.side_channel(thread.id), "chain_valid": inspected["chain_valid"]}

    def run(self, *, once: bool = False, interval: float = 30.0, thread: str | None = None, publish: bool = False,
            log=None) -> int:
        """Drive open threads unattended; see ``Runner``. Returns the process exit code."""
        return Runner(self, thread=thread, publish=publish, log=log).run(once=once, interval=interval)


_MISSING = object()


def latest_observation(events: Sequence[dict], key: str) -> dict | None:
    """The body of the latest verified host or Git observation under ``key``, or None."""
    found = next((e for e in reversed(events) if e["kind"] == "observed" and e["body"]["key"] == key
                  and e["body"]["source"] in ("git", HOST) and e["body"].get("verified")), None)
    return found["body"] if found else None


class Thread:
    """One unit of work on the repository. All state lives in the session journal."""

    def __init__(self, kit: Kit, case_id: str):
        self.kit, self.id = kit, case_id
        row = kit.session.cases[case_id]
        self.objective = row["inputs"]["objective"]
        self.act_class = row["inputs"].get("act_class")
        self.contract = (row["contract_id"], row["contract_version"])
        self.config = settings(kit.session.contracts[self.contract])
        base = self._latest("base")
        if base is None:
            raise Rejected("thread_incomplete", f"{case_id[:8]}: start was interrupted before the base was recorded; "
                           "run start again with the same objective to complete it, or forget it")
        self.base = base["value"]["commit"]
        self.target_ref, self._create = kit._target(case_id)
        # Search id -> why that search ended in error, as numbers and fixed words (``_failure_words``). No text
        # the failing program wrote is read or kept, here or anywhere on this object. Read through ``search_failure``. Never
        # journaled: it lives on this object only (``search_finished.error`` is a code and that record's shape is
        # frozen).
        self._search_failures: dict[str, str] = {}

    # Views over the history

    def _events(self) -> list[dict]:
        return self.kit.session.history(self.id)

    def _latest(self, key: str) -> dict | None:
        return latest_observation(self._events(), key)

    def _views(self) -> list[dict]:
        return self.kit.session.candidates(self.id)

    def _view(self, candidate: str) -> dict:
        found = next((view for view in self._views() if view["id"] == candidate), None)
        if found is None:
            raise Rejected("unknown_candidate", str(candidate)[:64])
        return found

    def candidates(self) -> list[Candidate]:
        return [Candidate.from_view(view) for view in self._views()]

    def history(self) -> list[dict]:
        return self._events()

    @property
    def unattended(self) -> bool:
        """True when ``start`` recorded the ``unattended`` host observation on this thread."""
        return self._latest(UNATTENDED) is not None

    def search_failure(self, search_id: str) -> str:
        """Why search ``search_id`` ended in error, as one line of numbers and fixed words
        (``providers.failure_words``): the exit code, a subtype the SDK defines, an API status and the values of
        event fields that the SDK gives as fixed lists (``providers.FIELDS``), or the name of one of Python's own
        exception classes. ``""`` for a search that did not end in error, for one whose exception said none of
        that, and for a search this object did not run.

        The line holds nothing the failing program wrote: it is made where the search ends from what the host wrote,
        and no other text is read or kept. ``syberlabs propose`` prints the line as it is.

        Read-only, and in memory only: the line is kept on the ``Thread`` object whose ``propose`` ran the search, for
        as long as that object lives. It is never journaled (the journal holds the code, ``search_finished.error``),
        so the same thread opened again has none. Nothing reads it to decide anything.
        """
        text = self._search_failures.get(search_id) if isinstance(search_id, str) else None
        return text if isinstance(text, str) else ""

    def read_scope(self) -> dict:
        attached = self._latest("sources")
        paths = attached["value"]["repository"]["paths"] if attached else self.config["scope"]["paths"]
        return {"paths": paths, "exclude": self.config["scope"]["exclude"]}

    # Sources and context

    def attach_source(self, name: str = "repository", *, paths: Sequence[str]) -> dict:
        """Limit what providers may read to these repository paths. The latest attachment wins."""
        if name != "repository":
            raise Rejected("unknown_source", "the local kit reads one source: repository")
        cleaned = [clean_path(path) for path in paths]
        if not cleaned or any(p is None for p in cleaned) or any(p.split("/")[0] in (".git", ".syberlabs") for p in cleaned):
            raise Rejected("invalid_source", "paths must be relative repository paths outside .git and .syberlabs")
        return self.kit.session.observe(self.id, "sources", {"repository": {"paths": sorted(set(cleaned))}},
                                        HOST, self.base, HOST, verified=True)

    def context(self, *, query: str | None = None, drop: Sequence[str] = (), max_bytes: int = 24_000) -> list[Excerpt]:
        """Select excerpts for a provider and record what was chosen (not the text)."""
        excerpts = select(self.kit.repo, self.base, self.read_scope(), query or self.objective,
                          max_bytes=max_bytes, drop=tuple(drop))
        self.kit.session.observe(self.id, "context", {
            "query": query or self.objective, "digest": context_digest(excerpts),
            "entries": [excerpt.ref() for excerpt in excerpts]}, HOST, self.base, HOST, verified=True)
        return excerpts

    def _recorded_context(self) -> list[Excerpt]:
        recorded = self._latest("context")
        if recorded is None:
            return self.context()
        excerpts = []
        for entry in recorded["value"]["entries"]:
            data = self.kit.repo.git("cat-file", "blob", entry["blob"]).decode(errors="replace").splitlines()
            start, end = entry["lines"]
            excerpts.append(Excerpt(entry["path"], entry["blob"], start, end, entry["reason"],
                                    "\n".join(data[start - 1:end]).encode()[: entry["bytes"]].decode(errors="ignore")))
        return excerpts

    # Proposals

    def propose(self, provider: SearchProvider | None = None, *, changes: Mapping[str, str | None] | None = None,
                message: str = "", seed: int = 0, max_seconds: int | None = None) -> list[Candidate]:
        """Run one search. Returns the candidates it submitted, all provisional."""
        if provider is None:
            if changes is None:
                raise Rejected("invalid_proposal", "pass a provider or changes")
            provider = PatchProvider(changes, message)
        name = getattr(provider, "name", None)
        revision = getattr(provider, "revision", None)
        operators = tuple(getattr(provider, "operators", ()))
        if not isinstance(name, str) or not _NAME.match(name) or not isinstance(revision, str) or not revision:
            raise Rejected("invalid_provider", "a provider needs a lowercase name and a revision")
        if not operators or any(op not in self.config["operators"] for op in operators):
            raise Rejected("operator_not_permitted", f"{name} uses {list(operators)}; this contract allows {self.config['operators']}")
        views = self._views()
        used_evaluations = sum(1 for e in self._events() if e["kind"] == "candidate_evaluated")
        budget = Budget(self.config["budget"]["max_candidates"] - len(views),
                        self.config["budget"]["max_evaluations"] - used_evaluations,
                        min(max_seconds or self.config["budget"]["max_seconds"], self.config["budget"]["max_seconds"]))
        if budget.max_candidates <= 0:
            raise Rejected("budget_exhausted", "max_candidates")
        excerpts = self._recorded_context()
        search_id = f"s{sum(1 for e in self._events() if e['kind'] == 'search_started') + 1}"
        self.kit.session.record_search(self.id, "started", {
            "id": search_id, "provider": {"name": name, "revision": revision}, "operators": list(operators),
            "budget": {"max_candidates": budget.max_candidates, "max_evaluations": budget.max_evaluations,
                       "max_seconds": budget.max_seconds},
            "base": self.base, "context_digest": context_digest(excerpts)}, HOST)
        prior = spend_total(self._events())["dollars"] if priced(self.config) else 0.0
        space = GitSearchSpace(self, provider, budget, excerpts, seed, prior_dollars=prior, search_id=search_id)
        started, stopped, error, recommended, said = time.monotonic(), "completed", None, [], ""
        try:
            with metered(space):
                chosen = provider.search(space)
            recommended = [c for c in (chosen or []) if c in space.submitted]
        except SearchStopped as exc:
            stopped = exc.reason
        except KeyboardInterrupt:
            self._finish(search_id, "cancelled", space, [], started, None)
            raise
        except Rejected as exc:
            stopped, error = "error", exc.code if _NAME.match(exc.code) else "provider_error"
            said = _failure_words(exc)
        except Exception as exc:
            stopped, error = "error", "provider_error"
            said = _failure_words(exc)
        self._finish(search_id, stopped, space, recommended, started, error)
        if said:
            self._search_failures[search_id] = said  # after the record: the journal holds the code, never these words
        return [Candidate.from_view(self._view(c)) for c in space.submitted]

    def _finish(self, search_id, stopped, space, recommended, started, error) -> None:
        elapsed = time.monotonic() - started
        if stopped == "completed" and space.over_budget:
            stopped = "budget_exhausted"  # the host's word: the provider returned, but over the dollar budget
        body = {"id": search_id, "stopped": stopped, "candidates": list(space.submitted),
                "recommended": list(dict.fromkeys(recommended)), "evaluations": space.evaluations,
                "elapsed_ms": int(elapsed * 1000), "error": error}
        spend = space.spend_record(elapsed)
        if spend is not None:
            body["spend"] = spend
        self.kit.session.record_search(self.id, "finished", body, HOST)

    def _submit(self, changes, parents, operator, message, signal, provider, submitted, spend=None) -> Candidate:
        if not isinstance(changes, Mapping) or not changes:
            raise Rejected("invalid_change", "changes must map at least one path to text or None")
        encoded, total = {}, 0
        for path, text in changes.items():
            cleaned = clean_path(path)
            if cleaned is None or cleaned == "." or not (text is None or isinstance(text, str)):
                raise Rejected("invalid_change", f"bad path or content for {str(path)[:80]!r}")
            data = None if text is None else text.encode()
            if data is not None and len(data) > MAX_FILE_BYTES:
                raise Rejected("invalid_change", f"{cleaned} exceeds {MAX_FILE_BYTES} bytes")
            total += len(data or b"")
            encoded[cleaned] = data
        if total > MAX_CHANGE_BYTES:
            raise Rejected("invalid_change", f"changes exceed {MAX_CHANGE_BYTES} bytes")
        views = {view["id"]: view for view in self._views()}
        if len(parents) > 8 or any(p not in views for p in parents):
            raise Rejected("invalid_change", "parents must be candidates of this thread")
        parent_commits = [views[p]["commit"] for p in parents] or [self.base]
        number = len(views) + 1
        cid = f"c{number}"
        body = (f"{operator}: {message or self.objective}"[:200] + "\n\n"
                f"SyberLabs-Thread: {self.id}\nSyberLabs-Candidate: {cid}\n"
                f"SyberLabs-Provider: {provider.name}@{provider.revision}\n")
        repo = self.kit.repo
        commit = repo.commit(parent_commits, encoded, body)
        tree = repo.tree(commit)
        if len(parent_commits) == 1 and tree == repo.tree(parent_commits[0]):
            raise _refused("no_change", "the edit leaves its parent's tree unchanged", repo, parent_commits[0], commit)
        duplicate = next((v["id"] for v in views.values() if v["tree"] == tree), None)
        if duplicate is not None:
            raise _refused("duplicate", f"the result is identical to {duplicate}", repo, parent_commits[0], commit)
        if zero_usage(signal.get("model_usage") if isinstance(signal, Mapping) else None):
            raise _refused("zero_usage", "the proposal declares a model and zero input and output tokens; a call that "
                                         "bought nothing registers nothing", repo, parent_commits[0], commit)
        return self._register(cid, commit, tree, list(parents), operator, provider, message, signal, None, submitted, spend)

    def _register(self, cid, commit, tree, parents, operator, provider, message, signal, origin, submitted, spend=None) -> Candidate:
        """Keep the commit alive on a candidate ref and record what the host computed from Git."""
        repo = self.kit.repo
        repo.git("update-ref", f"{CANDIDATE_REFS}/{self.id[:8]}/{cid}", commit)
        changed = repo.changed_paths(self.base, commit)
        _, size, sha = repo.diff(self.base, commit, max_bytes=0)
        record = {
            "id": cid, "commit": commit, "tree": tree, "base": self.base, "parents": parents,
            "operator": operator, "provider": {"name": provider.name, "revision": provider.revision},
            "changed_paths": changed, "diff": {"digest": sha, "bytes": size, "files": len(changed)},
            "signal": dict(signal) if signal is not None else None, "note": (message or "")[:500]}
        if origin is not None:
            record["origin"] = dict(origin)
        if spend is not None:
            record["spend"] = dict(spend)
        self.kit.session.record_candidate(self.id, record, HOST)
        submitted.append(cid)
        return Candidate.from_view(self._view(cid))

    def _migrate(self, commit: str, origin: Mapping[str, str], provider, submitted, spend=None) -> Candidate:
        """Register a commit another host made. It is untrusted until evaluated here."""
        repo = self.kit.repo
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", commit) or repo.rev(commit) != commit:
            raise Rejected("migration_unavailable", "the migrant commit is not in this repository; fetch it first")
        if not repo.is_ancestor(self.base, commit):
            raise Rejected("migration_base_mismatch", "the migrant does not descend from this thread's base")
        views = self._views()
        if any(view["commit"] == commit for view in views):
            raise Rejected("already_imported", "this commit is already a candidate here")
        return self._register(f"c{len(views) + 1}", commit, repo.tree(commit), [], "migration", provider,
                              f"migrant {origin.get('candidate')} from host {origin.get('host')}", None, origin, submitted,
                              spend)

    def worktree_changes(self) -> tuple[dict[str, str | None], list[str]]:
        """Working-tree edits relative to the thread base, and paths left out.

        Only paths inside both the attached sources and the contract's mutable
        scope are taken, so scratch files elsewhere are not swept into a candidate.
        """
        changes, skipped = {}, []
        scope = {"paths": self.config["scope"]["paths"], "exclude": self.config["scope"]["exclude"]}
        sources = self.read_scope()
        for path in self.kit.repo.working_changes(self.base):
            if not in_scope(scope, path) or not in_scope(sources, path):
                skipped.append(path)
                continue
            file = self.kit.repo.root / path
            if not file.exists():
                changes[path] = None
            elif file.is_file() and file.stat().st_size <= MAX_FILE_BYTES:
                data = file.read_bytes()
                try:
                    if b"\0" in data[:8000]:
                        raise UnicodeDecodeError("utf-8", data, 0, 1, "binary")
                    changes[path] = data.decode()
                except UnicodeDecodeError:
                    skipped.append(path)  # binary or not UTF-8: never re-encode it lossily
            else:
                skipped.append(path)
        return changes, skipped

    # Evidence

    def _evaluate(self, candidate: str) -> tuple[Evaluation, int]:
        view = self._view(candidate)
        required = tuple(self.config["evaluation"]["required"])
        if view["scope_violations"] or view["limit_violations"]:
            skipped = tuple(CheckResult(name, "not_run", None, 0, "outside the contract's scope; not executed")
                            for name in self.config["evaluation"]["checks"])
            return Evaluation(candidate, skipped, required), 0
        # A critic check reads the objective, the acceptance clauses and the scope; the host then
        # records every document it accepted as an observation, right after the evaluation.
        context = {"objective": self.objective, "scope": self.config["scope"],
                   "acceptance": self.kit.session.contracts[self.contract]["acceptance"]}
        documents: list = []
        body = runner.evaluate(self.kit.repo, view, self.config["evaluation"], context=context, documents=documents)
        self.kit.session.record_evaluation(self.id, body, HOST)
        critic.observe(self.kit.session, self.id, body, documents)
        results = tuple(CheckResult(c["name"], c["state"], c["exit_code"], c["duration_ms"], c["output_tail"])
                        for c in body["checks"])
        return Evaluation(candidate, results, required), 1

    def _base_evaluation(self) -> dict | None:
        """The newest ``base_evaluation`` observation for this thread's base, when it is younger than the contract's
        ``max_age_seconds`` (the freshness rule a candidate's evaluation is held to); else None."""
        max_age = self.config["evaluation"]["max_age_seconds"]
        for event in reversed(self._events()):
            body = event["body"]
            if (event["kind"] == "observed" and body["key"] == BASE_EVALUATION and body["source"] == HOST
                    and body.get("verified") and body["version"] == self.base):
                return body["value"] if time.time() - as_seconds(event["at"]) <= max_age else None
        return None

    def _evaluate_base(self) -> tuple[Evaluation, int]:
        """The contract's checks on the base tree, run as they are on a candidate (a detached worktree of the base
        commit, a scrubbed environment, every declared check), recorded as the verified host observation
        ``base_evaluation`` with the base commit as its version. The record kind is ``observed``, not
        ``candidate_evaluated``: the base is not a registered candidate, ``evaluation_record`` refuses one that is
        not, and the frozen check-record shape stays what it is. A fresh record (``_base_evaluation``) is returned
        with ``0`` evaluations consumed; otherwise the checks run and ``1`` is consumed. Critic documents are not
        observed for the base: its diff against itself is empty, so a critic's finding there is about nothing."""
        required = tuple(self.config["evaluation"]["required"])
        body, ran = self._base_evaluation(), 0
        if body is None:
            repo = self.kit.repo
            view = {"id": "base", "commit": self.base, "tree": repo.tree(self.base), "base": self.base, "parents": [],
                    "operator": "base", "provider": {"name": HOST, "revision": "base"}, "changed_paths": [], "note": ""}
            context = {"objective": self.objective, "scope": self.config["scope"],
                       "acceptance": self.kit.session.contracts[self.contract]["acceptance"]}
            body = runner.evaluate(self.kit.repo, view, self.config["evaluation"], context=context)
            self.kit.session.observe(self.id, BASE_EVALUATION, body, HOST, self.base, HOST, verified=True)
            ran = 1
        results = tuple(CheckResult(c["name"], c["state"], c["exit_code"], c["duration_ms"], c["output_tail"])
                        for c in body["checks"])
        return Evaluation("base", results, required), ran

    def check(self, candidate: str, *, rerun: bool = False, run: bool = True, actor: str | None = None,
              roles: Sequence[str] | None = None) -> Verdict:
        """Run the contract's checks if this tree has no fresh result, then ask admission.

        ``run=False`` records nothing: it reports the existing evidence and what
        admission would say, which is what a read-only view needs.
        """
        view = self._view(candidate)
        in_scope_ = not view["scope_violations"] and not view["limit_violations"]
        if run and in_scope_ and (rerun or view["evaluation"]["state"] in ("none", "stale")):
            try:
                self._evaluate(candidate)
            except Rejected as exc:
                if exc.code != "budget_exhausted":
                    raise
            view = self._view(candidate)
        preview = self.kit.session.preview(self.id, self.config["promotion"]["action"], self._args(view),
                                           actor or self.kit.actor, list(roles or self.kit.roles))
        results = {c["name"]: c for c in view["evaluation"]["checks"]}
        checks = tuple(CheckResult(name, results[name]["state"], results[name]["exit_code"], results[name]["duration_ms"],
                                   results[name]["output_tail"]) if name in results else
                       CheckResult(name, "not_run", None, 0, "") for name in self.config["evaluation"]["checks"])
        untested = tuple(name for name in self.config["evaluation"]["required"] if name not in results)
        current = self._target_current()
        acceptable = preview["status"] in ("allowed", "needs_approval") and current
        reason = preview["reason"] if preview["status"] != "allowed" or current else "target_moved"
        return Verdict(candidate, acceptable, preview["status"], preview["reason"], preview["rule"], checks, untested,
                       tuple(view["scope_violations"]), tuple(view["limit_violations"]), current, view["signal"],
                       hint(reason if not acceptable or preview["status"] != "allowed" else None, candidate))

    def diff(self, candidate: str, *, max_bytes: int = 200_000) -> str:
        view = self._view(candidate)
        text, size, _ = self.kit.repo.diff(self.base, view["commit"], max_bytes=max_bytes)
        return text if size <= max_bytes else text + f"\n[diff truncated: {size} bytes total]\n"

    # Authority

    def _args(self, view: dict) -> dict:
        return {"candidate": view["id"], "commit": view["commit"], "base": view["base"]}

    def _target_current(self) -> bool:
        current = self.kit.repo.read_ref(self.target_ref)
        return current is None if self._create else current == self.base

    def _pending(self, candidate: str, actor: str | None = None) -> str | None:
        """Newest promotion proposal for this candidate that has no effect and was not denied."""
        events = self._events()
        action = self.config["promotion"]["action"]
        touched = {e["body"]["proposal_id"] for e in events
                   if e["kind"] in ("effect_started", "effect_unknown", "effect_rejected", "effect_succeeded")}
        decisions = {e["body"]["proposal_id"]: e["body"] for e in events if e["kind"] == "decision"}
        for event in reversed(events):
            body = event["body"]
            if (event["kind"] == "proposed" and body["action"] == action and isinstance(body["args"], dict)
                    and body["args"].get("candidate") == candidate and (actor is None or body["actor"] == actor)
                    and body["id"] not in touched
                    and decisions.get(body["id"], {}).get("status") in ("allowed", "needs_approval")):
                return body["id"]
        return None

    def accept(self, candidate: str, *, actor: str | None = None, roles: Sequence[str] | None = None) -> Receipt:
        """Propose and, if admitted, apply the promotion. Never pushes or merges anything."""
        actor, roles = actor or self.kit.actor, list(roles or self.kit.roles)
        view = self._view(candidate)
        session, action = self.kit.session, self.config["promotion"]["action"]
        proposal_id = self._pending(candidate, actor)
        if proposal_id is None:
            proposed = session.propose(self.id, action, self._args(view), actor, roles)
            proposal_id, decision = proposed["proposal"]["id"], proposed["decision"]
            if decision["status"] != "allowed":
                return Receipt(decision["status"], candidate, proposal_id, decision["reason"],
                               hint=hint(decision["reason"], candidate))
        result = session.commit(self.id, proposal_id, actor)
        if "decision" in result:
            reason = result["decision"]["reason"]
            return Receipt(result["decision"]["status"], candidate, proposal_id, reason, hint=hint(reason, candidate))
        if result["status"] == "succeeded":
            output = result["event"]["body"]["output"]
            return Receipt("succeeded", candidate, proposal_id, None, output["ref"], output["new"], result["event"]["hash"])
        if result["status"] == "rejected":
            reason = result.get("detail")
            return Receipt("rejected", candidate, proposal_id, reason, self.target_ref, None, result["event"]["hash"],
                           hint(reason, candidate))
        return Receipt("unknown", candidate, proposal_id, "effect_unknown", self.target_ref,
                       hint=hint("effect_unresolved", candidate))

    # Publishing: separate actions after acceptance, each with its own authority.

    def _accepted(self) -> dict:
        """Read the target branch and record it as the ``accepted`` fact publishing actions bind to."""
        view = next((v for v in self._views() if v["authoritative"]), None)
        current = self.kit.repo.read_ref(self.target_ref)
        if view is None or current is None or not (current == view["commit"] or self.kit.repo.is_ancestor(view["commit"], current)):
            raise Rejected("not_accepted", "accept a candidate before publishing it; publishing never accepts")
        self.kit.session.observe(self.id, "accepted", {"commit": view["commit"], "candidate": view["id"], "ref": self.target_ref},
                                 "git", view["commit"], HOST, verified=True)
        return view

    def _pending_action(self, action: str, actor: str | None = None) -> str | None:
        events = self._events()
        touched = {e["body"]["proposal_id"] for e in events
                   if e["kind"] in ("effect_started", "effect_unknown", "effect_rejected", "effect_succeeded")}
        decisions = {e["body"]["proposal_id"]: e["body"] for e in events if e["kind"] == "decision"}
        for event in reversed(events):
            body = event["body"]
            if (event["kind"] == "proposed" and body["action"] == action and (actor is None or body["actor"] == actor)
                    and body["id"] not in touched and decisions.get(body["id"], {}).get("status") in ("allowed", "needs_approval")):
                return body["id"]
        return None

    def publish(self, action: str, *, actor: str | None = None, roles: Sequence[str] | None = None) -> Receipt:
        """Propose and, if admitted, run a publishing action (push, pull request, publish command)."""
        actor, roles = actor or self.kit.actor, list(roles or self.kit.roles)
        contract = self.kit.session.contracts[self.contract]
        config = self.kit.session.actions.get(action, {})
        if action not in contract["actions"] or config.get("effect") not in PUBLISH_EFFECTS:
            raise Rejected("unknown_action", f"{self.contract[0]}.v{self.contract[1]} has no publishing action {action!r}; "
                           "add it to a new contract version, policy.json, and actions.json (docs/BUILD_THREAD.md)")
        view = self._accepted()
        session = self.kit.session
        proposal_id = self._pending_action(action, actor)
        if proposal_id is None:
            proposed = session.propose(self.id, action, {"commit": view["commit"]}, actor, roles)
            proposal_id, decision = proposed["proposal"]["id"], proposed["decision"]
            if decision["status"] != "allowed":
                return Receipt(decision["status"], view["id"], proposal_id, decision["reason"], hint=hint(decision["reason"]))
        result = session.commit(self.id, proposal_id, actor)
        if "decision" in result:
            reason = result["decision"]["reason"]
            return Receipt(result["decision"]["status"], view["id"], proposal_id, reason, hint=hint(reason))
        if result["status"] == "succeeded":
            output = result["event"]["body"]["output"]
            return Receipt("succeeded", view["id"], proposal_id, None, output["destination"], view["commit"],
                           result["event"]["hash"], external_id=output["external_id"], url=output.get("url") or None)
        if result["status"] == "rejected":
            return Receipt("rejected", view["id"], proposal_id, result.get("detail"), event=result["event"]["hash"])
        return Receipt("unknown", view["id"], proposal_id, "effect_unknown", hint=hint("effect_unresolved"))

    def approve_action(self, action: str, *, actor: str, roles: Sequence[str]) -> Receipt:
        """Independent approval of a pending publishing proposal."""
        proposal_id = self._pending_action(action)
        if proposal_id is None:
            raise Rejected("nothing_to_approve", f"no pending {action}")
        event = self.kit.session.approve(self.id, proposal_id, actor, list(roles))
        return Receipt("approved", None, proposal_id, event["body"]["role"], event=event["hash"],
                       hint=f"The proposer can now run the {action} again")

    def approve(self, candidate: str, *, actor: str, roles: Sequence[str]) -> Receipt:
        """Independent approval of the pending promotion proposal for this candidate."""
        proposal_id = self._pending(candidate)
        if proposal_id is None:
            raise Rejected("nothing_to_approve", f"no pending acceptance for {candidate}")
        event = self.kit.session.approve(self.id, proposal_id, actor, list(roles))
        return Receipt("approved", candidate, proposal_id, event["body"]["role"], event=event["hash"],
                       hint=f"The proposer can now run syberlabs accept {candidate}")

    # Facts for the metrics suite (``syberlabs.metrics``, ``docs/METRICS.md``): verified host observations through
    # the same ``observe`` route as ``unattended`` and ``proposal_refused``; no new event kind.

    @property
    def runner(self) -> str | None:
        """The actor recorded as this thread's unattended runner (``unattended.by``), or None."""
        found = self._latest(UNATTENDED)
        return found["value"].get("by") if found else None

    def is_person(self, actor: str) -> bool:
        """An actor whose act on this thread is a human intervention: not the host and not the unattended runner."""
        return actor != HOST and actor != self.runner

    def record_intervention(self, kind: str, *, by: str, note: str | None = None, proposal: str | None = None) -> dict:
        """Record that a person acted on this thread: ``observed{key: human_intervention}``, value ``{kind, by, at, note}``
        (and ``proposal`` for an act on one), versioned by the moment it was written."""
        now = stamp(time.time())
        try:
            value = metrics.intervention_value(kind, by, metrics.utc(now), note, proposal)
        except ValueError as exc:
            raise Rejected("invalid_intervention", str(exc)) from None
        return self.kit.session.observe(self.id, metrics.HUMAN_INTERVENTION, value, HOST, str(now), HOST, verified=True)

    def record_review(self, verdict: str, *, reviewer: str, revision: str, by: str, findings_high: int | None = None,
                      url: str | None = None) -> dict:
        """Record a verifier's verdict on one revision: ``observed{key: review}``, versioned by the revision."""
        try:
            value = metrics.review_value(verdict, reviewer, revision, by, metrics.utc(stamp(time.time())),
                                         findings_high, url)
        except ValueError as exc:
            raise Rejected("invalid_review", str(exc)) from None
        return self.kit.session.observe(self.id, metrics.REVIEW, value, HOST, revision, HOST, verified=True)

    def record_experiment(self, name: str, *, item: str, arm: str, by: str, tags: Sequence[str] = ()) -> dict:
        """Put this thread in one arm of an experiment: ``observed{key: experiment}``, value ``{name, item, arm, tags, by,
        at}``, versioned by the experiment's name. Write it before the first candidate; ``syberlabs experiment report``
        marks a label written later (``docs/EXPERIMENTS.md``)."""
        from syberlabs import experiment

        try:
            value = experiment.label_value(name, item, arm, by, metrics.utc(stamp(time.time())), tags)
        except ValueError as exc:
            raise Rejected("invalid_experiment", str(exc)) from None
        return self.kit.session.observe(self.id, experiment.KEY, value, HOST, name, HOST, verified=True)

    def recover(self, *, actor: str | None = None, roles: Sequence[str] | None = None) -> list[Receipt]:
        """Settle interrupted acceptances and publishing effects by reading their destinations."""
        actor, roles = actor or self.kit.actor, list(roles or self.kit.roles)
        events = self._events()
        done = {e["body"]["proposal_id"] for e in events
                if e["kind"] in ("effect_succeeded", "effect_rejected") or verified_reconciliation(e)}
        receipts = []
        for event in events:
            body = event["body"]
            if event["kind"] == "effect_started" and body["proposal_id"] not in done:
                proposal = next(e["body"] for e in events if e["kind"] == "proposed" and e["body"]["id"] == body["proposal_id"])
                found = self.kit.session.reconcile(self.id, body["proposal_id"], actor, roles)
                status = {"verified": "succeeded"}.get(found["status"], found["status"])
                promotion = proposal["action"] == self.config["promotion"]["action"]
                proof = found["event"]["body"].get("proof", {}) if status == "succeeded" else {}
                receipts.append(Receipt(status, proposal["args"].get("candidate"), body["proposal_id"], found["reason"],
                                        self.target_ref if promotion else proof.get("destination") or proposal["action"],
                                        proposal["args"].get("commit") if status == "succeeded" else None,
                                        found["event"]["hash"], external_id=proof.get("external_id")))
        return receipts

    # Resume

    def status(self) -> dict:
        """Everything needed to resume: no chat transcript, only the recorded state."""
        inspected = self.kit.session.inspect(self.id)
        events = inspected["events"]
        views = inspected.get("candidates", [])
        started = {e["body"]["proposal_id"] for e in events if e["kind"] == "effect_started"}
        done = {e["body"]["proposal_id"] for e in events
                if e["kind"] in ("effect_succeeded", "effect_rejected") or verified_reconciliation(e)}
        open_items, next_steps = [], []
        if started - done:
            open_items.append("an acceptance was interrupted; its outcome is unknown until recovered")
            next_steps.append("syberlabs recover")
        for view in views:
            state = view["promotion"]["state"]
            if state == "needs_approval":
                open_items.append(f"{view['id']} waits for approval ({view['promotion']['reason']})")
        accepted = next((v for v in views if v["authoritative"]), None)
        contract = self.kit.session.contracts[self.contract]
        published = {e["body"]["action"] for e in events if e["kind"] == "effect_succeeded" or verified_reconciliation(e)}
        for name in contract["actions"]:
            effect = self.kit.session.actions.get(name, {}).get("effect")
            if accepted and effect in PUBLISH_EFFECTS and name not in published and not (started - done):
                next_steps.append(f"syberlabs publish {name}")
        if inspected["status"] == "in_progress" and not (started - done):
            if not views:
                next_steps.append("syberlabs propose")
            for view in views:
                if view["evaluation"]["state"] in ("none", "stale") and not view["scope_violations"] and not view["limit_violations"]:
                    next_steps.append(f"syberlabs check {view['id']}")
                elif view["evaluation"]["state"] == "passed" and view["promotion"]["state"] in ("provisional", "denied", "not_applied", "admitted"):
                    next_steps.append(f"syberlabs accept {view['id']}")
        context = self._latest("context")
        budget = {"candidates": [len(views), self.config["budget"]["max_candidates"]],
                  "evaluations": [sum(1 for e in events if e["kind"] == "candidate_evaluated"),
                                  self.config["budget"]["max_evaluations"]]}
        if priced(self.config):  # host-observed spend; absent unless the contract prices usage
            total = spend_total(events)
            budget["spend"] = {"dollars": total["dollars"], "max_dollars": self.config["budget"]["max_dollars"],
                               "seconds": total["seconds"], "max_seconds": self.config["budget"]["max_seconds"],
                               "searches": total["searches"], "host_observed": total["host_observed"],
                               "unknown_models": total["unknown_models"]}
        return {
            "thread": self.id, "objective": self.objective, "contract": f"{self.contract[0]}.v{self.contract[1]}",
            "act_class": self.act_class, "unattended": self.unattended, "status": inspected["status"],
            "base": self.base, "target_ref": self.target_ref,
            "target": self.kit.repo.read_ref(self.target_ref), "accepted": accepted["id"] if accepted else None,
            "sources": self.read_scope()["paths"],
            "context": ({"digest": context["value"]["digest"], "files": len({e["path"] for e in context["value"]["entries"]}),
                         "bytes": sum(e["bytes"] for e in context["value"]["entries"])} if context else None),
            "candidates": [{"id": v["id"], "operator": v["operator"], "parents": v["parents"],
                            "provider": f"{v['provider']['name']}@{v['provider']['revision']}",
                            "files": len(v["changed_paths"]), "in_scope": not v["scope_violations"] and not v["limit_violations"],
                            "evaluation": v["evaluation"]["state"], "promotion": v["promotion"]["state"]} for v in views],
            "budget": budget,
            "open": open_items, "next": next_steps, "events": len(events), "chain_valid": inspected["chain_valid"],
        }


# Running unattended: one pass derives the next safe step of every thread from the journal.

@dataclass(frozen=True)
class Step:
    """One line of a runner pass: the thread, what the runner did, and what the kernel said."""

    thread: str
    step: str                     # recover, check, accept, publish, idle, skip
    candidate: str | None         # a candidate id, or a publishing action's name
    outcome: str
    reason: str | None = None

    @property
    def taken(self) -> bool:
        """A step that asked the kernel to do something (checks ran, an action was proposed)."""
        return self.step in ("check", "accept", "publish")

    @property
    def refused(self) -> bool:
        return self.taken and self.outcome not in ("acceptable", "succeeded", "needs_approval")

    @property
    def line(self) -> str:
        return (f"{self.thread[:8]} {self.step} {self.candidate or '-'} -> {self.outcome}"
                + (f" ({self.reason})" if self.reason else ""))


def _unresolved(events: Sequence[dict]) -> bool:
    started = {e["body"]["proposal_id"] for e in events if e["kind"] == "effect_started"}
    done = {e["body"]["proposal_id"] for e in events
            if e["kind"] in ("effect_succeeded", "effect_rejected") or verified_reconciliation(e)}
    return bool(started - done)


class Runner:
    """Drive every open thread through its next safe step, chosen from the journal alone.

    One pass visits each thread the journal lists, oldest first (an interrupted start is skipped
    with a note). For each: first ``Thread.recover`` settles any interrupted acceptance or
    publishing effect; then at most ONE step, derived from the record:

    - the newest candidate is unchecked or its evidence is stale (or would be stale by accept time):
      ``check`` (a re-run when a passed evaluation is about to age out);
    - the newest candidate is acceptable and the thread was started ``--unattended``: ``accept``;
    - a candidate is accepted and ``publish=True``: the first publishing action the contract lists
      whose prerequisite effect is already recorded; otherwise nothing.

    After the threads, when an installed ``github_pull_request`` action's token is set, the pass runs the
    settlement poll once (``syberlabs.settle``), which records what became of the pull requests opened.

    The runner never proposes: generation is another station's job. Every step is a kernel
    operation whose idempotence comes from the record (a pending proposal is reused, a claimed
    effect is reconciled, not repeated), so a runner killed anywhere leaves a valid chain and the
    next pass continues from it. A candidate whose checks failed, a thread waiting for approval,
    and an attended thread are reported as idle, not retried.
    """

    def __init__(self, kit: Kit, *, thread: str | None = None, publish: bool = False, log=None):
        self.kit, self.only, self.publish = kit, thread, publish
        self.log = log or (lambda line: None)

    def run(self, *, once: bool = False, interval: float = 30.0) -> int:
        """Loop over passes until interrupted. ``once`` does one pass: exit 0 when no step was refused
        (nothing left, or progress made), 1 when a step was refused, 2 when the pass hit an unexpected
        error (the kernel writes whole events or nothing, so the chain is still valid)."""
        while True:
            try:
                steps = self.once()
            except KeyboardInterrupt:
                self.log("stopped")
                return 0
            except Rejected:
                raise
            except Exception as exc:
                self.log(f"error: {type(exc).__name__}: {exc}")
                return 2
            taken = [s for s in steps if s.taken]
            refused = [s for s in taken if s.refused]
            self.log(f"pass: {len(taken)} steps, {len(refused)} refused"
                     + ("; nothing left to do" if not taken else ""))
            if once:
                return 1 if refused else 0
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                self.log("stopped")
                return 0

    def once(self) -> list[Step]:
        """One pass over the threads; returns what happened, one Step per line printed."""
        steps: list[Step] = []
        rows = self.kit.threads()
        if self.only:
            wanted = self.kit._find(self.only)
            rows = [row for row in rows if row["id"] == wanted]
        for row in rows:
            if row["state"] == "incomplete":
                steps.append(self._emit(Step(row["id"], "skip", None, "incomplete start",
                                             "start again with the same objective, or forget it")))
                continue
            thread = self.kit.open(row["id"])
            try:
                receipts = thread.recover()
            except Rejected as exc:
                steps.append(self._emit(Step(thread.id, "recover", None, "refused", exc.code)))
                continue
            for receipt in receipts:
                steps.append(self._emit(Step(thread.id, "recover", receipt.candidate or receipt.ref, receipt.status,
                                             receipt.reason)))
            step, target, reason = self._choose(thread)
            if step == "idle":
                steps.append(self._emit(Step(thread.id, "idle", target, "nothing to do", reason)))
                continue
            try:
                steps.append(self._emit(self._take(thread, step, target)))
            except Rejected as exc:
                steps.append(self._emit(Step(thread.id, step, target, "refused", exc.code)))
        self._settle()
        return steps

    def _settle(self) -> None:
        """Once per pass, when an installed pull-request action's token is in the environment: the settlement
        poll (``syberlabs.settle``) records merges, closes and reviews of the pull requests threads opened. It
        is not a step: it proposes nothing, and a failed poll records nothing and is reported on stderr. It never
        changes the pass: an unexpected error of any kind is one stderr line (``settle: <Type>: <message>``, no
        token) and the pass's steps and exit code are what they were."""
        from syberlabs import settle
        try:
            if not settle.tokens_available(self.kit):
                return
            for found in settle.settle(self.kit, thread=self.only):
                if found.error:
                    print(found.line, file=sys.stderr)
                else:
                    self.log(found.line)
        except Exception as exc:
            print(settle.describe(exc, self.kit), file=sys.stderr)

    def _emit(self, step: Step) -> Step:
        self.log(step.line)
        return step

    def _choose(self, thread: "Thread") -> tuple[str, str | None, str | None]:
        """(step, candidate or action, reason): the next safe step the record implies, or idle and why."""
        events = thread.history()
        if _unresolved(events):
            return "idle", None, "effect_unresolved"
        views = thread._views()
        accepted = next((v for v in views if v["authoritative"]), None)
        if accepted is not None:
            if not self.publish:
                return "idle", accepted["id"], "accepted; publishing needs --publish"
            action = self._next_publish(thread, events)
            return ("publish", action, None) if action else ("idle", accepted["id"], "accepted and published")
        if not views:
            return "idle", None, "no candidate; the runner never proposes"
        view = views[-1]
        if view["scope_violations"] or view["limit_violations"]:
            return "idle", view["id"], "candidate_out_of_scope"
        state = view["evaluation"]["state"]
        if state == "failed":
            return "idle", view["id"], "candidate_check_failed"
        if state in ("none", "stale") or self._aging(thread, view, events):
            used = sum(1 for e in events if e["kind"] == "candidate_evaluated")
            if used >= thread.config["budget"]["max_evaluations"]:
                return "idle", view["id"], "budget_exhausted"
            return "check", view["id"], None
        promotion = view["promotion"]
        if promotion["state"] == "needs_approval":
            # The pending proposal is reused by ``accept``; it is a step only once admission, read
            # against the history as it is now, would allow it (the approval has been recorded).
            now = self.kit.session.explain_admission(thread.id, promotion["proposal_id"], when="now")
            if now.get("status") != "allowed":
                return "idle", view["id"], "approval_required"
        if not thread.unattended:
            return "idle", view["id"], f"attended thread: syberlabs accept {view['id']}"
        verdict = thread.check(view["id"], run=False)
        if not verdict.acceptable:
            return "idle", view["id"], verdict.reason or "not_acceptable"
        return "accept", view["id"], None

    def _aging(self, thread: "Thread", view: dict, events: Sequence[dict]) -> bool:
        """True when the passed evaluation would be within the margin of ``max_age_seconds`` now."""
        evaluation = latest_evaluation(list(events), view)
        if evaluation is None:
            return False
        max_age = thread.config["evaluation"]["max_age_seconds"]
        margin = min(FRESHNESS_MARGIN_SECONDS, max_age / 2)
        return max_age - (time.time() - as_seconds(evaluation["at"])) <= margin

    def _next_publish(self, thread: "Thread", events: Sequence[dict]) -> str | None:
        contract = self.kit.session.contracts[thread.contract]
        recorded = {e["body"]["action"] for e in events if e["kind"] == "effect_succeeded" or verified_reconciliation(e)}
        for name, spec in contract["actions"].items():
            effect = self.kit.session.actions.get(name, {}).get("effect")
            if effect not in PUBLISH_EFFECTS or name in recorded:
                continue
            prior = spec.get("requires_effect") if isinstance(spec, dict) else None
            if prior and prior not in recorded:
                continue
            return name
        return None

    def _take(self, thread: "Thread", step: str, target: str) -> Step:
        if step == "check":
            verdict = thread.check(target, rerun=True)
            return Step(thread.id, step, target, "acceptable" if verdict.acceptable else "refused",
                        None if verdict.acceptable else (verdict.reason or "not_acceptable"))
        receipt = thread.accept(target) if step == "accept" else thread.publish(target)
        return Step(thread.id, step, target, receipt.status, receipt.reason)
