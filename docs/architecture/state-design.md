# Before We Reelforge | 노드별 상태 계약

2026-12-24 · 파일럿 V1 · [통합 설계](project-architecture.md) · [실행 그래프](graph-design.md)

기존 V1의 노드 번호를 유지한다. 필드명은 `src/reelforge/state.py`를 따르고, 저장 방식은 제안이다. 실제 저장소의 공통 스키마와 맞출 때 의미와 전이 조건을 보존한다.

## 확정된 판단 기준

> **원문** · `2026-12-24-meeting.md` 1절 「콘티 선정과 사람 검토」와 4절. 회의록 3절에 남았던 경계값은 12/24 서인의 후속 답변 “80점 포함이야”로 확정했다.

80점은 통과 하한에 포함한다. 기존 평가의 최종 PASS와 필수 조건 충족을 함께 확인한다. 최초 선정에서는 한 편이면 자동 선정(`SINGLE_PASS`)하고 여러 편이면 최고점을 자동 선정(`TOP_SCORE`)한다. 최고점이 같으면 그중에서 관리자가 고른다(`HUMAN_CHOICE`). 관리자가 수정을 요청한 일반 콘티는 통과하면 다른 통과작과 점수 순위를 다시 비교하지 않고 제작한다([PR #82](https://github.com/766min/Before_We_Reelforge/pull/82)). 다른 통과작이 있으면 수정을 요청한 관리자의 선택(`HUMAN_CHOICE`)으로 기록한다. 최종 통과작이 없으면 마스터를 평가한다. 마스터 최종 미달 시 관리자 지정(`ADMIN_OVERRIDE`)은 기록하지만 현행 `graph.py`는 제작을 차단(`BLOCK`/`HELD`)하며 평가 판정이나 영상 승인을 대체하지 않는다.

## 상태의 소유 범위 제안

> **원문** · `v1-workflow.md` 2절 · `reelforge-data-storage-schema-v1.1.md` 4·5절 · `2026-12-23-integration-wbs.md` 2절. 필드 묶음과 명칭은 통합안이다.

| 단위 | 보존할 값 | 변경 규칙 |
|---|---|---|
| 실행 | run_id, dedup_key, topic_id, config_rev, status | 실행 시점 설정을 고정한다. 시각 설정 변경과 게시 예약 변경을 구분한다. |
| 자료 | source_refs, draft_ref, evidence_refs, normalized_ref, til_sha256, til_evaluation_id, til_basis_sha256, til_basis | 원문과 초안을 유지하고 채택본만 생성 단계에 전달한다. |
| TIL 채택 | til_status, til_adoption, til_reason | 자료 판정(til_status)과 채택 결정(til_adoption)을 따로 남긴다. |
| 후보 | candidate_id, revision, persona_ref, evaluation_id, score, verdict | 후보와 버전별로 병렬 결과를 합친다. 재시도 횟수와 내용 수정 횟수를 분리한다. |
| 결정 | eligible_ids, override_ids, selected_id, basis, selected_by, role, selected_at, override_reason, production | 단독 통과·최고점 자동 선정, 관리자 선택, 관리자 예외를 구분하고 선택한 버전을 기록한다. |
| 영상 | video_id, video_version, preview_ref, preview_sha256, qc, approval_digest, reviewer_id, reviewed_at | 승인 전후 파일과 승인 대상을 대조한다. |
| 외부 작업 | drive_file_id, notion_id, buffer_post_id, verification_ref, permalink | 성공한 단계의 외부 ID를 재개 시 재사용한다. drive_file_id와 notion_id는 영상을 다시 만들거나 콘티를 수정하면 비운다. |

## 노드별 읽기와 쓰기 제안

> **원문** · `v1-workflow.md` 2절의 노드 계약 · `2026-12-24-meeting.md` 4절의 P02·마스터 분기 변경 · `2026-12-23-integration-wbs.md` 2절의 후보 수정과 재평가.

| 노드 | 읽는 값 | 남기는 값과 조건 |
|---|---|---|
| A01 실행 등록 | 회차, 주제, 입력 참조, 설정 | run_id(소문자 UUID. 폴더 이름으로 쓰므로 대소문자로 구별하지 않음), dedup_key. `deleted_at`·공유 제한·미저장은 `ManualRequiredError`로 막고, 중복 실행은 사유를 기록하고 종료 |
| P01 수집·통합 | source_refs, topic_id | draft_ref, evidence_refs, overlap. 부분 중복은 근거를 유지해 통합. `LoadTopic`은 최신 판본·질문 일치·미삭제 여부를 확인하고, 외부 전송 전 `RefinementBatch`([`preflight.py`](../../src/reelforge/contracts/preflight.py))로 실제 입력 원문과 `TransmissionCheck`의 1:1 일치와 전원 `ALLOWED`를 확인 |
| P02 원문 대조 | 초안, 근거, 중복 정보 | review_log, 판정. READY면 normalized_ref, 평가한 파일의 til_sha256, 저장한 평가의 til_evaluation_id. 부족한 입력도 한 번 개선 |
| ADOPT 채택 확인 | normalized_ref, til_sha256, til_evaluation_id, 관리자의 답. 평가·공유·비교 기록은 `check_adoption`이 읽음 | til_adoption, til_evaluation_id, til_basis_sha256, til_basis, til_reason. `TilAdoption`([`adoption.py`](../../src/reelforge/contracts/adoption.py))이 평가 파일·채택 기록·현재 파일 3자 해시를 대조하며, 마친 대상만 `save_adoption`으로 저장한 뒤 P04로 보냄. 원문 자동 비교([#99](https://github.com/766min/Before_We_Reelforge/issues/99))는 아직 미구현이라 현재는 정상 TIL도 H00을 기다림. 반려는 저장한 뒤 끝냄 |
| H00 TIL 확인 | normalized_ref, til_evaluation_id, til_sha256, til_basis_sha256, til_reason | answers. 승인과 반려 모두 ADOPT로 돌아가 처리함. 관리자만 허용 |
| P04 일반 콘티 | 채택본, 세 화자, 수정 시 평가 의견 | 화자별 후보 버전. 수정은 해당 후보만 갱신 |
| E01 독립 평가 | 후보 버전, 근거, 평가 기준 | 대상 버전별 점수·판정·사유. 호출 실패는 0점으로 처리하지 않음 |
| E02 집계 | 최신 평가, 예상 후보 목록, 마스터 실행 여부 | eligible_ids, next_action. 단독 통과나 최고점으로 자동 선정하면 selected_id |
| P05 마스터 | 채택본, 근거, 마스터 설정 | 새 후보와 마스터 시도 이력. E01에서 다시 평가 |
| H01 콘티 선택 | 후보·점수·근거, 선택 허용 범위, 묻는 이유 | selected_id와 결정 기록. 보류된 콘티를 다시 평가하면 새 키를 담은 expected와 candidates. 관리자만 허용 |
| M01 음성 | 선택 대본, 화자 | audio_refs(장면별 소리 파일), timings_ref(장면과 단어의 시각, 소리 파일의 해시), timings_sha256. 모양은 [음성 합성](../voice.md#결과) |
| M02 시각 자료 | 장면, timings_ref | visual_refs, timeline |
| M03 렌더링 | 음성, 화면, 타임라인, timings_sha256(음성과 시간표가 바뀌지 않았는지 먼저 확인) | video_id, video_version, preview_ref, preview_sha256, qc와 게시안(caption, channel_id, publish_at) |
| H02 영상 확인 | 검수본, 자막·음성, 캡션, 대상, 예약안 | 승인 기록 또는 반려 사유. 미승인 시 예약 금지 |
| S01 영상 저장 | 승인 기록, 검수본 참조와 해시, 영상 버전 | drive_file_id |
| S02 발행 카드 | 선택 버전, drive_file_id, 게시 계획 | notion_id |
| B01 예약 | 승인 대상, 예약 시각, 채널 | buffer_post_id 또는 결과 불명 기록 |
| V01 게시 검증 | 예약 ID, 채널, 예정 시각 | verification_ref, 실제 게시 상태, 다음 조회 시각, 링크 |
| F01 결과 기록 | 검증 결과, Notion 행, 링크 | State에 남기는 값 없음. 링크와 실제 게시 시각은 Notion에 기록하고, 게시 시각을 받지 못했으면 비워 둔다 |
| C01 정리 | 생성 자원 목록, 미게시 및 예약 부재 증거 | 정리 내역과 남은 자원 |
| X01 수동 복구 | 중단 단계, 오류, 외부 ID | 조사 결과와 재개 가능한 지점 |

`overlap`, `timeline`은 `state.py`에 없다. V01이 확인한 실제 게시 시각을 담을 값도 아직 없다. 다음 노드로 넘기는 방법은 노드를 만들 때 정한다. S01부터 C01까지의 저장 계약은 [저장 항목 대조표](../BEF-34-storage-mapping.md#노드별-저장-계약)에 있다.

## P02에서 P04·P05로 전달하는 값

`til-template-v2.2.md`의 인계 규칙과 `docs/storyboard/flow-nodes-state.md`의 Til 초안을 대조한 표다. 기존 State의 normalized_ref로 채택본을 조회한다. 아래 명칭은 변환 관계이며 State 필드 추가를 뜻하지 않는다.

| 채택본 / Til 초안 | PilotInput 및 검증 |
|---|---|
| question | topic으로 전달한다. title이나 topic_id는 쓰지 않는다. |
| 한 줄 답 / answer | answer에 검증된 결론과 성립 조건을 유지한다. |
| visual_requirement | 같은 이름으로 전달하고 공백과 누락을 확인한다. |
| facts | 비어 있지 않은 sources 목록으로 변환한다. Source에는 ref와 text만 넣는다. EV는 원문 감사용이다. |
| Til.version | 승인 기록의 til_version과 대조한다. PilotInput 최상위에 추가하지 않는다. |

인계 전 모든 ref의 판본이 승인 기록과 일치하고 번호가 1부터 중복·누락 없이 이어지는지 확인한다. 질문·답·화면 목표와 사실별 ref/text를 채택본과 대조한다. pilot.py의 형식·중복 검사와 missing()만으로는 혼합 판본이나 승인 여부를 검증할 수 없다.

## E01 독립 평가의 요청과 응답

[현재 평가 코드](../../src/reelforge/evaluation/persona.py)는 호출마다 `Request`에 요청 ID와 입력·콘티 해시를 고정한다. 호출자는 이 값을 보관하고 해당 호출의 응답에 연결한다. `evaluate`는 현재 입력, 응답의 요청 정보, 원장에서 가져온 기대값이 모두 일치해야 점수를 반환한다. 불일치는 입력 오류이며 0점이나 수정 횟수로 환산하지 않는다.

E01은 생성 기록에서 확인한 작성자 ID를 `author`로 받아 입력 해시에 포함한다. 응답의 `evaluator`가 작성자와 같으면 채점 전에 거부한다. 화자 ID는 페르소나를 가리킨다. 제작 인계 시 작성자와 평가자를 다시 대조하는 H09 검사는 별도 인계 단계의 책임이다.

[실행 예제](../evaluation-examples.md#independent-persona-evaluation)는 메모리에서 대조한다. 평가 요청과 결과를 DB에 저장하고 대조하는 코드는 [`src/adapters/storyboards.py`](../../src/adapters/storyboards.py)에 있다. 그래프와는 아직 연결하지 않았고, 연결 방식은 별도 합의 대상이다.

## E02 평가 결과 해석

`SCORED`는 채점 완료 표시다. evaluation_id로 해당 실행·후보 버전과 승인 til_version에 묶인 평가 결과를 확인한다. PASS와 필수 조건을 점수만으로 재구성하지 않는다. 개별 자료 부족은 `HOLD`, 공통 근거 충돌은 `VERIFY_TIL`, 기술 실패는 `ERROR`로 구분하며 셋 모두 score는 비운다. 분기 순서는 `graph-design.md`의 「보류·오류·근거 충돌 분기」를 따른다.

**미합의** — 판본 대조를 P02 출력과 P04 입력 중 어디에서 맡을지, 평가 결과를 어떤 방식으로 연결할지, 관리자 미달작 지정 후 제작 가능 여부는 별도 합의가 필요하다.

## 중단과 재개 제안

> **원문** · `v1-workflow.md` 2절 H01·H02와 5절 시연 검증 · `flow-nodes-state.md` (팀 초안 v16, 커밋 `53a081b`) 「지킬 것」. 늦은 응답과 알림 중복 처리 방식은 이 문서의 제안이다.

- P02의 READY·HOLD·REJECT·SKIP은 자료 판정이다. READY와 정제본 참조가 모두 있어야 ADOPT로 가고, til_adoption이 ADOPTED여야 P04로 간다. ASK면 H00에서 관리자의 답을 기다린다. 원문과 최초 정제본의 자동 비교([#99](https://github.com/766min/Before_We_Reelforge/issues/99))가 아직 미구현이므로, 현재는 비교 기록이 없어 정상 TIL도 H00을 기다린다. 자세한 규칙은 `graph-design.md`의 「TIL 채택과 관리자 확인」을 따른다. 유효 입력이 없는 경우와 한 건이 부족한 경우를 구분한다.
- 관리자가 고치게 한 콘티가 보류되거나 상한을 넘은 재평가가 오면 H01에서 답을 기다린다(12/25 팀 합의). 자세한 규칙은 `graph-design.md`의 「답을 기다리는 경우」를 따른다.
- E02는 진행 중인 평가가 끝날 때까지 기다린다. 이전 버전의 늦은 응답은 이력으로만 남긴다. 마스터 평가 결과는 일반 후보 수에 다시 합산하지 않는다.
- H00·H01·H02는 실행 ID, 결정 단계, 대상 버전을 저장하고 대기한다. 다른 버전의 승인이나 중복 응답으로 다음 단계를 두 번 실행하지 않는다.
- Slack에는 실행·이벤트·대상 버전별 전송 결과를 남긴다. 알림 실패를 콘텐츠 제작 실패와 구분한다.

**미결정** — HOLD 분기와 재평가 상한의 변경 여부(합의 전까지 `evals/v2` 유지), 재개 권한. 저장 구조 `data-storage-schema.md`와 함께 확정한다.

## state.py

코드는 [`src/reelforge/state.py`](../../src/reelforge/state.py)에 있다. 입력 시 실행 ID, 중복 키, 설정 버전, 주제, 원문 참조를 요구한다. 나머지는 해당 단계가 끝날 때 추가한다. 필드가 없으면 아직 산출되지 않았다는 뜻이다. 빈 평가 집합을 전원 미달로 해석하지 않는다.

뼈대에 없던 값은 다음과 같다.

| 값 | 쓰임 |
|---|---|
| til_sha256, til_evaluation_id | P02가 평가한 파일의 해시(소문자 16진수 64자)와 그 평가. ADOPT는 가장 최근 평가가 이와 다르면 자동으로 채택하지 않고, 확인한 가장 최근 평가로 바꿔 관리자에게 묻는다. normalized_ref(문서 ID@버전)와 함께 채택 대상을 가리킨다 |
| til_basis_sha256 | ADOPT가 판단할 때 읽은 비교, 원문, 공유 기록의 해시. 관리자에게 물은 뒤 근거가 바뀌었는지 가린다. 넣는 값은 `graph-design.md`에 있다 |
| til_basis | 그때 본 원문(업로드 ID, 파일 번호, 해시)과 비교 기록(ID, 규칙 버전, 결과)의 참조. 물은 뒤 근거가 바뀌어도 반려는 이 값으로 저장한다 |
| til_adoption, til_reason | 채택 결정(ADOPTED, ASK, BLOCK, REJECTED)과, 관리자에게 묻거나 막은 짧은 이유. 원문은 넣지 않는다. 반려 이유는 answers에 있다 |
| to_revise, revision_counts, master_revision_count | 새 버전으로 고칠 키, 평가에서 걸려 고친 횟수, 마스터가 쓴 횟수 |
| decision, feedback, answer_error | 사람이 고른 것과 의견, 응답을 받아들이지 않은 이유 |
| reselect_count, video_retry, review_round | H01에서 다시 생성한 횟수, H02에서 반려해 다시 만든 횟수, H00·H02·CONFIRM에서 답을 받은 횟수 |
| override_ids | 관리자가 예외로 고를 수 있는 마스터 콘티 |
| basis, selected_by, role, selected_at, override_reason | 콘티 선정 기록. 이름과 값은 `schema.md` 3절과 [`SelectionRecord`](../../src/reelforge/contracts/selection.py)를 따른다. 실행 중 `Selection`은 평가 키 `selected_id`를, 영속 `SelectionRecord`는 `candidate_id`·`candidate_version`·`evaluation_id`·정책 버전을 고정한다 |
| answers | H00·H01·H02·CONFIRM에서 사람이 답한 이력. reviewer_id와 reviewed_at은 H02 승인에만 쓴다 |
| closed_selections | 콘티 수정이나 재평가로 끝난 이전 선정 |
| unconfirmed, unconfirmed_error | 결과를 모르는 저장·기록·정리 노드와 그 이유 |
| publication_error | 예약이나 게시 결과를 모르는 이유 |
| production | 제작 인계 검증 결과. PRODUCE 또는 BLOCK |
| video_id, video_version, caption, channel_id, publish_at | 승인 대상을 묶는 값. M03이 끝날 때까지 채운다 |
| next_check_at | V01이 정하는 다음 조회 시각 |

### 병렬 병합과 복구

- P04와 P05가 후보 버전과 평가 회차별 고유 키를 발급한다. 같은 버전을 다시 평가할 때는 H01이 이전 키에 `:H01`을 붙여 발급하고(이미 쓴 키면 겹치지 않을 때까지 더 붙인다) candidates의 대본 참조를 이어 준다. candidates는 키에서 대본 참조로, expected는 이번 집계에 포함할 키 목록으로 연결한다. P05 진입 시 phase와 expected를 교체한다.
- E01 작업자는 자신의 results 조각만 반환한다. 최초 병합의 기본값은 빈 사전이다. 같은 응답의 재전달은 허용하고 상충하는 값은 수동 확인한다. 새 회차에는 새 키를 쓴다.
- Result는 라우팅용 요약이다. 공통 평가 모델의 원본 판정과 평가 ID를 보존하고, 유효한 최종 점수만 SCORED로 변환한다. TypedDict는 런타임 검증을 하지 않으므로 어댑터에서 키와 평가 대상·버전·점수 범위를 확인한다.
- thread_id로 실행을 구분한다. H00·H01·H02 직전에는 대상 버전과 검토 요청을, 외부 호출 이후에는 확인된 ID를 체크포인트에 남긴다. 대용량 파일과 인증 정보는 포함하지 않는다.
- 단계 간 공통 계약은 [PR #81](https://github.com/766min/Before_We_Reelforge/pull/81)의 `src/reelforge/contracts/`(`SourceRef`, `DocumentRef`, `StoredTil`, `TilAdoption`, `OriginalComparison`, `SelectionRecord`, `VideoRef`, `PublicationRequest`, `Approval`, `PublicationState`, `TransmissionCheck`, `RefinementBatch`)로 검증한다.
