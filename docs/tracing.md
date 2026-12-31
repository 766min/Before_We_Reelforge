# AI 호출 기록

기록을 켠 AI 호출은 Langfuse에서 모델, 토큰 사용량, 소요 시간을 확인할 수 있습니다. **질문과 모델 응답 본문은 보내지 않습니다.** [프롬프트 버전 관리](prompts.md)와 [호출 기록 설정](#켜는-방법)은 별개입니다.

## 보내는 것

| 항목 | 보내는 값 |
|---|---|
| 단계 이름 | [추적 포트](../src/ports/tracing.py)의 `Step`에 적힌 이름만 |
| 모델 | `.env`의 `LLM_MODEL_*`에 적은 이름. AI 회사가 그 뒤에 날짜만 붙여 돌려주면 날짜까지 |
| 모델 등급 | `LUNA`, `SOL`, `TERA` |
| 토큰 수 | 입력, 출력, 전체와 정해 둔 세부 항목(캐시, 추론, 음성, 요금제) |
| 시간과 결과 | 시작과 끝 시각, 실패했다면 오류 종류 |
| 실행 환경 | `APP_ENV` |

Langfuse SDK가 공개키, SDK 버전, 무작위 실행 번호도 함께 보냅니다. HTTP 요청의 `User-Agent`에는 OpenTelemetry 내보내기 라이브러리 버전이 들어갑니다. 배포 환경에 따라 커밋 번호가 포함됩니다. SDK가 예상 밖의 속성이나 이벤트를 붙이거나 배포 식별자가 커밋 번호 형식이 아니면 해당 기록을 보내지 않습니다.

질문, 답, 오류 문구, 그래프 상태, 사람 확인 요청 내용은 보내지 않습니다. AI 회사가 모르는 모델 이름이나 토큰 항목을 돌려줘도 그 글자는 보내지 않습니다. 상위 호출에 붙은 사용자 ID와 메타데이터, 그리고 `OTEL_RESOURCE_ATTRIBUTES`나 `OTEL_SERVICE_NAME`으로 설정한 리소스 속성도 기록에서 제외합니다.

## 켜는 방법
세 가지 조건을 모두 충족해야 기록합니다.

1. `.env`에 아래 값을 넣습니다. Langfuse 키를 받는 방법은 [프롬프트 관리](prompts.md#준비)에 있습니다.

   | 이름 | 값 |
   |---|---|
   | `LANGFUSE_TRACING_ENABLED` | `true` |
   | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | 받은 키 |
   | `LANGFUSE_BASE_URL` | 인증서의 호스트 이름과 일치하는 `https://` 주소. 로컬 가짜 서버는 루프백 주소에서만 `http://`를 쓸 수 있습니다. |

2. 기본 서버에서는 `APP_ENV`와 `LANGFUSE_TRACE_POLICY`를 지정합니다. 뒤의 값은 승인 담당자만 수정할 수 있는 저장소 밖 TOML 파일의 절대 경로입니다. 아래 [전송 승인 파일](#전송-승인-파일)을 참고하세요. 키와 AI 수신처 승인만으로는 기록하지 않습니다. 직접 조립하는 테스트에서는 기존처럼 `graph_app_from_env(trace_approval=...)`로 모델 기록만 주입할 수 있습니다.
3. AI 호출부는 자체 전송 검사를 마친 뒤 현재 대상과 단계를 넘깁니다. P01 최초 정제의 예입니다.

   ```python
   from ports.tracing import TraceScope, generate_with_trace

   scope = TraceScope(step="refine-til", sources=batch.sources)
   answer = generate_with_trace(author.llm, prompt, scope)
   ```

판본이 있는 대상은 `target_id`와 `version`을 함께 넘깁니다. 원문을 전송하는 호출은 실제 입력에 쓰는 `sources`를 넘깁니다. 정책의 검사 함수는 호출할 때마다 현재 대상의 `LANGFUSE` 검사 결과를 반환합니다. 수신 프로젝트, 공유 권한, 허용 필드와 민감정보 제거 여부를 [사전 전송 검사 기준](schema.md#외부-평가수정과-langfuse-기록의-사전-전송-검사)에 따라 확인합니다. 여러 원문을 쓰면 모든 원문에 대한 검사가 필요합니다. 호출 범위나 승인이 빠졌거나 조건이 달라졌으면 기록만 건너뜁니다.

호출별 정책을 쓰면 모델 호출 전에 한 번, 실제 전송과 전송 재시도 직전에 각각 다시 검사합니다. 검사 함수는 전송 작업에서도 호출되므로 요청의 임시 상태에 의존하지 않고 현재 권한을 조회해야 합니다. `checked_at`은 매번 검사 함수가 실행되는 동안 생성합니다. 모델 호출 뒤에 승인이 철회됐거나, 이전 검사 결과가 돌아오거나, 수신처가 바뀌면 그 전송을 건너뜁니다.

| 모델 호출 | 사용할 수 있는 단계 이름 |
|---|---|
| TIL 최초 정제와 재정제 | `refine-til` |
| TIL 평가 | `evaluate-til` |
| 최초 정제본과 원문 비교 | `compare-original` |
| 콘티 생성 | `generate-storyboard` |
| 콘티 수정 | `revise-storyboard` |
| 콘티 평가 | `evaluate-storyboard` |

최초 정제와 재정제는 같은 이름을 씁니다. [TIL 호출](tracing-til.md)과 [콘티 호출](tracing-storyboard.md)은 실제로 모델을 다시 호출할 때마다 기록을 시도합니다. 승인되지 않은 [음성·영상](tracing-media.md)은 로컬에서만 측정합니다.

## 전송 승인 파일

다음은 가상의 원문 하나를 사용한 예입니다. 실제 승인과 별도로 이 예시만으로 전송을 허용하지 마세요. 실제 파일에는 공개키만 적고 비밀키, 본문, 파일 경로는 넣지 않습니다. 파일은 사용자 업로드와 분리하고 서버에는 읽기 권한만 부여하세요.

```toml
project = "example-project"
base_url = "https://example.invalid"
public_key = "example-public"
environment = "pilot"
expires_at = 2026-01-01T00:00:00Z
link_runs = false

[[grants]]
step = "refine-til"
fields = ["step", "duration", "error_type", "model", "tokens", "tier", "environment"]
sources = [{source_namespace="upload", source_id="S01", revision="r1", location="전체"}]

[[grants]]
step = "remotion"
target_id = "example-board"
version = 1
fields = ["step", "duration", "error_type"]
sources = [{source_namespace="upload", source_id="S01", revision="r1", location="전체"}]
```

- 예시는 만료된 값입니다. 승인된 프로젝트의 주소와 공개키가 서버 설정과 같아야 합니다. 기본 OTLP 경로 `api/public/otel/v1/traces`만 지원합니다. `environment`는 `APP_ENV`를 소문자로 바꾼 값입니다. `expires_at`에 시간대를 포함하세요.
- 승인한 단계마다 `[[grants]]`를 둡니다. 정제는 원문 전체를, 나머지는 원문 전체와 대상 ID·판본을 지정합니다. 평가·원문 비교는 정제본, 콘티 생성은 채택한 TIL, 수정·콘티 평가·미디어는 해당 콘티 판본을 사용합니다. 승인 파일의 원문 참조와 ID는 로컬 대조에만 씁니다. 대상을 미리 알 수 없으면 승인 전의 해당 기록은 남지 않습니다.
- [서버 정책](../src/adapters/trace_policy.py)은 모델 호출과 전송 직전에 원문 공유 상태를 다시 조회합니다. 콘티 제작에는 최신 채택과 평가가 필요하며 미디어는 공유가 허용된 콘티만 기록합니다. 권한 미확인, 판본 불일치, 만료, 삭제, 파일 내용 변경 시 기록을 건너뜁니다. 승인 내용을 바꾼 뒤 서버를 재시작합니다.
- [실행 연결](tracing-resume.md)을 별도로 승인했을 때만 `link_runs = true`로 지정합니다. 같은 실행의 판본은 외부 UUID를 공유하되 판본마다 전송 승인이 필요합니다. `REELFORGE_DATA_DIR/trace-runs-<수신처 해시>`를 실행 데이터와 함께 보관하세요. 프로젝트·주소·공개키·환경 중 하나가 바뀌면 기존 매핑을 쓰지 않습니다. 승인이 철회되거나 만료되면 매핑 조회와 새 파일 저장도 중단합니다. 기존 매핑 파일은 자동 삭제하지 않습니다. 재개할 때 매핑을 읽지 못하면 기록을 생략합니다. 기본값은 연결 끄기입니다.

새 호출별 경로는 승인된 모델 호출에만 콜백을 넘깁니다. 그래프에 별도 기록기를 붙일 필요가 없습니다. 기존 호출자의 `LangChainGenerator(trace=...)`와 TIL 조립 함수의 `author_trace`, `evaluator_trace` 옵션은 `refine-til`, `generate-storyboard`, `evaluate-storyboard`만 받습니다. 기존 옵션의 사전 승인 책임은 해당 호출자에게 있고, 신규 단계는 호출별 정책이 필요합니다.

## 처음 켤 때 확인하기
가짜 서버를 쓰는 [추적 어댑터 테스트](../tests/adapters/test_tracing.py)에 실제 서버 조립의 정책 주입과 루프백 수신기 예시가 있습니다. 승인·차단·비활성화, HTTP 거절, 수신 뒤 응답 유실에서 모델 호출 횟수를 대조합니다. 응답이 유실되면 수신기에 같은 기록이 다시 도착할 수 있습니다. `uv run --locked pytest -q tests/adapters/test_tracing.py -k server_policy`로 실행할 수 있습니다.

실제 프로젝트 추적은 미검증입니다. 승인된 연결과 HTTPS 주소가 준비되면 담당자가 다음을 확인합니다.

1. [위 설정](#켜는-방법)을 적용하고 프로그램을 다시 시작합니다. 해당 실행의 Langfuse 전송 허용과 단계 이름을 확인합니다.
2. 개인정보가 없는 짧은 시험 입력으로 허용된 단계의 AI 호출을 한 번 실행합니다.
3. Langfuse에 해당 호출 기록이 1건인지, 모델과 토큰 수가 맞는지, 질문과 답이 비어 있는지 확인합니다.
4. 비용 표시를 확인합니다. Langfuse가 모델 이름과 토큰 수로 계산하므로, 모르는 모델이면 비어 있을 수 있습니다.

## 설정을 바꿀 때
**프로그램을 다시 시작해야 적용됩니다.** 실행 중에 `.env`를 고치면 다시 시작할 때까지 예전 설정대로 예전 서버에 계속 보냅니다. 기록을 끌 때도 같습니다. 이미 만든 `LangChainGenerator`도 처음 설정을 계속 씁니다.

## 기록되지 않을 때
기록에 문제가 있어도 AI 호출은 계속됩니다. 먼저 로그를 봅니다.

**로그에 아무 말이 없으면** `LANGFUSE_TRACING_ENABLED`가 `true`인지, `.env`를 고친 뒤 프로그램을 다시 시작했는지, 정책과 호출 범위를 전달했는지 확인합니다. `LOG_LEVEL`이 `ERROR`이면 아래 두 문구가 로그에 나오지 않습니다.

**`Langfuse 기록을 끕니다` 또는 `Langfuse 기록에 실패했습니다`가 있으면** 이유나 오류 종류가 함께 적혀 있습니다.

- **키가 없거나 주소가 `https`가 아님:** `.env`를 고치고 다시 실행합니다.
- **TLS 인증서의 호스트 이름 불일치:** 담당자가 승인된 주소와 서버 인증서의 이름을 대조합니다. 인증서 검증을 유지합니다.
- **키가 틀림:** `Failed to export spans batch code: 401` 오류가 남습니다. `.env`의 키를 확인하고 다시 실행합니다.
- **공용 OTLP 헤더가 설정됨:** `OTEL_EXPORTER_OTLP_HEADERS` 또는 `OTEL_EXPORTER_OTLP_TRACES_HEADERS`에 값이 있으면 Langfuse 기록을 건너뜁니다. 다른 수집기의 헤더가 Langfuse로 전달되는 것을 막기 위해서입니다.
- **공용 샘플러가 꺼져 있음:** `OTEL_TRACES_SAMPLER=always_off`이면 `LANGFUSE_SAMPLE_RATE`의 비율과 관계없이 Langfuse 기록을 건너뜁니다.
- **SDK에만 실행 환경이 설정됨:** `APP_ENV`가 비어 있을 때 `LANGFUSE_TRACING_ENVIRONMENT`가 설정되어 있으면 빈 문자열이어도 Langfuse 기록을 건너뜁니다. 실행 환경을 보낼 때는 승인된 `APP_ENV` 값을 사용합니다.
- **목록에 없는 단계 이름:** `Step`에 있는 이름을 쓰거나 새 이름을 추가합니다.
- **실행 중에 설정이 바뀜:** 같은 공개키의 주소, 비밀키, `APP_ENV`가 프로그램 안에서 바뀌면 그 뒤에 새로 만든 `LangChainGenerator`는 기록하지 않습니다. 프로그램을 다시 시작합니다.
- **Langfuse 서버가 꺼져 있음:** AI 호출은 느려지지 않지만 프로그램이 끝날 때 약 3~6초 기다립니다. 밀린 기록이 많으면 더 걸립니다. 이때는 위 문구 대신 `Failed to export spans batch` 오류가 로그에 남습니다.
