#!/usr/bin/env python3
"""
XAU/USD Telegram signal bot.

Kronos forecasts the next 15-minute candles. A small judge accepts that
forecast only when the direction is clear. The bot then sends BUY or SELL
with a fixed stop and two take-profits. It never places the trade.

Data:
  MetaTrader 5, if the terminal is open and logged into Exness.
  Otherwise Yahoo gold futures (GC=F), which will not match Exness exactly.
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

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
SYMBOL = os.getenv("SYMBOL", "XAUUSD")  # Exness name in Market Watch, often XAUUSDm
POINT = float(os.getenv("POINT_SIZE", "0.01"))
DIGITS = int(os.getenv("PRICE_DIGITS", "2"))

SL_POINTS = int(os.getenv("SL_POINTS", "500"))  # fixed risk distance
# TP is dynamic from Kronos. These are floors so a tiny forecast still has usable targets.
MIN_TP1_POINTS = int(os.getenv("MIN_TP1_POINTS", "500"))
MIN_TP2_POINTS = int(os.getenv("MIN_TP2_POINTS", "1000"))

# M5 by default. Set SIGNAL_TF_MIN=1 for M1 (noisier, more CPU).
SIGNAL_TF_MIN = int(os.getenv("SIGNAL_TF_MIN", "5"))
if SIGNAL_TF_MIN not in (1, 5):
    raise SystemExit("SIGNAL_TF_MIN must be 1 or 5")
LOOKBACK = int(os.getenv("LOOKBACK", "400"))
# Horizon ~1 hour on M5 (12 bars) or ~30 minutes on M1 (30 bars).
PRED_LEN = int(os.getenv("PRED_LEN", "12" if SIGNAL_TF_MIN == 5 else "30"))
SAMPLE_COUNT = int(os.getenv("SAMPLE_COUNT", "5"))
# "Perfect" entry bar: forecast must clear this move and agreement.
MIN_MOVE_POINTS = int(os.getenv("MIN_MOVE_POINTS", str(SL_POINTS)))
MIN_AGREE = float(os.getenv("MIN_AGREE", "0.75"))
MIN_RR = float(os.getenv("MIN_RR", "1.0"))  # predicted TP2 distance / SL distance

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "15"))
EXPIRE_HOURS = float(os.getenv("EXPIRE_HOURS", "4"))
# If the last Exness tick is older than this, treat gold as closed (weekends / daily break).
STALE_TICK_SECONDS = int(os.getenv("STALE_TICK_SECONDS", "180"))
STATE_FILE = os.getenv("STATE_FILE", os.path.join(BOT_DIR, "state.json"))
KRONOS_REPO = os.getenv("KRONOS_REPO", os.path.join(BOT_DIR, "Kronos"))
KRONOS_SIZE = os.getenv("KRONOS_SIZE", "mini").strip().lower()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("xau-bot")

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

HAVE_MT5 = False
PREDICTOR = None
_mt5_warned = False


# --------------------------------------------------------------------- data
def ensure_mt5():
    """Connect to a running MetaTrader terminal and read the symbol's point size."""
    global HAVE_MT5, POINT, DIGITS, _mt5_warned
    if HAVE_MT5:
        return True
    if mt5 is None:
        return False
    if not mt5.initialize():
        if not _mt5_warned:
            log.warning("MT5 is not open (%s). Prices will come from Yahoo until it is.", mt5.last_error())
            _mt5_warned = True
        return False
    if not mt5.symbol_select(SYMBOL, True):
        log.error("Symbol %s is not in Market Watch.", SYMBOL)
        return False
    info = mt5.symbol_info(SYMBOL)
    if info is None:
        log.error("Symbol %s was not found. Use the exact Exness name.", SYMBOL)
        return False
    POINT = float(info.point)
    DIGITS = int(info.digits)
    HAVE_MT5 = True
    log.info("MT5 connected. %s point=%s digits=%s", SYMBOL, POINT, DIGITS)
    return True


