"""Local operator API and inspectable browser interface."""

import hashlib
import hmac
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from syberlabs.evolution import AUTOMATION_ROLES
from syberlabs.planner import HttpPlanner

from .builder_http import actor_of, dispatch_get, dispatch_post
from .certificates import not_configured as certificates_not_configured
from .core import Rejected, Work, digest

STATIC = Path(__file__).parent / "static"
# The directory holding syberlabs/ and syberwork/. Explained rule modules are named relative to it.
PACKAGES = Path(__file__).resolve().parents[1]
# The console's files. Anything else under static/ is not served.
ASSETS = {"index.html": "text/html", "app.js": "text/javascript", "model.js": "text/javascript", "style.css": "text/css"}
# Who may read published policy bodies (GET /api/policies). An economic policy carries budget limits, so the
# reader is an administrator or the approver role, and not an automation credential (model, compiled, search).
# There is no separate policy-read role; model.js mirrors this to suggest an identity that can read them.
POLICY_READERS = frozenset({"admin", "manager"})
# Roles that only attest facts (``syberwork init`` gives the inventory and supplier credentials ``observer``).
# A principal holding nothing else may post its own source's observations and read its own profile, but it
# reads no case, contract, certificate or metric: those name every case's inputs, history and amounts.
ATTEST_ONLY_ROLES = frozenset({"observer"})
# The first path segments of the reads ``_case_reader`` guards.
CASE_READS = (("metrics",), ("api", "cases"), ("api", "contracts"), ("api", "certificates"), ("api", "builder"))
# The largest request body read, and how long a POST refused before its body was read may take to send that body.
MAX_BODY = 1024 * 1024
REFUSED_BODY_SECONDS = 5


def _planner_configured() -> bool:
    """Whether SYBERWORK_PLANNER_URL names a usable endpoint. The URL itself is not disclosed."""
    try:
        HttpPlanner().ensure_configured()
        return True
    except Rejected:
        return False


def _policy_reader(roles) -> bool:
    return bool(POLICY_READERS.intersection(roles)) and not AUTOMATION_ROLES.intersection(roles)


def _case_reader(roles) -> bool:
    """Whether a principal may read cases, contracts, certificates and metrics: any role beyond attesting."""
    return isinstance(roles, list) and bool({r for r in roles if isinstance(r, str)} - ATTEST_ONLY_ROLES)


def _source_roles(work: Work) -> dict:
    """Each installed source's read roles, as refresh_fact checks them, and nothing else of its definition.

    install_source does not validate ``roles``; a value that is not a list of names is answered as None, so the
    console says the server decides instead of forecasting from a value refresh_fact would misread.
    """
    found = {}
    for name, doc in work.registry("sources").items():
        roles = doc.get("roles", ["operator"])
        found[name] = {"roles": roles if isinstance(roles, list) and all(isinstance(r, str) for r in roles) else None}
    return found


def _version(text: str) -> int:
    if not text.isdecimal() or len(text) > 9:
        raise Rejected("not_found", "contract version must be a positive integer")
    return int(text)


def _module(module) -> str | None:
    """A rule's module relative to the installed packages, or None when it lies outside them.

    Provenance names the module relative to the working directory, else to the packages, else in
    full (syberlabs/admission.py ``_rule_provenance``). From ``/`` the first form carries this host's
    layout, so the file is found again in the same order and named from the packages only.
    """
    if not isinstance(module, str) or not module:
        return None
    for root in (Path.cwd(), PACKAGES):
        try:
            found = (root / module).resolve()
            if found.is_file():
                return found.relative_to(PACKAGES).as_posix()
        except (OSError, ValueError):
            return None
    return None


def _explanation(work: Work, case_id: str, proposal_id: str, when: str) -> dict:
    """Work.explain_admission for an HTTP reader, plus the decision as recorded. Appends nothing.

    A rule module outside the installed packages (a rule loaded from elsewhere) is withheld rather
    than disclose this host's filesystem layout; the rule and symbol are still answered.
    """
    explained = work.explain_admission(case_id, proposal_id, when=when)
    found = explained.get("provenance") or {}
    module = _module(found.get("module"))
    return {"proposal_id": proposal_id, "when": when, "status": explained["status"], "reason": explained["reason"],
            "rule": explained["rule"], "provenance": {"module": module, "symbol": found.get("symbol"), "line": found.get("line")},
            "recorded": work.recorded_decision(case_id, proposal_id)}


