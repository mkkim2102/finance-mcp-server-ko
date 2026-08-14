# Toss Securities MCP Server

Toss증권 Open API([developers.tossinvest.com](https://developers.tossinvest.com))를 감싼 MCP(Model Context Protocol) 서버입니다.
시세/종목 조회, 계좌/잔고 조회, 그리고 실거래 주문(매수/매도/정정/취소)까지 제공합니다.

> ⚠️ **`place_order`/`modify_order`/`cancel_order`는 실제 계좌에 진짜 주문을 넣습니다.**
> `confirm=True`를 명시적으로 넘겨야만 주문이 제출됩니다. 이 서버를 AI 에이전트에 연결해서 쓸 경우,
> 에이전트가 실거래를 실행하기 전에 반드시 사람이 확인하는 절차를 두는 것을 권장합니다.

## 설정

1. [developers.tossinvest.com](https://developers.tossinvest.com)에서 Open API를 신청하고 `client_id`/`client_secret`을 발급받습니다.
2. `.env` 파일에 아래 값을 채웁니다.

   ```
   TOSS_CLIENT_ID=your_client_id
   TOSS_CLIENT_SECRET=your_client_secret
   ```

3. Toss 개발자 포털에서 접속할 IP를 화이트리스트에 등록합니다. **유동 IP 환경에서는 IP가 바뀔 때마다 다시 등록해야** `HTTP 403 access_denied / IP address not allowed` 에러 없이 동작합니다.
4. 의존성 설치:

   ```bash
   uv sync
   ```

5. Claude Desktop 같은 MCP 클라이언트의 설정(`claude_desktop_config.json`)에 등록:

   ```json
   "toss-mcp": {
     "command": "/절대경로/.venv/bin/python",
     "args": ["/절대경로/server.py"]
   }
   ```

## 도구 목록 (`server.py`)

### 시세/종목 조회 (읽기 전용)
| 도구 | 설명 |
|---|---|
| `get_current_price` | 현재가 조회 (최대 200종목 배치) |
| `get_orderbook` | 호가 조회 (단일 종목) |
| `get_recent_trades` | 최근 체결 내역 |
| `get_candles` | 캔들(OHLCV) 차트, 1분/1일봉 |
| `get_price_limits` | 상한가/하한가 |
| `get_stock_info` | 종목 기본정보 (최대 200종목 배치) |
| `get_stock_warnings` | 매수 유의사항 (관리종목/VI 등) |
| `get_exchange_rate` | KRW/USD 환율 |
| `get_market_calendar` | 국내/미국 장 운영 시간 |

### 계좌/잔고 조회 (읽기 전용)
| 도구 | 설명 |
|---|---|
| `get_accounts` | 계좌 목록 (`accountSeq` 확인용) |
| `get_holdings` | 보유종목/평가손익 |
| `get_buying_power` | 매수가능금액 |
| `get_commissions` | 매매 수수료율 |
| `get_sellable_quantity` | 판매가능수량 |
| `get_orders` / `get_order` | 주문 내역 조회 (OPEN/CLOSED) |

### 주문 (실거래 — `confirm=True` 필요)
| 도구 | 설명 |
|---|---|
| `place_order` | 매수/매도 주문 제출 |
| `modify_order` | 정정 (`confirm=True` 필요) |
| `cancel_order` | 취소 (확인 불필요 — 안전한 방향이라 게이트 없음) |

### 유틸리티
`test_connection`, `check_toss_api_credentials` — 자격증명 없이도 서버 프로세스 동작 확인용.

## 알아두면 좋은 것들 (실거래 테스트로 확인된 사항)

- **매수가능금액 부족** → `HTTP 422 code=insufficient-buying-power`, 즉시 명확한 거절 (재시도 불필요, 애매함 없음).
- **레이트리밋** → `HTTP 429 code=rate-limit-exceeded`, 모든 엔드포인트 공통. `Retry-After` 헤더 기준으로 서버가 자동 재시도합니다(최대 3회, 최대 30초).
- **취소 직후 재취소/재정정 시도** → `HTTP 409 code=already-processing`이 뜰 수 있습니다 (백엔드가 아직 처리 중). `retryAfterSeconds`를 읽어 자동 재시도합니다.
- **주문 생성 → 주문내역(`get_orders`)에 반영까지 지연** 약 0.3초 (실측 0.22~0.66초). 네트워크 에러로 `place_order`가 애매하게 실패하면, 서버가 자동으로 주문내역을 재확인해서 "실제로 들어갔는지" 판단합니다 (`TossAPIError.ambiguous_outcome`/`reconciled_orders`/`client_order_id` 속성 참고).
- **취소 상태 전환에도 지연이 있습니다** (`PENDING_CANCEL` → `CANCELED`), 부하가 걸리면 1~2분까지 걸릴 수 있습니다.
- **잘못된 심볼 처리 방식이 엔드포인트마다 다릅니다** — 배치 조회(`get_current_price` 등)는 조용히 빈 결과, 단일 조회(`get_orderbook` 등)는 `404 stock-not-found` 에러.
- `get_orders(status="CLOSED")`는 `limit`/`cursor` 페이지네이션이 적용되지만, `status="OPEN"`은 전체를 한 번에 반환합니다 (Toss 스펙에 명시된 동작).

## 테스트 스크립트

라이브 계좌에 실제 주문을 넣는 스크립트라 **사람이 직접 실행**해야 합니다 (AI 에이전트가 대신 실행하지 않습니다).

- `measure_order_latency.py` — 주문 1건을 넣고 `get_orders`에 반영되는 지연시간을 측정, 자동 취소.
- `stress_test_orders.py` — 가격 범위를 지정해 여러 건을 순차/동시 제출, 지연시간·에러코드 수집 후 자동 취소. `--dry-run`으로 계획만 미리 확인 가능.

## 요구사항

- Python 3.12+, [uv](https://docs.astral.sh/uv/)
- `httpx`, `mcp[cli]`, `python-dotenv` (`pyproject.toml` 참고)