def get_candles(tf_min, n=200):
    """Candles with time (UTC), open, high, low, close, volume."""
    if HAVE_MT5:
        tf = {1: mt5.TIMEFRAME_M1, 5: mt5.TIMEFRAME_M5, 15: mt5.TIMEFRAME_M15}[tf_min]
        rates = mt5.copy_rates_from_pos(SYMBOL, tf, 0, n)
        if rates is None or len(rates) == 0:
            raise RuntimeError(f"MT5 returned no candles for {SYMBOL}")
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df["volume"] = df["tick_volume"] if "tick_volume" in df.columns else 0.0
    else:
        import yfinance as yf
        raw = yf.download(
            "GC=F",
            interval=f"{tf_min}m",
            period="60d" if tf_min >= 15 else "5d",
            progress=False,
            auto_adjust=True,
        )
        if raw.empty:
            raise RuntimeError("Yahoo returned no candles (market closed?)")
        raw.columns = [c[0] if isinstance(c, tuple) else c for c in raw.columns]
        raw = raw.rename(columns=str.lower).reset_index()
        raw = raw.rename(columns={raw.columns[0]: "time"})
        df = raw
        df["time"] = pd.to_datetime(df["time"], utc=True)
        if "volume" not in df.columns:
            df["volume"] = 0.0
    cols = ["time", "open", "high", "low", "close", "volume"]
    return df[cols].dropna().tail(n).reset_index(drop=True)


def latest_price():
    """(bid, ask). Yahoo has no spread, so both are the last close."""
    if HAVE_MT5:
        tick = mt5.symbol_info_tick(SYMBOL)
        if tick is None:
            raise RuntimeError(f"No tick for {SYMBOL}")
        return float(tick.bid), float(tick.ask)
    price = float(get_candles(1, 5)["close"].iloc[-1])
    return price, price


