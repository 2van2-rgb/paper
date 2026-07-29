#!/usr/bin/env python3
"""
Live Paper Trading Bot — реальное время, никакого пересчёта истории.
Каждые 4h проверяет НОВУЮ свечу → сигнал → Telegram.

Установка: pip install requests
Настройка: settings.json (Telegram token + chat_id)
Запуск:    python bot.py (однократно) или python bot.py --daemon
"""

import json, time, os, sys, logging
from datetime import datetime, timezone
import requests

# ─────────────────────────────────────────────────────────────
# КОНФИГ
# ─────────────────────────────────────────────────────────────

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(BASE_DIR, "config.json")) as f:
    C = json.load(f)

SYMBOLS = C["coins"]
TIMEFRAME = C["timeframe"]        # "240" = 4h
TIMEFRAME_SEC = int(TIMEFRAME) * 60
FAST = C["strategy"]["fast_ema"]      # 9
SLOW = C["strategy"]["slow_ema"]      # 50
TREND = C["strategy"]["trend_filter_ema"]  # 200
TP = C["strategy"]["tp_pct"]          # 8
SL = C["strategy"]["sl_pct"]          # 5
TIMEOUT_H = C["strategy"]["timeout_hours"]  # 168
LEV = C["risk_management"]["leverage"]       # 2
MAX_POS = C["risk_management"]["max_positions"]  # 2
RISK = C["risk_management"]["risk_per_trade"]    # 0.30
COMPOUND = C["risk_management"]["compounding"]   # true
FEE = C["risk_management"]["fee"]       # 0.001

# Секреты — из переменных окружения (Railway/хостинг)
# Для локального запуска можно создать .env или settings.json
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID") or ""

# Fallback для локальной разработки (файл в .gitignore, не попадёт в репозиторий)
if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
    sf = os.path.join(BASE_DIR, "settings.json")
    if os.path.exists(sf):
        with open(sf) as f:
            S = json.load(f)
        TELEGRAM_TOKEN = TELEGRAM_TOKEN or S.get("telegram_bot_token", "")
        TELEGRAM_CHAT_ID = TELEGRAM_CHAT_ID or S.get("telegram_chat_id", "")

TELEGRAM_OK = bool(TELEGRAM_TOKEN and TELEGRAM_CHAT_ID
                   and TELEGRAM_TOKEN != "YOUR_BOT_TOKEN_HERE")

STATE_FILE = os.path.join(BASE_DIR, "paper_state.json")
LOG_FILE = os.path.join(BASE_DIR, C["vps"]["log_file"])

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("bot")

# ─────────────────────────────────────────────────────────────
# BYBIT API (только публичные эндпоинты, без ключа)
# ─────────────────────────────────────────────────────────────

BYBIT_BASE = "https://api.bybit.com"

def fetch_candles(symbol, interval, limit=1000):
    """Возвращает list свечей (OHLCV dict) для symbol."""
    url = f"{BYBIT_BASE}/v5/market/kline?category=spot&symbol={symbol}&interval={interval}&limit={limit}"
    try:
        resp = requests.get(url, timeout=20)
        if resp.status_code != 200:
            log.warning(f"HTTP {resp.status_code} {symbol}")
            return []
        data = resp.json()
        if data.get("retCode") != 0:
            log.warning(f"Bybit err {data.get('retMsg')} {symbol}")
            return []
        lst = data.get("result", {}).get("list", [])
        candles = []
        for c in lst:
            ts = int(int(c[0]) / 1000)
            candles.append({
                "ts": ts,
                "o": float(c[1]), "h": float(c[2]),
                "l": float(c[3]), "c": float(c[4]),
                "v": float(c[5]),
            })
        candles.reverse()  # Bybit: от новых к старым
        return candles
    except Exception as e:
        log.warning(f"fetch {symbol}: {e}")
        return []

def ema(data, period):
    """Простое EMA по списку цен (list of float)."""
    if not data or len(data) < period:
        return None
    k = 2 / (period + 1)
    result = data[0]
    for price in data[1:]:
        result = price * k + result * (1 - k)
    return result

