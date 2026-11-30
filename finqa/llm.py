"""LLM backends behind one interface: parse() for structured output, text() for free text.

Default from the environment: FINQA_LLM (a preset name) and FINQA_MODEL (model override).
Switch at runtime with configure(llm, model), the CLI/eval flags --llm/--model, or the API's
"llm"/"model" fields.

  preset      backend   model                                     runs on
  ollama-3b   openai    qwen2.5:3b-instruct  (default, free)      the `ollama` service in docker-compose.yml
  ollama      openai    qwen2.5:7b-instruct                       the `ollama` service
  qwen        mlx       mlx-community/Qwen2.5-7B-Instruct-4bit    the Mac's GPU via mlx-lm
  qwen-3b     mlx       mlx-community/Qwen2.5-3B-Instruct-4bit    the Mac's GPU via mlx-lm
  claude      claude    claude-opus-5-5 (use --model claude-haiku-5-5)   Anthropic API, ANTHROPIC_API_KEY

The "openai" backend is Ollama's OpenAI-compatible chat endpoint, FINQA_OPENAI_URL (default
http://localhost:11434/v1). Claude enforces the JSON schema server-side (structured outputs). The local
backends do not, so the schema is put in the prompt, the reply is validated with the same Pydantic
model, and one repair attempt is made on failure. Whatever the backend, the workflow's own checks
(allowed lists, citation ids) still apply.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from functools import lru_cache

from pydantic import BaseModel, ValidationError

from .config import LLM_EFFORT, LLM_MODEL

# Shorthands accepted by configure() / --llm.  name -> (backend, default model)
PRESETS = {
    "ollama-3b": ("openai", "qwen2.5:3b-instruct"),
    "ollama": ("openai", "qwen2.5:7b-instruct"),
    "qwen": ("mlx", "mlx-community/Qwen2.5-7B-Instruct-4bit"),
    "qwen-3b": ("mlx", "mlx-community/Qwen2.5-3B-Instruct-4bit"),
    "claude": ("claude", LLM_MODEL),
}
DEFAULT_PRESET = "ollama-3b"  # free and open source; override with FINQA_LLM

OPENAI_URL = os.environ.get("FINQA_OPENAI_URL", "http://localhost:11434/v1").rstrip("/")
# Max input tokens of the local models (= OLLAMA_CONTEXT_LENGTH in docker-compose.yml). A longer
# prompt is refused, never truncated.
LOCAL_CONTEXT = int(os.environ.get("FINQA_LOCAL_CONTEXT", "32768"))
MAX_OUT = 2048  # output cap of the local models

PRESET = DEFAULT_PRESET
BACKEND, MODEL = PRESETS[DEFAULT_PRESET]


def configure(llm: str | None = None, model: str | None = None) -> None:
    """Pick the backend (a PRESETS name) and optionally override its model.
    Defaults come from FINQA_LLM / FINQA_MODEL; call again at any time to switch."""
    global PRESET, BACKEND, MODEL
    name = (llm or os.environ.get("FINQA_LLM") or DEFAULT_PRESET).lower()
    if name not in PRESETS:
        raise ValueError(f"unknown llm '{name}', choose from {sorted(PRESETS)}")
    PRESET = name
    BACKEND, default = PRESETS[name]
    # FINQA_MODEL only applies when the backend also comes from the environment, so that
    # e.g. `--llm qwen` is not combined with a Claude model id left in the shell.
    MODEL = model or (os.environ.get("FINQA_MODEL") if llm is None else None) or default
    _mlx_model.cache_clear() if "_mlx_model" in globals() else None


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    seconds: float = 0.0
    log: list = field(default_factory=list)

    def add(self, name: str, tin: int, tout: int, seconds: float):
        self.input_tokens += tin
        self.output_tokens += tout
        self.calls += 1
        self.seconds += seconds
        self.log.append({"step": name, "backend": BACKEND, "in": tin, "out": tout, "s": round(seconds, 2)})


def model_name() -> str:
    return f"{BACKEND}:{MODEL}"


def available() -> bool:
    if os.environ.get("FINQA_OFFLINE") == "1":
        return False
    if BACKEND == "claude":
        if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            return True
        return os.path.exists(os.path.expanduser("~/.config/anthropic"))
    if BACKEND == "mlx":
        try:
            import mlx_lm  # noqa: F401
            return True
        except ImportError:
            return False
    if BACKEND == "openai":
        try:  # is Ollama running, and has it got the model?
            import requests
            r = requests.get(f"{OPENAI_URL}/models", timeout=2)
            return MODEL in {m["id"] for m in r.json().get("data", [])}
        except Exception:
            return False
    raise ValueError(f"unknown FINQA_LLM backend: {BACKEND}")


# ============================================================================ public API
def parse(name: str, system: str, user: str, schema: type[BaseModel], usage: Usage,
          max_tokens: int = 4000) -> BaseModel:
    """Structured output validated against a Pydantic model. Returns the parsed instance."""
    if BACKEND == "claude":
        return _claude_parse(name, system, user, schema, usage, max_tokens)
    return _local_parse(name, system, user, schema, usage, max_tokens)


def text(name: str, system: str, user: str, usage: Usage, max_tokens: int = 16000,
         effort: str | None = None) -> str:
    """Plain text completion (used by the writer and the RAG baseline)."""
    if BACKEND == "claude":
        return _claude_text(name, system, user, usage, max_tokens, effort)
    return _local_chat(name, system, user, usage, max_tokens)


# ============================================================================ Claude
_client = None


def _claude():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic(timeout=120, max_retries=2)
    return _client


def _claude_parse(name, system, user, schema, usage, max_tokens):
    t = time.time()
    resp = _claude().messages.parse(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema,
        output_config={"effort": LLM_EFFORT},
    )
    usage.add(name, resp.usage.input_tokens, resp.usage.output_tokens, time.time() - t)
    if resp.stop_reason == "refusal":
        raise RuntimeError("model refused")
    return resp.parsed_output


def _claude_text(name, system, user, usage, max_tokens, effort):
    t = time.time()
    with _claude().messages.stream(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort or LLM_EFFORT},
    ) as stream:
        resp = stream.get_final_message()
    usage.add(name, resp.usage.input_tokens, resp.usage.output_tokens, time.time() - t)
    if resp.stop_reason == "refusal":
        return "[refused]"
    return "".join(b.text for b in resp.content if b.type == "text")


# ============================================================================ local models
_JSON_INSTRUCTION = """

