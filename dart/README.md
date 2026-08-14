# DART MCP Server

한국 [DART](https://opendart.fss.or.kr)(전자공시시스템, Data Analysis,
Retrieval and Transfer System) 연동 MCP 서버입니다. 금융감독원의 전자공시
시스템을 감싸며, 국내 상장기업의 공시서류, 재무제표, 지분 구조, 배당,
공시 문서를 다룹니다.

## 설정

1. [opendart.fss.or.kr](https://opendart.fss.or.kr/uss/umt/EgovMberInsertView.do)에서
   무료 API 키를 발급받습니다.
2. `.env.example`을 `.env`로 복사한 뒤 `DART_API_KEY`를 채웁니다.
3. 의존성 설치 후 실행합니다:

   ```sh
   uv sync
   uv run server.py
   ```

## MCP 등록

```json
{
  "mcpServers": {
    "dart-mcp": {
      "command": "/절대경로/dart/.venv/bin/python",
      "args": ["/절대경로/dart/server.py"]
    }
  }
}
```

## 툴 목록

| 툴 | 용도 |
| --- | --- |
| `test_connection` | 서버 프로세스가 정상 동작하는지 확인 |
| `check_dart_api_key` | API 키가 노출 없이 로드됐는지 확인 |
| `search_company` | 회사명, 종목코드, corp_code로 회사 검색 |
| `get_company_profile` | 공식 회사 정보 조회 |
| `get_company_profile_by_query` | 상장 회사를 찾아서 한 번에 프로필 반환 |
| `get_financial_statements` | 여러 해에 걸친 주요 재무제표 계정 |
| `get_full_financial_statement` | 특정 기간의 모든 재무제표 항목 |
| `get_major_shareholder_status` | 여러 해에 걸친 최대주주 현황 |
| `get_major_shareholder_changes` | 여러 해에 걸친 최대주주 변동 내역 |
| `get_minority_shareholder_status` | 여러 해에 걸친 소액주주 현황 |
| `get_major_holding_reports` | 5% 룰 대량보유 상황보고 |
| `get_executive_ownership_reports` | 임원·주요주주 소유 보고 |
| `get_shareholder_return_disclosures` | 주주환원 관련 공시 결정 |
| `get_dividend_info` | 여러 해에 걸친 배당 관련 수치 |
| `search_disclosures` | 특정 기간 내 공시서류 검색 |
| `get_disclosure_document_text` | 특정 공시 문서의 텍스트 원문 |
| `get_sales_contract_disclosures` | 단일판매·공급계약 공시 |

무제한으로 늘어날 수 있는 결과는 모두 상한을 두며, 잘렸는지 여부를
보고합니다 (예: `search_company`는 1~50개, 공시 검색은 1~200개로 제한).

## 요구사항

- Python 3.12+, [uv](https://docs.astral.sh/uv/)
- `httpx`, `mcp[cli]`, `python-dotenv` (`pyproject.toml` 참고)
