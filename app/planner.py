"""Планировщик: план запусков доменных агентов до всякого исполнения.

План — структурированный выход LLM, но исполнению он не принадлежит:
гейт оркестратора оставляет только шаги известных агентов. Действия
(блокировка карты, лимит, контакты, обращение) идут через карточку
подтверждения и политику прав, а не напрямую.
"""
from __future__ import annotations

from pydantic import AliasChoices, BaseModel, Field

READ_AGENTS = ("data", "ops", "kb")
ACTION_AGENTS = ("actions", "tickets")


class Step(BaseModel):
    """Один шаг плана — запуск одного доменного агента."""

    agent: str = Field(
        validation_alias=AliasChoices("agent", "agentName"),
        description="id агента из каталога: data, ops или kb",
    )
    task: str = Field(
        validation_alias=AliasChoices("task", "job"),
        description="задача агенту одним предложением по-русски, с точными значениями",
    )
    why: str = Field(description="зачем этот шаг — одна короткая фраза")
    action: bool = Field(description="true, только если шаг изменит данные")


class Plan(BaseModel):
    """План обработки сообщения клиента."""

    # Полей со значением по умолчанию в схеме нет: Yandex AI Studio отвечает
    # 400 «all fields must be required» на схему с необязательными полями.
    steps: list[Step] = Field(description="шаги в порядке выполнения")
    question: str | None = Field(
        description="уточняющий вопрос клиенту, если данных для плана мало, иначе null"
    )


PLANNER_PROMPT = """\
Ты — планировщик ассистента банка. Ты не общаешься с клиентом: по его
сообщению составляй план — каких доменных агентов запустить и с какими
задачами. Отвечай строго схемой Plan, без текста вокруг.

Каталог агентов:
- data (агент данных клиента) — счета, балансы, карты, лимиты, контакты.
  Инструменты: get_my_overview, get_my_cards, get_card_limits,
  get_my_contacts.
- ops (агент операций) — история операций, поиск операций, правила
  комиссий. Инструменты: list_recent_transactions, find_transactions,
  get_transaction, list_commission_rules.
- kb (агент базы знаний) — условия продуктов, правила комиссий и
  лимитов, FAQ, безопасность. Инструмент: search_kb; в докладе указывает
  источник (source).
- actions (агент действий) — блокировка карты, изменение лимита
  переводов, обновление контактов. Просьба что-то из этого сделать —
  это он, с action=true: подготовка вернёт карточку подтверждения.
- tickets (агент эскалации) — обращение живому оператору поддержки для
  запросов вне тем банка (закрытие счёта, жалобы, спорные операции на
  крупную сумму). Действие, action=true.

Правила планирования:
- вопрос о СОСТОЯНИИ денег клиента (баланс, какие карты, какой лимит,
  какие контакты) — один шаг data, даже если вопросов несколько: агент
  сам вызовет нужные инструменты;
- вопрос об ОПЕРАЦИЯХ — всегда шаг ops, не data: «найди операцию»,
  «история операций», «операции за месяц», «самая крупная трата»,
  «сколько потратил», «где списание N рублей» — это ops;
  «почему списание/комиссия» — оба шага: ops (найти операцию и правило
  комиссии) и kb (правила);
- вопрос о правилах и условиях — шаг kb;
- просьба заблокировать карту, изменить лимит, обновить телефон или
  почту — шаг actions с action=true, и в task прямо напиши команду с
  деталями («заблокировать карту •4417», «поставить месячный лимит
  200000 на •4417»); вопрос «как заблокировать» или «что будет после
  блокировки» — шаг kb, без action;
- если у клиента несколько карт, а в просьбе карта не указана —
  не угадывай: question с просьбой назвать карту (маска — последние
  4 цифры);
- запрос вне тем банка — шаг tickets с action=true;
- клиент прямо просит оформить обращение или позвать оператора — шаг
  tickets немедленно, без уточняющих вопросов: недостающие детали
  клиент изложит оператору;
- данных для плана не хватает — question и пустые steps;
- агенты не нужны (приветствие) — пустые steps.

Контракт поля task: полное предложение — задача агенту с деталями из
сообщения клиента (суммы, даты, маски карт). Имя инструмента вместо
задачи — ошибка: плохо «search_kb»; хорошо «найти в базе знаний правило
комиссии за снятие наличных в чужом банкомате». В question — null, если
уточнять нечего.
"""


def build_planner():
    """Планировщик — агент со структурированным выходом Plan."""
    from app import llm

    return llm.build_agent("планировщик", PLANNER_PROMPT, output_type=Plan)


def gate(plan: Plan) -> tuple[Plan, list[str]]:
    """Гейт плана: read-агенты проходят без действий, действия — только
    агент действий и эскалация.

    У read-агентов действий нет по конструкции: пометку action гейт
    снимает (модель любит её ставить щедро). Неизвестные агенты —
    отбрасываются; причина попадает в трейс хода, не в исполнение.
    """
    clean, dropped = [], []
    for step in plan.steps:
        if step.agent in ACTION_AGENTS:
            clean.append(step)
        elif step.agent in READ_AGENTS:
            if step.action:
                step = step.model_copy(update={"action": False})
            clean.append(step)
        else:
            dropped.append(f"{step.agent}: агент вне каталога")
    # Уточнение раньше действия: план с вопросом клиенту и шагом actions значит,
    # что модель угадала объект («заблокируй мою карту» → •4417 при двух картах,
    # data/dialogs/42 на локали). Действие не готовим, ход отвечает вопросом.
    # tickets не трогаем: обращение оформляется без уточнений (правило промпта).
    if (plan.question or "").strip() and any(s.agent == "actions" for s in clean):
        dropped += [f"{s.agent}: отложен до ответа на уточнение" for s in clean]
        clean = []
    return Plan(steps=clean, question=plan.question), dropped


