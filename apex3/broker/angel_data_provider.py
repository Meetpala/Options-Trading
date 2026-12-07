"""Angel One SmartAPI Market Data Provider for APEX-3.

STRICTLY READ-ONLY:
This provider is exclusively designed for streaming real-time quotes, 
5-minute candles, and market depth from Angel One's 100% free SmartAPI.
It does NOT contain or expose any order execution, modification, or cancellation
capabilities. All trading orders are routed exclusively through the execution broker (Zerodha).
"""
from __future__ import annotations

import logging
import os
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from apex3.broker.rate_limiter import RateLimiter
from apex3.models import Candle, InstrumentInfo, Quote

logger = logging.getLogger(__name__)
try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    from datetime import timezone
    IST = timezone(timedelta(hours=5, minutes=30))

# Static token mapping for top liquid NIFTY candidates (cached for sub-millisecond lookup)
DEFAULT_ANGEL_TOKENS: dict[str, str] = {
    # Audited Elite 10 Institutional Watchlist
    "HINDALCO": "1363",
    "JSWSTEEL": "11723",
    "RELIANCE": "2885",
    "MARUTI": "10999",
    "ITC": "1660",
    "TCS": "11536",
    "SBIN": "3045",
    "TRENT": "1964",
    "KOTAKBANK": "1922",
    "SUNPHARMA": "3351",
    # Tier 2 & Extended Radar Symbols
    "BHARTIARTL": "10604",
    "JIOFIN": "18143",
    "TATASTEEL": "3499",
    "AXISBANK": "5900",
    "TATAPOWER": "3426",
    "BAJAJFINSV": "16675",
    "HEROMOTOCO": "1348",
    "EICHERMOT": "910",
    "HDFCLIFE": "467",
    "INDUSINDBK": "5258",
    "TATAMOTORS": "3456",
    "M&M": "2031",
    "ADANIPORTS": "15083",
    "COALINDIA": "20374",
    "CIPLA": "694",
    "DRREDDY": "881",
    "TITAN": "3506",
    "ADANIENT": "25",
    "HCLTECH": "7229",
    # Benchmark & High Liquidity Proxies
    "NIFTY 50": "99926000",
    "NIFTY": "99926000",
    "NSEI": "99926000",
    "^NSEI": "99926000",
    "INFY": "1594",
    "HDFCBANK": "1333",
    "ICICIBANK": "4963",
    "LT": "11483",
    "BAJFINANCE": "317",
    "HINDUNILVR": "1394",
}


