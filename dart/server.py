from __future__ import annotations

import asyncio
import html
import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, timedelta
from typing import Any, Callable

import httpx
from dotenv import load_dotenv
from mcp.server import MCPServer


# Load values from the local .env file.
from pathlib import Path

load_dotenv(Path(__file__).with_name(".env"))

DART_API_KEY = os.getenv("DART_API_KEY")
DART_API_BASE_URL = "https://opendart.fss.or.kr/api"

REPORT_TYPE_CODES: dict[str, str] = {
    "annual": "11011",
    "half": "11012",
    "q1": "11013",
    "q3": "11014",
}

REPORT_TYPE_LABELS: dict[str, str] = {
    "11011": "사업보고서 (annual)",
    "11012": "반기보고서 (half-year)",
    "11013": "1분기보고서 (Q1)",
    "11014": "3분기보고서 (Q3)",
}

FS_DIV_VALUES = {"CFS", "OFS"}

# 공시서류검색 (list.json) 공시유형 codes.
DISCLOSURE_CATEGORY_CODES = {"A", "B", "C", "D", "E", "F", "G", "H", "I", "J"}

# Label -> output-key anchors for parsing a 단일판매ㆍ공급계약체결
# (single sale/supply contract) disclosure document into structured fields.
# The document has no JSON API; these labels come from the standard
# KRX/DART disclosure form and are matched against the plain-text lines
# extracted from the original filing.
SALES_CONTRACT_FIELD_ANCHORS: list[tuple[str, str]] = [
    ("판매ㆍ공급계약 구분", "contract_category"),
    ("체결계약명", "contract_name"),
    ("계약금액(원)", "contract_amount"),
    ("최근매출액(원)", "recent_revenue"),
    ("매출액대비(%)", "pct_of_recent_revenue"),
    ("대규모법인여부", "is_large_corp"),
    ("계약상대", "counterparty"),
    ("회사와의 관계", "counterparty_relationship"),
    ("판매ㆍ공급지역", "sales_region"),
    ("시작일", "contract_period_start"),
    ("종료일", "contract_period_end"),
    ("계약금ㆍ선급금 유무", "has_deposit"),
    ("계약(수주)일자", "contract_date"),
    ("유보사유", "withholding_reason"),
    ("유보기한", "withholding_deadline"),
]

# 주요사항보고서 주요정보: shareholder-return-related disclosure decisions.
# Each endpoint takes corp_code, bgn_de, and end_de (an actual date range,
# not a business year), and reports one type of board decision.
SHAREHOLDER_RETURN_DISCLOSURE_TYPES: dict[str, dict[str, str]] = {
    "paid_capital_increase": {
        "endpoint": "piicDecsn.json",
        "label": "유상증자 결정",
    },
    "free_capital_increase": {
        "endpoint": "fricDecsn.json",
        "label": "무상증자 결정",
    },
    "paid_free_capital_increase": {
        "endpoint": "pifricDecsn.json",
        "label": "유무상증자 결정",
    },
    "capital_reduction": {
        "endpoint": "crDecsn.json",
        "label": "감자 결정",
    },
    "treasury_stock_acquisition": {
        "endpoint": "tsstkAqDecsn.json",
        "label": "자기주식 취득 결정",
    },
    "treasury_stock_disposal": {
        "endpoint": "tsstkDpDecsn.json",
        "label": "자기주식 처분 결정",
    },
    "treasury_trust_contract": {
        "endpoint": "tsstkAqTrctrCnsDecsn.json",
        "label": "자기주식취득 신탁계약 체결 결정",
    },
    "treasury_trust_termination": {
        "endpoint": "tsstkAqTrctrCcDecsn.json",
        "label": "자기주식취득 신탁계약 해지 결정",
    },
}

# Create the MCP server.
mcp = MCPServer("DART MCP Server")

# In-memory company list.
# It starts as None and is populated after the first company search.
_company_cache: list[dict[str, str]] | None = None


def require_dart_api_key() -> str:
    """Return the DART API key or raise a readable error."""

    if not DART_API_KEY:
        raise RuntimeError(
            "DART_API_KEY was not found. "
            "Check that your .env file contains "
            "DART_API_KEY=your_actual_api_key"
        )

    return DART_API_KEY


def validate_corp_code(corp_code: str) -> str:
    """Return an eight-digit corp_code or raise a readable error."""

    raw_corp_code = str(corp_code).strip()
    cleaned_corp_code = raw_corp_code.strip("\"'")

    if len(cleaned_corp_code) != 8 or not cleaned_corp_code.isdigit():
        raise ValueError(
            "Invalid corp_code. "
            f"Received: {raw_corp_code!r}. "
            "Expected exactly eight digits, such as 00126380."
        )

    return cleaned_corp_code


def resolve_report_codes(report_type: str) -> list[str]:
    """Translate a report_type string into one or more DART reprt_code values."""

    cleaned = str(report_type).strip().lower()

    if cleaned == "all":
        return list(REPORT_TYPE_CODES.values())

    if cleaned not in REPORT_TYPE_CODES:
        raise ValueError(
            f"Invalid report_type: {report_type!r}. "
            f"Expected one of {sorted(REPORT_TYPE_CODES)} or 'all'."
        )

    return [REPORT_TYPE_CODES[cleaned]]


def clean_account_row(
    row: dict[str, Any],
    bsns_year: str,
    reprt_code: str,
) -> dict[str, Any]:
    """Normalize one DART financial-statement line item."""

    return {
        "year": bsns_year,
        "report_type": REPORT_TYPE_LABELS.get(reprt_code, reprt_code),
        "fs_div": row.get("fs_div"),
        "fs_name": row.get("fs_nm"),
        "statement": row.get("sj_nm"),
        "account_id": row.get("account_id"),
        "account_name": row.get("account_nm"),
        "current_period": row.get("thstrm_nm"),
        "current_amount": row.get("thstrm_amount"),
        "prior_period": row.get("frmtrm_nm"),
        "prior_amount": row.get("frmtrm_amount"),
        "prior_prior_period": row.get("bfefrmtrm_nm"),
        "prior_prior_amount": row.get("bfefrmtrm_amount"),
        "currency": row.get("currency"),
    }


