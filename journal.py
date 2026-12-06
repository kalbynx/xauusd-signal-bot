"""
Trade journal.

Uses Supabase Postgres when DATABASE_URL is set (Railway + local share one
database), otherwise a local SQLite file. Tables are created on first connect.

  trades        signals actually sent to Telegram
  trade_events  TP1 / LOCK / TP2 / SL per trade
  scans         every M5 scan, taken or skipped, with its would-be outcome
  backtest_runs one row per backtest.py run
  bot_state     the bot's open signal / cursor, so redeploys resume
"""
import datetime as dt
import logging
import os
import sqlite3
import time
import uuid

import pandas as pd

log = logging.getLogger("signal-bot")

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS trades (
        id TEXT PRIMARY KEY,
        scan_id TEXT,
        opened_at TIMESTAMPTZ NOT NULL,
        closed_at TIMESTAMPTZ,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        grade TEXT,
        entry DOUBLE PRECISION,
        sl DOUBLE PRECISION,
        tp1 DOUBLE PRECISION,
        tp2 DOUBLE PRECISION,
        sl_points DOUBLE PRECISION,
        tp1_points DOUBLE PRECISION,
        tp2_points DOUBLE PRECISION,
        agree DOUBLE PRECISION,
        rr DOUBLE PRECISION,
        reason TEXT,
        outcome TEXT,
        tp1_hit BOOLEAN DEFAULT FALSE,
        sl_locked BOOLEAN DEFAULT FALSE,
        result_pts DOUBLE PRECISION,
        result_usd DOUBLE PRECISION
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trade_events (
        id TEXT PRIMARY KEY,
        trade_id TEXT NOT NULL,
        at TIMESTAMPTZ NOT NULL,
        event TEXT NOT NULL,
        price DOUBLE PRECISION
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scans (
        id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        run_id TEXT,
        symbol TEXT NOT NULL,
        tf_min INTEGER,
        pred_len INTEGER,
        bar_time TIMESTAMPTZ NOT NULL,
        start_at TIMESTAMPTZ NOT NULL,
        side TEXT NOT NULL,
        entry DOUBLE PRECISION,
        sl DOUBLE PRECISION,
        tp1 DOUBLE PRECISION,
        tp2 DOUBLE PRECISION,
        sl_points DOUBLE PRECISION,
        tp1_points DOUBLE PRECISION,
        tp2_points DOUBLE PRECISION,
        end_pts DOUBLE PRECISION,
        agree DOUBLE PRECISION,
        adverse_pts DOUBLE PRECISION,
        move_pts DOUBLE PRECISION,
        rr DOUBLE PRECISION,
        candle_ok BOOLEAN,
        grade TEXT,
        grade_if_candle TEXT,
        skip_reason TEXT,
        taken BOOLEAN DEFAULT FALSE,
        outcome TEXT,
        tp1_hit BOOLEAN,
        exit_price DOUBLE PRECISION,
        exit_at TIMESTAMPTZ,
        result_pts DOUBLE PRECISION,
        minutes_held DOUBLE PRECISION
    )
    """,
    "CREATE INDEX IF NOT EXISTS scans_pending_idx ON scans (source, symbol, outcome)",
    "CREATE INDEX IF NOT EXISTS scans_run_idx ON scans (run_id)",
    "CREATE INDEX IF NOT EXISTS scans_start_idx ON scans (start_at)",
    """
    CREATE TABLE IF NOT EXISTS backtest_runs (
        id TEXT PRIMARY KEY,
        started_at TIMESTAMPTZ NOT NULL,
        symbol TEXT NOT NULL,
        tf_min INTEGER,
        pred_len INTEGER,
        days DOUBLE PRECISION,
        stride INTEGER,
        n_scans INTEGER,
        summary TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_state (
        key TEXT PRIMARY KEY,
        value TEXT,
        updated_at TIMESTAMPTZ
    )
    """,
]

SCAN_COLS = [
    "id", "source", "run_id", "symbol", "tf_min", "pred_len", "bar_time", "start_at",
    "side", "entry", "sl", "tp1", "tp2", "sl_points", "tp1_points", "tp2_points",
    "end_pts", "agree", "adverse_pts", "move_pts", "rr", "candle_ok", "grade",
    "grade_if_candle", "skip_reason", "taken", "outcome", "tp1_hit", "exit_price",
    "exit_at", "result_pts", "minutes_held",
]
RESOLVE_COLS = ["outcome", "tp1_hit", "exit_price", "exit_at", "result_pts", "minutes_held"]


def new_id():
    return str(uuid.uuid4())


def to_ts(value):
    """Timestamps come back as datetime (Postgres) or ISO text (SQLite)."""
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


class Journal:
    def __init__(self):
        self.conn = None
        self.kind = None
        self._warned = False
        self._down_until = 0.0

    # ---------------------------------------------------------- connection
    def _url(self):
        return os.getenv("DATABASE_URL", "").strip()

    def describe(self):
        if self._url():
            return "Supabase Postgres"
        return f"local SQLite ({self._sqlite_path()})"

    def _sqlite_path(self):
        default = os.path.join(os.path.dirname(os.path.abspath(__file__)), "journal.db")
        return os.getenv("DB_FILE", default)

    def connect(self):
        url = self._url()
        if url:
            import psycopg

            # prepare_threshold=None keeps Supabase's transaction pooler happy.
            self.conn = psycopg.connect(
                url, autocommit=True, prepare_threshold=None, connect_timeout=15
            )
            self.kind = "postgres"
        else:
            self.conn = sqlite3.connect(self._sqlite_path(), isolation_level=None)
            self.kind = "sqlite"
        cur = self.conn.cursor()
        for statement in SCHEMA:
            cur.execute(statement)
        log.info("Journal connected: %s", self.describe())

    def close(self):
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.conn = None

    def _adapt_value(self, value):
        if isinstance(value, pd.Timestamp):
            value = to_ts(value).to_pydatetime()
        if isinstance(value, dt.datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=dt.timezone.utc)
            return value.isoformat() if self.kind == "sqlite" else value
        if hasattr(value, "item") and not isinstance(value, (str, bytes)):
            return value.item()  # numpy scalars
        return value

    def _query(self, sql):
        return sql if self.kind == "postgres" else sql.replace("%s", "?")

    def execute(self, sql, params=(), fetch=False, many=False):
        last_exc = None
        for _ in range(2):
            try:
                if self.conn is None:
                    self.connect()
                cur = self.conn.cursor()
                if many:
                    rows = [tuple(self._adapt_value(v) for v in row) for row in params]
                    cur.executemany(self._query(sql), rows)
                    return None
                cur.execute(self._query(sql), tuple(self._adapt_value(v) for v in params))
                if fetch:
                    cols = [d[0] for d in cur.description]
                    return [dict(zip(cols, row)) for row in cur.fetchall()]
                return None
            except Exception as exc:
                last_exc = exc
                self.close()
        raise last_exc

    def safe(self, sql, params=(), fetch=False, many=False):
        """Journal problems must never stop signals. Log, back off a minute, carry on."""
        if time.time() < self._down_until:
            return [] if fetch else None
        try:
            result = self.execute(sql, params, fetch=fetch, many=many)
            self._warned = False
            return result
        except Exception as exc:
            if not self._warned:
                log.warning("Journal unavailable (%s): %s", self.describe(), exc)
                self._warned = True
            self._down_until = time.time() + 60
            return [] if fetch else None

    # ---------------------------------------------------------------- state
    def get_state(self, key):
        rows = self.safe("SELECT value FROM bot_state WHERE key=%s", (key,), fetch=True)
        return rows[0]["value"] if rows else None

    def set_state(self, key, value):
        self.safe(
            """
            INSERT INTO bot_state (key, value, updated_at) VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, value, pd.Timestamp.now(tz="UTC")),
        )

    # --------------------------------------------------------------- trades
    def open_trade(self, sig):
        sig["id"] = sig.get("id") or new_id()
        self.safe(
            """
            INSERT INTO trades (
                id, scan_id, opened_at, symbol, side, grade, entry, sl, tp1, tp2,
                sl_points, tp1_points, tp2_points, agree, rr, reason, outcome
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO NOTHING
            """,
            (
                sig["id"], sig.get("scan_id"), sig["time"], sig["symbol"], sig["side"],
                sig.get("grade"), sig["entry"], sig["sl"], sig["tp1"], sig["tp2"],
                sig.get("sl_points"), sig.get("tp1_points"), sig.get("tp2_points"),
                sig.get("agree"), sig.get("rr"), sig.get("reason"), "open",
            ),
        )
        return sig["id"]

    def trade_event(self, trade_id, event, price, sl=None):
        if not trade_id:
            return
        now = pd.Timestamp.now(tz="UTC")
        self.safe(
            "INSERT INTO trade_events (id, trade_id, at, event, price) VALUES (%s, %s, %s, %s, %s)",
            (new_id(), trade_id, now, event, price),
        )
        if event == "TP1":
            self.safe("UPDATE trades SET tp1_hit=%s WHERE id=%s", (True, trade_id))
        elif event == "LOCK":
            self.safe("UPDATE trades SET sl_locked=%s, sl=%s WHERE id=%s", (True, sl, trade_id))

    def close_trade(self, trade_id, outcome, result_pts, result_usd):
        if not trade_id:
            return
        self.safe(
            "UPDATE trades SET closed_at=%s, outcome=%s, result_pts=%s, result_usd=%s WHERE id=%s",
            (pd.Timestamp.now(tz="UTC"), outcome, result_pts, result_usd, trade_id),
        )

    # ---------------------------------------------------------------- scans
    def record_scans(self, rows):
        if not rows:
            return
        for row in rows:
            row.setdefault("id", new_id())
        placeholders = ", ".join(["%s"] * len(SCAN_COLS))
        self.safe(
            f"INSERT INTO scans ({', '.join(SCAN_COLS)}) VALUES ({placeholders}) "
            "ON CONFLICT (id) DO NOTHING",
            [tuple(row.get(c) for c in SCAN_COLS) for row in rows],
            many=True,
        )

    def record_scan(self, row):
        self.record_scans([row])
        return row["id"]

    def pending_scans(self, source, symbol, limit=300):
        return self.safe(
            """
            SELECT * FROM scans
            WHERE source=%s AND symbol=%s AND outcome IS NULL
            ORDER BY start_at
            LIMIT %s
            """,
            (source, symbol, limit),
            fetch=True,
        )

    def resolve_scan(self, scan_id, result):
        sets = ", ".join(f"{c}=%s" for c in RESOLVE_COLS)
        self.safe(
            f"UPDATE scans SET {sets} WHERE id=%s",
            tuple(result.get(c) for c in RESOLVE_COLS) + (scan_id,),
        )

    # -------------------------------------------------------------- reports
    def fetch_df(self, sql, params=()):
        return pd.DataFrame(self.safe(sql, params, fetch=True))

    def save_backtest_run(self, run):
        self.safe(
            """
            INSERT INTO backtest_runs (id, started_at, symbol, tf_min, pred_len, days, stride, n_scans, summary)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET n_scans=excluded.n_scans, summary=excluded.summary
            """,
            (
                run["id"], run["started_at"], run["symbol"], run["tf_min"], run["pred_len"],
                run["days"], run["stride"], run["n_scans"], run["summary"],
            ),
        )

    def latest_backtest(self, symbol=None):
        if symbol:
            rows = self.safe(
                "SELECT * FROM backtest_runs WHERE symbol=%s ORDER BY started_at DESC LIMIT 1",
                (symbol,),
                fetch=True,
            )
        else:
            rows = self.safe(
                "SELECT * FROM backtest_runs ORDER BY started_at DESC LIMIT 1", fetch=True
            )
        return rows[0] if rows else None


JOURNAL = Journal()


# ------------------------------------------------------------------ summaries
GRADES = ["GUARANTEED", "SAFE", "RISKY"]


def _outcome_line(label, part):
    n = len(part)
    pts = part["result_pts"].astype(float)
    wins = int((pts > 0).sum())
    out = part["outcome"]
    return (
        f"{label}: {n} | win {100.0 * wins / n:.0f}% | avg {pts.mean():+.0f} pts | "
        f"TP3 {int((out == 'TP3').sum())} · TP2-lock {int((out == 'TP2_LOCK').sum())} · "
        f"TP1-lock {int((out == 'TP1_LOCK').sum())} · "
        f"SL {int((out == 'SL').sum())} · exp {int((out == 'EXPIRED').sum())}"
    )


def summarize_scans(df, title):
    """Win rate per grade, the candle-rule question, and agreement buckets."""
    if df is None or df.empty:
        return f"{title}\nNo scans recorded yet."
    df = df.copy()
    pending = int(df["outcome"].isna().sum())
    done = df[df["outcome"].notna() & (df["outcome"] != "UNRESOLVED")].copy()
    lines = [title, f"{len(done)} resolved · {pending} still open"]
    if done.empty:
        return "\n".join(lines)

    done["result_pts"] = done["result_pts"].astype(float)
    done["bucket"] = done["grade"].fillna("SKIPPED")
    lines.append("")
    for label in GRADES + ["SKIPPED"]:
        part = done[done["bucket"] == label]
        if len(part):
            lines.append(_outcome_line(label, part))

    blocked = done[done["grade"].isna() & done["grade_if_candle"].notna()]
    if len(blocked):
        lines.append("")
        lines.append("Blocked only by the candle rule (would have been):")
        for label in GRADES:
            part = blocked[blocked["grade_if_candle"] == label]
            if len(part):
                lines.append("  " + _outcome_line(label, part))

    bins = [0, 0.6, 0.75, 0.9, 1.01]
    labels = ["<60%", "60-75%", "75-90%", "90%+"]
    done["agree_b"] = pd.cut(done["agree"].astype(float), bins=bins, labels=labels, right=False)
    lines.append("")
    lines.append("By forecast agreement (all scans):")
    for label in labels:
        part = done[done["agree_b"] == label]
        if len(part):
            wr = 100.0 * (part["result_pts"] > 0).mean()
            lines.append(f"  {label}: {len(part)} | win {wr:.0f}% | avg {part['result_pts'].mean():+.0f} pts")
    return "\n".join(lines)


def summarize_trades(df):
    if df is None or df.empty:
        return "Sent signals: none closed yet."
    df = df.copy()
    df["result_pts"] = df["result_pts"].astype(float)
    lines = ["Sent signals (closed):"]
    for label in GRADES:
        part = df[df["grade"] == label]
        if len(part):
            usd = part["result_usd"].astype(float).sum() if "result_usd" in part else 0.0
            lines.append(_outcome_line(label, part) + f" | total ${usd:+.2f}")
    return "\n".join(lines)
