from __future__ import annotations

import asyncio
import math
import os
import re
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from mcp.server import MCPServer


# Load values from the local .env file.
load_dotenv(Path(__file__).with_name(".env"))

TOSS_CLIENT_ID = os.getenv("TOSS_CLIENT_ID")
TOSS_CLIENT_SECRET = os.getenv("TOSS_CLIENT_SECRET")
TOSS_API_BASE_URL = "https://openapi.tossinvest.com"


def redact_secrets(text: str) -> str:
    """Strip known credential/token values out of text before it reaches an error message.

    Toss's OAuth2/API error bodies occasionally echo back submitted request
    fields, and a successful-looking token response could contain other
    sensitive fields alongside a missing access_token. Both get surfaced in
    TossAPIError messages, so redact anything that matches a live secret
    before it's included.
    """

    redacted = text
    for secret in (TOSS_CLIENT_SECRET, TOSS_CLIENT_ID, _token_cache.get("access_token")):
        if secret:
            redacted = redacted.replace(secret, "***REDACTED***")
    return redacted

# Symbols are plain tickers with no market prefix, e.g. "005930" (KRX) or
# "AAPL" (US). The API accepts comma-separated lists of up to 200 symbols
# for the batch endpoints.
SYMBOL_PATTERN = re.compile(r"^[A-Za-z0-9.,\-]+$")

# Single cap, reused everywhere something could grow unbounded: symbols per
# request and items returned in any list-shaped response (holdings, trades,
# candles, ...). Keeping one constant means "raise the limit" is a one-line change.
MAX_LIST_ITEMS = 200
MAX_SYMBOLS_PER_REQUEST = MAX_LIST_ITEMS

# Shared request retry bounds. A 429 is a gateway-level rejection, so the
# request was not processed and is safe to resend, including for order POSTs.
TOSS_REQUEST_MAX_ATTEMPTS = 3
TOSS_429_RETRY_AFTER_DEFAULT = 1.0
TOSS_429_RETRY_AFTER_MAX = 30.0

mcp = MCPServer("Toss Securities Market Data MCP Server")

# In-memory OAuth2 client-credentials token cache. Toss does not issue
# refresh tokens, so an expired/near-expired token is simply re-fetched.
_token_cache: dict[str, Any] = {"access_token": None, "expires_at": 0.0}
_token_lock = asyncio.Lock()


class TossAPIError(RuntimeError):
    """A Toss Open API / OAuth2 call failed.

    Carries the failing path, HTTP status, and Toss's own error code/message/
    requestId and structured error data (when present) as separate attributes,
    so a caller can act on them programmatically instead of parsing a free-text
    message.
    """

    def __init__(
        self,
        *,
        path: str,
        status_code: int | None,
        error_code: str | None,
        error_message: str | None,
        request_id: str | None = None,
        raw_body: str = "",
        error_data: dict[str, Any] | None = None,
        ambiguous_outcome: bool = False,
        reconciled_orders: list[dict[str, Any]] | None = None,
        client_order_id: str | None = None,
        reconciliation_error_type: str | None = None,
    ) -> None:
        self.path = path
        self.status_code = status_code
        self.error_code = error_code
        self.error_message = error_message
        self.request_id = request_id
        self.raw_body = redact_secrets(raw_body)
        self.error_data = error_data
        self.ambiguous_outcome = ambiguous_outcome
        self.reconciled_orders = reconciled_orders
        self.client_order_id = client_order_id
        self.reconciliation_error_type = reconciliation_error_type

        parts = [f"[Toss API error] {path}"]

        if status_code is not None:
            parts.append(f"HTTP {status_code}")
        if error_code:
            parts.append(f"code={error_code}")
        if error_message:
            parts.append(f"message={error_message!r}")
        if request_id:
            parts.append(f"requestId={request_id}")
        if not error_code and not error_message and self.raw_body:
            parts.append(f"body={self.raw_body[:300]!r}")

        super().__init__(" | ".join(parts))


def parse_toss_error(path: str, response: httpx.Response) -> TossAPIError:
    """Build a TossAPIError from a Toss API or OAuth2 error response body."""

    error_code: str | None = None
    error_message: str | None = None
    request_id: str | None = None
    error_data: dict[str, Any] | None = None

    try:
        body = response.json()
    except ValueError:
        body = None

    if isinstance(body, dict):
        error_field = body.get("error")

        if isinstance(error_field, dict):
            # Market/account API error envelope:
            # {"error": {"requestId", "code", "message", "data"}}
            error_code = error_field.get("code")
            error_message = error_field.get("message")
            request_id = error_field.get("requestId")
            data = error_field.get("data")
            if isinstance(data, dict):
                error_data = data

            if data:
                error_message = f"{error_message} (data={data})" if error_message else f"data={data}"

        elif isinstance(error_field, str):
            # OAuth2 error shape: {"error": "invalid_client", "error_description": "..."}
            error_code = error_field
            error_message = body.get("error_description")

    return TossAPIError(
        path=path,
        status_code=response.status_code,
        error_code=error_code,
        error_message=error_message,
        request_id=request_id,
        raw_body=response.text,
        error_data=error_data,
    )


def truncate_list(items: Any, *, limit: int = MAX_LIST_ITEMS) -> tuple[Any, bool]:
    """Cap a list-shaped result at `limit` items; report whether anything was cut."""

    if isinstance(items, list) and len(items) > limit:
        return items[:limit], True

    return items, False


def require_toss_credentials() -> tuple[str, str]:
    """Return (client_id, client_secret) or raise a readable error."""

    if not TOSS_CLIENT_ID or not TOSS_CLIENT_SECRET:
        raise RuntimeError(
            "TOSS_CLIENT_ID / TOSS_CLIENT_SECRET was not found. "
            "Check that your .env file contains "
            "TOSS_CLIENT_ID=your_client_id and TOSS_CLIENT_SECRET=your_client_secret "
            "(issued at https://developers.tossinvest.com after your Open API "
            "application is approved)."
        )

    return TOSS_CLIENT_ID, TOSS_CLIENT_SECRET


