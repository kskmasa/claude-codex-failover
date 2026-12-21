from claude_codex_failover import Limit, detect_limit


def test_outer_status_with_inner_error_message():
    assert detect_limit({"status": 429, "resets_at": 1234, "error": {
        "message": "quota exhausted", "limit_window_minutes": 10080,
    }}) == Limit(1234, "weekly")


def test_inner_limit_type_with_outer_reset():
    assert detect_limit({"resets_at": 1234, "error": {
        "type": "usage_limit_reached",
    }}) == Limit(1234)
