"""PII-анонимизатор: маскирование на транспорте перед облаком.

mask_text(text) → текст без персональных данных:
  номера счетов (20 цифр)          → [ACCOUNT]
  полные номера карт (16–19 цифр)  → [CARD]
  паспорт (серия и номер)          → [PASSPORT]
  телефоны (+7 / 8, любые разделители) → [PHONE]
  электронная почта                → [EMAIL]
  ФИО (Фамилия Имя Отчество)       → [NAME]
  имена клиентов из моков          → [NAME]  (словарь services.store.clients_all_names)
Маска карты из последних четырёх цифр (•4417, *8902, «карта 4417») остаётся:
по ней инструменты действий находят карту, и банк сам её показывает.

mask_messages(messages) — то же для списка chat-сообщений (текст,
блоки content и аргументы tool_calls). MaskedAsyncOpenAI(client) —
обёртка облачного клиента с интерфейсом AsyncOpenAI: маскирование в
chat.completions.create. Подключается в setup_pool() для провайдера
cloud при ANONYMIZE_CLOUD != 0; ANONYMIZE_LOG=1 печатает в лог бэкенда
контекст после маскирования.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
from functools import lru_cache

_DIGIT_RUN = r"(?<![\d•*])"  # не продолжение другого числа и не маска «•4417»

ACCOUNT_RE = re.compile(_DIGIT_RUN + r"\d{5}[ .-]?\d{3}[ .-]?\d{1}[ .-]?\d{4}[ .-]?\d{7}(?!\d)")
CARD_RE = re.compile(_DIGIT_RUN + r"(?:\d{4}[ -]?){3}\d{4}(?:[ -]?\d{1,3})?(?!\d)")
PASSPORT_RE = re.compile(
    r"(?i)(паспорт\w*[^\d\n]{0,20})(\d{2}\s?\d{2}\s?(?:№\s*)?\d{6})(?!\d)")
PHONE_RE = re.compile(
    r"(?<![\w+])(?:\+7|8|7)[\s(.-]*\d{3}[\s).-]*\d{3}[\s.-]*\d{2}[\s.-]*\d{2}(?!\d)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# ФИО: три слова с заглавной, третье — отчество (-вич/-вна/-ична/-оглы)
FIO_RE = re.compile(
    r"\b[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ][а-яё]+\s+"
    r"[А-ЯЁ][а-яё]+(?:вич|вича|вичу|вичем|виче|вна|вны|вне|вну|вной|ична|ичны|ичне|ичну|ичной"
    r"|чна|чны|оглы|кызы)\b")
# Фамилия + инициалы: «Петрова А. С.», «А.С. Петрова»
INITIALS_RE = re.compile(
    r"\b[А-ЯЁ][а-яё]+(?:ов|ев|ин|ын|ский|цкий|ова|ева|ина|ына|ская|цкая)\s+[А-ЯЁ]\.\s?[А-ЯЁ]\."
    r"|\b[А-ЯЁ]\.\s?[А-ЯЁ]\.\s?[А-ЯЁ][а-яё]+(?:ов|ев|ин|ын|ский|цкий|ова|ева|ина|ына|ская|цкая)\b")

# фамилия рядом с уже замаскированным именем: «[NAME] Смирнова», «Петрову [NAME]»
_SURNAME = (r"[А-ЯЁ][а-яё]+(?:ов|ев|ёв|ин|ын|ский|цкий|ова|ева|ёва|ина|ына|ская|цкая)"
            r"(?:а|у|ым|ой|е|ы|ого|ому|им|ую)?")
SURNAME_NEAR_RE = re.compile(r"\[NAME\]\s+" + _SURNAME + r"\b|\b" + _SURNAME + r"\s+\[NAME\]")

FALLBACK_NAMES = ("Анна", "Борис", "Ольга")


@lru_cache(maxsize=1)
def _client_names() -> tuple[str, ...]:
    """Имена клиентов из моков; база недоступна — встроенный словарь демо-стенда."""
    try:
        from services.store import clients_all_names

        names = tuple(n for n in clients_all_names() if n)
    except Exception:  # noqa: BLE001 — маскирование не должно падать без базы
        names = ()
    return tuple(dict.fromkeys(names + FALLBACK_NAMES))


@lru_cache(maxsize=1)
def _names_re() -> re.Pattern | None:
    stems = []
    for name in _client_names():
        for word in name.split():
            # основа имени + падежное окончание: Анна → Анн(а|ы|е|у|ой), Борис → Борис(а|у|ом|е)
            stem = word[:-1] if word[-1].lower() in "аяь" else word
            if len(stem) >= 3:
                stems.append(re.escape(stem))
    if not stems:
        return None
    return re.compile(r"\b(?:" + "|".join(sorted(set(stems), key=len, reverse=True))
                      + r")(?:а|я|ы|и|е|у|ю|ой|ей|ом|ем)?\b")


def mask_text(text: str) -> str:
    """Строка → строка без ПДн. Порядок: длинные числа раньше коротких."""
    if not text or not isinstance(text, str):
        return text
    out = ACCOUNT_RE.sub("[ACCOUNT]", text)
    out = CARD_RE.sub("[CARD]", out)
    out = PASSPORT_RE.sub(lambda m: m.group(1) + "[PASSPORT]", out)
    out = PHONE_RE.sub("[PHONE]", out)
    out = EMAIL_RE.sub("[EMAIL]", out)
    out = FIO_RE.sub("[NAME]", out)
    out = INITIALS_RE.sub("[NAME]", out)
    names = _names_re()
    if names is not None:
        out = names.sub("[NAME]", out)
    out = SURNAME_NEAR_RE.sub("[NAME]", out)
    return out


def _mask_content(content):
    if isinstance(content, str):
        return mask_text(content)
    if isinstance(content, list):
        masked = []
        for block in content:
            if isinstance(block, dict):
                block = dict(block)
                for key in ("text", "content"):
                    if isinstance(block.get(key), str):
                        block[key] = mask_text(block[key])
            elif isinstance(block, str):
                block = mask_text(block)
            masked.append(block)
        return masked
    return content


def mask_messages(messages: list[dict]) -> list[dict]:
    """Копия списка chat-сообщений с замаскированным текстом; исходник не меняется."""
    result = []
    for message in messages or []:
        if not isinstance(message, dict):
            result.append(message)
            continue
        item = copy.deepcopy(message)
        if "content" in item:
            item["content"] = _mask_content(item["content"])
        for call in item.get("tool_calls") or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                fn["arguments"] = mask_text(fn["arguments"])
        result.append(item)
    return result


class _MaskedCompletions:
    def __init__(self, completions):
        self._completions = completions

    async def create(self, *args, **kwargs):
        if "messages" in kwargs:
            kwargs["messages"] = mask_messages(list(kwargs["messages"]))
            if os.environ.get("ANONYMIZE_LOG", "0") not in ("", "0"):
                print("[anonymizer] облачный контекст после маскирования: "
                      + json.dumps(kwargs["messages"], ensure_ascii=False, default=str)[:4000],
                      file=sys.stderr, flush=True)
        return await self._completions.create(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._completions, name)


class _MaskedChat:
    def __init__(self, chat):
        self._chat = chat
        self.completions = _MaskedCompletions(chat.completions)

    def __getattr__(self, name):
        return getattr(self._chat, name)


class MaskedAsyncOpenAI:
    """AsyncOpenAI, у которого chat.completions.create маскирует ПДн до отправки."""

    def __init__(self, client):
        self._client = client
        self.chat = _MaskedChat(client.chat)

    def with_options(self, **kwargs):
        # SDK пересобирает клиента с другими опциями — маскирование не теряем
        return MaskedAsyncOpenAI(self._client.with_options(**kwargs))

    def __getattr__(self, name):
        return getattr(self._client, name)
