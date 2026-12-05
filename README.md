# XAU/USD Telegram signal bot

Telegram alerts for gold (XAUUSD) using [Kronos](https://github.com/shiyu-coder/Kronos) forecasts. The bot **does not** place trades. You enter them yourself in MetaTrader / Exness.

On each new closed 15-minute candle:

1. Kronos forecasts the next 2 hours of candles.
2. A judge keeps the forecast only when the direction is clear.
3. Telegram gets **BUY** or **SELL** with fixed levels:
   - SL: 500 points
   - TP1: 500 points
   - TP2: 1000 points
4. Later messages: TP1 hit, TP2 hit, or SL hit.

## Requirements

- Windows (MetaTrader 5 Python package)
- Python 3.11 or 3.12 (recommended)
- MetaTrader 5 open and logged into Exness
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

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

Kronos does not say BUY/SELL. The bot accepts a forecast only when:

- The last forecast close is at least **100 points** away from the last price
- At least **60%** of forecast candles close on that side
- The forecast’s worst move against the trade is smaller than the predicted move

Levels (SL / TP1 / TP2) stay fixed. They are not taken from the forecast. The Kronos weights do not update from your wins or losses.

## Notes

- Not financial advice. Most retail gold day trades lose money.
- If MetaTrader is closed, the bot falls back to Yahoo gold futures (`GC=F`), which will not match Exness prices.
- On typical Exness gold, 1 point = `0.01`, so 500 points ≈ **$5** on the price.
