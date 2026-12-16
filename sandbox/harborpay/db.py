"""The database layer: tables and "stored procedures".

Each procedure is a Python function that runs inside one transaction, takes the merchant
from the verified token (never from a request body), and returns plain data or raises a
DbError whose `code` is what the API layer maps to an HTTP error. SQLite has no stored
procedures, so this models the contract: what each procedure guarantees and writes.
"""
from __future__ import annotations

import functools
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone

IDEMPOTENCY_TTL = 24 * 3600


class DbError(Exception):
    """A business result from a procedure, such as payment_not_found."""

    def __init__(self, code: str, message: str = "", **extra):
        super().__init__(code)
        self.code, self.message, self.extra = code, message or code.replace("_", " "), extra


class LockTimeout(Exception):
    """A deadlock or lock wait that the service may retry once."""


class Crash(Exception):
    """Injected by tests to prove a procedure rolls back."""


SCHEMA = """
CREATE TABLE merchants (id TEXT PRIMARY KEY, name TEXT, country TEXT,
                        review_threshold INTEGER, senior_threshold INTEGER);
CREATE TABLE idempotency_keys (merchant_id TEXT, key TEXT, fingerprint TEXT, status_code INTEGER,
                               response TEXT, created_at REAL, PRIMARY KEY (merchant_id, key));
CREATE TABLE payments (id TEXT PRIMARY KEY, merchant_id TEXT, status TEXT, amount INTEGER, currency TEXT,
                       captured_amount INTEGER, refunded_amount INTEGER, decline_code TEXT, description TEXT,
                       metadata TEXT, payment_method_fingerprint TEXT, risk_decision TEXT,
                       risk_fallback_used INTEGER, created_at REAL);
CREATE TABLE refunds (id TEXT PRIMARY KEY, payment_id TEXT, merchant_id TEXT, amount INTEGER, reason TEXT,
                      status TEXT, requested_by TEXT, approvals_required INTEGER, created_at REAL);
CREATE TABLE refund_approvals (refund_id TEXT, approver TEXT, decision TEXT, note TEXT, created_at REAL,
                               PRIMARY KEY (refund_id, approver));
CREATE TABLE ledger_entries (entry_id TEXT PRIMARY KEY, payment_id TEXT, account TEXT, direction TEXT,
                             amount INTEGER, currency TEXT, event TEXT, created_at REAL);
CREATE TABLE outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT, merchant_id TEXT, type TEXT,
                     payload TEXT, created_at REAL, status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
                     next_attempt_at REAL);
CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT, role TEXT, action TEXT,
                        target TEXT, request_id TEXT, created_at REAL);
"""


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fingerprint(method: str, path: str, body) -> str:
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{method} {path} {canon}".encode()).hexdigest()


class Ctx:
    """Per-request context: the request ID and a trace of everything the request touched."""

    def __init__(self, request_id: str, operation_id: str = ""):
        self.request_id, self.operation_id, self.trace = request_id, operation_id, []

    def touch(self, kind: str, name: str) -> None:
        item = f"{kind}:{name}"
        if item not in self.trace:
            self.trace.append(item)


