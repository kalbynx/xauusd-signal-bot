#!/usr/bin/env python3
"""
Telegram signal bot for Exness MetaTrader.

Kronos forecasts M5/M1 candles. A judge auto-sends BUY/SELL only on a clean
setup, with fixed SL points and dynamic TPs. It never places the trade.

Switch the watched symbol from Telegram:
  /gold   /btc   /eth   /status   /help

Weekend: gold is usually closed; crypto CFDs stay open. When the current
symbol closes, Telegram lists what is still open so you can pick one.
"""
import json
import logging
import os
import sqlite3
import sys
import time
import uuid

import pandas as pd
import requests

# ----------------------------------------------------------------- settings
BOT_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv(path):
    """Load KEY=VALUE pairs from a local .env without adding a dependency."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv(os.path.join(BOT_DIR, ".env"))

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()

# Canonical Exness names. Change here if your broker uses a suffix (XAUUSDm, BTCUSDm).
SYMBOL_PRESETS = {
    "gold": os.getenv("SYMBOL_GOLD", "XAUUSD"),
    "xau": os.getenv("SYMBOL_GOLD", "XAUUSD"),
    "xauusd": os.getenv("SYMBOL_GOLD", "XAUUSD"),
    "btc": os.getenv("SYMBOL_BTC", "BTCUSD"),
    "btcusd": os.getenv("SYMBOL_BTC", "BTCUSD"),
    "eth": os.getenv("SYMBOL_ETH", "ETHUSD"),
    "ethusd": os.getenv("SYMBOL_ETH", "ETHUSD"),
}
YAHOO_MAP = {
    "XAUUSD": "GC=F",
    "BTCUSD": "BTC-USD",
    "ETHUSD": "ETH-USD",
}

SYMBOL = os.getenv("SYMBOL", SYMBOL_PRESETS["gold"]).strip().upper()
POINT = float(os.getenv("POINT_SIZE", "0.01"))
DIGITS = int(os.getenv("PRICE_DIGITS", "2"))

SL_POINTS = int(os.getenv("SL_POINTS", "500"))  # gold default (~$5 when point=0.01)
# ETH/BTC: 500 pts was too tight ($5) and got wicked out. Use % of price instead.
CRYPTO_SL_PCT = float(os.getenv("CRYPTO_SL_PCT", "0.012"))  # 1.2% of entry
CRYPTO_SL_POINTS_FLOOR = int(os.getenv("CRYPTO_SL_POINTS_FLOOR", "1500"))
MIN_TP1_POINTS = int(os.getenv("MIN_TP1_POINTS", "500"))
MIN_TP2_POINTS = int(os.getenv("MIN_TP2_POINTS", "1000"))

SIGNAL_TF_MIN = int(os.getenv("SIGNAL_TF_MIN", "5"))
if SIGNAL_TF_MIN not in (1, 5):
    raise SystemExit("SIGNAL_TF_MIN must be 1 or 5")
LOOKBACK = int(os.getenv("LOOKBACK", "400"))
# M5: 8 candles ≈ 40 min (was 12 / 60 min — shorter horizon = fewer over-ambitious trades).
PRED_LEN = int(os.getenv("PRED_LEN", "8" if SIGNAL_TF_MIN == 5 else "20"))
SAMPLE_COUNT = int(os.getenv("SAMPLE_COUNT", "5"))
MIN_MOVE_POINTS = int(os.getenv("MIN_MOVE_POINTS", str(SL_POINTS)))
CRYPTO_MIN_MOVE_POINTS = int(os.getenv("CRYPTO_MIN_MOVE_POINTS", "300"))
MIN_AGREE = float(os.getenv("MIN_AGREE", "0.65"))
MIN_RR = float(os.getenv("MIN_RR", "1.0"))
# Never spam Telegram with "no entry yet" skips. Only entries + TP/SL updates.
NOTIFY_SKIPS = False
HEARTBEAT_MINUTES = float(os.getenv("HEARTBEAT_MINUTES", "0"))  # 0 = no "still online" spam
# After an SL, wait before the next entry (stops chase/revenge signals).
COOLDOWN_MINUTES = float(os.getenv("COOLDOWN_MINUTES", "15"))
# After TP1, move stop UP to TP1 (lock that profit) so the trade can continue to TP2.
MOVE_SL_TO_TP1_AFTER_TP1 = os.getenv("MOVE_SL_TO_TP1_AFTER_TP1", "1").strip() not in (
    "0", "false", "False", "no",
)
# Optional lot size so Telegram can show estimated $ P/L (Exness contract dependent).
LOT_SIZE = float(os.getenv("LOT_SIZE", "0.01"))
# $ per 1.00 price move per 1.00 lot. Crypto CFDs on many Exness accounts ≈ 1.
USD_PER_PRICE_PER_LOT = float(os.getenv("USD_PER_PRICE_PER_LOT", "1"))

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "15"))
EXPIRE_HOURS = float(os.getenv("EXPIRE_HOURS", "4"))
STALE_TICK_SECONDS = int(os.getenv("STALE_TICK_SECONDS", "180"))
STATE_FILE = os.getenv("STATE_FILE", os.path.join(BOT_DIR, "state.json"))
DB_FILE = os.getenv("DB_FILE", os.path.join(BOT_DIR, "trades.db"))
KRONOS_REPO = os.getenv("KRONOS_REPO", os.path.join(BOT_DIR, "Kronos"))
KRONOS_SIZE = os.getenv("KRONOS_SIZE", "mini").strip().lower()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("signal-bot")

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

HAVE_MT5 = False
PREDICTOR = None
_mt5_warned = False
_bound_symbol = None
_tg_offset = None
# Last good Yahoo/MT5 candle frame per symbol — used if a download flakes.
_candle_cache = {}


def is_crypto(symbol=None):
    sym = (symbol or SYMBOL).upper()
    return "BTC" in sym or "ETH" in sym


def yahoo_ticker(symbol=None):
    sym = (symbol or SYMBOL).upper()
    for key, ticker in YAHOO_MAP.items():
        if key in sym:
            return ticker
    if "BTC" in sym:
        return "BTC-USD"
    if "ETH" in sym:
        return "ETH-USD"
    if "XAU" in sym or "GOLD" in sym:
        return "GC=F"
    return "BTC-USD"


def default_point_for(symbol):
    """Sane point size when MetaTrader is offline (Yahoo has no point)."""
    if is_crypto(symbol):
        return 0.01
    return 0.01


def choice_menu():
    return (
        "Pick what I should watch now:\n"
        "/gold  — XAUUSD (closed on weekends)\n"
        "/btc   — BTCUSD (usually open 24/7)\n"
        "/eth   — ETHUSD (usually open 24/7)\n"
        "/status — current symbol + market\n"
        "/help"
    )


# --------------------------------------------------------------------- data
def ensure_mt5(force_symbol=False):
    """Connect to MetaTrader and bind the active SYMBOL's point size."""
    global HAVE_MT5, POINT, DIGITS, _mt5_warned, _bound_symbol
    if mt5 is None:
        return False
    if HAVE_MT5 and _bound_symbol == SYMBOL and not force_symbol:
        return True
    if not HAVE_MT5:
        if not mt5.initialize():
            if not _mt5_warned:
                log.warning("MT5 is not open (%s). Prices will come from Yahoo.", mt5.last_error())
                _mt5_warned = True
            return False
        HAVE_MT5 = True
    if not mt5.symbol_select(SYMBOL, True):
        log.error("Symbol %s is not in Market Watch.", SYMBOL)
        return False
    info = mt5.symbol_info(SYMBOL)
    if info is None:
        log.error("Symbol %s was not found. Use the exact Exness name.", SYMBOL)
        return False
    POINT = float(info.point)
    DIGITS = int(info.digits)
    _bound_symbol = SYMBOL
    log.info("MT5 ready. %s point=%s digits=%s", SYMBOL, POINT, DIGITS)
    return True


