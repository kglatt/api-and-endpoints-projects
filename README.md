# API and Endpoints Projects

[![Validate OpenAPI specs](https://github.com/kglatt/api-and-endpoints-projects/actions/workflows/validate-openapi.yml/badge.svg)](https://github.com/kglatt/api-and-endpoints-projects/actions/workflows/validate-openapi.yml)

Three product specs about the part of a platform most people never see: the APIs and endpoints, and the chain of systems behind them. They use a fictional payments company, Harbor Pay, and answer one question: how do you design, connect and change APIs safely when many systems and teams depend on them?

> **Status: product specs.** Each project has requirements, contracts, design decisions and risks. They are not deployed systems. The company is fictional, all data is synthetic and every number is an example target.

## Projects

| # | Project | What it covers | Files |
| --- | --- | --- | --- |
| 1 | [External Merchant Payments API](projects/01-external-merchant-payments-api/README.md) | The API merchants integrate with: safe retries, clear errors, webhooks, OAuth scopes and an AI-assisted decline explainer | PRD, OpenAPI 3.1 |
| 2 | [Internal Service and Admin APIs](projects/02-internal-service-and-admin-apis/README.md) | Risk, ledger, support search and dual-control refund approvals, so staff tools never touch the database | OpenAPI 3.1 |
| 3 | [Endpoints to Stored Procedures and Connected Systems](projects/03-endpoints-to-stored-procedures-and-systems/README.md) | How each endpoint reaches the database, events and other systems, plus a map of everything that changes when one field is added | Architecture spec with diagrams |

## Why these projects

APIs are products, and a change to one endpoint travels through validation, stored procedures, tables, events, reporting, tools and documentation. These specs show how I make those dependencies visible before a release instead of after an incident.

## Related

My AI work is in a separate repo: [AI Systems Projects](https://github.com/kglatt/ai-systems-projects).

## How these were made

Drafted with AI assistance, then reviewed and edited by me. I own the scoping, the trade-offs and the design decisions.

## About me

I'm Karla Glatt, a product manager focused on payments platforms, APIs and applied AI. [LinkedIn](https://www.linkedin.com/in/karlaglatt)
