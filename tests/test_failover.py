import json
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from claude_codex_failover import Account, Failover, Limit, ProviderError, RestRecord, detect_limit

SCHEMA = {
    "type": "object",
    "required": ["count"],
    "properties": {"count": {"type": "integer"}},
    "additionalProperties": False,
}
SESSION = "08fa7c6c-d99f-40bb-b85c-bae277ed07c2"


def mock_cli(monkeypatch, run):
    def popen(argv, **options):
        process = MagicMock()
        process.__enter__.return_value = process

        def communicate(prompt, **_):
            result = run(argv, input=prompt, **options)
            process.returncode = result.returncode
            return result.stdout, result.stderr

        process.communicate.side_effect = communicate
        return process

    monkeypatch.setattr(subprocess, "Popen", popen)


def test_provider_report_parses_reset_without_content():
    assert detect_limit('{"error":{"type":"usage_limit_reached",'
                        '"limit_window_minutes":10080,"resets_at":1234}}') == Limit(1234, "weekly")
    assert detect_limit("You've hit your limit · resets at noon") == Limit()
    assert detect_limit({"error": {"type": "invalid_authentication"}}) is None
    assert detect_limit('{"answer":"usage limit reached"}') is None


def test_rest_persists_bounds_reset_and_recovers(tmp_path):
    path = tmp_path / "limits" / "codex.json"
    record = RestRecord(path, default_seconds=30)
    path.parent.mkdir()
    path.write_text("broken json")
    assert not record.resting(now=100)
    record.rest(Limit(float("inf"), "weekly"), now=100)
    assert not record.resting(now=130)
    record.rest(Limit(400, "weekly"), now=110)
    record.rest(now=120)
    assert RestRecord(path).resting(now=399)
    assert not record.resting(now=400)
    assert json.loads(path.read_text())["window"] == "weekly"
    record.recovered()
    record.recovered()
    assert not path.exists()


def test_rate_limit_rotation_passes_schema_and_skips_holds(monkeypatch, tmp_path):
    events = []
    calls = []

    def run(argv, **options):
        calls.append(argv[0])
        assert options["input"] == "private prompt"
        if argv[0] == "codex":
            return subprocess.CompletedProcess(argv, 1, "", '{"error":{"type":"usage_limit_reached"}}')
        assert json.loads(argv[argv.index("--json-schema") + 1]) == SCHEMA
        assert argv[argv.index("--tools") + 1] == ""
        if argv[0] == "cli-a":
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "is_error": True, "result": "You've hit your limit · resets at noon",
            }), "")
        assert options["env"] == {"CLAUDE_CONFIG_DIR": "/example/account-b"}
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            "structured_output": {"count": 2}, "result": "ignored", "session_id": SESSION,
        }), "")

    mock_cli(monkeypatch, run)
    client = Failover(("codex",), [
        Account("a", ("cli-a",)), Account("b", ("cli-b",), {"CLAUDE_CONFIG_DIR": "/example/account-b"}),
    ], tmp_path, diagnostics=events.append)
    answer = client.answer("private prompt", SCHEMA)
    assert (answer.provider, answer.account, answer.value) == ("claude", "b", {"count": 2})
    assert client.codex_rest.resting() and client.holds["a"].resting()
    assert client.answer("private prompt", SCHEMA) == answer
    assert calls == ["codex", "cli-a", "cli-b", "cli-b"]
    assert [(e.provider, e.category, e.account) for e in events] == [
        ("codex", "rate-limited", None), ("claude", "rate-limited", "a"),
    ]


@pytest.mark.parametrize(("output", "category"), [
    ('{"structured_output":{"count":true}}', "schema-violation"),
    ('{"structured_output":{"count":1.0000000000000001}}', "schema-violation"),
    ('{"structured_output":{"count":1,"extra":"do not log"}}', "schema-violation"),
    ('{"structured_output":{"count":1,"count":2}}', "invalid-json"),
    ('{"structured_output":{"count":1e999}}', "invalid-json"),
    ('{"structured_output":{"count":NaN}}', "invalid-json"),
    (json.dumps({"result": '{"count":1}'}), "missing-structured-output"),
    ('prefix {"structured_output":{"count":1}}', "invalid-json"),
])
def test_strict_claude_validation_never_retries_or_logs_answer(monkeypatch, tmp_path, output, category):
    calls = []

    def run(argv, **_):
        calls.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, output, "")

    mock_cli(monkeypatch, run)
    client = Failover(("codex",), [Account("a", ("cli-a",)), Account("b", ("cli-b",))], tmp_path)
    client.codex_rest.rest()
    with pytest.raises(ProviderError) as caught:
        client.answer("private input", SCHEMA)
    assert calls == ["cli-a"]
    assert caught.value.diagnostic.category == category
    assert caught.value.diagnostic.output_size == len(output)
    assert str(caught.value) == f"claude: {category}"


def test_codex_ordinary_failure_is_not_rotated(monkeypatch, tmp_path):
    def run(argv, **_):
        assert argv[0] == "codex"
        return subprocess.CompletedProcess(argv, 1, "", "login required")

    mock_cli(monkeypatch, run)
    client = Failover(("codex",), [Account("a", ("cli-a",))], tmp_path)
    with pytest.raises(ProviderError, match="codex: cli-failed"):
        client.answer("answer", SCHEMA)
    assert not client.codex_rest.resting()


def test_codex_reads_stdin_without_launching_claude(tmp_path):
    client = Failover(
        (sys.executable, "-c", "import sys; print(sys.stdin.read())"),
        [Account("a", ("should-not-run",))], tmp_path,
    )
    assert client.answer('{"count":3}', SCHEMA).value == {"count": 3}


def test_exact_integers_in_schema_references(monkeypatch, tmp_path):
    def run(argv, input, **_):
        return subprocess.CompletedProcess(argv, 0, input, "")

    mock_cli(monkeypatch, run)
    client = Failover(("codex",), [], tmp_path)
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"count": {"type": "integer"}, "nested": {"$ref": "#"}},
    }
    assert client.answer('{"nested":{"count":2.0}}', schema).value == {"nested": {"count": 2}}
    with pytest.raises(ProviderError, match="schema-violation"):
        client.answer('{"nested":{"count":2.0000000000000001}}', schema)


def test_all_held_accounts_are_not_launched(tmp_path):
    client = Failover(("should-not-run",), [Account("a", ("should-not-run",))], tmp_path)
    client.codex_rest.rest()
    client.holds["a"].rest()
    with pytest.raises(ProviderError, match="claude: no-available-account"):
        client.answer("answer", SCHEMA)


def test_case_colliding_account_names_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="invalid command, timeout, or account configuration"):
        Failover(("codex",), [Account("Primary", ("claude",)), Account("primary", ("claude",))], tmp_path)