def _preview(work: Work, case_id: str, data: dict, name: str, roles: list) -> dict:
    """Work.preview_admission for an HTTP caller: what proposing would record now. Appends nothing.

    Without an ``args`` key the server binds them from the contract; any value present, null included, is admitted
    as given, as propose would admit it. The rule module is named as the explain route names it.
    """
    previewed = work.preview_admission(case_id, data["action"], data.get("args"), name, roles, data.get("origin", "human"),
                                       bind="args" not in data)
    found = previewed.get("provenance") or {}
    return {**previewed, "provenance": {"module": _module(found.get("module")), "symbol": found.get("symbol"), "line": found.get("line")},
            "written": False, "note": "Admission now for a proposal not yet made; nothing was recorded and nothing is reserved"}


NOT_FOUND = object()   # a read route that does not exist: answered 404 {"error": "not_found"}
INSTALLED = {"installed": True}


def _profile(user: dict[str, Any]) -> dict[str, Any]:
    profile = {"name": user["name"], "roles": user.get("roles", []), "sources": user.get("sources", [])}
    for key in ("principal_id", "kind", "organization", "delegation"):
        if key in user:
            profile[key] = user[key]
    return profile


def _asset(parts: list[str]) -> str | None:
    """The static file a path names, as the ``ASSETS`` key itself, never the requested text."""
    if not parts:
        return "index.html"
    return next((name for name in ASSETS if [name] == parts), None)


def _guards_case_read(parts: list[str]) -> bool:
    return any(tuple(parts[:len(prefix)]) == prefix for prefix in CASE_READS)


def _case_read(work: Work, parts: list[str], witness_log: Any) -> Any:
    """GET /api/cases/{id}[/...]: one case and the views beside it."""
    match parts:
        case ["api", "cases", case_id]:
            return work.inspect(case_id)
        case ["api", "cases", case_id, "candidates"]:
            return work.candidates(case_id)
        case ["api", "cases", case_id, "verify"]:
            # The chain, and the witness's signed heads when serve reads its log (Work.verify_history).
            return work.verify_history(case_id, witness_log)
        case ["api", "cases", case_id, "side"]:
            # Work.side_channel: the JCS digest and deciding rule id stored beside each event. Neither is
            # in the event hash; events written before that table existed have no row.
            return work.side_channel(unquote(case_id))
        case ["api", "cases", case_id, "witness"]:
            # Work.witness_status: each signed chain head the witness's log holds for this case, judged against
            # the events now. Without a configured log the answer says so; nothing is drawn as witnessed.
            return work.witness_status(unquote(case_id), witness_log)
    return NOT_FOUND


def _registry_read(work: Work, parts: list[str], roles: list[str]) -> Any:
    """GET /api/contracts[/...], /api/policies, /api/actions, /api/sources."""
    match parts:
        case ["api", "contracts"]:
            return work.list_contracts()
        case ["api", "contracts", contract_id, version]:
            return work.contract(unquote(contract_id), _version(version))
        case ["api", "contracts", contract_id, version, "artifacts"]:
            return work.artifacts(unquote(contract_id), _version(version))
        case ["api", "policies"]:
            if not _policy_reader(roles):
                raise Rejected("forbidden", "admin or manager role required, without an automation role")
            return work.list_policies()
        case ["api", "sources"] if "admin" not in roles:
            # Anyone else sees only the read roles, so a refusal can name the role it needs.
            return _source_roles(work)
        case ["api", "actions" | "sources"]:
            if "admin" not in roles:
                raise Rejected("forbidden", "admin role required")
            return work.registry(parts[1])
    return NOT_FOUND


@dataclass(frozen=True)
class CaseCall:
    """POST /api/cases/{case_id}/{operation}: who asks, with what body."""

    work: Work
    case_id: str
    data: dict[str, Any]
    actor: str
    roles: list[str]
    user: dict[str, Any]


def _attest(call: CaseCall) -> Any:
    data = call.data
    if data["source"] not in call.user.get("sources", []):
        raise Rejected("source_denied", "actor cannot attest this source")
    return call.work.attest(call.case_id, data["key"], data["value"], data["source"], data["version"], call.actor)


