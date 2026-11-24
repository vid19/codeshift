"""Migration Agent: prompt construction, the model call, and response parsing.

One of only two LLM components in the system (the other is the Migration
Planner in planner.py).

Providers:
  anthropic  real calls, needs ANTHROPIC_API_KEY
  fake       returns the input unchanged; used to exercise the pipeline with
             no API key and no cost. Nothing migrates successfully under
             strict mode, which is exactly what you want when testing the
             repair and rollback paths.
"""
from __future__ import annotations

import json
import os
import random
import re
import time
from dataclasses import dataclass, field

_JSON_BLOCK = re.compile(r"```json\s*\n(.*?)```", re.S)


def extract_blocks(text: str) -> tuple[str, str]:
    """Split a response into (code, json) without being fooled by inner fences.

    Source files legitimately contain triple backticks inside comments: braces'
    own index.js has ```js in its JSDoc. A non-greedy ```...``` match stops at
    the first inner fence and silently truncates the file to a tenth of its
    length, which then fails to compile for reasons that have nothing to do
    with the migration. So the closing fence is taken as the LAST fence before
    the json block, not the first one after the opening fence.
    """
    lines = text.splitlines()
    fences = [i for i, l in enumerate(lines) if l.lstrip().startswith("```")]
    if not fences:
        return "", ""

    json_at = next((i for i in fences if lines[i].strip().lower().startswith("```json")),
                   None)
    code_fences = [i for i in fences if json_at is None or i < json_at]
    code = ""
    if len(code_fences) >= 2:
        code = "\n".join(lines[code_fences[0] + 1:code_fences[-1]])

    json_text = ""
    if json_at is not None:
        after = [i for i in fences if i > json_at]
        if after:
            json_text = "\n".join(lines[json_at + 1:after[-1]])
    return code, json_text


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    retries: int = 0   # calls re-sent after a transient network/server error

    estimated_usd: float | None = 0.0

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.calls += other.calls
        self.retries += other.retries
        if self.estimated_usd is None or other.estimated_usd is None:
            self.estimated_usd = None
        else:
            self.estimated_usd += other.estimated_usd


@dataclass
class AgentResponse:
    code: str
    decisions: list[dict] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw: str = ""
    stop_reason: str | None = None
    model: str | None = None
    retry_errors: list[str] = field(default_factory=list)   # one entry per retried attempt


# Transient failures are retried by re-sending the whole streaming call. The
# SDK's own max_retries only covers errors before the stream starts; a dropped
# connection mid-stream surfaces as a raw httpx error, and an `error` event in
# the stream (e.g. overloaded_error) as an APIStatusError with HTTP status 200.
RETRY_ATTEMPTS = 4                  # the first try + 3 retries
RETRY_BASE_SECONDS = 2.0
RETRY_MAX_SECONDS = 30.0
_RETRYABLE_ERROR_TYPES = {"overloaded_error", "api_error", "rate_limit_error"}


def _is_transient(exc: BaseException) -> bool:
    import anthropic
    import httpx
    if isinstance(exc, (httpx.TransportError, anthropic.APIConnectionError)):
        return True          # ReadTimeout, ReadError, RemoteProtocolError, ConnectError, ...
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code == 429 or exc.status_code >= 500:
            return True
        body = exc.body if isinstance(exc.body, dict) else {}
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        return err.get("type") in _RETRYABLE_ERROR_TYPES
    return False


def _backoff(attempt: int) -> float:
    """Seconds to wait before retry number `attempt` (1-based): 2, 4, 8 … + jitter."""
    return min(RETRY_BASE_SECONDS * 2 ** (attempt - 1), RETRY_MAX_SECONDS) + random.uniform(0, 1)


SYSTEM_PROMPT = """You migrate JavaScript to TypeScript.

Rules:
1. Preserve runtime behaviour exactly. Do not refactor, rename, or "improve" anything.
2. The result must compile under `tsc --strict`.
3. Infer precise types. Use `any` only when no more specific type is knowable;
   never use it merely to silence an error.
4. Do not add `@ts-ignore`, `@ts-expect-error` or `@ts-nocheck`.
5. Keep the module system as it is. If the file uses `require`/`module.exports`,
   keep CommonJS; do not convert it to ESM.
6. Keep CommonJS public keys, callability and constructor behavior under tsx. For
   callable CommonJS exports with public types, use a merged namespace and
   TypeScript export assignment when appropriate. Preserve externally used JSDoc
   typedefs as importable types. A type-only ESM export mixed with assignments
   to exports can change the runtime namespace under the loader.
7. Return the complete file. Never abbreviate with comments like "... unchanged ...".

Respond with exactly two fenced blocks and nothing else:

```typescript
<the complete migrated file>
```
```json
{"decisions": [{"symbol": "name", "type": "the TypeScript type you chose", "rationale": "one short line"}]}
```

List in `decisions` every exported or otherwise cross-file symbol you assigned
a type to. On repairs, return the full decision list for the corrected file.
When prior module records are supplied, match each decision to its source module."""


