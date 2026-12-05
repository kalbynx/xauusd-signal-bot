# XAU/USD Telegram signal bot

Telegram alerts for gold (XAUUSD) using [Kronos](https://github.com/shiyu-coder/Kronos) forecasts. The bot **does not** place trades. You enter them yourself in MetaTrader / Exness.

Leave `run.ps1` open. You do **not** need to ask for signals — Telegram gets them automatically when a perfect M5 (default) or M1 setup appears.

### Pick the market from Telegram

| Command | Watches |
| --- | --- |
| `/gold` | XAUUSD (closed on weekends) |
| `/btc` | BTCUSD (usually open 24/7) |
| `/eth` | ETHUSD (usually open 24/7) |
| `/status` | current symbol + open/closed |
| `/help` | show the menu |

When gold closes, the bot lists what is still open and you tap `/btc` or `/eth`.

`/stats` shows win rate from the SQLite trade journal (`trades.db`).

### Trade management

- Crypto stops use **~1.2% of price** (not a tiny 500-point/$5 stop).
- When **TP1** hits, SL moves to **breakeven** so the trade can continue to TP2.
- After an SL, a short **cooldown** blocks revenge re-entries.

On each new closed candle:

1. Kronos forecasts the next ~1 hour (M5) or ~30 minutes (M1).
2. A judge keeps only a clean setup: last candle confirms, strong forecast agreement, enough reward vs risk.
3. Telegram gets **BUY** or **SELL** with:
   - SL: fixed 500 points (configurable)
   - TP1 / TP2: from the Kronos forecast (with floors at 500 / 1000 points)
4. Later messages: TP1 hit, TP2 hit, or SL hit.

## Requirements

- Python 3.11 or 3.12 (recommended)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- **Local (best):** Windows + MetaTrader 5 open on Exness
- **Railway / cloud:** Yahoo prices only (no MetaTrader). Fine for weekend crypto; gold prices will not match Exness exactly

## Deploy on Railway

1. New project → Deploy from GitHub → `kalbynx/xauusd-signal-bot`
2. In Variables, set at least:

```
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
SYMBOL=BTCUSD
SIGNAL_TF_MIN=5
KRONOS_SIZE=mini
```

3. Redeploy. Start command is already in `railway.toml` / `Procfile` (`python start.py`).
4. In Telegram send `/btc` or `/eth` for weekend markets.

First boot downloads Kronos-mini weights (can take a few minutes).

## Setup

### 1. Clone this repo

```powershell
git clone https://github.com/kalbynx/xauusd-signal-bot.git
cd xauusd-signal-bot
```

### 2. Create a virtualenv and install packages

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install torch --index-url https://download.pytorch.org/whl/cpu
python -m pip install -r requirements.txt
```

### 3. Clone Kronos next to the bot

```powershell
git clone --depth 1 https://github.com/shiyu-coder/Kronos.git
```

The bot looks for a `Kronos` folder in the same directory as `xauusd_signal_bot.py`.

### 4. Telegram

1. Message [@BotFather](https://t.me/BotFather), create a bot, copy the token.
2. Open your new bot and send it any message.
3. Open this URL in a browser (replace `TOKEN`):

   `https://api.telegram.org/botTOKEN/getUpdates`

4. Copy the number in `"chat":{"id": ...}` — that is your chat id.

### 5. Environment variables

```powershell
copy .env.example .env
notepad .env
```

Fill in:

```
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_CHAT_ID=123456789
SYMBOL=XAUUSD
```

Use the exact symbol name from MetaTrader Market Watch (`XAUUSD`, `XAUUSDm`, etc.).

The bot reads `.env` automatically on startup.

## Run

1. Open MetaTrader 5 and log into Exness.
2. In PowerShell from this folder:

```powershell
.\run.ps1
```

Or manually:

```powershell
.\.venv\Scripts\Activate.ps1
python xauusd_signal_bot.py
```

Leave that window and MetaTrader open. The first start downloads Kronos-mini weights from Hugging Face. After that it polls every 30 seconds and forecasts once per new closed 15-minute candle.

## Market closed alerts

On startup, and whenever the status changes, Telegram gets either:

- `Market closed` — no new BUY/SELL until gold trades again
- `Market open` / `Market open again`

With MetaTrader, closed means trading is disabled or the last tick is older than 3 minutes. Without MT5, it uses a stale Yahoo candle.

## How signals are judged

Kronos does not say BUY/SELL. The bot auto-sends only when:

- The forecast ends at least **SL_POINTS** away (default 500)
- At least **75%** of forecast candles close on that side
- The forecast’s worst move against the trade is smaller than the predicted move
- The last closed M5/M1 candle confirms the same direction
- Forecast TP2 / SL reward-to-risk is at least **1.0**

SL stays fixed. TP1/TP2 come from the forecast. Kronos weights do not learn from your wins or losses.

For M1 instead of M5, set `SIGNAL_TF_MIN=1` in `.env`.

## Notes

- Not financial advice. Most retail gold day trades lose money.
- If MetaTrader is closed, the bot falls back to Yahoo gold futures (`GC=F`), which will not match Exness prices.
- On typical Exness gold, 1 point = `0.01`, so 500 points ≈ **$5** on the price.
