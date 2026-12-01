"""Пул провайдеров модели: облако и локаль под одним контрактом.

    # .env: порядок пула и параметры каждого провайдера
    LLM_PROVIDER_ORDER=cloud,local
    LLM_CLOUD_BASE_URL=...   LLM_CLOUD_MODEL=...   LLM_CLOUD_API_KEY=...
    LLM_LOCAL_BASE_URL=...   LLM_LOCAL_MODEL=...   LLM_LOCAL_STACK=llama.cpp

Контракт (его ждут app/llm.py, app/main.py, evals/run_evals.py, tests/smoke.py):

  Provider(name, model, client) — cooldown_until, live(), cool_down(),
    describe() → {"name", "model"} для манифеста прогона батареи.
  setup_pool() → список Provider по LLM_PROVIDER_ORDER; провайдер без
    LLM_<ИМЯ>_BASE_URL пропускается; пустой пул — SystemExit.
  resolve(trace_id, agent_id) → Provider: sticky по trace_id — ход живёт
    на одной модели; без решения — первый живой.
  run(agent, run_input, *, trace_id, agent_id) → (результат Runner, Provider):
    429 / 5xx / таймаут / сетевая ошибка → кулдаун и следующий провайдер;
    400/401/403 — ошибка вызова, у соседа она будет той же: сразу наверх.
  route_turn(trace_id, message) → трек: router выбирает трек хода, трек
    приклеивает ход к провайдеру (simple_read/kb/action → local,
    complex → cloud); при ROUTING_MODE=off не решает.

Дополнительная ручка: LLM_<ИМЯ>_EXTRA_BODY — JSON, который уходит в тело
каждого запроса к провайдеру (например {"reasoning_effort": "none"} у
Ollama выключает «размышления» qwen3 и экономит токены).
"""
from __future__ import annotations

import dataclasses
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

ROOT = Path(__file__).resolve().parent.parent

RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
# трек хода → предпочтительный провайдер (шаг 7 / гибрид шага 9)
TRACK_PROVIDER = {"simple_read": "local", "kb": "local", "action": "local", "complex": "cloud"}


def _cooldown_sec() -> float:
    return float(os.environ.get("LLM_FAILOVER_COOLDOWN_SEC", "60"))


@dataclass
class Provider:
    name: str
    model: str
    client: Any
    cooldown_until: float = 0.0
    extra_body: dict | None = None

    def live(self) -> bool:
        """Не на кулдауне после 429/5xx/таймаута."""
        return time.monotonic() >= self.cooldown_until

    def cool_down(self, seconds: float | None = None) -> None:
        self.cooldown_until = time.monotonic() + (_cooldown_sec() if seconds is None else seconds)

    def describe(self) -> dict:
        return {"name": self.name, "model": self.model}

    @property
    def base_url(self) -> str:
        return str(getattr(self.client, "base_url", "")).rstrip("/")


PROVIDERS: list[Provider] = []
TRACE_PROVIDERS: dict[str, str] = {}
TRACE_TRACKS: dict[str, str] = {}
_PENDING_PROMPT_ROUTES: dict[str, str] = {}


def _ensure_env() -> None:
    """Без .env (например, чистый контейнер проверки) берём дефолты .env.example.

    Значения из окружения не перетираются: .env.example только заполняет
    пробелы, когда порядок пула не задан вовсе.
    """
    if os.environ.get("LLM_PROVIDER_ORDER"):
        return
    from dotenv import load_dotenv

    for candidate in (ROOT / ".env", ROOT / ".env.example"):
        if candidate.exists():
            load_dotenv(candidate, override=False)
            if os.environ.get("LLM_PROVIDER_ORDER"):
                return


def _extra_body(prefix: str) -> dict | None:
    raw = os.environ.get(f"{prefix}EXTRA_BODY", "").strip()
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) and value else None


