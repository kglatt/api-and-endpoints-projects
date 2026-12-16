"""Shared helpers: load the two OpenAPI specs and the lineage map, and walk $ref links between schemas."""
from __future__ import annotations

from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SPEC_FILES = {
    "external": ROOT / "projects/01-external-merchant-payments-api/openapi.yaml",
    "internal": ROOT / "projects/02-internal-service-and-admin-apis/openapi-internal.yaml",
}
LINEAGE_FILE = HERE / "lineage.yaml"
METHODS = ("get", "post", "put", "patch", "delete")


def load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_specs() -> dict[str, dict]:
    return {surface: load_yaml(path) for surface, path in SPEC_FILES.items()}


def load_lineage() -> dict:
    return load_yaml(LINEAGE_FILE)


def operations(specs: dict[str, dict]) -> dict[str, dict]:
    """operationId -> {surface, method, path, op}. The path is as written in the spec."""
    found = {}
    for surface, spec in specs.items():
        for path, item in spec["paths"].items():
            for method in METHODS:
                if method in item:
                    op = item[method]
                    found[op["operationId"]] = {"surface": surface, "method": method.upper(), "path": path, "op": op}
    return found


def refs_in(node, into: set | None = None) -> set[str]:
    """Names of every component schema referenced anywhere inside node, without following them."""
    into = set() if into is None else into
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith("#/components/schemas/"):
                into.add(value.rsplit("/", 1)[1])
            else:
                refs_in(value, into)
    elif isinstance(node, list):
        for value in node:
            refs_in(value, into)
    return into


def reachable(schema_names: set[str], spec: dict) -> set[str]:
    """Every schema reachable from the given ones by following $ref links."""
    seen, todo = set(), list(schema_names)
    while todo:
        name = todo.pop()
        if name in seen or name not in spec["components"]["schemas"]:
            continue
        seen.add(name)
        todo.extend(refs_in(spec["components"]["schemas"][name]))
    return seen


def success_schemas(op: dict) -> set[str]:
    """Schemas directly named by the operation's 2xx responses."""
    found = set()
    for status, resp in op["responses"].items():
        if str(status).startswith("2"):
            found |= refs_in(resp)
    return found


def request_schemas(op: dict) -> set[str]:
    return refs_in(op.get("requestBody", {}))


def webhook_schemas(spec: dict) -> set[str]:
    return refs_in(spec.get("webhooks", {}))


def property_names(spec: dict, schema: str) -> list[str]:
    return list((spec["components"]["schemas"][schema].get("properties") or {}).keys())


def spec_of_schema(specs: dict[str, dict], schema: str) -> str | None:
    for surface, spec in specs.items():
        if schema in spec["components"]["schemas"]:
            return surface
    return None
