"""Observed depth and explicitly ESTIMATED aggressor flow. No invented depth.

Quote rule uses only a preceding, fresh quote; equal-mid/absent quotes fall back
to tick rule. Equal ticks carry the last direction. No direction => UNKNOWN.
Toss provides no trade id: exact duplicate frames are conservatively suppressed.
"""

import math
from collections import deque

from backend.app.domain import iso, timestamp
from backend.app.market import NY


def imbalance(bid, ask):
    return (bid - ask) / (bid + ask) if bid + ask > 0 else None


class Microstructure:
    def __init__(self, config):
        self.c = config
        self.book = None
        self.prints = deque(maxlen=10000)
        self.previous = None
        self.direction = None
        self.day = None
        self.seen = deque(maxlen=2000)
        self.seen_set = set()
        self.last_trade = None

    def reset(self):
        self.__init__(self.c)

    def on_quote(self, data, received):
        raw = data.get("timestamp")
        if not raw:
            self.book = None
            return False
        t = timestamp(raw)
        age = (received - t).total_seconds()
        if age < -1 or age > self.c.stale_seconds:
            return False
        if self.book and t < timestamp(self.book["time"]):
            return False
        sides = {}
        for name in ("bids", "asks"):
            levels = [(float(x["price"]), float(x["volume"])) for x in data.get(name, [])]
            if not levels or any(not math.isfinite(p + v) or p <= 0 or v < 0 for p, v in levels):
                return False
            grouped = {}
            for p, v in levels:
                # Zero-size levels are not executable liquidity. They may be
                # deletion/place-holder entries in an otherwise valid book.
                if v > 0:
                    grouped[p] = grouped.get(p, 0) + v
            if not grouped:
                self.book = None
                return False
            sides[name] = sorted(grouped.items(), reverse=name == "bids")
        bid, ask = sides["bids"][0][0], sides["asks"][0][0]
        if bid >= ask:
            self.book = None
            return False
        self.book = {**sides, "bid": bid, "ask": ask, "time": iso(t), "latency_ms": max(0, age * 1000)}
        return True

    def on_trade(self, price, volume, t):
        if not math.isfinite(price + volume) or price <= 0 or volume < 0:
            return False
        if self.last_trade and t < self.last_trade:
            return False
        day = t.astimezone(NY).date()
        if day != self.day:
            self.prints.clear()
            self.previous = self.direction = None
            self.seen.clear()
            self.seen_set.clear()
            self.day = day
        key = (iso(t), price, volume)
        if key in self.seen_set:
            return False
        if len(self.seen) == self.seen.maxlen:
            self.seen_set.discard(self.seen[0])
        self.seen.append(key)
        self.seen_set.add(key)
        side, method = None, "UNKNOWN"
        b = self.book
        if b and 0 <= (t - timestamp(b["time"])).total_seconds() <= self.c.micro_quote_age_seconds:
            mid = (b["bid"] + b["ask"]) / 2
            if price != mid:
                side, method = ("BUY" if price > mid else "SELL"), "QUOTE_RULE_ESTIMATE"
        if side is None and self.previous is not None:
            side = "BUY" if price > self.previous else "SELL" if price < self.previous else self.direction
            if side:
                method = "TICK_RULE_ESTIMATE"
        self.prints.append({"time": iso(t), "price": price, "volume": volume, "side": side, "method": method})
        self.previous, self.direction, self.last_trade = price, side, t
        return True

    def snapshot(self, now):
        b = self.book
        age = (now - timestamp(b["time"])).total_seconds() if b else None
        valid = age is not None and 0 <= age <= self.c.micro_quote_age_seconds
        out = {
            "quote_valid": valid,
            "quote_age_ms": age * 1000 if age is not None else None,
            "bid": None,
            "ask": None,
            "mid": None,
            "spread": None,
            "spread_bps": None,
            "bid_size": None,
            "ask_size": None,
            "book_imbalance": None,
            "depth": {},
            "levels": {"bids": [], "asks": []},
            "data_latency_ms": b["latency_ms"] if b else None,
        }
        if valid:
            mid = (b["bid"] + b["ask"]) / 2
            out.update(
                bid=b["bid"],
                ask=b["ask"],
                mid=mid,
                spread=b["ask"] - b["bid"],
                spread_bps=(b["ask"] - b["bid"]) / mid * 10000,
                bid_size=b["bids"][0][1],
                ask_size=b["asks"][0][1],
                book_imbalance=imbalance(b["bids"][0][1], b["asks"][0][1]),
                levels={s: b[s][:5] for s in ("bids", "asks")},
            )
            for n in (1, 3, 5):
                complete = min(len(b["bids"]), len(b["asks"])) >= n
                bv = sum(v for _, v in b["bids"][:n]) if complete else None
                av = sum(v for _, v in b["asks"][:n]) if complete else None
                out["depth"][str(n)] = {
                    "available": complete,
                    "bid": bv,
                    "ask": av,
                    "imbalance": imbalance(bv, av) if complete else None,
                }
        rows = [
            x
            for x in self.prints
            if 0 <= (now - timestamp(x["time"])).total_seconds() <= self.c.micro_flow_window_seconds
        ]
        buy = sum(x["volume"] for x in rows if x["side"] == "BUY")
        sell = sum(x["volume"] for x in rows if x["side"] == "SELL")
        unknown = sum(x["volume"] for x in rows if x["side"] is None)
        classified = buy + sell
        out.update(
            estimated_cvd=buy - sell if classified else None,
            estimated_buy_volume=buy,
            estimated_sell_volume=sell,
            unknown_volume=unknown,
            estimated_flow_ratio=(buy - sell) / classified if classified else None,
            flow_coverage=classified / (classified + unknown) if classified + unknown else None,
            flow_window_seconds=self.c.micro_flow_window_seconds,
            recent_trades=rows[-10:],
            flow_is_estimated=True,
            flow_note="체결 방향은 호가·틱 규칙 추정치 · 동일 프레임 중복 제거 · 재연결 시 초기화",
        )
        return out
