"""Mandatory Exchange Hygiene Shield and Fundamental Swing Screen."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

MIN_AVG_DAILY_VOLUME = 500_000
MIN_TURNOVER_NORMAL_INR = 10_00_00_000.0  # ₹10 Cr
MIN_TURNOVER_CATALYST_INR = 5_00_00_000.0  # ₹5 Cr
MIN_CIRCUIT_BAND_PCT = 5.0
MAX_PROMOTER_PLEDGE_PCT = 10.0
EARNINGS_BLACKOUT_DAYS = 3
CORPORATE_ACTION_FREEZE_DAYS = 5

FINANCIAL_SECTOR_KEYWORDS = ("bank", "nbfc", "financial")


class HygieneInput(BaseModel):
    """Input snapshot for exchange hygiene and fundamental screening."""

    symbol: str
    ltp: float
    avg_daily_volume: int
    daily_turnover_inr: float | None = None
    is_nifty_200: bool = True
    is_nifty_500: bool = False
    is_asm_gsm: bool = False
    is_esm: bool = False
    is_t2t: bool = False
    is_frozen: bool = False
    circuit_band_pct: float | None = None
    promoter_pledge_pct: float | None = None
    promoter_pledge_rising: bool = False
    days_to_earnings: int | None = None
    days_since_corporate_action: int | None = None
    is_catalyst_day: bool = False
    sector: str | None = None
    eps_yoy_pct: float | None = None
    sales_yoy_pct: float | None = None
    roe_pct: float | None = None
    roce_pct: float | None = None
    debt_to_equity: float | None = None
    is_capex_industrial: bool = False
    roa_pct: float | None = None
    npa_stable_or_improving: bool | None = None


class HygieneResult(BaseModel):
    """Combined exchange hygiene shield and fundamental screen result."""

    passed: bool
    reasons: list[str] = Field(default_factory=list)
    fundamental_passed: bool = True
    fundamental_reasons: list[str] = Field(default_factory=list)


def _is_financial_sector(sector: str | None) -> bool:
    """Return True if sector indicates a Bank, NBFC, or financial lender."""
    if not sector:
        return False
    lowered = sector.lower()
    return any(keyword in lowered for keyword in FINANCIAL_SECTOR_KEYWORDS)


def check_fundamental_screen(inp: HygieneInput) -> tuple[bool, list[str]]:
    """Run optional-field-aware fundamental screen for Swing candidates."""
    failures: list[str] = []
    checks_run: list[str] = []

    if _is_financial_sector(inp.sector):
        if inp.roe_pct is not None:
            if inp.roe_pct < 13.0:
                failures.append(f"Bank/NBFC ROE {inp.roe_pct:.1f}% < 13.0%")
            else:
                checks_run.append(f"Bank/NBFC ROE {inp.roe_pct:.1f}% >= 13.0%")
        if inp.npa_stable_or_improving is False:
            failures.append("Bank/NBFC NPA trend deteriorating")
        elif inp.npa_stable_or_improving is True:
            checks_run.append("Bank/NBFC NPA stable/improving")
    else:
        min_checks: tuple[tuple[str, float | None, float], ...] = (
            ("EPS YoY", inp.eps_yoy_pct, 25.0),
            ("Sales YoY", inp.sales_yoy_pct, 20.0),
            ("ROE", inp.roe_pct, 17.0),
            ("ROCE", inp.roce_pct, 20.0),
        )
        for label, value, threshold in min_checks:
            if value is None:
                continue
            if value < threshold:
                failures.append(f"{label} {value:.1f}% < {threshold:.1f}%")
            else:
                checks_run.append(f"{label} {value:.1f}% >= {threshold:.1f}%")

        if inp.debt_to_equity is not None:
            max_de = 1.0 if inp.is_capex_industrial else 0.5
            if inp.debt_to_equity >= max_de:
                failures.append(f"Debt/Equity {inp.debt_to_equity:.2f} >= {max_de:.2f}")
            else:
                checks_run.append(f"Debt/Equity {inp.debt_to_equity:.2f} < {max_de:.2f}")

    if failures:
        return False, failures
    if not checks_run:
        return True, ["Fundamental screen passed (no disqualifying metrics provided)"]
    return True, checks_run


def _check_surveillance_and_universe(inp: HygieneInput) -> list[str]:
    """Check universe membership, surveillance tags, freeze status, and circuit bands."""
    reasons: list[str] = []
    if not inp.is_nifty_200 and not inp.is_nifty_500:
        reasons.append("Outside Nifty 200/500 eligible universe")
    for flag, label in (
        (inp.is_asm_gsm, "ASM/GSM surveillance"),
        (inp.is_esm, "ESM surveillance"),
        (inp.is_t2t, "Trade-to-Trade (T2T) segment"),
        (inp.is_frozen, "Corporate action / trading freeze active"),
    ):
        if flag:
            reasons.append(f"Rejected: {label}")
    if inp.circuit_band_pct is not None and inp.circuit_band_pct <= MIN_CIRCUIT_BAND_PCT:
        reasons.append(f"Narrow circuit band ±{inp.circuit_band_pct:.1f}% <= ±5.0%")
    return reasons


def _check_liquidity_and_events(
    inp: HygieneInput,
    trade_type: Literal["SWING", "INTRADAY"],
) -> list[str]:
    """Check daily volume, turnover, promoter pledge, earnings, and corporate actions."""
    reasons: list[str] = []
    if inp.avg_daily_volume < MIN_AVG_DAILY_VOLUME:
        reasons.append(
            f"Avg daily volume {inp.avg_daily_volume:,} < {MIN_AVG_DAILY_VOLUME:,}"
        )

    turnover = (
        inp.daily_turnover_inr
        if inp.daily_turnover_inr is not None
        else max(0.0, inp.ltp) * max(0, inp.avg_daily_volume)
    )
    min_turnover = (
        MIN_TURNOVER_CATALYST_INR if inp.is_catalyst_day else MIN_TURNOVER_NORMAL_INR
    )
    if turnover < min_turnover:
        reasons.append(
            f"Daily turnover ₹{turnover / 1e7:.2f} Cr < ₹{min_turnover / 1e7:.0f} Cr"
        )

    if inp.promoter_pledge_pct is not None and inp.promoter_pledge_pct >= MAX_PROMOTER_PLEDGE_PCT:
        reasons.append(
            f"Promoter pledge {inp.promoter_pledge_pct:.1f}% >= {MAX_PROMOTER_PLEDGE_PCT:.1f}%"
        )
    if inp.promoter_pledge_rising:
        reasons.append("Promoter pledge is rising")

    if (
        trade_type == "SWING"
        and not inp.is_catalyst_day
        and inp.days_to_earnings is not None
        and 0 <= inp.days_to_earnings <= EARNINGS_BLACKOUT_DAYS
    ):
        reasons.append(
            f"Swing earnings blackout: results in {inp.days_to_earnings} trading day(s)"
        )

    if (
        inp.days_since_corporate_action is not None
        and 0 <= inp.days_since_corporate_action <= CORPORATE_ACTION_FREEZE_DAYS
    ):
        reasons.append(
            f"Corporate action freeze: {inp.days_since_corporate_action} day(s) since event"
        )

    return reasons


def check_exchange_hygiene(
    inp: HygieneInput,
    *,
    trade_type: Literal["SWING", "INTRADAY"] = "INTRADAY",
) -> HygieneResult:
    """Enforce Exchange Hygiene Shield and evaluate Fundamental Swing Screen."""
    reasons = _check_surveillance_and_universe(inp)
    reasons.extend(_check_liquidity_and_events(inp, trade_type))
    fundamental_passed, fundamental_reasons = check_fundamental_screen(inp)

    return HygieneResult(
        passed=len(reasons) == 0,
        reasons=reasons,
        fundamental_passed=fundamental_passed,
        fundamental_reasons=fundamental_reasons,
    )
