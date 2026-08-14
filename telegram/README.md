# Telegram API MCP

Telethon의 MTProto 사용자 API를 통해 본인의 텔레그램 계정에서 메시지와
다운로드 가능한 파일을 읽어오는 MCP 서버입니다. 대화 목록 조회, 채널/채팅
정보 확인, 메시지 검색, PDF 같은 문서 찾기, 미디어 다운로드가 가능합니다.

## 설정

1. `uv`를 설치하고, [my.telegram.org](https://my.telegram.org)에서 텔레그램
   애플리케이션을 만듭니다. **API development tools**에서 `api_id`와
   `api_hash`를 복사합니다.
2. `.env.example`을 `.env`로 복사한 뒤 `TELEGRAM_API_ID`와
   `TELEGRAM_API_HASH`를 채웁니다.
3. 최초 1회 대화형 로그인을 실행합니다:

   ```sh
   uv run python auth_login.py
   ```

   전화번호, OTP, (설정되어 있다면) 2단계 인증 비밀번호를 입력하세요.
   출력된 StringSession 값을 `.env`의 `TELEGRAM_SESSION`에 붙여넣습니다.
   이 스크립트는 세션 파일을 별도로 저장하지 않습니다.

4. MCP 서버를 실행합니다:

   ```sh
   uv run server.py
   ```

## MCP 등록

Claude Desktop이나 Claude Code라면 해당 MCP 설정 파일에 서버 항목을
추가합니다:

```json
{
  "mcpServers": {
    "telegram-api": {
      "command": "uv",
      "args": ["run", "--directory", "/절대경로/telegram", "server.py"]
    }
  }
}
```

## 툴 목록

| 툴 | 용도 |
| --- | --- |
| `test_connection` | 자격증명, 연결, 인증 상태 확인 |
| `list_dialogs` | 전체/채널/그룹/유저별로 대화 목록 조회 |
| `get_channel_info` | 채팅방 메타데이터와 멤버 수 조회 |
| `get_messages` | 발신자·미디어 메타데이터와 함께 메시지 조회 |
| `search_messages` | 전체 또는 특정 채팅 내 텍스트 검색 |
| `search_files` | 문서, 사진, 영상, 오디오 등 미디어 찾기 |
| `download_file` | `downloads/`(또는 지정한 하위 디렉터리)에 파일 다운로드 |

서버는 요청당 결과를 200개로 제한합니다. `chat` 인자는 사용자명이든 숫자
ID든 모두 받습니다.

## 보안

`.env`와 `TELEGRAM_SESSION`은 매우 민감합니다 — 이 세션은 텔레그램 계정
전체에 접근할 수 있는 권한을 부여합니다. 절대 커밋하거나 공유하지 마세요.
다운로드한 메시지에는 개인적이거나 민감한 내용이 포함될 수 있습니다 —
`downloads/` 디렉터리는 Git에서 제외되어 있지만, 그와 별개로 적절히
보호하고 정리해야 합니다.
