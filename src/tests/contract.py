import re
from functools import cache
from typing import Any, cast, override
from urllib.parse import urlsplit

import httpx
from fastapi.testclient import TestClient
from jsonschema import Draft7Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT7

from app.main import load_contract

type Json = Any  # pyright: ignore[reportExplicitAny]

ROOT_URI = "urn:contract"


def _to_json_schema(node: Json) -> Json:
    """OpenAPI 3.0 → JSON Schema: nullable — anyOf с null, ссылки — абсолютные (urn:contract#/...)."""
    if isinstance(node, list):
        return [_to_json_schema(n) for n in cast(list[Json], node)]
    if not isinstance(node, dict):
        return node
    node = cast(dict[str, Json], node)
    converted = {k: _to_json_schema(v) for k, v in node.items() if k != "nullable"}
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#"):
        converted["$ref"] = ROOT_URI + ref
    if node.get("nullable") is True:
        return {"anyOf": [{"type": "null"}, converted]}
    return converted


@cache
def _registry() -> Registry[Json]:
    document = _to_json_schema(load_contract())
    return Registry().with_resource(
        ROOT_URI, Resource(contents=document, specification=DRAFT7)
    )


def _resolve(node: dict[str, Json]) -> dict[str, Json]:
    ref = node.get("$ref")
    if not isinstance(ref, str):
        return node
    resolved = _registry().resolver(ROOT_URI).lookup(ref).contents
    return cast(dict[str, Json], resolved)


def _template_regex(template: str) -> re.Pattern[str]:
    return re.compile("^" + re.sub(r"\{[^/]+\}", "[^/]+", template) + "$")


def find_operation(method: str, path: str) -> tuple[str, dict[str, Json]]:
    """Шаблон пути и операция контракта для запроса; нет в контракте — AssertionError."""
    paths = cast(dict[str, dict[str, Json]], _to_json_schema(load_contract())["paths"])
    # Точные шаблоны раньше шаблонов с параметрами: /api/tasks/ws раньше /api/tasks/{task_id}.
    for template in sorted(paths, key=lambda t: t.count("{")):
        if _template_regex(template).match(path):
            operation = paths[template].get(method.lower())
            assert operation is not None, f"{method} {template} нет в контракте"
            return template, cast(dict[str, Json], operation)
    raise AssertionError(f"{method} {path} нет в контракте")


def assert_matches_contract(method: str, path: str, response: httpx.Response) -> None:
    """Статус ответа описан в контракте операции, тело проходит его схему."""
    template, operation = find_operation(method, path)
    responses = cast(dict[str, Json], operation["responses"])
    status = str(response.status_code)
    assert status in responses, (
        f"{method} {template}: статус {status} не описан в контракте"
    )
    spec = _resolve(cast(dict[str, Json], responses[status]))
    content = cast(dict[str, Json] | None, spec.get("content"))
    if content is None:
        assert not response.content, f"{method} {template} {status}: тело не ожидается"
        return
    schema = cast(dict[str, Json], content["application/json"])["schema"]
    validator = Draft7Validator(schema, registry=_registry())
    errors = sorted(validator.iter_errors(response.json()), key=lambda e: list(e.path))
    assert not errors, f"{method} {template} {status}: " + "; ".join(
        f"{list(e.path)}: {e.message}" for e in errors
    )


class ContractClient(TestClient):
    """TestClient, который сверяет с docs/api/openapi.yaml каждый ответ API."""

    @override
    def request(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, method: str, url: httpx.URL | str, **kwargs: Json
    ) -> httpx.Response:
        response = super().request(method, url, **kwargs)  # pyright: ignore[reportAny]
        path = urlsplit(str(url)).path
        if path.startswith("/api/"):
            assert_matches_contract(method, path, response)
        return response
