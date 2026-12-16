"""HTTP surfaces for the Harbor Pay sandbox: the external merchant API and the internal APIs.

    python3 -m harborpay.server            # from the sandbox/ folder; prints demo credentials

The external API serves the paths of projects/01 under /v1. The internal API serves the paths of
projects/02. A tiny OAuth token endpoint stands in for the auth server named in the spec.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import db as dbm
from . import services as sv

MERCHANT_SCOPES = {"createPayment": "payments:write", "getPayment": "payments:read",
                   "capturePayment": "payments:write", "createRefund": "refunds:write",
                   "getDeclineInsight": "payments:read"}
CURRENCIES = {"USD", "EUR", "GBP"}
STATUSES = ["authorized", "captured", "declined", "partially_refunded", "refunded"]
REFUND_REASONS = ["requested_by_customer", "duplicate", "fraudulent", "other"]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, param: str | None = None, headers: dict | None = None):
        super().__init__(code)
        self.status, self.code, self.message, self.param, self.headers = status, code, message, param, headers or {}


def bad(message: str, param: str | None = None) -> ApiError:
    return ApiError(400, "invalid_request", message, param)


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse_time(text: str) -> float:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        raise bad("Must be an RFC 3339 UTC time such as 2026-01-15T14:00:00Z.") from None


class HarborPay:
    """The whole platform in one process: database, services, and two HTTP listeners."""

    RISK_TIMEOUT = 0.3

    def __init__(self, clock: sv.Clock | None = None, rate_limit: int = 100):
        self.clock = clock or sv.Clock()
        self.faults = sv.Faults()
        self.db = dbm.Database(self.clock, self.faults)
        self.db.seed_merchant("mer_204")
        self.db.seed_merchant("mer_999", name="Other Merchant")
        self.auth = sv.Auth(self.clock)
        self.limiter = sv.RateLimiter(self.clock, rate_limit)
        self.risk = sv.Risk(self.clock)
        self.explainer = sv.Explainer(self.faults)
        self.dispatcher = sv.Dispatcher(self.db, self.clock, self.faults)
        self.payments_service_token = self.auth.issue_service_token("payments-service", ["risk:assess"])
        self.log: list[dict] = []
        self.observed: dict[str, set[str]] = {}
        self.risk_fallbacks = 0
        self._key_locks: dict[tuple, threading.Lock] = {}
        self._meta_lock = threading.Lock()
        self.servers: dict[str, ThreadingHTTPServer] = {}
        self.ports: dict[str, int] = {}
        self.routes = self._routes()

    # ------------------------------------------------------------------ lifecycle
    def start(self, external_port: int = 0, internal_port: int = 0) -> "HarborPay":
        for surface, port in (("external", external_port), ("internal", internal_port)):
            server = ThreadingHTTPServer(("127.0.0.1", port), self._handler(surface))
            server.daemon_threads = True
            self.servers[surface], self.ports[surface] = server, server.server_address[1]
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def stop(self) -> None:
        for server in self.servers.values():
            server.shutdown()
            server.server_close()
        self.db.close()

    @property
    def external_url(self) -> str:
        return f"http://127.0.0.1:{self.ports['external']}"

    @property
    def internal_url(self) -> str:
        return f"http://127.0.0.1:{self.ports['internal']}"

    def key_lock(self, merchant: str, key: str) -> threading.Lock:
        with self._meta_lock:
            return self._key_locks.setdefault((merchant, key), threading.Lock())

    # ------------------------------------------------------------------ HTTP plumbing
    def _handler(self, surface: str):
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                parsed = urllib.parse.urlparse(self.path)
                query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                status, body, out = app.dispatch(surface, self.command, parsed.path, query, headers, raw)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in out.items():
                    self.send_header(k, str(v))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass                    # the caller gave up, as the payments service does on a risk timeout

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _serve

        return Handler

    def _routes(self):
        def r(surface, method, pattern, op, fn):
            return (surface, method, re.compile("^" + pattern + "$"), op, fn)
        return [
            r("external", "POST", r"/oauth/token", "oauthToken", self.h_token),
            r("external", "POST", r"/v1/payments", "createPayment", self.h_create_payment),
            r("external", "GET", r"/v1/payments/([^/]+)", "getPayment", self.h_get_payment),
            r("external", "POST", r"/v1/payments/([^/]+)/capture", "capturePayment", self.h_capture),
            r("external", "POST", r"/v1/payments/([^/]+)/refunds", "createRefund", self.h_create_refund),
            r("external", "GET", r"/v1/payments/([^/]+)/decline-insight", "getDeclineInsight", self.h_insight),
            r("internal", "POST", r"/internal/v1/risk/assessments", "createRiskAssessment", self.h_risk),
            r("internal", "GET", r"/internal/v1/ledger/payments/([^/]+)/entries", "listLedgerEntries", self.h_ledger),
            r("internal", "GET", r"/internal/v1/payments", "searchPayments", self.h_search),
            r("internal", "POST", r"/internal/v1/refunds/([^/]+)/approval", "decideRefundApproval", self.h_approval),
        ]

    def dispatch(self, surface, method, path, query, headers, raw):
        request_id = headers.get("x-request-id") if surface == "internal" else "req_" + secrets.token_hex(6)
        match = None
        for s, m, pattern, op, fn in self.routes:
            found = pattern.match(path)
            if s == surface and found and m == method:
                match = (op, fn, found.groups())
                break
        ctx = dbm.Ctx(request_id or "req_unknown", match[0] if match else "")
        out: dict = {}
        try:
            if surface == "internal" and not request_id:
                raise bad("The X-Request-Id header is required on internal calls.", "X-Request-Id")
            if match is None:
                raise ApiError(404, "not_found", "No such endpoint.")
            op, fn, groups = match
            req = {"method": method, "path": path, "query": query, "headers": headers, "raw": raw, "args": groups}
            principal = self.authenticate(op, req)
            if principal and principal["kind"] == "client":
                ok, remaining, retry = self.limiter.check(principal["id"])
                out["RateLimit-Remaining"] = remaining
                if not ok:
                    raise ApiError(429, "rate_limited", "Too many requests.", headers={"Retry-After": retry})
            status, body, extra = fn(req, ctx, principal)
            out.update(extra)
        except ApiError as exc:
            status, out = exc.status, {**out, **exc.headers}
            body = {"error": {"code": exc.code, "message": exc.message, "param": exc.param, "request_id": ctx.request_id}}
        except dbm.DbError as exc:
            mapped = DB_ERRORS.get(exc.code, (500, exc.code))
            status = mapped[0]
            body = {"error": {"code": mapped[1], "message": exc.message, "param": exc.extra.get("param"),
                              "request_id": ctx.request_id}}
        except dbm.LockTimeout:
            status, out = 503, {**out, "Retry-After": 1}
            body = {"error": {"code": "service_unavailable", "message": "A temporary internal problem. Retry with the same Idempotency-Key.",
                              "param": None, "request_id": ctx.request_id}}
        except Exception as exc:   # anything unexpected: a safe body, details only in the log
            status = 500
            body = {"error": {"code": "internal_error", "message": "Something went wrong.", "param": None,
                              "request_id": ctx.request_id}}
            self.log.append({"request_id": ctx.request_id, "unexpected": repr(exc)})
        out["X-Request-Id"] = ctx.request_id
        self.log.append({"request_id": ctx.request_id, "surface": surface, "method": method, "path": path,
                         "operation": ctx.operation_id, "status": status, "trace": list(ctx.trace)})
        if ctx.operation_id:
            self.observed.setdefault(ctx.operation_id, set()).update(ctx.trace)
        return status, body, out

    def authenticate(self, op: str, req: dict):
        if op == "oauthToken":
            return None
        principal, reason = self.auth.verify(req["headers"].get("authorization"))
        if principal is None:
            raise ApiError(401, reason, "Missing, expired or invalid access token.")
        if op in MERCHANT_SCOPES:
            if principal["kind"] != "client":
                raise ApiError(401, "invalid_token", "This endpoint needs a merchant access token.")
            if MERCHANT_SCOPES[op] not in principal["scopes"]:
                raise ApiError(401, "insufficient_scope", f"The token lacks the {MERCHANT_SCOPES[op]} scope.")
            return principal
        allowed = {
            "createRiskAssessment": lambda p: p["kind"] == "service" and "risk:assess" in p["scopes"],
            "listLedgerEntries": lambda p: (p["kind"] == "service" and "ledger:read" in p["scopes"])
                                           or (p["kind"] == "staff" and "finance" in p["roles"]),
            "searchPayments": lambda p: p["kind"] == "staff" and "support" in p["roles"],
            "decideRefundApproval": lambda p: p["kind"] == "staff" and "finance_approver" in p["roles"],
        }[op]
        if not allowed(principal):
            raise ApiError(403, "forbidden", "The caller lacks the scope or role for this operation.")
        return principal

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def json_body(req, required: bool = True):
        if not req["raw"].strip():
            if required:
                raise bad("A JSON body is required.")
            return None
        try:
            body = json.loads(req["raw"])
        except ValueError:
            raise bad("The body is not valid JSON.") from None
        if not isinstance(body, dict):
            raise bad("The body must be a JSON object.")
        return body

    @staticmethod
    def idem_key(req) -> str:
        key = req["headers"].get("idempotency-key")
        if key is None or not 8 <= len(key) <= 64:
            raise bad("Idempotency-Key is required and must be 8 to 64 characters.", "Idempotency-Key")
        return key

    def with_retry(self, fn, *args):
        """A lock timeout is retried once inside the service, then surfaces as 503."""
        try:
            return fn(self.db, *args)
        except dbm.LockTimeout:
            return fn(self.db, *args)

    @staticmethod
    def replay_headers(kind: str) -> dict:
        return {"Idempotent-Replayed": "true"} if kind == "replay" else {}

    def idem_result(self, res):
        if res[0] == "conflict":
            raise ApiError(409, "idempotency_conflict", "This Idempotency-Key was already used with a different request.")
        return res

    # ------------------------------------------------------------------ OAuth
    def h_token(self, req, ctx, who):
        ctype = req["headers"].get("content-type", "")
        text = req["raw"].decode("utf-8", "replace")
        data = json.loads(text) if "json" in ctype and text.strip() else {k: v[-1] for k, v in urllib.parse.parse_qs(text).items()}
        if data.get("grant_type") != "client_credentials":
            return 400, {"error": "unsupported_grant_type"}, {}
        token, err = self.auth.issue_client_token(data.get("client_id"), data.get("client_secret"), data.get("scope"))
        if err:
            return (401 if err == "invalid_client" else 400), {"error": err}, {}
        return 200, token, {}

    # ------------------------------------------------------------------ external API
    def h_create_payment(self, req, ctx, who):
        key = self.idem_key(req)
        body = self.json_body(req)
        for field, kind in (("amount", int), ("currency", str), ("payment_method_token", str)):
            if field not in body:
                raise bad(f"{field} is required.", field)
        if not is_int(body["amount"]):
            raise bad("amount must be an integer in the minor unit.", "amount")
        if body["amount"] < 50:
            raise bad("amount must be at least 50.", "amount")
        if not isinstance(body["currency"], str) or not re.fullmatch(r"[A-Z]{3}", body["currency"]):
            raise bad("currency must be a three-letter ISO 4217 code.", "currency")
        if not isinstance(body["payment_method_token"], str):
            raise bad("payment_method_token must be a string.", "payment_method_token")
        if "capture" in body and not isinstance(body["capture"], bool):
            raise bad("capture must be true or false.", "capture")
        if "description" in body and (not isinstance(body["description"], str) or len(body["description"]) > 255):
            raise bad("description must be a string of at most 255 characters.", "description")
        meta = body.get("metadata", {})
        if not isinstance(meta, dict) or len(meta) > 20 or any(not isinstance(v, str) or len(v) > 500 for v in meta.values()):
            raise bad("metadata must hold up to 20 string values of at most 500 characters.", "metadata")
        if body["currency"] not in CURRENCIES:
            raise ApiError(422, "unsupported_currency", f"{body['currency']} is not supported.", "currency")
        token = body["payment_method_token"]
        if not token.startswith("pmt_"):
            raise ApiError(422, "invalid_payment_method", "Send a token from the client-side SDK, never a card number.",
                           "payment_method_token")
        merchant = who["merchant_id"]
        fp = dbm.fingerprint("POST", "/payments", body)
        card_fp = "fp_bad" if token == "pmt_test_bad" else "fp_" + hashlib.sha1(token.encode()).hexdigest()[:6]
        with self.key_lock(merchant, key):
            res = self.idem_result(self.with_retry(dbm.usp_payment_create, ctx, merchant, key, fp, body, card_fp))
            if res[0] == "replay":
                return res[1], res[2], self.replay_headers("replay")
            pid = res[1]
            decision, fallback = self.call_risk(ctx, pid, merchant, body, card_fp)
            if decision == "block":
                approved, code = False, "suspected_fraud"
            else:
                ctx.touch("ext", "acquirer")
                approved, code = sv.acquirer_authorize(token)
            payment = self.with_retry(dbm.usp_payment_record_auth_result, ctx, merchant, pid, key, fp, approved, code,
                                      body.get("capture", True), decision, fallback)
        return 201, payment, {}

    def call_risk(self, ctx, payment_id, merchant, body, card_fp):
        ctx.touch("internal", "createRiskAssessment")
        payload = {"payment_id": payment_id, "merchant_id": merchant, "amount": body["amount"],
                   "currency": body["currency"], "payment_method_fingerprint": card_fp}
        request = urllib.request.Request(
            self.internal_url + "/internal/v1/risk/assessments", data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-Request-Id": ctx.request_id,
                     "Authorization": "Bearer " + self.payments_service_token})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.RISK_TIMEOUT) as resp:
                return json.loads(resp.read())["decision"], False
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError):
            self.risk_fallbacks += 1          # the merchant's fallback is "review", and it is recorded
            return "review", True

    def h_get_payment(self, req, ctx, who):
        return 200, self.with_retry(dbm.usp_payment_get, ctx, who["merchant_id"], req["args"][0]), {}

    def h_capture(self, req, ctx, who):
        key = self.idem_key(req)
        body = self.json_body(req, required=False)
        amount = None
        if body is not None and "amount" in body:
            if not is_int(body["amount"]) or body["amount"] < 1:
                raise bad("amount must be a positive integer.", "amount")
            amount = body["amount"]
        pid, merchant = req["args"][0], who["merchant_id"]
        fp = dbm.fingerprint("POST", f"/payments/{pid}/capture", body or {})
        with self.key_lock(merchant, key):
            res = self.idem_result(self.with_retry(dbm.usp_payment_capture, ctx, merchant, pid, amount, key, fp))
        return res[1], res[2], self.replay_headers(res[0])

    def h_create_refund(self, req, ctx, who):
        key = self.idem_key(req)
        body = self.json_body(req)
        if not is_int(body.get("amount")) or body["amount"] < 1:
            raise bad("amount must be a positive integer.", "amount")
        if body.get("reason") not in REFUND_REASONS:
            raise bad(f"reason must be one of {REFUND_REASONS}.", "reason")
        pid, merchant = req["args"][0], who["merchant_id"]
        fp = dbm.fingerprint("POST", f"/payments/{pid}/refunds", body)
        with self.key_lock(merchant, key):
            res = self.idem_result(self.with_retry(dbm.usp_refund_create, ctx, merchant, pid, body["amount"],
                                                   body["reason"], key, fp, f"client:{who['id']}"))
        return res[1], res[2], self.replay_headers(res[0])

    def h_insight(self, req, ctx, who):
        context = self.with_retry(dbm.usp_payment_get_decline_context, ctx, who["merchant_id"], req["args"][0])
        return 200, sv.decline_insight(self.explainer, ctx, context["payment_id"], context["decline_code"]), {}

    # ------------------------------------------------------------------ internal APIs
    def h_risk(self, req, ctx, who):
        body = self.json_body(req)
        for field in ("payment_id", "merchant_id", "amount", "currency"):
            if field not in body:
                raise bad(f"{field} is required.", field)
        if not is_int(body["amount"]):
            raise bad("amount must be an integer.", "amount")
        if body["amount"] <= 0:
            raise ApiError(422, "invalid_amount", "amount must be above zero.", "amount")
        if self.faults.risk_delay_s:
            threading.Event().wait(self.faults.risk_delay_s)
        return 200, self.risk.assess(body), {}

    def audit(self, ctx, who, action, target):
        dbm.usp_audit_write(self.db, ctx, who["id"], ",".join(who["roles"]), action, target)

    def h_ledger(self, req, ctx, who):
        pid = req["args"][0]
        entries = self.with_retry(dbm.usp_ledger_list, ctx, pid)
        if who["kind"] == "staff":
            self.audit(ctx, who, "ledger.read", pid)
        return 200, {"payment_id": pid, "entries": entries}, {}

    def h_search(self, req, ctx, who):
        q = req["query"]
        limit = 25
        if "limit" in q:
            if not q["limit"].isdigit() or not 1 <= int(q["limit"]) <= 100:
                raise bad("limit must be between 1 and 100.", "limit")
            limit = int(q["limit"])
        if q.get("status") and q["status"] not in STATUSES:
            raise bad(f"status must be one of {STATUSES}.", "status")
        if q.get("cursor") and not q["cursor"].isdigit():
            raise bad("cursor is not valid.", "cursor")
        created_from = parse_time(q["created_from"]) if q.get("created_from") else None
        created_to = parse_time(q["created_to"]) if q.get("created_to") else None
        data, nxt = self.with_retry(dbm.usp_payment_search, ctx, q.get("merchant_id"), q.get("status"),
                                    created_from, created_to, limit, q.get("cursor"))
        self.audit(ctx, who, "payments.search", json.dumps(q, sort_keys=True))
        return 200, {"data": data, "next_cursor": nxt}, {}

    def h_approval(self, req, ctx, who):
        body = self.json_body(req)
        if body.get("decision") not in ("approve", "reject"):
            raise bad("decision must be approve or reject.", "decision")
        note = body.get("note")
        if note is not None and (not isinstance(note, str) or len(note) > 500):
            raise bad("note must be a string of at most 500 characters.", "note")
        rid = req["args"][0]
        result = self.with_retry(dbm.usp_refund_decide, ctx, rid, who["id"], body["decision"], note)
        self.audit(ctx, who, f"refund.{body['decision']}", rid)
        return 200, result, {}

    # ------------------------------------------------------------------ sandbox-only helpers
    def create_refund_as_staff(self, merchant_id: str, payment_id: str, amount: int, reason: str, staff: str):
        """Not in the API: lets a test model a staff member who requests a refund on a merchant's behalf."""
        ctx = dbm.Ctx("req_staff_" + secrets.token_hex(3), "createRefund")
        key = "staff-" + secrets.token_hex(6)
        fp = dbm.fingerprint("POST", f"/payments/{payment_id}/refunds", {"amount": amount, "reason": reason})
        return self.with_retry(dbm.usp_refund_create, ctx, merchant_id, payment_id, amount, reason, key, fp, f"staff:{staff}")


