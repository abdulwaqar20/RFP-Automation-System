"""Optional LLM step (plan.md stages 7 and 12-13), on the self-hosted Qwen model (Colab worker or local Ollama).

What it does, per eligibility question:
  - rewrites a template yes/no question into a specific one, and
  - says whether the requirement can be read two ways (e.g. CDNS #4: "3 years" or "3 systems"?).
Validation (stage 13): a rewrite that drops any number from the requirement, or invents one, is rejected and the
template wording is kept. Ambiguity notes only add a flag for a human; they never change a threshold.

Small model, small inputs (plan §2.1): one requirement per call, JSON-only answers, temperature 0, thinking off,
streaming through the Cloudflare tunnel. The step is skipped (never fails the job) when no LLM is configured or the
worker is offline.

Settings (environment or ./.env): LLM_BASE_URL, LLM_API_KEY, LLM_MODEL, LLM_TIMEOUT, LLM_STREAM,
LLM_REASONING_EFFORT (default "none": turns Qwen3 thinking off; ignored by Qwen2.5).
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("rfp.llm")

PROMPT = """You help a bid team check ONE requirement from a Pakistani government tender.
Use ONLY the requirement text below. Do not add conditions, numbers or documents that are not in it.

Requirement (verbatim from the tender):
\"\"\"{requirement}\"\"\"

Return a JSON object with exactly these keys:
"question": one short plain-English question a company manager can answer Yes or No. Keep EVERY number, amount,
  duration and qualifier (such as "AI related", "cumulative", "in Pakistan") exactly as in the requirement.
"ambiguous": true only if a careful reader could understand the requirement in two clearly different ways
  (for example a number whose unit is unclear); otherwise false.
"ambiguity": if ambiguous, one sentence naming the two readings; otherwise "".
"""


@dataclass
class LlmConfig:
    base_url: str
    api_key: str
    model: str
    timeout: float = 120
    stream: bool = True
    reasoning_effort: str = "none"


def _read_env_file(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
    return values


DEFAULT_ENV = Path(__file__).resolve().parents[1] / ".env"   # RFP-Evaluation/.env, whatever the working folder is


def load_config(env_file: str | Path = DEFAULT_ENV) -> LlmConfig | None:
    """Environment variables win over .env. Returns None when no LLM is configured."""
    file_values = _read_env_file(Path(env_file))
    get = lambda k, d="": os.environ.get(k, file_values.get(k, d))  # noqa: E731
    base = get("LLM_BASE_URL")
    if not base or "xxxx" in base:   # unset, or still the .env.example placeholder
        return None
    return LlmConfig(base_url=base.rstrip("/"), api_key=get("LLM_API_KEY") or "none",
                     model=get("LLM_MODEL", "qwen2.5:14b"), timeout=float(get("LLM_TIMEOUT", "120")),
                     stream=get("LLM_STREAM", "true").lower() == "true",
                     reasoning_effort=get("LLM_REASONING_EFFORT", "none"))


class LlmClient:
    def __init__(self, cfg: LlmConfig):
        from openai import OpenAI
        self.cfg = cfg
        self.client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key, timeout=cfg.timeout, max_retries=1)

    def available(self) -> bool:
        try:
            self.client.models.list(timeout=10)
            return True
        except Exception as exc:   # offline worker, wrong key, wrong URL
            log.warning("LLM not reachable at %s: %s", self.cfg.base_url, exc)
            return False

    def complete_json(self, prompt: str, max_tokens: int = 400) -> dict:
        request = {"model": self.cfg.model, "messages": [{"role": "user", "content": prompt}], "temperature": 0,
                   "seed": 7, "max_tokens": max_tokens, "response_format": {"type": "json_object"}}
        if self.cfg.reasoning_effort:
            request["reasoning_effort"] = self.cfg.reasoning_effort
        last_error = None
        for _ in range(2):   # one retry when the reply is not valid JSON
            if self.cfg.stream:   # keeps bytes flowing so the Cloudflare tunnel does not close the request
                parts = [c.choices[0].delta.content or "" for c in self.client.chat.completions.create(
                    **request, stream=True) if c.choices]
                content = "".join(parts)
            else:
                content = self.client.chat.completions.create(**request).choices[0].message.content or ""
            try:
                return parse_json(content)
            except ValueError as exc:
                last_error = exc
        raise ValueError(f"model did not return valid JSON: {last_error}")


def parse_json(content: str) -> dict:
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        raise ValueError("no JSON object in the reply")
    data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data


def numbers_in(text: str) -> set[str]:
    """Digit groups, normalised ("02" -> "2", "1,800,000" -> "1800000"), for the no-number-lost check."""
    return {str(int(n.replace(",", ""))) for n in re.findall(r"\d[\d,]*", text) if n.replace(",", "").isdigit()}


def check_rewrite(requirement: str, question: str) -> str | None:
    """Stage 13 validation. Returns the reason to reject, or None when the rewrite is acceptable."""
    if not isinstance(question, str) or not question.strip():
        return "empty question"
    if len(question) > 400:
        return "question too long"
    if not question.rstrip().endswith("?"):
        return "not a question"
    missing = numbers_in(requirement) - numbers_in(question)
    if missing:
        return f"drops number(s) {sorted(missing)}"
    invented = numbers_in(question) - numbers_in(requirement)
    if invented:
        return f"adds number(s) {sorted(invented)} not in the requirement"
    return None


def review_questions(questions: list[dict], result: dict, client, progress=None) -> dict:
    """Rewrites eligibility yes/no questions and adds ambiguity flags, in place. Returns a summary."""
    findings = {f["id"]: f for f in result["findings"]}
    todo = [q for q in questions if q["group"] == "eligibility"]
    stats = {"model": getattr(getattr(client, "cfg", None), "model", None), "checked": 0, "rewritten": 0,
             "rejected": 0, "ambiguous": 0, "errors": 0}
    for i, q in enumerate(todo):
        if progress:
            progress("Checking questions with the AI model", i, len(todo))
        f = findings.get(q["finding_ids"][0], {})
        requirement = f.get("data", {}).get("requirement") or q["source"]["text"]
        try:
            out = client.complete_json(PROMPT.format(requirement=requirement))
        except Exception as exc:
            stats["errors"] += 1
            log.warning("LLM review of %s failed: %s", q["qid"], exc)
            continue
        stats["checked"] += 1
        note = {"rewritten": False}
        if q["type"] == "yes_no":
            reason = check_rewrite(requirement, out.get("question"))
            if reason is None:
                note.update(rewritten=True, template_text=q["text"])
                q["text"] = out["question"].strip()
                stats["rewritten"] += 1
            else:
                note["rejected"] = reason
                stats["rejected"] += 1
        if out.get("ambiguous") is True and str(out.get("ambiguity") or "").strip():
            stats["ambiguous"] += 1
            if not any("not clear" in fl or "unclear" in fl for fl in q["flags"]):
                q["flags"].append(f"AI check: possibly ambiguous — {str(out['ambiguity']).strip()[:300]}")
        q["llm"] = note
    if progress:
        progress("Checking questions with the AI model", len(todo), len(todo))
    return stats