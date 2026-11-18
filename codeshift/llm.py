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
import re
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

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.calls += other.calls


@dataclass
class AgentResponse:
    code: str
    decisions: list[dict] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw: str = ""


SYSTEM_PROMPT = """You migrate JavaScript to TypeScript.

Rules:
1. Preserve runtime behaviour exactly. Do not refactor, rename, or "improve" anything.
2. The result must compile under `tsc --strict`.
3. Infer precise types. Use `any` only when no more specific type is knowable;
   never use it merely to silence an error.
4. Do not add `@ts-ignore`, `@ts-expect-error` or `@ts-nocheck`.
5. Keep the module system as it is. If the file uses `require`/`module.exports`,
   keep CommonJS; do not convert it to ESM.
6. Return the complete file. Never abbreviate with comments like "... unchanged ...".

Respond with exactly two fenced blocks and nothing else:

```typescript
<the complete migrated file>
```
```json
{"decisions": [{"symbol": "name", "type": "the TypeScript type you chose", "rationale": "one short line"}]}
```

List in `decisions` every exported or otherwise cross-file symbol you assigned
a type to. This record is what later files are shown so the repository stays
internally consistent."""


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
        f"Your migration of `{rel_path}` does not compile under `tsc --strict`.\n\n"
        f"## Compiler errors\n\n{listed}\n\n"
        f"## Current content of {rel_path}\n\n```typescript\n{current}\n```\n\n"
        "Fix the errors. Give a precise type rather than widening to `any`, and do "
        "not add suppression comments. Return the complete corrected file in the "
        "same two-block format."
    )


class LLMClient:
    def __init__(self, provider: str = "anthropic",
                 model: str = "claude-haiku-5-5",
                 temperature: float | None = None, max_tokens: int = 16000):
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
        msg = self._client.messages.create(**kwargs)
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        usage = Usage(input_tokens=msg.usage.input_tokens,
                      output_tokens=msg.usage.output_tokens, calls=1)
        return _parse(text, usage)

    def _fake(self, user_prompt: str) -> AgentResponse:
        """Echo the source back unchanged, so the pipeline runs with no API key.

        The prompt's last fenced block is the file to migrate, and it is
        extracted with the same fence-aware logic used on real responses.
        """
        marker = "## The file to migrate"
        tail = user_prompt[user_prompt.rfind(marker):] if marker in user_prompt else user_prompt
        code, _ = extract_blocks(tail)
        usage = Usage(input_tokens=len(user_prompt) // 4,
                      output_tokens=len(code) // 4, calls=1)
        return AgentResponse(code=code, decisions=[], usage=usage, raw="<fake>")


def _parse(text: str, usage: Usage) -> AgentResponse:
    code, json_text = extract_blocks(text)
    decisions: list[dict] = []
    if json_text.strip():
        try:
            decisions = json.loads(json_text).get("decisions", [])
        except json.JSONDecodeError:
            pass          # a malformed decisions block must not fail the migration
    return AgentResponse(code=code, decisions=decisions, usage=usage, raw=text)