def normalize_date(date_value: str) -> str:
    """Return an 8-digit YYYYMMDD date string or raise a readable error."""

    cleaned = str(date_value).strip().strip("\"'").replace("-", "").replace(".", "").replace("/", "")

    if len(cleaned) != 8 or not cleaned.isdigit():
        raise ValueError(
            "Invalid date. "
            f"Received: {date_value!r}. "
            "Expected YYYYMMDD or YYYY-MM-DD, such as 20230101."
        )

    return cleaned


# Default lookback windows for DART endpoints that have no date
# parameter of their own. Each is tuned to how often that particular
# disclosure type is typically filed, rather than sharing one blanket
# window across unrelated 공시 types:
#   - 대량보유 상황보고 (5%-rule threshold crossings) are comparatively
#     rare/significant, so a longer default window surfaces more
#     meaningful context.
#   - 임원ㆍ주요주주 소유보고 covers routine day-to-day insider trades and
#     is filed far more often, so a shorter, 분기(quarter)-like window
#     keeps a no-date-range call from being swamped by volume.
MAJOR_HOLDING_DEFAULT_LOOKBACK_DAYS = 365
EXECUTIVE_OWNERSHIP_DEFAULT_LOOKBACK_DAYS = 90


def resolve_date_window(
    start_date: str | None,
    end_date: str | None,
    lookback_days: int,
) -> tuple[str, str]:
    """Fill in a missing start_date/end_date with a default lookback window.

    For DART endpoints with no date parameter of their own, a plain
    record-count limit can still reach arbitrarily far back in time for
    a company that files rarely. Defaulting to a recent time window
    instead (sized per disclosure type via lookback_days) keeps results
    scoped to "recent activity" rather than "some count of records from
    however long ago."
    """

    if start_date and end_date:
        return normalize_date(start_date), normalize_date(end_date)

    if start_date:
        cleaned_start = normalize_date(start_date)
        default_end = date.today()
        return cleaned_start, default_end.strftime("%Y%m%d")

    if end_date:
        cleaned_end = normalize_date(end_date)
        default_start = date.fromisoformat(
            f"{cleaned_end[:4]}-{cleaned_end[4:6]}-{cleaned_end[6:]}"
        ) - timedelta(days=lookback_days)
        return default_start.strftime("%Y%m%d"), cleaned_end

    today = date.today()
    default_start = today - timedelta(days=lookback_days)
    return default_start.strftime("%Y%m%d"), today.strftime("%Y%m%d")


