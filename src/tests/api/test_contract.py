from typing import Any, cast

from fastapi.openapi.utils import get_openapi

from app.main import create_app, load_contract

type Json = Any  # pyright: ignore[reportExplicitAny]

# Операции контракта, которые пока не реализованы: аутентификация, расписания, health check,
# предложения агента и решения оператора (контракт подготовлен в практике 8.2).
NOT_IMPLEMENTED = {
    "requestOtp",
    "validateOtp",
    "createApiKey",
    "listSchedules",
    "createSchedule",
    "getSchedule",
    "deleteSchedule",
    "pauseSchedule",
    "resumeSchedule",
    "healthCheck",
    "requestTaskProposal",
    "getTaskProposal",
    "decideProposal",
}
METHODS = {"get", "post", "put", "patch", "delete"}


def _code_operations() -> dict[str, dict[str, Json]]:
    """Схема, которую FastAPI выводит из кода маршрутов: operationId → операция с путём и методом."""
    app = create_app()
    paths = cast(
        dict[str, dict[str, Json]],
        get_openapi(title="code", version="0", routes=app.routes)["paths"],
    )
    return {
        op["operationId"]: {**op, "path": path, "method": method}
        for path, item in paths.items()
        for method, op in item.items()
    }


def _resolve(node: dict[str, Json]) -> dict[str, Json]:
    ref = node.get("$ref")
    if not isinstance(ref, str):
        return node
    target: Json = load_contract()
    for part in ref.removeprefix("#/").split("/"):
        target = target[part]
    return cast(dict[str, Json], target)


def _contract_operations() -> dict[str, dict[str, Json]]:
    operations: dict[str, dict[str, Json]] = {}
    for path, item in cast(
        dict[str, dict[str, Json]], load_contract()["paths"]
    ).items():
        shared = cast(list[Json], item.get("parameters", []))
        for method, op in item.items():
            if method in METHODS:
                params = [*shared, *cast(list[Json], op.get("parameters", []))]
                operations[op["operationId"]] = {
                    **op,
                    "path": path,
                    "method": method,
                    "parameters": [_resolve(p) for p in params],
                }
    return operations


def _params(op: dict[str, Json]) -> set[tuple[str, str, bool]]:
    return {
        (p["name"].lower(), p["in"], bool(p.get("required", False)))
        for p in cast(list[dict[str, Json]], op.get("parameters", []))
    }


def test_code_implements_exactly_contract_operations_except_pending() -> None:
    assert set(_code_operations()) == set(_contract_operations()) - NOT_IMPLEMENTED


def test_code_operations_match_contract_path_method_and_parameters() -> None:
    contract = _contract_operations()
    for operation_id, code_op in _code_operations().items():
        documented = contract[operation_id]
        assert (code_op["path"], code_op["method"]) == (
            documented["path"],
            documented["method"],
        ), operation_id
        assert _params(code_op) == _params(documented), operation_id


def test_docs_show_contract_from_repository() -> None:
    assert create_app().openapi() == load_contract()
