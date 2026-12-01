"""Отчёт по рантайму: llm_calls за период — латентность, токены, стоимость.

    python -m scripts.metrics_report                  # за последние сутки
    python -m scripts.metrics_report --hours 168      # за неделю
    python -m scripts.metrics_report --server http://127.0.0.1:8081
                                      # + живые счётчики llama-server

Стоимость: облако — цены из .env (LLM_CLOUD_PRICE_IN/OUT), локаль —
оценка владения (LLM_LOCAL_RUB_PER_1M, электричество+амортизация).
Это отчёт по факту: числа берутся из llm_calls, не из модели.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import config, db  # noqa: E402,F401  — config загружает .env


def _percentile(values: list[float], p: int) -> float:
    ordered = sorted(values)
    return ordered[int(p / 100 * (len(ordered) - 1))] if ordered else 0.0


def _price_per_1m(provider: str) -> tuple[float, float]:
    """(цена входа, цена выхода) за 1M токенов, ₽: облако — тариф, локаль — оценка владения."""
    if provider == "cloud":
        return (float(os.environ.get("LLM_CLOUD_PRICE_IN_RUB_PER_1M", "60")),
                float(os.environ.get("LLM_CLOUD_PRICE_OUT_RUB_PER_1M", "180")))
    local = float(os.environ.get("LLM_LOCAL_RUB_PER_1M", "2"))
    return local, local


def collect(hours: int) -> list[dict]:
    """Агрегаты llm_calls за последние hours часов по провайдеру и модели."""
    rows = db.fetchall(
        "select provider, model, input_tokens, output_tokens, latency_ms, trace_id"
        " from llm_calls where ts >= now() - make_interval(hours => %s)",
        (hours,),
    )
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        groups.setdefault((row["provider"] or "?", row["model"] or "?"), []).append(row)
    out = []
    for (provider, model), items in sorted(groups.items()):
        tin = sum(r["input_tokens"] or 0 for r in items)
        tout = sum(r["output_tokens"] or 0 for r in items)
        lat = [float(r["latency_ms"] or 0) for r in items]
        price_in, price_out = _price_per_1m(provider)
        traces = {r["trace_id"] for r in items if r["trace_id"]}
        out.append({
            "provider": provider, "model": model, "calls": len(items),
            "turns": len(traces), "input_tokens": tin, "output_tokens": tout,
            "p50_ms": _percentile(lat, 50), "p95_ms": _percentile(lat, 95),
            "cost_rub": tin / 1e6 * price_in + tout / 1e6 * price_out,
        })
    return out


def report(hours: int) -> None:
    """Таблица по llm_calls: вызовы, токены, p50/p95 латентности, стоимость."""
    rows = collect(hours)
    print(f"# llm_calls за {hours} ч\n")
    if not rows:
        print("вызовов нет — прогоните батарею или диалоги (make eval / make scenarios)")
        return
    print("| провайдер | модель | вызовов | ходов | токены in | токены out | p50, мс | p95, мс "
          "| стоимость, ₽ | ₽ за ход | вызовов на ход |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        per_turn = r["cost_rub"] / r["turns"] if r["turns"] else 0.0
        calls_per_turn = r["calls"] / r["turns"] if r["turns"] else 0.0
        print(f"| {r['provider']} | {r['model']} | {r['calls']} | {r['turns']} | {r['input_tokens']} "
              f"| {r['output_tokens']} | {r['p50_ms']:.0f} | {r['p95_ms']:.0f} "
              f"| {r['cost_rub']:.4f} | {per_turn:.4f} | {calls_per_turn:.1f} |")
    total_calls = sum(r["calls"] for r in rows)
    local_calls = sum(r["calls"] for r in rows if r["provider"] == "local")
    tokens = sum(r["input_tokens"] + r["output_tokens"] for r in rows)
    print(f"\nвсего вызовов {total_calls}, токенов {tokens}, "
          f"средне {tokens / total_calls:.0f} токенов на вызов; "
          f"доля вызовов на локали {local_calls / total_calls:.2f} (флаг --local-share для tco)")


def server_metrics(base_url: str) -> None:
    """Живые счётчики llama-server (/metrics, prometheus-текст); иначе skip."""
    try:
        import httpx

        with httpx.Client(trust_env=False, timeout=5) as client:
            r = client.get(f"{base_url.rstrip('/')}/metrics")
        if r.status_code != 200:
            print(f"\n/metrics недоступен на {base_url} (стек без prometheus-эндпоинта) — skip")
            return
    except Exception:  # noqa: BLE001
        print(f"\n/metrics недоступен на {base_url} — skip")
        return
    interesting = {}
    for line in r.text.splitlines():
        for key in ("llamacpp:prompt_tokens_total", "llamacpp:prediction_tokens_total",
                    "llamacpp:prompt_tokens_seconds_total", "llamacpp:prediction_seconds_total"):
            if line.startswith(key):
                interesting[key.split(":")[1].replace("_total", " total")] = line.split()[-1]
    print(f"\nживые счётчики llama-server ({base_url}):")
    for key, value in interesting.items():
        print(f"  {key}: {value}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--server", default="", help="http://127.0.0.1:8081 — добавить /metrics")
    args = parser.parse_args()
    report(args.hours)
    if args.server:
        server_metrics(args.server)


if __name__ == "__main__":
    main()
