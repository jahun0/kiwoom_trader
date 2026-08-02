import asyncio
import json
import math
import os
import random
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import Flask, flash, jsonify, redirect, render_template, request, url_for


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "dashboard.db"
KST = timezone(timedelta(hours=9))
HERMES_BIN = Path.home() / ".local" / "bin" / "hermes"

DEFAULT_SYMBOL = os.getenv("KIWOOM_DEFAULT_SYMBOL", "005930")
SIMULATION = os.getenv("KIWOOM_USE_SIMULATION", "true").lower() in {"1", "true", "yes", "on"}
DEFAULT_EXCHANGE = os.getenv("KIWOOM_DEFAULT_EXCHANGE", "KRX")
DEFAULT_TIMEFRAME = "1d"
TIMEFRAME_OPTIONS = {
    "1m": {"label": "1m", "kind": "minute", "minutes": 1},
    "3m": {"label": "3m", "kind": "minute", "minutes": 3},
    "5m": {"label": "5m", "kind": "minute", "minutes": 5},
    "15m": {"label": "15m", "kind": "minute", "minutes": 15},
    "30m": {"label": "30m", "kind": "minute", "minutes": 30},
    "60m": {"label": "60m", "kind": "minute", "minutes": 60},
    "4h": {"label": "4h", "kind": "minute", "minutes": 240},
    "1d": {"label": "1d", "kind": "day"},
    "1w": {"label": "1w", "kind": "week"},
}
CLASSIFICATION_OPTIONS = ["1000%", "단기", "S급", "A급", "B급"]
STOCK_CATALOG = [
    {"symbol": "005930", "name": "삼성전자", "aliases": ["삼성", "samsung"]},
    {"symbol": "000660", "name": "SK하이닉스", "aliases": ["sk", "하이닉스"]},
    {"symbol": "373220", "name": "LG에너지솔루션", "aliases": ["lg", "엘지", "엘지에너지솔루션", "lg에너지"]},
    {"symbol": "207940", "name": "삼성바이오로직스", "aliases": ["삼성", "삼바"]},
    {"symbol": "005380", "name": "현대차", "aliases": ["현대", "hyundai"]},
    {"symbol": "035420", "name": "NAVER", "aliases": ["네이버", "naver"]},
    {"symbol": "005490", "name": "POSCO홀딩스", "aliases": ["포스코", "posco"]},
    {"symbol": "051910", "name": "LG화학", "aliases": ["lg", "엘지", "엘지화학"]},
    {"symbol": "068270", "name": "셀트리온", "aliases": ["celltrion"]},
    {"symbol": "035720", "name": "카카오", "aliases": ["kakao"]},
    {"symbol": "012330", "name": "현대모비스", "aliases": ["현대", "모비스"]},
    {"symbol": "105560", "name": "KB금융", "aliases": ["kb"]},
    {"symbol": "055550", "name": "신한지주", "aliases": ["신한"]},
    {"symbol": "028260", "name": "삼성물산", "aliases": ["삼성"]},
    {"symbol": "066570", "name": "LG전자", "aliases": ["lg", "엘지", "엘지전자"]},
    {"symbol": "096770", "name": "SK이노베이션", "aliases": ["sk", "이노베이션"]},
    {"symbol": "003670", "name": "포스코퓨처엠", "aliases": ["포스코", "퓨처엠"]},
    {"symbol": "034020", "name": "두산에너빌리티", "aliases": ["두산"]},
    {"symbol": "086790", "name": "하나금융지주", "aliases": ["하나금융", "하나"]},
    {"symbol": "032830", "name": "삼성생명", "aliases": ["삼성"]},
]


app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("FLASK_SECRET_KEY", "kiwoom-dashboard-dev-secret")


def load_local_env() -> None:
    env_path = BASE_DIR / ".env.local.sh"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_local_env()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def kst_today() -> str:
    return datetime.now(KST).date().isoformat()


def parse_number(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return default
    if text.startswith("+"):
        text = text[1:]
    try:
        return float(text)
    except ValueError:
        return default


def parse_int(value: Any, default: int = 0) -> int:
    return int(round(parse_number(value, default)))


def parse_date_text(raw: Any) -> str:
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    if len(text) == 14 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}T{text[8:10]}:{text[10:12]}:{text[12:14]}"
    return text


def parse_price(value: Any, default: float = 0.0) -> float:
    return abs(parse_number(value, default))


def format_money(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{value:,.0f}"


def format_ratio(value: Optional[float]) -> str:
    if value is None or math.isinf(value) or math.isnan(value):
        return "-"
    return f"{value:.2f}"


def format_pct(value: Optional[float]) -> str:
    if value is None or math.isinf(value) or math.isnan(value):
        return "-"
    return f"{value:.2f}%"


def iso_now_kst() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def normalize_timeframe(value: Optional[str]) -> str:
    timeframe = str(value or DEFAULT_TIMEFRAME).strip().lower()
    return timeframe if timeframe in TIMEFRAME_OPTIONS else DEFAULT_TIMEFRAME


def search_terms(item: Dict[str, Any]) -> List[str]:
    terms = [str(item.get("symbol", "")), str(item.get("name", ""))]
    for alias in item.get("aliases", []):
        terms.append(str(alias))
    return [term.strip().lower() for term in terms if str(term).strip()]


def resolve_search_term(raw: Optional[str]) -> Tuple[str, str]:
    query = str(raw or "").strip()
    if not query:
        default = next((item for item in STOCK_CATALOG if item["symbol"] == DEFAULT_SYMBOL), None)
        return DEFAULT_SYMBOL, default["name"] if default else ""
    if query.isdigit():
        match = next((item for item in STOCK_CATALOG if item["symbol"] == query), None)
        return query, match["name"] if match else ""

    lowered = query.lower()
    for item in STOCK_CATALOG:
        if any(lowered in term for term in search_terms(item)):
            return item["symbol"], item["name"]

    for trade in list_trades():
        name = str(trade["stock_name"] or "")
        if lowered in name.lower() or lowered in str(trade["symbol"]).lower():
            return str(trade["symbol"]), name

    return DEFAULT_SYMBOL, ""


def ensure_db() -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                stock_name TEXT,
                classification TEXT NOT NULL DEFAULT 'A급',
                quantity INTEGER NOT NULL DEFAULT 1,
                entry_price REAL NOT NULL,
                stop_loss_price REAL NOT NULL,
                take_profit_price REAL NOT NULL,
                exchange TEXT NOT NULL DEFAULT 'KRX',
                buy_order_type TEXT NOT NULL DEFAULT '0',
                stop_order_type TEXT NOT NULL DEFAULT '28',
                take_order_type TEXT NOT NULL DEFAULT '0',
                take_profit_leave_ratio REAL NOT NULL DEFAULT 0.10,
                date_set TEXT NOT NULL,
                result_status TEXT,
                result_pct REAL,
                buy_order_no TEXT,
                stop_order_no TEXT,
                take_order_no TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(trades)")}
        if "classification" not in columns:
            conn.execute("ALTER TABLE trades ADD COLUMN classification TEXT NOT NULL DEFAULT 'A급'")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS monthly_account_baselines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_no TEXT NOT NULL,
                month_key TEXT NOT NULL,
                base_assets REAL NOT NULL,
                base_cash REAL NOT NULL,
                captured_at TEXT NOT NULL,
                UNIQUE(account_no, month_key)
            )
            """
        )
        conn.commit()


def db_query(query: str, params: Tuple[Any, ...] = (), one: bool = False) -> Any:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(query, params)
        rows = cur.fetchall()
    if one:
        return rows[0] if rows else None
    return rows


def db_execute(query: str, params: Tuple[Any, ...] = ()) -> int:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute(query, params)
        conn.commit()
        return cur.lastrowid


def db_execute_no_return(query: str, params: Tuple[Any, ...] = ()) -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(query, params)
        conn.commit()


def list_trades() -> List[sqlite3.Row]:
    return db_query("SELECT * FROM trades ORDER BY date_set DESC, id DESC")


def get_trade(trade_id: int) -> Optional[sqlite3.Row]:
    return db_query("SELECT * FROM trades WHERE id = ?", (trade_id,), one=True)


def upsert_trade(form: Dict[str, Any]) -> int:
    trade_id = parse_int(form.get("trade_id"))
    now = utcnow().isoformat()
    payload = (
        str(form.get("symbol", "")).strip().upper(),
        str(form.get("stock_name", "")).strip(),
        str(form.get("classification") or "A급").strip(),
        max(parse_int(form.get("quantity"), 1), 1),
        parse_number(form.get("entry_price")),
        parse_number(form.get("stop_loss_price")),
        parse_number(form.get("take_profit_price")),
        str(form.get("exchange") or DEFAULT_EXCHANGE).strip().upper(),
        str(form.get("buy_order_type") or "0").strip(),
        str(form.get("stop_order_type") or "28").strip(),
        str(form.get("take_order_type") or "0").strip(),
        max(min(parse_number(form.get("take_profit_leave_ratio"), 0.10), 0.95), 0.0),
        str(form.get("date_set") or kst_today()).strip(),
        now,
    )

    if trade_id:
        db_execute(
            """
            UPDATE trades
            SET symbol = ?, stock_name = ?, classification = ?, quantity = ?, entry_price = ?, stop_loss_price = ?,
                take_profit_price = ?, exchange = ?, buy_order_type = ?, stop_order_type = ?,
                take_order_type = ?, take_profit_leave_ratio = ?, date_set = ?, updated_at = ?
            WHERE id = ?
            """,
            payload + (trade_id,),
        )
        return trade_id

    return db_execute(
            """
        INSERT INTO trades (
            symbol, stock_name, classification, quantity, entry_price, stop_loss_price, take_profit_price,
            exchange, buy_order_type, stop_order_type, take_order_type,
            take_profit_leave_ratio, date_set, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        payload + (now,),
    )


