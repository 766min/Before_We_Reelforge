# Google Drive 연결

Google Drive에 각자 로그인해서 연결합니다. 검색과 TIL 읽기는 Google의 Drive MCP 서버를, 영상 저장과 확인은 일반 Drive API를 씁니다. 로그인과 권한은 같습니다.

## 준비
1. 담당자에게 데스크톱 OAuth 클라이언트 파일을 비공개로 받아 `secrets/google.json`에 둡니다. `secrets/`는 커밋되지 않습니다.
2. `.env`에 값을 넣습니다.

| 이름 | 필수 | 뜻 |
|---|---|---|
| `DRIVE_CREDENTIALS_PATH` | 예 | OAuth 클라이언트 파일. `secrets/google.json` |
| `DRIVE_TOKEN_PATH` | 예 | 로그인하면 생기는 토큰 파일. `secrets/drive/token.json`. 직접 만들거나 서로 복사하지 않습니다. |
| `DRIVE_ROOT_FOLDER_ID` | 예 | 프로젝트 폴더 주소에서 `/folders/` 뒤의 값 |

로그인 토큰이 다른 곳으로 가지 않도록 서버 주소는 `https://drivemcp.googleapis.com/mcp/v1`과 `https://www.googleapis.com/`으로 코드에 고정했습니다.

Google Cloud 담당자는 Google Drive API와 Drive MCP API를 켜고, 클라이언트에서 "Use this client for an AI-powered agent"를 선택합니다. 앱이 테스트 상태면 로그인할 계정을 테스트 사용자로 등록합니다.

## 연결 확인
저장소 루트에서 실행합니다. 처음에는 브라우저가 열리고, 그다음부터는 저장한 토큰을 씁니다.

```bash
uv run python -m adapters.drive
```

`Drive 연결 확인: 첫 페이지에서 N개 항목 조회`가 나오면 됩니다. 폴더를 읽기만 하고 파일을 만들거나 바꾸지 않습니다.