CASE_OPERATIONS: dict[str, Callable[[CaseCall], Any]] = {
    "facts": _attest,
    "refresh": lambda c: c.work.refresh_fact(c.case_id, c.data["source"], c.data["key"], c.data["record_key"],
                                             c.actor, c.roles),
    "resolution-request": lambda c: c.work.request_resolution(c.case_id, c.data["key"], c.actor, c.roles),
    "resolution-resolve": lambda c: c.work.resolve_resolution(c.case_id, c.data["task_id"], c.actor, c.roles),
    "resolution-escalate": lambda c: c.work.escalate_resolution(c.case_id, c.data["task_id"], c.actor, c.roles),
    "cancel": lambda c: c.work.cancel_case(c.case_id, c.data["reason"], c.actor, c.roles),
    "proposals": lambda c: c.work.propose(c.case_id, c.data["action"], c.data["args"], c.actor, c.roles,
                                          c.data.get("origin", "human")),
    "compiled": lambda c: c.work.compiled_propose(c.case_id, c.actor, c.roles),
    "suggest": lambda c: c.work.model_propose(c.case_id, c.actor, c.roles),
    "approve": lambda c: c.work.approve(c.case_id, c.data["proposal_id"], c.actor, c.roles),
    "commit": lambda c: c.work.commit(c.case_id, c.data["proposal_id"], c.actor),
    "signoff": lambda c: c.work.signoff(c.case_id, c.actor, c.roles, c.data["role"]),
    "candidates": lambda c: c.work.record_candidate(c.case_id, c.data, c.actor, c.roles),
    "evaluations": lambda c: c.work.record_evaluation(c.case_id, c.data, c.actor, c.roles),
    "searches": lambda c: c.work.record_search(c.case_id, c.data["phase"], c.data["search"], c.actor, c.roles),
    "preview": lambda c: _preview(c.work, c.case_id, c.data, c.actor, c.roles),
    "replay": lambda c: c.work.replay(c.case_id, c.data["contract_version"], c.data["policy_version"]),
}


def _case_operation(call: CaseCall, operation: str) -> Any:
    """A case operation from the table (``witness`` and ``reconcile`` are routed in ``make_server``)."""
    if operation not in CASE_OPERATIONS:
        raise Rejected("unknown_route", operation)
    return CASE_OPERATIONS[operation](call)


def _install(work: Work, parts: list[str], data: dict[str, Any]) -> bool:
    """An administrator's install route; False when ``parts`` names none."""
    match parts:
        case ["api", "contracts"]:
            work.install_contract(data)
        case ["api", "policies"]:
            work.install_policy(data)
        case ["api", "actions", name]:
            work.install_action(name, data)
        case ["api", "sources", name]:
            work.install_source(name, data)
        case _:
            return False
    return True


