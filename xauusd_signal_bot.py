#!/usr/bin/env python3
"""
Telegram signal bot for Exness MetaTrader.

Kronos forecasts M5/M1 candles. A judge auto-sends BUY/SELL only on a clean
setup, with fixed SL points and dynamic TPs. It never places the trade.

Switch from Telegram:
  /gold   /btc   /eth   /m1   /m5   /status   /help

BTC defaults to M1; gold and ETH default to M5. Change anytime with /m1 or /m5.

Weekend: gold is usually closed; crypto CFDs stay open. When the current
symbol closes, Telegram lists what is still open so you can pick one.
"""
import json
import logging
import os
import sys
import time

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

from journal import JOURNAL, summarize_scans, summarize_trades, to_ts  # noqa: E402

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
# Your private chat (detailed signals + commands). Keep this as your user id.
CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()
# Optional public/private channel (-100…). Gets the VIP ET card only — no lot advice.
CHANNEL_ID = str(os.getenv("TELEGRAM_CHANNEL_ID", "")).strip()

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

# Runtime-switchable chart TF. /m1 /m5 in Telegram, or defaults per symbol (BTC→M1).
SIGNAL_TF_MIN = int(os.getenv("SIGNAL_TF_MIN", "5"))
if SIGNAL_TF_MIN not in (1, 5):
    raise SystemExit("SIGNAL_TF_MIN must be 1 or 5")
LOOKBACK = int(os.getenv("LOOKBACK", "400"))
# Yahoo M1 only keeps ~7 days and sometimes returns a short first page — don't crash.
MIN_LOOKBACK = int(os.getenv("MIN_LOOKBACK", "200"))
PRED_LEN_M5 = int(os.getenv("PRED_LEN_M5", os.getenv("PRED_LEN", "8")))
PRED_LEN_M1 = int(os.getenv("PRED_LEN_M1", "20"))
PRED_LEN = PRED_LEN_M5 if SIGNAL_TF_MIN == 5 else PRED_LEN_M1
SAMPLE_COUNT = int(os.getenv("SAMPLE_COUNT", "5"))
# Default chart when you /btc /eth /gold (override later with /m1 or /m5).
DEFAULT_TF = {"gold": 5, "xau": 5, "xauusd": 5, "btc": 1, "btcusd": 1, "eth": 5, "ethusd": 5}
MIN_MOVE_POINTS = int(os.getenv("MIN_MOVE_POINTS", str(SL_POINTS)))
CRYPTO_MIN_MOVE_POINTS = int(os.getenv("CRYPTO_MIN_MOVE_POINTS", "300"))
MIN_AGREE = float(os.getenv("MIN_AGREE", "0.65"))
MIN_RR = float(os.getenv("MIN_RR", "1.0"))
# GUARANTEED = first N forecast candles all push the same way (not "8/8 by the end").
# After ~4 M5 candles the move often stalls, so we grade on that early streak.
GUARANTEED_STREAK = int(os.getenv("GUARANTEED_STREAK", "4"))
# BTC: allow RISKY + SAFE + GUARANTEED (still uses streak / agree gates).
BTC_ALLOW_RISKY = os.getenv("BTC_ALLOW_RISKY", "1").strip() not in ("0", "false", "False", "no")
BRAND_NAME = os.getenv("BRAND_NAME", "VIP ET TRADING").strip() or "VIP ET TRADING"
# Overnight: 75–90% was +avg. On M1 Kronos often prints 100% — allow that when streak is strong.
BTC_MIN_AGREE = float(os.getenv("BTC_MIN_AGREE", "0.75"))
BTC_MAX_AGREE = float(os.getenv("BTC_MAX_AGREE", "0.90"))
BTC_MIN_STREAK = int(os.getenv("BTC_MIN_STREAK", "3"))  # 3+ → 75%+ OK including 90%+/100%
BTC_SOFT_STREAK = int(os.getenv("BTC_SOFT_STREAK", "2"))  # streak 2 only inside 75–90% band
BTC_SL_PCT = float(os.getenv("BTC_SL_PCT", "0.01"))  # 1.0% — 1.5% made RR stuck at 1.0 vs M1 targets
BTC_MIN_MOVE_POINTS = int(os.getenv("BTC_MIN_MOVE_POINTS", "800"))
BTC_MIN_RR = float(os.getenv("BTC_MIN_RR", "1.0"))
# M1 last candle is noisy; strong streak skips the candle-confirm gate.
BTC_SKIP_CANDLE_IF_STREAK = os.getenv("BTC_SKIP_CANDLE_IF_STREAK", "1").strip() not in (
    "0", "false", "False", "no",
)
# Never spam Telegram with "no entry yet" skips. Only entries + TP/SL updates.
NOTIFY_SKIPS = False
HEARTBEAT_MINUTES = float(os.getenv("HEARTBEAT_MINUTES", "0"))  # 0 = no "still online" spam
# After an SL, wait before the next entry (stops chase/revenge signals).
COOLDOWN_MINUTES = float(os.getenv("COOLDOWN_MINUTES", "15"))
# After TP1, move stop UP to TP1 (lock that profit) so the trade can continue to TP2.
MOVE_SL_TO_TP1_AFTER_TP1 = os.getenv("MOVE_SL_TO_TP1_AFTER_TP1", "1").strip() not in (
    "0", "false", "False", "no",
)
# Base lot = SAFE size. GUARANTEED / RISKY scale from this (Exness usually 0.01 steps).
LOT_SIZE = float(os.getenv("LOT_SIZE", "0.02"))
LOT_MULT_GUARANTEED = float(os.getenv("LOT_MULT_GUARANTEED", "1.5"))
LOT_MULT_SAFE = float(os.getenv("LOT_MULT_SAFE", "1.0"))
LOT_MULT_RISKY = float(os.getenv("LOT_MULT_RISKY", "0.5"))
LOT_MIN = float(os.getenv("LOT_MIN", "0.01"))
# $ per 1.00 price move per 1.00 lot. Crypto CFDs on many Exness accounts ≈ 1.
USD_PER_PRICE_PER_LOT = float(os.getenv("USD_PER_PRICE_PER_LOT", "1"))

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "15"))
EXPIRE_HOURS = float(os.getenv("EXPIRE_HOURS", "4"))  # hard cap; live expire uses forecast horizon too
STALE_TICK_SECONDS = int(os.getenv("STALE_TICK_SECONDS", "180"))
STATE_FILE = os.getenv("STATE_FILE", os.path.join(BOT_DIR, "state.json"))
# Key for the open-signal state in the database. Only one bot should run per key.
BOT_INSTANCE = os.getenv("BOT_INSTANCE", "main")
SHADOW_RESOLVE_SECONDS = 60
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


def is_btc(symbol=None):
    return "BTC" in (symbol or SYMBOL).upper()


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
        "/gold  — XAUUSD (M5 by default, weekends closed)\n"
        "/btc   — BTCUSD (M1 by default, usually 24/7)\n"
        "/eth   — ETHUSD (M5 by default, usually 24/7)\n"
        f"/m1 /m5 — chart timeframe (now M{SIGNAL_TF_MIN})\n"
        "/status — current symbol + market + TF\n"
        "/stats — win rates (sent + skipped setups)\n"
        "/backtest — last backtest result\n"
        "/help"
    )


