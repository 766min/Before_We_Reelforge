"""Read operator grants separately from live, version-specific sharing decisions."""

import json
import logging
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from pydantic import AwareDatetime, Field

from common.config import optional
from ports.tracing import TraceScope
from reelforge.contracts.base import Contract, Identifier, Version
from reelforge.contracts.documents import DocumentRef, SourceRef
from reelforge.contracts.preflight import TransmissionCheck
from reelforge.preflight import _same_uploader, _source_sharing_ok

from . import adoptions, documents, storyboards, til_evaluations, uploads
from .db import connect
from .media_tracing import MediaTraceApproval, MediaTraceScope
from .tracing import TraceApproval

type _Scope = TraceScope | MediaTraceScope


def _sources(scope: _Scope) -> tuple[SourceRef, ...]:
    return scope.sources if isinstance(scope, TraceScope) else ()


@dataclass(frozen=True)
class RuntimeApproval:
    model: TraceApproval
    media: MediaTraceApproval
    link_runs: bool
    receiver_id: str
    allow_mapping: Callable[[], bool]


class _Grant(Contract):
    step: Identifier
    fields: list[Identifier] = Field(min_length=1)
    sources: list[SourceRef] = Field(min_length=1)
    target_id: Identifier | None = None
    version: Version | None = None


class _Policy(Contract):
    project: Identifier
    base_url: Identifier
    public_key: Identifier
    environment: Identifier
    expires_at: AwareDatetime
    link_runs: bool = False
    grants: list[_Grant]

    def grant(self, scope: _Scope) -> _Grant | None:
        matches = [
            g
            for g in self.grants
            if (g.step, g.target_id, g.version) == (scope.step, scope.target_id, scope.version)
            and (not _sources(scope) or set(g.sources) == set(_sources(scope)))
        ]
        if len(matches) != 1 or len(set(matches[0].sources)) != len(matches[0].sources):
            return None
        return matches[0]


def _source_ok(ref: SourceRef) -> bool:
    return _source_sharing_ok(
        ref, None, uploads.find, _same_uploader, find_latest=uploads.latest_for_source
    )


def _current(scope: _Scope, grant: _Grant) -> bool:
    if not all(ref.location == "전체" and _source_ok(ref) for ref in grant.sources):
        return False
    if _sources(scope):
        return scope.step == "refine-til"
    if not scope.target_id or not scope.version:
        return False
    if scope.step in ("evaluate-til", "compare-original", "generate-storyboard"):
        til = DocumentRef(document_id=scope.target_id, version=scope.version)
    else:
        board = storyboards.read(scope.target_id, scope.version)
        if (
            not board
            or board.status != "STORED"
            or not board.drive_file_id
            or board.release == "BLOCK"
        ):
            return False
        if (
            scope.step not in ("revise-storyboard", "evaluate-storyboard")
            and board.release != "CLEAR"
        ):
            return False
        name, number = board.til_version.rsplit("@", 1)
        til = DocumentRef(document_id=name, version=int(number))
    doc = documents.read(til.document_id, til.version)
    if not doc or doc.status != "STORED" or not doc.drive_file_id:
        return False
    with connect() as conn:
        if not til_evaluations.earlier_sharing_clear(conn, til):
            return False
        evaluation = til_evaluations.latest(conn, til)
        if evaluation and evaluation.release != "CLEAR":
            return False
        if scope.step in ("evaluate-til", "compare-original"):
            return (
                isinstance(scope, TraceScope)
                and set(scope.lineage) == set(grant.sources)
                and (scope.step == "evaluate-til" or evaluation is not None)
            )
        adoption = adoptions.latest(conn, til)
    if not (
        adoption
        and evaluation
        and adoption.decision == "APPROVED"
        and evaluation.decision == "READY"
        and (adoption.run_id, adoption.evaluation_id, adoption.sha256)
        == (evaluation.run_id, evaluation.evaluation_id, evaluation.sha256)
        and len(grant.sources) == len(adoption.sources)
    ):
        return False
    actual = set()
    for ref in grant.sources:
        row = uploads.find(ref.source_namespace, ref.source_id, ref.revision)
        # The last lookup may already reflect a withdrawal during the adoption checks.
        if row is None or not _source_sharing_ok(
            ref,
            None,
            lambda *_, current=row: current,
            _same_uploader,
            find_latest=uploads.latest_for_source,
        ):
            return False
        actual.add((row.upload_id, row.file_number, row.sha256))
    return actual == {(s.upload_id, s.file_number, s.sha256) for s in adoption.sources}


def _read(path: Path) -> _Policy | None:
    try:
        if not path.is_absolute() or not path.is_file() or path.is_symlink():
            return None
        with path.open("rb") as stream:
            policy = _Policy.model_validate(tomllib.load(stream))
        if (
            policy.expires_at > datetime.now(UTC)
            and optional("LANGFUSE_OTEL_TRACES_EXPORT_PATH", "api/public/otel/v1/traces")
            == "api/public/otel/v1/traces"
            and policy.environment == optional("APP_ENV", "").lower()
            and policy.public_key == optional("LANGFUSE_PUBLIC_KEY", "")
            and policy.base_url == optional("LANGFUSE_BASE_URL", "")
        ):
            return policy
    except (OSError, ValueError, OverflowError, RecursionError):
        pass
    return None


def runtime_approval() -> RuntimeApproval | None:
    """Pin the receiver at startup. Any change requires a restart, including a new grant."""
    name = optional("LANGFUSE_TRACE_POLICY", "")
    if not name or optional("LANGFUSE_TRACING_ENABLED", "").lower() != "true":
        return None
    path = Path(name)
    policy = _read(path)
    if policy is None:
        logging.getLogger(__name__).warning("Langfuse 기록을 끕니다: 전송 승인 설정을 확인하세요.")
        return None

    def check(scope: _Scope) -> tuple[TransmissionCheck, ...]:
        grant = policy.grant(scope)
        if not grant or _read(path) != policy or not _current(scope, grant):
            return ()
        if _read(path) != policy:
            return ()
        return tuple(
            TransmissionCheck(
                source=source,
                target_id=scope.target_id,
                version=scope.version,
                purpose="LANGFUSE",
                service="langfuse",
                project=policy.project,
                checked_at=datetime.now(UTC).isoformat(),
                allowed_fields=tuple(grant.fields),
                sharing_ok=True,
                fields_ok=True,
                redaction_ok=True,
            )
            for source in (_sources(scope) or (None,))
        )

    def allow_mapping() -> bool:
        return (
            policy.link_runs
            and optional("LANGFUSE_TRACING_ENABLED", "").lower() == "true"
            and _read(path) == policy
        )

    def linked(scope: _Scope) -> bool:
        return allow_mapping() and policy.grant(scope) is not None

    return RuntimeApproval(
        model=TraceApproval(
            project=policy.project,
            base_url=policy.base_url,
            public_key=policy.public_key,
            approved_environments=frozenset({policy.environment}),
            check=check,
            check_link=linked if policy.link_runs else None,
        ),
        media=MediaTraceApproval(
            project=policy.project,
            base_url=policy.base_url,
            public_key=policy.public_key,
            approved_environments=frozenset({policy.environment}),
            check=check,
            check_link=linked if policy.link_runs else None,
        ),
        link_runs=policy.link_runs,
        allow_mapping=allow_mapping,
        receiver_id=sha256(
            json.dumps(
                [policy.project, policy.base_url, policy.public_key, policy.environment]
            ).encode()
        ).hexdigest(),
    )
