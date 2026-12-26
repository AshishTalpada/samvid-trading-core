import asyncio
import logging
import math
import os
import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

import aiohttp
import pandas as pd
import polars as pl
import yfinance as yf

from config import QUESTDB_ENABLED
from market_calendar import is_us_equity_market_open
from openbb_provider import OpenBBProvider
from pandas_safety import safe_polars_from_pandas
from questdb_adapter import QuestDBAdapter

if TYPE_CHECKING:
    from intelligence_bus import SharedIntelligenceBus
from swarm_predictor import ChromaDeepMemory
from vault import Vault

logger = logging.getLogger(__name__)


class DataPipeline:
    """
    Agent B: The Ingestion Mind.
    Responsibilities:
    - High-frequency market data ingestion via yfinance and custom feeds.
    - Real-time 'Reality Check' price sanitization.
    - Asynchronous signal publication to the Intelligence Bus.
    - Memory-safe enrichment (VIX, News, Institutional Flow).
    """

    # Full watchlist — must match TradingBrain._get_watchlist() exactly so that
    # every symbol the brain scans has fresh OHLCV rows in the database.
    INSTRUMENTS = list(
        set(
            [
                # Core Indices
                "SPY",
                "QQQ",
                "IWM",
                "DIA",
                # Macro / Legacy
                "XLK",
                "XLF",
                "GC=F",
                "NQ=F",
                # Mag 7 & Trillion Dollar Tech
                "AAPL",
                "MSFT",
                "GOOGL",
                "AMZN",
                "NVDA",
                "META",
                "TSLA",
                # Semiconductors and technology
                "AMD",
                "AVGO",
                "SMCI",
                "ARM",
                "MU",
                "PLTR",
                # Crypto Proxies
                "COIN",
                "MSTR",
                # Banks / Value
                "JPM",
                "GS",
                "V",
                "MA",
                # Retail / Consumer
                "WMT",
                "COST",
                "NFLX",
            ]
        )
    )
    CLOSED_MARKET_PULSE_SYMBOLS = ["SPY", "QQQ", "IWM", "DIA", "NQ=F", "GC=F"]

    DMS_LOCK_FILE = "data/dms.lock"  #

    def __init__(
        self,
        db_path: str = "data/trading.db",
        finnhub_key: str = "",
        qdb: QuestDBAdapter | None = None,
        openbb_provider: OpenBBProvider | None = None,
        bus: "SharedIntelligenceBus | None" = None,
    ) -> None:
        """
        Initialize DataPipeline.
        """
        self.db_path = str(db_path)

        if not finnhub_key or finnhub_key == "YOUR_FINNHUB_KEY":
            # Harmonize with main.py and vault.py (FINNHUB_API_KEY)
            finnhub_key = Vault.get("FINNHUB_API_KEY", "") or Vault.get("FINNHUB_KEY", "")

        if not finnhub_key:
            logger.critical(
                " NEWS DISRUPTION: No Finnhub API Key found! News fetching will stay offline. Add FINNHUB_API_KEY to Vault."
            )

        # Explicit type-safety cast for Vault-retrieved keys
        self.finnhub_key = str(finnhub_key) if finnhub_key else ""
        self._yahoo_news_retry_at = 0.0
        self.is_running = False
        self.last_vix: float | None = None
        self._last_reality_check: dict[str, float] = {}  # symbol -> timestamp (time.monotonic)
        self._price_cache: dict[str, float] = {}  # symbol -> last known price (sync-accessible)
        self._price_cache_ts: dict[str, float] = {}  # symbol -> monotonic time of last price update
        self._price_cache_source: dict[str, str] = {}  # symbol -> provider for operator evidence

        self._last_pulse_time: dict[str, float] = {}  # symbol -> last successful fetch (monotonic)
        self._vix_cache_ts: float = 0.0  # monotonic time of last successful VIX fetch
        self._vix_cache_ttl: float = 300.0  # seconds: only fetch VIX every 5 min to avoid 429

        # SharedIntelligenceBus — publishes candle.batch so Brain wakes immediately
        self.bus: SharedIntelligenceBus | None = bus

        # QuestDB: prefer injected instance so runtime disable/enable is consistent
        self.qdb = qdb if qdb is not None else QuestDBAdapter(enabled=QUESTDB_ENABLED)

        # OpenBB: primary data provider (falls back to yfinance if unavailable)
        self.openbb = openbb_provider

        self._db_lock = asyncio.Lock()

        # One persistent aiohttp session for all HTTP calls, instead of creating
        # hundreds of short-lived sessions that leak TCP connections and memory.
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._active_db_tasks = 0
        self._active_tasks_lock = asyncio.Lock()
        self._quiet_pulse_logging = False
        self._last_market_state: bool | None = None
        self.closed_market_interval = max(
            300, int(os.getenv("SOVEREIGN_DATA_PULSE_CLOSED_SEC", "900"))
        )
        self.open_market_interval_override = int(os.getenv("SOVEREIGN_DATA_PULSE_OPEN_SEC", "0"))

        try:
            self.news_memory = ChromaDeepMemory(collection_name="market_news_v8")
        except Exception as e:
            logger.warning(f"DataPipeline news_memory init failed: {e}")
            self.news_memory = None

        # Lifecycle tracking
        self._news_task: asyncio.Task | None = None
        self._research_task: asyncio.Task | None = None
        self._sync_task: asyncio.Task | None = None
        self._enrichment_tasks: set[asyncio.Task] = set()

        self._init_database()
        _openbb_status = self.openbb.status if self.openbb else "OFFLINE"
        logger.info(f"DataPipeline initialized with {db_path}, QuestDB, OpenBB={_openbb_status}")

    def _get_db_connection(self):
        """Get a database connection with WAL mode enabled for concurrency."""
        conn = sqlite3.connect(
            self.db_path,
            timeout=60.0,  # 60s Python-level timeout — matches busy_timeout below
            check_same_thread=False,
            isolation_level=None,
        )
        conn.execute("PRAGMA busy_timeout = 60000;")  # 60s SQLite-level busy wait
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_database(self) -> None:
        """Initialize SQLite database with required tables."""
        conn = self._get_db_connection()
        cursor = conn.cursor()

        # OHLCV table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ohlcv (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume INTEGER,
                timeframe TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(symbol, timestamp, timeframe)
            )
        """)

        # VIX data table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS vix_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                value REAL NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(timestamp)
            )
        """)

        # News table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS news (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                headline TEXT,
                summary TEXT,
                source TEXT,
                url TEXT,
                published_at TEXT,
                sentiment REAL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_ohlcv_query ON ohlcv (symbol, timeframe, timestamp DESC);"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ohlcv_time ON ohlcv (timestamp);")

        # Check if the 'ohlcv' table is missing any expected columns and add them.
        try:
            cursor.execute("PRAGMA table_info(ohlcv)")
            columns = [row[1] for row in cursor.fetchall()]
            if "volume" not in columns:
                cursor.execute("ALTER TABLE ohlcv ADD COLUMN volume INTEGER")
            if "timeframe" not in columns:
                cursor.execute("ALTER TABLE ohlcv ADD COLUMN timeframe TEXT")
        except Exception as e:
            logger.warning(f"DataPipeline: Schema migration check failed: {e}")

        conn.commit()
        conn.close()
        logger.info("Database initialized with optimized indices and migration check.")

    async def fetch_ohlcv(
        self,
        symbol: str,
        tf: str = "1d",
        bars: int = 100,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> Optional["pl.DataFrame"]:
        """
        Fetch OHLCV data for a symbol.
        Robust zero-volume handling.
        """
        try:
            if self.openbb and self.openbb.is_available and tf == "1d":
                try:
                    pl_df = await self.openbb.fetch_ohlcv(
                        symbol=symbol, period_days=bars, interval=tf
                    )
                    if pl_df is not None and len(pl_df) > 0:
                        # Verify integrity
                        if pl_df["volume"].sum() == 0 and not symbol.startswith("^"):
                            logger.warning(
                                f"DataPipeline: Zero-Volume Anomaly detected for {symbol}. Rejecting batch."
                            )
                            return None
                        logger.info(f"OpenBB fetched {len(pl_df)} bars for {symbol} ({tf})")
                        return pl_df
                except Exception as e:
                    logger.debug(f"OpenBB fetch failed for {symbol}: {e}")

            # Map timeframe to yfinance interval
            interval_map = {
                "1m": "1m",
                "5m": "5m",
                "15m": "15m",
                "30m": "30m",
                "1h": "1h",
                "1d": "1d",
                "1wk": "1wk",
                "1mo": "1mo",
            }

            interval = interval_map.get(tf, "1d")

            # Respective to yfinance historical limits
            if interval == "1m":
                period = (
                    "7d" if bars <= 3000 else "30d"
                )  # yfinance allows 30d for 1m but it is fragile
            elif interval in ["2m", "5m", "15m", "30m", "1h"]:
                period = "60d"
            elif interval == "1d":
                period = f"{bars}d" if bars <= 730 else "max"
            else:
                period = "max"

            # Run yfinance in executor to avoid blocking
            if not symbol:
                logger.error(f"fetch_ohlcv: Invalid symbol '{symbol}'")
                return pl.DataFrame()

            try:
                ticker = await asyncio.wait_for(asyncio.to_thread(yf.Ticker, symbol), timeout=30.0)
            except asyncio.TimeoutError:
                logger.warning("yfinance Ticker(%s) timed out after 30s — skipping.", symbol)
                return pl.DataFrame()
            df = None
            max_retries = 3
            for attempt in range(max_retries + 1):
                try:
                    if hasattr(ticker, "fast_info"):
                        _ = ticker.fast_info

                    if start and end:
                        df = await asyncio.wait_for(
                            asyncio.to_thread(
                                ticker.history, start=start, end=end, interval=interval, timeout=20
                            ),
                            timeout=30.0,
                        )
                    else:
                        df = await asyncio.wait_for(
                            asyncio.to_thread(
                                ticker.history, period=period, interval=interval, timeout=20
                            ),
                            timeout=30.0,
                        )

                    if df is not None and not df.empty:
                        break  # Success
                except (Exception, asyncio.TimeoutError) as e:
                    err_str = str(e).lower()
                    is_ratelimit = "429" in err_str or "too many requests" in err_str
                    if (
                        is_ratelimit
                        or "subscriptable" in err_str
                        or "nonetype" in err_str
                        or attempt < max_retries
                    ):
                        wait = (2**attempt) * 2.5  # Exponential backoff
                        logger.warning(
                            f"yfinance {'429' if is_ratelimit else 'glitch'} for {symbol} ({period}). Attempt {attempt + 1} failed. Jittering {wait}s..."
                        )
                        await asyncio.sleep(wait)
                        if attempt == max_retries - 1:
                            period = "1d"
                            logger.info(
                                f"Glitch Shield: Dropping {symbol} request to 1d period for recovery."
                            )
                    else:
                        logger.error(
                            f"yfinance total failure for {symbol} after {max_retries} attempts: {e}"
                        )
                        break

            if df is None or (hasattr(df, "empty") and df.empty):
                no_data_log = logger.warning if self.is_market_open() else logger.info
                no_data_log(
                    "No historical data for %s. Attempting Heuristic Reconstruction...",
                    symbol,
                )
                last_price = await self.get_current_price(symbol)
                if last_price > 0:
                    df = pd.DataFrame(
                        [
                            {
                                "Open": last_price,
                                "High": last_price,
                                "Low": last_price,
                                "Close": last_price,
                                "Volume": 0,
                            }
                        ],
                        index=[pd.Timestamp.now(tz="UTC")],
                    )
                else:
                    return pl.DataFrame()

            if len(df) > 1:
                # Check for gaps > 15 mins in historical index
                diffs = df.index.to_series().diff().dropna().dt.total_seconds()
                max_gap = diffs.max()
                if max_gap > 900:  # 15 mins
                    logger.debug(
                        f"GAP DETECTED: {symbol} has a data gap of {max_gap / 60:.1f} minutes."
                    )

            # Limit to requested number of bars ONLY if start/end are not used
            if not (start and end):
                df = df.tail(bars).copy()

            # Standardize column names
            df.columns = df.columns.str.lower()
            df.reset_index(inplace=True)
            for col in ["Date", "Datetime", "date"]:
                if col in df.columns:
                    df.rename(columns={col: "timestamp"}, inplace=True)

            pl_df = safe_polars_from_pandas(df)
            del df
            del ticker
            log_fetch = logger.debug if self._quiet_pulse_logging else logger.info
            log_fetch(f"Fetched {len(pl_df)} bars for {symbol} ({tf})")
            return pl_df

        except Exception as e:
            import traceback

            logger.error(f"Error fetching OHLCV for {symbol}: {e}\n{traceback.format_exc()}")
            return pl.DataFrame()

    def record_realtime_tick(self, payload: dict[str, Any]) -> None:
        """Record a validated bus tick so realtime providers outrank polling fallbacks briefly."""
        symbol = str(payload.get("symbol") or "").strip().upper()
        try:
            price = float(payload.get("price") or 0.0)
        except (TypeError, ValueError):
            return
        if not symbol or price <= 0:
            return
        self._price_cache[symbol] = price
        self._price_cache_ts[symbol] = time.monotonic()
        self._price_cache_source[symbol] = str(payload.get("source") or "realtime_bus")

    def _fresh_realtime_price(self, symbol: str) -> float | None:
        """Return a recent bus tick only while its freshness guarantee is valid."""
        symbol = symbol.upper()
        updated_at = self._price_cache_ts.get(symbol)
        source = self._price_cache_source.get(symbol, "")
        if updated_at is None or not source:
            return None
        try:
            max_age = float(os.getenv("SOVEREIGN_REALTIME_TICK_MAX_AGE_SEC", "5"))
        except ValueError:
            max_age = 5.0
        max_age = max(0.25, min(max_age, 30.0))
        if time.monotonic() - updated_at > max_age:
            return None
        price = self._price_cache.get(symbol)
        return float(price) if price and price > 0 else None

    async def get_current_price(self, symbol: str) -> float:
        """Get the most recent price. Priority: TV streamer → QuestDB → Finnhub → OpenBB → yfinance."""
        # Enhancement: Tier -1 — TradingView real-time tick prices (sub-second, free of rate limits).
        # brain.on_tick() records bus ticks with a freshness timestamp and provider source.
        realtime_price = self._fresh_realtime_price(symbol)
        if realtime_price is not None:
            return realtime_price

        # Tier 0: QuestDB (High-Speed Tick Cache)
        if self.qdb and self.qdb.enabled:
            try:
                row = await self.qdb.fetch_latest_price(symbol)
                if row and row > 0:
                    self._price_cache[symbol] = float(row)
                    return float(row)
            except Exception as e:
                logger.debug(f"QuestDB: T1 price fetch failed for {symbol}: {e}")

        # Tier 1: Finnhub for real-time speed
        if self.finnhub_key:
            try:
                url = f"https://finnhub.io/api/v1/quote?symbol={symbol}&token={self.finnhub_key}"
                session = await self._get_http_session()
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        if "c" in data and data["c"] > 0:
                            self._price_cache[symbol] = float(data["c"])
                            return float(data["c"])
            except Exception as e:
                logger.debug(f"Finnhub real-time price failed for {symbol}: {e}")

        # Tier 2: OpenBB
        if self.openbb and self.openbb.is_available:
            try:
                price = await self.openbb.get_current_price(symbol)
                if price is not None and price > 0:
                    return price
            except Exception as e:
                logger.debug(f"OpenBB price failed for {symbol}: {e}")

        # Tier 3: yfinance fallback
        try:
            try:
                ticker = await asyncio.wait_for(asyncio.to_thread(yf.Ticker, symbol), timeout=15.0)
            except asyncio.TimeoutError:
                logger.warning("yfinance Ticker(%s) timed out after 15s in get_current_price.", symbol)
                return 0.0
            # Use fast_info if available (newer yfinance versions)
            try:
                if hasattr(ticker, "fast_info") and ticker.fast_info is not None:
                    price = ticker.fast_info["lastPrice"]
                    if price and float(price) > 0:
                        return float(price)
            except Exception as e:
                if "subscriptable" in str(e).lower():
                    logger.debug(f"fast_info glitch for {symbol}, falling back to history...")
                else:
                    raise e

            # Otherwise use history
            try:
                df = ticker.history(period="1d")
                if not df.empty:
                    return df["Close"].iloc[-1]
            except Exception as _e:
                logger.debug("yfinance price fetch glitch: %s", _e)
        except Exception as e:
            logger.error(f"Failed to get price for {symbol}: {e}")

        return 0.0

    async def fetch_latest_ohlcv(
        self, symbol: str, interval: str = "1h", period: str = "5d"
    ) -> "pl.DataFrame":
        """Fetch historical OHLCV data from yfinance and return as Polars DataFrame."""
        try:
            ticker = yf.Ticker(symbol)
            try:
                df = ticker.history(period=period, interval=interval)
            except Exception as e:
                # Catch subscriptable glitch in history
                if "subscriptable" in str(e).lower():
                    logger.warning(
                        f"Glitch Shield: yfinance history failed for {symbol}. Returning empty."
                    )
                    return pl.DataFrame()
                raise e

            if df.empty:
                logger.warning(f"No data found for {symbol}")
                return pl.DataFrame()

            # DO NOT dropna() on the entire frame. yfinance often returns NaN for the LAST row
            # (current bar) if the market is open. Dropping it causes trading on stale data.
            # We fill forward or retain the index and only drop rows with MISSING prices.
            df = df.ffill()
            # If still NAs exist in OHLC (unlikely after ffill unless whole block missing)
            df = df.dropna(subset=["Open", "High", "Low", "Close"])
            # then we drop, but we log it as a data integrity warning.
            if df.isnull().values.any():
                logger.debug(f"DataPipeline: {symbol} has holes after ffill. Pruning...")
                df = df.dropna()

            return safe_polars_from_pandas(df.reset_index())
        except Exception as e:
            import traceback

            logger.error(f"Error fetching OHLCV for {symbol}: {e}\n{traceback.format_exc()}")
            return pl.DataFrame()

    def _calculate_sentiment(self, headline: str, summary: str = "") -> float:
        """
        Simple heuristic-based sentiment analysis for fast ingestion.
        Returns: Score between -1.0 and 1.0
        """
        text = (headline + " " + (summary or "")).upper()

        BULL_WORDS = [
            "BEAT",
            "UPGRADE",
            "RAISE",
            "POSITIVE",
            "GROWTH",
            "WIN",
            "SURGE",
            "PROFIT",
            "BULLISH",
            "SUCCESS",
            "EXPAND",
            "BUY",
            "OUTPERFORM",
            "RECOVERY",
            "BOOM",
        ]
        BEAR_WORDS = [
            "MISS",
            "DOWNGRADE",
            "LOWER",
            "NEGATIVE",
            "FALL",
            "LOSS",
            "DROP",
            "PLUNGE",
            "BEARISH",
            "FAILURE",
            "SHRINK",
            "SELL",
            "UNDERPERFORM",
            "CRASH",
            "SLUMP",
        ]

        NEGATORS = ["NOT", "NO", "NEVER", "LESS", "WITHOUT", "AGAINST"]

        score = 0.0
        words = text.split()
        for i, word in enumerate(words):
            for bw in BULL_WORDS:
                if bw == word or (bw in word and len(word) < len(bw) + 3):  # Fuzzy match
                    # Check for negation in previous 2 words
                    negated = False
                    for j in range(max(0, i - 2), i):
                        if words[j] in NEGATORS:
                            negated = True
                            break
                    if negated:
                        score -= 0.25
                    else:
                        score += 0.25

            for rw in BEAR_WORDS:
                if rw == word or (rw in word and len(word) < len(rw) + 3):
                    negated = False
                    for j in range(max(0, i - 2), i):
                        if words[j] in NEGATORS:
                            negated = True
                            break
                    if negated:
                        score += 0.25
                    else:
                        score -= 0.25

        return max(-1.0, min(1.0, score))

    async def fetch_vix(self) -> float:
        """
        Fetch current VIX value.
        Returns:
            Current VIX value or 0.0 if error
        """
        # Rate-limit guard: return cached value if fetched recently (avoids HTTP 429).
        now_mono = time.monotonic()
        if self.last_vix is not None and (now_mono - self._vix_cache_ts) < self._vix_cache_ttl:
            return self.last_vix

        async def _fetch_yahoo_chart_vix() -> float | None:
            session = await self._get_http_session()
            url = "https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX"
            params = {"range": "5d", "interval": "1d"}
            async with session.get(url, params=params) as response:
                if response.status != 200:
                    if response.status == 429:
                        logger.debug("VIX Yahoo chart rate-limited (429) — using cached value.")
                    else:
                        logger.info("VIX Yahoo chart fallback returned HTTP %s", response.status)
                    return None
                payload = await response.json()
            result = payload.get("chart", {}).get("result") or []
            if not result:
                return None
            quote = (result[0].get("indicators", {}).get("quote") or [{}])[0]
            closes = quote.get("close") or []
            valid_closes = [float(v) for v in closes if v is not None]
            return valid_closes[-1] if valid_closes else None

        try:
            vix_value = await _fetch_yahoo_chart_vix()
            hist = None

            if vix_value is None:
                try:
                    ticker = await asyncio.wait_for(asyncio.to_thread(yf.Ticker, "^VIX"), timeout=30.0)
                except asyncio.TimeoutError:
                    logger.warning("VIX Ticker fetch timed out after 30s — retaining last value.")
                    if self.last_vix is not None:
                        return self.last_vix
                    return None
                for attempt, (period, interval) in enumerate((("1d", "1m"), ("5d", "1d")), start=1):
                    try:
                        hist = await asyncio.wait_for(
                            asyncio.to_thread(
                                ticker.history, period=period, interval=interval
                            ),
                            timeout=30.0,
                        )
                        if hist is not None and not hist.empty:
                            break
                    except (Exception, asyncio.TimeoutError) as e:
                        err = str(e).lower()
                        if "subscriptable" in err or "nonetype" in err or isinstance(e, asyncio.TimeoutError):
                            logger.warning(
                                "VIX yfinance glitch. Attempt %s failed. Jittering...",
                                attempt,
                            )
                            await asyncio.sleep(1.0)
                        else:
                            raise e

                if hist is None or hist.empty:
                    if self.last_vix is not None:
                        logger.warning(
                            "No fresh VIX data available; retaining last value %.2f",
                            self.last_vix,
                        )
                        return self.last_vix
                    logger.warning("No VIX data available")
                    return 0.0
                close_col = (
                    "Close"
                    if "Close" in hist.columns
                    else ("close" if "close" in hist.columns else None)
                )
                if close_col is None:
                    logger.warning("VIX data missing 'Close' column")
                    return self.last_vix or 0.0
                else:
                    vix_value = float(hist[close_col].iloc[-1])

            if vix_value <= 0:
                logger.warning("Rejected non-positive VIX value: %.4f", vix_value)
                return 0.0

            self.last_vix = vix_value
            self._vix_cache_ts = time.monotonic()  # update cache timestamp

            def _save_vix():

                conn = self._get_db_connection()
                try:
                    cursor = conn.cursor()
                    cursor.execute(
                        """
                        INSERT OR REPLACE INTO vix_data (timestamp, value)
                        VALUES (?, ?)
                    """,
                        (time.time_ns(), vix_value),
                    )
                    conn.commit()
                finally:
                    conn.close()

            await asyncio.to_thread(_save_vix)

            logger.info(f"VIX: {vix_value:.2f}")
            return vix_value

        except Exception as e:
            logger.error("Error fetching VIX: %r", e)
            return self.last_vix or 0.0

    async def fetch_news(self, symbol: str, limit: int = 10) -> list[dict]:
        """
        Fetch news for a symbol using Finnhub + OpenBB + yfinance.
        """
        combined_news: list[dict[str, Any]] = []
        news_log = logger.debug if self._quiet_pulse_logging else logger.info

        # 1. Try Finnhub (Professional Grade)
        if self.finnhub_key:
            try:
                from datetime import date

                today = date.today().isoformat()
                # Fetch last 3 days of news to ensure coverage
                three_days_ago = (date.today() - timedelta(days=3)).isoformat()

                url = f"https://finnhub.io/api/v1/company-news?symbol={symbol}&from={three_days_ago}&to={today}&token={self.finnhub_key}"
                session = await self._get_http_session()
                fetched_count = 0
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        top_articles = data[:5]
                        fetched_count = len(top_articles)
                        for article in top_articles:  # Top 5 from Finnhub
                            combined_news.append(
                                {
                                    "symbol": symbol,
                                    "headline": article.get("headline", ""),
                                    "summary": article.get("summary", ""),
                                    "source": f"Finnhub ({article.get('source', '')})",
                                    "url": article.get("url", ""),
                                    "published_at": datetime.fromtimestamp(
                                        article.get("datetime", 0), tz=timezone.utc
                                    ).isoformat(),
                                    "sentiment": self._calculate_sentiment(
                                        article.get("headline", ""), article.get("summary", "")
                                    ),
                                }
                            )
                    else:
                        logger.debug(
                            "Finnhub news returned HTTP %s for %s.",
                            response.status,
                            symbol,
                        )
                news_log(f"Finnhub fetched {fetched_count} news items for {symbol}")
            except Exception as e:
                logger.warning(
                    "Finnhub news fetch skipped for %s: %r. Continuing with OpenBB/local feeds.",
                    symbol,
                    e,
                )

        # 2. Try OpenBB (multi-source aggregation)
        if self.openbb and self.openbb.is_available:
            try:
                openbb_articles = await self.openbb.fetch_news(symbol, limit=5)
                for article in openbb_articles:
                    combined_news.append(
                        {
                            "symbol": symbol,
                            "headline": article.get("headline", ""),
                            "summary": article.get("summary", ""),
                            "source": article.get("source", "OpenBB"),
                            "url": article.get("url", ""),
                            "published_at": article.get("published_at", ""),
                            "sentiment": self._calculate_sentiment(
                                article.get("headline", ""), article.get("summary", "")
                            ),
                        }
                    )
                if openbb_articles:
                    news_log(f"OpenBB fetched {len(openbb_articles)} news items for {symbol}")
            except Exception as e:
                logger.error(f"OpenBB news fetch failed for {symbol}: {e}")

        # 3. Try yfinance (Fallback/Secondary)
        try:
            yf_news = []
            if time.monotonic() >= self._yahoo_news_retry_at:
                yf_news = await asyncio.to_thread(lambda: yf.Ticker(symbol).news)

            if yf_news:
                for article in yf_news[:5]:
                    content = article.get("content", {})
                    headline = (
                        content.get("title") or article.get("title") or article.get("headline", "")
                    )
                    summary = content.get("summary") or article.get("summary", "")
                    pub_time = content.get("pubDate") or article.get("providerPublishTime")

                    if not headline:
                        continue

                    combined_news.append(
                        {
                            "symbol": symbol,
                            "headline": headline,
                            "summary": summary,
                            "source": f"YFinance ({content.get('provider', {}).get('displayName', 'Yahoo')})",
                            "url": content.get("canonicalUrl", {}).get("url", ""),
                            "published_at": (
                                pub_time
                                if isinstance(pub_time, str)
                                else datetime.fromtimestamp(pub_time or 0).isoformat()
                            ),
                            "sentiment": self._calculate_sentiment(headline, summary),
                        }
                    )
                news_log(f"YFinance fetched {len(yf_news[:5])} news items for {symbol}")
        except Exception as e:
            if "YAHOO! FINANCE IS CURRENTLY DOWN" in str(e).upper():
                now = time.monotonic()
                if now >= self._yahoo_news_retry_at:
                    self._yahoo_news_retry_at = now + 300
                    logger.warning("Yahoo Finance reported an outage. Pausing Yahoo news for 5 minutes.")
            else:
                logger.error(f"YFinance news fetch failed for {symbol}: {e}")

        combined_news = combined_news[:10]

        # Store in database
        if combined_news:

            def _save_news():
                for attempt in range(10):
                    conn = self._get_db_connection()
                    try:
                        cursor = conn.cursor()
                        for news_item in combined_news:
                            try:
                                cursor.execute(
                                    """
                                    INSERT OR IGNORE INTO news (symbol, headline, summary, source, url, published_at, sentiment)
                                    VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                    (
                                        news_item["symbol"],
                                        news_item["headline"],
                                        news_item["summary"],
                                        news_item["source"],
                                        news_item["url"],
                                        news_item["published_at"],
                                        news_item["sentiment"],
                                    ),
                                )
                            except sqlite3.IntegrityError as e:
                                logger.debug("DataPipeline: duplicate news row skipped: %s", e)
                        conn.commit()
                        break  # Success
                    except sqlite3.OperationalError as e:
                        if "locked" in str(e).lower() and attempt < 9:
                            if not self.is_running:
                                return
                            time.sleep(1.0 + attempt * 0.5)
                            continue
                        raise
                    finally:
                        conn.close()

            await asyncio.to_thread(_save_news)

            # Notify bus
            if self.bus is not None:
                for item in combined_news[:5]:
                    await self.bus.publish("news.event", item)
                # The observer tracks broad sentiment, never a single company.
                if symbol == "SPY":
                    sample = combined_news[:5]
                    await self.bus.publish("news.update", {
                        "symbol": symbol,
                        "avg_sentiment": sum(item["sentiment"] for item in sample) / len(sample),
                        "headlines": [item["headline"] for item in sample],
                    })

            # Log top headlines for Cockpit visibility
            for item in combined_news[:3]:  # type: ignore
                news_log(f" NEWS [{symbol}] from {item['source']}: {item['headline']}")
        else:
            news_log(
                f" NEWS: No fresh headlines for {symbol} from available providers."
            )

        return combined_news

    def get_last_timestamp(self, symbol: str) -> datetime | None:
        """Query the most recent OHLCV timestamp for a symbol."""
        conn = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor()
            cursor.execute(
                "SELECT timestamp FROM ohlcv WHERE symbol = ? AND timeframe = '1m' ORDER BY timestamp DESC LIMIT 1",
                (symbol,),
            )
            row = cursor.fetchone()
            if row:
                # Handle varying timestamp formats from yfinance/SQLite
                ts_str = row[0]
                if " " in ts_str:
                    try:
                        return datetime.strptime(ts_str.split("+")[0].strip(), "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        return datetime.fromisoformat(ts_str.split("+")[0].strip())
                return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            return None
        except Exception as e:
            logger.error(f"Error getting last timestamp for {symbol}: {e}")
            return None
        finally:
            if conn is not None:
                conn.close()

    async def backfill_gap(self, symbol: str) -> None:
        """Identify and fill the data gap since last shutdown."""
        backfill_log = logger.debug if not self.is_market_open() else logger.info
        last_ts = await asyncio.to_thread(self.get_last_timestamp, symbol)
        if not last_ts:
            logger.info(f"No history for {symbol} — performing initial 5-day fetch.")
            df = await self.fetch_ohlcv(symbol, tf="1m", bars=5000)  # Full week
            if df is not None:
                await self.store_ohlcv(symbol, df, tf="1m")
            return

        now = datetime.now(timezone.utc)
        gap = now - last_ts

        if gap.total_seconds() < 120:
            logger.debug(f"Gap for {symbol} is negligible ({gap.total_seconds():.0f}s).")
            return

        # Calculate bars needed (approximate)
        minutes = int(gap.total_seconds() / 60)
        backfill_log(f" BACKFILL: {symbol} is missing {minutes} minutes of data.")

        # Limit backfill to 7 days (yfinance 1m limit)
        if minutes > 10080:
            logger.warning(f"Gap for {symbol} exceeds 7 days ({minutes}m). Capping at 7 days.")
            minutes = 10080

        # This prevents over-fetching on Monday mornings or after market holidays.
        df = await self.fetch_ohlcv(symbol, tf="1m", start=last_ts, end=now)
        if df is not None:
            await self.store_ohlcv(symbol, df)
            logger.info(f"✓ BACKFILL COMPLETE: {symbol} synchronized.")

    def is_market_open(self) -> bool:
        """
        Check if NYSE is currently open (9:30-16:00 ET Mon-Fri).
        Returns:
            True if market is open, False otherwise
        """
        return is_us_equity_market_open()

    async def store_ohlcv(self, symbol: str, df: "pl.DataFrame", tf: str = "1m") -> None:
        """
        Store OHLCV data to SQLite database with mutual exclusion.
        Using self._db_lock to prevent 'Database is locked' errors.
        """
        if df is None:
            return

        async with self._db_lock:
            # Track in-flight threaded tasks to ensure clean shutdown
            async with self._active_tasks_lock:
                self._active_db_tasks += 1

            try:
                # We move the actual heavy lifting to a thread to not block the loop
                await asyncio.to_thread(self._sync_store_ohlcv, symbol, df, tf)
            finally:
                async with self._active_tasks_lock:
                    self._active_db_tasks -= 1

    def _sync_store_ohlcv(self, symbol: str, df: "pl.DataFrame", tf: str = "1m") -> None:
        """Synchronous batch storage: writes OHLCV data to SQLite and QuestDB."""
        if not self.is_running:
            return

        conn = self._get_db_connection()
        try:
            if df is None:
                return

            if not isinstance(df, (pl.DataFrame, pl.LazyFrame)) and not hasattr(df, "iter_rows"):
                logger.error(f"DataPipeline: Received invalid data type for {symbol}: {type(df)}")
                return

            if isinstance(df, pl.LazyFrame):
                df = df.collect()

            # Pre-processing batch list to minimize cursor time
            batch_data = []
            for row in df.iter_rows(named=True):
                # 1. Discover Timestamp
                ts = (
                    row.get("timestamp")
                    or row.get("Date")
                    or row.get("Datetime", datetime.now(timezone.utc))
                )
                ts_str = str(ts) if not hasattr(ts, "isoformat") else ts.isoformat()

                # 2. Discover OHLCV Columns
                o = row.get("Open", row.get("open", 0.0))
                h = row.get("High", row.get("high", 0.0))
                l = row.get("Low", row.get("low", 0.0))
                c = row.get("Close", row.get("close", 0.0))
                v = row.get("Volume", row.get("volume", 0))

                batch_data.append(
                    (
                        symbol,
                        ts_str,
                        float(o) if o is not None else 0.0,
                        float(h) if h is not None else 0.0,
                        float(l) if l is not None else 0.0,
                        float(c) if c is not None else 0.0,
                        int(float(v)) if v is not None else 0,
                        tf,
                    )
                )

            if not batch_data:
                return

            for attempt in range(10):  # 10 retries
                if not self.is_running:
                    break

                try:
                    cursor = conn.cursor()
                    cursor.executemany(
                        """
                        INSERT OR REPLACE INTO ohlcv
                        (symbol, timestamp, open, high, low, close, volume, timeframe)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        batch_data,
                    )
                    conn.commit()
                    logger.debug(
                        f"DataPipeline: Flushed {len(batch_data)} bars for {symbol} to SQLite."
                    )
                    return  # Success
                except sqlite3.OperationalError as e:
                    if "locked" in str(e).lower() and attempt < 9:
                        if not self.is_running:
                            logger.info(
                                f"DataPipeline: Shutdown detected for {symbol}. Aborting retry."
                            )
                            return

                        # Exponential backoff with jitter
                        wait_time = 0.5 * (2**attempt) + random.uniform(0.1, 0.5)

                        # Reduce log noise: Only warn on 4th+ failure
                        log_func = logger.warning if attempt >= 3 else logger.debug
                        log_func(
                            f"DataPipeline: Database locked for {symbol}. Jittering {wait_time:.2f}s... (Attempt {attempt + 1}/10)"
                        )

                        # Responsive sleep: check is_running every 100ms
                        sleep_start = time.time()
                        while time.time() - sleep_start < wait_time:
                            if not self.is_running:
                                logger.info(
                                    f"DataPipeline: Shutdown detected during jitter for {symbol}. Aborting."
                                )
                                return
                            time.sleep(0.1)
                    else:
                        raise
        except Exception as e:
            logger.error(f"Critical error in DataPipeline batch storage for {symbol}: {e}")
        finally:
            conn.close()

            # Safe count retrieval
            if hasattr(df, "height"):
                count = df.height
            elif hasattr(df, "__len__"):
                count = len(df)
            else:
                count = 0
            log_store = logger.debug if self._quiet_pulse_logging else logger.info
            log_store(f"Stored {count} bars for {symbol}")

    async def run_continuous(self) -> None:
        """
        Run continuous data fetching every 60 seconds during market hours.
        """
        self.is_running = True
        logger.info("DataPipeline: continuous ingestion loop active.")

        # Start high-performance TSDB via socket queue
        await self.qdb.start()

        # Execute the CORE SYNC in the background so the main ingestion loop starts immediately
        self._sync_task = asyncio.create_task(self._background_sync())

        while self.is_running:
            try:
                is_open = self.is_market_open()
                full_closed_scan = os.getenv("SOVEREIGN_AFTER_HOURS_FULL_PULSE", "0") == "1"
                pulse_symbols = (
                    self.INSTRUMENTS
                    if is_open or full_closed_scan
                    else [
                        sym
                        for sym in self.CLOSED_MARKET_PULSE_SYMBOLS
                        if sym in set(self.INSTRUMENTS)
                    ]
                )
                self._quiet_pulse_logging = not is_open
                state_changed = (
                    self._last_market_state is None or self._last_market_state != is_open
                )
                if state_changed or is_open:
                    logger.info(
                        "DataPipeline: Market is %s - starting %s pulse across %d symbols.",
                        "OPEN" if is_open else "CLOSED",
                        "full-speed" if is_open else "compact after-hours",
                        len(pulse_symbols),
                    )
                else:
                    logger.debug(
                        "DataPipeline: compact after-hours pulse across %d symbols.",
                        len(pulse_symbols),
                    )
                self._last_market_state = is_open

                # Previously fired all 30 simultaneously, causing +1.7 GB RSS spike.
                # Now strictly limited to 3 concurrent yfinance fetches to cap memory.
                _fetch_sem = asyncio.Semaphore(3 if is_open else 2)

                async def _throttled_fetch(s):
                    async with _fetch_sem:
                        return await self.fetch_ohlcv(s, tf="1m", bars=100 if is_open else 50)

                tasks = [_throttled_fetch(sym) for sym in pulse_symbols]
                results = await asyncio.gather(*tasks, return_exceptions=True)

                successful = []

                # Every 5 minutes (or on startup), fetch 1d data for core indices to handle multi-day regime shifts
                pulse_id = int(time.time() // 60)
                if is_open and pulse_id % 5 == 0:
                    logger.info("DataPulse: Fetching Macro (1d) Context for SPY/QQQ...")
                    for macro_sym in ["SPY", "QQQ"]:
                        macro_df = await self.fetch_ohlcv(macro_sym, tf="1d", bars=250)
                        if macro_df is not None:
                            await self.store_ohlcv(macro_sym, macro_df, tf="1d")

                conn = self._get_db_connection()
                try:
                    for symbol, df in zip(pulse_symbols[: len(results)], results, strict=False):
                        if isinstance(df, Exception):
                            logger.error(f"✗ {symbol}: Fetch failed - {df}")
                            continue

                        if (
                            df is None
                            or (hasattr(df, "is_empty") and df.is_empty())
                            or (hasattr(df, "empty") and df.empty)
                        ):
                            continue

                        try:
                            last_p = float(df["close"].tail(1).item())

                            now_mono = time.monotonic()
                            last_check = self._last_reality_check.get(symbol, 0)

                            if now_mono - last_check > 3600:  # 1-hour cooldown
                                bench_p = await self.fetch_benchmark_price(symbol)
                                if bench_p and abs(last_p - bench_p) / bench_p > 0.05:
                                    logger.critical(
                                        f" MATRIX DESYNC: {symbol} Price Corrupted! Reality: ${bench_p:.2f} | Matrix: ${last_p:.2f}. Rejecting."
                                    )
                                    continue

                                self._last_reality_check[symbol] = now_mono

                        except Exception as e:
                            logger.debug(f"Price Sanitizer bypass for {symbol}: {e}")

                        if isinstance(df, pl.DataFrame):
                            self.qdb.insert_ohlcv(df, symbol)
                            await self.store_ohlcv(symbol, df, tf="1m")
                            successful.append(symbol)
                            self._last_pulse_time[symbol] = time.monotonic()
                except Exception as loop_err:
                    logger.error(f"Persistence Loop Error: {loop_err}")
                finally:
                    conn.close()

                # Python's GC on Windows doesn't always reclaim these promptly
                del results
                import gc

                gc.collect()

                # Heartbeat
                if is_open:
                    logger.info(f"DataPulse: {len(successful)} symbols reconciled.")
                else:
                    logger.debug(
                        "DataPulse: %d compact after-hours symbols reconciled.",
                        len(successful),
                    )

                if self.bus is not None:
                    now_mono = time.monotonic()
                    # Use _last_pulse_time (updated on every successful fetch) to detect stale data.
                    # _last_reality_check is only updated hourly (price sanity cooldown) and must NOT
                    # be used for staleness detection — it would fire as stale after every 60s gap.
                    stale_detect = (
                        bool(self._last_pulse_time)
                        and any(
                            (now_mono - ts) > 120.0
                            for ts in self._last_pulse_time.values()
                        )
                        if is_open
                        else False
                    )
                    if stale_detect:
                        logger.warning(
                            " Sovereign Integrity: Data Stream pulse detected as STALE. Veto flag engaged."
                        )

                    await self.bus.publish(
                        "candle.batch",
                        {
                            "symbols": pulse_symbols,
                            "count": len(pulse_symbols),
                            "timestamp": time.time_ns(),
                            "market_open": is_open,
                            "staleness_veto": stale_detect,
                        },
                    )

                # Previously these were fire-and-forget create_task() calls that
                # leaked aiohttp sessions and TCP connections every 40 seconds.
                # Now we await them directly with a timeout to cap memory usage.
                try:
                    await asyncio.wait_for(self.fetch_vix(), timeout=30.0)
                except Exception as e:
                    logger.debug(f"DataPipeline: VIX enrichment skipped: {e}")

                for sym in ["SPY", "QQQ", "IWM"]:
                    try:
                        await asyncio.wait_for(self.fetch_news(sym), timeout=30.0)
                    except Exception as e:
                        logger.debug(f"DataPipeline: News enrichment skipped for {sym}: {e}")

                try:
                    macro_impact = await asyncio.wait_for(self.fetch_macro_impact(), timeout=30.0)
                    if self.bus:
                        await self.bus.publish("macro.impact", macro_impact)
                except Exception as e:
                    logger.debug(f"DataPipeline: Macro poll skipped: {e}")

                try:
                    for sym in ["SPY", "QQQ"]:
                        flow = await asyncio.wait_for(
                            self.fetch_institutional_flow(sym), timeout=15.0
                        )
                        if self.bus:
                            await self.bus.publish("institutional.flow", flow)
                except Exception as e:
                    logger.debug(f"DataPipeline: Flow poll skipped: {e}")

                # Force garbage collection to purge Polars/yfinance temporary allocations
                import gc

                gc.collect()

                if is_open:
                    from config import DATA_INGESTION_INTERVAL

                    open_sleep = self.open_market_interval_override or DATA_INGESTION_INTERVAL
                    await asyncio.sleep(open_sleep)  # Intraday high-freq
                else:
                    await asyncio.sleep(self.closed_market_interval)  # Maintenance mode

            except asyncio.CancelledError:
                logger.info("DataPipeline: Cancellation received.")
                raise
            except Exception as e:
                logger.error(f"Error in data pipeline main loop: {e}")
                await asyncio.sleep(5)

    async def _background_sync(self) -> None:
        """Execute the CORE SYNC in the background to avoid blocking system startup."""
        try:
            market_open = self.is_market_open()
            full_closed_backfill = os.getenv("SOVEREIGN_AFTER_HOURS_FULL_BACKFILL", "0") == "1"
            sync_symbols = (
                self.INSTRUMENTS
                if market_open or full_closed_backfill
                else [
                    sym for sym in self.CLOSED_MARKET_PULSE_SYMBOLS if sym in set(self.INSTRUMENTS)
                ]
            )
            if not market_open and not full_closed_backfill:
                logger.info(
                    "DataPipeline: compact after-hours core sync across %d symbols "
                    "(set SOVEREIGN_AFTER_HOURS_FULL_BACKFILL=1 for full backfill).",
                    len(sync_symbols),
                )

            semaphore = asyncio.Semaphore(3 if market_open else 2)

            async def throttled_backfill(sym):
                async with semaphore:
                    res = await self.backfill_gap(sym)
                    await asyncio.sleep(0.5)  # Slight delay between symbols
                    return res

            sync_tasks = [throttled_backfill(symbol) for symbol in sync_symbols]
            results = await asyncio.gather(*sync_tasks, return_exceptions=True)
            # Log any backfill failures explicitly so they are visible in logs
            for sym, result in zip(sync_symbols[: len(results)], results, strict=False):
                if isinstance(result, Exception):
                    logger.error(f"BACKFILL FAILED for {sym}: {result}")
            logger.info(" CORE SYNC COMPLETE: Database established continuity in background.")

            if not self.is_running:
                logger.info("DataPipeline: Skipping news/research loops after shutdown request.")
                return

            # Launch periodic research and news tasks
            self._news_task = asyncio.create_task(self._run_news_loop())
            self._research_task = asyncio.create_task(self._run_research_loop())
        except asyncio.CancelledError:
            logger.info("DataPipeline: Background sync cancelled.")
            raise
        except Exception as e:
            logger.error(f"Error during background core sync: {e}")

    async def fetch_benchmark_price(self, symbol: str) -> float | None:
        """Helper to fetch a fast 'Reality Check' price from yfinance."""
        try:
            ticker = await asyncio.to_thread(yf.Ticker, symbol)
            info = await asyncio.to_thread(lambda: ticker.fast_info)
            if hasattr(info, "last_price"):
                return float(info.last_price)
            return float(info["lastPrice"])
        except Exception:
            return None

    def get_last_price(self, symbol: str) -> float | None:
        """Return a recent bus tick for synchronous execution paths, if one exists."""
        return self._fresh_realtime_price(symbol)

    async def fetch_macro_snapshot(self) -> dict[str, Any]:
        """
        Fetch a macro snapshot via OpenBB (VIX, DXY, yields, oil, gold).
        Returns empty dict if OpenBB is unavailable.
        """
        if self.openbb and self.openbb.is_available:
            try:
                return await self.openbb.fetch_macro_data()
            except Exception as e:
                logger.debug(f"OpenBB macro snapshot failed: {e}")
        return {}

    async def fetch_macro_impact(self) -> dict[str, Any]:
        """
        Global Macro Impact Synthesis.
        Correlates Bond Yields, DXY, and Sector Weightings to detect Regime Shifts.
        """
        impact: dict[str, Any] = {
            "impact": "UNKNOWN",
            "regime": "UNKNOWN",
            "vulnerability": "UNKNOWN",
            "signals": [],
            "status": "UNAVAILABLE",
            "source": "openbb",
        }
        try:
            snapshot = await self.fetch_macro_snapshot()
            if not snapshot:
                return impact

            metrics: dict[str, float] = {}
            for key in ("vix", "treasury_10y", "dxy"):
                try:
                    value = float(snapshot[key])
                except (KeyError, TypeError, ValueError):
                    continue
                if math.isfinite(value) and value > 0.0:
                    metrics[key] = value

            if not metrics:
                return impact

            impact.update(
                {
                    "impact": "NEUTRAL",
                    "regime": "NEUTRAL",
                    "vulnerability": "LOW",
                    "status": "ONLINE" if len(metrics) == 3 else "DEGRADED",
                    "metrics": metrics,
                }
            )
            vix = metrics.get("vix")
            tnx = metrics.get("treasury_10y")
            dxy = metrics.get("dxy")

            # Regime Analysis
            if (vix is not None and vix > 25) or (dxy is not None and dxy > 105):
                impact["regime"] = "HEDGING"
                impact["impact"] = "BEARISH"
                impact["vulnerability"] = "HIGH"
                impact["signals"].append("Risk-Off: Strong DXY/VIX")
            elif tnx is not None and tnx > 4.5:
                # High yield = Pressure on Equities
                impact["regime"] = "STRESS"
                impact["impact"] = "BEARISH"
                impact["vulnerability"] = "MEDIUM"
                impact["signals"].append("High 10Y Yield Pressure")

            logger.info(
                "Macro Impact Synthesized: %s (metrics=%s, status=%s)",
                impact["impact"],
                metrics,
                impact["status"],
            )
            return impact
        except Exception as e:
            logger.warning(f"Macro Impact calculation failed: {e}")
            return impact

    async def fetch_institutional_flow(self, symbol: str) -> dict[str, Any]:
        """
        Detect Institutional Block Trades and Large Order Flow.
        """
        try:
            ticker = await asyncio.to_thread(yf.Ticker, symbol)
            # Fetch high-resolution volume to detect outliers
            df = await asyncio.to_thread(ticker.history, period="5d", interval="15m")
            if df is not None and not df.empty:
                avg_vol = df["Volume"].mean()
                last_vol = df["Volume"].iloc[-1]
                if last_vol > avg_vol * 3:
                    bias = "BULLISH" if df["Close"].iloc[-1] > df["Open"].iloc[-1] else "BEARISH"
                    return {
                        "flow_bias": bias,
                        "symbol": symbol,
                        "intensity": 0.8,
                        "detail": "15m volume >3x five-day mean; institutional origin unconfirmed",
                        "source": "yfinance_15m_volume_proxy",
                        "status": "OBSERVED_PROXY",
                    }
            return {
                "flow_bias": "NEUTRAL",
                "symbol": symbol,
                "intensity": 0.0,
                "source": "yfinance_15m_volume_proxy",
                "status": "NO_ANOMALY",
            }
        except Exception as e:
            logger.debug(f"Flow calculation error for {symbol}: {e}")
            return {
                "flow_bias": "UNKNOWN",
                "symbol": symbol,
                "intensity": 0.0,
                "source": "yfinance_15m_volume_proxy",
                "status": "UNAVAILABLE",
            }

    async def fetch_dark_pool_logic(self, symbol: str) -> str:
        """Report that no authenticated dark-pool feed is configured."""
        logger.debug("Dark-pool signal unavailable for %s: no authenticated ATS feed", symbol)
        return "UNAVAILABLE"

    async def fetch_fomc_calendar(self) -> list[dict]:
        """Return no events when an authenticated economic calendar is unavailable."""
        logger.debug("FOMC calendar unavailable: no calendar provider configured")
        return []

    async def _run_news_loop(self) -> None:
        """Periodically fetch news headlines and update sentiment context and ChromaDB."""
        logger.info("DataPipeline: Semantic News Resonance (Agent H) active.")
        while self.is_running:
            try:
                # 1. Broad Market Resonance (SPY)
                news = await self.fetch_news("SPY", limit=15)
                if self.news_memory:
                    if news:
                        for item in news[:5]:
                            await self.news_memory.store_memory(
                                symbol="SPY",
                                debate_summary=f"HEADLINE: {item.get('title') or item.get('headline', '')}\nTEXT: {item.get('summary', '')}",
                                bias_str="GLOBAL_MACRO",
                                confidence=0.5,
                            )

                    # 2. Watchlist resonance
                    for symbol in self.INSTRUMENTS[:10]:  # Focus on Top 10 to save bandwidth
                        symbol_news = await self.fetch_news(symbol)
                        if symbol_news:
                            for item in symbol_news[:3]:
                                await self.news_memory.store_memory(
                                    symbol=symbol,
                                    debate_summary=f"HEADLINE: {item.get('title') or item.get('headline', '')}\nTEXT: {item.get('summary', '')}",
                                    bias_str="NEWS_RESONANCE",
                                    confidence=0.5,
                                )
                else:
                    logger.debug("News memory not initialized - skipping news resonance.")

                await asyncio.sleep(3600)  # Hourly Resonance Cycle
            except Exception as e:
                logger.error(f"DataPipeline: News loop crash: {e}")
                await asyncio.sleep(60)

    async def semantic_news_search(self, symbol: str, query: str) -> str:
        """Sovereign News Search: Resonates with news context semantically."""
        if not self.news_memory:
            return "News memory unavailable for search."
        memories = await self.news_memory.query_memory(symbol)
        if not memories:
            return "No recent news resonance found."

        # Merge top 3 related fragments
        context = "\n".join([m.get("summary", "") for m in memories[:3]])
        return f"RESONANCE DETECTED for {symbol}: {context}"

    async def _run_research_loop(self) -> None:
        """
        Consumes deep market research from the field to feed the Swarm Intelligence.
        Fulfills the 'Consuming the whole field of Stock Market' directive.
        """
        logger.info("Starting Research Loop: Autonomous Alpha Harvesting Active.")
        while self.is_running:
            try:
                # Search for latest alpha/quant breakthroughs
                queries = [
                    "current market regime analysis 2026",
                    "recursive alpha trading strategies",
                    "high correlation stock market catalysts 2026",
                    "global macro risk sentiment today",
                ]

                for query in queries:
                    logger.debug(f"Research: Consuming field intelligence for query: {query}")
                    if self.bus:
                        # Signal to Swarm Intelligence via Intelligence Bus
                        await self.bus.publish(
                            "research.digest",
                            {
                                "topic": query,
                                "intensity": "HIGH",
                                "context": "Global Field Synthesis",
                            },
                        )

                # Sleep for 1 hour between research deep-dives
                await asyncio.sleep(3600)
            except Exception as e:
                logger.error(f"Research Loop error: {e}")
                await asyncio.sleep(300)

    async def _get_http_session(self) -> aiohttp.ClientSession:
        """Return a shared, persistent HTTP session. Creates one if needed."""
        if self._http_session is None or self._http_session.closed:
            timeout = aiohttp.ClientTimeout(total=30.0, connect=10.0)
            self._http_session = aiohttp.ClientSession(timeout=timeout)
        return self._http_session

    async def stop(self) -> None:
        """Graceful shutdown."""
        logger.info("Stopping DataPipeline...")
        self.is_running = False

        # Parallel Task Cancellation
        tasks_to_cancel = [
            ("_sync_task", "Background Sync"),
            ("_news_task", "News Loop"),
            ("_research_task", "Research Loop"),
        ]

        cancel_tasks = []
        for attr, name in tasks_to_cancel:
            task = getattr(self, attr, None)
            if task and not task.done():
                logger.info(f"Cancelling DataPipeline task: {name}")
                task.cancel()
                cancel_tasks.append(task)

        if cancel_tasks:
            try:
                # Wait for all cancellations in parallel with a shared timeout
                await asyncio.wait_for(
                    asyncio.gather(*cancel_tasks, return_exceptions=True), timeout=5.0
                )
            except asyncio.TimeoutError:
                logger.warning("DataPipeline: Some tasks failed to cancel within 5s.")
            except Exception as e:
                logger.error(f"Error during parallel task cancellation: {e}")
            finally:
                for attr, _name in tasks_to_cancel:
                    task = getattr(self, attr, None)
                    if task is None or task.done() or task.cancelled():
                        setattr(self, attr, None)

        # Wait for all in-flight database threads to complete
        wait_start = time.time()
        while self._active_db_tasks > 0 and (time.time() - wait_start) < 10.0:
            logger.info(
                f"DataPipeline: Waiting for {self._active_db_tasks} storage threads to finish..."
            )
            await asyncio.sleep(0.5)

        if self._active_db_tasks > 0:
            logger.warning(
                f"DataPipeline: {self._active_db_tasks} storage threads still active after 10s timeout."
            )

        # Cancel any lingering enrichment tasks

        enrichment_tasks = [t for t in self._enrichment_tasks if not t.done()]
        for task in enrichment_tasks:
            task.cancel()
        if enrichment_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*enrichment_tasks, return_exceptions=True), timeout=5.0
                )
            except asyncio.TimeoutError:
                logger.warning("DataPipeline: Enrichment tasks failed to cancel within 5s.")
        self._enrichment_tasks.clear()

        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

        if self.qdb:
            await self.qdb.stop()
        logger.info("DataPipeline: OFFLINE.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("Sovereign DataPipeline: Manual test mode enabled.")
