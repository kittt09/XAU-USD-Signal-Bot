"""Draws the picture posted with a signal and when its order fills: M5 candles with entry, SL and TPs."""
import io
from datetime import datetime, timezone

import matplotlib
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

matplotlib.rcParams["font.family"] = "DejaVu Sans"   # ships with matplotlib, so it looks the same everywhere

SURFACE, GRID, INK, MUTED = "#191919", "#303030", "#efefef", "#9c9c9c"
UP, DOWN = "#26a69a", "#e66767"        # candles
TARGET, STOP = "#0aac23", "#dc3c3d"    # levels
CANDLES = 48                           # 4 hours of M5


def _ts(candle):
    return datetime.strptime(candle["time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def draw_trade(trade, candles, pip):
    """Returns PNG bytes. Raises on bad input; the caller falls back to a text message."""
    candles = candles[-CANDLES:]
    n       = len(candles)
    entry, sl, tps = trade["entry"], trade["sl"], trade["tps"]
    order   = "BUY LIMIT" if trade["signal"] == "LONG" else "SELL LIMIT"
    pending = trade["filled_at"] is None
    fill_x  = n if pending else max((i for i, c in enumerate(candles) if _ts(c) <= trade["filled_at"]), default=0)
    right   = n + 7                    # empty space so the levels run past the last candle

    fig = Figure(figsize=(7.2, 8.4), dpi=150, facecolor=SURFACE)
    FigureCanvasAgg(fig)
    ax = fig.add_axes([0.03, 0.06, 0.66, 0.83], facecolor=SURFACE)

    ax.add_patch(Rectangle((fill_x, min(entry, sl)), right - fill_x, abs(entry - sl), color=STOP, alpha=0.13, lw=0))
    ax.add_patch(Rectangle((fill_x, min(entry, tps[-1])), right - fill_x, abs(tps[-1] - entry),
                           color=TARGET, alpha=0.10, lw=0))
    for i, c in enumerate(candles):
        color = UP if c["close"] >= c["open"] else DOWN
        ax.plot([i, i], [c["low"], c["high"]], color=color, lw=1.1, zorder=3)
        body = max(abs(c["close"] - c["open"]), 0.04)
        ax.add_patch(Rectangle((i - 0.35, min(c["open"], c["close"])), 0.7, body, color=color, lw=0, zorder=4))

    levels = [("SL", sl, STOP, "--")] + [(f"TP{i}", tp, TARGET, "-") for i, tp in enumerate(tps, 1)]
    levels.append(("ENTRY", entry, INK, "--" if pending else "-"))
    for name, price, color, style in levels:
        ax.plot([fill_x, right], [price, price], color=color, lw=1.8, ls=style, zorder=5)
        pips = abs(price - entry) / pip
        ax.annotate(name, (1.02, price), xycoords=("axes fraction", "data"), va="center",
                    color=INK, fontsize=13, fontweight="bold", annotation_clip=False)
        for x, text in ((1.31, f"{price:.2f}"), (1.44, "" if name == "ENTRY" else f"{pips:.0f}p")):
            ax.annotate(text, (x, price), xycoords=("axes fraction", "data"), ha="right", va="center",
                        color=INK, fontsize=12, annotation_clip=False)
    if not pending:
        ax.plot([fill_x], [entry], marker="^" if trade["signal"] == "LONG" else "v", ms=12, color=INK,
                mec=SURFACE, mew=2, zorder=6)

    prices = [sl, tps[-1]] + [c["high"] for c in candles] + [c["low"] for c in candles]
    pad    = (max(prices) - min(prices)) * 0.04
    ax.set_ylim(min(prices) - pad, max(prices) + pad)
    ax.set_xlim(-1, right)
    ticks = [i for i, c in enumerate(candles) if _ts(c) % 3600 == 0]
    ax.set_xticks(ticks, [candles[i]["time"][11:16] for i in ticks])
    ax.set_yticks([])
    ax.grid(axis="x", color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(colors=MUTED, labelsize=11, length=0)
    for side in ax.spines.values():
        side.set_visible(False)

    fig.text(0.03, 0.955, f"XAU/USD M5 — {order} {'pending' if pending else 'filled'}", color=INK, fontsize=18, fontweight="bold")
    fig.text(0.03, 0.918, f"{candles[-1]['time'][:10]}  ·  times in UTC  ·  paper trade, 1p = ${pip:.2f}"
             if trade.get("paper", True) else f"{candles[-1]['time'][:10]}  ·  times in UTC  ·  1p = ${pip:.2f}",
             color=MUTED, fontsize=12)
    out = io.BytesIO()
    fig.savefig(out, format="png", facecolor=SURFACE)
    return out.getvalue()
