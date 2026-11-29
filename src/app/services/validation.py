from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic_core import ErrorDetails

type Location = Literal["body", "query", "path", "header"]


@dataclass(frozen=True)
class FieldIssue:
    """Одно нарушение проверки — элемент details.fields (FieldError в openapi.yaml)."""

    field: str
    location: Location
    code: str
    message: str


class ValidationFailed(Exception):
    """Запрос не прошёл проверку; в API — 422 validation_error."""

    code: str = "validation_error"

    def __init__(self, fields: Sequence[FieldIssue]) -> None:
        super().__init__("Параметры запроса не прошли проверку")
        self.fields: list[FieldIssue] = list(fields)


# Тип ошибки pydantic → код нарушения из FieldError.code.
_CODES: dict[str, str] = {
    "missing": "required",
    "extra_forbidden": "unknown_field",
    "greater_than": "less_than_minimum",
    "greater_than_equal": "less_than_minimum",
    "less_than": "greater_than_maximum",
    "less_than_equal": "greater_than_maximum",
    "too_short": "too_short",
    "string_too_short": "too_short",
    "too_long": "too_long",
    "string_too_long": "too_long",
    "uuid_parsing": "invalid_uuid",
    "uuid_type": "invalid_uuid",
    "uuid_version": "invalid_uuid",
    "url_parsing": "invalid_url",
    "url_scheme": "invalid_url",
    "url_type": "invalid_url",
    "url_too_long": "invalid_url",
    "url_syntax_violation": "invalid_url",
    "not_unique": "not_unique",
    "enum": "invalid_format",
    "literal_error": "invalid_format",
}

_TYPE_ERRORS = {
    "int_type",
    "int_parsing",
    "int_from_float",
    "float_type",
    "float_parsing",
    "string_type",
    "bool_type",
    "bool_parsing",
    "dict_type",
    "list_type",
    "model_type",
    "model_attributes_type",
}

_MESSAGES: dict[str, str] = {
    "required": "Поле обязательно",
    "unknown_field": "Неизвестное поле",
    "invalid_type": "Неверный тип значения",
    "invalid_uuid": "Ожидается UUID",
    "invalid_url": "Ожидается адрес http или https",
    "not_unique": "Значения не должны повторяться",
    "invalid_format": "Неверный формат значения",
}


def _code(error: ErrorDetails) -> str:
    kind = error["type"]
    if kind in _TYPE_ERRORS:
        return "invalid_type"
    return _CODES.get(kind, "invalid_format")


def _message(code: str, error: ErrorDetails) -> str:
    ctx = error.get("ctx") or {}
    match code:
        case "less_than_minimum":
            bound = ctx.get("ge", ctx.get("gt"))
            return f"Значение должно быть не меньше {bound}"
        case "greater_than_maximum":
            bound = ctx.get("le", ctx.get("lt"))
            return f"Значение должно быть не больше {bound}"
        case "too_short":
            return f"Слишком короткое значение: минимум {ctx.get('min_length')}"
        case "too_long":
            return f"Слишком длинное значение: максимум {ctx.get('max_length')}"
        case _:
            return _MESSAGES.get(code, "Неверное значение")


def issues_from_pydantic(
    errors: Sequence[ErrorDetails], location: Location, prefix: Sequence[str] = ()
) -> list[FieldIssue]:
    """Ошибки pydantic → нарушения с путём к полю через точку (params.urls.2)."""
    issues: list[FieldIssue] = []
    for error in errors:
        path = [*prefix, *(str(p) for p in error["loc"])]
        code = _code(error)
        issues.append(
            FieldIssue(
                field=".".join(path) or location,
                location=location,
                code=code,
                message=_message(code, error),
            )
        )
    return issues
