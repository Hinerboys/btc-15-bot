"""Charts for minute_study.py outputs. Run: python minute_study_charts.py <minute-study folder>"""
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

GAPS = ["<$10", "$10-20", "$20-35", "$35-50", "$50-75", "$75-100", "$100+"]
PRICES = ["40-49", "50-59", "60-64", "65-69", "70-74", "75-79", "80-84", "85-89", "90-94", "95+"]
ROWS = [15, 30, 45, 60, 75, 90, 105, 120, 180, 240, 300, 360, 420, 480, 540, 600, 660, 720, 780, 840]


def label(t):
    return f"{t // 60}:{t % 60:02d} in ({(900 - t) // 60}:{(900 - t) % 60:02d} left)"


def heat(ax, table, cols, title, min_n=25):
    val = table.pivot(index="t", columns=table.columns[1], values="net_c").reindex(index=ROWS, columns=cols)
    n = table.pivot(index="t", columns=table.columns[1], values="n").reindex(index=ROWS, columns=cols)
    shown = val.where(n >= min_n)
    im = ax.imshow(shown.to_numpy(float), cmap="RdYlGn", vmin=-15, vmax=15, aspect="auto")
    for (i, j), v in np.ndenumerate(val.to_numpy(float)):
        k = n.to_numpy(float)[i, j]
        if np.isfinite(v) and np.isfinite(k):
            ax.text(j, i, f"{v:+.0f}\n{int(k)}" if k >= min_n else f"({int(k)})", ha="center", va="center",
                    fontsize=6.5, color="black" if k >= min_n else "grey")
    ax.set_xticks(range(len(cols)), cols, rotation=30, ha="right")
    ax.set_yticks(range(len(ROWS)), [label(t) for t in ROWS], fontsize=8)
    ax.axhline(7.5, color="black", lw=1)
    ax.set_title(title, fontsize=11)
    return im


def main(folder):
    d = Path(folder)
    g = pd.read_csv(d / "map-time-gap.csv")
    p = pd.read_csv(d / "map-time-price.csv")
    fig, ax = plt.subplots(figsize=(8.5, 10))
    im = heat(ax, g, GAPS, "Buy the leading side: net ¢ per contract by time and gap to strike")
    ax.set_xlabel("BTC distance from the strike")
    fig.colorbar(im, ax=ax, shrink=.5, label="Net ¢/contract after fee (grey = under 25 markets)")
    fig.text(.01, .005, "Each cell: net ¢ and number of markets. Above the line: Dec 24-Jan 1 (~720 markets). "
             "Below: Dec 28-Jan 1 only (~300).", fontsize=7.5)
    fig.savefig(d / "chart-time-by-gap.png", dpi=120, bbox_inches="tight")
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 10))
    im = heat(ax, p, PRICES, "Buy the leading side: net ¢ per contract by time and price paid")
    ax.set_xlabel("Price of the leading side (¢)")
    fig.colorbar(im, ax=ax, shrink=.5, label="Net ¢/contract after fee (grey = under 25 markets)")
    fig.savefig(d / "chart-time-by-price.png", dpi=120, bbox_inches="tight")
    plt.close(fig)

    v = pd.read_csv(d / "late80-protections.csv")
    pick = ["Gap: also |gap| >= $30", "Gap: also |gap| >= $50", "Time: 5:00-4:00 left", "Calm: no calm check",
            "Calm: 3-min range < $30", "Calm: 3-min range < $40", "Calm: 5-min range < $53", "Calm: 5-min range < $75",
            "Crossing: no strike cross in last 3:00", "Crossing: no strike cross in last 5:00",
            "Crossing: never crossed the strike since open", "Trend: leader price not down >= 3c in last 60s",
            "Anti-spike: skip if leader price rose >= 10c in last 60s",
            "Anti-spike: skip if leader price rose >= 15c in last 60s", "Price: 80-88c"]
    v = v.set_index("variant").loc[[x for x in pick if x in v.variant.values]]
    short = [x.split(": ", 1)[1] for x in v.index]
    fig, axes = plt.subplots(1, 2, figsize=(13, 7), sharey=True)
    y = np.arange(len(v))
    axes[0].barh(y - .2, v.base_losses_avoided, .4, color="tab:green", label="losses avoided")
    axes[0].barh(y + .2, v.base_wins_given_up, .4, color="tab:red", label="wins given up")
    axes[0].set_yticks(y, short)
    axes[0].invert_yaxis()
    axes[0].legend()
    axes[0].set_title("Late 80: 9 losses in 110 replayed trades.\nWhat each protection removes")
    colors = ["tab:green" if x > 0 else "tab:red" for x in v.net_change_c]
    axes[1].barh(y, v.net_change_c / 100, color=colors)
    axes[1].axvline(0, color="black", lw=.8)
    for i, (x, n) in enumerate(zip(v.net_change_c / 100, v.n)):
        axes[1].text(x, i, f" {x:+.2f} ({int(n)} trades)", va="center", fontsize=8)
    axes[1].set_title("Change in total profit vs today's rule\n($ per 1 contract per trade, Dec 28-Jan 1)")
    fig.tight_layout()
    fig.savefig(d / "chart-late80-protections.png", dpi=120, bbox_inches="tight")
    plt.close(fig)

    ll = pd.read_csv(d / "live-late-trades.csv")
    lost = ll[(ll.won == 0) & ll.rule.isin(["Late 80", "Sniper", "Late (pre-label)"]) & (ll.price_c >= 77)]
    paths = pd.read_csv(d / "loss-paths.csv")
    fig, axes = plt.subplots(2, 4, figsize=(15, 6.5), sharex=True)
    for ax, (_, r) in zip(axes.flat, lost.iterrows()):
        q = paths[paths.ticker == r.ticker]
        ax.plot(q.left / 60, q.signed_gap, color="tab:blue", lw=1)
        ax.axhline(0, color="black", lw=.8)
        ax.axvline(r.left_s / 60, color="tab:red", ls="--", lw=1)
        ax.set_title(f"{r.entry_pst[5:]} {r.rule} {int(r.price_c)}¢", fontsize=9)
        ax.invert_xaxis()
    for ax in axes.flat[len(lost):]:
        ax.axis("off")
    fig.supxlabel("Minutes left to close (red line = our entry)")
    fig.supylabel("BTC minus strike, in our favor ($)")
    fig.suptitle("Every live Late 80 / Sniper loss: BTC's distance to the strike (below 0 = losing side)")
    fig.tight_layout()
    fig.savefig(d / "chart-late-loss-paths.png", dpi=120, bbox_inches="tight")
    plt.close(fig)


if __name__ == "__main__":
    main(sys.argv[1])
