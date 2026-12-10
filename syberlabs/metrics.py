"""Per-work-item metrics: every number a pure function of the journal, never counted alongside it.

    syberlabs metrics [--thread ID] [--since DATE] [--json | --csv] [--check]

A work item is one Build Thread, from ``case_created`` to the merge of the pull request its
``github_pull_request`` effect opened, or to ``case_cancelled``. ``work_items(events)`` folds a journal's
events into one ``WorkItemMetrics`` per thread with nine metrics, each a ``Metric`` whose ``basis`` names the
event hashes it came from. A fact the journal does not carry is ``unknown`` (``value`` None), never 0: a
reader can tell "not recorded" from "none". ``summary`` aggregates over known values only and counts the
unknowns beside them.

Derivations (``docs/METRICS.md`` has the full table):

- ``cost``: dollars from the host's spend observations (``search_finished.spend``, or for a search without one
  the ``candidate_registered.spend`` of its registrations), labelled ``cost_basis``: ``host_observed`` when a
  model call crossed the host's meter, ``declared`` when a provider only declared ``model_usage`` (dollars
  unknown), ``none`` when nothing was recorded (dollars unknown: the work happened outside the host).
  ``lane`` is the registrations' declared credential lane (``signal.lane``: ``api``, ``subscription_local``,
  ``seat_team_enterprise``, ``provider_3p``; ``mixed`` when they differ); on a lane whose ``signal.cost_basis`` is
  ``none`` (no per-call bill) cost stays unknown and says why.
- ``turns``: model calls with declared usage: registrations and ``proposal_refused`` records carrying
  ``model_usage`` (adjacent records with identical usage are one call; a registration whose signal declares
  ``harness_turns``, a harness run such as Claude Code's ``num_turns``, counts as that many), plus ``critic_usage``
  facts. Unknown when any registration carries no usage (that work happened outside the host's view).
- ``agent_time``: hours from ``case_created`` to the ``pr_merged`` fact's ``merged_at``; unknown without it.
- ``fix_rounds``: registrations that follow a failed evaluation (a required check not ``passed``).
- ``web_lookups`` / ``githits_lookups``: the adapter-declared ``signal.tool_usage`` counts; unknown unless
  every registration declares them. They count attempted lookups, blocked ones included; beside them
  ``lookups_blocked`` counts the host's ``lookup`` facts whose query guard decision is a rule (not ``pass``). When
  the record holds ``lookup`` facts from GitHits client records (tool ``githits.<op>``, ``claude_code`` with
  ``githits=True``), ``githits_lookups`` is their number instead: host-observed, and counted for calls whose answer
  was refused too. A ``githits.doctor`` fact (a readiness check, the operator's) is never counted. It is then
  unknown when a call's ``signal.githits.mismatch`` says a launcher call the guard passed left no record, or a
  counted record is ``unguarded``: the record cannot say whether those reached GitHits.
- ``delivered``: true with a ``pr_merged`` fact; false when no pull request was opened, the thread was
  cancelled, or a ``pr_closed`` fact says the pull request was closed unmerged; unknown while a pull request is
  open and no merge is in the record. ``opened`` is separate. ``syberlabs.settle`` writes the ``pr_*`` facts.
- ``review_rejections``: critic checks that did not pass or whose observation counts a high finding, plus
  ``review`` facts with verdict ``fail`` and ``pr_review`` facts with state ``changes_requested``.
- ``human_interventions``: ``human_intervention`` facts, plus ``proposed``, ``approved`` and ``case_cancelled``
  events whose actor is neither ``syberlabs.host`` nor the thread's unattended runner and that no fact names.

This module reads events and nothing else: it imports nothing from ``build``, ``session`` or ``syberwork``, opens
no file, and appends nothing. It also owns the shapes of the facts the host writes for it (``intervention_value``,
``review_value``), so the writer and the reader agree on one definition.
"""

from __future__ import annotations

import csv
import io
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from collections.abc import Iterable, Mapping, Sequence

from syberlabs import _patterns, critic
from syberlabs.clock import as_seconds

