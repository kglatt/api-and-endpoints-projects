# Lineage map and impact check

Section 7 of the [project README](../README.md) lists the ten places a one-field change can land. This folder turns that table into something that can be run and kept honest.

> **Portfolio project.** Harbor Pay is fictional. The map describes the [sandbox](../../../sandbox/README.md), which is a smoke-tested model of the specs, not a production system.

## What's here

| File | What it is |
| --- | --- |
| [`lineage.yaml`](lineage.yaml) | Endpoint to procedure to table to event to consumer, plus a mapping from every API field to a column |
| [`impact.py`](impact.py) | Prints the ten-layer checklist for adding a field to an endpoint |
| [`check_lineage.py`](check_lineage.py) | Fails when the map no longer matches the specs or what the sandbox does |
| [`ci_check.py`](ci_check.py) | 16 mutation checks: break the map, the sandbox or a spec one way at a time and require the check to notice |
| [`SAMPLE_IMPACT.md`](SAMPLE_IMPACT.md) | The output for a new `statement_descriptor` field on `POST /payments`, kept in step by the check |

## Use it

```bash
pip install pyyaml jsonschema
cd projects/03-endpoints-to-stored-procedures-and-systems/lineage

python3 impact.py add-field createPayment statement_descriptor              # a new optional request field
python3 impact.py add-field getPayment statement_descriptor --in response   # a new response field
python3 impact.py add-field createPayment statement_descriptor --required   # flagged as breaking
python3 check_lineage.py                                                    # does the map still match?
python3 ci_check.py                                                         # can the check fail? (about 15 seconds)
```

## What is checked and what is declared

The point of a lineage map is that people trust it, and a map nobody checks stops being true. So the file marks which parts are tested.

| Part of the map | How it is kept honest |
| --- | --- |
| Operations | Must equal the operations in both OpenAPI specs |
| Procedures and outside calls per endpoint | Must equal what the sandbox used while serving that endpoint |
| Tables each procedure reads and writes | Must equal what SQLite reported while the sandbox ran every documented response |
| Event types and which procedure writes them | Must equal the `WebhookEvent` enum and the outbox rows the sandbox wrote |
| Every field of every schema | Each maps to a column, is derived, or is marked transient. A new spec field or a new column fails the check until it is mapped |
| Validation notes, owners, reports, tools, docs | **Declared only.** Nothing can check them, so they can go stale |

## What the first run found

- The table tracing initially missed reads, because SQLite's statement cache skips the hook that reports table access. The sandbox now turns the cache off, and the check would have caught the gap: two procedures showed no table access at all.
- Reason codes from the risk service are returned but never stored, so a report cannot read them. The README says dashboards can rely on them, which is only true once a column holds them. The map marks them `transient`.

## What this does not do

- It does not know your validation rules, an acquirer's field limits or your warehouse schema. Those rows of the output say what to check, not what to change.
- It maps a model of the system. A real system would need the same checks run against a real database catalogue and real service traces.
- Field-level mappings are written by hand and checked for existence, not for meaning. A field mapped to the wrong column would pass.
