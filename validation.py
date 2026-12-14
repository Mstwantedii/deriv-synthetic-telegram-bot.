"""Dataset validation, sample-size statistics, regime tagging and report rendering
for backtest comparisons. Nothing here changes trading decisions."""
import hashlib
import math
from typing import Sequence

from performance import summarize_r
from strategy import Candle, atr

MIN_RELIABLE_TRADES = 30
BACKTEST_BANNER = (
    "BACKTEST — historical simulation only. These are NOT live or forward-test results, "
    "and past simulated performance does not predict future results."
)


def clean_candles(candles: Sequence[Candle], granularity: int) -> tuple[list[Candle], dict]:
    """Sort, drop duplicate timestamps (last wins) and invalid OHLC; report what was found."""
    by_epoch: dict[int, Candle] = {}
    duplicates = invalid = 0
    for candle in candles:
        values = (candle.open, candle.high, candle.low, candle.close)
        if not all(math.isfinite(v) for v in values) or candle.high < max(candle.open, candle.close) \
                or candle.low > min(candle.open, candle.close):
            invalid += 1
            continue
        if candle.epoch in by_epoch:
            duplicates += 1
        by_epoch[candle.epoch] = candle
    clean = [by_epoch[e] for e in sorted(by_epoch)]
    gaps = [
        (left.epoch + granularity, right.epoch - granularity)
        for left, right in zip(clean, clean[1:])
        if right.epoch - left.epoch > granularity
    ]
    missing = sum((end - start) // granularity + 1 for start, end in gaps)
    return clean, {
        "granularity": granularity,
        "input": len(candles),
        "usable": len(clean),
        "duplicates_removed": duplicates,
        "invalid_removed": invalid,
        "gap_count": len(gaps),
        "missing_candles": missing,
        "first_epoch": clean[0].epoch if clean else None,
        "last_epoch": clean[-1].epoch if clean else None,
        "fingerprint": fingerprint(clean),
    }


def fingerprint(candles: Sequence[Candle]) -> str:
    digest = hashlib.sha256()
    for c in candles:
        digest.update(f"{c.epoch},{c.open!r},{c.high!r},{c.low!r},{c.close!r};".encode())
    return digest.hexdigest()[:16]


def wilson_interval(wins: int, total: int, z: float = 1.96) -> tuple[float, float] | None:
    if total == 0:
        return None
    p = wins / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return 100 * max(0.0, centre - margin), 100 * min(1.0, centre + margin)


def trade_stats(trades: Sequence[dict]) -> dict:
    """Metrics for a list of closed trades, with an explicit sample-size verdict."""
    stats = summarize_r(t["realized_r"] for t in trades)
    planned = [t["planned_rr"] for t in trades]
    n = stats["trades"]
    interval = wilson_interval(stats["wins"], stats["wins"] + stats["losses"])
    return {
        "trades": n,
        "wins": stats["wins"],
        "losses": stats["losses"],
        "win_rate_pct": _r(stats["win_rate"], 1),
        "win_rate_ci95": None if interval is None else [round(interval[0], 1), round(interval[1], 1)],
        "profit_factor": _r(stats["profit_factor"], 2),
        "expectancy_r": _r(stats["expectancy_r"], 3),
        "net_r": _r(stats["net_r"], 2),
        "max_drawdown_r": _r(stats["max_drawdown_r"], 2),
        "avg_planned_rr": _r(sum(planned) / len(planned), 2) if planned else None,
        "avg_win_r": _r(stats["avg_win_r"], 2),
        "avg_loss_r": _r(stats["avg_loss_r"], 2),
        "max_consecutive_losses": stats["max_consecutive_losses"],
        "sample_ok": n >= MIN_RELIABLE_TRADES,
        "sample_note": (
            "ok" if n >= MIN_RELIABLE_TRADES
            else f"INSUFFICIENT SAMPLE (n={n} < {MIN_RELIABLE_TRADES}): not a reliable estimate"
        ),
    }


def _r(value, digits):
    return None if value is None else round(value, digits)


def tag_regime(candles_5m: Sequence[Candle], index: int) -> dict:
    """Regime at candle `index`, from candles up to and including it only.
    Trend: Kaufman efficiency ratio over 96 candles (>=0.20 trending).
    Volatility: ATR14/close rank against the previous 500 candles (terciles).
    Used for reporting only; never as a signal filter."""
    history = candles_5m[max(0, index - 700):index + 1]
    regime = {"trend": "unknown", "volatility": "unknown"}
    closes = [c.close for c in history[-97:]]
    if len(closes) == 97:
        path = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
        ratio = abs(closes[-1] - closes[0]) / path if path else 0.0
        regime["trend"] = "trending" if ratio >= 0.20 else "ranging"
    if len(history) >= 215:
        values = []
        for end in range(15, len(history) + 1):
            window = history[end - 15:end]
            value = atr(window)
            values.append(value / window[-1].close if value is not None else None)
        current, prior = values[-1], [v for v in values[:-1][-500:] if v is not None]
        if current is not None and len(prior) >= 200:
            rank = sum(v < current for v in prior) / len(prior)
            regime["volatility"] = "low" if rank < 1 / 3 else "high" if rank > 2 / 3 else "normal"
    return regime


def regime_breakdown(trades: Sequence[dict]) -> dict[str, dict]:
    groups: dict[str, list[dict]] = {}
    for trade in trades:
        for kind in ("trend", "volatility"):
            groups.setdefault(f"{kind}={trade['regime'][kind]}", []).append(trade)
    return {name: trade_stats(items) for name, items in sorted(groups.items())}


def _row(label: str, s: dict) -> str:
    def fmt(value, suffix=""):
        return "n/a" if value is None else f"{value}{suffix}"

    ci = "n/a" if s["win_rate_ci95"] is None else f"{s['win_rate_ci95'][0]}–{s['win_rate_ci95'][1]}%"
    return (
        f"| {label} | {s['trades']} | {fmt(s['win_rate_pct'], '%')} | {ci} | {fmt(s['profit_factor'])} | "
        f"{fmt(s['expectancy_r'])} | {fmt(s['net_r'])} | {fmt(s['max_drawdown_r'])} | "
        f"{fmt(s['avg_planned_rr'])} | {s['max_consecutive_losses']} | "
        f"{'OK' if s['sample_ok'] else 'LOW SAMPLE'} |"
    )


TABLE_HEAD = (
    "| Segment | Trades | Win rate | 95% CI | Profit factor | Expectancy (R) | Net R | "
    "Max DD (R) | Avg planned RR | Max consec. losses | Sample |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|"
)


def render_report(results: list[dict], meta: dict) -> str:
    """Markdown comparison report. `results` is a list of per-symbol, per-spread comparisons."""
    lines = [
        "# Strategy comparison report",
        "",
        f"**{BACKTEST_BANNER}**",
        "",
        "## Assumptions",
        f"- Engines compared: {', '.join(meta['engines'])}; identical candles, split points, and execution model.",
        "- Decisions use completed candles only; the entry is filled at the OPEN of the candle after the signal.",
        "- If stop and target are both touched in one candle, the stop is assumed hit first.",
        "- Gaps through the stop fill at the worse open; gaps through the target fill at the better open.",
        "- Deriv candles carry no bid/ask. The spread is an ASSUMPTION (full spread in basis points of price), "
        f"tested at: {', '.join(str(x) for x in meta['spread_bps'])} bps. Commissions and slippage beyond the spread are not modelled.",
        f"- Splits are chronological 60/20/20 (train/validation/out-of-sample). The confluence threshold is "
        + (
            f"fixed at {meta['fixed_min_score']} for every engine."
            if meta.get("fixed_min_score") is not None
            else "chosen on train only (separately per engine; scores are not comparable across engines)."
        ),
        f"- Any segment with fewer than {MIN_RELIABLE_TRADES} trades is flagged LOW SAMPLE and must not be read as a reliable win rate.",
        "",
    ]
    for item in results:
        symbol, spread = item["symbol"], item["spread_bps"]
        lines += [f"## {symbol} — spread {spread} bps", ""]
        data = item["dataset"]
        lines.append(
            f"Data: {data['5m']['usable']} x 5m, {data['15m']['usable']} x 15m; "
            f"duplicates removed {data['5m']['duplicates_removed']}, gaps {data['5m']['gap_count']} "
            f"({data['5m']['missing_candles']} missing 5m candles); fingerprint 5m `{data['5m']['fingerprint']}` "
            f"15m `{data['15m']['fingerprint']}`."
        )
        if "error" in item:
            lines += ["", f"**Skipped: {item['error']}**", ""]
            continue
        lines.append(f"Split epochs (train/validation/OOS starts): {item['split_epochs']}")
        lines.append("")
        for name, engine in item["engines"].items():
            lines += [
                f"### {name} (min score {engine['chosen_min_score']}, "
                f"{'selected on train' if engine['threshold_selected_on_train'] else 'default — too few train trades'})",
                "",
                TABLE_HEAD,
            ]
            for segment in ("train", "validation", "out_of_sample"):
                lines.append(_row(segment, engine["segments"][segment]))
            lines.append(_row("validation+OOS", engine["holdout"]))
            lines += [
                "",
                f"Skipped decisions: {engine['skipped']}",
                "",
            ]
            if engine["regimes"]:
                lines += ["Regimes (validation+OOS, assigned from data available at signal time):", "", TABLE_HEAD]
                lines += [_row(label, s) for label, s in engine["regimes"].items()]
                lines.append("")
    lines += ["## Pooled hold-out summary (secondary; per-symbol results above take precedence)", "", TABLE_HEAD]
    for spread in meta["spread_bps"]:
        for name in meta["engines"]:
            pooled = [
                t for item in results if item["spread_bps"] == spread and "engines" in item
                for t in item["engines"][name]["holdout_trades"]
            ]
            lines.append(_row(f"{name} @ {spread}bps", trade_stats(pooled)))
    lines += ["", f"_{BACKTEST_BANNER}_", ""]
    return "\n".join(lines)
