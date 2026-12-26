"""화면 종류마다 한 장면씩 실제로 영상을 만들어 본다. AI와 외부 서비스는 부르지 않는다.

도커 이미지 안에서 돌린다.
docker run --rm -i --network none <이미지> python - < scripts/check_video.py
"""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from adapters.video import make_video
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
# 글씨를 줄여야 돌돌이 말풍선에 들어가는 대사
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


def main() -> None:
    with TemporaryDirectory() as name:
        folder = Path(name)
        sound = folder / "voice.wav"
        tone = ["-f", "lavfi", "-i", "sine=duration=0.5", str(sound)]
        subprocess.run(["ffmpeg", "-v", "error", *tone], check=True)

        made = make_video(board(SCREENS), [sound] * len(SCREENS), "check", 1, folder)
        print(f"영상을 만들고 규격을 확인했습니다: {made.path.stat().st_size}바이트")
        try:
            make_video(board([("code", TOO_LONG)]), [sound], "check", 2, folder)
        except FatalError as error:
            print(f"화면보다 긴 콘티는 멈췄습니다: {error}")
        else:
            raise SystemExit("화면보다 긴 콘티로 영상을 만들었습니다.")


if __name__ == "__main__":
    main()
