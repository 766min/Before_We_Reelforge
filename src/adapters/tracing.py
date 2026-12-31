"""AI 호출 기록을 Langfuse에 보낸다. 켜는 방법과 보내는 항목은 docs/tracing.md에 있다.

단계 이름, 모델, 토큰 수, 걸린 시간, 오류 종류만 골라 보낸다. 질문과 답은 보내지 않는다.
본문은 버전마다 전송 허용을 확인한 뒤에만 보낼 수 있다 (docs/schema.md 3절).
"""

import logging
import re
from base64 import b64encode
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import version
from os import getenv
from threading import Lock
from time import time_ns
from typing import Any, get_args
from uuid import UUID, uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langfuse import Langfuse, LangfuseGeneration
from langfuse.span_filter import is_langfuse_span
from opentelemetry.context import Context, attach, create_key, detach, get_value, set_value
from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.sdk.trace.sampling import (
    ParentBasedTraceIdRatio,
    Sampler,
    SamplingResult,
    TraceIdRatioBased,
)
from opentelemetry.trace import Link, SpanKind, Tracer, TraceState
from opentelemetry.util.types import Attributes
from requests import PreparedRequest, Request, Response, Session

from common.config import langfuse_base_url, optional, require
from common.exceptions import FatalError
from ports.tracing import Step as Step
from ports.tracing import TraceScope
from reelforge.contracts.documents import SourceRef
from reelforge.contracts.preflight import TransmissionCheck

_PARTS = {
    "input": ("audio", "cache_read", "cache_creation"),
    "output": ("audio", "reasoning"),
}
_OWNER = "langfuse_recorder"
_APPROVAL_KEY = create_key("langfuse_export_check")
_ROOT_ID: ContextVar[tuple[int, bool] | None] = ContextVar("langfuse_root_id", default=None)
_MAX_PENDING_CHECKS = 2048
# 예전 생성자 옵션으로 새 단계의 호출별 검사를 건너뛸 수 없어야 한다.
_LEGACY_STEPS = ("refine-til", "generate-storyboard", "evaluate-storyboard")
_SPAN_ATTRIBUTES = frozenset(
    {
        "langfuse.observation.type",
        "langfuse.observation.model.name",
        "langfuse.observation.metadata.tier",
        "langfuse.observation.usage_details",
        "langfuse.observation.level",
        "langfuse.observation.status_message",
        "langfuse.environment",
        "langfuse.release",
        "langfuse.internal.is_app_root",
    }
)
_MEDIA_TRACER = "reelforge.media"
_MEDIA_ATTRIBUTES = frozenset(
    {
        "langfuse.observation.type",
        "langfuse.observation.level",
        "langfuse.observation.status_message",
        "langfuse.internal.is_app_root",
    }
)
_VOICE_ERRORS = frozenset(
    {
        "rate_limit",
        "server_error",
        "transport_error",
        "http_rejected",
        "invalid_response",
        "unexpected_error",
    }
)
_VIDEO_ERRORS = frozenset(
    {"does_not_fit", "fatal", "retryable", "manual_required", "unexpected", "rejected"}
)
_VIDEO_STAGES = frozenset(
    {"timeline", "remotion", "ffmpeg_sound", "compression", "final_quality", "tile_check", "reuse"}
)
_log = logging.getLogger(__name__)
_lock = Lock()


@dataclass(frozen=True)
class _Connection:
    public_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    base_url: str
    path: str
    environment: str


@dataclass(frozen=True)
class _Receiver:
    connection: _Connection
    client: Langfuse
    media_tracer: Tracer


_clients: dict[str, _Receiver] = {}