class Database:
    def __init__(self, clock, faults):
        self.clock, self.faults = clock, faults
        self.conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None,
                                    cached_statements=0)   # a cached statement skips the authorizer and hides table access
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.lock = threading.RLock()   # one writer at a time: the model of a row lock
        self._n = 0
        # Which tables each procedure really read and wrote, recorded by SQLite itself while statements are
        # prepared. The lineage check compares this with the map in projects/03, so the map cannot drift.
        self.tables = {t["name"] for t in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                       if not t["name"].startswith("sqlite_")}
        self.access: dict[str, dict[str, set[str]]] = {}
        self.emits: dict[str, set[str]] = {}   # event types each procedure wrote to the outbox
        self._active: list[str] = []
        self.conn.set_authorizer(self._authorize)

    def _authorize(self, action, arg1, arg2, dbname, source):
        if self._active and arg1 in self.tables:
            kind = {sqlite3.SQLITE_READ: "reads", sqlite3.SQLITE_INSERT: "writes",
                    sqlite3.SQLITE_UPDATE: "writes", sqlite3.SQLITE_DELETE: "writes"}.get(action)
            if kind:
                self.access.setdefault(self._active[-1], {"reads": set(), "writes": set()})[kind].add(arg1)
        return sqlite3.SQLITE_OK

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def next_id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}_01H{self._n:05X}"

    def q(self, sql: str, *args):
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, *args):
        return self.conn.execute(sql, args).fetchone()

    def seed_merchant(self, mid, name="Demo Merchant", country="US", review=50_000, senior=250_000):
        self.conn.execute("INSERT INTO merchants VALUES (?,?,?,?,?)", (mid, name, country, review, senior))


def procedure(name: str):
    """Run the function in one transaction, record it in the request trace, honour injected faults."""
    def wrap(fn):
        @functools.wraps(fn)
        def inner(db: Database, ctx: Ctx, *args, **kwargs):
            ctx.touch("proc", name)
            with db.lock:
                if db.faults.take("lock_timeout") or db.faults.take("lock_timeout:" + name):
                    raise LockTimeout(name)
                db.conn.execute("BEGIN IMMEDIATE")
                db._active.append(name)
                try:
                    result = fn(db, ctx, *args, **kwargs)
                    if db.faults.crash_in == name:
                        raise Crash(name)
                    db.conn.execute("COMMIT")
                    return result
                except BaseException:
                    db.conn.execute("ROLLBACK")
                    raise
                finally:
                    db._active.pop()
        inner.procedure_name = name
        return inner
    return wrap


# --------------------------------------------------------------------------- helpers

def payment_json(row) -> dict:
    return {"id": row["id"], "status": row["status"], "amount": row["amount"], "currency": row["currency"],
            "captured_amount": row["captured_amount"], "refunded_amount": row["refunded_amount"],
            "decline_code": row["decline_code"], "description": row["description"],
            "created_at": iso(row["created_at"])}


def refund_json(row) -> dict:
    return {"id": row["id"], "payment_id": row["payment_id"], "amount": row["amount"],
            "reason": row["reason"], "status": row["status"], "created_at": iso(row["created_at"])}


def _idem_lookup(db: Database, merchant_id: str, key: str, fp: str):
    """Return ('replay', status, body), ('resume', payment_id), ('conflict',), or None when the key is new."""
    row = db.one("SELECT * FROM idempotency_keys WHERE merchant_id=? AND key=?", merchant_id, key)
    if row and db.clock.now() - row["created_at"] > IDEMPOTENCY_TTL:
        db.conn.execute("DELETE FROM idempotency_keys WHERE merchant_id=? AND key=?", (merchant_id, key))
        row = None
    if row is None:
        return None
    if row["fingerprint"] != fp:
        return ("conflict",)
    if row["status_code"] is None:      # the first attempt reserved the key and never finished
        return ("resume", json.loads(row["response"])["pending_payment_id"])
    return ("replay", row["status_code"], json.loads(row["response"]))


def _idem_store(db: Database, merchant_id: str, key: str, fp: str, status: int, body: dict) -> None:
    db.conn.execute("INSERT OR REPLACE INTO idempotency_keys VALUES (?,?,?,?,?,?)",
                    (merchant_id, key, fp, status, json.dumps(body), db.clock.now()))


def _ledger(db: Database, payment, event: str, amount: int, debit: str, credit: str) -> None:
    now = db.clock.now()
    for account, direction in ((debit, "debit"), (credit, "credit")):
        db.conn.execute("INSERT INTO ledger_entries VALUES (?,?,?,?,?,?,?,?)",
                        (db.next_id("led"), payment["id"], account, direction, amount,
                         payment["currency"], event, now))


