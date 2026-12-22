"""Write the tenant API's OpenAPI schema to docs/openapi.json: PYTHONPATH=src python -m speaking_reviewer.openapi_export

Only the `/v1` routes (X-Api-Key); the admin API is not part of this contract. The service itself serves no schema.
"""

import json
import re
from pathlib import Path
from typing import Any

from fastapi.openapi.utils import get_openapi

from speaking_reviewer.main import app

TARGET = Path(__file__).resolve().parents[2] / "docs" / "openapi.json"
_SCHEMA_REF = re.compile(r'"#/components/schemas/([^"]+)"')


def tenant_openapi() -> dict[str, Any]:
    full = get_openapi(title="AI Speaking Reviewer: tenant API", version=app.version, routes=app.routes)
    paths = {path: item for path, item in full["paths"].items() if path.startswith("/v1/")}
    for item in paths.values():
        for operation in item.values():  # the key header is one security scheme, not a parameter of every call
            params = [p for p in operation.get("parameters", []) if p["name"].lower() != "x-api-key"]
            operation.pop("parameters", None)
            if params:
                operation["parameters"] = params
    every = full["components"]["schemas"]
    used: dict[str, Any] = {}
    pending = _SCHEMA_REF.findall(json.dumps(paths))
    while pending:
        name = pending.pop()
        if name not in used:
            used[name] = every[name]
            pending += _SCHEMA_REF.findall(json.dumps(every[name]))
    return {
        "openapi": full["openapi"],
        "info": full["info"],
        "security": [{"ApiKey": []}],
        "paths": paths,
        "components": {
            "schemas": dict(sorted(used.items())),
            "securitySchemes": {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-Api-Key"}},
        },
    }


def render() -> str:
    return json.dumps(tenant_openapi(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    TARGET.write_text(render(), encoding="utf-8")
