"""Railpack looks for main.py / app.py when no start command is set."""
import start

if __name__ == "__main__":
    start.ensure_kronos()
    import runpy
    runpy.run_path("xauusd_signal_bot.py", run_name="__main__")