def apply_timeframe(tf_min, state=None):
    """Set M1 or M5 and matching Kronos horizon. Clears the scan cursor."""
    global SIGNAL_TF_MIN, PRED_LEN
    tf_min = int(tf_min)
    if tf_min not in (1, 5):
        raise ValueError("timeframe must be 1 or 5")
    SIGNAL_TF_MIN = tf_min
    PRED_LEN = PRED_LEN_M5 if tf_min == 5 else PRED_LEN_M1
    if state is not None:
        state["tf_min"] = tf_min
        state["last_candle"] = None
    log.info("Timeframe M%s · forecast next %s candles (~%s min)", tf_min, PRED_LEN, PRED_LEN * tf_min)


def expire_limit_hours():
    """Don't sit on a trade forever — about 3× the forecast window, capped by EXPIRE_HOURS."""
    horizon_h = (PRED_LEN * SIGNAL_TF_MIN) / 60.0
    return min(EXPIRE_HOURS, max(1.0, horizon_h * 3.0))


def cancel_active_trade(state, reason):
    """Stop monitoring an open signal (symbol/TF switch). Tell Telegram + journal."""
    sig = state.get("active")
    if not sig or sig.get("status") == "closed":
        state["active"] = None
        return
    sym = (sig.get("symbol") or SYMBOL).upper()
    try:
        if sym == SYMBOL:
            bid, ask = latest_price()
            mark = (bid if sig["side"] == "BUY" else ask) or float(sig["entry"])
        else:
            mark = float(get_candles(1, 5, symbol=sym)["close"].iloc[-1])
    except Exception:
        mark = float(sig["entry"])
    send(
        f"Stopped watching {sig['side']} {sym} ({reason})\n"
        f"Entry {fmt(sig['entry'])} → now {fmt(mark)} "
        f"(~{money(pnl_usd(sig['entry'], mark, sig['side']))} if closed here).\n"
        f"No more TP/SL alerts for that signal."
    )
    JOURNAL.trade_event(sig.get("id"), "CANCELLED", mark)
    JOURNAL.close_trade(
        sig.get("id"),
        "CANCELLED",
        points_between(sig["side"], sig["entry"], mark),
        pnl_usd(sig["entry"], mark, sig["side"]),
    )
    state["active"] = None
    log.info("Cancelled active %s %s (%s)", sig["side"], sym, reason)


