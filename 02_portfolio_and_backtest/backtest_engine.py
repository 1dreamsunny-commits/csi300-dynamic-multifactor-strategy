"""统一22资产自融资回测引擎：含停牌、涨跌停拦截、开盘差额成交与费率核算。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import csv
import math
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from fundamental_factors import DEFAULT_DATA_ROOT, require_valid_date

STAMP_DUTY_CUT_DATE = "20230828"


@dataclass(frozen=True)
class CostConfig:

    commission_rate: float = 0.0003
    slippage_rate: float = 0.0005
    stamp_duty_before_cut: float = 0.0010
    stamp_duty_from_cut: float = 0.0005
    stamp_duty_cut_date: str = STAMP_DUTY_CUT_DATE
    enforce_limit_rules: bool = True
    enforce_suspend_rules: bool = True
    limit_tolerance: float = 1e-6
    etf_codes: tuple[str, ...] = ("511010.SH", "518880.SH")
    etf_commission_rate: float = 0.0001
    etf_slippage_rate: float = 0.0005

    def rates_for(self, code: str, trade_date: str) -> tuple[float, float, float]:
        if code in self.etf_codes:
            return self.etf_commission_rate, self.etf_slippage_rate, 0.0
        return self.commission_rate, self.slippage_rate, self.stamp_duty_rate(trade_date)

    def buy_cost_rate(self) -> float:
        return self.commission_rate + self.slippage_rate

    def stamp_duty_rate(self, trade_date: str) -> float:
        d = require_valid_date(trade_date, "trade_date")
        return self.stamp_duty_before_cut if d < self.stamp_duty_cut_date else self.stamp_duty_from_cut

    def sell_cost_rate(self, trade_date: str) -> float:
        return self.commission_rate + self.slippage_rate + self.stamp_duty_rate(trade_date)


@dataclass(frozen=True)
class QuoteBar:

    trade_date: str
    raw_open: float
    raw_close: float
    adj_factor: float
    adj_open: float
    adj_close: float
    vol: float


class MarketDataAdapter:

    def __init__(
        self,
        bars_by_code: Mapping[str, Mapping[str, QuoteBar]],
        limits_by_code: Mapping[str, Mapping[str, tuple[float, float]]] | None = None,
        suspended_by_code: Mapping[str, set[str]] | None = None,
        source_file_counts: Mapping[str, int] | None = None,
    ) -> None:
        self._bars: dict[str, tuple[list[str], dict[str, QuoteBar]]] = {}
        for code, by_date in bars_by_code.items():
            d = dict(by_date)
            self._bars[code] = (sorted(d), d)
        self._limits: dict[str, dict[str, tuple[float, float]]] = {
            c: dict(v) for c, v in (limits_by_code or {}).items()
        }
        self._suspended: dict[str, set[str]] = {
            c: set(v) for c, v in (suspended_by_code or {}).items()
        }
        self.source_file_counts = dict(source_file_counts or {})
        self._file_coverage: dict[str, dict[int, set[str]]] | None = None

    @classmethod
    def from_csi300_root(
        cls,
        stock_codes: Iterable[str],
        *,
        data_root: Path | str = DEFAULT_DATA_ROOT,
        min_year: int = 2015,
        max_year: int = 2025,
    ) -> "MarketDataAdapter":
        root = Path(data_root)
        bars_by_code: dict[str, dict[str, QuoteBar]] = {}
        limits_by_code: dict[str, dict[str, tuple[float, float]]] = {}
        suspended_by_code: dict[str, set[str]] = {}
        counts = {"daily": 0, "adj_factor": 0, "stk_limit": 0, "suspend_d": 0}
        coverage: dict[str, dict[int, set[str]]] = {}

        for code in sorted(set(stock_codes)):
            coverage[code] = {}
            daily: dict[str, dict[str, str]] = {}
            adj: dict[str, dict[str, str]] = {}
            for kind, dest in (("daily", daily), ("adj_factor", adj)):
                folder = root / kind / code
                if not folder.exists():
                    continue
                for path in sorted(folder.glob("*.csv")):
                    year_prefix = path.name[:4]
                    if year_prefix.isdigit() and not (min_year <= int(year_prefix) <= max_year):
                        continue
                    counts[kind] += 1
                    if year_prefix.isdigit():
                        coverage[code].setdefault(int(year_prefix), set()).add(kind)
                    with path.open(encoding="utf-8-sig", newline="") as f:
                        for r in csv.DictReader(f):
                            if r.get("ts_code") != code:
                                raise ValueError(f"Stock code mismatch in {path}: {r.get('ts_code')} != {code}")
                            d = require_valid_date(r.get("trade_date", ""), "trade_date")
                            if d in dest and dest[d] != r:
                                raise ValueError(f"Conflicting {kind} row: {code} {d}")
                            dest[d] = r

            code_bars: dict[str, QuoteBar] = {}
            for d, r in daily.items():
                a = adj.get(d)
                if not a:
                    continue
                try:
                    op = float(r["open"])
                    cl = float(r["close"])
                    vol = float(r["vol"])
                    fac = float(a["adj_factor"])
                except (KeyError, ValueError, TypeError):
                    continue
                if all(math.isfinite(v) and v > 0.0 for v in (op, cl, vol, fac)):
                    code_bars[d] = QuoteBar(
                        trade_date=d,
                        raw_open=op,
                        raw_close=cl,
                        adj_factor=fac,
                        adj_open=op * fac,
                        adj_close=cl * fac,
                        vol=vol,
                    )
            bars_by_code[code] = code_bars

            lim_folder = root / "trading" / "stk_limit" / code
            code_limits: dict[str, tuple[float, float]] = {}
            if lim_folder.exists():
                for path in sorted(lim_folder.glob("*.csv")):
                    counts["stk_limit"] += 1
                    with path.open(encoding="utf-8-sig", newline="") as f:
                        for r in csv.DictReader(f):
                            if r.get("ts_code") != code:
                                raise ValueError(f"Stock code mismatch in {path}")
                            d = require_valid_date(r.get("trade_date", ""), "trade_date")
                            try:
                                up = float(r["up_limit"])
                                dn = float(r["down_limit"])
                            except (KeyError, ValueError, TypeError):
                                continue
                            if math.isfinite(up) and math.isfinite(dn) and up > 0 and dn > 0:
                                code_limits[d] = (up, dn)
            limits_by_code[code] = code_limits

            susp_folder = root / "trading" / "suspend_d" / code
            code_susp: set[str] = set()
            if susp_folder.exists():
                for path in sorted(susp_folder.glob("*.csv")):
                    counts["suspend_d"] += 1
                    with path.open(encoding="utf-8-sig", newline="") as f:
                        for r in csv.DictReader(f):
                            if r.get("ts_code") != code:
                                raise ValueError(f"Stock code mismatch in {path}")
                            d = require_valid_date(r.get("trade_date", ""), "trade_date")
                            s_type = str(r.get("suspend_type", "")).strip().upper()
                            s_timing = str(r.get("suspend_timing", "")).strip()
                            if s_type == "S" and not s_timing:
                                code_susp.add(d)
            suspended_by_code[code] = code_susp

        result = cls(bars_by_code, limits_by_code, suspended_by_code, counts)
        result._file_coverage = coverage
        return result

    def mark(self, code: str, date: str, field: str = "close") -> tuple[float | None, str | None, bool, QuoteBar | None]:
        entry = self._bars.get(code)
        if not entry:
            return None, None, False, None
        dates, records = entry
        bar = records.get(date)
        if bar is not None:
            price = bar.adj_open if field == "open" else bar.adj_close
            return price, date, True, bar
        if self._file_coverage is not None and date not in self._suspended.get(code, set()):
            available = self._file_coverage.get(code, {}).get(int(date[:4]), set())
            missing = {'daily', 'adj_factor'} - available
            if missing:
                raise ValueError(
                    f'missing_source_coverage: {code} {date} missing {sorted(missing)}; '
                    'data absence is not evidence of suspension; restore verified exit quotes before continuing'
                )
        idx = bisect_right(dates, date) - 1
        if idx < 0:
            return None, None, False, None
        old_date = dates[idx]
        return records[old_date].adj_close, old_date, False, None

    def tradability_at_open(
        self,
        code: str,
        date: str,
        cost_cfg: CostConfig,
    ) -> tuple[bool, bool, str, bool]:
        price, _, is_fresh, bar = self.mark(code, date, "open")
        if not is_fresh or bar is None or price is None:
            return False, False, "no_valid_quote", False
        if cost_cfg.enforce_suspend_rules and date in self._suspended.get(code, set()):
            return False, False, "suspended_full_day", False
        lim = self._limits.get(code, {}).get(date)
        if not cost_cfg.enforce_limit_rules:
            return True, True, "ok", lim is not None
        if lim is None:
            return True, True, "ok_no_limit_record", False
        up_limit, down_limit = lim
        can_buy = not (bar.raw_open >= up_limit - cost_cfg.limit_tolerance)
        can_sell = not (bar.raw_open <= down_limit + cost_cfg.limit_tolerance)
        if not can_buy and not can_sell:
            return False, False, "limit_both_blocked", True
        if not can_buy:
            return False, True, "limit_up_at_open", True
        if not can_sell:
            return True, False, "limit_down_at_open", True
        return True, True, "ok", True


def rebalance_step(
    positions: Mapping[str, float],
    cash: float,
    target_account_weights: Mapping[str, float],
    market: MarketDataAdapter,
    exec_date: str,
    cost_cfg: CostConfig,
) -> dict[str, Any]:
    exec_date = require_valid_date(exec_date, "exec_date")
    if cash < -1e-12:
        raise ValueError(f"Negative starting cash on {exec_date}: {cash}")
    cash = max(0.0, float(cash))
    weight_sum = sum(target_account_weights.values())
    if weight_sum < -1e-12 or weight_sum > 1.0 + 1e-9:
        raise ValueError(f"Invalid target_account_weights sum on {exec_date}: {weight_sum}")
    for c, w in target_account_weights.items():
        if not math.isfinite(w) or w < 0.0:
            raise ValueError(f"Invalid target weight for {c} on {exec_date}: {w}")

    all_codes = sorted(set(positions) | set(target_account_weights))
    marks: dict[str, float] = {}
    can_buy: dict[str, bool] = {}
    can_sell: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    limit_available: dict[str, bool] = {}
    stale_marks: list[dict[str, Any]] = []

    for c in all_codes:
        price, mark_date, is_fresh, _ = market.mark(c, exec_date, "open")
        if c in positions and price is None:
            raise ValueError(f"Held stock {c} has no valid or historical price on {exec_date}")
        if price is not None:
            marks[c] = price
        if not is_fresh:
            stale_marks.append(
                {
                    "date": exec_date,
                    "stage": "rebalance",
                    "ts_code": c,
                    "held": c in positions,
                    "target": target_account_weights.get(c, 0.0) > 0.0,
                    "mark_date": mark_date,
                }
            )
        cb, cs, reason, lim_ok = market.tradability_at_open(c, exec_date, cost_cfg)
        can_buy[c] = cb
        can_sell[c] = cs
        reasons[c] = reason
        limit_available[c] = lim_ok

    nav_before = cash + sum(positions[c] * marks[c] for c in positions)
    new_pos = {c: float(q) for c, q in positions.items() if abs(q) > 1e-15}

    trades: list[dict[str, Any]] = []
    blocked_events: list[dict[str, Any]] = []

    cur_cash = cash
    for c in all_codes:
        cur_val = new_pos.get(c, 0.0) * marks.get(c, 0.0)
        tgt_val = nav_before * target_account_weights.get(c, 0.0)
        diff_val = tgt_val - cur_val
        if diff_val < -1e-12:
            sell_notional = -diff_val
            if not can_sell[c]:
                blocked_events.append(
                    {
                        "date": exec_date,
                        "ts_code": c,
                        "side": "SELL",
                        "reason": reasons[c],
                        "desired_notional": sell_notional,
                        "executed_notional": 0.0,
                    }
                )
                continue
            price = marks[c]
            shares_sold = sell_notional / price
            if tgt_val <= 1e-12:
                shares_sold = new_pos[c]
                sell_notional = shares_sold * price
                new_pos.pop(c, None)
            else:
                new_pos[c] = max(0.0, new_pos[c] - shares_sold)
            comm_rate, slip_rate, stamp_rate = cost_cfg.rates_for(c, exec_date)
            comm = sell_notional * comm_rate
            stamp = sell_notional * stamp_rate
            slip = sell_notional * slip_rate
            total_cost = comm + stamp + slip
            cur_cash += sell_notional - total_cost
            trades.append(
                {
                    "date": exec_date,
                    "ts_code": c,
                    "side": "SELL",
                    "adjusted_units_delta": -shares_sold,
                    "adjusted_price": price,
                    "notional": sell_notional,
                    "signed_notional": -sell_notional,
                    "commission": comm,
                    "stamp_duty": stamp,
                    "slippage": slip,
                    "total_cost": total_cost,
                    "limit_info_available": limit_available[c],
                }
            )

    want_buys: dict[str, float] = {}
    for c in all_codes:
        cur_val = new_pos.get(c, 0.0) * marks.get(c, 0.0)
        tgt_val = nav_before * target_account_weights.get(c, 0.0)
        diff_val = tgt_val - cur_val
        if diff_val > 1e-12:
            if not can_buy[c]:
                blocked_events.append(
                    {
                        "date": exec_date,
                        "ts_code": c,
                        "side": "BUY",
                        "reason": reasons[c],
                        "desired_notional": diff_val,
                        "executed_notional": 0.0,
                    }
                )
                continue
            want_buys[c] = diff_val

    total_want_buy = sum(want_buys.values())
    needed_cash = sum(value * (1.0 + sum(cost_cfg.rates_for(c, exec_date)[:2]))
                      for c, value in want_buys.items())
    scale = 1.0
    if needed_cash > cur_cash and needed_cash > 1e-15:
        scale = max(0.0, cur_cash / needed_cash)

    for c in sorted(want_buys):
        buy_notional = want_buys[c] * scale
        if buy_notional <= 1e-12:
            continue
        price = marks[c]
        shares_bought = buy_notional / price
        comm_rate, slip_rate, _ = cost_cfg.rates_for(c, exec_date)
        comm = buy_notional * comm_rate
        stamp = 0.0
        slip = buy_notional * slip_rate
        total_cost = comm + stamp + slip
        cur_cash -= buy_notional + total_cost
        new_pos[c] = new_pos.get(c, 0.0) + shares_bought
        trades.append(
            {
                "date": exec_date,
                "ts_code": c,
                "side": "BUY",
                "adjusted_units_delta": shares_bought,
                "adjusted_price": price,
                "notional": buy_notional,
                "signed_notional": buy_notional,
                "commission": comm,
                "stamp_duty": stamp,
                "slippage": slip,
                "total_cost": total_cost,
                "limit_info_available": limit_available[c],
            }
        )

    assert cur_cash > -1e-10, f"Cash went negative on {exec_date}: {cur_cash}"
    cur_cash = max(0.0, cur_cash)

    nav_after = cur_cash + sum(new_pos[c] * marks[c] for c in new_pos)
    total_commission = sum(t["commission"] for t in trades)
    total_stamp = sum(t["stamp_duty"] for t in trades)
    total_slip = sum(t["slippage"] for t in trades)
    total_cost = total_commission + total_stamp + total_slip
    assert abs((nav_before - total_cost) - nav_after) < 1e-9, (
        f"NAV identity violated on {exec_date}: before={nav_before}, cost={total_cost}, after={nav_after}"
    )

    buy_notional_sum = sum(t["notional"] for t in trades if t["side"] == "BUY")
    sell_notional_sum = sum(t["notional"] for t in trades if t["side"] == "SELL")

    return {
        "positions": new_pos,
        "cash": cur_cash,
        "nav_before": nav_before,
        "nav_after": nav_after,
        "buy_notional": buy_notional_sum,
        "sell_notional": sell_notional_sum,
        "two_way_notional": buy_notional_sum + sell_notional_sum,
        "two_way_turnover_ratio": (buy_notional_sum + sell_notional_sum) / nav_before if nav_before > 0 else 0.0,
        "commission": total_commission,
        "stamp_duty": total_stamp,
        "slippage": total_slip,
        "total_cost": total_cost,
        "buy_scale_factor": scale,
        "trades": trades,
        "blocked_events": blocked_events,
        "stale_marks": stale_marks,
    }


def run_backtest(
    rebalance_schedule: Sequence[dict[str, Any]],
    market: MarketDataAdapter,
    calendar: Sequence[str],
    cost_cfg: CostConfig,
    *,
    initial_nav: float = 1.0,
    initial_positions: Mapping[str, float] | None = None,
    initial_cash: float | None = None,
) -> dict[str, Any]:
    if not rebalance_schedule:
        raise ValueError("Empty rebalance_schedule")
    cal_sorted = sorted(set(calendar))

    positions: dict[str, float] = dict(initial_positions or {})
    cash = float(initial_nav) if initial_cash is None else float(initial_cash)
    if positions and initial_cash is None:
        raise ValueError('Resuming positions requires explicit initial_cash and previous-close initial_nav')
    if cash < 0 or any(not math.isfinite(q) or q < 0 for q in positions.values()):
        raise ValueError('Invalid resumed account state')
    prev_month_nav = float(initial_nav)

    daily_nav_rows: list[dict[str, Any]] = []
    monthly_rows: list[dict[str, Any]] = []
    all_trades: list[dict[str, Any]] = []
    all_holdings: list[dict[str, Any]] = []
    all_blocked: list[dict[str, Any]] = []
    all_stale: list[dict[str, Any]] = []

    for idx, step in enumerate(rebalance_schedule):
        exec_date = require_valid_date(step["exec_date"], "exec_date")
        end_date = require_valid_date(step["end_date"], "end_date")
        ret_month = str(step["return_month"])
        exposure = float(step.get("exposure", 1.0))
        if not (0.0 <= exposure <= 1.0):
            raise ValueError(f"Exposure C_t out of [0, 1] on {exec_date}: {exposure}")
        target_account_weights = {c: exposure * float(w) for c, w in step["targets"].items() if float(w) > 0.0}

        res = rebalance_step(positions, cash, target_account_weights, market, exec_date, cost_cfg)
        positions = res["positions"]
        cash = res["cash"]

        for t in res["trades"]:
            t["return_month"] = ret_month
            all_trades.append(t)
        for b in res["blocked_events"]:
            b["return_month"] = ret_month
            all_blocked.append(b)
        for s in res["stale_marks"]:
            s["return_month"] = ret_month
            all_stale.append(s)

        next_exec = require_valid_date(rebalance_schedule[idx + 1]["exec_date"], "exec_date") if idx + 1 < len(rebalance_schedule) else None
        i0 = bisect_right(cal_sorted, exec_date) - 1
        assert i0 >= 0 and cal_sorted[i0] == exec_date, f"exec_date {exec_date} not in calendar"
        i1 = bisect_right(cal_sorted, end_date) - 1
        assert i1 >= i0 and cal_sorted[i1] == end_date, f"end_date {end_date} not in calendar"
        if next_exec is not None:
            assert end_date < next_exec, f"Overlapping periods: {end_date} >= {next_exec}"

        month_end_nav = None
        for d in cal_sorted[i0 : i1 + 1]:
            stock_val = 0.0
            for c, q in positions.items():
                p, mark_date, is_fresh, _ = market.mark(c, d, "close")
                assert p is not None, f"Missing close price for held {c} on {d}"
                stock_val += q * p
                if d == end_date:
                    all_holdings.append(
                        {
                            "return_month": ret_month,
                            "date": d,
                            "ts_code": c,
                            "adjusted_units": q,
                            "adjusted_price": p,
                            "value": q * p,
                            "mark_date": mark_date,
                            "fresh": is_fresh,
                        }
                    )
                    if not is_fresh:
                        all_stale.append(
                            {
                                "return_month": ret_month,
                                "date": d,
                                "stage": "valuation",
                                "ts_code": c,
                                "held": True,
                                "target": c in target_account_weights,
                                "mark_date": mark_date,
                            }
                        )
            nav_d = cash + stock_val
            daily_nav_rows.append(
                {
                    "date": d,
                    "return_month": ret_month,
                    "nav": nav_d,
                    "stock_value": stock_val,
                    "cash": cash,
                    "stock_weight": stock_val / nav_d if nav_d > 0 else 0.0,
                    "cash_weight": cash / nav_d if nav_d > 0 else 0.0,
                    "held_count": len(positions),
                }
            )
            if d == end_date:
                month_end_nav = nav_d

        assert month_end_nav is not None
        monthly_return = month_end_nav / prev_month_nav - 1.0
        monthly_rows.append(
            {
                "return_month": ret_month,
                "exec_date": exec_date,
                "end_date": end_date,
                "target_exposure": exposure,
                "nav_before_rebalance": res["nav_before"],
                "nav_after_rebalance": res["nav_after"],
                "month_end_nav": month_end_nav,
                "monthly_return": monthly_return,
                "cash": cash,
                "stock_weight_end": (month_end_nav - cash) / month_end_nav if month_end_nav > 0 else 0.0,
                "held_count": len(positions),
                "buy_notional": res["buy_notional"],
                "sell_notional": res["sell_notional"],
                "two_way_notional": res["two_way_notional"],
                "two_way_turnover_ratio": res["two_way_turnover_ratio"],
                "commission": res["commission"],
                "stamp_duty": res["stamp_duty"],
                "slippage": res["slippage"],
                "total_cost": res["total_cost"],
                "buy_scale_factor": res["buy_scale_factor"],
                "blocked_count": len(res["blocked_events"]),
            }
        )
        prev_month_nav = month_end_nav

    return {
        "daily_nav": daily_nav_rows,
        "monthly": monthly_rows,
        "trades": all_trades,
        "holdings": all_holdings,
        "blocked_events": all_blocked,
        "stale_marks": all_stale,
    }


def compute_metrics(
    monthly_rows: Sequence[Mapping[str, Any]],
    daily_nav_rows: Sequence[Mapping[str, Any]],
    *,
    initial_nav: float = 1.0,
) -> dict[str, float]:
    m_rets = [float(r["monthly_return"]) for r in monthly_rows]
    n_months = len(m_rets)
    total_return = math.prod(1.0 + r for r in m_rets) - 1.0
    ann_return = (1.0 + total_return) ** (12.0 / n_months) - 1.0 if n_months > 0 else 0.0

    mean_m = sum(m_rets) / n_months
    var_m = sum((r - mean_m) ** 2 for r in m_rets) / (n_months - 1) if n_months > 1 else 0.0
    ann_vol_monthly = math.sqrt(var_m) * math.sqrt(12.0)
    sharpe_monthly = (mean_m * 12.0) / ann_vol_monthly if ann_vol_monthly > 0 else 0.0

    peak_m = float(initial_nav)
    mdd_monthly = 0.0
    wealth_m = float(initial_nav)
    for r in m_rets:
        wealth_m *= 1.0 + r
        peak_m = max(peak_m, wealth_m)
        mdd_monthly = min(mdd_monthly, wealth_m / peak_m - 1.0)

    navs = [float(initial_nav)] + [float(r["nav"]) for r in daily_nav_rows]
    d_rets = [b / a - 1.0 for a, b in zip(navs, navs[1:])]
    n_days = len(d_rets)
    mean_d = sum(d_rets) / n_days if n_days > 0 else 0.0
    var_d = sum((r - mean_d) ** 2 for r in d_rets) / (n_days - 1) if n_days > 1 else 0.0
    ann_vol_daily = math.sqrt(var_d) * math.sqrt(252.0)
    sharpe_daily = (mean_d * 252.0) / ann_vol_daily if ann_vol_daily > 0 else 0.0

    peak_d = float(initial_nav)
    mdd_daily = 0.0
    for nv in navs[1:]:
        peak_d = max(peak_d, nv)
        mdd_daily = min(mdd_daily, nv / peak_d - 1.0)

    avg_two_way_turnover = sum(float(r["two_way_turnover_ratio"]) for r in monthly_rows) / n_months
    total_commission = sum(float(r["commission"]) for r in monthly_rows)
    total_stamp = sum(float(r["stamp_duty"]) for r in monthly_rows)
    total_slip = sum(float(r["slippage"]) for r in monthly_rows)
    total_cost = sum(float(r["total_cost"]) for r in monthly_rows)
    total_blocked = sum(int(r["blocked_count"]) for r in monthly_rows)

    return {
        "months": n_months,
        "days": n_days,
        "total_return": total_return,
        "annualized_return": ann_return,
        "annualized_vol_daily": ann_vol_daily,
        "annualized_vol_monthly": ann_vol_monthly,
        "sharpe_daily": sharpe_daily,
        "sharpe_monthly": sharpe_monthly,
        "max_drawdown_daily": mdd_daily,
        "max_drawdown_monthly": mdd_monthly,
        "avg_monthly_two_way_turnover": avg_two_way_turnover,
        "total_commission": total_commission,
        "total_stamp_duty": total_stamp,
        "total_slippage": total_slip,
        "total_cost_nav_units": total_cost,
        "total_blocked_events": total_blocked,
    }
