# PRD: Harbor Pay API v1

> Portfolio project. Harbor Pay is a fictional company, all numbers are illustrative targets, and no real data is used.

**Owner:** Karla · **Status:** Draft · **Related:** [`openapi.yaml`](openapi.yaml)

## 1. Summary

Give merchants a payments API that a developer can integrate in a day, that is safe to retry, and that helps them recover revenue from declined payments instead of just reporting the decline.

## 2. Problem

Merchants lose sales at the payment step for reasons that are hard to see and hard to act on:

- **Retries create duplicate charges** when a network call times out and the client can't tell whether the first attempt worked.
- **Decline codes are cryptic.** Support teams and checkout flows guess at what to tell the customer, and sometimes retry hard declines, which can trigger fraud flags.
- **Integrations are slow and brittle** when errors are inconsistent, status changes are only available by polling, and the docs don't match behavior.

## 3. Users

| User | Needs |
| --- | --- |
| Merchant developer | A predictable API, clear errors, a sandbox, safe retries |
| Merchant finance / ops | Accurate captures and refunds, a clear audit trail |
| Merchant support agent | A plain-language reason for a decline and the next step to take |

## 4. Goals and non-goals

**Goals**
1. A developer can make a first successful sandbox payment in under 30 minutes.
2. Retrying any money-moving call never creates a duplicate charge.
3. Merchants can act on a decline without reading network documentation.

**Non-goals for v1**
- Recurring billing and subscriptions
- Marketplace payouts and split payments
- Multi-currency settlement
- Storing or accepting raw card numbers (tokens only)

## 5. Requirements

| ID | Requirement | Priority |
| --- | --- | --- |
| R1 | Create, retrieve and capture payments (full or partial) | Must |
| R2 | Refund captured payments, never above the captured amount | Must |
| R3 | `Idempotency-Key` required on every money-moving call, keys valid 24 hours | Must |
| R4 | OAuth 2.0 client credentials with scoped access (`payments:read`, `payments:write`, `refunds:write`) | Must |
| R5 | One error format with stable machine-readable codes and a `request_id` | Must |
| R6 | Signed webhooks for status changes, with retries and event IDs for deduplication | Must |
| R7 | Declines returned as a normal `201` with `status: declined`, not as an HTTP error | Must |
| R8 | Rate limiting with `RateLimit-Remaining` and `Retry-After` headers | Should |
| R9 | AI-assisted decline insight (see section 6) | Should |
| R10 | Sandbox with test tokens that trigger each decline code | Should |

R1 to R10 have a working model in the [sandbox](../../sandbox/README.md), checked against `openapi.yaml` by contract tests. It is a smoke-tested model on synthetic data, not a payments system. The explainer behind R9 is a stub, so it tests the guardrails, not the quality of a real model's wording.

## 6. AI-assisted decline insight

**What:** `GET /payments/{id}/decline-insight` returns a category, a recommended action, a `retry_safe` flag and a short plain-language explanation.

**Design decision: rules decide, the model explains.**

| Part | Source | Why |
| --- | --- | --- |
| `category`, `recommended_action`, `retry_safe` | Deterministic rules | These drive money and fraud risk, so they must be predictable and testable |
| `explanation` | Language model, limited to the category | Plain wording is where AI adds value, and a wrong sentence is low-risk |

**Guardrails**
- The model only receives the normalized decline code and category. No card data, names or other personal information.
- If the model is unavailable or fails a validation check, return a stored template with `generated_by: rules_only`.
- Log every explanation with the model version so support can review them.
- Review a weekly sample of explanations for accuracy and tone.

## 7. Success metrics (illustrative targets)

| Metric | Target | Why it matters |
| --- | --- | --- |
| Time to first sandbox payment | Under 30 minutes (median) | Measures integration friction |
| Duplicate charge rate | 0 | The reason idempotency exists |
| p95 latency, create payment | Under 800 ms | Checkout speed affects conversion |
| Webhook delivery success within 1 hour | Above 99.5% | Merchants rely on these to fulfill orders |
| Decline-insight adoption | 30% of merchants within 90 days | Shows the feature is useful |
| Recovered declines (soft declines that later succeed after merchant action) | Track a baseline, then improve | Ties the feature to revenue |

## 8. Risks and mitigations

| Risk | Mitigation |
| --- | --- |
| The model writes misleading explanations | Constrain to the category, validate output, fall back to templates, sample reviews |
| Merchants retry hard declines | `retry_safe` is always `false` for hard declines and fraud risk |
| Idempotency keys reused with different bodies | Return `409` and never process the second request |
| Webhook consumers process events twice | Document `event.id` deduplication and test it in the sandbox |
| Token scope too broad | Narrow scopes per call, short-lived tokens |

## 9. Rollout plan

1. **Sandbox alpha (weeks 1-4).** Internal developers and 3 friendly design partners. Goal: find friction in the docs and errors.
2. **Private beta (weeks 5-10).** About 20 merchants on live traffic with low volume caps. Goal: validate idempotency, webhooks and latency.
3. **General availability (week 12).** Open signup. Decline insight launches as a separate toggle so it can be paused without affecting payments.

## 10. Open questions

- Should `retry_safe: true` ever trigger automatic retries on the merchant's behalf, or stay advisory?
- Which decline categories need localized explanations first?
- What is the right retention period for logged explanations?