@dataclass(frozen=True, kw_only=True)
class TraceApproval:
    """운영자가 승인한 수신처와 매 호출의 최신 검사 결과를 연결한다."""

    project: str
    base_url: str
    public_key: str = field(repr=False)
    approved_environments: frozenset[str]
    check: Callable[[TraceScope], tuple[TransmissionCheck, ...]] = field(repr=False)
    check_link: Callable[[TraceScope], bool] | None = field(default=None, repr=False)

    def allows_link(self, scope: TraceScope) -> bool:
        trace_id = scope.external_trace_id
        if trace_id is None:
            return True
        return (
            isinstance(trace_id, UUID)
            and trace_id.version == 4
            and self.check_link is not None
            and self.check_link(scope) is True
        )

    def allows(self, scope: TraceScope, tier: str, environment: str | None) -> bool:
        targets: set[tuple[SourceRef | None, str | None, int | None]]
        if scope.sources:
            if scope.target_id is not None or scope.version is not None:
                return False
            targets = {(source, None, None) for source in scope.sources}
            if len(targets) != len(scope.sources):
                return False
        elif (
            isinstance(scope.target_id, str)
            and bool(scope.target_id.strip())
            and type(scope.version) is int
            and scope.version > 0
        ):
            targets = {(None, scope.target_id, scope.version)}
        else:
            return False

        start = datetime.now(UTC)
        checks = self.check(scope)
        end = datetime.now(UTC)
        if len(checks) != len(targets):
            return False
        if {(check.source, check.target_id, check.version) for check in checks} != targets:
            return False

        # 응답을 받기 전에는 토큰과 오류 종류가 생길지 알 수 없어 둘 다 검사한다.
        fields = {"step", "model", "tokens", "duration", "error_type", "tier"}
        if environment is not None:
            fields.add("environment")
        return all(
            start <= datetime.fromisoformat(check.checked_at) <= end
            and check.service == "langfuse"
            and check.project == self.project
            and check.allows_trace(
                fields,
                tier=tier,
                environment=environment,
                approved_environments=self.approved_environments,
            )
            for check in checks
        )


type _SendCheck = Callable[[], bool]


class _RunIdGenerator(RandomIdGenerator):
    def generate_trace_id(self) -> int:
        hint = _ROOT_ID.get()
        if hint is None or hint[1]:
            return super().generate_trace_id()
        trace_id = hint[0]
        _ROOT_ID.set((trace_id, True))
        return trace_id


class _RunRatioSampler(Sampler):
    def __init__(self, sampler: Sampler) -> None:
        self._sampler = sampler

    def get_description(self) -> str:
        return self._sampler.get_description()

    def should_sample(
        self,
        parent_context: Context | None,
        trace_id: int,
        name: str,
        kind: SpanKind | None = None,
        attributes: Attributes = None,
        links: Sequence[Link] | None = None,
        trace_state: TraceState | None = None,
    ) -> SamplingResult:
        if _ROOT_ID.get() == (trace_id, True):
            # UUIDv4 fixes the variant bits at positions 63 and 62. Replace
            # them for the ratio decision with random bits 65 and 64.
            trace_id = (trace_id & ((1 << 62) - 1)) | (((trace_id >> 64) & 3) << 62)
        return self._sampler.should_sample(
            parent_context, trace_id, name, kind, attributes, links, trace_state
        )


def _legacy_check() -> bool:
    """기존 옵션의 전송 승인은 그 옵션을 넘긴 호출자가 확인한다."""
    return True


class _PendingChecks(SpanProcessor):
    """추적 범위는 로컬에 두고, 샘플링된 span의 내보내기 작업에만 넘긴다."""

    def __init__(self) -> None:
        self._checks: dict[tuple[int, int], _SendCheck] = {}
        self._lock = Lock()

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        context = span.context
        check = get_value(_APPROVAL_KEY, parent_context)
        if context is None or not callable(check):
            return
        with self._lock:
            # SDK 큐에서 밀린 기록의 검사 함수도 무한히 보관하지 않는다.
            if len(self._checks) >= _MAX_PENDING_CHECKS:
                self._checks.pop(next(iter(self._checks)))
            self._checks[context.trace_id, context.span_id] = check

    def take(self, span: ReadableSpan) -> _SendCheck | None:
        context = span.context
        if context is None:
            return None
        with self._lock:
            return self._checks.pop((context.trace_id, context.span_id), None)

    def should_export(self, span: ReadableSpan) -> bool:
        keep = _safe_span(span)
        if not keep and span.end_time is not None:
            self.take(span)
        return keep