def filter_and_limit_by_date(
    records: list[dict[str, Any]],
    date_key: str,
    start_date: str | None,
    end_date: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Filter records by an optional date range, then cap how many return.

    For DART endpoints that report full history with no date parameter
    of their own (e.g. majorstock.json, elestock.json), this applies the
    date filter client-side and enforces a result cap regardless, so a
    call without a date range can't return an unbounded number of rows.
    Records are sorted newest-first before truncating, so a capped
    result is always the most recent ones.

    Returns (limited_records, total_matching_before_limit, truncated).
    """

    def normalized(value: str | None) -> str:
        return (value or "").replace("-", "")

    filtered = [
        record
        for record in records
        if (not start_date or normalized(record.get(date_key)) >= start_date)
        and (not end_date or normalized(record.get(date_key)) <= end_date)
    ]

    filtered.sort(key=lambda record: normalized(record.get(date_key)), reverse=True)

    total_matching = len(filtered)
    truncated = total_matching > limit

    return filtered[:limit], total_matching, truncated


def resolve_disclosure_types(disclosure_type: str) -> list[tuple[str, str, str]]:
    """Translate a disclosure_type string into (key, endpoint, label) tuples."""

    cleaned = str(disclosure_type).strip().lower()

    if cleaned == "all":
        return [
            (key, info["endpoint"], info["label"])
            for key, info in SHAREHOLDER_RETURN_DISCLOSURE_TYPES.items()
        ]

    if cleaned not in SHAREHOLDER_RETURN_DISCLOSURE_TYPES:
        raise ValueError(
            f"Invalid disclosure_type: {disclosure_type!r}. "
            f"Expected one of {sorted(SHAREHOLDER_RETURN_DISCLOSURE_TYPES)} or 'all'."
        )

    info = SHAREHOLDER_RETURN_DISCLOSURE_TYPES[cleaned]
    return [(cleaned, info["endpoint"], info["label"])]


def clean_dividend_row(
    row: dict[str, Any],
    bsns_year: str,
    reprt_code: str,
) -> dict[str, Any]:
    """Normalize one 배당에 관한 사항 (dividend matters) row."""

    return {
        "year": bsns_year,
        "report_type": REPORT_TYPE_LABELS.get(reprt_code, reprt_code),
        "item": row.get("se"),
        "stock_kind": row.get("stock_knd"),
        "current_term": row.get("thstrm"),
        "prior_term": row.get("frmtrm"),
        "prior_prior_term": row.get("lwfr"),
        "settlement_date": row.get("stlm_dt"),
    }


def clean_major_shareholder_row(
    row: dict[str, Any],
    bsns_year: str,
    reprt_code: str,
) -> dict[str, Any]:
    """Normalize one 최대주주 현황 (major shareholder status) row."""

    return {
        "year": bsns_year,
        "report_type": REPORT_TYPE_LABELS.get(reprt_code, reprt_code),
        "shareholder_name": row.get("nm"),
        "relationship": row.get("relate"),
        "stock_kind": row.get("stock_knd"),
        "shares_at_period_start": row.get("bsis_posesn_stock_co"),
        "ownership_pct_at_period_start": row.get("bsis_posesn_stock_qota_rt"),
        "shares_at_period_end": row.get("trmend_posesn_stock_co"),
        "ownership_pct_at_period_end": row.get("trmend_posesn_stock_qota_rt"),
        "remarks": row.get("rm"),
        "settlement_date": row.get("stlm_dt"),
    }


def clean_major_shareholder_change_row(
    row: dict[str, Any],
    bsns_year: str,
    reprt_code: str,
) -> dict[str, Any]:
    """Normalize one 최대주주 변동현황 (major shareholder change) row."""

    return {
        "year": bsns_year,
        "report_type": REPORT_TYPE_LABELS.get(reprt_code, reprt_code),
        "change_date": row.get("change_on"),
        "major_shareholder_name": row.get("mxmm_shrholdr_nm"),
        "shares_held": row.get("posesn_stock_co"),
        "ownership_pct": row.get("qota_rt"),
        "change_reason": row.get("change_cause"),
        "remarks": row.get("rm"),
        "settlement_date": row.get("stlm_dt"),
    }


def clean_minority_shareholder_row(
    row: dict[str, Any],
    bsns_year: str,
    reprt_code: str,
) -> dict[str, Any]:
    """Normalize one 소액주주 현황 (minority shareholder status) row."""

    return {
        "year": bsns_year,
        "report_type": REPORT_TYPE_LABELS.get(reprt_code, reprt_code),
        "category": row.get("se"),
        "shareholder_count": row.get("shrholdr_co"),
        "total_shareholder_count": row.get("shrholdr_tot_co"),
        "shareholder_ratio_pct": row.get("shrholdr_rate"),
        "shares_held": row.get("hold_stock_co"),
        "total_shares": row.get("stock_tot_co"),
        "shares_held_ratio_pct": row.get("hold_stock_rate"),
        "settlement_date": row.get("stlm_dt"),
    }


async def fetch_yearly_report_data(
    endpoint: str,
    corp_code: str,
    start_year: int,
    end_year: int,
    report_type: str,
    row_mapper: Callable[[dict[str, Any], str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Call a DART periodic-report endpoint across a range of business years.

    Shared by tools that take corp_code, bsns_year, and reprt_code and
    return a "list" of rows for each year/report-type combination.
    """

    if start_year > end_year:
        raise ValueError("start_year must be less than or equal to end_year.")

    report_codes = resolve_report_codes(report_type)
    years = list(range(int(start_year), int(end_year) + 1))

    if len(years) * len(report_codes) > 40:
        raise ValueError(
            "That request would need more than 40 DART API calls. "
            "Narrow the year range or report_type to keep requests reasonable."
        )

    records: list[dict[str, Any]] = []
    periods_with_no_data: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    for year in years:
        for reprt_code in report_codes:
            period_label = {
                "year": str(year),
                "report_type": REPORT_TYPE_LABELS.get(reprt_code, reprt_code),
            }

            try:
                data = await call_dart_api(
                    endpoint=endpoint,
                    parameters={
                        "corp_code": corp_code,
                        "bsns_year": str(year),
                        "reprt_code": reprt_code,
                    },
                )
            except RuntimeError as exc:
                message = str(exc)
                if "DART API error 013" in message:
                    periods_with_no_data.append(period_label)
                else:
                    errors.append({**period_label, "error": message})
                continue

            for row in data.get("list", []):
                records.append(row_mapper(row, str(year), reprt_code))

    return {
        "records": records,
        "periods_with_no_data": periods_with_no_data,
        "errors": errors,
    }


async def call_dart_api(
    endpoint: str,
    parameters: dict[str, Any],
) -> dict[str, Any]:
    """Call an Open DART JSON endpoint."""

    api_key = require_dart_api_key()

    request_parameters = {
        "crtfc_key": api_key,
        **parameters,
    }

    url = f"{DART_API_BASE_URL}/{endpoint}"

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.get(
            url,
            params=request_parameters,
        )
        response.raise_for_status()
        data = response.json()

    if data.get("status") != "000":
        raise RuntimeError(
            f"DART API error {data.get('status')}: "
            f"{data.get('message', 'Unknown error')}"
        )

    return data


async def fetch_disclosure_document_lines(rcept_no: str) -> list[str]:
    """Download one disclosure's original document and return it as text lines.

    DART serves the original filing as a ZIP containing one UTF-8 HTML
    file per document.xml. This strips markup and returns non-empty
    lines, in order, for downstream text search or field extraction.
    """

    api_key = require_dart_api_key()

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.get(
            f"{DART_API_BASE_URL}/document.xml",
            params={"crtfc_key": api_key, "rcept_no": rcept_no},
        )
        response.raise_for_status()

    try:
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            raw_document = archive.read(archive.namelist()[0])
    except zipfile.BadZipFile as exc:
        try:
            error_root = ET.fromstring(response.content)
            status = error_root.findtext("status")
            message = error_root.findtext("message")
            raise RuntimeError(
                f"DART document error {status}: {message}"
            ) from exc
        except ET.ParseError:
            raise RuntimeError(
                "DART did not return a valid document ZIP file for "
                f"rcept_no {rcept_no!r}."
            ) from exc

    text = raw_document.decode("utf-8", errors="replace")
    text = re.sub(r"<style.*?</style>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<script.*?</script>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", "\n", text)

    return [line.strip() for line in text.splitlines() if line.strip()]


def normalize_disclosure_label(line: str) -> str:
    """Strip a leading '1. ' or '- ' marker so labels compare cleanly."""

    return re.sub(r"^(\d+\.\s*|-\s*)", "", line).strip()


def parse_sales_contract_fields(lines: list[str]) -> dict[str, str | None]:
    """Extract structured fields from a 단일판매ㆍ공급계약체결 document.

    Matches each known field label against the document's text lines and
    takes the line immediately following it as the value.
    """

    normalized_lines = [normalize_disclosure_label(line) for line in lines]
    fields: dict[str, str | None] = {
        key: None for _, key in SALES_CONTRACT_FIELD_ANCHORS
    }

    for index, label in enumerate(normalized_lines):
        if index + 1 >= len(lines):
            continue

        for anchor, key in SALES_CONTRACT_FIELD_ANCHORS:
            if label == anchor and fields[key] is None:
                fields[key] = lines[index + 1]
                break

    return fields


async def search_dart_disclosures_raw(
    corp_code: str,
    start_date: str,
    end_date: str,
    pblntf_ty: str | None,
    max_pages: int = 5,
) -> tuple[list[dict[str, Any]], int]:
    """Page through DART's disclosure search (list.json) and collect rows."""

    all_rows: list[dict[str, Any]] = []
    total_count = 0

    for page_no in range(1, max_pages + 1):
        parameters: dict[str, Any] = {
            "corp_code": corp_code,
            "bgn_de": start_date,
            "end_de": end_date,
            "page_no": str(page_no),
            "page_count": "100",
        }
        if pblntf_ty:
            parameters["pblntf_ty"] = pblntf_ty

        try:
            data = await call_dart_api(endpoint="list.json", parameters=parameters)
        except RuntimeError as exc:
            if "DART API error 013" in str(exc):
                break
            raise

        total_count = int(data.get("total_count") or 0)
        all_rows.extend(data.get("list", []))

        total_page = int(data.get("total_page") or 1)
        if page_no >= total_page:
            break

    return all_rows, total_count


async def load_company_codes(
    force_refresh: bool = False,
) -> list[dict[str, str]]:
    """Download and parse DART's complete company-code list."""

    global _company_cache

    if _company_cache is not None and not force_refresh:
        return _company_cache

    api_key = require_dart_api_key()

    async with httpx.AsyncClient(timeout=60.0) as client:
        response = await client.get(
            f"{DART_API_BASE_URL}/corpCode.xml",
            params={
                "crtfc_key": api_key,
            },
        )
        response.raise_for_status()

    try:
        zip_buffer = io.BytesIO(response.content)

        with zipfile.ZipFile(zip_buffer) as archive:
            xml_filenames = [
                filename
                for filename in archive.namelist()
                if filename.lower().endswith(".xml")
            ]

            if not xml_filenames:
                raise RuntimeError(
                    "The DART ZIP file did not contain an XML file."
                )

            xml_content = archive.read(xml_filenames[0])

    except zipfile.BadZipFile as exc:
        # DART may return an XML error instead of the expected ZIP file.
        try:
            error_root = ET.fromstring(response.content)
            status = error_root.findtext("status")
            message = error_root.findtext("message")

            raise RuntimeError(
                f"DART company-code error {status}: {message}"
            ) from exc

        except ET.ParseError:
            raise RuntimeError(
                "DART did not return a valid company-code ZIP file. "
                "Check your API key and network connection."
            ) from exc

    root = ET.fromstring(xml_content)

    companies: list[dict[str, str]] = []

    for item in root.findall("list"):
        company = {
            "corp_code": (item.findtext("corp_code") or "").strip(),
            "corp_name": (item.findtext("corp_name") or "").strip(),
            "stock_code": (item.findtext("stock_code") or "").strip(),
            "modify_date": (item.findtext("modify_date") or "").strip(),
        }

        if company["corp_code"] and company["corp_name"]:
            companies.append(company)

    _company_cache = companies

    return companies


@mcp.tool()
def test_connection(message: str) -> dict[str, str]:
    """Return a message to verify that the MCP server is working."""

    return {
        "status": "success",
        "received_message": message,
        "response": "The DART MCP server is running correctly.",
    }


@mcp.tool()
def check_dart_api_key() -> dict[str, str | bool]:
    """Check whether the DART API key was loaded without exposing it."""

    api_key_loaded = bool(DART_API_KEY)

    return {
        "api_key_loaded": api_key_loaded,
        "message": (
            "The DART API key was loaded successfully."
            if api_key_loaded
            else "The DART API key was not found."
        ),
    }


@mcp.tool()
async def search_company(
    query: str,
    listed_only: bool = True,
    limit: int = 10,
) -> dict[str, Any]:
    """Search DART companies by company name, stock code, or corp code.

    Args:
        query:
            A company name, six-digit stock code, or eight-digit DART
            corporation code. Examples: 삼성전자, 005930, 00126380.
        listed_only:
            When true, return only companies with a stock code.
        limit:
            Maximum number of results, between 1 and 50.
    """

    cleaned_query = str(query).strip().strip("\"'").lower()

    if not cleaned_query:
        raise ValueError("query cannot be empty.")

    if not 1 <= limit <= 50:
        raise ValueError("limit must be between 1 and 50.")

    companies = await load_company_codes()

    exact_matches: list[dict[str, str]] = []
    partial_matches: list[dict[str, str]] = []

    for company in companies:
        if listed_only and not company["stock_code"]:
            continue

        corp_name = company["corp_name"].lower()
        stock_code = company["stock_code"].lower()
        corp_code = company["corp_code"].lower()

        searchable_values = {
            corp_name,
            stock_code,
            corp_code,
        }

        if cleaned_query in searchable_values:
            exact_matches.append(company)

        elif (
            cleaned_query in corp_name
            or cleaned_query in stock_code
            or cleaned_query in corp_code
        ):
            partial_matches.append(company)

    results = (exact_matches + partial_matches)[:limit]

    return {
        "query": query,
        "listed_only": listed_only,
        "match_count": len(results),
        "results": results,
    }


@mcp.tool()
async def get_company_profile(
    corp_code: str,
) -> dict[str, Any]:
    """Get official company information from Open DART.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
    """

    raw_corp_code = str(corp_code).strip()
    cleaned_corp_code = raw_corp_code.strip("\"'")

    if (
        len(cleaned_corp_code) != 8
        or not cleaned_corp_code.isdigit()
    ):
        raise ValueError(
            "Invalid corp_code. "
            f"Received: {raw_corp_code!r}. "
            "Expected exactly eight digits, such as 00126380."
        )

    data = await call_dart_api(
        endpoint="company.json",
        parameters={
            "corp_code": cleaned_corp_code,
        },
    )

    return {
        "corp_code": data.get("corp_code"),
        "company_name": data.get("corp_name"),
        "company_name_english": data.get("corp_name_eng"),
        "stock_name": data.get("stock_name"),
        "stock_code": data.get("stock_code"),
        "ceo_name": data.get("ceo_nm"),
        "market_classification": data.get("corp_cls"),
        "business_registration_number": data.get("bizr_no"),
        "corporate_registration_number": data.get("jurir_no"),
        "address": data.get("adres"),
        "homepage": data.get("hm_url"),
        "investor_relations_homepage": data.get("ir_url"),
        "telephone": data.get("phn_no"),
        "fax": data.get("fax_no"),
        "industry_code": data.get("induty_code"),
        "establishment_date": data.get("est_dt"),
        "fiscal_year_end_month": data.get("acc_mt"),
    }


@mcp.tool()
async def get_company_profile_by_query(
    query: str,
) -> dict[str, Any]:
    """Find a listed company and return its DART company profile.

    Args:
        query:
            Exact company name, six-digit stock code, or eight-digit
            DART corporation code.
    """

    cleaned_query = str(query).strip().strip("\"'").lower()

    if not cleaned_query:
        raise ValueError("query cannot be empty.")

    companies = await load_company_codes()

    exact_matches: list[dict[str, str]] = []

    for company in companies:
        if not company["stock_code"]:
            continue

        if cleaned_query in {
            company["corp_name"].lower(),
            company["stock_code"].lower(),
            company["corp_code"].lower(),
        }:
            exact_matches.append(company)

    if not exact_matches:
        raise ValueError(
            f"No exact listed-company match was found for {query!r}. "
            "Use search_company first for partial-name searches."
        )

    if len(exact_matches) > 1:
        return {
            "status": "multiple_matches",
            "message": (
                "More than one exact match was found. "
                "Use search_company to choose a company."
            ),
            "matches": exact_matches,
        }

    matched_company = exact_matches[0]

    data = await call_dart_api(
        endpoint="company.json",
        parameters={
            "corp_code": matched_company["corp_code"],
        },
    )

    return {
        "matched_by": query,
        "corp_code": data.get("corp_code"),
        "company_name": data.get("corp_name"),
        "company_name_english": data.get("corp_name_eng"),
        "stock_name": data.get("stock_name"),
        "stock_code": data.get("stock_code"),
        "ceo_name": data.get("ceo_nm"),
        "market_classification": data.get("corp_cls"),
        "address": data.get("adres"),
        "homepage": data.get("hm_url"),
        "telephone": data.get("phn_no"),
        "industry_code": data.get("induty_code"),
        "establishment_date": data.get("est_dt"),
        "fiscal_year_end_month": data.get("acc_mt"),
    }


@mcp.tool()
async def get_financial_statements(
    corp_code: str,
    start_year: int,
    end_year: int,
    report_type: str = "annual",
) -> dict[str, Any]:
    """Get key financial-statement accounts for a company across a range of years.

    Uses Open DART's key-accounts endpoint (주요계정), which returns core
    figures such as total assets, total liabilities, total equity, revenue,
    operating profit, and net income, for both consolidated (CFS) and
    separate (OFS) financial statements.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_year:
            First business year to fetch (four digits), e.g. 2021.
        end_year:
            Last business year to fetch (four digits), e.g. 2023.
        report_type:
            "annual" (사업보고서), "half" (반기보고서), "q1" (1분기보고서),
            "q3" (3분기보고서), or "all" to fetch all four report types
            for each year.
    """

    cleaned_corp_code = validate_corp_code(corp_code)

    result = await fetch_yearly_report_data(
        endpoint="fnlttSinglAcnt.json",
        corp_code=cleaned_corp_code,
        start_year=start_year,
        end_year=end_year,
        report_type=report_type,
        row_mapper=clean_account_row,
    )

    return {
        "corp_code": cleaned_corp_code,
        "start_year": start_year,
        "end_year": end_year,
        "report_type": report_type,
        "record_count": len(result["records"]),
        **result,
    }


@mcp.tool()
async def get_full_financial_statement(
    corp_code: str,
    year: int,
    report_type: str = "annual",
    fs_div: str = "CFS",
) -> dict[str, Any]:
    """Get the complete financial statement (every line item) for one period.

    Uses Open DART's full-statement endpoint (전체 재무제표), which returns
    every line item in the balance sheet, income statement, and other
    statements for a single business year and report type.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        year:
            Business year to fetch (four digits), e.g. 2023.
        report_type:
            "annual" (사업보고서), "half" (반기보고서), "q1" (1분기보고서),
            or "q3" (3분기보고서).
        fs_div:
            "CFS" for consolidated financial statements (연결재무제표,
            default) or "OFS" for separate financial statements (별도/개별
            재무제표).
    """

    cleaned_corp_code = validate_corp_code(corp_code)

    report_codes = resolve_report_codes(report_type)
    if len(report_codes) != 1:
        raise ValueError(
            "report_type must be a single value for this tool: "
            f"one of {sorted(REPORT_TYPE_CODES)}."
        )
    reprt_code = report_codes[0]

    cleaned_fs_div = str(fs_div).strip().upper()
    if cleaned_fs_div not in FS_DIV_VALUES:
        raise ValueError(f"Invalid fs_div: {fs_div!r}. Expected 'CFS' or 'OFS'.")

    data = await call_dart_api(
        endpoint="fnlttSinglAcntAll.json",
        parameters={
            "corp_code": cleaned_corp_code,
            "bsns_year": str(year),
            "reprt_code": reprt_code,
            "fs_div": cleaned_fs_div,
        },
    )

    records = [
        clean_account_row(row, str(year), reprt_code) for row in data.get("list", [])
    ]

    return {
        "corp_code": cleaned_corp_code,
        "year": year,
        "report_type": REPORT_TYPE_LABELS.get(reprt_code, reprt_code),
        "fs_div": cleaned_fs_div,
        "record_count": len(records),
        "records": records,
    }


@mcp.tool()
async def get_major_shareholder_status(
    corp_code: str,
    start_year: int,
    end_year: int,
    report_type: str = "annual",
) -> dict[str, Any]:
    """Get major/largest-shareholder ownership status (최대주주 현황) across years.

    Uses Open DART's 최대주주 현황 endpoint, which lists each major
    shareholder's name, relationship to the company, and share ownership
    at the start and end of each reporting period.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_year:
            First business year to fetch (four digits), e.g. 2021.
        end_year:
            Last business year to fetch (four digits), e.g. 2023.
        report_type:
            "annual" (사업보고서), "half" (반기보고서), "q1" (1분기보고서),
            "q3" (3분기보고서), or "all" to fetch all four report types
            for each year.
    """

    cleaned_corp_code = validate_corp_code(corp_code)

    result = await fetch_yearly_report_data(
        endpoint="hyslrSttus.json",
        corp_code=cleaned_corp_code,
        start_year=start_year,
        end_year=end_year,
        report_type=report_type,
        row_mapper=clean_major_shareholder_row,
    )

    return {
        "corp_code": cleaned_corp_code,
        "start_year": start_year,
        "end_year": end_year,
        "report_type": report_type,
        "record_count": len(result["records"]),
        **result,
    }


@mcp.tool()
async def get_major_shareholder_changes(
    corp_code: str,
    start_year: int,
    end_year: int,
    report_type: str = "annual",
) -> dict[str, Any]:
    """Get changes in the largest shareholder (최대주주 변동현황) across years.

    Uses Open DART's 최대주주 변동현황 endpoint, which lists each date the
    largest shareholder changed, who the new largest shareholder was, and
    why.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_year:
            First business year to fetch (four digits), e.g. 2021.
        end_year:
            Last business year to fetch (four digits), e.g. 2023.
        report_type:
            "annual" (사업보고서), "half" (반기보고서), "q1" (1분기보고서),
            "q3" (3분기보고서), or "all" to fetch all four report types
            for each year.
    """

    cleaned_corp_code = validate_corp_code(corp_code)

    result = await fetch_yearly_report_data(
        endpoint="hyslrChgSttus.json",
        corp_code=cleaned_corp_code,
        start_year=start_year,
        end_year=end_year,
        report_type=report_type,
        row_mapper=clean_major_shareholder_change_row,
    )

    return {
        "corp_code": cleaned_corp_code,
        "start_year": start_year,
        "end_year": end_year,
        "report_type": report_type,
        "record_count": len(result["records"]),
        **result,
    }


@mcp.tool()
async def get_minority_shareholder_status(
    corp_code: str,
    start_year: int,
    end_year: int,
    report_type: str = "annual",
) -> dict[str, Any]:
    """Get minority/small shareholder status (소액주주 현황) across years.

    Uses Open DART's 소액주주 현황 endpoint, which reports the number of
    minority shareholders, their share of total shareholders, and the
    proportion of total shares they hold.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_year:
            First business year to fetch (four digits), e.g. 2021.
        end_year:
            Last business year to fetch (four digits), e.g. 2023.
        report_type:
            "annual" (사업보고서), "half" (반기보고서), "q1" (1분기보고서),
            "q3" (3분기보고서), or "all" to fetch all four report types
            for each year.
    """

    cleaned_corp_code = validate_corp_code(corp_code)

    result = await fetch_yearly_report_data(
        endpoint="mrhlSttus.json",
        corp_code=cleaned_corp_code,
        start_year=start_year,
        end_year=end_year,
        report_type=report_type,
        row_mapper=clean_minority_shareholder_row,
    )

    return {
        "corp_code": cleaned_corp_code,
        "start_year": start_year,
        "end_year": end_year,
        "report_type": report_type,
        "record_count": len(result["records"]),
        **result,
    }


@mcp.tool()
async def get_major_holding_reports(
    corp_code: str,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Get 5%-rule major shareholding disclosure reports (대량보유 상황보고).

    Uses Open DART's 대량보유 상황보고 endpoint, which lists every report
    filed under the "5% rule" whenever an investor's holding in the
    company crosses a disclosure threshold. DART returns this endpoint's
    full filing history in one call with no date parameter of its own,
    so date filtering and the result limit are both applied here after
    fetching.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_date:
            Optional start of a filing-date range, as YYYYMMDD or
            YYYY-MM-DD. When omitted, defaults to roughly the last year
            (365 days), since 대량보유 filings are relatively infrequent
            5%-rule events.
        end_date:
            Optional end of a filing-date range, as YYYYMMDD or
            YYYY-MM-DD. When omitted, defaults to today (or completes a
            roughly one-year window when only end_date is supplied).
        limit:
            Maximum number of filings to return, most recent first
            (default 50, max 200). Without start_date/end_date, this is
            what keeps a very active filer from returning thousands of
            rows in one call — narrow the date range to see more.
    """

    cleaned_corp_code = validate_corp_code(corp_code)
    cleaned_start_date, cleaned_end_date = resolve_date_window(
        start_date, end_date, MAJOR_HOLDING_DEFAULT_LOOKBACK_DAYS
    )

    if start_date and end_date and cleaned_start_date > cleaned_end_date:
        raise ValueError("start_date must be on or before end_date.")

    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200.")

    data = await call_dart_api(
        endpoint="majorstock.json",
        parameters={"corp_code": cleaned_corp_code},
    )

    all_records = [
        {
            "receipt_no": row.get("rcept_no"),
            "receipt_date": row.get("rcept_dt"),
            "company_name": row.get("corp_name"),
            "report_type": row.get("report_tp"),
            "representative_reporter": row.get("repror"),
            "shares_held": row.get("stkqy"),
            "shares_held_change": row.get("stkqy_irds"),
            "ownership_pct": row.get("stkrt"),
            "ownership_pct_change": row.get("stkrt_irds"),
            "contracted_shares": row.get("ctr_stkqy"),
            "contracted_ownership_pct": row.get("ctr_stkrt"),
            "report_reason": row.get("report_resn"),
        }
        for row in data.get("list", [])
    ]

    records, total_matching, truncated = filter_and_limit_by_date(
        all_records, "receipt_date", cleaned_start_date, cleaned_end_date, limit
    )

    return {
        "corp_code": cleaned_corp_code,
        "start_date": cleaned_start_date,
        "end_date": cleaned_end_date,
        "total_filed": len(all_records),
        "total_matching": total_matching,
        "record_count": len(records),
        "truncated": truncated,
        "records": records,
    }


@mcp.tool()
async def get_executive_ownership_reports(
    corp_code: str,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Get executive/major-shareholder stock ownership reports (임원ㆍ주요주주 소유보고).

    Uses Open DART's 임원ㆍ주요주주 소유보고 endpoint, which lists ownership
    reports filed by company executives and major (10%+) shareholders
    whenever their holdings change. DART returns this endpoint's full
    filing history in one call with no date parameter of its own, so
    date filtering and the result limit are both applied here after
    fetching. Active large-cap companies can have thousands of these
    filings, so the default limit keeps a call without a date range
    from returning all of them at once.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_date:
            Optional start of a filing-date range, as YYYYMMDD or
            YYYY-MM-DD. When omitted, defaults to roughly the last
            3 months (90 days), since this endpoint covers frequent,
            routine insider-ownership filings.
        end_date:
            Optional end of a filing-date range, as YYYYMMDD or
            YYYY-MM-DD. When omitted, defaults to today (or completes a
            roughly three-month window when only end_date is supplied).
        limit:
            Maximum number of filings to return, most recent first
            (default 50, max 200). Narrow the date range to see more
            than the most recent filings.
    """

    cleaned_corp_code = validate_corp_code(corp_code)
    cleaned_start_date, cleaned_end_date = resolve_date_window(
        start_date, end_date, EXECUTIVE_OWNERSHIP_DEFAULT_LOOKBACK_DAYS
    )

    if start_date and end_date and cleaned_start_date > cleaned_end_date:
        raise ValueError("start_date must be on or before end_date.")

    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200.")

    data = await call_dart_api(
        endpoint="elestock.json",
        parameters={"corp_code": cleaned_corp_code},
    )

    all_records = [
        {
            "receipt_no": row.get("rcept_no"),
            "receipt_date": row.get("rcept_dt"),
            "company_name": row.get("corp_name"),
            "reporter_name": row.get("repror"),
            "is_registered_executive": row.get("isu_exctv_rgist_at"),
            "executive_position": row.get("isu_exctv_ofcps"),
            "major_shareholder_status": row.get("isu_main_shrholdr"),
            "shares_held": row.get("sp_stock_lmp_cnt"),
            "shares_held_change": row.get("sp_stock_lmp_irds_cnt"),
            "ownership_pct": row.get("sp_stock_lmp_rate"),
            "ownership_pct_change": row.get("sp_stock_lmp_irds_rate"),
        }
        for row in data.get("list", [])
    ]

    records, total_matching, truncated = filter_and_limit_by_date(
        all_records, "receipt_date", cleaned_start_date, cleaned_end_date, limit
    )

    return {
        "corp_code": cleaned_corp_code,
        "start_date": cleaned_start_date,
        "end_date": cleaned_end_date,
        "total_filed": len(all_records),
        "total_matching": total_matching,
        "record_count": len(records),
        "truncated": truncated,
        "records": records,
    }


@mcp.tool()
async def get_shareholder_return_disclosures(
    corp_code: str,
    start_date: str,
    end_date: str,
    disclosure_type: str = "all",
) -> dict[str, Any]:
    """Get shareholder-return-related disclosure decisions over a date range.

    Uses Open DART's 주요사항보고서 주요정보 (major matters report) endpoints
    to fetch board decisions on capital increases, capital reductions, and
    treasury stock (buyback) activity, filed within a given date range.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_date:
            Start of the search range (first filing date to include),
            as YYYYMMDD or YYYY-MM-DD, e.g. 20230101.
        end_date:
            End of the search range (last filing date to include),
            as YYYYMMDD or YYYY-MM-DD, e.g. 20231231.
        disclosure_type:
            One of:
              "paid_capital_increase" (유상증자 결정),
              "free_capital_increase" (무상증자 결정),
              "paid_free_capital_increase" (유무상증자 결정),
              "capital_reduction" (감자 결정),
              "treasury_stock_acquisition" (자기주식 취득 결정),
              "treasury_stock_disposal" (자기주식 처분 결정),
              "treasury_trust_contract" (자기주식취득 신탁계약 체결 결정),
              "treasury_trust_termination" (자기주식취득 신탁계약 해지 결정),
              or "all" (default) to fetch every type in one call.
    """

    cleaned_corp_code = validate_corp_code(corp_code)
    cleaned_start_date = normalize_date(start_date)
    cleaned_end_date = normalize_date(end_date)

    if cleaned_start_date > cleaned_end_date:
        raise ValueError("start_date must be on or before end_date.")

    disclosure_types = resolve_disclosure_types(disclosure_type)

    records: list[dict[str, Any]] = []
    types_with_no_data: list[str] = []
    errors: list[dict[str, str]] = []

    for key, endpoint, label in disclosure_types:
        try:
            data = await call_dart_api(
                endpoint=endpoint,
                parameters={
                    "corp_code": cleaned_corp_code,
                    "bgn_de": cleaned_start_date,
                    "end_de": cleaned_end_date,
                },
            )
        except RuntimeError as exc:
            message = str(exc)
            if "DART API error 013" in message:
                types_with_no_data.append(label)
            else:
                errors.append({"disclosure_type": label, "error": message})
            continue

        for row in data.get("list", []):
            common_keys = {"rcept_no", "corp_cls", "corp_code", "corp_name"}
            records.append(
                {
                    "disclosure_type": label,
                    "disclosure_type_key": key,
                    "receipt_no": row.get("rcept_no"),
                    "corp_class": row.get("corp_cls"),
                    "corp_code": row.get("corp_code"),
                    "corp_name": row.get("corp_name"),
                    "details": {
                        k: v for k, v in row.items() if k not in common_keys
                    },
                }
            )

    records.sort(key=lambda record: record["receipt_no"] or "")

    return {
        "corp_code": cleaned_corp_code,
        "start_date": cleaned_start_date,
        "end_date": cleaned_end_date,
        "disclosure_type": disclosure_type,
        "record_count": len(records),
        "records": records,
        "types_with_no_data": types_with_no_data,
        "errors": errors,
    }


@mcp.tool()
async def get_dividend_info(
    corp_code: str,
    start_year: int,
    end_year: int,
    report_type: str = "annual",
) -> dict[str, Any]:
    """Get dividend-related figures (배당에 관한 사항) across a range of years.

    Uses Open DART's 배당에 관한 사항 endpoint, which reports per-share
    face value, net income, earnings per share, total cash/stock dividend
    amounts, dividend payout ratio, dividend yield, and dividend per
    share for the current period and the two prior periods.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_year:
            First business year to fetch (four digits), e.g. 2021.
        end_year:
            Last business year to fetch (four digits), e.g. 2023.
        report_type:
            "annual" (사업보고서), "half" (반기보고서), "q1" (1분기보고서),
            "q3" (3분기보고서), or "all" to fetch all four report types
            for each year.
    """

    cleaned_corp_code = validate_corp_code(corp_code)

    result = await fetch_yearly_report_data(
        endpoint="alotMatter.json",
        corp_code=cleaned_corp_code,
        start_year=start_year,
        end_year=end_year,
        report_type=report_type,
        row_mapper=clean_dividend_row,
    )

    return {
        "corp_code": cleaned_corp_code,
        "start_year": start_year,
        "end_year": end_year,
        "report_type": report_type,
        "record_count": len(result["records"]),
        **result,
    }


@mcp.tool()
async def search_disclosures(
    corp_code: str,
    start_date: str,
    end_date: str,
    pblntf_ty: str | None = None,
    keyword: str | None = None,
) -> dict[str, Any]:
    """Search DART disclosure filings (공시검색) within a date range.

    Uses Open DART's general disclosure search endpoint. Returns filing
    metadata (title, date, receipt number) only; use
    get_disclosure_document_text with a result's receipt_no to read a
    specific filing's content.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_date:
            Start of the search range, as YYYYMMDD or YYYY-MM-DD.
        end_date:
            End of the search range, as YYYYMMDD or YYYY-MM-DD.
        pblntf_ty:
            Optional disclosure category to filter by: "A" (정기공시),
            "B" (주요사항보고), "C" (발행공시), "D" (지분공시),
            "E" (기타공시), "F" (외부감사관련), "G" (펀드공시),
            "H" (자산유동화), "I" (거래소공시), or "J" (공정위공시).
        keyword:
            Optional substring to match against each filing's report
            title (report_nm), applied after fetching from DART since
            the API itself has no title-search parameter.
    """

    cleaned_corp_code = validate_corp_code(corp_code)
    cleaned_start_date = normalize_date(start_date)
    cleaned_end_date = normalize_date(end_date)

    if cleaned_start_date > cleaned_end_date:
        raise ValueError("start_date must be on or before end_date.")

    cleaned_pblntf_ty = None
    if pblntf_ty:
        cleaned_pblntf_ty = str(pblntf_ty).strip().upper()
        if cleaned_pblntf_ty not in DISCLOSURE_CATEGORY_CODES:
            raise ValueError(
                f"Invalid pblntf_ty: {pblntf_ty!r}. "
                f"Expected one of {sorted(DISCLOSURE_CATEGORY_CODES)}."
            )

    rows, total_count = await search_dart_disclosures_raw(
        corp_code=cleaned_corp_code,
        start_date=cleaned_start_date,
        end_date=cleaned_end_date,
        pblntf_ty=cleaned_pblntf_ty,
    )

    cleaned_keyword = keyword.strip() if keyword else None

    records = []
    for row in rows:
        report_name = (row.get("report_nm") or "").strip()
        if cleaned_keyword and cleaned_keyword not in report_name:
            continue

        records.append(
            {
                "receipt_no": row.get("rcept_no"),
                "receipt_date": row.get("rcept_dt"),
                "corp_code": row.get("corp_code"),
                "corp_name": row.get("corp_name"),
                "report_name": report_name,
                "filer_name": row.get("flr_nm"),
                "remarks": row.get("rm"),
            }
        )

    return {
        "corp_code": cleaned_corp_code,
        "start_date": cleaned_start_date,
        "end_date": cleaned_end_date,
        "pblntf_ty": cleaned_pblntf_ty,
        "keyword": keyword,
        "total_available": total_count,
        "record_count": len(records),
        "records": records,
    }


@mcp.tool()
async def get_disclosure_document_text(rcept_no: str) -> dict[str, Any]:
    """Get the plain-text content of one DART disclosure document.

    Downloads the original filing (원문) for a receipt number and
    strips HTML markup, so the content can be read directly. Useful for
    reading the details of any filing found via search_disclosures.

    Args:
        rcept_no:
            The 14-digit disclosure receipt number (접수번호), as
            returned by search_disclosures or other DART tools.
    """

    cleaned_rcept_no = str(rcept_no).strip().strip("\"'")

    if len(cleaned_rcept_no) != 14 or not cleaned_rcept_no.isdigit():
        raise ValueError(
            "Invalid rcept_no. "
            f"Received: {rcept_no!r}. "
            "Expected exactly 14 digits, such as 20241219800118."
        )

    lines = await fetch_disclosure_document_lines(cleaned_rcept_no)
    text = "\n".join(lines)

    max_characters = 20000
    truncated = len(text) > max_characters

    return {
        "rcept_no": cleaned_rcept_no,
        "character_count": len(text),
        "truncated": truncated,
        "text": text[:max_characters],
    }


@mcp.tool()
async def get_sales_contract_disclosures(
    corp_code: str,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    """Get single sale/supply contract disclosures (단일판매ㆍ공급계약체결).

    Finds every 단일판매ㆍ공급계약체결 filing for a company in a date
    range and reads each one to extract the contract amount, the
    contract period (start/end dates), the counterparty, and related
    details — useful for tracking order backlog (수주잔고) from
    disclosed sales contracts. This disclosure type has no structured
    JSON API in Open DART, so each filing's original document is
    downloaded and parsed.

    Args:
        corp_code:
            The company's eight-digit Open DART corporation code.
            Samsung Electronics is 00126380.
        start_date:
            Start of the search range (filing date), as YYYYMMDD or
            YYYY-MM-DD.
        end_date:
            End of the search range (filing date), as YYYYMMDD or
            YYYY-MM-DD.
    """

    cleaned_corp_code = validate_corp_code(corp_code)
    cleaned_start_date = normalize_date(start_date)
    cleaned_end_date = normalize_date(end_date)

    if cleaned_start_date > cleaned_end_date:
        raise ValueError("start_date must be on or before end_date.")

    rows, _total_count = await search_dart_disclosures_raw(
        corp_code=cleaned_corp_code,
        start_date=cleaned_start_date,
        end_date=cleaned_end_date,
        pblntf_ty="I",
        max_pages=10,
    )

    matches = [row for row in rows if "단일판매" in (row.get("report_nm") or "")]
    matches.sort(key=lambda row: row.get("rcept_dt") or "")

    max_documents = 30
    truncated = len(matches) > max_documents
    matches = matches[-max_documents:] if truncated else matches

    semaphore = asyncio.Semaphore(5)

    async def fetch_and_parse(row: dict[str, Any]) -> dict[str, Any]:
        report_name = (row.get("report_nm") or "").strip()
        rcept_no = row.get("rcept_no")

        record: dict[str, Any] = {
            "receipt_no": rcept_no,
            "receipt_date": row.get("rcept_dt"),
            "report_name": report_name,
            "is_correction": report_name.startswith("[기재정정]"),
            "corp_name": row.get("corp_name"),
        }

        async with semaphore:
            try:
                lines = await fetch_disclosure_document_lines(rcept_no)
                record.update(parse_sales_contract_fields(lines))
                record["parse_error"] = None
            except Exception as exc:  # noqa: BLE001 - surface any fetch/parse failure per-record
                record["parse_error"] = str(exc)

        return record

    records = await asyncio.gather(*(fetch_and_parse(row) for row in matches))

    return {
        "corp_code": cleaned_corp_code,
        "start_date": cleaned_start_date,
        "end_date": cleaned_end_date,
        "record_count": len(records),
        "records": records,
        "truncated": truncated,
        "truncation_note": (
            f"More than {max_documents} matching filings were found; only the "
            f"{max_documents} most recent are included. Narrow the date range "
            "to see earlier ones."
            if truncated
            else None
        ),
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