def _event(db: Database, merchant_id: str, etype: str, payment_row) -> None:
    db.emits.setdefault(db._active[-1], set()).add(etype)
    now = db.clock.now()
    event_id = db.next_id("evt")
    payload = {"id": event_id, "type": etype, "created_at": iso(now), "data": payment_json(payment_row)}
    db.conn.execute("INSERT INTO outbox (event_id, merchant_id, type, payload, created_at, next_attempt_at) "
                    "VALUES (?,?,?,?,?,?)", (event_id, merchant_id, etype, json.dumps(payload), now, now))


def _payment(db: Database, payment_id: str):
    return db.one("SELECT * FROM payments WHERE id=?", payment_id)


def _apply_refund(db: Database, refund_row) -> None:
    """Move the money for a refund that has been approved or is below the review threshold."""
    pay = _payment(db, refund_row["payment_id"])
    refunded = pay["refunded_amount"] + refund_row["amount"]
    status = "refunded" if refunded == pay["captured_amount"] else "partially_refunded"
    db.conn.execute("UPDATE payments SET refunded_amount=?, status=? WHERE id=?", (refunded, status, pay["id"]))
    db.conn.execute("UPDATE refunds SET status='succeeded' WHERE id=?", (refund_row["id"],))
    _ledger(db, pay, "refunded", refund_row["amount"], "merchant_payable", "acquirer_receivable")
    _event(db, pay["merchant_id"], "payment.refunded", _payment(db, pay["id"]))


# --------------------------------------------------------------------------- procedures

@procedure("usp_Payment_Create")
def usp_payment_create(db, ctx, merchant_id, key, fp, body, card_fp):
    """Reserve the idempotency key and insert a pending payment. A replay returns the original result."""
    seen = _idem_lookup(db, merchant_id, key, fp)
    if seen:
        return seen
    pid = db.next_id("pay")
    db.conn.execute("INSERT INTO payments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, merchant_id, "pending", body["amount"], body["currency"], 0, 0, None,
                     body.get("description"), json.dumps(body.get("metadata") or {}), card_fp, None, 0,
                     db.clock.now()))
    db.conn.execute("INSERT INTO idempotency_keys VALUES (?,?,?,?,?,?)",
                    (merchant_id, key, fp, None, json.dumps({"pending_payment_id": pid}), db.clock.now()))
    return ("created", pid)


@procedure("usp_Payment_RecordAuthResult")
def usp_payment_record_auth_result(db, ctx, merchant_id, payment_id, key, fp, approved, decline_code,
                                   capture, risk_decision, fallback_used):
    """Write the outcome, the ledger entries, the outbox events and the idempotency response together."""
    pay = _payment(db, payment_id)
    if approved:
        db.conn.execute("UPDATE payments SET status='authorized', risk_decision=?, risk_fallback_used=? WHERE id=?",
                        (risk_decision, int(fallback_used), payment_id))
        _ledger(db, pay, "authorized", pay["amount"], "merchant_receivable", "authorization_hold")
        _event(db, merchant_id, "payment.authorized", _payment(db, payment_id))
        if capture:
            db.conn.execute("UPDATE payments SET status='captured', captured_amount=amount WHERE id=?", (payment_id,))
            _ledger(db, pay, "captured", pay["amount"], "acquirer_receivable", "merchant_payable")
            _event(db, merchant_id, "payment.captured", _payment(db, payment_id))
    else:
        db.conn.execute("UPDATE payments SET status='declined', decline_code=?, risk_decision=?, "
                        "risk_fallback_used=? WHERE id=?", (decline_code, risk_decision, int(fallback_used), payment_id))
        _event(db, merchant_id, "payment.declined", _payment(db, payment_id))
    body = payment_json(_payment(db, payment_id))
    _idem_store(db, merchant_id, key, fp, 201, body)
    return body


