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
TOO_LONG = {"language": "text", "code": "긴 줄\n" * 100, "highlight_lines": [1]}


def board(screens: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    text = {"narration": NARRATION, "subtitle": "시험", "screen": "시험", "evidence_refs": []}
    scenes = [{**text, "visual_type": kind, "visual": visual} for kind, visual in screens]
    head = {"status": "OK", "hook_type": "question", "title": "시험", "caption": "시험"}
    return to_saved(
        Storyboard.model_validate({**head, "scenes": scenes}),
        candidate_id="check-doldori",
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )


def timeline(board: dict[str, Any], sound: Path, background: str) -> dict[str, Any]:
    """음성(M01)이 남기는 시간표로 만든다. 장면은 0.5초이고 단어마다 같은 시간씩 말한다."""
    audio_sha256 = sha256(sound.read_bytes()).hexdigest()
    scenes = []
    for n, scene in enumerate(board["scenes"]):
        words = scene["narration"].split()
        step = 0.5 / len(words)
        times = [round(n * 0.5 + i * step, 3) for i in range(len(words) + 1)]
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
        sound = folder / "voice.wav"
        # M01이 만드는 것과 같은 24kHz 모노
        tone = ["-f", "lavfi", "-i", "sine=duration=0.5:sample_rate=24000", "-ac", "1", str(sound)]
        subprocess.run(["ffmpeg", "-v", "error", *tone], check=True)

        long = board([("code", TOO_LONG)])
        for version, background in enumerate(BACKGROUNDS, start=1):
            screens = SCREENS if version == 1 else SCREENS[:1]
            made = make_video(
                timeline(board(screens), sound, background),
                [sound] * len(screens),
                "check",
                version,
                folder,
            )
            size = made.path.stat().st_size
            print(f"{background} 배경으로 영상을 만들고 규격을 확인했습니다: {size}바이트")
        try:
            make_video(timeline(long, sound, BACKGROUNDS[0]), [sound], "long", 1, folder)
        except FatalError as error:
            print(f"화면보다 긴 콘티는 멈췄습니다: {error}")
        else:
            raise SystemExit("화면보다 긴 콘티로 영상을 만들었습니다.")


if __name__ == "__main__":
    main()
