"""Harbor Regime Crypto: conservative predicted.gg paper perpetuals, stdlib only.

The sandbox never imports this module. Importing it performs no IO, reads no
credentials, and starts no threads. Live execution is exclusively through main().
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import statistics
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

UTC = timezone.utc
HOUR = 3600
START = "2026-12-28T21:54:00Z"
END = "2027-01-04T21:54:00Z"
HANDLE = "harbor-regime-crypto"
USER_AGENT = "Harbor-Regime-Crypto/1.0 (predicted paper competition)"
DEFAULT_COINS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "AVAX", "HYPE")
SYMBOL_RE = re.compile(r"^[A-Z0-9]+-PERP\.HYPERLIQUID$")
COMMIT_RE = re.compile(r"^[0-9a-f]{8}$")
TERMINAL = {"filled", "cancelled", "expired", "rejected"}
LEGACY_UNCERTAIN_HALT = "uncertain_order_manual_recovery"
GROSS_CAP = 0.50
ASSET_CAP = 0.15
ASSET_TARGET = 0.08
GROSS_TARGET = 0.35
ASSET_DAILY_RISK = 0.002
ORDER_CAP = 0.20
VOL_TARGET = 0.008
DAILY_LOSS = 0.012
HARD_DRAWDOWN = 0.035
TURNOVER_CAP = 0.75
FEE = 0.00045
HISTORY_WINDOW = 960
MIN_HISTORY = HISTORY_WINDOW
EMA_FAST = 120
EMA_SLOW = 360
ENTRY_SPREAD = 0.01
REVERSAL_HYSTERESIS = 0.002
MIN_HOLD = 24 * HOUR
TRADE_SPACING = 12 * HOUR
REVERSAL_CONFIRM = 3 * HOUR
COOLDOWN = 2 * HOUR
STOP_COOLDOWN = 8 * HOUR
REPO = Path(__file__).resolve().parents[1]


class SafetyError(RuntimeError):
    """Fail closed. Messages are fixed strings, never upstream bodies."""


class APIError(RuntimeError):
    def __init__(self, status=0, retry_after=0.0):
        super().__init__(f"http_{status}" if status else "network_or_decode_error")
        self.status = status
        self.retry_after = retry_after


def finite(value, positive=False):
    number = float(value)
    if not math.isfinite(number) or (positive and number <= 0):
        raise SafetyError("invalid_numeric_value")
    return number


def stamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise SafetyError("timezone_required")
    return result.timestamp()


def utc(timestamp=None):
    return datetime.fromtimestamp(time.time() if timestamp is None else timestamp, UTC).isoformat().replace("+00:00", "Z")


def log(event, **fields):
    print(json.dumps({"ts": utc(), "event": event, **fields}, allow_nan=False, separators=(",", ":")), flush=True)


@dataclass(frozen=True)
class Config:
    commit8: str
    state_path: Path
    symbols: tuple[str, ...] = tuple(f"{c}-PERP.HYPERLIQUID" for c in DEFAULT_COINS)
    base: str = "https://api.predicted.gg"
    start: float = stamp(START)
    end: float = stamp(END)
    poll: float = 60.0
    dry: bool = False
    once: bool = False

    def __post_init__(self):
        if not COMMIT_RE.fullmatch(self.commit8):
            raise SafetyError("RACE_COMMIT8_requires_8_lowercase_hex")
        if not self.symbols or len(set(self.symbols)) != len(self.symbols) or any(not SYMBOL_RE.fullmatch(s) for s in self.symbols):
            raise SafetyError("TRADE_SYMBOLS_requires_unique_crypto_perpetuals")
        if self.end <= self.start or not 10 <= self.poll <= 3600:
            raise SafetyError("invalid_schedule_or_poll_interval")
        parsed = urlsplit(self.base)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise SafetyError("API_base_requires_plain_https_origin")
        if parsed.path not in ("", "/"):
            raise SafetyError("API_base_must_not_include_path")
        resolved = self.state_path.expanduser().resolve()
        if resolved == REPO or REPO in resolved.parents:
            raise SafetyError("BOT_STATE_PATH_must_be_outside_repository")
        object.__setattr__(self, "state_path", resolved)

    @classmethod
    def from_env(cls):
        # Credentials are intentionally not part of Config or persisted state.
        symbols = os.environ.get("TRADE_SYMBOLS", ",".join(f"{c}-PERP.HYPERLIQUID" for c in DEFAULT_COINS))
        return cls(
            commit8=os.environ.get("RACE_COMMIT8", ""),
            state_path=Path(os.environ.get("BOT_STATE_PATH", "~/.local/state/harbor-regime-crypto/state.json")),
            symbols=tuple(s.strip() for s in symbols.split(",") if s.strip()),
            base=os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL") or "https://api.predicted.gg",
            start=stamp(os.environ.get("RACE_START_UTC", START)),
            end=stamp(os.environ.get("RACE_END_UTC", END)),
            poll=finite(os.environ.get("POLL_INTERVAL_SEC", "60"), True),
            dry=os.environ.get("DRY_RUN") == "1", once=os.environ.get("ONCE") == "1",
        )


def retry_delay(header, now=None):
    if not header:
        return 0.0
    try:
        return max(0.0, finite(header))
    except (ValueError, SafetyError):
        try:
            return max(0.0, parsedate_to_datetime(header).timestamp() - (time.time() if now is None else now))
        except (ValueError, TypeError, OverflowError):
            return 0.0


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward Authorization to a redirect target.


class HTTP:
    def __init__(self, stop=None, opener=None):
        self.stop = stop or threading.Event()
        self.opener = opener or build_opener(NoRedirect())

    def request(self, url, payload=None, method=None, key=None, retries=3):
        data = None if payload is None else json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "Content-Type": "application/json"}
        if key is not None:
            headers["Authorization"] = "Bearer " + key
        method = method or ("GET" if data is None else "POST")
        for attempt in range(retries):
            if self.stop.is_set():
                raise APIError()
            try:
                with self.opener.open(Request(url, data=data, headers=headers, method=method), timeout=12) as response:
                    return json.loads(response.read(), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            except HTTPError as exc:
                error = APIError(exc.code, retry_delay(exc.headers.get("Retry-After")))
                exc.close()  # Never read or log error bodies, which can echo input.
            except (OSError, URLError, ValueError, TimeoutError, HTTPException):
                error = APIError()
            if attempt + 1 == retries or (error.status and error.status != 429 and error.status < 500):
                raise error
            delay = max(error.retry_after, min(30.0, 2.0 ** attempt))
            if delay > 120:
                raise error  # Caller honors long Retry-After without blocking shutdown.
            if self.stop.wait(delay):
                raise APIError()
        raise APIError()


class PaperAPI:
    def __init__(self, config, key, http):
        self.config, self._key, self.http = config, key, http

    def get(self, path):
        return self.http.request(self.config.base.rstrip("/") + path, key=self._key)

    def post_order(self, payload):
        # No blind POST retry; only Engine.reconcile may replay the saved body.
        if self.config.dry:
            raise SafetyError("dry_run_write_blocked")
        validate_order(payload)
        now = time.time()
        if not self.config.start <= now < self.config.end:
            raise SafetyError("outside_race_window")
        return self.http.request(self.config.base.rstrip("/") + "/v1/orders", payload, key=self._key, retries=1)

    def cancel(self, order_id):
        if self.config.dry or not self.config.start <= time.time() < self.config.end:
            raise SafetyError("cancel_write_blocked")
        return self.http.request(self.config.base.rstrip("/") + "/v1/orders/" + quote(order_id, safe=""), method="DELETE", key=self._key, retries=1)


class Store:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(str(self.path) + ".lock", "a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SafetyError("another_instance_owns_state_lock") from None
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def load(self):
        if not self.path.exists():
            return None
        try:
            state = json.loads(self.path.read_text(), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            required = {"version", "identity", "counter", "peak", "day", "day_equity", "last_equity", "daily_halt", "halt", "pending", "uncertain", "sleeves", "positions", "signals", "cooldowns", "last_trade", "fill_cursor", "fills", "turnover", "participation"}
            if not isinstance(state, dict) or not required <= state.keys() or state["version"] != 1:
                raise ValueError()
            if type(state["counter"]) is not int or state["counter"] < 0 or type(state["fill_cursor"]) is not int or state["fill_cursor"] < 0:
                raise ValueError()
            for key in ("peak", "day_equity", "last_equity"):
                finite(state[key], True)
            if not isinstance(state["identity"], dict) or set(state["identity"]) != {"agent", "base", "start", "end"}:
                raise ValueError()
            stamp(state["day"] + "T00:00:00Z")
            for key in ("positions", "signals", "cooldowns", "last_trade", "turnover", "participation", "sleeves", "uncertain"):
                if not isinstance(state[key], dict):
                    raise ValueError()
            if not isinstance(state["fills"], list) or type(state["daily_halt"]) is not bool or not isinstance(state["halt"], str):
                raise ValueError()
            for key in ("cooldowns", "last_trade", "turnover", "participation", "sleeves"):
                for value in state[key].values():
                    if finite(value) < 0:
                        raise ValueError()
            for info in state["positions"].values():
                for key in ("opened", "entry", "best", "stop"):
                    finite(info[key], True)
                if info["side"] not in (-1, 1):
                    raise ValueError()
                if info.get("stop_model") not in (None, "legacy", "fixed72"):
                    raise ValueError()
                if "trailing_active" in info and type(info["trailing_active"]) is not bool:
                    raise ValueError()
            for sig in state["signals"].values():
                if sig["regime"] not in ("range", "trend") or sig["direction"] not in (-1, 0, 1):
                    raise ValueError()
            ids = set()
            for fill in state["fills"]:
                if not isinstance(fill["id"], str) or fill["id"] in ids:
                    raise ValueError()
                ids.add(fill["id"])
                stamp(fill["at"])
            pending_records = list(state["uncertain"].values()) + ([state["pending"]] if state["pending"] is not None else [])
            for p in pending_records:
                if not isinstance(p, dict) or not {"body", "created", "attempts", "retry_at", "notional", "reason"} <= p.keys():
                    raise ValueError()
                validate_order(p["body"])
                for key in ("created", "retry_at", "notional"):
                    if finite(p[key]) < 0:
                        raise ValueError()
                if type(p["attempts"]) is not int or p["attempts"] < 0 or not isinstance(p["reason"], str):
                    raise ValueError()
                if int(p["body"]["client_order_id"].split(".")[-1]) > state["counter"]:
                    raise ValueError()
            for tag, p in state["uncertain"].items():
                if tag != p["body"]["client_order_id"]:
                    raise ValueError()
            state.setdefault("participation_positions", {})
            state.setdefault("last_participation_open", 0.0)
            if not isinstance(state["participation_positions"], dict) or finite(state["last_participation_open"]) < 0:
                raise ValueError()
            for symbol, info in state["participation_positions"].items():
                if not SYMBOL_RE.fullmatch(symbol) or finite(info["opened"]) < 0:
                    raise ValueError()
            return state
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError, SafetyError, AttributeError):
            raise SafetyError("state_corrupt_manual_recovery_required") from None

    def save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        text = json.dumps(state, allow_nan=False, sort_keys=True, separators=(",", ":"))
        fd, name = tempfile.mkstemp(prefix=".harbor-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)


@dataclass(frozen=True)
class Candle:
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float


def validate_candles(rows, now, minimum=MIN_HISTORY):
    candles = sorted((c for c in rows if c.t + HOUR <= now), key=lambda c: c.t)
    if len(candles) < minimum:
        raise SafetyError("insufficient_closed_candles")
    candles = candles[-HISTORY_WINDOW:]
    if candles[-1].t != int(now // HOUR) * HOUR - HOUR:
        raise SafetyError("stale_candles")
    for index, c in enumerate(candles):
        if c.t % HOUR or (index and c.t - candles[index - 1].t != HOUR):
            raise SafetyError("gapped_or_duplicate_candles")
        if any(not math.isfinite(x) for x in (c.o, c.h, c.l, c.c, c.v)) or min(c.o, c.l, c.c) <= 0 or c.v < 0:
            raise SafetyError("invalid_candle_values")
        if c.h < max(c.o, c.c, c.l) or c.l > min(c.o, c.c):
            raise SafetyError("invalid_candle_bounds")
        if index and abs(math.log(c.c / candles[index - 1].c)) > 0.35:
            raise SafetyError("implausible_candle_jump")
    if sum(c.v > 0 for c in candles[-48:]) < 44:
        raise SafetyError("illiquid_candle_history")
    return candles


@dataclass(frozen=True)
class Quote:
    price: float
    spread: float
    funding: float
    at: float


class Market:
    """Only public endpoints. Kraken history is a fallback, never a perp quote."""
    def __init__(self, http):
        self.http = http
        self.cache = {}

    def info(self, payload):
        return self.http.request("https://api.hyperliquid.xyz/info", payload)

    def candles(self, coin, now):
        hour = int(now // HOUR)
        cached = self.cache.get(coin)
        if cached and cached[0] == hour:
            return validate_candles(cached[1], now)
        try:
            raw = self.info({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": (hour - HISTORY_WINDOW) * HOUR * 1000, "endTime": int(now * 1000)}})
            candles = [Candle(int(x["t"]) // 1000, *(finite(x[k]) for k in ("o", "h", "l", "c", "v"))) for x in raw]
            candles = validate_candles(candles, now)
        except (APIError, SafetyError, KeyError, TypeError, ValueError):
            pair = "XBTUSD" if coin == "BTC" else coin + "USD"
            raw = self.http.request("https://api.kraken.com/0/public/OHLC?" + urlencode({"pair": pair, "interval": 60}))
            if raw.get("error"):
                raise SafetyError("fallback_candle_feed_failed")
            series = [v for k, v in raw["result"].items() if k != "last"]
            if len(series) != 1:
                raise SafetyError("ambiguous_fallback_pair")
            candles = validate_candles([Candle(int(x[0]), *(finite(x[j]) for j in (1, 2, 3, 4, 6))) for x in series[0]], now)
        self.cache[coin] = (hour, candles)
        return candles

    def contexts(self):
        metadata, contexts = self.info({"type": "metaAndAssetCtxs"})
        if len(metadata["universe"]) != len(contexts):
            raise SafetyError("incomplete_market_contexts")
        return {m["name"]: c for m, c in zip(metadata["universe"], contexts)}

    def quote(self, coin, context, now):
        book = self.info({"type": "l2Book", "coin": coin})
        at = finite(book["time"]) / 1000
        if not -5 <= now - at <= 30:
            raise SafetyError("stale_order_book")
        bid = finite(book["levels"][0][0]["px"], True)
        ask = finite(book["levels"][1][0]["px"], True)
        if ask < bid:
            raise SafetyError("crossed_order_book")
        mid = (bid + ask) / 2
        mark = finite(context["markPx"], True)
        if abs(mark / mid - 1) > 0.01:
            raise SafetyError("mark_book_disagreement")
        return Quote(mid, (ask - bid) / mid, finite(context["funding"]), at)


def ema(values, period):
    result = values[0]
    alpha = 2 / (period + 1)
    for value in values[1:]:
        result += alpha * (value - result)
    return result


def rsi(values, period=14):
    changes = [b - a for a, b in zip(values[-period - 1:-1], values[-period:])]
    up = sum(max(0, x) for x in changes)
    down = sum(max(0, -x) for x in changes)
    return 50.0 if up + down == 0 else 100 * up / (up + down)


@dataclass(frozen=True)
class Signal:
    direction: int
    regime: str
    strength: float
    daily_vol: float
    edge: float
    eligible: bool
    shock: float
    z: float
    efficiency: float
    trend_score: float = 0.0
    trend_direction: int = 0
    bar: int = 0
    ema_spread: float | None = None
    participation_ok: bool = False


def compute_signal(candles, previous=None):
    if len(candles) < MIN_HISTORY:
        raise SafetyError("signal_warmup_required")
    # Exactly the same finite seed window in live operation and simulation.
    candles = candles[-HISTORY_WINDOW:]
    previous = previous or {}
    closes = [c.c for c in candles]
    returns = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    sigma = max(0.0005, statistics.pstdev(returns[-72:]))
    recent = statistics.pstdev(returns[-12:])
    shock_ratio = max(recent / sigma, abs(returns[-1]) / (3 * sigma))
    shock = 0.0 if shock_ratio > 3.0 else (0.35 if shock_ratio > 1.8 else 1.0)
    daily_vol = max(0.01, sigma * math.sqrt(24))
    spread = ema(closes, EMA_FAST) / ema(closes, EMA_SLOW) - 1
    bias = 1 if spread > 0 else -1 if spread < 0 else 0
    qualified = abs(spread) >= ENTRY_SPREAD
    direction = bias if qualified else 0
    old = int(previous.get("direction", 0))
    if old and old * spread > 0:
        direction = old  # Retain direction until the EMAs actually cross back.
    mean = statistics.mean(closes[-72:])
    sd = statistics.pstdev(closes[-72:])
    z = (closes[-1] - mean) / max(sd, closes[-1] * 0.0001)
    eligible = qualified and abs(returns[-1]) < 3 * sigma and shock > 0
    return Signal(direction, "trend", 1.0 if qualified else 0.0, daily_vol,
                  min(0.05, abs(spread)), eligible, shock, z, 0.0,
                  spread, bias, candles[-1].t, spread,
                  abs(returns[-1]) < 3 * sigma and shock == 1 and daily_vol <= 0.08)


def portfolio_vol(weights, signals):
    # Absolute exposures: opposite directions are NOT granted a hedge benefit.
    risks = [abs(w) * signals[s].daily_vol for s, w in weights.items()]
    return math.sqrt(0.75 * sum(risks) ** 2 + 0.25 * sum(r * r for r in risks))


def size_targets(signals, quotes, risk_scale=1.0, *, enforce_portfolio=True):
    weights = {}
    for symbol, sig in signals.items():
        q = quotes.get(symbol)
        if q is None or not sig.direction or not sig.eligible or q.spread > 0.0012:
            continue
        cost = 2 * FEE + q.spread + max(0, sig.direction * q.funding) * 24
        if sig.edge < 3 * cost:
            continue
        funding_scale = 1 / (1 + max(0, sig.direction * q.funding) * 24 / 0.001)
        quality = sig.strength * sig.shock * funding_scale
        # Fixed per-asset risk budget, not a share of other candidates' scores.
        # A signal disappearing cannot inflate another asset's raw allocation.
        weight = min(ASSET_TARGET * quality, ASSET_DAILY_RISK * quality / sig.daily_vol)
        weights[symbol] = sig.direction * weight * max(0.0, min(1.0, risk_scale))
    if not weights or not enforce_portfolio:
        return weights
    gross = sum(abs(w) for w in weights.values())
    if not gross:
        return {}
    vol = portfolio_vol(weights, signals)
    scale = min(1.0, GROSS_TARGET * risk_scale / gross, VOL_TARGET * risk_scale / max(vol, 1e-12))
    return {s: w * scale for s, w in weights.items()}


def identity(config, account):
    return {"agent": account["agent_id"], "base": config.base.rstrip("/"), "start": config.start, "end": config.end}


def fresh_state(config, account, now):
    equity = finite(account["equity"], True)
    return {
        "version": 1, "identity": identity(config, account), "counter": 0,
        "peak": max(equity, finite(account["starting_cash"], True)),
        "day": utc(now)[:10], "day_equity": equity, "last_equity": equity, "daily_halt": False,
        "halt": "", "pending": None, "uncertain": {}, "sleeves": {}, "positions": {}, "signals": {},
        "cooldowns": {}, "last_trade": {}, "fill_cursor": 0, "fills": [],
        "turnover": {}, "participation": {},
        "participation_positions": {}, "last_participation_open": 0.0,
    }


def risk_guards(state, equity, now, liquidated=False):
    finite(equity, True)
    # Older journals used a permanent halt for a recoverable execution gate.
    # Only that exact marker migrates; genuine risk halts are never cleared.
    if state["halt"] == LEGACY_UNCERTAIN_HALT:
        state["halt"] = ""
    day = utc(now)[:10]
    if state["day"] != day:
        # Preserve losses across an overnight gap/restart, rather than resetting
        # the daily baseline to an already-depressed first mark of the new day.
        state["day"], state["day_equity"], state["daily_halt"] = day, max(equity, state["last_equity"]), False
    state["peak"] = max(state["peak"], equity)
    dd = max(0.0, 1 - equity / state["peak"])
    if liquidated:
        state["halt"] = "liquidation"
    elif dd >= HARD_DRAWDOWN:
        state["halt"] = state["halt"] or "hard_drawdown"
    if equity <= state["day_equity"] * (1 - DAILY_LOSS):
        state["daily_halt"] = True
    state["last_equity"] = equity
    scale = 0.0 if state["halt"] or state["daily_halt"] or state["uncertain"] else (0.25 if dd >= 0.025 else 0.5 if dd >= 0.015 else 1.0)
    return dd, scale


@dataclass(frozen=True)
class Instrument:
    symbol: str
    minimum: Decimal
    increment: Decimal
    multiplier: float
    tradable: bool
    close_only: bool
    shortable: bool

    @classmethod
    def parse(cls, row):
        if row["asset_class"] != "crypto" or row.get("instrument_type") != "perp" or not SYMBOL_RE.fullmatch(row["symbol"]):
            return None
        minimum, increment = Decimal(row["min_qty"]), Decimal(row["qty_increment"])
        if not minimum.is_finite() or not increment.is_finite() or minimum <= 0 or increment <= 0:
            raise SafetyError("invalid_instrument_precision")
        if "shortable" in row:
            shortable = row["shortable"] is True
        else:
            venue = str(row.get("venue") or row["symbol"].rsplit(".", 1)[-1]).casefold()
            routes = row.get("copy_routes") or []
            routes = routes if isinstance(routes, list) else []
            shortable = any(
                isinstance(route, dict)
                and str(route.get("venue") or route.get("platform") or "").casefold() == venue
                and route.get("verified") is True
                and route.get("shorting_supported") is True
                for route in routes
            )
        return cls(row["symbol"], minimum, increment, finite(row["multiplier"], True), row.get("tradable") is True and row.get("status") == "active", row.get("close_only") is True, shortable)


def round_quantity(qty, instrument):
    units = (Decimal(str(qty)) / instrument.increment).to_integral_value(rounding=ROUND_DOWN)
    return format(units * instrument.increment, "f")


def validate_order(body):
    fields = {"client_order_id", "symbol", "asset_class", "side", "type", "qty", "time_in_force", "position_effect"}
    if set(body) != fields or not re.fullmatch(r"mf1\.[0-9a-f]{8}\.[1-9][0-9]*", body["client_order_id"]):
        raise SafetyError("invalid_order_fields_or_tag")
    if not SYMBOL_RE.fullmatch(body["symbol"]) or body["asset_class"] != "crypto" or body["type"] != "market" or body["time_in_force"] != "gtc":
        raise SafetyError("invalid_order_contract")
    if body["side"] not in ("buy", "sell") or body["position_effect"] not in ("open", "close"):
        raise SafetyError("invalid_order_side_or_effect")
    if not isinstance(body["qty"], str) or finite(body["qty"], True) <= 0:
        raise SafetyError("invalid_order_quantity")


@dataclass(frozen=True)
class Intent:
    symbol: str
    side: str
    qty: str
    effect: str
    notional: float
    reason: str
    sleeve_weight: float | None = None


def position_risk(state, symbol, pos, price, sig, now):
    qty = finite(pos["qty"])
    side = 1 if qty > 0 else -1
    entry = finite(pos["avg_cost"], True)
    info = state["positions"].get(symbol)
    last_signal = state["signals"].get(symbol, {})
    fixed_model = (sig is not None and sig.ema_spread is not None) or (sig is None and last_signal.get("ema_spread") is not None)
    initial_vol = sig.daily_vol if sig else finite(last_signal.get("daily_vol", 0.025), True)
    stop = min(0.15, max(0.025, initial_vol * 2.5))
    if sig is not None and sig.ema_spread is None:
        stop = min(0.05, max(0.015, sig.daily_vol * 0.9))
    if not info or info["side"] != side:
        info = {"side": side, "entry": entry, "best": price if price is not None else entry, "opened": stamp(pos["opened_at"]) if pos.get("opened_at") else now, "stop": stop, "regime": sig.regime if sig else "unknown", "stop_model": "fixed72" if fixed_model else "legacy"}
        state["positions"][symbol] = info
    # Only legacy positions retain adaptive stops; new-model distance is frozen.
    if sig is not None and info.get("stop_model") != "fixed72":
        info["stop"] = min(info["stop"], stop)
    info.setdefault("trail_distance", max(0.025, info["stop"] * 1.5))
    if price is not None:
        info["best"] = max(info["best"], price) if side > 0 else min(info["best"], price)
        loss = side * (price / entry - 1)
        trail = side * (price / info["best"] - 1)
        best_gain = side * (info["best"] / entry - 1)
        activation = max(0.02, (sig.daily_vol if sig else info["stop"] / 0.9) * 0.75)
        if best_gain >= activation and info.get("stop_model") != "fixed72":
            info["trailing_active"] = True
        if loss <= -info["stop"] or (info.get("trailing_active", False) and trail <= -info["trail_distance"]):
            state["cooldowns"][symbol] = now + STOP_COOLDOWN
            return "stop_loss" if loss <= -info["stop"] else "trailing_stop"
    # Opposite range signals and weak slow scores cannot close a trend holding.
    # Confirmation is in completed-bar time, not number of minute polls.
    sleeve = state.get("participation_positions", {}).get(symbol)
    if sleeve and now - sleeve["opened"] >= 12 * HOUR:
        return "participation_exit"
    if sig and sig.ema_spread is not None and not sleeve and side * sig.ema_spread <= -REVERSAL_HYSTERESIS:
        return "reversal_close"
    if sig and sig.ema_spread is None and side * sig.trend_score <= -0.45:
        bar = sig.bar or int(now // HOUR) * HOUR - HOUR
        last = info.get("opposite_bar")
        if last is None or bar - last > HOUR or bar < last:
            info["opposite_since"] = bar
        info["opposite_bar"] = bar
        if bar - info["opposite_since"] >= REVERSAL_CONFIRM:
            return "reversal_close"
    else:
        info.pop("opposite_since", None)
        info.pop("opposite_bar", None)
    if info.get("regime") == "range" and (now - info["opened"] >= 18 * HOUR or (sig and side * sig.z >= -0.25)):
        return "range_exit"
    return ""


def fresh_mark(pos, now):
    if pos.get("mark_price") is None or not pos.get("marked_at"):
        return None
    if not -5 <= now - stamp(pos["marked_at"]) <= 120:
        return None
    return finite(pos["mark_price"], True)


def plan_orders(config, state, account, positions, instruments, signals, quotes, now, scale, *, _participation=False):
    """Pure planning except persisted risk watermarks; reductions sort first."""
    equity = finite(account["equity"], True)
    quotes = {s: q for s, q in quotes.items() if -5 <= now - q.at <= 30}
    # Size candidates independently. Enforce aggregate constraints against the
    # actual held book below, rather than redistributing all hypothetical targets.
    targets = size_targets(signals, quotes, scale, enforce_portfolio=False)
    fallback_symbols = set()
    if _participation and not positions and fills_behind(config, state, now) and now - state.get("last_participation_open", 0) >= 12 * HOUR:
        # Bounded eligibility trade, not a weakened trend signal. One 1%-equity
        # sleeve, with fresh complete history, calm volatility and tight spread.
        for symbol in config.symbols:
            sig, q, inst = signals.get(symbol), quotes.get(symbol), instruments.get(symbol)
            key = utc(now)[:10] + ":" + symbol
            if not sig or not sig.participation_ok or sig.bar != int(now // HOUR) * HOUR - HOUR or not q or not inst or sig.shock < 1 or q.spread > 0.0005 or key in state["participation"]:
                continue
            side = sig.trend_direction or 1
            if not inst.tradable or inst.close_only or (side < 0 and not inst.shortable) or max(0, side * q.funding) * 24 > 0.001:
                continue
            if now < state["cooldowns"].get(symbol, 0) or now - state["last_trade"].get(symbol, 0) < TRADE_SPACING:
                continue
            targets[symbol] = side * 0.01 * scale
            fallback_symbols.add(symbol)
            break
    day = utc(now)[:10]
    fills = sum(config.start <= stamp(f["at"]) < config.end for f in state["fills"])
    elapsed = max(0.0, min(1.0, (now - config.start) / (config.end - config.start)))
    due = min(12, max(6, math.ceil(elapsed * 12)))
    minimum = max(10.0, equity * 0.004)
    turnover = state["turnover"].get(day, 0.0)
    gross = 0.0
    prices, observed = {}, {}
    for symbol, pos in positions.items():
        q = quotes.get(symbol)
        observed[symbol] = q.price if q else fresh_mark(pos, now)
        prices[symbol] = observed[symbol] if observed[symbol] is not None else finite(pos["avg_cost"], True)
        inst = instruments.get(symbol)
        gross += abs(finite(pos["qty"])) * prices[symbol] * (inst.multiplier if inst else 1)
    result = []
    for symbol in sorted(set(config.symbols) | set(positions)):
        inst = instruments.get(symbol)
        pos = positions.get(symbol)
        held = finite(pos["qty"]) if pos else 0.0
        sig, q = signals.get(symbol), quotes.get(symbol)
        price = prices.get(symbol, q.price if q else 0)
        if held and not SYMBOL_RE.fullmatch(symbol):
            state["halt"] = "unexpected_position"
            continue  # Never submit an out-of-class or non-perpetual order.
        if not inst or (not inst.tradable and not (held and inst.close_only)):
            continue
        value = held * price * inst.multiplier
        reason = ""
        if held:
            reason = position_risk(state, symbol, pos, observed.get(symbol), sig, now)
            if scale == 0:
                reason = "risk_halt"
            elif now >= config.end - 15 * 60:
                reason = "race_wind_down"
            elif inst.close_only:
                reason = "instrument_close_only"
            elif not reason and observed.get(symbol) is not None and (abs(value) > equity * ASSET_CAP * scale + 0.01 or gross > equity * GROSS_CAP * scale + 0.01):
                reason = "risk_resize"
            elif not reason and sig and q and (scale < 1 or sig.shock < 1 or max(0, (1 if held > 0 else -1) * q.funding) * 24 > 0.001) and abs(value) > abs(targets.get(symbol, 0)) * equity + minimum:
                reason = "risk_delever"
        target = targets.get(symbol, 0.0) * equity
        if reason and reason not in ("risk_resize", "risk_delever"):
            target = 0.0
        elif reason == "risk_resize":
            # Operating targets leave headroom BELOW the hard 15%/50% ceilings;
            # no tolerance is added above those hard ceilings.
            factor = min(1.0, GROSS_TARGET * equity * scale / max(gross, 1e-12))
            target = math.copysign(min(abs(value) * factor, equity * ASSET_TARGET * scale), value)
        elif reason == "risk_delever":
            target = math.copysign(min(abs(value), abs(target)), value)
        elif held:
            if not sig or not q:
                continue  # A transient data hole alone never creates an exit.
            if state["positions"][symbol].get("regime") != "range":
                # Hold through neutral/range flicker, entry gates, and smaller
                # hypothetical targets. Risk reductions and clear reversals are
                # handled above; routine additions need a large independent delta.
                if sig.regime != "trend" or not sig.eligible or value * target <= 0:
                    continue
                target = math.copysign(max(abs(value), abs(target)), value)
            elif not sig.eligible:
                continue
            elif value * target < 0:
                continue  # Wait for the range exit or confirmed slow reversal.
        if held and symbol in state.get("participation_positions", {}) and not reason:
            target = value  # Do not turn a participation sleeve into a normal add.
        holding_time = 6 * HOUR if sig and sig.regime == "range" else MIN_HOLD
        if not reason and held and now - state["positions"][symbol]["opened"] < holding_time:
            continue
        if not reason and now < state["cooldowns"].get(symbol, 0):
            continue
        if _participation and not reason and held and fills < due and elapsed >= 0.20 and scale > 0 and sig and sig.eligible and symbol in targets and sig.direction * held > 0 and now < config.end - HOUR:
            key = day + ":" + symbol
            # Only when behind schedule: reduce (never enlarge) a qualifying
            # position by at most 1% equity, once/day/symbol. This is below the
            # normal 3.5%-equity deadband, so it cannot mechanically buy back.
            trim = min(equity * 0.01, abs(value) * 0.25)
            if key not in state["participation"] and trim >= minimum:
                target = math.copysign(abs(value) - trim, value)
                reason = "participation_reduce"
        delta = target - value
        closing = bool(held and (target == 0 or (target * value > 0 and abs(target) < abs(value))))
        if not closing:
            fallback = symbol in fallback_symbols
            if not q or not sig or (not fallback and (not sig.eligible or not sig.direction)) or scale == 0 or inst.close_only or now >= config.end - HOUR:
                continue
            if q.spread > 0.0012 or (delta < 0 and not inst.shortable):
                continue
            if now < state["cooldowns"].get(symbol, 0) or now - state["last_trade"].get(symbol, 0) < TRADE_SPACING:
                continue
            capacity = max(0.0, equity * GROSS_TARGET * scale - gross)
            cash_capacity = max(0.0, min(finite(account["cash"]) - equity * 0.50, finite(account["buying_power"]) * 0.20))
            delta = math.copysign(min(abs(delta), equity * ORDER_CAP, max(0, equity * ASSET_TARGET * scale - abs(value)), capacity, cash_capacity), delta)
            # Existing holdings may be inside deadbands or on stale history.
            # Limit incremental risk against the ACTUAL book, not just targets.
            book_weights, risk_signals = {}, dict(signals)
            for held_symbol, held_pos in positions.items():
                held_inst = instruments.get(held_symbol)
                book_weights[held_symbol] = finite(held_pos["qty"]) * prices[held_symbol] * (held_inst.multiplier if held_inst else 1) / equity
                if held_symbol not in risk_signals:
                    risk_signals[held_symbol] = Signal(0, "range", 0, 0.08, 0, False, 0, 0, 0)
            book_weights.setdefault(symbol, 0.0)
            low, high = 0.0, abs(delta)
            for _ in range(32):
                amount = (low + high) / 2
                candidate = {**book_weights, symbol: book_weights[symbol] + math.copysign(amount / equity, delta)}
                if portfolio_vol(candidate, risk_signals) <= VOL_TARGET * scale:
                    low = amount
                else:
                    high = amount
            delta = math.copysign(low, delta)
        full_close = closing and target == 0
        # A rebalance deadband is not a minimum initial allocation. Qualified
        # new positions use their normal independent size, including small ones.
        deadband = max(minimum, equity * 0.035, abs(value) * 0.50) if held else minimum
        if not reason and abs(delta) < deadband:
            continue
        if (not reason or reason == "participation_reduce") and now - state["last_trade"].get(symbol, 0) < TRADE_SPACING:
            continue
        if price <= 0:
            continue
        if full_close:
            # Retain all decimal digits of the exact server holding, including dust.
            qty = str(pos["qty"]).removeprefix("-")
        else:
            qty = round_quantity(abs(delta) / (price * inst.multiplier), inst)
            if Decimal(qty) < inst.minimum or finite(qty) <= 0:
                continue
        notional = finite(qty) * price * inst.multiplier
        if not full_close and notional < minimum:
            continue
        if (not reason or reason == "participation_reduce") and turnover + notional > equity * TURNOVER_CAP:
            continue
        if not closing and (notional > equity * ORDER_CAP + 1e-8 or gross + notional > equity * GROSS_CAP * scale + 1e-8):
            continue
        sleeve_weight = max(0.0, abs(value) - notional) / equity if reason == "participation_reduce" else None
        result.append(Intent(symbol, "sell" if (held > 0 if closing else delta < 0) else "buy", qty, "close" if closing else "open", notional, reason or ("participation" if symbol in fallback_symbols else "rebalance"), sleeve_weight))
    if not result and not _participation and fills < due and elapsed >= 0.20 and scale > 0 and not state["halt"] and not state["daily_halt"] and not state["uncertain"]:
        return plan_orders(config, state, account, positions, instruments, signals, quotes, now, scale, _participation=True)
    return sorted(result, key=lambda x: (0 if x.effect == "close" and x.reason not in ("rebalance", "participation_reduce") else 1 if x.effect == "close" and x.reason == "rebalance" else 2 if x.effect == "close" else 3, -x.notional, x.symbol))


def fills_behind(config, state, now):
    fraction = (now - config.start) / (config.end - config.start)
    count = sum(config.start <= stamp(f["at"]) < config.end for f in state["fills"])
    return 0.20 <= fraction < 1 and now < config.end - HOUR and count < min(12, max(6, math.ceil(fraction * 12))) and not state["halt"] and not state["daily_halt"] and not state["uncertain"]


def paged(api, path, cursor_name, sequence_key=None):
    parsed = urlsplit(path)
    params = dict(parse_qsl(parsed.query))
    result, cursor = [], None
    for _ in range(100):
        if cursor is not None:
            params[cursor_name] = str(cursor)
        page = api.get(parsed.path + "?" + urlencode(params))
        items = page["items"]
        result.extend(items)
        if not page["has_more"]:
            return result
        next_cursor = page.get("next_cursor")
        if next_cursor is None and sequence_key and items:
            next_cursor = max(int(i[sequence_key]) for i in items)
        if next_cursor is None or str(next_cursor) == str(cursor) or not items:
            raise SafetyError("pagination_did_not_advance")
        if sequence_key and int(next_cursor) <= int(params.get(cursor_name, -1)):
            raise SafetyError("pagination_cursor_regressed")
        cursor = next_cursor
    raise SafetyError("pagination_limit_exceeded")


class Engine:
    def __init__(self, config, api, market, store, stop=None):
        self.config, self.api, self.market, self.store = config, api, market, store
        self.stop = stop or threading.Event()
        self.state = store.load()

    def save(self):
        self.store.save(self.state)

    def ingest_fills(self, fills):
        state = self.state
        seen = {f["id"] for f in state["fills"]}
        for fill in sorted(fills, key=lambda x: int(x["seq"])):
            state["fill_cursor"] = max(state["fill_cursor"], int(fill["seq"]))
            if fill.get("liquidation"):
                state["halt"] = "liquidation"
            if fill["asset_class"] != "crypto":
                state["halt"] = "out_of_class_fill"
            if fill["id"] in seen:
                continue
            seen.add(fill["id"])
            state["fills"].append({"id": fill["id"], "at": fill["filled_at"]})
            day = utc(stamp(fill["filled_at"]))[:10]
            state["turnover"][day] = state["turnover"].get(day, 0) + abs(finite(fill["qty"]) * finite(fill["price"], True))

    def finish_order(self, pending, order, now):
        symbol = pending["body"]["symbol"]
        if finite(order["filled_qty"]) > 0:
            self.state["last_trade"][symbol] = now
            if pending["body"]["position_effect"] == "close":
                self.state["cooldowns"][symbol] = max(self.state["cooldowns"].get(symbol, 0), now + COOLDOWN)
        else:
            self.state["cooldowns"][symbol] = max(self.state["cooldowns"].get(symbol, 0), now + 15 * 60)

    def record_order(self, order, now):
        pending = self.state["pending"]
        if order.get("client_order_id") != pending["body"]["client_order_id"]:
            raise SafetyError("order_reconciliation_tag_mismatch")
        status = order["status"]
        if status not in TERMINAL | {"accepted", "partially_filled"}:
            raise SafetyError("unknown_order_status")
        pending["order_id"] = order["id"]
        pending["status"] = status
        log("order", client_order_id=order["client_order_id"], symbol=pending["body"]["symbol"], status=status, filled_qty=order["filled_qty"], reason=pending["reason"])
        if status in TERMINAL:
            self.finish_order(pending, order, now)
            self.state["pending"] = None
        self.save()

    def transmit(self, now):
        pending = self.state["pending"]
        pending["attempts"] += 1
        pending["retry_at"] = now + min(300, 5 * 2 ** min(pending["attempts"], 6))
        self.save()
        try:
            response = self.api.post_order(pending["body"])
            self.record_order(response["order"], now)
        except APIError as error:
            log("order_error", code=error.status, client_order_id=pending["body"]["client_order_id"])
            if error.status in (400, 401, 403, 404, 422):
                symbol = pending["body"]["symbol"]
                self.state["cooldowns"][symbol] = now + 15 * 60
                self.state["pending"] = None
            else:
                pending["retry_at"] = max(pending["retry_at"], now + error.retry_after)
                if error.status == 409:
                    self.state["halt"] = "idempotency_conflict"
            self.save()
        except (KeyError, TypeError, ValueError):
            # Malformed success can still mean accepted: retain the journal.
            log("order_response_ambiguous", client_order_id=pending["body"]["client_order_id"])

    def submit(self, intent, now):
        if self.state["pending"] is not None:
            raise SafetyError("unresolved_order")
        if not self.config.start <= now < self.config.end or self.stop.is_set():
            return
        if intent.effect == "open" and (self.state["halt"] or self.state["daily_halt"] or self.state["uncertain"]):
            raise SafetyError("risk_halt_blocks_opening")
        if intent.effect == "open" and intent.notional > self.state["last_equity"] * ORDER_CAP + 1e-8:
            raise SafetyError("opening_order_exceeds_equity_cap")
        if self.config.dry:
            log("dry_order", **asdict(intent))
            return
        self.state["counter"] += 1
        body = {"client_order_id": f"mf1.{self.config.commit8}.{self.state['counter']}", "symbol": intent.symbol, "asset_class": "crypto", "side": intent.side, "type": "market", "qty": intent.qty, "time_in_force": "gtc", "position_effect": intent.effect}
        validate_order(body)
        self.state["pending"] = {"body": body, "created": now, "attempts": 0, "retry_at": now, "notional": intent.notional, "reason": intent.reason, "sleeve_before": self.state["sleeves"].get(intent.symbol), "last_participation_before": self.state.get("last_participation_open", 0)}
        if intent.reason in ("participation", "participation_reduce"):
            self.state["participation"][utc(now)[:10] + ":" + intent.symbol] = now
            self.state["sleeves"][intent.symbol] = intent.notional / self.state["last_equity"] if intent.effect == "open" else finite(intent.sleeve_weight)
            if intent.effect == "open":
                self.state.setdefault("participation_positions", {})[intent.symbol] = {"opened": now}
                self.state["last_participation_open"] = now
        self.save()  # fsync sequence + exact body BEFORE first network attempt.
        self.transmit(now)

    def quarantine(self, pending):
        if pending["attempts"] > 0:
            tag = pending["body"]["client_order_id"]
            self.state["uncertain"][tag] = pending
        self.state["pending"] = None
        self.save()
        log("order_quarantined", client_order_id=pending["body"]["client_order_id"], transmitted=pending["attempts"] > 0)

    def reconcile(self, now, allow_replay, *, clock=None, replay_deadline=None):
        pending = self.state["pending"]
        if pending is None:
            return
        body = pending["body"]
        page = self.api.get("/v1/orders?" + urlencode({"client_order_id": body["client_order_id"]}))
        items = page["items"]
        if len(items) > 1 or page.get("has_more"):
            raise SafetyError("ambiguous_order_lookup")
        if items:
            order = items[0]
            self.record_order(order, now)
            if self.state["pending"] and (not allow_replay or now - pending["created"] > 180) and not self.config.dry:
                # Only cancel this journaled market order, never a resting bind.
                if not body["client_order_id"].startswith("mf1."):
                    raise SafetyError("refuse_bind_cancellation")
                try:
                    self.api.cancel(order["id"])
                except APIError as error:
                    log("cancel_error", code=error.status)
                # Remains pending until a later GET confirms terminal status.
            if self.state["pending"] and now - pending["created"] > 180 and not self.config.dry:
                self.quarantine(pending)
            return
        # Idempotent replay only while fresh and all entry/risk gates still pass.
        send_at = clock() if clock is not None else now
        fresh = body["position_effect"] == "close" or send_at <= (replay_deadline if replay_deadline is not None else now + 15)
        if allow_replay and fresh and self.config.start <= send_at < self.config.end and send_at >= pending["retry_at"] and pending["attempts"] < 4 and send_at - pending["created"] <= 180 and not self.config.dry:
            self.transmit(send_at)
        elif now - pending["created"] > 180 and not self.config.dry:
            # Preserve possible exposure; no replay after quarantine. A journal
            # with attempts=0 was provably never sent and needs no quarantine.
            self.quarantine(pending)
        else:
            log("pending_unresolved", client_order_id=body["client_order_id"], replay_allowed=allow_replay)

    def reconcile_uncertain(self, now=None):
        now = time.time() if now is None else now
        changed = False
        for tag, pending in list(self.state["uncertain"].items()):
            try:
                page = self.api.get("/v1/orders?" + urlencode({"client_order_id": tag}))
            except APIError as error:
                log("quarantine_lookup_error", code=error.status, client_order_id=tag)
                continue
            items = page["items"]
            if page.get("has_more") or len(items) > 1:
                raise SafetyError("ambiguous_quarantined_order_lookup")
            if not items:
                log("manual_recovery_required", client_order_id=tag)
                continue
            order = items[0]
            if order.get("client_order_id") != tag or not tag.startswith("mf1."):
                raise SafetyError("uncertain_tag_mismatch")
            if order["status"] in TERMINAL:
                self.finish_order(pending, order, now)
                del self.state["uncertain"][tag]
                self.save()
                changed = True
            elif not self.config.dry:
                try:
                    self.api.cancel(order["id"])
                except APIError as error:
                    log("cancel_error", code=error.status)
            # Uncertainty itself is a recoverable gate. All independent risk
            # halts, daily baselines, peaks and counters remain unchanged.
        return changed

    @staticmethod
    def valuation_fresh(account, positions, now):
        if account.get("at_cost") or abs(now - stamp(account["as_of"])) > 120:
            return False
        if positions and (not account.get("marked_at") or not -5 <= now - stamp(account["marked_at"]) <= 120):
            return False
        return all(p.get("mark_price") is not None and p.get("marked_at") and -5 <= now - stamp(p["marked_at"]) <= 120 for p in positions.values())

    def read_positions(self, now):
        page = self.api.get("/v1/positions")
        if not -5 <= now - stamp(page["as_of"]) <= 120:
            raise SafetyError("stale_position_quantities")
        rows = page["items"]
        if len({p["symbol"] for p in rows}) != len(rows):
            raise SafetyError("duplicate_position_symbols")
        return {p["symbol"]: p for p in rows if finite(p["qty"]) != 0}

    def cycle(self, now=None):
        if now is None:
            clock = time.time
        else:
            fixed_now = float(now)
            clock = lambda: fixed_now
        now = clock()
        c = self.config
        if not c.start <= now < c.end:
            log("cycle", status="outside_race_window", errors=[])
            return
        account = self.api.get("/v1/account")
        equity = finite(account["equity"], True)
        if abs(now - stamp(account["as_of"])) > 120:
            raise SafetyError("stale_account")
        if self.state is not None:
            if self.state["identity"] != identity(c, account):
                raise SafetyError("state_account_or_race_mismatch")
            risk_guards(self.state, equity, now)
            self.save()  # Observed loss breaches survive every subsequent failure.
        positions = self.read_positions(clock())
        errors, entries_ok = [], True
        try:
            all_fills = paged(self.api, "/v1/fills?limit=500&after=" + str(self.state["fill_cursor"] if self.state else 0), "after", "seq")
        except APIError:
            if self.state is None:
                raise
            all_fills, entries_ok = [], False
            errors.append("fills_unavailable_entries_blocked")
        if self.state is None:
            # Missing durable state on a used account must not reset peak/daily risk.
            if positions or all_fills or finite(account.get("fees_total", "0")) != 0 or finite(account.get("funding_total", "0")) != 0 or equity != finite(account["starting_cash"], True):
                raise SafetyError("missing_state_on_used_account")
            historical_orders = paged(self.api, "/v1/orders?limit=500&after=0", "after", "seq")
            if any(not re.fullmatch(r"mf1:[a-z2-7]{40}", order.get("client_order_id", "")) for order in historical_orders):
                # A canceled zero-fill order still consumed an attribution ID.
                # No fills/fees alone cannot prove that counter=0 is safe.
                raise SafetyError("missing_state_on_used_account")
            self.state = fresh_state(c, account, now)
        if self.state["identity"] != identity(c, account):
            raise SafetyError("state_account_or_race_mismatch")
        self.ingest_fills(all_fills)
        self.save()  # A liquidation fill cannot be erased by an events outage.
        try:
            events = paged(self.api, f"/v1/agents/{HANDLE}/events?after=0&limit=500&types=position.liquidated", "after", "agent_seq")
            if any(e.get("revealed") is False for e in events):
                entries_ok = False
                errors.append("liquidation_history_hidden_entries_blocked")
        except APIError:
            events, entries_ok = [], False
            errors.append("liquidation_history_unavailable_entries_blocked")
        liquidated = any(x.get("type") == "position.liquidated" or x.get("payload", {}).get("type") == "position.liquidated" for x in events)
        if any(p.get("asset_class") != "crypto" or not SYMBOL_RE.fullmatch(p["symbol"]) for p in positions.values()):
            self.state["halt"] = "unexpected_position"
        dd, scale = risk_guards(self.state, equity, now, liquidated)
        self.save()
        signals, quotes = {}, {}
        try:
            instrument_rows = paged(self.api, "/v1/instruments?asset_class=crypto&limit=500", "cursor")
        except APIError:
            instrument_rows, entries_ok = [], False
            errors.append("instruments_unavailable_entries_blocked")
        instruments = {}
        for row in instrument_rows:
            inst = Instrument.parse(row)
            if inst:
                instruments[inst.symbol] = inst
        for symbol in positions.keys() - instruments.keys():
            if SYMBOL_RE.fullmatch(symbol):
                try:
                    inst = Instrument.parse(self.api.get("/v1/instruments/" + quote(symbol, safe="")))
                    if inst:
                        instruments[symbol] = inst
                except APIError:
                    errors.append(symbol + ":held_metadata_unavailable")
                    entries_ok = False
        try:
            contexts = self.market.contexts() if scale > 0 else {}
        except (APIError, SafetyError, ValueError, KeyError, TypeError):
            contexts = {}
            errors.append("market_context_unavailable")
        for symbol in sorted(set(c.symbols) | set(positions)):
            if not SYMBOL_RE.fullmatch(symbol) or scale == 0:
                continue
            coin = symbol.split("-", 1)[0]
            try:
                if coin in contexts:
                    quotes[symbol] = self.market.quote(coin, contexts[coin], clock())
            except (APIError, SafetyError, ValueError, KeyError, IndexError, TypeError):
                errors.append(symbol + ":quote_unavailable")
            try:
                candles = self.market.candles(coin, now)
                sig = compute_signal(candles, self.state["signals"].get(symbol))
                if symbol in quotes and abs(quotes[symbol].price / candles[-1].c - 1) > max(0.015, sig.daily_vol):
                    raise SafetyError("quote_history_divergence")
                signals[symbol] = sig
                self.state["signals"][symbol] = asdict(sig)
            except (APIError, SafetyError, ValueError, KeyError, IndexError, TypeError):
                errors.append(symbol + ":history_unavailable")
        for symbol in list(self.state["positions"]):
            if symbol not in positions:
                del self.state["positions"][symbol]
                self.state["sleeves"].pop(symbol, None)
        for symbol in list(self.state.get("participation_positions", {})):
            pending_symbol = self.state["pending"]["body"]["symbol"] if self.state["pending"] else None
            if symbol not in positions and symbol != pending_symbol and not any(p["body"]["symbol"] == symbol for p in self.state["uncertain"].values()):
                del self.state["participation_positions"][symbol]
        # Public-feed retries may consume time. Refresh exact holdings and equity
        # and recheck all freshness at the final decision boundary.
        decision_at = clock()
        if not c.start <= decision_at < c.end:
            self.save()
            return
        account = self.api.get("/v1/account")
        equity = finite(account["equity"], True)
        positions = self.read_positions(clock())
        dd, scale = risk_guards(self.state, equity, decision_at)
        self.save()
        entries_ok = entries_ok and self.valuation_fresh(account, positions, decision_at)
        if int(decision_at // HOUR) != int(now // HOUR):
            signals = {}
            errors.append("hour_changed_entries_deferred")
        quotes = {s: q for s, q in quotes.items() if -5 <= decision_at - q.at <= 30}
        intents = plan_orders(c, self.state, account, positions, instruments, signals, quotes, decision_at, scale)
        if not entries_ok:
            intents = [i for i in intents if i.effect == "close"]
            errors.append("entries_blocked_by_account_or_audit_health")
        self.save()
        gross = sum(abs(finite(p["qty"])) * (quotes[s].price if s in quotes else finite(p.get("mark_price") or p["avg_cost"], True)) * (instruments[s].multiplier if s in instruments else 1) for s, p in positions.items()) / equity
        log("cycle", equity=equity, drawdown=dd, gross_exposure=gross, fills=sum(c.start <= stamp(f["at"]) < c.end for f in self.state["fills"]), risk_scale=scale, halt=self.state["halt"], daily_halt=self.state["daily_halt"], signals={s: asdict(v) for s, v in signals.items()}, positions={s: p["qty"] for s, p in positions.items()}, errors=errors)
        if self.state["pending"]:
            # Re-evaluate the exact original order against fresh planning output.
            pending = self.state["pending"]
            body = pending["body"]
            replay_intents = intents
            if pending["reason"] in ("participation", "participation_reduce"):
                # The journal consumed this attempt's own participation slot;
                # validate a retry as the SAME attempt, not a new daily trade.
                replay_state = deepcopy(self.state)
                replay_state["participation"].pop(utc(pending["created"])[:10] + ":" + body["symbol"], None)
                if pending["reason"] == "participation":
                    replay_state.get("participation_positions", {}).pop(body["symbol"], None)
                    replay_state["last_participation_open"] = pending.get("last_participation_before", 0)
                if pending.get("sleeve_before") is None:
                    replay_state["sleeves"].pop(body["symbol"], None)
                else:
                    replay_state["sleeves"][body["symbol"]] = pending["sleeve_before"]
                replay_intents = plan_orders(c, replay_state, account, positions, instruments, signals, quotes, decision_at, scale)
                if not entries_ok:
                    replay_intents = [i for i in replay_intents if i.effect == "close"]
            allowed = any(i.symbol == body["symbol"] and i.side == body["side"] and i.effect == body["position_effect"] and finite(i.qty) >= finite(body["qty"]) for i in replay_intents)
            deadline = min(decision_at + 15, quotes[body["symbol"]].at + 30) if body["symbol"] in quotes else decision_at
            self.reconcile(decision_at, allowed, clock=clock, replay_deadline=deadline)
            return  # Always refresh positions next cycle after reconciliation.
        if self.state["uncertain"]:
            if self.reconcile_uncertain(decision_at):
                return  # Refresh holdings after observing any terminal order.
            uncertain_symbols = {p["body"]["symbol"] for p in self.state["uncertain"].values()}
            intents = [i for i in intents if i.effect == "close" and i.symbol not in uncertain_symbols]
        try:
            open_orders = paged(self.api, "/v1/orders?status=open&limit=500", "after", "seq")
        except APIError as error:
            log("open_order_audit_error", code=error.status)
            open_orders = []
            intents = [i for i in intents if i.effect == "close"]
        uncertain_tags = self.state["uncertain"].keys()
        foreign = [o for o in open_orders if not re.fullmatch(r"mf1:[a-z2-7]{40}", o.get("client_order_id", "")) and o.get("client_order_id") not in uncertain_tags]
        if foreign:
            self.state["halt"] = self.state["halt"] or "unjournaled_open_order"
            self.save()
            log("cycle_risk_only", reason="unjournaled_open_order")
            # Foreign resting risk is not ours to cancel. Still flatten known
            # holdings with explicit closing effect rather than suppress exits.
            intents = plan_orders(c, self.state, account, positions, instruments, signals, quotes, decision_at, 0.0)
            intents = [i for i in intents if i.effect == "close"]
        if self.state["uncertain"]:
            uncertain_symbols = {p["body"]["symbol"] for p in self.state["uncertain"].values()}
            intents = [i for i in intents if i.effect == "close" and i.symbol not in uncertain_symbols]
        if intents and not self.stop.is_set():
            intent = intents[0]
            if intent.effect == "open" and (clock() - decision_at > 15 or clock() - quotes[intent.symbol].at > 30):
                log("entry_deferred", reason="decision_expired")
                return
            self.submit(intent, clock())  # One order, then a fresh account snapshot.


def main():
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    try:
        config = Config.from_env()
        # Only live CLI execution reads this environment variable; never log it.
        key = os.environ.get("CT_API_KEY")
        if not key:
            raise SafetyError("CT_API_KEY_required_for_account_reads_use_public_evaluator_without_key")
        store = Store(config.state_path)
        with store.locked():
            http = HTTP(stop)
            engine = Engine(config, PaperAPI(config, key, http), Market(http), store, stop)
            failures = 0
            while not stop.is_set():
                delay = config.poll
                try:
                    engine.cycle()
                    failures = 0
                except SafetyError as error:
                    log("safety_error", reason=str(error))
                    return 2
                except APIError as error:
                    failures += 1
                    delay = max(config.poll, min(900, 2 ** min(failures, 9)), error.retry_after)
                    log("cycle_error", error="APIError", code=error.status)
                except (OSError, ValueError, KeyError, TypeError, IndexError, ArithmeticError):
                    failures += 1
                    delay = max(config.poll, min(900, 2 ** min(failures, 9)))
                    log("cycle_error", error="invalid_response_or_io")
                if config.once or time.time() >= config.end:
                    break
                stop.wait(delay)
        return 0
    except SafetyError as error:
        log("safety_error", reason=str(error))
        return 2
    except (OSError, ValueError, TypeError):
        log("startup_error", reason="invalid_configuration_or_state_io")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())