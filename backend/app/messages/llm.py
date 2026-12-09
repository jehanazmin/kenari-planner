"""Minimal LLM harness: provider adapters (Anthropic / OpenAI-compatible), structured output with schema
validation, retries with error feedback, timeouts, response cache, token accounting and JSONL tracing."""
import hashlib
import json
import threading
import time
import uuid
from pathlib import Path

import httpx
from pydantic import ValidationError

from ..config import ROOT, settings
from .schema import Extraction

PROMPT_VERSION = "extract_v2"   # v2: fewer false injection flags, arrival window = original window
PROMPT_FILE = ROOT / "backend" / "app" / "prompts" / f"{PROMPT_VERSION}.md"
TRACE_FILE = settings.DATA_DIR / "llm_traces.jsonl"
CACHE_FILE = settings.DATA_DIR / "llm_cache.json"
DEFAULT_MODELS = {"anthropic": "claude-haiku-4-5", "openai": "gpt-4o-mini"}
_lock = threading.Lock()


class LLMUnavailable(Exception):
    pass


class LLMClient:
    def __init__(self):
        self.provider = settings.LLM_PROVIDER
        self.model = settings.LLM_MODEL or DEFAULT_MODELS.get(self.provider, "")
        self.http = httpx.Client(timeout=settings.LLM_TIMEOUT_S)
        self.cache = {}
        if CACHE_FILE.exists():
            try:
                self.cache = json.loads(CACHE_FILE.read_text())
            except Exception:
                self.cache = {}
        self.usage = dict(calls=0, cache_hits=0, input_tokens=0, output_tokens=0, failures=0, validation_retries=0)
        self.down_until = 0.0  # simple circuit breaker

    @property
    def enabled(self):
        if self.provider == "anthropic":
            return bool(settings.ANTHROPIC_API_KEY)
        if self.provider == "openai":
            return bool(settings.OPENAI_API_KEY)
        return False

    def status(self):
        return dict(provider=self.provider, model=self.model, enabled=self.enabled, prompt_version=PROMPT_VERSION,
                    circuit_open=time.time() < self.down_until, **self.usage)

    # ------------------------------------------------------------------ raw calls
    def _anthropic(self, system, user, schema):
        body = dict(model=self.model, max_tokens=1200, temperature=0, system=system,
                    messages=[{"role": "user", "content": user}],
                    tools=[{"name": "record_extraction", "description": "Record the structured extraction", "input_schema": schema}],
                    tool_choice={"type": "tool", "name": "record_extraction"})
        r = self.http.post("https://api.anthropic.com/v1/messages", json=body,
                           headers={"x-api-key": settings.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"})
        r.raise_for_status()
        d = r.json()
        u = d.get("usage", {})
        out = next((c["input"] for c in d["content"] if c["type"] == "tool_use"), None)
        return out, u.get("input_tokens", 0), u.get("output_tokens", 0)

    def _openai_post(self, body):
        """POST to an OpenAI-compatible chat endpoint. Newer models reject `temperature` and `max_tokens`;
        if the API says a parameter is unsupported, drop/rename it and retry once."""
        url = settings.OPENAI_BASE_URL.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {settings.OPENAI_API_KEY}"}
        for _ in range(3):
            r = self.http.post(url, json=body, headers=headers)
            if r.status_code == 400:
                msg = r.text.lower()
                if "temperature" in msg and "temperature" in body:
                    body = {k: v for k, v in body.items() if k != "temperature"}; continue
                if "max_tokens" in msg and "max_tokens" in body:
                    body = dict({k: v for k, v in body.items() if k != "max_tokens"}, max_completion_tokens=body["max_tokens"]); continue
                if "response_format" in msg and "response_format" in body:
                    body = {k: v for k, v in body.items() if k != "response_format"}; continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()
        return r.json()

    def _openai(self, system, user, schema):
        body = dict(model=self.model, temperature=0, response_format={"type": "json_object"},
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
        d = self._openai_post(body)
        u = d.get("usage", {})
        txt = d["choices"][0]["message"]["content"] or ""
        txt = txt.strip()
        if txt.startswith("```"):
            txt = txt.strip("`").split("\n", 1)[-1]
        txt = txt[txt.find("{"): txt.rfind("}") + 1] if "{" in txt else txt
        return json.loads(txt), u.get("prompt_tokens", 0), u.get("completion_tokens", 0)

    def text(self, system, user, max_tokens=500):
        """Free-text completion (used only to polish explanations; output is checked by the caller)."""
        if not self.enabled or time.time() < self.down_until:
            raise LLMUnavailable("llm disabled")
        try:
            if self.provider == "anthropic":
                r = self.http.post("https://api.anthropic.com/v1/messages", json=dict(model=self.model, max_tokens=max_tokens, temperature=0, system=system,
                                   messages=[{"role": "user", "content": user}]),
                                   headers={"x-api-key": settings.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"})
                r.raise_for_status(); d = r.json()
                self._account(d["usage"]["input_tokens"], d["usage"]["output_tokens"])
                return "".join(c.get("text", "") for c in d["content"])
            # reasoning models spend part of the token budget on hidden reasoning, so allow more than the visible text needs
            d = self._openai_post(dict(model=self.model, temperature=0, max_tokens=max(max_tokens, 2000),
                                       messages=[{"role": "system", "content": system}, {"role": "user", "content": user}]))
            self._account(d["usage"]["prompt_tokens"], d["usage"]["completion_tokens"])
            return d["choices"][0]["message"]["content"]
        except Exception as e:
            self.usage["failures"] += 1
            self.down_until = time.time() + 60
            raise LLMUnavailable(str(e))

    def _account(self, i, o):
        self.usage["calls"] += 1; self.usage["input_tokens"] += i; self.usage["output_tokens"] += o

    # ------------------------------------------------------------------ structured extraction
    def extract(self, text, today, master, msg_id="?"):
        if not self.enabled:
            raise LLMUnavailable("no LLM configured (LLM_PROVIDER / API key)")
        if time.time() < self.down_until:
            raise LLMUnavailable("circuit breaker open after recent failures")
        key = hashlib.sha256(f"{PROMPT_VERSION}|{self.model}|{today}|{text}".encode()).hexdigest()
        if key in self.cache:
            self.usage["cache_hits"] += 1
            self._trace(msg_id, "cache_hit", 0, 0, 0, None)
            return Extraction.model_validate(self.cache[key])
        schema = Extraction.model_json_schema()
        cal = {d: lab for d, lab in master.calendar.items() if today - 3 <= d <= today + 25}
        system = PROMPT_FILE.read_text().format(
            today=today, today_plus_1=today + 1, today_minus_1=today - 1, today_plus_2=today + 2, calendar=json.dumps(cal),
            stations=json.dumps(master.station_alias_text()), products=json.dumps({k: v["name"] for k, v in master.products.items()}),
            materials=", ".join(master.materials), schema=json.dumps(schema))
        user = f"<message>\n{text}\n</message>"
        err = None
        for attempt in range(settings.LLM_RETRIES + 1):
            t0 = time.perf_counter()
            u = user if err is None else user + f"\nYour previous output failed validation: {err}. Return corrected JSON only."
            try:
                raw, ti, to = (self._anthropic if self.provider == "anthropic" else self._openai)(system, u, schema)
                self._account(ti, to)
                out = Extraction.model_validate(raw)
                self._trace(msg_id, "ok", attempt, ti, to, None, (time.perf_counter() - t0) * 1000)
                with _lock:
                    self.cache[key] = out.model_dump()
                    CACHE_FILE.write_text(json.dumps(self.cache))
                return out
            except ValidationError as e:
                err = str(e)[:500]; self.usage["validation_retries"] += 1
                self._trace(msg_id, "invalid", attempt, 0, 0, err)
            except Exception as e:
                self.usage["failures"] += 1
                self._trace(msg_id, "error", attempt, 0, 0, str(e)[:300])
                if attempt == settings.LLM_RETRIES:
                    self.down_until = time.time() + 60
                    raise LLMUnavailable(str(e))
                time.sleep(0.5 * (2 ** attempt))
        raise LLMUnavailable(f"invalid structured output after retries: {err}")

    def _trace(self, msg_id, status, attempt, ti, to, err, ms=None):
        rec = dict(ts=time.time(), trace_id=uuid.uuid4().hex[:12], msg_id=msg_id, prompt_version=PROMPT_VERSION, provider=self.provider,
                   model=self.model, status=status, attempt=attempt, input_tokens=ti, output_tokens=to, latency_ms=round(ms or 0, 1), error=err)
        with _lock:
            with open(TRACE_FILE, "a") as f:
                f.write(json.dumps(rec) + "\n")
