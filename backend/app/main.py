import asyncio
import hashlib
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.app.backtest import load_csv, metrics, run_backtest, walk_forward
from backend.app.config import Settings
from backend.app.domain import iso, timestamp, utcnow
from backend.app.live import LiveLimits, create_review, live_public
from backend.app.market import NY, market_for_state
from backend.app.orders import ACTIVE
from backend.app.risk import projected_exposure
from backend.app.storage import Store

ORIGINS = {"http://127.0.0.1:3000", "http://localhost:3000", "http://127.0.0.1:8000", "http://localhost:8000"}


class Control(BaseModel):
    id: str = Field(
        default_factory=lambda: str(uuid4()), min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$"
    )
    action: Literal[
        "start",
        "stop",
        "pause",
        "resume",
        "cancel",
        "kill",
        "reset_kill",
        "strategy",
        "toggle_strategy",
        "execution_mode",
    ]
    level: int = Field(2, ge=1, le=3)
    strategy: str | None = None
    confirmation: str | None = None
    execution_mode: Literal["MARKET", "LIMIT_PASSIVE", "LIMIT_AGGRESSIVE"] | None = None


class ResearchRequest(BaseModel):
    dataset: str = Field("synthetic", pattern=r"^(synthetic|[a-f0-9]{64})$")
    strategy: str = "multifactor"
    slippage_bps: float = Field(2, ge=0, le=100)
    commission: float = Field(0.001, gt=0, le=0.05)
    initial_capital: float = Field(10000, gt=0, le=10000000)
    threshold: float = Field(7, ge=0, le=10)
    analysis: Literal[
        "single", "sensitivity", "walk_forward", "execution_comparison", "strategy_comparison", "advanced_comparison", "asset_comparison", "laoer_comparison"
    ] = "single"
    execution_mode: Literal["MARKET", "LIMIT_PASSIVE", "LIMIT_AGGRESSIVE"] = "MARKET"
    start: str | None = None
    end: str | None = None


class LiveArm(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()), pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    token: str = Field(min_length=32, max_length=100)
    account_last4: str = Field(pattern=r"^\d{4}$")
    confirmation: str
    acknowledge_risk: bool = False


class LiveControl(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()), pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    action: Literal["live_stop", "live_pause", "live_resume", "live_cancel", "live_sync"]
    confirmation: str | None = None


def research_job(request: dict, config: dict, dataset_path: str | None):
    from backend.app.market import synthetic_bars
    from backend.app.strategies import STRATEGIES

    r = ResearchRequest(**request)
    if r.analysis in ("strategy_comparison", "advanced_comparison", "asset_comparison", "laoer_comparison") and (r.strategy != "multifactor" or r.execution_mode != "MARKET"):
        raise ValueError("개선 전략 비교는 복합 조건 전략·시장가 기준으로 실행하세요.")
    if r.strategy not in STRATEGIES and r.strategy != "directional":
        raise ValueError("UNKNOWN_STRATEGY")
    bars = (
        synthetic_bars(12)
        if not dataset_path
        else load_csv(Path(dataset_path).read_text(encoding="utf-8"), "imported")
    )
    if r.start:
        bars = [b for b in bars if b.time[:10] >= r.start]
    if r.end:
        bars = [b for b in bars if b.time[:10] <= r.end]
    if not bars:
        raise ValueError("EMPTY_DATE_RANGE")
    if r.strategy == "directional" and not 5 < r.threshold < 10:
        raise ValueError("방향 모델의 진입 점수는 5 초과, 10 미만이어야 합니다.")
    c = Settings(
        **{
            **config,
            "data_source": "demo",
            "slippage_bps": r.slippage_bps,
            "buy_commission": r.commission,
            "sell_commission": r.commission,
            "initial_capital": r.initial_capital,
            "paper_execution_mode": r.execution_mode,
            "directional_threshold": r.threshold / 10
            if r.strategy == "directional"
            else config.get("directional_threshold", 0.7),
        }
    )
    if r.analysis == "laoer_comparison":
        from backend.app.laoer_study import compare_laoer

        return compare_laoer(bars, c)
    if r.analysis == "asset_comparison":
        from backend.app.asset_study import compare_assets

        return compare_assets(bars, c)
    if r.analysis in ("strategy_comparison", "advanced_comparison"):
        from backend.app.strategy_comparison import compare_advanced, compare_strategies

        compare = compare_advanced if r.analysis == "advanced_comparison" else compare_strategies
        result, _ = compare(bars, c, r.threshold)
        return result
    result = run_backtest(bars, c, r.strategy, r.threshold)
    if r.analysis == "execution_comparison":
        from backend.app.replay import compare_execution

        result["execution_comparison"] = compare_execution(bars, c, r.strategy, r.threshold)
    if r.analysis == "sensitivity":
        result["sensitivity"] = [
            {
                "slippage_bps": bp,
                "metrics": run_backtest(
                    bars, c.model_copy(update={"slippage_bps": bp}), r.strategy, r.threshold
                )["metrics"],
            }
            for bp in (0, 1, 2, 5, 10)
        ]
    if r.analysis == "walk_forward":
        result["walk_forward"] = walk_forward(bars, c, r.strategy)
    return result