class _CheckedSession(Session):
    """OTLP의 실제 HTTP 요청마다 확인한다. SDK가 같은 요청을 다시 보내도 이곳을 지난다."""

    def __init__(self, endpoint: str, authorization: str) -> None:
        super().__init__()
        self._endpoint = Request("POST", endpoint).prepare().url
        self._authorization = authorization
        self.check: ContextVar[_SendCheck | None] = ContextVar("trace_send_check", default=None)

    def send(self, request: PreparedRequest, **kwargs: Any) -> Response:
        check = self.check.get()
        if (
            request.url != self._endpoint
            or request.headers.get("Authorization") != self._authorization
            or check is None
            or not check()
        ):
            raise RuntimeError("Langfuse 전송 승인을 확인할 수 없습니다.")
        return super().send(request, **kwargs)


class _CheckedExporter(OTLPSpanExporter):
    def __init__(self, pending: _PendingChecks, connection: _Connection) -> None:
        self._pending = pending
        endpoint = f"{connection.base_url.rstrip('/')}/{connection.path}"
        auth = b64encode(f"{connection.public_key}:{connection.secret_key}".encode()).decode(
            "ascii"
        )
        authorization = f"Basic {auth}"
        self._session = _CheckedSession(endpoint, authorization)
        byte_limit = optional("LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES", "").strip()
        max_request_size = int(byte_limit) if byte_limit.isascii() and byte_limit.isdigit() else 0
        compression = {
            "gzip": Compression.Gzip,
            "none": Compression.NoCompression,
        }
        codec = next(
            (
                compression[value]
                for name in (
                    "LANGFUSE_OTEL_COMPRESSION",
                    "OTEL_EXPORTER_OTLP_TRACES_COMPRESSION",
                    "OTEL_EXPORTER_OTLP_COMPRESSION",
                )
                if (value := optional(name, "").strip().lower()) in compression
            ),
            Compression.Gzip,
        )
        super().__init__(
            endpoint=endpoint,
            headers={
                "Authorization": authorization,
                "x-langfuse-sdk-name": "python",
                "x-langfuse-sdk-version": version("langfuse"),
                "x-langfuse-public-key": connection.public_key,
                "x-langfuse-ingestion-version": "4",
            },
            timeout=int(optional("LANGFUSE_TIMEOUT", "5")),
            compression=codec,
            max_request_size=max_request_size or None,
            session=self._session,
        )

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        legacy: list[ReadableSpan] = []
        result = SpanExportResult.SUCCESS
        for span in spans:
            check = self._pending.take(span)
            if check is _legacy_check:
                legacy.append(span)
            elif check is not None and self._send((span,), check) is SpanExportResult.FAILURE:
                result = SpanExportResult.FAILURE
        if legacy and self._send(legacy, _legacy_check) is SpanExportResult.FAILURE:
            result = SpanExportResult.FAILURE
        return result

    def _send(self, spans: Sequence[ReadableSpan], check: _SendCheck) -> SpanExportResult:
        # 항목별로 내보내므로 한 판본의 철회가 같은 배치의 다른 기록을 막지 않는다.
        token = self._session.check.set(check)
        try:
            return super().export(spans)
        finally:
            self._session.check.reset(token)