def ema_series(prices, period):
    """Возвращает список EMA для всего ряда (первые period-1 значений None)."""
    if len(prices) < period:
        return [None] * len(prices)
    k = 2 / (period + 1)
    result = [None] * (period - 1)
    ema_val = sum(prices[:period]) / period
    result.append(ema_val)
    for price in prices[period:]:
        ema_val = price * k + ema_val * (1 - k)
        result.append(ema_val)
    return result

# ─────────────────────────────────────────────────────────────
# СОСТОЯНИЕ
# ─────────────────────────────────────────────────────────────

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {
        "balance": C["risk_management"]["initial_deposit"],
        "initial_balance": C["risk_management"]["initial_deposit"],
        "open_positions": {},
        "last_candle_ts": 0,
        "total_trades": 0,
    }

def save_state(st):
    # Бэкап предыдущего состояния
    if C["vps"].get("backup_states", True) and os.path.exists(STATE_FILE):
        bdir = os.path.join(BASE_DIR, "state_backups")
        os.makedirs(bdir, exist_ok=True)
        import shutil
        shutil.copy2(STATE_FILE, os.path.join(bdir,
            f"paper_state_{int(time.time())}.json"))
        # Чистка старых бэкапов (30 дней)
        now_ts = time.time()
        max_days = C["vps"].get("max_backup_days", 30)
        for fn in os.listdir(bdir):
            fp = os.path.join(bdir, fn)
            if os.path.isfile(fp) and now_ts - os.path.getmtime(fp) > max_days * 86400:
                try: os.remove(fp)
                except: pass
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=2, ensure_ascii=False)

# ─────────────────────────────────────────────────────────────
# СТРАТЕГИЯ
# ─────────────────────────────────────────────────────────────

def compute_signal(candles):
    """
    Возвращает ('long'|'short'|None) по последней свече.
    Условия LONG:  fast_ema > slow_ema (кросс вверх) AND close > ema200
    Условия SHORT: fast_ema < slow_ema (кросс вниз) AND close < ema200
    Проверяем именно пересечение — на предыдущей свече было наоборот.
    """
    closes = [c["c"] for c in candles]
    if len(closes) < TREND + 2:
        return None

    e9 = ema_series(closes, FAST)
    e50 = ema_series(closes, SLOW)
    e200 = ema_series(closes, TREND)

    if None in (e9[-1], e9[-2], e50[-1], e50[-2], e200[-1]):
        return None

    price = closes[-1]
    prev_e9 = e9[-2]; prev_e50 = e50[-2]
    curr_e9 = e9[-1]; curr_e50 = e50[-1]
    trend200 = e200[-1]

    was_above = prev_e9 > prev_e50
    is_above = curr_e9 > curr_e50

    if not was_above and is_above and price > trend200:
        return "long"
    if was_above and not is_above and price < trend200:
        return "short"
    return None

def check_tp_sl(pos, candle):
    """Проверяет TP/SL по свече. Возвращает 'tp'|'sl'|None."""
    hi, lo = candle["h"], candle["l"]
    if pos["dir"] == "long":
        if hi >= pos["tp"]: return "tp"
        if lo <= pos["sl"]: return "sl"
    else:
        if lo <= pos["sl"]: return "tp"   # для short TP ниже
        if hi >= pos["tp"]: return "sl"   # для short SL выше
    return None

# ─────────────────────────────────────────────────────────────
# TELEGRAM
# ─────────────────────────────────────────────────────────────

def tg(text):
    if not TELEGRAM_OK:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }, timeout=10)
    except Exception as e:
        log.warning(f"Telegram: {e}")

def fmt_entry(sym, price, margin, tp, sl, bal, dir_emoji, dir_text):
    return (
        f"{dir_emoji} <b>PAPER {dir_text}: {sym}</b>\n"
        f"┌ Вход: ${price:,.2f}\n"
        f"├ Маржа: ${margin:.2f} (x{LEV} = ${margin*LEV:.2f})\n"
        f"├ Take-Profit: ${tp:,.2f}\n"
        f"├ Stop-Loss: ${sl:,.2f}\n"
        f"└ Баланс: ${bal:.2f}"
    )