HOST = "syberlabs.host"            # the same actor name build.HOST uses; metrics may not import build
UNATTENDED = "unattended"          # build.UNATTENDED
PROPOSAL_REFUSED = "proposal_refused"  # build.PROPOSAL_REFUSED
HUMAN_INTERVENTION = "human_intervention"
REVIEW = "review"
PR_MERGED = "pr_merged"            # written by the settlement poll, syberlabs.settle
PR_CLOSED = "pr_closed"            # the same poll: closed without a merge
PR_REVIEW = "pr_review"
LOOKUP = "lookup"                  # claude_code.LOOKUP; its ``guard`` is query_guard's decision
CLIENT_LOOKUP = "githits."         # claude_code.CLIENT_TOOL: a lookup fact made from an authentic GitHits client record
CLIENT_DOCTOR = CLIENT_LOOKUP + "doctor"  # a readiness check's record, not a lookup: never in ``githits_lookups``
CLIENT_UNRECORDED = CLIENT_LOOKUP + "unrecorded"  # a synthetic gap, never an authentic record
INTERVENTION_KINDS = ("message", "commit", "approve", "edit", "override")
VERDICTS = ("pass", "fail")
MAX_NOTE = 500
UNKNOWN = "unknown"
METRICS = ("cost", "turns", "agent_time", "fix_rounds", "web_lookups", "githits_lookups", "delivered",
           "review_rejections", "human_interventions")
COST_BASES = ("host_observed", "declared", "none")
_FAILED = ("failed", "error", "timed_out")
_PERSON_ACTS = ("proposed", "approved", "case_cancelled")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@+-]{0,63}$")
_URL = re.compile(r"^https://[^\s\x00-\x1f\x7f]{1,500}$")
# Shapes of common credentials. A note is free text a person types; one that looks like a key is refused, not stored.
_SECRET = _patterns.SECRET  # one object, shared with the query guard (``syberlabs._patterns``)


@dataclass(frozen=True)
class Metric:
    """One number and the event hashes it came from. ``value`` None is unknown, never zero."""

    value: Any
    basis: tuple[str, ...] = ()
    note: str = ""

    @property
    def known(self) -> bool:
        return self.value is not None

    def to_dict(self) -> dict[str, Any]:
        return {"value": UNKNOWN if self.value is None else self.value, "basis": list(self.basis), "note": self.note}


@dataclass(frozen=True)
class WorkItemMetrics:
    thread: str
    contract: str | None
    act_class: str | None
    started_at: int | float | None
    unattended: bool
    cancelled: bool
    pull_request: str | None
    cost_basis: str
    opened: Metric
    cost: Metric
    turns: Metric
    agent_time: Metric
    fix_rounds: Metric
    web_lookups: Metric
    githits_lookups: Metric
    delivered: Metric
    review_rejections: Metric
    human_interventions: Metric
    lane: str | None = None
    lookups_blocked: Metric = field(default_factory=lambda: Metric(None, (), "not computed"))

    def metric(self, name: str) -> Metric:
        if name not in METRICS + ("opened", "lookups_blocked"):
            raise KeyError(name)
        found: Metric = getattr(self, name)
        return found

    def unknown(self) -> list[str]:
        return [name for name in METRICS if not self.metric(name).known]

    def to_dict(self) -> dict[str, Any]:
        found = {"thread": self.thread, "contract": self.contract, "act_class": self.act_class,
                 "started_at": utc(self.started_at), "unattended": self.unattended, "cancelled": self.cancelled,
                 "pull_request": self.pull_request, "cost_basis": self.cost_basis, "lane": self.lane,
                 "opened": self.opened.to_dict()}
        found.update({name: self.metric(name).to_dict() for name in METRICS})
        found["lookups_blocked"] = self.lookups_blocked.to_dict()
        return found


