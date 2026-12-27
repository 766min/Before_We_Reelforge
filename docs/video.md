# 영상 만들기

콘티 하나와 장면별 음성 파일을 받아 세로 영상(MP4)을 만듭니다. 화면과 자막은 [Remotion](https://www.remotion.dev/)이 그리고, 소리는 ffmpeg가 합칩니다. 키와 가입은 필요 없습니다.

**아직 그래프에 연결하지 않았습니다.** `M02`, `M03` 노드가 부를 함수까지만 있습니다. 음성을 만드는 `M01`은 [PR #142](https://github.com/766min/Before_We_Reelforge/pull/142)에서 검토 중이라, ElevenLabs의 돌돌이 목소리로 따로 만든 음성 파일을 넣어 시험했습니다.

| 노드 | 함수 | 하는 일 |
|---|---|---|
| `M02` | `make_timeline` | 콘티와 음성 시간표로 장면 길이와 자막이 나올 때를 정함 |
| `M03` | `make_video` | 그 시간표와 음성 파일로 영상을 만들고 규격을 확인함 |

## 쓰는 법

```python
import json
from pathlib import Path

from adapters.video import make_timeline, make_video

voice = Path("videos/run-1/voice-v001")  # M01이 만든 폴더
timeline = make_timeline(
    storyboard,  # 저장한 콘티 원문 그대로
    json.loads((voice / "timings.json").read_text(encoding="utf-8")),
)
made = make_video(
    timeline,
    [voice / "001.wav", voice / "002.wav"],  # 장면 순서대로 하나씩
    run_id="run-1",
    version=1,
)
made.path  # videos/run-1/video-v001.mp4
made.sha256
```

- 장면 길이는 음성 길이로 정합니다. 장면 사이에 0.4초를 쉽니다. `timings.json`의 시각은 음성을 빈틈없이 이은 기준이고, 장면이 시작한 시각을 빼서 쓰므로 `M01`은 쉬는 시간을 몰라도 됩니다.
- 자막은 그 자막의 첫 단어를 말할 때 나오고 다음 자막이 나올 때까지 보입니다. 장면의 첫 자막은 장면과 함께 나옵니다.
- `timings.json`에서 `candidate_id`, `version`, `content_sha256`, 장면마다 `scene_id`, `start`, `end`, `words`를 씁니다. 다른 콘티의 시간표이거나, 단어가 대사와 다르거나, 시각이 장면을 벗어나면 멈춥니다.
- `timeline`에는 대사가 들어 있습니다.
- 같은 시간표와 음성으로 다시 부르면 새로 만들지 않고 이미 만든 영상을 확인해 돌려줍니다. 같은 버전에 다른 콘티나 음성을 넣으면 `FatalError`로 멈춥니다. 다시 만들 때는 `version`을 올립니다.
- 완성된 파일만 `video-vNNN.mp4`라는 이름을 갖습니다. 중간에 실패하면 이 이름의 파일이 생기지 않습니다.
- 도중에 프로그램이 강제로 꺼지면 `videos/{run_id}/.making-`으로 시작하는 폴더가 남을 수 있습니다. 자동으로 지우지 않습니다.

| 오류 | 뜻 |
|---|---|
| `RetryableError` | 화면 그리기, 소리 합치기, 검사가 실패했거나 시간이 지났습니다. 다시 부를 수 있습니다. |
| `FatalError` | 콘티가 저장할 때와 다르거나, 음성이 없거나, 음성과 시간표가 맞지 않거나, 글이 길어 화면에 안 들어가거나, 같은 버전의 다른 영상이 있습니다. 다시 불러도 같습니다. |

오류에는 콘티 내용을 적지 않습니다. Remotion과 ffmpeg에는 `.env`의 키를 넘기지 않습니다.

## 화면

| 콘티의 칸 | 화면 |
|---|---|
| `subtitle` | 맨 위 큰 글씨. `title_card`에서는 이 글씨만 더 크게 |
| `visual`의 `flow` | 위에서 아래로 상자와 화살표가 차례로 나타남. `highlight_steps`는 빨간 상자 |
| `visual`의 `comparison` | 상자 두 개를 나란히. `남은 파일: 남음`처럼 `: ` 뒤에 결과가 있으면 결과를 크게 |
| `visual`의 `code` | 어두운 상자에 코드. `highlight_lines`는 빨간 줄. 실행하지 않음 |
| `narration` | 말풍선 자막. 한 번에 32자까지 나눠 보여 줌 |

`screen`은 쓰지 않습니다. 글이 길면 65%까지 줄이고, 그래도 안 들어가면 잘린 영상을 만들지 않고 멈춥니다.

12월 26일에 도커 이미지에서 확인한 한계입니다. 정한 기준이 아니라 지금 화면에서 잰 값입니다.

| 화면 | 들어감 | 멈춤 |
|---|---|---|
| 코드 (한 줄 30자까지) | 13줄 | 14줄 |
| 흐름도 (한 줄짜리 단계) | 6단계 | 7단계 |

## 확인한 것과 못 한 것

| 항목 | 결과 |
|---|---|
| [예시 콘티](storyboard/파일럿_콘티_입출력예시.md) 5장면으로 영상 만들기 | 됨. 도커에서 인터넷을 끊고 47.4초 영상을 약 20초 만에 만들었습니다(CPU 24개 기준). |
| 한글, 이모지 | 네모로 깨지지 않습니다. |
| 장면과 음성의 시작 | 맞습니다. |
| 자막과 말 | 문장이 끝난 뒤에 나오는 자막 23개를 음성 파일에서 소리가 다시 나는 때와 비교하니 최대 0.13초, 평균 0.05초 차이였습니다(12월 26일에 만든 음성 세 벌, 16장면). 문장 중간에서 바뀌는 자막은 쉬는 틈이 없어 이렇게 재지 못했습니다. ElevenLabs가 알려 준 단어 시각을 그대로 따릅니다. 32자가 넘는 단어를 나눌 때만 뒤쪽 시각을 글자 수로 짐작합니다. |
| `M01`과 잇기 | PR #142의 코드에 가짜 음성을 넣어 만든 `timings.json`을 `make_timeline`이 읽는 것까지 확인했습니다. 진짜 음성으로 `M01`부터 영상까지 이어 보지는 않았습니다. |
| ElevenLabs 음성 | 됨. 12월 26일에 돌돌이 목소리로 만든 MP3를 `M01`과 같은 24kHz WAV로 바꿔 확인했습니다. `TTS_VOICE_ID_MS` 목소리와 손으로 쓴 마스터 시험 콘티로도 만들어졌습니다. 나머지 두 화자의 목소리는 확인하지 않았습니다. |
| 인스타그램 게시 | 확인하지 않았습니다. |

## 아직 정하지 않은 것
- **영상 규격(BEF-5):** 지금은 임시로 1080×1920, 초당 30장, H.264, AAC를 씁니다. 이 값과 다르면 영상을 넘기지 않습니다. 길이의 상한은 없습니다.
- **`timeline`을 넘기는 방법:** 노드를 만들 때 정합니다. 대사가 들어 있어 `timings_ref`처럼 파일로 두고 경로만 State에 넣는 방법을 제안합니다.
- **`visual_refs`:** [State 설계](architecture/state-design.md)에는 `M02`가 내는 값으로 적혀 있지만, Remotion이 콘티의 값으로 바로 그려서 따로 만드는 그림 파일이 없습니다. 비워 둘지 정해야 합니다.
- **화자 그림:** 돌돌이는 임시로 그린 것이고 다른 화자는 그림이 없습니다. 그림이 없으면 말풍선만 나옵니다.
- **게시안(`caption`, `channel_id`, `publish_at`)과 `video_id`:** 이 함수는 만들지 않습니다.

## 화면을 고칠 때
화면은 [`remotion/src`](../remotion/src)에 있습니다. Node.js가 필요합니다.

```bash
cd remotion
npm ci
npm run studio  # 브라우저에서 미리보기
npm run build   # 고친 화면을 영상에 쓰려면 다시 실행
```

미리보기의 글꼴은 컴퓨터마다 다를 수 있습니다. 실제 모양은 도커 이미지에서 확인합니다. 아래 명령은 화면 종류마다 한 장면씩 만들어 규격을 확인하고, CI도 같은 것을 실행합니다.

```bash
docker build -t reelforge:test .
docker run --rm -i --network none reelforge:test python - < scripts/check_video.py
```

그리기가 실패한 이유는 콘티 내용이 섞일 수 있어 기본으로 숨깁니다. 내 컴퓨터에서 볼 때만 `DEBUG_RENDER=1`을 주고 `remotion/render.mjs`를 직접 실행합니다.

Remotion은 개인이나 3명 이하 회사면 무료입니다([가격 안내](https://www.remotion.dev/docs/license/pricing)). 회사가 아닌 팀을 어떻게 보는지는 안내에 없습니다. 버전은 4로 고정했습니다. 5부터는 자동으로 영상을 만드는 유료 사용자에게 사용량 보고가 필수가 됩니다([라이선스 안내](https://www.remotion.dev/docs/licensing)).
