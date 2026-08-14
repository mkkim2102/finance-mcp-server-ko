# 사용 가이드

전체 설정 방법, 전체 툴 목록, 사용 예시를 담았습니다. 이 프로젝트의 취지는
[README.md](README.md), 각 소스의 제한이 지금 형태로 설계된 이유는
[DESIGN.md](DESIGN.md)를 참고하세요.

## 설정

### 준비물

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)
- 사용하려는 소스에 대한 계정/API 접근 권한 (세 가지 모두 필요한 건
  아닙니다 — 하나만 쓰고 싶으면 그 소스는 독립적으로도 동작합니다)

### 1. DART (정형 데이터)

1. [opendart.fss.or.kr](https://opendart.fss.or.kr/uss/umt/EgovMberInsertView.do)에서
   무료 API 키를 발급받습니다.
2. `cd dart && cp .env.example .env` 후 `DART_API_KEY`를 채웁니다.

이 외 별도 설정은 없습니다 — DART API는 단순 키 방식이라 OAuth도, IP
화이트리스트도 필요 없습니다.

### 2. Toss증권 (실행 계층)

1. [developers.tossinvest.com](https://developers.tossinvest.com)에서 Open
   API를 신청하고 `client_id`/`client_secret`을 발급받습니다.
2. `cd toss && cp .env.example .env` 후 `TOSS_CLIENT_ID` /
   `TOSS_CLIENT_SECRET`을 채웁니다.
3. **호출할 IP 주소를 Toss 개발자 포털의 화이트리스트에 등록해야
   합니다.** 등록되지 않은 IP로 요청하면 Toss가 `HTTP 403 access_denied
   / IP address not allowed`로 거부합니다. 유동 IP 환경이라면 IP가 바뀔
   때마다 다시 등록해야 합니다.

세 소스 중 IP 화이트리스트가 필요한 곳은 Toss뿐입니다 — DART와 Telegram은
필요 없습니다.

### 3. Telegram (비정형 데이터)

봇이 아니라 본인의 개인 텔레그램 계정에 연결하는 방식이라, 설정은 최초 1회
대화형 로그인입니다.

1. [my.telegram.org](https://my.telegram.org)의 **API development
   tools**에서 애플리케이션을 만들고 `api_id`와 `api_hash`를 복사합니다.
2. `cd telegram && cp .env.example .env` 후 `TELEGRAM_API_ID` /
   `TELEGRAM_API_HASH`를 채웁니다.
3. 최초 1회 로그인을 실행합니다:
   ```sh
   uv run python auth_login.py
   ```
   전화번호, OTP, (설정되어 있다면) 2단계 인증 비밀번호를 입력합니다.
   실행이 끝나면 `StringSession` 값이 출력되는데, 이를 `.env`의
   `TELEGRAM_SESSION`에 붙여넣습니다. 이 세션 문자열은 비밀번호만큼
   민감합니다 — 텔레그램 계정 전체에 접근할 수 있는 권한을 부여합니다.
   절대 커밋하거나 공유하지 마세요.

### 4. 설치 및 실행

원하는 소스 설정을 마쳤다면, 저장소 루트에서:

```sh
uv sync
uv run server.py
```

각 소스 모듈은 자기 폴더의 `.env`를 스스로 불러옵니다 — 루트에 별도의
`.env`가 필요 없고, 세 소스를 모두 설정하지 않아도 나머지는 정상 동작합니다.
어떤 소스의 자격증명이 빠져 있으면, 서버 전체가 죽는 대신 해당 소스의
`*_test_connection` 툴이 그 사실을 명확히 알려줍니다.

### 5. MCP 클라이언트에 등록하기

```json
{
  "mcpServers": {
    "finance-mcp": {
      "command": "/절대경로/finance-mcp-server/.venv/bin/python",
      "args": ["/절대경로/finance-mcp-server/server.py"]
    }
  }
}
```

설정 파일을 수정한 뒤에는 MCP 클라이언트를 재시작하세요. 각 소스는 통합
서버를 거치지 않고도 완전히 독립적으로 실행할 수 있습니다 (`dart/README.md`,
`toss/README.md`, `telegram/README.md` 참고) — 따로 등록하고 싶다면 그렇게
해도 됩니다.

### 잘 설정됐는지 확인하기

`finance_test_connection`을 인자 없이 호출하세요. 세 소스를 한 번에 확인해서
어떤 자격증명이 로드됐고 어떤 게 안 됐는지 정확히 알려줍니다 — 실제 툴을
호출해보기 전에 설정을 확인하는 가장 빠른 방법입니다.

```json
{
  "dart": {"api_key_loaded": true, "message": "The DART API key was loaded successfully."},
  "toss": {"credentials_loaded": true, "message": "Toss client_id/client_secret were loaded successfully."},
  "telegram": {"ok": true, "connected": true, "authorized": true, "user_id": 123456789, "user_name": "..."}
}
```

## 기능

세 소스에 걸쳐 총 46개의 툴이 있습니다. 아래 표에는 핵심 인자만 표시했으며,
나머지 선택 인자에 대한 전체 설명은 각 함수의 독스트링(호출하는 LLM에게 툴
설명으로 그대로 노출됩니다)을 참고하세요.

### DART — 정형 데이터 (17개)

| 툴 | 용도 |
| --- | --- |
| `search_company` | 회사명, 종목코드, corp_code로 회사 검색 |
| `get_company_profile` / `get_company_profile_by_query` | 공식 회사 정보 (corp_code 또는 자유 텍스트 검색) |
| `get_financial_statements` | 여러 해에 걸친 주요 재무제표 계정 |
| `get_full_financial_statement` | 특정 기간의 모든 재무제표 항목 |
| `get_major_shareholder_status` / `get_major_shareholder_changes` | 최대주주 현황 및 변동 내역 |
| `get_minority_shareholder_status` | 소액주주 현황 |
| `get_major_holding_reports` | 5% 룰 대량보유 상황보고 |
| `get_executive_ownership_reports` | 임원·주요주주 소유 보고 |
| `get_shareholder_return_disclosures` | 주주환원 관련 공시 결정 |
| `get_dividend_info` | 여러 해에 걸친 배당 관련 수치 |
| `search_disclosures` | 특정 기간 내 공시 검색 |
| `get_disclosure_document_text` | 특정 공시 문서의 텍스트 원문 |
| `get_sales_contract_disclosures` | 단일판매·공급계약 공시 |
| `check_dart_api_key` / `dart_test_connection` | 자격증명/연결 상태 확인 |

`corp_code`는 티커가 아니라 DART가 부여하는 8자리 회사 고유번호입니다 —
`search_company`나 `get_company_profile_by_query`로 회사명을 통해 얻을 수
있습니다.

### Toss증권 — 실행 계층 (21개)

| 툴 | 용도 |
| --- | --- |
| `get_current_price` / `get_stock_info` | 시세·기본정보, 최대 200종목 배치 조회 |
| `get_orderbook` | 특정 종목의 매수/매도 호가 |
| `get_recent_trades` | 특정 종목의 최근 체결 내역 |
| `get_candles` | 캔들(OHLCV), 1분봉 또는 일봉 |
| `get_price_limits` | 당일 상한가/하한가 |
| `get_stock_warnings` | 매수 유의사항 (관리종목/VI 등) |
| `get_exchange_rate` | KRW/USD 환율 |
| `get_market_calendar` | 국내/미국 장 운영 시간 |
| `get_accounts` | 계좌 목록 (아래 계좌 관련 툴 전부에 필요) |
| `get_holdings` | 특정 계좌의 보유종목 및 평가손익 |
| `get_buying_power` | 매수가능금액 |
| `get_commissions` | 매매 수수료율 |
| `get_sellable_quantity` | 특정 종목의 현재 판매가능수량 |
| `get_orders` / `get_order` | 주문 내역/상태 조회 |
| `place_order` | 실거래 매수/매도 주문 제출 — **`confirm=True` 필요** |
| `modify_order` | 실거래 주문 정정 — **`confirm=True`와 `symbol` 필요** |
| `cancel_order` | 실거래 주문 취소 — 확인 불필요 |
| `check_toss_api_credentials` / `toss_test_connection` | 자격증명/연결 상태 확인 |

종목 코드는 시장 접두어 없는 순수 티커입니다 — `'005930'`(KRX, 삼성전자)
또는 `'AAPL'`(미국). `place_order`/`modify_order`는 게이트가 있고
`cancel_order`는 없는 이유, Toss의 레이트 리밋·애매한 결과 처리 방식은
[DESIGN.md](DESIGN.md)를 참고하세요.

### Telegram — 비정형 데이터 (7개)

| 툴 | 용도 |
| --- | --- |
| `list_dialogs` | 전체/채널/그룹/유저별로 대화 목록 조회 |
| `get_channel_info` | 채팅방 메타데이터와 멤버 수 |
| `get_messages` | 특정 채팅의 메시지를 발신자·미디어 메타데이터와 함께 조회 |
| `search_messages` | 전체 또는 특정 채팅 내 텍스트 검색 |
| `search_files` | 문서, 사진, 영상, 오디오 찾기 |
| `download_file` | 메시지의 미디어를 `downloads/`(또는 그 하위 폴더)에 다운로드 |
| `telegram_test_connection` | 자격증명/연결 상태 확인 |

목록을 반환하는 모든 툴은 결과를 200개로 제한하며, 선택적으로
`since_date` 필터를 받습니다. `chat`은 사용자명이든 숫자 ID든 모두
받습니다 — 가입해 있는 채널의 ID를 알아내려면 `list_dialogs`를 쓰면
됩니다.

### 공통

`finance_test_connection` — 세 소스의 자격증명과 연결 상태를 한 번에
확인합니다.

## 사용 예시

LLM 에이전트에게 줄 법한 지시문 형태로 작성했습니다 — 구체적으로 어떤 툴을
어떤 순서로 부를지는 에이전트가 정하지만, 무엇이 가능한지 미리 알고 있으면
추측 없이 바로 그 경로를 찾아갈 수 있습니다.

### "삼성전자 배당 이력이 어떻게 되고, 사람들은 이걸 어떻게 얘기하고 있나?"

1. `search_company(query="삼성전자")` 또는
   `get_company_profile_by_query(query="Samsung Electronics")` →
   `corp_code` 확보.
2. `get_dividend_info(corp_code=..., start_year=2021, end_year=2025)` →
   DART의 공식 배당 수치.
3. `search_messages(query="삼성전자 배당", limit=50, since_date=<한 달
   전>)` → 텔레그램에서 최근에 실제로 오간 얘기.

이 조합이 바로 이 프로젝트가 지향하는 DART/Telegram 페어링입니다: 한쪽은
감사받은 숫자를, 다른 한쪽은 DART에는 결코 담기지 않는 주변 대화를
줍니다.

### "현재가 확인하고 소액으로 테스트 지정가 주문 넣기"

1. `get_current_price(symbols="005930")` → 현재 시세.
2. `get_accounts()` → `accountSeq` 확인.
3. `get_buying_power(account_seq=..., currency="KRW")` → 매수 여력 확인.
4. `place_order(account_seq=..., symbol="005930", side="BUY",
   order_type="LIMIT", quantity="1", price="70000", confirm=True)` —
   `confirm=True`가 없으면 아무것도 제출하지 않고 에러를 낸다는 점에
   유의하세요.
5. `get_orders(account_seq=..., status="OPEN")` → 실제로 살아있는지 확인.
6. `cancel_order(account_seq=..., order_id=...)` → 취소는 `confirm`이
   필요 없습니다.

### "회사의 최근 분기보고서를 가져와서 위험요소 항목 요약하기"

1. `search_disclosures(corp_code=..., start_date="20250101",
   end_date="20251231", pblntf_ty="A")` → 해당 공시 찾기.
2. `get_disclosure_document_text(rcept_no=...)` → 실제 공시 원문
   (20,000자 제한, `truncated`를 확인 — true라면 보고서가 더 길다는
   뜻이므로 숫자 쪽은 `get_full_financial_statement`를 쓰는 게 나을 수
   있습니다).

### "이번 주 내 리서치 채널에서 애널리스트들이 뭐라고 했는지, 차트 있으면 저장하기"

1. `list_dialogs(chat_type="channel")` → 가입해 있는 채널 확인.
2. `search_messages(query="<종목명 또는 티커>", since_date=<7일 전>)` →
   최근 언급.
3. `search_files(chat=<채널 id>, file_type="photo", since_date=<7일
   전>)` → 최근 올라온 차트 이미지.
4. `download_file(chat=<채널 id>, message_id=..., dest_dir="research/
   <회사명>")` → `telegram/downloads/research/<회사명>/`에 저장됩니다 —
   `dest_dir`은 `downloads/` 루트 내부만 가리킬 수 있으므로 다른 곳으로
   빼돌릴 수 없습니다.
