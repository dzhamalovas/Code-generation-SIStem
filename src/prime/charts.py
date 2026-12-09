"""Каскадная диаграмма факторного анализа выручки.

Каскад строится из изменений, а не из уровней: при оси от нуля изменение
выручки на несколько процентов было бы незаметно (С6, приложение 3.5).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import textwrap

from prime.metrics import rub

INCREASE, DECREASE, TOTAL = "#2a9d8f", "#e76f51", "#457b9d"


def waterfall_points(factor: dict) -> list[dict]:
    """Столбцы каскада: вклад каждого фактора и итоговое изменение (для дашборда)."""
    points, running = [], Decimal(0)
    for item in factor["contributions"]:
        value = Decimal(item["value"])
        points.append({"label": item["title"], "start": str(running), "end": str(running + value),
                       "value": str(value), "kind": "increase" if value >= 0 else "decrease"})
        running += value
    total = Decimal(factor["delta"])
    points.append({"label": "Изменение выручки", "start": "0", "end": str(total), "value": str(total),
                   "kind": "total"})
    return points


def render_waterfall(factor: dict, path, title: str | None = None) -> Path:
    """Сохранить PNG каскада; требует результат со статусом ok или warning."""
    if factor.get("status") not in ("ok", "warning"):
        raise ValueError("Факторный анализ недоступен: " + str(factor.get("reason")))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    points = waterfall_points(factor)
    fig, ax = plt.subplots(figsize=(7, 4.2), dpi=150)
    for i, p in enumerate(points):
        start, end = float(p["start"]), float(p["end"])
        color = TOTAL if p["kind"] == "total" else INCREASE if p["kind"] == "increase" else DECREASE
        ax.bar(i, end - start, bottom=start, color=color, width=0.6)
        label = rub(p["value"], sign=True)
        ax.annotate(label, (i, max(start, end)), ha="center", va="bottom", fontsize=9,
                    xytext=(0, 3), textcoords="offset points")
        if i < len(points) - 2:
            ax.plot([i + 0.3, i + 0.7], [end, end], color="#999999", linewidth=0.8)
    ax.axhline(0, color="#333333", linewidth=0.8)
    ax.set_xticks(range(len(points)), [textwrap.fill(p["label"], 12) for p in points], fontsize=9)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}".replace(",", " ")))
    ax.set_ylabel("Изменение, ₽")
    prev, curr = factor["previous"]["revenue"], factor["current"]["revenue"]
    pct = factor.get("delta_pct")
    ax.set_title(title or f"Выручка неделя к неделе: {rub(prev)} → {rub(curr)}"
                 f"{'' if pct is None else f' ({pct:+.1%})'}", fontsize=10)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    return path
