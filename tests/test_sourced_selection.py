from scripts.compare_sourced import rejection


def result(**changes):
    return dict(dict(trade_count=30, net_pnl=4., profit_factor=1.3,
                     max_drawdown_pct=-3., pnl_without_best_day=1.,
                     overnight_incidents=[], open_quantity=0), **changes)


def test_selection_rejects_one_lucky_day_and_cost_sensitive_returns():
    assert rejection(result(), result()) == []
    assert "최고 수익일 제외 시 손실" in rejection(result(pnl_without_best_day=-.01), result())
    assert "비용 악화 시 손익 0 이하" in rejection(result(), result(net_pnl=-.01))


def test_selection_requires_enough_trades_and_closed_intraday_positions():
    assert "완료 거래 20회 미만" in rejection(result(trade_count=19), result())
    assert "당일 청산 미완료" in rejection(result(open_quantity=1), result())
    assert "당일 청산 미완료" in rejection(result(overnight_incidents=["2026-08-25"]), result())
