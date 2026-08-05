import json

from app.learning.response_parser import parse_ai_response

WELL_FORMED_ITEM = {
    "summary": "Stop-losses are too tight in high-volatility regimes",
    "confidence": 0.82,
    "priority": "High",
    "category": "stop_loss",
    "affected_modules": ["Risk Manager"],
    "recommendation": "Widen the ATR multiplier when ADX > 25",
    "expected_benefit": "Fewer premature stop-outs",
    "possible_risks": "Larger losses on genuine reversals",
    "requires_backtesting": True,
    "markdown_prompt": "# Widen stop-loss ATR multiplier in trending regimes\n...",
}


def test_parses_a_well_formed_json_array():
    raw = json.dumps([WELL_FORMED_ITEM])
    result = parse_ai_response(raw)

    assert len(result) == 1
    assert result[0]["summary"] == WELL_FORMED_ITEM["summary"]
    assert result[0]["confidence"] == 0.82
    assert result[0]["category"] == "stop_loss"
    assert result[0]["affected_modules"] == ["Risk Manager"]


def test_parses_json_wrapped_in_a_markdown_code_fence():
    raw = f"Sure, here you go:\n```json\n{json.dumps([WELL_FORMED_ITEM])}\n```\nHope that helps!"
    result = parse_ai_response(raw)

    assert len(result) == 1
    assert result[0]["category"] == "stop_loss"


def test_single_object_is_wrapped_in_a_list():
    raw = json.dumps(WELL_FORMED_ITEM)
    result = parse_ai_response(raw)

    assert len(result) == 1
    assert result[0]["summary"] == WELL_FORMED_ITEM["summary"]


def test_missing_fields_fall_back_to_safe_defaults():
    raw = json.dumps([{"summary": "partial"}])
    result = parse_ai_response(raw)

    assert result[0]["summary"] == "partial"
    assert result[0]["priority"] == "Medium"
    assert result[0]["category"] == "other"
    assert result[0]["affected_modules"] == []
    assert result[0]["requires_backtesting"] is True


def test_malformed_json_falls_back_to_unparsed_category():
    raw = "I'm not going to give you JSON, sorry."
    result = parse_ai_response(raw)

    assert len(result) == 1
    assert result[0]["category"] == "unparsed"
    assert result[0]["recommendation"] == raw
    assert result[0]["markdown_prompt"] == raw


def test_empty_array_returns_no_recommendations():
    result = parse_ai_response("[]")
    assert result == []
