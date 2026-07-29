"""
Backtest — Volume Spike & Momentum Strategy на исторических данных Bybit.

Логика:
  - TOP-50 USDT пар по объёму
  - Вход: 15m свеча с ростом >= +2.5% + объём >= SMA(20) * 2.5 + BTC 1h > EMA(50)
  - Маржа $15, x1 плечо, макс 3 позиции
  - TP: +3.0% | SL: -1.5% | Breakeven при +2.0%
  - Timeout: 120 мин
  - Cooldown: 30 мин, Blacklist: 2ч после 2x SL подряд
  - Daily Max Drawdown: -5%

Использование:
  python backtest.py --days 90 --top 50
"""

import json
import math
import os
import sys
import time
import csv
import argparse
from datetime import datetime, timezone
from typing import Any, Optional

import requests

# -- Параметры стратегии (дефолтные, переопределяются через config) -----------

DEPOSIT = 100.0
MARGIN_PER_TRADE = 15.0
LEVERAGE = 1
NOMINAL_PER_TRADE = MARGIN_PER_TRADE * LEVERAGE
MAX_POSITIONS = 3
MIN_BALANCE = 15.0

ENTRY_IMPULSE_PCT = 2.5
ENTRY_VOLUME_MULT = 2.5
VOLUME_SMA_PERIOD = 20

TAKE_PROFIT_PCT = 3.0
STOP_LOSS_PCT = -1.5
BREAKEVEN_ACTIVATE_PCT = 2.0
BREAKEVEN_SL_PCT = 0.1

TIMEOUT_SECONDS = 7200

FEE_PERCENT = 0.055
TOTAL_FEE_PCT = FEE_PERCENT * 2 * LEVERAGE

COOLDOWN_SECONDS = 1800
BLACKLIST_SECONDS = 7200
MAX_DAILY_DRAWDOWN_PCT = 5.0

MIN_VOLUME_USD = 3_000_000
TOP_N = 50
STABLECOINS = {
    "USDC", "BUSD", "DAI", "TUSD", "FDUSD", "USDD",
    "PAX", "GUSD", "HUSD", "SUSD", "LUSD", "FRAX", "CRVUSD",
    "EUR", "GBP",
}

# -- Конфигурация по умолчанию (переопределяется в grid_search) -------------

DEFAULT_CONFIG = dict(
    leverage=LEVERAGE,
    margin_per_trade=MARGIN_PER_TRADE,
    max_positions=MAX_POSITIONS,
    min_balance=MIN_BALANCE,
    entry_volume_mult=2.0,
    volume_sma_period=VOLUME_SMA_PERIOD,
    rsi_enabled=True,
    rsi_period=14,
    tp_pct=2.0,
    sl_pct=1.5,
    breakeven_activate_pct=2.0,
    breakeven_sl_pct=0.1,
    exit_mode='fixed',
    rsi_exit_threshold=50,
    trailing_activate_pct=1.2,
    trailing_distance_pct=0.8,
    timeout_seconds=3600,
    fee_percent=FEE_PERCENT,
    cooldown_seconds=COOLDOWN_SECONDS,
    blacklist_seconds=BLACKLIST_SECONDS,
    max_daily_dd_pct=MAX_DAILY_DRAWDOWN_PCT,
    btc_filter_enabled=False,
    btc_ema_period=50,
)

KLINE_INTERVAL = "15"
KLINE_LIMIT = 1000
CACHE_DIR = "backtest_cache"
API_DELAY = 0.15

BYBIT_BASE = "https://api.bybit.com"

# -- Вспомогательные функции ------------------------------------------------


def to_float(v: Any) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def ts_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


# -- Сбор данных ------------------------------------------------------------


