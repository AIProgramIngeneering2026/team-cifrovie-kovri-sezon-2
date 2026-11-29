import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import TracebackType
from typing import Self

import httpx

from app.domain.tool import HttpAdapterError, HttpResponse, HttpStream


@dataclass
class _Response:
    url: str
    status_code: int
    content_type: str | None
    content: bytes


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
        self.content_type = self._response.headers.get("content-type")
        length = self._response.headers.get("content-length")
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
    """HttpAdapter на httpx: таймаут, ограниченный retry сетевых сбоев, лимит размера (tool-contract §5)."""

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

    async def get(self, url: str, *, max_bytes: int) -> HttpResponse:
        error = HttpAdapterError("network_error", "Запрос не выполнен")
        for attempt in range(self._retries + 1):
            if attempt:
                await asyncio.sleep(self._backoff * 2 ** (attempt - 1))
            try:
                return await self._read(url, max_bytes)
            except HttpAdapterError as exc:
                if exc.code == "too_large":
                    raise  # повтор не поможет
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
            )
