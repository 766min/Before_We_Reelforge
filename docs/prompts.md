# 프롬프트 관리

프롬프트는 팀원 누구나 Langfuse 화면에서 고치고 시험할 수 있습니다. 실제로 쓸 글은 저장소 파일에 옮겨 PR로 함께 확인한 뒤 등록합니다. 프롬프트 안에 콘티 JSON 형식이 들어 있어서, 코드와 맞는지 같이 봐야 하기 때문입니다.

실행할 때는 라벨로 버전을 고릅니다.

| 라벨 | 쓰는 곳 | 바꾸는 방법 |
|---|---|---|
| `dev` | 시험 | 누구나 Langfuse 화면에서 바꿉니다. |
| `production` | 실제 실행 | PR을 병합한 뒤 등록 명령으로 바꿉니다. 되돌릴 때만 화면에서 옮깁니다. |

| 이름 | 저장소 파일 |
|---|---|
| `storyboard-pilot` | `src/storyboard/pilot_prompt.md` |

목록은 `src/reelforge/prompts.py`의 `BUNDLED`에 있습니다. 새 프롬프트는 여기에 추가합니다.

## 준비
Langfuse 프로젝트 관리자가 팀원을 **Member**로 초대합니다. Member는 화면에서 프롬프트를 고칠 수 있지만 API 키는 만들 수 없습니다. 관리자가 프로젝트 설정에서 사람마다 **Developer** 권한 키를 하나씩 만들어 안전한 방법으로 전달합니다. 받은 키는 자기 `.env`에만 넣고, 다른 사람과 함께 쓰거나 PR과 이슈에 적지 않습니다.

| 이름 | 뜻 |
|---|---|
| `REELFORGE_PROMPT_LABEL` | 사용할 라벨. 시험할 때는 `dev`, 실제 실행은 `production`. **비워 두면 Langfuse 없이 저장소 파일을 씁니다.** |
| `LANGFUSE_PUBLIC_KEY` | 라벨을 넣었을 때 필요합니다. 최근 Langfuse에서는 `pk-lf-`로 시작하지 않고 프로젝트 ID와 같은 값이 나옵니다. |
| `LANGFUSE_SECRET_KEY` | 라벨을 넣었을 때 필요합니다. |
| `LANGFUSE_BASE_URL` | 라벨을 넣었을 때 필요합니다. `https://`로 시작해야 합니다. |

별도 worktree에는 기본 저장소의 무시된 `.env`가 자동으로 복사되지 않습니다. 기본 저장소에 설정이 있다면 `uv run --env-file /기본저장소/경로/.env python ...`으로 파일을 지정할 수 있습니다. 키를 코드나 실행 기록에 남기지 않습니다.

라벨을 넣었는데 키가 없거나 Langfuse에서 찾지 못하면 멈춥니다. 저장소 파일로 몰래 바꾸면 어떤 글을 썼는지 알 수 없기 때문입니다.

## 고치고 시험하기
1. Langfuse 화면에서 프롬프트의 새 버전을 만들고, 만든 버전에 `dev` 라벨을 붙입니다. 만들 때 `production` 체크는 켜지 않습니다.
2. 자기 `.env`의 `REELFORGE_PROMPT_LABEL`을 `dev`로 두고 결과를 봅니다.
3. 결과가 좋으면 그 글을 저장소 파일에 옮겨 PR을 올립니다.

라벨은 한 번에 한 버전에만 붙습니다. 다른 사람이 새 버전에 `dev`를 붙이면 내 버전에서는 떨어집니다. 동시에 시험할 때는 `dev-이름`처럼 각자 라벨을 씁니다. 라벨에는 영문 소문자, 숫자, `_`, `-`, `.`만 쓸 수 있습니다.

아직 콘티 생성 코드(`storyboard.pilot`)는 저장소 파일을 바로 읽습니다. 연결하기 전에는 `dev`든 `production`이든 Langfuse의 글이 콘티에 쓰이지 않습니다.

## 실제로 쓸 글 등록하기
PR을 병합한 뒤 최신 `dev` 브랜치에서 `production` 라벨로 등록합니다. 처음 한 번도 이렇게 등록하면 화면에 프롬프트가 생기고, 그다음부터 화면에서 새 버전을 만들 수 있습니다.

```bash
REELFORGE_PROMPT_LABEL=production uv run python -m reelforge.prompts
```