class BybitDataFetcher:
    """Сбор исторических 15m свечей Bybit для TOP-N монет + BTC 1h."""

    def __init__(self, top_n: int = TOP_N):
        self.top_n = top_n
        os.makedirs(CACHE_DIR, exist_ok=True)

    def get_top_coins(self) -> list[dict[str, Any]]:
        resp = requests.get(
            f"{BYBIT_BASE}/v5/market/tickers?category=spot", timeout=15
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("retCode") != 0:
            raise Exception(f"Bybit error: {data.get('retMsg')}")

        pairs = []
        for t in data["result"]["list"]:
            symbol = t["symbol"]
            if not symbol.endswith("USDT"):
                continue
            base = symbol.removesuffix("USDT")
            if base.upper() in STABLECOINS:
                continue
            vol = to_float(t.get("turnover24h", 0))
            if vol >= MIN_VOLUME_USD:
                pairs.append({"symbol": symbol, "base": base, "volume": vol})

        pairs.sort(key=lambda x: x["volume"], reverse=True)
        selected = pairs[: self.top_n]
        print(f"[DATA] TOP-{self.top_n}: {len(selected)} coins selected")
        return selected

    def fetch_klines(
        self, symbol: str, start_ts: int, end_ts: int, interval: str = "15"
    ) -> list[dict[str, Any]]:
        all_candles: list[dict[str, Any]] = []
        current_end = end_ts * 1000
        earliest_seen = end_ts + 1

        while current_end > start_ts * 1000:
            params = {
                "category": "spot",
                "symbol": symbol,
                "interval": interval,
                "limit": KLINE_LIMIT,
                "end": str(int(current_end)),
            }
            try:
                resp = requests.get(
                    f"{BYBIT_BASE}/v5/market/kline",
                    params=params,
                    timeout=15,
                )
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                print(f"  [WARN] {symbol}: ошибка {e}")
                break

            if data.get("retCode") != 0:
                print(f"  [WARN] {symbol}: API err: {data.get('retMsg')}")
                break

            candles = data["result"].get("list", [])
            if not candles:
                break

            for c in candles:
                ts_val = int(c[0]) // 1000
                if ts_val < start_ts or ts_val > end_ts or ts_val >= earliest_seen:
                    continue
                all_candles.append({
                    "t": ts_val,
                    "o": to_float(c[1]),
                    "h": to_float(c[2]),
                    "l": to_float(c[3]),
                    "c": to_float(c[4]),
                    "v": to_float(c[5]),
                })
                if ts_val < earliest_seen:
                    earliest_seen = ts_val

            oldest_in_batch = int(candles[-1][0]) // 1000
            if oldest_in_batch <= start_ts:
                break
            current_end = oldest_in_batch * 1000 - 1
            time.sleep(API_DELAY)

        all_candles.sort(key=lambda x: x["t"])
        return all_candles

    def _cache_path(self, symbol: str, start_ts: int, end_ts: int, interval: str = "15") -> str:
        return os.path.join(CACHE_DIR, f"{symbol}_{interval}_{start_ts}_{end_ts}.json")

    def _find_cached(self, symbol: str, interval: str) -> Optional[str]:
        """Find existing cache file for symbol+interval with most data (largest file)."""
        prefix = f"{symbol}_{interval}_"
        if not os.path.isdir(CACHE_DIR):
            return None
        best_path = None
        best_size = 0
        for fname in os.listdir(CACHE_DIR):
            if fname.startswith(prefix) and fname.endswith(".json"):
                fpath = os.path.join(CACHE_DIR, fname)
                fsize = os.path.getsize(fpath)
                if fsize > best_size:
                    best_size = fsize
                    best_path = fpath
        return best_path

    def get_coin_data(
        self, symbol: str, start_ts: int, end_ts: int, interval: str = "15"
    ) -> list[dict[str, Any]]:
        cache_path = self._cache_path(symbol, start_ts, end_ts, interval)
        if os.path.exists(cache_path):
            with open(cache_path, "r") as f:
                return json.load(f)
        # Fuzzy cache lookup: any existing file for this symbol+interval
        existing = self._find_cached(symbol, interval)
        if existing is not None:
            print(f"  [CACHE HIT] {os.path.basename(existing)}")
            with open(existing, "r") as f:
                return json.load(f)
        data = self.fetch_klines(symbol, start_ts, end_ts, interval)
        with open(cache_path, "w") as f:
            json.dump(data, f)
        return data

    def fetch_btc_1h(self, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        """Получить 1h свечи BTCUSDT с буфером 60ч для EMA(50)."""
        buf_start = start_ts - 60 * 3600
        cache_path = self._cache_path("BTCUSDT", buf_start, end_ts, "60")
        if os.path.exists(cache_path):
            with open(cache_path, "r") as f:
                return json.load(f)
        existing = self._find_cached("BTCUSDT", "60")
        if existing is not None:
            print(f"  [CACHE HIT] {os.path.basename(existing)}")
            with open(existing, "r") as f:
                return json.load(f)
        print(f"[DATA] BTC 1h: fetching {buf_start} -> {end_ts} ...")
        data = self.fetch_klines("BTCUSDT", buf_start, end_ts, "60")
        with open(cache_path, "w") as f:
            json.dump(data, f)
        print(f"[DATA] BTC 1h: {len(data)} candles")
        return data

    def fetch_all(
        self, start_ts: int, end_ts: int
    ) -> dict[str, list[dict[str, Any]]]:
        coins = self.get_top_coins()
        result: dict[str, list[dict[str, Any]]] = {}
        total = len(coins)

        for i, coin in enumerate(coins, 1):
            sym = coin["symbol"]
            print(f"[DATA] {i}/{total} {sym} ({coin['base']}) vol=${coin['volume']:,.0f} ...", end=" ")
            sys.stdout.flush()
            candles = self.get_coin_data(sym, start_ts, end_ts, "15")
            print(f"{len(candles)} candles")
            if len(candles) >= 96:
                result[sym] = candles
            else:
                print(f"  [SKIP] {sym}: only {len(candles)} candles, need >= 96")

        print(f"[DATA] Loaded: {len(result)} coins")
        return result


# -- Индикаторы --------------------------------------------------------------


def compute_ema(prices: list[float], period: int = 50) -> list[float]:
    """EMA от начала списка. Возвращает list длины len(prices)."""
    if len(prices) < period:
        return [float("nan")] * len(prices)
    multiplier = 2.0 / (period + 1)
    ema = sum(prices[:period]) / period
    result = [float("nan")] * period
    result.append(ema)
    for p in prices[period:]:
        ema = (p - ema) * multiplier + ema
        result.append(ema)
    return result


def compute_volume_sma(candles: list[dict], period: int = 20) -> list[Optional[float]]:
    """SMA объёма. Для i < period возвращает None, для i >= period SMA(i-20..i-1)."""
    volumes = [c["v"] for c in candles]
    result: list[Optional[float]] = [None] * period
    for i in range(period, len(candles)):
        sma = sum(volumes[i - period : i]) / period
        result.append(sma)
    return result


def compute_sma(prices: list[float], period: int = 20) -> list[Optional[float]]:
    """SMA от начала списка."""
    if len(prices) < period:
        return [None] * len(prices)
    result: list[Optional[float]] = [None] * (period - 1)
    for i in range(period - 1, len(prices)):
        result.append(sum(prices[i - period + 1 : i + 1]) / period)
    return result


def compute_bollinger_bands(candles: list[dict], period: int = 20, std_mult: float = 2.0):
    """Bollinger Bands (20, 2). Возвращает (upper, mid, lower) — каждый длины len(candles)."""
    closes = [c["c"] for c in candles]
    if len(closes) < period:
        return ([None] * len(candles), [None] * len(candles), [None] * len(candles))
    upper: list[Optional[float]] = [None] * (period - 1)
    mid: list[Optional[float]] = [None] * (period - 1)
    lower: list[Optional[float]] = [None] * (period - 1)
    for i in range(period - 1, len(closes)):
        window = closes[i - period + 1 : i + 1]
        sma = sum(window) / period
        variance = sum((x - sma) ** 2 for x in window) / period
        std = math.sqrt(variance)
        upper.append(sma + std_mult * std)
        mid.append(sma)
        lower.append(sma - std_mult * std)
    return upper, mid, lower


# -- Двигатель бэктеста ------------------------------------------------------

TRADE_CLOSE_TP = "tp"
TRADE_CLOSE_SL = "sl"
TRADE_CLOSE_TIMEOUT = "timeout"
TRADE_CLOSE_DAILY_DD = "daily_dd"
TRADE_CLOSE_BREAKEVEN = "breakeven"
TRADE_CLOSE_RSI = "rsi_exit"


class BacktestEngine:
    """
    Симуляция Volume Spike & Momentum стратегии.
    Конфигурация через dict, переопределяющий DEFAULT_CONFIG.
    """

    def __init__(self, coins_data, btc_1h_candles, config=None, silent=False):
        self.silent = silent
        self.cfg = dict(DEFAULT_CONFIG)
        if config:
            self.cfg.update(config)

        self.data = coins_data
        self.btc_1h = btc_1h_candles
        self.cash = DEPOSIT
        self.positions = []
        self.trades = []
        self.cooldowns = {}
        self.blacklist = {}
        self.consecutive_sl = {}
        self.daily_dd_until = 0.0
        self.position_counter = 0
        self._current_ts = 0.0

        # BTC 1h filter map
        self.btc_map: dict[int, tuple[float, float]] = {}
        if self.cfg['btc_filter_enabled']:
            self._build_btc_map()

        # Precompute indicators per coin
        self.vol_sma: dict[str, list[Optional[float]]] = {}
        self.rsi: dict[str, list[Optional[float]]] = {}
        self.bb_upper: dict[str, list[Optional[float]]] = {}
        self.bb_mid: dict[str, list[Optional[float]]] = {}
        self.bb_lower: dict[str, list[Optional[float]]] = {}
        self._precompute_indicators()

    def _build_btc_map(self):
        period = self.cfg['btc_ema_period']
        if len(self.btc_1h) < period:
            print(f"[WARN] BTC 1h data < {period}, EMA not available")
            return
        timestamps = [c["t"] for c in self.btc_1h]
        closes = [c["c"] for c in self.btc_1h]
        ema = compute_ema(closes, period)
        for i, ts in enumerate(timestamps):
            if not math.isnan(ema[i]):
                self.btc_map[int(ts)] = (closes[i], ema[i])

    def _precompute_indicators(self):
        for sym, candles in self.data.items():
            closes = [c["c"] for c in candles]
            self.vol_sma[sym] = compute_volume_sma(candles, self.cfg['volume_sma_period'])
            self.rsi[sym] = compute_rsi(closes, self.cfg['rsi_period'])
            u, m, l = compute_bollinger_bands(candles, period=20, std_mult=2.0)
            self.bb_upper[sym] = u
            self.bb_mid[sym] = m
            self.bb_lower[sym] = l

    def _get_btc_at(self, ts: float) -> Optional[tuple[float, float]]:
        if not self.cfg['btc_filter_enabled']:
            return (1e9, 0)  # pass
        key = ((int(ts) - 3600) // 3600) * 3600
        return self.btc_map.get(key)

    def _get_candle_at(self, symbol, ts):
        candles = self.data.get(symbol, [])
        lo, hi = 0, len(candles) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            ct = candles[mid]["t"]
            if ct == ts:
                return candles[mid]
            elif ct < ts:
                lo = mid + 1
            else:
                hi = mid - 1
        return None

    def _calc_daily_pnl(self, ts):
        cutoff = ts - 86400
        return sum(t["pnl"] for t in self.trades if t["exit_ts"] >= cutoff)

    def _is_daily_dd(self, ts):
        if ts < self.daily_dd_until:
            return True
        return self._calc_daily_pnl(ts) <= -self.cfg['max_daily_dd_pct']

    def _close(self, pos, price, reason, ts):
        ep = to_float(pos["entry_price"])
        amt = to_float(pos.get("remaining_amount", pos["amount"]))
        margin = to_float(pos.get("remaining_margin", pos["margin"]))
        lev = float(self.cfg['leverage'])
        direction = pos.get("direction", "long")
        if direction == "short":
            gross = amt * (ep - price)
        else:
            gross = amt * (price - ep)
        exit_fee = margin * (self.cfg['fee_percent'] / 100 * lev)
        entry_fee = to_float(pos.get("entry_fee", 0))
        total_fee = entry_fee + exit_fee
        net = gross - total_fee
        net_pct = net / margin * 100 if margin > 0 else 0.0
        self.cash += margin + net
        self.positions = [p for p in self.positions if p["id"] != pos["id"]]
        t = {
            "id": pos["id"], "symbol": pos["symbol"], "base": pos["base"],
            "entry_px": round(ep, 8), "exit_px": round(price, 8),
            "margin": margin, "leverage": lev,
            "entry_ts": int(to_float(pos["entry_ts"])), "exit_ts": int(ts),
            "pnl": round(net, 2), "pnl_pct": round(net_pct, 2),
            "fee": round(total_fee, 4), "reason": reason,
        }
        self.trades.append(t)
        return t

    def _check_position(self, pos, candle, ts, rsi_val=None):
        """Check exit: TP / SL / RSI / timeout. Учитывает direction (long/short)."""
        direction = pos.get("direction", "long")
        ep = to_float(pos["entry_price"])
        entry_ts = to_float(pos["entry_ts"])
        hi = to_float(candle["h"])
        lo = to_float(candle["l"])
        sl_pct = self.cfg['sl_pct']

        if direction == "short":
            tp_price = ep * (1.0 - self.cfg['tp_pct'] / 100.0)
            sl_price = ep * (1.0 + sl_pct / 100.0)
            tp_hit = lo <= tp_price
            sl_hit = hi >= sl_price
        else:
            tp_price = ep * (1.0 + self.cfg['tp_pct'] / 100.0)
            sl_price = ep * (1.0 - sl_pct / 100.0)
            tp_hit = hi >= tp_price
            sl_hit = lo <= sl_price

        # RSI exit mode (mean reversion confirmed)
        if self.cfg['exit_mode'] == 'rsi' and rsi_val is not None:
            threshold = self.cfg.get('rsi_exit_threshold', 50)
            if direction == "short" and rsi_val < threshold:
                return TRADE_CLOSE_RSI
            if direction == "long" and rsi_val > threshold:
                return TRADE_CLOSE_RSI

        # Fixed TP/SL
        if tp_hit:
            return TRADE_CLOSE_TP
        if sl_hit:
            return TRADE_CLOSE_SL

        # Timeout
        if ts - entry_ts >= self.cfg['timeout_seconds']:
            return TRADE_CLOSE_TIMEOUT

        return None

    def _check_trailing(self, pos, candle, ts, ep, hi, lo, entry_ts):
        peak = to_float(pos.get("peak_price", ep))
        active = bool(pos.get("trailing_active", False))
        if hi > peak:
            peak = hi
            pos["peak_price"] = peak
        activate_pct = self.cfg['trailing_activate_pct']
        if not active and activate_pct > 0:
            move_pct = (hi - ep) / ep * 100
            if move_pct >= activate_pct:
                active = True
                pos["trailing_active"] = True
        if active:
            dist = self.cfg['trailing_distance_pct']
            trail_sl = peak * (1.0 - dist / 100.0)
            if lo <= trail_sl:
                return TRADE_CLOSE_SL
        sl_price = ep * (1.0 - self.cfg['sl_pct'] / 100.0)
        if lo <= sl_price:
            return TRADE_CLOSE_SL
        if ts - entry_ts >= self.cfg['timeout_seconds']:
            return TRADE_CLOSE_TIMEOUT
        return None

    def _close_partial_first(self, pos, price, ts):
        """Close 50% at partial_first_pct, keep remaining 50%."""
        half_amt = to_float(pos["amount"]) * 0.5
        half_margin = to_float(pos["margin"]) * 0.5
        ep = to_float(pos["entry_price"])
        lev = float(self.cfg['leverage'])
        gross = half_amt * (price - ep)
        exit_fee = half_margin * (self.cfg['fee_percent'] / 100 * lev)
        entry_fee = to_float(pos.get("entry_fee", 0)) * 0.5
        total_fee = entry_fee + exit_fee
        net = gross - total_fee
        net_pct = net / half_margin * 100 if half_margin > 0 else 0.0
        self.cash += half_margin + net
        t = {
            "id": pos["id"], "symbol": pos["symbol"], "base": pos["base"],
            "entry_px": round(ep, 8), "exit_px": round(price, 8),
            "margin": half_margin, "leverage": lev,
            "entry_ts": int(to_float(pos["entry_ts"])), "exit_ts": int(ts),
            "pnl": round(net, 2), "pnl_pct": round(net_pct, 2),
            "fee": round(total_fee, 4), "reason": "partial_tp1",
        }
        self.trades.append(t)
        pos["amount"] = half_amt
        pos["margin"] = half_margin
        pos["entry_fee"] = entry_fee
        pos["partial_done"] = True
        return None  # position stays open

    def run(self):
        all_tss = set()
        for sym, candles in self.data.items():
            for c in candles:
                all_tss.add(c["t"])
        timeline = sorted(all_tss)
        if not self.silent:
            print(f"[BT] Timeline: {len(timeline)} candles ({ts_str(timeline[0])} -> {ts_str(timeline[-1])})")

        indices = {sym: 0 for sym in self.data}

        for step, ts in enumerate(timeline):
            if step > 0 and step % 1000 == 0:
                if not self.silent:
                    print(f"[BT] Step {step}/{len(timeline)} ({ts_str(ts)}) | cash=${self.cash:.2f} | pos={len(self.positions)} | trades={len(self.trades)}")

            self._current_ts = float(ts)

            for sym in self.data:
                candles = self.data[sym]
                idx = indices.get(sym, 0)
                while idx < len(candles) - 1 and candles[idx]["t"] < ts:
                    idx += 1
                indices[sym] = idx

            # 1. Check open positions
            to_close = []
            for pos in list(self.positions):
                candle = self._get_candle_at(pos["symbol"], ts)
                if candle is None:
                    continue
                sym = pos["symbol"]
                idx = indices.get(sym, 0)
                rsi_arr = self.rsi.get(sym, [])
                rsi_v = rsi_arr[idx] if idx < len(rsi_arr) else None
                result = self._check_position(pos, candle, ts, rsi_val=rsi_v)
                if result:
                    to_close.append((pos, result))

            for pos, reason in to_close:
                candle = self._get_candle_at(pos["symbol"], ts)
                if candle is None:
                    continue
                ep = to_float(pos["entry_price"])
                direction = pos.get("direction", "long")
                if reason == TRADE_CLOSE_SL:
                    if direction == "short":
                        exit_px = ep * (1.0 + self.cfg['sl_pct'] / 100.0)
                    else:
                        exit_px = ep * (1.0 - self.cfg['sl_pct'] / 100.0)
                elif reason == TRADE_CLOSE_TP:
                    if direction == "short":
                        exit_px = ep * (1.0 - self.cfg['tp_pct'] / 100.0)
                    else:
                        exit_px = ep * (1.0 + self.cfg['tp_pct'] / 100.0)
                else:
                    exit_px = to_float(candle["c"])

                trade = self._close(pos, exit_px, reason, ts)
                base = pos["base"]

                if reason == TRADE_CLOSE_SL:
                    prev = self.consecutive_sl.get(base, 0) + 1
                    self.consecutive_sl[base] = prev
                    if prev >= 2:
                        self.consecutive_sl[base] = 0
                        self.blacklist[base] = ts + self.cfg['blacklist_seconds']

                if reason == TRADE_CLOSE_TP:
                    self.consecutive_sl[base] = 0

                if reason != TRADE_CLOSE_TIMEOUT:
                    self.cooldowns[base] = ts + self.cfg['cooldown_seconds']

            # 2. Daily DD check
            if self._is_daily_dd(float(ts)):
                if self.daily_dd_until == 0.0:
                    self.daily_dd_until = ts + 86400
                    if not self.silent:
                        print(f"  >>> DAILY DD: stop until {ts_str(self.daily_dd_until)}")
                continue

            # 3. Limits
            if len(self.positions) >= self.cfg['max_positions']:
                continue
            if self.cash < self.cfg['min_balance'] + self.cfg['margin_per_trade']:
                continue

            # 4. BTC filter
            btc_data = self._get_btc_at(ts)
            if btc_data is None:
                continue
            btc_close, btc_ema = btc_data

            signals = []
            for sym, candles in self.data.items():
                idx = indices.get(sym, -1)
                if idx < self.cfg['volume_sma_period'] or idx >= len(candles):
                    continue

                c = candles[idx]
                base = sym.removesuffix("USDT")

                if base in self.cooldowns:
                    if ts < self.cooldowns[base]:
                        continue
                    del self.cooldowns[base]
                if base in self.blacklist:
                    if ts < self.blacklist[base]:
                        continue
                    del self.blacklist[base]
                if any(p["symbol"] == sym for p in self.positions):
                    continue

                # Volume spike
                vsma = self.vol_sma.get(sym, [None] * len(candles))
                vsma_val = vsma[idx] if idx < len(vsma) else None
                if vsma_val is None or vsma_val <= 0:
                    continue
                if c["v"] < vsma_val * self.cfg['entry_volume_mult']:
                    continue

                # Bollinger Bands + RSI signal
                bb_u = self.bb_upper.get(sym, [])
                bb_l = self.bb_lower.get(sym, [])
                bb_u_val = bb_u[idx] if idx < len(bb_u) else None
                bb_l_val = bb_l[idx] if idx < len(bb_l) else None
                if bb_u_val is None or bb_l_val is None:
                    continue

                rsi_arr = self.rsi.get(sym, [])
                rsi_val = rsi_arr[idx] if idx < len(rsi_arr) else None
                if rsi_val is None:
                    continue

                direction = None
                if c["c"] > bb_u_val and rsi_val > 75:
                    direction = "short"
                elif c["c"] < bb_l_val and rsi_val < 25:
                    direction = "long"
                else:
                    continue

                # BTC filter
                if self.cfg['btc_filter_enabled'] and btc_close < btc_ema:
                    continue

                entry_price = c["c"]
                if entry_price <= 0:
                    continue
                signals.append((sym, idx, entry_price, direction))

            # 5. Enter positions
            margin = self.cfg['margin_per_trade']
            lev = self.cfg['leverage']
            for sym, idx, price, direction in signals:
                if len(self.positions) >= self.cfg['max_positions']:
                    break
                if self.cash < self.cfg['min_balance'] + margin:
                    break
                base = sym.removesuffix("USDT")
                self.position_counter += 1
                amount = (margin * lev) / price
                entry_fee = margin * (self.cfg['fee_percent'] / 100 * lev)
                self.cash -= margin
                pos = {
                    "id": self.position_counter,
                    "symbol": sym,
                    "base": base,
                    "amount": amount,
                    "entry_price": price,
                    "direction": direction,
                    "margin": margin,
                    "leverage": lev,
                    "entry_fee": entry_fee,
                    "entry_ts": float(ts),
                    "breakeven_active": False,
                    "trailing_active": False,
                    "peak_price": price,
                }
                self.positions.append(pos)

        if not self.silent:
            print(f"[BT] Done. Trades: {len(self.trades)}")
        return self.trades


# -- Индикаторы (доп.) ------------------------------------------------------


def compute_rsi(closes: list[float], period: int = 14) -> list[Optional[float]]:
    """RSI(14). Возвращает list длины len(closes); первые period значений None."""
    if len(closes) < period + 1:
        return [None] * len(closes)
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [d if d > 0 else 0.0 for d in deltas]
    losses = [-d if d < 0 else 0.0 for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    result: list[Optional[float]] = [None] * (period + 1)
    for i in range(period, len(closes)):
        avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        if avg_loss == 0:
            result.append(100.0)
        else:
            result.append(100.0 - 100.0 / (1.0 + avg_gain / avg_loss))
    return result


# -- Генератор отчёта --------------------------------------------------------


def generate_report(trades, initial_balance, final_balance, elapsed_days):
    total_trades = len(trades)
    if total_trades == 0:
        return {"error": "no trades"}

    total_fees = sum(t["fee"] for t in trades)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    win_count = len(wins)
    loss_count = len(losses)
    win_rate = win_count / total_trades * 100 if total_trades > 0 else 0.0

    total_pnl = sum(t["pnl"] for t in trades)
    total_pnl_pct = (final_balance / initial_balance - 1) * 100

    gross_profit = sum(t["pnl"] for t in wins) if wins else 0.0
    gross_loss = abs(sum(t["pnl"] for t in losses)) if losses else 0.0
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else float("inf")

    expected_payoff = total_pnl / total_trades if total_trades > 0 else 0.0
    avg_win = gross_profit / win_count if wins else 0.0
    avg_loss = -gross_loss / loss_count if losses else 0.0

    peak = initial_balance
    max_dd = 0.0
    balance = initial_balance
    for t in trades:
        balance += t["pnl"]
        if balance > peak:
            peak = balance
        dd = (peak - balance) / peak * 100
        if dd > max_dd:
            max_dd = dd

    reasons = {}
    for t in trades:
        r = t["reason"]
        reasons[r] = reasons.get(r, 0) + 1

    monthly = {}
    for t in trades:
        dt = datetime.fromtimestamp(t["exit_ts"], tz=timezone.utc)
        key = dt.strftime("%Y-%m")
        monthly[key] = monthly.get(key, 0.0) + t["pnl"]

    coin_pnl = {}
    for t in trades:
        base = t["base"]
        coin_pnl[base] = coin_pnl.get(base, 0.0) + t["pnl"]
    sorted_coins = sorted(coin_pnl.items(), key=lambda x: x[1], reverse=True)
    top5_profit = sorted_coins[:5]
    top5_loss = sorted_coins[-5:] if sorted_coins else []
    top5_loss.reverse()

    return {
        "period_days": elapsed_days,
        "initial_balance": initial_balance,
        "final_balance": round(final_balance, 2),
        "total_pnl": round(total_pnl, 2),
        "total_pnl_pct": round(total_pnl_pct, 2),
        "total_fees": round(total_fees, 4),
        "total_trades": total_trades,
        "wins": win_count,
        "losses": loss_count,
        "win_rate": round(win_rate, 2),
        "profit_factor": round(profit_factor, 2) if profit_factor != float("inf") else "inf",
        "expected_payoff": round(expected_payoff, 4),
        "avg_win": round(avg_win, 4),
        "avg_loss": round(avg_loss, 4),
        "max_drawdown_pct": round(max_dd, 2),
        "reasons": reasons,
        "monthly_pnl": monthly,
        "top5_profit_coins": [(c, round(p, 2)) for c, p in top5_profit],
        "top5_loss_coins": [(c, round(p, 2)) for c, p in top5_loss],
    }


def print_report(report):
    if "error" in report:
        print(f"\n  [ERROR] {report['error']}")
        return

    print(f"\n{'=' * 60}")
    print(f"  ОТЧЁТ БЭКТЕСТА — Volume Spike & Momentum Strategy")
    print(f"{'=' * 60}")
    print(f"  Период: {report['period_days']} дней")
    print(f"  Баланс: ${report['initial_balance']:.2f} -> ${report['final_balance']:.2f}")
    print(f"  Net PnL: ${report['total_pnl']:+.2f} ({report['total_pnl_pct']:+.2f}%)")
    print(f"  Комиссии: ${report['total_fees']:.4f}")
    print(f"  Сделок: {report['total_trades']} | W: {report['wins']} / L: {report['losses']} ({report['win_rate']:.1f}%)")
    print(f"  Profit Factor: {report['profit_factor']}")
    print(f"  Expected Payoff: ${report['expected_payoff']:.4f}")
    print(f"  Avg Win: ${report['avg_win']:.4f} | Avg Loss: ${report['avg_loss']:.4f}")
    print(f"  Max Drawdown: {report['max_drawdown_pct']:.2f}%")
    print(f"{'-' * 60}")
    print(f"\n  Статистика выходов:")
    for reason, count in sorted(report["reasons"].items(), key=lambda x: -x[1]):
        label = {"tp": "Take Profit", "sl": "Stop Loss", "timeout": "Timeout", "daily_dd": "Daily DD"}
        print(f"    {label.get(reason, reason):12s}: {count:3d}")
    print(f"\n  PnL по месяцам:")
    for month, pnl in sorted(report["monthly_pnl"].items()):
        print(f"    {month}: ${pnl:+.2f}")
    print(f"\n  TOP-5 прибыльных монет:")
    for coin, pnl in report["top5_profit_coins"]:
        print(f"    {coin:6s}: ${pnl:+.2f}")
    print(f"  TOP-5 убыточных монет:")
    for coin, pnl in report["top5_loss_coins"]:
        print(f"    {coin:6s}: ${pnl:+.2f}")
    print(f"{'=' * 60}")


def save_report(report, trades):
    with open("backtest_report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n[SAVE] backtest_report.json")

    if trades:
        with open("backtest_trades.csv", "w", newline="", encoding="utf-8") as f:
            fieldnames = list(trades[0].keys())
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            for t in trades:
                w.writerow(t)
        print(f"[SAVE] backtest_trades.csv ({len(trades)} trades)")


def parse_args():
    p = argparse.ArgumentParser(description="Backtest Volume Spike Strategy")
    p.add_argument("--days", type=int, default=90, help="Глубина бэктеста (дни)")
    p.add_argument("--top", type=int, default=50, help="TOP-N монет по объёму")
    p.add_argument("--start", type=str, default=None, help="Дата начала YYYY-MM-DD")
    p.add_argument("--no-cache", action="store_true", help="Не использовать кэш")
    p.add_argument("--coins", type=str, default=None, help="Список монет через запятую")
    return p.parse_args()


def main():
    args = parse_args()

    if args.no_cache:
        import shutil
        if os.path.exists(CACHE_DIR):
            shutil.rmtree(CACHE_DIR)
            print("[INIT] Кэш очищен")

    now = int(time.time())
    if args.start:
        start_dt = datetime.strptime(args.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        start_ts = int(start_dt.timestamp())
    else:
        start_ts = now - args.days * 86400
    end_ts = now - 3600

    print(f"[INIT] Период: {ts_str(start_ts)} -> {ts_str(end_ts)} ({args.days} дней)")
    print(f"[INIT] TOP-{args.top} монет, мин объём ${MIN_VOLUME_USD:,.0f}")
    print(f"[INIT] Параметры: импульс >={ENTRY_IMPULSE_PCT}% | объём >={ENTRY_VOLUME_MULT}x SMA({VOLUME_SMA_PERIOD}) | BTC EMA(50)")
    print(f"[INIT] TP {TAKE_PROFIT_PCT}% | SL {STOP_LOSS_PCT}% | x{LEVERAGE} | timeout {TIMEOUT_SECONDS//60}мин")

    # Фаза 1: сбор данных
    fetcher = BybitDataFetcher(top_n=args.top)
    coins_data = fetcher.fetch_all(start_ts, end_ts)

    if not coins_data:
        print("[FAIL] Нет данных для бэктеста")
        sys.exit(1)

    # BTC 1h для фильтра
    btc_1h = fetcher.fetch_btc_1h(start_ts, end_ts)

    # Фаза 2: бэктест
    engine = BacktestEngine(coins_data, btc_1h)
    trades = engine.run()

    # Фаза 3: отчёт
    report = generate_report(trades, DEPOSIT, engine.cash, args.days)
    print_report(report)
    save_report(report, trades)

    print(f"\n[DONE] Финальный баланс: ${engine.cash:.2f}")


# ──────────────────────────────────────────────────────────────────────
# EMA Crossover Strategy — универсальный раннер (Long + Short, compounding)
# ──────────────────────────────────────────────────────────────────────

def run_ema_crossover(data: dict, cfg: dict) -> dict:
    """
    EMA(9,50) crossover strategy with compounding support.

    Параметры cfg:
      fast_ema, slow_ema, tp_pct, sl_pct, vol_mult,
      use_trailing, trail_activate_pct, trail_distance_pct,
      timeout_hours, long_only, leverage, max_positions,
      risk_per_trade (float, 0.15 = 15% баланса на сделку),
      compounding (bool) — если True, маржа = баланс * risk_per_trade,
                           если False, маржа = initial_deposit * risk_per_trade
      initial_deposit (float), min_balance (float)
      fee (float) — комиссия в долях (0.001)
      coins (list) — список символов (опционально, если data уже отфильтрована)

    Возвращает dict с результатами.
    """
    # defaults
    fast = cfg.get("fast_ema", 9)
    slow = cfg.get("slow_ema", 50)
    tp_pct = cfg.get("tp_pct", 8.0) / 100.0
    sl_pct = cfg.get("sl_pct", 5.0) / 100.0
    vm = cfg.get("vol_mult", 1.0)
    lev = cfg.get("leverage", 1)
    use_trail = cfg.get("use_trailing", False)
    trail_act = cfg.get("trail_activate_pct", 8.0) / 100.0
    trail_dist = cfg.get("trail_distance_pct", 5.0) / 100.0
    timeout = cfg.get("timeout_hours", 168) * 3600
    long_only = cfg.get("long_only", False)
    max_pos = cfg.get("max_positions", 3)
    risk_pt = cfg.get("risk_per_trade", 0.15)
    compounding = cfg.get("compounding", False)
    initial_deposit = cfg.get("initial_deposit", 100.0)
    min_bal = cfg.get("min_balance", 10.0)
    fee_rate = cfg.get("fee", 0.001)
    coins_list = cfg.get("coins", None)
    use_trend_f = cfg.get("use_trend_filter", False)  # EMA200 filter
    use_atr_stops = cfg.get("use_atr_stops", False)   # ATR-based TP/SL
    close_on_reverse = cfg.get("close_on_reverse", False)  # close on EMA reverse

    # Filter data if coins specified
    if coins_list:
        data = {sym: data[sym] for sym in coins_list if sym in data}

    # Precompute indicators
    ind = {}
    for sym, candles in data.items():
        closes = [c["c"] for c in candles]
        ind[sym] = {
            "ema_f": compute_ema(closes, fast),
            "ema_s": compute_ema(closes, slow),
            "vol_sma": compute_sma([c["v"] for c in candles], 20),
        }
        if use_trend_f:
            ind[sym]["ema_trend"] = compute_ema(closes, 200)
        if use_atr_stops:
            # ATR(14)
            atr = [None] * 14
            for i in range(14, len(candles)):
                hl = candles[i]["h"] - candles[i]["l"]
                hcp = abs(candles[i]["h"] - candles[i-1]["c"])
                lcp = abs(candles[i]["l"] - candles[i-1]["c"])
                tr = max(hl, hcp, lcp)
                if i == 14:
                    atr.append(sum(candles[j]["h"] - candles[j]["l"] for j in range(1, 15)) / 14)
                else:
                    atr.append((atr[-1] * 13 + tr) / 14)
            ind[sym]["atr"] = atr

    cash = initial_deposit
    initial_cash = initial_deposit
    trades = []
    positions = []
    cooldowns = {}
    blacklist = {}
    consec_sl = {}
    pos_counter = 0

    all_tss = sorted(set(c["t"] for ccl in data.values() for c in ccl))
    for ts in all_tss:
        if cash < min_bal:
            break

        # --- Close positions ---
        to_close = []
        for p in positions:
            sym = p["sym"]
            cn = next((c for c in data[sym] if c["t"] == ts), None)
            if cn is None:
                continue
            ep, hi, lo, dr = p["ep"], cn["h"], cn["l"], p["dir"]

            if use_trail:
                pk = p.get("peak", ep)
                act = p.get("trail_on", False)
                if dr == "long":
                    if hi > pk:
                        p["peak"] = pk = hi
                    if not act and (pk - ep) / ep >= trail_act:
                        p["trail_on"] = True; act = True
                    if act:
                        tr = pk * (1 - trail_dist)
                        if lo <= tr:
                            to_close.append((p, "trail", tr)); continue
                else:
                    if lo < pk:
                        p["peak"] = pk = lo
                    if not act and (ep - pk) / ep >= trail_act:
                        p["trail_on"] = True; act = True
                    if act:
                        tr = pk * (1 + trail_dist)
                        if hi >= tr:
                            to_close.append((p, "trail", tr)); continue

            tp_p = p.get("tp_pct", tp_pct)
            sl_p = p.get("sl_pct", sl_pct)
            if dr == "long":
                tpx = ep * (1 + tp_p)
                slx = ep * (1 - sl_p)
                if hi >= tpx:
                    to_close.append((p, "tp", tpx))
                elif lo <= slx:
                    to_close.append((p, "sl", slx))
            else:
                tpx = ep * (1 - tp_p)
                slx = ep * (1 + sl_p)
                if lo <= tpx:
                    to_close.append((p, "tp", tpx))
                elif hi >= slx:
                    to_close.append((p, "sl", slx))

            # Close on reverse EMA crossover
            if close_on_reverse and not any(p["id"] == p2["id"] for p2, _, _ in to_close):
                idx = next((i for i, c in enumerate(data[sym]) if c["t"] == ts), None)
                if idx is not None and idx > 0:
                    ii = ind[sym]
                    ef = ii["ema_f"][idx] if idx < len(ii["ema_f"]) else None
                    es = ii["ema_s"][idx] if idx < len(ii["ema_s"]) else None
                    pf = ii["ema_f"][idx - 1] if idx - 1 < len(ii["ema_f"]) else None
                    ps = ii["ema_s"][idx - 1] if idx - 1 < len(ii["ema_s"]) else None
                    if ef is not None and es is not None and pf is not None and ps is not None:
                        now_up = ef > es
                        was_up = pf > ps
                        if p["dir"] == "long" and (not now_up and was_up):
                            to_close.append((p, "cross_close", cn["c"]))
                        elif p["dir"] == "short" and (now_up and not was_up):
                            to_close.append((p, "cross_close", cn["c"]))

            if not any(p["id"] == p2["id"] for p2, _, _ in to_close):
                if ts - p["ets"] >= timeout:
                    to_close.append((p, "timeout", cn["c"]))

        for p, reason, px in to_close:
            ep = p["ep"]; amt = p["amt"]; margin = p["margin"]; base = p["base"]; sym = p["sym"]
            gross = amt * (px - ep) if p["dir"] == "long" else amt * (ep - px)
            fee = margin * fee_rate * lev * 2
            net = gross - fee
            cash += margin + net
            trades.append({
                "sym": sym, "dir": p["dir"], "reason": reason,
                "pnl": round(net, 2), "fee": round(fee, 4),
                "margin": round(margin, 2), "lev": lev,
                "entry": round(p["ep"], 2), "exit": round(px, 2),
            })
            positions = [pp for pp in positions if pp["id"] != p["id"]]
            if reason == "sl":
                cs = consec_sl.get(base, 0) + 1
                consec_sl[base] = cs
                if cs >= 2:
                    consec_sl[base] = 0
                    blacklist[base] = ts + 7200
            elif reason == "tp":
                consec_sl[base] = 0
            if reason != "timeout":
                cooldowns[base] = ts + 3600

        if len(positions) >= max_pos:
            continue

        # --- New signals ---
        # Calculate dynamic margin
        if compounding:
            margin_per = cash * risk_pt
        else:
            margin_per = initial_cash * risk_pt

        if margin_per < 1.0:
            continue

        for sym, candles in data.items():
            if len(positions) >= max_pos:
                break
            if cash < min_bal + margin_per:
                break
            base = sym.replace("USDT", "")
            if ts < cooldowns.get(base, 0) or ts < blacklist.get(base, 0):
                continue

            cn = None; idx = -1
            for i, c in enumerate(candles):
                if c["t"] == ts:
                    cn = c; idx = i; break
            if cn is None or idx < max(slow, 60):
                continue

            ii = ind[sym]
            ef = ii["ema_f"][idx] if idx < len(ii["ema_f"]) else None
            es = ii["ema_s"][idx] if idx < len(ii["ema_s"]) else None
            vs = ii["vol_sma"][idx] if idx < len(ii["vol_sma"]) else None
            if vs is None or vs <= 0:
                continue
            if cn["v"] < vs * vm:
                continue
            if ef is None or es is None:
                continue
            prev_f = ii["ema_f"][idx-1] if idx > 0 else None
            prev_s = ii["ema_s"][idx-1] if idx > 0 else None
            if prev_f is None or prev_s is None:
                continue

            now_up = ef > es
            was_up = prev_f > prev_s
            direction = None
            if now_up and not was_up:
                direction = "long"
            elif not now_up and was_up and not long_only:
                direction = "short"
            if direction is None:
                continue

            # Trend filter: EMA(200)
            if use_trend_f:
                ema_t = ind[sym].get("ema_trend")
                if ema_t and idx < len(ema_t) and ema_t[idx] is not None:
                    if direction == "long" and cn["c"] < ema_t[idx]:
                        continue
                    if direction == "short" and cn["c"] > ema_t[idx]:
                        continue

            # ATR-based TP/SL
            if use_atr_stops:
                atr_v = ind[sym].get("atr")
                if atr_v and idx < len(atr_v) and atr_v[idx] is not None and atr_v[idx] > 0:
                    tp_pct_actual = cfg.get("atr_tp_mult", 2.5) * atr_v[idx] / cn["c"]
                    sl_pct_actual = cfg.get("atr_sl_mult", 1.5) * atr_v[idx] / cn["c"]
                else:
                    tp_pct_actual = tp_pct
                    sl_pct_actual = sl_pct
            else:
                tp_pct_actual = tp_pct
                sl_pct_actual = sl_pct

            ep = cn["c"]
            if ep <= 0:
                continue
            pos_counter += 1
            amt = (margin_per * lev) / ep
            cash -= margin_per
            positions.append({
                "id": pos_counter, "sym": sym, "base": base, "dir": direction,
                "amt": amt, "ep": ep, "margin": margin_per, "lev": lev,
                "ets": ts, "peak": ep, "trail_on": False,
                "tp_pct": tp_pct_actual, "sl_pct": sl_pct_actual,
            })

    # === Force close open positions at last price ===
    if positions and all_tss:
        last_ts = all_tss[-1]
        for p in list(positions):
            sym = p["sym"]
            cn = next((c for c in data[sym] if c["t"] == last_ts), None)
            if cn:
                ep = p["ep"]; amt = p["amt"]; margin = p["margin"]; base = p["base"]
                px = cn["c"]
                gross = amt * (px - ep) if p["dir"] == "long" else amt * (ep - px)
                fee = margin * fee_rate * lev * 2
                net = gross - fee
                cash += margin + net
                trades.append({
                    "sym": sym, "dir": p["dir"], "reason": "force_close",
                    "pnl": round(net, 2), "fee": round(fee, 4),
                    "margin": round(margin, 2), "lev": lev,
                })
                positions = [pp for pp in positions if pp["id"] != p["id"]]

    # === Compute stats ===
    total_pnl = sum(t["pnl"] for t in trades)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    wr = len(wins) / len(trades) * 100 if trades else 0
    gp = sum(t["pnl"] for t in wins) or 1
    gl = abs(sum(t["pnl"] for t in losses)) or 1
    pf = gp / gl

    longs = [t for t in trades if t["dir"] == "long"]
    shorts = [t for t in trades if t["dir"] == "short"]

    peak = initial_deposit; dd = 0; run = initial_deposit
    for t in trades:
        run += t["pnl"]
        if run > peak: peak = run
        d = (peak - run) / peak * 100
        if d > dd: dd = d

    by_reason = {}
    for t in trades:
        r = t["reason"]
        by_reason[r] = by_reason.get(r, 0) + 1

    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "wr": round(wr, 1),
        "pf": round(pf, 2),
        "pnl": round(total_pnl, 2),
        "final_balance": round(cash, 2),
        "dd": round(dd, 1),
        "longs": len(longs),
        "shorts": len(shorts),
        "by_reason": by_reason,
        "compounding": compounding,
        "initial_deposit": initial_deposit,
        "trade_list": trades,  # полный список сделок для paper_bot
    }


# ──────────────────────────────────────────────────────────────────────
# Bollinger Bands + RSI
# ──────────────────────────────────────────────────────────────────────

def compute_bollinger_bands(candles, period=20, std_mult=2.0):
    closes = [c["c"] for c in candles]
    n = len(closes)
    upper = [None] * (period - 1)
    mid = [None] * (period - 1)
    lower = [None] * (period - 1)
    for i in range(period - 1, n):
        window = closes[i - period + 1: i + 1]
        sma = sum(window) / period
        variance = sum((x - sma) ** 2 for x in window) / period
        std = variance ** 0.5
        upper.append(sma + std_mult * std)
        mid.append(sma)
        lower.append(sma - std_mult * std)
    return upper, mid, lower


def compute_rsi(closes, period=14):
    n = len(closes)
    if n <= period:
        return [None] * n
    rsi = [None] * period
    deltas = [closes[i] - closes[i - 1] for i in range(1, n)]
    avg_gain = sum(d for d in deltas[:period] if d > 0) / period
    avg_loss = abs(sum(d for d in deltas[:period] if d < 0)) / period
    if avg_loss == 0:
        rsi.append(100)
    else:
        rsi.append(100 - 100 / (1 + avg_gain / avg_loss))
    for i in range(period + 1, n):
        delta = deltas[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(delta, 0)) / period
        avg_loss = (avg_loss * (period - 1) + abs(min(delta, 0))) / period
        if avg_loss == 0:
            rsi.append(100)
        else:
            rsi.append(100 - 100 / (1 + avg_gain / avg_loss))
    return rsi


def run_mean_reversion(data: dict, cfg: dict) -> dict:
    """
    Mean Reversion: BB + RSI.

    LONG:  price < BB lower AND RSI < rsi_entry_oversold (default 25)
    SHORT: price > BB upper AND RSI > rsi_entry_overbought (default 75)

    Exit mode 'rsi': close when RSI crosses rsi_exit_threshold (default 50)
    Always has TP/SL + timeout as fallback.
    """
    tp_pct = cfg.get("tp_pct", 2.0) / 100.0
    sl_pct = cfg.get("sl_pct", 1.5) / 100.0
    lev = cfg.get("leverage", 1)
    vm = cfg.get("entry_volume_mult", 2.0)
    timeout = cfg.get("timeout_seconds", 7200)
    long_only = cfg.get("long_only", False)
    max_pos = cfg.get("max_positions", 2)
    risk_pt = cfg.get("risk_per_trade", 0.20)
    compounding = cfg.get("compounding", False)
    initial_deposit = cfg.get("initial_deposit", 100.0)
    min_bal = cfg.get("min_balance", 10.0)
    fee_rate = cfg.get("fee", 0.001)
    coins_list = cfg.get("coins", None)
    bb_period = cfg.get("bb_period", 20)
    bb_std = cfg.get("bb_std", 2.0)
    rsi_period = cfg.get("rsi_period", 14)
    rsi_entry_ob = cfg.get("rsi_entry_overbought", 75)
    rsi_entry_os = cfg.get("rsi_entry_oversold", 25)
    exit_mode = cfg.get("exit_mode", "rsi")
    rsi_exit_thr = cfg.get("rsi_exit_threshold", 50)

    if coins_list:
        data = {sym: data[sym] for sym in coins_list if sym in data}

    # Precompute indicators
    ind = {}
    for sym, candles in data.items():
        closes = [c["c"] for c in candles]
        bb_u, bb_m, bb_l = compute_bollinger_bands(candles, bb_period, bb_std)
        rsi = compute_rsi(closes, rsi_period)
        vol_sma = compute_sma([c["v"] for c in candles], 20)
        ind[sym] = {"bb_u": bb_u, "bb_m": bb_m, "bb_l": bb_l, "rsi": rsi, "vol_sma": vol_sma}

    cash = initial_deposit
    initial_cash = initial_deposit
    trades = []
    positions = []
    pos_counter = 0
    all_tss = sorted(set(c["t"] for ccl in data.values() for c in ccl))

    for ts in all_tss:
        if cash < min_bal:
            break

        # --- Close positions ---
        to_close = []
        for p in positions:
            sym = p["sym"]
            cn = next((c for c in data[sym] if c["t"] == ts), None)
            if cn is None:
                continue
            ep, hi, lo = p["ep"], cn["h"], cn["l"]
            dr = p["dir"]

            # TP/SL always active
            tp_p = p.get("tp_pct", tp_pct)
            sl_p = p.get("sl_pct", sl_pct)
            closed = False
            if dr == "long":
                if hi >= ep * (1 + tp_p):
                    to_close.append((p, "tp", ep * (1 + tp_p))); closed = True
                elif lo <= ep * (1 - sl_p):
                    to_close.append((p, "sl", ep * (1 - sl_p))); closed = True
            else:
                if lo <= ep * (1 - tp_p):
                    to_close.append((p, "tp", ep * (1 - tp_p))); closed = True
                elif hi >= ep * (1 + sl_p):
                    to_close.append((p, "sl", ep * (1 + sl_p))); closed = True
            if closed:
                continue

            # RSI exit
            if exit_mode == "rsi":
                idx = next((i for i, c in enumerate(data[sym]) if c["t"] == ts), None)
                if idx is not None and idx < len(ind[sym]["rsi"]) and ind[sym]["rsi"][idx] is not None:
                    rv = ind[sym]["rsi"][idx]
                    if (dr == "short" and rv < rsi_exit_thr) or (dr == "long" and rv > rsi_exit_thr):
                        to_close.append((p, "rsi_exit", cn["c"]))
                        continue

            # Timeout
            if ts - p["ets"] >= timeout:
                to_close.append((p, "timeout", cn["c"]))

        for p, reason, px in to_close:
            ep = p["ep"]; amt = p["amt"]; margin = p["margin"]
            gross = amt * (px - ep) if p["dir"] == "long" else amt * (ep - px)
            fee = margin * (1 + lev) * fee_rate if reason in ("tp", "sl") else margin * fee_rate * lev * 2
            net = gross - fee
            cash += margin + net
            trades.append({
                "sym": p["sym"], "dir": p["dir"], "reason": reason,
                "pnl": round(net, 2), "fee": round(fee, 4), "margin": round(margin, 2),
            })
            positions = [pp for pp in positions if pp["id"] != p["id"]]

        if len(positions) >= max_pos:
            continue

        # --- New signals ---
        margin_per = cash * risk_pt if compounding else initial_cash * risk_pt
        if margin_per < 1.0:
            continue

        for sym, candles in data.items():
            if len(positions) >= max_pos:
                break
            if cash < min_bal + margin_per:
                break

            cn = None; idx = -1
            for i, c in enumerate(candles):
                if c["t"] == ts:
                    cn = c; idx = i; break
            need_bars = max(bb_period, rsi_period, 60)
            if cn is None or idx < need_bars:
                continue

            ii = ind[sym]
            bb_u = ii["bb_u"][idx]; bb_l = ii["bb_l"][idx]
            rv = ii["rsi"][idx]; vs = ii["vol_sma"][idx]
            if bb_u is None or bb_l is None or rv is None or vs is None or vs <= 0:
                continue
            if cn["v"] < vs * vm:
                continue

            direction = None
            if cn["c"] < bb_l and rv < rsi_entry_os:
                direction = "long"
            elif cn["c"] > bb_u and rv > rsi_entry_ob and not long_only:
                direction = "short"
            if direction is None:
                continue

            ep = cn["c"]
            if ep <= 0:
                continue
            pos_counter += 1
            amt = (margin_per * lev) / ep
            cash -= margin_per
            positions.append({
                "id": pos_counter, "sym": sym, "base": sym.replace("USDT", ""),
                "dir": direction, "amt": amt, "ep": ep, "margin": margin_per,
                "lev": lev, "ets": ts,
                "tp_pct": tp_pct, "sl_pct": sl_pct,
            })

    # Force close remaining
    if positions and all_tss:
        last_ts = all_tss[-1]
        for p in list(positions):
            sym = p["sym"]
            cn = next((c for c in data[sym] if c["t"] == last_ts), None)
            if cn:
                ep = p["ep"]; amt = p["amt"]; margin = p["margin"]
                gross = amt * (cn["c"] - ep) if p["dir"] == "long" else amt * (ep - cn["c"])
                fee = margin * fee_rate * lev * 2
                net = gross - fee
                cash += margin + net
                trades.append({
                    "sym": sym, "dir": p["dir"], "reason": "force_close",
                    "pnl": round(net, 2), "fee": round(fee, 4), "margin": round(margin, 2),
                })
                positions = [pp for pp in positions if pp["id"] != p["id"]]

    # Stats
    total_pnl = sum(t["pnl"] for t in trades)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    wr = len(wins) / len(trades) * 100 if trades else 0
    gp = sum(t["pnl"] for t in wins) or 1
    gl = abs(sum(t["pnl"] for t in losses)) or 1
    pf = gp / gl
    longs = [t for t in trades if t["dir"] == "long"]
    shorts = [t for t in trades if t["dir"] == "short"]

    peak = initial_deposit; dd = 0; run_c = initial_deposit
    for t in trades:
        run_c += t["pnl"]
        if run_c > peak:
            peak = run_c
        d = (peak - run_c) / peak * 100
        if d > dd:
            dd = d

    by_reason = {}
    for t in trades:
        by_reason[t["reason"]] = by_reason.get(t["reason"], 0) + 1

    return {
        "trades": len(trades), "wins": len(wins), "losses": len(losses),
        "wr": round(wr, 1), "pf": round(pf, 2), "pnl": round(total_pnl, 2),
        "final_balance": round(cash, 2), "dd": round(dd, 1),
        "longs": len(longs), "shorts": len(shorts),
        "by_reason": by_reason, "compounding": compounding,
        "initial_deposit": initial_deposit,
    }


if __name__ == "__main__":
    main()
