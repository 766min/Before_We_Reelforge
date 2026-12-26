"""P04. 채택한 TIL 하나로 세 화자의 콘티를 함께 쓰고 저장한다. 평가는 E01이 한다."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, Protocol

from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.llm import TextGenerator
from ports.prompt import Prompt
from ports.storyboards import StoredStoryboard, StoryboardStore
from storyboard.generate import (
    PERSONAS,
    Draft,
    generate_storyboard,
    load_persona,
    make_candidate_id,
)
from storyboard.pilot import Feedback, PilotInput, Revision, Source, SourceConflict

from .contracts.documents import DocumentRef
from .graph import Update
from .state import State


@dataclass(frozen=True)
class AdoptedTil:
    """지금 채택돼 있고 공유가 허용된 정제본에서 콘티에 쓸 값만 꺼낸 것."""

    ref: DocumentRef
    sha256: str
    question: str
    answer: str
    visual_requirement: str
    facts: tuple[Source, ...]


class MaySend(Protocol):
    def __call__(
        self,
        text: str,
        *,
        purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
        target_id: str,
        version: int,
    ) -> bool: ...


class _Saved(NamedTuple):
    key: str
    drive_file_id: str


class _Job(NamedTuple):
    data: PilotInput
    last_version: int
    after_evaluation: bool


@dataclass(frozen=True)
class StoryboardNode:
    """build_graph에 넣는 P04. 세 편을 동시에 쓰므로 넘기는 것은 여러 스레드에서 써도 되어야 한다.

    load_til: 채택, 공유 여부, 파일 해시를 다시 확인하고 정제본을 읽는다. P04가 돌 때마다 부른다.
    save_body: 콘티 JSON을 Drive에 저장하고 파일 ID를 돌려준다. 다시 불러도 파일은 하나다.
    load_body: 저장한 콘티 JSON을 Drive에서 그대로 읽는다.
    may_send: 이 글을 지금 외부 AI에 보내도 되는가. 새로 쓰면 TIL, 고치면 이전 콘티가 대상이다.
    """

    speakers: tuple[str, str, str]
    load_til: Callable[[State], AdoptedTil]
    store: StoryboardStore
    save_body: Callable[[dict[str, Any]], str]
    load_body: Callable[[StoredStoryboard], dict[str, Any]]
    prompt: Prompt
    llm: TextGenerator
    may_send: MaySend

    def __post_init__(self) -> None:
        if len(set(self.speakers)) != 3 or not set(self.speakers) <= PERSONAS.keys() - {"master"}:
            raise FatalError("등록한 일반 화자 세 명이 필요합니다.")

    def __call__(self, s: State) -> Update:
        til = self.load_til(s)
        if (til.ref.key, til.sha256) != (s["normalized_ref"], s["til_sha256"]):
            raise ManualRequiredError(f"채택한 정제본이 아닙니다: {til.ref.key}")
        if [f.ref for f in til.facts] != [til.ref.fact(n + 1) for n in range(len(til.facts))]:
            raise ManualRequiredError(f"사실 번호가 1부터 이어지지 않습니다: {til.ref.key}")

        speakers = {make_candidate_id(s["run_id"], name): name for name in self.speakers}
        # 고치거나 다시 쓸 콘티의 지금 키. 비어 있으면 처음이라 세 편을 모두 쓴다
        old = {s["results"][key]["candidate_id"]: key for key in s.get("to_revise", [])}
        if not old.keys() <= speakers.keys():
            raise ManualRequiredError("이 실행의 일반 콘티가 아닙니다.")
        # 한 편이라도 입력이 잘못됐으면 AI를 한 번도 부르지 않는다
        plans = {
            id_: self._plan(s, til, id_, speakers[id_], old.get(id_)) for id_ in old or speakers
        }
        with ThreadPoolExecutor(len(plans)) as pool:
            writing = {
                id_: pool.submit(self._write, s["run_id"], til, plan)
                for id_, plan in plans.items()
                if isinstance(plan, _Job)
            }
        # 하나가 실패해도 나머지는 저장까지 마쳤다. 이어서 실행하면 실패한 콘티만 다시 쓴다
        if errors := [error for f in writing.values() if (error := f.exception())]:
            raise min(errors, key=_can_retry)
        saved = {
            id_: plan if isinstance(plan, _Saved) else writing[id_].result()
            for id_, plan in plans.items()
        }
        new_keys = {key: saved[id_].key for id_, key in old.items()}
        return {
            "phase": "GENERAL",
            "expected": [new_keys.get(key, key) for key in s["expected"]]
            if old
            else [row.key for row in saved.values()],
            "candidates": {**s.get("candidates", {}), **dict(saved.values())},
        }

    def _plan(
        self, s: State, til: AdoptedTil, candidate_id: str, speaker: str, old_key: str | None
    ) -> _Job | _Saved:
        """새로 쓸 때 AI에 넘길 입력. 앞서 저장을 마쳤으면 그 콘티."""
        before = s["results"][old_key]["revision"] if old_key else 0
        last = self.store.last_version(candidate_id)
        if last < before:
            raise ManualRequiredError(f"등록하지 않은 콘티입니다: {candidate_id}@{before}")
        if last > before:
            # 이 노드가 앞서 돌다가 멈췄다
            row = self._stored(til, candidate_id, last)
            if row.drive_file_id:
                return _Saved(f"{candidate_id}@{last}", row.drive_file_id)
        # H01에서 "다시 생성"을 고르면 이전 콘티를 고치지 않고 새로 쓴다
        revising = bool(old_key and s["next_action"] != "HUMAN_SELECT")
        by_admin = bool(old_key and _asked_by_admin(s, old_key))
        try:
            data = PilotInput(
                topic=til.question,
                answer=til.answer,
                visual_requirement=til.visual_requirement,
                persona=load_persona(speaker)[0],
                sources=list(til.facts),
                revision=self._revision(s, til, old_key, by_admin)
                if old_key and revising
                else None,
            )
        except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
            raise ManualRequiredError(f"콘티 입력을 만들 수 없습니다: {candidate_id}") from None
        # 등록만 하고 멈춘 버전이 있으면 고친 횟수는 그때 이미 셌다
        return _Job(data, last, revising and not by_admin and last == before)

    def _revision(self, s: State, til: AdoptedTil, key: str, by_admin: bool) -> Revision:
        """고칠 콘티의 원문과 고칠 점."""
        candidate_id, version = s["results"][key]["candidate_id"], s["results"][key]["revision"]
        row = self._stored(til, candidate_id, version)
        if not row.drive_file_id or row.release == "BLOCK":
            raise ManualRequiredError(f"저장을 마치지 않았거나 공유가 금지된 콘티입니다: {key}")
        body = self.load_body(row)
        if body.get("content_sha256") != row.content_sha256:
            raise ManualRequiredError(f"저장한 콘티의 내용이 바뀌었습니다: {key}")
        return Revision(
            candidate_id=candidate_id,
            previous_version=version,
            previous_storyboard=body,
            feedback=[Feedback(location="전체", detail=s["feedback"], evidence_refs=[])]
            if by_admin
            else self._findings(s, key),
        )

    def _stored(self, til: AdoptedTil, candidate_id: str, version: int) -> StoredStoryboard:
        row = self.store.read(candidate_id, version)
        if row is None or row.til_version != til.ref.key:
            raise ManualRequiredError(f"다른 정제본으로 쓴 콘티입니다: {candidate_id}@{version}")
        return row

    def _findings(self, s: State, key: str) -> list[Feedback]:
        """이 콘티를 떨어뜨린 바로 그 평가의 고칠 점."""
        result = s["results"][key]
        found = self.store.read_evaluation(result["evaluation_id"])
        if (
            found is None
            or (found.candidate_id, found.version) != (result["candidate_id"], result["revision"])
            or not found.findings
        ):
            raise ManualRequiredError(f"고칠 점이 담긴 평가 기록이 없습니다: {key}")
        return [
            Feedback(
                location=_location(finding["location"]),
                detail="\n".join(
                    [
                        finding["description"],
                        finding["suggestion"],
                        *(
                            request["instruction"]
                            for request in found.requests
                            if request["finding_id"] == finding["finding_id"]
                        ),
                    ]
                ),
                evidence_refs=finding["evidence_refs"],
            )
            for finding in found.findings
        ]

    def _write(self, run_id: str, til: AdoptedTil, job: _Job) -> _Saved:
        old = job.data.revision

        def allowed(text: str) -> bool:
            return self.may_send(
                text,
                purpose="REVISE_STORYBOARD" if old else "GENERATE_STORYBOARD",
                target_id=old.candidate_id if old else til.ref.document_id,
                version=old.previous_version if old else til.ref.version,
            )

        draft = generate_storyboard(
            job.data,
            run_id=run_id,
            prompt=self.prompt,
            llm=self.llm,
            may_send=allowed,
            last_version=job.last_version,
        )
        if isinstance(draft, SourceConflict):
            # AI가 쓴 설명은 오류에 남기지 않는다. 오류는 체크포인트에 저장된다
            refs = sorted({ref for item in draft.conflicts for ref in item.evidence_refs})
            raise ManualRequiredError(f"정제본의 사실끼리 결론이 다릅니다: {til.ref.key} {refs}")
        if not isinstance(draft, Draft):
            raise ManualRequiredError(f"정제본에 빠진 자료가 있습니다: {draft.missing}")
        row = self.store.reserve(
            draft.storyboard,
            run_id=run_id,
            til=til.ref,
            facts=[fact.ref for fact in til.facts],
            technical_retry_count=draft.technical_retry_count,
            after_evaluation=job.after_evaluation,
        )
        # shortcut: 여기서 멈추면 본문이 남지 않아 이어서 실행할 때 AI를 다시 부른다. 비용이 문제가
        # 되면 본문을 먼저 서버에 둔다
        file_id = self.save_body(draft.storyboard)
        self.store.mark_stored(row.candidate_id, row.version, file_id)
        return _Saved(f"{row.candidate_id}@{row.version}", file_id)


def _asked_by_admin(s: State, key: str) -> bool:
    """H02에서 고치라고 한 바로 그 콘티인가. decision은 그 뒤에 평가에서 걸려도 남아 있다."""
    closed = s.get("closed_selections", [])
    return s.get("decision") == "edit_conti" and closed[-1]["selected_id"] == key


def _location(found: dict[str, Any]) -> str:
    """평가 기록의 위치를 콘티 입력의 위치로 바꾼다. 평가 코드가 확인한 방식과 같다."""
    path = f"{found['scene_id']}.{found['field']}" if found["scene_id"] else found["field"]
    return "전체" if path == "$" else str(path)


def _can_retry(error: BaseException) -> int:
    """작을수록 먼저 알린다. 다시 시도할 수 없는 실패를 일시 오류가 가리지 않게 한다."""
    if isinstance(error, ManualRequiredError):
        return 0
    return 2 if isinstance(error, RetryableError) else 1
