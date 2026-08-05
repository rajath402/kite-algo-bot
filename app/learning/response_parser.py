"""Defensively parses a provider's raw text into a list of recommendation
dicts. A free model that ignores the requested JSON-only format still gets
its response preserved (category="unparsed", raw text kept verbatim)
rather than silently dropped -- per the plan's "nothing is ever lost"
requirement.
"""

from __future__ import annotations

import json
import re


def parse_ai_response(raw_text: str) -> list[dict]:
    candidate = _extract_json_block(raw_text)
    try:
        parsed = json.loads(candidate)
    except (TypeError, ValueError, json.JSONDecodeError):
        return [_unparsed_fallback(raw_text)]

    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return [_unparsed_fallback(raw_text)]
    if not parsed:
        return []  # a deliberate, valid "no recommendations" response — not a parse failure

    normalized = [_normalize(item) for item in parsed if isinstance(item, dict)]
    return normalized if normalized else [_unparsed_fallback(raw_text)]


def _extract_json_block(raw_text: str) -> str:
    fenced = re.search(r"```(?:json)?\s*(\[.*\]|\{.*\})\s*```", raw_text, re.DOTALL)
    if fenced:
        return fenced.group(1)
    return raw_text.strip()


def _normalize(item: dict) -> dict:
    return {
        "summary": str(item.get("summary", "")),
        "confidence": _to_float(item.get("confidence")),
        "priority": str(item.get("priority") or "Medium"),
        "category": str(item.get("category") or "other"),
        "affected_modules": item.get("affected_modules") or [],
        "recommendation": str(item.get("recommendation", "")),
        "expected_benefit": str(item.get("expected_benefit", "")),
        "possible_risks": str(item.get("possible_risks", "")),
        "requires_backtesting": bool(item.get("requires_backtesting", True)),
        "markdown_prompt": str(item.get("markdown_prompt", "")),
    }


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _unparsed_fallback(raw_text: str) -> dict:
    return {
        "summary": raw_text[:300],
        "confidence": None,
        "priority": "Medium",
        "category": "unparsed",
        "affected_modules": [],
        "recommendation": raw_text,
        "expected_benefit": "",
        "possible_risks": "",
        "requires_backtesting": True,
        "markdown_prompt": raw_text,
    }