class _Recorder(BaseCallbackHandler):
    """Langfuse의 기본 CallbackHandler는 질문, 답, 오류 문구를 모두 보내서 쓰지 않는다."""

    def __init__(
        self,
        client: Langfuse,
        step: Step,
        tier: str,
        model: str,
        *,
        call_id: UUID | None = None,
        send_check: _SendCheck = _legacy_check,
        external_trace_id: UUID | None = None,
    ) -> None:
        self._client = client
        self._step = step
        self._tier = tier
        self._model = model
        self._call_id = call_id
        self._send_check = send_check
        self._external_trace_id = external_trace_id
        self._running: dict[UUID, LangfuseGeneration] = {}
        self.owner = uuid4().hex

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[BaseMessage]],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        # 그래프에 붙으면 다른 모델의 호출도 온다. 두 번 세거나 허용하지 않은 호출을 남기지 않는다
        if self._call_id is not None:
            if run_id != self._call_id:
                return
        elif (kwargs.get("metadata") or {}).get(_OWNER) != self.owner:
            return
        # SDK가 상위 호출의 사용자 ID나 메타데이터를 물려받지 않게 한다
        token = attach(set_value(_APPROVAL_KEY, self._send_check, Context()))
        root = _ROOT_ID.set(
            (self._external_trace_id.int, False) if self._external_trace_id is not None else None
        )
        try:
            self._running[run_id] = self._client.start_observation(
                name=self._step,
                as_type="generation",
                model=self._model,
                metadata={"tier": self._tier},
            )
        except Exception as error:
            _warn(error)
        finally:
            _ROOT_ID.reset(root)
            detach(token)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        self._finish(run_id, lambda: self._result(response))

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        # 오류 문구에는 입력이나 키 일부가 섞일 수 있어 종류만 남긴다
        kind = type(error).__name__
        self._finish(run_id, lambda: {"level": "ERROR", "status_message": kind})

    def _finish(self, run_id: UUID, fields: Callable[[], dict[str, Any]]) -> None:
        generation = self._running.pop(run_id, None)
        if generation is None:
            return
        try:
            try:
                generation.update(**fields())
            finally:
                generation.end()
        except Exception as error:
            _warn(error)

    def _result(self, response: LLMResult) -> dict[str, Any]:
        message = _message(response)
        if message is None:
            return {}
        # 공급자는 설정한 이름 뒤에 날짜를 붙여 돌려준다. 다른 값이면 설정한 이름을 둔다
        returned = str(message.response_metadata.get("model_name"))
        dated = re.escape(self._model) + r"-([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})"
        return {
            "model": returned if re.fullmatch(dated, returned) else self._model,
            "usage_details": _usage(message),
        }


def attach_tracing(model: BaseChatModel, step: Step | None, tier: str) -> None:
    """이 모델의 호출만 기록한다. 허용되지 않았거나 설정이 잘못되면 AI 호출만 계속된다."""
    if step is None or not _enabled():
        return
    try:
        if step not in _LEGACY_STEPS:
            raise FatalError("목록에 없는 단계 이름입니다.")
        recorder = _Recorder(_client(_connection()), step, tier, require(f"LLM_MODEL_{tier}"))
    except FatalError as error:
        _log.warning("Langfuse 기록을 끕니다. %s", error)
    except Exception as error:
        # 원래 문구에는 설정값이 섞일 수 있다
        _log.warning("Langfuse 기록을 끕니다. 설정을 확인하세요: %s", type(error).__name__)
    else:
        # invoke 설정에 넣으면 LangGraph가 넘겨주는 callback을 덮어쓴다
        model.callbacks = [recorder]
        model.metadata = {**(model.metadata or {}), _OWNER: recorder.owner}


def scoped_recorder(
    approval: TraceApproval | None, scope: TraceScope, tier: str, model: str, call_id: UUID
) -> BaseCallbackHandler | None:
    """모델이나 그래프를 바꾸지 않고 이번 모델 호출의 콜백만 만든다."""
    if approval is None or not _enabled() or scope.step not in get_args(Step):
        return None
    try:
        connection = _connection()
        environment = connection.environment or None
        if connection.public_key != approval.public_key or connection.base_url != approval.base_url:
            return None
        if not approval.allows(scope, tier, environment) or not approval.allows_link(scope):
            return None

        def send_check() -> bool:
            try:
                return (
                    _enabled()
                    and approval.allows(scope, tier, environment)
                    and approval.allows_link(scope)
                    and _connection() == connection
                )
            except Exception as error:
                _warn(error)
                return False

        return _Recorder(
            _client(connection),
            scope.step,
            tier,
            model,
            call_id=call_id,
            send_check=send_check,
            external_trace_id=scope.external_trace_id,
        )
    except Exception as error:
        _warn(error)
        return None


def _enabled() -> bool:
    return (
        optional("LANGFUSE_TRACING_ENABLED", "").lower() == "true"
        and optional("OTEL_TRACES_SAMPLER", "").lower() != "always_off"
    )


