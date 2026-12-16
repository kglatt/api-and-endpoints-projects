# 2. Internal Service and Admin APIs

A product spec for the APIs behind the merchant API: how internal services call each other, and how support and finance staff get the data and actions they need without querying the database directly.

> **Portfolio project.** Harbor Pay is a fictional company, all data is synthetic and all thresholds are example design choices.

## The problem

Internal teams need to search payments, check the ledger, assess risk and approve large refunds. Without a designed internal API, staff tools end up querying the database directly. That bypasses masking and audit trails, and the tools break whenever a table changes. Services that share a database also can't release independently.

## What's in this project

| File | What it is |
| --- | --- |
| [`openapi-internal.yaml`](openapi-internal.yaml) | Internal service and admin APIs in OpenAPI 3.1 |
| [`../../sandbox`](../../sandbox/README.md) | A small working version of these APIs, with contract tests and tests for masking, audit and dual control |

## Endpoints

| Endpoint | Caller | Authentication | Purpose |
| --- | --- | --- | --- |
| `POST /internal/v1/risk/assessments` | Payments service | Service identity token, scope `risk:assess` | Returns allow, review or block with enumerated reason codes before the acquirer is called |
| `GET /internal/v1/ledger/payments/{payment_id}/entries` | Finance tools, ledger consumers | Service token or staff sign-on with the finance role | Shows the debit and credit entries for reconciliation |
| `GET /internal/v1/payments` | Support tools | Staff sign-on, support role | Searches payments with masked data |
| `POST /internal/v1/refunds/{refund_id}/approval` | Finance approvers | Staff sign-on, approver role | Approves or rejects a pending refund under dual control |

## Key design decisions

| Decision | Choice | Why |
| --- | --- | --- |
| Services vs shared database | Services call each other through APIs and own their data | Each service releases independently |
| Service access | Short-lived tokens scoped per calling service | The payments service can request risk assessments but can't read ledger data |
| Staff access | Single sign-on with roles, every call audited | Access follows job function and leaves a trail |
| Masking | Search results are masked by default, and only roles with a documented need see more | Most support tasks don't need full details |
| Dual control | The approver can't be the requester, and the largest refunds need two approvers | Reduces the risk of error and misuse |
| Risk timeout | The payments service waits a short time, then applies the merchant's fallback (default: review) and logs it | A slow risk service shouldn't block checkout, and the fallback is a product decision |
| Reason codes | A fixed list of values | Dashboards and the decline explainer can rely on them |
| Request ID | Created at the gateway and required on every internal call | One ID traces a request across every layer |

## How I'd measure it

| Metric (illustrative) | Target |
| --- | --- |
| Staff tools reading payment tables directly | 0 |
| Risk calls answered within the timeout | Above 99% |
| Pending refunds approved or rejected within the agreed window | Tracked, with an alert on ageing |
| Unmasked data requests | Tracked per role and reviewed |

## Risks

| Risk | Mitigation |
| --- | --- |
| Internal APIs treated as less important and left undocumented | Same contract tests and review as the merchant API |
| Approvers rubber-stamp refunds | Show context, sample-audit approvals, report approval rates |
| Risk fallback used too often | Alert on fallback rate, review capacity and timeouts |

## See also

- [Project 1: External merchant payments API](../01-external-merchant-payments-api/README.md)
- [Project 3: Endpoints to stored procedures and connected systems](../03-endpoints-to-stored-procedures-and-systems/README.md)
