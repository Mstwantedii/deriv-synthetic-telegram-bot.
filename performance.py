from collections.abc import Iterable


def summarize_r(values: Iterable[float]) -> dict[str, float | int | None]:
    trades = list(values)
    wins = sum(value > 0 for value in trades)
    losses = sum(value < 0 for value in trades)
    breakeven = sum(value == 0 for value in trades)
    net_r = sum(trades)
    gross_profit = sum(value for value in trades if value > 0)
    gross_loss = abs(sum(value for value in trades if value < 0))
    equity = peak = max_drawdown = 0.0
    for value in trades:
        equity += value
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
    decisive = wins + losses
    streak = max_streak = 0
    for value in trades:
        streak = streak + 1 if value < 0 else 0
        max_streak = max(max_streak, streak)
    return {
        "trades": len(trades),
        "wins": wins,
        "losses": losses,
        "breakeven": breakeven,
        "win_rate": wins / decisive * 100 if decisive else None,
        "net_r": net_r,
        "expectancy_r": net_r / len(trades) if trades else None,
        "profit_factor": gross_profit / gross_loss if gross_loss else None,
        "max_drawdown_r": max_drawdown,
        "max_consecutive_losses": max_streak,
        "avg_win_r": gross_profit / wins if wins else None,
        "avg_loss_r": -gross_loss / losses if losses else None,
    }
