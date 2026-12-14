"""Independent, offline adaptations of attributed public trading rules.

No broker dependency. No leverage beyond the ETF itself, no shorting. Source
rules and our common capital/risk overlays are recorded separately by the CLI.
"""
from collections import Counter,defaultdict
from datetime import datetime,timedelta,timezone
from math import floor
from statistics import mean

from backend.app.domain import Bar,iso,timestamp
from backend.app.execution import ExecutionModel
from backend.app.market import NY,calendar

STRATEGIES={
    "noise_area":dict(label="해외 · 시간대별 노이즈 돌파",origin="Zarattini·Aziz·Barbon",
        url="https://concretumgroup.com/backtesting-7-years-of-free-data-beat-the-market-an-effective-intraday-momentum-strategy-for-the-sp500-etf-spy/"),
    "opening_bias":dict(label="해외 · 첫 5분 방향",origin="Zarattini·Aziz",
        url="https://concretumgroup.com/wp-content/uploads/2026/02/Can-Day-Trading-Really-Be-Profitable.pdf"),
    "k_breakout":dict(label="국내 · 전일 변동폭 돌파",origin="조코딩 / Larry Williams 응용",
        url="https://gist.github.com/youtube-jocoding/c78c266be801a34a3891901b50d293ba#file-usastockautotrade-py"),
    "noise_filtered":dict(label="국내 · 노이즈 낮을 때만 돌파",origin="systrader79",
        url="https://stock79.tistory.com/entry/실전-투자-전략-52-Noise-ratio를-이용한-변동성-돌파-전략-개선"),
}
RULES=dict(noise_days=14,noise_multiplier=1,normal_decision_minutes=30,
           volatility_k=.5,daily_noise_days=30,daily_noise_max=.55,opening_target_r=10,
           position_cap=.20,risk_per_trade=.005,daily_loss_limit=.02,
           min_initial_stop_pct=.003,noise_max_entries=2,other_max_entries=1,
           noise_reentry_wait_minutes=30,long_only=True)


def read_intraday(raw,symbol,interval):
    if not isinstance(interval,int) or interval<=0: raise ValueError("INVALID_INTERVAL")
    r=raw["chart"]["result"][0]
    assert r["meta"]["symbol"]==symbol
    q=r["indicators"]["quote"][0]
    xs=[]
    for i,t in enumerate(r["timestamp"]):
        start=datetime.fromtimestamp(t,timezone.utc)
        day=start.astimezone(NY).date().isoformat()
        cal=calendar()
        if not cal.is_session(day): continue
        opening,closing=cal.session_open(day).to_pydatetime(),cal.session_close(day).to_pydatetime()
        if not opening <= start < closing: continue
        values=[q[k][i] for k in ("open","high","low","close","volume")]
        if any(v is None for v in values):
            continue  # sessions() rejects the whole incomplete day, recorded by CLI.
        b=Bar(symbol,iso(min(start+timedelta(minutes=interval),closing)),*map(float,values),f"yahoo_{interval}m")
        b.validate()
        xs.append(b)
    return xs


def read_daily(raw):
    r=raw["chart"]["result"][0]
    q=r["indicators"]["quote"][0]
    out=[]
    for i,t in enumerate(r["timestamp"]):
        vals={k:q[k][i] for k in ("open","high","low","close")}
        if any(v is None for v in vals.values()): continue
        out.append(dict(date=datetime.fromtimestamp(t,timezone.utc).astimezone(NY).date().isoformat(),**vals))
    dividends={datetime.fromtimestamp(v["date"],timezone.utc).astimezone(NY).date().isoformat():v["amount"]
               for v in r.get("events",{}).get("dividends",{}).values()}
    return out,dividends


