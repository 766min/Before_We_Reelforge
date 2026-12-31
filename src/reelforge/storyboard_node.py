"""P04와 P05. 채택한 TIL 하나로 세 화자나 마스터의 콘티를 쓰고 저장한다. 평가는 E01이 한다."""

import json
import os
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import quote

from common.exceptions import FatalError, ManualRequiredError, RetryableError
from common.private_folder import make_private_folder, others_allowed
from ports.llm import TextGenerator
from ports.prompt import Prompt
from ports.storyboards import StoredEvaluation, StoredStoryboard, StoryboardStore
from ports.tracing import carry_run_trace
from storyboard.generate import (
    PERSONAS,
    Draft,
    generate_storyboard,
    load_persona,
    make_candidate_id,
    same_guides,
)
from storyboard.pilot import (
    TEMPLATE_VERSION,
    Feedback,
    PilotInput,
    Revision,
    Source,
    SourceConflict,
    validate_saved,
)

from .contracts.documents import DocumentRef
from .graph import Update
from .state import State

MASTER = ("master",)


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


class FoundBody(NamedTuple):
    file_id: str
    storyboard: dict[str, Any]


class _Saved(NamedTuple):
    key: str
    drive_file_id: str
    template_version: str


@dataclass(frozen=True)
class _Local:
    """서버 폴더에 남기는 파일. AI가 쓴 콘티와, 이어서 등록할 때 필요한 값이다."""

    til: str
    basis: str  # 왜 썼는지. 평가 ID나 관리자 의견의 해시이고, 의견 없이 새로 썼으면 "NEW"다
    technical_retry_count: int
    storyboard: dict[str, Any]


class _Job(NamedTuple):
    version: int
    basis: str
    write: PilotInput | _Local  # 새로 쓸 입력, 또는 앞서 써 둔 콘티
    after_evaluation: bool


def _written_with(plan: _Job | _Saved) -> str | None:
    """앞서 써 둔 콘티의 템플릿 버전. 새로 쓸 콘티면 None."""
    if isinstance(plan, _Saved):
        return plan.template_version
    return plan.write.storyboard["template_version"] if isinstance(plan.write, _Local) else None


