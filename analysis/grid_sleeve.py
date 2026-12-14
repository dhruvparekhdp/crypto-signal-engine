"""Phase 2: Bounded Futures Grid Sleeve for low-ADX sideways/chop regimes.

Designed to monetize range-bound markets when trend/breakout strategies sit idle,
while enforcing a hard outer stop-loss and automatic breakout exit (no uncapped Martingale).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta


@dataclass
class GridLot:
    level_idx: int
    entry_price: float
    target_price: float
    qty_inr: float


@dataclass
class ActiveGrid:
    symbol: str
    center: float
    lower: float
    upper: float
    outer_stop_low: float
    outer_stop_high: float
    levels: list[float]
    alloc_inr: float
    opened_at: datetime
    open_lots: list[GridLot] = field(default_factory=list)
    realised_pnl_inr: float = 0.0
    harvests: int = 0
    last_price: float = 0.0


class BoundedGridManager:
    """Manages bounded paper grid ranges for low-ADX chop regimes."""

    def __init__(self, fee_round_trip: float = 0.001) -> None:
        self.fee_round_trip = fee_round_trip
        self.grids: dict[str, ActiveGrid] = {}
        self.cooldown_until: dict[str, datetime] = {}
        self.closed_history: list[dict] = []

    def tick(
        self,
        symbol: str,
        price: float,
        adx: float | None,
        now: datetime,
        *,
        adx_max: float = 18.0,
        adx_exit: float = 22.0,
        band_pct: float = 0.03,
        outer_stop_pct: float = 0.015,
        n_levels: int = 6,
        alloc_inr: float = 150.0,
    ) -> dict | None:
        """Advance grid state on a price tick. Returns an event dict if opened/harvested/closed."""
        sym = symbol.lower()
        if price <= 0:
            return None

        cd = self.cooldown_until.get(sym)
        if cd is not None and now < cd:
            return None

        grid = self.grids.get(sym)
        if grid is None:
            if adx is None or adx >= adx_max:
                return None
            lower = price * (1.0 - band_pct)
            upper = price * (1.0 + band_pct)
            step = (upper - lower) / max(n_levels, 2)
            levels = [lower + i * step for i in range(max(n_levels, 2) + 1)]
            self.grids[sym] = ActiveGrid(
                symbol=sym,
                center=price,
                lower=lower,
                upper=upper,
                outer_stop_low=lower * (1.0 - outer_stop_pct),
                outer_stop_high=upper * (1.0 + outer_stop_pct),
                levels=levels,
                alloc_inr=alloc_inr,
                opened_at=now,
                last_price=price,
            )
            return {"event": "grid_opened", "symbol": sym, "lower": lower, "upper": upper, "adx": adx}

        # 1. Hard outer stop-loss check (protects against sudden trend breakout)
        if price <= grid.outer_stop_low or price >= grid.outer_stop_high:
            pnl = grid.realised_pnl_inr + self._unrealised(grid, price)
            self._close_grid(sym, price, now, "outer_stop", pnl)
            self.cooldown_until[sym] = now + timedelta(hours=12)
            return {"event": "grid_outer_stop", "symbol": sym, "price": price, "pnl_inr": round(pnl, 2)}

        # 2. Breakout regime exit (ADX expansion -> hand back to trend book)
        if adx is not None and adx >= adx_exit:
            pnl = grid.realised_pnl_inr + self._unrealised(grid, price)
            self._close_grid(sym, price, now, "adx_breakout", pnl)
            return {"event": "grid_breakout_exit", "symbol": sym, "adx": adx, "pnl_inr": round(pnl, 2)}

        # 3. Harvest existing lots whose target level was reached
        harvested_now = 0.0
        remaining: list[GridLot] = []
        for lot in grid.open_lots:
            if price >= lot.target_price:
                gross = lot.qty_inr * ((lot.target_price - lot.entry_price) / lot.entry_price)
                net = gross - lot.qty_inr * self.fee_round_trip
                grid.realised_pnl_inr += net
                grid.harvests += 1
                harvested_now += net
            else:
                remaining.append(lot)
        grid.open_lots = remaining

        # 4. Open a grid buy lot on any lower level crossed since last_price
        held_idxs = {lot.level_idx for lot in grid.open_lots}
        step = grid.levels[1] - grid.levels[0]
        for idx, lvl in enumerate(grid.levels[:-1]):
            if lvl < grid.center and idx not in held_idxs and price <= lvl < grid.last_price:
                grid.open_lots.append(
                    GridLot(
                        level_idx=idx,
                        entry_price=lvl,
                        target_price=lvl + step,
                        qty_inr=grid.alloc_inr,
                    )
                )
        grid.last_price = price
        if harvested_now != 0.0:
            return {"event": "grid_harvest", "symbol": sym, "net_inr": round(harvested_now, 2)}
        return None

    @staticmethod
    def _unrealised(grid: ActiveGrid, price: float) -> float:
        return sum(
            lot.qty_inr * ((price - lot.entry_price) / lot.entry_price)
            for lot in grid.open_lots
        )

    def _close_grid(self, sym: str, price: float, now: datetime, reason: str, total_pnl: float) -> None:
        grid = self.grids.pop(sym, None)
        if grid is None:
            return
        self.closed_history.append({
            "symbol": sym,
            "reason": reason,
            "center": round(grid.center, 4),
            "close_price": round(price, 4),
            "harvests": grid.harvests,
            "pnl_inr": round(total_pnl, 2),
            "closed_at": now.isoformat(),
        })
        self.closed_history = self.closed_history[-50:]

    def status(self, marks: dict[str, float] | None = None) -> dict:
        marks = marks or {}
        active = []
        for sym, g in self.grids.items():
            px = float(marks.get(sym.upper()) or marks.get(sym) or g.last_price or g.center)
            active.append({
                "symbol": sym,
                "center": round(g.center, 4),
                "lower": round(g.lower, 4),
                "upper": round(g.upper, 4),
                "outer_stop_low": round(g.outer_stop_low, 4),
                "outer_stop_high": round(g.outer_stop_high, 4),
                "open_lots": len(g.open_lots),
                "harvests": g.harvests,
                "realised_pnl_inr": round(g.realised_pnl_inr, 2),
                "unrealised_pnl_inr": round(self._unrealised(g, px), 2),
                "opened_at": g.opened_at.isoformat(),
            })
        return {
            "active": active,
            "closed_recent": self.closed_history[-10:],
            "total_realised_inr": round(sum(x["pnl_inr"] for x in self.closed_history) + sum(g.realised_pnl_inr for g in self.grids.values()), 2),
        }
