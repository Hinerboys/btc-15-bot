"""Owner-readable report and optional dependency-free SVG charts."""
import json
from html import escape
from pathlib import Path

from research.backfill import iso
from research.features import FEATURES


def percent(value):
    return f"{value*100:.1f}%" if value is not None else "unavailable"


def cents(value):
    return f"{value*100:+.2f}c" if value is not None else "unavailable"


def svg_plot(title, items, kind, synthetic=False):
    """Accessible static SVG; no plotting library or external dependencies."""
    width, height = 920, max(480, 100+len(items)*35)
    label = "SYNTHETIC TEST DATA - NOT REAL FINDINGS" if synthetic else "Out-of-sample research"
    output = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
              f'viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}">',
              '<rect width="100%" height="100%" fill="#fff"/>',
              f'<text x="25" y="30" font-size="21">{escape(title)}</text>',
              f'<text x="25" y="55" font-size="14" fill="#9a3412">{label}</text>']
    if not items:
        output.append('<text x="25" y="110" font-size="18">No real observations available yet.</text>')
    elif kind == "scatter":
        output += ['<path d="M100 90 V390 H850" fill="none" stroke="#444"/>',
                   '<text x="360" y="430">Coverage of all OOS markets (0-100%)</text>',
                   '<text x="5" y="80">Accuracy (0-100%)</text>']
        for name, coverage, accuracy in items:
            x, y = 100+750*coverage, 390-300*accuracy
            output += [f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="#2563eb"/>',
                       f'<text x="{min(x+7, 690):.1f}" y="{y-6:.1f}" font-size="11">{escape(name)}</text>']
        output += ['<text x="100" y="410">0</text><text x="825" y="410">100%</text>',
                   '<text x="60" y="390">0</text><text x="55" y="95">100%</text>',
                   '<path d="M100 165 H850" stroke="#9a3412" stroke-dasharray="4 4"/>',
                   '<text x="800" y="155" font-size="12">75%</text>']
    else:
        scale = max([abs(item[1]) for item in items] + [.01])
        output += [f'<path d="M560 80 V{height-30}" stroke="#888"/>',
                   '<text x="650" y="80" font-size="13">Cents / contract after taker fee</text>']
        for i, (name, value) in enumerate(items):
            y, length = 100+i*35, value/scale*220
            output += [f'<text x="25" y="{y+17}" font-size="13">{escape(name)}</text>',
                       f'<rect x="{560+min(0,length):.1f}" y="{y}" width="{abs(length):.1f}" '
                       f'height="22" fill="{"#2563eb" if value >= 0 else "#c2410c"}"/>',
                       f'<text x="800" y="{y+17}" font-size="13">{value*100:+.2f}c</text>']
    output.append("</svg>")
    return "\n".join(output)