| 메시지 | 확인할 것 |
|---|---|
| 토큰을 쓸 수 없습니다 | 토큰 파일을 지우고 다시 실행 |
| 다른 사용자도 열거나 바꿀 수 있어 쓰지 않습니다 | 아래 [권한](#권한)의 토큰 저장 안내 |
| 폴더 조회를 거절했습니다 | 두 API가 켜져 있는지, 로그인한 계정이 맞는지 |
| 찾은 항목이 없습니다 | 폴더 ID와 그 계정의 공유 권한. 빈 폴더여도 이 메시지가 나옵니다. |

## 권한
- `drive.readonly`: 로그인한 계정이 볼 수 있는 **모든** 파일을 읽습니다. 폴더 ID를 적어도 권한이 그 폴더로 줄어들지 않습니다.
- `drive.file`: 이 앱이 만든 파일만 만들고 고칩니다. 사람이 만든 파일을 고치거나 옮기는 일은 거절될 수 있습니다.

토큰은 본인만 읽을 수 있게 저장하고, 쓸 때마다 파일과 폴더의 권한을 검사합니다. 다른 사용자도 열거나 바꿀 수 있으면 권한을 고치지 않고 멈춥니다. 이때는 토큰 파일을 지우고 `DRIVE_TOKEN_PATH`를 아직 없는 폴더로 바꾼 뒤 다시 로그인합니다.

토큰이 새면 Google 계정에서 앱 접근을 철회합니다. 파일을 지우는 것만으로는 토큰이 폐기되지 않습니다.

## 코드에서 쓰기
`adapters.drive.DriveFiles`가 `ports.files.FileStore`를 채웁니다.

- `read_til`: 공유 허용(`ALLOWED`)인 TIL만 읽고, 저장할 때의 해시와 다르면 실패합니다. 이전 판본에서 이어진 공유 제한은 부르는 쪽이 합쳐서 넘깁니다.
- `save_video`: 승인된 해시와 같은 영상만 `05_media/pending/{run_id}/video-vNNN.mp4`에 저장합니다. `05_media`와 `pending`은 **사람이 미리 만들어 둡니다**. 없으면 만들지 않고 실패합니다. 같은 영상이 있으면 그 파일 ID를 돌려주고, 내용이 다르면 덮어쓰지 않습니다.
- `new_file_id`, `save_document`: Markdown과 JSON 문서를 저장합니다. 먼저 `new_file_id`로 받은 ID를 기록하고, 그 ID와 저장할 폴더의 ID를 `save_document`에 넘깁니다. `RetryableError`면 **같은 ID로** 다시 부릅니다. `ManualRequiredError`는 저장됐을 수 있지만 확인하지 못했거나 저장된 정보가 요청과 다르다는 뜻이라, 사람이 확인한 뒤 같은 ID로 다시 부릅니다. `FatalError`는 이번 호출의 내용이 저장되지 않았다는 뜻입니다. 다만 앞서 `RetryableError`가 났다면 그때 저장됐을 수 있습니다. 같은 ID에 다른 내용이 있으면 덮어쓰지 않습니다. 폴더는 만들지 않습니다.
- `check_document`: 저장이 끝난 문서가 그대로 있는지 읽기만 해서 확인합니다. 없거나, 휴지통에 있거나, 위치·이름·형식·내용이 다르면 `ManualRequiredError`를 냅니다. `RetryableError`와 `FatalError`는 확인하지 못했다는 뜻입니다. Drive는 볼 권한이 없을 때도 404로 답하므로, 404면 저장한 폴더를 한 번 더 조회해 폴더가 보일 때만 파일이 없다고 봅니다. 폴더도 보이지 않으면 `FatalError`입니다.
- `read_document`: 저장이 끝난 문서를 파일 ID로 읽습니다. 위치·이름·형식과 휴지통을 `check_document`처럼 확인하고 오류의 뜻도 같습니다. 내용이 맞는지는 부르는 쪽이 확인합니다.
- 저장하기 전에 파일 ID를 받아 두고, 응답을 잃으면 같은 ID로 한 번 더 보냅니다. 이미 저장됐으면 Drive가 409로 거절하므로 파일이 두 개 생기지 않습니다. 이때는 그 ID의 이름, 위치, 형식이 요청과 같은지 확인합니다. `save_video`의 ID를 DB에 남기는 일은 아직 연결하지 않았습니다. `external_resources` 테이블과 기록 코드는 있습니다.
- `save_video`의 `ManualRequiredError`는 저장됐을 수도 있다는 뜻입니다. Drive를 확인한 뒤 다시 부릅니다. 실행 폴더를 새로 만든 뒤 일시 오류가 나도 이 오류를 냅니다. 새 폴더가 아직 검색되지 않을 때 자동으로 다시 부르면 폴더가 두 개 생길 수 있기 때문입니다. 같은 실행의 저장을 동시에 두 번 부르지 않습니다.
- `move_video`: 저장한 영상을 예약에 성공하면 `approved`로, 승인한 뒤 폐기하면 `rejected`로 옮깁니다. `05_media/{폴더}/{run_id}/`로 가고 파일 ID는 그대로입니다. `approved`로는 `pending`에서만, `rejected`로는 `pending`과 `approved`에서 옮깁니다. `approved`와 `rejected` 폴더도 **사람이 미리 만들어 둡니다**.
- `trash_video`: `rejected`에 있는 영상만 휴지통으로 보냅니다. 영구 삭제하는 기능은 없지만, Drive는 휴지통의 파일을 30일 뒤 지웁니다. 7일이 지났는지는 확인하지 않으므로 부르는 쪽이 확인합니다. 파일 소유자만 할 수 있어 저장할 때와 같은 계정을 씁니다.
- 두 기능 모두 파일 ID, 이름, 버전, 해시, 지금 있는 폴더가 요청과 맞을 때만 바꿉니다. 하나라도 다르면 바꾸지 않고 `ManualRequiredError`를 냅니다. 이미 끝난 일을 다시 부르면 아무것도 하지 않습니다.
- 두 기능의 오류는 이렇게 구분합니다. 어느 오류든 다시 부를 때는 같은 인자를 씁니다.
  - `RetryableError`: 이미 바뀌었을 수도 있습니다. 상태를 먼저 확인하므로 예약이나 저장은 그대로 두고 이 기능만 다시 부릅니다.
  - `ManualRequiredError`: 파일이나 위치가 요청과 다르거나, 변경을 보낸 뒤 확인이나 재시도가 거절됐습니다. 이미 바뀌었을 수 있어 사람이 Drive를 확인한 뒤 다시 부릅니다.
  - `FatalError`: 이번 호출은 영상을 바꾸지 않았습니다. 앞서 다른 오류가 났다면 그때 바뀌었을 수 있고, `move_video`는 빈 실행 폴더를 만들었을 수 있습니다.
- **확인과 변경은 한 번에 되지 않습니다.** Drive API v3 문서에는 "해시와 폴더가 그대로일 때만 변경"하는 조건부 요청이 없습니다. 확인한 직후 다른 사람이 파일을 바꾸면 바뀐 파일을 옮기거나 버릴 수 있습니다. 바꾼 뒤 다시 읽어 다르면 `ManualRequiredError`를 내지만, 자동으로 되돌리지는 않습니다. 그래서 부르는 쪽은 같은 실행의 이동과 휴지통 작업을 한 번에 하나만 부르고, `05_media` 안의 영상은 사람이 직접 고치거나 옮기지 않아야 합니다. 이 두 조건은 코드가 확인하지 않습니다.
- **자동으로 `trash_video`를 부르지 않습니다.** 폐기를 결정한 시점부터 7일이 지나면 그 결정을 한 관리자에게 알리고, 확인을 받은 뒤에만 부릅니다(성수·서인 결정, 12월 26일). 영구 삭제도 하지 않습니다. DB 작업권과 Drive 편집 제한을 실제로 강제할 수 있다고 확인하기 전에는 자동으로 바꾸지 않고, 보장할 수 없으면 사람이 직접 처리합니다([#108](https://github.com/766min/Before_We_Reelforge/issues/108)). 예약·게시 상태와 대상을 다시 대조하는 조건은 [영상 파일을 지우거나 버리기 전 조건](BEF-34-storage-mapping.md#영상-파일을-지우거나-버리기-전-조건)을 따릅니다. 지금은 `move_video`와 `trash_video`를 부르는 코드도, 7일 알림도 없습니다.

### 콘티 JSON 저장과 조회
`adapters.storyboard_bodies.StoryboardBodies`가 콘티 노드의 `save_body`와 `find_body`에 넣을 함수를 제공합니다. 아직 그래프에 연결하지 않았습니다.

- 콘티 폴더의 ID를 받아 그 안에 `{candidate_id}-vNNN.json`으로 저장합니다. 폴더는 **사람이 미리 만들어 둡니다**. 폴더 ID를 넣을 설정 이름은 아직 정하지 않았습니다.
- DB에 등록한 콘티와 후보, 버전, `content_sha256`이 같을 때만 저장합니다. 작업 기록의 `content_hash`는 파일 바이트의 해시라 `content_sha256`과 다릅니다.
- `find_body`는 `external_resources`에 적힌 파일 ID로만 찾고, 기록을 맡거나 바꾸지 않습니다. 받은 바이트의 해시가 작업 기록의 `content_hash`와 같고, 파일의 후보, 버전, 다시 계산한 `content_sha256`이 요청과 같을 때만 돌려줍니다.
- `settle_body`는 `find_body`와 똑같이 찾고, 확인한 결과를 작업 기록에도 적습니다. 콘티 노드의 `find_body` 자리에는 **`settle_body`를 넣습니다**. 그래야 DB의 콘티가 `STORED`가 되기 전에 작업 기록도 `DONE`이 됩니다.

| 작업 기록 | 두 함수의 판단 | `settle_body`가 적는 것 |
|---|---|---|
| 없음 | 보낸 적이 없습니다. `None` | 없음 |
| 맡은 시간이 남은 `PENDING`, `SENT` | 곧 저장될 수 있습니다. `RetryableError` | 없음 |
| 맡은 시간이 지난 `PENDING` | 보내지 않았거나 분명히 거절됐습니다. `None` | 없음 |
| 맡은 시간이 지난 `SENT`, `DONE`: 파일이 맞음 | 돌려줍니다 | `DONE` |
| 맡은 시간이 지난 `SENT`, `DONE`: 파일이 없거나 다름 | `ManualRequiredError` | `UNKNOWN`. ID와 해시는 그대로 둡니다 |
| 맡은 시간이 지난 `SENT`, `DONE`: 읽지 못함 | 일시 오류는 `RetryableError`. 거절은 `DONE`이면 `FatalError`, `SENT`면 `ManualRequiredError` | 상태는 그대로. 바로 다시 할 수 있습니다 |
| `UNKNOWN` | 사람이 확인할 때까지 읽지 않습니다. `ManualRequiredError` | 없음 |

DB의 파일 ID가 작업 기록과 다르면 파일이 다른 것과 같게 다룹니다. 작업 기록이 없거나 `PENDING`인데 DB에 파일 ID가 있으면 기록은 바꾸지 않고 `ManualRequiredError`를 냅니다.

### 실제 Drive 확인 결과 (2026-12-24, 12-25)

| 항목 | 결과 |
|---|---|
| TIL 내려받기와 해시 대조 | 됨 |
| 검색 | 됨. 한 번에 5개씩만 와서 끝까지 넘겨 가며 읽습니다. |
| MCP로 공유 폴더에 저장 (`create_file`) | **안 됨.** 서버가 매번 사용자 확인을 요구해 거절합니다. 무인 실행용 주소(`/mcp/v1self`)도 같습니다. |
| MCP로 10MB가 넘는 파일 내려받기 | **안 됨.** 서버가 거절하고 일반 Drive API를 쓰라고 안내합니다. |
| 일반 API로 공유 폴더에 저장 | 됨. 같은 ID로 다시 보내면 409로 거절됩니다. |
| `save_video` 전체 과정 | 됨. 12.5MB 영상을 실행 폴더에 저장하고 해시가 같은 것을 확인했습니다. 다시 저장하면 같은 파일 ID를 돌려주고, 같은 버전에 다른 내용은 거절합니다. |
| `move_video`, `trash_video` | 됨. 시험용 파일(200KB)을 `pending`에서 `approved`, `rejected`로 옮기고 휴지통으로 보냈습니다. 파일 ID와 해시는 그대로였고, 다시 불러도 결과가 같았습니다. 다른 해시, `pending`에서 바로 휴지통, `rejected`에서 `approved`로 옮기기는 거절됐습니다. |
| 일반 API로 10MB가 넘는 파일 내려받기 | 됨. 12.5MB 영상의 해시가 같았습니다. |

`save_document`는 실제 Drive에서 아직 확인하지 않았습니다. 일반 API는 폴더를 소유한 계정으로만 확인했습니다. 다른 팀원 계정과 저장 도중 연결이 끊기는 경우는 아직 실제로 확인하지 않았습니다.