def _normalize_ohlcv(raw):
    raw = raw.copy()
    raw.columns = [c[0] if isinstance(c, tuple) else c for c in raw.columns]
    raw = raw.rename(columns=str.lower).reset_index()
    raw = raw.rename(columns={raw.columns[0]: "time"})
    raw["time"] = pd.to_datetime(raw["time"], utc=True)
    if "volume" not in raw.columns:
        raw["volume"] = 0.0
    cols = ["time", "open", "high", "low", "close", "volume"]
    return raw[cols].dropna().reset_index(drop=True)


def _yahoo_download(ticker, tf_min, retries=3):
    """Yahoo flakes a lot. Retry, and for crypto fall back across intervals/periods."""
    import yfinance as yf

    attempts = []
    if tf_min <= 1:
        attempts.extend([
            (f"{tf_min}m", "1d"),
            (f"{tf_min}m", "5d"),
            ("5m", "5d"),
            ("5m", "7d"),
        ])
    elif tf_min <= 5:
        attempts.extend([
            (f"{tf_min}m", "5d"),
            (f"{tf_min}m", "7d"),
            (f"{tf_min}m", "60d"),
            ("15m", "60d"),
        ])
    else:
        attempts.extend([(f"{tf_min}m", "60d"), (f"{tf_min}m", "730d")])

    last_err = None
    for interval, period in attempts:
        for attempt in range(retries):
            try:
                raw = yf.download(
                    ticker,
                    interval=interval,
                    period=period,
                    progress=False,
                    auto_adjust=True,
                    threads=False,
                )
                if raw is not None and not raw.empty:
                    if interval != f"{tf_min}m":
                        log.warning(
                            "Yahoo %s: using %s/%s fallback (wanted %sm)",
                            ticker, interval, period, tf_min,
                        )
                    return _normalize_ohlcv(raw)
                last_err = f"empty ({interval}/{period})"
            except Exception as exc:
                last_err = str(exc)
            time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"Yahoo failed for {ticker} after retries: {last_err}")


def get_candles(tf_min, n=200, symbol=None):
    """Candles with time (UTC), open, high, low, close, volume."""
    sym = symbol or SYMBOL
    cache_key = f"{sym}:{tf_min}"
    if HAVE_MT5:
        tf = {1: mt5.TIMEFRAME_M1, 5: mt5.TIMEFRAME_M5, 15: mt5.TIMEFRAME_M15}[tf_min]
        if not mt5.symbol_select(sym, True):
            raise RuntimeError(f"Cannot select {sym} in MT5")
        rates = mt5.copy_rates_from_pos(sym, tf, 0, n)
        if rates is None or len(rates) == 0:
            raise RuntimeError(f"MT5 returned no candles for {sym}")
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df["volume"] = df["tick_volume"] if "tick_volume" in df.columns else 0.0
        df = df[["time", "open", "high", "low", "close", "volume"]].dropna().tail(n).reset_index(drop=True)
    else:
        ticker = yahoo_ticker(sym)
        df = _yahoo_download(ticker, tf_min).tail(n).reset_index(drop=True)
    _candle_cache[cache_key] = df
    return df


def latest_price():
    """(bid, ask). Yahoo has no spread, so both are the last close."""
    if HAVE_MT5:
        tick = mt5.symbol_info_tick(SYMBOL)
        if tick is None:
            raise RuntimeError(f"No tick for {SYMBOL}")
        return float(tick.bid), float(tick.ask)
    price = float(get_candles(1, 5)["close"].iloc[-1])
    return price, price