class _JsonRepairCompletions:
    """Ответ на запрос со схемой (response_format) без забора ```json.

    Часть шлюзов и малых моделей заворачивает правильный JSON в markdown-
    забор, и SDK агентов падает с «Invalid JSON when parsing model output».
    Ремонт на транспорте: снимаем забор и «размышления» <think>, сам JSON
    не трогаем — если он битый, разбор по-прежнему упадёт честно.
    """

    def __init__(self, completions):
        self._completions = completions

    async def create(self, *args, **kwargs):
        response = await self._completions.create(*args, **kwargs)
        if kwargs.get("response_format") and not kwargs.get("stream"):
            for choice in getattr(response, "choices", None) or []:
                message = getattr(choice, "message", None)
                content = getattr(message, "content", None)
                if isinstance(content, str):
                    message.content = _strip_fence(content)
        return response

    def __getattr__(self, name):
        return getattr(self._completions, name)


class _JsonRepairChat:
    def __init__(self, chat):
        self._chat = chat
        self.completions = _JsonRepairCompletions(chat.completions)

    def __getattr__(self, name):
        return getattr(self._chat, name)


class JsonRepairClient:
    """AsyncOpenAI-клиент пула с ремонтом JSON-ответов (см. _JsonRepairCompletions)."""

    def __init__(self, client):
        self._client = client
        self.chat = _JsonRepairChat(client.chat)

    def with_options(self, **kwargs):
        return JsonRepairClient(self._client.with_options(**kwargs))

    def __getattr__(self, name):
        return getattr(self._client, name)


def _strip_fence(content: str) -> str:
    import re

    text = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
    match = re.fullmatch(r"```(?:json|JSON)?\s*(.*?)\s*```", text, flags=re.DOTALL)
    return match.group(1) if match else text


def _make_client(base_url: str, api_key: str):
    from openai import AsyncOpenAI

    return AsyncOpenAI(
        base_url=base_url,
        api_key=api_key or "none",
        http_client=httpx.AsyncClient(trust_env=False, timeout=180),
        max_retries=0,  # ретраи и переключение — забота пула, а не клиента
    )


def setup_pool() -> list[Provider]:
    """Пул из .env по LLM_PROVIDER_ORDER; список PROVIDERS обновляется на месте."""
    _ensure_env()
    try:  # трейсинг Agents SDK уходит в OpenAI — контуру банка он не нужен
        from agents import set_tracing_disabled

        set_tracing_disabled(True)
    except Exception:  # noqa: BLE001
        pass

    order = [p.strip().lower() for p in os.environ.get("LLM_PROVIDER_ORDER", "").split(",") if p.strip()]
    providers: list[Provider] = []
    for name in dict.fromkeys(order):
        prefix = f"LLM_{name.upper()}_"
        base_url = os.environ.get(f"{prefix}BASE_URL", "").strip()
        if not base_url:
            continue  # провайдер не настроен — легально пропускаем
        model = os.environ.get(f"{prefix}MODEL", "").strip() or name
        client = JsonRepairClient(_make_client(base_url, os.environ.get(f"{prefix}API_KEY", "").strip()))
        if name == "cloud" and os.environ.get("ANONYMIZE_CLOUD", "1") != "0":
            from inference.anonymizer import MaskedAsyncOpenAI

            client = MaskedAsyncOpenAI(client)  # ПДн не покидают периметр
        providers.append(Provider(name=name, model=model, client=client,
                                  extra_body=_extra_body(prefix)))
    if not providers:
        raise SystemExit(
            "пул провайдеров пуст: задайте LLM_PROVIDER_ORDER и LLM_<ИМЯ>_BASE_URL/MODEL в .env"
        )
    PROVIDERS[:] = providers
    TRACE_PROVIDERS.clear()
    TRACE_TRACKS.clear()
    _PENDING_PROMPT_ROUTES.clear()
    return PROVIDERS


def enabled() -> bool:
    return bool(PROVIDERS)


def _by_name(name: str) -> Provider | None:
    return next((p for p in PROVIDERS if p.name == name), None)


def resolve(trace_id: str, agent_id: str = "") -> Provider:
    """Провайдер вызова: решение хода (sticky) или первый живой по порядку пула."""
    if not PROVIDERS:
        setup_pool()
    if trace_id and trace_id in TRACE_PROVIDERS:
        sticky = _by_name(TRACE_PROVIDERS[trace_id])
        if sticky is not None and sticky.live():
            return sticky
    chosen = next((p for p in PROVIDERS if p.live()), PROVIDERS[0])
    if trace_id:
        TRACE_PROVIDERS[trace_id] = chosen.name
        if len(TRACE_PROVIDERS) > 5000:  # память процесса не растёт бесконечно
            for key in list(TRACE_PROVIDERS)[:1000]:
                TRACE_PROVIDERS.pop(key, None)
    return chosen


