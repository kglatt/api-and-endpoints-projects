# 1. External Merchant Payments API

A product spec for the payments API that merchants integrate with, including an AI-assisted decline explainer. It shows how I approach API product management: who the API is for, what makes it safe and easy to integrate, and where AI belongs in the design.

> **Portfolio project.** Harbor Pay is a fictional company, all data is synthetic and all metrics are illustrative targets.

## The problem

Merchants lose sales at the payment step for reasons that are hard to see: retries that double-charge, decline codes nobody can read, and integrations that break on inconsistent errors. The goal is an API a developer can integrate in a day, that is safe to retry, and that helps merchants recover declined payments.

## What's in this project

| File | What it is |
| --- | --- |
| [`PRD.md`](PRD.md) | Problem, users, requirements, metrics, risks and rollout plan |
| [`openapi.yaml`](openapi.yaml) | The merchant-facing API in OpenAPI 3.1: paste it into [Swagger Editor](https://editor.swagger.io) to browse it |
| [`../../sandbox`](../../sandbox/README.md) | A small working version of this API and project 2's, with contract tests that check every response against `openapi.yaml` |

## Key product decisions

| Decision | Choice | Why |
| --- | --- | --- |
| Duplicate charges | `Idempotency-Key` required on every money-moving call | A timed-out request can be retried without risk |
| Declines | Returned as a normal `201` with `status: declined` | A decline is a business outcome, not a server error |
| Card data | Tokens only, never raw card numbers | Keeps merchants out of PCI scope |
| Errors | One format, stable `code`, always a `request_id` | Developers branch on codes and support can trace requests |
| Temporary failures | `503` with `Retry-After`, safe to retry with the same key | Merchants know when waiting is the right response |
| Status changes | Signed webhooks with retries and event IDs | Merchants fulfill orders from events, not polling |
| Auth | OAuth 2.0 client credentials with narrow scopes | Least privilege and short-lived tokens |
| Large refunds | Created as `pending` until a finance approver approves them | Dual control for sensitive money movement (see project 2) |

## Where AI fits

`GET /payments/{id}/decline-insight` explains a declined payment in plain language and recommends a next step.

The design rule: **rules decide, the model explains.** The category, recommended action and `retry_safe` flag come from deterministic rules because they affect money and fraud risk. A language model only writes the explanation text, limited to that category, and it never sees card data or personal information. If the model fails, the API falls back to a stored template and says so with `generated_by: rules_only`.

Details and guardrails are in section 6 of the [PRD](PRD.md).

## What I'd do next

- Add a Postman collection. The [sandbox](../../sandbox/README.md) already has test tokens for each decline code (`pmt_test_decline_<code>`)
- Write a decline-recovery metric definition and a dashboard spec
- Add a short integration guide: first payment in 30 minutes

## See also

- [Project 2: Internal service and admin APIs](../02-internal-service-and-admin-apis/README.md)
- [Project 3: Endpoints to stored procedures and connected systems](../03-endpoints-to-stored-procedures-and-systems/README.md)
