#!/usr/bin/env python3
"""Mutation checks: break the sandbox or a spec in one specific way and require the tests to notice.

Passing tests prove little unless they can fail. Each case copies the sandbox and the two specs to a
temporary folder, applies one change, runs the suite there, and requires the named test to fail.
Needs: pip install pyyaml jsonschema
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SPECS = ["projects/01-external-merchant-payments-api/openapi.yaml",
         "projects/02-internal-service-and-admin-apis/openapi-internal.yaml"]

# (name, file relative to the repo root, old text, new text, test that must fail)
MUTATIONS = [
    ("Replays are not recognised", "sandbox/harborpay/db.py",
     'row = db.one("SELECT * FROM idempotency_keys WHERE merchant_id=? AND key=?", merchant_id, key)',
     "row = None", "test_a_replay_returns_the_original_result_and_charges_once"),
    ("A key reused with a different body is accepted", "sandbox/harborpay/db.py",
     'if row["fingerprint"] != fp:', "if False:", "test_the_same_key_with_a_different_body_is_a_conflict"),
    ("Keys never expire", "sandbox/harborpay/db.py",
     "db.clock.now() - row[\"created_at\"] > IDEMPOTENCY_TTL", "False", "test_a_key_expires_after_24_hours"),
    ("A lock timeout is not retried inside the service", "sandbox/harborpay/server.py",
     "        except dbm.LockTimeout:\n            return fn(self.db, *args)", "        except dbm.LockTimeout:\n            raise",
     "test_a_lock_timeout_is_retried_once_inside_the_service"),
    ("Refunds can exceed the captured amount", "sandbox/harborpay/db.py",
     'if pay["refunded_amount"] + pending + amount > pay["captured_amount"]:', "if False:",
     "test_refunds_follow_the_captured_amount"),
    ("Pending refunds do not reserve their amount", "sandbox/harborpay/db.py",
     "pay[\"refunded_amount\"] + pending + amount", "pay[\"refunded_amount\"] + amount",
     "test_a_pending_refund_reserves_its_amount"),
    ("One merchant can read another's payment", "sandbox/harborpay/db.py",
     'if row is None or row["merchant_id"] != merchant_id or row["status"] == "pending":',
     'if row is None or row["status"] == "pending":', "test_a_merchant_cannot_read_or_change_another_merchants_payment"),
    ("The requester can approve their own refund", "sandbox/harborpay/db.py",
     'if ref["requested_by"] == f"staff:{approver}":', "if False:", "test_an_approver_cannot_approve_a_refund_they_requested"),
    ("A second approval is not required for the largest refunds", "sandbox/harborpay/db.py",
     "(2 if amount > merchant[\"senior_threshold\"] else 1)", "1", "test_the_largest_refunds_need_two_different_approvers"),
    ("A failed procedure still commits", "sandbox/harborpay/db.py",
     '                    if db.faults.crash_in == name:\n                        raise Crash(name)\n                    db.conn.execute("COMMIT")',
     '                    db.conn.execute("COMMIT")\n                    if db.faults.crash_in == name:\n                        raise Crash(name)',
     "test_a_crash_inside_a_refund_procedure_rolls_everything_back"),
    ("A response carries a property the spec does not declare", "sandbox/harborpay/db.py",
     '"decline_code": row["decline_code"], "description": row["description"],\n            "created_at": iso(row["created_at"])}',
     '"decline_code": row["decline_code"], "description": row["description"],\n            "merchant_id": row["merchant_id"], "created_at": iso(row["created_at"])}',
     "test_no_response_has_an_undeclared_property"),
    ("A 429 has no Retry-After header", "sandbox/harborpay/server.py",
     'headers={"Retry-After": retry}', "headers={}", "test_every_declared_response_header_is_present"),
    ("The decline insight lets a hard decline be retried", "sandbox/harborpay/services.py",
     '"expired_card": ("hard_decline", "ask_customer_to_fix_details", False)',
     '"expired_card": ("hard_decline", "ask_customer_to_fix_details", True)',
     "test_rules_decide_the_category_the_action_and_whether_a_retry_is_safe"),
    ("The model can change the recommended action", "sandbox/harborpay/services.py",
     'out.update(explanation=text, generated_by="ai_assisted"', 'out.update(**reply, generated_by="ai_assisted"',
     "test_the_model_cannot_change_the_rules"),
    ("Search results are not masked", "sandbox/harborpay/db.py",
     '"card_last4_masked": "\u2022\u2022\u2022\u2022"', '"card_last4_masked": "4242"',
     "test_search_results_are_masked_and_every_call_is_audited"),
    ("The risk fallback lets the payment through unrecorded", "sandbox/harborpay/server.py",
     'return "review", True', 'return "allow", False', "test_the_risk_timeout_applies_the_fallback_and_records_it"),
    ("Webhooks are signed with the wrong key", "sandbox/harborpay/services.py",
     "return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()", "return hmac.new(b'x', raw, hashlib.sha256).hexdigest()",
     "test_events_are_signed_with_hmac_sha256_of_the_raw_body"),
    ("Failed webhooks are never retried with backoff", "sandbox/harborpay/services.py",
     "wait = min(60 * 2 ** (attempts - 1), 6 * 3600)", "wait = 0", "test_failed_deliveries_back_off_and_then_succeed"),
    ("The spec drops a documented status", "projects/01-external-merchant-payments-api/openapi.yaml",
     "                $ref: '#/components/schemas/Payment'\n        '400':\n          $ref: '#/components/responses/BadRequest'\n        '401':",
     "                $ref: '#/components/schemas/Payment'\n        '401':",
     "test_the_sandbox_only_returns_statuses_the_spec_documents"),
    ("The spec changes an enum the sandbox returns", "projects/01-external-merchant-payments-api/openapi.yaml",
     "enum: [authorized, captured, declined, partially_refunded, refunded]",
     "enum: [authorized, captured, declined, refunded]", "test_every_response_matches_its_documented_schema"),
    ("The spec invents a status the sandbox never returns", "projects/02-internal-service-and-admin-apis/openapi-internal.yaml",
     "        '404':\n          $ref: '#/components/responses/NotFound'\n        '409':\n          description: The refund is no longer pending",
     "        '404':\n          $ref: '#/components/responses/NotFound'\n        '410':\n          $ref: '#/components/responses/NotFound'\n        '409':\n          description: The refund is no longer pending",
     "test_every_documented_status_was_exercised"),
]


def run_suite(workdir: Path) -> str:
    proc = subprocess.run([sys.executable, str(workdir / "sandbox" / "run_tests.py")], capture_output=True, text=True,
                          cwd=workdir, timeout=300)
    return proc.stdout + proc.stderr, proc.returncode


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="sandbox_mut_"))
    failures, total = [], 0
    try:
        base = tmp / "base"
        shutil.copytree(HERE, base / "sandbox", ignore=shutil.ignore_patterns("__pycache__"))
        for spec in SPECS:
            (base / spec).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / spec, base / spec)
        out, code = run_suite(base)
        total += 1
        ok = code == 0
        print(f"{'The unchanged sandbox passes every test':<70} {'ok' if ok else 'FAILED'}")
        if not ok:
            failures.append("unchanged")
            print(out[-1500:])
        for name, rel, old, new, test in MUTATIONS:
            work = tmp / re.sub(r"\W+", "_", name)
            shutil.copytree(base, work)
            target = work / rel
            text = target.read_text(encoding="utf-8")
            if text.count(old) != 1:
                print(f"{name:<70} FAILED  (the text to change appears {text.count(old)} times)")
                failures.append(name)
                total += 1
                continue
            target.write_text(text.replace(old, new), encoding="utf-8")
            out, code = run_suite(work)
            caught = code != 0 and re.search(rf"(FAIL|ERROR): {test}\b", out) is not None
            total += 1
            print(f"{name:<70} {'ok' if caught else 'FAILED'}")
            if not caught:
                failures.append(name)
                print(f"   expected {test} to fail; exit code {code}")
            shutil.rmtree(work, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{total - len(failures)}/{total} checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
