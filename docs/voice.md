# 음성 합성

고른 콘티의 대사를 ElevenLabs로 읽어 장면별 소리 파일과 시각을 만듭니다. 그래프의 `M01`이고 코드는 [`voice_node.py`](../src/reelforge/voice_node.py)와 [`elevenlabs.py`](../src/adapters/elevenlabs.py)에 있습니다. 실제 실행에는 아직 연결하지 않았습니다.

## 설정

| 이름 | 뜻 |
|---|---|
| `TTS_API_KEY` | ElevenLabs API 키. 서버 주소는 키가 다른 곳으로 가지 않도록 코드에 고정했습니다 |
| `TTS_MODEL_ID` | 모델 ID. 한국어를 지원해야 합니다 |

`VoiceNode`의 `voices`에 화자 ID마다 쓸 음성 ID를 넣습니다. `.env.example`의 `TTS_VOICE_ID_A`~`C`, `MS`가 어느 화자인지는 아직 정하지 않아 코드에서 읽지 않습니다. 정하지 않은 화자면 한 번도 부르지 않고 멈춥니다.

## 결과
`{folder}/{run_id}/voice-vNNN/`에 저장합니다. 번호는 1부터이고 영상을 다시 만들 때마다 올라갑니다.

- State의 `audio_refs`: 장면 순서의 소리 파일 경로(`001.wav`, `002.wav`, …). 24kHz 16비트 모노 WAV입니다.
- State의 `timings_ref`: 시간표 `timings.json`의 경로. 모든 장면을 만든 뒤에만 씁니다.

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
      "start": 0.0,
      "end": 2.5,
      "words": [{ "text": "컨테이너를", "start": 0.0, "end": 0.6 }]
    }
  ]
}
```

- 시각은 초이고, 소리 파일을 순서대로 빈틈없이 이었을 때의 위치입니다. 장면 사이에 쉬는 시간을 넣으면 렌더링하는 쪽에서 그만큼 밀어야 합니다.
- `words`는 대사를 띄어쓰기로 나눈 것이라 음성 자막에 씁니다. 콘티의 `subtitle`(강조 문구)과 다릅니다.

## 멈추는 경우

| 예외 | 언제 |
|---|---|
| `RetryableError` | 연결 실패, 시간 초과, 429, 5xx, 소리나 시각이 올바르지 않은 응답. 이어서 실행하면 됩니다 |
| `FatalError` | 그 밖의 거절(키, 권한, 남은 사용량, 음성 ID), 음성을 정하지 않은 화자 |
| `ManualRequiredError` | 콘티의 `release`가 `CLEAR`가 아님, 보낼 수 없는 자료, 읽을 대사가 없는 장면, 고른 콘티와 저장한 콘티가 다름 |

한 장면이라도 실패하면 다음 단계로 넘기지 않습니다. 이어서 실행하면 대사, 음성, 모델이 같고 소리 파일이 그대로인 장면은 다시 부르지 않습니다.

## 비용과 보관
- 글자 수만큼 비용이 듭니다. 응답을 받지 못해 다시 부르면 같은 대사에 두 번 청구될 수 있습니다. 중복 청구를 막는 방법은 공식 문서에서 찾지 못했습니다.
- 대사는 ElevenLabs에 기록이 남습니다. 남기지 않는 설정은 기업 요금제에서만 쓸 수 있습니다([API 문서](https://elevenlabs.io/docs/api-reference/text-to-speech/convert-with-timestamps)).
- 소리 파일을 지우는 코드는 없습니다.

## 미확인
실제 ElevenLabs를 부르지 않았습니다. 실제 응답의 시각이 음성 길이를 얼마나 벗어나는지, 한국어 발음과 말하는 속도, 숫자와 영어를 읽는 방식, 요금제에서 `pcm_24000`을 쓸 수 있는지를 확인해야 합니다.