def delete_trade(trade_id: int) -> None:
    db_execute("DELETE FROM trades WHERE id = ?", (trade_id,))


def update_trade_result(trade_id: int, status: Optional[str], result_pct: Optional[float]) -> None:
    db_execute(
        "UPDATE trades SET result_status = ?, result_pct = ?, updated_at = ? WHERE id = ?",
        (status, result_pct, utcnow().isoformat(), trade_id),
    )


def update_trade_order_result(trade_id: int, column_name: str, order_no: str, error_text: str = "") -> None:
    db_execute(
        f"UPDATE trades SET {column_name} = ?, last_error = ?, updated_at = ? WHERE id = ?",
        (order_no, error_text, utcnow().isoformat(), trade_id),
    )


def ema(values: List[Optional[float]], period: int) -> List[Optional[float]]:
    if period <= 0:
        return [None] * len(values)
    result: List[Optional[float]] = []
    multiplier = 2 / (period + 1)
    prev: Optional[float] = None
    for value in values:
        if value is None:
            result.append(prev)
            continue
        if prev is None:
            prev = value
        else:
            prev = (value - prev) * multiplier + prev
        result.append(prev)
    return result


def rsi(values: List[float], period: int = 14) -> List[Optional[float]]:
    if len(values) < 2:
        return [None] * len(values)

    gains: List[float] = [0.0]
    losses: List[float] = [0.0]
    for idx in range(1, len(values)):
        change = values[idx] - values[idx - 1]
        gains.append(max(change, 0.0))
        losses.append(abs(min(change, 0.0)))

    avg_gain = sum(gains[1 : period + 1]) / period if len(gains) > period else 0.0
    avg_loss = sum(losses[1 : period + 1]) / period if len(losses) > period else 0.0
    result: List[Optional[float]] = [None] * len(values)

    for idx in range(period, len(values)):
        if idx > period:
            avg_gain = ((avg_gain * (period - 1)) + gains[idx]) / period
            avg_loss = ((avg_loss * (period - 1)) + losses[idx]) / period
        if avg_loss == 0:
            result[idx] = 100.0
        else:
            rs = avg_gain / avg_loss
            result[idx] = 100.0 - (100.0 / (1.0 + rs))
    return result


def macd(values: List[float]) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    fast = ema([float(v) for v in values], 12)
    slow = ema([float(v) for v in values], 26)
    line: List[Optional[float]] = []
    for fast_value, slow_value in zip(fast, slow):
        if fast_value is None or slow_value is None:
            line.append(None)
        else:
            line.append(fast_value - slow_value)
    signal = ema(line, 9)
    histogram: List[Optional[float]] = []
    for line_value, signal_value in zip(line, signal):
        if line_value is None or signal_value is None:
            histogram.append(None)
        else:
            histogram.append(line_value - signal_value)
    return line, signal, histogram


def stochastic_k(candles: List[Dict[str, Any]], period: int = 14) -> List[Optional[float]]:
    result: List[Optional[float]] = [None] * len(candles)
    if len(candles) < period:
        return result
    for idx in range(period - 1, len(candles)):
        window = candles[idx - period + 1 : idx + 1]
        lowest = min(item["low"] for item in window)
        highest = max(item["high"] for item in window)
        close = candles[idx]["close"]
        if highest == lowest:
            result[idx] = 50.0
        else:
            result[idx] = ((close - lowest) / (highest - lowest)) * 100.0
    return result


def latest_direction(values: List[Optional[float]]) -> str:
    numeric = [value for value in values if value is not None]
    if len(numeric) < 2:
        return "-"
    return "+" if numeric[-1] >= numeric[-2] else "-"


def rsi_interpretation(series: List[Optional[float]]) -> str:
    numeric = [value for value in series if value is not None]
    if not numeric:
        return "신호없음"
    value = numeric[-1]
    direction = latest_direction(series)
    if value >= 70:
        return "과매수 경계"
    if value <= 30:
        return "과매도 반등관심"
    if direction == "+":
        return "상승 모멘텀"
    return "하락 압력"


def macd_interpretation(macd_line: List[Optional[float]], signal_line: List[Optional[float]]) -> str:
    macd_values = [value for value in macd_line if value is not None]
    signal_values = [value for value in signal_line if value is not None]
    if len(macd_values) < 2 or len(signal_values) < 2:
        return "신호없음"
    prev_gap = macd_values[-2] - signal_values[-2]
    curr_gap = macd_values[-1] - signal_values[-1]
    if prev_gap <= 0 < curr_gap:
        return "골든크로스"
    if prev_gap >= 0 > curr_gap:
        return "데드크로스"
    if curr_gap > 0:
        return "상승 우위"
    return "하락 우위"


