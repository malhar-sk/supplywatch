from signals.models import MaterialSignal
from signals.scorer import disruption_score


def test_disruption_score_range():
    signals = [
        MaterialSignal(material='Lithium', source='usgs', price_delta=20),
        MaterialSignal(material='Lithium', source='sanctions', export_mentions=2),
        MaterialSignal(material='Lithium', source='comtrade', trade_hhi=5000),
    ]
    score, factors = disruption_score(signals)
    assert 0 <= score <= 100
    assert set(factors.keys()) == {'price', 'export', 'trade'}


def test_three_single_factor_records_score_like_one_merged_record():
    """Live runs pass one single-factor record per source; the backtest
    passes one merged record. Both must land on the same scale."""
    live = [
        MaterialSignal(material='Gallium', source='usgs', price_delta=14),
        MaterialSignal(material='Gallium', source='sanctions', export_mentions=3),
        MaterialSignal(material='Gallium', source='comtrade', trade_hhi=8500),
    ]
    merged = [
        MaterialSignal(material='Gallium', source='backtest', price_delta=14,
                       export_mentions=3, trade_hhi=8500),
    ]
    assert disruption_score(live) == disruption_score(merged)


def test_committed_backtest_scores_still_reproduce():
    """Every row of backtest_output/backtest_results.csv must come out with
    the same factors and score when its inputs go through the current
    scorer as one merged record, the way snapshot/backtest.py calls it."""
    import csv
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / 'backtest_output' / 'backtest_results.csv'
    rows = list(csv.DictReader(path.open()))
    assert rows
    for row in rows:
        price, export, trade = int(row['price']), int(row['export']), int(row['trade'])
        assert export % 20 == 0  # export_mentions is an integer count * 20
        signal = MaterialSignal(material=row['material'], source='backtest',
                                price_delta=price, export_mentions=export // 20,
                                trade_hhi=trade * 100)
        assert disruption_score([signal]) == (
            int(row['score']), {'price': price, 'export': export, 'trade': trade}
        ), row
