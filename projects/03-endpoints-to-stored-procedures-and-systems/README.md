# 3. From Endpoint to Database: Stored Procedures, Events and Connected Systems

> Portfolio project. Harbor Pay is fictional, stored procedure names are illustrative, and all numbers are example targets.

A payments API is only as reliable as the chain behind it. This document shows the layers between a merchant's request and the database: which APIs are external and which are internal, how an endpoint reaches a stored procedure, and how events and other systems connect. It also shows what changes when someone adds a single field, because that is where undocumented dependencies hurt most.

Related files: [`openapi.yaml`](../01-external-merchant-payments-api/openapi.yaml) (external merchant API) and [`openapi-internal.yaml`](../02-internal-service-and-admin-apis/openapi-internal.yaml) (internal service and admin APIs).

## 1. Three API surfaces

| Surface | Used by | Contract | Authentication | How it changes |
| --- | --- | --- | --- | --- |
| **External merchant API** | Merchant developers | `openapi.yaml` | OAuth 2.0 client credentials with narrow scopes | Additive changes only inside a version. Breaking changes mean a new version and a long, announced deprecation window |
| **Internal service APIs** | Other Harbor Pay services, such as the payments service calling the risk service | `openapi-internal.yaml` | Short-lived service identity tokens, scoped per calling service | Contract tests in CI, a shared change calendar, shorter deprecation windows |
| **Internal admin API** | Support, finance and ops tools | `openapi-internal.yaml` | Staff single sign-on with roles, every call audited | Coordinated with tool owners, sensitive data masked by default |

**Rule:** nothing outside the payments service touches payment tables directly. Staff tools use the admin API, never the database.

## 2. The layers

```mermaid
flowchart LR
    M["Merchant systems"] --> G["API gateway: auth, rate limits, request ID"]
    G --> E["Payments service: external API handlers"]
    E --> R["Risk service: internal API"]
    E --> X["Acquirer and card network: external dependency"]
    E --> S["Stored procedures: payments schema"]
    S --> D[("Payments database")]
    S --> O["Outbox table"]
    O --> Q["Event dispatcher"]
    Q --> W["Merchant webhooks"]
    Q --> L["Ledger service: internal API"]
    D --> RP["Read replica and warehouse for reporting"]
    T["Support and finance tools"] --> A["Admin API: SSO and roles"]
    A --> E
```

## 3. Pattern A: from external endpoint to stored procedure

| Endpoint | What the service does | Stored procedure | What it guarantees |
| --- | --- | --- | --- |
| `POST /v1/payments` | Validate, reserve the idempotency key, run the risk check, call the acquirer, record the outcome | `usp_Payment_Create`, then `usp_Payment_RecordAuthResult` | One payment per idempotency key. Outcome, ledger entries and event are written together |
| `GET /v1/payments/{id}` | Read, scoped to the calling merchant | `usp_Payment_Get` | A merchant can never read another merchant's payment |
| `POST /v1/payments/{id}/capture` | Validate state and amount | `usp_Payment_Capture` | Only authorized payments, never more than the authorized amount |
| `POST /v1/payments/{id}/refunds` | Validate, apply the approval threshold | `usp_Refund_Create` | Refunds never exceed the captured amount, even under concurrent requests |
| `GET /v1/payments/{id}/decline-insight` | Read decline context, apply rules, ask the explainer for wording | `usp_Payment_GetDeclineContext` | Only the decline code and category leave the database, no personal data |

### How a payment is created

```mermaid
sequenceDiagram
    participant M as Merchant
    participant G as API gateway
    participant P as Payments service
    participant DB as Database (stored procedures)
    participant R as Risk service
    participant A as Acquirer
    M->>G: POST /v1/payments with Idempotency-Key
    G->>P: Request, request ID, merchant taken from the token
    P->>DB: usp_Payment_Create (reserve key, insert pending payment)
    DB-->>P: Payment ID, or the original result on a replay
    P->>R: POST /internal/v1/risk/assessments
    R-->>P: allow, review or block
    P->>A: Authorize
    A-->>P: Approved or declined
    P->>DB: usp_Payment_RecordAuthResult (status, ledger entries, outbox event)
    P-->>M: 201 with the payment
```

### What `usp_Refund_Create` does in one transaction

1. Check the idempotency key. If it was used before with the same request, return the original refund.
2. Lock the payment row so two refunds can't spend the same money.
3. Confirm the payment is captured and that refunded plus new amount is not above captured.
4. Insert the refund, update the payment's refunded amount, and write the ledger entries.
5. Write an outbox event, then commit. If any step fails, everything rolls back.

### Mapping database results to API errors

| Database result | API response |
| --- | --- |
| `payment_not_found` | `404 not_found` |
| `invalid_state`, for example capturing a declined payment | `422 invalid_state` |
| `refund_exceeds_captured` | `422 refund_exceeds_captured` |
| `idempotency_conflict`, same key with a different body | `409 idempotency_conflict` |
| Deadlock or lock timeout | Retried once inside the service, then `503` with `Retry-After` |
| Anything unexpected | `500 internal_error` with a `request_id`, details only in logs |

### Why stored procedures here, and where I'd stop

