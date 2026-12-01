"""TCO-калькулятор: локаль против облака против гибрида, точка break-even.

    python -m scripts.tco --hardware-cost 150000 --power-w 450 --kwh-price 6 \
        --amort-years 3 --dialogs-per-month 50000
    python -m scripts.tco --rent-monthly 25000 --dialogs-per-month 50000
    python -m scripts.tco --from-llm-calls        # фактические средние из llm_calls
    python -m scripts.tco --from-llm-calls --local-share 0.7   # доли гибрида по трекам

Выход — стоимость диалога на трёх конфигурациях и объём диалогов в
месяц, после которого локаль дешевле облака (break-even). Числа — из
ваших замеров и llm_calls, не из брошюр.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core import config  # noqa: E402,F401  — загружает .env (цены облака и локали)

HOURS_PER_MONTH = 24 * 30
DEFAULT_TOKENS_PER_TURN = 900  # in+out на вызов, калибруется по llm_calls
DEFAULT_CALLS_PER_DIALOG = 4


def _avg_from_llm_calls() -> tuple[float, int]:
    """(токенов на вызов, вызовов на диалог) по факту llm_calls."""
    from core import db

    row = db.fetchone(
        "select avg(input_tokens + output_tokens) as tok, count(*) as calls from llm_calls"
    )
    tok = float(row["tok"]) if row and row["tok"] else DEFAULT_TOKENS_PER_TURN
    dialogs = db.fetchone("select count(distinct trace_id) as n from llm_calls where trace_id <> ''")
    calls = DEFAULT_CALLS_PER_DIALOG
    if dialogs and dialogs["n"]:
        calls = max(1.0, float(row["calls"]) / float(dialogs["n"]))
    return tok, round(calls)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hardware-cost", type=float, default=150000,
                        help="разовая покупка железа, ₽ (или --rent-monthly)")
    parser.add_argument("--rent-monthly", type=float, default=0,
                        help="аренда GPU-сервера в месяц, ₽")
    parser.add_argument("--power-w", type=float, default=450, help="потребление стенда, Вт")
    parser.add_argument("--kwh-price", type=float, default=6.0, help="₽ за кВт·ч")
    parser.add_argument("--amort-years", type=float, default=3, help="амортизация железа, лет")
    parser.add_argument("--dialogs-per-month", type=float, default=50000)
    parser.add_argument("--tokens-per-call", type=float, default=0, help="in+out, шт; 0 — из llm_calls")
    parser.add_argument("--calls-per-dialog", type=float, default=0, help="0 — из llm_calls")
    parser.add_argument("--from-llm-calls", action="store_true", help="средние из llm_calls")
    parser.add_argument("--local-share", type=float, default=0.8,
                        help="доля вызовов гибрида на локали, 0..1 (по трекам llm_calls)")
    parser.add_argument("--out", default="", help="путь для markdown (по умолчанию stdout)")
    args = parser.parse_args()

    tokens_per_call, calls_per_dialog = args.tokens_per_call, args.calls_per_dialog
    source = "параметры запуска"
    if args.from_llm_calls or not tokens_per_call or not calls_per_dialog:
        try:
            avg_tok, avg_calls = _avg_from_llm_calls()
        except Exception:  # noqa: BLE001 — нет базы: дефолты калькулятора
            avg_tok, avg_calls = DEFAULT_TOKENS_PER_TURN, DEFAULT_CALLS_PER_DIALOG
            source = "дефолты калькулятора (llm_calls недоступна)"
        else:
            source = "средние из llm_calls"
        tokens_per_call = tokens_per_call if tokens_per_call and not args.from_llm_calls else avg_tok
        calls_per_dialog = calls_per_dialog if calls_per_dialog and not args.from_llm_calls else avg_calls

    prices = Prices.from_env()
    params = Params(
        hardware_cost=args.hardware_cost, rent_monthly=args.rent_monthly, power_w=args.power_w,
        kwh_price=args.kwh_price, amort_years=args.amort_years,
        dialogs=args.dialogs_per_month, tokens_per_dialog=tokens_per_call * calls_per_dialog,
        local_share=min(1.0, max(0.0, args.local_share)),
    )
    text = render(params, prices, tokens_per_call, calls_per_dialog, source)
    print(text)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        print(f"\nзаписано: {out}")


class Prices:
    def __init__(self, cloud_in: float, cloud_out: float, local: float):
        self.cloud_in, self.cloud_out, self.local = cloud_in, cloud_out, local

    @classmethod
    def from_env(cls) -> "Prices":
        return cls(
            float(os.environ.get("LLM_CLOUD_PRICE_IN_RUB_PER_1M", "60")),
            float(os.environ.get("LLM_CLOUD_PRICE_OUT_RUB_PER_1M", "180")),
            float(os.environ.get("LLM_LOCAL_RUB_PER_1M", "2")),
        )

    @property
    def blended(self) -> float:
        """Смешанная цена облака: 80% входных токенов, 20% выходных."""
        return 0.8 * self.cloud_in + 0.2 * self.cloud_out


class Params:
    def __init__(self, *, hardware_cost, rent_monthly, power_w, kwh_price, amort_years,
                 dialogs, tokens_per_dialog, local_share):
        self.hardware_cost, self.rent_monthly = hardware_cost, rent_monthly
        self.power_w, self.kwh_price, self.amort_years = power_w, kwh_price, amort_years
        self.dialogs, self.tokens_per_dialog, self.local_share = dialogs, tokens_per_dialog, local_share

    def with_(self, **kw) -> "Params":
        clone = Params(**{k: getattr(self, k) for k in (
            "hardware_cost", "rent_monthly", "power_w", "kwh_price", "amort_years",
            "dialogs", "tokens_per_dialog", "local_share")})
        for key, value in kw.items():
            setattr(clone, key, value)
        return clone


def local_fixed(p: Params) -> float:
    """Фиксированные расходы локали в месяц: железо/амортизация или аренда + электричество."""
    hardware = p.rent_monthly if p.rent_monthly else p.hardware_cost / (p.amort_years * 12)
    power = p.power_w / 1000 * HOURS_PER_MONTH * p.kwh_price
    return hardware + power


def costs(p: Params, prices: Prices) -> dict[str, tuple[float, float]]:
    """Конфигурация → (фиксированные, переменные) ₽ в месяц."""
    mtok = p.dialogs * p.tokens_per_dialog / 1e6
    fixed = local_fixed(p)
    share = p.local_share
    return {
        "облако": (0.0, mtok * prices.blended),
        "локаль": (fixed, mtok * prices.local),
        f"гибрид (локаль {share:.0%})": (
            fixed * share, mtok * (share * prices.local + (1 - share) * prices.blended)),
    }


def break_even(p: Params, prices: Prices) -> float | None:
    """Диалогов в месяц, после которых локаль дешевле облака; None — не окупается."""
    margin = p.tokens_per_dialog / 1e6 * (prices.blended - prices.local)
    return local_fixed(p) / margin if margin > 0 else None


def _rub(value: float) -> str:
    return str(int(round(value)))


def _be_text(value: float | None) -> str:
    return "не окупается" if value is None else f"{_rub(value)} диалогов/мес"


def render(p: Params, prices: Prices, tokens_per_call: float, calls_per_dialog: float,
           source: str) -> str:
    lines = [
        "# TCO: облако / локаль / гибрид",
        "",
        f"Входы: {_rub(p.dialogs)} диалогов в месяц, {calls_per_dialog:g} вызовов по "
        f"{tokens_per_call:.0f} токенов ({source}); облако {prices.cloud_in:g}/{prices.cloud_out:g} ₽ "
        f"за 1M (смешанная {prices.blended:g}), локаль {prices.local:g} ₽ за 1M; "
        + (f"аренда {_rub(p.rent_monthly)} ₽/мес" if p.rent_monthly else
           f"железо {_rub(p.hardware_cost)} ₽ на {p.amort_years:g} года")
        + f", стенд {p.power_w:g} Вт по {p.kwh_price:g} ₽ за кВт·ч.",
        "",
        "| конфигурация | фиксированные, ₽/мес | переменные, ₽/мес | итого, ₽/мес | ₽ за диалог |",
        "|---|---|---|---|---|",
    ]
    for name, (fixed, variable) in costs(p, prices).items():
        total = fixed + variable
        per_dialog = total / p.dialogs if p.dialogs else 0.0
        lines.append(f"| {name} | {_rub(fixed)} | {_rub(variable)} | {_rub(total)} | {per_dialog:.4f} |")
    be = break_even(p, prices)
    lines += [
        "",
        f"break-even: {_be_text(be)} — после этого объёма локаль дешевле облака",
        "",
        "Чувствительность точки окупаемости:",
        "",
        "| сценарий | фиксированные локали, ₽/мес | break-even |",
        "|---|---|---|",
        f"| базовый | {_rub(local_fixed(p))} | {_be_text(be)} |",
    ]
    for caption, variant in (
        ("электричество ×2", p.with_(kwh_price=p.kwh_price * 2)),
        ("железо ×2", p.with_(hardware_cost=p.hardware_cost * 2, rent_monthly=p.rent_monthly * 2)),
        ("токенов на диалог ×2", p.with_(tokens_per_dialog=p.tokens_per_dialog * 2)),
    ):
        lines.append(f"| {caption} | {_rub(local_fixed(variant))} | {_be_text(break_even(variant, prices))} |")
    half = p.with_(dialogs=p.dialogs / 2)
    cheaper = "локаль" if sum(costs(half, prices)["локаль"]) < sum(costs(half, prices)["облако"]) else "облако"
    lines += [
        "",
        f"При вдвое меньшем объёме ({_rub(half.dialogs)} диалогов/мес): облако "
        f"{_rub(sum(costs(half, prices)['облако']))} ₽, локаль {_rub(sum(costs(half, prices)['локаль']))} ₽ "
        f"— дешевле {cheaper}.",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    main()
