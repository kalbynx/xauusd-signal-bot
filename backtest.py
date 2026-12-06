"""
Replay past candles through Kronos + the same grading and TP/SL rules the live
bot uses, and report how each grade would have done.

  python backtest.py                       # current SYMBOL, last 7 days, every candle
  python backtest.py --symbol eth --days 14 --stride 3
  python backtest.py --symbol gold --days 30 --stride 2 --no-db

Results go to the scans table (source='backtest', with a run_id), a CSV file,
and a summary row that the Telegram /backtest command shows.

Notes:
  * Entry is the candle close with no spread, and TP/SL are checked on the
    signal timeframe's high/low (live uses M1), so live results will be a bit worse.
  * Yahoo keeps about 60 days of M5 and 7 days of M1. With MT5 running locally,
    the Exness history is used instead.
"""
import argparse
import logging
import os
import time
import uuid

import pandas as pd

import xauusd_signal_bot as bot
from journal import JOURNAL, summarize_scans, to_ts

log = logging.getLogger("signal-bot")


def load_history(days):
    bars_needed = int(days * 24 * 60 / bot.SIGNAL_TF_MIN) + bot.LOOKBACK + 50
    if bot.ensure_mt5(force_symbol=True):
        df = bot.get_candles(bot.SIGNAL_TF_MIN, bars_needed)
        source = f"MT5 {bot.SYMBOL}"
    else:
        import yfinance as yf

        period = "7d" if bot.SIGNAL_TF_MIN == 1 else "60d"
        raw = yf.download(
            bot.yahoo_ticker(),
            interval=f"{bot.SIGNAL_TF_MIN}m",
            period=period,
            progress=False,
            auto_adjust=True,
            threads=False,
        )
        if raw is None or raw.empty:
            raise SystemExit(f"Yahoo returned no {bot.SIGNAL_TF_MIN}m data for {bot.yahoo_ticker()}")
        df = bot._normalize_ohlcv(raw)
        source = f"Yahoo {bot.yahoo_ticker()}"
    df = df.drop_duplicates("time").sort_values("time").reset_index(drop=True)
    start = df["time"].iloc[-1] - pd.Timedelta(days=days)
    first_scan = max(bot.LOOKBACK, int(df["time"].searchsorted(start)))
    return df, first_scan, source


def run_scans(df, first_scan, stride, batch_size, run_id):
    horizon = pd.Timedelta(hours=bot.EXPIRE_HOURS)
    data_end = to_ts(df["time"].iloc[-1])
    idx = list(range(first_scan, len(df), stride))
    rows = []
    started = time.time()
    for b in range(0, len(idx), batch_size):
        chunk = idx[b : b + batch_size]
        windows = [df.iloc[i - bot.LOOKBACK : i] for i in chunk]
        preds = bot.forecast_batch(windows)
        batch_rows = []
        for i, window, pred in zip(chunk, windows, preds):
            last = window.iloc[-1]
            a = bot.analyze(float(last["close"]), pred, last)
            if not a:
                continue
            row = bot.scan_row(a, float(last["close"]), last["time"], "backtest", run_id=run_id)
            start = to_ts(row["start_at"])
            future = df[(df["time"] >= start) & (df["time"] < start + horizon)]
            result = bot.settle(bot.trade_from_row(row), future, expired=start + horizon <= data_end)
            row.update(result or {"outcome": "UNRESOLVED"})
            batch_rows.append(row)
        if run_id:
            JOURNAL.record_scans(batch_rows)
        rows.extend(batch_rows)
        done = min(b + batch_size, len(idx))
        rate = (time.time() - started) / done
        print(
            f"  {done}/{len(idx)} scans  ~{rate * (len(idx) - done) / 60:.1f} min left",
            end="\r",
            flush=True,
        )
    print()
    return pd.DataFrame(rows)


def simulate_live(scans):
    """One trade at a time with the same cooldowns as the live bot."""
    if scans.empty:
        return scans
    ok = ["TP3", "TP2", "TP2_LOCK", "TP1_LOCK", "SL", "EXPIRED"]
    graded = scans[scans["grade"].notna() & scans["outcome"].isin(ok)]
    graded = graded.sort_values("start_at")
    free_at = None
    taken = []
    for _, row in graded.iterrows():
        start = to_ts(row["start_at"])
        if free_at is not None and start < free_at:
            continue
        taken.append(row)
        cool = 5 if row["outcome"] in ("TP3", "TP2") else bot.COOLDOWN_MINUTES
        free_at = to_ts(row["exit_at"]) + pd.Timedelta(minutes=cool)
    return pd.DataFrame(taken)


