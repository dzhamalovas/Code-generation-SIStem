"""Графики PDF-отчёта по готовому результату аналитики."""

from datetime import date, timedelta
from io import BytesIO
from math import isnan, nan
from textwrap import fill

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties
from matplotlib.text import Text
from matplotlib.ticker import FuncFormatter, MaxNLocator
from reportlab.platypus import Image

from prime.charts import DECREASE, INCREASE, TOTAL, waterfall_points
from prime.reporting import number


INK = "#142d36"
MUTED = "#526970"
GRID = "#dce8e7"
WEEK = "#edf6f3"


def chart_image(figure: Figure, width: float, height: float) -> Image:
    buffer = BytesIO()
    FigureCanvasAgg(figure).print_png(buffer)
    buffer.seek(0)
    return Image(buffer, width=width, height=height)


def format_axis(axis) -> None:
    axis.set_axisbelow(True)
    axis.grid(axis="y", color=GRID, linewidth=0.65)
    axis.spines[["top", "right", "left"]].set_visible(False)
    axis.spines["bottom"].set_color(GRID)
    axis.tick_params(axis="both", labelsize=8, length=0, pad=4, colors=MUTED)
    axis.yaxis.set_major_locator(MaxNLocator(nbins=3))


def apply_theme(figure: Figure, theme: dict | None, font_path=None) -> None:
    """Настроить тему конкретной фигуры, не изменяя глобальные rcParams."""
    theme = theme or {}
    if theme:
        figure.set_facecolor(theme['background'])
    font = FontProperties(fname=str(font_path)) if font_path else None
    for axis in figure.axes:
        if theme:
            axis.set_facecolor(theme['background'])
            axis.tick_params(colors=theme['muted'])
            for spine in axis.spines.values():
                spine.set_color(theme['grid'])
            for line in axis.get_ygridlines():
                line.set_color(theme['grid'])
        texts = [*axis.findobj(Text), *axis.get_xticklabels(), *axis.get_yticklabels()]
        for text in texts:
            if font:
                size = text.get_fontsize()
                text.set_fontproperties(font)
                text.set_fontsize(size)
            if theme:
                text.set_color(theme['ink'])


def daily_chart(result: dict, width: float, height: float = 265, *, theme=None, font_path=None) -> Image:
    daily = {date.fromisoformat(row["day"]): row for row in result["daily_series"]}
    first = min(daily)
    days = [first + timedelta(days=index) for index in range((max(daily) - first).days + 1)]
    week_start = date.fromisoformat(result["periods"]["current_week"][0])
    positions = range(len(days))

    figure = Figure(figsize=(width / 72, height / 72), dpi=190)
    axes = figure.subplots(3, 1, sharex=True)
    figure.subplots_adjust(left=0.105, right=0.98, top=0.93, bottom=0.10, hspace=0.7)
    for axis, key, label, scale, decimals, color in zip(
        axes,
        ("revenue", "failed_share", "ended_subscriptions"),
        ("Сумма успешных платежей, млн ₽", "Доля неуспешных платежей, %", "Завершённые подписки, шт."),
        (1 / 1_000_000, 100, 1),
        (2, 1, 0),
        (theme or {}).get('series', ("#12685f", "#3f6b9b", "#9d593c")),
    ):
        format_axis(axis)
        axis.set_title(label, loc="left", fontsize=9, fontweight="bold", color=INK, pad=4)
        axis.axvspan((week_start - first).days - 0.5, len(days) - 0.5,
                    color=(theme or {}).get('week', WEEK), zorder=0)
        values = []
        for day in days:
            row = daily.get(day, {})
            value = row.get(key) if row.get("reliable") else None
            values.append(nan if value is None else float(value) * scale)
        if all(isnan(value) for value in values):
            axis.set_yticks([])
            axis.text(0.5, 0.5, "Нет достоверных значений", transform=axis.transAxes,
                      color=MUTED, fontsize=9, ha="center", va="center")
        else:
            axis.plot(positions, values, color=color, linewidth=1.6, marker="o", markersize=3.5)
            axis.margins(y=0.20)
            axis.yaxis.set_major_formatter(FuncFormatter(
                lambda value, _, digits=decimals: f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")))
    tick_days = days[::3]
    if len(tick_days) > 1 and (days[-1] - tick_days[-1]).days == 1:
        tick_days[-1] = days[-1]
    elif tick_days[-1] != days[-1]:
        tick_days.append(days[-1])
    axes[-1].set_xticks([(day - first).days for day in tick_days],
                        [day.strftime("%d.%m") for day in tick_days])
    axes[-1].set_xlim(-0.5, len(days) - 0.5)
    apply_theme(figure, theme, font_path)
    return chart_image(figure, width, height)


def factor_chart(factor: dict, width: float, height: float = 196, *, theme=None, font_path=None) -> Image:
    figure = Figure(figsize=(width / 72, height / 72), dpi=190)
    axis = figure.subplots()
    figure.subplots_adjust(left=0.13, right=0.98, top=0.93, bottom=0.22)
    format_axis(axis)
    axis.set_ylabel("Изменение, тыс. ₽", color=MUTED, fontsize=8)
    axis.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value / 1000:g}".replace(".", ",")))
    axis.axhline(0, color=MUTED, linewidth=0.75)
    points = waterfall_points(factor)
    colors = {"increase": (theme or {}).get('positive', INCREASE),
              "decrease": (theme or {}).get('negative', DECREASE),
              "total": (theme or {}).get('total', TOTAL)}
    for index, point in enumerate(points):
        start, end = float(point["start"]), float(point["end"])
        axis.bar(index, end - start, bottom=start, width=0.6, color=colors[point["kind"]])
        label = number("revenue", point["value"], change=True).removesuffix(",00") + " ₽"
        axis.annotate(label, (index, max(start, end)), xytext=(0, 3), textcoords="offset points",
                      ha="center", va="bottom", color=INK, fontsize=8)
        if index < len(points) - 2:
            axis.plot([index + 0.3, index + 0.7], [end, end], color=MUTED, linewidth=0.7)
    axis.margins(x=0.08, y=0.26)
    axis.set_xticks(range(len(points)),
                    [fill("Общее изменение" if point["kind"] == "total" else point["label"], 18)
                     for point in points])
    apply_theme(figure, theme, font_path)
    return chart_image(figure, width, height)