def write_report(result, rows, destination, charts=True, synthetic=False):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    metrics = result["strategies"]
    eligible = [r for r in rows if r["eligible"]]
    qualified = result["exploratory_75pct_subsets_min100"]
    confirmed = result["wilson_lower75pct_subsets"]
    profitable = {name: m for name, m in metrics.items()
                  if m["ev_50_taker"] is not None and m["ev_50_taker"] > 0}
    quote_profitable = {name: m for name, m in metrics.items()
                        if m["quoted_ev_taker"] is not None and m["quoted_ev_taker"] > 0}
    headline = ("SYNTHETIC TEST ONLY: no conclusion about real BTC markets is possible."
                if synthetic else (
                    "75% was observed in exploratory subsets; this is not a proven live win rate."
                    if qualified else "No tested strategy reached 75% on at least 100 OOS trades; "
                    "small or missing samples cannot establish whether it is achievable."))
    lines = ["# BTC 15-minute strategy research", "", headline, "",
             f"History: {iso(rows[0]['open_ts'])} to {iso(rows[-1]['close_ts'])}; "
             f"{len(rows):,} markets, {len(eligible):,} eligible. "
             f"Unseen test markets: {result['oos_markets']:,}.", "",
             "## What this means for the owner", "",
             "Buying near 50/50 is not an edge by itself. For one contract at 50c, "
             "the exact rounded taker fee is 2c: the break-even win rate is 52%. "
             "For a 100-contract order it is 1.75c per contract (51.75% break-even). "
             "A 75% win rate on a handful of rare trades is not evidence of a 75% bot.", "",
             f"Strategies with observed accuracy >=75% on >=100 trades: {', '.join(qualified) or 'none'}. "
             f"Strategies whose unadjusted Wilson lower bound is >=75%: {', '.join(confirmed) or 'none'}. "
             "These tests compare many strategies; neither list is a multiplicity-adjusted certification.", "",
             f"Positive hypothetical 50c taker EV: {', '.join(profitable) or 'none'}. "
             f"Positive historical quote-covered taker EV: {', '.join(quote_profitable) or 'none'}. "
             "Positive sample EV alone is not proof of an executable edge.", "",
             "At offset 0s, the newest causal Coinbase one-minute candle is still the candle "
             "ending 60 seconds before market open (the builder reserves a 2-second publication "
             "latency). Later offsets use the newest candle that ended at least 2 seconds before the "
             "decision (e.g. +70s uses the candle ending 60 seconds after open). This is a "
             "different information time, not a shifted strike or reversed signal.", "",
             "Historical spot thresholds use score=(spot-strike)/$25: threshold 1 means a strict "
             "$25 gap, threshold 2 a strict $50 gap, and threshold 2.5 a strict $62.50 gap. "
             "Positive score selects YES; negative score selects NO.", "",
             "## Unseen-period results", "",
             "| Strategy | Trades | Coverage | Accuracy (95% Wilson) | EV at 50c, taker | Quote trades | Quote accuracy | Mean quote price | Quote EV, taker |",
             "|---|---:|---:|---|---:|---:|---:|---:|---:|"]
    for name, m in metrics.items():
        ci = m["accuracy_wilson95"]
        interval = f"{percent(ci[0])}-{percent(ci[1])}" if ci else "unavailable"
        lines.append(f"| {name} | {m['trades']} | {percent(m['coverage'])} | "
                     f"{percent(m['accuracy'])} ({interval}) | {cents(m['ev_50_taker'])} | "
                     f"{m['quoted_trades']} | {percent(m['quoted_accuracy'])} | "
                     f"{cents(m['quoted_mean_price'])} | {cents(m['quoted_ev_taker'])} |")
    lines += ["", "Coverage counts all test markets, including missing-feature markets, not only favorable ones. "
              "A quote EV cell uses only trades with a timestamp-valid bid/ask snapshot; "
              "missing prices never become assumed 50c fills.", "",
              "## Candidate rule, not a production recommendation", "",
              "A simple predeclared candidate assigns spot-minus-strike/25 a weight of +1, all "
              "other features 0, and STAYs while the absolute score is <=0.6 (a $15 gap). "
              "This resembles the existing spot-vs-strike hypothesis, but uses completed minute candles, "
              "not the live feed. A regime hypothesis follows 60-minute momentum only when trend efficiency "
              "is >=0.3; otherwise near the top 20% of the 60-minute range it bets DOWN, and "
              "near the bottom 20% it bets UP; otherwise STAY. These fixed rules are evaluated separately.", "",
              "Weighted and regime-weighted choices below are selected inside each earlier training block "
              "using a later internal validation slice; later test labels do not participate. "
              "Small regimes fall back to global weights, and missing global fits STAY. "
              "Do not pick the best OOS row and deploy it: freeze a candidate before the next untouched block.", "",
              "## Last earlier-data candidate"]
    last_model = result["folds"][-1]["weighted"]
    if last_model:
        weights = {name: round(weight, 6) for name, weight in
                   zip(FEATURES, last_model["weights"]) if weight}
        lines += ["", f"STAY threshold: {last_model['threshold']}; "
                  f"internal validation trades: {last_model['validation_trades']}.", "",
                  "```json", json.dumps(weights, indent=2), "```"]
    else:
        lines += ["", "No adequately supported weighted fit; candidate is STAY."]
    lines += ["", "## Limits and safeguards", ""]
    lines.extend("- " + warning for warning in result["warnings"])
    lines += ["", "The archive's result and expiration value are targets only. Coinbase high/low/close "
              "are usable only after their candle ends plus an assumed 2-second publication lag. "
              "A complete 24-hour window is required; gaps are excluded. Result-history features use only "
              "recorded settlements already published at the decision cutoff. Missing history is neutral "
              "and its count is recorded. Pacific-hour and weekday features use only the decision clock.", "",
              "The market resolves against a 60-second BRTI average, not Coinbase spot. "
              "A new market's strike follows the prior expiration value; archive metadata "
              "alone cannot establish the exact instant at which that strike was observable.", "",
              "Maker EV is conditional on getting a fill without adverse selection. "
              "Quote candles contain historical snapshots rather than queue position, depth, "
              "slippage or promised fills. Each offset uses only a quote candle that ended before the "
              "decision and at most 90 seconds earlier; no later price is borrowed. Quote candles "
              "are collected for the first 300 seconds; markets not yet re-collected have no "
              "+300s quote and count as uncovered.", "",
              "## Reproduce", "", "Configuration and input SHA-256 are stored with the evaluation JSON.", "",
              "```json", json.dumps(result["configuration"], indent=2), "```", ""]
    files = []
    report = destination / "REPORT.md"
    report.write_text("\n".join(lines))
    files.append(("REPORT.md", "text/markdown", report))
    if charts:
        chart_dir = destination / "charts"
        chart_dir.mkdir(exist_ok=True)
        inputs = [
            ("accuracy_coverage.svg", "Accuracy versus coverage",
             [(name, m["coverage"], m["accuracy"]) for name, m in metrics.items()
              if m["accuracy"] is not None], "scatter"),
            ("strategy_ev.svg", "Strategy EV at hypothetical 50c",
             [(name, m["ev_50_taker"]) for name, m in metrics.items() if m["ev_50_taker"] is not None], "bar"),
            ("regime_ev.svg", "Regime-weighted EV by regime at hypothetical 50c",
             [(regime, values["regime_weighted"]["ev_50_taker"])
              for regime, values in result["regimes"].items()
              if values["regime_weighted"]["ev_50_taker"] is not None], "bar")]
        for name, title, items, kind in inputs:
            path = chart_dir / name
            path.write_text(svg_plot(title, items, kind, synthetic))
            files.append(("charts/" + name, "image/svg+xml", path))
        with report.open("a") as stream:
            stream.write("\n## Charts\n\n")
            for name, _, _ in files[1:]:
                stream.write(f"![{name}]({name})\n\n")
    return headline, files
