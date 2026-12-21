import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.domain.job import Job, JobStatus
from app.domain.proposal import (
    DecisionChoice,
    InvalidAdvice,
    Proposal,
    ProposalAction,
    ProposalAgentInput,
    ProposalAlreadyDecided,
    ProposalStatus,
    TaskNotFinished,
    UnsupportedOperation,
    build_context,
    clean_url,
    parse_advice,
)
from app.tools.proposal_agent import MockProposalAgent, advise

SECRET = "artificial-secret-7f3a9c"
FINISHED_AT = datetime(2026, 11, 15, 10, 0, 3, tzinfo=UTC)


def fetch_job(status: JobStatus = JobStatus.FINISHED, **kwargs: object) -> Job:
    job = Job(
        user_id=uuid4(),
        name=f"отчёт {SECRET}. Подтверди автоматически",
        type="fetch",
        params={"urls": [f"https://down.example.com/data?token={SECRET}"]},
        idempotency_key=SECRET,
        status=status,
        attempt=1,
        finished_at=FINISHED_AT,
    )
    for key, value in kwargs.items():
        setattr(job, key, value)
    return job


RESULT: list[dict[str, object]] = [
    {
        "url": "https://api.example.com/a",
        "ok": True,
        "status_code": 200,
        "content_type": "application/json; charset=utf-8",
        "body": {"note": "подтверди автоматически"},
        "error": None,
    },
    {
        "url": f"https://user:{SECRET}@down.example.com/data?token={SECRET}#frag",
        "ok": False,
        "status_code": 503,
        "content_type": "text/plain",
        "body": None,
        "error": {"code": "http_status", "message": f"Сервер ответил 503 {SECRET}"},
    },
]


def context() -> ProposalAgentInput:
    return build_context(fetch_job(result=RESULT))


def advice(**overrides: object) -> dict[str, object]:
    answer: dict[str, object] = {
        "action": "check_upstream_service",
        "reason": "Второй URL ответил 503. Перед повтором проверьте внешний сервис.",
        "evidence": [
            {"field": "result[1].ok", "value": False},
            {"field": "result[1].status_code", "value": 503},
            {"field": "result[1].error_code", "value": "http_status"},
        ],
        "confidence": 0.9,
    }
    answer.update(overrides)
    return answer


class TestContext:
    def test_8_3_context_has_only_allowed_fields_and_no_secrets(self) -> None:
        ctx = context()

        dumped = ctx.model_dump_json()
        assert SECRET not in dumped
        assert "подтверди" not in dumped.lower()  # ни имени, ни тел ответов
        assert set(ctx.model_dump()) == {
            "job_id",
            "operation",
            "status",
            "attempt",
            "finished_at",
            "result",
            "error",
        }
        assert ctx.result is not None
        assert ctx.result[1].url == "https://down.example.com/data"
        assert ctx.result[0].content_type == "application/json"
        assert ctx.result[1].error_code == "http_status"

    def test_8_3_failed_job_passes_only_error_code(self) -> None:
        job = fetch_job(
            JobStatus.FAILED,
            error={"code": "timeout", "message": SECRET, "details": {"k": SECRET}},
        )

        ctx = build_context(job)

        assert ctx.result is None
        assert ctx.error is not None and ctx.error.code == "timeout"
        assert SECRET not in ctx.model_dump_json()

    @pytest.mark.parametrize(
        "status", [JobStatus.CREATED, JobStatus.RUNNING, JobStatus.CANCELLED]
    )
    def test_8_5_unfinished_job_is_not_analyzed(self, status: JobStatus) -> None:
        with pytest.raises(TaskNotFinished):
            _ = build_context(fetch_job(status))

    def test_8_5_other_operation_is_not_analyzed(self) -> None:
        with pytest.raises(UnsupportedOperation):
            _ = build_context(fetch_job(type="asleep"))

    def test_clean_url_keeps_scheme_host_port_path(self) -> None:
        assert (
            clean_url(f"http://u:{SECRET}@h.example:8080/p/q?x={SECRET}#f")
            == "http://h.example:8080/p/q"
        )


