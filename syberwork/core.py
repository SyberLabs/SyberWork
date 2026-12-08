"""Immutable contracts, case histories, deterministic admission and effects."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from syberlabs.admission import AdmissionContext, admit, approval_roles, explain, proposal_prefix
from syberlabs.attest_reconcile_map import attest_artifact
from syberlabs.bindings import bind_arguments, next_compiled
from syberlabs.canonical import canonical, digest
from syberlabs.clock import stamp
from syberlabs.contracts import check_case_inputs, prepare_contract
from syberlabs.dsse import CHAIN_HEAD_TYPE, head_payload, verified_payload
from syberlabs.economic import policy_has_economic, receipt_matches, units, validate_policy_budgets
from syberlabs.errors import Rejected
from syberlabs.events import event_digest, verify_events
from syberlabs.evidence import (AmbiguousRecord, acceptance_results, destination_record, record_id,
                                signer_is_effect_actor, simulation_labeled, verified_reconciliation)
from syberlabs.evolution import (AUTOMATION_ROLES, candidate_record, candidate_views, evaluation_record, registered,
                                 search_record)
from syberlabs.jcs import envelope_jcs
from syberlabs import metrics as work_metrics
from syberlabs.planner import HttpPlanner, planning_context
from syberlabs.targets import NoRedirect, credentialed_opener, guard_request, header_value_ok, trusted_origin
from syberlabs.values import at_path
from syberwork.storage import ReservationStore, open_store

__all__ = ["METRIC_KEYS", "Rejected", "Work", "digest"]


def _document(db, table: str, **key: object):
    """The body row of one stored contract, policy, action or source, or ``None``."""
    where = " AND ".join(f"{column}=?" for column in key)
    return db.execute(f"SELECT body FROM {table} WHERE {where}", tuple(key.values())).fetchone()


def _publish(db, table: str, key: dict, doc: dict, refusal: Rejected) -> None:
    """Store an immutable document once under its key; the same key with another body is refused."""
    prior = _document(db, table, **key)
    if prior and prior["body"] != canonical(doc):
        raise refusal
    db.execute(f"INSERT OR IGNORE INTO {table} VALUES ({'?,' * len(key)}?)", (*key.values(), canonical(doc)))


def _cases(db) -> list:
    return db.execute("SELECT * FROM cases ORDER BY created DESC").fetchall()


def _side(db, case_id: str) -> list:
    return db.execute("SELECT seq, jcs, rule FROM event_side WHERE case_id=? ORDER BY seq", (case_id,)).fetchall()

# The cell's own numbers, each counted from the store by ``Work.metric``. The service serves them at
# ``GET /metrics/<key>`` (plus ``uptime_seconds``, which is the process's, not the store's).
METRIC_KEYS = ("cases_open", "cases_total", "proposals_admitted_total", "proposals_denied_total", "effects_pending",
               "effects_settled_applied_total", "effects_settled_not_applied_total", "queue_depth")
# Witness verdicts that mean the log holds a head this history does not have (``Work.witness_status``).
WITNESS_CONFLICTS = ("head_differs", "beyond_history", "chain_broken")


HTTP = credentialed_opener(NoRedirect)


class StatusNotAuthoritative(Exception):
    """A status lookup answered with a 2xx other than 200: 202 Accepted, 203 Non-Authoritative, 206 Partial."""


def _destination_code(exc: BaseException) -> str:
    """Stable code for a destination failure. The exception text is not stored."""
    if isinstance(exc, Rejected):
        return exc.code
    if isinstance(exc, urllib.error.HTTPError):
        return "destination_http"
    if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
        return "destination_unreachable"
    return "destination_error"


WRITE_IDENTITY = ("idempotency_key", "request_digest")
_BLANK = re.compile(r"[ \t\n\r]*")
_LENIENT = json.JSONDecoder(strict=False)


def _object_fields(text: str, index: int) -> tuple[list, int | None]:
    """The fields of the JSON object that opens at ``text[index]``, in order, up to the first one that cannot be read,
    and the index just after the object, or None when a field could not be read or the object does not close.

    Values are read Python's lenient way (``NaN``, control characters in strings, any depth the stack allows).
    """
    fields = []
    index = _BLANK.match(text, index + 1).end()
    if text[index:index + 1] == "}":
        return fields, index + 1
    while True:
        if text[index:index + 1] != '"':
            return fields, None
        try:
            name, index = json.decoder.scanstring(text, index + 1, False)
            index = _BLANK.match(text, index).end()
            if text[index:index + 1] != ":":
                return fields, None
            value, index = _LENIENT.raw_decode(text, _BLANK.match(text, index + 1).end())
        except (ValueError, RecursionError):
            return fields, None
        fields.append((name, value))
        index = _BLANK.match(text, index).end()
        if text[index:index + 1] == "}":
            return fields, index + 1
        if text[index:index + 1] != ",":
            return fields, None
        index = _BLANK.match(text, index + 1).end()


def _leading_records(raw: bytes) -> list:
    """The top-level fields of each JSON object in a body that opens a JSON object, up to the first unreadable field.

    A body the strict parser refuses (a ``NaN``, too deep, cut off at the read limit) still shows what its first
    object names before its first unreadable field. A body that carries further JSON values after that object,
    separated by JSON whitespace or by nothing (concatenated or NDJSON-style records), shows each further object's
    fields the same way; a value that is not an object is passed over, and anything that is not JSON ends the read.
    """
    text = raw.decode(json.detect_encoding(raw), errors="replace")
    index = _BLANK.match(text).end()
    if text[index:index + 1] != "{":
        return []
    records = []
    while index < len(text):
        if text[index:index + 1] == "{":
            fields, index = _object_fields(text, index)
            records.append(fields)
            if index is None:
                break
        else:
            try:
                _, index = _LENIENT.raw_decode(text, index)
            except (ValueError, RecursionError):
                break
        index = _BLANK.match(text, index).end()
    return records


def _acknowledged_other_write(raw: bytes, key: str, request_digest: str) -> str | None:
    """Code for a write acknowledgement whose body names another write, or None.

    A body that names ``idempotency_key`` or ``request_digest`` at its top level must name this write's.
    A body with no single meaning is ambiguous. A body that opens a JSON object but is not strict JSON is
    judged on the identity fields each of its top-level objects names before the first unreadable field; an
    object that names one of them twice is ambiguous. Any other body names nothing.
    """
    try:
        record = destination_record(raw)
    except AmbiguousRecord:
        return "destination_record_ambiguous"
    except ValueError:
        records = [[(name, value) for name, value in fields if name in WRITE_IDENTITY] for fields in _leading_records(raw)]
        if any(len({name for name, _ in named}) < len(named) for named in records):
            return "destination_record_ambiguous"
        named = [field for fields in records for field in fields]
    else:
        if not isinstance(record, dict):
            return None
        named = [(name, record[name]) for name in WRITE_IDENTITY if name in record]
    expected = {"idempotency_key": key, "request_digest": request_digest}
    if any(value != expected[name] for name, value in named):
        return "destination_record_mismatch"
    return None


def _decoded(payload) -> bytes | None:
    try:
        return base64.standard_b64decode(payload) if isinstance(payload, str) else None
    except (ValueError, TypeError):
        return None


def _head_document(payload: bytes | None) -> dict | None:
    """The ``{case_id, count, head}`` a chain-head payload names, or None when it names none."""
    if payload is None:
        return None
    try:
        document = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    return document if isinstance(document, dict) else None


def _linked(events: list) -> bool:
    """True when each event's hash is its own digest and names the one before: the chain a witness signs."""
    try:
        return verify_events(events)
    except (KeyError, TypeError, ValueError):
        return False


