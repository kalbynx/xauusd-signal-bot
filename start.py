#!/usr/bin/env python3
"""Railway / cloud entrypoint: ensure Kronos exists, then run the signal bot."""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
KRONOS = os.path.join(ROOT, "Kronos")


def ensure_kronos():
    if os.path.isdir(os.path.join(KRONOS, "model")):
        return
    print("Cloning Kronos...", flush=True)
    subprocess.check_call(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "https://github.com/shiyu-coder/Kronos.git",
            KRONOS,
        ],
        cwd=ROOT,
    )


if __name__ == "__main__":
    ensure_kronos()
    bot = os.path.join(ROOT, "xauusd_signal_bot.py")
    os.execv(sys.executable, [sys.executable, bot])