@dataclass(frozen=True)
class StoryboardNode:
    """build_graph에 넣는 P04와 P05.

    P04는 세 편을 동시에 쓰므로 넘기는 것은 여러 스레드에서 써도 되어야 한다.

    speakers: P04는 일반 화자 세 명, P05는 MASTER.
    load_til: 채택, 공유 여부, 파일 해시를 다시 확인하고 정제본을 읽는다.
        노드를 시작할 때와 화자별 AI 전송 직전(재시도 포함)에 부른다.
    folder: AI가 쓴 콘티를 DB와 Drive보다 먼저 남기는 폴더. 서버를 다시 켜도 남아 있어야
        하고, 승인 전 콘티라 다른 사용자가 들어올 수 없어야 한다 (0700).
    save_body: 콘티 JSON을 Drive에 저장하고 파일 ID를 돌려준다. 다시 불러도 파일은 하나다.
    find_body: save_body가 Drive에 저장한 콘티의 파일 ID와 원문을 찾는다. DB에 파일 ID를 적기 전에
        멈췄어도 외부 작업 기록으로 찾는다. 저장하지 않은 것이 확실할 때만 None이고, 저장됐는지
        모르면 ManualRequiredError다.
    load_prompt: 이 실행이 시작할 때 고정한 프롬프트. 새로 쓰거나 고칠 콘티가 있을 때만 한 번 읽어
        함께 쓴다. 부를 때마다 라벨의 최신 글을 읽으면 한 실행의 콘티가 서로 다른 글로 쓰인다.
    may_send: 이 글을 지금 외부 AI에 보내도 되는가. 새로 쓰면 TIL, 고치면 이전 콘티가 대상이다.
        고칠 때 보내는 글에는 TIL의 사실과 고칠 점도, 다시 생성할 때는 관리자의 의견도 들어 있다.
    """

    speakers: tuple[str, ...]
    load_til: Callable[[State], AdoptedTil]
    store: StoryboardStore
    folder: Path
    save_body: Callable[[dict[str, Any]], str]
    find_body: Callable[[StoredStoryboard], FoundBody | None]
    load_prompt: Callable[[State], Prompt]
    llm: TextGenerator
    may_send: MaySend

    def __post_init__(self) -> None:
        general = PERSONAS.keys() - set(MASTER)
        if self.speakers != MASTER and not (
            len(self.speakers) == len(set(self.speakers) & general) == 3
        ):
            raise FatalError("등록한 일반 화자 세 명이나 마스터 한 명이 필요합니다.")

    def __call__(self, s: State) -> Update:
        make_private_folder(self.folder)
        # 토큰 폴더와 달리 목록을 보는 것도 막는다. Windows는 make_private_folder가 이미 막는다
        if sys.platform != "win32" and self.folder.stat().st_mode & 0o077:
            raise FatalError(f"{self.folder} 폴더를 본인만 열 수 있게 하세요 (chmod 700).")
        til = self.load_til(s)
        if (til.ref.key, til.sha256) != (s["normalized_ref"], s["til_sha256"]):
            raise ManualRequiredError(f"채택한 정제본이 아닙니다: {til.ref.key}")
        if [f.ref for f in til.facts] != [til.ref.fact(n + 1) for n in range(len(til.facts))]:
            raise ManualRequiredError(f"사실 번호가 1부터 이어지지 않습니다: {til.ref.key}")

        speakers = {make_candidate_id(s["run_id"], name): name for name in self.speakers}
        # 고치거나 다시 쓸 콘티의 지금 키. 비어 있으면 처음이라 화자마다 새로 쓴다
        old = {s["results"][key]["candidate_id"]: key for key in s.get("to_revise", [])}
        if not old.keys() <= speakers.keys():
            raise ManualRequiredError("이 실행에서 이 노드가 쓰는 콘티가 아닙니다.")
        # 한 편이라도 입력이 잘못됐으면 AI를 한 번도 부르지 않는다
        plans = {
            id_: self._plan(s, til, id_, speakers[id_], old.get(id_)) for id_ in old or speakers
        }
        # 멈춘 사이에 템플릿이 바뀌면, 나머지를 새로 써도 조건이 달라 서로 비교할 수 없다
        written = {id_: _written_with(plan) for id_, plan in plans.items()}
        other = sorted(id_ for id_, v in written.items() if v not in (None, TEMPLATE_VERSION))
        if other and None in written.values():
            raise ManualRequiredError(f"다른 템플릿으로 쓴 콘티와 섞이게 됩니다: {other}")
        prompt = self.load_prompt(s) if None in written.values() else None
        write = carry_run_trace(self._write)
        with ThreadPoolExecutor(len(plans)) as pool:
            writing = {
                id_: pool.submit(write, s, til, plan, prompt)
                for id_, plan in plans.items()
                if isinstance(plan, _Job)
            }
        # 하나가 실패해도 나머지는 저장까지 마쳤다. 이어서 실행하면 실패한 콘티만 이어서 한다
        if errors := [error for f in writing.values() if (error := f.exception())]:
            raise min(errors, key=_can_retry)
        saved = {
            id_: plan if isinstance(plan, _Saved) else writing[id_].result()
            for id_, plan in plans.items()
        }
        new_keys = {key: saved[id_].key for id_, key in old.items()}
        return {
            "phase": "MASTER" if self.speakers == MASTER else "GENERAL",
            "expected": [new_keys.get(key, key) for key in s["expected"]]
            if old
            else [row.key for row in saved.values()],
            "candidates": {
                **s.get("candidates", {}),
                **{row.key: row.drive_file_id for row in saved.values()},
            },
        }

    def _plan(
        self, s: State, til: AdoptedTil, candidate_id: str, speaker: str, old_key: str | None
    ) -> _Job | _Saved:
        """새로 쓸 콘티의 입력이나 앞서 써 둔 콘티. 저장까지 마쳤으면 그 콘티의 키와 파일 ID."""
        before = s["results"][old_key]["revision"] if old_key else 0
        version = before + 1
        key = f"{candidate_id}@{version}"
        last = self.store.last_version(candidate_id)
        if last not in (before, version):
            raise ManualRequiredError(f"등록한 콘티의 버전이 맞지 않습니다: {candidate_id}@{last}")
        # H01에서 "다시 생성"을 고르면 이전 콘티를 고치지 않고 새로 쓴다. 의견은 안 남겨도 된다
        revising = bool(old_key and s["next_action"] != "HUMAN_SELECT")
        comment = (s.get("feedback") or "").strip() if old_key and not revising else ""
        by_admin = bool(old_key and _asked_by_admin(s, old_key))
        by_evaluation = revising and not by_admin
        # 고쳐 쓰고 멈춘 사이에 이전 콘티의 공유가 금지되거나 평가가 바뀌었을 수 있어 매번 본다
        if revising:
            self._row(til, candidate_id, before)
        basis = f"REGENERATE {sha256(comment.encode()).hexdigest()}" if comment else "NEW"
        if revising and by_admin:
            basis = f"ADMIN {sha256(s['feedback'].encode()).hexdigest()}"
        if old_key and by_evaluation:
            basis = f"EVALUATION {self._evaluation(s, til, old_key).evaluation_id}"

        # 아래 두 경우는 이 노드가 앞서 돌다가 멈춘 것이다. 써 둔 콘티가 있으면 AI를 부르지 않는다
        row = self._row(til, candidate_id, version) if last == version else None
        local = self._read_local(til, candidate_id, version, basis)
        if local and (row is None or row.status == "RESERVED"):
            return _Job(version, basis, local, by_evaluation)
        if row:
            if local is None and before:
                # 왜 썼는지는 서버 파일에만 있다. 1판은 언제나 새로 쓴 것이라 확인하지 않아도 된다
                raise ManualRequiredError(f"어떤 평가나 의견으로 쓴 콘티인지 알 수 없습니다: {key}")
            found = self._find(row)
            self.store.mark_stored(candidate_id, version, found.file_id)
            return _Saved(key, found.file_id, found.storyboard["template_version"])

        try:
            data = PilotInput(
                topic=til.question,
                answer=til.answer,
                visual_requirement=til.visual_requirement,
                persona=load_persona(speaker)[0],
                sources=list(til.facts),
                comment=comment or None,
                revision=self._revision(s, til, old_key, by_admin)
                if old_key and revising
                else None,
            )
        except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
            raise ManualRequiredError(f"콘티 입력을 만들 수 없습니다: {candidate_id}") from None
        if missing := data.missing():
            raise ManualRequiredError(f"콘티를 만들 자료가 빠졌습니다: {candidate_id} {missing}")
        return _Job(version, basis, data, by_evaluation)

    def _revision(self, s: State, til: AdoptedTil, key: str, by_admin: bool) -> Revision:
        """고칠 콘티의 원문과 고칠 점."""
        candidate_id, version = s["results"][key]["candidate_id"], s["results"][key]["revision"]
        previous = self._find(self._row(til, candidate_id, version)).storyboard
        if not same_guides(previous, load_persona(previous["speaker_id"])[1]):
            raise ManualRequiredError(
                f"다른 템플릿이나 지침으로 쓴 콘티는 고칠 수 없습니다: {candidate_id}@{version}"
            )
        return Revision(
            candidate_id=candidate_id,
            previous_version=version,
            previous_storyboard=previous,
            feedback=[Feedback(location="전체", detail=s["feedback"], evidence_refs=[])]
            if by_admin
            else self._findings(s, til, key),
        )

    def _row(self, til: AdoptedTil, candidate_id: str, version: int) -> StoredStoryboard:
        row = self.store.read(candidate_id, version)
        if row is None or row.til_version != til.ref.key:
            raise ManualRequiredError(f"다른 정제본으로 쓴 콘티입니다: {candidate_id}@{version}")
        if row.release == "BLOCK":
            raise ManualRequiredError(f"공유가 금지된 콘티입니다: {candidate_id}@{version}")
        return row

    def _find(self, row: StoredStoryboard) -> FoundBody:
        """Drive에 저장한 원문. DB에 적은 파일, 내용과 같을 때만 돌려준다."""
        key = f"{row.candidate_id}@{row.version}"
        found = self.find_body(row)
        if found is None:
            raise ManualRequiredError(f"등록한 콘티의 원문이 없습니다: {key}")
        if _hash(found.storyboard) != row.content_sha256 or row.drive_file_id not in (
            None,
            found.file_id,
        ):
            raise ManualRequiredError(f"저장한 콘티의 파일이나 내용이 바뀌었습니다: {key}")
        return found

    def _path(self, key: str) -> Path:
        return self.folder / f"{quote(key, safe='@')}.json"

    def _read_local(
        self, til: AdoptedTil, candidate_id: str, version: int, basis: str
    ) -> _Local | None:
        key = f"{candidate_id}@{version}"
        path = self._path(key)
        try:
            text = (
                path.read_bytes()
            )  # 파일이 없으면 others_allowed의 오류가 OS마다 달라 먼저 읽는다
            if others_allowed(path):
                raise ManualRequiredError(f"다른 사용자도 열 수 있던 콘티 파일입니다: {key}")
            local = _Local(**json.loads(text))
        except FileNotFoundError:
            return None
        except (ValueError, TypeError):  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
            raise ManualRequiredError(f"서버에 남긴 콘티를 읽을 수 없습니다: {key}") from None
        board = local.storyboard
        if _hash(board) is None or (local.til, board["candidate_id"], board["version"]) != (
            til.ref.key,
            candidate_id,
            version,
        ):
            raise ManualRequiredError(f"서버에 남긴 콘티의 내용이 바뀌었습니다: {key}")
        if local.basis != basis:  # 멈춘 사이에 평가나 관리자의 의견을 새로 정했다
            raise ManualRequiredError(f"지금과 다른 평가나 의견으로 쓴 콘티입니다: {key}")
        return local

    def _evaluation(self, s: State, til: AdoptedTil, key: str) -> StoredEvaluation:
        """고치라고 한 평가. 그사이 다시 평가를 맡겼거나 판정이 바뀌었으면 멈춘다."""
        result = s["results"][key]
        found = self.store.latest_evaluation(result["candidate_id"], result["revision"])
        if found is None or (
            found.evaluation_id,
            found.run_id,
            found.til_version,
            found.decision,
        ) != (result["evaluation_id"], s["run_id"], til.ref.key, "REVISE"):
            raise ManualRequiredError(f"고치라고 한 평가가 마지막 평가가 아닙니다: {key}")
        if not found.findings:
            raise ManualRequiredError(f"평가에 고칠 점이 없습니다: {key}")
        return found

    def _findings(self, s: State, til: AdoptedTil, key: str) -> list[Feedback]:
        found = self._evaluation(s, til, key)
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

    def _write(self, state: State, til: AdoptedTil, job: _Job, prompt: Prompt | None) -> _Saved:
        """서버 폴더 → DB 등록 → Drive → DB에 파일 ID 순서로 남긴다 (docs/schema.md 1절)."""
        if isinstance(job.write, _Local):
            local = job.write
        else:
            assert prompt  # 새로 쓸 콘티가 있으면 __call__에서 읽었다
            local = self._ask(state, til, job.version, job.basis, job.write, prompt)
        row = self.store.reserve(
            local.storyboard,
            run_id=state["run_id"],
            til=til.ref,
            facts=[fact.ref for fact in til.facts],
            technical_retry_count=local.technical_retry_count,
            after_evaluation=job.after_evaluation,
        )
        file_id = self.save_body(local.storyboard)
        self.store.mark_stored(row.candidate_id, row.version, file_id)
        return _Saved(
            f"{row.candidate_id}@{row.version}", file_id, local.storyboard["template_version"]
        )

    def _ask(
        self,
        state: State,
        til: AdoptedTil,
        version: int,
        basis: str,
        data: PilotInput,
        prompt: Prompt,
    ) -> _Local:
        old = data.revision
        run_id = state["run_id"]

        def allowed(text: str) -> bool:
            if self.load_til(state) != til:
                raise ManualRequiredError(f"전송 직전에 채택본이 바뀌었습니다: {til.ref.key}")
            # 채택본을 읽는 동안 이전 콘티의 공유 권한이 바뀔 수 있다.
            return (
                self.may_send(
                    text,
                    purpose="REVISE_STORYBOARD" if old else "GENERATE_STORYBOARD",
                    target_id=old.candidate_id if old else til.ref.document_id,
                    version=old.previous_version if old else til.ref.version,
                )
                is True
            )

        draft = generate_storyboard(
            data,
            run_id=run_id,
            prompt=prompt,
            llm=self.llm,
            may_send=allowed,
            last_version=version - 1,
        )
        if isinstance(draft, SourceConflict):
            # AI가 쓴 설명은 오류에 남기지 않는다. 오류는 체크포인트에 저장된다
            refs = sorted({ref for item in draft.conflicts for ref in item.evidence_refs})
            raise ManualRequiredError(f"정제본의 사실끼리 결론이 다릅니다: {til.ref.key} {refs}")
        assert isinstance(draft, Draft)  # 빠진 자료는 _plan에서 확인했다
        local = _Local(til.ref.key, basis, draft.technical_retry_count, draft.storyboard)
        # 본인만 여는 임시 파일에 다 쓴 뒤 이름을 바꾼다. 쓰다가 멈춰도 반쯤 쓴 파일을 읽지 않는다
        handle, temporary = tempfile.mkstemp(dir=self.folder)
        with os.fdopen(handle, "wb") as file:
            file.write(json.dumps(asdict(local), ensure_ascii=False).encode())
        os.replace(temporary, self._path(f"{draft.storyboard['candidate_id']}@{version}"))
        return local


def _hash(storyboard: dict[str, Any]) -> str | None:
    """형식이 맞고 내용이 그대로일 때만 콘티의 해시를 돌려준다."""
    try:
        return validate_saved(storyboard).content_sha256
    except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
        return None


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