def market_status():
    """
    Return (is_open, detail).
    Prefers MetaTrader: trade disabled, or last tick older than STALE_TICK_SECONDS.
    Without MT5, uses the age of the last Yahoo candle.
    """
    now = pd.Timestamp.now(tz="UTC")
    if HAVE_MT5:
        info = mt5.symbol_info(SYMBOL)
        if info is None:
            return False, f"{SYMBOL} not found in MetaTrader"
        # 0 = SYMBOL_TRADE_MODE_DISABLED
        if getattr(info, "trade_mode", None) == 0:
            return False, f"{SYMBOL} trading disabled in MetaTrader"
        tick = mt5.symbol_info_tick(SYMBOL)
        if tick is None or not tick.time:
            return False, f"No live tick for {SYMBOL}"
        age = (now - pd.Timestamp(tick.time, unit="s", tz="UTC")).total_seconds()
        if age > STALE_TICK_SECONDS:
            mins = int(age // 60)
            return False, f"Market closed — last {SYMBOL} tick was {mins} min ago"
        return True, f"Market open — last tick {int(age)}s ago (bid {tick.bid})"

    try:
        candles = get_candles(1, 5)
    except RuntimeError as exc:
        return False, f"Market closed — {exc}"
    last = pd.Timestamp(candles["time"].iloc[-1])
    if last.tzinfo is None:
        last = last.tz_localize("UTC")
    age = (now - last).total_seconds()
    # Yahoo 1m bars can lag; treat > 20 minutes as closed.
    if age > 20 * 60:
        mins = int(age // 60)
        return False, f"Market closed — last Yahoo gold candle was {mins} min ago"
    return True, f"Market looks open on Yahoo (last candle {int(age)}s ago)"


def sync_market_status(state):
    """
    Telegram once when the market closes, once when it reopens.
    Returns True when trading/signals should continue.
    """
    open_now, detail = market_status()
    was_open = state.get("market_open")
    log.info("market: %s | %s", "OPEN" if open_now else "CLOSED", detail)

    if was_open is None:
        # First check after startup: always tell the user the current state.
        if open_now:
            send(f"Market open\n{detail}")
        else:
            send(f"Market closed\n{detail}\nNo new BUY/SELL until gold trades again.")
        state["market_open"] = open_now
        save_state(state)
        return open_now

    if open_now and not was_open:
        send(f"Market open again\n{detail}")
        state["market_open"] = True
        save_state(state)
        return True

    if (not open_now) and was_open:
        send(f"Market closed\n{detail}\nNo new BUY/SELL until gold trades again.")
        state["market_open"] = False
        save_state(state)
        return False

    return open_now


# --------------------------------------------------------------- kronos judge
def load_kronos():
    """Load the published Kronos weights once. They do not update from this bot."""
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
    """Forecast the next PRED_LEN closed-candle steps.

    Returns (last_close, pred_df, candle_time, last_closed_row).
    """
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
    """Last closed M1/M5 bar must already lean the same way as the forecast."""
    o, c = float(last_candle["open"]), float(last_candle["close"])
    if side == "BUY":
        return c > o
    return c < o


def judge(last_close, pred, last_candle):
    """
    Auto-send only a "perfect" entry:
      1. Forecast ends at least MIN_MOVE_POINTS away.
      2. At least MIN_AGREE of forecast candles close on that side.
      3. Forecast adverse move is smaller than the predicted move.
      4. Last closed M1/M5 candle confirms the same direction.
      5. Dynamic TP2 / SL reward-to-risk is at least MIN_RR.
    """
    closes = pred["close"].astype(float)
    highs = pred["high"].astype(float)
    lows = pred["low"].astype(float)
    end_pts = (float(closes.iloc[-1]) - last_close) / POINT

    if end_pts > 0:
        side = "BUY"
        with_it = int((closes > last_close).sum())
        adverse_pts = (last_close - float(lows.min())) / POINT
        target_pts = (float(highs.max()) - last_close) / POINT
    elif end_pts < 0:
        side = "SELL"
        with_it = int((closes < last_close).sum())
        adverse_pts = (float(highs.max()) - last_close) / POINT
        target_pts = (last_close - float(lows.min())) / POINT
    else:
        return None, "Kronos forecast is flat", None

    agree = with_it / len(closes)
    move = abs(end_pts)
    # Prefer the forecast extreme in the trade direction; never below the floor.
    tp2_pts = max(target_pts, move, MIN_TP2_POINTS)
    tp1_pts = max(tp2_pts * 0.5, MIN_TP1_POINTS)
    if tp1_pts > tp2_pts:
        tp1_pts = tp2_pts
    rr = tp2_pts / SL_POINTS if SL_POINTS else 0

    reason = (
        f"M{SIGNAL_TF_MIN} perfect setup | Kronos next {PRED_LEN * SIGNAL_TF_MIN} min: "
        f"{end_pts:+.0f} pts, {with_it}/{len(closes)} with it, "
        f"adverse {adverse_pts:.0f} pts, RR {rr:.2f}"
    )
    levels = {"tp1_points": tp1_pts, "tp2_points": tp2_pts, "sl_points": SL_POINTS}

    if not candle_confirms(side, last_candle):
        return None, reason + " | skipped: last candle did not confirm", None
    if move < MIN_MOVE_POINTS or agree < MIN_AGREE or adverse_pts >= move or rr < MIN_RR:
        return None, reason + " | skipped: not clean enough", None
    return side, reason, levels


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
    Walk 1-minute candles after the signal.
    If one candle touches both the stop and a target, the stop wins.
    """
    buy = sig["side"] == "BUY"
    start = pd.Timestamp(sig["time"]).floor("min") + pd.Timedelta(minutes=1)
    events = []
    for _, candle in candles[candles["time"] >= start].iterrows():
        sl_hit = candle["low"] <= sig["sl"] if buy else candle["high"] >= sig["sl"]
        tp1_hit = candle["high"] >= sig["tp1"] if buy else candle["low"] <= sig["tp1"]
        tp2_hit = candle["high"] >= sig["tp2"] if buy else candle["low"] <= sig["tp2"]
        if sl_hit:
            events.append("SL")
            sig["status"] = "closed"
            break
        if tp1_hit and not sig["tp1_hit"]:
            sig["tp1_hit"] = True
            events.append("TP1")
        if tp2_hit:
            if not sig["tp1_hit"]:
                sig["tp1_hit"] = True
                events.append("TP1")
            events.append("TP2")
            sig["status"] = "closed"
            break
    return events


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


def signal_message(sig):
    mark = "🟢" if sig["side"] == "BUY" else "🔴"
    return (
        f"{mark} {sig['side']} {SYMBOL}  (auto entry · M{SIGNAL_TF_MIN})\n"
        f"{sig['reason']}\n"
        f"Entry: {fmt(sig['entry'])}\n"
        f"SL:  {fmt(sig['sl'])}  ({sig['sl_points']:.0f} pts)\n"
        f"TP1: {fmt(sig['tp1'])}  ({sig['tp1_points']:.0f} pts · from forecast)\n"
        f"TP2: {fmt(sig['tp2'])}  ({sig['tp2_points']:.0f} pts · from forecast)"
    )


EVENT_TEXT = {
    "TP1": "TP1 hit ({side} {sym}) at {price}. Still watching TP2 and the stop.",
    "TP2": "TP2 hit ({side} {sym}) at {price}. Signal closed.",
    "SL": "SL hit ({side} {sym}) at {price}. Signal closed.",
}


# -------------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"active": None, "last_candle": None, "market_open": None}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as handle:
        json.dump(state, handle)


# --------------------------------------------------------------------- loop
def step(state):
    ensure_mt5()
    market_open = sync_market_status(state)

    # Still watch an open signal for TP/SL if we have candles, even near the close.
    sig = state.get("active")
    if sig:
        try:
            for event in check_hits(sig, get_candles(1, 300)):
                price = sig["sl"] if event == "SL" else sig["tp1" if event == "TP1" else "tp2"]
                send(EVENT_TEXT[event].format(side=sig["side"], sym=SYMBOL, price=fmt(price)))
        except Exception as exc:
            log.warning("Could not check TP/SL while market status=%s: %s", market_open, exc)
        age_h = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(sig["time"])).total_seconds() / 3600
        if sig["status"] != "closed" and age_h > EXPIRE_HOURS:
            send(f"Signal expired after {EXPIRE_HOURS}h ({sig['side']} {SYMBOL}). No SL or TP hit.")
            sig["status"] = "closed"
        if sig["status"] == "closed":
            state["active"] = None
        save_state(state)
        return

    if not market_open:
        return

    df = get_candles(SIGNAL_TF_MIN, LOOKBACK + 5)
    closed_time = str(pd.Timestamp(df["time"].iloc[-2]))
    if closed_time == state.get("last_candle"):
        return

    last_close, pred, candle_time, last_candle = forecast(df)
    state["last_candle"] = str(candle_time)
    side, reason, level_pts = judge(last_close, pred, last_candle)
    log.info("judge %s | %s", side or "SKIP", reason)
    if side and level_pts:
        bid, ask = latest_price()
        entry = ask if side == "BUY" else bid
        sig = {
            "side": side,
            "entry": entry,
            **make_levels(side, entry, level_pts),
            "time": pd.Timestamp.now(tz="UTC").isoformat(),
            "status": "open",
            "tp1_hit": False,
            "reason": reason,
        }
        send(signal_message(sig))
        state["active"] = sig
    save_state(state)


def main():
    if not TOKEN or not CHAT_ID:
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
    load_kronos()
    ensure_mt5()
    source = f"MT5 ({SYMBOL})" if HAVE_MT5 else "Yahoo GC=F (not Exness prices)"
    send(
        f"XAU/USD bot started — auto entries ON\n"
        f"Data: {source}\n"
        f"Chart: M{SIGNAL_TF_MIN} (set SIGNAL_TF_MIN=1 for M1)\n"
        f"Brain: Kronos-{KRONOS_SIZE}, {SAMPLE_COUNT} paths, next {PRED_LEN * SIGNAL_TF_MIN} min\n"
        f"Perfect entry only: last candle confirms, "
        f">={int(MIN_AGREE * 100)}% forecast agreement, "
        f"move >={MIN_MOVE_POINTS} pts, RR>={MIN_RR}\n"
        f"SL fixed {SL_POINTS} pts (${SL_POINTS * POINT:.2f}). "
        f"TP1/TP2 come from the forecast (floors {MIN_TP1_POINTS}/{MIN_TP2_POINTS} pts).\n"
        f"Leave this running — Telegram gets entries without you asking."
    )
    state = load_state()
    while True:
        try:
            step(state)
        except Exception as exc:
            log.exception("step failed: %s", exc)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
