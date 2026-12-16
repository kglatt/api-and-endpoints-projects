# Adding `statement_descriptor` to the request of createPayment (POST /payments)

Schema changed: `CreatePaymentRequest` (external spec).
Kind of change: Additive and optional.

| # | Layer | What changes | Where, from the map and specs | Owner |
| --- | --- | --- | --- | --- |
| 1 | External contract | Add `statement_descriptor` to `CreatePaymentRequest` in the external spec, with a description, and update examples (3 on the affected operations). | Operations that use `CreatePaymentRequest`: createPayment. | Product, docs |
| 2 | Validation | Decide the type, length and allowed characters for `statement_descriptor` and where they are enforced. | createPayment: Amount, currency and token checks in the payments service. Acquirer-specific rules live here too. | Payments service |
| 3 | Stored procedure | Add an optional parameter with a default, so older callers keep working. | Procedures that touch payments: usp_Payment_Create, usp_Payment_RecordAuthResult. | Platform and data |
| 4 | Table | New nullable column on `payments`, backfilled only if the value is needed for old rows. | Same table also holds fields for: CaptureRequest, DeclineInsight, Payment, PaymentSummary, RiskAssessment, RiskAssessmentRequest. | Platform and data |
| 5 | Acquirer and risk mapping | Check whether each outside system needs `statement_descriptor`, and map and truncate it where it does. | ext:acquirer, internal:createRiskAssessment. | Payments service |
| 6 | Events and webhooks | The procedures below write events (payment.authorized, payment.captured, payment.declined). Check whether the payload should change. | Procedures that write events: usp_Payment_RecordAuthResult. | Payments service, docs |
| 7 | Reporting | Decide whether the warehouse and any dashboard should have `statement_descriptor`. | payment_success_dashboard (Payment success and decline dashboard), reconciliation_report (Daily ledger reconciliation) | Data and analytics |
| 8 | Admin API and tools | Decide whether staff should see `statement_descriptor`, and how it is masked if it can hold personal data. | Internal schemas on the same table: PaymentSummary, RiskAssessment, RiskAssessmentRequest. Internal operations: createRiskAssessment, searchPayments. Tools: support_console. | Tooling |
| 9 | SDKs, sandbox and docs | Update generated clients, the sandbox, the contract tests and the docs. | Docs: api_reference. Sandbox: `sandbox/harborpay/db.py` and the contract tests (they fail on an undeclared field). | Developer experience |
| 10 | Rollout | Additive and optional, so no version bump. Release behind a flag, then enable per merchant. | External surface. | Product |

Derived from lineage.yaml and the two specs. Validation rules, acquirer field limits and warehouse columns are not known to the map, so those rows tell you what to check.
