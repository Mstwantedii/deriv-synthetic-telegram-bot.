from strategy import Candle, analyze


def candle(close: float, high: float = None, low: float = None, epoch: int = 0) -> Candle:
    high = high if high is not None else close
    low = low if low is not None else close
    return Candle(epoch, close, high, low, close)


def test_analyze_acceptance_shape() -> None:
    candles_15 = [Candle(i * 900, 100 + i, 101 + i, 99 + i, 100 + i) for i in range(220)]
    candles_5 = [Candle(i * 300, 100 + i / 10, 101 + i / 10, 99 + i / 10, 100 + i / 10) for i in range(220)]
    candles_1 = [Candle(i * 60, 100 + i / 100, 101 + i / 100, 99 + i / 100, 100 + i / 100) for i in range(220)]

    assert analyze("R_100", candles_15, candles_5, candles_1) is None
