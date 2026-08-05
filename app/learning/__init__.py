"""AI Continuous Learning & Architecture Improvement System.

A subsystem that studies completed trades and produces reviewable
improvement suggestions for a developer to hand to Claude Code. Deliberately
one-way: the trading engine feeds this package data (via small recorder
hooks in app/engine.py, app/options_engine.py, app/execution/order_executor.py,
app/scheduling/squareoff.py), but nothing here ever calls back into the
engine or touches production strategy code. See PROJECT_OVERVIEW.md / the
plan this was built from for the full design rationale.
"""
