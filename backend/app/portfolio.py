import time
from uuid import uuid4

from backend.app.directional import DirectionalModel
from backend.app.domain import iso, timestamp, utcnow
from backend.app.execution import ExecutionModel, ExecutionPolicy
from backend.app.market import NY, market_for_state
from backend.app.orders import ACTIVE, create_order, transition
from backend.app.risk import RiskManager
from backend.app.strategies import STRATEGIES


def initial_state(c):
    return {
        "mode": "DRY RUN",
        "source": c.data_source,
        "cash": c.initial_capital,
        "initial_capital": c.initial_capital,
        "position": {
            "quantity": 0,
            "average_price": 0,
            "entry_fees": 0,
            "strategy": "",
            "entry_time": None,
            "reason": [],
            "entry_slippage": 0,
        },
        "orders": [],
        "fills": [],
        "trades": [],
        "equity_curve": [],
        "logs": [],
        "day": None,
        "daily_halted": False,
        "day_start_equity": c.initial_capital,
        "daily_entries": 0,
        "consecutive_losses": 0,
        "fees": 0.0,
        "realized": 0.0,
        "running": True,
        "paused": False,
        "kill_level": 0,
        "strategy": "multifactor",
        "enabled_strategies": list(STRATEGIES),
        "last_block": None,
        "signal": None,
        "heartbeat": iso(utcnow()),
        "last_tick": None,
        "market_time": None,
        "ws_status": "DISCONNECTED",
        "toss_status": "NOT_CONFIGURED",
        "quotes": {},
        "bars": [],
        "broker_account": None,
        "reconciled": False,
        "config": c.public(),
    }


def log(s, category, message, t=None):
    s["logs"].append(
        {"id": str(uuid4()), "time": t or iso(utcnow()), "category": category, "message": message}
    )
    s["logs"] = s["logs"][-250:]


