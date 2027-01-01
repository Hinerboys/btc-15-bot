"""Render two deterministic charts and out-of-sample schedules for the BTC study."""
import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


DAY = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def heat(grid, counts, title, foot, target, min_n=10, annotate=False):
    a = grid.to_numpy(dtype=float)
    n = counts.to_numpy(dtype=float)
    fig,ax = plt.subplots(figsize=(max(9,grid.shape[1]*.6),max(4.2,grid.shape[0]*.54+1.6)),
                          layout="constrained")
    cmap = plt.get_cmap("RdBu").copy()
    cmap.set_bad("#e8eaee")
    image = ax.imshow(np.where(n>=min_n,a,np.nan),cmap=cmap,vmin=-20,vmax=20,aspect="auto")
    if annotate:
        for i,j in np.ndindex(a.shape):
            ax.text(j,i,f"{a[i,j]:+.1f}\nn={n[i,j]:.0f}" if n[i,j]>=min_n else
                    (f"n={n[i,j]:.0f}" if np.isfinite(n[i,j]) else "—"),
                    ha="center",va="center",fontsize=9,
                    color="white" if n[i,j]>=min_n and abs(a[i,j])>13 else "#182230")
    ax.set_xticks(range(grid.shape[1]),grid.columns)
    ax.set_yticks(range(grid.shape[0]),grid.index)
    ax.tick_params(length=0)
    ax.set_title(title,loc="left",weight="bold",pad=16)
    ax.set_xlabel(foot,loc="left",labelpad=14)
    for border in ax.spines.values():
        border.set_visible(False)
    fig.colorbar(image,ax=ax,label="Net cents per contract",pad=.025,shrink=.75,extend="both")
    fig.savefig(target,dpi=160)
    plt.close(fig)


def schedule(grid,out):
    # Rank by the first half, then report the held-out second half without reranking.
    subsets = grid[grid.cut.isin(["weekday","block","range3","range15","range60","vol3","vol15","vol60","trend60","late_regime"])]
    schedules = []
    for (src,cut,val),g in subsets[subsets.buffer.eq(0)].groupby(["source","cut","value"]):
        if val=="missing":
            continue
        eligible = g[(g.first_n>=30)&(g.first_days>=3)]
        if eligible.empty:
            continue
        chosen = eligible.sort_values(["first_net_c","first_n","strategy"],ascending=[False,False,True]).iloc[0].copy()
        chosen["eligible_arms"] = len(eligible)
        chosen["generalization"] = ("insufficient holdout" if
                                    not (chosen.second_n>=30 and chosen.second_days>=3) else
                                    "both positive" if chosen.first_net_c>0 and chosen.second_net_c>0 else
                                    "did not replicate")
        schedules.append(chosen)
    pd.DataFrame(schedules).to_csv(out/"schedule-holdout.csv",index=False)


def main(out):
    t = pd.read_csv(out/"study-trades.csv.gz",low_memory=False)
    grid = pd.read_csv(out/"strategy-results.csv.gz",low_memory=False)
    schedule(grid,out)
    a = t[(t.source=="Archive minute proxy")&(t.strategy=="g35 t60 p40-70")
          & t.buffer.eq(0)&t.period.eq("second")]
    group = a.groupby(["weekday","hour"]).net.agg(["mean","size"])
    days_hours = lambda col: group[col].unstack().reindex(index=DAY,columns=range(24))
    heat(days_hours("mean"),days_hours("size"),"Opening benchmark: day × hour",
         "PST (UTC−8), held-out archive • $35 gap, +60s, 40–70¢ • gray = fewer than 20",
         out/"day-hour.png",20)

    arms = [("Paper delayed_gap_v4","early5_lockout_gap35_cap65","Open L65 / cap65"),
            ("Paper delayed_gap_v4","early5_lockout_gap35_cap70","Open L70 / cap70"),
            ("Paper delayed_gap_v4","early5_lockout_gap35_cap75_skipf","Open L75 / skip"),
            ("Paper delayed_gap_v4","fade_streak3","Fade streak 3"),
            ("Late replay","Leader 80-90 300-120s any","Late 80 leader"),
            ("Late replay","Leader 70-80 90-45s any","Late 70 leader"),
            ("Late replay","Trailer 30-45 @180s","Trailer @3m"),
            ("Late replay","Sniper g20 @60s","Sniper @1m")]
    rows = []
    for src,arm,label in arms:
        g = t[(t.source==src)&(t.strategy==arm)&t.buffer.eq(0)]
        if src=="Late replay":
            is_calm = g.late_regime.eq("calm")
            is_chaos = g.late_regime.eq("non-calm")
        else:
            is_calm = g.range15.eq("low")
            is_chaos = g.range15.eq("high")
        rows.extend((label,reg,g.loc[mask,"net"].mean(),int(mask.sum())) for reg,mask in
                    [("Calm",is_calm),("Non-calm / high",is_chaos)])
    group = pd.DataFrame(rows,columns=["strategy","regime","net","n"])
    labels = [r[2] for r in arms]
    reshape = lambda col: group.pivot(index="strategy",columns="regime",values=col).reindex(labels)
    heat(reshape("net"),reshape("n"),"Strategy results by market regime",
         "Exploratory: open = 15m low/high thirds; late = 3m range below/above $53. Gray: n < 10.",
         out/"regime-strategy.png",10,True)


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output",type=Path)
    main(parser.parse_args().output)
