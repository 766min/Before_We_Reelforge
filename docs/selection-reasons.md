# 콘티 선택 화면에서 제작이 차단될 때

관리자용 콘티 목록의 release_reason은 조회 시점에 확인한 정보다. 제작 여부는 기존 release 판정과 제작 전 검사에서 결정한다.

| 코드 | 확인할 내용 |
|---|---|
| BLOCKED | 공유 금지 기록을 확인한다. |
| INVALID_RECORD | 저장 완료 여부와 파일 ID, TIL 판본을 확인한다. |
| RECORD_MISMATCH | 콘티 파일 ID와 본문에 기록된 해시를 원장과 대조한다. |
| EVALUATION_CHANGED | 화면의 평가와 최신 평가가 다르므로 평가 이력을 확인한다. |
| EVALUATION_UNVERIFIED | 평가 필수 조건과 점수 기록을 확인한다. |
| UNVERIFIED | TIL 공유 설정과 파일 접근 권한을 확인한다. 확인 실패만으로 권한 거부를 단정할 수 없다. |

공유 검사에서 TIL 확인 실패와 도중의 기록 변경은 같은 UNKNOWN으로 남을 수 있다. 화면은 당시 실패 원인을 추정하지 않는다. CLEAR에는 사유가 없다.