class PaperPortfolio:
    def __init__(self, config, state=None, *, symbol="SOXL", observe_directional=True):
        if symbol not in ("SOXL", "TQQQ"):
            raise ValueError("UNSUPPORTED_PAPER_SYMBOL")
        if symbol != "SOXL" and (config.data_source != "demo" or state is not None or observe_directional):
            raise ValueError("NON_SOXL_OFFLINE_RESEARCH_ONLY")
        self.symbol, self.observe_directional = symbol, observe_directional
        self.c = config
        self.s = state or initial_state(config)
        self.risk = RiskManager(config)
        self.execution = ExecutionModel(config)
        self.policy = ExecutionPolicy(config)
        self.directional = DirectionalModel(config)
        self.s.setdefault("execution_mode", config.paper_execution_mode)
        self.s.setdefault("decision_history", [])
        self.s.setdefault("decision", None)
        self.s.setdefault("microstructure", {})
        if not self.s.get("directional_migrated"):
            if "directional" not in self.s["enabled_strategies"]:
                self.s["enabled_strategies"].append("directional")
            self.s["directional_migrated"] = True

    def equity(self, price):
        return self.s["cash"] + self.s["position"]["quantity"] * price

    def roll_day(self, t, price):
        day = t.astimezone(NY).date().isoformat()
        if day != self.s["day"]:
            self.s.update(
                day=day,
                day_start_equity=self.equity(price),
                daily_entries=0,
                consecutive_losses=0,
                daily_halted=False,
            )

    def cancel(self):
        for o in self.s["orders"]:
            if o["status"] in ("SUBMITTED", "OPEN", "PARTIALLY_FILLED"):
                transition(o, "CANCEL_PENDING")
                transition(o, "CANCELLED")

    def kill(self, level):
        if level == 3 and not self.c.allow_kill_liquidation:
            raise ValueError("LEVEL_3_DISABLED")
        self.s["kill_level"] = level
        self.s["paused"] = True
        if level >= 2:
            self.cancel()
        if level == 3 and self.s["position"]["quantity"]:
            px = self.s["quotes"].get(self.symbol, {}).get("price", self.s["position"]["average_price"])
            self.order(
                "SELL",
                self.s["position"]["quantity"],
                px,
                iso(utcnow()) if self.c.data_source == "toss" else self.s["market_time"] or iso(utcnow()),
                ["KILL_LEVEL_3"],
            )
        log(self.s, "RISK", f"EMERGENCY STOP LEVEL {level}")

    def order(self, side, qty, price, t, reason, key=None, limit=None, mode=None):
        mode = mode or self.s["execution_mode"]
        q = self.s["quotes"].get(self.symbol, {})
        if limit is None and mode != "MARKET":
            if self.c.data_source == "toss" and not self.s.get("microstructure", {}).get("quote_valid"):
                self.s["last_block"] = "STALE_ORDERBOOK"
                return None
            bid = q.get("bid") or price * (1 - self.c.spread_bps / 20000)
            ask = q.get("ask") or price * (1 + self.c.spread_bps / 20000)
            limit = self.policy.price(mode, side, bid, ask)
        o = create_order(self.s["orders"], side, qty, price, t, self.s["strategy"], reason, key, limit)
        o["symbol"] = self.symbol
        o.setdefault("execution_mode", mode)
        o.setdefault("decision", self.s.get("decision"))
        o.setdefault("strategy_signal", self.s.get("signal"))
        o.setdefault("root_id", o["id"])
        o.setdefault("signal_created", t)
        o.setdefault("refresh_count", 0)
        log(self.s, "ORDER", f"{side} {qty} {self.symbol} · PAPER SUBMITTED", t)
        return o

    def execute_pending(self, bar, bid=None, ask=None):
        """Signal at close t is eligible only at the open of a later bar."""
        if bar.symbol != self.symbol:
            raise ValueError("PAPER_BAR_SYMBOL_MISMATCH")
        for o in list(self.s["orders"]):
            if o["status"] not in ("SUBMITTED", "OPEN", "PARTIALLY_FILLED") or o["created"] >= bar.time:
                continue
            if (
                timestamp(bar.time) - timestamp(o.get("signal_created", o["created"]))
            ).total_seconds() > self.c.max_order_age_seconds:
                transition(o, "CANCEL_PENDING")
                transition(o, "CANCELLED")
                log(self.s, "ORDER", "PAPER ORDER EXPIRED · remaining quantity cancelled", bar.time)
                continue
            if o["side"] == "BUY" and (self.s["kill_level"] or self.s["paused"]):
                transition(o, "CANCEL_PENDING")
                transition(o, "CANCELLED")
                continue
            # An overnight gap cannot execute a prior DAY order.
            if timestamp(o["created"]).astimezone(NY).date() != timestamp(bar.time).astimezone(NY).date():
                transition(o, "CANCEL_PENDING")
                transition(o, "CANCELLED")
                continue
            remain = o["quantity"] - o["filled"]
            if o["side"] == "SELL":
                remain = min(remain, self.s["position"]["quantity"])
            if o["side"] == "BUY":
                eq = self.equity(bar.open)
                risk_price = max(bar.open, o.get("limit_price") or 0)
                remain = min(
                    remain,
                    self.risk.quantity(
                        eq, self.s["cash"], risk_price, self.s["position"]["quantity"] * risk_price
                    ),
                )
                if self.s.get("daily_halted") or eq <= self.s["day_start_equity"] * (
                    1 - self.c.max_daily_loss
                ):
                    remain = 0
            if remain <= 0:
                transition(o, "CANCEL_PENDING")
                transition(o, "CANCELLED")
                continue
            def preview(quantity):
                return (
                    self.execution.passive_fill(o["side"], quantity, bar, o["limit_price"], bid, ask)
                    if o.get("execution_mode") == "LIMIT_PASSIVE"
                    else self.execution.fill(
                        o["side"], quantity, bar.open, bar.volume, bid, ask, o["limit_price"]
                    )
                )

            fill = preview(remain)
            if not fill:
                continue
            if o["side"] == "BUY":
                # Quote spreads can exceed the sizing assumption. Recompute at
                # the actual price, then reserve the immediate mark-to-market
                # cost too. Each iteration strictly decreases the quantity.
                held = self.s["position"]["quantity"]
                allowed = self.risk.quantity(eq, self.s["cash"], fill.price, held * fill.price)
                if fill.quantity > allowed:
                    fill = preview(allowed)
                while fill:
                    after_equity = min(eq, eq + fill.quantity * (bar.open - fill.price) - fill.fees)
                    allowed = self.risk.quantity(
                        after_equity, self.s["cash"], fill.price, held * fill.price
                    )
                    if fill.quantity <= allowed:
                        break
                    fill = preview(allowed)
                if not fill or fill.quantity * fill.price + fill.fees > self.s["cash"]:
                    transition(o, "CANCEL_PENDING")
                    transition(o, "CANCELLED")
                    log(self.s, "ORDER", "PAPER BUY BUDGET EXCEEDED · remaining quantity cancelled", bar.time)
                    continue
            self.apply_fill(o, fill, bar.time)

    def apply_fill(self, o, f, t):
        s = self.s
        p = s["position"]
        q = f.quantity
        old = o["filled"]
        first_entry_fill = old == 0 and not any(
            x["id"] != o["id"] and x.get("root_id", x["id"]) == o.get("root_id", o["id"]) and x["filled"] > 0
            for x in s["orders"]
        )
        o["filled"] += q
        o["average_fill"] = (o["average_fill"] * old + f.price * q) / o["filled"]
        o["fees"] += f.fees
        o["slippage"] += f.slippage
        transition(o, "FILLED" if o["filled"] == o["quantity"] else "PARTIALLY_FILLED")
        s["fees"] += f.fees
        s["fills"].append(
            {
                "id": f"{o['id']}:{o['filled']}",
                "order_id": o["id"],
                "time": t,
                "side": o["side"],
                "symbol": self.symbol,
                "quantity": q,
                "price": f.price,
                "fees": f.fees,
                "slippage": f.slippage,
                "spread_cost": f.spread_cost,
                "reason": o["reason"],
                "strategy": o["strategy"],
                "decision": o.get("decision"),
                "execution_mode": o.get("execution_mode", "MARKET"),
                "fill_delay_ms": (
                    timestamp(t) - timestamp(o.get("signal_created", o["created"]))
                ).total_seconds()
                * 1000,
                "shortfall_bps": (f.price / o["requested_price"] - 1)
                * 10000
                * (1 if o["side"] == "BUY" else -1),
            }
        )
        if o["side"] == "BUY":
            if first_entry_fill:
                s["daily_entries"] += 1
            if p["quantity"] == 0:
                p.update(entry_time=t, strategy=o["strategy"], reason=o["reason"])
                p["peak_close"] = f.price
                p["entry_signal"] = o.get("strategy_signal") or o.get("decision") or self.s.get("signal")
            p["average_price"] = (p["average_price"] * p["quantity"] + f.price * q) / (p["quantity"] + q)
            p["quantity"] += q
            p["entry_fees"] += f.fees
            p["entry_slippage"] += f.slippage
            s["cash"] -= q * f.price + f.fees
        else:
            fraction = q / p["quantity"]
            entryfees = p["entry_fees"] * fraction
            gross = (f.price - p["average_price"]) * q
            net = gross - entryfees - f.fees
            trade = {
                "id": f"{o['id']}:{o['filled']}",
                "symbol": self.symbol,
                "strategy": p["strategy"],
                "quantity": q,
                "entry_time": p["entry_time"],
                "exit_time": t,
                "entry": p["average_price"],
                "exit": f.price,
                "gross_pnl": gross,
                "fees": entryfees + f.fees,
                "net_pnl": net,
                "slippage": f.slippage + p["entry_slippage"] * fraction,
                "return_pct": net / (p["average_price"] * q) * 100,
                "holding_minutes": (timestamp(t) - timestamp(p["entry_time"])).total_seconds() / 60,
                "entry_reason": p["reason"],
                "exit_reason": o["reason"],
                "market_regime": (p.get("entry_signal") or {}).get("regime")
                or (p.get("entry_signal") or {}).get("indicators", {}).get("regime"),
                "signal_features": (p.get("entry_signal") or {}).get("context")
                or (p.get("entry_signal") or {}).get("indicators", {}),
                "cumulative_pnl": s["realized"] + net,
            }
            s["trades"].append(trade)
            s["realized"] += net
            s["cash"] += q * f.price - f.fees
            p["quantity"] -= q
            p["entry_fees"] -= entryfees
            p["entry_slippage"] *= 1 - fraction
            if p["quantity"] == 0:
                # Count losing round trips, not each partial execution.
                exits = [x for x in s["trades"] if x["entry_time"] == p["entry_time"]]
                s["consecutive_losses"] = (
                    s["consecutive_losses"] + 1 if sum(x["net_pnl"] for x in exits) < 0 else 0
                )
                p.update(average_price=0, entry_fees=0, entry_slippage=0, entry_time=None)
        log(s, "TRADE", f"{o['side']} {q} {self.symbol} @ ${f.price:.4f} · fee ${f.fees:.4f}", t)

    def on_bar(
        self, bar, history, connected=True, decision_time=None, strategy_impl=None, signal_override=None,
        *, research_exit=None
    ):
        if research_exit is not None and (
            self.c.data_source != "demo" or self.observe_directional or decision_time is not None
        ):
            raise ValueError("CUSTOM_EXIT_OFFLINE_RESEARCH_ONLY")
        if bar.symbol != self.symbol:
            raise ValueError("PAPER_BAR_SYMBOL_MISMATCH")
        if not self.observe_directional and self.s["strategy"] == "directional":
            raise ValueError("DIRECTIONAL_OBSERVER_REQUIRED")
        s = self.s
        now = decision_time or timestamp(bar.time)
        self.roll_day(timestamp(bar.time), bar.open)
        if connected and (self.c.data_source == "demo" or decision_time is None):
            self.execute_pending(bar)
        price = bar.close
        if self.equity(price) <= s["day_start_equity"] * (1 - self.c.max_daily_loss):
            s["daily_halted"] = True
        p = s["position"]
        s["market_time"] = bar.time
        decision = (self.directional.evaluate(history, s.get("microstructure"), p["quantity"] > 0)
                    if self.observe_directional else {
                        "timestamp": bar.time, "signal": "WAIT", "buy_score": None, "blocked": None,
                        "regime": "RESEARCH", "reasons": ["별도 관찰 모델 미사용 · 실제 전략 신호는 별도 기록"],
                        "latency": {},
                    })
        s["decision"] = decision
        signal = signal_override or (
            self.directional.signal(decision)
            if s["strategy"] == "directional"
            else (strategy_impl or STRATEGIES[s["strategy"]]).generate_signal(history, p["quantity"] > 0)
        )
        s["signal"] = signal.dict()
        if p["quantity"]:
            p["peak_close"] = max(p.get("peak_close", p["average_price"]), price)
        trailing_hit = bool(
            p["quantity"]
            and self.c.paper_exit_policy == "trailing"
            and p["peak_close"] >= p["average_price"] * (1 + self.c.paper_trailing_activation_pct)
            and price <= p["peak_close"] * (1 - self.c.paper_trailing_pct)
        )
        custom_reason = research_exit.evaluate(p, price, self.c) if research_exit is not None else None
        price_exit = (
            bool(custom_reason) if research_exit is not None else
            price <= p["average_price"] * (1 - self.c.stop_loss_pct)
            or (self.c.paper_exit_policy == "fixed"
                and price >= p["average_price"] * (1 + self.c.take_profit_pct))
            or trailing_hit
        )
        # A partially filled passive entry must not prevent a protective exit.
        protective = p["quantity"] and (
            price_exit
            or market_for_state(s, now)["minutes_left"] <= 5
            or s["daily_halted"]
        )
        custom_armed = research_exit is not None and p.get("research_exit", {}).get("armed", False)
        if (protective or custom_armed) and connected and not s["kill_level"]:
            for o in s["orders"]:
                cancel_for_custom = research_exit is not None and o["side"] == "BUY"
                if (cancel_for_custom or (protective and o.get("execution_mode") == "LIMIT_PASSIVE")) and o["status"] in {
                    "SUBMITTED",
                    "OPEN",
                    "PARTIALLY_FILLED",
                }:
                    transition(o, "CANCEL_PENDING")
                    transition(o, "CANCELLED")
        pending = any(o["status"] in ACTIVE for o in s["orders"])
        if s["running"]:
            if p["quantity"] and not pending:
                reasons = []
                if custom_reason:
                    reasons = [custom_reason]
                elif research_exit is None and price <= p["average_price"] * (1 - self.c.stop_loss_pct):
                    reasons = ["STOP_LOSS_ON_CLOSE"]
                elif research_exit is None and trailing_hit:
                    reasons = ["TRAILING_STOP_ON_CLOSE"]
                elif research_exit is None and self.c.paper_exit_policy == "fixed" and price >= p["average_price"] * (
                    1 + self.c.take_profit_pct
                ):
                    reasons = ["TAKE_PROFIT_ON_CLOSE"]
                elif market_for_state(s, now)["minutes_left"] <= 5:
                    reasons = ["SESSION_END_EXIT"]
                elif self.equity(price) <= s["day_start_equity"] * (1 - self.c.max_daily_loss):
                    reasons = ["MAX_DAILY_LOSS_EXIT"]
                elif signal.signal == "SELL":
                    reasons = signal.reason
                # L1/L2 block new orders, including automatic exits. Existing holdings remain.
                if reasons and not s["kill_level"] and connected:
                    # Protective exits never wait as passive makers.
                    self.order(
                        "SELL",
                        p["quantity"],
                        price,
                        iso(now),
                        reasons,
                        mode="MARKET" if reasons != signal.reason else None,
                    )
            elif signal.signal == "BUY" and s["strategy"] in s["enabled_strategies"]:
                risk_start = time.perf_counter()
                qty = self.risk.quantity(self.equity(price), s["cash"], price, p["quantity"] * price)
                blocked = self.risk.check(s, price, now, s["last_tick"], connected, qty, pending)
                if not blocked and self.c.paper_reentry_cooldown_minutes:
                    last_exit = next((f for f in reversed(s["fills"]) if f["side"] == "SELL"), None)
                    if (
                        last_exit
                        and (now - timestamp(last_exit["time"])).total_seconds()
                        < self.c.paper_reentry_cooldown_minutes * 60
                    ):
                        blocked = "REENTRY_COOLDOWN"
                decision["latency"]["risk_ms"] = (time.perf_counter() - risk_start) * 1000
                decision["blocked"] = blocked if s["strategy"] == "directional" else None
                s["last_block"] = blocked
                if blocked:
                    log(s, "RISK", "ORDER BLOCKED · " + blocked, bar.time)
                elif p["quantity"] == 0:
                    self.order("BUY", qty, price, iso(now), signal.reason)
        s["decision_history"].append(
            {k: decision[k] for k in ("timestamp", "signal", "buy_score", "blocked", "regime", "reasons")}
        )
        s["decision_history"] = s["decision_history"][-60:]
        s["equity_curve"].append({"time": bar.time, "equity": self.equity(price), "price": price})

    def refresh_passive(self, now, bid, ask):
        """Paper cancellation is synchronous and final; never used for live writes."""
        if self.s["paused"] or self.s["kill_level"] or not self.s["running"]:
            return
        for o in list(self.s["orders"]):
            if o.get("execution_mode") != "LIMIT_PASSIVE" or o["status"] not in {
                "SUBMITTED",
                "OPEN",
                "PARTIALLY_FILLED",
            }:
                continue
            if (
                now - timestamp(o.get("signal_created", o["created"]))
            ).total_seconds() >= self.c.max_order_age_seconds:
                transition(o, "CANCEL_PENDING")
                transition(o, "CANCELLED")
                continue
            target = self.policy.price("LIMIT_PASSIVE", o["side"], bid, ask)
            if not self.policy.refresh_due(o, target, now):
                continue
            remaining = o["quantity"] - o["filled"]
            signal = self.s.get("signal") or {}
            if signal.get("signal") != o["side"]:
                continue
            if o["side"] == "BUY":
                remaining = min(
                    remaining,
                    self.risk.quantity(
                        self.equity(ask), self.s["cash"], ask, self.s["position"]["quantity"] * ask
                    ),
                )
                replacement_state = {**self.s, "orders": [x for x in self.s["orders"] if x["id"] != o["id"]]}
                if self.risk.check(replacement_state, ask, now, self.s["last_tick"], True, remaining, False):
                    continue
            else:
                remaining = min(remaining, self.s["position"]["quantity"])
            if remaining <= 0:
                continue
            transition(o, "CANCEL_PENDING")
            transition(o, "CANCELLED")
            replacement = self.order(
                o["side"],
                remaining,
                o["requested_price"],
                iso(now),
                o["reason"],
                limit=target,
                mode="LIMIT_PASSIVE",
            )
            replacement.update(
                root_id=o["root_id"],
                signal_created=o["signal_created"],
                refresh_count=o["refresh_count"] + 1,
                replaces=o["id"],
                decision=o.get("decision"),
            )