class UserFile:
    """``users.json`` read again whenever it changes, so a removed or rotated credential stops working without a
    restart. Read on each request by ``stat``; parsed only when its size or modification time moves. A file that
    is missing, unreadable or not a JSON object of users answers with no users: every bearer is refused (cell
    principals registered in the database still authenticate)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._stamp = None
        self._users: dict = {}

    def __call__(self) -> dict:
        try:
            status = self.path.stat()
            stamp = (status.st_mtime_ns, status.st_size, status.st_ino)
        except OSError:
            self._stamp, self._users = None, {}
            return {}
        if stamp != self._stamp:
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                valid = isinstance(loaded, dict) and all(
                    isinstance(info, dict) and isinstance(info.get("hash"), str) for info in loaded.values())
            except (OSError, ValueError):
                loaded, valid = {}, False
            self._users = loaded if valid else {}
            self._stamp = stamp
        return self._users


def serve(work: Work, users, host: str = "127.0.0.1", port: int = 8766, *, witness_log=None, witness_client=None,
          witness_role=None, certificates=None):
    httpd = make_server(work, users, host, port, witness_log=witness_log, witness_client=witness_client, witness_role=witness_role,
                        certificates=certificates)
    print(f"SyberWork listening at http://{host}:{httpd.server_port}", flush=True)
    httpd.serve_forever()


def make_server(work: Work, users, host: str = "127.0.0.1", port: int = 8766, *, witness_log=None, witness_client=None,
                witness_role=None, certificates=None) -> ThreadingHTTPServer:
    """Build the loopback server without starting it. Port 0 picks a free port.

    ``users`` is a mapping of name to ``{hash, roles, sources}``, or a callable returning one on each request
    (``UserFile``, which ``syberwork serve`` passes, so an edit to ``users.json`` applies without a restart).

    ``witness_log`` is a ``TransparencyLog.open_readonly`` reader of the witness's log, or None. It holds no seed and
    cannot append; ``GET /api/cases/{id}/witness`` reads it. ``witness_client`` is a ``WitnessClient`` on the witness's
    loopback port and ``witness_role`` the one role whose holders ``POST /api/cases/{id}/witness`` lets ask it to sign:
    both or neither, and only beside the log. Nothing in the code chooses that role; ``syberwork serve`` reads it from
    SYBERWORK_WITNESS_ROLE.

    ``certificates`` is a ``CertificateShelf`` over a Build Thread home and the public keys its certificates are
    verified under (one, or a few during a rotation), with the certificate digests it revokes and its validity window, or
    None; ``GET /api/certificates`` reads it. ``syberwork serve`` builds it from SYBERWORK_CERTIFICATE_HOME,
    SYBERWORK_CERTIFICATE_PUBLIC, SYBERWORK_CERTIFICATE_REVOKED and SYBERWORK_CERTIFICATE_MAX_AGE.
    """
    loopback = host in ("127.0.0.1", "::1", "localhost")
    # An empty host binds every interface. SYBERWORK_BIND names a non-loopback address on purpose, so an empty or
    # unset value never vouches for one, even when the host is empty too.
    if not loopback and (not host or not isinstance(host, str) or os.getenv("SYBERWORK_BIND", "") != host):
        raise Rejected("unsafe_bind", "the operator service must bind to loopback")
    if (witness_client is None) != (witness_role is None) or (witness_client is not None and witness_log is None):
        raise Rejected("invalid_runtime", "a witness client needs a role and the witness log, and a role needs a client")
    if witness_role is not None and (not isinstance(witness_role, str) or not witness_role or any(c.isspace() for c in witness_role)
                                     or witness_role in AUTOMATION_ROLES):
        raise Rejected("invalid_runtime", "the witness role must be one role name, not an automation role")
    if witness_client is not None and witness_client.public != witness_log.public:
        raise Rejected("invalid_runtime", "the witness client and the witness log must be under the same public key")
    started = time.monotonic()

    class Handler(BaseHTTPRequestHandler):
        def _user(self):
            token = self.headers.get("Authorization", "").removeprefix("Bearer ")
            hashed = hashlib.sha256(token.encode()).hexdigest()
            current = users() if callable(users) else users
            for name, info in current.items():
                if token and hmac.compare_digest(info["hash"], hashed):
                    return {"name": name, **info}
            principal = work.principal_for_token(token)
            if principal:
                return principal
            raise Rejected("unauthorized", "valid bearer token required")

        def _json(self, data, status=200, headers=None):
            body = json.dumps(data, separators=(",", ":"), default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            if self.unread_body:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        # True when a POST is answered with its body unread: the answer then says Connection: close.
        unread_body = False

        def _body(self):
            if "Content-Length" not in self.headers:
                self.unread_body = True   # a body of unknown length (chunked, say) is never read
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.unread_body = True
                raise
            if length > MAX_BODY or length < 0:
                self.unread_body = True
                raise Rejected("payload_size", "maximum body is 1 MB")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise Rejected("body_type", "JSON object required")
            return data

        def _discard_body(self):
            """Read and drop the body of a POST refused before its body was read.

            Closing a socket with request bytes unread resets the connection, and on Windows the reset discards the
            refusal the client has not read yet (WinError 10053). So the body is read first, up to MAX_BODY and for at
            most REFUSED_BODY_SECONDS in all. A length that is missing, malformed or over MAX_BODY is not read, nor is
            a body the client holds back for ``Expect: 100-continue`` (this server never sends 100): the refusal says
            Connection: close instead.
            """
            raw = self.headers.get("Content-Length", "").strip()
            length = int(raw) if raw.isascii() and raw.isdigit() else -1
            if not 0 <= length <= MAX_BODY or self.headers.get("Expect", "").strip().lower() == "100-continue":
                self.unread_body = True
                return
            previous = self.connection.gettimeout()
            deadline = time.monotonic() + REFUSED_BODY_SECONDS
            try:
                while length > 0:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        self.unread_body = True
                        break
                    self.connection.settimeout(left)
                    chunk = self.rfile.read1(min(length, 65536))   # at most one receive, so the deadline holds
                    if not chunk:
                        break
                    length -= len(chunk)
            except OSError:   # the client stopped sending or went away: answer anyway and close
                self.unread_body = True
            finally:
                self.connection.settimeout(previous)

        def _parts(self):
            return [p for p in urlsplit(self.path).path.split("/") if p]

        def _api_read(self, parts, user):
            """A JSON read under /api other than the builder's, or NOT_FOUND."""
            match parts:
                case ["api", "me"]:
                    return _profile(user)
                case ["api", "console"]:
                    # What the console needs to render honest states; no secret or URL is disclosed.
                    # witness: whether serve reads the witness's log, and the role that may ask it to sign (None: no one).
                    # certificates: whether serve reads a Build Thread home's certificates; the path is not disclosed.
                    return {"planner_configured": _planner_configured(), "effects": work.effects,
                            "witness": {"log": witness_log is not None, "request_role": witness_role},
                            "certificates": {"configured": certificates is not None}}
                case ["api", "certificates"]:
                    # Admission certificates of Build Threads, each verified by serve under a configured key. A case
                    # has none, so there is no per-case route. Without a configured home the answer says so.
                    return certificates.listing() if certificates is not None else certificates_not_configured()
                case ["api", "cases"]:
                    return work.list_cases()
                case ["api", "cases", case_id, "proposals", proposal_id, "explain"]:
                    # The deciding rule for a stored proposal: ?when=recorded (the original decision) or now (the default).
                    when = parse_qs(urlsplit(self.path).query).get("when", ["now"])[-1]
                    return _explanation(work, unquote(case_id), unquote(proposal_id), when)
                case ["api", "cases", *_]:
                    return _case_read(work, parts, witness_log)
            return _registry_read(work, parts, user.get("roles", []))

        def _work_items(self, parts):
            """Per-work-item metrics (docs/METRICS.md): every item, or one thread's, with each number's basis."""
            try:
                self._json(work.work_items(unquote(parts[2]) if len(parts) == 3 else None))
            except Rejected as e:
                self._json({"error": e.code, "detail": e.detail}, 404 if e.code == "unknown_case" else 409)

        def _builder_read(self, user, parts):
            outcome = dispatch_get(work, user, parts, urlsplit(self.path).query, self.headers.get("Last-Event-ID"))
            if isinstance(outcome, dict):
                self._json(outcome)
            else:
                self._sse(outcome)

        def _read(self, parts):
            user = self._user()
            if _guards_case_read(parts) and not _case_reader(user.get("roles", [])):
                raise Rejected("forbidden", "a role beyond observer is required to read cases, contracts, certificates, metrics and builder views")
            if parts[:2] == ["metrics", "work_items"] and len(parts) in (2, 3):
                return self._work_items(parts)
            if len(parts) == 2 and parts[0] == "metrics":
                return self._metric(unquote(parts[1]))
            if parts[:2] == ["api", "builder"]:
                return self._builder_read(user, parts)
            found = self._api_read(parts, user)
            return self._json({"error": "not_found"}, 404) if found is NOT_FOUND else self._json(found)

        def do_GET(self):
            try:
                parts = self._parts()
                asset = _asset(parts)
                if asset:
                    self._static(asset)
                else:
                    self._read(parts)
            except Rejected as e:
                status = {"unauthorized": 401, "not_found": 404, "unknown_metric": 404}.get(e.code, 409)
                if e.code == "forbidden" and self._parts()[:2] != ["api", "builder"]:
                    status = 403  # a console read the principal's roles do not cover; the builder keeps its statuses
                self._json({"error": e.code, "detail": e.detail}, status)
            except Exception:
                self._json({"error": "internal_error"}, 500)

        def _metric(self, key):
            """GET /metrics/<key>: one number as the intervention effect reads it (docs/OUTCOMES.md section 5).

            ``observed_at`` is the time of this read in epoch seconds, which is the form the effect's
            freshness rule understands; ``observed_at_utc`` is the same instant for people. The version is
            a digest of key, value and ``observed_at``, so a repeated read of an unchanged value still
            carries a new stamp and a new version. It is sent as ``X-Record-Version`` and, quoted, as the ETag.
            """
            observed_at = time.time()
            value = round(time.monotonic() - started, 3) if key == "uptime_seconds" else work.metric(key)
            version = digest({"key": key, "value": value, "observed_at": observed_at})
            when = datetime.fromtimestamp(observed_at, timezone.utc).isoformat(timespec="milliseconds")
            self._json({"key": key, "value": value, "observed_at": observed_at,
                        "observed_at_utc": when.replace("+00:00", "Z"), "version": version},
                       headers={"ETag": '"' + version + '"', "X-Record-Version": version})

        def _static(self, name):
            root = os.path.realpath(STATIC)
            path = os.path.realpath(os.path.join(root, name))
            if not path.startswith(root + os.sep):
                raise Rejected("not_found", "no such asset")
            with open(path, "rb") as file:
                body = file.read()
            self.send_response(200)
            self.send_header("Content-Type", ASSETS[name] + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            # default-src does not govern framing: frame-ancestors (and X-Frame-Options for older browsers) does.
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _sse(self, chunks):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Syber-Stream", "development-poll")
            self.end_headers()
            try:
                for chunk in chunks:
                    self.wfile.write(chunk.encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def _ask_witness(self, call):
            """Ask the witness to sign this head. It appends to its own log; the case gets nothing."""
            if witness_client is None:
                raise Rejected("witness_not_configured", "serve has no witness to ask; set SYBERWORK_WITNESS_PORT and SYBERWORK_WITNESS_ROLE")
            # An automation credential never asks, as it never reads policies: a leaf cannot be removed.
            if witness_role not in call.roles or AUTOMATION_ROLES.intersection(call.roles):
                raise Rejected("forbidden", f"{witness_role} role required to ask the witness, without an automation role")
            # The display name is a trace label beside the principal id, not a compared identity.
            return work.request_witness(unquote(call.case_id), witness_client, witness_log, call.user["name"],
                                        call.user.get("principal_id"))

        def _write(self, user, parts, data):
            actor, roles = actor_of(user), user.get("roles", [])  # the principal id, never the display name
            if "admin" in roles and _install(work, parts, data):
                return INSTALLED
            match parts:
                case ["api", "cases"]:
                    if "operator" not in roles:
                        raise Rejected("forbidden", "operator role required")
                    return {"id": work.create_case(data["contract_id"], data["version"], data["inputs"], actor)}
                case ["api", "cases", case_id, operation]:
                    call = CaseCall(work, case_id, data, actor, roles, user)
                    if operation == "witness":
                        result = self._ask_witness(call)
                    elif operation == "reconcile":
                        # Spelled out, not in CASE_OPERATIONS: factory gate G6 (scripts/g6_bridge_mapping_lint.py)
                        # reads this route. Only the proposal is named. Any outcome-shaped field (success, evidence,
                        # proof, an Attest receipt, ...) is refused rather than ignored.
                        if set(data) != {"proposal_id"}:
                            raise Rejected("manual_reconciliation_disabled", "the destination must report the outcome")
                        result = work.reconcile(case_id, data["proposal_id"], actor, roles)
                    else:
                        result = _case_operation(call, operation)
                    return result
                case ["api", "builder", *_]:
                    return dispatch_post(work, user, parts, data)
            raise Rejected("forbidden", "route unavailable or admin role required")

        def do_POST(self):
            try:
                try:
                    user = self._user()
                except Exception:
                    self._discard_body()   # refused before the body is read (FM-49)
                    raise
                parts, data = self._parts(), self._body()
                self._json(self._write(user, parts, data))
            except Rejected as e:
                self._json({"error": e.code, "detail": e.detail}, 409)
            except (KeyError, TypeError, ValueError) as e:   # json.JSONDecodeError is a ValueError
                self._json({"error": "invalid_request", "detail": str(e)[:200]}, 409)
            except Exception:
                self._json({"error": "internal_error"}, 500)

    return ThreadingHTTPServer((host, port), Handler)