def build_migration_prompt(rel_path: str, source: str, context: str, memory: str) -> str:
    """The three slots: the file, cross-file context, and prior decisions.

    Context and memory are empty strings under C0 and M0, which is how the
    baseline configuration falls out of the same code path.
    """
    parts = [f"Migrate this file to TypeScript: `{rel_path}`"]
    if memory:
        parts.append("## Decisions already made\n\n" + memory)
    if context:
        parts.append("## Related code\n\n" + context)
    parts.append(f"## The file to migrate: {rel_path}\n\n```javascript\n{source}\n```")
    return "\n\n".join(parts)


def build_repair_prompt(rel_path: str, current: str, errors: list) -> str:
    listed = "\n".join(f"- {e.short()}" for e in errors[:40])
    return (
        f"Your migration of `{rel_path}` failed migration validation.\n\n"
        f"## Validation feedback\n\n{listed}\n\n"
        f"## Current content of {rel_path}\n\n```typescript\n{current}\n```\n\n"
        "Fix the errors. Give a precise type rather than widening to `any`, and do "
        "not add suppression comments. Return the complete corrected file in the "
        "same two-block format."
    )


def build_repair_prompt_with_context(rel_path: str, current: str, errors: list,
                                     context: str) -> str:
    prompt = build_repair_prompt(rel_path, current, errors)
    if context:
        return "## Related code\n\n" + context + "\n\n" + prompt
    return prompt


class LLMClient:
    def __init__(self, provider: str = "anthropic",
                 model: str = "claude-haiku-5-5",
                 temperature: float | None = None, max_tokens: int | None = None):
        self.provider = provider
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self._client = None
        if provider == "anthropic":
            try:
                import anthropic
            except ImportError as exc:
                raise SystemExit(
                    "The anthropic package is not installed. Run:\n"
                    "    pip install anthropic\n"
                    "or use --provider fake to exercise the pipeline without an API key."
                ) from exc
            if not os.environ.get("ANTHROPIC_API_KEY"):
                raise SystemExit("ANTHROPIC_API_KEY is not set.")
            self._client = anthropic.Anthropic()
            if self.max_tokens is None:
                self.max_tokens = self._client.models.retrieve(model).max_tokens
                if not self.max_tokens:
                    raise ValueError(f"Missing output limit for {model}; set --max-output-tokens.")

    def complete(self, user_prompt: str, system_prompt: str | None = None) -> AgentResponse:
        if self.provider == "fake":
            return self._fake(user_prompt)
        return self._anthropic(user_prompt, system_prompt)

    # -- providers ---------------------------------------------------------

    def _anthropic(self, user_prompt: str, system_prompt: str | None = None) -> AgentResponse:
        kwargs = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": SYSTEM_PROMPT if system_prompt is None else system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        retry_errors: list[str] = []
        for attempt in range(RETRY_ATTEMPTS):
            try:
                with self._client.messages.stream(**kwargs) as stream:
                    msg = stream.get_final_message()
                break
            except Exception as exc:
                if attempt == RETRY_ATTEMPTS - 1 or not _is_transient(exc):
                    raise
                retry_errors.append(type(exc).__name__)
                time.sleep(_backoff(attempt + 1))
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        usage = Usage(input_tokens=msg.usage.input_tokens,
                      output_tokens=msg.usage.output_tokens, calls=1,
                      retries=len(retry_errors))
        # Standard synchronous, uncached Anthropic pricing on 2026-11-18.
        # https://platform.claude.com/docs/en/models/haiku-5-5/overview
        if self.model == "claude-haiku-5-5":
            multiplier = 5 if usage.input_tokens > 100_000 else 1
            usage.estimated_usd = multiplier * (0.10 * usage.input_tokens + 0.50 * usage.output_tokens) / 1_000_000
        else:
            usage.estimated_usd = None
        response = _parse(text, usage)
        response.model = getattr(msg, "model", None)
        response.stop_reason = getattr(msg, "stop_reason", None)
        response.retry_errors = retry_errors
        if response.stop_reason == "max_tokens":
            response.code = ""
            response.decisions = []
        return response

    def _fake(self, user_prompt: str) -> AgentResponse:
        """Echo the source back unchanged, so the pipeline runs with no API key.

        Migration and repair prompts place the target section after any
        related code. A neighbor can contain fenced examples of its own.
        """
        sections = list(re.finditer(
            r"^## (?:The file to migrate: |Current content of )[^\n]+\n\n```(?:javascript|typescript)\n",
            user_prompt, re.M))
        if sections:
            body = user_prompt[sections[-1].end():]
            code, _, _ = body.rpartition("\n```")
        else:
            code, _ = extract_blocks(user_prompt)
        usage = Usage(input_tokens=len(user_prompt) // 4,
                      output_tokens=len(code) // 4, calls=1)
        return AgentResponse(code=code, decisions=[], usage=usage, raw="<fake>")


def _parse(text: str, usage: Usage) -> AgentResponse:
    code, json_text = extract_blocks(text)
    decisions: list[dict] = []
    if json_text.strip():
        try:
            payload = json.loads(json_text)
            rows = payload.get("decisions") if isinstance(payload, dict) else None
            if isinstance(rows, list):
                decisions = [row for row in rows if isinstance(row, dict)
                             and isinstance(row.get("symbol"), str)
                             and isinstance(row.get("type"), str)]
        except json.JSONDecodeError:
            pass          # a malformed decisions block must not fail the migration
    return AgentResponse(code=code, decisions=decisions, usage=usage, raw=text)