| Decision | Choice | Why |
| --- | --- | --- |
| Atomic money changes | Payment state, ledger entries, outbox event and idempotency record change together inside one procedure | The same guarantee holds no matter which caller (API, batch job or admin) uses it |
| Least privilege | The service account can execute procedures in the payments schema and can't read or write tables | A bug or injection in the service can't reach arbitrary data |
| Tenant isolation | Every external procedure takes the merchant ID from the verified token, never from the request body | Prevents one merchant reading another's data |
| Keep procedures thin | They enforce invariants (no overspending, valid state changes). Risk policy, pricing and routing stay in the service | Business rules need to be tested and released independently |
| Versioning | Add optional parameters with defaults for additive changes. A breaking change gets a new procedure name and the old one is retired after callers move | Procedures are a contract, so they need the same discipline as the API |
| Testing | Contract tests between API fields and procedure parameters, plus tests for the money invariants | Catches drift between layers before release |
| Trade-off | Logic in the database is harder to version and test than service code | Accepted for atomicity and shared use, and limited by keeping procedures thin |

## 4. Pattern B: internal service-to-service APIs

The payments service asks the risk service for a decision before authorizing, and the ledger service records the money movements.

| Concern | Decision |
| --- | --- |
| Why an API and not a shared database | Each service owns its data and releases independently |
| Latency budget | The risk call has a short timeout, and the payments service owns the fallback policy |
| Fallback | If risk doesn't answer in time, apply the merchant's configured fallback (default: send to review) and log it |
| Contract | Reason codes are an enumerated list so downstream dashboards and the decline explainer can rely on them |
| Authentication | Service identity tokens, scoped so the payments service can request assessments but can't read ledger data |

## 5. Pattern C: the internal admin API

Support and finance tools need to search payments, view ledger entries and approve large refunds without database access.

| Concern | Decision |
| --- | --- |
| Access | Staff single sign-on with roles: support, finance approver, ops |
| Data | Search results are masked by default, and only the roles that need more can see it |
| Dual control | A refund above the review threshold is created as `pending` through the external API, and a finance approver must approve it. The approver can't be the requester |
| Audit | Every call records who, what and when, and the log can't be edited by the same roles |
| Why not direct SQL | Direct queries skip the access rules, masking and audit trail |

## 6. Pattern D: events and webhooks

Procedures write an event row to an **outbox table** in the same transaction as the change. A dispatcher reads the outbox and publishes the events to a queue. From there, a webhook sender signs and delivers them to merchants, the ledger consumes them, and reporting picks them up.

| Why the outbox | Effect |
| --- | --- |
| Event and change commit together | No "money moved but no event" and no "event sent but the change rolled back" |
| At-least-once delivery | Consumers deduplicate by event ID, matching what the external webhook contract tells merchants |
| Replayable | A failed consumer can catch up from the outbox instead of asking for a data fix |

## 7. What changes when you change an endpoint

Example: add an optional `statement_descriptor` field to `POST /v1/payments`.

| Layer | Change | Owner |
| --- | --- | --- |
| External contract | Add the field to the request schema, examples and docs | Product, docs |
| Validation | Length and character rules, which differ by acquirer | Payments service |
| Stored procedure | New optional parameter with a default, so older callers keep working | Platform and data |
| Table | New nullable column | Platform and data |
| Acquirer mapping | Map to each acquirer's field and truncate where needed | Payments service |
| Events and webhooks | Add as an optional field in the payment payload and note it in the webhook schema | Payments service, docs |
| Reporting | Warehouse column and any dashboards that should show it | Data and analytics |
| Admin API and tools | Show the field to support, with masking rules if it can contain personal data | Tooling |
| SDKs, sandbox and docs | Update generated clients, sandbox behavior and examples | Developer experience |
| Rollout | Additive and optional, so no version bump. Release behind a flag, then enable per merchant | Product |

A one-line API change touches ten places. This table is the artifact I'd keep next to any endpoint change.

It is also runnable. [`lineage/`](lineage/README.md) holds a machine-readable map from each endpoint to its procedures, tables, events and consumers, a script that prints this table for any new field (see a [sample](lineage/SAMPLE_IMPACT.md)), and a check that fails when the map stops matching the specs or the [sandbox](../../sandbox/README.md). The endpoints, procedures, tables, events and fields are checked. Owners, reports and tools are declared and can go stale.

## 8. Observability across the layers

The gateway creates a `request_id`, and it travels through the service, the risk call, the stored procedure parameters and the acquirer logs. It comes back in every error body and webhook, so one ID traces a request through the whole chain.

| Layer | What to watch | Why it's a leading indicator |
| --- | --- | --- |
| Gateway | Latency and error rate by endpoint | First place merchants feel trouble |
| Payments service | Latency by endpoint, fallback rate | Shows when the risk call is slow |
| Stored procedures | Duration, deadlocks, lock waits | Rise before timeouts reach merchants |
| Risk service | Timeout rate, decision mix | A shift in decisions can lower authorization rate |
| Outbox | Age of the oldest unsent event | Delays here mean late webhooks and ledger lag |
| Webhooks | Delivery success and retry depth | Merchants fulfill orders from these |

## 9. Success metrics (illustrative)

| Metric | Target |
| --- | --- |
| Time to ship an additive field, from approved to live | Days, not weeks, measured before and after using the change map |
| Incidents caused by cross-layer drift | Trending to zero |
| Procedure and API contract test coverage on money-moving endpoints | 100% |
| Oldest outbox event age, 99th percentile | Under a few seconds |
| Direct database access by staff tools | 0 |

## 10. Open questions

- Which reporting needs can use events and a warehouse, and which need a read replica?
- Should the risk fallback be configurable per merchant, or fixed by policy?
- How long should old procedure versions stay available after a breaking change?
