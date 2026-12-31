"""
"Test connection" for stored exchange keys: ONE signed, read-only Bybit v5 request.

``GET /v5/account/wallet-balance?accountType=UNIFIED`` against the REST endpoint of the chosen
environment. The base URLs are constants (never user input), redirects are not followed, and the
key pair exists only in local variables for the duration of the call: it is never logged, never
stored on the HTTP client, and every message that leaves this module is scrubbed of it.

Signing scheme (verified against the NautilusTrader Bybit adapter,
``crates/adapters/bybit/src/common/credential.rs::sign_with_payload`` and
``src/http/client.rs::sign_request``):

    signature = hex( HMAC_SHA256( api_secret, timestamp_ms + api_key + recv_window_ms + query ) )

with the headers ``X-BAPI-API-KEY``, ``X-BAPI-TIMESTAMP``, ``X-BAPI-SIGN`` and
``X-BAPI-RECV-WINDOW``. ``query`` is the exact URL-encoded query string that is sent on the wire.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from .secretstore import scrub

# crates/adapters/bybit/src/common/urls.rs::bybit_http_base_url
BASE_URLS = {
    "mainnet": "https://api.bybit.com",
    "testnet": "https://api-testnet.bybit.com",
}
WALLET_PATH = "/v5/account/wallet-balance"
WALLET_QUERY = "accountType=UNIFIED"
RECV_WINDOW_MS = 5000
TIMEOUT_SECS = 10.0
MAX_RESPONSE_BYTES = 256 * 1024

# Bybit v5 retCode -> (our error code, human hint). https://bybit-exchange.github.io/docs/v5/error
RET_CODES: dict[int, tuple[str, str]] = {
    10000: ("exchange_unavailable", "Bybit did not answer in time; try again later"),
    10002: ("timestamp_out_of_window", "the server clock differs too much from Bybit's"),
    # also what a key of a regional Bybit site is expected to get (Bybit's text names no regions)
    10003: (
        "invalid_api_key",
        "Bybit does not know this key at {host}. If you opened your account on a regional Bybit "
        "site (for example bybit.eu, bybit.kz or bybit.tr), Zevs cannot trade with it yet. "
        "Otherwise check that the key is for mainnet or testnet, as chosen.",
    ),
    10004: ("invalid_signature", "the API secret does not match the API key"),
    10005: ("permission_denied", "the API key lacks the permission for this request"),
    10006: ("rate_limited", "Bybit rate limit hit; try again in a minute"),
    10007: ("invalid_api_key", "the API key was not accepted"),
    10009: (
        "region_restricted",
        "Bybit says its service is restricted in your region. Zevs uses Bybit's international "
        "address only.",
    ),
    10010: (
        "ip_not_allowed",
        "the API key is restricted to other IP addresses. A key made for a third-party app on a "
        "regional Bybit site (for example bybit.eu) can also get this answer",
    ),
    10016: ("exchange_unavailable", "Bybit reports a server error; try again later"),
    10018: ("rate_limited", "Bybit rate limit hit; try again in a minute"),
    10024: (
        "compliance_restricted",
        "Bybit refused this under its compliance rules. Ask Bybit what your account may do.",
    ),
    33004: ("api_key_expired", "the API key has expired"),
    110132: ("product_not_available", "Bybit says this product is not available in your region."),
}


def sign(
    api_key: str, api_secret: str, timestamp_ms: str, recv_window_ms: int, payload: str
) -> str:
    """
    Bybit v5 request signature (hex HMAC-SHA256), see the module docstring.
    """
    message = f"{timestamp_ms}{api_key}{recv_window_ms}{payload}"
    return hmac.new(api_secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _decimal_text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return format(number, "f") if number.is_finite() else None


def parse_wallet_balance(body: dict[str, Any]) -> dict[str, Any]:
    """
    Pull the account totals and the USDT line out of a wallet-balance response.
    """
    rows = ((body.get("result") or {}).get("list")) or []
    account = rows[0] if rows else {}
    usdt: dict[str, str | None] | None = None
    for coin in account.get("coin") or []:
        if coin.get("coin") == "USDT":
            usdt = {
                "equity": _decimal_text(coin.get("equity")),
                "wallet_balance": _decimal_text(coin.get("walletBalance")),
                "available_to_withdraw": _decimal_text(coin.get("availableToWithdraw")),
            }
            break
    return {
        "account_type": account.get("accountType"),
        "equity": _decimal_text(account.get("totalEquity")),
        "available": _decimal_text(account.get("totalAvailableBalance")),
        "currency": "USD",
        "usdt": usdt,
    }


def _failure(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message[:500], **extra}}


async def check_keys(
    environment: str,
    api_key: str,
    api_secret: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """
    Run the read-only check. Never raises; the result is ``{"ok": True, ...totals}`` or
    ``{"ok": False, "error": {"code", "message", ...}}`` and contains no key material.
    """
    base = BASE_URLS[environment]
    started = time.time() if now is None else now
    timestamp = str(int(started * 1000))
    headers = {
        "X-BAPI-API-KEY": api_key,
        "X-BAPI-TIMESTAMP": timestamp,
        "X-BAPI-SIGN": sign(api_key, api_secret, timestamp, RECV_WINDOW_MS, WALLET_QUERY),
        "X-BAPI-RECV-WINDOW": str(RECV_WINDOW_MS),
        "Accept": "application/json",
        "User-Agent": "zevs-visual-platform/1",
    }
    url = f"{base}{WALLET_PATH}?{WALLET_QUERY}"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(TIMEOUT_SECS),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            response = await client.get(url, headers=headers)
    except httpx.TimeoutException:
        return _failure("timeout", "Bybit did not answer within 10 seconds")
    except httpx.HTTPError as exc:
        return _failure(
            "connection_error",
            scrub(f"could not reach {base}: {type(exc).__name__}", api_key, api_secret),
        )
    finally:
        del headers  # drop the references to the signature and key

    latency_ms = int((time.time() - started) * 1000) if now is None else 0
    if response.status_code in (301, 302, 303, 307, 308):
        return _failure("unexpected_redirect", "Bybit answered with a redirect (not followed)")
    if len(response.content) > MAX_RESPONSE_BYTES:
        return _failure("bad_response", "response too large")
    try:
        body = response.json()
    except ValueError:
        body = None
    host = base.removeprefix("https://")
    ret_code = body.get("retCode") if isinstance(body, dict) else None
    if response.status_code == 401 and ret_code is None:
        # Bybit's error page: "Need to use the correct key to access"; the body can be empty
        code, hint = RET_CODES[10003]
        return _failure(code, f"{hint.replace('{host}', host)} (HTTP 401)", http_status=401)
    if response.status_code == 403 and ret_code is None:
        return _failure(
            "http_error",
            f"Bybit answered HTTP {response.status_code}",
            http_status=response.status_code,
        )
    if ret_code is None:  # no answer of Bybit's API: it says nothing about the keys
        return _failure(
            "bad_response",
            f"unexpected response (HTTP {response.status_code})",
            http_status=response.status_code,
        )
    if ret_code != 0:
        code, hint = RET_CODES.get(
            ret_code if isinstance(ret_code, int) else -1,
            ("bybit_error", "Bybit rejected the request"),
        )
        hint = hint.replace("{host}", host)
        detail = scrub(str(body.get("retMsg") or ""), api_key, api_secret)[:150]
        return _failure(code, f"{hint} ({detail})" if detail else hint, ret_code=ret_code)
    result = parse_wallet_balance(body)
    return {"ok": True, "latency_ms": latency_ms, **result}