def sessions(bars,interval):
    if not isinstance(interval,int) or interval<=0: raise ValueError("INVALID_INTERVAL")
    if not bars: return [],[]
    grouped=defaultdict(list)
    for b in bars:
        b.validate()
        grouped[timestamp(b.time).astimezone(NY).date().isoformat()].append(b)
    valid,excluded=[],[]
    cal=calendar()
    dates=[str(x.date()) for x in cal.sessions_in_range(min(grouped),max(grouped))]
    for day in dates:
        start,end=cal.session_open(day).to_pydatetime(),cal.session_close(day).to_pydatetime()
        expected=[]
        t=start
        while t<end:
            t=min(t+timedelta(minutes=interval),end)
            expected.append(iso(t))
        xs=sorted(grouped.get(day,[]),key=lambda b:b.time)
        if [iso(timestamp(b.time)) for b in xs]!=expected:
            excluded.append(day)
        else: valid.append((day,xs))
    return valid,excluded


def prepare(days,daily,dividends,interval,*,seed=None,splits=None):
    # Completed-session same-time moves only. Seed is exclusively pre-evaluation.
    archive=list(seed or [])
    if not isinstance(interval,int) or interval<=0: raise ValueError("INVALID_INTERVAL")
    if not days: return [],archive
    if any(a[0]>=b[0] for a,b in zip(days,days[1:])): raise ValueError("UNORDERED_SESSIONS")
    if any(a["day"]>=b["day"] for a,b in zip(archive,archive[1:])): raise ValueError("UNORDERED_SEED")
    if archive and archive[-1]["day"]>=days[0][0]: raise ValueError("FUTURE_SEED")
    daily=sorted(daily,key=lambda d:d["date"])
    rows=[]
    for day,xs in days:
        factor=1.
        for split_day,ratio in (splits or {}).items():
            if split_day>day: factor*=ratio
        # A data-quality exclusion can remove the dividend's ex-date. Credit
        # all events since the previous observed session at the next observed
        # session. Events and quotes are split-adjusted to the same basis;
        # replay first adjusts holdings, then uses this day's execution factor.
        credit=sum(amount for ex_day,amount in dividends.items()
                   if archive[-1]["day"]<ex_day<=day) if archive else dividends.get(day,0)
        start=calendar().session_open(day).to_pydatetime()
        end=calendar().session_close(day).to_pydatetime()
        total=int((end-start).total_seconds()/60)
        prior=[d for d in daily if d["date"]<day]
        prev=prior[-1] if prior else None
        noises=[1-abs(d["close"]-d["open"])/(d["high"]-d["low"]) for d in prior[-30:]
                if d["high"]>d["low"]]
        noise30=mean(noises) if len(noises)==30 else None
        anchor=max(xs[0].open,prev["close"]-dividends.get(day,0)) if prev else None
        klevel=xs[0].open+.5*(prev["high"]-prev["low"]) if prev else None
        opening=None
        volume,pv=0.,0.
        history_times={}
        for i,b in enumerate(xs):
            minute=int((timestamp(b.time)-start).total_seconds()/60)
            if minute==5: opening=dict(open=xs[0].open,close=b.close,low=min(x.low for x in xs[:i+1]))
            volume+=b.volume
            pv+=(b.high+b.low+b.close)/3*b.volume
            observations=[d["moves"][minute] for d in archive[-14:] if minute in d["moves"]]
            upper=anchor*(1+mean(observations)) if anchor and len(observations)==14 else None
            history_times[minute]=abs(b.close/xs[0].open-1)
            row=dict(bar=b,day=day,minute=minute,total_minutes=total,interval=interval,
                     execution_factor=factor,dividend=credit*factor,
                     duration=minute-(int((timestamp(xs[i-1].time)-start).total_seconds()/60) if i else 0),
                     opening=opening,klevel=klevel,noise30=noise30,upper=upper,
                     vwap=pv/volume if volume else None,day_open=xs[0].open,
                     next_open_is_last=i==len(xs)-2,has_next=i<len(xs)-1)
            rows.append(row)
        archive.append(dict(day=day,moves=history_times))
    return rows,archive


