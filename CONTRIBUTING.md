# 기여 규칙

이 저장소는 학습 과제용입니다.

## 브랜치
- 기본 브랜치는 `dev`입니다. `main` 은 `dev` 에서 올라오는 PR 로만 받습니다.
- `dev` 와 `main` 에는 직접 push 할 수 없습니다. 모든 변경은 PR 과 승인 1명 이상으로 들어갑니다.
- 작업 브랜치 이름: `type/BEF-번호-설명`
  - type: `feat`, `fix`, `chore`, `docs`, `ci`, `refactor`, `test`
  - 예: `feat/BEF-12-video-gate`
- `exp/` 로 시작하는 브랜치는 개인 실험용이라 `dev`, `main` 으로 머지할 수 없습니다.

## PR
- 제목: `BEF-번호 제목` (예: `BEF-12 영상 규격 게이트 추가`)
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

## 보안
- `.env`, 키, 토큰을 커밋하지 않습니다. 필요한 값은 `.env.example` 에 이름만 적습니다.
- 로그, 스크린샷, 시험 증빙에 키와 개인정보가 없어야 합니다.
- 테스트에는 가짜 값만 쓰고 실제 외부 서비스는 호출하지 않습니다.
- 교안과 외부 문서의 원문을 저장소에 복사하지 않습니다.