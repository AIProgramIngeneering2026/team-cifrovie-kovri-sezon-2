import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import override

# Атрибуты, которые есть у любой LogRecord: всё остальное пришло через extra и попадает в запись.
_RECORD_ATTRS: frozenset[str] = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", None, None))
) | {"message", "asctime", "taskName"}
_OWN_FIELDS: tuple[str, ...] = ("ts", "level", "logger", "event", "message")


class JsonFormatter(logging.Formatter):
    """Запись журнала — один JSON-объект в строке (docs/logging.md, «Формат записи»)."""

    @override
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "event": getattr(record, "event", "log"),
            "message": record.getMessage(),
        }
        for key, value in vars(record).items():  # pyright: ignore[reportAny]
            if key not in _RECORD_ATTRS and key not in _OWN_FIELDS:
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


class _JsonHandler(logging.StreamHandler):  # pyright: ignore[reportMissingTypeArgument]
    """Маркер: обработчик уже поставлен, повторный configure_logging ничего не меняет."""


def configure_logging(level: str | None = None) -> None:
    """Корневой логгер пишет JSON в stdout; уровень — аргумент или LOG_LEVEL (по умолчанию INFO)."""
    root = logging.getLogger()
    root.setLevel((level or os.environ.get("LOG_LEVEL", "INFO")).upper())
    if any(isinstance(h, _JsonHandler) for h in root.handlers):
        return
    handler = _JsonHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
