# 보안 취약점 신고

[GitHub 비공개 신고 양식](https://github.com/766min/Before_We_Reelforge/security/advisories/new)에서 신고해 주세요.
공개 이슈나 PR에는 취약점 세부 정보나 인증 정보를 올리지 마세요.

영향받는 브랜치와 커밋, 발생 조건, 예상 영향, 개인정보를 지운 재현 절차를 적어 주세요.
토큰, 키, 쿠키, 환경 파일은 첨부하지 마세요. 인증 정보가 노출됐다면 먼저 폐기하고 재발급하세요.

## 의존성 업데이트

[Dependabot 설정](.github/dependabot.yml)은 월요일 09시(한국 시간)에 uv, GitHub Actions, Docker,
`web/` npm, `remotion/` npm을 확인합니다. 범위마다 업데이트를 묶고 열린 PR을 하나로 제한합니다.
버전 업데이트 일정과 자동 보안 수정 PR은 별개이며, 이 설정은 자동 보안 수정 PR을 켜지 않습니다.
알려진 의존성 취약점은 GitHub의 Dependabot alerts에서 확인합니다.

## PR 검사의 예외와 범위

[PR 형식 검사](.github/workflows/pr-convention.yml)는 작성자 로그인과 유형이 `dependabot[bot]`과 `Bot`이고,
같은 저장소의 `dependabot/` 브랜치에서 `dev`로 온 PR만 건너뜁니다. CI, gitleaks, 리뷰 승인은 그대로입니다.

검사 파일은 `dev` 대상이면 대상 브랜치의 커밋에서, `main` 대상이면 `dev`에서 읽습니다.

### 검사 정책 파일의 승인

[CODEOWNERS](.github/CODEOWNERS)는 워크플로, `scripts/check_pr.py`, `CODEOWNERS`, gitleaks 설정과 예외 파일의
소유자로 세 팀원을 지정합니다. 새 워크플로가 같은 이름의 체크를 만들 수 있어 `.github/workflows/` 전체가 대상입니다.
이 파일들을 바꾸는 PR은 작성자가 아닌 소유자 한 명의 승인을 받습니다.

승인이 강제되려면 다음이 모두 필요합니다.

- `CODEOWNERS`가 PR의 대상 브랜치에 머지돼 있어야 합니다. 이 파일을 처음 넣는 PR에는 적용되지 않고,
  `main`에는 `dev`에서 `main`으로 머지한 뒤부터 적용됩니다.
- `protect-dev`, `protect-main`의 `require_code_owner_review`가 켜져 있어야 합니다. 2026-12-29 확인 시에는 꺼져 있었습니다.

### 승인을 강제해도 남는 한계

- `pull_request` 작업은 PR이 가진 워크플로 YAML로 실행됩니다. 승인은 머지를 막을 뿐, 검사를 PR과 분리해 실행하지 않습니다.
- `dev`에서 `main`으로 보내는 PR은 읽는 `dev`의 검사 파일이 검토 대상과 같습니다. `dev`에 들어올 때의 리뷰에 의존합니다.
- 작성자가 아닌 소유자는 자기가 올린 커밋이 있는 PR도 승인할 수 있습니다(`require_last_push_approval` 꺼짐).
- 워크플로가 부르는 파일 중 위 목록에 없는 것(테스트, `Dockerfile`, `pyproject.toml` 등)은 일반 리뷰에 맡깁니다.

PR과 분리된 필수 워크플로를 둘지는 저장소 관리자가 정합니다. 이 저장소에서 설정할 수 있는지는 확인하지 않았습니다.
