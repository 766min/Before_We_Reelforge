# Google Drive 연결

Google이 운영하는 Drive MCP 서버에 각자 로그인해서 연결합니다.

## 준비
1. 담당자에게 데스크톱 OAuth 클라이언트 파일을 비공개로 받아 `secrets/google.json`에 둡니다. `secrets/`는 커밋되지 않습니다.
2. `.env`에 값을 넣습니다.

| 이름 | 필수 | 뜻 |
|---|---|---|
| `DRIVE_CREDENTIALS_PATH` | 예 | OAuth 클라이언트 파일. `secrets/google.json` |
| `DRIVE_TOKEN_PATH` | 예 | 로그인하면 생기는 토큰 파일. `secrets/drive/token.json`. 직접 만들거나 서로 복사하지 않습니다. |
| `DRIVE_ROOT_FOLDER_ID` | 예 | 프로젝트 폴더 주소에서 `/folders/` 뒤의 값 |

로그인 토큰이 다른 곳으로 가지 않도록 서버 주소는 `https://drivemcp.googleapis.com/mcp/v1`로 코드에 고정했습니다.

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
- `ManualRequiredError`는 저장됐을 수도 있다는 뜻입니다. Drive를 확인한 뒤 다시 부릅니다. 같은 실행의 저장을 동시에 두 번 부르지 않습니다.

**미확인:** 실제 Drive에 폴더와 파일을 만들거나 내려받아 보지 않았습니다. 사람이 만든 폴더 안에 `drive.file` 권한으로 저장할 수 있는지, 큰 영상도 올라가는지 확인해야 합니다.
