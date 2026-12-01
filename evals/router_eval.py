"""Замер router (шаг 7): rule-режим против промпт-режима на одном наборе.

    python -m evals.router_eval                 # оба режима, отчёт в runs/router/
    python -m evals.router_eval --mode rule     # только таблица правил

Набор — evals/router_cases.json (сообщения батареи + пограничные формулировки).
Промпт-режим зовёт малую локальную модель через inference.guided (LLM_LOCAL_*).
Результат: runs/router/<дата>_router.json и .md — accuracy каждого режима,
ошибки по фразам и латентность промпт-режима.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core import config  # noqa: E402,F401  — загружает .env

CASES = ROOT / "evals" / "router_cases.json"
OUT = ROOT / "runs" / "router"


async def main_async(modes: list[str]) -> int:
    from inference import router

    cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    result: dict = {"date": datetime.now().isoformat(timespec="seconds"),
                    "model": __import__("os").environ.get("LLM_LOCAL_MODEL", ""),
                    "cases": len(cases), "modes": {}}
    for mode in modes:
        rows, t0 = [], time.perf_counter()
        for case in cases:
            t = time.perf_counter()
            track = (await router.classify_with_model(case["text"]) if mode == "prompt"
                     else router.classify(case["text"]))
            rows.append({"text": case["text"], "want": case["track"], "got": track,
                         "ok": track == case["track"], "boundary": case.get("boundary", ""),
                         "ms": int((time.perf_counter() - t) * 1000)})
        ok = sum(r["ok"] for r in rows)
        boundary = [r for r in rows if r["boundary"]]
        result["modes"][mode] = {
            "accuracy": round(ok / len(rows), 4), "ok": ok,
            "boundary_accuracy": round(sum(r["ok"] for r in boundary) / (len(boundary) or 1), 4),
            "avg_ms": int((time.perf_counter() - t0) * 1000 / len(rows)), "rows": rows,
        }
        print(f"{mode}: {ok}/{len(rows)} = {ok / len(rows):.3f}, пограничные "
              f"{sum(r['ok'] for r in boundary)}/{len(boundary)}, {result['modes'][mode]['avg_ms']} мс/фраза")
        for r in rows:
            if not r["ok"]:
                print(f"   ✗ {r['text'][:70]} → {r['got']} (ждали {r['want']})")

    OUT.mkdir(parents=True, exist_ok=True)
    stem = OUT / f"{datetime.now().strftime('%Y-%m-%d_%H%M')}_router"
    stem.with_suffix(".json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"# Router: {' vs '.join(modes)} — {result['date']}", "",
             f"набор: evals/router_cases.json ({len(cases)} фраз), малая модель: `{result['model']}`", "",
             "| режим | accuracy | пограничные | мс на фразу |", "|---|---|---|---|"]
    for mode, m in result["modes"].items():
        lines.append(f"| {mode} | {m['accuracy']} ({m['ok']}/{len(cases)}) | {m['boundary_accuracy']} | {m['avg_ms']} |")
    lines += ["", "| фраза | ждали | " + " | ".join(modes) + " |", "|---|---|" + "---|" * len(modes)]
    for i, case in enumerate(cases):
        cells = []
        for mode in modes:
            row = result["modes"][mode]["rows"][i]
            cells.append(row["got"] + ("" if row["ok"] else " ✗"))
        lines.append(f"| {case['text'][:60]} | {case['track']} | " + " | ".join(cells) + " |")
    stem.with_suffix(".md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nотчёт: {stem.relative_to(ROOT)}.md")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["rule", "prompt", "both"], default="both")
    args = parser.parse_args()
    modes = ["rule", "prompt"] if args.mode == "both" else [args.mode]
    raise SystemExit(asyncio.run(main_async(modes)))


if __name__ == "__main__":
    main()
