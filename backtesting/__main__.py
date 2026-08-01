"""Lets `python -m backtesting` work as a shorter alias for `python -m backtesting.cli`."""

from backtesting.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