def entry(row,strategy):
    if strategy not in STRATEGIES: raise ValueError("UNKNOWN_STRATEGY")
    b=row["bar"]
    if not row["has_next"]: return "no_next_bar",None
    # Entry at the final bar's open leaves no later observable open at which
    # to flatten. In particular this matters for the 30-minute closing bar
    # in an otherwise hourly data set.
    if row["next_open_is_last"]: return "last_entry_bar",None
    if strategy=="opening_bias":
        if row["interval"]>5: return "unsupported_resolution",None
        if row["minute"]!=5 or not row["opening"]: return "opening_time",None
        if row["opening"]["close"]<=row["opening"]["open"]: return "opening_not_up",None
        return "BUY",row["opening"]["low"]
    if strategy=="noise_area":
        step=max(30,row["interval"])
        if row["minute"]%step or row["minute"]>row["total_minutes"]-step: return "band_time",None
        if row["upper"] is None or row["vwap"] is None: return "band_warmup",None
        support=max(row["upper"],row["vwap"])
        return ("BUY",support) if b.close>support else ("inside_noise_area",None)
    if not 5<=row["minute"]<min(375,row["total_minutes"]-5): return "entry_time",None
    if strategy=="noise_filtered" and (row["noise30"] is None or row["noise30"]>=.55):
        return "daily_noise_high",None
    return ("BUY",row["day_open"]) if row["klevel"] and b.close>row["klevel"] else ("below_range",None)


