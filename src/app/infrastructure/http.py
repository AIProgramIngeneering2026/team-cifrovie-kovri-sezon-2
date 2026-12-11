import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Self

import httpx

from app.domain.tool import HttpAdapterError, HttpResponse, HttpStream

# Повторяем только временные сбои (tool-contract §7, fetch). Нарушение контракта,
# too_large и прочие статусы повтором не лечатся.
_TRANSIENT_ERRORS = frozenset({"network_error", "timeout"})
_TRANSIENT_STATUSES = frozenset({429, 502, 503, 504})

CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 10.0
ATTEMPT_TIMEOUT = 15.0
TOTAL_BUDGET = 40.0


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
        except httpx.TimeoutException as exc:
            raise HttpAdapterError(
                "timeout", "Превышено время ожидания ответа"
            ) from exc
        except httpx.TransportError as exc:
            raise HttpAdapterError("network_error", _describe(exc)) from exc


def _too_large(max_bytes: int) -> str:
    return f"Ответ больше {max_bytes} байт"


def _describe(exc: httpx.TransportError) -> str:
    return f"Сетевая ошибка: {type(exc).__name__}"


def _is_transient(exc: HttpAdapterError) -> bool:
    return exc.code in _TRANSIENT_ERRORS or (
        exc.code == "http_status" and exc.status_code in _TRANSIENT_STATUSES
    )


class HttpxAdapter:
    """HttpAdapter на httpx: таймауты, ограниченный retry временных сбоев, лимит размера.

    После чтения тела проверяет контракт операции: успешный статус и обязательные заголовки.
    Ожидание ограничено дважды: каждая попытка — attempt_timeout (подключение и чтение
    отдельно — таймаутами httpx), вызов get целиком — total_budget вместе с повторами и паузами.
    Новая попытка не начинается, если пауза и её таймаут не помещаются в остаток бюджета
    (tool-contract §7, fetch).
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        retries: int = 2,
        backoff: float = 0.5,
        connect_timeout: float = CONNECT_TIMEOUT,
        read_timeout: float = READ_TIMEOUT,
        attempt_timeout: float = ATTEMPT_TIMEOUT,
        total_budget: float = TOTAL_BUDGET,
    ) -> None:
        self._client: httpx.AsyncClient = client or httpx.AsyncClient(
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            follow_redirects=True,
        )
        self._retries: int = retries
        self._backoff: float = backoff
        self._attempt_timeout: float = attempt_timeout
        self._total_budget: float = total_budget

    async def get(
        self,
        url: str,
        *,
        max_bytes: int,
        required_headers: Sequence[str] = (),
    ) -> HttpResponse:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._total_budget
        attempt = 0
        while True:
            try:
                response = await self._attempt(url, max_bytes, deadline)
                _check_contract(response, required_headers)
                return response
            except HttpAdapterError as exc:
                if not _is_transient(exc) or attempt >= self._retries:
                    raise  # повтор не поможет или попытки кончились
                delay = self._backoff * 2**attempt
                if loop.time() + delay + self._attempt_timeout > deadline:
                    raise  # следующая попытка не уложится в общий бюджет
                attempt += 1
                await asyncio.sleep(delay)

    def stream(self, url: str, *, max_bytes: int) -> HttpStream:
        return _Stream(self._client, url, max_bytes)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _attempt(self, url: str, max_bytes: int, deadline: float) -> _Response:
        """Одна попытка: не дольше attempt_timeout и не позже общего срока."""
        loop = asyncio.get_running_loop()
        limit = min(self._attempt_timeout, deadline - loop.time())
        try:
            async with asyncio.timeout(limit):
                return await self._read(url, max_bytes)
        except TimeoutError as exc:
            raise HttpAdapterError(
                "timeout", "Превышено время ожидания ответа"
            ) from exc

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
