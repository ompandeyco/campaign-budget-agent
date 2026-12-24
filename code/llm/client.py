"""Provider-agnostic LLM client with caching, retries, JSON mode, vision, and usage logging."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_DIR = REPO_ROOT / "code" / ".cache" / "llm"
DEFAULT_USAGE_LOG = REPO_ROOT / "code" / "evaluation" / "llm_usage.jsonl"

# Per-1M-token USD pricing (input, output)
DEFAULT_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-pro": (1.25, 10.00),
    "claude-3-5-sonnet-latest": (3.00, 15.00),
    "claude-3-5-haiku-latest": (0.80, 4.00),
}


class MissingAPIKeyError(RuntimeError):
    """Raised when no LLM API key is configured."""


class QuotaExhaustedError(RuntimeError):
    """Raised when daily quota or consecutive 429 rate limits exhaust retries."""


def load_dotenv(env_path: Path | None = None) -> None:
    """Load key=value pairs from .env into os.environ without overwriting existing vars."""
    path = env_path or (REPO_ROOT / ".env")
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


@dataclass
class UsageRecord:
    timestamp: str
    stage: str
    case_id: str | None
    provider: str
    model: str
    cache_hit: bool
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float


@dataclass
class LLMClient:
    """Provider-agnostic LLM client configured via environment variables."""

    provider: str = ""
    model: str = ""
    api_key: str = ""
    base_url: str = ""
    cache_dir: Path = field(default_factory=lambda: DEFAULT_CACHE_DIR)
    usage_log_path: Path = field(default_factory=lambda: DEFAULT_USAGE_LOG)
    max_retries: int = 5
    requests_per_minute: int = 30
    max_consecutive_429: int = 8
    usage_log: list[UsageRecord] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _consecutive_429: int = field(default=0, init=False, repr=False)
    _last_req_ts: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        load_dotenv()
        if not self.provider:
            self.provider = os.getenv("LLM_PROVIDER", "openai").lower()
        if not self.model:
            self.model = os.getenv("LLM_MODEL", "gpt-4o-mini")
        if not self.api_key:
            self.api_key = (
                os.getenv("LLM_API_KEY")
                or os.getenv("OPENAI_API_KEY")
                or os.getenv("GEMINI_API_KEY")
                or os.getenv("ANTHROPIC_API_KEY")
                or ""
            )
        if not self.base_url:
            self.base_url = os.getenv("LLM_BASE_URL", "")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.usage_log_path.parent.mkdir(parents=True, exist_ok=True)

    @classmethod
    def for_vision(cls, cache_dir: Path | None = None, usage_log_path: Path | None = None) -> "LLMClient":
        """Construct a client using VISION_* env vars if set, falling back to LLM_*."""
        load_dotenv()
        provider = (os.getenv("VISION_PROVIDER") or os.getenv("LLM_PROVIDER") or "openai").lower()
        model = os.getenv("VISION_MODEL") or os.getenv("LLM_MODEL") or "gpt-4o-mini"
        api_key = (
            os.getenv("VISION_API_KEY")
            or os.getenv("LLM_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or os.getenv("GEMINI_API_KEY")
            or os.getenv("ANTHROPIC_API_KEY")
            or ""
        )
        return cls(
            provider=provider,
            model=model,
            api_key=api_key,
            cache_dir=cache_dir or DEFAULT_CACHE_DIR,
            usage_log_path=usage_log_path or DEFAULT_USAGE_LOG,
        )

    def require_api_key(self) -> None:
        if not self.api_key:
            raise MissingAPIKeyError(
                "No LLM API key configured. Copy .env.example to .env and set "
                "LLM_PROVIDER, LLM_MODEL, and LLM_API_KEY (or export them in your environment)."
            )

    def _estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        in_rate, out_rate = DEFAULT_PRICING_PER_1M.get(self.model, (0.0, 0.0))
        return round((input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0, 8)

    def _log_usage(
        self,
        stage: str,
        case_id: str | None,
        cache_hit: bool,
        input_tokens: int,
        output_tokens: int,
    ) -> UsageRecord:
        rec = UsageRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            stage=stage,
            case_id=case_id,
            provider=self.provider,
            model=self.model,
            cache_hit=cache_hit,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=0.0 if cache_hit else self._estimate_cost(input_tokens, output_tokens),
        )
        with self._lock:
            self.usage_log.append(rec)
            with open(self.usage_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec.__dict__) + "\n")
        return rec

    def _cache_key(self, payload: Any) -> str:
        raw = json.dumps({"model": self.model, "provider": self.provider, "payload": payload}, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _read_cache(self, key: str) -> str | None:
        path = self.cache_dir / f"{key}.json"
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("content")

    def _write_cache(self, key: str, content: str) -> None:
        path = self.cache_dir / f"{key}.json"
        path.write_text(json.dumps({"model": self.model, "content": content}, ensure_ascii=False), encoding="utf-8")

    def _throttle(self) -> None:
        if self.requests_per_minute <= 0:
            return
        min_interval = 60.0 / float(self.requests_per_minute)
        with self._lock:
            now = time.monotonic()
            wait = min_interval - (now - self._last_req_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_req_ts = time.monotonic()

    def _http_post(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            self._throttle()
            req = urllib.request.Request(url, data=body, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    with self._lock:
                        self._consecutive_429 = 0
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last_err = exc
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                if exc.code == 429:
                    if "PerDay" in err_body or "GenerateRequestsPerDay" in err_body:
                        raise QuotaExhaustedError(
                            f"Daily API quota exhausted for model={self.model!r}. Switch model or API key in .env.\n{err_body[:400]}"
                        ) from exc
                    with self._lock:
                        self._consecutive_429 += 1
                        consec = self._consecutive_429
                    if consec >= self.max_consecutive_429:
                        raise QuotaExhaustedError(
                            f"Hit {consec} consecutive HTTP 429 rate-limit responses. Stopping cleanly."
                        ) from exc
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_retries:
                    base_sleep = 5.0 if exc.code == 429 else 2.0
                    delay = min(60.0, base_sleep * (2**attempt)) * random.uniform(0.8, 1.3)
                    time.sleep(delay)
                    continue
                raise
            except urllib.error.URLError as exc:
                last_err = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(min(60.0, 2.0 * (2**attempt)))
                    continue
                raise
        raise RuntimeError(f"LLM request failed after {self.max_retries} attempts: {last_err}")

    def _call_provider(
        self,
        messages: list[dict[str, Any]],
        json_mode: bool = False,
        temperature: float = 0.0,
    ) -> tuple[str, int, int]:
        self.require_api_key()

        if self.provider in ("openai", "openai-compatible"):
            base = self.base_url.rstrip("/") if self.base_url else "https://api.openai.com/v1"
            url = f"{base}/chat/completions"
            payload: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": temperature}
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            data = self._http_post(
                url,
                {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
                payload,
            )
            usage = data.get("usage", {})
            return (
                data["choices"][0]["message"]["content"],
                int(usage.get("prompt_tokens", 0)),
                int(usage.get("completion_tokens", 0)),
            )

        if self.provider == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
            contents = []
            for m in messages:
                role = "user" if m["role"] in ("user", "system") else "model"
                c = m["content"]
                if isinstance(c, str):
                    parts: list[dict[str, Any]] = [{"text": c}]
                else:
                    parts = []
                    for item in c:
                        if item["type"] == "text":
                            parts.append({"text": item["text"]})
                        elif item["type"] == "image_url":
                            url_val = item["image_url"]["url"]
                            header, b64 = url_val.split(",", 1)
                            mime = header.split(";")[0].split(":", 1)[1]
                            parts.append({"inline_data": {"mime_type": mime, "data": b64}})
                contents.append({"role": role, "parts": parts})
            gen_cfg: dict[str, Any] = {"temperature": temperature}
            if json_mode:
                gen_cfg["responseMimeType"] = "application/json"
            data = self._http_post(url, {"Content-Type": "application/json"}, {"contents": contents, "generationConfig": gen_cfg})
            usage = data.get("usageMetadata", {})
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            return (
                text,
                int(usage.get("promptTokenCount", 0)),
                int(usage.get("candidatesTokenCount", 0)),
            )

        raise NotImplementedError(f"Unsupported LLM_PROVIDER: {self.provider!r}")

    def complete_json(
        self,
        messages: list[dict[str, Any]],
        stage: str,
        case_id: str | None = None,
        validator: Callable[[dict[str, Any]], None] | None = None,
        temperature: float = 0.0,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Request JSON output with caching, schema validation, and retry on invalid output."""
        key = self._cache_key({"stage": stage, "messages": messages, "json_mode": True})
        if use_cache:
            cached = self._read_cache(key)
            if cached is not None:
                parsed = json.loads(cached)
                if validator:
                    validator(parsed)
                self._log_usage(stage, case_id, True, 0, 0)
                return parsed

        last_err: Exception | None = None
        cur_messages = list(messages)
        for attempt in range(self.max_retries):
            raw, in_tok, out_tok = self._call_provider(cur_messages, json_mode=True, temperature=temperature)
            self._log_usage(stage, case_id, False, in_tok, out_tok)
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise ValueError("Expected top-level JSON object")
                if validator:
                    validator(parsed)
                if use_cache:
                    self._write_cache(key, json.dumps(parsed, ensure_ascii=False))
                return parsed
            except Exception as exc:
                last_err = exc
                cur_messages.append({"role": "assistant", "content": raw})
                cur_messages.append({
                    "role": "user",
                    "content": f"Your JSON failed validation ({exc}). Fix it and return valid JSON only.",
                })
        raise ValueError(f"Failed to obtain valid JSON for stage={stage}: {last_err}")

    def complete_text(
        self,
        messages: list[dict[str, Any]],
        stage: str,
        case_id: str | None = None,
        validator: Callable[[str], None] | None = None,
        temperature: float = 0.0,
        use_cache: bool = True,
    ) -> str:
        """Request plain-text output with caching, validation, and retry."""
        key = self._cache_key({"stage": stage, "messages": messages, "json_mode": False})
        if use_cache:
            cached = self._read_cache(key)
            if cached is not None:
                if validator:
                    validator(cached)
                self._log_usage(stage, case_id, True, 0, 0)
                return cached

        last_err: Exception | None = None
        cur_messages = list(messages)
        for _ in range(self.max_retries):
            raw, in_tok, out_tok = self._call_provider(cur_messages, json_mode=False, temperature=temperature)
            self._log_usage(stage, case_id, False, in_tok, out_tok)
            try:
                text = raw.strip()
                if validator:
                    validator(text)
                if use_cache:
                    self._write_cache(key, text)
                return text
            except Exception as exc:
                last_err = exc
                cur_messages.append({"role": "assistant", "content": raw})
                cur_messages.append({
                    "role": "user",
                    "content": f"Your response failed validation ({exc}). Fix it and respond concisely.",
                })
        raise ValueError(f"Failed to obtain valid text for stage={stage}: {last_err}")

    @staticmethod
    def encode_image_data_url(image_path: Path) -> str:
        mime = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"
        b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"

    def summary(self) -> dict[str, Any]:
        return {
            "calls": len(self.usage_log),
            "cache_hits": sum(1 for r in self.usage_log if r.cache_hit),
            "input_tokens": sum(r.input_tokens for r in self.usage_log),
            "output_tokens": sum(r.output_tokens for r in self.usage_log),
            "estimated_cost_usd": round(sum(r.estimated_cost_usd for r in self.usage_log), 6),
        }
