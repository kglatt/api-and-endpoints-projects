"""Services around the database: clock, faults, auth, rate limit, risk rules, acquirer, explainer, webhooks."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import threading
import time
import urllib.error
import urllib.request

from . import db as dbm

DECLINE_CODES = ["insufficient_funds", "do_not_honor", "expired_card", "incorrect_cvc", "invalid_card_number",
                 "card_not_supported", "suspected_fraud", "velocity_exceeded", "issuer_unavailable"]

# Deterministic rules decide these. The explainer only writes the wording.
DECLINE_RULES = {
    "insufficient_funds": ("soft_decline", "ask_customer_for_other_method", False),
    "do_not_honor": ("soft_decline", "contact_issuer", False),
    "expired_card": ("hard_decline", "ask_customer_to_fix_details", False),
    "incorrect_cvc": ("soft_decline", "ask_customer_to_fix_details", False),
    "invalid_card_number": ("hard_decline", "ask_customer_to_fix_details", False),
    "card_not_supported": ("hard_decline", "ask_customer_for_other_method", False),
    "suspected_fraud": ("fraud_risk", "do_not_retry", False),
    "velocity_exceeded": ("soft_decline", "retry_later", True),
    "issuer_unavailable": ("technical_issue", "retry_later", True),
}
TEMPLATES = {
    "soft_decline": "The payment was declined for a reason that may be temporary. Follow the recommended action.",
    "hard_decline": "The payment was declined for a reason that will not change on retry. Follow the recommended action.",
    "fraud_risk": "The payment was declined because it looked risky. Do not retry it.",
    "technical_issue": "The payment could not be completed because of a temporary technical problem.",
}


class Clock:
    """Real time by default. Tests advance a fixed clock instead of sleeping."""

    def __init__(self, start: float | None = None):
        self.fixed, self.offset = start, 0.0

    def now(self) -> float:
        return (self.fixed + self.offset) if self.fixed is not None else time.time()

    def advance(self, seconds: float) -> None:
        self.offset += seconds


class Faults:
    """Switches that tests flip to make something fail on purpose."""

    def __init__(self):
        self.counts: dict[str, int] = {}
        self.crash_in: str | None = None
        self.risk_delay_s = 0.0
        self.explainer_mode = "ok"        # ok | down | overreach | leaky
        self._lock = threading.Lock()

    def arm(self, name: str, times: int = 1) -> None:
        self.counts[name] = times

    def take(self, name: str) -> bool:
        with self._lock:
            if self.counts.get(name, 0) > 0:
                self.counts[name] -= 1
                return True
            return False


class Auth:
    TOKEN_TTL = 3600

    def __init__(self, clock: Clock):
        self.clock = clock
        self.clients = {
            "client_demo": {"secret": "demo_secret", "merchant_id": "mer_204",
                            "scopes": ["payments:read", "payments:write", "refunds:write"]},
            "client_readonly": {"secret": "ro_secret", "merchant_id": "mer_204", "scopes": ["payments:read"]},
            "client_other": {"secret": "other_secret", "merchant_id": "mer_999",
                             "scopes": ["payments:read", "payments:write", "refunds:write"]},
        }
        self.tokens: dict[str, dict] = {}

    def issue_client_token(self, client_id, secret, scope: str | None):
        client = self.clients.get(client_id)
        if not client or not hmac.compare_digest(client["secret"], secret or ""):
            return None, "invalid_client"
        wanted = scope.split() if scope else list(client["scopes"])
        if not set(wanted) <= set(client["scopes"]):
            return None, "invalid_scope"
        token = "hp_tok_" + secrets.token_hex(12)
        self.tokens[token] = {"kind": "client", "id": client_id, "merchant_id": client["merchant_id"],
                              "scopes": wanted, "expires_at": self.clock.now() + self.TOKEN_TTL}
        return {"access_token": token, "token_type": "Bearer", "expires_in": self.TOKEN_TTL,
                "scope": " ".join(wanted)}, None

    def issue_service_token(self, service: str, scopes: list[str]) -> str:
        token = "svc_" + secrets.token_hex(12)
        self.tokens[token] = {"kind": "service", "id": service, "scopes": scopes, "expires_at": self.clock.now() + 900}
        return token

    def issue_staff_token(self, user: str, roles: list[str]) -> str:
        token = "sso_" + secrets.token_hex(12)
        self.tokens[token] = {"kind": "staff", "id": user, "roles": roles, "expires_at": self.clock.now() + 3600}
        return token

    def verify(self, header: str | None):
        """Return (principal, None) or (None, reason). Expiry follows the clock."""
        if not header or not header.startswith("Bearer "):
            return None, "missing_token"
        info = self.tokens.get(header[7:])
        if info is None:
            return None, "invalid_token"
        if self.clock.now() >= info["expires_at"]:
            return None, "token_expired"
        return info, None


class RateLimiter:
    """Fixed window per client. A window is 60 seconds."""

    def __init__(self, clock: Clock, limit: int = 100, window: int = 60):
        self.clock, self.limit, self.window = clock, limit, window
        self.hits: dict[str, tuple[int, int]] = {}
        self._lock = threading.Lock()

    def check(self, client_id: str):
        with self._lock:
            now = self.clock.now()
            slot = int(now // self.window)
            used_slot, used = self.hits.get(client_id, (slot, 0))
            used = used if used_slot == slot else 0
            if used >= self.limit:
                return False, 0, max(1, math.ceil((slot + 1) * self.window - now))
            self.hits[client_id] = (slot, used + 1)
            return True, self.limit - used - 1, 0


class Risk:
    """The risk service's rules. Reached over HTTP by the payments service."""
    RULES_VERSION = "risk-rules-2026-01"

    def __init__(self, clock: Clock):
        self.clock, self.seen = clock, {}

    def assess(self, req: dict) -> dict:
        reasons = []
        fp = req.get("payment_method_fingerprint")
        if fp:
            window = [t for t in self.seen.get(fp, []) if self.clock.now() - t < 60]
            window.append(self.clock.now())
            self.seen[fp] = window
            if len(window) > 20:
                reasons.append("velocity_exceeded")
            if fp == "fp_bad":
                reasons.append("known_bad_fingerprint")
        if req["amount"] >= 1_000_000:
            reasons.append("high_amount")
        if req.get("ip_country") and req["ip_country"] != "US":
            reasons.append("country_mismatch")
        decision = "block" if "known_bad_fingerprint" in reasons else ("review" if reasons else "allow")
        return {"payment_id": req["payment_id"], "decision": decision, "reason_codes": reasons,
                "rules_version": self.RULES_VERSION}


