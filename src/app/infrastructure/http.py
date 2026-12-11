import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Self

import httpx

from app.domain.tool import HttpAdapterError, HttpResponse, HttpStream

# Повторяем только временные сбои. Нарушение контракта ответа повтором не лечится.
_TRANSIENT_ERRORS = frozenset({"network_error", "timeout"})


@dataclass
class _Response:
    url: str
    status_code: int
    content_type: str | None
    content: bytes
    headers: Mapping[str, str]


class _Stream:
    def __init__(self, client: httpx.AsyncClient, url: str, max_bytes: int) -> None:
        self._client: httpx.AsyncClient = client
        self._request_url: str = url
        self._max_bytes: int = max_bytes
        self._response: httpx.Response | None = None
        self.url: str = url
        self.status_code: int = 0
        self.content_type: str | None = None
        self.content_length: int | None = None
        self.headers: dict[str, str] = {}

    async def __aenter__(self) -> Self:
        try:
            request = self._client.build_request("GET", self._request_url)
            self._response = await self._client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise HttpAdapterError(
                "timeout", "Превышено время ожидания ответа"
            ) from exc
        except httpx.TransportError as exc:
            raise HttpAdapterError("network_error", _describe(exc)) from exc
        self.url = str(self._response.url)
        self.status_code = self._response.status_code
        self.headers = {name.lower(): value for name, value in self._response.headers.items()}
        self.content_type = self.headers.get("content-type")
        length = self.headers.get("content-length")
        self.content_length = int(length) if length and length.isdigit() else None
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._response is not None:
            await self._response.aclose()

    async def iter_bytes(self) -> AsyncIterator[bytes]:
        assert self._response is not None
        read = 0
        try:
            async for chunk in self._response.aiter_bytes():
                read += len(chunk)
                if read > self._max_bytes:
                    raise HttpAdapterError("too_large", _too_large(self._max_bytes))
                yield chunk
        except httpx.TransportError as exc:
            raise HttpAdapterError("network_error", _describe(exc)) from exc


def _too_large(max_bytes: int) -> str:
    return f"Ответ больше {max_bytes} байт"


def _describe(exc: httpx.TransportError) -> str:
    return f"Сетевая ошибка: {type(exc).__name__}"


class HttpxAdapter:
    """HttpAdapter на httpx: таймаут, ограниченный retry сетевых сбоев, лимит размера.

    После чтения тела проверяет контракт операции: успешный статус и обязательные заголовки
    (tool-contract §4–5).
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        retries: int = 2,
        backoff: float = 0.5,
    ) -> None:
        self._client: httpx.AsyncClient = client or httpx.AsyncClient(
            timeout=httpx.Timeout(10.0), follow_redirects=True
        )
        self._retries: int = retries
        self._backoff: float = backoff

    async def get(
        self,
        url: str,
        *,
        max_bytes: int,
        required_headers: Sequence[str] = (),
    ) -> HttpResponse:
        error = HttpAdapterError("network_error", "Запрос не выполнен")
        for attempt in range(self._retries + 1):
            if attempt:
                await asyncio.sleep(self._backoff * 2 ** (attempt - 1))
            try:
                response = await self._read(url, max_bytes)
                _check_contract(response, required_headers)
                return response
            except HttpAdapterError as exc:
                if exc.code not in _TRANSIENT_ERRORS:
                    raise  # повтор не поможет: ошибка ответа или контракта
                error = exc
        raise error

    def stream(self, url: str, *, max_bytes: int) -> HttpStream:
        return _Stream(self._client, url, max_bytes)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _read(self, url: str, max_bytes: int) -> _Response:
        async with _Stream(self._client, url, max_bytes) as stream:
            if stream.content_length is not None and stream.content_length > max_bytes:
                raise HttpAdapterError("too_large", _too_large(max_bytes))
            body = bytearray()
            async for chunk in stream.iter_bytes():
                body.extend(chunk)
            return _Response(
                url=stream.url,
                status_code=stream.status_code,
                content_type=stream.content_type,
                content=bytes(body),
                headers=stream.headers,
            )


def _check_contract(response: _Response, required_headers: Sequence[str]) -> None:
    """Проверить ответ по контракту операции после полного чтения тела."""
    details: dict[str, object] = {"bytes_read": len(response.content)}
    if not 200 <= response.status_code < 300:
        raise HttpAdapterError(
            "http_status",
            f"Сервер ответил {response.status_code}",
            status_code=response.status_code,
            content_type=response.content_type,
            details=details,
        )
    for name in required_headers:
        if not response.headers.get(name.lower()):
            raise HttpAdapterError(
                "contract_violation",
                f"В ответе нет обязательного заголовка {name}",
                status_code=response.status_code,
                content_type=response.content_type,
                details={**details, "missing_header": name},
            )