앞에 붙인 라벨은 이 명령에만 적용되고 `.env`보다 먼저 쓰입니다. `dev` 라벨로는 이 명령을 실행하지 않습니다. 글이 다르면 새 버전이 생기면서, 다른 사람이 시험하던 버전에서 `dev`가 떨어집니다.

`storyboard-pilot 버전 3 (새로 등록)`이 나오면 됩니다. 글이 그 라벨이 가리키는 버전과 같으면 `변경 없음`이 나오고 새 버전을 만들지 않습니다. 새로 등록하면 그 버전을 다시 읽어 내용과 라벨이 맞는지 확인합니다. 등록은 실제 Langfuse 프로젝트를 바꾸고, 그 라벨을 쓰는 모두에게 적용됩니다.

두 사람이 동시에 등록하면 같은 글이 두 버전으로 생길 수 있습니다. PR을 병합한 사람 한 명만 등록합니다.

`등록됐는지 알 수 없습니다`가 나오면 바로 다시 실행하지 않습니다. 응답만 끊기고 버전은 만들어졌을 수 있습니다. Langfuse 화면에서 새 버전이 있는지 보고, 없을 때만 다시 등록합니다.

새 글에 `production` 라벨을 화면에서 직접 붙이지 않습니다. PR 확인을 거치지 않은 글이 실제 실행에 쓰이고, 다음에 등록할 때 저장소의 글로 바뀝니다.

## 버전 바꾸기
- **다른 버전 시험하기:** Langfuse 화면에서 `dev`나 자기 라벨을 원하는 버전으로 옮깁니다. 코드는 바꾸지 않습니다.
- **실제 실행 되돌리기:** 화면에서 `production` 라벨을 이전에 쓰던 버전으로 옮긴 뒤 저장소 파일도 PR로 되돌립니다. 파일을 그대로 두면 다음 등록에서 되돌리기 전 글이 다시 새 버전이 됩니다.

## 코드에서 쓰기
```python
from dataclasses import asdict
from ports.prompt import PromptRef
from reelforge.prompts import get_prompt_source

name = "storyboard-pilot"
prompt = get_prompt_source().get(name)
prompt_refs = {name: asdict(prompt.ref)}

# 재개할 때는 해당 실행 기록에서 읽은 prompt_refs를 사용한다.
saved = PromptRef(**prompt_refs[name])
resumed = get_prompt_source().get(name, saved)
assert resumed.ref == prompt.ref
```

- 최초 실행은 라벨로 읽고 `run_manifests.prompt_refs`에 이름별로 `name`, `version`, `source_id`, `content_sha256`을 함께 보관합니다. 예제는 메모리에서 사용하며 DB 저장과 그래프 연결은 후속 작업입니다.
- Langfuse의 `source_id`는 끝의 슬래시를 뺀 기본 URL과 공개 키를 NUL 문자로 구분해 SHA-256으로 계산하고 `langfuse-`를 붙입니다. 같은 프로젝트도 공개 키나 주소가 바뀌면 재개를 중단합니다. 저장소 파일은 `bundled`입니다. 참조에는 주소, 키, 본문을 넣지 않습니다.
- `content_sha256`은 줄바꿈과 공백까지 포함한 UTF-8 본문의 SHA-256 전체입니다. 원격 버전은 숫자 문자열이며 저장소 파일은 `local-`과 해시 앞 12자리를 씁니다. 두 경우 모두 전체 해시를 다시 대조합니다.
- 재개 시 이름과 저장소를 먼저 확인하고 고정한 버전을 읽습니다. 라벨이 이동해도 최신 버전으로 바꾸지 않습니다. 버전 번호만 있던 과거 기록은 자동 재개하지 않습니다. 참조가 없거나 불완전하면 새 실행으로 간주하지 말고 중단합니다.
- 그 버전을 찾지 못하면 다른 글로 바꾸지 않고 멈춥니다. 저장소 파일은 지금 내용만 있으므로, 파일을 고친 뒤에는 이전 버전으로 이어 할 수 없습니다.
- 글에 JSON의 중괄호가 있으므로 `prompt.text`를 그대로 씁니다.

| 오류 | 확인할 것 |
|---|---|
| `RetryableError` | 연결 실패, 요청이 많음, 서버 오류. 잠시 뒤 다시 합니다. 계속 실패하면 주소에 오타가 없는지 봅니다. |
| `FatalError` | 키, 주소 형식(`https://`로 시작), 라벨, 버전, 프롬프트 이름과 형식 |
| `ManualRequiredError` | 등록됐는지 알 수 없습니다. Langfuse 화면에서 버전을 확인합니다. |
