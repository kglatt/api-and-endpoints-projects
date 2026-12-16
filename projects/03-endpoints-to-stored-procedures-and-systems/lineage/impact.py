#!/usr/bin/env python3
"""List what changes across the ten layers when you add a field to an endpoint.

    python3 impact.py add-field createPayment statement_descriptor
    python3 impact.py add-field "POST /payments" statement_descriptor
    python3 impact.py add-field getPayment statement_descriptor --in response
    python3 impact.py add-field createPayment statement_descriptor --required

It reads lineage.yaml and the two OpenAPI specs. It names the schemas, operations, procedures, tables, events,
reports and tools that are linked to the field's schema. It does not know your validation rules, an acquirer's
field limits or your warehouse, so those rows say what to check rather than what to change.
Needs: pip install pyyaml
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (load_lineage, load_specs, operations, reachable, request_schemas,  # noqa: E402
                    spec_of_schema, success_schemas, webhook_schemas)


def find_operation(ops: dict, target: str) -> str:
    if target in ops:
        return target
    parts = target.split(None, 1)
    if len(parts) == 2:
        method, path = parts[0].upper(), parts[1]
        for op_id, info in ops.items():
            full = {"external": "/v1", "internal": ""}[info["surface"]] + info["path"]
            if info["method"] == method and path in (info["path"], full):
                return op_id
    raise SystemExit(f"No operation matches {target!r}. Use an operationId or 'METHOD /path'.")


def exposing_operations(ops: dict, specs: dict, schema: str, role: str) -> list[str]:
    """Operations whose request (or success response) reaches the schema, directly or through another schema."""
    found = []
    for op_id, info in ops.items():
        spec = specs[info["surface"]]
        direct = request_schemas(info["op"]) if role == "request" else success_schemas(info["op"])
        if schema in reachable(direct, spec):
            found.append(op_id)
    return sorted(found)


def analyse(lineage: dict, specs: dict, target: str, field: str, role: str | None, required: bool) -> dict:
    ops = operations(specs)
    op_id = find_operation(ops, target)
    info = ops[op_id]
    spec = specs[info["surface"]]
    if role is None:
        role = "request" if request_schemas(info["op"]) else "response"
    direct = request_schemas(info["op"]) if role == "request" else success_schemas(info["op"])
    if not direct:
        raise SystemExit(f"{op_id} has no {role} schema to add a field to.")
    schema = sorted(direct)[0]
    if field in (spec["components"]["schemas"][schema].get("properties") or {}):
        raise SystemExit(f"{schema} already has a field called {field}.")

    exposed = exposing_operations(ops, specs, schema, role)
    in_webhook = schema in reachable(webhook_schemas(specs["external"]), specs["external"]) if info["surface"] == "external" else False

    # tables that already store this schema's other fields
    fields = lineage["fields"]
    table_votes: dict[str, int] = {}
    for key, entry in fields.items():
        if key.startswith(schema + ".") and "column" in entry:
            table = entry["column"].split(".")[0]
            table_votes[table] = table_votes.get(table, 0) + 1
    tables = sorted(table_votes, key=lambda t: (-table_votes[t], t))
    primary = tables[:1]

    # other schemas that store data in the same table
    siblings = sorted({k.split(".")[0] for k, e in fields.items() if "column" in e and e["column"].split(".")[0] in primary}
                      - {schema})
    sibling_ops = sorted({o for s in siblings for o in exposing_operations(ops, specs, s, "response")}
                         | {o for s in siblings for o in exposing_operations(ops, specs, s, "request")})
    internal_siblings = [s for s in siblings if spec_of_schema(specs, s) == "internal"]
    internal_ops = sorted({o for s in internal_siblings for o in exposing_operations(ops, specs, s, "response")}
                          | {o for s in internal_siblings for o in exposing_operations(ops, specs, s, "request")})

    # procedures: those of the exposed operations that touch the primary table
    procs = lineage["procedures"]
    touching = sorted({p for o in exposed for p in lineage["endpoints"][o]["procedures"]
                       if set(primary) & (set(procs[p]["reads"]) | set(procs[p]["writes"]))})
    writers = [p for p in touching if set(primary) & set(procs[p]["writes"])] if role == "request" else touching
    emitting = sorted(p for p in touching if procs[p]["emits"])
    emitters = sorted({e for p in emitting for e in procs[p]["emits"]})
    calls = sorted({c for o in exposed for c in lineage["endpoints"][o]["calls"]}) if role == "request" else []

    reports = [r for r in lineage["consumers"]["reports"] if set(r["reads"]) & set(primary)]
    tools = [t for t in lineage["consumers"]["tools"]
             if set(t["calls"]) & (set(internal_ops) | (set(exposed) if info["surface"] == "internal" else set()))]
    docs = [d for d in lineage["consumers"]["docs"] if d["covers"] == info["surface"]]
    example_count = sum(len(m.get("examples") or {}) for o in exposed
                        for m in _media(ops[o]["op"]))
    return {"op_id": op_id, "info": info, "field": field, "role": role, "schema": schema, "required": required,
            "exposed": exposed, "in_webhook": in_webhook, "tables": primary,
            "other_tables": [t for t in tables if t not in primary], "siblings": siblings,
            "internal_siblings": internal_siblings, "internal_ops": internal_ops, "procs": touching, "emitting": emitting, "writers": writers, "emitters": emitters, "calls": calls, "reports": reports,
            "tools": tools, "docs": docs, "examples": example_count, "lineage": lineage, "ops": ops, "specs": specs}


def _media(op: dict):
    bodies = [(op.get("requestBody") or {}).get("content", {}).get("application/json")]
    bodies += [(r.get("content") or {}).get("application/json") for r in op["responses"].values() if isinstance(r, dict)]
    return [b for b in bodies if b]


def rows(a: dict) -> list[tuple[str, str, str]]:
    """(layer id, what changes, where) for each of the ten layers."""
    surface, field, schema = a["info"]["surface"], a["field"], a["schema"]
    exposed = ", ".join(a["exposed"]) or "none"
    out = []
    out.append(("contract",
                f"Add `{field}` to `{schema}` in the {surface} spec, with a description, and update examples ({a['examples']} on the affected operations).",
                f"Operations that use `{schema}`: {exposed}."))
    out.append(("validation",
                f"Decide the type, length and allowed characters for `{field}` and where they are enforced.",
                "; ".join(f"{o}: {a['lineage']['endpoints'][o]['validation'].rstrip('.')}" for o in a["exposed"]) + "." if a["exposed"] else "none"))
    if a["tables"]:
        where = ", ".join(a["writers"] if a["role"] == "request" else a["procs"]) or "none"
        out.append(("procedure",
                    "Add an optional parameter with a default, so older callers keep working." if a["role"] == "request"
                    else "Return the new column wherever the payload is built, with a default for old rows.",
                    f"Procedures that touch {', '.join(a['tables'])}: {where}."))
        out.append(("table",
                    f"New nullable column on `{a['tables'][0]}`, backfilled only if the value is needed for old rows.",
                    f"Same table also holds fields for: {', '.join(a['siblings']) or 'no other schema'}."))
    else:
        out.append(("procedure", f"`{schema}` has no stored columns in the map, so there is nothing to store. Check how `{field}` is computed.", "none"))
        out.append(("table", "No table change from the map.", "none"))
    if a["calls"]:
        out.append(("downstream", f"Check whether each outside system needs `{field}`, and map and truncate it where it does.",
                    ", ".join(a["calls"]) + "."))
    else:
        out.append(("downstream", "No outside call is listed for these operations.", "none"))
    events = []
    if a["in_webhook"]:
        events.append(f"`{schema}` is carried inside `WebhookEvent`, so every event type includes the new field. Add it as optional in the webhook schema and tell merchants.")
        events.append(f"Event types: {', '.join(sorted(a['lineage']['events']))}.")
    elif a["emitters"]:
        events.append(f"The procedures below write events ({', '.join(a['emitters'])}). Check whether the payload should change.")
    else:
        events.append("No webhook carries this schema, so nothing changes here.")
    out.append(("events", " ".join(events), f"Procedures that write events: {', '.join(a['emitting']) or 'none'}."))
    out.append(("reporting",
                f"Decide whether the warehouse and any dashboard should have `{field}`.",
                ", ".join(f"{r['id']} ({r['name']})" for r in a["reports"]) or "No report reads this table."))
    if a["internal_siblings"] or a["info"]["surface"] == "internal":
        out.append(("tools",
                    f"Decide whether staff should see `{field}`, and how it is masked if it can hold personal data.",
                    f"Internal schemas on the same table: {', '.join(a['internal_siblings']) or 'none'}. "
                    f"Internal operations: {', '.join(a['internal_ops']) or 'none'}. "
                    f"Tools: {', '.join(t['id'] for t in a['tools']) or 'none'}."))
    else:
        out.append(("tools", "No internal schema shares the table, so the admin API and tools are unaffected.", "none"))
    out.append(("sdk_docs",
                "Update generated clients, the sandbox, the contract tests and the docs.",
                f"Docs: {', '.join(d['id'] for d in a['docs']) or 'none'}. Sandbox: `sandbox/harborpay/db.py` and the contract tests (they fail on an undeclared field)."))
    if surface == "external":
        if a["required"]:
            out.append(("rollout",
                        "Breaking. A new required field on the external API needs a new version and a long, announced deprecation window.",
                        "External surface."))
        else:
            out.append(("rollout", "Additive and optional, so no version bump. Release behind a flag, then enable per merchant.", "External surface."))
    else:
        out.append(("rollout",
                    "Breaking for existing callers. Needs a coordinated release with every calling service or tool." if a["required"]
                    else "Additive. Announce on the change calendar. Contract tests in CI cover the callers.",
                    "Internal surface."))
    return out


def render(a: dict) -> str:
    layers = {layer["id"]: layer for layer in a["lineage"]["layers"]}
    method, path = a["info"]["method"], a["info"]["path"]
    lines = [f"# Adding `{a['field']}` to the {a['role']} of {a['op_id']} ({method} {path})", "",
             f"Schema changed: `{a['schema']}` ({a['info']['surface']} spec).",
             f"Kind of change: {'Breaking, because the field is required' if a['required'] else 'Additive and optional'}.", "",
             "| # | Layer | What changes | Where, from the map and specs | Owner |", "| --- | --- | --- | --- | --- |"]
    for i, (layer_id, change, where) in enumerate(rows(a), 1):
        layer = layers[layer_id]
        lines.append(f"| {i} | {layer['name']} | {change} | {where} | {layer['owner']} |")
    lines += ["", "Derived from lineage.yaml and the two specs. Validation rules, acquirer field limits and warehouse columns are not known to the map, "
              "so those rows tell you what to check."]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add-field", help="what changes when a field is added")
    add.add_argument("target", help="operationId such as createPayment, or 'POST /payments'")
    add.add_argument("field", help="name of the new field")
    add.add_argument("--in", dest="role", choices=["request", "response"], help="which body gets the field (default: request if the operation has one)")
    add.add_argument("--required", action="store_true", help="the new field is required, not optional")
    args = ap.parse_args()
    print(render(analyse(load_lineage(), load_specs(), args.target, args.field, args.role, args.required)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
