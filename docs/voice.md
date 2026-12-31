# 음성 합성

선정된 콘티의 대사를 ElevenLabs로 합성해 [장면별 음성 파일과 시간표](#결과)를 만듭니다. 재시도하기 전에 [중단 원인](#멈추는-경우)과 [비용 및 보관 기준](#비용과-보관)을 확인하세요. 그래프의 `M01`이고 코드는 [`voice_node.py`](../src/reelforge/voice_node.py)와 [`elevenlabs.py`](../src/adapters/elevenlabs.py)에 있습니다. 실제 실행에는 아직 연결하지 않았습니다.

## 설정

| 이름 | 뜻 |
|---|---|
| `TTS_API_KEY` | ElevenLabs API 키. 서버 주소는 키가 다른 곳으로 가지 않도록 코드에 고정했습니다 |
| `TTS_MODEL_ID` | 모델 ID. 한국어를 지원해야 합니다 |

`VoiceNode`의 `voices`에는 `elevenlabs.speaker_voices()`의 결과를 넣습니다. 화자마다 아래 설정에서 음성 ID를 읽고, 하나라도 비었거나 영문과 숫자가 아닌 글자가 있으면 그 설정 이름을 알려 주고 멈춥니다. 음성을 정하지 않은 화자면 한 번도 부르지 않습니다.

| 이름 | 화자 ID | 페르소나 |
|---|---|---|
| `TTS_VOICE_ID_A` | `suseong` | 수성 |
| `TTS_VOICE_ID_B` | `ieum` | 이음 |
| `TTS_VOICE_ID_C` | `doldori` | 돌돌이 |
| `TTS_VOICE_ID_MS` | `master` | 마스터 |

## 결과
`{folder}/{run_id}/voice-vNNN/`에 저장합니다. 번호는 1부터이고 영상을 다시 만들 때마다 올라갑니다. `run_id`는 소문자 영문, 숫자, `_`, `-`만 받습니다. 대소문자만 다른 실행이 Windows와 macOS에서 같은 폴더를 쓰지 않게 하기 위해서입니다.

- State의 `audio_refs`: 장면 순서의 소리 파일 경로(`001.wav`, `002.wav`, …). 24kHz 16비트 모노 WAV입니다.
- State의 `timings_ref`: 시간표 `timings.json`의 경로. 모든 장면을 만든 뒤에만 씁니다.
- State의 `timings_sha256`: `timings.json`의 SHA-256입니다.

```json
{
  "candidate_id": "run-1-ieum",
  "version": 1,
  "content_sha256": "…",
  "duration": 2.5,
  "scenes": [
    {
      "scene_id": "s1",
      "audio": "001.wav",
      "audio_sha256": "…",
      "start": 0.0,
      "end": 2.5,
      "words": [{ "text": "컨테이너를", "start": 0.0, "end": 0.6 }]
    }
  ]
}
```

- 시각은 초이고, 소리 파일을 순서대로 빈틈없이 이었을 때의 위치입니다. 장면 사이에 쉬는 시간을 넣으면 렌더링하는 쪽에서 그만큼 밀어야 합니다.
- `words`는 대사를 띄어쓰기로 나눈 것이라 음성 자막에 씁니다. 콘티의 `subtitle`(강조 문구)과 다릅니다.
- M03은 렌더링 직전에 `timings.json`의 해시가 `timings_sha256`과 같은지, 장면마다 소리 파일의 해시가 `audio_sha256`과 같은지 확인합니다. 하나라도 다르면 만든 뒤에 파일이 바뀐 것이므로 쓰지 않습니다. M03은 아직 구현하지 않았습니다.

## 멈추는 경우

| 예외 | 언제 |
|---|---|
| `RetryableError` | 연결 실패, 시간 초과, 429, 5xx, 소리나 시각이 올바르지 않은 응답. 이어서 실행하면 됩니다 |
| `FatalError` | 그 밖의 거절(키, 권한, 남은 사용량, 음성 ID), 음성을 정하지 않은 화자, 폴더 이름으로 쓸 수 없는 `run_id` |
| `ManualRequiredError` | 콘티의 `release`가 `CLEAR`가 아님, 보낼 수 없는 자료, 제작 조건이 더는 맞지 않음, 읽을 대사가 없는 장면, 고른 콘티와 저장한 콘티가 다름 |

한 장면이라도 실패하면 다음 단계로 넘기지 않습니다. 장면을 처음 저장하기 전(`_save`)에도 WAV 실제 프레임 길이와 `duration`의 차이가 `0.001`초 미만인지, 단어와 시각(`words_match`)이 맞는지 이어서 읽을 때(`_read`)와 같은 기준으로 확인하며, 맞지 않으면 파일을 남기지 않고 `RetryableError`로 멈춥니다. 이어서 실행하면 대사, 음성, 모델이 같고 소리 파일이 그대로인 장면은 다시 부르지 않습니다. 기록한 길이가 소리 파일과 다르거나 단어와 시각이 맞지 않는 장면은 다시 만듭니다.

이어서 실행하면 그래프의 `CHECK`를 거치지 않으므로 M01이 제작 조건을 직접 다시 봅니다. `build_graph`에 넣는 `can_produce`와 `reevaluated`를 그대로 받아, 음성을 모두 만들어 둔 경우에도 시작할 때와 결과를 돌려주기 직전에 부릅니다. 새로 만들 장면은 전송 확인을 마치고 ElevenLabs를 부르기 직전에도 봅니다. 공유가 금지됐거나 고른 뒤 다시 평가했으면 더 부르지 않고 결과도 넘기지 않습니다. 이미 만든 장면은 남겨 두고, 조건이 다시 맞으면 남은 장면만 만듭니다. `redo_video`로 영상만 다시 만들 때는 `CHECK`와 같이 재평가를 보지 않습니다.

글자나 숫자가 있는 단어는 길이가 0보다 크고 앞 단어보다 늦게 시작해 늦게 끝나야 합니다. 문장부호만 있는 단어와 글자 하나는 길이가 0이어도 받습니다.

마지막 시각은 소리보다 0.1초까지 길어도 받고, 넘친 시각은 소리가 끝나는 때로 맞춥니다. 실제로 받은 MP3 16개와 `pcm_24000` 5개(5.4~10.5초)가 모두 0.08초 길었습니다. PCM 5개는 끝에 0.12초 이상 무음이 있어 끝 음절이 잘리지 않았습니다. 더 길면 소리가 잘린 것으로 보고 받지 않습니다. 마지막 단어가 통째로 소리 밖에 있으면 받지 않습니다.

## 비용과 보관
- 글자 수에 따라 비용이 듭니다. 339자를 보낸 시험에서 응답의 `character-cost` 합계는 136이었습니다. 응답을 받지 못해 다시 부르면 같은 대사에 두 번 청구될 수 있습니다. 중복 청구를 막는 방법은 공식 문서에서 찾지 못했습니다.
- 대사는 ElevenLabs에 기록이 남습니다. 남기지 않는 설정은 기업 요금제에서만 쓸 수 있습니다([API 문서](https://elevenlabs.io/docs/api-reference/text-to-speech/convert-with-timestamps)).
- 소리 파일을 지우는 코드는 없습니다.

## 로컬 측정

- `adapters.elevenlabs`의 `voice-tts-post`는 앱이 POST를 시도할 때마다 한 건 남습니다. `duration_ms`는 단조 시계로 잰 HTTP 호출 시간입니다. `outcome`은 `ok`, `transport_error`, `rate_limit`, `server_error`, `http_rejected`, `invalid_response`, `unexpected_error` 중 하나입니다. 잘못된 설정이나 전송 사전 검사로 POST 전에 멈추면 기록이 생기지 않습니다.
- `reelforge.voice_node`의 `voice-reuse`는 저장한 음성과 시간표를 검증하고 현재 결과에 쓴 장면마다 한 건 남습니다. 가짜 HTTP로 8장면 중 4개를 저장한 뒤 새 실행기에서 재개하면 POST 4건과 재사용 4건을 확인할 수 있습니다. 8장면을 처음부터 만들면 POST 8건입니다.
- 두 이벤트는 해당 로거에서 `INFO`가 활성화됐을 때 표준 오류(`stderr`)로 출력합니다. 파일 로그 핸들러의 오류 진단에서 처리 중인 예외가 노출될 수 있어 측정값은 고정된 형식으로 직접 출력합니다. 이벤트에는 대사, 음성, 경로, 식별자, 예외 원문이 들어가지 않습니다. 출력에 실패해도 기존 합성 결과와 재시도 판단이 유지됩니다. 요청 시도 수와 ElevenLabs의 처리·청구 건수는 다를 수 있습니다. Langfuse 연동과 실제 수신 확인은 승인 후 진행합니다.

한 곳에서 두 이벤트를 받으려면 호출부에서 같은 로컬 콜백을 넘깁니다. 아래의 `voice_node`는 기존에 설정한 `VoiceNode`입니다.

```python
from dataclasses import replace

from adapters.elevenlabs import ElevenLabs

events: list[tuple[str, str, float | None]] = []


def collect(stage: str, outcome: str, duration_ms: float | None) -> None:
    events.append((stage, outcome, duration_ms))


voice_node = replace(
    voice_node,
    speech=ElevenLabs(media_observer=collect),
    media_observer=collect,
)
```

`media_observer`를 지정하면 `INFO` 설정과 관계없이 이벤트를 받습니다. POST는 기존 측정과 같은 호출 시간을 밀리초로 전달하고, 재사용은 `("voice-reuse", "ok", None)`을 전달합니다. 콜백에서 예외가 발생해도 합성 결과와 재시도 판단은 유지되며 콜백 예외는 출력하지 않습니다.

## 미확인
실제 응답은 38~79자 대사 5개로만 확인했습니다. 지금 요금제에서 `pcm_24000`을 받을 수 있었고, 영어 단어 안에 길이가 0인 글자가 있었지만 길이가 0인 단어는 없었습니다. 아래는 아직 확인하지 않았습니다.

- 짧은 대사와 문장부호 없이 끝나는 대사에서도 시각이 0.08초만 긴지
- 한국어 발음과 말하는 속도, 숫자와 영어를 읽는 방식. 사람이 들어 봐야 합니다