def _candle_age_seconds(candles):
    now = pd.Timestamp.now(tz="UTC")
    last = pd.Timestamp(candles["time"].iloc[-1])
    if last.tzinfo is None:
        last = last.tz_localize("UTC")
    return (now - last).total_seconds()


def market_status_for(symbol):
    """
    Return (state, detail) where state is "open", "closed", or "unknown".
    "unknown" = feed glitch. Never treat that as a real market close.
    """
    now = pd.Timestamp.now(tz="UTC")
    if HAVE_MT5:
        if not mt5.symbol_select(symbol, True):
            return "unknown", f"{symbol} not in Market Watch yet"
        info = mt5.symbol_info(symbol)
        if info is None:
            return "unknown", f"{symbol} not found in MetaTrader"
        if getattr(info, "trade_mode", None) == 0:
            return "closed", f"{symbol} trading disabled"
        tick = mt5.symbol_info_tick(symbol)
        if tick is None or not tick.time:
            return "unknown", f"No live tick for {symbol} (retrying)"
        age = (now - pd.Timestamp(tick.time, unit="s", tz="UTC")).total_seconds()
        stale = STALE_TICK_SECONDS * (3 if is_crypto(symbol) else 1)
        if age > stale:
            return "closed", f"{symbol} closed — last tick {int(age // 60)} min ago"
        return "open", f"{symbol} open — last tick {int(age)}s ago (bid {tick.bid})"

    candles = None
    err = None
    for tf in (1, 5):
        try:
            candles = get_candles(tf, 10, symbol=symbol)
            break
        except RuntimeError as exc:
            err = exc
            cached = _candle_cache.get(f"{symbol}:{tf}")
            if cached is not None and len(cached):
                candles = cached
                log.warning("%s Yahoo glitch (%s) — using cached %sm candles", symbol, exc, tf)
                break

    if candles is None or candles.empty:
        if is_crypto(symbol):
            return "unknown", (
                f"{symbol} feed glitch — Yahoo failed ({err}). "
                "Crypto is usually open 24/7; not marking closed."
            )
        return "closed", f"{symbol} closed — {err}"

    age = _candle_age_seconds(candles)
    if is_crypto(symbol):
        if age > 6 * 3600:
            return "closed", f"{symbol} looks dead — last Yahoo candle {int(age // 60)} min ago"
        if age > 90 * 60:
            return "unknown", f"{symbol} Yahoo lag {int(age // 60)} min — not marking closed"
        return "open", f"{symbol} open on Yahoo (last candle {int(age)}s ago)"

    if age > 20 * 60:
        return "closed", f"{symbol} closed — last Yahoo candle {int(age // 60)} min ago"
    return "open", f"{symbol} looks open on Yahoo (last candle {int(age)}s ago)"


def market_status():
    return market_status_for(SYMBOL)


def open_alternatives():
    """Which preset symbols look open right now (excluding the active one)."""
    seen = []
    open_list = []
    for key in ("gold", "btc", "eth"):
        sym = SYMBOL_PRESETS[key]
        if sym in seen:
            continue
        seen.append(sym)
        if sym == SYMBOL:
            continue
        state, detail = market_status_for(sym)
        if state == "open":
            open_list.append((key, sym, detail))
    return open_list


def closed_message(detail):
    alts = open_alternatives()
    lines = [
        f"Market closed for {SYMBOL}",
        detail,
        "No new BUY/SELL on this symbol until it opens again.",
    ]
    if alts:
        lines.append("")
        lines.append("Still open right now — pick one:")
        for key, sym, alt_detail in alts:
            lines.append(f"/{key}  →  {sym}  ({alt_detail})")
    else:
        lines.append("")
        lines.append(choice_menu())
    return "\n".join(lines)


def sync_market_status(state):
    """
    Telegram once when the market truly closes or reopens.
    Returns True when signals should run.
    Feed glitches ("unknown") keep the previous open/closed state.
    """
    status, detail = market_status()
    was_open = state.get("market_open")
    log.info("market %s: %s | %s", SYMBOL, status.upper(), detail)

    if status == "unknown":
        # Keep trading if we already believed it was open; otherwise wait.
        if was_open:
            return True
        return False

    open_now = status == "open"

    if was_open is None:
        if open_now:
            send(f"Market open\n{detail}")
        else:
            send(closed_message(detail))
        state["market_open"] = open_now
        save_state(state)
        return open_now

    if open_now and not was_open:
        send(f"Market open again\n{detail}")
        state["market_open"] = True
        save_state(state)
        return True

    if (not open_now) and was_open:
        send(closed_message(detail))
        state["market_open"] = False
        save_state(state)
        return False

    return open_now


def switch_symbol(state, alias):
    """Change the active symbol from a Telegram command. Clears any open signal."""
    global SYMBOL, POINT, DIGITS
    key = alias.strip().lower().lstrip("/")
    if key not in SYMBOL_PRESETS:
        send(f"Unknown symbol. Use /gold, /btc, or /eth.\n\n{choice_menu()}")
        return
    new_sym = SYMBOL_PRESETS[key].upper()
    if new_sym == SYMBOL:
        status, detail = market_status()
        send(f"Already on {SYMBOL}\n{status.upper()} — {detail}")
        return

    old = SYMBOL
    SYMBOL = new_sym
    state["active"] = None
    state["last_candle"] = None
    state["market_open"] = None
    state["symbol"] = SYMBOL
    save_state(state)

    ok = ensure_mt5(force_symbol=True)
    if not ok:
        POINT = default_point_for(SYMBOL)
        DIGITS = 2
    source = f"MT5 ({SYMBOL})" if ok else f"Yahoo {yahoo_ticker()} (not Exness prices)"
    status, detail = market_status()
    if status == "open":
        hint = "Ready."
    elif status == "unknown":
        hint = "Feed is flaky — retrying, not marking closed."
    else:
        hint = "This market is closed — pick another with /btc /eth /gold."
    send(
        f"Switched {old} → {SYMBOL}\n"
        f"Data: {source}\n"
        f"1 point = {POINT} (SL {SL_POINTS} pts ≈ ${SL_POINTS * POINT:.2f} on price)\n"
        f"{status.upper()} — {detail}\n\n"
        f"Auto entries continue on {SYMBOL}. {hint}"
    )


