#!/usr/bin/env python3
"""Check the OpenAPI specs in this repo.

For every openapi*.yaml under projects/:
1. It is valid OpenAPI 3.1.
2. Every $ref resolves. The validator does not catch a dangling $ref in 3.1 schemas,
   so this script resolves each one itself.
3. Every operation has an operationId and a summary.
4. Its info.license matches the LICENSE file at the repo root.

Run it locally with:  pip install openapi-spec-validator && python3 .github/scripts/check_specs.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import unquote

from openapi_spec_validator import validate
from openapi_spec_validator.readers import read_from_filename

ROOT = Path(__file__).resolve().parents[2]
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def operations(spec: dict):
    for path, item in (spec.get("paths") or {}).items():
        for method, op in item.items():
            if method in HTTP_METHODS:
                yield f"{method.upper()} {path}", op
    for name, item in (spec.get("webhooks") or {}).items():
        for method, op in item.items():
            if method in HTTP_METHODS:
                yield f"WEBHOOK {method.upper()} {name}", op


def refs(node, where=""):
    """Yield (location, $ref value) for every $ref in the document."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield where or "/", value
            else:
                yield from refs(value, f"{where}/{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from refs(value, f"{where}/{i}")


def resolves(doc, pointer: str) -> bool:
    """Follow a JSON pointer such as /components/schemas/Payment through the document."""
    node = doc
    for part in [p for p in unquote(pointer).split("/") if p != ""]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return False
    return True


def dangling(spec: dict, path: Path) -> list[str]:
    problems = []
    for where, ref in refs(spec):
        target, _, pointer = ref.partition("#")
        if target:
            other = (path.parent / target).resolve()
            if not other.exists():
                problems.append(f"{where}: $ref {ref!r} points to a file that does not exist")
                continue
            doc, _ = read_from_filename(str(other))
        else:
            doc = spec
        if pointer and not resolves(doc, pointer):
            problems.append(f"{where}: $ref {ref!r} does not resolve")
    return problems


def check(path: Path, license_text: str) -> list[str]:
    problems: list[str] = []
    spec, _ = read_from_filename(str(path))
    try:
        validate(spec)
    except Exception as exc:  # the validator raises several error types
        return [f"not valid OpenAPI: {str(exc).splitlines()[0]}"]
    problems += dangling(spec, path)
    for label, op in operations(spec):
        if not op.get("operationId"):
            problems.append(f"{label}: missing operationId")
        if not op.get("summary"):
            problems.append(f"{label}: missing summary")
    declared = (spec.get("info", {}).get("license") or {})
    if declared:
        name = declared.get("identifier") or declared.get("name", "")
        if name and name.lower() not in license_text.lower().split("\n", 1)[0]:
            problems.append(f"info.license is {name!r} but LICENSE starts {license_text.splitlines()[0]!r}")
    return problems


def main() -> int:
    license_file = ROOT / "LICENSE"
    if not license_file.exists():
        print("FAIL  LICENSE file is missing")
        return 1
    license_text = license_file.read_text()
    specs = sorted(ROOT.glob("projects/**/openapi*.yaml"))
    if not specs:
        print("FAIL  no OpenAPI specs found under projects/")
        return 1
    failed = 0
    for spec_path in specs:
        problems = check(spec_path, license_text)
        rel = spec_path.relative_to(ROOT)
        if problems:
            failed += 1
            print(f"FAIL  {rel}")
            for p in problems:
                print(f"        {p}")
        else:
            print(f"ok    {rel}")
    print(f"\n{len(specs) - failed}/{len(specs)} specs passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
