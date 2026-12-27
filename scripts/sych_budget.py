"""Offline Q6 estimates and reservation examples. See sych-budget.md."""

import argparse
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto
from fractions import Fraction
from hashlib import sha256
from math import ceil
from pathlib import Path
from threading import Lock

MILLION = 1_000_000
BASE = Path(__file__).with_name("sych-ci.yaml")
BASE_SHA = "db98af6de77a8aa9fb33c5fd571537cb9eb5397f892bb5e89f2ff1ac36d79bd4"
OUTPUT_K = (24, 48, 96)
MAX_METER_AGE_SECONDS = 60
WINDOW_RESERVE_PERCENT = 10
MAX_WINDOW_USED_PERCENT = 100 - WINDOW_RESERVE_PERCENT
MONTHLY_CEILING_MICRO_USD = 200 * MILLION
WINDOW_SHARE_PERCENTS = (20, 50, 100)
TYPICAL_MONTHLY_RUNS = ceil(65 * 30 / 8)


@dataclass(frozen=True)
class Model:
    name: str
    # Micro-USD per million tokens, Go monthly equivalent in USD
    input_price: int
    cache_price: int
    output_price: int
    go: int


DEEPSEEK = Model("deepseek-v4.1-flash", 150_000, 3_000, 600_000, 100)
GLM = Model("glm-5.3", 1_400_000, 260_000, 4_400_000, 200)


def cost(model: Model, inputs: int, cached: int, outputs: int, reasoning: int) -> int:
    """Estimated micro-USD at base rate. Both subtotals are inclusive."""
    if not (0 <= cached <= inputs and 0 <= reasoning <= outputs):
        raise ValueError("invalid token counts")
    amount = (
        (inputs - cached) * model.input_price
        + cached * model.cache_price
        + outputs * model.output_price
    )
    return (amount + MILLION - 1) // MILLION


def multiplier(model: Model, when: datetime) -> int:
    if when.utcoffset() is None:
        raise ValueError("timezone required")
    utc = when.astimezone(UTC)
    peak = utc.weekday() < 5 and (1 <= utc.hour < 4 or 6 <= utc.hour < 10)
    return 2 if model == DEEPSEEK and peak else 1


def candidate(size: int) -> str:
    """Render a scratch config only, refusing drift since the Q6 snapshot."""
    data = BASE.read_bytes()
    if size not in OUTPUT_K or sha256(data).hexdigest() != BASE_SHA:
        raise ValueError("unexpected trial or changed baseline, re-evaluate Q6")
    return (
        data.decode()
        .replace("max_output_tokens: 24000", f"max_output_tokens: {size * 1000}")
        .replace(
            "max_output_tokens_per_request: 4000",
            f"max_output_tokens_per_request: {size * 1000 // 6}",
        )
    )


@dataclass(frozen=True)
class TenantUse:
    """Review usage at time-adjusted model rates, in micro-USD."""

    deepseek: int = 0
    glm: int = 0

    def __post_init__(self):
        if self.deepseek < 0 or self.glm < 0:
            raise ValueError("negative usage")

    def share(self, plus: bool) -> Fraction:
        plan = MILLION * (2 if plus else 1)
        return Fraction(self.deepseek, DEEPSEEK.go * plan) + Fraction(
            self.glm, GLM.go * plan
        )

    @property
    def total(self) -> int:
        return self.deepseek + self.glm


@dataclass(frozen=True)
class Meter:
    """Synthetic upper bounds, ordered 5-hour, weekly, then monthly."""

    observed: int
    ends: tuple[int, int, int]
    used: tuple[int, int, int]  # % of each window, rounded up
    plus: bool = False


class State(Enum):
    HELD = auto()
    UNKNOWN = auto()
    CONFLICT = auto()


@dataclass
class Entry:
    ends: tuple[int, int, int]
    held: TenantUse
    outcome: State | TenantUse = State.HELD

    @property
    def counted(self) -> TenantUse:
        return self.outcome if isinstance(self.outcome, TenantUse) else self.held