class Work:
    def __init__(self, database: str | Path, *, effects: str = "inline", trace=None):
        if effects not in ("inline", "worker"):
            raise Rejected("invalid_runtime", "effects must be inline or worker")
        self.database = str(database)
        self.effects = effects
        self.trace = trace
        self._lock = threading.Lock()
        self._witness_lock = threading.Lock()
        self._db = open_store(database)

    def close(self) -> None:
        self._db.close()

    def __del__(self):
        try:
            self._db.close()
        except Exception:
            pass

    def _emit(self, name: str, **fields) -> None:
        if self.trace is not None:
            self.trace.record(name, **fields)

    @contextmanager
    def tx(self):
        """One connection for the life of this Work. Callers must not nest tx()."""
        with self._lock:
            self._db.begin()
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def install_contract(self, doc: dict) -> None:
        doc = prepare_contract(doc)
        with self.tx() as db:
            _publish(db, "contracts", {"id": doc["id"], "version": doc["version"]}, doc,
                     Rejected("immutable_contract", "publish a new version"))

    def artifacts(self, contract_id: str, version: int) -> dict:
        with self.tx() as db:
            contract = self._contract(db, contract_id, version)
            return {"contract": [contract_id, version], "path": contract["compiled_path"],
                    "input_form": contract["inputs"], "acceptance_queries": contract["acceptance"],
                    "action_gates": {name: {"required_facts": rule.get("required_facts", []),
                                            "arguments": rule.get("arguments", {}),
                                            "requires_effect": rule.get("requires_effect"),
                                            "approval_role": rule.get("approval_role")}
                                     for name, rule in contract["actions"].items()},
                    "note": "All artifacts were derived from the immutable stored contract; global policy remains independent"}

    def install_policy(self, doc: dict) -> None:
        if not isinstance(doc.get("version"), int) or not isinstance(doc.get("actions"), dict):
            raise Rejected("invalid_policy", "version and actions required")
        with self.tx() as db:
            current = db.execute("SELECT max(version) AS v FROM policies").fetchone()["v"]
            prior = _document(db, "policies", version=doc["version"])
            if prior and prior["body"] != canonical(doc):
                raise Rejected("immutable_policy", "publish a new version")
            if current is not None and doc["version"] < current and not prior:
                raise Rejected("policy_version", "new policy version must advance")
            if not prior and policy_has_economic(doc):
                prior_docs = [json.loads(row["body"]) for row in db.execute("SELECT body FROM policies")]
                validate_policy_budgets(doc, prior_docs)
            db.execute("INSERT OR IGNORE INTO policies VALUES (?,?)", (doc["version"], canonical(doc)))

    def install_action(self, name: str, doc: dict) -> None:
        if doc.get("kind") not in ("local", "http", "economic_http"):
            raise Rejected("invalid_action", "action kind must be local, http or economic_http")
        if doc["kind"] in ("http", "economic_http"):
            origin = trusted_origin(doc.get("url", ""))
            # A definition names credential variables and never holds a secret (``registry``). A query string
            # is where a secret would ride, so neither the write URL nor the status URL may carry one.
            if urlsplit(doc["url"]).query or "?" in doc["url"] or any(c in doc["url"] for c in "{}"):
                raise Rejected("invalid_action", "action URL takes no query string or template")
            allowed_methods = ("POST",) if doc["kind"] == "economic_http" else ("POST", "PUT", "PATCH")
            if doc.get("method", "POST") not in allowed_methods:
                raise Rejected("invalid_action", "HTTP method must write")
        if doc["kind"] == "economic_http":
            if (not isinstance(doc.get("asset"), str) or not doc["asset"] or
                    not isinstance(doc.get("rail"), str) or not doc["rail"] or
                    not isinstance(doc.get("counterparty"), str) or not doc["counterparty"] or
                    doc.get("operation") not in ("purchase_capability", "transfer") or
                    not doc.get("status_url") or
                    (origin[0] == "https" and not doc.get("auth_env"))):
                raise Rejected("invalid_action", "economic adapter needs asset, rail, counterparty, credential and status lookup")
        status_url = doc.get("status_url")
        if status_url is not None:
            if (doc["kind"] not in ("http", "economic_http") or trusted_origin(status_url) != origin or
                    status_url.count("{key}") != 1 or
                    urlsplit(status_url).path.count("{key}") != 1 or
                    "?" in status_url or
                    any(c in status_url.replace("{key}", "") for c in "{}")):
                raise Rejected("invalid_action", "status lookup needs one path key on the action origin")
        no_write = doc.get("no_write_statuses", [])
        if not isinstance(no_write, list) or any(type(code) is not int or code not in (409, 412, 428) for code in no_write):
            raise Rejected("invalid_action", "no-write statuses must be explicit precondition rejections")
        with self.tx() as db:
            _publish(db, "actions", {"name": name}, doc,
                     Rejected("immutable_action", "action definitions cannot change while cases exist; use a new name"))

    def install_source(self, name: str, doc: dict) -> None:
        url = doc.get("url") if isinstance(doc.get("url"), str) else ""
        try:
            trusted_origin(url)
            trusted = True
        except Rejected:
            trusted = False
        # The record key is substituted into the path only. A ``{key}`` in the host would let the case input
        # choose which host receives the source's bearer token; a query would store a secret in the definition.
        if (doc.get("kind") != "http" or not trusted or url.count("{key}") != 1 or
                urlsplit(url).path.count("{key}") != 1 or "?" in url or
                any(c in url.replace("{key}", "") for c in "{}")):
            raise Rejected("invalid_source", "source needs a fixed HTTPS or local URL with one {key} in its path")
        with self.tx() as db:
            _publish(db, "sources", {"name": name}, doc, Rejected("immutable_source", "publish a new source name"))

    def create_case(self, contract_id: str, version: int, inputs: dict, actor: str) -> str:
        with self.tx() as db:
            contract = self._contract(db, contract_id, version)
            check_case_inputs(contract["inputs"], inputs)
            case_id = str(uuid.uuid4())
            db.execute("INSERT INTO cases VALUES (?,?,?,?,?)", (case_id, contract_id, version, canonical(inputs), time.time()))
            self._append(db, case_id, "case_created", {"actor": actor, "inputs": inputs, "contract": [contract_id, version]})
            return case_id

    @staticmethod
    def _task(history: list[dict], task_id: str) -> dict:
        task = next((event for event in history if event["kind"] == "resolution_requested" and event["body"]["id"] == task_id), None)
        if not task:
            raise Rejected("unknown_resolution", task_id)
        if any(event["kind"] == "resolution_completed" and event["body"]["task_id"] == task_id for event in history):
            raise Rejected("resolution_complete", "this task is already closed")
        return task

    def request_resolution(self, case_id: str, key: str, actor: str, roles: list[str]) -> dict:
        if "operator" not in roles:
            raise Rejected("resolution_denied", "operator role required to request clarification")
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            spec = contract.get("resolutions", {}).get(key)
            if not spec:
                raise Rejected("unknown_resolution", key)
            history = self._events(db, case_id)
            if any(e["kind"] == "case_cancelled" for e in history):
                raise Rejected("case_cancelled", "case is closed")
            if any(e["kind"] == "resolution_requested" and e["body"]["key"] == key for e in history):
                raise Rejected("resolution_exists", "a task for this decision already exists")

            def latest(descriptor):
                event = next((e for e in reversed(history) if e["kind"] == "observed" and e["body"]["key"] == descriptor["key"]), None)
                if not event or event["body"]["source"] != descriptor["source"] or not event["body"].get("verified"):
                    raise Rejected("resolution_evidence_missing", descriptor["key"])
                return event

            trigger, choices = latest(spec["trigger"]), latest(spec["choices"])
            record_key = json.loads(row["inputs"])[spec["record_key_input"]]
            if any(at_path(event["body"]["value"], spec[field]["identity_path"]) != record_key
                   for event, field in ((trigger, "trigger"), (choices, "choices"))):
                raise Rejected("resolution_evidence_mismatch", "trigger and choices must belong to the case input")
            if at_path(trigger["body"]["value"], spec["trigger"]["missing_path"]) is not None:
                raise Rejected("resolution_unnecessary", "the authoritative source already has a decision")
            candidates = at_path(choices["body"]["value"], spec["choices"]["list_path"])
            if (not isinstance(candidates, list) or not candidates or
                    any(not isinstance(c, str) or not c for c in candidates) or len(set(candidates)) != len(candidates)):
                raise Rejected("resolution_evidence_missing", "choices must be distinct source-backed identifiers")
            now = time.time()
            return self._append(db, case_id, "resolution_requested", {
                "id": str(uuid.uuid4()), "key": key, "actor": actor, "owner_role": spec["owner_role"],
                "escalate_role": spec["escalate_role"], "due_at": now + spec["due_seconds"],
                "choices": candidates, "record_key": record_key,
                "trigger_version": trigger["body"]["version"], "trigger_hash": trigger["hash"],
                "choices_version": choices["body"]["version"], "choices_hash": choices["hash"],
            })

    def resolve_resolution(self, case_id: str, task_id: str, actor: str, roles: list[str]) -> dict:
        with self.tx() as db:
            row = self._case(db, case_id)
            history = self._events(db, case_id)
            task = self._task(history, task_id)["body"]
            if any(e["kind"] == "case_cancelled" for e in history):
                raise Rejected("case_cancelled", "case is closed")
            if task["owner_role"] not in roles:
                raise Rejected("resolution_denied", "assigned role required")
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            spec = contract["resolutions"][task["key"]]
        try:
            result = self.refresh_fact(case_id, spec["result"]["source"], spec["result"]["key"],
                                       task["record_key"], actor, roles)
            confirmation = None
            if "confirmation" in spec:
                check = spec["confirmation"]
                confirmation = self.refresh_fact(case_id, check["source"], check["key"],
                                                 task["record_key"], actor, roles)
        except Rejected as error:
            if error.code not in ("source_shape", "source_unavailable", "source_unversioned"):
                raise
            with self.tx() as db:
                self._task(self._events(db, case_id), task_id)
                self._append(db, case_id, "resolution_checked", {"task_id": task_id, "status": "pending", "reason": error.code, "actor": actor})
            return {"status": "pending", "reason": error.code}

        with self.tx() as db:
            history = self._events(db, case_id)
            self._task(history, task_id)
            if any(e["kind"] == "case_cancelled" for e in history):
                raise Rejected("case_cancelled", "case is closed")
            selected = at_path(result["body"]["value"], spec["result"]["value_path"])
            identity = at_path(result["body"]["value"], spec["result"]["identity_path"])
            confirmed = (not confirmation or at_path(confirmation["body"]["value"],
                         spec["confirmation"]["value_path"]) == selected)
            if spec["trigger"]["key"] == spec["result"]["key"]:
                changed = result["body"]["version"] != task["trigger_version"]
            else:
                # A different result key is not itself a change. Either the confirmation re-reads the trigger and
                # finds the decision at the path that was empty when the task was requested, or the result's own
                # version moved from the one read before the request. Otherwise the task stays pending.
                trigger, check = spec["trigger"], spec.get("confirmation") or {}
                decided_at_trigger = (confirmation is not None and check.get("key") == trigger["key"]
                                      and check.get("source") == trigger["source"]
                                      and check.get("value_path") == trigger["missing_path"])
                requested_at = next(e["seq"] for e in history if e["kind"] == "resolution_requested"
                                    and e["body"]["id"] == task_id)
                baseline = self._result_baseline([e for e in history if e["seq"] < requested_at], spec)
                changed = decided_at_trigger or (baseline is not None
                                                 and result["body"]["version"] != baseline["body"]["version"])
            if (selected not in task["choices"] or identity != task["record_key"] or
                    not changed or not confirmed):
                self._append(db, case_id, "resolution_checked", {
                    "task_id": task_id, "status": "pending", "reason": "source_decision_unverified", "actor": actor,
                    "observation_hash": result["hash"],
                })
                return {"status": "pending", "reason": "source_decision_unverified"}
            event = self._append(db, case_id, "resolution_completed", {
                "task_id": task_id, "key": task["key"], "choice": selected, "actor": actor,
                "source": spec["result"]["source"], "version": result["body"]["version"],
                "observation_hash": result["hash"],
                "confirmation_hash": confirmation["hash"] if confirmation else None,
            })
            return {"status": "completed", "choice": selected, "event": event}

    @staticmethod
    def _result_baseline(history: list, spec: dict) -> dict | None:
        """The newest verified observation of a resolution's result key from its result source, if any."""
        result = spec["result"]
        return next((e for e in reversed(history) if e["kind"] == "observed" and e["body"]["key"] == result["key"]
                     and e["body"]["source"] == result["source"] and e["body"].get("verified")), None)

    def escalate_resolution(self, case_id: str, task_id: str, actor: str, roles: list[str]) -> dict:
        with self.tx() as db:
            history = self._events(db, case_id)
            task = self._task(history, task_id)["body"]
            if any(e["kind"] == "case_cancelled" for e in history):
                raise Rejected("case_cancelled", "case is closed")
            if task["escalate_role"] not in roles or time.time() < task["due_at"]:
                raise Rejected("resolution_escalation_denied", "escalation role and elapsed deadline required")
            if any(e["kind"] == "resolution_escalated" and e["body"]["task_id"] == task_id for e in history):
                raise Rejected("resolution_escalation_denied", "already escalated")
            return self._append(db, case_id, "resolution_escalated", {"task_id": task_id, "actor": actor, "role": task["escalate_role"]})

    def cancel_case(self, case_id: str, reason: str, actor: str, roles: list[str]) -> dict:
        if not isinstance(reason, str) or not reason.strip():
            raise Rejected("cancellation_denied", "reason required")
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            if contract.get("cancel_role", "manager") not in roles:
                raise Rejected("cancellation_denied", "authorized cancellation role required")
            history = self._events(db, case_id)
            if any(e["kind"] == "case_cancelled" for e in history):
                raise Rejected("case_cancelled", "case is already closed")
            rejected = {e["body"]["proposal_id"] for e in history if e["kind"] == "effect_rejected"}
            for event in history:
                if event["kind"] != "effect_started" or event["body"]["proposal_id"] in rejected:
                    continue
                action = _document(db, "actions", name=event["body"]["action"])
                if action and json.loads(action["body"])["kind"] in ("http", "economic_http"):
                    raise Rejected("cancellation_denied", "an external effect was claimed; verify its outcome first")
            return self._append(db, case_id, "case_cancelled", {"actor": actor, "role": contract.get("cancel_role", "manager"), "reason": reason.strip()})

    # Candidates. The caller is a search host (role "search" or "operator"); evidence comes
    # only from a separate "evaluator" credential that holds no automation role and did not
    # register the candidate. Validation is shared with syberlabs.Session.

    def _open_evolution(self, db, case_id):
        row = self._case(db, case_id)
        contract = self._contract(db, row["contract_id"], row["contract_version"])
        history = self._events(db, case_id)
        if any(e["kind"] == "case_cancelled" for e in history):
            raise Rejected("case_cancelled", "case is closed")
        return contract, history

    def record_candidate(self, case_id: str, candidate: dict, actor: str, roles: list[str]) -> dict:
        if not {"search", "operator"}.intersection(roles):
            raise Rejected("candidate_denied", "search or operator role required to register a candidate")
        with self.tx() as db:
            contract, history = self._open_evolution(db, case_id)
            return self._append(db, case_id, "candidate_registered", candidate_record(contract, history, candidate, actor))

    def _require_evaluator(self, roles: list[str]) -> None:
        if "evaluator" not in roles or AUTOMATION_ROLES.intersection(roles):
            raise Rejected("evaluation_denied", "an evaluator credential without model, compiled, or search roles is required")

    def _record_evaluation(self, db, case_id: str, evaluation: dict, actor: str, roles: list[str]) -> dict:
        """Append one evaluation on an open transaction. The caller commits."""
        self._require_evaluator(roles)
        contract, history = self._open_evolution(db, case_id)
        body = evaluation_record(contract, history, evaluation, actor)
        if registered(history, body["candidate"])["actor"] == actor:
            raise Rejected("evaluation_denied", "the actor that registered a candidate cannot evaluate it")
        return self._append(db, case_id, "candidate_evaluated", body)

    def record_evaluation(self, case_id: str, evaluation: dict, actor: str, roles: list[str]) -> dict:
        with self.tx() as db:
            return self._record_evaluation(db, case_id, evaluation, actor, roles)

    def record_search(self, case_id: str, phase: str, body: dict, actor: str, roles: list[str]) -> dict:
        if not {"search", "operator"}.intersection(roles):
            raise Rejected("candidate_denied", "search or operator role required to record a search")
        with self.tx() as db:
            contract, history = self._open_evolution(db, case_id)
            return self._append(db, case_id, "search_" + phase, search_record(contract, history, phase, body, actor))

    def candidates(self, case_id: str) -> list[dict]:
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            return candidate_views(contract, self._events(db, case_id), time.time())

    def observe(self, case_id: str, key: str, value: Any, source: str, version: str, actor: str, verified: bool = False) -> dict:
        if not all((key, source, version)):
            raise Rejected("invalid_observation", "key, source and source version are required")
        with self.tx() as db:
            self._case(db, case_id)
            return self._append(db, case_id, "observed", {"key": key, "value": value, "source": source, "version": version, "actor": actor, "verified": verified})

    @staticmethod
    def _attestable(contract: dict, key: str, source: str) -> bool:
        """Whether a manual, unverified attestation of ``key`` from ``source`` may enter this contract's case.

        Admission (``facts.required``, ``resolution.current``) and argument binding read the newest observation
        of a key. An unverified attestation of a key the contract relies on would shadow the verified fact, so
        a case could be stalled, or its compiled arguments chosen, by anyone holding any attesting source. A key
        the contract names (a required fact, an argument binding, a fact acceptance clause, a resolution's evidence)
        is attestable only where a required fact names this very source and does not ask for verification. A key the contract never
        reads stays attestable, as before: it is recorded unverified and decides nothing.
        """
        named, allowed = set(), False
        for action in (contract.get("actions") or {}).values():
            if not isinstance(action, dict):
                continue
            for requirement in action.get("required_facts") or []:
                if isinstance(requirement, dict) and requirement.get("key") == key:
                    named.add(key)
                    if requirement.get("source") == source and not requirement.get("verified"):
                        allowed = True
            bindings = action.get("arguments") or {}
            if isinstance(bindings, dict):
                for binding in bindings.values():
                    if (isinstance(binding, str) and
                            binding.removeprefix("version:").removeprefix("fact:").split(".")[0] == key):
                        named.add(key)
        for clause in contract.get("acceptance") or []:
            if isinstance(clause, dict) and clause.get("kind") == "fact" and clause.get("key") == key:
                named.add(key)   # acceptance reads the newest observation of this key
        for resolution in (contract.get("resolutions") or {}).values():
            if isinstance(resolution, dict) and any(
                    isinstance(part, dict) and part.get("key") == key for part in resolution.values()):
                return False
        return allowed or key not in named

    def attest(self, case_id: str, key: str, value: Any, source: str, version: str, actor: str) -> dict:
        """Record a person's or service's unverified attestation (``POST /api/cases/{id}/facts``).

        Refused for a key the case's contract relies on unless that contract accepts this source's unverified
        word for it (``_attestable``). ``refresh_fact`` is the route for a verified fact.
        """
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
        if not isinstance(key, str) or not self._attestable(contract, key, source):
            raise Rejected("attestation_denied", "this contract reads that key only from its configured source")
        return self.observe(case_id, key, value, source, version, actor)

    def refresh_fact(self, case_id: str, source: str, key: str, record_key: str, actor: str, roles: list[str]) -> dict:
        with self.tx() as db:
            self._case(db, case_id)
            row = _document(db, "sources", name=source)
            if not row:
                raise Rejected("unknown_source", source)
            config = json.loads(row["body"])
        if not set(config.get("roles", ["operator"])).intersection(roles):
            raise Rejected("source_denied", "actor lacks source read role")
        if not record_key or len(record_key) > 200:
            raise Rejected("invalid_record_key", "record key required, maximum 200 characters")
        import os
        headers = {"Accept": "application/json"}
        if config.get("auth_env"):
            token = os.getenv(config["auth_env"])
            if not token:
                raise Rejected("missing_credential", "source credential unavailable")
            headers["Authorization"] = "Bearer " + token
        target = config["url"].replace("{key}", quote(record_key, safe=""))
        try:
            guard_request(target)
        except urllib.error.URLError:   # the guard could not resolve the host; no request was made
            raise Rejected("source_unavailable", "destination_unreachable") from None
        request = urllib.request.Request(target, headers=headers)
        try:
            with HTTP.open(request, timeout=min(30, config.get("timeout_seconds", 10))) as response:
                raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise Rejected("source_size", "source response exceeds 1 MB")
                document = json.loads(raw)
                version = response.headers.get("ETag") or response.headers.get("X-Record-Version")
        except urllib.error.HTTPError:
            raise Rejected("source_unavailable", "destination_http") from None
        except urllib.error.URLError:
            raise Rejected("source_unavailable", "destination_unreachable") from None
        except json.JSONDecodeError:
            raise Rejected("source_unavailable", "destination_error") from None
        if not version:
            raise Rejected("source_unversioned", "source must return ETag or X-Record-Version")
        value = document
        for field in config.get("value_path", []):
            if not isinstance(value, dict) or field not in value:
                raise Rejected("source_shape", "configured value path absent")
            value = value[field]
        return self.observe(case_id, key, value, source, version, actor, verified=True)

    def propose(self, case_id: str, action: str, args: dict, actor: str, roles: list[str], origin: str = "human") -> dict:
        if origin not in ("human", "model", "compiled"):
            raise Rejected("invalid_origin", "origin must be human, model or compiled")
        if origin != "human" and origin not in roles:
            raise Rejected("origin_denied", "the actor cannot claim this proposer origin")
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            policy = self._policy(db)
            history = self._events(db, case_id)
            proposal_id = str(uuid.uuid4())
            proposal = {"id": proposal_id, "action": action, "args": args, "actor": actor, "roles": roles, "origin": origin}
            self._append(db, case_id, "proposed", proposal)
            full = self._decision(contract, policy, history, proposal, time.time(), db)
            result = {"status": full["status"], "reason": full["reason"]}
            self._append(db, case_id, "decision", {"proposal_id": proposal_id, "policy_version": policy["version"], **result}, rule=full["rule"])
            self._emit("admission", case_id=case_id, proposal_id=proposal_id, status=result["status"], reason=result["reason"], rule=full["rule"])
            return {"proposal": proposal, "decision": result}

    def compiled_propose(self, case_id: str, actor: str, roles: list[str]) -> dict:
        if "compiled" not in roles:
            raise Rejected("origin_denied", "compiled proposer credential required")
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            history = self._events(db, case_id)
            action = next_compiled(contract, history)
            if not action:
                raise Rejected("path_complete", "no remaining compiled step")
            args = bind_arguments(contract, history, action)
        return self.propose(case_id, action, args, actor, roles, origin="compiled")

    def model_propose(self, case_id: str, actor: str, roles: list[str], *, planner=None) -> dict:
        """Ask a planner for JSON; all output still passes through admission."""
        if "model" not in roles:
            raise Rejected("origin_denied", "model proposer credential required")
        if planner is None:
            planner = HttpPlanner()
        if isinstance(planner, HttpPlanner):
            planner.ensure_configured()
        case = self.inspect(case_id)
        suggestion = planner.propose(planning_context(case["contract"], case["acceptance"]))
        if not isinstance(suggestion, dict) or not isinstance(suggestion.get("action"), str) or not isinstance(suggestion.get("args"), dict):
            raise Rejected("planner_shape", "planner must return {action, args}")
        return self.propose(case_id, suggestion["action"], suggestion["args"], actor, roles, origin="model")

    def approve(self, case_id: str, proposal_id: str, actor: str, roles: list[str]) -> dict:
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            policy = self._policy(db)
            history = self._events(db, case_id)
            proposal = self._proposal(history, proposal_id)
            required_roles = self._approval_roles(contract, policy, proposal["action"])
            selected_role = next((r for r in required_roles if r in roles and not any(e["kind"] == "approved" and e["body"]["proposal_id"] == proposal_id and e["body"]["role"] == r for e in history)), None)
            if not selected_role or actor == proposal["actor"]:
                raise Rejected("approval_denied", "independent authorized approver required")
            result = self._append(db, case_id, "approved", {"proposal_id": proposal_id, "actor": actor, "role": selected_role, "args_hash": digest(proposal["args"])})
            return result

    def commit(self, case_id: str, proposal_id: str, actor: str) -> dict:
        # Claim one effect atomically. External I/O is performed only after the claim is durable.
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            policy = self._policy(db)
            history = self._events(db, case_id)
            proposal = self._proposal(history, proposal_id)
            if actor != proposal["actor"]:
                raise Rejected("actor_mismatch", "only the original proposer may commit")
            if any(e["kind"] in ("effect_started", "effect_succeeded", "effect_unknown", "effect_rejected") and e["body"]["proposal_id"] == proposal_id for e in history):
                raise Rejected("effect_claimed", "already started; inspect or reconcile")
            full = self._decision(contract, policy, history, proposal, time.time(), db)
            decision = {"status": full["status"], "reason": full["reason"]}
            if decision["status"] != "allowed":
                self._append(db, case_id, "decision", {"proposal_id": proposal_id, "policy_version": policy["version"], "phase": "commit", **decision}, rule=full["rule"])
                return {"decision": decision}
            action = json.loads(_document(db, "actions", name=proposal["action"])["body"])
            version_arg = action.get("version_arg")
            if (action["kind"] != "local" and version_arg in proposal["args"]
                    and not header_value_ok(str(proposal["args"][version_arg]))):
                # Sent as If-Match. Refused before the claim, so no effect is started for a value that cannot be sent.
                raise Rejected("invalid_argument", f"{version_arg} is not a valid header value")
            extra = {}
            if action["kind"] == "economic_http":
                rule = policy["actions"][proposal["action"]]["economic"]
                amount = units(proposal["args"]["amount_units"])
                ReservationStore(db).reserve(proposal_id, case_id, rule["budget_id"], action["asset"], amount)
                extra = {"policy_snapshot": digest(policy),
                         "evidence_snapshot": digest(proposal["args"]["evidence"]),
                         "intent_snapshot": digest(proposal["args"]),
                         "budget_id": rule["budget_id"]}
            claim = self._append(db, case_id, "effect_started", {"proposal_id": proposal_id, "action": proposal["action"], "actor": actor, "policy_version": policy["version"], "idempotency_key": proposal_id, **extra})
            self._emit("effect_claim", case_id=case_id, proposal_id=proposal_id, mode=self.effects)
            if self.effects == "worker":
                db.execute(
                    "INSERT INTO effect_obligations (proposal_id, case_id, state, lease_until, attempts) VALUES (?,?,?,?,?)",
                    (proposal_id, case_id, "queued", None, 0),
                )
                return {"status": "queued", "proposal_id": proposal_id, "event": claim}
        return self.finish_claimed(case_id, proposal_id, proposal, action, claim)

    def finish_claimed(self, case_id: str, proposal_id: str, proposal: dict, action: dict, claim: dict) -> dict:
        """Run a claimed effect and settle it. The claim is already durable."""
        try:
            self._emit("effect_invocation", case_id=case_id, proposal_id=proposal_id, action=proposal["action"])
            output = self._execute(action, proposal["args"], proposal_id)
        except urllib.error.HTTPError as exc:
            if exc.code in action.get("no_write_statuses", []):
                with self.tx() as db:
                    settled = self._verified(db, case_id, proposal_id)
                    if settled:
                        self._close_obligation(db, proposal_id, "settled")
                        return {"status": "succeeded", "event": settled}
                    if action["kind"] == "economic_http":
                        ReservationStore(db).set_state(proposal_id, "released")
                    event = self._append(db, case_id, "effect_rejected", {
                        "proposal_id": proposal_id, "action": proposal["action"],
                        "status": exc.code, "claim_hash": claim["hash"],
                    })
                    self._close_obligation(db, proposal_id, "rejected")
                self._emit("effect_settlement", case_id=case_id, proposal_id=proposal_id, status="rejected")
                return {"status": "rejected", "event": event}
            return self._unknown_effect(case_id, proposal_id, proposal, exc)
        except Exception as exc:
            return self._unknown_effect(case_id, proposal_id, proposal, exc)
        with self.tx() as db:
            settled = self._verified(db, case_id, proposal_id)
            if settled:
                self._close_obligation(db, proposal_id, "settled")
                return {"status": "succeeded", "event": settled}
            if action["kind"] == "economic_http":
                ReservationStore(db).set_state(proposal_id, "settled")
            result = self._append(db, case_id, "effect_succeeded", {"proposal_id": proposal_id, "action": proposal["action"], "output": output, "claim_hash": claim["hash"]})
            self._close_obligation(db, proposal_id, "settled")
        self._emit("effect_settlement", case_id=case_id, proposal_id=proposal_id, status="succeeded")
        return {"status": "succeeded", "event": result}

    def _unknown_effect(self, case_id: str, proposal_id: str, proposal: dict, exc: BaseException) -> dict:
        with self.tx() as db:
            settled = self._verified(db, case_id, proposal_id)
            if settled:
                self._close_obligation(db, proposal_id, "settled")
                return {"status": "succeeded", "event": settled}
            self._append(db, case_id, "effect_unknown", {"proposal_id": proposal_id, "action": proposal["action"], "error": _destination_code(exc)})
            self._close_obligation(db, proposal_id, "unknown")
        self._emit("effect_unknown", case_id=case_id, proposal_id=proposal_id, error=_destination_code(exc))
        self._emit("effect_settlement", case_id=case_id, proposal_id=proposal_id, status="unknown")
        return {"status": "unknown", "proposal_id": proposal_id, "detail": "Check destination before reconciliation; execution might have succeeded"}

    def lease_obligation(self, *, now: float | None = None) -> dict | None:
        """Take one queued obligation, or report a lease that expired during execution."""
        now = time.time() if now is None else now
        with self.tx() as db:
            row = db.execute(
                "SELECT proposal_id, case_id, state FROM effect_obligations "
                "WHERE state='queued' OR (state IN ('leased', 'recovering') AND lease_until IS NOT NULL AND lease_until <= ?) "
                "ORDER BY proposal_id LIMIT 1",
                (now,),
            ).fetchone()
            if not row:
                return None
            if row["state"] in ("leased", "recovering"):
                # Compare-and-swap the expired lease, so only one worker recovers it. The recovery holds a lease
                # of its own, so a worker that dies while recovering leaves the obligation to the next one.
                taken = db.execute(
                    "UPDATE effect_obligations SET state='recovering', lease_until=? "
                    "WHERE proposal_id=? AND state=? AND lease_until IS NOT NULL AND lease_until <= ?",
                    (now + 30, row["proposal_id"], row["state"], now),
                )
                if getattr(taken, "rowcount", 1) != 1:
                    return None
                return {"state": "interrupted", "case_id": row["case_id"], "proposal_id": row["proposal_id"]}
            db.execute(
                "UPDATE effect_obligations SET state='leased', lease_until=?, attempts=attempts+1 "
                "WHERE proposal_id=? AND state='queued'",
                (now + 30, row["proposal_id"]),
            )
            history = self._events(db, row["case_id"])
            proposal = self._proposal(history, row["proposal_id"])
            action = json.loads(_document(db, "actions", name=proposal["action"])["body"])
            claim = next(event for event in history if event["kind"] == "effect_started" and event["body"]["proposal_id"] == row["proposal_id"])
            return {
                "state": "leased",
                "case_id": row["case_id"],
                "proposal_id": row["proposal_id"],
                "proposal": proposal,
                "action": action,
                "claim": claim,
            }

    def settle_interrupted(self, job: dict) -> dict:
        """A worker died during the destination call. The outcome stays unknown."""
        case_id, proposal_id = job["case_id"], job["proposal_id"]
        with self.tx() as db:
            history = self._events(db, case_id)
            terminal = next((event for event in reversed(history)
                             if event["kind"] in ("effect_succeeded", "effect_rejected", "effect_unknown")
                             and event["body"]["proposal_id"] == proposal_id), None)
            reconciled = any(verified_reconciliation(event) and event["body"]["proposal_id"] == proposal_id
                             for event in history)
            if terminal is not None or reconciled:
                # Report the outcome already stored. An unknown effect stays unknown (still pending, budget held).
                outcome = "succeeded" if reconciled else {"effect_succeeded": "succeeded", "effect_rejected": "rejected",
                                                          "effect_unknown": "unknown"}[terminal["kind"]]
                self._close_obligation(db, proposal_id, {"succeeded": "settled"}.get(outcome, outcome))
                return {"status": outcome, "proposal_id": proposal_id}
            action = next(event["body"]["action"] for event in history if event["kind"] == "effect_started" and event["body"]["proposal_id"] == proposal_id)
            self._append(db, case_id, "effect_unknown", {"proposal_id": proposal_id, "action": action, "error": "worker_interrupted"})
            self._close_obligation(db, proposal_id, "unknown")
        self._emit("effect_unknown", case_id=case_id, proposal_id=proposal_id, error="worker_interrupted")
        self._emit("effect_settlement", case_id=case_id, proposal_id=proposal_id, status="unknown")
        return {"status": "unknown", "proposal_id": proposal_id, "detail": "worker interrupted during the destination call"}

    @staticmethod
    def _close_obligation(db, proposal_id: str, state: str) -> None:
        db.execute(
            "UPDATE effect_obligations SET state=?, lease_until=NULL WHERE proposal_id=?",
            (state, proposal_id),
        )

    def reconcile(self, case_id: str, proposal_id: str, actor: str, roles: list[str], *, success=None, evidence=None) -> dict:
        """Check the installed destination's authoritative status; caller supplies no outcome."""
        if success is not None or evidence is not None:
            raise Rejected("manual_reconciliation_disabled", "the destination must report the outcome")
        if "manager" not in roles:
            raise Rejected("reconciliation_denied", "manager role required")
        with self.tx() as db:
            history = self._events(db, case_id)
            proposal = self._proposal(history, proposal_id)
            if not any(e["kind"] in ("effect_started", "effect_unknown") and e["body"]["proposal_id"] == proposal_id for e in history) or any(
                    e["kind"] in ("effect_succeeded", "effect_rejected") and e["body"]["proposal_id"] == proposal_id for e in history):
                raise Rejected("reconciliation_denied", "no unresolved effect")
            if any(verified_reconciliation(e) and e["body"]["proposal_id"] == proposal_id for e in history):
                raise Rejected("reconciliation_denied", "already reconciled")
            config = json.loads(_document(db, "actions", name=proposal["action"])["body"])
            status_url = config.get("status_url")
            if not status_url:
                raise Rejected("reconciliation_unavailable", "action has no installed destination status lookup")
        import os
        headers = {"Accept": "application/json"}
        if config.get("auth_env"):
            token = os.getenv(config["auth_env"])
            if not token:
                raise Rejected("missing_credential", "destination status credential unavailable")
            headers["Authorization"] = "Bearer " + token
        target = status_url.replace("{key}", quote(proposal_id, safe=""))
        try:
            guard_request(target)
            unresolved = None
        except urllib.error.URLError as exc:   # the guard could not resolve the host: the lookup is unavailable
            unresolved = exc
        request = urllib.request.Request(target, headers=headers)
        try:
            if unresolved is not None:
                raise unresolved
            with HTTP.open(request, timeout=min(30, config.get("timeout_seconds", 10))) as response:
                if getattr(response, "status", None) != 200:
                    raise StatusNotAuthoritative(getattr(response, "status", None))
                raw = response.read(65537)
                if len(raw) > 65536:
                    raise ValueError("status response exceeds 64 KB")
                record = destination_record(raw)
        except urllib.error.HTTPError as exc:
            status, reason = ("pending", "not_found_not_proof") if exc.code == 404 else ("pending", "status_unavailable")
            record = None
        except AmbiguousRecord:
            status, reason, record = "unverified", "destination_record_ambiguous", None
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
            status, reason, record = "pending", "status_unavailable", None
        except StatusNotAuthoritative:
            status, reason, record = "pending", "status_not_authoritative", None
        else:
            matched = False
            if config.get("kind") == "economic_http":
                matched = receipt_matches(record, proposal_id, proposal["args"], digest(proposal["args"]), config["rail"])
            elif (isinstance(record, dict) and record.get("state") == "committed"
                    and record.get("idempotency_key") == proposal_id
                    and record.get("request_digest") == digest(proposal["args"])
                    and record_id(record.get("external_id"))):
                # A blank ID, or one with an invisible character, names no record (``record_id``).
                matched = True
            # A matching record that is an Attest artifact is an observation, not the destination's record (G6).
            if matched and attest_artifact(record):
                status, reason = "unverified", "attest_artifact_not_proof"
            # A destination that labels its own matching record simulated or sandbox has not reported a live effect.
            elif matched and simulation_labeled(record):
                status, reason = "unverified", "destination_record_simulated"
            elif matched:
                status, reason = "verified", "destination_record_matched"
            else:
                status, reason = "unverified", "destination_record_mismatch"
        with self.tx() as db:
            history = self._events(db, case_id)
            if any(verified_reconciliation(e) and e["body"]["proposal_id"] == proposal_id for e in history):
                raise Rejected("reconciliation_denied", "already reconciled")
            if any(e["kind"] in ("effect_succeeded", "effect_rejected") and
                   e["body"]["proposal_id"] == proposal_id for e in history):
                raise Rejected("reconciliation_denied", "effect resolved during status lookup")
            if status == "verified":
                if config.get("kind") == "economic_http":
                    ReservationStore(db).set_state(proposal_id, "settled", only_reserved=True)
                proof = {"verified": True, "external_id": record["external_id"],
                         "request_digest": record["request_digest"], "response_digest": digest(record),
                         "idempotency_key": proposal_id}
                if config.get("kind") == "economic_http":
                    proof.update({"amount_units": record["amount_units"], "asset": record["asset"],
                                  "counterparty": record["counterparty"], "rail": config["rail"]})
                event = self._append(db, case_id, "reconciled", {
                    "proposal_id": proposal_id, "action": proposal["action"],
                    "success": True, "proof": proof, "actor": actor,
                })
            else:
                event = self._append(db, case_id, "reconciliation_checked", {
                    "proposal_id": proposal_id, "action": proposal["action"],
                    "status": status, "reason": reason, "actor": actor,
                })
            self._emit("reconciliation", case_id=case_id, proposal_id=proposal_id, status=status, reason=reason)
            return {"status": status, "reason": reason, "event": event}

    def signoff(self, case_id: str, actor: str, roles: list[str], role: str) -> dict:
        if role not in roles:
            raise Rejected("signoff_denied", "actor lacks role")
        with self.tx() as db:
            row = self._case(db, case_id)
            history = self._events(db, case_id)
            if any(e["kind"] == "case_cancelled" for e in history):
                raise Rejected("case_cancelled", "case is closed")
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            if signer_is_effect_actor(contract, history, actor, role):
                raise Rejected("signoff_denied", "signer must differ from the effect actor")
            return self._append(db, case_id, "signed", {"actor": actor, "role": role})

    def inspect(self, case_id: str) -> dict:
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            history = self._events(db, case_id)
            clauses = self._acceptance(contract, history)
            cancelled = any(e["kind"] == "case_cancelled" for e in history)
            resolutions = []
            for event in history:
                if event["kind"] != "resolution_requested":
                    continue
                task = event["body"]
                closed = next((e for e in history if e["kind"] == "resolution_completed" and e["body"]["task_id"] == task["id"]), None)
                escalated = any(e["kind"] == "resolution_escalated" and e["body"]["task_id"] == task["id"] for e in history)
                resolutions.append({**task, "status": "completed" if closed else "cancelled" if cancelled else "escalated" if escalated else "overdue" if time.time() >= task["due_at"] else "open",
                                    "choice": closed["body"]["choice"] if closed else None})
            found = {"case": dict(row), "contract": contract, "events": history,
                     "acceptance": clauses, "complete": not cancelled and bool(clauses) and all(v["passed"] for v in clauses),
                     "status": "cancelled" if cancelled else "complete" if bool(clauses) and all(v["passed"] for v in clauses) else "in_progress",
                     "resolutions": resolutions,
                     "next_compiled": None if cancelled else self._next_path(contract, history)}
            if "evolution" in contract:
                found["candidates"] = candidate_views(contract, history, time.time())
            return found

    def list_cases(self) -> list[dict]:
        with self.tx() as db:
            return [dict(row) for row in _cases(db)]

    # Read-only views of the published documents, for the console's studio. Each body is the stored,
    # immutable document; nothing here compiles, installs or changes one.

    def list_contracts(self) -> list[dict]:
        with self.tx() as db:
            rows = db.execute("SELECT id, version, body FROM contracts ORDER BY id, version").fetchall()
        listed = []
        for row in rows:
            body = json.loads(row["body"])
            listed.append({"id": row["id"], "version": row["version"], "title": body.get("title"),
                           "compiled_path": body.get("compiled_path", []), "digest": digest(body)})
        return listed

    def contract(self, contract_id: str, version: int) -> dict:
        with self.tx() as db:
            return self._contract(db, contract_id, version)

    def list_policies(self) -> list[dict]:
        with self.tx() as db:
            rows = db.execute("SELECT version, body FROM policies ORDER BY version").fetchall()
        return [{"version": row["version"], "body": json.loads(row["body"]), "digest": digest(json.loads(row["body"]))}
                for row in rows]

    def registry(self, kind: str) -> dict:
        """Installed action or source definitions by name. They name credential variables, never hold them."""
        with self.tx() as db:
            rows = db.execute("SELECT name, body FROM actions" if kind == "actions" else "SELECT name, body FROM sources")
            return {row["name"]: json.loads(row["body"]) for row in sorted(rows, key=lambda row: row["name"])}

    def metric(self, key: str) -> int:
        """One number about this cell, counted from the store in one transaction. Read only.

        ``cases_open`` counts cases that are neither cancelled nor complete, by the rule ``inspect``
        applies. The proposal counters count recorded ``decision`` events by status (``allowed`` or
        ``denied``; ``needs_approval`` is neither). Every claimed effect is in exactly one of
        ``effects_settled_applied_total`` (``effect_succeeded`` or a verified ``reconciled``),
        ``effects_settled_not_applied_total`` (``effect_rejected``: a no-write refusal or ``not_applied``)
        and ``effects_pending`` (queued, running, or ``effect_unknown`` awaiting reconciliation).
        ``queue_depth`` counts worker obligations that are queued or leased. An unknown key is
        refused with ``unknown_metric``.
        """
        if key not in METRIC_KEYS:
            raise Rejected("unknown_metric", key)
        with self.tx() as db:
            if key == "cases_total":
                return int(db.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"])
            if key == "queue_depth":
                row = db.execute("SELECT COUNT(*) AS n FROM effect_obligations WHERE state IN ('queued', 'leased', 'recovering')").fetchone()
                return int(row["n"])
            if key == "cases_open":
                count = 0
                for row in _cases(db):
                    contract = self._contract(db, row["contract_id"], row["contract_version"])
                    history = self._events(db, row["id"])
                    clauses = self._acceptance(contract, history)
                    cancelled = any(e["kind"] == "case_cancelled" for e in history)
                    complete = bool(clauses) and all(v["passed"] for v in clauses)
                    count += int(not cancelled and not complete)
                return count
            if key in ("proposals_admitted_total", "proposals_denied_total"):
                wanted = "allowed" if key == "proposals_admitted_total" else "denied"
                rows = db.execute("SELECT body FROM events WHERE kind = 'decision'").fetchall()
                return sum(1 for row in rows if json.loads(row["body"]).get("status") == wanted)
            rows = db.execute("SELECT kind, body FROM events WHERE kind IN "
                              "('effect_started', 'effect_succeeded', 'effect_rejected', 'reconciled')").fetchall()
            claimed, applied, not_applied = set(), set(), set()
            for row in rows:
                body = json.loads(row["body"])
                proposal_id = body.get("proposal_id")
                if row["kind"] == "effect_started":
                    claimed.add(proposal_id)
                elif row["kind"] == "effect_succeeded" or verified_reconciliation({"kind": row["kind"], "body": body}):
                    applied.add(proposal_id)
                elif row["kind"] == "effect_rejected":
                    not_applied.add(proposal_id)
            applied &= claimed
            not_applied = (not_applied & claimed) - applied
            if key == "effects_settled_applied_total":
                return len(applied)
            if key == "effects_settled_not_applied_total":
                return len(not_applied)
            return len(claimed - applied - not_applied)

    def work_items(self, case_id: str | None = None) -> dict:
        """Per-work-item metrics (``syberlabs.metrics``, docs/METRICS.md) over every case, or one: read in one
        transaction and folded by the same pure function the terminal uses. ``unknown`` is a value, never zero."""
        with self.tx() as db:
            rows = _cases(db) if case_id is None else [self._case(db, case_id)]
            events, contracts = [], {}
            for row in rows:
                events += self._events(db, row["id"])
                key = (row["contract_id"], row["contract_version"])
                contracts[key] = contracts.get(key) or self._contract(db, *key)
        items = work_metrics.work_items(events, contracts)
        return {"items": [item.to_dict() for item in items], "summary": work_metrics.summary(items)}

    def replay(self, case_id: str, contract_version: int, policy_version: int) -> dict:
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], contract_version)
            policy = self._policy(db, policy_version)
            events = self._events(db, case_id)
            changed = []
            for index, event in enumerate(events):
                if event["kind"] != "proposed":
                    continue
                proposal = event["body"]
                original = next((e["body"] for e in events[index+1:] if e["kind"] == "decision" and e["body"]["proposal_id"] == proposal["id"]), None)
                updated = self._admit(contract, policy, events[:index], proposal, event["at"], db)
                if original and (original["status"], original.get("reason")) != (updated["status"], updated.get("reason")):
                    changed.append({"proposal_id": proposal["id"], "action": proposal["action"], "before": original, "after": updated})
            original_contract = self._contract(db, row["contract_id"], row["contract_version"])
            return {"case_id": case_id, "contract_version": contract_version, "policy_version": policy_version,
                    "changed_decisions": changed, "acceptance_before": self._acceptance(original_contract, events),
                    "acceptance_after": self._acceptance(contract, events),
                    "note": "Counterfactual against captured case events; does not re-read or mutate external systems"}

    def witness_status(self, case_id: str, log) -> dict:
        """What a read-only transparency log says about this case's history. Appends nothing, signs nothing.

        ``log`` is ``TransparencyLog.open_readonly`` under the witness's public key, or None when none is
        configured. Each leaf naming this case is judged against the events as they are now. A signed head
        covers the first ``count`` events, so it stays ``included`` as later events arrive. ``head_differs``
        (event ``count`` has another hash) and ``beyond_history`` (the witness signed more events than the case
        holds) mean this history is not the one that was witnessed, and so does ``chain_broken``: the head
        matches the hash stored on event ``count``, but events #1 to ``count`` no longer hash to it.
        ``bad_signature`` is a leaf the configured key did not sign, ``malformed`` one it signed that is not a
        chain head, and ``not_included`` a matching head the log's newest signed checkpoint does not cover.
        ``witnessed_through`` is the largest ``included`` count above zero, and None while any leaf conflicts.
        """
        with self.tx() as db:
            self._case(db, case_id)
            events = self._events(db, case_id)
        return self._witness_judgement(case_id, events, log)

    @staticmethod
    def _witness_judgement(case_id: str, events: list, log) -> dict:
        """``witness_status`` for events already read: each leaf naming the case, judged against exactly these events."""
        head = {"seq": events[-1]["seq"], "hash": events[-1]["hash"]} if events else None
        if log is None:
            return {"case_id": case_id, "configured": False, "count": len(events), "head": head,
                    "note": "serve has no witness log; set SYBERWORK_WITNESS_LOG and SYBERWORK_WITNESS_PUBLIC to read one"}
        leaves, covered = log.entries()
        linked = {}
        judged = []
        for index, envelope in leaves:
            # The unsigned payload only selects this case's leaves; every verdict is reached under the public key.
            if (_head_document(_decoded(envelope.get("payload"))) or {}).get("case_id") != case_id:
                continue
            payload = verified_payload(envelope, log.public, CHAIN_HEAD_TYPE)
            signed = _head_document(payload)
            count = signed.get("count") if signed else None
            if payload is None:
                verdict, count, signed = "bad_signature", None, None
            elif signed is None or type(count) is not int or count < 0 or not isinstance(signed.get("head"), str):
                verdict, count, signed = "malformed", None, None
            elif count > len(events):
                verdict = "beyond_history"
            elif payload != head_payload(case_id, events[:count]):
                verdict = "head_differs"
            elif not linked.setdefault(count, _linked(events[:count])):
                verdict = "chain_broken"
            else:
                # The checkpoint signs the Merkle root of every leaf read with it, so it covers this one or none.
                verdict = "included" if covered else "not_included"
            judged.append({"index": index, "count": count, "head": signed["head"] if signed else None, "verdict": verdict})
        conflict = any(entry["verdict"] in WITNESS_CONFLICTS for entry in judged)
        through = None if conflict else max((entry["count"] for entry in judged if entry["verdict"] == "included" and entry["count"] > 0), default=None)
        return {"case_id": case_id, "configured": True, "count": len(events), "head": head, "public_key": log.public.hex(),
                "checkpoint": covered, "entries": judged, "witnessed_through": through,
                "note": "Read from the witness's log under its public key. The witness holds the seed; this read appends nothing"}

    def request_witness(self, case_id: str, client, log, actor: str, principal: str | None = None) -> dict:
        """Ask the witness to sign this case's head, judged first against what its log already holds. Writes nothing to the case.

        ``client`` is a ``WitnessClient`` on the witness's loopback port and ``log`` the read-only reader
        ``witness_status`` takes, under the same public key. The events are read once, in one transaction: the log is
        judged against them, ``verify`` is run on them, and exactly they are sent, so no rewrite between the check and
        the send can be signed unchecked. ``witness_conflict``: the log holds a head this history does not have
        (``head_differs``, ``chain_broken``, ``beyond_history``), and the witness, which checks only the links it is
        sent, would sign the changed history beside it. ``already_witnessed``: a covered head already names every event.
        ``invalid_chain``: this server's own ``verify`` fails. ``witness_unavailable``: nothing answered, no answer came
        in time (the witness may still have signed), or the answer was unreadable. Requests are made one at a time, so
        two presses cannot append the same head twice. The log does not record who asked, so each request is counted
        and traced with its actor, principal and outcome.
        """
        with self._witness_lock:
            try:
                with self.tx() as db:
                    self._case(db, case_id)
                    events = self._events(db, case_id)
                    intact = self.chain_ok(db, case_id)
                status = self._witness_judgement(case_id, events, log)
                conflict = next((e for e in status["entries"] if e["verdict"] in WITNESS_CONFLICTS), None)
                if conflict:
                    raise Rejected("witness_conflict", f"log leaf #{conflict['index']} is {conflict['verdict']}: the witness signed a head this history does not have")
                if status["witnessed_through"] == status["count"]:
                    raise Rejected("already_witnessed", f"a signed head in the log already covers #1 to #{status['count']}")
                if not intact:
                    raise Rejected("invalid_chain", "case history does not verify")
                try:
                    envelope = client.submit(events)
                except TimeoutError:
                    raise Rejected("witness_unavailable", "the witness did not answer in time; it may still have signed, so read its log again") from None
                except OSError:
                    raise Rejected("witness_unavailable", "the witness did not answer on its port") from None
                except ValueError:
                    raise Rejected("witness_unavailable", "the witness's answer was unreadable") from None
            except Rejected as error:
                self._emit("witness_request", case_id=case_id, actor=actor, principal=principal, status=error.code)
                raise
        # WitnessClient.submit returned only after the signature matched the events sent and the log's checkpoint covered it.
        signed = _head_document(verified_payload(envelope, client.public, CHAIN_HEAD_TYPE))
        self._emit("witness_request", case_id=case_id, actor=actor, principal=principal, status="signed", count=signed["count"], head=signed["head"])
        return {"case_id": case_id, "count": signed["count"], "head": signed["head"], "envelope": envelope, "written": False,
                "note": "The witness signed this head and appended it to its own log; nothing was written to the case"}

    def chain_ok(self, db, case_id: str) -> bool:
        """Check one case on a connection the caller already holds."""
        events = self._events(db, case_id)
        if not verify_events(events):
            return False
        stored = {row["seq"]: row["jcs"] for row in _side(db, case_id)}
        for event in events:
            digest = stored.get(event["seq"])
            if isinstance(digest, str) and digest != envelope_jcs(event):
                return False
        return True

    def verify_chain(self, case_id: str) -> bool:
        with self.tx() as db:
            return self.chain_ok(db, case_id)

    def verify_history(self, case_id: str, log=None) -> dict:
        """``GET /api/cases/{id}/verify`` and ``syberwork verify``: the hash chain, and the witness's log when one is read.

        The chain alone (``chain``) catches an edit that was not rehashed. Whoever owns the database can rewrite an
        event and rehash every event after it, and the chain still verifies. A head the witness signed is outside the
        database, under a key the database owner does not hold, so with ``log`` (``TransparencyLog.open_readonly``)
        a rewritten, truncated or rehashed history shows as a conflict (``head_differs``, ``beyond_history``,
        ``chain_broken``) and ``valid`` is false. Without a log, or for events after ``witnessed_through``, ``valid``
        is the chain's answer and the note says what it cannot see. Events are read once, in one transaction.
        """
        with self.tx() as db:
            chain = self.chain_ok(db, case_id)
            events = self._events(db, case_id)
        if log is None:
            return {"valid": chain, "chain": chain, "witness": None,
                    "note": "Hash chain only: it does not detect a history rewritten and rehashed by the database owner. "
                            "Read a witness log (SYBERWORK_WITNESS_LOG, SYBERWORK_WITNESS_PUBLIC) to check against signed heads"}
        status = self._witness_judgement(case_id, events, log)
        conflicts = [entry for entry in status["entries"] if entry["verdict"] in WITNESS_CONFLICTS]
        through = status["witnessed_through"]
        note = ("A head the witness signed conflicts with this history: it was changed after signing" if conflicts else
                f"Chain checked, and events #1 to #{through} match a head the witness signed" if through else
                "Chain checked; the witness has signed no head of this case yet, so a rehash would not show")
        return {"valid": chain and not conflicts, "chain": chain,
                "witness": {"witnessed_through": through, "count": status["count"],
                            "conflicts": [{"index": e["index"], "count": e["count"], "verdict": e["verdict"]} for e in conflicts]},
                "note": note}

    def side_channel(self, case_id: str) -> list[dict]:
        """JCS digest and deciding rule id for each new event. Neither is in the event hash.

        Events written before this side table existed have no row.
        """
        with self.tx() as db:
            self._case(db, case_id)
            return [{"seq": row["seq"], "jcs": row["jcs"], "rule": row["rule"]} for row in _side(db, case_id)]

    @staticmethod
    def _execute(action: dict, args: dict, key: str) -> dict:
        if action["kind"] == "local":
            return {"recorded": True, "args": args}
        headers = {"Content-Type": "application/json", "Idempotency-Key": key}
        if "auth_env" in action:
            import os
            token = os.getenv(action["auth_env"])
            if not token:
                raise Rejected("missing_credential", "configured action credential unavailable")
            headers["Authorization"] = f"Bearer {token}"
        if "version_arg" in action and action["version_arg"] in args:
            headers["If-Match"] = str(args[action["version_arg"]])
        if not all(header_value_ok(value) for value in headers.values()):
            raise Rejected("invalid_header", "a request header value has a line break, control character or edge whitespace")
        guard_request(action["url"])
        req = urllib.request.Request(action["url"], data=canonical(args).encode(), headers=headers, method=action.get("method", "POST"))
        with HTTP.open(req, timeout=min(30, action.get("timeout_seconds", 10))) as response:
            # A settlement receipt counts only from a completed write; 202 Accepted and the rest stay unknown.
            if action["kind"] == "economic_http" and response.status not in (200, 201):
                raise ValueError("settlement receipt status is not a completed write")
            # A plain write counts only from 200, 201 or 204. 202 Accepted has not completed, 203 is a proxy's
            # answer, 205-226 are not write completions; each, and a missing status, leaves the effect unknown.
            if action["kind"] == "http" and getattr(response, "status", None) not in (200, 201, 204):
                raise Rejected("destination_not_completed", "write acknowledged without a completion status")
            raw = response.read(32768)
            if action["kind"] == "economic_http":
                record = destination_record(raw)
                if not receipt_matches(record, key, args, digest(args), action["rail"]) or simulation_labeled(record):
                    raise ValueError("settlement receipt does not match the authorized intent")
                return {"settlement": record}
            # A completion that names another idempotency key or request digest acknowledged a different write.
            conflict = _acknowledged_other_write(raw, key, digest(args))
            if conflict:
                raise Rejected(conflict, "write acknowledgement names another write")
            return {"status": response.status, "body": raw.decode("utf-8", errors="replace")}

    @staticmethod
    def _case(db, case_id):
        row = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            raise Rejected("unknown_case", case_id)
        return row

    @staticmethod
    def _contract(db, contract_id, version):
        row = _document(db, "contracts", id=contract_id, version=version)
        if not row:
            raise Rejected("unknown_contract", f"{contract_id}@{version}")
        return json.loads(row["body"])

    @staticmethod
    def _policy(db, version=None):
        row = (_document(db, "policies", version=version) if version is not None
               else db.execute("SELECT body FROM policies ORDER BY version DESC LIMIT 1").fetchone())
        if not row:
            raise Rejected("unknown_policy", "install policy first")
        return json.loads(row["body"])

    @staticmethod
    def _events(db, case_id):
        events = []
        rows = db.execute("SELECT case_id, seq, kind, body, at, previous, hash, at_json FROM events WHERE case_id=? "
                          "ORDER BY seq", (case_id,)).fetchall()
        for row in rows:
            at = json.loads(row["at_json"]) if row["at_json"] is not None else row["at"]
            events.append({
                "case_id": row["case_id"],
                "seq": row["seq"],
                "kind": row["kind"],
                "body": json.loads(row["body"]),
                "at": at,
                "previous": row["previous"],
                "hash": row["hash"],
            })
        return events

    @staticmethod
    def _append(db, case_id, kind, body, *, rule=None):
        previous = db.execute("SELECT seq, hash FROM events WHERE case_id=? ORDER BY seq DESC LIMIT 1",
                              (case_id,)).fetchone()
        event = {"case_id": case_id, "seq": previous["seq"] + 1 if previous else 1, "kind": kind,
                 "body": body, "at": stamp(time.time()), "previous": previous["hash"] if previous else "0" * 64}
        event["hash"] = event_digest(event)
        db.execute("INSERT INTO events (case_id, seq, kind, body, at, previous, hash, at_json) VALUES (?,?,?,?,?,?,?,?)",
                   (case_id, event["seq"], kind, canonical(body), event["at"], event["previous"], event["hash"],
                    json.dumps(event["at"])))
        db.execute("INSERT INTO event_side VALUES (?,?,?,?)",
                   (case_id, event["seq"], envelope_jcs(event), rule if kind == "decision" else None))
        return event

    def _verified(self, db, case_id, proposal_id):
        """A verified reconciliation already recorded for this proposal, if any."""
        return next((e for e in self._events(db, case_id) if verified_reconciliation(e) and
                     e["body"]["proposal_id"] == proposal_id), None)

    @staticmethod
    def _proposal(history, proposal_id):
        for e in history:
            if e["kind"] == "proposed" and e["body"]["id"] == proposal_id:
                return e["body"]
        raise Rejected("unknown_proposal", proposal_id)

    @staticmethod
    def _approval_roles(contract, policy, action):
        return approval_roles(contract, policy, action)

    def explain_admission(self, case_id: str, proposal_id: str, *, when: str = "now") -> dict:
        """Admission for a stored proposal, including the deciding rule.

        ``when="now"`` rechecks the current history. ``when="recorded"`` uses the
        prefix and policy version of the original decision. Neither appends an event.
        """
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            full = self._events(db, case_id)
            proposal = self._proposal(full, proposal_id)
            policy = self._policy(db)
            history = full
            now = time.time()
            if when == "recorded":
                prefix = proposal_prefix(full, proposal_id)
                if prefix is None:
                    raise Rejected("unknown_proposal", proposal_id)
                history, now = prefix
                recorded = next((event["body"] for event in full if event["kind"] == "decision" and event["body"].get("proposal_id") == proposal_id), None)
                if recorded and "policy_version" in recorded:
                    policy = self._policy(db, recorded["policy_version"])
            elif when != "now":
                raise Rejected("invalid_explain", "when must be now or recorded")
            return explain(self._context(contract, policy, history, proposal, now, db))

    def preview_admission(self, case_id: str, action: str, args: Any, actor: str, roles: list[str], origin: str = "human",
                          *, bind: bool = False) -> dict:
        """Admission for a proposal not yet made, with the deciding rule. Appends nothing.

        The origin is checked as ``propose`` checks it, and admission runs on the same history, policy and
        clock ``propose`` would use, with a fresh proposal id. A proposal made at once gets this answer unless
        the case, the policy in force, the clock or another case's reservation moves first; the answer
        reserves nothing. ``bind`` ignores ``args`` and binds them from the contract, as ``compiled_propose`` does;
        otherwise ``args`` is admitted as given, so a value that is not an object meets ``proposal.shape`` as it would
        in ``propose``. Each answer is counted and traced like a decision, though no event records it.
        """
        if origin not in ("human", "model", "compiled"):
            raise Rejected("invalid_origin", "origin must be human, model or compiled")
        if origin != "human" and origin not in roles:
            raise Rejected("origin_denied", "the actor cannot claim this proposer origin")
        with self.tx() as db:
            row = self._case(db, case_id)
            contract = self._contract(db, row["contract_id"], row["contract_version"])
            policy = self._policy(db)
            history = self._events(db, case_id)
            bound = bind
            if bound:
                if action not in contract["actions"]:
                    raise Rejected("action_not_in_contract", "only a contract action has argument bindings")
                args = bind_arguments(contract, history, action)
            proposal = {"id": str(uuid.uuid4()), "action": action, "args": args, "actor": actor, "roles": roles, "origin": origin}
            found = explain(self._context(contract, policy, history, proposal, time.time(), db))
            head = history[-1] if history else None
            self._emit("admission_preview", case_id=case_id, actor=actor, action=action, status=found["status"],
                       reason=found["reason"], rule=found["rule"])
            return {**found, "action": action, "args": args, "bound": bound, "origin": origin,
                    "policy_version": policy["version"], "head": {"seq": head["seq"], "hash": head["hash"]} if head else None}

    def recorded_decision(self, case_id: str, proposal_id: str) -> dict | None:
        """The proposal's first decision as stored, with the rule id written beside it.

        ``rule`` comes from the side channel and is None for a decision written before that table
        existed. None overall when the proposal has no decision. Read only.
        """
        with self.tx() as db:
            self._case(db, case_id)
            history = self._events(db, case_id)
            self._proposal(history, proposal_id)
            decision = next((e for e in history if e["kind"] == "decision" and e["body"].get("proposal_id") == proposal_id), None)
            if decision is None:
                return None
            side = next((row for row in _side(db, case_id) if row["seq"] == decision["seq"]), None)
            return {"seq": decision["seq"], "status": decision["body"]["status"], "reason": decision["body"]["reason"],
                    "phase": decision["body"].get("phase", "propose"), "rule": side["rule"] if side else None}

    def bind_organization(self, organization: str) -> dict:
        """Bind this database to one organization. A second organization is refused."""
        if not isinstance(organization, str) or not organization.strip():
            raise Rejected("invalid_cell", "organization name required")
        name = organization.strip()
        with self.tx() as db:
            prior = db.execute("SELECT organization, cell_version FROM cell WHERE id=1").fetchone()
            if prior and prior["organization"] != name:
                raise Rejected("cell_bound", "this database already belongs to another organization")
            if not prior:
                db.execute("INSERT INTO cell VALUES (1, ?, ?)", (name, "0.1"))
            row = db.execute("SELECT organization, cell_version FROM cell WHERE id=1").fetchone()
        return {"organization": row["organization"], "cell_version": row["cell_version"], "isolation": "cell"}

    def register_principal(self, principal_id: str, kind: str, name: str, organization: str, roles: list[str], *, token: str | None = None, delegation: str | None = None) -> dict:
        """Record who can act in this cell. The token is stored only as a hash."""
        if kind not in ("human", "service", "agent"):
            raise Rejected("invalid_principal", "principal kind must be human, service, or agent")
        if not isinstance(principal_id, str) or not principal_id or not isinstance(name, str) or not name:
            raise Rejected("invalid_principal", "principal id and name are required")
        if not isinstance(roles, list) or any(not isinstance(role, str) for role in roles):
            raise Rejected("invalid_principal", "roles must be a list of strings")
        cell = self.bind_organization(organization)
        token_hash = hashlib.sha256(token.encode()).hexdigest() if token else None
        with self.tx() as db:
            prior = db.execute("SELECT id FROM principals WHERE id=?", (principal_id,)).fetchone()
            if prior:
                raise Rejected("principal_exists", principal_id)
            db.execute(
                "INSERT INTO principals VALUES (?,?,?,?,?,?,?)",
                (principal_id, kind, name, cell["organization"], token_hash, json.dumps(roles), delegation),
            )
        return {"id": principal_id, "kind": kind, "name": name, "organization": cell["organization"], "roles": roles, "delegation": delegation}

    def principal_for_token(self, token: str) -> dict | None:
        if not isinstance(token, str) or not token:
            return None
        hashed = hashlib.sha256(token.encode()).hexdigest()
        with self.tx() as db:
            row = db.execute(
                "SELECT id, kind, name, organization, roles, delegation FROM principals WHERE token_hash=?",
                (hashed,),
            ).fetchone()
        if not row:
            return None
        return {
            "name": row["name"],
            "roles": json.loads(row["roles"]),
            "sources": [],
            "principal_id": row["id"],
            "kind": row["kind"],
            "organization": row["organization"],
            "delegation": row["delegation"],
        }

    def _context(self, contract, policy, history, proposal, now, db):
        configs = {row["name"]: json.loads(row["body"]) for row in db.execute("SELECT name, body FROM actions")}
        installed = set(configs)

        def reserved(budget_id, asset):
            return ReservationStore(db).reserved_total(budget_id, asset)

        return AdmissionContext(contract, policy, history, proposal, now, installed, configs, reserved)

    def _decision(self, contract, policy, history, proposal, now, db):
        return admit(self._context(contract, policy, history, proposal, now, db))

    def _admit(self, contract, policy, history, proposal, now, db):
        decision = self._decision(contract, policy, history, proposal, now, db)
        return {"status": decision["status"], "reason": decision["reason"]}

    @staticmethod
    def _acceptance(contract, history):
        return acceptance_results(contract, history)

    @staticmethod
    def _next_path(contract, history):
        return next_compiled(contract, history)
