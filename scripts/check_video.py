"""화면 종류와 배경을 모두 한 번씩 넣어 실제로 영상을 만들어 본다. AI와 외부 서비스는 부르지 않는다.

도커 이미지 안에서 돌린다.
docker run --rm -i --network none <이미지> python - < scripts/check_video.py
"""

import json
import subprocess
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from adapters.video import BACKGROUNDS, make_timeline, make_video
from common.exceptions import FatalError
from storyboard.pilot import Storyboard, to_saved

SCREENS: list[tuple[str, dict[str, Any]]] = [
    ("title_card", {}),
    ("code", {"language": "bash", "code": "echo 1\necho 2", "highlight_lines": [2]}),
    ("diagram", {"kind": "flow", "steps": ["처음", "다음 🙂"], "highlight_steps": [2]}),
    (
        "diagram",
        {
            "kind": "comparison",
            "left": "지운 파일: 없어짐",
            "right": "둔 파일: 남음",
            "difference": "지운 뒤",
            "highlight": "right",
        },
    ),
]
# 긴 낱말이 이어져 줄이 자주 바뀌는 대사
NARRATION = "컨테이너에서도 데이터베이스는 애플리케이션은 쿠버네티스에서"
# 마지막 자막이 '?'로 끝나야 질문 표정이 나온다. 평서문과 질문을 한 번에 본다
MASTER_NARRATION = NARRATION + ". 지우면 사라질까?"
TOO_LONG = {"language": "text", "code": "긴 줄\n" * 100, "highlight_lines": [1]}


def board(
    screens: list[tuple[str, dict[str, Any]]], speaker: str = "doldori", narration: str = NARRATION
) -> dict[str, Any]:
    text = {"narration": narration, "subtitle": "시험", "screen": "시험", "evidence_refs": []}
    scenes = [{**text, "visual_type": kind, "visual": visual} for kind, visual in screens]
    head = {"status": "OK", "hook_type": "question", "title": "시험", "caption": "시험"}
    return to_saved(
        Storyboard.model_validate({**head, "scenes": scenes}),
        candidate_id=f"check-{speaker}",
        version=1,
        speaker_id=speaker,
        persona_version=f"{speaker}@1",
    )


def timeline(board: dict[str, Any], sound: Path, background: str, seconds: float) -> dict[str, Any]:
    """음성(M01)이 남기는 시간표로 만든다. 장면마다 seconds초이고 단어마다 같은 시간씩 말한다."""
    audio_sha256 = sha256(sound.read_bytes()).hexdigest()
    scenes = []
    for n, scene in enumerate(board["scenes"]):
        words = scene["narration"].split()
        step = seconds / len(words)
        times = [round(n * seconds + i * step, 3) for i in range(len(words) + 1)]
        spoken = [
            {"text": word, "start": times[i], "end": times[i + 1]} for i, word in enumerate(words)
        ]
        scenes.append(
            {
                "scene_id": scene["scene_id"],
                "audio_sha256": audio_sha256,
                "start": times[0],
                "end": times[-1],
                "words": spoken,
            }
        )
    same = {name: board[name] for name in ("candidate_id", "version", "content_sha256")}
    timings = json.dumps({**same, "scenes": scenes}).encode()
    return make_timeline(board, timings, sha256(timings).hexdigest(), background)


def main() -> None:
    with TemporaryDirectory() as name:
        folder = Path(name)

        def say(seconds: float) -> Path:
            """M01이 만드는 것과 같은 24kHz 모노."""
            sound = folder / f"{seconds}.wav"
            tone = f"sine=duration={seconds}:sample_rate=24000"
            args = ["-f", "lavfi", "-i", tone, "-ac", "1", str(sound)]
            subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)
            return sound

        long = board([("code", TOO_LONG)])
        for version, background in enumerate(BACKGROUNDS, start=1):
            # 흐름도와 비교는 두 단계를 다 읽을 시간이 있어야 한다
            screens, seconds = (SCREENS, 1.2) if version == 1 else (SCREENS[:1], 0.6)
            sound = say(seconds)
            made = make_video(
                timeline(board(screens), sound, background, seconds),
                [sound] * len(screens),
                "check",
                version,
                folder,
            )
            size = made.path.stat().st_size
            print(f"{background} 배경으로 영상을 만들고 규격을 확인했습니다: {size}바이트")
        # 마스터 캐릭터는 돌돌이 배경 시험과 별도로 한 번만 그려 본다
        master = say(1.2)
        plan = timeline(board(SCREENS[:1], "master", MASTER_NARRATION), master, BACKGROUNDS[0], 1.2)
        texts = [caption["text"] for scene in plan["scenes"] for caption in scene["captions"]]
        if not any(text.endswith("?") for text in texts) or not any(
            not text.endswith("?") for text in texts
        ):
            raise SystemExit(f"master 시험에 질문 자막과 평서문 자막이 모두 있어야 합니다: {texts}")
        made = make_video(plan, [master], "check-master", 1, folder)
        print(
            f"master 캐릭터로 영상을 만들고 규격을 확인했습니다: {made.path.stat().st_size}바이트"
        )
        short = say(0.6)
        try:
            make_video(timeline(long, short, BACKGROUNDS[0], 0.6), [short], "long", 1, folder)
        except FatalError as error:
            print(f"화면보다 긴 콘티는 멈췄습니다: {error}")
        else:
            raise SystemExit("화면보다 긴 콘티로 영상을 만들었습니다.")


def check_ieum() -> None:
    """이음 화면으로 짧은 영상을 한 번 만든다. 두 번째 장면은 물음표로 끝나 묻는 얼굴이 된다."""
    narrations = ["이음이 먼저 말합니다.", "이건 정말 괜찮을까?"]
    text = {
        "subtitle": "시험",
        "screen": "시험",
        "evidence_refs": [],
        "visual_type": "title_card",
        "visual": {},
    }
    scenes = [{**text, "narration": narration} for narration in narrations]
    head = {"status": "OK", "hook_type": "question", "title": "시험", "caption": "시험"}
    saved = to_saved(
        Storyboard.model_validate({**head, "scenes": scenes}),
        candidate_id="check-ieum",
        version=1,
        speaker_id="ieum",
        persona_version="ieum@1",
    )
    with TemporaryDirectory() as name:
        folder = Path(name)
        sound = folder / "ieum.wav"
        tone = "sine=duration=1.2:sample_rate=24000"
        args = ["-f", "lavfi", "-i", tone, "-ac", "1", str(sound)]
        subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)
        tl = timeline(saved, sound, BACKGROUNDS[0], 1.2)
        # 말하는 장면은 묻는 얼굴이 아니고, 물음표 장면은 자막 끝이 물음표여야 한다
        assert not any(c["text"].endswith("?") for c in tl["scenes"][0]["captions"])
        assert tl["scenes"][1]["captions"][-1]["text"].endswith("?")
        made = make_video(tl, [sound, sound], "check-ieum", 1, folder)
        size = made.path.stat().st_size
        assert size > 0, "이음 영상이 비어 있습니다."
        print(f"이음 영상을 만들고 규격을 확인했습니다: {size}바이트")


if __name__ == "__main__":
    main()
    check_ieum()