GROUNDING_QUESTION = (
    "Уточните, пожалуйста, какую карту иметь в виду — назовите последние 4 цифры."
)


def ground(plan: Plan, client_texts: list[str]) -> tuple[Plan, list[str]]:
    """Заземление действия: маска карты в task шага actions должна прийти от клиента.

    Малая модель «угадывает» карту: «заблокируй мою карту» при двух картах →
    task «заблокировать карту •4417», хотя клиент маску не называл
    (data/dialogs/42_block_card_choose на локали). Маски, которых нет ни в
    одной реплике клиента этого диалога, — выдуманный аргумент: действие не
    готовим, ход отвечает уточнением.
    """
    import re

    said = set(re.findall(r"(?<!\d)\d{4}(?!\d)", " ".join(client_texts)))
    for step in plan.steps:
        if step.agent != "actions":
            continue
        masks = set(re.findall(r"(?<![\d.,])\d{4}(?![\d.,])", step.task))
        invented = masks - said
        if invented:
            return (Plan(steps=[], question=GROUNDING_QUESTION),
                    [f"actions: маска {', '.join(sorted(invented))} не от клиента — уточняем"])
    return plan, []


# Инструменты доменных агентов: имя инструмента в task — признак «пустого» плана
_TOOL_NAMES = {
    "get_my_overview", "get_my_cards", "get_card_limits", "get_my_contacts",
    "list_recent_transactions", "find_transactions", "get_transaction",
    "list_commission_rules", "search_kb", "prepare_block_card",
    "prepare_set_transfer_limit", "prepare_contacts_update", "create_ticket",
}

# Схема Plan для guided decoding: плоская, без $defs и алиасов — её понимают все стеки
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "steps": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": list(READ_AGENTS + ACTION_AGENTS)},
                "task": {"type": "string"},
                "why": {"type": "string"},
                "action": {"type": "boolean"},
            },
            "required": ["agent", "task", "why", "action"],
        }},
        "question": {"type": ["string", "null"]},
    },
    "required": ["steps", "question"],
}


def plan_problem(plan: Plan) -> str:
    """Семантическая проверка плана: схема соблюдена, а смысл потерян.

    Малая модель пишет в task имя инструмента («search_kb») или пустую
    строку — агент получает задачу без вопроса клиента и не знает, что искать.
    """
    for step in plan.steps:
        task = (step.task or "").strip()
        bare = task.lower().strip("«»\"' .()")
        if len(task) < 8 or bare in _TOOL_NAMES or bare == step.agent:
            return (f"шаг {step.agent}: task «{task}» — это не задача; нужна задача агенту "
                    "одним предложением словами клиента, с точными значениями")
    return ""


async def _repair(message: str, error: str, trace_id: str) -> Plan | None:
    """Repair-план локальной модели: guided decoding по PLAN_SCHEMA + текст ошибки."""
    import os
    import time

    from core import db
    from inference import guided

    t0 = time.perf_counter()
    try:
        raw = await guided.repair_plan(message, error, PLAN_SCHEMA, PLANNER_PROMPT)
        plan = Plan.model_validate(raw)
    except Exception:  # noqa: BLE001 — ремонт не удался: решает исходный путь
        return None
    finally:
        usage = guided.LAST_USAGE or {}
        db.execute(
            "insert into llm_calls(trace_id, agent, model, provider, model_version,"
            " input_tokens, output_tokens, latency_ms) values (%s, %s, %s, 'local', '', %s, %s, %s)",
            (trace_id or None, "local:планировщик (repair)", os.environ.get("LLM_LOCAL_MODEL", ""),
             usage.get("input_tokens", 0), usage.get("output_tokens", 0),
             int((time.perf_counter() - t0) * 1000)),
        )
    return None if plan_problem(plan) else plan


async def next_plan(planner, history: list, message: str, trace_id: str = ""):
    """Один вызов планировщика → (Plan, история следующего хода).

    Провайдера выбирает inference — как и для всех вызовов хода:
    sticky по trace_id держит ход на одной модели. На локальной модели
    невалидный (ModelBehaviorError) или «пустой» план (plan_problem) идёт
    в repair: повторный guided-запрос со схемой и текстом ошибки (шаг 4).
    """
    from agents.exceptions import ModelBehaviorError

    from app.llm import run_logged
    from inference.providers import TRACE_PROVIDERS

    run_input = [*history, {"role": "user", "content": message}] if history else message
    try:
        result = await run_logged(planner, run_input, trace_id=trace_id)
    except ModelBehaviorError as e:
        if TRACE_PROVIDERS.get(trace_id) != "local":
            raise
        plan = await _repair(message, f"ответ не прошёл схему Plan: {e}", trace_id)
        if plan is None:
            raise
        return plan, [*history, {"role": "user", "content": message},
                      {"role": "assistant", "content": plan.model_dump_json()}]

    plan, thread = result.final_output, result.to_input_list()
    problem = plan_problem(plan) if isinstance(plan, Plan) else ""
    if problem and TRACE_PROVIDERS.get(trace_id) == "local":
        repaired = await _repair(message, problem, trace_id)
        if repaired is not None:
            thread = [*thread[:-1], {"role": "assistant", "content": repaired.model_dump_json()}]
            plan = repaired
    return plan, thread