def replay(rows,config,strategy,*,hold=False,exit_mode="close"):
    """Replay precomputed, causal signals with common account/cost constraints.

    ``close`` preserves the original research convention: observe exits at bar
    close and execute at the next observed open. ``intrabar`` instead treats
    only the fixed initial stop and opening-bias 10R target as active during
    each OHLC bar, including the entry bar. A stop gap fills from the opening
    reference; a touch fills from the stop/target reference with the normal
    adverse spread/slippage and commissions. The target is a conservative
    market-on-touch approximation, NOT a guaranteed limit-order fill.

    Known opening crossings take precedence. If both levels are crossed later
    in the same bar, stop wins because OHLC cannot establish event order. Touch
    timestamps are explicitly marked as bar-end proxies. Entry and exit share
    one volume-participation budget per bar. Unfilled exits retry at later opens;
    neither end-of-day nor end-of-data invents a liquidation fill. Source band,
    clock and daily-loss decisions remain close-observed, next-open orders.
    """
    if exit_mode not in {"close","intrabar"}: raise ValueError("UNKNOWN_EXIT_MODE")
    if config.data_source!="demo" or not config.dry_run: raise ValueError("OFFLINE_ONLY")
    if strategy not in {*STRATEGIES,"cash"} and not (hold and strategy=="hold"):
        raise ValueError("UNKNOWN_STRATEGY")
    cash,qty,avg,entry_fee=config.initial_capital,0,0.,0.
    dividend_income=0.
    model=ExecutionModel(config)
    pending,day,entry_time,last_exit=None,None,None,None
    entries,stop,target=0,0.,None
    daily_start=config.initial_capital
    daily_halt=False
    fills,trades,curve=[],[],[]
    blocks=Counter()
    held_minutes=0
    overnight_incidents=[]
    last_factor=None
    for idx,r in enumerate(rows):
        raw=r["bar"]
        factor=r.get("execution_factor",1.)
        b=Bar(raw.symbol,raw.time,raw.open*factor,raw.high*factor,raw.low*factor,raw.close*factor,
              raw.volume/factor,raw.source)
        now=timestamp(b.time)
        # Bars are end-stamped, but pending orders execute at this bar's open.
        # Keep execution timestamps distinct from mark-to-market timestamps.
        execution_at=now-timedelta(minutes=r["duration"])
        execution_time=iso(execution_at)
        remaining_capacity=int(b.volume*config.participation_rate)
        exposed_this_bar=bool(qty)
        if day!=r["day"]:
            if qty and last_factor is not None and factor!=last_factor:
                split=last_factor/factor
                assert (qty*split).is_integer(), "FRACTIONAL_SPLIT_HOLDING_UNSUPPORTED"
                qty=int(qty*split)
                avg/=split
                stop/=split
                target=target/split if target is not None else None
            if qty and r.get("dividend"):
                income=qty*r["dividend"]
                cash+=income
                dividend_income+=income
            if qty and not hold:
                # Failed/partial EOD liquidation is never silently discarded.
                overnight_incidents.append(r["day"])
                pending=dict(side="SELL",q=qty,reason="liquidation_retry",decision_at=curve[-1]["time"])
            elif not hold: pending=None
            day=r["day"]
            entries,daily_halt=0,False
            daily_start=cash+qty*b.open
        last_factor=factor
        if hold and idx==0:
            pending=dict(side="BUY",q=floor(cash*.20/b.open),stop=0.,reason="hold",decision_at=None)
        if pending:
            side=pending["side"]
            q=min(pending["q"],qty) if side=="SELL" else pending["q"]
            if side=="BUY":
                unit=model.fill("BUY",1,b.open,b.volume)
                if unit:
                    eq=cash+qty*b.open
                    q=min(q,floor(eq*.20/unit.price),floor(cash/(unit.price+unit.fees)))
                    if not hold:
                        # Keep the actual support price fixed through an opening
                        # gap, and re-size against the real modeled fill price.
                        risk=unit.price-pending["stop"]
                        q=min(q,floor(eq*.005/risk)) if risk>0 else 0
                        if daily_halt: q=0
                else: q=0
            f=model.fill(side,min(q,remaining_capacity),b.open,b.volume)
            if f:
                q=f.quantity
                remaining_capacity-=q
                if side=="BUY":
                    cash-=q*f.price+f.fees
                    qty,avg,entry_fee=q,f.price,f.fees
                    stop=pending["stop"]
                    target=avg+10*(avg-stop) if strategy=="opening_bias" else None
                    entry_time=execution_time
                    entries+=1
                    exposed_this_bar=True
                else:
                    allocated=entry_fee*q/qty
                    pnl=q*(f.price-avg)-allocated-f.fees
                    cash+=q*f.price-f.fees
                    trades.append(dict(entry_time=entry_time,exit_time=execution_time,quantity=q,net_pnl=pnl,reason=pending["reason"]))
                    qty-=q
                    entry_fee-=allocated
                    if not qty: last_exit=execution_at
                fills.append(dict(time=execution_time,bar_end_time=b.time,side=side,quantity=q,price=f.price,fees=f.fees,
                                  decision_at=pending["decision_at"],reason=pending["reason"],
                                  planned_risk=q*(avg-stop) if side=="BUY" and not hold else None))
                if exit_mode=="intrabar":
                    fills[-1].update(execution_kind="next_bar_open",time_precision="bar_open",
                                     reference_price=b.open)
            if side=="SELL" and qty:
                pending=dict(pending,q=qty)
            else: pending=None
        if exit_mode=="intrabar" and qty and not hold and not pending:
            # Resting risk exits activate immediately after the entry fill.
            # The opening print has known chronology; later high/low ordering
            # does not, so the latter always resolves ambiguity toward loss.
            reason,kind,reference=None,None,None
            exact_open=False
            if b.open<=stop:
                reason,kind,reference="initial_risk_stop","gap_stop",b.open
                exact_open=True
            elif target is not None and b.open>=target:
                reason,kind,reference="target_10R","gap_target",target
                exact_open=True
            elif b.low<=stop:
                reason,kind,reference="initial_risk_stop","intrabar_stop",stop
            elif target is not None and b.high>=target:
                reason,kind,reference="target_10R","intrabar_target",target
            if reason:
                event_at=execution_at if exact_open else now
                event_time=iso(event_at)
                f=model.fill("SELL",min(qty,remaining_capacity),reference,b.volume)
                if f:
                    q=f.quantity
                    remaining_capacity-=q
                    allocated=entry_fee*q/qty
                    pnl=q*(f.price-avg)-allocated-f.fees
                    cash+=q*f.price-f.fees
                    trades.append(dict(entry_time=entry_time,exit_time=event_time,quantity=q,
                                       net_pnl=pnl,reason=reason,execution_kind=kind,
                                       time_precision="bar_open" if exact_open else "bar_end_proxy"))
                    qty-=q
                    entry_fee-=allocated
                    fills.append(dict(time=event_time,bar_end_time=b.time,side="SELL",quantity=q,
                                      price=f.price,fees=f.fees,decision_at=entry_time,reason=reason,
                                      planned_risk=None,execution_kind=kind,
                                      time_precision="bar_open" if exact_open else "bar_end_proxy",
                                      reference_price=reference,trigger_window_start=execution_time,
                                      trigger_window_end=execution_time if exact_open else b.time))
                    if not qty: last_exit=event_at
                if qty:
                    # A touch is still a sell instruction when volume is zero
                    # or shared entry/exit capacity cannot liquidate all shares.
                    pending=dict(side="SELL",q=qty,reason=reason,decision_at=b.time)
        eq=cash+qty*b.close
        daily_halt|=eq<daily_start*(1-.02)
        held_minutes+=r["duration"] if (exposed_this_bar if exit_mode=="intrabar" else qty) else 0
        curve.append(dict(time=b.time,equity=eq,price=b.close,quantity=qty))
        assert cash>=-1e-8 and qty>=0
        if hold or strategy=="cash": continue
        if pending: continue
        if qty:
            reason=None
            if daily_halt: reason="daily_loss_guard"
            elif exit_mode=="close" and b.close<=stop: reason="initial_risk_stop"
            elif exit_mode=="close" and target is not None and b.close>=target: reason="target_10R"
            elif strategy=="noise_area" and r["minute"]%max(30,r["interval"])==0 and r["upper"] is not None and b.close<=max(r["upper"],r["vwap"])*factor:
                reason="band_vwap_exit"
            elif strategy in ("k_breakout","noise_filtered") and r["minute"]>=min(375,r["total_minutes"]-r["interval"]):
                reason="domestic_time_exit"
            elif r["next_open_is_last"]: reason="session_exit"
            if reason: pending=dict(side="SELL",q=qty,reason=reason,decision_at=b.time)
        else:
            maximum=2 if strategy=="noise_area" else 1
            if daily_halt: reason,support="daily_loss_guard",None
            elif entries>=maximum: reason,support="entry_limit",None
            elif last_exit and strategy=="noise_area" and (now-last_exit).total_seconds()<1800: reason,support="cooldown",None
            else: reason,support=entry(r,strategy)
            if reason=="BUY":
                stop_px=min(support*factor,b.close*(1-.003))
                q=min(floor(eq*.20/b.close),floor(eq*.005/(b.close-stop_px)))
                if q>0: pending=dict(side="BUY",q=q,stop=stop_px,reason=strategy,decision_at=b.time)
                else: reason="insufficient_integer_risk_budget"
            blocks[reason]+=1
    top=config.initial_capital
    dd=0.
    daily_equity={}
    for x in curve:
        top=max(top,x["equity"])
        dd=min(dd,(x["equity"]/top-1)*100)
        daily_equity[x["time"][:10]]=x["equity"]
    final=curve[-1]["equity"] if curve else config.initial_capital
    realized=sum(t["net_pnl"] for t in trades)
    unrealized=qty*(curve[-1]["price"]-avg)-entry_fee if qty else 0
    assert abs(final-config.initial_capital-realized-unrealized-dividend_income)<1e-7
    p=config.initial_capital
    daily_pnl=[]
    for value in daily_equity.values(): daily_pnl.append(value-p);p=value
    wins=sum(t["net_pnl"] for t in trades if t["net_pnl"]>0)
    losses=-sum(t["net_pnl"] for t in trades if t["net_pnl"]<0)
    total_minutes=sum(r["duration"] for r in rows)
    return dict(net_pnl=final-config.initial_capital,return_pct=(final/config.initial_capital-1)*100,
                max_drawdown_pct=dd,trade_count=len({t["entry_time"] for t in trades}),
                buy_count=sum(f["side"]=="BUY" for f in fills),fees=sum(f["fees"] for f in fills),
                profit_factor=wins/losses if losses else None,open_quantity=qty,
                dividend_income=dividend_income,realized_pnl=realized,unrealized_pnl=unrealized,
                cash_time_pct=100*(1-held_minutes/total_minutes) if total_minutes else 100.,
                pnl_without_best_day=final-config.initial_capital-max(daily_pnl,default=0),
                worst_day_pct=min(daily_pnl,default=0)/config.initial_capital*100,
                overnight_incidents=overnight_incidents,blocks=dict(blocks),
                exit_mode=exit_mode,final_liquidation_pending=bool(qty and not hold),
                cash_time_is_lower_bound=exit_mode=="intrabar",
                daily_equity=daily_equity,fills=fills,trades=trades,curve=curve)
