from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    dry_run: bool = True
    data_source: Literal["demo", "toss"] = "demo"
    database_url: str = "sqlite:///data/terminal.db"
    initial_capital: float = Field(10000, gt=0)
    toss_client_id: SecretStr = SecretStr("")
    toss_client_secret: SecretStr = SecretStr("")
    toss_account_seq: str = ""
    max_position_pct: float = Field(0.20, gt=0, le=1)
    max_risk_per_trade: float = Field(0.005, gt=0, le=0.1)
    max_daily_loss: float = Field(0.02, gt=0, le=0.5)
    max_trades_per_day: int = Field(5, ge=1)
    max_consecutive_losses: int = Field(3, ge=1)
    stop_loss_pct: float = Field(0.008, gt=0, lt=0.5)
    take_profit_pct: float = Field(0.016, gt=0, lt=1)
    stale_seconds: float = Field(30, gt=0)
    max_order_age_seconds: float = Field(120, gt=0)
    no_entry_before_close_min: int = Field(15, ge=1, le=120)
    allow_kill_liquidation: bool = False
    buy_commission: float = Field(0.001, ge=0, le=0.1)
    sell_commission: float = Field(0.001, ge=0, le=0.1)
    sec_fee: float = Field(0.0000206, ge=0, le=0.01)
    other_fees_per_share: float = Field(0.000195, ge=0)
    other_fees_cap: float = Field(9.79, ge=0)
    slippage_bps: float = Field(2, ge=0, le=1000)
    spread_bps: float = Field(4, gt=0, le=1000)
    participation_rate: float = Field(0.01, gt=0, le=0.1)
    demo_interval_seconds: float = Field(1, ge=0.01)
    paper_execution_mode: Literal["MARKET", "LIMIT_PASSIVE", "LIMIT_AGGRESSIVE"] = "MARKET"
    paper_exit_policy: Literal["fixed", "trailing", "signal"] = "fixed"
    paper_trailing_pct: float = Field(0.008, gt=0, lt=0.5)
    paper_trailing_activation_pct: float = Field(0, ge=0, lt=0.5)
    paper_reentry_cooldown_minutes: int = Field(0, ge=0, le=120)
    passive_inside_ticks: int = Field(0, ge=0, le=5)
    order_tick_size: float = Field(0.01, gt=0)
    refresh_ticks: int = Field(3, ge=1)
    minimum_order_lifetime: float = Field(2, ge=1)
    maximum_refreshes: int = Field(3, ge=0, le=10)
    micro_quote_age_seconds: float = Field(2, gt=0, le=30)
    micro_flow_window_seconds: int = Field(60, ge=1, le=300)
    directional_threshold: float = Field(0.70, gt=0.5, lt=1)
    directional_weights: dict[str, float] = Field(
        default_factory=lambda: {
            "soxl": 1.2,
            "smh": 0.9,
            "nvda": 0.7,
            "qqq": 0.6,
            "vwap": 0.4,
            "book": 0.5,
            "flow": 0.4,
            "volume": 0.2,
        }
    )
    expected_move_factor: float = Field(0.5, gt=0, le=2)
    minimum_edge_bps: float = Field(3, ge=0)
    directional_max_spread_bps: float = Field(30, gt=0)
    directional_max_volatility_pct: float = Field(0.8, gt=0)
    symbols: tuple[str, ...] = ("SOXL", "QQQ", "SMH", "NVDA", "AMD", "AVGO")

    @model_validator(mode="after")
    def enforce_paper(self):
        import math

        keys = {"soxl", "smh", "nvda", "qqq", "vwap", "book", "flow", "volume"}
        if set(self.directional_weights) != keys or any(
            not math.isfinite(v) or v < 0 or v > 10 for v in self.directional_weights.values()
        ):
            raise ValueError("INVALID_DIRECTIONAL_WEIGHTS")
        if not self.dry_run:
            raise ValueError("LIVE_DISABLED: keep DRY_RUN=true; live requires a separate reviewed session")
        return self

    def public(self) -> dict:
        return self.model_dump(
            mode="json", exclude={"toss_client_id", "toss_client_secret", "toss_account_seq", "database_url"}
        )