def stoch_interpretation(series: List[Optional[float]]) -> str:
    numeric = [value for value in series if value is not None]
    if len(numeric) < 2:
        return "신호없음"
    value = numeric[-1]
    direction = latest_direction(series)
    if value >= 80:
        return "과열권"
    if value <= 20:
        return "침체권"
    if direction == "+":
        return "상승 전환"
    return "하락 전환"


def estimate_resistance(highs: List[float], lookback: int = 30) -> Optional[float]:
    if not highs:
        return None
    window = highs[-lookback:] if len(highs) >= lookback else highs
    pivot_highs: List[float] = []
    for idx in range(2, len(window) - 2):
        point = window[idx]
        if point >= max(window[idx - 2 : idx + 3]):
            pivot_highs.append(point)
    if pivot_highs:
        recent = pivot_highs[-3:] if len(pivot_highs) >= 3 else pivot_highs
        return round(sum(recent) / len(recent), 2)
    return round(max(window), 2)


def compute_rr(entry_price: Optional[float], stop_loss: Optional[float], take_profit: Optional[float]) -> Optional[float]:
    if not entry_price or not stop_loss or not take_profit:
        return None
    risk = entry_price - stop_loss
    reward = take_profit - entry_price
    if risk <= 0:
        return None
    return reward / risk


def maybe_float(value: Any) -> Optional[float]:
    number = parse_number(value, 0.0)
    return number if number != 0.0 or str(value).strip() in {"0", "0.0"} else None


@dataclass
class KiwoomSettings:
    app_key: str
    secret_key: str
    use_simulation: bool


