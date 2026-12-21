# Claude–Codex Failover

A small Python library for structured CLI answers. It tries Codex first and
uses Claude only when Codex reports an identifiable usage/rate limit or a
saved Codex cooldown is active. Claude accounts are tried in configured order,
skipping held accounts and moving on only when an account reports its own
limit. Quota, authentication, and account policies still apply; configure only
accounts you are authorized to use and where provider terms permit failover.

```sh
python -m pip install .
```

```python
import os
from pathlib import Path

from claude_codex_failover import Account, Failover

client = Failover(
    codex_command=("my-codex-wrapper",),
    accounts=[
        Account("primary", ("claude",), {
            **os.environ, "CLAUDE_CONFIG_DIR": str(Path.home() / ".claude-primary"),
        }),
        Account("secondary", ("claude",), {
            **os.environ, "CLAUDE_CONFIG_DIR": str(Path.home() / ".claude-secondary"),
        }),
    ],
    state_dir=Path.home() / ".local/state/cli-failover",
    diagnostics=lambda event: print(event.provider, event.category, event.account),
)
schema = {
    "type": "object",
    "properties": {"headline": {"type": "string"}},
    "required": ["headline"],
    "additionalProperties": False,
}
answer = client.answer('Return JSON only: {"headline": "A short headline"}', schema)
print(answer.value["headline"])
```

- **Codex command contract:** pass an executable and arguments, not a shell
  string. The command reads the prompt from stdin and emits exactly one JSON
  answer on stdout on success. If using a wrapper around `codex exec`, write
  only its final answer to stdout and preserve the unsuccessful exit code.
  On failure, provide a whole provider error object (for example,
  `{"error":{"type":"usage_limit_reached","resets_at":1800000000}}`) or a
  recognized single rate-limit message on stderr. Arbitrary CLI transcripts
  are not classified. Authentication failures, timeouts, and invalid answers
  are surfaced rather than retried. Include the desired shape in the Codex
  prompt or configure it in the wrapper; the library validates it locally.
- **Claude command contract:** the library appends
  `-p --output-format json --tools "" --json-schema <schema>` and validates the
  envelope's `structured_output` against the same Draft 2020-12 schema.
  Numbers with a fractional part are returned as `decimal.Decimal` to
  preserve precision. Exact integers are returned as `int`.
  It does not salvage JSON from prose or fetch remote schema references.
  Account environments are optional complete subprocess environments, not
  overlays. Configure credentials outside the library. This is not a sandbox:
  subprocesses run with the calling user's access.
- **State:** keep one coordinating caller per state directory. Atomic file
  replacement prevents partial reads, not races between multiple writers.
  Holds default to 30 minutes; plausible provider reset times up to eight days
  are honored. An unspecified reset won't shorten an existing hold.
  `RestRecord.resting()` rereads the record and `recovered()` clears it after
  verified success. Don't clear a known valid provider cooldown to retry early.
- **Diagnostics:** the optional callback receives provider, category, configured
  account label, UUID-shaped session ID when available, and stdout length.
  Prompts, answer text, CLI error text and environment values are not included.
  Use non-sensitive account labels. The application decides what to log.

Run mocked CLI tests with `python -m pip install '.[test]'` and `python -m pytest`.

## 日本語

Codex が利用枠に達した場合だけ Claude に切り替え、Claude の各アカウントの
休止期限を個別に記録します。Claude の構造化出力は JSON Schema で検証します。
プロンプトや応答本文は診断に含めません。VPS や特定の運用環境への依存はありません。