def live_report(trades):
    if trades.empty:
        return "As-live (one trade at a time): no trades."
    pts = trades["result_pts"].astype(float)
    usd = pts * bot.POINT * bot.USD_PER_PRICE_PER_LOT * bot.LOT_SIZE
    lines = [
        f"As-live (one trade at a time, cooldowns): {len(trades)} trades | "
        f"win {100.0 * (pts > 0).mean():.0f}% | {pts.sum():+.0f} pts | ~${usd.sum():+.2f} @ {bot.LOT_SIZE} lot"
    ]
    for grade in ["GUARANTEED", "SAFE", "RISKY"]:
        part = trades[trades["grade"] == grade]
        if len(part):
            p = part["result_pts"].astype(float)
            lines.append(f"  {grade}: {len(part)} | win {100.0 * (p > 0).mean():.0f}% | {p.sum():+.0f} pts")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbol", help="gold / btc / eth or an exact symbol (default: SYMBOL)")
    parser.add_argument("--days", type=float, default=7)
    parser.add_argument("--stride", type=int, default=1, help="scan every Nth candle (1 = every candle)")
    parser.add_argument("--batch", type=int, default=8, help="forecasts per Kronos call")
    parser.add_argument("--samples", type=int, help="override SAMPLE_COUNT (fewer = faster, noisier)")
    parser.add_argument("--no-db", action="store_true", help="only write the CSV")
    args = parser.parse_args()

    if args.symbol:
        key = args.symbol.strip().lower().lstrip("/")
        bot.SYMBOL = bot.SYMBOL_PRESETS.get(key, args.symbol).upper()
    if args.samples:
        bot.SAMPLE_COUNT = args.samples
    bot.POINT = bot.default_point_for(bot.SYMBOL)

    run_id = None
    if not args.no_db:
        JOURNAL.connect()
        run_id = str(uuid.uuid4())

    bot.load_kronos()
    df, first_scan, source = load_history(args.days)
    n_scans = len(range(first_scan, len(df), args.stride))
    print(
        f"{bot.SYMBOL} from {source}: {len(df)} candles, scanning {n_scans} "
        f"(M{bot.SIGNAL_TF_MIN}, next {bot.PRED_LEN} candles, stride {args.stride})"
    )
    started_at = pd.Timestamp.now(tz="UTC")
    scans = run_scans(df, first_scan, args.stride, args.batch, run_id)

    period = ""
    if not scans.empty:
        period = f"{to_ts(scans['bar_time'].min()):%b %d %H:%M} → {to_ts(scans['bar_time'].max()):%b %d %H:%M} UTC"
    title = (
        f"Backtest {bot.SYMBOL} M{bot.SIGNAL_TF_MIN} · {args.days:g} days · stride {args.stride}\n"
        f"{period}\n"
        f"Per scan (each setup on its own):"
    )
    summary = summarize_scans(scans, title) + "\n\n" + live_report(simulate_live(scans))
    summary += "\n\nEntry at candle close, no spread — expect live to be a little worse."
    print("\n" + summary)

    csv_path = os.path.join(
        bot.BOT_DIR, f"backtest_{bot.SYMBOL}_{started_at:%Y%m%d_%H%M}.csv"
    )
    scans.to_csv(csv_path, index=False)
    print(f"\nCSV: {csv_path}")

    if run_id:
        JOURNAL.save_backtest_run(
            {
                "id": run_id,
                "started_at": started_at,
                "symbol": bot.SYMBOL,
                "tf_min": bot.SIGNAL_TF_MIN,
                "pred_len": bot.PRED_LEN,
                "days": args.days,
                "stride": args.stride,
                "n_scans": len(scans),
                "summary": summary,
            }
        )
        print(f"Saved to {JOURNAL.describe()} (run {run_id}). Send /backtest in Telegram to see it.")


if __name__ == "__main__":
    main()
