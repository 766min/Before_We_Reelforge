# 영상 만들기

콘티 하나와 장면별 음성 파일을 받아 세로 영상(MP4)을 만듭니다. 3D 화면과 자막은 [Remotion](https://www.remotion.dev/)이 그리고, 소리는 ffmpeg가 합칩니다. 시험 음성으로 [Docker 렌더링 검사](#화면을-고칠-때)를 할 때는 외부 서비스 키가 필요 없습니다. 제작 그래프에서는 M01에 ElevenLabs, M03에 Buffer 설정이 필요합니다.

[`video_nodes`](../src/reelforge/video_node.py)는 [음성 생성](voice.md)부터 검수 직전까지 세 노드를 묶습니다. 서버에서 전체 제작 그래프를 시작하는 기능은 아직 없습니다.

## 공통 스키마 검토

[`contracts/video.py`](../src/reelforge/contracts/video.py)에서 각 노드가 반환할 값을 검사합니다. 아래 항목은 해당 단계가 성공하면 모두 전달합니다. 경로는 서버 로컬 파일을 가리키며 빈 문자열은 허용하지 않습니다.

| 단계 | 다음 단계에 넘기는 값 | 검증 기준 |
|---|---|---|
| M01 → M02·M03 | `audio_refs`, `timings_ref`, `timings_sha256` | 장면 순서대로 WAV 경로 1개 이상, 음성 시간표 JSON 경로, 파일의 SHA-256 |
| M02 → M03·H02 | `visual_refs`, `caption` | 영상 시간표 JSON 경로가 정확히 하나인 목록, 공백만으로 구성되지 않은 게시 문구 |
| M03 → H02 | `video_id`, `video_version`, `preview_ref`, `preview_sha256`, `qc`, `channel_id`, `publish_at` | 공백 없는 ID, 1 이상의 정수, MP4 경로, 파일의 SHA-256, 참, 공백 없는 채널 ID, 빈 문자열 |

두 해시는 소문자 16진수 64자입니다. 규격 검사 실패 시 M03은 결과를 반환하지 않고 H02로 넘어가지 않습니다. 재제작 시 같은 영상 ID로 판본을 올리고 게시 시각을 다시 비웁니다.

M03은 검수 전에 [add_video](../src/adapters/videos.py)로 실행 ID, 영상 ID와 판본, 선택한 콘티 ID와 판본, 영상 해시를 DB에 저장합니다. 저장에 실패하면 H02로 넘어가지 않습니다. 재개하거나 [검수 답변을 기록](../src/reelforge/runs.py)할 때 같은 판본에 같은 값을 다시 쓰면 기존 기록을 유지합니다. 값이 다르면 오류로 중단합니다.

커밋 응답이 끊겨 저장 여부가 불분명하면 M03은 DB를 다시 읽습니다. 저장한 영상 기록이 요청과 같고 현재 MP4의 SHA-256도 일치할 때만 검수로 넘깁니다. 기록을 확인할 수 없거나 파일이 바뀌면 수동 확인이 필요합니다. 커밋 전에 취소된 일시 오류는 실행기의 `proceed`로 M03부터 재개할 수 있습니다.

H02에서 미래 게시 시각을 정하면 [PublicationRequest](../src/reelforge/contracts/publication.py)의 `video_sha256`에 `preview_sha256`을 넣습니다. Drive 저장 뒤 만드는 `VideoRef`의 `version`과 `sha256`은 각각 `video_version`과 `preview_sha256`입니다. `candidate_id`와 `candidate_version`은 선정 결과의 `candidate_id`와 `revision`에서 가져옵니다. 검수 전에는 Drive ID가 필요 없습니다.

```python
from reelforge.video_node import video_nodes

nodes.update(video_nodes(voice, load_til=load_til))
```

`voice`는 설정한 `VoiceNode`, `load_til`은 콘티 생성에 쓰는 정제본 조회 함수입니다. 위 노드 목록을 `build_graph`에 전달합니다.

### 게시 채널 확인

- [Buffer 어댑터](../src/adapters/buffer.py)는 `BUFFER_API_KEY`로 조회합니다. M03은 렌더링 전후에 `get_channel` 응답의 `id`, `organizationId`를 각각 `BUFFER_CHANNEL_ID`, `BUFFER_ORGANIZATION_ID`와 대조합니다. 두 값이 모두 일치하고 Instagram 비즈니스 계정이 연결돼 있으며 잠기지 않아야 합니다. 게시물 목록도 읽을 수 있어야 합니다.
- 조회 실패나 필수값 누락 시 H02로 넘기지 않습니다. 렌더링 도중 채널이 바뀌면 사람이 확인해야 합니다. M03에서 외부 게시물을 만들지는 않습니다.
- B01에서 쓰는 `BufferPublisher.schedule`은 영상 업로드 전과 예약 요청 직전에 승인한 채널을 다시 조회합니다. 설정과 승인 대상이 다르면 새 채널로 자동 전환하지 않습니다. 대상을 변경하려면 새 승인이 필요합니다. 업로드 후 확인이 실패하면 Buffer에 영상 자산이 남을 수 있지만 예약 요청은 보내지 않습니다.
- 실제 Buffer의 읽기 전용 조회에서 두 ID 필드와 설정값 일치를 확인했습니다. [모의 서버 시험](../tests/adapters/test_service_adapters.py)에서는 승인 후 채널 잠금·연결 해제·대상 변경, 업로드 후 상태 변경 시 예약 요청이 0회인지 확인합니다. 실제 계정으로 업로드하거나 예약하지 않았습니다.

### 검증 범위와 남은 결정

`uv run pytest -q tests/test_voice_node.py tests/test_video_node.py tests/adapters/test_video.py tests/adapters/test_buffer.py tests/test_graph.py tests/contracts tests/test_text_encoding.py`로 노드 반환값과 재개, 검수, 게시 요청을 다시 확인할 수 있습니다. 실행을 재개할 때 M03은 음성·시간표 필수값을 다시 검사합니다. 값이 없거나 형식이 다르면 렌더링 전에 중단합니다.

이 브랜치로 만든 Docker 이미지에서 [검사 스크립트](../scripts/check_video.py)를 네트워크 없이 실행했습니다. 네 배경 모두 MP4 규격 검사를 통과했고 화면을 넘는 콘티는 거부했습니다.

- [영상 노드 테스트](../tests/test_video_node.py)는 모의 음성·렌더러·채널로 M01부터 H02, 재제작, 승인 해시와 게시 요청의 일치를 확인합니다. [파일럿 시험](../tests/pilot/test_offline_pilot.py)은 채널을 다시 확인하는 예약부터 게시 기록과 재개까지 모의 응답으로 확인합니다. [Buffer 테스트](../tests/adapters/test_buffer.py)는 로컬 모의 서버에서 채널 검사를 실행합니다. 아래 Docker 검사는 시험음으로 MP4를 만들며 실제 발음이나 게시를 확인하지 않습니다.
- [PR #167 리뷰](https://github.com/766min/Before_We_Reelforge/pull/167)에서 확인한 영상 확정과 해시 기록 순서를 유지합니다. 여러 프로세스가 동시에 기록하는 상황과 긴 렌더링 중 DB 잠금은 운영 환경에서 검증하지 않았습니다.
- 현재 시간표는 `visual_refs`의 유일한 항목입니다. [State 설계 표](architecture/state-design.md)와 달리 `caption`은 M02에서 채우고 M03은 그대로 유지합니다. 별도 시간표 필드 도입과 실행 기록에 저장한 해시를 이용한 독립 대조는 구현하지 않았습니다. 영상 길이·용량·렌더 비용 상한은 팀 결정이 남아 있습니다.

| 노드 | 부르는 함수 | 하는 일 |
|---|---|---|
| `M02` (`TimelineNode`) | `make_timeline` | 콘티와 음성 시간표로 장면 길이와 자막이 나올 때를 정함 |
| `M03` (`RenderNode`) | `make_video` | 그 시간표와 음성 파일로 영상을 만들고 규격을 확인함 |

## 그래프에서

| 노드 | State에 남기는 값 |
|---|---|
| `M02` | `visual_refs`: 영상 시간표 파일의 경로 하나. `caption`: 콘티의 `caption` 그대로 |
| `M03` | `video_id`, `video_version`, `preview_ref`(영상 경로), `preview_sha256`, `qc`, `channel_id`, `publish_at` |

- **영상 시간표:** 대사가 들어 있어 State에 넣지 않고, 음성과 같은 폴더에 `timeline-<내용의 해시>.json`으로 둡니다. `M03`은 내용이 이름의 해시와 다르면 멈춥니다. `timings.json`도 `timings_sha256`과 다시 비교합니다. 시간표에 적힌 콘티 ID, 버전, `timings_sha256`이 지금 고른 콘티와 다르면 그리지 않습니다.
- **제작 조건:** 두 노드 모두 시작할 때 다시 확인합니다. 멈췄다 이어 가면 `CHECK`를 거치지 않기 때문입니다. `M03`은 영상을 그린 뒤에도 한 번 더 확인합니다. 조건이 맞지 않으면 `ManualRequiredError`로 멈춥니다.
- **버전:** `video_retry` + 1입니다. `M01`의 음성 폴더 번호와 같습니다. `video_id`는 한 실행에서 `{run_id}-video` 하나이고, 다시 만들면 버전만 올라갑니다.
- **`qc`:** `make_video`가 규격이 맞는 영상만 돌려주므로 언제나 참입니다. 규격이 틀리면 노드가 오류로 멈춥니다.
- **`publish_at`:** 빈 값입니다. 게시 시각은 [승인하는 사람이 정하기로](schema.md#게시-요청과-승인) 했고, `H02`는 시각을 받아야 승인합니다.
- **`channel_id`:** M03에서 확인한 `BUFFER_CHANNEL_ID`를 전달합니다.
- **`M03`이 도는 동안:** 47초 영상이면 10분이 넘게 걸리고, 그동안 이 실행의 DB 잠금을 계속 잡습니다.

## 함수만 쓰는 법

```python
from pathlib import Path

from adapters.video import choose_background, make_timeline, make_video

voice = Path("videos/run-1/voice-v001")  # M01이 만든 폴더
timeline = make_timeline(
    storyboard,  # 저장한 콘티 원문 그대로
    (voice / "timings.json").read_bytes(),
    timings_sha256,  # M01이 State로 넘긴 해시
    choose_background(til.question),  # 배경 이름을 직접 적어도 된다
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
- `timings.json`에서 `candidate_id`, `version`, `content_sha256`, 장면마다 `scene_id`, `audio_sha256`, `start`, `end`, `words`를 씁니다. 다른 콘티의 시간표이거나, 단어가 대사와 다르거나, 시각이 장면을 벗어나면 멈춥니다.
- `timings.json`과 음성 파일은 해시를 확인하고 씁니다. 만든 뒤에 바뀌었거나 음성의 순서가 다르면 멈춥니다.
- `run_id`는 `M01`과 같은 폴더를 쓰므로 영어 소문자, 숫자, `_`, `-`만 됩니다.
- `timeline`에는 대사가 들어 있습니다.
- 같은 시간표와 음성으로 다시 부르면 새로 만들지 않고 이미 만든 영상을 확인해 돌려줍니다. 같은 버전에 다른 콘티나 음성을 넣으면 `FatalError`로 멈춥니다. 다시 만들 때는 `version`을 올립니다. 화면 코드만 고친 것은 알아채지 못하므로 이때도 `version`을 올려야 새로 만듭니다.
- 완성된 파일만 `video-vNNN.mp4`라는 이름을 갖습니다. 중간에 실패하면 이 이름의 파일이 생기지 않습니다.
- 완성된 영상을 둔 쪽이 그 해시를 옆의 `video-vNNN.sha256`에 적습니다. 동시에 만들면 먼저 끝난 영상과 기록만 남습니다. 다시 부를 때 영상이 이 해시와 다르거나 기록이 없으면 `ManualRequiredError`로 멈춥니다. 영상을 두고 해시를 적기 직전에 꺼진 때도 그렇습니다. 영상과 이 파일을 함께 바꾸면 알아채지 못합니다.
- 이미 만든 영상을 검사하다가 `ffprobe`가 실패하거나 시간이 지나면 `RetryableError`입니다. 영상은 그대로 두니 다시 부르면 검사부터 합니다.
- 승인 전 영상이라 두 파일은 본인만 읽을 수 있습니다(0600). Windows에서는 폴더의 권한을 따릅니다.
- 도중에 프로그램이 강제로 꺼지면 `videos/{run_id}/.making-`으로 시작하는 폴더가 남을 수 있습니다. 자동으로 지우지 않습니다.

| 오류 | 뜻 |
|---|---|
| `RetryableError` | 화면 그리기, 소리 합치기, 검사가 실패했거나 시간이 지났습니다. 다시 부를 수 있습니다. |
| `FatalError` | 콘티가 저장할 때와 다르거나, 음성이나 시간표가 없거나 만든 뒤에 바뀌었거나, 없는 배경을 골랐거나, 글이 길어 화면에 안 들어가거나, 흐름도나 비교를 읽을 시간이 장면에 모자라거나, 같은 버전의 다른 영상이 있습니다. 다시 불러도 같습니다. |
| `ManualRequiredError` | 만들어 둔 영상이 그 뒤에 바뀌었을 수 있습니다. 사람이 확인하고, 새로 만들려면 영상 버전을 올립니다. |

오류에는 콘티 내용을 적지 않습니다. Remotion과 ffmpeg에는 `.env`의 키를 넘기지 않습니다.

## 화면

3D로 그린 펠트 인형이 장소에 서서 말하고, 콘티의 내용은 그 위에 글로 나옵니다. 자막이 보이는 동안 입과 팔이 움직이고, 강조할 내용이 나오면 몸이 살짝 뜁니다. 입 모양을 소리에 맞춘 것은 아닙니다.

| 화자 | 캐릭터 |
|---|---|
| `doldori` | 머리에 바나나를 얹은 원숭이 |
| `ieum` | 볼이 통통한 오리 |
| `suseong` | 막대사탕을 문 펭귄 |

다른 화자는 캐릭터가 없어 배경과 글만 나옵니다. 마스터 콘티도 그렇습니다.

배경은 `choose_background`가 TIL의 질문에 든 낱말로 고릅니다. 위에 있는 것부터 보고, 맞는 낱말이 없으면 `room`입니다. AI는 부르지 않습니다. 낱말 목록은 [`video.py`](../src/adapters/video.py)의 `_TOPICS`에 있습니다.

| 배경 | 모습 | 고르는 때 |
|---|---|---|
| `warehouse` | 셔터와 선반, 상자가 있는 창고 | 도커, 볼륨, DB, 저장, 백업 |
| `office` | 모니터와 스탠드가 켜진 밤의 사무실 | 에러, 테스트, 배포, Git, 서버, 코드 |
| `room` | 책상과 침대가 있는 해 질 녘의 방 | 그 밖의 모든 질문 |
| `cafe` | 창가에 화분과 컵이 있는 카페 | 자동으로 고르지 않음. 이름을 직접 적을 때만 |

| 콘티의 칸 | 화면 |
|---|---|
| `subtitle` | 첫 장면이 시작할 때와 `title_card`에서 크게 나옴. 다른 장면에서는 쓰지 않음 |
| `visual`의 `flow` | 단계가 하나씩 나옴. 문장이나 쉼표로 말이 끊긴 곳에서 다음 단계로 바뀜. `이름: 결과`로 쓰면 결과가 더 크게 뒤따름. `highlight_steps`는 강조색 |
| `visual`의 `comparison` | `difference`를 위에 쓰고 양쪽을 나란히 둠. `highlight`는 강조색 |
| `visual`의 `code` | 반투명한 어두운 창에 줄 번호와 코드. 색은 `language`에 맞춘 VS Code의 Dark+이고, 장면 중간부터 `highlight_lines`가 밝아짐. 코드를 실행하지는 않음 |
| `narration` | 아래쪽 자막. 문장과 쉼표에서 끊고 한 번에 15자까지 보여 줌. 인스타그램 버튼에 가리지 않게 맨 아래는 비워 둠 |

화면은 자막이 바뀔 때만 컷을 나눕니다. 묻거나 쉼표로 말을 끌거나 강조할 내용이 나오면 얼굴을 크게 보고, 그렇지 않으면 정면과 옆에서 번갈아 봅니다. 한 컷은 1.3초보다 짧게 만들지 않습니다. 그보다 짧은 장면은 예외입니다.

코드 색은 bash, Docker, HTTP, Java, JavaScript, JSON, Python, SQL, TypeScript, YAML만 입힙니다. 다른 언어는 색 없이 나옵니다. 언어를 더하려면 [`Code.tsx`](../remotion/src/Code.tsx)의 목록에 추가합니다.

`screen`은 쓰지 않습니다. 글이 길면 65%까지 줄이고, 그래도 안 들어가면 잘린 영상을 만들지 않고 멈춥니다.

12월 27일에 도커 이미지에서 확인한 한계입니다. 정한 기준이 아니라 지금 화면에서 잰 값입니다. 코드가 길면 창이 화자의 얼굴을 가립니다.

| 화면 | 들어감 | 멈춤 |
|---|---|---|
| 코드 (한 줄 30자까지) | 14줄 | 15줄 |

흐름도는 단계를 하나씩 보여 주므로 단계 수 때문에 넘치지 않습니다. 흐름도의 단계와 결과, 비교의 양쪽 결과는 다 떠오른 뒤 0.5초 이상 보입니다. 떠오르는 시간까지 한 단계에 23장(0.77초)이 필요합니다. 말에 맞추면 이보다 짧은 단계가 생길 때는 장면 시간을 똑같이 나누고, 그래도 모자라면 `make_timeline`이 멈춥니다. 이때는 콘티를 고쳐야 합니다. 0.5초는 임시로 정한 값입니다.

## 확인한 것과 못 한 것

아래 표는 [#167](https://github.com/766min/Before_We_Reelforge/pull/167) 병합 당시의 시험 기록입니다. 이후 추가한 Buffer 채널 조회까지 포함한 실제 운영 시험은 아직 하지 않았습니다.

| 항목 | 결과 |
|---|---|
| [예시 콘티](storyboard/파일럿_콘티_입출력예시.md) 5장면으로 영상 만들기 | 됨. 도커에서 인터넷을 끊고 47.3초 영상을 만들었습니다. 다른 세 배경은 한 장면짜리 영상과 여러 순간의 그림으로 확인했습니다. |
| 걸리는 시간과 크기 | CPU 4개로 11분 22초였습니다(12월 27일, 창고 배경). 그 뒤 코드 창을 바꿔 코드가 나오는 화면만 3%쯤 느려졌습니다. 지금 파일은 40MB입니다. 메모리는 가장 많을 때 2.5GB를 썼습니다. |
| 기다리는 시간 | 180초에 한 장마다 1초를 더한 만큼만 기다립니다. 47.3초 영상이면 약 27분입니다. CPU가 4개보다 적으면 넘을 수 있으니 서버를 정하면 다시 재야 합니다. |
| 한글, 이모지 | 네모로 깨지지 않습니다. |
| 장면과 음성의 시작 | 맞습니다. |
| 자막과 말 | 문장이 끝난 뒤에 나오는 자막 23개를 음성 파일에서 소리가 다시 나는 때와 비교하니 최대 0.13초, 평균 0.05초 차이였습니다(12월 26일에 만든 음성 세 벌, 16장면). 문장 중간에서 바뀌는 자막은 쉬는 틈이 없어 이렇게 재지 못했습니다. ElevenLabs가 알려 준 단어 시각을 그대로 따릅니다. 15자가 넘는 단어를 나눌 때만 뒤쪽 시각을 글자 수로 짐작합니다. |
| `M01`부터 `H02`까지 | 길이 검사 도입 전에는 도커에서 실제 그래프에 세 노드를 넣고 가짜 음성(1.5초)으로 영상을 만들어 `H02`의 확인 요청까지 갔습니다. 콘티, TIL, 제작 조건은 시험용입니다. 진짜 음성이나 47초 길이로 세 노드를 이어서 돌려 보지는 않았습니다. |
| ElevenLabs 음성 | 됨. 12월 26일에 돌돌이 목소리로 만든 MP3를 `M01`과 같은 24kHz WAV로 바꿔 확인했습니다. `TTS_VOICE_ID_MS` 목소리와 손으로 쓴 마스터 시험 콘티는 3D로 바꾸기 전 화면에서 영상까지 만들었고, 지금 화면에서는 자막 31개가 나오는 때마다 글이 모두 들어가는 것만 그림으로 확인했습니다. 나머지 두 화자의 목소리는 확인하지 않았습니다. |
| 인스타그램 게시 | 확인하지 않았습니다. |

## 아직 정하지 않은 것
- **영상 규격(BEF-5):** 지금은 임시로 1080×1920, 초당 30장, H.264, AAC를 씁니다. 이 값과 다르면 영상을 넘기지 않습니다.
- **제작 길이 제안(팀 확정 전):** 이 브랜치의 M03은 장면 전환을 포함해 45~90초(1,350~2,700프레임, 양 끝 포함)인 시간표만 렌더링하거나 재사용합니다. 완성 파일과 재개한 파일 모두 시간표와 프레임 수가 일치해야 검수로 넘어갑니다. CI에서 `make_video`를 직접 부르는 짧은 렌더링 시험에는 이 길이 제한을 적용하지 않습니다.
- **`visual_refs`:** [State 설계](architecture/state-design.md)는 화면 파일과 `timeline`을 따로 적었지만, 따로 만드는 그림 파일이 없고 State에 `timeline` 칸도 없어 지금은 여기에 영상 시간표의 경로를 넣습니다. 이대로 쓸지, 이름이 맞는 칸을 새로 만들지 서인님과 정해야 합니다.
- **배경을 고르는 낱말:** 지금 목록은 임시로 정했습니다. 실제 TIL이 쌓이면 맞는 배경이 나오는지 보고 고쳐야 합니다.
- **캐릭터:** 이음과 수성은 슬랙에 그림을 공유했고, 서인님과 성수님이 확정해 주시지는 않았습니다. 마스터에게 캐릭터를 줄지도 정하지 않았습니다.
- **`subtitle`:** [템플릿](storyboard/파일럿_콘티_템플릿.md)은 장면마다 화면에 크게 띄울 문구로 설명하는데, 지금 화면은 첫 장면과 `title_card`에서만 씁니다. 글이 겹쳐 많아 보여서 뺐습니다. 모든 장면에 띄울지 정해야 합니다.
- **설명하는 물건:** 상자나 창고처럼 내용을 보여 주는 물건은 나오지 않습니다. 콘티에 어떤 물건이 언제 나오는지 적는 칸이 없기 때문입니다.

## 화면을 고칠 때
화면은 [`remotion/src`](../remotion/src)에 있습니다. Node.js가 필요합니다. 배경은 `Cafe.tsx`, `Office.tsx`처럼 한 파일에 하나씩, 캐릭터는 `cast.ts`에 있습니다. 배경을 새로 만들면 `Stage.tsx`, `props.ts`, `theme.ts`와 [`src/adapters/video.py`](../src/adapters/video.py)의 `BACKGROUNDS`에 이름을 더합니다.

```bash
cd remotion
npm ci
npm run studio  # 브라우저에서 미리보기
npm test        # 모든 단계와 결과를 읽을 시간이 있는지 확인
npm run build   # 고친 화면을 영상에 쓰려면 다시 실행. 위 테스트도 함께 돈다
```

미리보기의 글꼴은 컴퓨터마다 다를 수 있습니다. 실제 모양은 도커 이미지에서 확인합니다. 아래 명령은 `room`에서는 모든 화면 종류로, 다른 배경에서는 제목 장면 하나로 영상을 만들어 규격을 확인하고, CI도 같은 것을 실행합니다.

```bash
docker build -t reelforge:test .
docker run --rm -i --network none reelforge:test python - < scripts/check_video.py
```

그리기가 실패한 이유는 콘티 내용이 섞일 수 있어 기본으로 숨깁니다. 내 컴퓨터에서 볼 때만 `DEBUG_RENDER=1`을 주고 `remotion/render.mjs`를 직접 실행합니다.

Remotion은 개인이나 3명 이하 회사면 무료입니다([가격 안내](https://www.remotion.dev/docs/license/pricing)). 회사가 아닌 팀을 어떻게 보는지는 안내에 없습니다. 버전은 4로 고정했습니다. 5부터는 자동으로 영상을 만드는 유료 사용자에게 사용량 보고가 필수가 됩니다([라이선스 안내](https://www.remotion.dev/docs/licensing)).