@procedure("usp_Payment_Get")
def usp_payment_get(db, ctx, merchant_id, payment_id):
    row = _payment(db, payment_id)
    if row is None or row["merchant_id"] != merchant_id or row["status"] == "pending":
        raise DbError("payment_not_found")
    return payment_json(row)


@procedure("usp_Payment_Capture")
def usp_payment_capture(db, ctx, merchant_id, payment_id, amount, key, fp):
    seen = _idem_lookup(db, merchant_id, key, fp)
    if seen:
        return seen
    row = _payment(db, payment_id)
    if row is None or row["merchant_id"] != merchant_id:
        raise DbError("payment_not_found")
    if row["status"] != "authorized":
        raise DbError("invalid_state", f"A payment with status {row['status']} cannot be captured.")
    amount = row["amount"] if amount is None else amount
    if amount > row["amount"]:
        raise DbError("capture_exceeds_authorized", "Cannot capture more than the authorized amount.", param="amount")
    db.conn.execute("UPDATE payments SET status='captured', captured_amount=? WHERE id=?", (amount, payment_id))
    _ledger(db, row, "captured", amount, "acquirer_receivable", "merchant_payable")
    _event(db, merchant_id, "payment.captured", _payment(db, payment_id))
    body = payment_json(_payment(db, payment_id))
    _idem_store(db, merchant_id, key, fp, 200, body)
    return ("done", 200, body)


@procedure("usp_Refund_Create")
def usp_refund_create(db, ctx, merchant_id, payment_id, amount, reason, key, fp, requested_by):
    """One transaction: key check, lock, state and amount checks, insert, update, ledger, outbox."""
    seen = _idem_lookup(db, merchant_id, key, fp)
    if seen:
        return seen
    pay = _payment(db, payment_id)
    if pay is None or pay["merchant_id"] != merchant_id:
        raise DbError("payment_not_found")
    if pay["status"] not in ("captured", "partially_refunded"):
        raise DbError("invalid_state", f"A payment with status {pay['status']} cannot be refunded.")
    pending = db.one("SELECT COALESCE(SUM(amount),0) AS s FROM refunds WHERE payment_id=? AND status='pending'",
                     payment_id)["s"]
    if pay["refunded_amount"] + pending + amount > pay["captured_amount"]:
        raise DbError("refund_exceeds_captured", "Refunds cannot exceed the captured amount.", param="amount")
    merchant = db.one("SELECT * FROM merchants WHERE id=?", merchant_id)
    needs_review = amount > merchant["review_threshold"]
    required = (2 if amount > merchant["senior_threshold"] else 1) if needs_review else 0
    rid = db.next_id("ref")
    db.conn.execute("INSERT INTO refunds VALUES (?,?,?,?,?,?,?,?,?)",
                    (rid, payment_id, merchant_id, amount, reason, "pending" if needs_review else "pending_apply",
                     requested_by, required, db.clock.now()))
    if not needs_review:
        _apply_refund(db, db.one("SELECT * FROM refunds WHERE id=?", rid))
    body = refund_json(db.one("SELECT * FROM refunds WHERE id=?", rid))
    _idem_store(db, merchant_id, key, fp, 201, body)
    return ("done", 201, body)


@procedure("usp_Payment_GetDeclineContext")
def usp_payment_get_decline_context(db, ctx, merchant_id, payment_id):
    """Only the decline code leaves the database. No card data, names or other personal information."""
    row = _payment(db, payment_id)
    if row is None or row["merchant_id"] != merchant_id:
        raise DbError("payment_not_found")
    if row["status"] != "declined":
        raise DbError("not_declined", "Decline insight is only available for declined payments.")
    return {"payment_id": row["id"], "decline_code": row["decline_code"]}