DB_ERRORS = {
    "payment_not_found": (404, "not_found"),
    "refund_not_found": (404, "not_found"),
    "invalid_state": (422, "invalid_state"),
    "refund_exceeds_captured": (422, "refund_exceeds_captured"),
    "capture_exceeds_authorized": (422, "capture_exceeds_authorized"),
    "not_declined": (422, "not_declined"),
    "refund_not_pending": (409, "refund_not_pending"),
    "already_decided": (409, "already_decided"),
    "approver_is_requester": (403, "approver_is_requester"),
}


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the Harbor Pay sandbox")
    ap.add_argument("--external-port", type=int, default=8080)
    ap.add_argument("--internal-port", type=int, default=8081)
    args = ap.parse_args()
    app = HarborPay().start(args.external_port, args.internal_port)
    print(f"External API : {app.external_url}/v1   token: POST {app.external_url}/oauth/token")
    print("  client_id=client_demo client_secret=demo_secret  (scopes payments:read payments:write refunds:write)")
    print(f"Internal API : {app.internal_url}/internal/v1   (send X-Request-Id on every call)")
    print("  staff token   :", app.auth.issue_staff_token("bob", ["finance_approver", "finance", "support"]))
    print("  service token :", app.payments_service_token)
    print("Test tokens: pmt_test_ok approves. pmt_test_decline_<code> declines, for example pmt_test_decline_insufficient_funds.")
    print("Data is synthetic and lives in memory. Ctrl+C to stop.")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        app.stop()


if __name__ == "__main__":
    main()