async def get_access_token() -> str:
    """Return a cached OAuth2 access token, fetching a new one if needed."""

    async with _token_lock:
        now = time.time()

        if _token_cache["access_token"] and now < _token_cache["expires_at"] - 60:
            return _token_cache["access_token"]

        client_id, client_secret = require_toss_credentials()

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"{TOSS_API_BASE_URL}/oauth2/token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
        except httpx.RequestError as exc:
            raise TossAPIError(
                path="/oauth2/token",
                status_code=None,
                error_code="network-error",
                error_message=str(exc),
            ) from exc

        if response.status_code >= 400:
            raise parse_toss_error("/oauth2/token", response)

        payload = response.json()
        access_token = payload.get("access_token")
        expires_in = payload.get("expires_in", 3600)

        if not access_token:
            safe_fields = sorted(k for k in payload if k != "access_token") if isinstance(payload, dict) else []
            raise TossAPIError(
                path="/oauth2/token",
                status_code=response.status_code,
                error_code="missing-access-token",
                error_message=(
                    "Response had no access_token field. "
                    f"Other fields present: {safe_fields}"
                ),
            )

        _token_cache["access_token"] = access_token
        _token_cache["expires_at"] = now + float(expires_in)

        return access_token


def _retry_after_header_seconds(response: httpx.Response) -> float:
    """Return a bounded integer Retry-After header value for a 429 response."""

    raw_value = response.headers.get("Retry-After")
    if raw_value is None:
        return TOSS_429_RETRY_AFTER_DEFAULT

    cleaned_value = raw_value.strip()
    if not re.fullmatch(r"[0-9]+", cleaned_value):
        return TOSS_429_RETRY_AFTER_DEFAULT

    try:
        seconds = int(cleaned_value)
    except ValueError:
        return TOSS_429_RETRY_AFTER_DEFAULT

    return float(min(seconds, int(TOSS_429_RETRY_AFTER_MAX)))


async def toss_get(
    path: str,
    params: dict[str, Any] | None = None,
    account_seq: str | None = None,
) -> Any:
    """Call a Toss Securities Open API GET endpoint with bounded retries.

    account_seq, when given, is sent as the X-Tossinvest-Account header
    required by account/asset endpoints (holdings, buying-power, ...).
    Raises TossAPIError, tagged with this exact path, on any non-2xx
    response or network failure.
    """

    token_refresh_attempted = False

    for attempt in range(TOSS_REQUEST_MAX_ATTEMPTS):
        token = await get_access_token()
        headers = {"Authorization": f"Bearer {token}"}

        if account_seq is not None:
            headers["X-Tossinvest-Account"] = account_seq

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    f"{TOSS_API_BASE_URL}{path}",
                    params=params,
                    headers=headers,
                )
        except httpx.RequestError as exc:
            raise TossAPIError(
                path=path,
                status_code=None,
                error_code="network-error",
                error_message=str(exc),
            ) from exc

        if response.status_code == 401 and not token_refresh_attempted:
            # Token may have expired or been revoked between calls; drop the
            # cache and retry once with a freshly issued token.
            _token_cache["access_token"] = None
            token_refresh_attempted = True
            continue

        # Live concurrency stress testing exposed real 429 responses. The
        # official OpenAPI spec says every endpoint signals this condition via
        # an integer Retry-After header, including read-only GETs and order POSTs.
        if response.status_code == 429 and attempt < TOSS_REQUEST_MAX_ATTEMPTS - 1:
            await asyncio.sleep(_retry_after_header_seconds(response))
            continue

        if response.status_code >= 400:
            raise parse_toss_error(path, response)

        return response.json()

    raise parse_toss_error(path, response)


async def toss_post(
    path: str,
    body: dict[str, Any] | None = None,
    account_seq: str | None = None,
) -> Any:
    """Call a Toss Securities Open API JSON POST endpoint with bounded retries."""

    token_refresh_attempted = False

    for attempt in range(TOSS_REQUEST_MAX_ATTEMPTS):
        token = await get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        if account_seq is not None:
            headers["X-Tossinvest-Account"] = account_seq

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"{TOSS_API_BASE_URL}{path}",
                    json=body,
                    headers=headers,
                )
        except httpx.RequestError as exc:
            raise TossAPIError(
                path=path,
                status_code=None,
                error_code="network-error",
                error_message=str(exc),
            ) from exc

        if response.status_code == 401 and not token_refresh_attempted:
            _token_cache["access_token"] = None
            token_refresh_attempted = True
            continue

        # See toss_get: this applies uniformly to every Toss endpoint, and
        # Retry-After is an HTTP header rather than the JSON error data field.
        if response.status_code == 429 and attempt < TOSS_REQUEST_MAX_ATTEMPTS - 1:
            await asyncio.sleep(_retry_after_header_seconds(response))
            continue

        if response.status_code >= 400:
            raise parse_toss_error(path, response)

        return response.json()

    raise parse_toss_error(path, response)


def normalize_symbols(symbols: str, *, max_symbols: int = MAX_SYMBOLS_PER_REQUEST) -> str:
    """Return a cleaned, validated comma-separated symbol string."""

    cleaned = str(symbols).strip().strip("\"'").upper().replace(" ", "")

    if not cleaned:
        raise ValueError("symbols cannot be empty.")

    if not SYMBOL_PATTERN.match(cleaned):
        raise ValueError(
            f"Invalid symbols: {symbols!r}. "
            "Expected letters, digits, '.', '-' and ',' only, e.g. '005930' or '005930,AAPL'."
        )

    symbol_list = cleaned.split(",")

    if len(symbol_list) > max_symbols:
        raise ValueError(f"A maximum of {max_symbols} symbols can be requested at once.")

    return cleaned


def normalize_account_seq(account_seq: int | str) -> str:
    """Return a validated numeric accountSeq (from get_accounts()) as a string."""

    cleaned = str(account_seq).strip().strip("\"'")

    if not cleaned.isdigit():
        raise ValueError(
            f"Invalid account_seq: {account_seq!r}. "
            "Expected the numeric accountSeq returned by get_accounts()."
        )

    return cleaned


