"""HTTP API for container / cloud deployment (plan 15.6).

  uvicorn api:app --host 0.0.0.0 --port 8080
  curl -s localhost:8080/ask -H 'content-type: application/json' -d '{"question": "Why did 3M sales drop in Q2 2023?"}'
"""
from __future__ import annotations

import threading
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI
from pydantic import BaseModel

load_dotenv()  # API keys from .env when run outside Docker

from finqa import llm
from finqa.workflow import answer

app = FastAPI(title="10-Q cited QA", version="0.1.0")


class AskRequest(BaseModel):
    question: str
    method: Literal["semantic", "bm25", "hybrid"] = "hybrid"
    llm: str | None = None    # preset: ollama-3b (default) | ollama | qwen | qwen-3b | claude
    model: str | None = None  # override the preset's model id
    writer: bool | None = None  # LLM writes the final answer (default: on, FINQA_WRITER)


# The models the web page offers: (label, preset, model id). Only those that work right now are
# shown: the Qwen models once Ollama has them, Claude once ANTHROPIC_API_KEY is set.
CHOICES = [
    ("Qwen2.5-3B (free, runs locally)", "ollama-3b", None),
    ("Qwen2.5-7B (free, runs locally, slower)", "ollama", None),
    ("Claude Haiku 5.5 (Anthropic API, paid)", "claude", "claude-haiku-5-5"),
]

_lock = threading.Lock()  # the backend choice is process-global; serialize switching requests


def _available(preset: str, model: str | None) -> bool:
    with _lock:
        try:
            llm.configure(preset, model)
            return llm.available()
        finally:
            llm.configure()  # back to the server default


@app.get("/health")
def health():
    models = [{"label": label, "llm": preset, "model": model} for label, preset, model in CHOICES
              if _available(preset, model)]
    return {"ok": True, "llm": llm.model_name(), "preset": llm.PRESET, "llm_available": llm.available(),
            "models": models, "presets": sorted(llm.PRESETS)}


@app.post("/ask")
def ask(req: AskRequest):
    if req.llm or req.model:
        with _lock:
            llm.configure(req.llm, req.model)
            try:
                return answer(req.question, method=req.method, writer=req.writer)
            finally:
                llm.configure()  # back to the server default
    return answer(req.question, method=req.method, writer=req.writer)