def public_state(db: Store) -> dict:
    s = db.load()
    if not s:
        return {"ready": False, "engine_online": False, "mode": "DRY RUN"}
    s.pop("history", None)
    s["ready"] = True
    s["live"] = live_public(db)
    age = (utcnow() - timestamp(s["heartbeat"])).total_seconds()
    s["engine_online"] = 0 <= age < 5 and s.get("worker_status") not in {"FAILED", "STOPPED"}
    s["heartbeat_age"] = age
    px = s["quotes"].get("SOXL", {}).get("price") or s["position"]["average_price"] or 0
    p = s["position"]
    equity = s["cash"] + p["quantity"] * px
    reserved = sum(
        max(0, o["quantity"] - o["filled"]) * o["requested_price"] * 1.02
        for o in s["orders"]
        if o["side"] == "BUY" and o["status"] in ACTIVE
    )
    daily = equity - s["day_start_equity"]
    s["account"] = {
        "equity": equity,
        "cash": s["cash"],
        "buying_power": max(0, s["cash"] - reserved),
        "invested": p["quantity"] * px,
        "unrealized": (px - p["average_price"]) * p["quantity"] - p["entry_fees"],
        "daily_pnl": daily,
        "daily_return": daily / s["day_start_equity"] * 100,
        "realized": s["realized"],
        "fees": s["fees"],
        "today_fees": sum(
            f["fees"]
            for f in s["fills"]
            if timestamp(f["time"]).astimezone(NY).date().isoformat() == s["day"]
        ),
        "provenance": "local_paper_calculation",
    }
    clock = timestamp(s["market_time"]) if s["source"] == "demo" and s["market_time"] else utcnow()
    s["market"] = market_for_state(s, clock)
    s["tick_age"] = max(0, (clock - timestamp(s["last_tick"])).total_seconds()) if s["last_tick"] else None
    s["risk"] = {
        **projected_exposure(s, px),
        "daily_loss_pct": max(0, -daily / s["day_start_equity"] * 100),
        "position_pct": p["quantity"] * px / equity * 100 if equity else 0,
        "trade_risk_pct": p["quantity"] * p["average_price"] * s["config"]["stop_loss_pct"] / equity * 100
        if equity
        else 0,
    }
    if not s["engine_online"]:
        s["last_block"] = "ENGINE_OFFLINE"
    elif s["ws_status"] != "CONNECTED":
        s["last_block"] = "WEBSOCKET_DISCONNECTED"
    elif s["tick_age"] is None or s["tick_age"] > s["config"]["stale_seconds"]:
        s["last_block"] = "STALE_MARKET_DATA"
    return s


