import asyncio
from collections.abc import Iterable
from typing import ClassVar, override

from pydantic import BaseModel, JsonValue

from app.domain.proposal import (
    MAX_EVIDENCE,
    AgentAnswer,
    ProposalAction,
    ProposalAgentInput,
    ProposalFetchItem,
)
from app.domain.tool import Tool, ToolContext

# Ответ по сценарию теста: готовый JSON агента или задержка дольше таймаута.
type Scripted = dict[str, JsonValue] | float

_UPSTREAM_CODES = frozenset({"network_error", "timeout"})
_CONTRACT_CODES = frozenset({"contract_violation", "invalid_body", "too_large"})


class MockProposalAgent(Tool[ProposalAgentInput, AgentAnswer]):
    """Агент без LLM и сети: детерминированные советы по разрешённому контексту fetch.

    Не регистрируется в Registry: его нельзя запустить как задание или поставить в очередь.
    Для тестов можно задать заранее подготовленные ответы — они возвращаются по очереди,
    в том числе некорректные: проверять их — задача сервиса, не агента.
    """

    type: ClassVar[str] = "proposal_agent"
    params_model: ClassVar[type[BaseModel]] = ProposalAgentInput
    result_model: ClassVar[type[BaseModel]] = AgentAnswer
    timeout_seconds: ClassVar[int] = 5

    def __init__(self, script: Iterable[Scripted] = ()) -> None:
        self.script: list[Scripted] = list(script)
        self.calls: int = 0

    @override
    async def run(self, params: ProposalAgentInput, ctx: ToolContext) -> AgentAnswer:
        self.calls += 1
        if self.script:
            scripted = self.script.pop(0)
            if isinstance(scripted, dict):
                return AgentAnswer(scripted)
            # «Агент завис»: сервис прервёт вызов по своему таймауту.
            await asyncio.sleep(scripted)
        return AgentAnswer(advise(params))


def advise(context: ProposalAgentInput) -> dict[str, JsonValue]:
    if context.error is not None:
        if context.error.code == "timeout":
            return _answer(
                ProposalAction.CHECK_UPSTREAM_SERVICE,
                "Задание не уложилось во время выполнения. Перед повтором проверьте, отвечают ли внешние сервисы.",
                [("status", context.status), ("error.code", context.error.code)],
                0.7,
            )
        return _answer(
            ProposalAction.MANUAL_REVIEW,
            "Задание завершилось ошибкой исполнителя. Разберите ошибку вручную.",
            [("status", context.status), ("error.code", context.error.code)],
            0.6,
        )
    items = context.result or []
    for i, item in enumerate(items):
        if not item.ok:
            return _for_failed_item(i, item)
    return _answer(
        ProposalAction.NO_ACTION,
        "Все адреса ответили успешно, вмешательство не требуется.",
        [
            ("status", context.status),
            *(
                (f"result[{i}].ok", True)
                for i in range(min(len(items), MAX_EVIDENCE - 1))
            ),
        ],
        0.95,
    )


def _for_failed_item(i: int, item: ProposalFetchItem) -> dict[str, JsonValue]:
    code = item.error_code or "unknown"
    facts: list[tuple[str, JsonValue]] = [(f"result[{i}].ok", False)]
    if item.error_code is not None:
        facts.append((f"result[{i}].error_code", item.error_code))
    if item.status_code is not None:
        facts.append((f"result[{i}].status_code", item.status_code))
    if code in _UPSTREAM_CODES or (item.status_code or 0) >= 500:
        return _answer(
            ProposalAction.CHECK_UPSTREAM_SERVICE,
            f"Адрес {i + 1} не получил успешного ответа. Перед повтором проверьте доступность внешнего сервиса.",
            facts,
            0.85,
        )
    if code in _CONTRACT_CODES:
        return _answer(
            ProposalAction.CHECK_RESPONSE_CONTRACT,
            f"Ответ адреса {i + 1} нарушает контракт. Сверьте тип содержимого и формат с внешним API.",
            facts,
            0.8,
        )
    return _answer(
        ProposalAction.MANUAL_REVIEW,
        f"Адрес {i + 1} ответил ошибкой клиента. Проверьте адрес и права доступа вручную.",
        facts,
        0.5,
    )


def _answer(
    action: ProposalAction,
    reason: str,
    facts: Iterable[tuple[str, JsonValue]],
    confidence: float,
) -> dict[str, JsonValue]:
    return {
        "action": action.value,
        "reason": reason,
        "evidence": [{"field": f, "value": v} for f, v in facts],
        "confidence": confidence,
    }
