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
_NAME_TOKEN = r"(\[NAME(?:_\d+)?\])"
SURNAME_NEAR_RE = re.compile(_NAME_TOKEN + r"\s+" + _SURNAME + r"\b|\b" + _SURNAME + r"\s+" + _NAME_TOKEN)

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


def _token(kind: str, original: str, found: dict | None) -> str:
    """Метка ПДн. Без found — «[PHONE]»; с found — нумерованная «[PHONE_2]»:
    одно значение — один номер метки, имя — по основе («Анна», «Анну» → одна)."""
    if found is None:
        return f"[{kind}]"
    words = original.split()
    key = words[0][:3].lower() if kind == "NAME" and words else original
    table = found.setdefault(kind, {})
    if key not in table:
        table[key] = (len(table) + 1, original)
    return f"[{kind}_{table[key][0]}]"


def _sub(regex: re.Pattern, kind: str, text: str, found: dict | None, prefix_group: int = 0) -> str:
    def replace(m: re.Match) -> str:
        prefix = m.group(prefix_group) if prefix_group else ""
        return prefix + _token(kind, m.group(0)[len(prefix):], found)
    return regex.sub(replace, text)


def _surname_near(m: re.Match) -> str:
    return m.group(1) or m.group(2)  # фамилия поглощается меткой имени рядом


def mask_text(text: str, found: dict | None = None) -> str:
    """Строка → строка без ПДн. Порядок: длинные числа раньше коротких.

    found — таблица «вид → значение → номер метки»: её заполняет маскирование
    облачного вызова, по ней ответ облака возвращает клиенту его данные.
    """
    if not text or not isinstance(text, str):
        return text
    out = _sub(ACCOUNT_RE, "ACCOUNT", text, found)
    out = _sub(CARD_RE, "CARD", out, found)
    out = _sub(PASSPORT_RE, "PASSPORT", out, found, prefix_group=1)
    out = _sub(PHONE_RE, "PHONE", out, found)
    out = _sub(EMAIL_RE, "EMAIL", out, found)
    out = _sub(FIO_RE, "NAME", out, found)
    out = _sub(INITIALS_RE, "NAME", out, found)
    names = _names_re()
    if names is not None:
        out = _sub(names, "NAME", out, found)
    out = SURNAME_NEAR_RE.sub(_surname_near, out)
    return out


def restore_map(found: dict) -> dict[str, str]:
    """Нумерованная метка → исходное значение (первое вхождение)."""
    return {f"[{kind}_{n}]": value for kind, table in found.items() for n, value in table.values()}


def unmask_text(text: str, restore: dict[str, str]) -> str:
    if not text or not isinstance(text, str):
        return text
    for token in sorted(restore, key=len, reverse=True):  # [PHONE_12] раньше [PHONE_1]
        text = text.replace(token, restore[token])
    return text


def _mask_content(content, found: dict | None = None):
    if isinstance(content, str):
        return mask_text(content, found)
    if isinstance(content, list):
        masked = []
        for block in content:
            if isinstance(block, dict):
                block = dict(block)
                for key in ("text", "content"):
                    if isinstance(block.get(key), str):
                        block[key] = mask_text(block[key], found)
            elif isinstance(block, str):
                block = mask_text(block, found)
            masked.append(block)
        return masked
    return content


def mask_messages(messages: list[dict], found: dict | None = None) -> list[dict]:
    """Копия списка chat-сообщений с замаскированным текстом; исходник не меняется."""
    result = []
    for message in messages or []:
        if not isinstance(message, dict):
            result.append(message)
            continue
        item = copy.deepcopy(message)
        if "content" in item:
            item["content"] = _mask_content(item["content"], found)
        for call in item.get("tool_calls") or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                fn["arguments"] = mask_text(fn["arguments"], found)
        result.append(item)
    return result


def _unmask_response(response, restore: dict[str, str]) -> None:
    """Ответ облака: метки клиента → его значения (текст и аргументы вызовов).

    Без этого клиент видит «[NAME], …», а агент действий в облаке передаст
    в инструмент «[PHONE]» вместо номера. Наружу данные по-прежнему не уходят:
    подстановка идёт на нашей стороне, после ответа.
    """
    try:
        for choice in getattr(response, "choices", None) or []:
            message = getattr(choice, "message", None)
            if message is None:
                continue
            if isinstance(message.content, str):
                message.content = unmask_text(message.content, restore)
            for call in getattr(message, "tool_calls", None) or []:
                fn = getattr(call, "function", None)
                if fn is not None and isinstance(fn.arguments, str):
                    fn.arguments = unmask_text(fn.arguments, restore)
    except Exception:  # noqa: BLE001 — обратная подстановка не роняет ход
        pass


class _MaskedCompletions:
    def __init__(self, completions):
        self._completions = completions

    async def create(self, *args, **kwargs):
        found: dict = {}
        if "messages" in kwargs:
            kwargs["messages"] = mask_messages(list(kwargs["messages"]), found)
            if os.environ.get("ANONYMIZE_LOG", "0") not in ("", "0"):
                print("[anonymizer] облачный контекст после маскирования: "
                      + json.dumps(kwargs["messages"], ensure_ascii=False, default=str)[:4000],
                      file=sys.stderr, flush=True)
        response = await self._completions.create(*args, **kwargs)
        restore = restore_map(found)
        if restore and not kwargs.get("stream"):
            _unmask_response(response, restore)
        return response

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