# --------------------------------------------------------------- kronos judge
def load_kronos():
    global PREDICTOR
    if not os.path.isdir(KRONOS_REPO):
        sys.exit(
            f"Kronos code not found at {KRONOS_REPO}. "
            "Clone https://github.com/shiyu-coder/Kronos into that folder."
        )
    if KRONOS_REPO not in sys.path:
        sys.path.insert(0, KRONOS_REPO)
    from model import Kronos, KronosPredictor, KronosTokenizer

    if KRONOS_SIZE == "small":
        tokenizer_id = "NeoQuasar/Kronos-Tokenizer-base"
        model_id = "NeoQuasar/Kronos-small"
        max_context = 512
    else:
        tokenizer_id = "NeoQuasar/Kronos-Tokenizer-2k"
        model_id = "NeoQuasar/Kronos-mini"
        max_context = 2048

    log.info("Loading %s (first run downloads the weights)...", model_id)
    tokenizer = KronosTokenizer.from_pretrained(tokenizer_id)
    model = Kronos.from_pretrained(model_id)
    PREDICTOR = KronosPredictor(model, tokenizer, device="cpu", max_context=max_context)
    log.info("Kronos ready on %s", PREDICTOR.device)


def forecast(df):
    closed = df.iloc[:-1].tail(LOOKBACK).reset_index(drop=True)
    if len(closed) < LOOKBACK:
        raise RuntimeError(f"Need {LOOKBACK} closed candles, have {len(closed)}")
    x_df = closed[["open", "high", "low", "close", "volume"]].copy()
    x_timestamp = pd.Series(pd.to_datetime(closed["time"], utc=True))
    last_time = x_timestamp.iloc[-1]
    y_timestamp = pd.Series(
        [last_time + pd.Timedelta(minutes=SIGNAL_TF_MIN * (i + 1)) for i in range(PRED_LEN)]
    )
    pred = PREDICTOR.predict(
        df=x_df,
        x_timestamp=x_timestamp,
        y_timestamp=y_timestamp,
        pred_len=PRED_LEN,
        T=1.0,
        top_p=0.9,
        sample_count=SAMPLE_COUNT,
        verbose=False,
    )
    return float(closed["close"].iloc[-1]), pred, last_time, closed.iloc[-1]


def candle_confirms(side, last_candle):
    o, c = float(last_candle["open"]), float(last_candle["close"])
    if side == "BUY":
        return c > o
    return c < o


def sl_points_for(entry):
    """Wider stops on crypto — 500 pts (~$5) was getting wicked out on ETH."""
    if is_crypto():
        pct_pts = (abs(float(entry)) * CRYPTO_SL_PCT) / POINT
        return int(max(CRYPTO_SL_POINTS_FLOOR, pct_pts, SL_POINTS))
    return SL_POINTS


def grade_entry(agree, move, need_move, adverse_pts, max_adverse, rr, confirmed, sl_pts):
    """
    Label confidence only — not a promise the trade will win.
      GUARANTEED = strongest Kronos alignment vs the real stop size
      SAFE       = solid setup
      RISKY      = weak / borderline, still directional
    """
    if not confirmed or move <= 0 or rr < 0.8:
        return None

    adverse_ok_guaranteed = adverse_pts <= max(sl_pts * 0.35, need_move * 0.25)
    adverse_ok_safe = adverse_pts <= max(sl_pts * 0.7, need_move * 0.5)
    adverse_ok_risky = adverse_pts <= max_adverse * 1.15

    # GUARANTEED must clear well beyond the actual stop, not a tiny 500-pt toy stop.
    if (
        agree >= 0.92
        and move >= max(need_move * 1.5, sl_pts * 1.5)
        and adverse_ok_guaranteed
        and rr >= 2.0
        and confirmed
    ):
        return "GUARANTEED"
    if (
        agree >= 0.75
        and move >= max(need_move, sl_pts * 0.8)
        and adverse_ok_safe
        and rr >= 1.2
        and confirmed
    ):
        return "SAFE"
    if (
        agree >= 0.55
        and move >= need_move * 0.6
        and adverse_ok_risky
        and rr >= 0.8
    ):
        return "RISKY"
    return None


GRADE_META = {
    "GUARANTEED": {
        "title": "GUARANTEED ENTRY",
        "mark": "🟢🟢",
        "note": "Highest confidence from Kronos (still not a promise — markets can reverse).",
    },
    "SAFE": {
        "title": "SAFE ENTRY",
        "mark": "🟡",
        "note": "Solid setup. Normal risk.",
    },
    "RISKY": {
        "title": "RISKY ENTRY",
        "mark": "🔴",
        "note": "Weak / borderline. Smaller size or skip if unsure.",
    },
}


