"""Contract tests: every documented response of both OpenAPI specs, checked against the running sandbox.

The scenario below makes the sandbox return each documented (operation, status) pair. Then:
  1. every response body validates against the schema the spec declares for that status,
  2. no response carries a property the schema does not declare,
  3. every declared response header is present,
  4. the sandbox never returns a status the spec does not document for that operation,
  5. every documented (operation, status) pair was exercised,
  6. the examples inside the specs validate against their own schemas,
  7. webhook payloads validate against the WebhookEvent schema.
"""
from __future__ import annotations

import unittest

from support import (EXTERNAL_SPEC, INTERNAL_SPEC, START, Api, HarborPay, Receiver, load_spec, operations, resolve,
                     snapshot, sv, undocumented_fields, validator)

SPECS = {"external": load_spec(EXTERNAL_SPEC), "internal": load_spec(INTERNAL_SPEC)}
OBSERVATIONS: list[dict] = []
SNAPSHOT: dict = {}   # what the scenario made the sandbox do, read by projects/03 lineage check


def observe(surface, op, resp):
    OBSERVATIONS.append({"surface": surface, "op": op, "status": resp.status, "body": resp.body, "headers": resp.headers})
    return resp


def run_scenarios():
    """Drive both APIs so that each documented status appears at least once."""
    app = HarborPay(clock=sv.Clock(START)).start()
    api = Api(app)
    tok = api.token()
    ext = lambda op, r: observe("external", op, r)  # noqa: E731
    internal = lambda op, r: observe("internal", op, r)  # noqa: E731

    # createPayment
    captured = ext("createPayment", api.pay(tok))
    declined = ext("createPayment", api.pay(tok, card="pmt_test_decline_insufficient_funds"))
    authorized = api.pay(tok, amount=100_000, capture=False).body
    big = api.pay(tok, amount=100_000).body
    ext("createPayment", api.ext("POST", "/payments", {"currency": "USD"}, tok, api.key()))
    ext("createPayment", api.ext("POST", "/payments", {"amount": 2499, "currency": "USD", "payment_method_token": "pmt_test_ok"}, None, api.key()))
    key = api.key()
    api.pay(tok, key=key)
    ext("createPayment", api.pay(tok, amount=5000, key=key))
    ext("createPayment", api.ext("POST", "/payments", {"amount": 2499, "currency": "JPY", "payment_method_token": "pmt_test_ok"}, tok, api.key()))
    app.faults.arm("lock_timeout", 2)
    ext("createPayment", api.pay(tok))

    # getPayment
    ext("getPayment", api.ext("GET", f"/payments/{captured.body['id']}", token=tok))
    ext("getPayment", api.ext("GET", f"/payments/{captured.body['id']}"))
    ext("getPayment", api.ext("GET", "/payments/pay_missing", token=tok))

    # capturePayment
    ext("capturePayment", api.ext("POST", f"/payments/{authorized['id']}/capture", {"amount": 40_000}, tok, api.key()))
    ext("capturePayment", api.ext("POST", f"/payments/{authorized['id']}/capture", {"amount": "all"}, tok, api.key()))
    ext("capturePayment", api.ext("POST", f"/payments/{authorized['id']}/capture", {}, None, api.key()))
    ext("capturePayment", api.ext("POST", "/payments/pay_missing/capture", {}, tok, api.key()))
    key = api.key()
    fresh = api.pay(tok, capture=False).body
    api.ext("POST", f"/payments/{fresh['id']}/capture", {"amount": 100}, tok, key)
    ext("capturePayment", api.ext("POST", f"/payments/{fresh['id']}/capture", {"amount": 200}, tok, key))
    ext("capturePayment", api.ext("POST", f"/payments/{declined.body['id']}/capture", {}, tok, api.key()))
    app.faults.arm("lock_timeout", 2)
    ext("capturePayment", api.ext("POST", f"/payments/{fresh['id']}/capture", {}, tok, api.key()))

    # createRefund (a refund above the review threshold is pending until an approver decides)
    ext("createRefund", api.ext("POST", f"/payments/{captured.body['id']}/refunds", {"amount": 500, "reason": "duplicate"}, tok, api.key()))
    ext("createRefund", api.ext("POST", f"/payments/{captured.body['id']}/refunds", {"amount": 500, "reason": "because"}, tok, api.key()))
    ext("createRefund", api.ext("POST", f"/payments/{captured.body['id']}/refunds", {"amount": 500, "reason": "duplicate"}, None, api.key()))
    ext("createRefund", api.ext("POST", "/payments/pay_missing/refunds", {"amount": 500, "reason": "duplicate"}, tok, api.key()))
    key = api.key()
    pending = api.ext("POST", f"/payments/{big['id']}/refunds", {"amount": 60_000, "reason": "other"}, tok, key)
    ext("createRefund", pending)
    ext("createRefund", api.ext("POST", f"/payments/{big['id']}/refunds", {"amount": 61_000, "reason": "other"}, tok, key))
    ext("createRefund", api.ext("POST", f"/payments/{captured.body['id']}/refunds", {"amount": 9_999_999, "reason": "other"}, tok, api.key()))
    app.faults.arm("lock_timeout", 2)
    ext("createRefund", api.ext("POST", f"/payments/{captured.body['id']}/refunds", {"amount": 500, "reason": "other"}, tok, api.key()))

    # getDeclineInsight
    ext("getDeclineInsight", api.ext("GET", f"/payments/{declined.body['id']}/decline-insight", token=tok))
    ext("getDeclineInsight", api.ext("GET", f"/payments/{declined.body['id']}/decline-insight"))
    ext("getDeclineInsight", api.ext("GET", "/payments/pay_missing/decline-insight", token=tok))
    ext("getDeclineInsight", api.ext("GET", f"/payments/{captured.body['id']}/decline-insight", token=tok))

    # 429 for every merchant operation, from a sandbox whose limit is zero
    limited = HarborPay(clock=sv.Clock(START), rate_limit=0).start()
    lapi = Api(limited)
    ltok = lapi.token()
    for op, method, path, body in (
            ("createPayment", "POST", "/payments", {"amount": 2499, "currency": "USD", "payment_method_token": "pmt_test_ok"}),
            ("getPayment", "GET", "/payments/pay_1", None), ("capturePayment", "POST", "/payments/pay_1/capture", {}),
            ("createRefund", "POST", "/payments/pay_1/refunds", {"amount": 1, "reason": "other"}),
            ("getDeclineInsight", "GET", "/payments/pay_1/decline-insight", None)):
        ext(op, lapi.ext(method, path, body, ltok, lapi.key() if method == "POST" else None))
    limited.stop()

    # internal: createRiskAssessment
    svc, support = app.payments_service_token, api.staff("erin", "support")
    finance, approver = api.staff("dave", "finance"), api.staff("bob", "finance_approver")
    risk = {"payment_id": "pay_1", "merchant_id": "mer_204", "amount": 2499, "currency": "USD"}
    internal("createRiskAssessment", api.internal("POST", "/risk/assessments", risk, svc))
    internal("createRiskAssessment", api.internal("POST", "/risk/assessments", risk, svc, request_id=None))
    internal("createRiskAssessment", api.internal("POST", "/risk/assessments", risk, None))
    internal("createRiskAssessment", api.internal("POST", "/risk/assessments", risk, support))
    internal("createRiskAssessment", api.internal("POST", "/risk/assessments", {**risk, "amount": 0}, svc))

    # listLedgerEntries
    path = f"/ledger/payments/{captured.body['id']}/entries"
    internal("listLedgerEntries", api.internal("GET", path, token=finance))
    internal("listLedgerEntries", api.internal("GET", path, token=finance, request_id=None))
    internal("listLedgerEntries", api.internal("GET", path, token=None))
    internal("listLedgerEntries", api.internal("GET", path, token=support))
    internal("listLedgerEntries", api.internal("GET", "/ledger/payments/pay_missing/entries", token=finance))

    # searchPayments
    internal("searchPayments", api.internal("GET", "/payments?limit=2", token=support))
    internal("searchPayments", api.internal("GET", "/payments?limit=0", token=support))
    internal("searchPayments", api.internal("GET", "/payments", token=None))
    internal("searchPayments", api.internal("GET", "/payments", token=approver))

    # decideRefundApproval
    rid = pending.body["id"]
    internal("decideRefundApproval", api.internal("POST", f"/refunds/{rid}/approval", {"decision": "maybe"}, approver))
    internal("decideRefundApproval", api.internal("POST", f"/refunds/{rid}/approval", {"decision": "approve"}, None))
    internal("decideRefundApproval", api.internal("POST", f"/refunds/{rid}/approval", {"decision": "approve"}, support))
    internal("decideRefundApproval", api.internal("POST", "/refunds/ref_missing/approval", {"decision": "approve"}, approver))
    internal("decideRefundApproval", api.internal("POST", f"/refunds/{rid}/approval", {"decision": "approve", "note": "ok"}, approver))
    ext("getPayment", api.ext("GET", f"/payments/{big['id']}", token=tok))        # now partially_refunded
    internal("decideRefundApproval", api.internal("POST", f"/refunds/{rid}/approval", {"decision": "approve"}, api.staff("carol", "finance_approver")))

    # webhooks
    receiver = Receiver()
    app.dispatcher.register("mer_204", receiver.url, "whsec_test")
    app.dispatcher.run_once()
    events = receiver.events()
    receiver.stop()
    SNAPSHOT.update(snapshot(app))
    app.stop()
    return events