VALID_CURRENCIES = {"KRW", "USD"}
VALID_MARKETS = {"KR", "US"}


def unwrap_result(payload: Any) -> Any:
    """Unwrap Toss's {'result': [...]} / {'data': [...]} response envelope, if present."""

    if isinstance(payload, dict):
        for key in ("result", "data"):
            if key in payload:
                return payload[key]

    return payload


@mcp.tool()
def test_connection(message: str) -> dict[str, str]:
    """Return a message to verify that the MCP server process is working."""

    return {
        "status": "success",
        "received_message": message,
        "response": "The Toss Securities market-data MCP server is running correctly.",
    }


@mcp.tool()
def check_toss_api_credentials() -> dict[str, str | bool]:
    """Check whether TOSS_CLIENT_ID / TOSS_CLIENT_SECRET were loaded, without exposing them."""

    credentials_loaded = bool(TOSS_CLIENT_ID and TOSS_CLIENT_SECRET)

    return {
        "credentials_loaded": credentials_loaded,
        "message": (
            "Toss client_id/client_secret were loaded successfully."
            if credentials_loaded
            else "TOSS_CLIENT_ID / TOSS_CLIENT_SECRET were not found in .env."
        ),
    }


@mcp.tool()
async def get_stock_info(symbols: str) -> dict[str, Any]:
    """Look up basic info (name, market, currency, status, shares outstanding...) for symbols.

    Args:
        symbols:
            Comma-separated ticker symbols, up to 200. No market prefix.
            Examples: '005930' (Samsung Electronics, KRX), '005930,AAPL'.
    """

    cleaned_symbols = normalize_symbols(symbols)
    payload = await toss_get("/api/v1/stocks", params={"symbols": cleaned_symbols})
    results, truncated = truncate_list(unwrap_result(payload))

    return {
        "symbols": cleaned_symbols,
        "count": len(results) if isinstance(results, list) else None,
        "truncated": truncated,
        "results": results,
    }


@mcp.tool()
async def get_current_price(symbols: str) -> dict[str, Any]:
    """Get the current (last-traded) price for one or more symbols. (현재가 조회)

    Args:
        symbols:
            Comma-separated ticker symbols, up to 200. No market prefix.
            Examples: '005930,000660' (KRX) or 'AAPL,MSFT' (US).
    """

    cleaned_symbols = normalize_symbols(symbols)
    payload = await toss_get("/api/v1/prices", params={"symbols": cleaned_symbols})
    results, truncated = truncate_list(unwrap_result(payload))

    return {
        "symbols": cleaned_symbols,
        "count": len(results) if isinstance(results, list) else None,
        "truncated": truncated,
        "prices": results,
    }


@mcp.tool()
async def get_orderbook(symbol: str) -> dict[str, Any]:
    """Get the current bid/ask order book for a single symbol. (호가 조회)

    Args:
        symbol:
            A single ticker symbol, no market prefix, e.g. '005930' (KRX)
            or 'AAPL' (US). Only one symbol is accepted per call.
    """

    cleaned_symbol = normalize_symbols(symbol, max_symbols=1)

    if "," in cleaned_symbol:
        raise ValueError("get_orderbook accepts exactly one symbol, not a comma-separated list.")

    payload = await toss_get("/api/v1/orderbook", params={"symbol": cleaned_symbol})
    orderbook = unwrap_result(payload)
    truncated = False

    if isinstance(orderbook, dict):
        for side in ("asks", "bids"):
            if isinstance(orderbook.get(side), list):
                orderbook[side], side_truncated = truncate_list(orderbook[side])
                truncated = truncated or side_truncated

    return {
        "symbol": cleaned_symbol,
        "truncated": truncated,
        "orderbook": orderbook,
    }


@mcp.tool()
async def get_recent_trades(symbol: str, count: int = 20) -> dict[str, Any]:
    """Get the most recent executed trades (체결) for a single symbol.

    Args:
        symbol:
            A single ticker symbol, no market prefix, e.g. '005930' (KRX)
            or 'AAPL' (US). Only one symbol is accepted per call.
        count:
            Number of recent trades to return, between 1 and 50.
    """

    cleaned_symbol = normalize_symbols(symbol, max_symbols=1)

    if "," in cleaned_symbol:
        raise ValueError("get_recent_trades accepts exactly one symbol, not a comma-separated list.")

    if not 1 <= count <= 50:
        raise ValueError("count must be between 1 and 50.")

    payload = await toss_get(
        "/api/v1/trades",
        params={"symbol": cleaned_symbol, "count": count},
    )
    results, truncated = truncate_list(unwrap_result(payload))

    return {
        "symbol": cleaned_symbol,
        "count": len(results) if isinstance(results, list) else None,
        "truncated": truncated,
        "trades": results,
    }


VALID_CANDLE_INTERVALS = {"1m", "1d"}


@mcp.tool()
async def get_candles(
    symbol: str,
    interval: str = "1d",
    count: int = 100,
    before: str | None = None,
    adjusted: bool = True,
) -> dict[str, Any]:
    """Get OHLCV candle-chart data for a single symbol. (캔들 차트 조회)

    Args:
        symbol:
            A single ticker symbol, no market prefix, e.g. '005930' (KRX)
            or 'AAPL' (US). Only one symbol is accepted per call.
        interval:
            Candle interval: '1m' (1-minute) or '1d' (daily).
        count:
            Number of candles to return, between 1 and 200.
        before:
            Optional cursor (from a previous response's 'nextBefore') to
            page further back in time. Omit for the most recent candles.
        adjusted:
            Whether prices should be adjusted for splits/dividends.
    """

    cleaned_symbol = normalize_symbols(symbol, max_symbols=1)

    if "," in cleaned_symbol:
        raise ValueError("get_candles accepts exactly one symbol, not a comma-separated list.")

    cleaned_interval = str(interval).strip().lower()

    if cleaned_interval not in VALID_CANDLE_INTERVALS:
        raise ValueError(
            f"Invalid interval: {interval!r}. Expected one of {sorted(VALID_CANDLE_INTERVALS)}."
        )

    if not 1 <= count <= 200:
        raise ValueError("count must be between 1 and 200.")

    params: dict[str, Any] = {
        "symbol": cleaned_symbol,
        "interval": cleaned_interval,
        "count": count,
        "adjusted": adjusted,
    }

    if before:
        params["before"] = before

    payload = await toss_get("/api/v1/candles", params=params)
    unwrapped = unwrap_result(payload)

    raw_candles = unwrapped.get("candles") if isinstance(unwrapped, dict) else unwrapped
    candles, truncated = truncate_list(raw_candles)
    next_before = unwrapped.get("nextBefore") if isinstance(unwrapped, dict) else None

    return {
        "symbol": cleaned_symbol,
        "interval": cleaned_interval,
        "count": len(candles) if isinstance(candles, list) else None,
        "truncated": truncated,
        "candles": candles,
        "next_before": next_before,
    }


