"""4화자(doldori, ieum, suseong, master) 페르소나를 Drive에 올리고 Notion Personas DB에 등록한다.

사용 예:
  uv run python scripts/register_personas.py --check
  uv run python scripts/register_personas.py
  uv run python scripts/register_personas.py --folder-id <DRIVE_FOLDER_ID> --include-voice-ids
"""

import argparse
from collections.abc import Sequence

from adapters import migrate
from adapters.drive import DriveFiles
from adapters.notion import NotionRecords
from adapters.persona_records import (
    check_personas,
    env_voice_ids,
    register_personas,
    resolve_persona_targets,
)
from common.exceptions import ReelforgeError
from storyboard.generate import PERSONAS


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "페르소나 현재 판본을 Drive에 저장하고 Notion Personas DB에 등록하거나 확인합니다."
        )
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="외부에 쓰지 않고 Notion Personas DB에 현재 판본과 해시가 맞는지 확인합니다.",
    )
    parser.add_argument(
        "--speaker",
        action="append",
        choices=tuple(PERSONAS),
        help="대상 화자 ID를 지정합니다. 생략하면 등록된 4화자 전체를 처리합니다.",
    )
    parser.add_argument(
        "--folder-id",
        help=(
            "Drive 저장 폴더 ID. 생략하면 DRIVE_PERSONAS_FOLDER_ID 또는 "
            "루트의 01_personas(없으면 01_persona)를 찾습니다."
        ),
    )
    parser.add_argument(
        "--include-voice-ids",
        action="store_true",
        help=(
            "최초 등록 시 환경변수 TTS_VOICE_ID_* 값을 Notion Personas의 Voice ID 컬럼에 "
            "함께 적습니다. 이미 등록된 행의 Voice ID가 요청값과 다르면 ManualRequiredError로 "
            "멈춥니다."
        ),
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    speakers = tuple(dict.fromkeys(args.speaker)) if args.speaker else tuple(PERSONAS)
    try:
        records = NotionRecords()
        if args.check:
            results = check_personas(records, speakers)
            ok = True
            for item in results:
                ref = f"{item.speaker_id}@{item.version}"
                if item.notion_page_id is None:
                    ok = False
                    print(f"[누락] {ref}: Notion Personas 행이 없습니다.")
                elif not item.hash_matches:
                    ok = False
                    print(
                        f"[불일치] {ref}: page_id={item.notion_page_id} "
                        "Content Hash가 로컬 지침과 다릅니다."
                    )
                else:
                    print(
                        f"[확인] {ref}: page_id={item.notion_page_id} "
                        f"drive_file_id={item.drive_file_id}"
                    )
            return 0 if ok else 1

        migrate.run()
        voice_ids = env_voice_ids(speakers) if args.include_voice_ids else {}
        targets = resolve_persona_targets(speakers, personas_folder_id=args.folder_id)
        registered = register_personas(
            DriveFiles(),
            records,
            targets,
            speakers=speakers,
            voice_ids=voice_ids,
        )
        for saved in registered:
            print(
                f"[등록] {saved.speaker_id}@{saved.version}: "
                f"page_id={saved.notion_page_id} drive_file_id={saved.file_id}"
            )
        return 0
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    raise SystemExit(main())
