"""Контролируемая деградация: отказ провайдера — режим, а не ошибка.

check(providers) → {"mode": ok|local_only|cloud_only|none, "alive": {...}}
  живость — дешёвая проба GET /v1/models с таймаутом ~3с, кэш на ~20с;
  провайдера на кулдауне (после 429/5xx/таймаута) пробуем заново только
  после истечения кэша.
notice_for(mode, track) → текст для клиента ('' — штатный маршрут).
NONE_NOTICE — текст режима none, его импортирует оркестратор: тикет
  оператору через actions-MCP + аудит, ход завершается без события error.

    режим        условие               поведение
    ok           оба живы              штатный маршрут
    local_only   облако недоступно     всё на локали, complex — ограниченный ответ
    cloud_only   локаль недоступна     облако для всего, анонимизация обязательна
    none         оба недоступны        тикет оператору вместо ошибки
"""
from __future__ import annotations

import os
import time

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

PROBE_TIMEOUT_SEC = float(os.environ.get("DEGRADE_PROBE_TIMEOUT_SEC", "3"))
CACHE_SEC = float(os.environ.get("DEGRADE_CACHE_SEC", "20"))

NONE_NOTICE = (
    "Сейчас ассистент временно не может обработать запрос: обе модели недоступны. "
    "Ваше сообщение не потерялось — мы передали его оператору поддержки, "
    "он ответит вам в чате."
)
LOCAL_ONLY_COMPLEX_NOTICE = (
    "Сейчас ассистент работает в ограниченном режиме: сложные вопросы "
    "разбираются упрощённо. Если ответа не хватит, скажите «позови оператора»."
)
CLOUD_ONLY_NOTICE = ""  # для клиента ничего не меняется: облако обслуживает всё

_CACHE: dict[str, tuple[float, bool]] = {}


def _api_key(client) -> str:
    key = getattr(client, "api_key", "") or ""
    return key if isinstance(key, str) else ""


def _probe(base_url: str, api_key: str = "") -> bool:
    """GET {base}/models: 200 — жив; любая ошибка или таймаут — нет."""
    now = time.monotonic()
    cached = _CACHE.get(base_url)
    if cached and now - cached[0] < CACHE_SEC:
        return cached[1]
    alive = False
    try:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key and api_key != "none" else {}
        with httpx.Client(trust_env=False, timeout=PROBE_TIMEOUT_SEC) as client:
            r = client.get(f"{base_url.rstrip('/')}/models", headers=headers)
        alive = r.status_code == 200
    except Exception:  # noqa: BLE001 — недоступность и есть ответ пробы
        alive = False
    _CACHE[base_url] = (now, alive)
    return alive


def reset_cache() -> None:
    _CACHE.clear()


def check(providers) -> dict:
    """Режим по живости провайдеров пула (local / cloud по имени)."""
    alive: dict[str, bool] = {}
    for provider in providers or []:
        client = getattr(provider, "client", None)
        base_url = str(getattr(client, "base_url", "") or "")
        alive[provider.name] = bool(base_url) and _probe(base_url, _api_key(client))
    local = alive.get("local", False)
    cloud = alive.get("cloud", False)
    if local and cloud:
        mode = "ok"
    elif local:
        mode = "local_only"
    elif cloud:
        mode = "cloud_only"
    else:
        mode = "none"
    return {"mode": mode, "alive": alive}


def notice_for(mode: str, track: str = "") -> str:
    """Текст для клиента: пусто — штатный маршрут, клиенту ничего говорить не нужно."""
    if mode == "none":
        return NONE_NOTICE
    if mode == "local_only" and track == "complex":
        return LOCAL_ONLY_COMPLEX_NOTICE
    if mode == "cloud_only":
        return CLOUD_ONLY_NOTICE
    return ""