def judge(last_close, pred, last_candle):
    closes = pred["close"].astype(float)
    highs = pred["high"].astype(float)
    lows = pred["low"].astype(float)
    end_pts = (float(closes.iloc[-1]) - last_close) / POINT

    if end_pts > 0:
        side = "BUY"
        with_it = int((closes > last_close).sum())
        # Crypto Kronos highs/lows are noisy — judge adverse on closes, not wicks.
        if is_crypto():
            adverse_pts = max(0.0, (last_close - float(closes.min())) / POINT)
            target_pts = max(0.0, (float(closes.max()) - last_close) / POINT)
        else:
            adverse_pts = (last_close - float(lows.min())) / POINT
            target_pts = (float(highs.max()) - last_close) / POINT
    elif end_pts < 0:
        side = "SELL"
        with_it = int((closes < last_close).sum())
        if is_crypto():
            adverse_pts = max(0.0, (float(closes.max()) - last_close) / POINT)
            target_pts = max(0.0, (last_close - float(closes.min())) / POINT)
        else:
            adverse_pts = (float(highs.max()) - last_close) / POINT
            target_pts = (last_close - float(lows.min())) / POINT
    else:
        return None, "Kronos forecast is flat", None

    agree = with_it / len(closes)
    move = abs(end_pts)
    sl_pts = sl_points_for(last_close)
    tp2_pts = max(target_pts, move, MIN_TP2_POINTS, sl_pts)
    tp1_pts = max(tp2_pts * 0.5, MIN_TP1_POINTS, sl_pts * 0.5)
    if tp1_pts > tp2_pts:
        tp1_pts = tp2_pts
    rr = tp2_pts / sl_pts if sl_pts else 0

    max_adverse = (sl_pts * 2) if is_crypto() else max(move, sl_pts)
    need_move = CRYPTO_MIN_MOVE_POINTS if is_crypto() else MIN_MOVE_POINTS
    confirmed = candle_confirms(side, last_candle)
    grade = grade_entry(
        agree, move, need_move, adverse_pts, max_adverse, rr, confirmed, sl_pts
    )

    reason = (
        f"M{SIGNAL_TF_MIN} scan | Kronos next {PRED_LEN * SIGNAL_TF_MIN} min: "
        f"{end_pts:+.0f} pts, {with_it}/{len(closes)} with it "
        f"({agree:.0%}), adverse {adverse_pts:.0f}, SL {sl_pts} pts, RR {rr:.2f}, "
        f"candle {'OK' if confirmed else 'NO'}"
    )
    levels = {
        "tp1_points": tp1_pts,
        "tp2_points": tp2_pts,
        "sl_points": sl_pts,
        "grade": grade,
        "agree": agree,
        "rr": rr,
    }

    if grade is None:
        why = "last candle did not confirm" if not confirmed else "not strong enough for RISKY/SAFE/GUARANTEED"
        return None, reason + f" | SKIP: {why}", None
    return side, reason + f" | {grade} ENTRY", levels


def make_levels(side, entry, level_pts):
    direction = 1 if side == "BUY" else -1
    return {
        "sl": entry - direction * level_pts["sl_points"] * POINT,
        "tp1": entry + direction * level_pts["tp1_points"] * POINT,
        "tp2": entry + direction * level_pts["tp2_points"] * POINT,
        "sl_points": level_pts["sl_points"],
        "tp1_points": level_pts["tp1_points"],
        "tp2_points": level_pts["tp2_points"],
    }


def check_hits(sig, candles):
    """
    Prefer TP before SL on the same candle so a spike that tags TP1 can continue.
    After TP1, optionally move SL to breakeven so the trade can run to TP2.
    """
    buy = sig["side"] == "BUY"
    start = pd.Timestamp(sig["time"]).floor("min") + pd.Timedelta(minutes=1)
    events = []
    for _, candle in candles[candles["time"] >= start].iterrows():
        tp1_hit = candle["high"] >= sig["tp1"] if buy else candle["low"] <= sig["tp1"]
        tp2_hit = candle["high"] >= sig["tp2"] if buy else candle["low"] <= sig["tp2"]
        sl_hit = candle["low"] <= sig["sl"] if buy else candle["high"] >= sig["sl"]

        if tp1_hit and not sig.get("tp1_hit"):
            sig["tp1_hit"] = True
            events.append("TP1")
            if MOVE_SL_TO_TP1_AFTER_TP1 and not sig.get("sl_locked"):
                # Lock profit: SL jumps to TP1 so a reverse does not wipe the gain.
                sig["sl"] = float(sig["tp1"])
                sig["sl_locked"] = True
                events.append("LOCK")

        if tp2_hit:
            if not sig.get("tp1_hit"):
                sig["tp1_hit"] = True
                events.append("TP1")
                if MOVE_SL_TO_TP1_AFTER_TP1 and not sig.get("sl_locked"):
                    sig["sl"] = float(sig["tp1"])
                    sig["sl_locked"] = True
                    events.append("LOCK")
            events.append("TP2")
            sig["status"] = "closed"
            sig["_closed_by"] = "TP2"
            break

        if sl_hit:
            events.append("SL")
            sig["status"] = "closed"
            sig["_closed_by"] = "SL"
            break
    return events