@procedure("usp_Refund_Decide")
def usp_refund_decide(db, ctx, refund_id, approver, decision, note):
    ref = db.one("SELECT * FROM refunds WHERE id=?", refund_id)
    if ref is None:
        raise DbError("refund_not_found")
    if ref["status"] != "pending":
        raise DbError("refund_not_pending", "The refund is no longer pending.")
    if ref["requested_by"] == f"staff:{approver}":
        raise DbError("approver_is_requester", "The approver cannot be the person who requested the refund.")
    if db.one("SELECT 1 FROM refund_approvals WHERE refund_id=? AND approver=?", refund_id, approver):
        raise DbError("already_decided", "This approver has already decided on the refund.")
    db.conn.execute("INSERT INTO refund_approvals VALUES (?,?,?,?,?)", (refund_id, approver, decision, note, db.clock.now()))
    approvals = db.one("SELECT COUNT(*) AS n FROM refund_approvals WHERE refund_id=? AND decision='approve'", refund_id)["n"]
    if decision == "reject":
        db.conn.execute("UPDATE refunds SET status='failed' WHERE id=?", (refund_id,))
    elif approvals >= ref["approvals_required"]:
        _apply_refund(db, ref)
    after = db.one("SELECT * FROM refunds WHERE id=?", refund_id)
    return {"refund_id": refund_id, "status": after["status"], "approvals_received": approvals,
            "approvals_required": ref["approvals_required"]}


@procedure("usp_Ledger_ListByPayment")
def usp_ledger_list(db, ctx, payment_id):
    if _payment(db, payment_id) is None:
        raise DbError("payment_not_found")
    rows = db.q("SELECT * FROM ledger_entries WHERE payment_id=? ORDER BY rowid", payment_id)
    return [{"entry_id": r["entry_id"], "account": r["account"], "direction": r["direction"], "amount": r["amount"],
             "currency": r["currency"], "event": r["event"], "created_at": iso(r["created_at"])} for r in rows]


@procedure("usp_Payment_Search")
def usp_payment_search(db, ctx, merchant_id, status, created_from, created_to, limit, cursor):
    """Admin search. Results never include card data, and the last four digits are always masked."""
    where, args = ["status != 'pending'"], []
    if merchant_id:
        where.append("merchant_id=?"); args.append(merchant_id)
    if status:
        where.append("status=?"); args.append(status)
    if created_from is not None:
        where.append("created_at>=?"); args.append(created_from)
    if created_to is not None:
        where.append("created_at<=?"); args.append(created_to)
    if cursor:
        where.append("rowid>?"); args.append(int(cursor))
    rows = db.q(f"SELECT rowid AS rid, * FROM payments WHERE {' AND '.join(where)} ORDER BY rowid LIMIT ?",
                *args, limit + 1)
    page, more = rows[:limit], len(rows) > limit
    data = [{"id": r["id"], "merchant_id": r["merchant_id"], "status": r["status"], "amount": r["amount"],
             "currency": r["currency"], "decline_code": r["decline_code"], "card_last4_masked": "••••",
             "created_at": iso(r["created_at"])} for r in page]
    return data, (str(page[-1]["rid"]) if more else None)


@procedure("usp_Audit_Write")
def usp_audit_write(db, ctx, actor, role, action, target):
    db.conn.execute("INSERT INTO audit_log (actor, role, action, target, request_id, created_at) VALUES (?,?,?,?,?,?)",
                    (actor, role, action, target, ctx.request_id, db.clock.now()))


@procedure("usp_Outbox_ClaimDue")
def usp_outbox_claim_due(db, ctx, now):
    return [dict(r) for r in db.q("SELECT * FROM outbox WHERE status='pending' AND next_attempt_at<=? ORDER BY seq", now)]


@procedure("usp_Outbox_Record")
def usp_outbox_record(db, ctx, seq, status, attempts, next_attempt_at):
    db.conn.execute("UPDATE outbox SET status=?, attempts=?, next_attempt_at=? WHERE seq=?",
                    (status, attempts, next_attempt_at, seq))
