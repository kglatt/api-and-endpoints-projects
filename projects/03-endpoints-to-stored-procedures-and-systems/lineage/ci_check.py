#!/usr/bin/env python3
"""Mutation checks for the lineage map: change one thing in a scratch copy and require check_lineage.py to notice.

A drift check that cannot fail proves nothing. Each case copies the sandbox, the two specs and the lineage folder
to a temporary directory, makes one change that a real edit could make, runs the check there, and requires it to
fail with the message that names the problem.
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
ROOT = HERE.parents[2]
LINEAGE = "projects/03-endpoints-to-stored-procedures-and-systems/lineage"
EXTERNAL = "projects/01-external-merchant-payments-api/openapi.yaml"
INTERNAL = "projects/02-internal-service-and-admin-apis/openapi-internal.yaml"

# (what someone might change, file, old text, new text, text the failure must contain)
MUTATIONS = [
    ("An endpoint stops using a procedure in the map", f"{LINEAGE}/lineage.yaml",
     "  getPayment:\n    procedures: [usp_Payment_Get]", "  getPayment:\n    procedures: []",
     "getPayment procedures"),
    ("The map forgets that a procedure writes the ledger", f"{LINEAGE}/lineage.yaml",
     "    writes: [idempotency_keys, ledger_entries, outbox, payments]\n    emits: [payment.captured]",
     "    writes: [idempotency_keys, outbox, payments]\n    emits: [payment.captured]",
     "usp_Payment_Capture writes"),
    ("The map forgets an outside call", f"{LINEAGE}/lineage.yaml",
     "    calls: [ext:acquirer, internal:createRiskAssessment]", "    calls: [ext:acquirer]",
     "createPayment outside calls"),
    ("The map drops a field mapping", f"{LINEAGE}/lineage.yaml",
     "  Payment.status:                            {column: payments.status}\n", "",
     "fields (specs vs map)"),
    ("A field points at a column that does not exist", f"{LINEAGE}/lineage.yaml",
     "{column: payments.captured_amount}\n  CreateRefundRequest.amount", "{column: payments.captured_amt}\n  CreateRefundRequest.amount",
     "payments.captured_amt"),
    ("An event type is dropped from the map", f"{LINEAGE}/lineage.yaml",
     "  payment.declined:   {emitted_by: [usp_Payment_RecordAuthResult]}\n", "",
     "events (spec vs map)"),
    ("A column is marked internal but a field maps to it", f"{LINEAGE}/lineage.yaml",
     "      risk_fallback_used: Whether the risk timeout fallback applied. Read by reporting, never exposed.",
     "      risk_fallback_used: Whether the risk timeout fallback applied. Read by reporting, never exposed.\n      status: Duplicate on purpose.",
     "payments.status: listed as internal but a field maps to it"),
    ("Someone adds a column and tells no one", "sandbox/harborpay/db.py",
     "next_attempt_at REAL);", "next_attempt_at REAL, region TEXT);",
     "outbox.region"),
    ("A read procedure starts reading another table", "sandbox/harborpay/db.py",
     "    row = _payment(db, payment_id)\n    if row is None or row[\"merchant_id\"] != merchant_id or row[\"status\"] == \"pending\":",
     "    db.q(\"SELECT 1 FROM ledger_entries LIMIT 1\")\n    row = _payment(db, payment_id)\n    if row is None or row[\"merchant_id\"] != merchant_id or row[\"status\"] == \"pending\":",
     "usp_Payment_Get reads"),
    ("The service stops calling the risk service", "sandbox/harborpay/server.py",
     '        ctx.touch("internal", "createRiskAssessment")\n', "", "createPayment outside calls"),
    ("An event is renamed in code only", "sandbox/harborpay/db.py",
     '_event(db, merchant_id, "payment.declined", _payment(db, payment_id))',
     '_event(db, merchant_id, "payment.failed", _payment(db, payment_id))', "usp_Payment_RecordAuthResult events written"),
    ("Someone adds an operation to the spec", EXTERNAL,
     "paths:\n", "paths:\n  /payments/{payment_id}/void:\n    post:\n      operationId: voidPayment\n      responses:\n        '200':\n          description: Voided\n",
     "operations (specs vs map)"),
    ("Someone adds a field to a schema in the spec", EXTERNAL,
     "    Payment:\n      type: object\n      required: [id, status, amount, currency, created_at]\n      properties:\n",
     "    Payment:\n      type: object\n      required: [id, status, amount, currency, created_at]\n      properties:\n        statement_descriptor:\n          type: string\n",
     "Payment.statement_descriptor"),
    ("A report is renamed in the map and the sample is not regenerated", f"{LINEAGE}/lineage.yaml",
     "name: Payment success and decline dashboard", "name: Payment success dashboard", "SAMPLE_IMPACT.md is stale"),
    ("The impact script stops following a payment into webhooks", f"{LINEAGE}/impact.py",
     "    in_webhook = schema in reachable(", "    in_webhook = False and schema in reachable(",
     "impact for a new Payment response field is missing"),
    ("The impact script stops flagging breaking changes", f"{LINEAGE}/impact.py",
     "        if a[\"required\"]:\n            out.append((\"rollout\",\n                        \"Breaking. A new required",
     "        if False:\n            out.append((\"rollout\",\n                        \"Breaking. A new required",
     "must be flagged as breaking"),
]


def prepare(base: Path) -> None:
    shutil.copytree(ROOT / "sandbox", base / "sandbox", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(HERE, base / LINEAGE, ignore=shutil.ignore_patterns("__pycache__"))
    for spec in (EXTERNAL, INTERNAL):
        (base / spec).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / spec, base / spec)


def run(work: Path) -> tuple[int, str]:
    proc = subprocess.run([sys.executable, str(work / LINEAGE / "check_lineage.py")], capture_output=True, text=True,
                          cwd=work, timeout=300)
    return proc.returncode, proc.stdout + proc.stderr


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lineage_mut_"))
    failures, total = [], 0
    try:
        base = tmp / "base"
        prepare(base)
        code, out = run(base)
        total += 1
        print(f"{'The unchanged map passes':<70} {'ok' if code == 0 else 'FAILED'}")
        if code != 0:
            failures.append("unchanged")
            print(out[-1500:])
        for name, rel, old, new, expect in MUTATIONS:
            work = tmp / re.sub(r"\W+", "_", name)
            shutil.copytree(base, work)
            target = work / rel
            text = target.read_text(encoding="utf-8")
            total += 1
            if text.count(old) != 1:
                print(f"{name:<70} FAILED  (the text to change appears {text.count(old)} times)")
                failures.append(name)
                continue
            target.write_text(text.replace(old, new), encoding="utf-8")
            code, out = run(work)
            caught = code != 0 and expect in out
            print(f"{name:<70} {'ok' if caught else 'FAILED'}")
            if not caught:
                failures.append(name)
                print(f"   expected a failure mentioning {expect!r}; exit code {code}\n   {out.strip()[-400:]}")
            shutil.rmtree(work, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{total - len(failures)}/{total} checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