class Guard:
    """One-process simulation of serializable transactions, never a live gate."""

    def __init__(self):
        self._lock = Lock()
        self._entries: dict[str, Entry] = {}

    def reserve(
        self, key: str, amount: TenantUse, meter: Meter | None, now: int
    ) -> bool:
        with self._lock:
            if key in self._entries or not amount.total or meter is None:
                return False
            if (
                not 0 <= now - meter.observed <= MAX_METER_AGE_SECONDS
                or min(meter.ends) <= now
            ):
                return False
            if any(not 0 <= percent <= 100 for percent in meter.used):
                return False

            # Even if provider readings already include our receipts, deduct
            # them again here. Never infer the attribution of a rounded meter.
            entries = tuple(self._entries.values())
            for e in entries:
                if e.outcome in (State.UNKNOWN, State.CONFLICT):
                    return False
                if e.outcome is State.HELD and min(e.ends) <= now:
                    return False
                if any(meter.observed < end <= now for end in e.ends):
                    return False
            month = sum(e.counted.total for e in entries if e.ends[2] > now)
            if month + amount.total > MONTHLY_CEILING_MICRO_USD:
                return False
            for i, size in enumerate(WINDOW_SHARE_PERCENTS):
                available = Fraction(
                    size * (MAX_WINDOW_USED_PERCENT - meter.used[i]), 10_000
                )
                requested = amount.share(meter.plus)
                for e in entries:
                    if e.ends[i] > now:
                        requested += e.counted.share(meter.plus)
                if requested > available:
                    return False
            self._entries[key] = Entry(meter.ends, amount)
            return True

    def settle(self, key: str, actual: TenantUse | None) -> None:
        """Only accept confirmed charges attributable to the reserved windows."""
        with self._lock:
            entry = self._entries[key]
            if entry.outcome is State.CONFLICT:
                raise ValueError("manual reconciliation required")
            if isinstance(entry.outcome, TenantUse):
                if entry.outcome != actual:
                    entry.outcome = State.CONFLICT
                    raise ValueError("conflicting receipt")
                return
            if actual is None:
                entry.outcome = State.UNKNOWN
            elif actual.deepseek > entry.held.deepseek or actual.glm > entry.held.glm:
                entry.outcome = State.CONFLICT
                raise ValueError("reservation exceeded, stop for reconciliation")
            else:
                entry.outcome = actual


def estimates() -> None:
    print("Planning only. Q8 live allowance: $0. No enforced output cap on this route.")
    print(
        "Monthly scenarios are 30-day projections; pilot-once is a single 20-run batch."
    )
    print(
        "scenario model runs input cached output reasoning factor USD/run USD/scenario Go-month%"
    )
    # Independent nearest-rank percentiles. Trials/retries add full runs.
    scenarios = [
        ("low", 60, 124_490, 48_715, 43_704, 50),
        ("typical", TYPICAL_MONTHLY_RUNS, 201_870, 105_914, 98_731, 0),
        ("burst", 630, 666_527, 233_305, 210_944, 0),
        ("pilot-once", 20, 201_870, 105_914, 98_731, 0),
        *(
            (f"nominal-{k}k", TYPICAL_MONTHLY_RUNS, 2_000_000, k * 1000, 0, 0)
            for k in OUTPUT_K
        ),
    ]
    weekday = datetime(2026, 12, 21, 2, tzinfo=UTC)
    for label, runs, inputs, outputs, reasoning, cache_pct in scenarios:
        cached = inputs * cache_pct // 100
        for model in (DEEPSEEK, GLM):
            base = cost(model, inputs, cached, outputs, reasoning)
            for factor in sorted({1, multiplier(model, weekday)}):
                usd = base * factor / MILLION
                print(
                    label,
                    model.name,
                    runs,
                    inputs,
                    cached,
                    outputs,
                    reasoning,
                    factor,
                    f"{usd:.6f}",
                    f"{usd * runs:.2f}",
                    f"{usd * runs / model.go:.2%}",
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=int, choices=OUTPUT_K, help="print trial YAML")
    args = parser.parse_args()
    if args.config:
        print(candidate(args.config), end="")
    else:
        estimates()