Reply with ONLY a JSON object (no prose, no markdown fences) of this shape:
{schema}"""


def compact_schema(schema: type[BaseModel]) -> str:
    """One-line type sketch of a Pydantic model, e.g. {"qtype": "numeric"|"both", "company": string|null}.
    ~4x fewer tokens than the full JSON Schema; the reply is still validated against the full model."""
    js = schema.model_json_schema()
    defs = js.get("$defs", {})

    def t(p: dict) -> str:
        if "$ref" in p:
            return t(defs[p["$ref"].split("/")[-1]])
        if "enum" in p:
            return "|".join(json.dumps(e) for e in p["enum"])
        if "anyOf" in p:
            return "|".join(t(x) for x in p["anyOf"])
        if p.get("type") == "array":
            return f"[{t(p.get('items', {}))}]"
        if p.get("type") == "object" and "properties" in p:
            return "{" + ", ".join(f'"{k}": {t(v)}' for k, v in p["properties"].items()) + "}"
        return p.get("type", "any")
    return t(js)


def _local_parse(name, system, user, schema, usage, max_tokens):
    sys_prompt = system + _JSON_INSTRUCTION.format(schema=compact_schema(schema))
    raw = _local_chat(name, sys_prompt, user, usage, max_tokens, json_mode=True)
    try:
        return schema.model_validate_json(_extract_json(raw))
    except (ValidationError, ValueError) as e:
        # one repair round: show the model its own output and the validation error
        fix = (f"{user}\n\nYour previous reply was invalid:\n{raw[:2000]}\n\nError: {str(e)[:500]}\n"
               "Return only the corrected JSON object.")
        raw = _local_chat(name + "_repair", sys_prompt, fix, usage, max_tokens, json_mode=True)
        return schema.model_validate_json(_extract_json(raw))


def _extract_json(raw: str) -> str:
    """Strip <think> blocks / code fences and return the outermost {...} object."""
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    raw = re.sub(r"```(?:json)?", "", raw)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in model output")
    # Small models copy the passage tag into id lists: [C2101, C2093] -> [2101, 2093]
    return re.sub(r"(?<=[\[,\s])C(\d+)(?=\s*[,\]])", r"\1", raw[start:end + 1])


def _local_chat(name, system, user, usage, max_tokens, json_mode: bool = False) -> str:
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    t = time.time()
    if BACKEND == "mlx":
        out, tin, tout = _mlx_generate(messages, max_tokens)
    elif BACKEND == "openai":
        out, tin, tout = _openai_generate(messages, max_tokens, json_mode)
    else:
        raise ValueError(f"unknown FINQA_LLM backend: {BACKEND}")
    usage.add(name, tin, tout, time.time() - t)
    return out


@lru_cache(maxsize=1)
def _mlx_model():
    from mlx_lm import load
    return load(MODEL)


def _mlx_generate(messages, max_tokens):
    from mlx_lm import generate
    model, tok = _mlx_model()
    prompt = tok.apply_chat_template(messages, add_generation_prompt=True, tokenize=False)
    tin = len(tok.encode(prompt))
    if tin > LOCAL_CONTEXT:
        raise ValueError(f"prompt is {tin} tokens, over the local context window ({LOCAL_CONTEXT})")
    out = generate(model, tok, prompt=prompt, max_tokens=min(max_tokens, 2048), verbose=False)
    return out, tin, len(tok.encode(out))


def _openai_generate(messages, max_tokens, json_mode):
    """POST /chat/completions on Ollama's OpenAI-compatible endpoint."""
    import requests
    body = {"model": MODEL, "messages": messages, "max_tokens": min(max_tokens, MAX_OUT), "temperature": 0}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = requests.post(f"{OPENAI_URL}/chat/completions", json=body, timeout=600)
    r.raise_for_status()
    d = r.json()
    u = d.get("usage") or {}
    return d["choices"][0]["message"]["content"] or "", u.get("prompt_tokens", 0), u.get("completion_tokens", 0)


configure()  # initialise from environment
