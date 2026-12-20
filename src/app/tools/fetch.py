import asyncio
import json
from typing import ClassVar, Literal, override

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    JsonValue,
    RootModel,
    field_validator,
)
from pydantic_core import PydanticCustomError

from app.correlation import bind, bind_job, current, reset
from app.domain.tool import HttpAdapter, HttpAdapterError, Tool, ToolContext

MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 64 * 1024
# Контракт внешнего ответа для fetch: успешный статус и явно указанный тип содержимого.
REQUIRED_HEADERS: tuple[str, ...] = ("content-type",)

type FetchErrorCode = Literal[
    "http_status",
    "contract_violation",
    "invalid_body",
    "network_error",
    "timeout",
    "too_large",
]
# Коды адаптера, которые остаются кодами элемента результата; остальные — network_error.
_ADAPTER_ERROR_CODES: dict[str, FetchErrorCode] = {
    "http_status": "http_status",
    "contract_violation": "contract_violation",
    "timeout": "timeout",
    "too_large": "too_large",
}


class FetchParams(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    urls: list[HttpUrl] = Field(min_length=1, max_length=20)

    @field_validator("urls")
    @classmethod
    def _unique(cls, urls: list[HttpUrl]) -> list[HttpUrl]:
        if len({str(u) for u in urls}) != len(urls):
            raise PydanticCustomError("not_unique", "адреса не должны повторяться")
        return urls


class FetchError(BaseModel):
    code: FetchErrorCode
    message: str


class FetchItem(BaseModel):
    url: str
    ok: bool
    status_code: int | None
    content_type: str | None
    body: JsonValue
    error: FetchError | None


class FetchResult(RootModel[list[FetchItem]]):
    """Ответы в порядке params.urls; недоступный URL — элемент с ok=false."""


class FetchTool(Tool[FetchParams, FetchResult]):
    """Параллельный GET; ошибки по URL — часть результата (tool-contract §7)."""

    type: ClassVar[str] = "fetch"
    params_model: ClassVar[type[BaseModel]] = FetchParams
    result_model: ClassVar[type[BaseModel]] = FetchResult
    timeout_seconds: ClassVar[int] = 120

    @override
    async def run(self, params: FetchParams, ctx: ToolContext) -> FetchResult:
        # TaskGroup отменяет остальные запросы при отмене задания или ошибке в коде.
        bind(ctx.request_id or ctx.job_id or "")
        try:
            async with asyncio.TaskGroup() as tg:
                tasks = [
                    tg.create_task(_fetch_one(ctx.http, str(url))) for url in params.urls
                ]
            return FetchResult([t.result() for t in tasks])
        finally:
            reset(ctx.token) if hasattr(ctx, "token") else None


async def _fetch_one(http: HttpAdapter, url: str) -> FetchItem:
    try:
        response = await http.get(
            url, max_bytes=MAX_RESPONSE_BYTES, required_headers=REQUIRED_HEADERS
        )
    except HttpAdapterError as exc:
        code: FetchErrorCode = _ADAPTER_ERROR_CODES.get(exc.code, "network_error")
        return _failed(
            url, exc.status_code, exc.content_type, code, exc.message
        )

    if not 200 <= response.status_code < 300:
        return _failed(
            url,
            response.status_code,
            response.content_type,
            "http_status",
            f"Сервер ответил {response.status_code}",
        )
    try:
        body = _parse_body(response.content, response.content_type)
    except ValueError:
        return _failed(
            url,
            response.status_code,
            response.content_type,
            "invalid_body",
            "Тело не является корректным JSON при Content-Type application/json",
        )
    return FetchItem(
        url=url,
        ok=True,
        status_code=response.status_code,
        content_type=response.content_type,
        body=body,
        error=None,
    )


def _failed(
    url: str,
    status_code: int | None,
    content_type: str | None,
    code: FetchErrorCode,
    message: str,
) -> FetchItem:
    return FetchItem(
        url=url,
        ok=False,
        status_code=status_code,
        content_type=content_type,
        body=None,
        error=FetchError(code=code, message=message),
    )


def _parse_body(content: bytes, content_type: str | None) -> JsonValue:
    if content_type and "json" in content_type.lower():
        # Заголовок обещает JSON: синтаксически неверное тело — ошибка, а не текст.
        parsed: JsonValue = json.loads(content)  # pyright: ignore[reportAny]
        return parsed
    return content[:MAX_TEXT_BYTES].decode("utf-8", errors="replace")
