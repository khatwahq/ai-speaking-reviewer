"""docs/API.md cannot drift from the service: its JSON examples have exactly the fields of the real answers.

It once described a `result` wrapper that never existed, and an API customer stored 0 for every recording because of it.
"""

import json
import re
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from speaking_reviewer.api import assessments, audio, billing, quotas, references, tenant
from speaking_reviewer.openapi_export import tenant_openapi

DOC = (Path(__file__).parents[1] / "docs/API.md").read_text()
EXAMPLES = re.findall(r"<!-- answer: (\w+) (\S+) (\d+) -->\n```json\n(.*?)```", DOC, re.S)
ROUTERS = (tenant.router, assessments.router, audio.router, references.router, quotas.router, billing.tenant_router)
ROUTES = {(m, r.path): r for router in ROUTERS for r in router.routes for m in r.methods}


def _filled(model, example):
    """The example as the service would send it: every field present, nothing it does not know."""
    adapter = TypeAdapter(model)
    return adapter.dump_python(adapter.validate_json(example), mode="json", by_alias=True)


@pytest.mark.parametrize(("method", "path", "status", "example"), EXAMPLES, ids=[f"{m} {p}" for m, p, *_ in EXAMPLES])
def test_an_example_is_exactly_what_the_service_answers(method, path, status, example):
    route = ROUTES[method, path]
    assert (route.status_code or 200) == int(status)
    assert json.loads(example) == _filled(route.response_model, example)


def test_every_answer_an_api_customer_gets_has_an_example():
    served = {(m.upper(), path) for path, item in tenant_openapi()["paths"].items() for m in item}
    assert set(ROUTES) == served  # a new router must be added to ROUTERS above
    shown = {str(ROUTES[m, p].response_model) for m, p, *_ in EXAMPLES}
    answers = {k: r.response_model for k, r in ROUTES.items() if r.response_model}
    missing = [k for k, model in answers.items() if str(model) not in shown and k != ("GET", "/v1/extra-requests")]
    assert answers and not missing  # GET /v1/extra-requests is a list of the POST's answer


def test_every_json_block_is_checked():
    assert DOC.count("```json") == len(EXAMPLES)


def test_the_check_notices_the_old_mistakes():
    flat = next(e for m, p, _, e in EXAMPLES if p == "/v1/assessments/{assessment_id}")
    model = ROUTES["GET", "/v1/assessments/{assessment_id}"].response_model
    body = json.loads(flat)
    wrapped = {k: body[k] for k in ("id", "attempt_id", "status", "locale", "error")} | {"result": body["scores"]}
    assert wrapped != _filled(model, json.dumps(wrapped))
    del body["transcript"]
    assert body != _filled(model, json.dumps(body))
