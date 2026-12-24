# 기여 규칙

이 저장소는 학습 과제용입니다.

## 이슈
- 이슈는 Linear `BEF` 팀에서 먼저 만듭니다. GitHub 이슈는 동기화로 생기므로 같은 이슈를 GitHub에 또 만들지 않습니다.
- 계획의 작업 하나가 이슈 하나, PR 하나가 되도록 나눕니다.
- 만드는 순서와 본문 형식, 라벨을 바꾸는 방법은 [이슈 작성 절차](docs/issue-workflow.md)를 따릅니다.
- 만들 때 아래 항목을 채웁니다.

| 항목 | 기준 |
|---|---|
| 프로젝트 | 기존 프로젝트의 목표에 필요한 일이면 지정합니다. 맞는 것이 없으면 비워 두고, 같은 목표의 이슈가 3개 이상이면 팀과 정해 새로 만듭니다. |
| 마일스톤 | 프로젝트가 있을 때, 이 이슈가 끝나야 도달하는 단계 1개. 맞는 것이 없으면 팀과 정한 뒤 만듭니다. 프로젝트가 없으면 비워 둡니다. |
| 종류 라벨 | 1개: `Feature`(새 기능과 그 검증), `Improvement`(기존 기능 개선, 구조 정리), `Bug`(잘못된 동작), `Chore`(설정, CI, Docker, 의존성), `Docs`(문서만 수정) |
| 영역 라벨 | 1개, 꼭 필요하면 2개: `area:evaluation`(평가), `area:storyboard`(콘티), `area:video`(영상), `area:mcp`(Drive, Notion, Buffer, Slack MCP 및 외부 서비스 연동·알림·어댑터), `area:common`(공통 모듈, AI와 DB 연결), `area:infra`(CI, Docker, 배포) |
| 담당자 | 끝까지 책임질 1명. 본인과 합의한 경우에만 지정하고, 아니면 비워 둡니다. |
| 완료 기준 | 확인할 수 있는 문장으로 본문에 적습니다. |
| 선행 이슈 | 먼저 끝나야 할 이슈가 있으면 `blocked by` 로 연결합니다. |

- 시작하기 전에는 담당자가 있어야 합니다. 여러 역할이 필요하면 역할별 하위 이슈로 나누고 각각 1명을 지정합니다.
- 마일스톤은 Linear와 GitHub 사이에 동기화되지 않습니다. 기준은 Linear이고, GitHub 이슈에도 같은 이름의 마일스톤을 따로 지정합니다. GitHub에 없으면 팀과 정한 이름으로 먼저 만듭니다.

## 브랜치
- 기본 브랜치는 `dev`입니다. `main` 은 `dev` 에서 올라오는 PR 로만 받습니다.
- `dev` 와 `main` 에는 직접 push 할 수 없습니다. 모든 변경은 PR 과 승인 1명 이상으로 들어갑니다.
- 작업 브랜치 이름: `type/BEF-번호-설명`
  - type: `feat`, `fix`, `chore`, `docs`, `ci`, `refactor`, `test`
  - 예: `feat/BEF-12-video-gate`
- `exp/` 로 시작하는 브랜치는 개인 실험용이라 `dev`, `main` 으로 머지할 수 없습니다.

## PR
- 제목: `BEF-번호 제목` (예: `BEF-12 영상 규격 게이트 추가`)
- 본문에 `Fixes BEF-번호` 와 `Closes #GitHub번호` 를 적습니다. `dev` 에 머지되면 이슈가 닫힙니다. 일부만 끝났다면 둘 다 `Refs` 로 바꿉니다.
- `dev` 대상 PR 은 squash 로 머지합니다.
- PR 템플릿의 확인 항목을 모두 확인한 뒤 올립니다.
- 필수 체크가 모두 통과해야 머지됩니다.

## 로컬 검사
```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

### 텍스트 파일 인코딩

운영체제의 기본 인코딩에 따라 한글이 깨지지 않도록 프로젝트의 텍스트 파일은 UTF-8로 읽고 씁니다.
예를 들어 평가 자료는 `path.read_text(encoding="utf-8")`로 읽습니다.

- 로컬과 CI의 전체 pytest가 `src/`와 `tests/`의 Python 파일에서 인스턴스 호출 `path.read_text()`, `path.write_text()`, 내장 `open()` 형태의 호출을 검사합니다. 인코딩을 생략하거나 `None`을 직접 넘기면 파일과 줄 번호가 표시됩니다. `open(path, "rb")`처럼 바이너리 모드를 문자열로 지정하는 경우는 제외합니다.
- 이 검사만 실행하려면 `uv run --locked pytest -q tests/test_text_encoding.py`를 사용합니다. `Path.read_text(path)`처럼 클래스로 직접 호출하면 누락을 놓칠 수 있습니다. 호출 이름과 인자 위치로 검사하므로 같은 이름의 다른 메서드에서 오탐이 생길 수 있고, 별칭이나 변수의 실제 값은 추적하지 않습니다.
- 실행 중 기본 인코딩에 의존하는 호출도 확인하려면 `uv run --locked python -X warn_default_encoding -m pytest -W error::EncodingWarning`을 실행합니다.

## 보안
- `.env`, 키, 토큰을 커밋하지 않습니다. 필요한 값은 `.env.example` 에 이름만 적습니다.
- 로그, 스크린샷, 시험 증빙에 키와 개인정보가 없어야 합니다.
- 테스트에는 가짜 값만 쓰고 실제 외부 서비스는 호출하지 않습니다.
- 교안과 외부 문서의 원문을 저장소에 복사하지 않습니다.