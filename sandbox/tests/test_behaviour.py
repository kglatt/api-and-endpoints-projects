"""Behaviour tests: the guarantees that the specs and READMEs promise, checked against the sandbox."""
from __future__ import annotations

import hmac
import hashlib
import json
import threading
import unittest

from support import START, Api, HarborPay, Receiver, sv

BULLETS = "••••"


class Base(unittest.TestCase):
    rate_limit = 1000

    def setUp(self):
        self.app = HarborPay(clock=sv.Clock(START), rate_limit=self.rate_limit).start()
        self.api = Api(self.app)
        self.tok = self.api.token()
        self.receivers = []

    def tearDown(self):
        for r in self.receivers:
            r.stop()
        self.app.stop()

    # helpers
    def count(self, table, where="1=1", *args):
        return self.app.db.one(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", *args)["n"]

    def webhook(self, codes=()):
        r = Receiver(codes)
        self.receivers.append(r)
        self.app.dispatcher.register("mer_204", r.url, "whsec_test")
        return r

    def refund(self, pid, amount, key=None, token=None):
        return self.api.ext("POST", f"/payments/{pid}/refunds", {"amount": amount, "reason": "other"},
                            token or self.tok, key or self.api.key())

    def approve(self, rid, user, *roles, decision="approve"):
        token = self.api.staff(user, *(roles or ("finance_approver",)))
        return self.api.internal("POST", f"/refunds/{rid}/approval", {"decision": decision}, token)

    def paid(self, amount=2499, **kw):
        r = self.api.pay(self.tok, amount, **kw)
        self.assertEqual(r.status, 201, r)
        return r.body


class Idempotency(Base):
    def test_a_replay_returns_the_original_result_and_charges_once(self):
        key = self.api.key()
        first, second = self.api.pay(self.tok, key=key), self.api.pay(self.tok, key=key)
        self.assertEqual((first.status, first.body), (second.status, second.body))
        self.assertEqual(second.headers.get("idempotent-replayed"), "true")
        self.assertEqual(self.count("payments"), 1)
        self.assertEqual(self.count("ledger_entries"), 4)      # authorized and captured, two entries each
        self.assertEqual(self.count("outbox"), 2)

    def test_the_same_key_with_a_different_body_is_a_conflict(self):
        key = self.api.key()
        self.api.pay(self.tok, 2499, key=key)
        r = self.api.pay(self.tok, 5000, key=key)
        self.assertEqual((r.status, r.body["error"]["code"]), (409, "idempotency_conflict"))
        self.assertEqual(self.count("payments"), 1)

    def test_concurrent_identical_requests_create_one_payment(self):
        key, results = self.api.key(), []
        threads = [threading.Thread(target=lambda: results.append(self.api.pay(self.tok, key=key))) for _ in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual({r.status for r in results}, {201})
        self.assertEqual(len({r.body["id"] for r in results}), 1)
        self.assertEqual(self.count("payments"), 1)

    def test_a_key_expires_after_24_hours(self):
        key = self.api.key()
        first = self.api.pay(self.tok, key=key).body
        self.app.clock.advance(24 * 3600 + 1)
        second = self.api.pay(self.api.token(), key=key).body          # tokens last an hour, so get a new one
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.count("payments"), 2)

    def test_the_key_is_required_and_has_a_length_range(self):
        body = {"amount": 2499, "currency": "USD", "payment_method_token": "pmt_test_ok"}
        for key in (None, "short", "x" * 65):
            r = self.api.ext("POST", "/payments", body, self.tok, key)
            self.assertEqual((r.status, r.body["error"]["param"]), (400, "Idempotency-Key"), key)

    def test_a_lock_timeout_is_retried_once_inside_the_service(self):
        self.app.faults.arm("lock_timeout", 1)
        self.assertEqual(self.api.pay(self.tok).status, 201)

    def test_a_second_lock_timeout_returns_503_and_the_retry_is_safe(self):
        key = self.api.key()
        self.app.faults.arm("lock_timeout", 2)
        r = self.api.pay(self.tok, key=key)
        self.assertEqual((r.status, r.body["error"]["code"]), (503, "service_unavailable"))
        self.assertTrue(r.headers["retry-after"].isdigit())
        self.assertEqual(self.count("payments"), 0)
        retry = self.api.pay(self.tok, key=key)
        self.assertEqual(retry.status, 201)
        self.assertEqual(self.api.pay(self.tok, key=key).body["id"], retry.body["id"])
        self.assertEqual(self.count("payments"), 1)

    def test_a_failure_after_the_key_is_reserved_resumes_the_same_payment(self):
        key = self.api.key()
        self.app.faults.arm("lock_timeout:usp_Payment_RecordAuthResult", 2)
        self.assertEqual(self.api.pay(self.tok, key=key).status, 503)
        reserved = self.app.db.one("SELECT id FROM payments")["id"]
        retry = self.api.pay(self.tok, key=key)
        self.assertEqual((retry.status, retry.body["id"]), (201, reserved))
        self.assertEqual(self.count("payments"), 1)


class Declines(Base):
    def test_every_decline_code_is_a_201_with_status_declined(self):
        for code in sv.DECLINE_CODES:
            body = self.paid(card=f"pmt_test_decline_{code}")
            self.assertEqual((body["status"], body["decline_code"], body["captured_amount"]), ("declined", code, 0), code)
        self.assertEqual(self.count("ledger_entries"), 0)          # nothing moved

    def test_a_raw_card_number_is_refused_and_never_echoed(self):
        r = self.api.pay(self.tok, card="4242424242424242")
        self.assertEqual((r.status, r.body["error"]["code"]), (422, "invalid_payment_method"))
        self.assertNotIn("4242424242424242", json.dumps(r.body))

    def test_amounts_must_be_integers_in_the_minor_unit(self):
        for bad in (24.99, "2499", True, 49):
            r = self.api.ext("POST", "/payments", {"amount": bad, "currency": "USD", "payment_method_token": "pmt_test_ok"},
                             self.tok, self.api.key())
            self.assertEqual((r.status, r.body["error"]["param"]), (400, "amount"), bad)


class CaptureAndRefund(Base):
    def test_authorize_then_capture_part_of_the_amount(self):
        pay = self.paid(2499, capture=False)
        self.assertEqual((pay["status"], pay["captured_amount"]), ("authorized", 0))
        r = self.api.ext("POST", f"/payments/{pay['id']}/capture", {"amount": 1000}, self.tok, self.api.key())
        self.assertEqual((r.status, r.body["status"], r.body["captured_amount"]), (200, "captured", 1000))
        again = self.api.ext("POST", f"/payments/{pay['id']}/capture", {}, self.tok, self.api.key())
        self.assertEqual((again.status, again.body["error"]["code"]), (422, "invalid_state"))

    def test_capture_cannot_exceed_the_authorized_amount(self):
        pay = self.paid(2499, capture=False)
        r = self.api.ext("POST", f"/payments/{pay['id']}/capture", {"amount": 2500}, self.tok, self.api.key())
        self.assertEqual((r.status, r.body["error"]["code"]), (422, "capture_exceeds_authorized"))

    def test_capture_without_a_body_takes_the_full_amount(self):
        pay = self.paid(2499, capture=False)
        r = self.api.ext("POST", f"/payments/{pay['id']}/capture", None, self.tok, self.api.key())
        self.assertEqual((r.status, r.body["captured_amount"]), (200, 2499))

    def test_refunds_follow_the_captured_amount(self):
        pid = self.paid(10_000)["id"]
        first = self.refund(pid, 4_000)
        self.assertEqual((first.status, first.body["status"]), (201, "succeeded"))
        self.assertEqual(self.api.ext("GET", f"/payments/{pid}", token=self.tok).body["status"], "partially_refunded")
        self.assertEqual(self.refund(pid, 6_001).body["error"]["code"], "refund_exceeds_captured")
        self.assertEqual(self.refund(pid, 6_000).status, 201)
        pay = self.api.ext("GET", f"/payments/{pid}", token=self.tok).body
        self.assertEqual((pay["status"], pay["refunded_amount"]), ("refunded", 10_000))
        self.assertEqual(self.refund(pid, 1).status, 422)

    def test_concurrent_refunds_never_exceed_the_captured_amount(self):
        pid, results = self.paid(10_000)["id"], []
        threads = [threading.Thread(target=lambda: results.append(self.refund(pid, 1_000))) for _ in range(30)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(r.status for r in results).count(201), 10)
        self.assertEqual(self.api.ext("GET", f"/payments/{pid}", token=self.tok).body["refunded_amount"], 10_000)
        total = self.app.db.one("SELECT SUM(amount) AS s FROM ledger_entries WHERE event='refunded' AND direction='debit'")["s"]
        self.assertEqual(total, 10_000)

    def test_a_large_refund_is_pending_until_a_finance_approver_decides(self):
        pid = self.paid(200_000)["id"]
        receiver = self.webhook()
        refund = self.refund(pid, 60_000)
        self.assertEqual((refund.status, refund.body["status"]), (201, "pending"))
        pay = self.api.ext("GET", f"/payments/{pid}", token=self.tok).body
        self.assertEqual((pay["status"], pay["refunded_amount"]), ("captured", 0))
        self.assertEqual(self.count("ledger_entries", "event='refunded'"), 0)
        done = self.approve(refund.body["id"], "bob")
        self.assertEqual((done.status, done.body["status"], done.body["approvals_received"]), (200, "succeeded", 1))
        pay = self.api.ext("GET", f"/payments/{pid}", token=self.tok).body
        self.assertEqual((pay["status"], pay["refunded_amount"]), ("partially_refunded", 60_000))
        self.app.dispatcher.run_once()
        self.assertIn("payment.refunded", [e["type"] for e in receiver.events()])

    def test_a_pending_refund_reserves_its_amount(self):
        pid = self.paid(100_000)["id"]
        self.assertEqual(self.refund(pid, 60_000).body["status"], "pending")
        self.assertEqual(self.refund(pid, 50_000).body["error"]["code"], "refund_exceeds_captured")

    def test_the_largest_refunds_need_two_different_approvers(self):
        pid = self.paid(1_000_000)["id"]
        rid = self.refund(pid, 300_000).body["id"]
        first = self.approve(rid, "bob")
        self.assertEqual((first.body["status"], first.body["approvals_received"], first.body["approvals_required"]), ("pending", 1, 2))
        self.assertEqual(self.approve(rid, "bob").status, 409)
        self.assertEqual(self.approve(rid, "carol").body["status"], "succeeded")

    def test_a_rejection_fails_the_refund_and_releases_the_amount(self):
        pid = self.paid(100_000)["id"]
        rid = self.refund(pid, 60_000).body["id"]
        self.assertEqual(self.approve(rid, "bob", decision="reject").body["status"], "failed")
        self.assertEqual(self.refund(pid, 100_000).status, 201)
        self.assertEqual(self.approve(rid, "carol").status, 409)          # no longer pending

    def test_an_approver_cannot_approve_a_refund_they_requested(self):
        pid = self.paid(100_000)["id"]
        rid = self.app.create_refund_as_staff("mer_204", pid, 60_000, "other", "bob")[2]["id"]
        blocked = self.approve(rid, "bob")
        self.assertEqual((blocked.status, blocked.body["error"]["code"]), (403, "approver_is_requester"))
        self.assertEqual(self.count("refund_approvals"), 0)
        self.assertEqual(self.approve(rid, "carol").body["status"], "succeeded")

    def test_only_finance_approvers_can_decide(self):
        rid = self.refund(self.paid(100_000)["id"], 60_000).body["id"]
        for roles in (("support",), ("finance",)):
            self.assertEqual(self.approve(rid, "dave", *roles).status, 403)
        self.assertEqual(self.api.internal("POST", f"/refunds/{rid}/approval", {"decision": "approve"}).status, 401)


class Atomicity(Base):
    def test_the_ledger_balances_for_every_payment(self):
        pid = self.paid(10_000)["id"]
        self.paid(5_000, card="pmt_test_decline_do_not_honor")
        self.paid(8_000, capture=False)
        self.refund(pid, 2_500)
        rows = self.app.db.q("SELECT payment_id, event, direction, SUM(amount) AS s FROM ledger_entries "
                             "GROUP BY payment_id, event, direction")
        sums = {(r["payment_id"], r["event"], r["direction"]): r["s"] for r in rows}
        for (payment, event, direction), total in sums.items():
            if direction == "debit":
                self.assertEqual(total, sums[(payment, event, "credit")], (payment, event))
        self.assertEqual(sums[(pid, "captured", "debit")], 10_000)
        self.assertEqual(sums[(pid, "refunded", "debit")], 2_500)

    def test_a_crash_inside_a_refund_procedure_rolls_everything_back(self):
        pid, key = self.paid(10_000)["id"], self.api.key()
        before = [self.count(t) for t in ("refunds", "ledger_entries", "outbox", "idempotency_keys")]
        self.app.faults.crash_in = "usp_Refund_Create"
        r = self.refund(pid, 1_000, key)
        self.assertEqual((r.status, r.body["error"]["code"]), (500, "internal_error"))
        self.assertIn("request_id", r.body["error"])
        self.assertEqual([self.count(t) for t in ("refunds", "ledger_entries", "outbox", "idempotency_keys")], before)
        self.assertEqual(self.api.ext("GET", f"/payments/{pid}", token=self.tok).body["refunded_amount"], 0)
        self.app.faults.crash_in = None
        self.assertEqual(self.refund(pid, 1_000, key).status, 201)          # the same key works afterwards

    def test_a_crash_while_recording_the_outcome_leaves_nothing_half_written(self):
        key = self.api.key()
        self.app.faults.crash_in = "usp_Payment_RecordAuthResult"
        self.assertEqual(self.api.pay(self.tok, key=key).status, 500)
        self.assertEqual((self.count("ledger_entries"), self.count("outbox")), (0, 0))
        self.app.faults.crash_in = None
        retry = self.api.pay(self.tok, key=key)
        self.assertEqual(retry.status, 201)
        self.assertEqual((self.count("payments"), self.count("outbox")), (1, 2))


class AuthAndTenancy(Base):
    def test_a_merchant_cannot_read_or_change_another_merchants_payment(self):
        pid = self.paid(2499, card="pmt_test_decline_do_not_honor")["id"]
        other = self.api.token("client_other", "other_secret")
        for method, path, body in (("GET", f"/payments/{pid}", None), ("POST", f"/payments/{pid}/capture", {}),
                                   ("POST", f"/payments/{pid}/refunds", {"amount": 1, "reason": "other"}),
                                   ("GET", f"/payments/{pid}/decline-insight", None)):
            r = self.api.ext(method, path, body, other, self.api.key() if method == "POST" else None)
            self.assertEqual((r.status, r.body["error"]["code"]), (404, "not_found"), path)

    def test_the_token_endpoint_checks_the_client_and_the_scope(self):
        base = {"grant_type": "client_credentials"}
        post = lambda body: __import__("support").http("POST", self.app.external_url + "/oauth/token", body,  # noqa: E731
                                                       {"Content-Type": "application/json"})
        self.assertEqual(post({**base, "client_id": "client_demo", "client_secret": "nope"}).status, 401)
        self.assertEqual(post({**base, "client_id": "client_readonly", "client_secret": "ro_secret", "scope": "payments:write"}).status, 400)
        ok = post({**base, "client_id": "client_demo", "client_secret": "demo_secret", "scope": "payments:read"})
        self.assertEqual((ok.status, ok.body["expires_in"], ok.body["scope"]), (200, 3600, "payments:read"))

    def test_scopes_are_enforced(self):
        read_only = self.api.token("client_readonly", "ro_secret")
        denied = self.api.pay(read_only)
        self.assertEqual((denied.status, denied.body["error"]["code"]), (401, "insufficient_scope"))
        pid = self.paid()["id"]
        self.assertEqual(self.api.ext("GET", f"/payments/{pid}", token=read_only).status, 200)

    def test_tokens_expire_after_an_hour(self):
        pid = self.paid()["id"]
        self.app.clock.advance(3601)
        r = self.api.ext("GET", f"/payments/{pid}", token=self.tok)
        self.assertEqual((r.status, r.body["error"]["code"]), (401, "token_expired"))

    def test_a_made_up_token_is_rejected(self):
        self.assertEqual(self.api.ext("GET", "/payments/pay_1", token="hp_tok_nope").status, 401)


class RateLimit(Base):
    rate_limit = 3

    def test_the_limit_reports_what_is_left_and_when_to_retry(self):
        pid = None
        remaining = []
        for _ in range(3):
            r = self.api.ext("GET", "/payments/pay_1", token=self.tok)
            remaining.append(r.headers["ratelimit-remaining"])
        self.assertEqual(remaining, ["2", "1", "0"])
        blocked = self.api.ext("GET", "/payments/pay_1", token=self.tok)
        self.assertEqual((blocked.status, blocked.body["error"]["code"]), (429, "rate_limited"))
        self.assertTrue(1 <= int(blocked.headers["retry-after"]) <= 60)
        self.app.clock.advance(int(blocked.headers["retry-after"]))
        self.assertEqual(self.api.ext("GET", "/payments/pay_1", token=self.tok).status, 404)   # allowed again


class DeclineInsight(Base):
    def insight(self, code):
        pid = self.paid(card=f"pmt_test_decline_{code}")["id"]
        r = self.api.ext("GET", f"/payments/{pid}/decline-insight", token=self.tok)
        self.assertEqual(r.status, 200, r)
        return r.body

    def test_rules_decide_the_category_the_action_and_whether_a_retry_is_safe(self):
        for code in sv.DECLINE_CODES:
            body, rule = self.insight(code), sv.DECLINE_RULES[code]
            self.assertEqual((body["category"], body["recommended_action"], body["retry_safe"]), rule, code)
            if body["category"] in ("hard_decline", "fraud_risk"):
                self.assertFalse(body["retry_safe"], code)       # the spec's invariant
            self.assertEqual((body["generated_by"], body["model_version"]), ("ai_assisted", "explainer-2026-01"))

    def test_the_explainer_sees_only_the_code_and_the_category(self):
        self.insight("insufficient_funds")
        self.assertEqual(self.app.explainer.calls, [{"decline_code": "insufficient_funds", "category": "soft_decline"}])

    def test_if_the_model_is_down_a_stored_template_is_returned(self):
        self.app.faults.explainer_mode = "down"
        body = self.insight("do_not_honor")
        self.assertEqual(body["generated_by"], "rules_only")
        self.assertNotIn("model_version", body)
        self.assertEqual(body["explanation"], sv.TEMPLATES["soft_decline"])

    def test_the_model_cannot_change_the_rules(self):
        self.app.faults.explainer_mode = "overreach"
        body = self.insight("suspected_fraud")
        self.assertEqual((body["category"], body["recommended_action"], body["retry_safe"]), ("fraud_risk", "do_not_retry", False))

    def test_an_explanation_that_fails_validation_is_replaced(self):
        self.app.faults.explainer_mode = "leaky"
        body = self.insight("expired_card")
        self.assertEqual(body["generated_by"], "rules_only")
        self.assertNotIn("4111", body["explanation"])


class Webhooks(Base):
    def test_events_are_signed_with_hmac_sha256_of_the_raw_body(self):
        receiver = self.webhook()
        self.paid()
        self.app.dispatcher.run_once()
        self.assertEqual(len(receiver.received), 2)
        for hit in receiver.received:
            good = hmac.new(b"whsec_test", hit["raw"], hashlib.sha256).hexdigest()
            self.assertTrue(hmac.compare_digest(good, hit["signature"]))
            bad = hmac.new(b"wrong", hit["raw"], hashlib.sha256).hexdigest()
            self.assertFalse(hmac.compare_digest(bad, hit["signature"]))

    def test_a_capture_emits_authorized_then_captured_snapshots(self):
        receiver = self.webhook()
        self.paid()
        self.app.dispatcher.run_once()
        events = receiver.events()
        self.assertEqual([e["type"] for e in events], ["payment.authorized", "payment.captured"])
        self.assertEqual([e["data"]["status"] for e in events], ["authorized", "captured"])
        self.assertEqual(len({e["id"] for e in events}), 2)

    def test_failed_deliveries_back_off_and_then_succeed(self):
        receiver = self.webhook([500, 500])
        self.paid(card="pmt_test_decline_do_not_honor")          # one event
        self.app.dispatcher.run_once()
        self.app.dispatcher.run_once()                            # not due yet
        self.assertEqual(len(receiver.received), 1)
        self.app.clock.advance(60)
        self.app.dispatcher.run_once()
        self.app.clock.advance(119)
        self.app.dispatcher.run_once()                            # still 1 second early
        self.assertEqual(len(receiver.received), 2)
        self.app.clock.advance(1)
        self.app.dispatcher.run_once()
        self.assertEqual([a["attempt"] for a in self.app.dispatcher.attempt_log], [1, 2, 3])
        self.assertEqual([a["ok"] for a in self.app.dispatcher.attempt_log], [False, False, True])
        self.app.clock.advance(3600)
        self.app.dispatcher.run_once()
        self.assertEqual(len(receiver.received), 3)               # delivered once it succeeded

    def test_events_can_repeat_so_consumers_deduplicate_by_event_id(self):
        receiver = self.webhook()
        self.app.faults.arm("duplicate_delivery", 1)
        self.paid(card="pmt_test_decline_do_not_honor")
        self.app.dispatcher.run_once()
        ids = [e["id"] for e in receiver.events()]
        self.assertEqual((len(ids), len(set(ids))), (2, 1))

    def test_delivery_stops_after_72_hours(self):
        receiver = self.webhook([500] * 200)
        self.paid(card="pmt_test_decline_do_not_honor")
        for _ in range(40):
            self.app.dispatcher.run_once()
            self.app.clock.advance(3 * 3600)
        self.assertEqual(self.app.db.one("SELECT status FROM outbox")["status"], "dead")
        attempts = len(receiver.received)
        self.app.clock.advance(24 * 3600)
        self.app.dispatcher.run_once()
        self.assertEqual(len(receiver.received), attempts)

    def test_events_wait_for_an_endpoint_instead_of_being_lost(self):
        self.paid(card="pmt_test_decline_do_not_honor")
        self.app.dispatcher.run_once()
        receiver = self.webhook()
        self.app.dispatcher.run_once()
        self.assertEqual([e["type"] for e in receiver.events()], ["payment.declined"])


class InternalServices(Base):
    def test_the_risk_timeout_applies_the_fallback_and_records_it(self):
        self.app.faults.risk_delay_s = 0.7
        body = self.paid()
        self.assertEqual(body["status"], "captured")             # checkout is not blocked
        self.assertEqual(self.app.risk_fallbacks, 1)
        row = self.app.db.one("SELECT risk_decision, risk_fallback_used FROM payments")
        self.assertEqual((row["risk_decision"], row["risk_fallback_used"]), ("review", 1))

    def test_a_known_bad_fingerprint_is_blocked_before_the_acquirer(self):
        body = self.paid(card="pmt_test_bad")
        self.assertEqual((body["status"], body["decline_code"]), ("declined", "suspected_fraud"))
        create = [e for e in self.app.log if e.get("operation") == "createPayment"][-1]
        self.assertNotIn("ext:acquirer", create["trace"])

    def test_one_request_id_follows_the_request_into_the_risk_service(self):
        self.paid()
        create = [e for e in self.app.log if e.get("operation") == "createPayment"][-1]
        risk = [e for e in self.app.log if e.get("operation") == "createRiskAssessment"][-1]
        self.assertEqual(create["request_id"], risk["request_id"])

    def test_reason_codes_come_from_the_enumerated_list(self):
        enum = {"velocity_exceeded", "device_mismatch", "high_amount", "country_mismatch", "known_bad_fingerprint"}
        body = {"payment_id": "pay_1", "merchant_id": "mer_204", "amount": 2_000_000, "currency": "USD", "ip_country": "FR",
                "payment_method_fingerprint": "fp_bad"}
        r = self.api.internal("POST", "/risk/assessments", body, self.app.payments_service_token)
        self.assertEqual(r.body["decision"], "block")
        self.assertTrue(set(r.body["reason_codes"]) <= enum and len(r.body["reason_codes"]) == 3)

    def test_service_tokens_are_scoped_to_what_the_caller_needs(self):
        pid = self.paid()["id"]
        payments_service = self.app.payments_service_token
        self.assertEqual(self.api.internal("GET", f"/ledger/payments/{pid}/entries", token=payments_service).status, 403)
        self.assertEqual(self.api.internal("GET", "/payments", token=payments_service).status, 403)
        ledger = self.app.auth.issue_service_token("ledger-consumer", ["ledger:read"])
        self.assertEqual(self.api.internal("GET", f"/ledger/payments/{pid}/entries", token=ledger).status, 200)

    def test_search_results_are_masked_and_every_call_is_audited(self):
        self.paid()
        erin = self.api.staff("erin", "support")
        r = self.api.internal("GET", "/payments", token=erin, request_id="req_audit_1")
        self.assertEqual([p["card_last4_masked"] for p in r.body["data"]], [BULLETS])
        audit = self.app.db.one("SELECT * FROM audit_log WHERE request_id='req_audit_1'")
        self.assertEqual((audit["actor"], audit["role"], audit["action"]), ("erin", "support", "payments.search"))
        self.assertIsNotNone(audit["created_at"])

    def test_search_pages_have_no_gaps_or_repeats(self):
        ids = [self.paid(amount=1000 + i)["id"] for i in range(7)]
        erin, seen, cursor = self.api.staff("erin", "support"), [], None
        while True:
            r = self.api.internal("GET", "/payments?limit=3" + (f"&cursor={cursor}" if cursor else ""), token=erin)
            seen += [p["id"] for p in r.body["data"]]
            cursor = r.body["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen, ids)

    def test_search_filters_and_limits(self):
        self.paid()
        declined = self.paid(card="pmt_test_decline_do_not_honor")["id"]
        erin = self.api.staff("erin", "support")
        r = self.api.internal("GET", "/payments?status=declined", token=erin)
        self.assertEqual([p["id"] for p in r.body["data"]], [declined])
        self.assertEqual(self.api.internal("GET", "/payments?merchant_id=mer_999", token=erin).body["data"], [])
        self.assertEqual(self.api.internal("GET", "/payments?limit=101", token=erin).status, 400)
        self.assertEqual(self.api.internal("GET", "/payments?created_from=2026-01-15T14:00:00Z&created_to=2026-01-15T13:00:00Z", token=erin).body["data"], [])

    def test_the_ledger_is_readable_by_finance_staff(self):
        pid = self.paid()["id"]
        r = self.api.internal("GET", f"/ledger/payments/{pid}/entries", token=self.api.staff("dave", "finance"))
        self.assertEqual([e["event"] for e in r.body["entries"]], ["authorized"] * 2 + ["captured"] * 2)


class Observability(Base):
    def test_every_error_carries_the_request_id_that_the_response_header_shows(self):
        samples = [self.api.ext("GET", "/payments/pay_1"), self.api.ext("GET", "/payments/pay_1", token=self.tok),
                   self.api.pay(self.tok, amount=1), self.api.internal("GET", "/payments", token=None)]
        for r in samples:
            self.assertGreaterEqual(r.status, 400)
            self.assertEqual(r.body["error"]["request_id"], r.headers["x-request-id"])


if __name__ == "__main__":
    unittest.main()