def switch_timeframe(state, tf_min):
    """Telegram /m1 or /m5 — keep the symbol, change the chart."""
    tf_min = int(tf_min)
    if tf_min == SIGNAL_TF_MIN:
        send(
            f"Already on M{SIGNAL_TF_MIN} ({SYMBOL}).\n"
            f"Kronos next {PRED_LEN * SIGNAL_TF_MIN} min ({PRED_LEN} candles).\n\n"
            f"{choice_menu()}"
        )
        return
    old = SIGNAL_TF_MIN
    if state.get("active"):
        cancel_active_trade(state, f"switched chart M{old}→M{tf_min}")
    apply_timeframe(tf_min, state)
    save_state(state)
    send(
        f"Chart M{old} → M{SIGNAL_TF_MIN} on {SYMBOL}\n"
        f"Kronos next {PRED_LEN} × M{SIGNAL_TF_MIN} = {PRED_LEN * SIGNAL_TF_MIN} min\n"
        f"Scanning the next closed M{SIGNAL_TF_MIN} candle."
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


def _yahoo_download(ticker, tf_min, retries=3, min_rows=None):
    """Yahoo flakes a lot. Retry, prefer longer history, keep the best non-empty pull."""
    import yfinance as yf

    need = int(min_rows or (LOOKBACK + 5))
    attempts = []
    if tf_min <= 1:
        # 1d first used to "succeed" with ~280 bars and never try 5d/7d — lookback then crashed.
        attempts.extend([
            (f"{tf_min}m", "7d"),
            (f"{tf_min}m", "5d"),
            (f"{tf_min}m", "1d"),
        ])
    elif tf_min <= 5:
        attempts.extend([
            (f"{tf_min}m", "60d"),
            (f"{tf_min}m", "7d"),
            (f"{tf_min}m", "5d"),
            ("15m", "60d"),
        ])
    else:
        attempts.extend([(f"{tf_min}m", "60d"), (f"{tf_min}m", "730d")])

    last_err = None
    best = None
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
                if raw is None or raw.empty:
                    last_err = f"empty ({interval}/{period})"
                    time.sleep(0.8 * (attempt + 1))
                    continue
                df = _normalize_ohlcv(raw)
                if interval != f"{tf_min}m":
                    log.warning(
                        "Yahoo %s: using %s/%s fallback (wanted %sm)",
                        ticker, interval, period, tf_min,
                    )
                if best is None or len(df) > len(best):
                    best = df
                if len(df) >= need:
                    return df
                last_err = f"short ({interval}/{period} → {len(df)} bars, need {need})"
                break  # try a longer period, not the same short one again
            except Exception as exc:
                last_err = str(exc)
                time.sleep(0.8 * (attempt + 1))
    if best is not None and len(best) >= MIN_LOOKBACK:
        log.warning(
            "Yahoo %s: only %s bars (wanted %s). Using what we have.",
            ticker, len(best), need,
        )
        return best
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
        df = _yahoo_download(ticker, tf_min, min_rows=max(n, LOOKBACK + 5)).tail(n).reset_index(drop=True)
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
    default_tf = DEFAULT_TF.get(key, 5)
    if new_sym == SYMBOL and SIGNAL_TF_MIN == default_tf:
        status, detail = market_status()
        send(
            f"Already on {SYMBOL} M{SIGNAL_TF_MIN}\n"
            f"{status.upper()} — {detail}\n\n{choice_menu()}"
        )
        return

    old = SYMBOL
    old_tf = SIGNAL_TF_MIN
    if state.get("active"):
        cancel_active_trade(state, f"switched {old}→{new_sym}")
    SYMBOL = new_sym
    apply_timeframe(default_tf, state)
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
    tf_note = f"M{old_tf} → M{SIGNAL_TF_MIN}" if old_tf != SIGNAL_TF_MIN else f"M{SIGNAL_TF_MIN}"
    send(
        f"Switched {old} → {SYMBOL} ({tf_note})\n"
        f"Data: {source}\n"
        f"Chart: M{SIGNAL_TF_MIN} · Kronos next {PRED_LEN * SIGNAL_TF_MIN} min\n"
        f"1 point = {POINT} (SL {SL_POINTS} pts ≈ ${SL_POINTS * POINT:.2f} on price)\n"
        f"{status.upper()} — {detail}\n\n"
        f"Auto entries continue on {SYMBOL}. Change chart with /m1 or /m5. {hint}"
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


def _window_inputs(closed):
    x_df = closed[["open", "high", "low", "close", "volume"]].reset_index(drop=True)
    x_timestamp = pd.Series(pd.to_datetime(closed["time"], utc=True)).reset_index(drop=True)
    last_time = x_timestamp.iloc[-1]
    y_timestamp = pd.Series(
        [last_time + pd.Timedelta(minutes=SIGNAL_TF_MIN * (i + 1)) for i in range(PRED_LEN)]
    )
    return x_df, x_timestamp, y_timestamp


def forecast(df):
    """Forecast from the latest closed candles (the last row of df is still forming)."""
    closed = df.iloc[:-1].tail(LOOKBACK).reset_index(drop=True)
    if len(closed) < MIN_LOOKBACK:
        raise RuntimeError(
            f"Need at least {MIN_LOOKBACK} closed candles for Kronos, have {len(closed)} "
            f"(Yahoo M1 history is short — try /m5 or wait for more bars)"
        )
    if len(closed) < LOOKBACK:
        log.warning("Lookback short: using %s closed candles (wanted %s)", len(closed), LOOKBACK)
    x_df, x_timestamp, y_timestamp = _window_inputs(closed)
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
    return float(closed["close"].iloc[-1]), pred, x_timestamp.iloc[-1], closed.iloc[-1]


def forecast_batch(windows):
    """Forecast several closed-candle windows of LOOKBACK rows in one Kronos call."""
    inputs = [_window_inputs(w) for w in windows]
    return PREDICTOR.predict_batch(
        df_list=[i[0] for i in inputs],
        x_timestamp_list=[i[1] for i in inputs],
        y_timestamp_list=[i[2] for i in inputs],
        pred_len=PRED_LEN,
        T=1.0,
        top_p=0.9,
        sample_count=SAMPLE_COUNT,
        verbose=False,
    )


def candle_confirms(side, last_candle):
    o, c = float(last_candle["open"]), float(last_candle["close"])
    if side == "BUY":
        return c > o
    return c < o


def sl_points_for(entry):
    """Wider stops on crypto — 500 pts (~$5) was getting wicked out on ETH."""
    if is_btc():
        pct_pts = (abs(float(entry)) * BTC_SL_PCT) / POINT
        return int(max(CRYPTO_SL_POINTS_FLOOR, pct_pts, SL_POINTS))
    if is_crypto():
        pct_pts = (abs(float(entry)) * CRYPTO_SL_PCT) / POINT
        return int(max(CRYPTO_SL_POINTS_FLOOR, pct_pts, SL_POINTS))
    return SL_POINTS


def early_streak(closes, last_close, side):
    """
    Count how many forecast closes in a row, starting from candle 1, keep pushing
    the same way (each further in the trade direction than the previous close).
    """
    prev = float(last_close)
    streak = 0
    for value in closes.astype(float):
        price = float(value)
        ok = price > prev if side == "BUY" else price < prev
        if not ok:
            break
        streak += 1
        prev = price
    return streak


def grade_entry(
    agree,
    move,
    need_move,
    adverse_pts,
    max_adverse,
    rr,
    confirmed,
    sl_pts,
    streak,
    early_move,
    allow_risky=True,
    min_agree=0.55,
    min_rr=0.8,
):
    """
    Label confidence only — not a promise the trade will win.
      GUARANTEED = first GUARANTEED_STREAK forecast candles push the same way
      SAFE       = solid setup on the full horizon
      RISKY      = weak / borderline (on for BTC when BTC_ALLOW_RISKY=1)
    """
    if not confirmed or move <= 0 or rr < min_rr or agree < min_agree:
        return None

    adverse_ok_guaranteed = adverse_pts <= max(sl_pts * 0.35, need_move * 0.25)
    adverse_ok_safe = adverse_pts <= max(sl_pts * 0.7, need_move * 0.5)
    adverse_ok_risky = adverse_pts <= max_adverse * 1.15

    # Strength can come from the early push or the full-horizon end.
    strength = max(move, early_move)
    # BTC uses min_rr >= 1.0 and a wide % stop — don't demand 0.45×SL of move (often impossible on M1).
    btc_style = min_rr >= 1.0
    strength_need = need_move if btc_style else max(need_move, sl_pts * 0.45)
    early_need = need_move if btc_style else max(need_move, sl_pts * 0.6)
    safe_rr_need = min_rr if btc_style else max(1.2, min_rr)
    guaranteed_rr_need = max(1.2, min_rr) if btc_style else 1.5

    # GUARANTEED: early streak, not "still agreeing by candle 8".
    if (
        streak >= GUARANTEED_STREAK
        and early_move >= early_need
        and adverse_ok_guaranteed
        and rr >= guaranteed_rr_need
        and confirmed
    ):
        return "GUARANTEED"
    if (
        agree >= max(0.75, min_agree)
        and strength >= strength_need
        and adverse_ok_safe
        and rr >= safe_rr_need
        and confirmed
    ):
        return "SAFE"
    if (
        allow_risky
        and agree >= max(0.55, min_agree)
        and strength >= need_move * 0.6
        and adverse_ok_risky
        and rr >= min_rr
    ):
        return "RISKY"
    return None


GRADE_META = {
    "GUARANTEED": {
        "title": "GUARANTEED ENTRY",
        "mark": "🟢🟢",
        "note": f"First {GUARANTEED_STREAK} forecast candles push the same way (still not a promise).",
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


def analyze(last_close, pred, last_candle):
    """
    Score one Kronos forecast. Returns None for a flat forecast, otherwise a dict
    with the direction, metrics, levels in points, and the grade (None = skip).
    grade_if_candle is the grade it would get if the last-candle rule were off.
    """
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
        return None

    streak = early_streak(closes, last_close, side)
    # Early move = how far the first GUARANTEED_STREAK candles get (or fewer if short).
    early_n = min(GUARANTEED_STREAK, len(closes))
    early_end = float(closes.iloc[early_n - 1])
    early_move = abs(early_end - last_close) / POINT

    agree = with_it / len(closes)
    move = abs(end_pts)
    sl_pts = sl_points_for(last_close)

    # BTC: size TPs from the early streak window — the full 8-candle end often overshoots
    # and never gets hit before a reverse. ETH/gold keep the full-horizon targets.
    if is_btc():
        tp_source = max(early_move, target_pts * 0.55)
        need_move = BTC_MIN_MOVE_POINTS
        allow_risky = BTC_ALLOW_RISKY
        min_agree = BTC_MIN_AGREE
        min_rr = BTC_MIN_RR
        # Strong streak (3+): 75%+ OK even at 100%. Soft streak (2): 75–90% band (inclusive).
        mid_band = BTC_MIN_AGREE <= agree <= BTC_MAX_AGREE
        strong_ok = streak >= BTC_MIN_STREAK and agree >= BTC_MIN_AGREE
        soft_ok = streak >= BTC_SOFT_STREAK and streak < BTC_MIN_STREAK and mid_band
        if not (strong_ok or soft_ok):
            confirmed = candle_confirms(side, last_candle)
            if streak < BTC_SOFT_STREAK:
                skip = f"BTC needs {BTC_SOFT_STREAK}+ early candles same way"
            elif agree < BTC_MIN_AGREE:
                skip = f"BTC agree {agree:.0%} < {BTC_MIN_AGREE:.0%}"
            elif streak < BTC_MIN_STREAK and agree > BTC_MAX_AGREE:
                skip = (
                    f"BTC agree {agree:.0%} needs streak {BTC_MIN_STREAK}+ "
                    f"(soft streak only allows {BTC_MIN_AGREE:.0%}-{BTC_MAX_AGREE:.0%})"
                )
            else:
                skip = "BTC filters not met"
            reason = (
                f"M{SIGNAL_TF_MIN} scan | Kronos next {PRED_LEN * SIGNAL_TF_MIN} min: "
                f"{end_pts:+.0f} pts, streak {streak}/{GUARANTEED_STREAK}, "
                f"{with_it}/{len(closes)} with it ({agree:.0%}), adverse {adverse_pts:.0f}, "
                f"SL {sl_pts} pts | SKIP: {skip}"
            )
            return {
                "side": side,
                "end_pts": float(end_pts),
                "with_it": with_it,
                "agree": float(agree),
                "move": float(move),
                "adverse_pts": float(adverse_pts),
                "sl_points": float(sl_pts),
                "tp1_points": float(max(MIN_TP1_POINTS, sl_pts * 0.5)),
                "tp2_points": float(max(MIN_TP2_POINTS, sl_pts)),
                "tp3_points": float(max(MIN_TP2_POINTS, sl_pts) * 1.5),
                "rr": 0.0,
                "candle_ok": bool(confirmed),
                "grade": None,
                "grade_if_candle": None,
                "skip_reason": skip,
                "reason": reason,
                "streak": streak,
            }
    else:
        tp_source = max(target_pts, move)
        need_move = CRYPTO_MIN_MOVE_POINTS if is_crypto() else MIN_MOVE_POINTS
        allow_risky = True
        min_agree = 0.55
        min_rr = 0.8

    tp2_pts = max(tp_source, MIN_TP2_POINTS, sl_pts)
    # GUARANTEED targets sit on the early window so we take profit before the stall.
    if streak >= GUARANTEED_STREAK and early_move > 0:
        guaranteed_tp2 = max(early_move, MIN_TP2_POINTS, sl_pts * 0.9)
        # Prefer the tighter early target when it still clears a decent RR.
        if guaranteed_tp2 / sl_pts >= 1.2:
            tp2_pts = guaranteed_tp2
    tp1_pts = max(tp2_pts * 0.5, MIN_TP1_POINTS, sl_pts * 0.5)
    if tp1_pts > tp2_pts:
        tp1_pts = tp2_pts
    tp3_pts = max(tp2_pts * 1.5, tp2_pts + tp1_pts, MIN_TP2_POINTS * 1.5)
    rr = tp2_pts / sl_pts if sl_pts else 0

    max_adverse = (sl_pts * 2) if is_crypto() else max(move, sl_pts)
    raw_confirmed = candle_confirms(side, last_candle)
    # BTC M1: one noisy minute often blocks a clean streak — waive when streak is strong.
    confirmed = raw_confirmed
    if (
        is_btc()
        and BTC_SKIP_CANDLE_IF_STREAK
        and streak >= BTC_MIN_STREAK
        and not raw_confirmed
    ):
        confirmed = True
    grade_kwargs = dict(
        agree=agree,
        move=move,
        need_move=need_move,
        adverse_pts=adverse_pts,
        max_adverse=max_adverse,
        rr=rr,
        sl_pts=sl_pts,
        streak=streak,
        early_move=early_move,
        allow_risky=allow_risky,
        min_agree=min_agree,
        min_rr=min_rr,
    )
    grade = grade_entry(confirmed=confirmed, **grade_kwargs)
    grade_if_candle = grade_entry(confirmed=True, **grade_kwargs)

    candle_note = "OK" if raw_confirmed else ("WAIVED" if confirmed else "NO")
    reason = (
        f"M{SIGNAL_TF_MIN} scan | Kronos next {PRED_LEN * SIGNAL_TF_MIN} min: "
        f"{end_pts:+.0f} pts, streak {streak}/{GUARANTEED_STREAK}, "
        f"{with_it}/{len(closes)} with it ({agree:.0%}), adverse {adverse_pts:.0f}, "
        f"SL {sl_pts} pts, RR {rr:.2f}, candle {candle_note}"
    )
    if grade is None:
        if not confirmed:
            skip_reason = "last candle did not confirm"
        elif is_btc() and not allow_risky and (grade_if_candle == "RISKY" or grade is None):
            skip_reason = "not SAFE/GUARANTEED (BTC RISKY off)"
        else:
            skip_reason = "not strong enough"
        reason += f" | SKIP: {skip_reason}"
    else:
        skip_reason = None
        reason += f" | {grade} ENTRY"
    return {
        "side": side,
        "end_pts": float(end_pts),
        "with_it": with_it,
        "agree": float(agree),
        "move": float(move),
        "adverse_pts": float(adverse_pts),
        "sl_points": float(sl_pts),
        "tp1_points": float(tp1_pts),
        "tp2_points": float(tp2_pts),
        "tp3_points": float(tp3_pts),
        "rr": float(rr),
        "candle_ok": bool(confirmed),
        "grade": grade,
        "grade_if_candle": grade_if_candle,
        "skip_reason": skip_reason,
        "reason": reason,
        "streak": streak,
    }


def make_levels(side, entry, level_pts):
    direction = 1 if side == "BUY" else -1
    tp3_pts = float(level_pts.get("tp3_points") or level_pts["tp2_points"] * 1.5)
    return {
        "sl": entry - direction * level_pts["sl_points"] * POINT,
        "tp1": entry + direction * level_pts["tp1_points"] * POINT,
        "tp2": entry + direction * level_pts["tp2_points"] * POINT,
        "tp3": entry + direction * tp3_pts * POINT,
        "sl_points": level_pts["sl_points"],
        "tp1_points": level_pts["tp1_points"],
        "tp2_points": level_pts["tp2_points"],
        "tp3_points": tp3_pts,
    }


def advance_trade(t, candles):
    """
    Walk candles from t["start"] and update the trade dict in place.
    Events: TP1, LOCK (SL→TP1), TP2, LOCK2 (SL→TP2), TP3, SL.
    Monitors until SL or TP3. Safe to call repeatedly on overlapping windows.
    """
    buy = t["side"] == "BUY"
    start = to_ts(t["start"])
    lock_time = to_ts(t["lock_time"]) if t.get("lock_time") else None
    tp3 = float(t["tp3"]) if t.get("tp3") is not None else float(t["tp2"])
    events = []
    for _, candle in candles[candles["time"] >= start].iterrows():
        ct = to_ts(candle["time"])
        hi, lo = float(candle["high"]), float(candle["low"])
        tp1_hit = hi >= t["tp1"] if buy else lo <= t["tp1"]
        tp2_hit = hi >= t["tp2"] if buy else lo <= t["tp2"]
        tp3_hit = hi >= tp3 if buy else lo <= tp3
        sl_hit = lo <= t["sl"] if buy else hi >= t["sl"]
        if lock_time is not None and ct <= lock_time:
            sl_hit = False

        if (tp1_hit or tp2_hit or tp3_hit) and not t.get("tp1_hit"):
            t["tp1_hit"] = True
            events.append("TP1")
            if MOVE_SL_TO_TP1_AFTER_TP1 and not t.get("sl_locked"):
                t["sl"] = float(t["tp1"])
                t["sl_locked"] = True
                t["lock_time"] = ct.isoformat()
                lock_time = ct
                sl_hit = False
                events.append("LOCK")

        if (tp2_hit or tp3_hit) and not t.get("tp2_hit"):
            t["tp2_hit"] = True
            events.append("TP2")
            if MOVE_SL_TO_TP1_AFTER_TP1:
                t["sl"] = float(t["tp2"])
                t["sl_locked"] = True
                t["lock_time"] = ct.isoformat()
                lock_time = ct
                sl_hit = False
                events.append("LOCK2")

        if tp3_hit:
            events.append("TP3")
            t.update(status="closed", exit_reason="TP3", exit=tp3, exit_time=ct.isoformat())
            break
        if sl_hit:
            events.append("SL")
            t.update(status="closed", exit_reason="SL", exit=float(t["sl"]), exit_time=ct.isoformat())
            break
    return events


def outcome_of(t):
    """TP3, TP2_LOCK, TP1_LOCK, or SL."""
    if t.get("exit_reason") == "TP3":
        return "TP3"
    if t.get("exit_reason") == "TP2":
        return "TP2"
    if t.get("tp2_hit") and t.get("sl_locked"):
        return "TP2_LOCK"
    return "TP1_LOCK" if t.get("sl_locked") else "SL"


def points_between(side, entry, exit_price):
    direction = 1 if side == "BUY" else -1
    return (float(exit_price) - float(entry)) / POINT * direction


def settle(t, candles, expired):
    """
    Run a fresh trade dict over candles. Returns the outcome fields, or None if
    it is still open and not yet expired. Expired trades are marked to market.
    """
    advance_trade(t, candles)
    start = to_ts(t["start"])
    if t.get("status") == "closed":
        exit_at = to_ts(t["exit_time"])
        return {
            "outcome": outcome_of(t),
            "tp1_hit": bool(t.get("tp1_hit")),
            "exit_price": t["exit"],
            "exit_at": exit_at,
            "result_pts": points_between(t["side"], t["entry"], t["exit"]),
            "minutes_held": (exit_at - start).total_seconds() / 60,
        }
    if not expired:
        return None
    after = candles[candles["time"] >= start]
    if after.empty:
        return {"outcome": "UNRESOLVED"}
    last = after.iloc[-1]
    return {
        "outcome": "EXPIRED",
        "tp1_hit": bool(t.get("tp1_hit")),
        "exit_price": float(last["close"]),
        "exit_at": to_ts(last["time"]),
        "result_pts": points_between(t["side"], t["entry"], float(last["close"])),
        "minutes_held": (to_ts(last["time"]) - start).total_seconds() / 60,
    }


def scan_row(a, entry, bar_time, source, run_id=None, taken=False):
    """One row for the scans table: the setup plus its would-be levels."""
    levels = make_levels(a["side"], entry, a)
    return {
        "source": source,
        "run_id": run_id,
        "symbol": SYMBOL,
        "tf_min": SIGNAL_TF_MIN,
        "pred_len": PRED_LEN,
        "bar_time": to_ts(bar_time),
        "start_at": to_ts(bar_time) + pd.Timedelta(minutes=SIGNAL_TF_MIN),
        "side": a["side"],
        "entry": float(entry),
        "sl": levels["sl"],
        "tp1": levels["tp1"],
        "tp2": levels["tp2"],
        "sl_points": a["sl_points"],
        "tp1_points": a["tp1_points"],
        "tp2_points": a["tp2_points"],
        "end_pts": a["end_pts"],
        "agree": a["agree"],
        "adverse_pts": a["adverse_pts"],
        "move_pts": a["move"],
        "rr": a["rr"],
        "candle_ok": a["candle_ok"],
        "grade": a["grade"],
        "grade_if_candle": a["grade_if_candle"],
        "skip_reason": a["skip_reason"],
        "taken": taken,
    }


def trade_from_row(row):
    return {
        "side": row["side"],
        "entry": float(row["entry"]),
        "sl": float(row["sl"]),
        "tp1": float(row["tp1"]),
        "tp2": float(row["tp2"]),
        "start": to_ts(row["start_at"]),
    }


# ------------------------------------------------------------------ journal
def stats_text(days=14):
    since = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)
    trades = JOURNAL.fetch_df(
        "SELECT * FROM trades WHERE symbol=%s AND outcome IS NOT NULL AND outcome <> 'open' "
        "AND opened_at >= %s",
        (SYMBOL, since),
    )
    scans = JOURNAL.fetch_df(
        "SELECT * FROM scans WHERE source='live' AND symbol=%s AND start_at >= %s",
        (SYMBOL, since),
    )
    return (
        f"{SYMBOL} — last {days} days ({JOURNAL.describe()})\n\n"
        + summarize_trades(trades)
        + "\n\n"
        + summarize_scans(scans, "Every scan incl. skipped (what would have happened):")
    )


def backtest_text():
    run = JOURNAL.latest_backtest(SYMBOL) or JOURNAL.latest_backtest()
    if not run:
        return "No backtest saved yet. On your PC run:  python backtest.py --days 14"
    return run["summary"]


def resolve_shadow_scans(state, force=False):
    """Fill in the would-be outcome of past live scans, taken or skipped."""
    now = pd.Timestamp.now(tz="UTC")
    last = state.get("shadow_resolved_at")
    if not force and last and (now - pd.Timestamp(last)).total_seconds() < SHADOW_RESOLVE_SECONDS:
        return
    state["shadow_resolved_at"] = now.isoformat()
    pending = JOURNAL.pending_scans("live", SYMBOL)
    if not pending:
        return
    try:
        candles = get_candles(SIGNAL_TF_MIN, LOOKBACK + 5)
    except Exception as exc:
        log.debug("Shadow resolve skipped: %s", exc)
        return
    # Drop the candle that is still forming.
    candles = candles.iloc[:-1]
    first_bar = to_ts(candles["time"].iloc[0])
    for row in pending:
        start = to_ts(row["start_at"])
        expired = now - start > pd.Timedelta(hours=EXPIRE_HOURS)
        if start < first_bar:
            if expired:
                JOURNAL.resolve_scan(row["id"], {"outcome": "UNRESOLVED"})
            continue
        horizon = candles[candles["time"] < start + pd.Timedelta(hours=EXPIRE_HOURS)]
        result = settle(trade_from_row(row), horizon, expired)
        if result:
            JOURNAL.resolve_scan(row["id"], result)


def maybe_tune_from_journal():
    """
    Soft learning: if GUARANTEED win rate is poor, raise the bar in-process.
    Does not retrain Kronos — only our grade gates.
    """
    global MIN_AGREE
    rows = JOURNAL.safe(
        "SELECT outcome FROM trades WHERE grade='GUARANTEED' AND outcome IN ('TP3','TP2','TP2_LOCK','TP1_LOCK','SL')",
        fetch=True,
    )
    wins = sum(1 for r in rows if r["outcome"] in ("TP3", "TP2", "TP2_LOCK", "TP1_LOCK"))
    total = len(rows)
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
def send_to(chat_id, text):
    if not TOKEN or not chat_id:
        log.warning("Telegram is not configured. Would send:\n%s", text)
        return
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if not response.ok:
            log.error("Telegram error %s → %s: %s", response.status_code, chat_id, response.text)
    except requests.RequestException as exc:
        log.error("Telegram send failed: %s", exc)


def send(text):
    """Owner-only (commands, status, market notes). Never posts to the channel."""
    send_to(CHAT_ID, text)


def send_signal_alert(sig):
    """Detailed card → you; VIP ET card → channel (if set)."""
    send_to(CHAT_ID, owner_signal_message(sig))
    if CHANNEL_ID:
        send_to(CHANNEL_ID, channel_signal_message(sig))


def send_event_alert(sig, event, price):
    send_to(CHAT_ID, owner_event_message(sig, event, price))
    if CHANNEL_ID:
        send_to(CHANNEL_ID, channel_event_message(sig, event, price))


def fmt(price):
    return f"{price:.{DIGITS}f}"


def price_move_usd(entry, exit_price, side):
    """Signed $ move on the quote (ETH/BTC/XAU priced in USD)."""
    direction = 1 if side == "BUY" else -1
    return (float(exit_price) - float(entry)) * direction


def suggested_lot(grade):
    """Pick lot from grade. LOT_SIZE = SAFE; GUARANTEED bigger, RISKY smaller."""
    mult = {
        "GUARANTEED": LOT_MULT_GUARANTEED,
        "SAFE": LOT_MULT_SAFE,
        "RISKY": LOT_MULT_RISKY,
    }.get(grade or "SAFE", LOT_MULT_SAFE)
    lot = LOT_SIZE * mult
    # Exness micro step
    lot = max(LOT_MIN, round(lot + 1e-9, 2))
    return lot


def lot_of(sig):
    if sig.get("lot") is not None:
        return float(sig["lot"])
    return suggested_lot(sig.get("grade"))


def pnl_usd(entry, exit_price, side, lot=None):
    """Estimated account $ at the given lot (defaults to SAFE LOT_SIZE)."""
    move = price_move_usd(entry, exit_price, side)
    return move * USD_PER_PRICE_PER_LOT * float(lot if lot is not None else LOT_SIZE)


def money(n):
    sign = "+" if n >= 0 else ""
    return f"{sign}${n:.2f}"


def pts_from_entry(sig, level_price):
    return abs(float(level_price) - float(sig["entry"])) / POINT


def owner_signal_message(sig):
    """Private DM: full judge detail + suggested lot for this grade."""
    grade = sig.get("grade") or "SAFE"
    meta = GRADE_META.get(grade, GRADE_META["SAFE"])
    side = sig["side"]
    sym = sig.get("symbol") or SYMBOL
    side_mark = "🟢" if side == "BUY" else "🔴"
    lot = lot_of(sig)
    tp3 = sig.get("tp3", sig["tp2"])
    tp1_usd = pnl_usd(sig["entry"], sig["tp1"], side, lot)
    tp2_usd = pnl_usd(sig["entry"], sig["tp2"], side, lot)
    tp3_usd = pnl_usd(sig["entry"], tp3, side, lot)
    sl_usd = pnl_usd(sig["entry"], sig["sl"], side, lot)
    tp1_pts = float(sig.get("tp1_points") or pts_from_entry(sig, sig["tp1"]))
    tp2_pts = float(sig.get("tp2_points") or pts_from_entry(sig, sig["tp2"]))
    tp3_pts = float(sig.get("tp3_points") or pts_from_entry(sig, tp3))
    sl_pts = float(sig.get("sl_points") or pts_from_entry(sig, sig["sl"]))
    return (
        f"{meta['mark']} {meta['title']}\n"
        f"{side_mark} {side} {sym}  (auto · M{SIGNAL_TF_MIN})\n"
        f"{meta['note']}\n"
        f"{sig.get('reason') or ''}\n"
        f"📦 Suggested lot: {lot:.2f}  ({grade} · base SAFE={LOT_SIZE:.2f})\n"
        f"Entry: {fmt(sig['entry'])}\n"
        f"SL:  {fmt(sig['sl'])}  ({sl_pts:.0f} pts)  risk ~{money(sl_usd)} @ {lot:.2f} lot\n"
        f"TP1: {fmt(sig['tp1'])}  ({tp1_pts:.0f} pts)  ~{money(tp1_usd)} @ {lot:.2f} lot\n"
        f"TP2: {fmt(sig['tp2'])}  ({tp2_pts:.0f} pts)  ~{money(tp2_usd)} @ {lot:.2f} lot\n"
        f"TP3: {fmt(tp3)}  ({tp3_pts:.0f} pts)  ~{money(tp3_usd)} @ {lot:.2f} lot\n"
        f"After TP1, SL → TP1. After TP2, SL → TP2. Monitored until SL or TP3."
    )


def channel_signal_message(sig):
    """Public channel card — VIP ET style (not a clone of other rooms)."""
    side = sig["side"]
    sym = sig.get("symbol") or SYMBOL
    arrow = "▲ BUY" if side == "BUY" else "▼ SELL"
    side_dot = "●" if side == "BUY" else "○"
    tp1_pts = float(sig.get("tp1_points") or pts_from_entry(sig, sig["tp1"]))
    tp2_pts = float(sig.get("tp2_points") or pts_from_entry(sig, sig["tp2"]))
    tp3_pts = float(sig.get("tp3_points") or pts_from_entry(sig, sig.get("tp3", sig["tp2"])))
    sl_pts = float(sig.get("sl_points") or pts_from_entry(sig, sig["sl"]))
    tp3 = sig.get("tp3", sig["tp2"])
    return (
        f"✦ {BRAND_NAME}\n"
        f"━━━━━━━━━━━━━━\n"
        f"{side_dot} {arrow}  ·  {sym}  ·  M{SIGNAL_TF_MIN}\n\n"
        f"▸ Entry   {fmt(sig['entry'])}\n"
        f"▸ Stop    {fmt(sig['sl'])}\n"
        f"▸ TP1     {fmt(sig['tp1'])}\n"
        f"▸ TP2     {fmt(sig['tp2'])}\n"
        f"▸ TP3     {fmt(tp3)}\n\n"
        f"Δ Points\n"
        f"  TP1  +{tp1_pts:.0f}   TP2  +{tp2_pts:.0f}   TP3  +{tp3_pts:.0f}\n"
        f"  SL   −{sl_pts:.0f}\n\n"
        f"Live until Stop or TP3.\n"
        f"━━━━━━━━━━━━━━\n"
        f"{BRAND_NAME}"
    )


def owner_event_message(sig, event, price):
    side, sym = sig["side"], sig.get("symbol") or SYMBOL
    lot = lot_of(sig)
    gained = pnl_usd(sig["entry"], price, side, lot)
    pts = points_between(side, sig["entry"], price)
    if event == "TP1":
        return (
            f"TP1 hit ({side} {sym}) at {fmt(price)} (+{pts:.0f} pts)\n"
            f"Locked ~{money(gained)} @ {lot:.2f} lot\n"
            f"Continuing toward TP2 / TP3."
        )
    if event == "LOCK":
        return (
            f"SL moved to TP1 ({fmt(price)}) — profit locked\n"
            f"Move your stop to {fmt(price)} in MT5.\n"
            f"Floating lock ~{money(gained)} @ {lot:.2f} lot. Watching TP2 / TP3."
        )
    if event == "TP2":
        return (
            f"TP2 hit ({side} {sym}) at {fmt(price)} (+{pts:.0f} pts)\n"
            f"Locked ~{money(gained)} @ {lot:.2f} lot\n"
            f"Continuing toward TP3."
        )
    if event == "LOCK2":
        return (
            f"SL moved to TP2 ({fmt(price)}) — profit locked\n"
            f"Move your stop to {fmt(price)} in MT5.\n"
            f"Floating lock ~{money(gained)} @ {lot:.2f} lot. Watching TP3."
        )
    if event == "TP3":
        return (
            f"TP3 hit ({side} {sym}) at {fmt(price)} (+{pts:.0f} pts)\n"
            f"Closed ~{money(gained)} @ {lot:.2f} lot\n"
            f"Signal closed."
        )
    if event == "SL":
        label = "breakeven/lock" if sig.get("sl_locked") or sig.get("tp1_hit") else "stop"
        return (
            f"SL hit ({side} {sym}) at {fmt(price)} ({label}) ({pts:+.0f} pts)\n"
            f"Result ~{money(gained)} @ {lot:.2f} lot\n"
            f"Signal closed."
        )
    return f"{event} ({side} {sym}) at {fmt(price)} ~{money(gained)} @ {lot:.2f} lot"


def channel_event_message(sig, event, price):
    side, sym = sig["side"], sig.get("symbol") or SYMBOL
    pts = points_between(side, sig["entry"], price)
    head = f"✦ {BRAND_NAME} · {sym} {side}"
    if event == "TP1":
        return (
            f"{head}\n"
            f"✓ TP1 @ {fmt(price)}  (+{pts:.0f})\n"
            f"Stop → TP1 · running to TP2 / TP3\n"
            f"━━━━━━━━━━━━━━"
        )
    if event == "LOCK":
        return (
            f"{head}\n"
            f"⧉ Stop locked @ TP1 ({fmt(price)})\n"
            f"Watching TP2 / TP3\n"
            f"━━━━━━━━━━━━━━"
        )
    if event == "TP2":
        return (
            f"{head}\n"
            f"✓ TP2 @ {fmt(price)}  (+{pts:.0f})\n"
            f"Stop → TP2 · running to TP3\n"
            f"━━━━━━━━━━━━━━"
        )
    if event == "LOCK2":
        return (
            f"{head}\n"
            f"⧉ Stop locked @ TP2 ({fmt(price)})\n"
            f"Watching TP3\n"
            f"━━━━━━━━━━━━━━"
        )
    if event == "TP3":
        return (
            f"{head}\n"
            f"★ TP3 @ {fmt(price)}  (+{pts:.0f})\n"
            f"Trade closed\n"
            f"━━━━━━━━━━━━━━"
        )
    if event == "SL":
        label = "lock" if sig.get("sl_locked") or sig.get("tp1_hit") else "stop"
        return (
            f"{head}\n"
            f"✕ Stop hit @ {fmt(price)} ({label})\n"
            f"Trade closed\n"
            f"━━━━━━━━━━━━━━"
        )
    return f"{head}\n{event} @ {fmt(price)}\n━━━━━━━━━━━━━━"


# Back-compat aliases used elsewhere if any
signal_message = owner_signal_message
event_message = owner_event_message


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
        elif cmd in ("/m1", "/1", "/tf1"):
            switch_timeframe(state, 1)
        elif cmd in ("/m5", "/5", "/tf5"):
            switch_timeframe(state, 5)
        elif cmd in ("/status", "/now"):
            status, detail = market_status()
            alts = open_alternatives()
            extra = ""
            if alts:
                extra = "\nAlso open: " + ", ".join(f"/{k} ({s})" for k, s, _ in alts)
            active = state.get("active")
            if active:
                age_m = (
                    pd.Timestamp.now(tz="UTC") - pd.Timestamp(active["time"])
                ).total_seconds() / 60
                lot = active.get("lot") or suggested_lot(active.get("grade"))
                tp3 = active.get("tp3", active.get("tp2"))
                active_txt = (
                    f"{active['side']} {active.get('symbol') or SYMBOL} "
                    f"{active.get('grade') or ''} from {fmt(active['entry'])}\n"
                    f"Lot {float(lot):.2f} · SL {fmt(active['sl'])} · "
                    f"TP1 {fmt(active['tp1'])} · TP2 {fmt(active['tp2'])} · TP3 {fmt(tp3)}\n"
                    f"Open {age_m:.0f} min · expires ~{expire_limit_hours():.1f}h · monitoring ON"
                )
            else:
                active_txt = "none"
            send(
                f"Watching {SYMBOL} · M{SIGNAL_TF_MIN}\n"
                f"Kronos next {PRED_LEN * SIGNAL_TF_MIN} min ({PRED_LEN} candles)\n"
                f"{status.upper()} — {detail}\n"
                f"Active signal: {active_txt}"
                f"{extra}\n\n{choice_menu()}"
            )
        elif cmd in ("/help", "/start", "/symbols", "/menu"):
            send(
                choice_menu()
                + "\n\nThe bot only texts a BUY/SELL when a clean setup appears. "
                f"It scans each new M{SIGNAL_TF_MIN} candle. "
                "BTC starts on /m1; gold and ETH on /m5. Send /status anytime."
            )
        elif cmd in ("/why", "/last"):
            last = state.get("last_skip") or f"No scan yet — waiting for the next closed M{SIGNAL_TF_MIN} candle."
            send(f"Last scan on {SYMBOL} M{SIGNAL_TF_MIN}:\n{last}")
        elif cmd in ("/stats", "/journal", "/db"):
            resolve_shadow_scans(state, force=True)
            send(stats_text())
        elif cmd in ("/backtest", "/bt"):
            send(backtest_text())


# -------------------------------------------------------------------- state
STATE_KEY = f"state:{BOT_INSTANCE}"


def load_state():
    """The database copy wins so a Railway redeploy keeps the open signal."""
    raw = JOURNAL.get_state(STATE_KEY)
    if raw is None:
        try:
            with open(STATE_FILE, encoding="utf-8") as handle:
                raw = handle.read()
        except FileNotFoundError:
            raw = None
    try:
        state = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        state = None
    return state or {"active": None, "last_candle": None, "market_open": None, "symbol": SYMBOL}


def save_state(state):
    state["symbol"] = SYMBOL
    state["tf_min"] = SIGNAL_TF_MIN
    raw = json.dumps(state)
    JOURNAL.set_state(STATE_KEY, raw)
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as handle:
            handle.write(raw)
    except OSError:
        pass


# --------------------------------------------------------------------- loop
def step(state):
    poll_telegram_commands(state)
    ensure_mt5()
    market_open = sync_market_status(state)
    resolve_shadow_scans(state)

    sig = state.get("active")
    if sig:
        # Leftover from a prior symbol — close it properly (do not silent-drop).
        if sig.get("symbol") and sig["symbol"] != SYMBOL:
            cancel_active_trade(state, f"symbol is now {SYMBOL}")
            save_state(state)
            return
        sig.setdefault(
            "start", (pd.Timestamp(sig["time"]).floor("min") + pd.Timedelta(minutes=1)).isoformat()
        )
        try:
            # Always watch on M1 so TP/SL can fire between signal-TF candles.
            m1 = get_candles(1, 400)
            events = advance_trade(sig, m1)
            if events:
                for event in events:
                    price = {
                        "TP1": sig["tp1"],
                        "LOCK": sig["sl"],
                        "TP2": sig["tp2"],
                        "LOCK2": sig["sl"],
                        "TP3": sig.get("tp3", sig["tp2"]),
                    }.get(event, sig["sl"])
                    send_event_alert(sig, event, price)
                    JOURNAL.trade_event(sig.get("id"), event, price, sl=sig["sl"])
            else:
                last = m1.iloc[-1]
                last_px = float(last["close"])
                to_tp1 = abs(sig["tp1"] - last_px) / POINT
                to_sl = abs(sig["sl"] - last_px) / POINT
                log.info(
                    "watching %s %s entry=%s last=%s | %.0f pts to TP1 · %.0f pts to SL · age %.0f min",
                    sig["side"],
                    sig.get("symbol") or SYMBOL,
                    fmt(sig["entry"]),
                    fmt(last_px),
                    to_tp1,
                    to_sl,
                    (pd.Timestamp.now(tz="UTC") - pd.Timestamp(sig["time"])).total_seconds() / 60,
                )
        except Exception as exc:
            log.warning("Could not check TP/SL while market status=%s: %s", market_open, exc)
        age_h = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(sig["time"])).total_seconds() / 3600
        limit_h = expire_limit_hours()
        if sig["status"] != "closed" and age_h > limit_h:
            bid, ask = (None, None)
            try:
                bid, ask = latest_price()
            except Exception:
                pass
            mark = (bid if sig["side"] == "BUY" else ask) or sig["entry"]
            send(
                f"Signal expired after {limit_h:.1f}h ({sig['side']} {SYMBOL}). TP3/SL not hit.\n"
                f"Price now {fmt(mark)} (~{money(pnl_usd(sig['entry'], mark, sig['side']))} if closed here)."
            )
            JOURNAL.trade_event(sig.get("id"), "EXPIRED", mark)
            sig.update(status="closed", exit_reason="EXPIRED", exit=float(mark))
        if sig["status"] == "closed":
            outcome = "EXPIRED" if sig.get("exit_reason") == "EXPIRED" else outcome_of(sig)
            JOURNAL.close_trade(
                sig.get("id"),
                outcome,
                points_between(sig["side"], sig["entry"], sig["exit"]),
                pnl_usd(sig["entry"], sig["exit"], sig["side"]),
            )
            mins = 5 if outcome in ("TP2", "TP3") else COOLDOWN_MINUTES
            state["cooldown_until"] = (
                pd.Timestamp.now(tz="UTC") + pd.Timedelta(minutes=mins)
            ).isoformat()
            state["active"] = None
            maybe_tune_from_journal()
        save_state(state)

    if not market_open:
        maybe_heartbeat(state, "Market closed for this symbol — not scanning entries.")
        return

    cool = state.get("cooldown_until")
    cooling = bool(cool and pd.Timestamp.now(tz="UTC") < pd.Timestamp(cool))
    scan(state, allow_entry=not state.get("active") and not cooling)


def scan(state, allow_entry):
    """
    Forecast each new closed candle and record it in the scans table. Only sends
    a signal when allow_entry (no open trade, no cooldown) and it is graded.
    """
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

    try:
        last_close, pred, candle_time, last_candle = forecast(df)
    except RuntimeError as exc:
        # Yahoo M1 short history used to spam ERROR every 15s — wait quietly.
        log.warning("scan paused: %s", exc)
        state["last_skip"] = str(exc)
        save_state(state)
        return
    state["last_candle"] = str(candle_time)
    a = analyze(last_close, pred, last_candle)
    reason = a["reason"] if a else "Kronos forecast is flat"
    taken = bool(a and a["grade"] and allow_entry)
    if a and a["grade"] and not allow_entry:
        reason += " (not sent: trade open or cooldown)"
    log.info("judge %s | %s", a["side"] if taken else "SKIP", reason)
    state["last_skip"] = reason
    scan_id = None
    if a:
        # Shadow copy priced at the candle close, so taken and skipped setups compare fairly.
        scan_id = JOURNAL.record_scan(scan_row(a, last_close, candle_time, "live", taken=taken))
    if taken:
        side = a["side"]
        bid, ask = latest_price()
        entry = ask if side == "BUY" else bid
        # Recompute SL from live entry (crypto % stop).
        level_pts = dict(a)
        level_pts["sl_points"] = sl_points_for(entry)
        # Keep RR honest vs final stop.
        if level_pts["tp2_points"] < level_pts["sl_points"]:
            level_pts["tp2_points"] = level_pts["sl_points"]
            level_pts["tp1_points"] = max(level_pts["tp1_points"], level_pts["sl_points"] * 0.5)
        level_pts["tp3_points"] = max(
            float(level_pts.get("tp3_points") or 0),
            level_pts["tp2_points"] * 1.5,
            level_pts["tp2_points"] + level_pts["tp1_points"],
        )
        now = pd.Timestamp.now(tz="UTC")
        grade = a["grade"]
        lot = suggested_lot(grade)
        sig = {
            "side": side,
            "entry": entry,
            **make_levels(side, entry, level_pts),
            "time": now.isoformat(),
            "start": (now.floor("min") + pd.Timedelta(minutes=1)).isoformat(),
            "status": "open",
            "tp1_hit": False,
            "tp2_hit": False,
            "sl_locked": False,
            "reason": reason,
            "symbol": SYMBOL,
            "grade": grade,
            "lot": lot,
            "agree": a["agree"],
            "rr": a["rr"],
            "scan_id": scan_id,
        }
        JOURNAL.open_trade(sig)
        send_signal_alert(sig)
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
    try:
        JOURNAL.connect()
        journal_note = JOURNAL.describe()
    except Exception as exc:
        log.error("Journal connect failed (%s): %s", JOURNAL.describe(), exc)
        journal_note = f"{JOURNAL.describe()} — NOT CONNECTED, check DATABASE_URL"
    load_kronos()
    state = load_state()
    if state.get("symbol"):
        SYMBOL = str(state["symbol"]).upper()
    # Restore chart TF: saved state wins, else BTC→M1 / others→env default.
    if state.get("tf_min") in (1, 5):
        apply_timeframe(state["tf_min"], state)
    elif is_btc():
        apply_timeframe(1, state)
    ensure_mt5(force_symbol=True)
    source = f"MT5 ({SYMBOL})" if HAVE_MT5 else f"Yahoo {yahoo_ticker()} (not Exness prices)"
    status, detail = market_status()
    active = state.get("active")
    resumed = f"Resumed open {active['side']} from {fmt(active['entry'])}\n" if active else ""
    send(
        f"Signal bot started — auto entries ON\n"
        f"Watching: {SYMBOL}\n"
        f"Data: {source}\n"
        f"Chart: M{SIGNAL_TF_MIN}\n"
        f"Brain: Kronos-{KRONOS_SIZE}, next {PRED_LEN * SIGNAL_TF_MIN} min\n"
        f"Journal: {journal_note}\n"
        f"{resumed}"
        f"{status.upper()} — {detail}\n\n"
        f"Entries are labeled RISKY / SAFE / GUARANTEED (confidence only).\n"
        f"Private DM = detailed + suggested lot. "
        f"Channel = VIP ET card{' ON' if CHANNEL_ID else ' (set TELEGRAM_CHANNEL_ID)'}.\n"
        f"Only entries and trade updates are texted. /stats = win rates, /backtest = last test.\n\n"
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