def acquirer_authorize(token: str):
    """Test tokens: pmt_test_decline_<code> declines with that code, any other pmt_test_ token approves."""
    if token.startswith("pmt_test_decline_"):
        code = token[len("pmt_test_decline_"):]
        if code in DECLINE_CODES:
            return False, code
    if token.startswith("pmt_"):
        return True, None
    return None, None


class Explainer:
    """A stand-in for the language model. It sees only the decline code and category."""

    def __init__(self, faults: Faults):
        self.faults, self.calls = faults, []

    def explain(self, decline_code: str, category: str) -> dict:
        self.calls.append({"decline_code": decline_code, "category": category})
        mode = self.faults.explainer_mode
        if mode == "down":
            raise TimeoutError("explainer unavailable")
        text = f"The payment was declined ({decline_code.replace('_', ' ')}). " + TEMPLATES[category]
        if mode == "overreach":
            return {"explanation": text, "recommended_action": "retry_later", "retry_safe": True, "category": "soft_decline"}
        if mode == "leaky":
            return {"explanation": text + " Card 4111111111111111 was used."}
        return {"explanation": text}


def decline_insight(explainer: Explainer, ctx, payment_id: str, decline_code: str) -> dict:
    category, action, retry_safe = DECLINE_RULES[decline_code]
    out = {"payment_id": payment_id, "decline_code": decline_code, "category": category,
           "recommended_action": action, "retry_safe": retry_safe}
    ctx.touch("ext", "explainer")
    try:
        reply = explainer.explain(decline_code, category)
        text = reply.get("explanation", "")
        valid = bool(text) and len(text) <= 400 and not any(len(g) >= 12 for g in _digit_runs(text))
        if not valid:
            raise ValueError("explanation failed validation")
        out.update(explanation=text, generated_by="ai_assisted", model_version="explainer-2026-01")
    except (TimeoutError, ValueError):
        out.update(explanation=TEMPLATES[category], generated_by="rules_only")
    return out


def _digit_runs(text: str):
    run = ""
    for ch in text + " ":
        if ch.isdigit():
            run += ch
        else:
            if run:
                yield run
            run = ""


class Dispatcher:
    """Reads the outbox and delivers signed webhooks. Retries with exponential backoff for 72 hours."""
    MAX_AGE = 72 * 3600
    TIMEOUT = 10

    def __init__(self, database: dbm.Database, clock: Clock, faults: Faults):
        self.db, self.clock, self.faults = database, clock, faults
        self.endpoints: dict[str, dict] = {}
        self.attempt_log: list[dict] = []

    def register(self, merchant_id: str, url: str, secret: str) -> None:
        self.endpoints[merchant_id] = {"url": url, "secret": secret}

    @staticmethod
    def sign(secret: str, raw: bytes) -> str:
        return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()

    def run_once(self) -> int:
        ctx = dbm.Ctx("req_dispatcher", "dispatcher")
        delivered = 0
        for row in dbm.usp_outbox_claim_due(self.db, ctx, self.clock.now()):
            ep = self.endpoints.get(row["merchant_id"])
            if ep is None:                  # no endpoint yet: keep the event so it can be replayed later
                continue
            attempts = row["attempts"] + 1
            ok = self._post(ep, row["payload"], row["event_id"], attempts)
            if ok and self.faults.take("duplicate_delivery"):
                self._post(ep, row["payload"], row["event_id"], attempts)
            if ok:
                dbm.usp_outbox_record(self.db, ctx, row["seq"], "delivered", attempts, row["next_attempt_at"])
                delivered += 1
            elif self.clock.now() - row["created_at"] > self.MAX_AGE:
                dbm.usp_outbox_record(self.db, ctx, row["seq"], "dead", attempts, row["next_attempt_at"])
            else:
                wait = min(60 * 2 ** (attempts - 1), 6 * 3600)
                dbm.usp_outbox_record(self.db, ctx, row["seq"], "pending", attempts, self.clock.now() + wait)
        return delivered

    def _post(self, ep: dict, payload: str, event_id: str, attempt: int) -> bool:
        raw = payload.encode()
        req = urllib.request.Request(ep["url"], data=raw, method="POST", headers={
            "Content-Type": "application/json", "Harbor-Signature": self.sign(ep["secret"], raw)})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.TIMEOUT) as resp:
                ok = 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            ok = 200 <= exc.code < 300
        except (urllib.error.URLError, TimeoutError, OSError):
            ok = False
        self.attempt_log.append({"event_id": event_id, "attempt": attempt, "ok": ok, "at": self.clock.now()})
        return ok