class KiwoomApiClient:
    def __init__(self) -> None:
        self.settings = KiwoomSettings(
            app_key=os.getenv("KIWOOM_APP_KEY", "").strip(),
            secret_key=(os.getenv("KIWOOM_SECRET_KEY") or os.getenv("KIWOOM_APP_SECRET") or "").strip(),
            use_simulation=SIMULATION,
        )
        self._token: Optional[str] = None
        self._token_expiry: Optional[datetime] = None
        self._token_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.settings.app_key and self.settings.secret_key)

    @property
    def base_url(self) -> str:
        if self.settings.use_simulation:
            return "https://mockapi.kiwoom.com"
        return "https://api.kiwoom.com"

    def _post_json(self, url: str, payload: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        final_headers = {"Content-Type": "application/json;charset=UTF-8"}
        if headers:
            final_headers.update(headers)
        req = Request(url, data=body, headers=final_headers, method="POST")
        try:
            with closing(urlopen(req, timeout=15)) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw)
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"Kiwoom HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            raise RuntimeError(f"Kiwoom connection failed: {exc.reason}") from exc

    def ensure_token(self) -> str:
        if self._token and self._token_expiry and utcnow() < self._token_expiry:
            return self._token

        # Guard against concurrent refreshes: multiple request threads (and the
        # realtime background thread) can all share this client instance.
        with self._token_lock:
            if self._token and self._token_expiry and utcnow() < self._token_expiry:
                return self._token

            if not self.enabled:
                raise RuntimeError("Kiwoom credentials are not configured.")

            response = self._post_json(
                f"{self.base_url}/oauth2/token",
                {
                    "grant_type": "client_credentials",
                    "appkey": self.settings.app_key,
                    "secretkey": self.settings.secret_key,
                },
            )
            token = response.get("token")
            expires_dt = response.get("expires_dt", "")
            if not token:
                raise RuntimeError(response.get("return_msg") or "Token request failed.")
            expiry = utcnow() + timedelta(minutes=50)
            if isinstance(expires_dt, str) and len(expires_dt) == 14 and expires_dt.isdigit():
                expiry = datetime.strptime(expires_dt, "%Y%m%d%H%M%S").replace(tzinfo=KST).astimezone(timezone.utc)
            self._token = token
            self._token_expiry = expiry - timedelta(minutes=1)
            return token

    def request(self, api_id: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        token = self.ensure_token()
        return self._post_json(
            f"{self.base_url}{path}",
            payload,
            headers={
                "authorization": f"Bearer {token}",
                "cont-yn": "N",
                "next-key": "",
                "api-id": api_id,
            },
        )

    def get_stock_info(self, symbol: str) -> Dict[str, Any]:
        return self.request("ka10001", "/api/dostk/stkinfo", {"stk_cd": symbol})

    def get_account_numbers(self) -> Dict[str, Any]:
        return self.request("ka00001", "/api/dostk/acnt", {})

    def get_account_evaluation(self, acct_no: str, exchange: str = "KRX") -> Dict[str, Any]:
        return self.request(
            "kt00004",
            "/api/dostk/acnt",
            {"acct_no": acct_no, "qry_tp": "0", "dmst_stex_tp": exchange, "stk_cd": "", "ordi_tp": "0"},
        )

    def get_pending_orders(self, acct_no: str, stex_tp: str = "0") -> Dict[str, Any]:
        return self.request(
            "ka10075",
            "/api/dostk/acnt",
            {"acct_no": acct_no, "all_stk_tp": "0", "trde_tp": "0", "stex_tp": stex_tp},
        )

    def get_daily_chart(self, symbol: str, base_dt: str = "00000000", adjusted: str = "1") -> List[Dict[str, Any]]:
        response = self.request(
            "ka10081",
            "/api/dostk/chart",
            {"stk_cd": symbol, "base_dt": base_dt, "upd_stkpc_tp": adjusted},
        )
        candles = extract_candles(response)
        if not candles:
            raise RuntimeError("Kiwoom returned no candle rows for the selected symbol.")
        return candles

    def get_minute_chart(self, symbol: str, minute_unit: int, adjusted: str = "1") -> List[Dict[str, Any]]:
        response = self.request(
            "ka10080",
            "/api/dostk/chart",
            {"stk_cd": symbol, "tic_scope": str(minute_unit), "upd_stkpc_tp": adjusted},
        )
        candles = extract_candles(response)
        if not candles:
            raise RuntimeError("Kiwoom returned no minute rows for the selected symbol.")
        return candles

    def get_weekly_chart(self, symbol: str, base_dt: str = "00000000", adjusted: str = "1") -> List[Dict[str, Any]]:
        response = self.request(
            "ka10082",
            "/api/dostk/chart",
            {"stk_cd": symbol, "base_dt": base_dt, "upd_stkpc_tp": adjusted},
        )
        candles = extract_candles(response)
        if not candles:
            raise RuntimeError("Kiwoom returned no weekly rows for the selected symbol.")
        return candles

    def place_order(self, api_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request(api_id, "/api/dostk/ordr", payload)


def _find_candidate_rows(node: Any) -> List[Dict[str, Any]]:
    if isinstance(node, list):
        if node and all(isinstance(item, dict) for item in node):
            return node
        for item in node:
            found = _find_candidate_rows(item)
            if found:
                return found
    if isinstance(node, dict):
        for value in node.values():
            found = _find_candidate_rows(value)
            if found:
                return found
    return []


def _first_key(row: Dict[str, Any], candidates: Iterable[str]) -> Optional[str]:
    lowered = {str(key).lower(): key for key in row.keys()}
    for candidate in candidates:
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    return None


def extract_candles(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = _find_candidate_rows(payload)
    if not rows:
        return []

    candles: List[Dict[str, Any]] = []
    for row in rows:
        date_key = _first_key(row, ["dt", "date", "trde_dt", "base_dt", "stk_dt", "cntr_tm", "일자"])
        close_key = _first_key(row, ["cur_prc", "close", "close_pric", "clpr", "현재가", "종가"])
        if not date_key or not close_key:
            continue
        open_key = _first_key(row, ["open", "open_pric", "st_prc", "시가"])
        high_key = _first_key(row, ["high", "high_pric", "hgpr", "고가"])
        low_key = _first_key(row, ["low", "low_pric", "lwpr", "저가"])
        volume_key = _first_key(row, ["trde_qty", "volume", "acml_vol", "거래량"])

        close_value = parse_price(row.get(close_key))
        open_value = parse_price(row.get(open_key, close_value), close_value)
        high_value = parse_price(row.get(high_key, close_value), close_value)
        low_value = parse_price(row.get(low_key, close_value), close_value)
        volume_value = parse_number(row.get(volume_key, 0), 0)
        candles.append(
            {
                "date": parse_date_text(row.get(date_key)),
                "open": open_value,
                "high": high_value,
                "low": low_value,
                "close": close_value,
                "volume": volume_value,
            }
        )

    candles.sort(key=lambda item: item["date"])
    deduped: List[Dict[str, Any]] = []
    seen = set()
    for candle in candles:
        if candle["date"] and candle["date"] not in seen:
            seen.add(candle["date"])
            deduped.append(candle)
    return deduped


def extract_stock_name(payload: Dict[str, Any]) -> str:
    rows = _find_candidate_rows(payload)
    if rows:
        payload = rows[0]
    if isinstance(payload, dict):
        name_key = _first_key(payload, ["stk_nm", "name", "stock_name", "종목명"])
        if name_key:
            return str(payload.get(name_key) or "").strip()
    return ""


def extract_account_numbers(payload: Dict[str, Any]) -> List[str]:
    values = []
    for key in ["acctNo", "acct_no", "acctno"]:
        value = payload.get(key)
        if value:
            values.append(str(value).strip())
    return [value for value in values if value]


def extract_holdings(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = payload.get("stk_acnt_evlt_prst") or []
    holdings: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol_key = _first_key(row, ["stk_cd", "jongmok_cd", "item_cd", "종목코드"])
        name_key = _first_key(row, ["stk_nm", "item_nm", "종목명"])
        qty_key = _first_key(row, ["rmnd_qty", "own_stock_cnt", "보유수량", "qty"])
        price_key = _first_key(row, ["cur_prc", "현재가", "now_pric"])
        pnl_key = _first_key(row, ["evltv_prft", "pnl", "평가손익"])
        rate_key = _first_key(row, ["prft_rt", "손익률", "evltv_prft_rt"])
        holdings.append(
            {
                "symbol": str(row.get(symbol_key) or "").strip(),
                "name": str(row.get(name_key) or "").strip(),
                "quantity": parse_int(row.get(qty_key), 0),
                "price": parse_price(row.get(price_key), 0.0),
                "pnl": parse_number(row.get(pnl_key), 0.0),
                "pnl_rate": parse_number(row.get(rate_key), 0.0),
            }
        )
    return holdings


def extract_pending_orders(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = payload.get("oso") or []
    orders: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol_key = _first_key(row, ["stk_cd", "item_cd", "종목코드"])
        name_key = _first_key(row, ["stk_nm", "item_nm", "종목명"])
        qty_key = _first_key(row, ["ord_qty", "미체결수량", "qty"])
        price_key = _first_key(row, ["ord_uv", "주문가격", "price"])
        status_key = _first_key(row, ["ord_st", "ord_stat", "주문상태", "st"])
        order_no_key = _first_key(row, ["ord_no", "주문번호"])
        orders.append(
            {
                "symbol": str(row.get(symbol_key) or "").strip(),
                "name": str(row.get(name_key) or "").strip(),
                "quantity": parse_int(row.get(qty_key), 0),
                "price": parse_price(row.get(price_key), 0.0),
                "status": str(row.get(status_key) or "").strip(),
                "order_no": str(row.get(order_no_key) or "").strip(),
            }
        )
    return orders


def current_month_key() -> str:
    return datetime.now(KST).strftime("%Y-%m")


def get_or_create_monthly_baseline(account_no: str, estimated_assets: float, cash: float) -> Dict[str, Any]:
    month_key = current_month_key()
    row = db_query(
        "SELECT account_no, month_key, base_assets, base_cash, captured_at FROM monthly_account_baselines WHERE account_no = ? AND month_key = ?",
        (account_no, month_key),
        one=True,
    )
    if row:
        return dict(row)

    captured_at = iso_now_kst()
    db_execute_no_return(
        """
        INSERT OR IGNORE INTO monthly_account_baselines (account_no, month_key, base_assets, base_cash, captured_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (account_no, month_key, estimated_assets, cash, captured_at),
    )
    row = db_query(
        "SELECT account_no, month_key, base_assets, base_cash, captured_at FROM monthly_account_baselines WHERE account_no = ? AND month_key = ?",
        (account_no, month_key),
        one=True,
    )
    return dict(row) if row else {
        "account_no": account_no,
        "month_key": month_key,
        "base_assets": estimated_assets,
        "base_cash": cash,
        "captured_at": captured_at,
    }


def generate_sample_candles(symbol: str, count: int = 140) -> List[Dict[str, Any]]:
    seed = sum(ord(ch) for ch in symbol)
    rng = random.Random(seed)
    price = 70000 + rng.randint(-5000, 5000)
    base = datetime.now(KST).date() - timedelta(days=count * 2)
    candles: List[Dict[str, Any]] = []
    current_day = base
    while len(candles) < count:
        if current_day.weekday() >= 5:
            current_day += timedelta(days=1)
            continue
        drift = rng.uniform(-0.018, 0.02)
        open_price = price * (1 + rng.uniform(-0.01, 0.01))
        close_price = open_price * (1 + drift)
        high_price = max(open_price, close_price) * (1 + rng.uniform(0.001, 0.02))
        low_price = min(open_price, close_price) * (1 - rng.uniform(0.001, 0.02))
        volume = rng.randint(300000, 2800000)
        candles.append(
            {
                "date": current_day.isoformat(),
                "open": round(open_price, 2),
                "high": round(high_price, 2),
                "low": round(low_price, 2),
                "close": round(close_price, 2),
                "volume": volume,
            }
        )
        price = close_price
        current_day += timedelta(days=1)
    return candles


def generate_sample_intraday_candles(symbol: str, minute_unit: int, sessions: int = 8) -> List[Dict[str, Any]]:
    seed = sum(ord(ch) for ch in f"{symbol}-{minute_unit}")
    rng = random.Random(seed)
    today = datetime.now(KST).date()
    business_days: List[date] = []
    cursor = today
    while len(business_days) < sessions:
        if cursor.weekday() < 5:
            business_days.append(cursor)
        cursor -= timedelta(days=1)
    business_days.reverse()

    price = 70000 + rng.randint(-5000, 5000)
    candles: List[Dict[str, Any]] = []
    for session_day in business_days:
        stamp = datetime.combine(session_day, datetime.min.time(), tzinfo=KST).replace(hour=9, minute=0)
        session_end = stamp.replace(hour=15, minute=30)
        while stamp <= session_end:
            open_price = price * (1 + rng.uniform(-0.0025, 0.0025))
            close_price = open_price * (1 + rng.uniform(-0.004, 0.004))
            high_price = max(open_price, close_price) * (1 + rng.uniform(0.0001, 0.003))
            low_price = min(open_price, close_price) * (1 - rng.uniform(0.0001, 0.003))
            candles.append(
                {
                    "date": stamp.isoformat(timespec="minutes"),
                    "open": round(open_price, 2),
                    "high": round(high_price, 2),
                    "low": round(low_price, 2),
                    "close": round(close_price, 2),
                    "volume": rng.randint(3000, 50000),
                }
            )
            price = close_price
            stamp += timedelta(minutes=minute_unit)
    return candles


def aggregate_weekly(candles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    buckets: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
    for candle in candles:
        dt = datetime.fromisoformat(str(candle["date"]).replace("Z", "+00:00"))
        key = (dt.isocalendar()[0], dt.isocalendar()[1])
        buckets.setdefault(key, []).append(candle)

    weekly: List[Dict[str, Any]] = []
    for key in sorted(buckets):
        batch = buckets[key]
        weekly.append(
            {
                "date": batch[0]["date"],
                "open": batch[0]["open"],
                "high": max(item["high"] for item in batch),
                "low": min(item["low"] for item in batch),
                "close": batch[-1]["close"],
                "volume": sum(item["volume"] for item in batch),
            }
        )
    return weekly


def summarize_account_snapshot(account_numbers: List[str], evaluation: Dict[str, Any], pending_orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    holdings = extract_holdings(evaluation)
    selected_account = account_numbers[0] if account_numbers else ""
    estimated_assets = parse_number(evaluation.get("aset_evlt_amt"), 0.0)
    cash = parse_number(evaluation.get("entr"), 0.0)
    baseline = get_or_create_monthly_baseline(selected_account, estimated_assets, cash) if selected_account else None
    monthly_base_assets = parse_number(baseline.get("base_assets"), 0.0) if baseline else 0.0
    monthly_profit = estimated_assets - monthly_base_assets if baseline else 0.0
    monthly_return_pct = ((monthly_profit / monthly_base_assets) * 100.0) if monthly_base_assets else 0.0
    return {
        "account_numbers": account_numbers,
        "selected_account": selected_account,
        "account_name": str(evaluation.get("acnt_nm") or "").strip(),
        "branch_name": str(evaluation.get("brch_nm") or "").strip(),
        "cash": cash,
        "d2_cash": parse_number(evaluation.get("d2_entra"), 0.0),
        "estimated_assets": estimated_assets,
        "available_assets": parse_number(evaluation.get("prsm_dpst_aset_amt"), 0.0),
        "monthly_base_assets": monthly_base_assets,
        "monthly_profit": monthly_profit,
        "monthly_return_pct": monthly_return_pct,
        "monthly_baseline_captured_at": baseline.get("captured_at") if baseline else "",
        "monthly_month_key": baseline.get("month_key") if baseline else current_month_key(),
        "holdings": holdings,
        "pending_orders": pending_orders,
        "holding_count": len(holdings),
        "pending_count": len(pending_orders),
        "synced_at": iso_now_kst(),
    }


def linear_regression(values: List[float]) -> Tuple[float, float]:
    count = len(values)
    if count <= 1:
        return 0.0, values[0] if values else 0.0
    x_mean = (count - 1) / 2
    y_mean = sum(values) / count
    numerator = sum((idx - x_mean) * (value - y_mean) for idx, value in enumerate(values))
    denominator = sum((idx - x_mean) ** 2 for idx in range(count)) or 1.0
    slope = numerator / denominator
    intercept = y_mean - slope * x_mean
    return slope, intercept


def build_volume_profile(candles: List[Dict[str, Any]], bins: int = 18) -> List[Dict[str, float]]:
    if not candles:
        return []
    lows = [candle["low"] for candle in candles]
    highs = [candle["high"] for candle in candles]
    volumes = [candle["volume"] for candle in candles]
    low_price = min(lows)
    high_price = max(highs)
    if high_price <= low_price:
        return []
    step = (high_price - low_price) / bins
    profile = [0.0] * bins
    for candle, volume in zip(candles, volumes):
        close = candle["close"]
        index = min(max(int((close - low_price) / step), 0), bins - 1)
        profile[index] += volume
    max_volume = max(profile) or 1.0
    rows: List[Dict[str, float]] = []
    for index, volume in enumerate(profile):
        center = low_price + (index + 0.5) * step
        rows.append(
            {
                "price": round(center, 2),
                "volume": volume,
                "normalized": round(volume / max_volume, 4),
            }
        )
    return rows


def build_trend_structures(candles: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(candles) < 10:
        return {"trendline": None, "channel": None, "fibonacci": None}

    window = candles[-min(len(candles), 80):]
    closes = [item["close"] for item in window]
    highs = [item["high"] for item in window]
    lows = [item["low"] for item in window]
    dates = [item["date"] for item in window]

    slope, intercept = linear_regression(closes)
    baseline = [slope * idx + intercept for idx in range(len(window))]
    upper_offset = max(high - base for high, base in zip(highs, baseline))
    lower_offset = max(base - low for low, base in zip(lows, baseline))

    trendline = {
        "x": [dates[0], dates[-1]],
        "y": [round(baseline[0], 2), round(baseline[-1], 2)],
    }
    channel = {
        "upper": [round(baseline[0] + upper_offset, 2), round(baseline[-1] + upper_offset, 2)],
        "lower": [round(baseline[0] - lower_offset, 2), round(baseline[-1] - lower_offset, 2)],
        "x": [dates[0], dates[-1]],
    }

    swing_window = window[-min(len(window), 60):]
    swing_high = max(item["high"] for item in swing_window)
    swing_low = min(item["low"] for item in swing_window)
    diff = swing_high - swing_low
    fib_levels = {}
    if diff > 0:
        for ratio in [0.236, 0.382, 0.5, 0.618, 0.786]:
            fib_levels[str(ratio)] = round(swing_high - (diff * ratio), 2)

    fibonacci = {
        "high": round(swing_high, 2),
        "low": round(swing_low, 2),
        "levels": fib_levels,
    }
    return {"trendline": trendline, "channel": channel, "fibonacci": fibonacci}


def trade_to_dict(trade: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if trade is None:
        return None
    return {key: trade[key] for key in trade.keys()}


def fetch_candles_for_timeframe(client: KiwoomApiClient, symbol: str, timeframe: str) -> Tuple[List[Dict[str, Any]], str]:
    mode = "live" if client.enabled else "sample"
    warning = ""
    if client.enabled:
        try:
            tf = TIMEFRAME_OPTIONS[timeframe]
            if tf["kind"] == "minute":
                return client.get_minute_chart(symbol, int(tf["minutes"])), warning
            if tf["kind"] == "week":
                return client.get_weekly_chart(symbol), warning
            return client.get_daily_chart(symbol), warning
        except Exception as exc:
            warning = f"{exc} Falling back to generated sample data for {timeframe}."
            mode = "sample"

    tf = TIMEFRAME_OPTIONS[timeframe]
    if tf["kind"] == "minute":
        return generate_sample_intraday_candles(symbol, int(tf["minutes"])), warning
    daily = generate_sample_candles(symbol)
    if tf["kind"] == "week":
        return aggregate_weekly(daily), warning
    return daily, warning


def build_chart_bundle(symbol: str, timeframe: str, selected_trade: Optional[sqlite3.Row]) -> Dict[str, Any]:
    client = kiwoom_client
    market_mode = "live" if client.enabled else "sample"
    stock_name = ""
    warning = ""
    try:
        if client.enabled:
            # fetch_candles_for_timeframe never raises: it falls back to sample
            # data internally and reports the failure via `warning` instead.
            candles, warning = fetch_candles_for_timeframe(client, symbol, timeframe)
            if warning:
                market_mode = "sample"
            try:
                info = client.get_stock_info(symbol)
                stock_name = extract_stock_name(info)
            except Exception:
                # A stock-name lookup failure shouldn't discard chart data we
                # already have (real or sample fallback).
                pass
        else:
            candles, warning = fetch_candles_for_timeframe(client, symbol, timeframe)
            warning = "Kiwoom credentials are not configured. Showing sample market data."
    except Exception as exc:
        tf = TIMEFRAME_OPTIONS[timeframe]
        if tf["kind"] == "minute":
            candles = generate_sample_intraday_candles(symbol, int(tf["minutes"]))
        else:
            daily = generate_sample_candles(symbol)
            candles = aggregate_weekly(daily) if tf["kind"] == "week" else daily
        market_mode = "sample"
        warning = str(exc)

    closes = [candle["close"] for candle in candles]
    highs = [candle["high"] for candle in candles]
    rsi_series = rsi(closes)
    macd_line, signal_line, histogram = macd(closes)
    stoch_k = stochastic_k(candles)
    resistance = estimate_resistance(highs)
    volume_profile = build_volume_profile(candles[-min(len(candles), 80):])
    structures = build_trend_structures(candles)

    latest = candles[-1]
    previous = candles[-2] if len(candles) > 1 else candles[-1]
    percent_change = ((latest["close"] - previous["close"]) / previous["close"] * 100.0) if previous["close"] else 0.0
    selected_entry = parse_number(selected_trade["entry_price"]) if selected_trade else latest["close"]
    selected_stop = parse_number(selected_trade["stop_loss_price"]) if selected_trade else latest["low"]
    selected_take = parse_number(selected_trade["take_profit_price"]) if selected_trade else resistance
    rr_ratio = compute_rr(selected_entry, selected_stop, selected_take)

    return {
        "symbol": symbol,
        "stock_name": stock_name,
        "warning": warning,
        "market_mode": market_mode,
        "timeframe": timeframe,
        "candles": candles,
        "summary": {
            "close": latest["close"],
            "percent_change": percent_change,
            "rsi": rsi_series[-1],
            "rsi_signal": latest_direction(rsi_series),
            "rsi_text": rsi_interpretation(rsi_series),
            "resistance": resistance,
            "rr_ratio": rr_ratio,
            "macd": macd_line[-1],
            "macd_signal": signal_line[-1],
            "macd_direction": latest_direction(macd_line),
            "macd_text": macd_interpretation(macd_line, signal_line),
            "stoch_k": stoch_k[-1],
            "stoch_signal": latest_direction(stoch_k),
            "stoch_text": stoch_interpretation(stoch_k),
        },
        "indicator_series": {
            "rsi": rsi_series,
            "macd": macd_line,
            "signal": signal_line,
            "histogram": histogram,
            "stoch_k": stoch_k,
        },
        "overlays": {
            "volume_profile": volume_profile,
            "trendline": structures["trendline"],
            "channel": structures["channel"],
            "fibonacci": structures["fibonacci"],
        },
    }


def build_error_chart_bundle(symbol: str, timeframe: str, message: str) -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "stock_name": "",
        "warning": message,
        "market_mode": "live",
        "timeframe": timeframe,
        "candles": [],
        "summary": {
            "close": None,
            "percent_change": None,
            "rsi": None,
            "rsi_signal": "-",
            "rsi_text": "신호없음",
            "resistance": None,
            "rr_ratio": None,
            "macd": None,
            "macd_signal": None,
            "macd_direction": "-",
            "macd_text": "신호없음",
            "stoch_k": None,
            "stoch_signal": "-",
            "stoch_text": "신호없음",
        },
        "indicator_series": {
            "rsi": [],
            "macd": [],
            "signal": [],
            "histogram": [],
            "stoch_k": [],
        },
        "overlays": {
            "volume_profile": [],
            "trendline": None,
            "channel": None,
            "fibonacci": None,
        },
    }


class HermesNotifier:
    def __init__(self) -> None:
        self.binary = HERMES_BIN
        self._lock = threading.Lock()
        self._sent_at: Dict[str, float] = {}
        self._events: List[Dict[str, Any]] = []

    def recent_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._events[-limit:])

    def send(self, dedupe_key: str, message: str, cooldown_seconds: int = 300) -> bool:
        now = time.time()
        with self._lock:
            last_sent = self._sent_at.get(dedupe_key, 0.0)
            if now - last_sent < cooldown_seconds:
                return False
            self._sent_at[dedupe_key] = now
            self._events.append({"time": iso_now_kst(), "key": dedupe_key, "message": message})
            self._events = self._events[-100:]

        if not self.binary.exists():
            return False
        try:
            subprocess.Popen(
                [str(self.binary), "chat", "-Q", "--source", "tool", "-q", message],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            return False


class KiwoomRealtimeService:
    def __init__(self, notifier: HermesNotifier) -> None:
        self.notifier = notifier
        self._lock = threading.Lock()
        self._desired_symbols: set[str] = set()
        self._latest: Dict[str, Dict[str, Any]] = {}
        self._status: Dict[str, Any] = {"connected": False, "last_error": "", "last_message_at": "", "started": False}
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._websocket = None

    def ensure_started(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run_thread, daemon=True)
            self._thread.start()
            self._status["started"] = True

    def subscribe(self, symbol: str) -> None:
        if not symbol:
            return
        self.ensure_started()
        with self._lock:
            self._desired_symbols.add(symbol)
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self._send_subscription(), self._loop)

    def snapshot(self, symbol: str) -> Dict[str, Any]:
        with self._lock:
            data = dict(self._latest.get(symbol, {}))
            status = dict(self._status)
        return {"symbol": symbol, "status": status, "data": data, "alerts": self.notifier.recent_events(10)}

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._run_loop())
        except Exception as exc:
            with self._lock:
                self._status["connected"] = False
                self._status["last_error"] = str(exc)

    async def _run_loop(self) -> None:
        try:
            import websockets  # type: ignore
        except Exception as exc:
            with self._lock:
                self._status["last_error"] = f"websockets 미설치: {exc}"
            return

        self._loop = asyncio.get_running_loop()
        client = kiwoom_client
        socket_url = "wss://api.kiwoom.com:10000/api/dostk/websocket"

        while True:
            try:
                token = client.ensure_token()
                async with websockets.connect(socket_url) as websocket:
                    self._websocket = websocket
                    await websocket.send(json.dumps({"trnm": "LOGIN", "token": token}))
                    with self._lock:
                        self._status["connected"] = True
                        self._status["last_error"] = ""
                    await self._send_subscription()
                    while True:
                        raw = await websocket.recv()
                        await self._handle_ws_message(raw)
            except Exception as exc:
                with self._lock:
                    self._status["connected"] = False
                    self._status["last_error"] = str(exc)
                await asyncio.sleep(3)

    async def _send_subscription(self) -> None:
        if not self._websocket:
            return
        with self._lock:
            symbols = sorted(self._desired_symbols)
        if not symbols:
            return
        message = {
            "trnm": "REG",
            "grp_no": "1",
            "refresh": "1",
            "data": [{"item": symbols, "type": ["0B", "0C"]}],
        }
        await self._websocket.send(json.dumps(message))

    async def _handle_ws_message(self, raw: Any) -> None:
        message = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(message, dict):
            return
        trnm = str(message.get("trnm") or "")
        if trnm == "PING":
            if self._websocket:
                await self._websocket.send(json.dumps(message))
            return
        if trnm == "LOGIN":
            return

        parsed = self._parse_realtime_message(message)
        if not parsed:
            return
        symbol = parsed["symbol"]
        with self._lock:
            merged = dict(self._latest.get(symbol, {}))
            merged.update(parsed)
            merged["updated_at"] = iso_now_kst()
            self._latest[symbol] = merged
            self._status["last_message_at"] = merged["updated_at"]
        # list_trades() hits sqlite; keep it off the asyncio event loop thread
        # so a slow disk write can't stall processing of incoming ticks.
        await asyncio.to_thread(self._check_trade_alerts, symbol, parsed)

    def _parse_realtime_message(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        trnm = str(message.get("trnm") or message.get("type") or "")
        row = message
        if isinstance(message.get("data"), list) and message["data"] and isinstance(message["data"][0], dict):
            row = message["data"][0]
        elif isinstance(message.get("data"), dict):
            row = message["data"]

        symbol_key = _first_key(row, ["item", "stk_cd", "symbol", "jongmok_cd"])
        symbol = str(row.get(symbol_key) or message.get("item") or message.get("stk_cd") or "").strip()
        if not symbol:
            return None

        parsed: Dict[str, Any] = {"symbol": symbol, "type": trnm}
        if trnm == "0B" or _first_key(row, ["cur_prc", "cntr_tm"]):
            parsed.update(
                {
                    "last_price": parse_price(row.get(_first_key(row, ["cur_prc", "close"]))),
                    "trade_volume": parse_number(row.get(_first_key(row, ["trde_qty", "volume"])), 0.0),
                    "trade_time": parse_date_text(row.get(_first_key(row, ["cntr_tm", "dt", "time"]))),
                    "open": parse_price(row.get(_first_key(row, ["open_pric", "open"])), 0.0),
                    "high": parse_price(row.get(_first_key(row, ["high_pric", "high"])), 0.0),
                    "low": parse_price(row.get(_first_key(row, ["low_pric", "low"])), 0.0),
                }
            )
            return parsed
        if trnm == "0C" or _first_key(row, ["ask_pric_1", "bid_pric_1"]):
            parsed.update(
                {
                    "ask_price": parse_price(row.get(_first_key(row, ["ask_pric_1", "sel_pric_1", "ask1"])), 0.0),
                    "bid_price": parse_price(row.get(_first_key(row, ["bid_pric_1", "buy_pric_1", "bid1"])), 0.0),
                    "ask_size": parse_number(row.get(_first_key(row, ["ask_qty_1", "ask_qty1"])), 0.0),
                    "bid_size": parse_number(row.get(_first_key(row, ["bid_qty_1", "bid_qty1"])), 0.0),
                }
            )
            return parsed
        return None

    def _check_trade_alerts(self, symbol: str, parsed: Dict[str, Any]) -> None:
        price = parsed.get("last_price")
        if not price:
            return
        for trade in list_trades():
            if str(trade["symbol"]).strip().upper() != symbol:
                continue
            name = trade["stock_name"] or symbol
            entry = parse_number(trade["entry_price"])
            stop = parse_number(trade["stop_loss_price"])
            take = parse_number(trade["take_profit_price"])
            if stop and price <= stop:
                self.notifier.send(f"{symbol}:stop", f"[손절 경보] {name}({symbol}) 현재가 {price:,.0f} / 손절가 {stop:,.0f}")
            if take and price >= take:
                self.notifier.send(f"{symbol}:take", f"[익절 경보] {name}({symbol}) 현재가 {price:,.0f} / 익절가 {take:,.0f}")
            if entry and abs(price - entry) / entry <= 0.003:
                self.notifier.send(f"{symbol}:entry", f"[진입 근접] {name}({symbol}) 현재가 {price:,.0f} / 진입가 {entry:,.0f}", cooldown_seconds=600)


kiwoom_client = KiwoomApiClient()
hermes_notifier = HermesNotifier()
realtime_service = KiwoomRealtimeService(hermes_notifier)


def build_order_payload(trade: sqlite3.Row, action: str) -> Tuple[str, Dict[str, Any]]:
    quantity = parse_int(trade["quantity"], 1)
    exchange = str(trade["exchange"] or DEFAULT_EXCHANGE).strip().upper()
    symbol = str(trade["symbol"]).strip().upper()

    if not symbol:
        raise RuntimeError("Trade row is missing a stock symbol.")
    if quantity <= 0:
        raise RuntimeError("Order quantity must be greater than zero.")

    if action == "buy":
        entry_price = parse_number(trade["entry_price"])
        if entry_price <= 0:
            raise RuntimeError("Entry price must be greater than zero to place a buy order.")
        return "kt10000", {
            "dmst_stex_tp": exchange,
            "stk_cd": symbol,
            "ord_qty": str(quantity),
            "ord_uv": str(int(round(entry_price))),
            "trde_tp": str(trade["buy_order_type"] or "0"),
            "cond_uv": "",
        }

    if action == "stop":
        stop_loss_price = parse_number(trade["stop_loss_price"])
        if stop_loss_price <= 0:
            raise RuntimeError("Stop-loss price must be greater than zero to place a stop order.")
        stop_price = str(int(round(stop_loss_price)))
        return "kt10001", {
            "dmst_stex_tp": exchange,
            "stk_cd": symbol,
            "ord_qty": str(quantity),
            "ord_uv": stop_price,
            "trde_tp": str(trade["stop_order_type"] or "28"),
            "cond_uv": stop_price,
        }

    take_profit_price = parse_number(trade["take_profit_price"])
    if take_profit_price <= 0:
        raise RuntimeError("Take-profit price must be greater than zero to place a take-profit order.")
    leave_ratio = max(min(parse_number(trade["take_profit_leave_ratio"], 0.10), 0.95), 0.0)
    leave_qty = math.ceil(quantity * leave_ratio)
    sell_qty = quantity - leave_qty
    if sell_qty <= 0:
        raise RuntimeError("Take-profit order would leave nothing sellable. Increase quantity or lower the leave ratio.")
    take_price = str(int(round(take_profit_price)))
    return "kt10001", {
        "dmst_stex_tp": exchange,
        "stk_cd": symbol,
        "ord_qty": str(sell_qty),
        "ord_uv": take_price,
        "trde_tp": str(trade["take_order_type"] or "0"),
        "cond_uv": "",
    }


@app.route("/")
def index() -> str:
    ensure_db()
    trades = list_trades()
    timeframe = normalize_timeframe(request.args.get("timeframe"))
    search_term = request.args.get("query") or request.args.get("symbol") or ""
    resolved_symbol, resolved_name = resolve_search_term(search_term)
    symbol = (resolved_symbol or (trades[0]["symbol"] if trades else DEFAULT_SYMBOL)).strip().upper()
    selected_trade = next((trade for trade in trades if trade["symbol"] == symbol), trades[0] if trades else None)
    try:
        chart_bundle = build_chart_bundle(symbol, timeframe, selected_trade)
    except Exception as exc:
        chart_bundle = build_error_chart_bundle(symbol, timeframe, str(exc))
    return render_template(
        "index.html",
        trades=trades,
        selected_symbol=symbol,
        selected_name=resolved_name or chart_bundle["stock_name"],
        selected_timeframe=timeframe,
        timeframes=TIMEFRAME_OPTIONS,
        stock_catalog=STOCK_CATALOG,
        classification_options=CLASSIFICATION_OPTIONS,
        selected_trade=selected_trade,
        chart_bundle=chart_bundle,
        format_money=format_money,
        format_pct=format_pct,
        format_ratio=format_ratio,
    )


@app.get("/api/chart")
def api_chart() -> Any:
    ensure_db()
    timeframe = normalize_timeframe(request.args.get("timeframe"))
    raw_query = request.args.get("query") or request.args.get("symbol")
    symbol, _ = resolve_search_term(raw_query)
    trade_id = parse_int(request.args.get("trade_id"))
    selected_trade = get_trade(trade_id) if trade_id else None
    try:
        return jsonify(build_chart_bundle(symbol, timeframe, selected_trade))
    except Exception as exc:
        return jsonify(build_error_chart_bundle(symbol, timeframe, str(exc))), 502


@app.get("/api/search-stocks")
def api_search_stocks() -> Any:
    ensure_db()
    query = str(request.args.get("q") or "").strip().lower()
    candidates = STOCK_CATALOG + [
        {"symbol": str(trade["symbol"]), "name": str(trade["stock_name"] or ""), "aliases": []}
        for trade in list_trades()
    ]
    scored: List[Tuple[int, Dict[str, str]]] = []
    seen = set()
    for item in candidates:
        key = (item["symbol"], item["name"])
        if key in seen:
            continue
        seen.add(key)
        symbol = item["symbol"].lower()
        name = item["name"].lower()
        aliases = [alias.lower() for alias in item.get("aliases", [])]
        if not query:
            score = 0
        elif symbol == query or name == query:
            score = 100
        elif name.startswith(query):
            score = 80
        elif any(alias.startswith(query) for alias in aliases):
            score = 76
        elif query in name:
            score = 60
        elif any(query in alias for alias in aliases):
            score = 56
        elif symbol.startswith(query):
            score = 50
        elif query in symbol:
            score = 30
        else:
            continue
        scored.append((score, item))
    scored.sort(key=lambda row: (-row[0], row[1]["symbol"]))
    return jsonify([item for _, item in scored[:30]])


@app.get("/api/account/sync")
def api_account_sync() -> Any:
    client = kiwoom_client
    if not client.enabled:
        return jsonify({"warning": "키움 자격증명이 없습니다."}), 400
    try:
        account_response = client.get_account_numbers()
        account_numbers = extract_account_numbers(account_response)
        if not account_numbers:
            return jsonify({"warning": "조회 가능한 계좌번호가 없습니다."}), 404
        selected_account = request.args.get("acct_no") or account_numbers[0]
        evaluation = client.get_account_evaluation(selected_account)
        pending = extract_pending_orders(client.get_pending_orders(selected_account))
        return jsonify(summarize_account_snapshot(account_numbers, evaluation, pending))
    except Exception as exc:
        return jsonify({"warning": str(exc)}), 502


@app.get("/api/realtime/snapshot")
def api_realtime_snapshot() -> Any:
    symbol = str(request.args.get("symbol") or DEFAULT_SYMBOL).strip().upper()
    realtime_service.subscribe(symbol)
    return jsonify(realtime_service.snapshot(symbol))


@app.post("/trades/save")
def save_trade() -> Any:
    ensure_db()
    trade_id = upsert_trade(request.form)
    symbol = str(request.form.get("symbol") or DEFAULT_SYMBOL).strip().upper()
    timeframe = normalize_timeframe(request.form.get("timeframe"))
    flash("Trade row saved.", "success")
    return redirect(url_for("index", symbol=symbol, trade_id=trade_id, timeframe=timeframe))


@app.post("/trades/<int:trade_id>/delete")
def remove_trade(trade_id: int) -> Any:
    ensure_db()
    delete_trade(trade_id)
    flash("Trade row deleted.", "success")
    return redirect(url_for("index"))


@app.post("/trades/<int:trade_id>/result")
def set_trade_result(trade_id: int) -> Any:
    ensure_db()
    status = str(request.form.get("result_status") or "").strip().lower() or None
    result_pct_raw = str(request.form.get("result_pct") or "").strip()
    result_pct = parse_number(result_pct_raw) if result_pct_raw else None
    update_trade_result(trade_id, status, result_pct)
    trade = get_trade(trade_id)
    flash("Trade result updated.", "success")
    timeframe = normalize_timeframe(request.form.get("timeframe"))
    return redirect(url_for("index", symbol=trade["symbol"] if trade else DEFAULT_SYMBOL, timeframe=timeframe))


@app.post("/trades/<int:trade_id>/order/<action>")
def place_trade_order(trade_id: int, action: str) -> Any:
    ensure_db()
    trade = get_trade(trade_id)
    if not trade:
        flash("Trade row not found.", "error")
        return redirect(url_for("index"))

    timeframe = normalize_timeframe(request.form.get("timeframe"))
    if action not in {"buy", "stop", "take"}:
        flash("Unsupported order action.", "error")
        return redirect(url_for("index", symbol=trade["symbol"], timeframe=timeframe))

    client = kiwoom_client
    if not client.enabled:
        flash("Kiwoom credentials are missing. Configure KIWOOM_APP_KEY and KIWOOM_SECRET_KEY first.", "error")
        return redirect(url_for("index", symbol=trade["symbol"], timeframe=timeframe))

    try:
        api_id, payload = build_order_payload(trade, action)
        response = client.place_order(api_id, payload)
        order_no = str(response.get("ord_no") or "")
        column_map = {"buy": "buy_order_no", "stop": "stop_order_no", "take": "take_order_no"}
        update_trade_order_result(trade_id, column_map[action], order_no, "")
        flash(f"{action.upper()} order sent to Kiwoom. Order no: {order_no or 'n/a'}", "success")
    except Exception as exc:
        column_map = {"buy": "buy_order_no", "stop": "stop_order_no", "take": "take_order_no"}
        update_trade_order_result(trade_id, column_map[action], "", str(exc))
        flash(f"{action.upper()} order failed: {exc}", "error")

    return redirect(url_for("index", symbol=trade["symbol"], timeframe=timeframe))


ensure_db()


if __name__ == "__main__":
    # threaded=True so a slow Kiwoom HTTP call (chart fetch, account sync, order
    # placement) doesn't stall the periodic realtime/account polling requests
    # the frontend fires every few seconds.
    app.run(debug=True, host="127.0.0.1", port=5000, threaded=True)