EVENTS: list[dict] = []


def setUpModule():
    EVENTS.extend(run_scenarios())


def response_schema(spec, op_id, status):
    for _, _, _, op in operations(spec):
        if op["operationId"] == op_id:
            resp = op["responses"].get(str(status))
            if resp is None:
                return None, None
            resolved = resolve(resp, spec)
            media = (resolved.get("content") or {}).get("application/json")
            return (media or {}).get("schema"), resolved.get("headers") or {}
    raise KeyError(op_id)


class ContractTests(unittest.TestCase):
    def test_every_response_matches_its_documented_schema(self):
        problems = []
        for o in OBSERVATIONS:
            spec = SPECS[o["surface"]]
            schema, _ = response_schema(spec, o["op"], o["status"])
            if schema is None:
                continue
            for err in validator(schema).iter_errors(o["body"]):
                problems.append(f"{o['op']} {o['status']}: {err.message}")
        self.assertEqual(problems, [])

    def test_no_response_has_an_undeclared_property(self):
        problems = []
        for o in OBSERVATIONS:
            schema, _ = response_schema(SPECS[o["surface"]], o["op"], o["status"])
            if schema is not None:
                problems += [f"{o['op']} {o['status']}: {p}" for p in undocumented_fields(o["body"], schema)]
        self.assertEqual(problems, [])

    def test_every_declared_response_header_is_present(self):
        problems = []
        for o in OBSERVATIONS:
            _, headers = response_schema(SPECS[o["surface"]], o["op"], o["status"])
            for name, header in (headers or {}).items():
                value = o["headers"].get(name.lower())
                if value is None:
                    problems.append(f"{o['op']} {o['status']}: missing {name}")
                elif header["schema"]["type"] == "integer" and not value.isdigit():
                    problems.append(f"{o['op']} {o['status']}: {name}={value!r} is not an integer")
        self.assertEqual(problems, [])

    def test_the_sandbox_only_returns_statuses_the_spec_documents(self):
        problems = []
        for o in OBSERVATIONS:
            for _, _, _, op in operations(SPECS[o["surface"]]):
                if op["operationId"] == o["op"] and str(o["status"]) not in op["responses"]:
                    problems.append(f"{o['op']} returned undocumented {o['status']}")
        self.assertEqual(sorted(set(problems)), [])

    def test_every_documented_status_was_exercised(self):
        seen = {(o["surface"], o["op"], str(o["status"])) for o in OBSERVATIONS}
        missing = [f"{surface} {op['operationId']} {status}"
                   for surface, spec in SPECS.items() for _, _, _, op in operations(spec)
                   for status in op["responses"] if (surface, op["operationId"], status) not in seen]
        self.assertEqual(missing, [])

    def test_examples_in_the_specs_validate_against_their_own_schemas(self):
        problems, count = [], 0
        for surface, spec in SPECS.items():
            for _, _, _, op in operations(spec):
                resolved = resolve(op, spec)
                media = [(m, "request") for m in [(resolved.get("requestBody") or {}).get("content", {}).get("application/json")] if m]
                for status, resp in resolved["responses"].items():
                    media += [(m, f"response {status}") for m in [(resp.get("content") or {}).get("application/json")] if m]
                for m, where in media:
                    for name, ex in (m.get("examples") or {}).items():
                        count += 1
                        problems += [f"{op['operationId']} {where} example {name}: {e.message}"
                                     for e in validator(m["schema"]).iter_errors(ex["value"])]
        self.assertGreater(count, 3)
        self.assertEqual(problems, [])

    def test_webhook_events_match_the_webhook_schema(self):
        spec = SPECS["external"]
        schema = resolve(spec["webhooks"]["payment.updated"]["post"]["requestBody"]["content"]["application/json"]["schema"], spec)
        self.assertGreaterEqual(len(EVENTS), 4)
        problems = []
        for event in EVENTS:
            problems += [e.message for e in validator(schema).iter_errors(event)]
            problems += undocumented_fields(event, schema)
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