@mcp.tool()
async def get_price_limits(symbol: str) -> dict[str, Any]:
    """Get today's upper/lower price limits for a single symbol. (상한가/하한가 조회)

    Args:
        symbol: A single ticker symbol, no market prefix, e.g. '005930'.
    """

    cleaned_symbol = normalize_symbols(symbol, max_symbols=1)

    if "," in cleaned_symbol:
        raise ValueError("get_price_limits accepts exactly one symbol, not a comma-separated list.")

    payload = await toss_get("/api/v1/price-limits", params={"symbol": cleaned_symbol})

    return {
        "symbol": cleaned_symbol,
        "price_limits": unwrap_result(payload),
    }


@mcp.tool()
async def get_stock_warnings(symbol: str) -> dict[str, Any]:
    """Get investment-caution flags for a single KRX symbol (매수 유의사항, e.g. 관리종목/VI 등).

    Args:
        symbol: A single ticker symbol, no market prefix, e.g. '005930'.
    """

    cleaned_symbol = normalize_symbols(symbol, max_symbols=1)

    if "," in cleaned_symbol:
        raise ValueError("get_stock_warnings accepts exactly one symbol, not a comma-separated list.")

    payload = await toss_get(f"/api/v1/stocks/{cleaned_symbol}/warnings")
    results, truncated = truncate_list(unwrap_result(payload))

    return {
        "symbol": cleaned_symbol,
        "count": len(results) if isinstance(results, list) else None,
        "truncated": truncated,
        "warnings": results,
    }


@mcp.tool()
async def get_exchange_rate(
    base_currency: str = "USD",
    quote_currency: str = "KRW",
    date_time: str | None = None,
) -> dict[str, Any]:
    """Get the exchange rate between two currencies. (환율 조회)

    Args:
        base_currency: 'KRW' or 'USD'.
        quote_currency: 'KRW' or 'USD'.
        date_time: Optional ISO 8601 timestamp for a historical rate. Omit for the latest rate.
    """

    cleaned_base = str(base_currency).strip().upper()
    cleaned_quote = str(quote_currency).strip().upper()

    if cleaned_base not in VALID_CURRENCIES or cleaned_quote not in VALID_CURRENCIES:
        raise ValueError(f"Currencies must be one of {sorted(VALID_CURRENCIES)}.")

    params: dict[str, Any] = {"baseCurrency": cleaned_base, "quoteCurrency": cleaned_quote}

    if date_time:
        params["dateTime"] = date_time

    payload = await toss_get("/api/v1/exchange-rate", params=params)

    return {
        "base_currency": cleaned_base,
        "quote_currency": cleaned_quote,
        "exchange_rate": unwrap_result(payload),
    }


@mcp.tool()
async def get_market_calendar(market: str = "KR", date: str | None = None) -> dict[str, Any]:
    """Get market session times (pre/regular/after-market) around a given date. (장 운영 정보 조회)

    Args:
        market: 'KR' (Korean exchanges) or 'US' (US exchanges).
        date: Optional date (YYYY-MM-DD) to center the lookup on. Omit for today.
    """

    cleaned_market = str(market).strip().upper()

    if cleaned_market not in VALID_MARKETS:
        raise ValueError(f"market must be one of {sorted(VALID_MARKETS)}.")

    params = {"date": date} if date else None
    payload = await toss_get(f"/api/v1/market-calendar/{cleaned_market}", params=params)

    return {
        "market": cleaned_market,
        "calendar": unwrap_result(payload),
    }


@mcp.tool()
async def get_accounts() -> dict[str, Any]:
    """List your Toss Securities accounts (계좌 목록 조회).

    Returns each account's accountSeq, which the other account tools
    (get_holdings, get_buying_power, get_commissions, get_sellable_quantity)
    require as their account_seq argument.
    """

    payload = await toss_get("/api/v1/accounts")
    results, truncated = truncate_list(unwrap_result(payload))

    return {
        "count": len(results) if isinstance(results, list) else None,
        "truncated": truncated,
        "accounts": results,
    }


@mcp.tool()
async def get_holdings(account_seq: int | str) -> dict[str, Any]:
    """Get portfolio summary and per-symbol positions for one account. (보유자산 조회, read-only)

    Args:
        account_seq: The numeric accountSeq returned by get_accounts().
    """

    cleaned_account_seq = normalize_account_seq(account_seq)
    payload = await toss_get("/api/v1/holdings", account_seq=cleaned_account_seq)
    holdings = unwrap_result(payload)
    truncated = False

    if isinstance(holdings, dict) and isinstance(holdings.get("items"), list):
        holdings["items"], truncated = truncate_list(holdings["items"])

    return {
        "account_seq": cleaned_account_seq,
        "truncated": truncated,
        "holdings": holdings,
    }


@mcp.tool()
async def get_buying_power(account_seq: int | str, currency: str = "KRW") -> dict[str, Any]:
    """Get cash buying power for one account. (매수가능금액 조회, read-only)

    Args:
        account_seq: The numeric accountSeq returned by get_accounts().
        currency: 'KRW' or 'USD'.
    """

    cleaned_account_seq = normalize_account_seq(account_seq)
    cleaned_currency = str(currency).strip().upper()

    if cleaned_currency not in VALID_CURRENCIES:
        raise ValueError(f"currency must be one of {sorted(VALID_CURRENCIES)}.")

    payload = await toss_get(
        "/api/v1/buying-power",
        params={"currency": cleaned_currency},
        account_seq=cleaned_account_seq,
    )

    return {
        "account_seq": cleaned_account_seq,
        "buying_power": unwrap_result(payload),
    }