def create_app(settings=None):
    c = settings or Settings()
    db = Store(c.database_url)
    jobs = set()
    pool = None

    @asynccontextmanager
    async def lifespan(app):
        nonlocal pool
        pool = ProcessPoolExecutor(max_workers=1)
        for job in db.records("backtest_runs"):
            if job["status"] == "RUNNING":
                job.update(status="INTERRUPTED", error="API restarted; rerun explicitly")
                db.record("backtest_runs", job["id"], job)
        yield
        for job in jobs:
            job.cancel()
        pool.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="SOXL Research Terminal", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])

    @app.middleware("http")
    async def local_security(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if (
                request.headers.get("origin") not in ORIGINS
                or request.headers.get("x-terminal-client") != "local"
            ):
                return JSONResponse({"detail": "LOCAL_ORIGIN_REQUIRED"}, 403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/health")
    def health():
        return {
            "api": "online",
            "mode": "PAPER_WITH_SEPARATE_LIVE",
            "live_enabled": live_public(db).get("armed", False),
        }

    def queue_live(key, payload):
        current = public_state(db)
        live = live_public(db)
        if not current.get("engine_online") or not live.get("worker_online"):
            raise HTTPException(409, "ENGINE_OFFLINE")
        try:
            db.enqueue(key, payload)
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"id": key, "status": "PENDING"}

    @app.get("/api/live")
    def live_state():
        return live_public(db)

    @app.post("/api/live/review")
    def live_review(limits: LiveLimits):
        try:
            return create_review(db, limits, c)
        except ValueError as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/live/arm", status_code=202)
    def live_arm(cmd: LiveArm):
        if cmd.confirmation != "실제 돈으로 거래합니다" or not cmd.acknowledge_risk:
            raise HTTPException(422, "LIVE_CONFIRMATION_REQUIRED")
        return queue_live(cmd.id, {"action": "live_arm", **cmd.model_dump(exclude={"id"})})

    @app.post("/api/live/control", status_code=202)
    def live_control(cmd: LiveControl):
        if cmd.action in ("live_stop", "live_cancel") and cmd.confirmation != "CONFIRM":
            raise HTTPException(422, "CONFIRMATION_REQUIRED")
        return queue_live(cmd.id, cmd.model_dump(exclude={"id", "confirmation"}))

    @app.get("/api/state")
    def state():
        return public_state(db)

    @app.websocket("/ws")
    async def websocket(ws: WebSocket):
        if ws.headers.get("origin") not in ORIGINS:
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            while True:
                s = await asyncio.to_thread(public_state, db)
                await ws.send_json(s)
                await asyncio.sleep(1)
        except (WebSocketDisconnect, RuntimeError):
            pass

    @app.post("/api/control", status_code=202)
    def control(cmd: Control):
        s = public_state(db)
        if not s.get("engine_online"):
            raise HTTPException(409, "ENGINE_OFFLINE")
        if cmd.action in ("kill", "reset_kill", "cancel", "stop") and cmd.confirmation != "CONFIRM":
            raise HTTPException(422, "CONFIRMATION_REQUIRED")
        if cmd.action == "kill" and cmd.level == 3 and not c.allow_kill_liquidation:
            raise HTTPException(403, "LEVEL_3_DISABLED")
        try:
            db.enqueue(cmd.id, cmd.model_dump(exclude={"id", "confirmation"}))
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"id": cmd.id, "status": "PENDING"}

    @app.get("/api/control/{key}")
    def command(key: str):
        return db.command(key) or {"status": "NOT_FOUND"}

    @app.get("/api/records/{kind}")
    def records(kind: Literal["orders", "fills", "trades", "system_events"]):
        return db.records(kind)

    @app.get("/api/analytics")
    def analytics():
        s = db.load()
        if not s:
            return None
        return metrics(
            db.records("trades"),
            db.records("account_snapshots"),
            s["initial_capital"],
            "synthetic" if s["source"] == "demo" else "paper",
        )

    @app.get("/api/datasets")
    def datasets():
        return [
            {"id": "synthetic", "name": "Synthetic · 12 sessions · test only", "source": "synthetic"}
        ] + db.records("datasets")

    @app.post("/api/datasets")
    async def upload(request: Request):
        if int(request.headers.get("content-length", "0")) > 12_000_000:
            raise HTTPException(413, "MAX_12_MB")
        chunks = []
        size = 0
        async for part in request.stream():
            size += len(part)
            if size > 12_000_000:
                raise HTTPException(413, "MAX_12_MB")
            chunks.append(part)
        raw = b"".join(chunks)
        try:
            bars = await asyncio.to_thread(load_csv, raw.decode("utf-8-sig"), "imported")
        except (ValueError, UnicodeDecodeError) as e:
            raise HTTPException(422, str(e)) from None
        key = hashlib.sha256(raw).hexdigest()
        Path("data/datasets").mkdir(parents=True, exist_ok=True)
        Path("data/datasets", key + ".csv").write_bytes(raw)
        item = {
            "id": key,
            "name": request.headers.get("x-dataset-name", "Imported CSV")[:100],
            "source": "user_imported",
            "bars": len(bars),
            "first": bars[0].time,
            "last": bars[-1].time,
        }
        db.record("datasets", key, item)
        return item

    @app.post("/api/backtests", status_code=202)
    async def backtest(r: ResearchRequest):
        if jobs:
            raise HTTPException(409, "RESEARCH_JOB_RUNNING")
        path = None
        if r.dataset != "synthetic":
            path = str(Path("data/datasets", r.dataset + ".csv").resolve())
            if not Path(path).is_file():
                raise HTTPException(404, "DATASET_NOT_FOUND")
        job = {"id": str(uuid4()), "status": "RUNNING", "created": iso(utcnow()), "request": r.model_dump()}
        db.record("backtest_runs", job["id"], job)

        async def work():
            try:
                job["result"] = await asyncio.get_running_loop().run_in_executor(
                    pool, research_job, r.model_dump(), c.public(), path
                )
                job["status"] = "COMPLETED"
            except Exception as e:
                job.update(status="FAILED", error=str(e)[:300])
            db.record("backtest_runs", job["id"], job)

        task = asyncio.create_task(work())
        jobs.add(task)
        task.add_done_callback(jobs.discard)
        return {"id": job["id"], "status": job["status"]}

    @app.get("/api/backtests")
    def backtests():
        return [
            {k: v for k, v in x.items() if k != "result"}
            for x in sorted(db.records("backtest_runs"), key=lambda x: x["created"], reverse=True)
        ]

    @app.get("/api/backtests/{key}")
    def backtest_result(key: str):
        result = next((x for x in db.records("backtest_runs") if x["id"] == key), None)
        if result is None:
            raise HTTPException(404, "NOT_FOUND")
        return result

    return app


app = create_app()