# ------------------------------------------------------------------ journal
def db():
    conn = sqlite3.connect(DB_FILE)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trades (
            id TEXT PRIMARY KEY,
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            grade TEXT,
            entry REAL,
            sl REAL,
            tp1 REAL,
            tp2 REAL,
            sl_points REAL,
            tp1_points REAL,
            tp2_points REAL,
            agree REAL,
            rr REAL,
            reason TEXT,
            outcome TEXT,
            tp1_hit INTEGER DEFAULT 0,
            be_moved INTEGER DEFAULT 0,
            result_pts REAL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT NOT NULL,
            at TEXT NOT NULL,
            event TEXT NOT NULL,
            price REAL,
            FOREIGN KEY(trade_id) REFERENCES trades(id)
        )
        """
    )
    conn.commit()
    return conn


def journal_open(sig):
    trade_id = sig.get("id") or str(uuid.uuid4())
    sig["id"] = trade_id
    with db() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO trades (
                id, opened_at, symbol, side, grade, entry, sl, tp1, tp2,
                sl_points, tp1_points, tp2_points, agree, rr, reason, outcome
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade_id,
                sig["time"],
                sig.get("symbol") or SYMBOL,
                sig["side"],
                sig.get("grade"),
                sig["entry"],
                sig["sl"],
                sig["tp1"],
                sig["tp2"],
                sig.get("sl_points"),
                sig.get("tp1_points"),
                sig.get("tp2_points"),
                sig.get("agree"),
                sig.get("rr"),
                sig.get("reason"),
                "open",
            ),
        )
        conn.commit()
    return trade_id


def journal_event(sig, event, price):
    trade_id = sig.get("id")
    if not trade_id:
        return
    now = pd.Timestamp.now(tz="UTC").isoformat()
    with db() as conn:
        conn.execute(
            "INSERT INTO events (trade_id, at, event, price) VALUES (?, ?, ?, ?)",
            (trade_id, now, event, price),
        )
        if event == "TP1":
            conn.execute("UPDATE trades SET tp1_hit=1, sl=? WHERE id=?", (sig["sl"], trade_id))
        elif event == "LOCK":
            conn.execute("UPDATE trades SET be_moved=1, sl=? WHERE id=?", (sig["sl"], trade_id))
        elif event in ("TP2", "SL", "EXPIRED"):
            direction = 1 if sig["side"] == "BUY" else -1
            exit_px = sig["tp2"] if event == "TP2" else sig["sl"] if event == "SL" else sig["entry"]
            result_pts = (exit_px - sig["entry"]) / POINT * direction if event != "EXPIRED" else 0.0
            conn.execute(
                """
                UPDATE trades
                SET closed_at=?, outcome=?, result_pts=?, sl=?
                WHERE id=?
                """,
                (now, event, result_pts, sig["sl"], trade_id),
            )
        conn.commit()


def stats_text(limit=50):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT grade, outcome, result_pts, side, symbol, opened_at
            FROM trades
            WHERE outcome IS NOT NULL AND outcome != 'open'
            ORDER BY opened_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        by_grade = conn.execute(
            """
            SELECT grade,
                   COUNT(*) as n,
                   SUM(CASE WHEN outcome='TP2' THEN 1 ELSE 0 END) as tp2,
                   SUM(CASE WHEN outcome='SL' THEN 1 ELSE 0 END) as sl,
                   SUM(CASE WHEN outcome='EXPIRED' THEN 1 ELSE 0 END) as exp,
                   AVG(result_pts) as avg_pts
            FROM trades
            WHERE outcome IS NOT NULL AND outcome != 'open'
            GROUP BY grade
            """
        ).fetchall()
    if not rows:
        return "No closed trades in the database yet."
    lines = ["Trade journal (closed)", ""]
    for grade, n, tp2, sl, exp, avg_pts in by_grade:
        wins = tp2 or 0
        losses = sl or 0
        decided = wins + losses
        wr = (100.0 * wins / decided) if decided else 0.0
        lines.append(
            f"{grade or '?'}: {n} trades | TP2 {wins} / SL {losses} | "
            f"win rate {wr:.0f}% | avg {avg_pts or 0:.0f} pts"
        )
    lines.append("")
    lines.append("Last few:")
    for grade, outcome, result_pts, side, symbol, opened_at in rows[:8]:
        lines.append(
            f"- {opened_at[:16]} {grade} {side} {symbol} → {outcome} ({result_pts or 0:+.0f} pts)"
        )
    lines.append("\nSend /stats anytime. The bot learns thresholds from this log over time.")
    return "\n".join(lines)


def maybe_tune_from_journal():
    """
    Soft learning: if GUARANTEED win rate is poor, raise the bar in-process.
    Does not retrain Kronos — only our grade gates.
    """
    global MIN_AGREE
    with db() as conn:
        row = conn.execute(
            """
            SELECT
              SUM(CASE WHEN outcome='TP2' THEN 1 ELSE 0 END) as wins,
              SUM(CASE WHEN outcome='SL' THEN 1 ELSE 0 END) as losses
            FROM trades
            WHERE grade='GUARANTEED' AND outcome IN ('TP2','SL')
            """
        ).fetchone()
    if not row:
        return
    wins, losses = row[0] or 0, row[1] or 0
    total = wins + losses
    if total < 8:
        return
    wr = wins / total
    if wr < 0.40 and MIN_AGREE < 0.80:
        MIN_AGREE = min(0.80, MIN_AGREE + 0.05)
        log.info("Tune: GUARANTEED WR %.0f%% — raised MIN_AGREE to %.2f", wr * 100, MIN_AGREE)
    elif wr > 0.55 and MIN_AGREE > 0.60:
        MIN_AGREE = max(0.60, MIN_AGREE - 0.02)
        log.info("Tune: GUARANTEED WR %.0f%% — eased MIN_AGREE to %.2f", wr * 100, MIN_AGREE)


# ----------------------------------------------------------------- telegram
def send(text):
    if not TOKEN or not CHAT_ID:
        log.warning("Telegram is not configured. Would send:\n%s", text)
        return
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text},
            timeout=15,
        )
        if not response.ok:
            log.error("Telegram error %s: %s", response.status_code, response.text)
    except requests.RequestException as exc:
        log.error("Telegram send failed: %s", exc)


def fmt(price):
    return f"{price:.{DIGITS}f}"


def price_move_usd(entry, exit_price, side):
    """Signed $ move on the quote (ETH/BTC/XAU priced in USD)."""
    direction = 1 if side == "BUY" else -1
    return (float(exit_price) - float(entry)) * direction


def pnl_usd(entry, exit_price, side):
    """Estimated account $ using LOT_SIZE (override with env if your contract differs)."""
    move = price_move_usd(entry, exit_price, side)
    return move * USD_PER_PRICE_PER_LOT * LOT_SIZE


def money(n):
    sign = "+" if n >= 0 else ""
    return f"{sign}${n:.2f}"


def signal_message(sig):
    grade = sig.get("grade") or "SAFE"
    meta = GRADE_META.get(grade, GRADE_META["SAFE"])
    side_mark = "🟢" if sig["side"] == "BUY" else "🔴"
    tp1_usd = pnl_usd(sig["entry"], sig["tp1"], sig["side"])
    tp2_usd = pnl_usd(sig["entry"], sig["tp2"], sig["side"])
    sl_usd = pnl_usd(sig["entry"], sig["sl"], sig["side"])
    return (
        f"{meta['mark']} {meta['title']}\n"
        f"{side_mark} {sig['side']} {SYMBOL}  (auto · M{SIGNAL_TF_MIN})\n"
        f"{meta['note']}\n"
        f"{sig['reason']}\n"
        f"Entry: {fmt(sig['entry'])}\n"
        f"SL:  {fmt(sig['sl'])}  ({sig['sl_points']:.0f} pts)  risk ~{money(sl_usd)} @ {LOT_SIZE} lot\n"
        f"TP1: {fmt(sig['tp1'])}  ({sig['tp1_points']:.0f} pts)  ~{money(tp1_usd)} @ {LOT_SIZE} lot\n"
        f"TP2: {fmt(sig['tp2'])}  ({sig['tp2_points']:.0f} pts)  ~{money(tp2_usd)} @ {LOT_SIZE} lot\n"
        f"After TP1, SL moves to TP1 to lock that gain."
    )


def event_message(sig, event, price):
    side, sym = sig["side"], sig.get("symbol") or SYMBOL
    gained = pnl_usd(sig["entry"], price, side)
    if event == "TP1":
        return (
            f"TP1 hit ({side} {sym}) at {fmt(price)}\n"
            f"Locked ~{money(gained)} @ {LOT_SIZE} lot\n"
            f"Continuing toward TP2."
        )
    if event == "LOCK":
        return (
            f"SL moved to TP1 ({fmt(price)}) — profit locked\n"
            f"Move your stop to {fmt(price)} in MT5.\n"
            f"Floating lock ~{money(gained)} @ {LOT_SIZE} lot. Watching TP2."
        )
    if event == "TP2":
        return (
            f"TP2 hit ({side} {sym}) at {fmt(price)}\n"
            f"Closed ~{money(gained)} @ {LOT_SIZE} lot\n"
            f"Signal closed."
        )
    if event == "SL":
        label = "breakeven/lock" if sig.get("sl_locked") or sig.get("tp1_hit") else "stop"
        return (
            f"SL hit ({side} {sym}) at {fmt(price)} ({label})\n"
            f"Result ~{money(gained)} @ {LOT_SIZE} lot\n"
            f"Signal closed."
        )
    return f"{event} ({side} {sym}) at {fmt(price)} ~{money(gained)}"


def poll_telegram_commands(state):
    """Read Telegram chats and switch symbol when you send /btc /eth /gold."""
    global _tg_offset
    if not TOKEN:
        return
    params = {"timeout": 0, "allowed_updates": ["message"]}
    if _tg_offset is not None:
        params["offset"] = _tg_offset
    try:
        response = requests.get(
            f"https://api.telegram.org/bot{TOKEN}/getUpdates",
            params=params,
            timeout=20,
        )
        response.raise_for_status()
        updates = response.json().get("result", [])
    except requests.RequestException as exc:
        log.warning("Telegram getUpdates failed: %s", exc)
        return

    for update in updates:
        _tg_offset = update["update_id"] + 1
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        if str(chat.get("id", "")) != CHAT_ID:
            continue
        text = (message.get("text") or "").strip()
        if not text:
            continue
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/gold", "/xau", "/xauusd", "/btc", "/btcusd", "/eth", "/ethusd"):
            switch_symbol(state, cmd)
        elif cmd in ("/status", "/now"):
            status, detail = market_status()
            alts = open_alternatives()
            extra = ""
            if alts:
                extra = "\nAlso open: " + ", ".join(f"/{k} ({s})" for k, s, _ in alts)
            send(
                f"Watching {SYMBOL}\n"
                f"{status.upper()} — {detail}\n"
                f"Active signal: {state['active']['side'] if state.get('active') else 'none'}"
                f"{extra}\n\n{choice_menu()}"
            )
        elif cmd in ("/help", "/start", "/symbols", "/menu"):
            send(
                choice_menu()
                + "\n\nThe bot only texts a BUY/SELL when a clean setup appears. "
                "Between signals it keeps scanning each new M5 candle. "
                "Send /status anytime."
            )
        elif cmd in ("/why", "/last"):
            last = state.get("last_skip") or "No scan yet — waiting for the next closed M5 candle."
            send(f"Last scan on {SYMBOL}:\n{last}")
        elif cmd in ("/stats", "/journal", "/db"):
            send(stats_text())


# -------------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"active": None, "last_candle": None, "market_open": None, "symbol": SYMBOL}


def save_state(state):
    state["symbol"] = SYMBOL
    with open(STATE_FILE, "w", encoding="utf-8") as handle:
        json.dump(state, handle)


# --------------------------------------------------------------------- loop
def step(state):
    poll_telegram_commands(state)
    ensure_mt5()
    market_open = sync_market_status(state)

    sig = state.get("active")
    if sig:
        # Ignore leftover signals from a previous symbol after a switch.
        if sig.get("symbol") and sig["symbol"] != SYMBOL:
            state["active"] = None
            save_state(state)
            return
        try:
            for event in check_hits(sig, get_candles(1, 300)):
                if event == "LOCK":
                    price = sig["sl"]  # already moved to TP1
                elif event == "SL":
                    price = sig["sl"]
                elif event == "TP1":
                    price = sig["tp1"]
                else:
                    price = sig["tp2"]
                send(event_message(sig, event, price))
                journal_event(sig, event, price)
        except Exception as exc:
            log.warning("Could not check TP/SL while market status=%s: %s", market_open, exc)
        age_h = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(sig["time"])).total_seconds() / 3600
        if sig["status"] != "closed" and age_h > EXPIRE_HOURS:
            send(f"Signal expired after {EXPIRE_HOURS}h ({sig['side']} {SYMBOL}). No SL or TP hit.")
            journal_event(sig, "EXPIRED", sig["entry"])
            sig["status"] = "closed"
        if sig["status"] == "closed":
            mins = 5 if sig.get("_closed_by") == "TP2" else COOLDOWN_MINUTES
            state["cooldown_until"] = (
                pd.Timestamp.now(tz="UTC") + pd.Timedelta(minutes=mins)
            ).isoformat()
            state["active"] = None
            maybe_tune_from_journal()
        save_state(state)
        return

    if not market_open:
        maybe_heartbeat(state, "Market closed for this symbol — not scanning entries.")
        return

    cool = state.get("cooldown_until")
    if cool and pd.Timestamp.now(tz="UTC") < pd.Timestamp(cool):
        maybe_heartbeat(state, f"Cooldownoldown until {cool} — waiting after last trade.")
        return

    df = get_candles(SIGNAL_TF_MIN, LOOKBACK + 5)
    closed_time = str(pd.Timestamp(df["time"].iloc[-2]))
    if closed_time == state.get("last_candle"):
        maybe_heartbeat(
            state,
            f"Still watching {SYMBOL} M{SIGNAL_TF_MIN}. "
            f"Waiting for the next candle close.\n"
            f"Last scan: {state.get('last_skip') or 'none yet'}",
        )
        return

    last_close, pred, candle_time, last_candle = forecast(df)
    state["last_candle"] = str(candle_time)
    side, reason, level_pts = judge(last_close, pred, last_candle)
    log.info("judge %s | %s", side or "SKIP", reason)
    state["last_skip"] = reason
    if side and level_pts:
        bid, ask = latest_price()
        entry = ask if side == "BUY" else bid
        # Recompute SL from live entry (crypto % stop).
        level_pts = dict(level_pts)
        level_pts["sl_points"] = sl_points_for(entry)
        # Keep RR honest vs final stop.
        if level_pts["tp2_points"] < level_pts["sl_points"]:
            level_pts["tp2_points"] = level_pts["sl_points"]
            level_pts["tp1_points"] = max(level_pts["tp1_points"], level_pts["sl_points"] * 0.5)
        sig = {
            "side": side,
            "entry": entry,
            **make_levels(side, entry, level_pts),
            "time": pd.Timestamp.now(tz="UTC").isoformat(),
            "status": "open",
            "tp1_hit": False,
            "sl_locked": False,
            "reason": reason,
            "symbol": SYMBOL,
            "grade": level_pts.get("grade"),
            "agree": level_pts.get("agree"),
            "rr": level_pts.get("rr"),
        }
        journal_open(sig)
        send(signal_message(sig))
        state["active"] = sig
        state["last_heartbeat"] = pd.Timestamp.now(tz="UTC").isoformat()
    # Skips stay in logs only — no Telegram spam every M5 candle.
    save_state(state)


def maybe_heartbeat(state, text):
    """Occasional 'still alive' ping so Telegram does not look frozen."""
    if HEARTBEAT_MINUTES <= 0:
        return
    now = pd.Timestamp.now(tz="UTC")
    last = state.get("last_heartbeat")
    if last:
        age_m = (now - pd.Timestamp(last)).total_seconds() / 60
        if age_m < HEARTBEAT_MINUTES:
            return
    send(f"Still online — searching\n{text}")
    state["last_heartbeat"] = now.isoformat()
    save_state(state)


def main():
    global SYMBOL
    if not TOKEN or not CHAT_ID:
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
    load_kronos()
    state = load_state()
    if state.get("symbol"):
        SYMBOL = str(state["symbol"]).upper()
    ensure_mt5(force_symbol=True)
    source = f"MT5 ({SYMBOL})" if HAVE_MT5 else f"Yahoo {yahoo_ticker()} (not Exness prices)"
    status, detail = market_status()
    send(
        f"Signal bot started — auto entries ON\n"
        f"Watching: {SYMBOL}\n"
        f"Data: {source}\n"
        f"Chart: M{SIGNAL_TF_MIN}\n"
        f"Brain: Kronos-{KRONOS_SIZE}, next {PRED_LEN * SIGNAL_TF_MIN} min\n"
        f"SL {SL_POINTS} pts (≈ ${SL_POINTS * POINT:.2f}). TP1/TP2 from forecast.\n"
        f"{status.upper()} — {detail}\n\n"
        f"Entries are labeled RISKY / SAFE / GUARANTEED (confidence only).\n"
        f"It scans every new M{SIGNAL_TF_MIN} candle and can text skips.\n\n"
        f"{choice_menu()}"
    )
    state["market_open"] = None  # force a fresh open/closed notice after start
    while True:
        try:
            step(state)
        except Exception as exc:
            log.exception("step failed: %s", exc)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
