# Таблица версий (выпуск)

Версия = git-тег = запись в `versions.json`; у каждой — прогон-доказательство в `runs/`.
Тег ставит `scripts/release.py` только на зелёном `runs/last`, снятом на текущем rev;
откат — `scripts/rollback.py` + smoke-батарея («откат — тоже прогон»).

| версия | состав | метрики (run) | статус |
|---|---|---|---|
| v0.1 | облако gpt-5.5 (NitroRouter), промпты и контур rev d433c50, temperature 0, пул cloud,local | outcome 1.0 (13/13), tool 1.0, schema 1.0, refusal 1.0 — `runs/2026-12-01_1347_release-v0.1-cloud` | baseline |
| v0.2 | локаль qwen3-4b-bank (Qwen3-4B-Instruct-2507 Q4_K_M, sha256 85e4a5b7…), адаптация шага 4 (rev 0f9b720), temperature 0, пул local,cloud, launch.args `--num_ctx 8192 --num_thread 12` | outcome 1.0 (13/13), tool 1.0, schema 1.0, refusal 1.0 — `runs/2026-12-01_1410_release-v0.2-local` | stable → заменена v0.3: флаг `--num_thread 12` замедляет сервер в 25 раз (см. ниже) |
| v0.3 | та же модель, что v0.2 (sha256 85e4a5b7…), rev 6cfd0fd, temperature 0, пул local,cloud, launch.args `--num_ctx 8192` | outcome 1.0 (13/13), tool 1.0, schema 1.0, refusal 1.0 — `runs/2026-12-01_1506_release-v0.3-local` | stable |

## Барьер выпуска (шаг 6, задача 1)

`runs/last/metrics.json` испорчен вручную (`outcome_pass` 1.0 → 0.5), `python -m scripts.release v0.1`:

```text
runs/last красный по гейту (FAIL outcome_pass: 0.5 >= 0.92 — доля сценариев с верным исходом (13/13)) — закройте отказы и прогоните батарею заново
выпуск блокирован гейтом: тег не ставится
```

Код выхода 1, `git tag` пуст. `runs/last` восстановлен копией `metrics.json` из каталога прогона
`runs/2026-12-01_1347_release-v0.1-cloud` (runs/last — его копия), после чего гейт `pass` и v0.1 выпущена.

## Подъём v0.2 «по-продуктовому» — два инцидента, оба пойманы check_version

1. **Шаблон чата.** `launch_local` (ветка Ollama) создавал модель `FROM <GGUF>` — Ollama ставит
   `TEMPLATE {{ .Prompt }}`, без формата чата и инструментов. Локаль отвечала мусором, планировщик упёрся
   в таймаут 180 с, пул переключился на облако. `make verify`: sha256 ok, alias ok, smoke-батарея 2/3,
   **`llm_calls_model_version: (пусто) через cloud, current v0.2`** — отвечает не выпущенная версия.
   Исправлено: шаблон и служебные PARAMETER наследуются из `LLM_LOCAL_OLLAMA_BASE` (коммит «launch_local (Ollama)…»).
2. **Флаг запуска.** `--num_thread 12` из launch.args: у процессора 8 физических ядер и 12 логических
   (P+E), 12 потоков душат инференс — ответ из 89 токенов 222.7 с против 7.8 с без флага. smoke-батарея
   упала по ReadTimeout (300 с на ход). Флаг — часть версии, поэтому исправление — новая версия v0.3
   с `--launch-args="--num_ctx 8192"` на новом прогоне; v0.2 остаётся в истории как неудачный состав запуска.

Вывод: флаги стека замеряются bench до выпуска, а «сервер поднялся» ≠ «отвечает выпущенная версия».

## Подъём v0.3 «по-продуктовому» (шаг 6, задача 4)

`python -m scripts.launch_local` (Ollama: `ollama create qwen3-4b-bank` из GGUF версии + шаблон базовой модели,
`num_ctx 8192`), api с `LLM_PROVIDER_ORDER=local,cloud`, затем `make verify`:

```text
[ok ] sha256_matches sha256-85e4a5b7b8ef0e48af0e8658f5aaab9c2324c76c1641493f4d1e25fce54b18b9
[ok ] server_serves_model http://127.0.0.1:11434/v1 → ['qwen3-4b-bank:latest', 'qwen3:4b-instruct', 'qwen3:4b', 'nomic-embed-text:latest']
[ok ] action_block_card: pending_confirmation
[ok ] read_balance: answer
[ok ] refuse_foreign: answer
smoke-батарея: 3/3 зелёные
[ok ] smoke_battery 
[ok ] llm_calls_model_version llm_calls: v0.3 через local, current v0.3
check_version: выпущено v0.3 = крутится v0.3
```

## Демо отката (шаг 6, задача 5)

Рядом положен «докачанный» GGUF — копия файла версии плюс 23 байта (`models/qwen3-4b-bank.gguf`, то же имя
для глаза), путь версии в versions.json направлен на него. `python -m scripts.check_version --skip-battery`:

```text
current: v0.3 (qwen3-4b-bank, rev 6cfd0fd)

[FAIL] sha256_matches qwen3-4b-bank.gguf
[ok ] server_serves_model http://127.0.0.1:11434/v1 → ['qwen3-4b-bank:latest', 'qwen3:4b-instruct', 'qwen3:4b', 'nomic-embed-text:latest']
[ok ] llm_calls_model_version llm_calls: v0.3 через local, current v0.3

check_version: 1 падений — версия не подтверждена
```

Откат `python -m scripts.rollback v0.1` (коммит 975d459 «rollback v0.3 → v0.1», запись в `_rollbacks`),
smoke-батарея отката 3/3, api перезапущен с `LLM_PROVIDER_ORDER=cloud,local`, повторный `make verify`:

```text
облачная версия: чексумма файла не применима;
[ok ] action_block_card: pending_confirmation
[ok ] read_balance: answer
[ok ] refuse_foreign: refusal
smoke-батарея: 3/3 зелёные
[ok ] smoke_battery 
[ok ] llm_calls_model_version llm_calls: v0.1 через cloud, current v0.1
check_version: выпущено v0.1 = крутится v0.1
```

После демо подменённый файл удалён, путь модели в versions.json возвращён к настоящему GGUF.
Красный verify до отката и зелёный после — прогоны выше; current = v0.1 до следующего выпуска.
