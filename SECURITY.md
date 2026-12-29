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

검사 파일은 대상 브랜치의 커밋에서, `main` 대상이면 `dev`에서 읽습니다.
워크플로 파일 자체는 PR에서 바꿀 수 있으므로 리뷰할 때 위 조건과 읽기 전용 권한을 확인해 주세요.
