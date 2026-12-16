# API and Endpoints Projects

[![Specs, sandbox and lineage checks](https://github.com/kglatt/api-and-endpoints-projects/actions/workflows/validate-openapi.yml/badge.svg)](https://github.com/kglatt/api-and-endpoints-projects/actions/workflows/validate-openapi.yml)

Three product specs about the part of a platform most people never see: the APIs and endpoints, and the chain of systems behind them. They use a fictional payments company, Harbor Pay, and answer one question: how do you design, connect and change APIs safely when many systems and teams depend on them?

> **Status: product specs, with a working sandbox and checks.** Each project has requirements, contracts, design decisions and risks. A [small sandbox](sandbox/README.md) serves both APIs, and tests check every response against the specs. A lineage map for project 3 is checked against the specs and the sandbox. None of this is a deployed system: the company is fictional, all data is synthetic and every number is an example target.

## Projects

| # | Project | What it covers | Files |
| --- | --- | --- | --- |
| 1 | [External Merchant Payments API](projects/01-external-merchant-payments-api/README.md) | The API merchants integrate with: safe retries, clear errors, webhooks, OAuth scopes and an AI-assisted decline explainer | PRD, OpenAPI 3.1, sandbox |
| 2 | [Internal Service and Admin APIs](projects/02-internal-service-and-admin-apis/README.md) | Risk, ledger, support search and dual-control refund approvals, so staff tools never touch the database | OpenAPI 3.1, sandbox |
| 3 | [Endpoints to Stored Procedures and Connected Systems](projects/03-endpoints-to-stored-procedures-and-systems/README.md) | How each endpoint reaches the database, events and other systems, plus a map of everything that changes when one field is added | Architecture spec with diagrams, lineage map and impact check |

## Run the proofs

```bash
pip install openapi-spec-validator==0.9.0 pyyaml jsonschema
python3 .github/scripts/check_specs.py                       # specs are valid OpenAPI
python3 sandbox/run_tests.py                                  # 59 contract and behaviour tests
python3 sandbox/ci_check.py                                   # 21 mutation checks (about 2 minutes)
python3 projects/03-endpoints-to-stored-procedures-and-systems/lineage/check_lineage.py
python3 projects/03-endpoints-to-stored-procedures-and-systems/lineage/ci_check.py   # 16 mutation checks
```

Limits: the sandbox is a model built from the specs, by the same person who wrote them, tested on synthetic data. It shows the specs are consistent and buildable. It does not show they are right for real users.

## Why these projects

APIs are products, and a change to one endpoint travels through validation, stored procedures, tables, events, reporting, tools and documentation. These specs show how I make those dependencies visible before a release instead of after an incident.

## Related

My AI work is in a separate repo: [AI Systems Projects](https://github.com/kglatt/ai-systems-projects).

## How these were made

Drafted with AI assistance, then reviewed and edited by me. I own the scoping, the trade-offs and the design decisions.

## About me

I'm Karla Glatt, a product manager focused on payments platforms, APIs and applied AI. [LinkedIn](https://www.linkedin.com/in/karlaglatt)
