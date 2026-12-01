"""Guided decoding: структурированный выход для локальной модели.

guided_chat(messages, schema) → dict
  один вызов локального провайдера с response_format json_schema (все
  четыре стека поддерживают: llama-server, LM Studio, Ollama, vLLM);
  400 от сервера (стек не понял schema) → фолбэк «просто верни JSON»
  с parse-проверкой и одним repair-повтором, где модели возвращается
  текст ошибки разбора.
_client_config() → (base_url, api_key, stack) из LLM_LOCAL_*; стек — явное
  LLM_LOCAL_STACK или авто-детект по порту (11434 → ollama, 1234 →
  lmstudio, 8000 → vllm, прочее → llama.cpp).
_loads(content) → dict снимает забор ```json, вырезает «размышления»
  <think>…</think> и бросает ValueError на ответе, который не JSON.
repair_plan(message, history, error) → dict — повторный запрос плана
  планировщика по схеме Plan, когда ответ модели не прошёл валидацию
  (подключение — app/planner.py::next_plan).
"""
from __future__ import annotations

import json
import os
import re
from urllib.parse import urlparse

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

STACKS = ("llama.cpp", "lmstudio", "ollama", "vllm")
PORT_STACK = {11434: "ollama", 1234: "lmstudio", 8000: "vllm"}
TIMEOUT = 120
LAST_USAGE: dict = {}  # токены последнего guided-вызова: их пишет в llm_calls вызывающий


def _normalize_stack(value: str) -> str:
    v = value.strip().lower().replace("_", "").replace("-", "").replace(" ", "")
    if v in ("llamacpp", "llama.cpp", "llamaserver", "llama"):
        return "llama.cpp"
    if v in ("lmstudio", "lms"):
        return "lmstudio"
    if v in ("ollama", "vllm"):
        return v
    return ""


def _client_config() -> tuple[str, str, str]:
    """(base_url, api_key, stack) локального провайдера — читается на каждый вызов."""
    base_url = os.environ.get("LLM_LOCAL_BASE_URL", "http://127.0.0.1:1234/v1").strip().rstrip("/")
    api_key = os.environ.get("LLM_LOCAL_API_KEY", "").strip() or "none"
    stack = _normalize_stack(os.environ.get("LLM_LOCAL_STACK", ""))
    if not stack:
        port = urlparse(base_url).port
        stack = PORT_STACK.get(port or 0, "llama.cpp")
    return base_url, api_key, stack


_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*|\s*```\s*$")
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def _loads(content: str) -> dict:
    """Ответ модели → dict; не JSON-объект — ValueError."""
    text = _THINK_RE.sub("", content or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    try:
        value = json.loads(text)
    except ValueError:
        # модель обернула JSON в текст: берём первый {...}-блок целиком
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"ответ модели не JSON: {text[:80]!r}") from None
        value = json.loads(text[start:end + 1])  # JSONDecodeError — подкласс ValueError
    if not isinstance(value, dict):
        raise ValueError(f"ожидался JSON-объект, пришло {type(value).__name__}")
    return value


def _validate_required(value: dict, schema: dict) -> None:
    missing = [k for k in schema.get("required", []) if k not in value]
    if missing:
        raise ValueError(f"нет обязательных полей: {missing}")
    for key, prop in (schema.get("properties") or {}).items():
        if key in value and isinstance(prop, dict) and prop.get("enum") and value[key] not in prop["enum"]:
            raise ValueError(f"{key}={value[key]!r} вне допустимых {prop['enum']}")


def _extra_body() -> dict:
    raw = os.environ.get("LLM_LOCAL_EXTRA_BODY", "").strip()
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


async def _post(client: httpx.AsyncClient, base_url: str, api_key: str, body: dict) -> httpx.Response:
    return await client.post(
        f"{base_url}/chat/completions", json=body,
        headers={"Authorization": f"Bearer {api_key}"},
    )


def _content_of(response: httpx.Response) -> str:
    data = response.json()
    usage = data.get("usage") or {}
    LAST_USAGE["input_tokens"] = LAST_USAGE.get("input_tokens", 0) + int(usage.get("prompt_tokens") or 0)
    LAST_USAGE["output_tokens"] = LAST_USAGE.get("output_tokens", 0) + int(usage.get("completion_tokens") or 0)
    return data["choices"][0]["message"].get("content") or ""


async def guided_chat(messages: list[dict], schema: dict, *, name: str = "answer",
                      temperature: float = 0.0) -> dict:
    """Один структурированный вызов локальной модели → dict по схеме."""
    base_url, api_key, stack = _client_config()
    model = os.environ.get("LLM_LOCAL_MODEL", "")
    LAST_USAGE.clear()
    body = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": name, "schema": schema, "strict": True},
        },
        **_extra_body(),
    }
    async with httpx.AsyncClient(trust_env=False, timeout=TIMEOUT) as client:
        r = await _post(client, base_url, api_key, body)  # сеть упала — исключение наверх
        if r.status_code == 200:
            content = _content_of(r)
            try:
                value = _loads(content)
                _validate_required(value, schema)
                return value
            except ValueError as e:
                error = str(e)
        elif r.status_code == 400:
            error = f"стек {stack} не принял response_format: {r.text[:120]}"
        else:
            r.raise_for_status()
            error = f"HTTP {r.status_code}"

        # фолбэк «просим JSON»: схема словами в промпте, затем repair с ошибкой
        ask = (
            "Ответь строго одним JSON-объектом без текста вокруг и без ```.\n"
            f"JSON-схема ответа: {json.dumps(schema, ensure_ascii=False)}"
        )
        fallback = {
            "model": model,
            "messages": [{"role": "system", "content": ask}, *messages],
            "temperature": temperature,
            **_extra_body(),
        }
        for _ in range(2):
            r = await _post(client, base_url, api_key, fallback)
            r.raise_for_status()
            content = _content_of(r)
            try:
                value = _loads(content)
                _validate_required(value, schema)
                return value
            except ValueError as e:
                error = str(e)
                fallback["messages"] = [
                    *fallback["messages"],
                    {"role": "assistant", "content": content[:2000]},
                    {"role": "user", "content": f"Ответ не прошёл проверку: {error}. "
                                                "Исправь и верни только JSON по схеме."},
                ]
    raise ValueError(f"guided_chat: модель не вернула валидный JSON ({error})")


async def repair_plan(message: str, error: str, schema: dict, system_prompt: str) -> dict:
    """Repair-план: невалидный Plan → повторный запрос со схемой и текстом ошибки."""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": message},
        {"role": "user", "content": f"Прошлый план не прошёл проверку схемы: {error[:300]}. "
                                    "Верни план заново строго по схеме Plan."},
    ]
    return await guided_chat(messages, schema, name="Plan")
