"""Offline SOXL adaptation of Joyanggi's fixed public default price rules.

Independent implementation; no broker access or changes to the live/paper engine.
Daily indicators include only the current completed minute prefix. DAY orders
expire overnight; open positions do not. This is not the author's full live bot.
"""
from datetime import datetime, timezone
from math import floor

from backend.app.domain import timestamp
from backend.app.execution import ExecutionModel
from backend.app.market import NY

COMMIT = "a8218e6e48922fcd1da3fb4c2581a40edcd18692"
PARAMETERS = dict(fast=20, slow=50, momentum=5, rsi_min=45, rsi_max=72,
                  stop_pct=8, take_profit_pct=18, partial_pct=10,
                  partial_sell_pct=40, trailing_pct=10, exit_rsi=78,
                  atr_max_pct=12, atr_soft_max_pct=20, min_adx=0,
                  day_drop_pct=4.5, day_panic_pct=8, daily_loss_pct=4.5,
                  cash_buffer_usd=20, additional_buys=False)


def yahoo_daily(raw):
    r = raw["chart"]["result"][0]
    if r["meta"]["symbol"] != "SOXL":
        raise ValueError("SOXL_DAILY_REQUIRED")
    q = r["indicators"]["quote"][0]
    rows = []
    for i, t in enumerate(r["timestamp"]):
        row = {k: q[k][i] for k in ("open", "high", "low", "close")}
        if not all(v is not None and v > 0 for v in row.values()):
            raise ValueError("INVALID_DAILY_PRICE")
        row["date"] = datetime.fromtimestamp(t, timezone.utc).astimezone(NY).date().isoformat()
        rows.append(row)
    if len({r["date"] for r in rows}) != len(rows):
        raise ValueError("DUPLICATE_DAILY")
    return sorted(rows, key=lambda x: x["date"])


def indicators(candles):
    # Match the reference's requested 260 daily candles, using all available if fewer.
    xs = candles[-260:]
    closes = [x["close"] for x in xs]
    if len(xs) < 50:
        raise ValueError("DAILY_WARMUP_REQUIRED")
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gain = sum(max(v, 0) for v in changes[:14]) / 14
    loss = sum(max(-v, 0) for v in changes[:14]) / 14
    for v in changes[14:]:
        gain = (gain * 13 + max(v, 0)) / 14
        loss = (loss * 13 + max(-v, 0)) / 14
    tr = [max(b["high"] - b["low"], abs(b["high"] - a["close"]),
              abs(b["low"] - a["close"])) for a, b in zip(xs, xs[1:])]
    atr = sum(tr[:14]) / 14
    for v in tr[14:]:
        atr = (atr * 13 + v) / 14
    return dict(fast=sum(closes[-20:]) / 20, slow=sum(closes[-50:]) / 50,
                rsi=100 if loss == 0 else 100 - 100 / (1 + gain / loss),
                atr_pct=atr / closes[-1] * 100,
                momentum_pct=(closes[-1] / closes[-6] - 1) * 100)


def entry_signal(m, last, day_open):
    ok = (last > m["fast"] > m["slow"] and 45 <= m["rsi"] <= 72
          and m["momentum_pct"] > 0 and m["atr_pct"] <= 20
          and (last / day_open - 1) * 100 > -4.5)
    return ok, 0.5 if m["atr_pct"] > 12 else 1.0


def exit_signal(last, average, peak, day_open, m, partial_taken):
    checks = [(last <= average * .92, "stop_8pct"),
              (last >= average * 1.18, "take_profit_18pct"),
              (last <= peak * .90, "trailing_10pct"),
              (last < m["fast"], "below_sma20"),
              (m["rsi"] >= 78, "rsi_78"),
              ((last / day_open - 1) * 100 <= -8, "intraday_panic_8pct")]
    reasons = [reason for hit, reason in checks if hit]
    if reasons:
        return "SELL", "+".join(reasons)
    if not partial_taken and last >= average * 1.10:
        return "PARTIAL_SELL", "partial_10pct"
    return "HOLD", ""


