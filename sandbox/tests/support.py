"""Shared test helpers: an HTTP client, a webhook receiver, and a spec loader with $ref resolution."""
from __future__ import annotations

import copy
import json
import sys
import threading
import urllib.error
import urllib.request
from collections import namedtuple
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jsonschema
import yaml

SANDBOX = Path(__file__).resolve().parents[1]
ROOT = SANDBOX.parent
sys.path.insert(0, str(SANDBOX))

from harborpay.server import HarborPay  # noqa: E402
from harborpay import services as sv  # noqa: E402

EXTERNAL_SPEC = ROOT / "projects/01-external-merchant-payments-api/openapi.yaml"
INTERNAL_SPEC = ROOT / "projects/02-internal-service-and-admin-apis/openapi-internal.yaml"
START = 1768485600.0   # 2026-01-15T14:00:00Z
R = namedtuple("R", "status body headers")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method, url, body=None, headers=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with OPENER.open(req, timeout=10) as resp:
            status, text, hdrs = resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        status, text, hdrs = exc.code, exc.read(), dict(exc.headers)
    return R(status, json.loads(text) if text else None, {k.lower(): v for k, v in hdrs.items()})


class Api:
    """A merchant or staff client for one running sandbox."""

    def __init__(self, app: HarborPay):
        self.app = app
        self._n = 0

    def token(self, client="client_demo", secret="demo_secret", scope=None) -> str:
        body = {"grant_type": "client_credentials", "client_id": client, "client_secret": secret}
        if scope:
            body["scope"] = scope
        r = http("POST", self.app.external_url + "/oauth/token", body, {"Content-Type": "application/json"})
        assert r.status == 200, r
        return r.body["access_token"]

    def key(self) -> str:
        self._n += 1
        return f"test-key-{self._n:06d}"

    def ext(self, method, path, body=None, token=None, key=None, headers=None, raw=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        if token:
            h["Authorization"] = "Bearer " + token
        if key:
            h["Idempotency-Key"] = key
        return http(method, self.app.external_url + "/v1" + path, body, h, raw)

    def pay(self, token, amount=2499, card="pmt_test_ok", key=None, **extra):
        return self.ext("POST", "/payments", {"amount": amount, "currency": "USD", "payment_method_token": card, **extra},
                        token, key or self.key())

    def internal(self, method, path, body=None, token=None, request_id="req_test_1", headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        if token:
            h["Authorization"] = "Bearer " + token
        if request_id:
            h["X-Request-Id"] = request_id
        return http(method, self.app.internal_url + "/internal/v1" + path, body, h)

    def staff(self, user, *roles) -> str:
        return self.app.auth.issue_staff_token(user, list(roles))


class Receiver:
    """A merchant's webhook endpoint. `codes` is the list of status codes to answer with, then 200."""

    def __init__(self, codes=()):
        self.codes, self.received = list(codes), []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                outer.received.append({"raw": raw, "signature": self.headers.get("Harbor-Signature")})
                code = outer.codes.pop(0) if outer.codes else 200
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hooks"

    def events(self):
        return [json.loads(r["raw"]) for r in self.received]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# ----------------------------------------------------------------------------- spec handling

def load_spec(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def resolve(node, doc, seen=()):
    """Return a copy of node with every local $ref replaced by its target."""
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str):
            ref = node["$ref"]
            if ref in seen:
                raise ValueError(f"circular $ref {ref}")
            target = doc
            for part in ref.lstrip("#/").split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
            return resolve(copy.deepcopy(target), doc, seen + (ref,))
        return {k: resolve(v, doc, seen) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve(v, doc, seen) for v in node]
    return node


def _date_time(value) -> bool:
    if not isinstance(value, str):
        return True
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except ValueError:
        return False


CHECKER = jsonschema.FormatChecker()
CHECKER.checks("date-time")(_date_time)


def validator(schema: dict):
    return jsonschema.Draft202012Validator(schema, format_checker=CHECKER)


def undocumented_fields(instance, schema, path="") -> list[str]:
    """Properties in a response that the schema does not declare. Catches drift the validator allows."""
    found = []
    if isinstance(instance, dict) and isinstance(schema, dict):
        props = schema.get("properties")
        for options in (schema.get("oneOf") or []):
            if isinstance(instance, dict) and options.get("type") == "object":
                found += undocumented_fields(instance, options, path)
        if props is not None and "additionalProperties" not in schema:
            for key, value in instance.items():
                if key not in props:
                    found.append(f"{path}/{key}")
                else:
                    found += undocumented_fields(value, props[key], f"{path}/{key}")
    elif isinstance(instance, list) and isinstance(schema, dict) and "items" in schema:
        for i, item in enumerate(instance):
            found += undocumented_fields(item, schema["items"], f"{path}/{i}")
    return found


def operations(spec: dict):
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method in ("get", "post", "put", "patch", "delete"):
                yield op["operationId"], method.upper(), path, op


def snapshot(app: HarborPay) -> dict:
    """What a running sandbox actually did: used by the lineage check in projects/03 to compare the map with behaviour."""
    db = app.db
    with db.lock:
        columns = {t: [r["name"] for r in db.conn.execute(f"PRAGMA table_info({t})")] for t in sorted(db.tables)}
        outbox_types = sorted(r["type"] for r in db.conn.execute("SELECT DISTINCT type FROM outbox"))
    return {
        "observed": {op: sorted(items) for op, items in app.observed.items()},
        "access": {proc: {k: sorted(v) for k, v in acc.items()} for proc, acc in db.access.items()},
        "emits": {proc: sorted(v) for proc, v in db.emits.items()},
        "columns": columns,
        "outbox_types": outbox_types,
        "procedures": sorted(p.procedure_name for p in vars(__import__("harborpay.db", fromlist=["x"])).values()
                             if hasattr(p, "procedure_name")),
    }
