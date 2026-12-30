"""콘티를 읽고 장면마다 연출 계획을 세운다. AI는 부르지 않는다.

콘티의 화면 글에서 대상(컨테이너, 볼륨)과 관계(넣기, 지우기, 남기)를 찾아 장소, 소품, 행동,
카메라를 정한다. 시각은 프레임이 아니라 "2번째 단계의 절반"처럼 적고, remotion/src/direction.ts가
프레임으로 푼다.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from storyboard.pilot import Scene

type _At = tuple[str, int, float]  # step·result·caption, 몇 번째(0부터), 그 구간의 어디쯤(0~1)
type _Spot = tuple[float, float]  # 바닥 위의 자리 [x, z]. z가 클수록 카메라에 가깝다

# 장소마다 어울리는 말. 앞의 것이 이긴다. remotion/src/places.tsx에 같은 이름이 있어야 한다
PLACES = {
    "room": r"localhost|자기 자신|로컬|내 컴퓨터",
    "orchard": r"git|커밋|브랜치|병합|머지|merge|rebase|저장소|깃허브|(?<![a-z])main(?![a-z])",
    "library": r"캐시|인덱스|검색|조회|쿼리|(?<![a-z])sql|rag|임베딩|문서|목차",
    "workshop": r"테스트|디버깅|디버그|버그|에러|오류|예외|리팩터링|빌드",
    "town": r"네트워크|서비스 이름|주소|호스트|포트|dns|요청|응답|api(?! ?키)|http|통신",
    "warehouse": r"볼륨|volume|저장 공간|백업|보관",
    "harbor": r"도커|docker|컨테이너|이미지|배포|쓰기 ?(?:레이어|계층)",
}
_NARROW = ("room", "office", "warehouse", "cafe")  # 벽으로 막혀 옆으로 이어 걸을 수 없는 곳

_DB = (
    r"(?<![a-z])(?:db|database|postgresql|mysql|redis)(?![a-z])(?::\d+)?"
    r"(?: ?(?:컨테이너|서비스))?|데이터베이스"
)
# 이름, 찾는 말, 소품, 이름표, 다른 것을 담을 수 있는가. 앞의 것부터 찾고 찾은 글은 지운다
_THINGS: list[tuple[str, str, str, str, bool]] = [
    # 쓰기 레이어는 컨테이너의 일부라 컨테이너로 본다. "쓰기"를 동사로 읽지 않게 먼저 찾는다
    ("token", r"api ?키|시크릿|토큰|비밀번호|열쇠", "key", "키", False),
    ("fresh", r"새로운 컨테이너|새 ?컨테이너", "container", "새 컨테이너", True),
    ("web", r"(?<![a-z])web(?![a-z])(?: ?(?:컨테이너|서비스))?", "container", "web", True),
    ("db", _DB, "drum", "db", True),
    ("container", r"쓰기 ?(?:레이어|계층)|컨테이너", "container", "컨테이너", True),
    ("volume", r"(?:named |네임드 |별도 )?(?:볼륨|volume)", "drum", "볼륨", True),
    ("cache", r"캐시", "shelf", "캐시", True),
    ("main", r"(?<![a-z])(?:main|master)(?![a-z])(?: 브랜치)?", "tree", "main", True),
    ("branch", r"(?:새 |기능 )?브랜치|(?<![a-z])feature(?![a-z])", "tree", "브랜치", True),
    ("repo", r"(?:공개 |원격 )?저장소|깃허브|github", "shelf", "저장소", True),
    ("env", r"환경 ?변수", "container", "환경 변수", True),
    ("server", r"서버|(?<![a-z])api(?![a-z])", "server", "서버", True),
    ("client", r"브라우저|클라이언트|사용자", "laptop", "클라이언트", True),
    ("test", r"테스트", "gauge", "테스트", True),
    ("code", r"코드|함수|프로그램", "laptop", "코드", True),
    ("image", r"이미지", "mold", "이미지", True),
    ("file", r"파일|문서", "file", "파일", False),
    ("data", r"데이터|결과|값", "file", "데이터", False),
    ("commit", r"커밋", "fruit", "커밋", False),
    ("request", r"요청|응답|메시지", "letter", "요청", False),
    ("bug", r"버그|에러|오류", "bug", "오류", False),
]  # fmt: skip
_SERVICES = {"web", "db", "server", "client", "container"}  # 마을에서는 주소가 있는 집이다

# 화면 글이 말하는 관계. 위에 있는 것이 이긴다
_RELATIONS = {
    "self": r"자신|자기|localhost",
    "remain": r"남[는음아은]|유지|그대로|보존",
    "remove": r"삭제|지우|지운|지움|지워|제거|폐기|버리|버림",
    "lost": r"사라|없어|없음|날아",
    "fail": r"실패|깨[지짐진]|충돌|막[히힘]",
    "join": r"합치|합침|병합|머지|merge",
    "split": r"나누|나눔|분리|갈라|따로",
    "wait": r"멈[추춤]|기다|대기|느[리림]|오래",
    "send": r"보내|보냄|전송|호출|전달|돌려",
    "link": r"연결|이어|통신|접속|네트워크|붙[이임는]",
    "put": r"저장|쓰기|(?:에|에만|를|을) 쓴|넣|담[기는음]|기록|들어[가감]",
    "find": r"찾|검색|확인|조회|읽|열기|접근|고치|고침",
    "make": r"만들|만든|만듦|생성|실행|시작|띄우|추가|다시 켜",
    "has": r"있음|있는|담긴",
}
# "컨테이너 밖의 볼륨"처럼 뒤에 온 이름이 하려는 말인 관계
_LAST = ("put", "link", "send", "has", "show", "remain")
_CHANGES = {
    "remove",
    "clear",
    "lost",
    "fail",
}  # "할 수 있다"거나 부정하면 일어난 일로 그리지 않는다
_DOUBT = re.compile(r"수 (?:있|없)|않|아니|안 |\?|까$|일지")
_NOT = re.compile(r"미연결|않|못")  # "연결되지 않음"을 잇는 모습으로 그리지 않는다

# 관계마다 무엇을 보여 줘야 하는지: 크기, 볼 것, 움직임, 카메라 높이
_SHOTS: dict[str, tuple[str, str, str, float]] = {
    "self": ("medium", "actor", "orbit", 0.2),
    "remain": ("detail", "target", "orbit", 0.35),
    "remove": ("wide", "both", "push", -0.3),
    "lost": ("detail", "target", "push", 0.1),
    "fail": ("detail", "target", "still", 0.0),
    "join": ("wide", "both", "push", 0.5),
    "split": ("wide", "both", "pull", 0.6),
    "wait": ("wide", "actor", "pull", 0.4),
    "send": ("wide", "link", "track", 0.4),
    "link": ("medium", "actor", "track", 0.2),
    "put": ("medium", "both", "push", 0.25),
    "find": ("close", "both", "push", 0.1),
    "make": ("medium", "both", "pull", -0.2),
    "has": ("medium", "both", "orbit", 0.3),
    "show": ("medium", "both", "orbit", 0.15),
}
# 화면 글이 나타나는 모양
_WORDS = {
    "remove": "drop",
    "lost": "drop",
    "remain": "stamp",
    "self": "stamp",
    "send": "slide",
    "link": "slide",
}


@dataclass
class _Op:
    """화면 글 한 토막이 말하는 일."""

    relation: str
    holders: list[str]
    items: list[str]
    at: _At
    doubt: bool = False
    denied: bool = False
    side: str = ""  # 비교의 왼쪽은 -L, 오른쪽은 -R


@dataclass
class _Stage:
    """한 장면을 만드는 동안 놓은 것들."""

    place: str
    here: _Spot  # 화자가 지금 서 있는 곳
    props: dict[str, dict[str, Any]] = field(default_factory=dict)
    cues: list[dict[str, Any]] = field(default_factory=list)
    shots: list[dict[str, Any]] = field(default_factory=list)
    inside: dict[str, str] = field(default_factory=dict)  # 물건 → 담긴 곳
    gone: set[str] = field(default_factory=set)

    def cue(self, at: _At, do: str, **more: Any) -> None:
        self.cues.append({"at": at, "do": do, **more})

    def go(self, at: _At, prop: str, *, run: bool = False, past: bool = False) -> None:
        """소품의 옆, 지금 있는 쪽에서 다가가 선다. 이미 옆이면 걷지 않는다.

        past면 앞을 지나쳐 반대쪽에서 돌아본다. 늘 같은 쪽에 서면 구도가 되풀이된다.
        """
        x, z = self.props[prop]["at"]
        side = 1 if self.here[0] > x else -1
        side = -side if past else side
        to = (round(x + side * 1.0, 2), round(z + 0.7, 2))
        if abs(to[0] - self.here[0]) + abs(to[1] - self.here[1]) > 0.3:
            self.cue(at, "run" if run else "walk", to=to)
            self.here = to


def direct(
    scenes: Sequence[Scene], captions: Sequence[Sequence[str]], fallback: str
) -> list[dict[str, Any]]:
    """장면마다 연출 계획 하나. captions는 장면마다 자막의 글이다."""
    places = _places(scenes, fallback)
    done: list[dict[str, Any]] = []
    end: _Spot = (0.0, 0.9)
    for n, scene in enumerate(scenes):
        same = n > 0 and places[n] == places[n - 1]
        beats = _beats(_texts(scene), captions[n])
        parts = _parts(_texts(scene), captions[n], beats)
        ops = _ops(scene, parts)
        onward = same and places[n] not in _NARROW
        middle = round(done[-1]["middle"] + 4.6, 2) if onward else 0.0
        # 같은 곳이면 있던 자리에서 이어 걷고, 새로운 곳이면 옆에서 걸어 들어온다
        stage = _Stage(places[n], end)
        purpose = "hook" if n == 0 else "wrap" if n == len(scenes) - 1 else "explain"
        if scene.visual_type == "diagram" and scene.visual.kind == "comparison":
            purpose = "compare"
        _lay(stage, ops, middle, purpose, _texts(scene))
        if not same:
            first = min((prop["at"][0] for prop in stage.props.values() if prop["at"]), default=0)
            stage.here = (round(min(middle - 1.5, first - 1.6), 2), 0.95)
        start = stage.here
        if not same or n == 0:
            stage.shots.append(_shot(("step", 0, 0), "wide", "all", "crane", 0.8))
        _act(stage, ops, purpose, middle)
        _react(stage, captions[n])
        if purpose == "wrap":
            last = len(captions[n]) - 1
            stage.cue(("caption", last, 0), "cheer")
            stage.shots.append(_shot(("caption", last, 0), "wide", "all", "pull", 0.7))
        words = [_WORDS[op.relation] for op in ops if op.relation in _WORDS]
        done.append(
            {
                "place": places[n],
                "purpose": purpose,
                "beats": beats,
                "parts": parts,
                "mood": _mood(ops, captions[n], purpose),
                "middle": middle,
                "start": start,
                "props": list(stage.props.values()),
                "cues": stage.cues,
                "shots": stage.shots,
                "words": words[-1] if words else "rise",
                "transition": _transition(n, same, places),
            }
        )
        end = stage.here
    return done


def _places(scenes: Sequence[Scene], fallback: str) -> list[str]:
    """장면의 글에 가장 많이 나온 곳. 관련된 말이 없으면 앞 장면에 머문다."""
    found: list[str] = []
    for scene in scenes:
        shown = " ".join(_texts(scene))
        strong = " ".join(_highlighted(scene))
        # 강조한 글이 장면의 주제다. 세 번 센다
        text = " ".join(
            [*[scene.subtitle, strong] * 2, shown, scene.narration, scene.screen]
        ).lower()
        scores = {name: len(re.findall(words, text)) for name, words in PLACES.items()}
        best = max(scores, key=lambda name: scores[name])
        now = found[-1] if found else fallback
        # 근소한 차이로 오가면 산만하다. 두 번 이상 더 나올 때만 옮긴다
        moves = scores[best] and (not found or scores[best] >= scores.get(now, 0) + 2)
        found.append(best if moves else now)
    return found


def _texts(scene: Scene) -> list[str]:
    """화면에 실제로 그리는 글. 단계나 비교의 한쪽이 하나씩이다."""
    visual = scene.visual.model_dump()
    if "steps" in visual:
        return list(visual["steps"])
    if "left" in visual:
        return [visual["left"], visual["right"]]
    return []


def _highlighted(scene: Scene) -> list[str]:
    visual = scene.visual.model_dump()
    return [visual["steps"][n - 1] for n in visual.get("highlight_steps", [])]


def _beats(texts: Sequence[str], captions: Sequence[str]) -> list[int]:
    """단계마다 시작할 자막의 번호. 그 단계의 말을 하는 자막에 맞추고, 말이 끊긴 곳을 고른다."""
    if not texts or len(texts) > len(captions):
        return []

    def pairs(text: str) -> set[str]:
        text = "".join(re.findall(r"\w", text.lower()))
        return {text[i : i + 2] for i in range(len(text) - 1)}

    steps = [pairs(text) for text in texts]

    def score(step: set[str], start: int, end: int) -> float:
        # 여러 단계에 똑같이 나오는 낱말은 어느 단계인지 덜 알려 준다
        shared = step & pairs("".join(captions[start:end]))
        same = sum(1 / sum(pair in one for one in steps) for pair in shared)
        opens = bool(step & pairs(captions[start]))
        paused = start == 0 or captions[start - 1][-1] in ".?!,"
        long = abs(end - start - len(captions) / len(texts))
        # 임시 값이다. 쉼을 크게 치면 "폐기해요"를 두고 다음 문장에서 폐기한다
        return same + opens + 1.2 * paused - 0.2 * long

    # 자막 end개까지 써서 앞 단계들을 다 보여 준 것 가운데 가장 잘 맞는 나눔
    best: dict[int, tuple[float, list[int]]] = {0: (0.0, [])}
    for n, step in enumerate(steps):
        last = n == len(texts) - 1
        best = {
            end: max(
                (total + score(step, start, end), [*starts, start])
                for start, (total, starts) in best.items()
                if start < end
            )
            for end in ([len(captions)] if last else range(n + 1, len(captions)))
        }
    return best[len(captions)][1]


def _parts(
    texts: Sequence[str], captions: Sequence[str], beats: Sequence[int]
) -> list[list[float]]:
    """화살표로 이은 토막마다 나올 때. 그 단계의 시간을 1로 보고, 말의 길이로 어림한다."""
    found: list[list[float]] = []
    for n, text in enumerate(texts):
        arrows = text.split(" → ")
        said = captions[beats[n] : [*beats, len(captions)][n + 1]] if beats else []
        starts = _beats(arrows, said)
        total = sum(map(len, said))
        found.append(
            [round(sum(map(len, said[:start])) / total, 3) for start in starts]
            or [round(k / len(arrows), 3) for k in range(len(arrows))]
        )
    return found


def _ops(scene: Scene, starts: Sequence[Sequence[float]]) -> list[_Op]:
    ops: list[_Op] = []
    texts = _texts(scene)
    pair = scene.visual_type == "diagram" and scene.visual.kind == "comparison"
    for n, text in enumerate(texts):
        # "삭제 후에도 남음"은 지우는 일과 남는 일 두 가지다
        cut = r"\s*(?:·|—|: |\. |, )\s*|(?<=후에도) |(?<=지워도) |(?<=삭제 후) "
        # 화면도 화살표마다 글을 바꾸므로(Caption.tsx) 먼저 화살표로 시간을 나눈다
        arrows = text.split(" → ")
        parts = [
            (part, begin + (end - begin) * k / len(some))
            for arrow, begin, end in zip(arrows, starts[n], [*starts[n][1:], 1], strict=True)
            for some in [[part for part in re.split(cut, arrow) if part.strip()]]
            for k, part in enumerate(some)
        ]
        for part, when in parts:
            op = _read(part, ("step", n, round(when, 3)))
            empty = not op.holders and not op.items and op.relation == "show"
            # 단계마다 하는 일이 하나는 남게 마지막 토막은 버리지 않는다
            shown = (ops and ops[-1].at[1] == n) or (part, when) != parts[-1]
            if empty and len(parts) > 1 and shown:
                continue  # "안쪽:"처럼 가리킬 것이 없는 토막
            if pair:  # 양쪽에 같은 이름이 나와도 다른 물건이다
                op.side = ("-L", "-R")[n]
                op.holders = [name + op.side for name in op.holders]
                op.items = [name + op.side for name in op.items]
            # 같은 말을 되풀이하면 한 번만 움직인다
            if not ops or _said(op) != _said(ops[-1]):
                ops.append(op)
    if not texts:  # 제목이나 코드 장면. 사실을 지어내지 않게 물건만 놓고 관계는 읽지 않는다
        seen = _read(f"{scene.subtitle} {scene.screen}", ("step", 0, 0))
        holders = ["code"] if scene.visual_type == "code" else seen.holders[:2]
        ops.append(_Op("find" if holders == ["code"] else "show", holders, [], seen.at))
    return ops


def _said(op: _Op) -> tuple[Any, ...]:
    """같은 말인지 견줄 값. 아는 대상이 없으면 단계가 다를 때 다른 말로 본다."""
    return op.relation, _unsure(op), op.holders, op.items, op.holders or op.items or op.at[1]


def _unsure(op: _Op) -> bool:
    """하지 않았거나 아직 모르는 일인가. 일어난 일로 그리지 않는다."""
    return (op.relation in _CHANGES and op.doubt) or (op.relation != "show" and op.denied)


def _read(text: str, at: _At) -> _Op:
    """글 한 토막에서 대상과 관계를 찾는다."""
    left = text.lower()
    spots: list[tuple[int, str, bool]] = []
    for name, words, _, _, holds in _THINGS:
        if found := re.search(words, left):
            spots.append((found.start(), name, holds))
            left = re.sub(words, lambda m: " " * len(m[0]), left)
    spots.sort()
    relation = next((name for name, words in _RELATIONS.items() if re.search(words, left)), "show")
    if relation == "remove":
        # "캐시 데이터 삭제"는 데이터만, "컨테이너와 파일 삭제"나 "컨테이너 삭제"는 담는 곳을 지운다
        verb = re.search(_RELATIONS["remove"], left)
        named = [spot for spot in spots if verb and spot[0] < verb.start()]
        if named and not named[-1][2]:
            between = left[named[-2][0] : named[-1][0]] if len(named) > 1 else ""
            relation = "remove" if re.search(r"[와과] |및", between) else "clear"
    return _Op(
        relation,
        [name for _, name, holds in spots if holds],
        [name for _, name, holds in spots if not holds],
        at,
        doubt=bool(_DOUBT.search(text)),
        denied=bool(_NOT.search(text)),
    )


def _short(text: str) -> str:
    """덩어리의 이름표. 결과("없어짐")를 뗀 앞말에서 10자까지 낱말 단위로 쓴다."""
    words = text.split(" → ")[0].rsplit(": ", 1)[0].split()
    while len(words) > 1 and len(" ".join(words)) > 10:
        words.pop()
    return re.sub(r"(?<=..)[을를]$", "", " ".join(words).rstrip(".,?!")[:10])


def _lay(stage: _Stage, ops: list[_Op], middle: float, purpose: str, texts: list[str]) -> None:
    """소품을 놓는다. 담는 것은 바닥에 서고, 담기는 것은 화자가 든다."""
    known = {name: (kind, label) for name, _, kind, label, _ in _THINGS}
    names = list(dict.fromkeys(name for op in ops for name in op.holders))
    if not names:  # 모르는 주제는 단계마다 번호를 붙인 덩어리로 보여 준다
        steps = sorted({op.at[1] for op in ops})
        # 비교는 두 덩어리를 왼쪽과 오른쪽에 나눠 놓는다
        sides = ("-L", "-R") if purpose == "compare" else ("", "")
        names = [f"block{n + 1}{sides[n] if purpose == 'compare' else ''}" for n in steps]
        for op in ops:
            op.side = sides[op.at[1]] if purpose == "compare" else ""
            op.holders = [f"block{op.at[1] + 1}{op.side}"]
    relations = {op.relation for op in ops}
    for n, name in enumerate(names):
        key, _, side = name.partition("-")
        if purpose == "compare":
            # 왼쪽 무리와 오른쪽 무리 사이를 더 벌린다
            left = sum(one.endswith("-L") for one in names)
            x = (n - left + 0.5) * 2.0 + (0.5 if side == "R" else -0.5)
            z = -0.5
        elif relations & {"link", "send"}:  # 먼 거리를 오가야 뜻이 보인다
            x, z = (n - (len(names) - 1) / 2) * 2.9, -0.55
        elif purpose == "wrap":  # 둥글게 모은다
            x, z = (n - (len(names) - 1) / 2) * 1.35, -0.7 - 0.35 * (n % 2)
        else:  # 안쪽으로 늘어놓아 깊이를 쓴다
            x, z = (0.95 if n % 2 == 0 else -1.15) + 0.2 * n, -0.35 - 0.7 * n
        number = key.removeprefix("block")
        said = _short(texts[int(number) - 1]) if number.isdigit() and texts else number
        kind, label = known.get(key, ("block", said))
        if stage.place == "town" and key in _SERVICES:
            kind = "house"
        first = next(op.at for op in ops if name in op.holders)
        stage.props[name] = {
            "id": name,
            "kind": kind,
            "label": label,
            "at": (round(middle + x, 2), round(z, 2)),
            "from": first if first[1] or first[2] else None,  # 처음 말할 때 나타난다
        }
    for name in dict.fromkeys(name for op in ops for name in op.items):
        kind, label = known[name.partition("-")[0]]
        op = next(op for op in ops if name in op.items)
        stage.props[name] = {"id": name, "kind": kind, "label": label, "at": None, "from": op.at}
        if (
            op.relation == "clear" and op.holders
        ):  # 처음 나온 말이 지우는 것이면 이미 들어 있던 것이다
            stage.inside[name] = stage.props[name]["in"] = op.holders[0]


def _act(stage: _Stage, ops: list[_Op], purpose: str, middle: float) -> None:
    """관계 하나를 화자의 행동과 물건의 변화로 바꾼다."""
    holder = ""  # 바로 앞에서 다룬 곳. "파일 저장"처럼 어디인지 빠진 글에 쓴다
    for op in ops:
        at, relation = op.at, op.relation
        if _unsure(op):
            relation = "doubt"
        elif relation == "remove" and not op.holders:
            # "파일 삭제"는 담긴 곳을 지우는 일이 아니다. "삭제 후:"만 있으면 지우지 않는다
            relation = "clear" if op.items else "show"
        if relation == "make" and op.items and op.holders:
            relation = "put"  # "컨테이너에서 파일 만들기"
        target = _target(stage, op, relation, holder if holder.endswith(op.side) else "")
        if not target:  # 이미 사라졌다
            stage.cue(at, "gasp" if relation == "lost" else "shrug")
            stage.shots.append(_shot(at, "close", "actor", "push", 0))
            continue
        others = [*op.holders, holder, *stage.props]
        standing = (name for name in others if _stands(stage, name, op.side))
        other = next((name for name in standing if name != target), "")
        size, on, move, high = _SHOTS[relation if relation in _SHOTS else "show"]
        shot = _shot(at, size, "actor" if on == "actor" else target, move, high)
        if on in ("both", "link"):
            shot["with"] = other if on == "link" and other else "actor"
        if stage.shots and _framed(stage.shots[-1]) == _framed(shot):  # 같은 구도를 잇지 않는다
            closer = {"wide": "medium", "medium": "detail", "detail": "wide", "close": "medium"}
            shot |= {"size": closer[size], "move": "push" if move == "orbit" else "orbit"}
        stage.shots.append(shot)
        _play(stage, op, relation, target, other)
        holder = "" if target in stage.gone else target
    if purpose == "compare":  # 양쪽을 다 말한 뒤 가운데에서 견준다
        stage.cue(("step", 1, 0.85), "walk", to=(middle, 0.9))
        stage.shots.append(_shot(("step", 1, 0.85), "wide", "all", "pull", 0.5))
        stage.here = (middle, 0.9)


def _stands(stage: _Stage, name: str, side: str) -> bool:
    """바닥에 서 있고 아직 있는가."""
    prop = stage.props.get(name)
    return bool(prop and prop["at"]) and name not in stage.gone and name.endswith(side)


def _target(stage: _Stage, op: _Op, relation: str, holder: str) -> str:
    """행동의 대상이 될 곳. 말한 것이 모두 사라졌으면 빈 글이다."""
    alive = [name for name in op.holders if name not in stage.gone]
    if op.holders:
        return (alive or [""])[-1 if relation in _LAST else 0]
    kept = [stage.inside[name] for name in op.items if name in stage.inside]
    if op.items and relation in ("clear", "lost", "doubt"):
        # 지운 것과 함께 사라진 물건을, 다른 곳에 남은 같은 이름의 물건과 헷갈리지 않는다
        return "" if stage.gone else (kept or [holder])[0]
    # 물건이 남는다고 하면 그 물건이 살아 있는 곳을 본다
    kept = [where for where in reversed(stage.inside.values()) if kept and where.endswith(op.side)]
    choices = [*kept, holder, *stage.props]
    return next((name for name in choices if _stands(stage, name, op.side)), "")


def _play(stage: _Stage, op: _Op, relation: str, target: str, other: str) -> None:
    at = op.at
    if relation in ("put", "has") or (relation == "remain" and op.holders):
        for name in op.items:
            if stage.inside.get(name) == target:
                continue
            if (
                name in stage.inside or name in stage.gone
            ):  # 다른 곳에 또 담으면 옮긴 것이 아니라 하나 더 있는 것이다
                copy = f"{name}@{target}"
                stage.props[copy] = {**stage.props[name], "id": copy, "from": at}
                name = copy
            if relation == "put":
                stage.cue(at, "hold", prop=name)
            stage.go(at, target)
            stage.cue(at, "put", prop=name, to=target)
            stage.inside[name] = target
        if relation != "remain" and not op.items:
            stage.go(at, target)
            stage.cue(at, "point", prop=target)
    if relation in ("put", "has"):
        return
    if relation == "remove":
        stage.go(at, target)
        stage.cue(at, "push", prop=target)
        lost = [name for name, where in stage.inside.items() if where == target]
        stage.gone |= {target, *lost}
        for name in lost:
            del stage.inside[name]
    elif relation in ("clear", "lost"):
        if relation == "clear":  # 일부러 지운 것이라 놀라지 않는다
            stage.go(at, target)
            stage.cue(at, "point", prop=target)
        else:
            stage.cue(at, "gasp")
        inside = [name for name, where in stage.inside.items() if where == target]
        for name in [name for name in inside if not op.items or name.split("@")[0] in op.items]:
            stage.cue(at, "vanish", prop=name)
            stage.gone.add(name)
            del stage.inside[name]
    elif relation == "doubt":
        stage.go(at, target)
        stage.cue(at, "think", prop=target)
        stage.cue(at, "waver", prop=target)
    elif relation == "fail":
        stage.cue(at, "shake", prop=target)
        stage.cue(at, "gasp")
    elif relation == "remain":
        stage.go(at, target)
        stage.cue(at, "glow", prop=target)
        stage.cue(at, "point", prop=target)
    elif relation == "self":
        stage.go(at, target)
        stage.cue(at, "loop", prop=target)
        stage.cue(at, "self")
    elif relation in ("link", "join", "send") and other:
        for name in (other, target):  # 아직 안 나온 것과 이을 수는 없다
            begin = stage.props[name]["from"]
            stage.props[name]["from"] = min(begin, at) if begin else None
        stage.go(at, other)
        stage.cue(at, "send" if relation == "send" else "link", prop=other, to=target)
        stage.go(at, target, run=relation == "send")
        stage.cue(at, "point", prop=target)
    elif relation == "split" and other:
        stage.go(at, target)
        stage.cue(at, "point", prop=target)
        # 갈라져 나온 것은 가리킨 뒤에 생긴다
        later = (at[0], at[1], round(at[2] + 0.4, 3))
        if stage.props[other]["from"] in (None, at):
            stage.props[other]["from"] = later
        stage.cue(later, "link", prop=target, to=other)
        stage.cue(later, "pop", prop=other)
        stage.go(later, other)
    elif relation == "find":
        stage.go(at, target)
        stage.cue(at, "look", prop=target)
    elif relation == "make":
        stage.cue(at, "pop", prop=target)
        stage.cue(at, "cheer")
    elif relation == "wait":
        stage.cue(at, "sleep", prop=target)
        stage.cue(at, "sit")
    else:
        stage.go(at, target, past=len(stage.shots) % 2 == 0)
        stage.cue(at, "point", prop=target)


def _react(stage: _Stage, captions: Sequence[str]) -> None:
    """대사의 말투에 반응한다. 소품을 다루는 중이면 remotion이 뺀다."""
    for n, text in enumerate(captions):
        do = ""
        if re.search(r"맞[제죠지]|그쵸|이 말이", text):
            do = "nod"
        elif text.endswith("?"):
            do = "think" if n < 2 else "shrug"
        elif re.search(r"잠깐|어\?|그런데|아니 근데|하지만|달라|다르", text):
            do = "wave"
        if do:
            stage.cue(("caption", n, 0), do, soft=True)
        if text.endswith("?"):
            shot = _shot(("caption", n, 0), "close", "actor", "push", 0)
            stage.shots.append({**shot, "soft": True})


def _framed(shot: dict[str, Any]) -> tuple[str, str]:
    return shot["size"], shot["on"]


def _shot(at: _At, size: str, on: str, move: str, high: float) -> dict[str, Any]:
    return {"at": at, "size": size, "on": on, "move": move, "high": high}


def _mood(ops: list[_Op], captions: Sequence[str], purpose: str) -> str:
    relations = {op.relation for op in ops if not op.doubt}
    if relations & (_CHANGES - {"clear"}) and "remain" not in relations:
        return "worried"
    if purpose == "wrap" or "remain" in relations:
        return "confident"
    if any(text.endswith("?") for text in captions):
        return "curious"
    return "calm"


def _transition(n: int, same: bool, places: list[str]) -> str:
    if n == 0:
        return "cut"
    if same:
        return "cut" if places[n] in _NARROW else "walk"
    # 벽이 있는 곳으로 들어갈 때는 문이 열리듯 바꾼다. 화면을 옆으로 미는 전환은 쓰지 않는다
    return "iris" if places[n] in _NARROW else "cut"