def replay(days, warmup, config, *, cap=.20, risk_match=False, hold=False):
    if config.data_source != "demo" or not config.dry_run:
        raise ValueError("OFFLINE_ONLY")
    if len(warmup) < 50 or any(x["date"] >= days[0][0] for x in warmup):
        raise ValueError("INVALID_WARMUP_BOUNDARY")
    history = [dict(x) for x in warmup]
    model = ExecutionModel(config)
    cash, quantity, average, entry_fees = config.initial_capital, 0, 0., 0.
    peak, partial_taken, pending = 0., False, None
    fills, curve, overnight = [], [], 0
    realized, fees, partial_blocked, risk_blocked = 0., 0., 0, 0
    max_exposure = 0.
    for day_index, (day, bars) in enumerate(days):
        if quantity:
            overnight += 1
        pending = None  # DAY order expiration, identical for baseline and this replay.
        day_realized = 0.
        daily = dict(date=day, open=bars[0].open, high=bars[0].open,
                     low=bars[0].open, close=bars[0].open)
        for minute_index, bar in enumerate(bars):
            if hold and day_index == 0 and minute_index == 0:
                pending = dict(side="BUY", quantity=floor(cash * cap / bar.open),
                               reason="hold_at_first_open", decision_at=None)
            if pending:
                side, qty = pending["side"], pending["quantity"]
                if side == "BUY":
                    unit = model.fill("BUY", 1, bar.open, bar.volume)
                    if unit:
                        equity = cash + quantity * bar.open
                        buffer = 0 if hold else 20
                        qty = min(qty, floor(max(0, cash - buffer) / (unit.price + unit.fees)),
                                  floor(equity * cap / unit.price))
                        if risk_match:
                            qty = min(qty, floor(equity * config.max_risk_per_trade / (unit.price * .08)))
                else:
                    qty = min(qty, quantity)
                f = model.fill(side, qty, bar.open, bar.volume)
                if f:
                    q = f.quantity
                    if side == "BUY":
                        cash -= q * f.price + f.fees
                        average, quantity, entry_fees = f.price, q, f.fees
                        peak, partial_taken = f.price, False
                    else:
                        allocated = entry_fees * q / quantity
                        pnl = q * (f.price - average) - allocated - f.fees
                        realized += pnl
                        day_realized += pnl
                        cash += q * f.price - f.fees
                        quantity -= q
                        entry_fees -= allocated
                        if pending["reason"] == "partial_10pct":
                            partial_taken = True
                        if not quantity:
                            average, peak, entry_fees = 0., 0., 0.
                    fees += f.fees
                    fills.append(dict(time=bar.time, side=side, quantity=q, price=f.price,
                                      fees=f.fees, reason=pending["reason"],
                                      decision_at=pending["decision_at"]))
                pending = None
            daily.update(high=max(daily["high"], bar.high), low=min(daily["low"], bar.low), close=bar.close)
            equity = cash + quantity * bar.close
            curve.append(dict(time=bar.time, equity=equity, price=bar.close))
            max_exposure = max(max_exposure, quantity * bar.close / equity)
            assert cash >= -1e-8 and quantity >= 0
            if hold:
                continue
            m = indicators(history + [daily])
            open_pnl = quantity * (bar.close - average) - entry_fees
            risk_guard = open_pnl + day_realized <= -max(config.initial_capital * .045, min(5, config.initial_capital * .1))
            if quantity:
                peak = max(peak, bar.close)
                action, reason = exit_signal(bar.close, average, peak, daily["open"], m, partial_taken)
                if risk_guard:
                    action, reason = "SELL", "daily_risk_guard"
                q = quantity if action == "SELL" else floor(quantity * .4)
                if action == "PARTIAL_SELL" and not q:
                    partial_blocked += 1
                if action in ("SELL", "PARTIAL_SELL") and q:
                    pending = dict(side="SELL", quantity=q, reason=reason, decision_at=bar.time)
            elif not risk_guard:
                buy, multiplier = entry_signal(m, bar.close, daily["open"])
                if buy:
                    # Reference reduces the available target budget BEFORE applying
                    # the position cap. Single target receives all redistributed cash.
                    q = floor(min(max(0, cash - 20) * multiplier, equity * cap) / bar.close)
                    if risk_match:
                        risk_q = floor(equity * config.max_risk_per_trade / (bar.close * .08))
                        if q and not risk_q:
                            risk_blocked += 1
                        q = min(q, risk_q)
                    if q:
                        pending = dict(side="BUY", quantity=q, reason="daily_trend_entry", decision_at=bar.time)
        history.append(dict(daily))
    final = curve[-1]["equity"]
    top, dd = config.initial_capital, 0.
    for point in curve:
        top = max(top, point["equity"])
        dd = min(dd, (point["equity"] / top - 1) * 100)
    unrealized = quantity * (curve[-1]["price"] - average) - entry_fees
    assert abs(final - config.initial_capital - realized - unrealized) < 1e-7
    return dict(net_pnl=final - config.initial_capital,
                return_pct=(final / config.initial_capital - 1) * 100,
                max_drawdown_pct=dd, fees=fees, buy_count=sum(f["side"] == "BUY" for f in fills),
                sell_count=sum(f["side"] == "SELL" for f in fills), fill_count=len(fills),
                open_quantity=quantity, realized_pnl=realized, unrealized_pnl=unrealized,
                overnight_sessions=overnight, max_exposure_pct=max_exposure * 100,
                partial_blocked_minutes=partial_blocked, risk_blocked_minutes=risk_blocked,
                curve=curve, fills=fills)
