# 보안 취약점 신고

[GitHub 비공개 신고 양식](https://github.com/766min/Before_We_Reelforge/security/advisories/new)에서 신고해 주세요.
공개 이슈나 PR에는 취약점 세부 정보나 인증 정보를 올리지 마세요.

영향받는 브랜치와 커밋, 발생 조건, 예상 영향, 개인정보를 지운 재현 절차를 적어 주세요.
토큰, 키, 쿠키, 환경 파일은 첨부하지 마세요. 인증 정보가 노출됐다면 먼저 폐기하고 재발급하세요.
답변과 추가 확인은 같은 비공개 신고 페이지에서 진행합니다.

## 의존성 업데이트와 검사

[Dependabot 설정](.github/dependabot.yml)은 월요일 09시(한국 시간)에 uv, GitHub Actions, Docker,
`web/` npm, `remotion/` npm을 확인합니다. 각 범위에서 버전 업데이트를 묶고 열린 PR을 하나로 제한합니다.
다섯 범위가 모두 바뀌면 최대 다섯 개가 열릴 수 있습니다. 보안 수정 PR은 별도 GitHub 설정입니다.

[PR 검사](scripts/check_pr.py)는 GitHub 이벤트의 작성자 로그인과 유형이 `dependabot[bot]`과
`Bot`이고, 같은 저장소의 `dependabot/` 브랜치에서 `dev`로 보내는 경우에만 브랜치·제목·이슈 연결 검사를 생략합니다.
다른 PR에는 [기여 규칙](CONTRIBUTING.md)을 적용합니다. CI와 gitleaks, 리뷰 승인 요건은 유지합니다.

`uv run --locked ruff check .`로 보안 규칙을 포함해 검사합니다. 테스트의 단언과 가짜 인증 정보,
시험 DB용 SQL 예외는 [설정](pyproject.toml)에 있습니다. 외부 명령과 SQL 조합은 해당 줄의 예외 범위를 검토하세요.

## 적용 후 확인

기본 브랜치에 반영한 후 실제 봇 PR의 `pr-convention`, `ci`, `gitleaks` 결과를 확인합니다.
로컬 모의 이벤트로는 실제 봇 권한과 GitHub 실행 결과를 확인할 수 없습니다.
