import json
import math
import os
import re
import signal
import subprocess
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Callable, Mapping, Sequence

from jsonschema import Draft202012Validator, validators
from referencing import Registry

from .cooldown import RestRecord, detect_limit


@dataclass(frozen=True)
class Account:
    name: str
    command: tuple[str, ...]
    env: Mapping[str, str] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Diagnostic:
    provider: str
    category: str
    account: str | None = None
    session_id: str | None = None
    output_size: int = 0


@dataclass(frozen=True)
class Answer:
    value: object = field(repr=False)
    provider: str
    account: str | None = None


class ProviderError(RuntimeError):
    def __init__(self, diagnostic: Diagnostic):
        self.diagnostic = diagnostic
        super().__init__(f"{diagnostic.provider}: {diagnostic.category}")


_LABEL = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_SESSION = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_VALIDATOR = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine(
        "integer", lambda checker, value:
        (value == value.to_integral_value() if isinstance(value, Decimal) else
         Draft202012Validator.TYPE_CHECKER.is_type(value, "integer")),
    ),
)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError("not JSON")


def _decimal(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except DecimalException:
        raise ValueError("invalid number") from None
    if not math.isfinite(float(value)):
        raise ValueError("number outside supported range")
    return value


def _json(text: str):
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_reject_constant,
                      parse_float=_decimal)


class Failover:
    """A sequential Codex-first caller with ordered, independently held Claude accounts."""

    def __init__(
        self,
        codex_command: Sequence[str],
        accounts: Sequence[Account],
        state_dir: str | Path,
        *,
        timeout: float = 120,
        diagnostics: Callable[[Diagnostic], None] | None = None,
    ):
        names = [a.name for a in accounts]
        if (not codex_command or timeout <= 0 or len({name.casefold() for name in names}) != len(names)
                or any(not _LABEL.fullmatch(a.name) or not a.command for a in accounts)):
            raise ValueError("invalid command, timeout, or account configuration")
        self.codex_command = tuple(codex_command)
        self.accounts = tuple(accounts)
        directory = Path(state_dir)
        self.codex_rest = RestRecord(directory / "codex.json")
        self.holds = {name: RestRecord(directory / f"claude-{name}.json") for name in names}
        self.timeout = timeout
        self.diagnostics = diagnostics

    def _report(self, provider, category, account=None, document=None, output=""):
        session = document.get("session_id") if isinstance(document, dict) else None
        if not isinstance(session, str) or not _SESSION.fullmatch(session):
            session = None
        event = Diagnostic(provider, category, account, session, len(output))
        if self.diagnostics is not None:
            self.diagnostics(event)
        return ProviderError(event)

    def _run(self, command, prompt, provider, account=None, env=None):
        try:
            with subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", env=env, start_new_session=os.name == "posix",
            ) as process:
                try:
                    stdout, stderr = process.communicate(prompt, timeout=self.timeout)
                except BaseException:
                    if os.name == "posix":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    raise
                return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        except subprocess.TimeoutExpired:
            category = "timeout"
        except UnicodeError:
            category = "invalid-encoding"
        except OSError:
            category = "launch-failed"
        raise self._report(provider, category, account)

    def _validated(self, value, validator, provider, account=None, document=None, output=""):
        try:
            valid = validator.is_valid(value)
        except Exception:
            raise self._report(provider, "schema-error", account, document, output) from None
        if not valid:
            raise self._report(provider, "schema-violation", account, document, output)
        return Answer(value, provider, account)

    def answer(self, prompt: str, schema: dict) -> Answer:
        Draft202012Validator.check_schema(schema)
        schema_json = json.dumps(schema, allow_nan=False)
        validator = _VALIDATOR(_json(schema_json), registry=Registry())
        if not self.codex_rest.resting():
            run = self._run(self.codex_command, prompt, "codex")
            if run.returncode == 0:
                try:
                    value = _json(run.stdout)
                except ValueError:
                    raise self._report("codex", "invalid-json", output=run.stdout) from None
                answer = self._validated(value, validator, "codex", output=run.stdout)
                self.codex_rest.recovered()
                return answer
            limit = detect_limit(run.stderr) or detect_limit(run.stdout)
            if limit is None:
                raise self._report("codex", "cli-failed", output=run.stdout)
            self.codex_rest.rest(limit)
            self._report("codex", "rate-limited", output=run.stdout)

        for account in self.accounts:
            hold = self.holds[account.name]
            if hold.resting():
                continue
            argv = (*account.command, "-p", "--output-format", "json", "--tools", "",
                    "--json-schema", schema_json)
            run = self._run(argv, prompt, "claude", account.name, account.env)
            try:
                document = _json(run.stdout)
            except ValueError:
                document = None
            if run.returncode != 0 or (isinstance(document, dict) and document.get("is_error") is True):
                limit = detect_limit(document) or detect_limit(run.stderr)
                if isinstance(document, dict) and document.get("is_error") is True:
                    limit = limit or detect_limit(document.get("result"))
                if limit is None:
                    category = "cli-failed"
                    if isinstance(document, dict) and document.get("subtype") == "error_max_structured_output_retries":
                        category = "schema-violation"
                    raise self._report("claude", category, account.name, document, run.stdout)
                hold.rest(limit)
                self._report("claude", "rate-limited", account.name, document, run.stdout)
                continue
            if not isinstance(document, dict) or "structured_output" not in document:
                category = "missing-structured-output" if isinstance(document, dict) else "invalid-json"
                raise self._report("claude", category, account.name, document, run.stdout)
            answer = self._validated(
                document["structured_output"], validator, "claude", account.name, document, run.stdout
            )
            hold.recovered()
            return answer
        raise self._report("claude", "no-available-account")