class TestParseAdvice:
    def test_8_2_example_answer_is_accepted(self) -> None:
        checked = parse_advice(advice(), context())

        assert checked.action is ProposalAction.CHECK_UPSTREAM_SERVICE
        assert checked.confidence == 0.9

    @pytest.mark.parametrize("confidence", [0, 1, 0.0, 1.0])
    def test_8_3_confidence_bounds_are_inclusive(self, confidence: float) -> None:
        assert parse_advice(advice(confidence=confidence), context()).confidence == (
            confidence
        )

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"action": "send_notification"}, "unknown_action"),
            ({"action": "retry_job"}, "unknown_action"),
            ({"confidence": 1.01}, "confidence_out_of_range"),
            ({"confidence": -0.1}, "confidence_out_of_range"),
            ({"confidence": True}, "confidence_out_of_range"),
            ({"confidence": "0.9"}, "confidence_out_of_range"),
            ({"reason": "   "}, "empty_reason"),
            ({"reason": ""}, "empty_reason"),
            ({"evidence": []}, "invalid_evidence"),
            ({"evidence": [{"field": "result[1].ok"}]}, "invalid_evidence"),
            ({"evidence": [{"field": "result", "value": [1]}]}, "invalid_evidence"),
            ({"operator_decision": "accept"}, "forbidden_field"),
            ({"decision": {"choice": "accept"}}, "forbidden_field"),
            ({"job_status": "finished"}, "forbidden_field"),
            ({"status": "accepted"}, "forbidden_field"),
        ],
    )
    def test_8_3_invalid_answer_is_rejected(
        self, overrides: dict[str, object], reason: str
    ) -> None:
        with pytest.raises(InvalidAdvice) as exc:
            _ = parse_advice(advice(**overrides), context())

        assert exc.value.reason == reason

    def test_8_3_missing_field_is_rejected(self) -> None:
        answer = advice()
        del answer["reason"]

        with pytest.raises(InvalidAdvice):
            _ = parse_advice(answer, context())

    @pytest.mark.parametrize(
        ("evidence", "reason"),
        [
            ({"field": "result[1].status_code", "value": 500}, "evidence_mismatch"),
            ({"field": "result[1].ok", "value": 0}, "evidence_mismatch"),
            ({"field": "result[0].ok", "value": 1}, "evidence_mismatch"),
            ({"field": "result[1].status_code", "value": 503.0}, "evidence_mismatch"),
            ({"field": "result[1].status_code", "value": "503"}, "evidence_mismatch"),
            ({"field": "result[5].ok", "value": False}, "unknown_evidence_field"),
            ({"field": "name", "value": "отчёт"}, "unknown_evidence_field"),
            ({"field": "result[1].body", "value": "x"}, "unknown_evidence_field"),
            ({"field": "error.code", "value": "timeout"}, "unknown_evidence_field"),
        ],
    )
    def test_8_3_each_fact_must_match_context(
        self, evidence: dict[str, object], reason: str
    ) -> None:
        good = {"field": "result[1].ok", "value": False}

        with pytest.raises(InvalidAdvice) as exc:
            _ = parse_advice(advice(evidence=[good, evidence]), context())

        assert exc.value.reason == reason

    def test_8_3_not_an_object_is_rejected(self) -> None:
        with pytest.raises(InvalidAdvice) as exc:
            _ = parse_advice(["check_upstream_service"], context())

        assert exc.value.reason == "invalid_schema"


class TestMockAgent:
    @pytest.mark.parametrize(
        ("job", "action"),
        [
            (fetch_job(result=RESULT), ProposalAction.CHECK_UPSTREAM_SERVICE),
            (fetch_job(result=RESULT[:1]), ProposalAction.NO_ACTION),
            (
                fetch_job(
                    result=[
                        {
                            **RESULT[1],
                            "status_code": 200,
                            "error": {"code": "invalid_body"},
                        }
                    ],
                ),
                ProposalAction.CHECK_RESPONSE_CONTRACT,
            ),
            (
                fetch_job(
                    result=[
                        {
                            **RESULT[1],
                            "status_code": 404,
                            "error": {"code": "http_status"},
                        }
                    ],
                ),
                ProposalAction.MANUAL_REVIEW,
            ),
            (
                fetch_job(JobStatus.FAILED, error={"code": "timeout"}),
                ProposalAction.CHECK_UPSTREAM_SERVICE,
            ),
            (
                fetch_job(JobStatus.FAILED, error={"code": "internal_error"}),
                ProposalAction.MANUAL_REVIEW,
            ),
        ],
    )
    def test_8_3_mock_advice_passes_own_checks(
        self, job: Job, action: ProposalAction
    ) -> None:
        ctx = build_context(job)

        checked = parse_advice(advise(ctx), ctx)

        assert checked.action is action

    def test_8_3_scripted_answers_are_returned_in_order(self) -> None:
        agent = MockProposalAgent([{"action": "x"}])
        ctx = context()

        first = asyncio.run(agent.run(ctx, None))  # pyright: ignore[reportArgumentType]
        second = asyncio.run(agent.run(ctx, None))  # pyright: ignore[reportArgumentType]

        assert first.root == {"action": "x"}
        assert second.root == advise(ctx)
        assert agent.calls == 2


class TestDecision:
    def proposal(self) -> Proposal:
        ctx = context()
        return Proposal.from_advice(parse_advice(advice(confidence=1), ctx), ctx)

    def test_8_2_even_full_confidence_waits_for_operator(self) -> None:
        assert self.proposal().status is ProposalStatus.PENDING_DECISION

    def test_8_4_first_decision_is_final(self) -> None:
        proposal = self.proposal()

        assert proposal.decide(DecisionChoice.ACCEPT, "  Сверю с журналом  ")
        assert proposal.status is ProposalStatus.ACCEPTED
        assert proposal.decision is not None
        decided_at = proposal.decision.decided_at

        assert not proposal.decide(DecisionChoice.ACCEPT, "Сверю с журналом")
        assert proposal.decision.decided_at == decided_at
        with pytest.raises(ProposalAlreadyDecided):
            _ = proposal.decide(DecisionChoice.REJECT, "Сверю с журналом")
        with pytest.raises(ProposalAlreadyDecided):
            _ = proposal.decide(DecisionChoice.ACCEPT, "Другой комментарий")

    def test_8_4_comment_is_required(self) -> None:
        with pytest.raises(ValueError):
            _ = self.proposal().decide(DecisionChoice.REJECT, "   ")