def parse_expiry_date(expiry_val: Any) -> Optional[date]:
    """Parse expiry date from date, datetime, or standard exchange string formats."""
    if expiry_val is None:
        return None
    if isinstance(expiry_val, datetime):
        return expiry_val.date()
    if isinstance(expiry_val, date):
        return expiry_val
    if isinstance(expiry_val, str):
        s = expiry_val.strip()
        for fmt in ("%Y-%m-%d", "%d%b%Y", "%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                pass
    return None


class AngelDataProvider:
    """Read-only market data provider powered by Angel One SmartAPI."""

    def __init__(
        self,
        api_key: str = "",
        client_code: str = "",
        pin: str = "",
        totp_secret: str = "",
        rate_limiter: Optional[RateLimiter] = None,
    ) -> None:
        self.api_key = api_key
        self.client_code = client_code
        self.pin = pin
        self.totp_secret = totp_secret
        self._rate_limiter = rate_limiter

        self._smart_api: Optional[Any] = None
        self._auth_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._feed_token: Optional[str] = None
        self._token_cache: dict[str, str] = dict(DEFAULT_ANGEL_TOKENS)
        self._nfo_token_cache: dict[str, str] = {}
        self._nfo_contracts_by_underlying: dict[str, list[Any]] = {}
        self._nfo_master_loaded_date: Optional[str] = None
        self._circuit_cache: dict[str, tuple[float, float]] = {}
        self._candle_cache: dict[tuple[str, str], tuple[float, int, list[Candle]]] = {}
        self._candle_cache_ttl: float = 120.0
        self._error_backoff: dict[tuple[str, str], float] = {}
        self._last_reauth_mono: float = 0.0
        self._last_session_check_mono: float = 0.0
        self._last_session_valid_cache: bool = False
        self._last_diag_mono: float = 0.0
        self._last_diag_cache: Optional[dict] = None

        if api_key and client_code and pin and totp_secret:
            self.authenticate()

    def authenticate(self, force: bool = False) -> bool:
        """Authenticate with Angel One SmartAPI using TOTP (idempotent with rate-limit backoff)."""
        if self._auth_token and self._smart_api and not force:
            return True
        try:
            from SmartApi import SmartConnect
            import pyotp

            for attempt in range(3):
                try:
                    logger.info("Authenticating with Angel One SmartAPI (Client: %s)...", self.client_code)
                    orig_cwd = os.getcwd()
                    try:
                        test_dir = os.path.join(orig_cwd, "logs", time.strftime("%Y-%m-%d"))
                        os.makedirs(test_dir, exist_ok=True)
                    except Exception:
                        import tempfile
                        os.chdir(tempfile.gettempdir())
                    try:
                        self._smart_api = SmartConnect(api_key=self.api_key)
                    finally:
                        try:
                            os.chdir(orig_cwd)
                        except Exception:
                            pass

                    totp_val = pyotp.TOTP(self.totp_secret).now()
                    session_data = self._smart_api.generateSession(self.client_code, self.pin, totp_val)

                    if not session_data or not session_data.get("status"):
                        msg = session_data.get("message", "Unknown error") if session_data else "Empty response"
                        if "exceeding access rate" in str(msg).lower() and attempt < 2:
                            time.sleep(3.0 * (attempt + 1))
                            continue
                        logger.error("Angel One session generation failed: %s", msg)
                        return False

                    data = session_data.get("data", {})
                    self._auth_token = data.get("jwtToken")
                    self._refresh_token = data.get("refreshToken")
                    self._feed_token = self._smart_api.getfeedToken()
                    self._last_session_check_mono = time.monotonic()
                    self._last_session_valid_cache = True
                    logger.info("Angel One SmartAPI authentication SUCCESSFUL! Free market data feed active.")
                    return True
                except Exception as inner_e:
                    if "exceeding access rate" in str(inner_e).lower() and attempt < 2:
                        logger.warning("Angel One login rate-limited (attempt %d/3); retrying in %.1fs...", attempt + 1, 3.0 * (attempt + 1))
                        time.sleep(3.0 * (attempt + 1))
                        continue
                    raise inner_e
            return False
        except ImportError as ie:
            logger.warning("smartapi-python or pyotp import failed (%s). Angel data feed disabled.", ie)
            return False
        except Exception as e:
            logger.error("Failed to connect to Angel One SmartAPI: %s", e)
            return False

    def get_session_diagnostics(self) -> dict:
        """Read-only session diagnostics for Angel One. Never triggers re-authentication.
        Uses 60s cache to avoid SmartAPI rate limits.
        """
        if not self._smart_api or not self._auth_token:
            return {
                "session_valid": False,
                "status": "NOT_AUTHENTICATED",
                "client_code": self.client_code,
                "error": "Not authenticated",
            }
        now_m = time.monotonic()
        if self._last_diag_cache is not None and (now_m - self._last_diag_mono) < 60.0:
            import copy
            return copy.deepcopy(self._last_diag_cache)

        try:
            if hasattr(self._smart_api, "getProfile"):
                prof = self._smart_api.getProfile(self._refresh_token)
                if isinstance(prof, dict) and prof.get("status") is False:
                    res = {
                        "session_valid": False,
                        "status": "SESSION_EXPIRED",
                        "client_code": self.client_code,
                        "error": prof.get("message", "Session expired"),
                    }
                    self._last_diag_mono = now_m
                    self._last_diag_cache = res
                    return res
            res = {
                "session_valid": True,
                "status": "CONNECTED",
                "client_code": self.client_code,
                "error": None,
            }
            self._last_diag_mono = now_m
            self._last_diag_cache = res
            return res
        except Exception as e:
            err_str = str(e)
            if "exceeding access rate" in err_str.lower():
                res = {
                    "session_valid": bool(self._auth_token),
                    "status": "CONNECTED" if self._auth_token else "RATE_LIMITED",
                    "client_code": self.client_code,
                    "error": None if self._auth_token else "Rate limited on profile endpoint",
                }
                self._last_diag_mono = now_m
                self._last_diag_cache = res
                return res

            status = "NETWORK_ERROR" if any(k in err_str.lower() for k in ("connection", "timeout", "reset", "network")) else "ERROR"
            res = {
                "session_valid": False,
                "status": status,
                "client_code": self.client_code,
                "error": err_str[:160],
            }
            self._last_diag_mono = now_m
            self._last_diag_cache = res
            return res

    def is_session_valid(self) -> bool:
        """Verify that Angel One SmartAPI session is active, auto-refreshing via TOTP after daily reset.
        Uses 60s cache to avoid hammering SmartAPI rate limits.
        """
        if not self._smart_api or not self._auth_token:
            if self.api_key and self.client_code and self.pin and self.totp_secret:
                now_m = time.monotonic()
                if now_m - self._last_reauth_mono > 60.0:
                    self._last_reauth_mono = now_m
                    ok = self.authenticate(force=True)
                    self._last_session_check_mono = now_m
                    self._last_session_valid_cache = ok
                    return ok
            return False

        now_m = time.monotonic()
        if (now_m - self._last_session_check_mono) < 60.0:
            return self._last_session_valid_cache

        try:
            if hasattr(self._smart_api, "getProfile"):
                prof = self._smart_api.getProfile(self._refresh_token)
                if isinstance(prof, dict) and prof.get("status") is False:
                    if self.api_key and self.client_code and self.pin and self.totp_secret:
                        if now_m - self._last_reauth_mono > 60.0:
                            logger.info("Angel One daily token expired; auto-refreshing session via TOTP...")
                            self._last_reauth_mono = now_m
                            ok = self.authenticate(force=True)
                            self._last_session_check_mono = now_m
                            self._last_session_valid_cache = ok
                            return ok
                    self._last_session_check_mono = now_m
                    self._last_session_valid_cache = False
                    return False
            self._last_session_check_mono = now_m
            self._last_session_valid_cache = True
            return True
        except Exception as e:
            err_str = str(e)
            if "exceeding access rate" in err_str.lower():
                logger.warning("Angel One rate limit encountered on profile check; retaining valid session token state and backing off for 60s.")
                self._last_session_check_mono = now_m
                self._last_session_valid_cache = bool(self._auth_token)
                return bool(self._auth_token)
            logger.warning("Angel One session validity check failed: %s", e)
            self._last_session_check_mono = now_m
            self._last_session_valid_cache = False
            return False

    def _ensure_nfo_master_loaded(self) -> None:
        """Download and daily-cache Angel One OpenAPIScripMaster NFO OPTSTK contracts."""
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        if self._nfo_master_loaded_date == today_str and self._nfo_contracts_by_underlying:
            return

        import json
        import requests
        from apex3.strategy.options_resolver import OptionContractSpec, format_zerodha_monthly_symbol

        cache_dir = os.path.join(os.getcwd(), "logs")
        cache_file = os.path.join(cache_dir, f"angel_nfo_optstk_{today_str}.json")
        raw_items: list[dict] = []

        try:
            if os.path.exists(cache_file) and os.path.getsize(cache_file) > 1000:
                with open(cache_file, "r", encoding="utf-8") as f:
                    raw_items = json.load(f)
            else:
                logger.info("Fetching Angel One OpenAPIScripMaster for NFO option contracts...")
                resp = requests.get(
                    "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json",
                    timeout=30,
                )
                resp.raise_for_status()
                all_master = resp.json()
                raw_items = [
                    item for item in all_master
                    if item.get("exch_seg") == "NFO" and item.get("instrumenttype") == "OPTSTK"
                ]
                try:
                    os.makedirs(cache_dir, exist_ok=True)
                    with open(cache_file, "w", encoding="utf-8") as f:
                        json.dump(raw_items, f)
                except Exception:
                    pass
        except Exception as e:
            logger.error("Failed to load Angel One NFO scrip master: %s", e)
            return

        by_und: dict[str, list[OptionContractSpec]] = {}
        tok_map: dict[str, str] = {}
        today_d = datetime.now(IST).date()

        for item in raw_items:
            und = str(item.get("name") or "").strip().upper()
            angel_sym = str(item.get("symbol") or "").strip().upper()
            tok = str(item.get("token") or "").strip()
            exp_d = parse_expiry_date(item.get("expiry"))
            if not und or not angel_sym or not tok or exp_d is None:
                continue
            opt_type = "CE" if angel_sym.endswith("CE") else ("PE" if angel_sym.endswith("PE") else "")
            if not opt_type:
                continue
            try:
                strike = round(float(item.get("strike", 0.0)) / 100.0, 2)
                lot = int(float(item.get("lotsize", 1) or 1))
                tick = float(item.get("tick_size", 5.0) or 5.0)
                if tick >= 1.0:
                    tick = round(tick / 100.0, 4)
            except Exception:
                continue
            if strike <= 0 or lot <= 0:
                continue

            z_sym = format_zerodha_monthly_symbol(und, exp_d, strike, opt_type)
            spec = OptionContractSpec(
                underlying=und,
                expiry_date=exp_d,
                strike=strike,
                option_type=opt_type,
                lot_size=lot,
                tick_size=tick if tick > 0 else 0.05,
                zerodha_symbol=z_sym,
                angel_symbol=angel_sym,
                angel_token=tok,
                dte=(exp_d - today_d).days,
            )
            by_und.setdefault(und, []).append(spec)
            tok_map[angel_sym] = tok
            tok_map[z_sym] = tok

        self._nfo_contracts_by_underlying = by_und
        self._nfo_token_cache = tok_map
        self._nfo_master_loaded_date = today_str
        logger.info(
            "Cached %d NFO OPTSTK contracts across %d underlyings from Angel One master.",
            sum(len(v) for v in by_und.values()),
            len(by_und),
        )

    def get_nfo_option_contracts(self, underlying: str) -> list[Any]:
        """Return active NFO stock option contracts for `underlying` from Angel One scrip master."""
        self._ensure_nfo_master_loaded()
        clean = underlying.replace("-EQ", "").strip().upper()
        return list(self._nfo_contracts_by_underlying.get(clean, []))

    def get_option_quotes_batch(self, contracts: list[Any]) -> dict[str, Quote]:
        """Fetch live FULL NFO depth quotes for OptionContractSpec objects, keyed by zerodha_symbol."""
        if not contracts:
            return {}
        query_syms: list[str] = []
        for c in contracts:
            z_sym = getattr(c, "zerodha_symbol", "") or ""
            a_sym = getattr(c, "angel_symbol", "") or z_sym
            a_tok = getattr(c, "angel_token", "") or ""
            if a_tok and z_sym:
                self._nfo_token_cache[z_sym] = a_tok
                self._nfo_token_cache[a_sym] = a_tok
            if z_sym:
                query_syms.append(z_sym)
        return self.get_quotes_batch(query_syms, exchange="NFO")

    def resolve_token(self, symbol: str, exchange: str = "NSE") -> str:
        """Resolve exchange symbol token for Angel One. Fails closed on unmapped symbols."""
        if exchange.upper() == "NFO":
            clean_nfo = symbol.strip().upper()
            if clean_nfo in self._nfo_token_cache:
                return self._nfo_token_cache[clean_nfo]
            self._ensure_nfo_master_loaded()
            if clean_nfo in self._nfo_token_cache:
                return self._nfo_token_cache[clean_nfo]
            logger.error("Unknown Angel One NFO token mapping for symbol %s", clean_nfo)
            return ""

        clean = symbol.replace("-EQ", "").upper()
        if clean in self._token_cache:
            return self._token_cache[clean]
        if self._smart_api and self._auth_token and hasattr(self._smart_api, "searchScrip"):
            try:
                res = self._smart_api.searchScrip(exchange, clean)
                if isinstance(res, dict) and res.get("status") and isinstance(res.get("data"), list):
                    target_ts = f"{clean}-EQ"
                    for item in res["data"]:
                        if isinstance(item, dict) and str(item.get("tradingsymbol", "")).upper() == target_ts:
                            tok = str(item.get("symboltoken", "")).strip()
                            if tok:
                                self._token_cache[clean] = tok
                                return tok
            except Exception as e:
                logger.debug("Angel One searchScrip lookup failed for %s: %s", clean, e)
        logger.error("Unknown Angel One token mapping for symbol %s in %s (no default fallback)", clean, exchange)
        return ""

    def _parse_market_item(self, item: dict, symbol: str, exchange: str) -> Quote:
        """Parse raw SmartAPI getMarketData item into Quote with strict freshness checks."""
        clean = symbol.replace("-EQ", "").upper()
        token = str(item.get("symbolToken", ""))
        is_index = clean in ("NIFTY 50", "NIFTY", "NSEI", "^NSEI", "NIFTY BANK", "BANKNIFTY") or token == "99926000"

        ltp = float(item.get("ltp", 0.0) or 0.0)
        depth = item.get("depth", {})
        buy_levels = depth.get("buy", []) if isinstance(depth, dict) else []
        sell_levels = depth.get("sell", []) if isinstance(depth, dict) else []

        best_bid = float(buy_levels[0].get("price", 0.0) or 0.0) if buy_levels else 0.0
        best_ask = float(sell_levels[0].get("price", 0.0) or 0.0) if sell_levels else 0.0
        best_bid_qty = int(buy_levels[0].get("quantity", 0) or 0) if buy_levels else 0
        best_ask_qty = int(sell_levels[0].get("quantity", 0) or 0) if sell_levels else 0
        total_bid_qty = sum(int(lvl.get("quantity", 0) or 0) for lvl in buy_levels if isinstance(lvl, dict))
        total_ask_qty = sum(int(lvl.get("quantity", 0) or 0) for lvl in sell_levels if isinstance(lvl, dict))
        vol = int(item.get("tradeVolume", item.get("volume", 0)) or 0)
        oi = int(item.get("opnInterest", item.get("openInterest", 0)) or 0)

        # Cache exchange circuit limits
        up_c = float(item.get("upperCircuit", 0.0) or 0.0)
        low_c = float(item.get("lowerCircuit", 0.0) or 0.0)
        if up_c > 0 and low_c > 0:
            self._circuit_cache[clean] = (low_c, up_c)

        # Parse exchange feed timestamp (FAIL CLOSED IF MISSING — do NOT invent from local time)
        feed_str = item.get("exchFeedTime") or item.get("exchTradeTime")
        feed_dt = None
        if feed_str:
            for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
                try:
                    feed_dt = datetime.strptime(feed_str, fmt).replace(tzinfo=IST)
                    break
                except Exception:
                    pass

        now_ist = datetime.now(IST)
        if feed_dt is not None:
            age_sec = (now_ist - feed_dt).total_seconds()
            is_time_fresh = (-15.0 <= age_sec <= 15.0)
            quote_ts = feed_dt
        else:
            is_time_fresh = False
            quote_ts = now_ist

        if is_index:
            # Index quotes do not have order-book depth on the exchange.
            # Validity requires real exchange timestamp and positive LTP.
            is_fresh = bool(feed_dt is not None and is_time_fresh and ltp > 0.0)
        else:
            # Stock quotes require real exchange timestamp, positive LTP, and valid top-of-book depth
            is_valid_depth = (best_bid > 0.0 and best_ask > 0.0 and best_ask >= best_bid)
            is_fresh = bool(feed_dt is not None and is_time_fresh and ltp > 0.0 and is_valid_depth)

        return Quote(
            symbol=clean,
            exchange=exchange,
            last_price=ltp,
            bid=best_bid,
            ask=best_ask,
            volume=vol,
            timestamp=quote_ts,
            is_fresh=is_fresh,
            bid_qty=best_bid_qty,
            ask_qty=best_ask_qty,
            total_bid_qty=total_bid_qty,
            total_ask_qty=total_ask_qty,
            open_interest=oi,
        )

    def get_quotes_batch(self, symbols: list[str], exchange: str = "NSE") -> dict[str, Quote]:
        """Fetch live quote snapshots for multiple symbols in a single batch request."""
        quotes: dict[str, Quote] = {}
        now_ist = datetime.now(IST)

        clean_symbols = [s.replace("-EQ", "").upper() for s in symbols]
        tokens_map: dict[str, str] = {}
        for sym in clean_symbols:
            tok = self.resolve_token(sym, exchange)
            if tok:
                tokens_map[tok] = sym
            else:
                quotes[sym] = Quote(
                    symbol=sym,
                    exchange=exchange,
                    last_price=0.0,
                    bid=0.0,
                    ask=0.0,
                    volume=0,
                    timestamp=now_ist,
                    is_fresh=False,
                )

        if not tokens_map or not self._smart_api:
            for sym in clean_symbols:
                if sym not in quotes:
                    quotes[sym] = Quote(
                        symbol=sym,
                        exchange=exchange,
                        last_price=0.0,
                        bid=0.0,
                        ask=0.0,
                        volume=0,
                        timestamp=now_ist,
                        is_fresh=False,
                    )
            return quotes

        if self._rate_limiter:
            acquired = self._rate_limiter.acquire("quotes", timeout=2.0)
            if not acquired:
                logger.warning("Rate limit timeout acquiring quotes token for batch (%d symbols)", len(tokens_map))
                for sym in clean_symbols:
                    if sym not in quotes:
                        quotes[sym] = Quote(
                            symbol=sym,
                            exchange=exchange,
                            last_price=0.0,
                            bid=0.0,
                            ask=0.0,
                            volume=0,
                            timestamp=now_ist,
                            is_fresh=False,
                        )
                return quotes

        token_list = list(tokens_map.keys())
        chunk_size = 50
        for i in range(0, len(token_list), chunk_size):
            chunk = token_list[i : i + chunk_size]
            try:
                if hasattr(self._smart_api, "getMarketData"):
                    m_data = self._smart_api.getMarketData(
                        mode="FULL",
                        exchangeTokens={exchange: chunk},
                    )
                    if m_data and m_data.get("status") and "data" in m_data:
                        fetched = m_data["data"].get("fetched", [])
                        for item in fetched:
                            tok = str(item.get("symbolToken", ""))
                            sym = tokens_map.get(tok)
                            if not sym:
                                ts = str(item.get("tradingSymbol", "")).replace("-EQ", "").upper()
                                if ts in clean_symbols:
                                    sym = ts
                            if not sym and len(chunk) == 1 and len(clean_symbols) == 1:
                                sym = clean_symbols[0]
                            if sym:
                                quotes[sym] = self._parse_market_item(item, sym, exchange)
            except Exception as e:
                logger.error("Error in getMarketData batch chunk: %s", e)

        # Fallback for any symbols missing in batch response
        for sym in clean_symbols:
            if sym not in quotes:
                quotes[sym] = Quote(
                    symbol=sym,
                    exchange=exchange,
                    last_price=0.0,
                    bid=0.0,
                    ask=0.0,
                    volume=0,
                    timestamp=now_ist,
                    is_fresh=False,
                )

        return quotes

    def get_quote(self, symbol: str, exchange: str = "NSE") -> Quote:
        """Fetch live quote snapshot from Angel One with true market depth and exchange timestamp."""
        res = self.get_quotes_batch([symbol], exchange=exchange)
        clean = symbol.replace("-EQ", "").upper()
        return res.get(
            clean,
            Quote(
                symbol=clean,
                exchange=exchange,
                last_price=0.0,
                bid=0.0,
                ask=0.0,
                volume=0,
                timestamp=datetime.now(IST),
                is_fresh=False,
            ),
        )

    def get_historical(
        self,
        symbol: str,
        interval: str,
        from_dt: Optional[datetime] = None,
        to_dt: Optional[datetime] = None,
        exchange: str = "NSE",
    ) -> list[Candle]:
        """Fetch historical candles from Angel One."""
        clean = symbol.replace("-EQ", "").upper()
        token = self.resolve_token(clean, exchange)

        if from_dt is None:
            from_dt = datetime.now(IST) - timedelta(days=5)
        if to_dt is None:
            to_dt = datetime.now(IST)

        # Normalize interval ("5min" -> "FIVE_MINUTE", "1min" -> "ONE_MINUTE")
        angel_interval = "FIVE_MINUTE"
        if interval in ("1min", "1m", "minute"):
            angel_interval = "ONE_MINUTE"
        elif interval in ("15min", "15m"):
            angel_interval = "FIFTEEN_MINUTE"
        elif interval in ("1d", "day"):
            angel_interval = "ONE_DAY"

        # Determine bar bucket for clock boundary invalidation (respect explicit to_dt if supplied)
        now_ist_ref = datetime.now(IST)
        to_dt_ist = to_dt.replace(tzinfo=IST) if to_dt.tzinfo is None else to_dt.astimezone(IST)
        effective_ref = min(now_ist_ref, to_dt_ist)
        now_ts = effective_ref.timestamp()
        if angel_interval == "FIVE_MINUTE":
            bar_bucket = int(now_ts) // 300
        elif angel_interval == "ONE_MINUTE":
            bar_bucket = int(now_ts) // 60
        elif angel_interval == "FIFTEEN_MINUTE":
            bar_bucket = int(now_ts) // 900
        else:
            bar_bucket = int(now_ts) // 300

        # Check short-term candle cache scoped by (exchange, symbol, interval) & clock bar bucket
        cache_key = (exchange.upper(), clean, interval)
        now_mono = time.monotonic()
        if cache_key in self._candle_cache:
            cached_t, cached_bucket, cached_candles = self._candle_cache[cache_key]
            if (bar_bucket == cached_bucket) and (now_mono - cached_t) < self._candle_cache_ttl and cached_candles:
                return cached_candles

        # Check error backoff cooldown (e.g. rate limit 429); FAIL CLOSED on candle-boundary mismatch!
        if cache_key in self._error_backoff:
            if now_mono < self._error_backoff[cache_key]:
                if cache_key in self._candle_cache:
                    _, cached_bucket, cached_candles = self._candle_cache[cache_key]
                    if cached_candles and cached_bucket == bar_bucket:
                        return cached_candles
                    if cached_candles and cached_bucket != bar_bucket:
                        logger.warning(
                            "Candle-boundary cache mismatch for %s (%s): refusing stale bucket %s != %s",
                            clean, interval, cached_bucket, bar_bucket,
                        )
                return []
            else:
                del self._error_backoff[cache_key]

        if self._smart_api:
            if self._rate_limiter:
                acquired = self._rate_limiter.acquire("historical", timeout=4.0)
                if not acquired:
                    logger.warning("Rate limit timeout acquiring historical token for %s", clean)
                    if cache_key in self._candle_cache:
                        _, cached_bucket, cached_candles = self._candle_cache[cache_key]
                        if cached_candles and cached_bucket == bar_bucket:
                            logger.info("Serving same-bucket cached candles for %s due to rate limit timeout", clean)
                            return cached_candles
                        logger.warning(
                            "Candle-boundary cache mismatch for %s (%s) on rate limit: failing closed (%s != %s)",
                            clean, interval, cached_bucket, bar_bucket,
                        )
                    return []

            try:
                hist_params = {
                    "exchange": exchange,
                    "symboltoken": token,
                    "interval": angel_interval,
                    "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"),
                    "todate": to_dt.strftime("%Y-%m-%d %H:%M"),
                }
                res = self._smart_api.getCandleData(hist_params)
                # Space calls to respect Angel One rate limit
                time.sleep(0.35)
                if res and res.get("status") and "data" in res:
                    candles = []
                    for row in res["data"]:
                        t_str = row[0]
                        dt = datetime.fromisoformat(t_str.replace("Z", "+00:00")).astimezone(IST)
                        now_ist = effective_ref
                        int_upper = str(interval).upper()
                        if "1MIN" in int_upper or "1M" in int_upper or "ONE_MIN" in int_upper or int_upper == "MINUTE":
                            tf_min = 1
                        elif "3MIN" in int_upper or "3M" in int_upper or "THREE_MIN" in int_upper:
                            tf_min = 3
                        elif "15MIN" in int_upper or "15M" in int_upper or "FIFTEEN" in int_upper:
                            tf_min = 15
                        elif "30MIN" in int_upper or "30M" in int_upper or "THIRTY" in int_upper:
                            tf_min = 30
                        elif "60MIN" in int_upper or "60M" in int_upper or "1H" in int_upper or "HOUR" in int_upper:
                            tf_min = 60
                        elif "1D" in int_upper or "DAY" in int_upper:
                            tf_min = 1440
                        else:
                            tf_min = 5
                        is_done = now_ist >= (dt + timedelta(minutes=tf_min))
                        candles.append(
                            Candle(
                                timestamp=dt,
                                open=float(row[1]),
                                high=float(row[2]),
                                low=float(row[3]),
                                close=float(row[4]),
                                volume=int(row[5]),
                                is_complete=is_done,
                            )
                        )
                    if candles:
                        self._candle_cache[cache_key] = (now_mono, bar_bucket, candles)
                    return candles
            except Exception as e:
                logger.error("Angel One get_historical error for %s: %s", clean, e)
                self._error_backoff[cache_key] = now_mono + 10.0  # 10s cooldown
                if cache_key in self._candle_cache:
                    _, cached_bucket, cached_candles = self._candle_cache[cache_key]
                    if cached_candles and cached_bucket == bar_bucket:
                        return cached_candles
                    logger.warning(
                        "Candle-boundary cache mismatch for %s (%s) after API error: failing closed (%s != %s)",
                        clean, interval, cached_bucket, bar_bucket,
                    )

        return []

    def get_instrument_info(self, symbol: str, exchange: str = "NSE") -> InstrumentInfo:
        """Fetch instrument info with verified circuit limits from exchange."""
        clean = symbol.replace("-EQ", "").upper()
        token = self.resolve_token(clean, exchange)
        low_c, up_c = self._circuit_cache.get(clean, (0.0, 0.0))
        tick = 0.05
        lot_mult = 1

        return InstrumentInfo(
            symbol=clean,
            exchange=exchange,
            tick_size=tick,
            lot_size=1,
            order_lot_size=1,
            lot_multiplier=lot_mult,
            instrument_token=token,
            upper_circuit=up_c,
            lower_circuit=low_c,
            mis_available=True,
        )