def _stick(trace_id: str, track: str) -> None:
    """Трек → провайдер хода; нет нужного провайдера или он на кулдауне — первый живой."""
    TRACE_TRACKS[trace_id] = track
    preferred = _by_name(TRACK_PROVIDER.get(track, ""))
    if preferred is not None and preferred.live():
        TRACE_PROVIDERS[trace_id] = preferred.name
    else:
        fallback = next((p for p in PROVIDERS if p.live()), None)
        if fallback is not None:
            TRACE_PROVIDERS[trace_id] = fallback.name


def route_turn(trace_id: str, message: str) -> str:
    """Решение router для хода. off — пул по порядку, трек не выбирается."""
    mode = os.environ.get("ROUTING_MODE", "off").strip().lower()
    if mode not in ("rule", "prompt") or not trace_id:
        return ""
    if not PROVIDERS:
        setup_pool()
    from inference import router

    track = router.classify(message)  # rule-решение — сразу и как запасное
    _stick(trace_id, track)
    if mode == "prompt":
        # промпт-режим асинхронный: уточним трек малой моделью на первом вызове хода
        _PENDING_PROMPT_ROUTES[trace_id] = message
    return track


async def _settle_prompt_route(trace_id: str) -> None:
    message = _PENDING_PROMPT_ROUTES.pop(trace_id, None) if trace_id else None
    if message is None:
        return
    from inference import router

    _stick(trace_id, await router.classify_with_model(message))


def track_of(trace_id: str) -> str:
    return TRACE_TRACKS.get(trace_id, "")


def version_of(provider: Provider) -> str:
    """Версия модельного слоя для провайдера (выпуск: из versions.json)."""
    try:
        data = json.loads((ROOT / "versions.json").read_text(encoding="utf-8"))
        release = data.get("releases", {}).get(data.get("current", ""), {})
        if release.get("provider", {}).get("name") == provider.name:
            return data.get("current", "")
    except (OSError, ValueError):
        pass
    return ""


def retryable(error: BaseException) -> bool:
    """Повторять у соседа имеет смысл только 429 / 5xx / таймаут / сеть."""
    from openai import APIConnectionError, APIStatusError, APITimeoutError

    if isinstance(error, APIStatusError):
        return error.status_code in RETRYABLE_STATUS
    if isinstance(error, (APITimeoutError, APIConnectionError, httpx.TimeoutException,
                          httpx.TransportError, ConnectionError, TimeoutError)):
        return True
    cause = error.__cause__ or error.__context__
    return cause is not None and cause is not error and retryable(cause)


def _agent_for(agent, provider: Provider):
    from agents import OpenAIChatCompletionsModel

    model = OpenAIChatCompletionsModel(model=provider.model, openai_client=provider.client)
    updates: dict = {"model": model}
    if provider.extra_body:
        settings = agent.model_settings
        merged = {**(settings.extra_body or {}), **provider.extra_body} if isinstance(
            settings.extra_body, dict) or settings.extra_body is None else provider.extra_body
        updates["model_settings"] = dataclasses.replace(settings, extra_body=merged)
    return dataclasses.replace(agent, **updates)


async def run(agent, run_input, *, trace_id: str = "", agent_id: str = "") -> tuple[Any, Provider]:
    """Запуск агента на провайдере хода; отказ провайдера — следующий по пулу."""
    from agents import RunConfig, Runner

    if not PROVIDERS:
        setup_pool()
    await _settle_prompt_route(trace_id)

    first = resolve(trace_id, agent_id)
    candidates = [first] + [p for p in PROVIDERS if p is not first and p.live()]
    last_error: BaseException | None = None
    for provider in candidates:
        try:
            result = await Runner.run(
                _agent_for(agent, provider), run_input,
                run_config=RunConfig(tracing_disabled=True),
            )
        except Exception as e:  # noqa: BLE001
            if not retryable(e):
                raise
            last_error = e
            provider.cool_down()
            continue
        if trace_id:
            TRACE_PROVIDERS[trace_id] = provider.name  # ход дальше живёт на фактическом
        return result, provider
    raise RuntimeError(f"пул провайдеров исчерпан: {last_error!r}") from last_error
