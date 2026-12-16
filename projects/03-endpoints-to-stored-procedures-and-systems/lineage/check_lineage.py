#!/usr/bin/env python3
"""Check that the lineage map still matches the two OpenAPI specs and what the Harbor Pay sandbox actually does.

It drives the sandbox through every documented response (the same scenario the contract tests use), then compares:

  endpoints    operationIds in the specs, the map and the sandbox agree; each endpoint's procedures and outside calls
               equal what the sandbox really used
  procedures   the tables each one read and wrote, as reported by SQLite, equal the map; so do the event types written
  events       map, WebhookEvent.type in the spec, and the outbox agree
  fields       every property of every schema is mapped to a column, derived, or marked transient, and no entry is stale
  columns      every column in the sandbox is named by a field or listed as internal, and nothing points at a missing one
  impact       the impact script gives the answers this map implies for two known changes

What it cannot check: owners, reports, tools, docs and validation notes. They are declarations.
Needs: pip install pyyaml jsonschema
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import ROOT, load_lineage, load_specs, operations, property_names  # noqa: E402

sys.path.insert(0, str(ROOT / "sandbox" / "tests"))
sys.path.insert(0, str(ROOT / "sandbox"))


def observe() -> dict:
    import test_contract
    test_contract.run_scenarios()
    return test_contract.SNAPSHOT


def compare(label: str, expected, actual, problems: list[str]) -> None:
    expected, actual = set(expected), set(actual)
    if expected != actual:
        extra, missing = sorted(actual - expected), sorted(expected - actual)
        problems.append(f"{label}: " + "; ".join(p for p in (
            f"in the sandbox or specs but not the map: {extra}" if extra else "",
            f"in the map but not the sandbox or specs: {missing}" if missing else "") if p))


def check(lineage: dict, specs: dict, snap: dict) -> list[str]:
    problems: list[str] = []
    ops = operations(specs)

    # endpoints
    mapped = set(lineage["endpoints"])
    compare("operations (specs vs map)", ops, mapped, problems)
    sandbox_only = set(lineage.get("sandbox_only_operations", []))
    compare("operations (sandbox vs specs plus declared sandbox-only)", set(ops) | sandbox_only, snap["observed"], problems)
    for op_id, entry in lineage["endpoints"].items():
        seen = set(snap["observed"].get(op_id, []))
        compare(f"{op_id} procedures", entry["procedures"], {x[5:] for x in seen if x.startswith("proc:")}, problems)
        compare(f"{op_id} outside calls", entry["calls"], {x for x in seen if not x.startswith("proc:")}, problems)

    # procedures
    in_use = {p for e in lineage["endpoints"].values() for p in e["procedures"]}
    in_use |= {p for w in lineage.get("workers", {}).values() for p in w["procedures"]}
    worker_procs = {p for w in lineage.get("workers", {}).values() for p in w["procedures"]}
    compare("procedures (sandbox vs map)", snap["procedures"], lineage["procedures"], problems)
    compare("procedures (map vs those used by an endpoint or worker)", lineage["procedures"], in_use, problems)
    for name, entry in lineage["procedures"].items():
        seen = snap["access"].get(name, {"reads": [], "writes": []})
        compare(f"{name} reads", entry["reads"], seen["reads"], problems)
        compare(f"{name} writes", entry["writes"], seen["writes"], problems)
        compare(f"{name} events written", entry["emits"], snap["emits"].get(name, []), problems)
        if entry["emits"] and "outbox" not in entry["writes"]:
            problems.append(f"{name}: it emits events, so it must write the outbox")
        if "outbox" in entry["writes"] and not entry["emits"] and name not in worker_procs:
            problems.append(f"{name}: it writes the outbox without emitting an event and is not a worker procedure")

    # events
    spec_events = specs["external"]["components"]["schemas"]["WebhookEvent"]["properties"]["type"]["enum"]
    compare("events (spec vs map)", spec_events, lineage["events"], problems)
    compare("events (sandbox outbox vs map)", snap["outbox_types"], lineage["events"], problems)
    for event, entry in lineage["events"].items():
        compare(f"{event} emitted_by", entry["emitted_by"], [p for p, e in lineage["procedures"].items() if event in e["emits"]], problems)

    # tables and columns
    compare("tables (sandbox vs map)", snap["columns"], lineage["tables"], problems)
    fields = lineage["fields"]
    mapped_columns: set[tuple[str, str]] = set()
    for key, entry in fields.items():
        kinds = [k for k in ("column", "derived", "transient") if k in entry]
        if len(kinds) != 1:
            problems.append(f"field {key}: needs exactly one of column, derived, transient (has {kinds})")
        if "column" in entry:
            table, _, column = entry["column"].partition(".")
            if column not in snap["columns"].get(table, []):
                problems.append(f"field {key}: points at {entry['column']}, which the sandbox does not have")
            mapped_columns.add((table, column))
    for table, columns in snap["columns"].items():
        internal = (lineage["tables"].get(table) or {}).get("internal_columns") or {}
        for column in columns:
            named, listed = (table, column) in mapped_columns, column in internal
            if not named and not listed:
                problems.append(f"column {table}.{column}: no field maps to it and it is not listed as internal")
            if named and listed:
                problems.append(f"column {table}.{column}: listed as internal but a field maps to it")
        for column in internal:
            if column not in columns:
                problems.append(f"column {table}.{column}: listed as internal but the sandbox has no such column")

    # fields against the specs, both directions
    spec_fields = {f"{name}.{prop}" for spec in specs.values() for name in spec["components"]["schemas"]
                   for prop in property_names(spec, name)}
    compare("fields (specs vs map)", spec_fields, fields, problems)
    return problems


def self_test_impact(lineage: dict, specs: dict) -> list[str]:
    """The impact script must answer two known changes the way the map implies."""
    from impact import analyse as _analyse, render
    problems: list[str] = []

    def analyse(*args):
        try:
            return _analyse(*args)
        except SystemExit as exc:
            problems.append(f"impact script stopped: {exc}")
            return {}

    def show(*args):
        a = analyse(*args)
        return render(a) if a else ""
    request = show(lineage, specs, "createPayment", "lineage_probe_field", "request", False)
    for needle in ("CreatePaymentRequest", "usp_Payment_Create", "payments", "ext:acquirer", "internal:createRiskAssessment",
                   "payment_success_dashboard", "Additive and optional"):
        if needle not in request:
            problems.append(f"impact for a new createPayment request field is missing {needle!r}")
    response = show(lineage, specs, "getPayment", "lineage_probe_field", "response", False)
    for needle in ("createPayment", "getPayment", "capturePayment", "WebhookEvent", "payment.refunded", "PaymentSummary",
                   "searchPayments", "support_console"):
        if needle not in response:
            problems.append(f"impact for a new Payment response field is missing {needle!r}")
    breaking = show(lineage, specs, "createPayment", "lineage_probe_field", "request", True)
    if "needs a new version" not in breaking:
        problems.append("a required field on the external API must be flagged as breaking")
    internal_only = show(lineage, specs, "searchPayments", "lineage_probe_field", "response", False)
    if "No webhook carries this schema" not in internal_only or "`WebhookEvent`" in internal_only:
        problems.append("a PaymentSummary field must not be pushed to webhooks")
    return problems


SAMPLE = HERE / "SAMPLE_IMPACT.md"
SAMPLE_COMMAND = "python3 impact.py add-field createPayment statement_descriptor"


def check_sample(lineage: dict, specs: dict) -> list[str]:
    """The sample in the README must be what the script prints today."""
    from impact import analyse, render
    fresh = render(analyse(lineage, specs, "createPayment", "statement_descriptor", "request", False)) + "\n"
    if not SAMPLE.exists() or SAMPLE.read_text(encoding="utf-8") != fresh:
        return [f"SAMPLE_IMPACT.md is stale. Regenerate it: {SAMPLE_COMMAND} > SAMPLE_IMPACT.md"]
    return []


def main() -> int:
    lineage, specs = load_lineage(), load_specs()
    snap = observe()
    problems = check(lineage, specs, snap)
    problems += self_test_impact(lineage, specs)
    problems += check_sample(lineage, specs)
    counts = (f"{len(lineage['endpoints'])} endpoints, {len(lineage['procedures'])} procedures, {len(lineage['tables'])} tables, "
              f"{len(lineage['events'])} events, {len(lineage['fields'])} fields")
    if problems:
        print(f"Lineage map is out of step ({len(problems)} problems):")
        for p in problems:
            print("  -", p)
        return 1
    print(f"Lineage map matches the specs and the sandbox: {counts}.")
    print("Not checked: validation notes, owners, reports, tools and docs. They are declarations.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