def fmt_exit(sym, reason, entry_px, exit_px, pnl, bal, emoji, dir_text):
    chg = ((exit_px - entry_px) / entry_px * 100) if dir_text == "LONG" \
           else ((entry_px - exit_px) / entry_px * 100)
    return (
        f"{emoji} <b>PAPER CLOSED: {sym} ({reason})</b>\n"
        f"┌ Вход: ${entry_px:,.2f} → Выход: ${exit_px:,.2f} ({chg:+.2f}%)\n"
        f"├ PnL: ${pnl:+.2f}\n"
        f"└ Баланс: ${bal:.2f}"
    )

# ─────────────────────────────────────────────────────────────
# ОСНОВНОЙ ЦИКЛ
# ─────────────────────────────────────────────────────────────

def run():
    st = load_state()
    bal = st["balance"]
    positions = st["open_positions"]  # dict: sym -> {dir, entry, margin, tp, sl, entry_ts}
    last_ts = st["last_candle_ts"]
    total_trades = st.get("total_trades", 0)

    log.info(f"Запуск. Баланс=${bal:.2f}, поз={len(positions)}, "
             f"последняя свеча={last_ts}")

    # Статус в Telegram при каждом запуске
    if last_ts == 0:
        tg(f"🤖 <b>Paper Bot запущен</b>\n"
           f"Первый запуск — запоминаю последнюю свечу..."
           f"\nБаланс: ${bal:.2f}")
    elif TELEGRAM_OK:
        pos_line = ""
        for s, p in positions.items():
            pos_line += f"\n  {s.replace('USDT','')} {p['dir']} @ ${p['entry']:.0f}"
        tg(f"🤖 <b>Paper Bot</b>\n"
           f"Баланс: ${bal:.2f}\n"
           f"Позиции: {pos_line if pos_line else 'нет'}\n"
           f"Всего сделок: {st.get('total_trades', 0)}")

    new_events = 0

    for sym in SYMBOLS:
        candles = fetch_candles(sym, TIMEFRAME, limit=1000)
        if not candles or len(candles) < TREND + 10:
            log.warning(f"{sym}: недостаточно данных ({len(candles) if candles else 0})")
            continue

        # Определяем какие свечи новые (не обработаны в прошлый раз)
        if last_ts == 0:
            # Первый запуск — просто запоминаем последнюю свечу, не торгуем
            new_candles = []
        else:
            new_candles = [c for c in candles if c["ts"] > last_ts]

        if not new_candles and last_ts != 0:
            continue

        log.info(f"{sym}: {len(new_candles)} новых свечей, "
                 f"всего={len(candles)}, pos={sym in positions}")

        for c in new_candles:
            c_ts = c["ts"]

            # 1. Проверяем открытую позицию на TP/SL/таймаут
            if sym in positions:
                pos = positions[sym]
                hit_tp_sl = check_tp_sl(pos, c)
                hit_timeout = (c_ts - pos["entry_ts"]) >= TIMEOUT_H * 3600

                if hit_timeout:
                    reason = "TIMEOUT"
                    exit_price = c["c"]
                    emoji = "⏰"
                elif hit_tp_sl == "tp":
                    reason = "TAKE-PROFIT"
                    exit_price = c["h"] if pos["dir"] == "long" else c["l"]
                    emoji = "✅"
                elif hit_tp_sl == "sl":
                    reason = "STOP-LOSS"
                    exit_price = c["l"] if pos["dir"] == "long" else c["h"]
                    emoji = "🛑"
                else:
                    reason = None

                if reason:
                    entry_price = pos["entry"]
                    margin = pos["margin"]
                    pnl = ( (exit_price - entry_price) / entry_price
                            if pos["dir"] == "long"
                            else (entry_price - exit_price) / entry_price )
                    pnl = pnl * margin * LEV
                    pnl -= margin * LEV * FEE

                    bal += pnl
                    total_trades += 1

                    msg = fmt_exit(
                        sym.replace("USDT",""), reason,
                        entry_price, exit_price, round(pnl, 2),
                        round(bal, 2), emoji, pos["dir"].upper()
                    )
                    tg(msg)
                    log.info(f"Закрытие {sym}: {reason} PnL=${pnl:.2f} "
                             f"баланс=${bal:.2f}")

                    del positions[sym]
                    save_state({
                        "balance": round(bal, 2),
                        "initial_balance": st["initial_balance"],
                        "open_positions": positions,
                        "last_candle_ts": c_ts,
                        "total_trades": total_trades,
                    })
                    st = load_state()
                    new_events += 1

            # 2. Проверяем новый сигнал на вход
            if sym not in positions and len(positions) < MAX_POS:
                # Смотрим сигнал по ВСЕМ данным (с нужной глубиной истории)
                signal = compute_signal(candles[:candles.index(c)+1])
                if signal:
                    # Считаем маржу
                    if COMPOUND:
                        margin_per = bal * RISK
                    else:
                        margin_per = st["initial_balance"] * RISK

                    entry_price = c["c"]
                    ep = entry_price
                    tp_price = ep * (1 + TP/100) if signal == "long" else ep * (1 - TP/100)
                    sl_price = ep * (1 - SL/100) if signal == "long" else ep * (1 + SL/100)

                    positions[sym] = {
                        "dir": signal, "entry": ep,
                        "margin": margin_per,
                        "tp": round(tp_price, 2),
                        "sl": round(sl_price, 2),
                        "entry_ts": c_ts,
                    }

                    dir_emoji = "🟢" if signal == "long" else "🔴"
                    dir_text = "LONG" if signal == "long" else "SHORT"
                    msg = fmt_entry(
                        sym.replace("USDT",""), ep,
                        margin_per, round(tp_price, 2), round(sl_price, 2),
                        round(bal, 2), dir_emoji, dir_text,
                    )
                    tg(msg)
                    log.info(f"Открытие {sym}: {signal} @ ${ep:.2f} "
                             f"TP=${tp_price:.2f} SL=${sl_price:.2f}")

                    save_state({
                        "balance": round(bal, 2),
                        "initial_balance": st["initial_balance"],
                        "open_positions": positions,
                        "last_candle_ts": c_ts,
                        "total_trades": total_trades,
                    })
                    st = load_state()
                    new_events += 1

        # Обновляем last_candle_ts до последней свечи
        last_candle = candles[-1]["ts"]
        if last_candle > st.get("last_candle_ts", 0):
            save_state({
                "balance": round(bal, 2),
                "initial_balance": st["initial_balance"],
                "open_positions": positions,
                "last_candle_ts": last_candle,
                "total_trades": total_trades,
            })
            st = load_state()

    # Итоговый статус
    pos_info = ", ".join(
        f"{s.replace('USDT','')} {p['dir']} @ ${p['entry']:.0f}"
        for s, p in positions.items()
    ) if positions else "нет"

    log.info(f"Готово. Баланс=${bal:.2f}, поз={pos_info}, "
             f"всего сделок={total_trades}")

    if new_events == 0 and TELEGRAM_OK and last_ts != 0:
        # Тихое подтверждение — ничего не изменилось
        log.info("Новых событий нет")

    return bal

# ─────────────────────────────────────────────────────────────
# DAEMON
# ─────────────────────────────────────────────────────────────

def daemon():
    interval_h = C["vps"]["run_interval_hours"]
    log.info(f"Daemon: каждые {interval_h} ч")

    while True:
        try:
            run()
        except Exception as e:
            log.exception(f"Ошибка: {e}")
            tg(f"❌ <b>Ошибка бота:</b> {e}")
        log.info(f"След.запуск через {interval_h} ч")
        time.sleep(interval_h * 3600)

if __name__ == "__main__":
    if "--daemon" in sys.argv:
        daemon()
    else:
        run()