def utc(at: int | float | None) -> str | None:
    """An event's ``at`` (integer microseconds, or legacy float seconds) as ISO 8601 UTC."""
    if at is None:
        return None
    return datetime.fromtimestamp(as_seconds(at), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(text: object) -> float | None:
    """``YYYY-MM-DD`` or ISO 8601 (``Z`` allowed) as epoch seconds, UTC when no offset is given; None if unreadable."""
    if not isinstance(text, str) or not text:
        return None
    try:
        found = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if found.tzinfo is None:
        found = found.replace(tzinfo=timezone.utc)
    return found.timestamp()


def fact(event: dict[str, Any], key: str) -> dict[str, Any] | None:
    """The value of a verified host observation under ``key``, or None."""
    body = event.get("body")
    if not isinstance(body, dict) or event.get("kind") != "observed":
        return None
    value = body.get("value")
    if body.get("key") == key and body.get("verified") is True and body.get("actor") == HOST and isinstance(value, dict):
        return value
    return None


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _failed(checks: list[Any], required: Sequence[str] | None) -> bool:
    return any(isinstance(c, dict) and c.get("state") != "passed" and (required is None or c.get("name") in required)
               for c in checks)


def _usage(value: object) -> dict[str, Any] | None:
    return value if isinstance(value, dict) and value else None


def _required(contracts: Mapping[Any, Any] | None, contract: object) -> list[str] | None:
    if not contracts or not isinstance(contract, (list, tuple)) or len(contract) != 2:
        return None
    doc = contracts.get(tuple(contract)) or contracts.get(f"{contract[0]}.v{contract[1]}")
    found = ((doc or {}).get("evolution") or {}).get("evaluation", {}).get("required")
    return list(found) if isinstance(found, list) else None


def _cost(events: list[dict[str, Any]]) -> tuple[str, Metric]:
    """Dollars per search from ``search_finished.spend``; a search that never finished adds its registrations' spend."""
    dollars: list[Any] = []
    basis: list[str] = []
    host_observed = unpriced = declared = False
    pending: list[tuple[str, dict[str, Any]]] = []  # registrations' spend in a search that has not finished
    for event in events:
        kind, body = event["kind"], event["body"]
        spend = body.get("spend") if kind in ("candidate_registered", "search_finished") else None
        refused = fact(event, PROPOSAL_REFUSED)
        if refused is not None:
            declared = declared or _usage(refused.get("model_usage")) is not None
            spend = refused.get("spend")
        spend = spend if isinstance(spend, dict) else None
        host_observed = host_observed or (spend is not None and spend.get("host_observed") is True)
        if kind == "search_started":
            for found in pending:  # an earlier search that never finished
                _add(dollars, basis, *found)
            pending = []
        elif kind == "candidate_registered":
            signal = body.get("signal") if isinstance(body.get("signal"), dict) else {}
            declared = declared or _usage(signal.get("model_usage")) is not None
            if spend is not None:
                pending.append((event["hash"], spend))
        elif kind == "search_finished":
            pending = []
            if spend is not None:
                unpriced = unpriced or bool(spend.get("unknown_models"))
                _add(dollars, basis, event["hash"], spend)
    for found in pending:
        _add(dollars, basis, *found)
    if host_observed:
        if unpriced or any(d is None for d in dollars):
            return "host_observed", Metric(None, tuple(basis), "a model the contract does not price was used")
        return "host_observed", Metric(round(sum(dollars), 6), tuple(basis),
                                       "proposer calls metered by the host; critic usage excluded")
    if declared:
        return "declared", Metric(None, tuple(basis), "usage declared by the provider, not metered by the host")
    return "none", Metric(None, tuple(basis), "no model call crossed the host's meter; the work happened outside it")


def _add(dollars: list[Any], basis: list[Any], event_hash: str, spend: dict[str, Any]) -> None:
    value = spend.get("dollars")
    dollars.append(value if isinstance(value, (int, float)) and not isinstance(value, bool) else None)
    basis.append(event_hash)


def _githits_mismatch(signal: object) -> bool:
    """A call whose ``signal.githits`` (``claude_code``, ``githits=True``) reports that its launcher calls and its
    GitHits client records disagree."""
    found = signal.get("githits") if isinstance(signal, dict) else None
    return isinstance(found, dict) and bool(found.get("mismatch"))


def _harness_turns(signal: object) -> int:
    """The calls one registration stands for: ``signal.harness_turns`` when a harness declared it, else one."""
    turns = signal.get("harness_turns") if isinstance(signal, dict) else None
    return turns if type(turns) is int and turns >= 1 else 1


def _lane(registrations: list[dict[str, Any]], cost: Metric) -> tuple[str | None, Metric]:
    """The registrations' declared lane, and the cost labelled with it. A lane without a per-call bill
    (``signal.cost_basis`` ``none``) leaves an unknown cost unknown, with the reason."""
    signals = [e["body"].get("signal") for e in registrations]
    lanes = {s.get("lane") for s in signals if isinstance(s, dict) and isinstance(s.get("lane"), str)}
    if not lanes:
        return None, cost
    lane = lanes.pop() if len(lanes) == 1 else "mixed"
    bases = {s.get("cost_basis") for s in signals if isinstance(s, dict) and isinstance(s.get("lane"), str)}
    if cost.value is None and bases == {"none"}:
        return lane, Metric(None, cost.basis, f"lane {lane}: no per-call bill (cost_basis none); Claude Code's "
                                              "estimated_usd is an estimate, not spend")
    return lane, Metric(cost.value, cost.basis, f"{cost.note}; lane {lane}, cost_basis {'/'.join(sorted(map(str, bases)))}")


Event = dict[str, Any]
Basis = tuple[str, ...]


def _facts(events: list[Event], key: str) -> list[tuple[Event, Event]]:
    """Each event carrying a verified host fact under ``key``, with that fact's value."""
    return [(e, f) for e, f in ((e, fact(e, key)) for e in events) if f is not None]


def _call_usage(event: Event) -> tuple[dict[str, Any] | None, int]:
    """The model usage one record declares and the calls it stands for (``harness_turns`` for a registration)."""
    signal = event["body"].get("signal")
    if event["kind"] == "candidate_registered" and isinstance(signal, dict):
        return _usage(signal.get("model_usage")), _harness_turns(signal)
    refused = fact(event, PROPOSAL_REFUSED)
    return (_usage(refused.get("model_usage")) if refused is not None else None), 1


def _declares_usage(event: Event) -> bool:
    signal = event["body"].get("signal")
    return isinstance(signal, dict) and bool(_usage(signal.get("model_usage")))


def _turns(events: list[Event], registrations: list[Event]) -> Metric:
    """Model calls whose usage is declared on a record. One call can leave several records with the same usage (the
    items after a repair call's first are refused ``limit``); adjacent records with identical usage are one call."""
    calls, previous, count = [], None, 0
    for event in events:
        critic_usage = fact(event, critic.USAGE_KEY)
        if critic_usage is not None and _usage(critic_usage.get("usage")):
            calls.append(event["hash"])
            count += 1
            previous = None
            continue
        usage, turns = _call_usage(event)
        if usage is not None and usage != previous:
            calls.append(event["hash"])
            count += turns
        previous = usage
    blind = [e["hash"] for e in registrations if not _declares_usage(e)]
    if blind:
        return Metric(None, tuple(blind), "a registration carries no declared usage: its calls were outside the host")
    if not calls:
        return Metric(None, (), "no model call is recorded")
    return Metric(count, tuple(calls), "host-recorded calls with declared usage (a harness run counts its "
                                       "declared harness_turns), critic calls included")


def _pull_request(event: Event) -> dict[str, Any] | None:
    """The GitHub destination record an effect output or a verified reconciliation proof carries, or None."""
    body = event["body"]
    found = None
    if event["kind"] == "effect_succeeded":
        found = body.get("output")
    elif event["kind"] == "reconciled" and body.get("success") is True:
        proof = body.get("proof")
        found = proof if isinstance(proof, dict) and proof.get("verified") is True else None
    if not isinstance(found, dict) or not found.get("external_id"):
        return None
    return found if str(found.get("destination") or "").startswith("github:") else None


def _opened(events: list[Event]) -> tuple[Event | None, str | None]:
    """The last event that opened a pull request, and that pull request's number."""
    opened_event, number = None, None
    for event in events:
        found = _pull_request(event)
        if found is not None:
            opened_event, number = event, str(found["external_id"])
    return opened_event, number


def _delivered(events: list[Event], opened: tuple[Event | None, str | None],
               merged: tuple[Event, Event] | None) -> Metric:
    opened_event, number = opened
    cancel = next((e for e in events if e["kind"] == "case_cancelled"), None)
    closed = [(e, f) for e, f in _facts(events, PR_CLOSED) if number is not None and str(f.get("number")) == number]
    if merged is not None:
        return Metric(True, (merged[0]["hash"],), f"merged {merged[1].get('merged_at')}")
    if cancel is not None:
        return Metric(False, (cancel["hash"],), "cancelled")
    if closed:
        return Metric(False, (closed[-1][0]["hash"],), f"closed unmerged {closed[-1][1].get('closed_at')}")
    if opened_event is None:
        return Metric(False, (), "no pull request opened")
    return Metric(None, (opened_event["hash"],), "pull request open; no pr_merged fact in the record")


def _agent_time(created: Event | None, merged: tuple[Event, Event] | None) -> Metric:
    merged_at = parse_time(merged[1].get("merged_at")) if merged is not None else None
    if merged is None or merged_at is None or created is None:
        return Metric(None, (created["hash"],) if created else (),
                      "no pr_merged fact" if merged is None else "merged_at unreadable")
    return Metric(round((merged_at - as_seconds(created["at"])) / 3600, 3), (created["hash"], merged[0]["hash"]),
                  "case_created to merge, human review time included")


def _fix_rounds(events: list[Event], required: list[str] | None) -> Metric:
    """A registration after a failed evaluation, each failed evaluation counted once."""
    rounds, failed_eval = [], None
    for event in events:
        if event["kind"] == "candidate_evaluated":
            failed_eval = event if _failed(event["body"].get("checks") or [], required) else None
        elif event["kind"] == "candidate_registered" and failed_eval is not None:
            rounds += [failed_eval["hash"], event["hash"]]
            failed_eval = None
    return Metric(len(rounds) // 2, tuple(rounds), "registrations after a failed evaluation")


def _tool_counts(event: Event, keys: tuple[str, ...]) -> list[int]:
    """The adapter-declared ``signal.tool_usage`` counts under ``keys``; empty when none is declared."""
    signal = event["body"].get("signal")
    tools = signal.get("tool_usage") if isinstance(signal, dict) else None
    counts = [_count(tools.get(k)) for k in keys] if isinstance(tools, dict) else []
    return [c for c in counts if c is not None]


def _declared_lookups(registrations: list[Event], keys: tuple[str, ...], label: str) -> Metric:
    if not registrations:
        return Metric(None, (), "no registration")
    missing = [e["hash"] for e in registrations if not _tool_counts(e, keys)]
    if missing:
        return Metric(None, tuple(missing), f"{label} not declared by the adapter")
    return Metric(sum(sum(_tool_counts(e, keys)) for e in registrations), tuple(e["hash"] for e in registrations),
                  f"{label} declared by the adapter (signal.tool_usage)")


def _githits_lookups(events: list[Event], registrations: list[Event]) -> Metric:
    """GitHits through the API client: the host journaled one lookup fact per authentic client record; a readiness
    check's (``githits.doctor``) is never a lookup. The count is exact only while launcher calls and records agree:
    a launcher call the guard passed that left no record (``signal.githits.mismatch``) may or may not have reached
    GitHits, and so may a record no guarded launcher call stands behind (``guard: unguarded``); the record cannot
    say, so the count is unknown."""
    lookups = _facts(events, LOOKUP)
    client = [(e, f) for e, f in lookups if isinstance(f.get("tool"), str) and f["tool"].startswith(CLIENT_LOOKUP)]
    counted = [(e, f) for e, f in client if f["tool"] not in (CLIENT_DOCTOR, CLIENT_UNRECORDED)]
    mcp = [(e, f) for e, f in lookups if str(f.get("tool", "")).startswith("mcp__githits__")]
    synthetic = [e for e, f in client if f["tool"] == CLIENT_UNRECORDED]
    gaps = [e for e in registrations if _githits_mismatch(e["body"].get("signal"))]
    unguarded = [e for e, f in counted if f.get("guard") != "pass"]
    why = ([f"{len(gaps)} call(s) report launcher calls the query guard passed that left no GitHits client record "
            "(signal.githits.mismatch)"] if gaps else []) + (
           [f"{len(unguarded)} GitHits client record(s) had no guarded launcher call behind them (guard "
            "unguarded)"] if unguarded else []) + (
           [f"{len(synthetic)} synthetic unrecorded lookup fact(s)"] if synthetic else [])
    if why:
        return Metric(None, tuple(e["hash"] for e in gaps + unguarded + synthetic), "; ".join(why)
                      + f": the record cannot say whether they reached GitHits ({len(counted)} recorded)")
    if client:
        return Metric(len(counted) + len(mcp), tuple(e["hash"] for e, _f in counted + mcp),
                      "host-observed: authentic GitHits client records and MCP attempts (doctor excluded)")
    return _declared_lookups(registrations, ("githits",), "githits")


def _blocked(events: list[Event], web: Metric, githits: Metric) -> Metric:
    """Lookups the host's query guard blocked: ``lookup`` facts whose ``guard`` names a rule."""
    seen = _facts(events, LOOKUP)
    undecided = tuple(e["hash"] for e, f in seen if not isinstance(f.get("guard"), str))
    if undecided:
        return Metric(None, undecided, "a lookup was recorded without a query guard decision")
    if seen:
        hits = [e["hash"] for e, f in seen if f["guard"] not in ("pass", "unguarded")]
        return Metric(len(hits), tuple(hits), "lookup facts whose query guard decision is a rule")
    if web.value == 0 and githits.value == 0:
        return Metric(0, (), "no lookups")
    return Metric(None, (), "no lookup facts in the record")


def _critic_rejects(events: list[Event], event: Event, check: object) -> bool:
    """A critic check that did not pass, or passed with an observation counting a high finding."""
    if not isinstance(check, dict) or not critic.is_critic(check.get("name")):
        return False
    if check.get("state") in _FAILED:
        return True
    if check.get("state") != "passed":
        return False
    seen = critic.observation(events, event["body"].get("candidate"), check["name"], check.get("output_digest"))
    return bool(seen and (seen.get("counts") or {}).get("high", 0) > 0)


def _review_rejects(event: Event) -> bool:
    review, pr_review = fact(event, REVIEW), fact(event, PR_REVIEW)
    return bool((review and review.get("verdict") == "fail")
                or (pr_review and pr_review.get("state") == "changes_requested"))


def _review_rejections(events: list[Event]) -> Metric:
    """The critic in the record, then recorded verdicts."""
    rejections = []
    for event in events:
        if event["kind"] == "candidate_evaluated":
            rejections += [event["hash"] for check in event["body"].get("checks") or []
                           if _critic_rejects(events, event, check)]
        if _review_rejects(event):
            rejections.append(event["hash"])
    return Metric(len(rejections), tuple(rejections),
                  "critic checks not passed or with a high finding, review fail, changes requested")


def _person_act(event: Event, agents: set[str], named: set[Any]) -> bool:
    """An act by a person (not the host or the unattended runner) that no intervention fact names."""
    act = event["body"]
    if event["kind"] not in _PERSON_ACTS or not isinstance(act.get("actor"), str) or act["actor"] in agents:
        return False
    return (act.get("id") if event["kind"] == "proposed" else act.get("proposal_id")) not in named


def _interventions(events: list[Event], agents: set[str]) -> Metric:
    """Facts first, then acts by a person that no fact names."""
    facts = _facts(events, HUMAN_INTERVENTION)
    named = {f.get("proposal") for _e, f in facts if f.get("proposal")}
    acts = [e["hash"] for e in events if _person_act(e, agents, named)]
    return Metric(len(facts) + len(acts), tuple([e["hash"] for e, _f in facts] + acts),
                  "human_intervention facts and acts by an actor other than the host and the unattended runner")


def _runner(events: list[Event]) -> object:
    """Who the first ``unattended`` fact says ran the thread unattended (None when no fact says so)."""
    return next((f.get("by") for f in (fact(e, UNATTENDED) for e in events) if f and f.get("unattended") is True), None)


def _thread(case_id: str, events: list[Event], contracts: Mapping[Any, Any] | None) -> WorkItemMetrics:
    created = next((e for e in events if e["kind"] == "case_created"), None)
    body: Event = created["body"] if created else {}
    inputs: Event = body["inputs"] if isinstance(body.get("inputs"), dict) else {}
    contract = body.get("contract")
    runner = _runner(events)
    registrations = [e for e in events if e["kind"] == "candidate_registered" and e["body"].get("operator") != "migration"]
    cost_basis, cost = _cost(events)
    lane, cost = _lane(registrations, cost)
    opened_event, number = _opened(events)
    merged = next(((e, f) for e, f in _facts(events, PR_MERGED) if number is None or str(f.get("number")) == number),
                  None)
    web = _declared_lookups(registrations, ("web_search", "web_fetch"), "web_search and web_fetch")
    githits = _githits_lookups(events, registrations)
    return WorkItemMetrics(
        thread=case_id, contract=f"{contract[0]}.v{contract[1]}" if isinstance(contract, list) and len(contract) == 2 else None,
        act_class=inputs.get("act_class"), started_at=created["at"] if created else None,
        unattended=runner is not None, cancelled=any(e["kind"] == "case_cancelled" for e in events),
        pull_request=number, cost_basis=cost_basis, lane=lane,
        opened=Metric(opened_event is not None, (opened_event["hash"],) if opened_event else (),
                      f"pull request #{number}" if number else "no pull request opened"),
        cost=cost, turns=_turns(events, registrations), agent_time=_agent_time(created, merged),
        fix_rounds=_fix_rounds(events, _required(contracts, contract)), web_lookups=web, githits_lookups=githits,
        delivered=_delivered(events, (opened_event, number), merged), review_rejections=_review_rejections(events),
        human_interventions=_interventions(events, {HOST} | ({runner} if isinstance(runner, str) else set())),
        lookups_blocked=_blocked(events, web, githits))


def work_items(events: Iterable[dict[str, Any]], contracts: Mapping[Any, Any] | None = None) -> list[WorkItemMetrics]:
    """One ``WorkItemMetrics`` per thread in ``events``, in order of first appearance. Pure.

    ``contracts`` optionally maps ``(contract_id, version)`` (or ``"id.vN"``) to the contract document, so a fix round
    is judged on the contract's required checks; without it every recorded check counts as required.
    """
    threads: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        threads.setdefault(event["case_id"], []).append(event)
    return [_thread(case_id, sorted(found, key=lambda e: e["seq"]), contracts) for case_id, found in threads.items()]




def since(items: Iterable[WorkItemMetrics], start: str | float | None) -> list[WorkItemMetrics]:
    """Items started at or after ``start`` (epoch seconds, or a date or ISO time)."""
    if start is None:
        return list(items)
    bound = start if isinstance(start, (int, float)) else parse_time(start)
    if bound is None:
        raise ValueError(f"unreadable date {start!r}; use YYYY-MM-DD")
    return [i for i in items if i.started_at is not None and as_seconds(i.started_at) >= bound]


def summary(items: Iterable[WorkItemMetrics], since_: str | float | None = None) -> dict[str, Any]:
    """Counts, means and medians over known values, the unknowns counted beside them, and the delivered rate."""
    items = since(items, since_)
    rows: dict[str, dict[str, Any]] = {}
    for name in METRICS:
        if name == "delivered":
            continue
        values = [float(i.metric(name).value) for i in items if i.metric(name).known]
        rows[name] = {"known": len(values), "unknown": len(items) - len(values),
                      "total": round(sum(values), 6) if values else None,
                      "mean": round(statistics.fmean(values), 6) if values else None,
                      "median": round(statistics.median(values), 6) if values else None}
    delivered = sum(1 for i in items if i.delivered.value is True)
    pending = sum(1 for i in items if not i.delivered.known)
    opened = sum(1 for i in items if i.opened.value is True)
    return {"items": len(items), "since": since_, "opened": opened, "cancelled": sum(1 for i in items if i.cancelled),
            "delivered": {"yes": delivered, "no": sum(1 for i in items if i.delivered.value is False), "unknown": pending},
            "delivered_rate": round(delivered / len(items), 6) if items and not pending else None,
            "delivered_rate_bounds": [round(delivered / len(items), 6), round((delivered + pending) / len(items), 6)]
            if items else None,
            "opened_rate": round(opened / len(items), 6) if items else None,
            "cost_basis": {basis: sum(1 for i in items if i.cost_basis == basis) for basis in COST_BASES},
            "metrics": rows}


# Rendering for the terminal: a table, CSV, and the check CI can run.

COLUMNS = ("thread", "class", "started", "cost", "turns", "hours", "fix", "web", "githits", "opened", "delivered",
           "rejections", "interventions")


def _cell(metric: Metric, money: bool = False) -> str:
    if not metric.known:
        return UNKNOWN
    if isinstance(metric.value, bool):
        return "yes" if metric.value else "no"
    return f"${metric.value:.4f}" if money else str(metric.value)


def table_rows(items: Iterable[WorkItemMetrics]) -> list[list[str]]:
    rows = []
    for i in items:
        rows.append([i.thread[:8], i.act_class or "", (utc(i.started_at) or "")[:16].replace("T", " "),
                     f"{_cell(i.cost, money=True)} ({i.cost_basis}{', ' + i.lane if i.lane else ''})", _cell(i.turns),
                     _cell(i.agent_time),
                     _cell(i.fix_rounds), _cell(i.web_lookups), _cell(i.githits_lookups),
                     f"#{i.pull_request}" if i.opened.value else "no", _cell(i.delivered),
                     _cell(i.review_rejections), _cell(i.human_interventions)])
    return rows


def table(items: Sequence[WorkItemMetrics]) -> str:
    rows = [list(COLUMNS)] + table_rows(items)
    widths = [max(len(row[n]) for row in rows) for n in range(len(COLUMNS))]
    return "\n".join("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows)


def to_csv(items: Iterable[WorkItemMetrics]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["thread", "contract", "act_class", "started_at", "unattended", "cancelled", "pull_request",
                     "cost_basis", "lane", "opened", *METRICS])
    for i in items:
        writer.writerow([i.thread, i.contract or "", i.act_class or "", utc(i.started_at) or "", i.unattended, i.cancelled,
                         i.pull_request or "", i.cost_basis, i.lane or "", i.opened.value,
                         *[UNKNOWN if not i.metric(name).known else i.metric(name).value for name in METRICS]])
    return out.getvalue()


def incomplete(items: Iterable[WorkItemMetrics]) -> list[tuple[str, list[str]]]:
    """Delivered items with an unknown metric: what ``syberlabs metrics --check`` fails on."""
    return [(i.thread, i.unknown()) for i in items if i.delivered.value is True and i.unknown()]


# The facts the host writes for this suite. Their shapes live here so the writer (build) and the reader agree.

def _text(value: object, limit: int, what: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        raise ValueError(f"{what} must be printable text of at most {limit} characters")
    if _SECRET.search(value):
        raise ValueError(f"{what} looks like it contains a credential; leave secrets out of the record")
    return value


def intervention_value(kind: str, by: str, at: str, note: str | None = None, proposal: str | None = None) -> dict[str, Any]:
    """``human_intervention``: ``{kind, by, at, note}`` and, for an act on a proposal, its id."""
    if kind not in INTERVENTION_KINDS:
        raise ValueError("kind must be one of " + ", ".join(INTERVENTION_KINDS))
    if not isinstance(by, str) or not 0 < len(by) <= 254 or not by.isprintable():
        raise ValueError("by must name the acting person")
    found = {"kind": kind, "by": by, "at": at, "note": _text(note, MAX_NOTE, "note")}
    if proposal is not None:
        found["proposal"] = _text(proposal, 64, "proposal")
    return found


def review_value(verdict: str, reviewer: str, revision: str, by: str, at: str, findings_high: int | None = None,
                 url: str | None = None) -> dict[str, Any]:
    """``review``: a verifier's verdict on one revision, ``{verdict, reviewer, revision, findings_high, comment_url, by, at}``."""
    if verdict not in VERDICTS:
        raise ValueError("verdict must be pass or fail")
    if not isinstance(reviewer, str) or not _NAME.match(reviewer):
        raise ValueError("reviewer must be a short name (letters, digits, _ . @ + -)")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z_.-]{0,127}", revision):
        raise ValueError("revision must be a commit or a short revision name")
    if findings_high is not None and _count(findings_high) is None:
        raise ValueError("findings_high must be a count")
    if url is not None and (not isinstance(url, str) or not _URL.match(url)):
        raise ValueError("url must be an https URL")
    return {"verdict": verdict, "reviewer": reviewer, "revision": revision, "findings_high": findings_high,
            "comment_url": url, "by": _text(by, 254, "by"), "at": at}
