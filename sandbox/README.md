# Harbor Pay sandbox

A small working version of the Harbor Pay APIs from projects 1 and 2, built to answer one question: **does the spec describe something that can actually be built and that behaves the way the spec says?**

Writing it found real gaps in the specs, listed under "What building it found" below.

> **What this is.** A teaching and verification sandbox. Python standard library plus SQLite, all data synthetic, nothing real. It is a smoke-tested model of the specs, not a payments system.

## Run it

```bash
pip install pyyaml jsonschema           # only needed for the tests
cd sandbox
python3 -m harborpay.server             # external API on :8080, internal API on :8081
```

The command prints a staff token and a service token for the internal API. For the external API, get a token with the demo client:

```bash
curl -s -X POST localhost:8080/oauth/token \
  -d 'grant_type=client_credentials&client_id=client_demo&client_secret=demo_secret'
```

| Client | Secret | Scopes |
| --- | --- | --- |
| `client_demo` | `demo_secret` | `payments:read payments:write refunds:write` |
| `client_readonly` | `ro_secret` | `payments:read` |
| `client_other` | `other_secret` | a second merchant, to test tenant isolation |

Test tokens decide the outcome of a payment: `pmt_test_ok` approves, and `pmt_test_decline_<code>` declines with that code (for example `pmt_test_decline_insufficient_funds`). Every code in the spec is available.

## Run the tests

```bash
python3 run_tests.py     # 59 tests, about 5 seconds
python3 ci_check.py      # 21 mutation checks, about 2 minutes
```

## What is checked

**Contract tests (7).** Drive every operation and compare what comes back with `openapi.yaml` and `openapi-internal.yaml`:

- every response body validates against the schema the spec documents for that status
- no response carries a property the spec does not declare
- every response header the spec declares is present
- the sandbox never returns a status the spec does not document
- every documented operation and status pair is exercised by at least one test
- every example in the specs validates against its own schema
- webhook payloads match the `WebhookEvent` schema

**Behaviour tests (52).** The rules the specs describe in words:

- idempotency: a replay returns the original result and charges once, the same key with a different body is a conflict, keys expire after 24 hours, and a crash mid-request can be resumed
- refunds: capped at the captured amount, pending refunds reserve their amount, large refunds wait for approval, the largest need two different approvers, and the approver cannot be the requester
- tenant isolation and OAuth scopes
- the decline insight: rules decide the category, action and `retry_safe`; the explanation text is the only thing the model may write; a model failure falls back to the template and says so
- the risk call: a slow risk service hits a 0.3 second timeout, the fallback is `review`, and the fallback is recorded
- webhooks: signed with HMAC-SHA256 over the raw body, retried with exponential backoff from 60 seconds up to 6 hours, dead-lettered after 72 hours
- search: results are masked and every call writes an audit row
- a lock timeout is retried once inside the service, and a crash inside a procedure rolls the whole transaction back

**Mutation checks (21).** Passing tests prove little unless they can fail. `ci_check.py` copies the sandbox and the specs to a temporary folder, breaks one thing (drop idempotency replay, remove the refund cap, skip the tenant check, let the requester approve, sign webhooks with the wrong key, drop a documented status from the spec, and so on), and requires the specific test that guards it to fail. All 21 are caught.

## How it is built

- Two HTTP listeners, one for `/v1` and `/oauth/token`, one for `/internal/v1`, as in the specs.
- The "stored procedures" are Python functions named like the ones in project 3 (`usp_Payment_Create`, `usp_Refund_Decide`, and so on). Each one runs in exactly one transaction and records which tables it touched.
- That record is what lets project 3's lineage map be checked against behaviour: see the [lineage map](../projects/03-endpoints-to-stored-procedures-and-systems/lineage/README.md).

## What is not modelled

Read these before quoting any result from the sandbox.

- **SQLite stands in for the database.** There are no real stored procedures, no lock contention between processes, and no production SQL dialect behaviour. Lock timeouts are injected as faults, not observed.
- **The decline explainer is a stub.** It returns a fixed sentence and can be told to fail or return forbidden text. It proves the guardrails around a model, not that a real model writes good explanations.
- **Single process, in memory.** Nothing survives a restart. No horizontal scaling, no real clock (a fake clock is advanced by tests), no network failure beyond what is injected.
- **No card network.** The acquirer is a function keyed on the test token.
- **Masking is always on.** The spec mentions roles that may see unmasked data but defines no way to request it, so the sandbox never unmasks.
- **No performance or load numbers.** Nothing here says how fast or how large anything would be.
- **Tests are smoke tests on synthetic data**, written by the same person who wrote the specs. They check that the spec and the sandbox agree, which is weaker than checking either against real users.

## What building it found

These were gaps in the specs that only showed up once something had to answer real requests. All are fixed in the specs in the same change.

- `POST /payments/{id}/capture` and `POST /refunds` could return `400` for a bad request, but the spec did not document it.
- All four internal operations had the same missing `400`.
- Internal errors carried a `param` field that the internal `Error` schema did not declare.

Open questions the build surfaced, left as they are in the specs:

- **Dual control is vacuous for refunds created through the merchant API.** The requester there is a merchant client, so "approver is not the requester" can never fail. It only means something if Harbor staff create refunds on a merchant's behalf. The sandbox has a sandbox-only helper to test that case.
- **A missing scope returns `401 insufficient_scope`.** The spec text says so, but `403` is the more conventional status.
- **Unmasked access has no parameter.** See above.