@mcp.tool()
async def get_commissions(account_seq: int | str) -> dict[str, Any]:
    """Get your brokerage commission rates by market. (매매 수수료 조회, read-only)

    Args:
        account_seq: The numeric accountSeq returned by get_accounts().
    """

    cleaned_account_seq = normalize_account_seq(account_seq)
    payload = await toss_get("/api/v1/commissions", account_seq=cleaned_account_seq)
    results, truncated = truncate_list(unwrap_result(payload))

    return {
        "account_seq": cleaned_account_seq,
        "count": len(results) if isinstance(results, list) else None,
        "truncated": truncated,
        "commissions": results,
    }


@mcp.tool()
async def get_sellable_quantity(account_seq: int | str, symbol: str) -> dict[str, Any]:
    """Get how many shares of a symbol can currently be sold from one account. (판매가능수량 조회, read-only)

    Args:
        account_seq: The numeric accountSeq returned by get_accounts().
        symbol: A single ticker symbol, no market prefix, e.g. '005930'.
    """

    cleaned_account_seq = normalize_account_seq(account_seq)
    cleaned_symbol = normalize_symbols(symbol, max_symbols=1)

    if "," in cleaned_symbol:
        raise ValueError("get_sellable_quantity accepts exactly one symbol, not a comma-separated list.")

    payload = await toss_get(
        "/api/v1/sellable-quantity",
        params={"symbol": cleaned_symbol},
        account_seq=cleaned_account_seq,
    )

    return {
        "account_seq": cleaned_account_seq,
        "symbol": cleaned_symbol,
        "sellable_quantity": unwrap_result(payload),
    }


# WARNING: place_order and modify_order submit or change real orders on a live
# brokerage account. They require confirm=True in addition to API validation.
VALID_ORDER_SIDES = {"BUY", "SELL"}
VALID_ORDER_TYPES = {"LIMIT", "MARKET"}
VALID_TIME_IN_FORCE = {"DAY", "CLS"}
VALID_ORDER_HISTORY_STATUSES = {"OPEN", "CLOSED"}
DECIMAL_PATTERN = re.compile(r"^\d+(\.\d+)?$")
POSITIVE_INTEGER_PATTERN = re.compile(r"^\d+$")
CLIENT_ORDER_ID_PATTERN = re.compile(r"^[a-zA-Z0-9\-_]+$")

# Three history polls: an immediate check, then two modest backoff retries.
ORDER_RECONCILIATION_DELAYS = (0.0, 0.5, 1.0)
ORDER_MUTATION_RETRY_ATTEMPTS = 3
ORDER_MUTATION_RETRY_AFTER_DEFAULT = 1.0
# Cap at 30 seconds: enough for transient processing without an unreasonable wait.
ORDER_MUTATION_RETRY_AFTER_MAX = 30.0


def _require_order_enum(field: str, value: str, allowed: set[str]) -> str:
    cleaned = str(value).strip().upper()
    if cleaned not in allowed:
        raise ValueError(f"{field} received {value!r}; expected one of {sorted(allowed)}.")
    return cleaned


def _require_positive_decimal(field: str, value: str, *, integer_only: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} received {value!r}; expected a decimal string greater than 0.")

    cleaned = value.strip()
    pattern = POSITIVE_INTEGER_PATTERN if integer_only else DECIMAL_PATTERN
    if not pattern.fullmatch(cleaned) or len(cleaned) > 30:
        expected = "a positive integer string" if integer_only else "a positive decimal string"
        raise ValueError(f"{field} received {value!r}; expected {expected} (maximum 30 characters).")

    try:
        numeric_value = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"{field} received {value!r}; expected a valid decimal string greater than 0.") from exc

    if numeric_value <= 0:
        raise ValueError(f"{field} received {value!r}; expected a value greater than 0.")

    return cleaned


def _require_order_id(order_id: str) -> str:
    if not isinstance(order_id, str) or not order_id.strip():
        raise ValueError(f"order_id received {order_id!r}; expected a non-empty order ID string.")
    return order_id.strip()


def _require_client_order_id(client_order_id: str | None) -> str | None:
    if client_order_id is None:
        return None
    if (
        not isinstance(client_order_id, str)
        or not 1 <= len(client_order_id) <= 36
        or not CLIENT_ORDER_ID_PATTERN.fullmatch(client_order_id)
    ):
        raise ValueError(
            f"client_order_id received {client_order_id!r}; expected 1-36 characters containing only "
            "letters, digits, '-' or '_'."
        )
    return client_order_id


def _require_order_symbol(symbol: str) -> str:
    cleaned = normalize_symbols(symbol, max_symbols=1)
    if "," in cleaned:
        raise ValueError("symbol must contain exactly one ticker, not a comma-separated list.")
    return cleaned


async def _fetch_order_history(
    account_seq: str,
    *,
    status: str,
    symbol: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    cursor: str | None = None,
    limit: int = 100,
) -> tuple[Any, Any]:
    """Fetch the order list and return its raw payload and order items."""

    payload = await toss_get(
        "/api/v1/orders",
        params={
            **{"status": status, "limit": limit},
            **({"symbol": symbol} if symbol is not None else {}),
            **({"from": from_date} if from_date is not None else {}),
            **({"to": to_date} if to_date is not None else {}),
            **({"cursor": cursor} if cursor is not None else {}),
        },
        account_seq=account_seq,
    )
    result = unwrap_result(payload)
    orders = result.get("orders") if isinstance(result, dict) else result
    return payload, orders


