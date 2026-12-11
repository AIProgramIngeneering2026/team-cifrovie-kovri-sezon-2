"""Управляемый fake внешнего HTTP-сервиса для тестов интеграции (практика 6).

Сервер слушает 127.0.0.1 на свободном порту, поэтому тесты работают в чистом клоне
без сети и учётных данных поставщика. Маршруты воспроизводят успешный ответ и типовые
нарушения контракта: неверный статус, отсутствующий обязательный заголовок и
некорректное тело при валидных статусе и заголовках. Fake считает полученные запросы.
Тест может задать для пути свою последовательность ответов, задержку, медленную отдачу
тела и обрыв соединения (FakeService.route).
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast, override

OK_BODY = b'{"value": 1, "report": "ok"}'
MISSING_HEADER_BODY = b'{"value": 1}'
INVALID_JSON_BODY = b'{"value": 1'
ERROR_BODY = b'{"error": "unavailable"}'
NOT_FOUND_BODY = b"not found"


@dataclass(frozen=True)
class Route:
    status: int
    content_type: str | None
    body: bytes
    delay: float = 0.0  # пауза перед статусом и заголовками: «зависший» сервис
    chunk_delay: float = 0.0  # тело отдаётся по байту с этой паузой: медленный ответ
    drop: bool = False  # закрыть соединение, ничего не ответив: обрыв связи


def drop() -> Route:
    return Route(0, None, b"", drop=True)


ROUTES: dict[str, Route] = {
    "/ok": Route(200, "application/json", OK_BODY),
    # 200 и читаемое тело, но нет обязательного Content-Type.
    "/missing-content-type": Route(200, None, MISSING_HEADER_BODY),
    # 200 и Content-Type: application/json, но тело не является JSON.
    "/invalid-json": Route(200, "application/json", INVALID_JSON_BODY),
    "/unavailable": Route(503, "application/json", ERROR_BODY),
}


class _Handler(BaseHTTPRequestHandler):
    protocol_version: str = "HTTP/1.1"

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        server = cast(_Server, self.server)
        route = server.next_route(path)
        if route.delay and server.stopping.wait(route.delay):
            return  # fake останавливается: зависший ответ больше никто не ждёт
        if route.drop:
            self.close_connection = True
            return
        _ = self.send_response(route.status)
        if route.content_type is not None:
            self.send_header("Content-Type", route.content_type)
        self.send_header("Content-Length", str(len(route.body)))
        self.end_headers()
        if not route.chunk_delay:
            _ = self.wfile.write(route.body)
            return
        for i in range(len(route.body)):
            _ = self.wfile.write(route.body[i : i + 1])
            self.wfile.flush()
            if server.stopping.wait(route.chunk_delay):
                return

    @override
    def log_message(self, format: str, *args: object) -> None:
        # Логи fake-сервера не нужны в выводе pytest.
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads: bool = True
    requests: list[str]

    def __init__(
        self, server_address: tuple[str, int], handler: type[BaseHTTPRequestHandler]
    ) -> None:
        super().__init__(server_address, handler)
        self.requests = []
        self.stopping: threading.Event = threading.Event()
        self.scripted: dict[str, deque[Route]] = {}
        self._lock: threading.Lock = threading.Lock()

    def next_route(self, path: str) -> Route:
        """Записать запрос и выбрать ответ: заданная тестом очередь, затем ROUTES."""
        with self._lock:
            self.requests.append(path)
            queue = self.scripted.get(path)
            if queue:
                # Последний ответ очереди повторяется для всех следующих запросов.
                return queue.popleft() if len(queue) > 1 else queue[0]
        return ROUTES.get(path, Route(404, "text/plain", NOT_FOUND_BODY))

    @override
    def handle_error(self, request: object, client_address: object) -> None:
        # Клиент закрыл соединение по таймауту — для fake это штатно, трассировка не нужна.
        pass


class FakeService:
    """Запущенный fake-сервис: базовый URL и журнал полученных запросов."""

    def __init__(self) -> None:
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="fake-external-service", daemon=True
        )

    @property
    def base_url(self) -> str:
        host = str(self._server.server_address[0])
        port = int(self._server.server_address[1])
        return f"http://{host}:{port}"

    @property
    def requests(self) -> list[str]:
        """Пути всех полученных запросов в порядке поступления."""
        return list(self._server.requests)

    def request_count(self, path: str) -> int:
        return self._server.requests.count(path)

    def route(self, path: str, *responses: Route) -> str:
        """Задать ответы на path по порядку (последний повторяется); вернуть полный URL."""
        with self._server._lock:  # pyright: ignore[reportPrivateUsage]
            self._server.scripted[path] = deque(responses)
        return f"{self.base_url}{path}"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.stopping.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@contextmanager
def run_fake_service() -> Iterator[FakeService]:
    """Запустить fake-сервис на время теста."""
    service = FakeService()
    service.start()
    try:
        yield service
    finally:
        service.close()
