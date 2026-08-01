"""Offline backtesting tool: replays historical OHLCV candles through the
existing Strategy interface. Standalone — no DB, no FastAPI, no dependency
on app.persistence/app.dashboard. Only ever depends on app/, never the
reverse.
"""