def _connection() -> _Connection:
    if optional("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "") or optional(
        "OTEL_EXPORTER_OTLP_HEADERS", ""
    ):
        raise FatalError("공용 OTLP 헤더를 Langfuse에 보낼 수 없습니다.")
    # 하나라도 빠진 채 두면 SDK가 Langfuse Cloud로 보내려 하므로 모두 확인한다
    public_key = require("LANGFUSE_PUBLIC_KEY")
    secret_key = require("LANGFUSE_SECRET_KEY")
    environment = optional("APP_ENV", "").lower()
    if not environment and getenv("LANGFUSE_TRACING_ENVIRONMENT") is not None:
        raise FatalError("Langfuse에 보낼 실행 환경은 APP_ENV로 지정하세요.")
    return _Connection(
        public_key=public_key,
        secret_key=secret_key,
        base_url=langfuse_base_url(),
        path=optional("LANGFUSE_OTEL_TRACES_EXPORT_PATH", "api/public/otel/v1/traces"),
        environment=environment,
    )


def _client(connection: _Connection) -> Langfuse:
    return _receiver(connection).client


def _receiver(connection: _Connection) -> _Receiver:
    public_key = connection.public_key
    with _lock:
        if public_key not in _clients:
            sample_rate = float(getenv("LANGFUSE_SAMPLE_RATE", "1"))
            # Resource.create()와 전역 공급자는 프로세스의 OTEL 속성을 함께 보낸다
            provider = TracerProvider(
                resource=Resource({}),
                sampler=TraceIdRatioBased(sample_rate) if sample_rate < 1 else None,
                id_generator=_RunIdGenerator(),
            )
            # Preserve the SDK's environment-selected sampler when the app
            # has no explicit ratio. Adapt only the built-in ratio samplers.
            if isinstance(provider.sampler, (TraceIdRatioBased, ParentBasedTraceIdRatio)):
                provider.sampler = _RunRatioSampler(provider.sampler)
            pending = _PendingChecks()
            provider.add_span_processor(pending)
            try:
                client = Langfuse(
                    public_key=public_key,
                    secret_key=connection.secret_key,
                    base_url=connection.base_url,
                    environment=connection.environment or None,
                    sample_rate=sample_rate,
                    tracer_provider=provider,
                    should_export_span=pending.should_export,
                    span_exporter=_CheckedExporter(pending, connection),
                )
            except Exception:
                provider.shutdown()
                raise
            _clients[public_key] = _Receiver(connection, client, provider.get_tracer(_MEDIA_TRACER))
        receiver = _clients[public_key]
    if receiver.connection != connection:
        # SDK는 공개키마다 첫 연결을 계속 쓴다. 그대로 두면 바꾸기 전 서버로 보낸다
        raise FatalError("실행 중에 Langfuse 설정이 바뀌었습니다. 프로그램을 다시 시작하세요.")
    return receiver


def record_media_span(
    *,
    step: str,
    outcome: str,
    duration_ms: float | None,
    base_url: str,
    public_key: str,
    allowed: Callable[[str | None], bool],
    external_trace_id: UUID | None,
) -> None:
    """Use the private provider and checked exporter without inheriting parent data."""
    ended = time_ns()
    if not _enabled():
        return
    if step == "voice-reuse":
        if duration_ms is not None:
            return
    elif duration_ms is None or not 0 <= duration_ms <= ended / 1_000_000:
        return
    if not _media_outcome_allowed(step, outcome):
        return
    try:
        connection = _connection()
        if connection.public_key != public_key or connection.base_url != base_url:
            return
        environment = connection.environment or None
        if not allowed(environment):
            return

        def send_check() -> bool:
            try:
                return _enabled() and allowed(environment) and _connection() == connection
            except Exception as error:
                _warn(error)
                return False

        tracer = _receiver(connection).media_tracer
        attributes: dict[str, str] = {"langfuse.observation.type": "span"}
        if outcome not in ("ok", "none"):
            attributes["langfuse.observation.level"] = "ERROR"
            attributes["langfuse.observation.status_message"] = outcome
        context = set_value(_APPROVAL_KEY, send_check, Context())
        root = _ROOT_ID.set(
            (external_trace_id.int, False) if external_trace_id is not None else None
        )
        try:
            span = tracer.start_span(
                step,
                context=context,
                attributes=attributes,
                start_time=ended - int((duration_ms or 0) * 1_000_000),
            )
            span.end(end_time=ended)
        finally:
            _ROOT_ID.reset(root)
    except Exception as error:
        _warn(error)


