# 프롬프트 관리

프롬프트의 원본은 **저장소 파일**이고, Langfuse에는 그 사본을 버전별로 등록합니다. 실행할 때는 라벨로 버전을 고릅니다.

| 이름 | 저장소 파일 |
|---|---|
| `storyboard-pilot` | `src/storyboard/pilot_prompt.md` |

목록은 `src/reelforge/prompts.py`의 `BUNDLED`에 있습니다. 새 프롬프트는 여기에 추가합니다.

## 준비
`.env`에 값을 넣습니다.

| 이름 | 뜻 |
|---|---|
| `REELFORGE_PROMPT_LABEL` | 사용할 라벨. 예: `dev`. **비워 두면 Langfuse 없이 저장소 파일을 씁니다.** |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | 라벨을 넣었을 때 필요합니다. |

라벨을 넣었는데 키가 없거나 Langfuse에서 찾지 못하면 멈춥니다. 저장소 파일로 몰래 바꾸면 어떤 글을 썼는지 알 수 없기 때문입니다.

## 고치고 등록하기
1. 저장소 파일을 고치고 PR을 병합합니다.
2. 최신 `dev`에서 등록합니다.

```bash
uv run python -m reelforge.prompts
```

`storyboard-pilot 버전 3 (새로 등록)`이 나오면 됩니다. 글이 그 라벨이 가리키는 버전과 같으면 `변경 없음`이 나오고 새 버전을 만들지 않습니다. 등록은 실제 Langfuse 프로젝트를 바꾸고, 그 라벨을 쓰는 모두에게 적용됩니다.

Langfuse 화면에서 글을 직접 고치지 않습니다. 다음에 등록할 때 저장소의 글로 바뀝니다.

## 버전 바꾸기
- **다른 버전 쓰기:** Langfuse 화면에서 라벨을 원하는 버전으로 옮깁니다. 코드는 바꾸지 않습니다.
- **다른 라벨에도 쓰기:** 새 라벨로 등록 명령을 실행하면 같은 글이라도 새 버전이 생깁니다. 이미 있는 버전을 쓰려면 화면에서 그 버전에 라벨을 붙입니다.
- **되돌리기:** 라벨을 이전 버전으로 옮긴 뒤 저장소 파일도 되돌립니다. 파일을 그대로 두면 다음 등록에서 다시 새 버전이 됩니다.

## 코드에서 쓰기
```python
from reelforge.prompts import get_prompt_source

prompt = get_prompt_source().get("storyboard-pilot")
```

- 실행 하나에서는 한 번만 읽어 같은 글을 씁니다. 부를 때마다 Langfuse에 새로 묻기 때문에 중간에 버전이 바뀔 수 있습니다.
- `prompt.version`을 결과와 함께 남깁니다. 저장소 파일이면 `local`, Langfuse면 버전 번호입니다.
- 글에 JSON의 중괄호가 있으므로 `prompt.text`를 그대로 씁니다.

| 오류 | 확인할 것 |
|---|---|
| `RetryableError` | 연결 실패, 요청이 많음, 서버 오류. 잠시 뒤 다시 합니다. 계속 실패하면 주소에 오타가 없는지 봅니다. |
| `FatalError` | 키, 주소 형식(`https://`로 시작), 라벨, 프롬프트 이름과 형식 |