def _is_recent_matching_order(
    order: Any,
    *,
    symbol: str,
    side: str,
    order_type: str,
    quantity: str | None,
    price: str | None,
    order_amount: str | None,
    time_in_force: str,
    request_started_at: datetime,
    reconciliation_time: datetime,
    history_status: str,
) -> bool:
    """Return whether an order item plausibly represents the attempted order."""

    if not isinstance(order, dict):
        return False

    if str(order.get("symbol", "")).strip().upper() != symbol:
        return False

    if str(order.get("side", "")).strip().upper() != side:
        return False
    if str(order.get("orderType", "")).strip().upper() != order_type:
        return False
    if str(order.get("timeInForce", "")).strip().upper() != time_in_force:
        return False

    expected_amount = order_amount if order_amount is not None else quantity
    amount_field = "orderAmount" if order_amount is not None else "quantity"
    if not _decimal_strings_equal(order.get(amount_field), expected_amount):
        return False
    if not _decimal_strings_equal(order.get("price"), price):
        return False

    # GET /orders groups lifecycle states into OPEN/CLOSED, while each item
    # carries its own status. OPEN items are still live; CLOSED items count
    # only when they show an affirmative outcome, not rejection/cancellation.
    if history_status == "CLOSED" and str(order.get("status", "")).upper() not in {
        "FILLED",
        "PARTIAL_FILLED",
        "REPLACED",
    }:
        return False
    if history_status != "OPEN" and history_status != "CLOSED":
        return False

    ordered_at = order.get("orderedAt")
    if not isinstance(ordered_at, str):
        return False

    try:
        parsed = datetime.fromisoformat(ordered_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    # orderedAt is the actual history timestamp. Start at the instant before
    # POST, with only one second for timestamp/clock granularity, and end at
    # the current reconciliation attempt plus a small propagation cushion.
    # This avoids matching an unrelated earlier order while tolerating a
    # history timestamp that is a little ahead of this process's clock.
    return request_started_at.timestamp() - 1 <= parsed.timestamp() <= reconciliation_time.timestamp() + 30


def _decimal_strings_equal(left: Any, right: str | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except (InvalidOperation, ValueError):
        return False


async def _reconcile_recent_order(
    account_seq: str,
    *,
    symbol: str,
    side: str,
    order_type: str,
    quantity: str | None,
    price: str | None,
    order_amount: str | None,
    time_in_force: str,
    request_started_at: datetime,
) -> list[dict[str, Any]]:
    """Look for a matching order, retrying to tolerate order-history lag."""

    today = date.today().isoformat()
    # In 11 live MU limit-order trials, history visibility took 0.221-0.470s
    # (about 0.30s average), so an immediate first check followed by 0.5s and
    # 1.0s waits provides three attempts and a modest 1.5s scheduled sleep
    # window while covering normal variance.
    delays = ORDER_RECONCILIATION_DELAYS
    last_attempt_failure: TossAPIError | None = None

    for attempt, delay in enumerate(delays):
        if delay:
            await asyncio.sleep(delay)

        reconciliation_time = datetime.now(timezone.utc)
        matches: list[dict[str, Any]] = []
        attempt_failure: TossAPIError | None = None

        for history_status in ("OPEN", "CLOSED"):
            try:
                _, orders = await _fetch_order_history(
                    account_seq,
                    status=history_status,
                    symbol=symbol,
                    from_date=today,
                    to_date=today,
                )
            except TossAPIError as exc:
                attempt_failure = exc
                continue

            if isinstance(orders, list):
                matches.extend(
                    order
                    for order in orders
                    if _is_recent_matching_order(
                        order,
                        symbol=symbol,
                        side=side,
                        order_type=order_type,
                        quantity=quantity,
                        price=price,
                        order_amount=order_amount,
                        time_in_force=time_in_force,
                        request_started_at=request_started_at,
                        reconciliation_time=reconciliation_time,
                        history_status=history_status,
                    )
                )
                if matches:
                    return matches

        if attempt_failure is None:
            return []

        last_attempt_failure = attempt_failure

    if last_attempt_failure is not None:
        raise last_attempt_failure
    return []


@mcp.tool()
async def place_order(
    account_seq: int | str,
    symbol: str,
    side: str,
    order_type: str,
    quantity: str | None = None,
    price: str | None = None,
    order_amount: str | None = None,
    time_in_force: str = "DAY",
    client_order_id: str | None = None,
    confirm_high_value_order: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Submit a live quantity- or amount-based stock order.

    The API wire fields are symbol, side, orderType, timeInForce, quantity,
    price, orderAmount, clientOrderId, and confirmHighValueOrder. Quantity and
    orderAmount are mutually exclusive; orderAmount is for US MARKET orders.
    """

    if confirm is not True:
        raise ValueError(
            "Order was NOT submitted. Pass confirm=True to actually submit this live order."
        )

    cleaned_account_seq = normalize_account_seq(account_seq)
    cleaned_symbol = _require_order_symbol(symbol)
    cleaned_side = _require_order_enum("side", side, VALID_ORDER_SIDES)
    cleaned_order_type = _require_order_enum("order_type", order_type, VALID_ORDER_TYPES)
    cleaned_time_in_force = _require_order_enum("time_in_force", time_in_force, VALID_TIME_IN_FORCE)
    cleaned_client_order_id = _require_client_order_id(client_order_id)
    if cleaned_client_order_id is None:
        cleaned_client_order_id = uuid.uuid4().hex

    if quantity is None and order_amount is None:
        raise ValueError("Exactly one of quantity or order_amount is required; received neither.")
    if quantity is not None and order_amount is not None:
        raise ValueError("Exactly one of quantity or order_amount is required; received both.")
    if cleaned_order_type == "LIMIT" and price is None:
        raise ValueError("price is required for LIMIT orders; received None.")
    if cleaned_order_type == "MARKET" and price is not None:
        raise ValueError("price must be omitted for MARKET orders; received a price.")
    if cleaned_time_in_force == "CLS" and cleaned_order_type != "LIMIT":
        raise ValueError("time_in_force='CLS' requires order_type='LIMIT'.")

    body: dict[str, Any] = {
        "symbol": cleaned_symbol,
        "side": cleaned_side,
        "orderType": cleaned_order_type,
        "timeInForce": cleaned_time_in_force,
        "confirmHighValueOrder": confirm_high_value_order,
    }

    if quantity is not None:
        if "." in str(quantity) and not (
            cleaned_order_type == "MARKET" and cleaned_side == "SELL" and not cleaned_symbol.isdigit()
        ):
            raise ValueError(
                "quantity must be a positive integer string except for US MARKET SELL fractional quantities."
            )
        body["quantity"] = _require_positive_decimal("quantity", quantity)
    else:
        if cleaned_order_type != "MARKET" or cleaned_symbol.isdigit():
            raise ValueError("order_amount is allowed only for US MARKET orders.")
        body["orderAmount"] = _require_positive_decimal("order_amount", order_amount)  # type: ignore[arg-type]

    if price is not None:
        body["price"] = _require_positive_decimal("price", price)
    body["clientOrderId"] = cleaned_client_order_id
    request_started_at = datetime.now(timezone.utc)

    try:
        payload = await toss_post("/api/v1/orders", body=body, account_seq=cleaned_account_seq)
    except TossAPIError as exc:
        if exc.path == "/api/v1/orders" and exc.error_code == "network-error":
            try:
                reconciled_orders = await _reconcile_recent_order(
                    cleaned_account_seq,
                    symbol=cleaned_symbol,
                    side=cleaned_side,
                    order_type=cleaned_order_type,
                    quantity=body.get("quantity"),
                    price=body.get("price"),
                    order_amount=body.get("orderAmount"),
                    time_in_force=cleaned_time_in_force,
                    request_started_at=request_started_at,
                )
            except TossAPIError as reconciliation_exc:
                raise TossAPIError(
                    path=exc.path,
                    status_code=exc.status_code,
                    error_code=exc.error_code,
                    error_message=(
                        "UNKNOWN outcome: Toss may or may not have accepted the order. "
                        "Automatic verification could not be completed because the order-history "
                        "GET was unavailable (connectivity/API failure). Do NOT blindly retry; "
                        "the caller must check manually using get_orders or get_holdings once "
                        "connectivity is restored. The exact client_order_id used was "
                        f"{cleaned_client_order_id!r}. If you must retry, retry with this exact "
                        "client_order_id; Toss treats an identical resubmission as idempotent "
                        "for 10 minutes."
                    ),
                    request_id=exc.request_id,
                    raw_body=exc.raw_body,
                    ambiguous_outcome=True,
                    client_order_id=cleaned_client_order_id,
                    reconciliation_error_type="network",
                ) from exc
            except Exception as reconciliation_exc:
                raise TossAPIError(
                    path=exc.path,
                    status_code=exc.status_code,
                    error_code="reconciliation-internal-error",
                    error_message=(
                        "UNKNOWN outcome: Toss may or may not have accepted the order. "
                        "Automatic verification hit an unexpected internal error, not a "
                        f"network failure ({type(reconciliation_exc).__name__}). Do NOT blindly "
                        "retry; inspect the server error before deciding. The exact "
                        f"client_order_id used was {cleaned_client_order_id!r}. If you must "
                        "retry, retry with this exact client_order_id; Toss treats an identical "
                        "resubmission as idempotent for 10 minutes."
                    ),
                    request_id=exc.request_id,
                    raw_body=exc.raw_body,
                    ambiguous_outcome=True,
                    client_order_id=cleaned_client_order_id,
                    reconciliation_error_type="internal",
                ) from reconciliation_exc

            if reconciled_orders:
                reconciliation_message = (
                    "A matching order was found in your recent order history — it appears the "
                    "order WAS placed. Do not resubmit. Matched order details: "
                    f"{reconciled_orders!r} The exact client_order_id used was "
                    f"{cleaned_client_order_id!r}. If you must retry, retry with this exact "
                    "client_order_id; Toss treats an identical resubmission as idempotent "
                    "for 10 minutes."
                )
            else:
                reconciliation_message = (
                    "No matching order was found in your recent order history — the order most "
                    "likely was NOT placed, but this is not a hard guarantee (e.g. very recent "
                    "fills can lag in the API). Recommend verifying manually before resubmitting "
                    f"if you have any doubt. The exact client_order_id used was "
                    f"{cleaned_client_order_id!r}. If you must retry, retry with this exact "
                    "client_order_id; Toss treats an identical resubmission as idempotent "
                    "for 10 minutes."
                )

            raise TossAPIError(
                path=exc.path,
                status_code=exc.status_code,
                error_code=exc.error_code,
                error_message=reconciliation_message,
                request_id=exc.request_id,
                raw_body=exc.raw_body,
                ambiguous_outcome=True,
                reconciled_orders=reconciled_orders,
                client_order_id=cleaned_client_order_id,
            ) from exc
        raise

    return {
        "account_seq": cleaned_account_seq,
        "client_order_id": cleaned_client_order_id,
        "request": body,
        "response": payload,
        "result": unwrap_result(payload),
    }


@mcp.tool()
async def cancel_order(account_seq: int | str, order_id: str) -> dict[str, Any]:
    """Cancel a pending live order; cancellation does not require confirmation."""

    cleaned_account_seq = normalize_account_seq(account_seq)
    cleaned_order_id = _require_order_id(order_id)
    cancel_path = f"/api/v1/orders/{cleaned_order_id}/cancel"
    for attempt in range(ORDER_MUTATION_RETRY_ATTEMPTS):
        try:
            payload = await toss_post(
                cancel_path,
                body={},
                account_seq=cleaned_account_seq,
            )
            break
        except TossAPIError as exc:
            if (
                not _should_retry_order_mutation(exc)
                or attempt == ORDER_MUTATION_RETRY_ATTEMPTS - 1
            ):
                raise
            await asyncio.sleep(_retry_after_seconds(exc))
    return {
        "account_seq": cleaned_account_seq,
        "order_id": cleaned_order_id,
        "response": payload,
        "result": unwrap_result(payload),
    }


def _should_retry_order_mutation(exc: TossAPIError) -> bool:
    return exc.status_code == 409 and exc.error_code == "already-processing"


def _retry_after_seconds(exc: TossAPIError) -> float:
    value = exc.error_data.get("retryAfterSeconds") if exc.error_data else None
    if isinstance(value, bool):
        return ORDER_MUTATION_RETRY_AFTER_DEFAULT
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return ORDER_MUTATION_RETRY_AFTER_DEFAULT
    if not math.isfinite(seconds) or seconds < 0:
        return ORDER_MUTATION_RETRY_AFTER_DEFAULT
    return min(seconds, ORDER_MUTATION_RETRY_AFTER_MAX)


@mcp.tool()
async def modify_order(
    account_seq: int | str,
    order_id: str,
    symbol: str,
    order_type: str,
    quantity: str | None = None,
    price: str | None = None,
    confirm_high_value_order: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modify a live pending order; requires confirm=True before submission.

    ``symbol`` is required to determine the market. US-market modifications
    support changing price only; changing quantity requires canceling and
    placing a new order instead.

    Toss appears to allow KR-market modifications to decrease or keep the same
    quantity, but not increase it; increasing quantity requires canceling the
    order and placing a new one instead.

    A modification does not edit an order in place. Toss replaces it with a
    new live order under a new ID, and the original ``order_id`` becomes
    inactive with status ``REPLACED`` immediately after a successful
    modification. The caller MUST use the returned ``new_order_id`` for any
    further operations on this order, including checking status, canceling,
    or modifying it again. Reusing the original ``order_id`` fails with HTTP
    409 ``already-modified``.
    """

    if confirm is not True:
        raise ValueError(
            "Order modification was NOT submitted. Pass confirm=True to actually submit this live modification."
        )

    cleaned_account_seq = normalize_account_seq(account_seq)
    cleaned_order_id = _require_order_id(order_id)
    cleaned_symbol = _require_order_symbol(symbol)
    cleaned_order_type = _require_order_enum("order_type", order_type, VALID_ORDER_TYPES)

    if cleaned_symbol.isdigit() and quantity is None:
        raise ValueError(
            "KR-market modifications require quantity to be explicitly provided "
            "(Toss's API rejects KR modify requests that omit it), even if you only want to change price; "
            "pass the order's current quantity (e.g. from get_order) if it should stay the same."
        )

    if not cleaned_symbol.isdigit() and quantity is not None:
        raise ValueError(
            "US-market modifications only support changing price, not quantity; "
            "changing quantity requires canceling and placing a new order instead."
        )

    if cleaned_order_type == "LIMIT" and price is None:
        raise ValueError("price is required for LIMIT order modifications; received None.")
    if cleaned_order_type == "MARKET" and price is not None:
        raise ValueError("price must be omitted for MARKET order modifications; received a price.")
    if quantity is None and price is None:
        raise ValueError("At least one of quantity or price is required for an order modification.")

    body: dict[str, Any] = {
        "orderType": cleaned_order_type,
        "confirmHighValueOrder": confirm_high_value_order,
    }
    if quantity is not None:
        body["quantity"] = _require_positive_decimal("quantity", quantity, integer_only=True)
    if price is not None:
        body["price"] = _require_positive_decimal("price", price)

    modify_path = f"/api/v1/orders/{cleaned_order_id}/modify"
    for attempt in range(ORDER_MUTATION_RETRY_ATTEMPTS):
        try:
            payload = await toss_post(
                modify_path,
                body=body,
                account_seq=cleaned_account_seq,
            )
            break
        except TossAPIError as exc:
            if (
                not _should_retry_order_mutation(exc)
                or attempt == ORDER_MUTATION_RETRY_ATTEMPTS - 1
            ):
                raise
            await asyncio.sleep(_retry_after_seconds(exc))
    result = unwrap_result(payload)
    new_order_id = result.get("orderId") if isinstance(result, dict) else None
    return {
        "account_seq": cleaned_account_seq,
        "order_id": cleaned_order_id,
        "new_order_id": new_order_id,
        "request": body,
        "response": payload,
        "result": result,
    }


@mcp.tool()
async def get_order(account_seq: int | str, order_id: str) -> dict[str, Any]:
    """Get all available details for one order, including execution information."""

    cleaned_account_seq = normalize_account_seq(account_seq)
    cleaned_order_id = _require_order_id(order_id)
    payload = await toss_get(
        f"/api/v1/orders/{cleaned_order_id}",
        account_seq=cleaned_account_seq,
    )
    return {
        "account_seq": cleaned_account_seq,
        "order_id": cleaned_order_id,
        "response": payload,
        "order": unwrap_result(payload),
    }


@mcp.tool()
async def get_orders(
    account_seq: int | str,
    status: str,
    symbol: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """List orders using the spec's status, symbol, from, to, cursor and limit filters."""

    cleaned_account_seq = normalize_account_seq(account_seq)
    cleaned_status = _require_order_enum("status", status, VALID_ORDER_HISTORY_STATUSES)
    cleaned_symbol = _require_order_symbol(symbol) if symbol is not None else None

    for field, value in (("from_date", from_date), ("to_date", to_date)):
        if value is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(f"{field} received {value!r}; expected a date in YYYY-MM-DD format.")
    if cursor is not None and (not isinstance(cursor, str) or not cursor.strip()):
        raise ValueError(f"cursor received {cursor!r}; expected a non-empty string when provided.")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError(f"limit received {limit!r}; expected an integer between 1 and 100.")

    params: dict[str, Any] = {"status": cleaned_status, "limit": limit}
    if cleaned_symbol is not None:
        params["symbol"] = cleaned_symbol
    if from_date is not None:
        params["from"] = from_date
    if to_date is not None:
        params["to"] = to_date
    if cursor is not None:
        params["cursor"] = cursor

    payload, orders = await _fetch_order_history(
        cleaned_account_seq,
        status=cleaned_status,
        symbol=cleaned_symbol,
        from_date=from_date,
        to_date=to_date,
        cursor=cursor,
        limit=limit,
    )
    orders, truncated = truncate_list(orders)
    return {
        "account_seq": cleaned_account_seq,
        "filters": params,
        "count": len(orders) if isinstance(orders, list) else None,
        "truncated": truncated,
        "orders": orders,
        "response": payload,
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