def _media_outcome_allowed(step: str, outcome: str) -> bool:
    if step == "voice-reuse":
        return outcome == "ok"
    if step == "voice-tts-post":
        return outcome == "ok" or outcome in _VOICE_ERRORS
    return step in _VIDEO_STAGES and (outcome == "none" or outcome in _VIDEO_ERRORS)


def _safe_media_span(span: ReadableSpan) -> bool:
    attributes = span.attributes or {}
    if (
        not _MEDIA_ATTRIBUTES.issuperset(attributes)
        or attributes.get("langfuse.observation.type") != "span"
        or span.status.description
    ):
        return False
    if "langfuse.observation.status_message" not in attributes:
        return "langfuse.observation.level" not in attributes and _media_outcome_allowed(
            span.name, "ok" if span.name.startswith("voice-") else "none"
        )
    outcome = attributes["langfuse.observation.status_message"]
    return (
        attributes.get("langfuse.observation.level") == "ERROR"
        and isinstance(outcome, str)
        and outcome not in ("ok", "none")
        and _media_outcome_allowed(span.name, outcome)
    )


def _safe_span(span: ReadableSpan) -> bool:
    """SDK가 붙인 전송 속성까지 확인한다. 정해 둔 형식을 벗어나면 기록 전체를 버린다."""
    if span.parent or span.events or span.links or span.resource.attributes:
        return False
    if span.instrumentation_scope and span.instrumentation_scope.name == _MEDIA_TRACER:
        return _safe_media_span(span)
    if not is_langfuse_span(span) or span.name not in get_args(Step):
        return False
    attributes = span.attributes or {}
    if not _SPAN_ATTRIBUTES.issuperset(attributes):
        return False
    if span.end_time is not None and attributes.get("langfuse.observation.type") != "generation":
        return False
    if span.status.description and span.status.description != attributes.get(
        "langfuse.observation.status_message"
    ):
        return False
    release = attributes.get("langfuse.release")
    return release is None or (
        isinstance(release, str) and bool(re.fullmatch(r"[0-9a-fA-F]{7,64}", release))
    )


def _warn(error: Exception) -> None:
    # LangChain에 맡기면 오류 문구까지 로그에 남는다
    _log.warning("Langfuse 기록에 실패했습니다: %s", type(error).__name__)


def _message(response: LLMResult) -> AIMessage | None:
    for generations in response.generations:
        for generation in generations:
            if isinstance(generation, ChatGeneration) and isinstance(generation.message, AIMessage):
                return generation.message
    return None


def _usage(message: AIMessage) -> dict[str, int] | None:
    """Langfuse가 비용을 계산하는 이름으로 바꾼다. 캐시처럼 단가가 다른 토큰은 따로 센다."""
    usage = message.usage_metadata
    if not usage:
        return None
    counts = {
        "input": usage["input_tokens"],
        "output": usage["output_tokens"],
        "total": usage["total_tokens"],
    }
    details: dict[str, dict[str, Any]] = {
        "input": {**usage.get("input_token_details", {})},
        "output": {**usage.get("output_token_details", {})},
    }
    for side, parts in _PARTS.items():
        # priority와 flex는 OpenAI 요금제다. 켜면 항목 이름 앞에도 붙는다
        plans = ("priority", "flex")
        for name in (*parts, *plans, *(f"{plan}_{part}" for plan in plans for part in parts)):
            count = details[side].get(name)
            if not isinstance(count, int):
                continue
            counts[f"{side}_{name}"] = count
            # priority는 다른 항목과 겹쳐서 빼지 않는다. Langfuse SDK와 같은 계산이다
            if not name.startswith("priority"):
                counts[side] = max(0, counts[side] - count)
    return counts
