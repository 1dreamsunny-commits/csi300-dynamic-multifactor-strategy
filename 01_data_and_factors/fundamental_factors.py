"""基础数据与财报处理模块：交易日历、公告日校验与 TTM 财报口径计算。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import bisect
import csv
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Sequence

DEFAULT_DATA_ROOT = Path("D:/spyder/data/csi300")
DEFAULT_CALENDAR_PATH = Path("D:/spyder/data/trade_calendar.csv")

VALID_QUARTER_SUFFIXES = ("0331", "0630", "0930", "1231")
ALLOWED_CURRENCIES = {"", "CNY", "RMB", "元", "人民币"}
ALLOWED_UNITS = {"", "YUAN", "元", "1"}

INCOME_PROFIT_FIELD = "n_income_attr_p"
BALANCE_EQUITY_FIELD = "total_hldr_eqy_exc_min_int"


def normalize_date(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    cleaned = text.replace("-", "").replace("/", "")
    if len(cleaned) != 8 or not cleaned.isdigit():
        return None
    try:
        datetime.strptime(cleaned, "%Y%m%d")
    except ValueError:
        return None
    return cleaned


def require_valid_date(value: str, name: str = "formation_date") -> str:
    normalized = normalize_date(value)
    if normalized is None:
        raise ValueError(f"Invalid {name}: {value!r}")
    return normalized


def is_valid_quarter_end(period: str | None) -> bool:
    normalized = normalize_date(period)
    return normalized is not None and normalized[4:] in VALID_QUARTER_SUFFIXES


def previous_year_period(period: str) -> str:
    return f"{int(period[:4]) - 1:04d}{period[4:]}"


def previous_annual_period(period: str) -> str:
    return f"{int(period[:4]) - 1:04d}1231"


def calendar_days_between(later_yyyymmdd: str, earlier_yyyymmdd: str) -> int:
    d1 = datetime.strptime(later_yyyymmdd, "%Y%m%d").date()
    d0 = datetime.strptime(earlier_yyyymmdd, "%Y%m%d").date()
    return (d1 - d0).days


def _parse_decimal(raw: Any) -> tuple[str, Decimal | None]:
    if raw is None:
        return "missing_value", None
    text = str(raw).strip()
    if not text:
        return "missing_value", None
    try:
        val = Decimal(text)
    except InvalidOperation:
        return "nonfinite_value", None
    if not val.is_finite():
        return "nonfinite_value", None
    return "ok", val


def _check_currency_and_unit(row: dict[str, Any]) -> bool:
    for key in ("currency", "curr_type", "currency_type"):
        if key in row and row[key] is not None:
            val = str(row[key]).strip().upper()
            if val not in ALLOWED_CURRENCIES:
                return False
    for key in ("unit", "amount_unit"):
        if key in row and row[key] is not None:
            val = str(row[key]).strip().upper()
            if val not in ALLOWED_UNITS:
                return False
    return True


def load_market_calendar(calendar_path: Path | str = DEFAULT_CALENDAR_PATH) -> list[str]:
    path = Path(calendar_path)
    root_calendar = DEFAULT_DATA_ROOT / 'reference' / 'market_open_dates.csv'
    if path == DEFAULT_CALENDAR_PATH and root_calendar.exists():
        path = root_calendar
    if not path.exists():
        raise FileNotFoundError(f"Market calendar not found: {path}")
    dates: set[str] = set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        date_col = None
        if reader.fieldnames:
            for candidate in ("date", "trade_date", "cal_date"):
                if candidate in reader.fieldnames:
                    date_col = candidate
                    break
        if date_col is None:
            raise ValueError(f"No recognized date column in calendar: {path}")
        for row in reader:
            if 'is_open' in row:
                flag = str(row['is_open']).strip()
                if flag not in ('0', '1'):
                    raise ValueError('Invalid is_open flag in market calendar')
                if flag == '0':
                    continue
            d = normalize_date(row.get(date_col))
            if d is not None:
                dates.add(d)
    if not dates:
        raise ValueError(f"Market calendar is empty: {path}")
    return sorted(dates)


def compute_disclosure_and_available_date(
    row: dict[str, Any],
    calendar: Sequence[str],
) -> tuple[str | None, str | None]:
    valid_dates = [
        d for d in (normalize_date(row.get("ann_date")), normalize_date(row.get("f_ann_date")))
        if d is not None
    ]
    if not valid_dates:
        return None, None
    disclosure_date = max(valid_dates)
    if disclosure_date < calendar[0]:
        raise ValueError(
            f"Market calendar (starts {calendar[0]}) does not cover disclosure_date {disclosure_date}"
        )
    pos = bisect.bisect_right(calendar, disclosure_date)
    available_date = calendar[pos] if pos < len(calendar) else None
    return disclosure_date, available_date


@dataclass(frozen=True)
class IndexedStatementRow:

    end_date: str
    disclosure_date: str
    available_date: str
    value_status: str
    value_yuan: Decimal | None
    currency_unit_ok: bool
    update_flag: str
    source_file: str


@dataclass(frozen=True)
class PeriodSelection:

    status: str
    period: str
    value_yuan: Decimal | None = None
    disclosure_date: str | None = None
    available_date: str | None = None
    same_value_rows: int = 0
    conflict_values: tuple[str, ...] = ()
    source_file: str | None = None


def index_statement_rows(
    raw_rows: Iterable[dict[str, Any]],
    field: str,
    calendar: Sequence[str],
    source_file: str = "",
) -> dict[str, list[IndexedStatementRow]]:
    by_period: dict[str, list[IndexedStatementRow]] = {}
    for row in raw_rows:
        if str(row.get("report_type", "")).strip() != "1":
            continue
        end_date = normalize_date(row.get("end_date"))
        if end_date is None or end_date[4:] not in VALID_QUARTER_SUFFIXES:
            continue
        disclosure_date, available_date = compute_disclosure_and_available_date(row, calendar)
        if disclosure_date is None or available_date is None:
            continue
        value_status, value_yuan = _parse_decimal(row.get(field))
        indexed = IndexedStatementRow(
            end_date=end_date,
            disclosure_date=disclosure_date,
            available_date=available_date,
            value_status=value_status,
            value_yuan=value_yuan,
            currency_unit_ok=_check_currency_and_unit(row),
            update_flag=str(row.get("update_flag", "")).strip(),
            source_file=source_file,
        )
        by_period.setdefault(end_date, []).append(indexed)
    return by_period


def select_period_field(
    indexed_by_period: dict[str, list[IndexedStatementRow]],
    period: str,
    formation_date: str,
) -> PeriodSelection:
    candidates = indexed_by_period.get(period, [])
    eligible = [r for r in candidates if r.available_date <= formation_date]
    if not eligible:
        return PeriodSelection(status="missing_report", period=period)

    latest_disclosure = max(r.disclosure_date for r in eligible)
    group = [r for r in eligible if r.disclosure_date == latest_disclosure]
    avail_date = group[0].available_date
    src_file = group[0].source_file

    if any(not r.currency_unit_ok for r in group):
        return PeriodSelection(
            status="currency_unit_error",
            period=period,
            disclosure_date=latest_disclosure,
            available_date=avail_date,
            same_value_rows=len(group),
            source_file=src_file,
        )

    if any(r.value_status == "nonfinite_value" for r in group):
        return PeriodSelection(
            status="nonfinite_value",
            period=period,
            disclosure_date=latest_disclosure,
            available_date=avail_date,
            same_value_rows=len(group),
            source_file=src_file,
        )

    if any(r.value_status == "missing_value" for r in group):
        return PeriodSelection(
            status="missing_value",
            period=period,
            disclosure_date=latest_disclosure,
            available_date=avail_date,
            same_value_rows=len(group),
            source_file=src_file,
        )

    unique_values = {r.value_yuan for r in group if r.value_yuan is not None}
    if len(unique_values) > 1:
        sorted_conflict = tuple(str(v) for v in sorted(unique_values))
        return PeriodSelection(
            status="ambiguous_conflict",
            period=period,
            disclosure_date=latest_disclosure,
            available_date=avail_date,
            same_value_rows=len(group),
            conflict_values=sorted_conflict,
            source_file=src_file,
        )

    value = next(iter(unique_values))
    return PeriodSelection(
        status="ok",
        period=period,
        value_yuan=value,
        disclosure_date=latest_disclosure,
        available_date=avail_date,
        same_value_rows=len(group),
        source_file=src_file,
    )


def find_latest_available_period(
    indexed_by_period: dict[str, list[IndexedStatementRow]],
    formation_date: str,
) -> str | None:
    available_periods = [
        period
        for period, rows in indexed_by_period.items()
        if any(r.available_date <= formation_date for r in rows)
    ]
    return max(available_periods) if available_periods else None


def _decimal_to_float(val: Decimal | None) -> float | None:
    return float(val) if val is not None else None


class FinancialDataStore:

    def __init__(
        self,
        data_root: Path | str = DEFAULT_DATA_ROOT,
        calendar_path: Path | str = DEFAULT_CALENDAR_PATH,
        calendar: Sequence[str] | None = None,
    ) -> None:
        self.data_root = Path(data_root)
        self.calendar_path = Path(calendar_path)
        root_calendar = self.data_root / 'reference' / 'market_open_dates.csv'
        if self.calendar_path == DEFAULT_CALENDAR_PATH and root_calendar.exists():
            self.calendar_path = root_calendar
        self.calendar: list[str] = (
            sorted(require_valid_date(d, "calendar_date") for d in calendar)
            if calendar is not None
            else load_market_calendar(self.calendar_path)
        )
        self._income_cache: dict[str, dict[str, list[IndexedStatementRow]]] = {}
        self._balance_cache: dict[str, dict[str, list[IndexedStatementRow]]] = {}
        self._income_files: dict[str, str] = {}
        self._balance_files: dict[str, str] = {}
        self._market_cache: dict[str, dict[str, list[dict[str, Any]]]] = {}

    @classmethod
    def from_in_memory_rows(
        cls,
        calendar: Sequence[str],
        income_by_code: dict[str, Iterable[dict[str, Any]]],
        balance_by_code: dict[str, Iterable[dict[str, Any]]] | None = None,
        daily_basic_by_code: dict[str, Iterable[dict[str, Any]]] | None = None,
    ) -> "FinancialDataStore":
        store = cls(data_root=Path("."), calendar_path=Path("."), calendar=calendar)
        balance_map = balance_by_code or {}
        for code, rows in income_by_code.items():
            src = f"in_memory:income/{code}"
            store._income_cache[code] = index_statement_rows(
                rows, INCOME_PROFIT_FIELD, store.calendar, source_file=src
            )
            store._income_files[code] = src
        for code, rows in balance_map.items():
            src = f"in_memory:balancesheet/{code}"
            store._balance_cache[code] = index_statement_rows(
                rows, BALANCE_EQUITY_FIELD, store.calendar, source_file=src
            )
            store._balance_files[code] = src
        for code, rows in (daily_basic_by_code or {}).items():
            by_date: dict[str, list[dict[str, Any]]] = {}
            for raw in rows:
                item = dict(raw, _source_file=f'in_memory:daily_basic/{code}')
                date = require_valid_date(item.get('trade_date', ''), 'trade_date')
                by_date.setdefault(date, []).append(item)
            store._market_cache[code] = by_date
        return store

    def _load_statement_csvs(
        self,
        api: str,
        ts_code: str,
        field: str,
    ) -> tuple[dict[str, list[IndexedStatementRow]], str]:
        stock_dir = self.data_root / "financial" / api / ts_code
        if not stock_dir.exists():
            return {}, ""
        csv_files = sorted(stock_dir.glob("*.csv"))
        if not csv_files:
            return {}, ""
        merged: dict[str, list[IndexedStatementRow]] = {}
        rel_files: list[str] = []
        for csv_path in csv_files:
            rel_path = f"financial/{api}/{ts_code}/{csv_path.name}"
            rel_files.append(rel_path)
            with csv_path.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            indexed = index_statement_rows(rows, field, self.calendar, source_file=rel_path)
            for period, items in indexed.items():
                merged.setdefault(period, []).extend(items)
        return merged, ";".join(rel_files)

    def get_income_index(self, ts_code: str) -> tuple[dict[str, list[IndexedStatementRow]], str]:
        if ts_code not in self._income_cache:
            indexed, src = self._load_statement_csvs("income", ts_code, INCOME_PROFIT_FIELD)
            self._income_cache[ts_code] = indexed
            self._income_files[ts_code] = src
        return self._income_cache[ts_code], self._income_files[ts_code]

    def get_balance_index(self, ts_code: str) -> tuple[dict[str, list[IndexedStatementRow]], str]:
        if ts_code not in self._balance_cache:
            indexed, src = self._load_statement_csvs("balancesheet", ts_code, BALANCE_EQUITY_FIELD)
            self._balance_cache[ts_code] = indexed
            self._balance_files[ts_code] = src
        return self._balance_cache[ts_code], self._balance_files[ts_code]

    def preload(self, stock_codes: Iterable[str]) -> None:
        for code in stock_codes:
            self.get_income_index(code)
            self.get_balance_index(code)

    def compute_ttm_profit_for_stock(
        self,
        formation_date: str,
        ts_code: str,
    ) -> dict[str, Any]:
        fdate = require_valid_date(formation_date, "formation_date")
        income_index, income_src = self.get_income_index(ts_code)
        latest_q = find_latest_available_period(income_index, fdate)

        base: dict[str, Any] = {
            "formation_date": fdate,
            "ts_code": ts_code,
            "report_period": latest_q,
            "report_age_calendar_days": (
                calendar_days_between(fdate, latest_q) if latest_q is not None else None
            ),
            "profit_ttm_yuan": None,
            "profit_ttm_decimal": None,
            "profit_status": "missing",
            "profit_missing_reason": "",
            "income_q_period": latest_q,
            "income_q_disclosure_date": None,
            "income_q_available_date": None,
            "income_q_value_yuan": None,
            "income_q_status": "missing_report",
            "income_prev_annual_period": None,
            "income_prev_annual_disclosure_date": None,
            "income_prev_annual_available_date": None,
            "income_prev_annual_value_yuan": None,
            "income_prev_annual_status": None,
            "income_prev_same_period": None,
            "income_prev_same_disclosure_date": None,
            "income_prev_same_available_date": None,
            "income_prev_same_value_yuan": None,
            "income_prev_same_status": None,
            "income_source_file": income_src or None,
        }

        if latest_q is None:
            base["profit_missing_reason"] = "no_available_income_report"
            return base

        sel_q = select_period_field(income_index, latest_q, fdate)
        base.update(
            {
                "income_q_period": sel_q.period,
                "income_q_disclosure_date": sel_q.disclosure_date,
                "income_q_available_date": sel_q.available_date,
                "income_q_value_yuan": _decimal_to_float(sel_q.value_yuan),
                "income_q_status": sel_q.status,
            }
        )
        if sel_q.source_file:
            base["income_source_file"] = sel_q.source_file

        if latest_q.endswith("1231"):
            if sel_q.status == "ok" and sel_q.value_yuan is not None:
                base["profit_ttm_decimal"] = sel_q.value_yuan
                base["profit_ttm_yuan"] = float(sel_q.value_yuan)
                base["profit_status"] = "ok"
                base["profit_missing_reason"] = ""
            else:
                base["profit_missing_reason"] = f"income_q_{sel_q.status}"
            return base

        prev_annual_p = previous_annual_period(latest_q)
        prev_same_p = previous_year_period(latest_q)
        sel_prev_annual = select_period_field(income_index, prev_annual_p, fdate)
        sel_prev_same = select_period_field(income_index, prev_same_p, fdate)

        base.update(
            {
                "income_prev_annual_period": sel_prev_annual.period,
                "income_prev_annual_disclosure_date": sel_prev_annual.disclosure_date,
                "income_prev_annual_available_date": sel_prev_annual.available_date,
                "income_prev_annual_value_yuan": _decimal_to_float(sel_prev_annual.value_yuan),
                "income_prev_annual_status": sel_prev_annual.status,
                "income_prev_same_period": sel_prev_same.period,
                "income_prev_same_disclosure_date": sel_prev_same.disclosure_date,
                "income_prev_same_available_date": sel_prev_same.available_date,
                "income_prev_same_value_yuan": _decimal_to_float(sel_prev_same.value_yuan),
                "income_prev_same_status": sel_prev_same.status,
            }
        )

        reasons: list[str] = []
        if sel_q.status != "ok":
            reasons.append(f"income_q_{sel_q.status}")
        if sel_prev_annual.status != "ok":
            reasons.append(f"income_prev_annual_{sel_prev_annual.status}")
        if sel_prev_same.status != "ok":
            reasons.append(f"income_prev_same_{sel_prev_same.status}")

        if not reasons:
            assert (
                sel_q.value_yuan is not None
                and sel_prev_annual.value_yuan is not None
                and sel_prev_same.value_yuan is not None
            )
            ttm_dec = sel_q.value_yuan + sel_prev_annual.value_yuan - sel_prev_same.value_yuan
            base["profit_ttm_decimal"] = ttm_dec
            base["profit_ttm_yuan"] = float(ttm_dec)
            base["profit_status"] = "ok"
            base["profit_missing_reason"] = ""
        else:
            base["profit_missing_reason"] = ";".join(reasons)

        return base

    def compute_ttm_profit_asof(
        self,
        formation_date: str,
        stock_codes: Sequence[str],
    ) -> list[dict[str, Any]]:
        fdate = require_valid_date(formation_date, "formation_date")
        _validate_unique_stock_codes(stock_codes)
        results: list[dict[str, Any]] = []
        for code in stock_codes:
            row = self.compute_ttm_profit_for_stock(fdate, code)
            row.pop("profit_ttm_decimal", None)
            results.append(row)
        return results

    def compute_roe_for_stock(
        self,
        formation_date: str,
        ts_code: str,
    ) -> dict[str, Any]:
        fdate = require_valid_date(formation_date, "formation_date")
        profit_rec = self.compute_ttm_profit_for_stock(fdate, ts_code)
        profit_ttm_dec: Decimal | None = profit_rec.pop("profit_ttm_decimal")
        latest_q: str | None = profit_rec["report_period"]

        balance_index, balance_src = self.get_balance_index(ts_code)

        row: dict[str, Any] = {
            "formation_date": fdate,
            "ts_code": ts_code,
            "report_period": latest_q,
            "profit_ttm_yuan": profit_rec["profit_ttm_yuan"],
            "equity_end_yuan": None,
            "equity_start_yuan": None,
            "equity_avg_yuan": None,
            "roe_ttm_raw": None,
            "report_age_calendar_days": profit_rec["report_age_calendar_days"],
            "status": "missing",
            "missing_reason": "",
            "profit_status": profit_rec["profit_status"],
            "profit_missing_reason": profit_rec["profit_missing_reason"],
            "income_q_period": profit_rec["income_q_period"],
            "income_q_disclosure_date": profit_rec["income_q_disclosure_date"],
            "income_q_available_date": profit_rec["income_q_available_date"],
            "income_q_value_yuan": profit_rec["income_q_value_yuan"],
            "income_q_status": profit_rec["income_q_status"],
            "income_prev_annual_period": profit_rec["income_prev_annual_period"],
            "income_prev_annual_disclosure_date": profit_rec["income_prev_annual_disclosure_date"],
            "income_prev_annual_available_date": profit_rec["income_prev_annual_available_date"],
            "income_prev_annual_value_yuan": profit_rec["income_prev_annual_value_yuan"],
            "income_prev_annual_status": profit_rec["income_prev_annual_status"],
            "income_prev_same_period": profit_rec["income_prev_same_period"],
            "income_prev_same_disclosure_date": profit_rec["income_prev_same_disclosure_date"],
            "income_prev_same_available_date": profit_rec["income_prev_same_available_date"],
            "income_prev_same_value_yuan": profit_rec["income_prev_same_value_yuan"],
            "income_prev_same_status": profit_rec["income_prev_same_status"],
            "income_source_file": profit_rec["income_source_file"],
            "equity_end_period": None,
            "equity_end_disclosure_date": None,
            "equity_end_available_date": None,
            "equity_end_status": "missing_report",
            "equity_start_period": None,
            "equity_start_disclosure_date": None,
            "equity_start_available_date": None,
            "equity_start_status": "missing_report",
            "balancesheet_source_file": balance_src or None,
        }

        if latest_q is None:
            row["missing_reason"] = "no_available_income_report"
            return row

        eq_end_p = latest_q
        eq_start_p = previous_year_period(latest_q)
        sel_eq_end = select_period_field(balance_index, eq_end_p, fdate)
        sel_eq_start = select_period_field(balance_index, eq_start_p, fdate)

        row.update(
            {
                "equity_end_period": sel_eq_end.period,
                "equity_end_disclosure_date": sel_eq_end.disclosure_date,
                "equity_end_available_date": sel_eq_end.available_date,
                "equity_end_yuan": _decimal_to_float(sel_eq_end.value_yuan),
                "equity_end_status": sel_eq_end.status,
                "equity_start_period": sel_eq_start.period,
                "equity_start_disclosure_date": sel_eq_start.disclosure_date,
                "equity_start_available_date": sel_eq_start.available_date,
                "equity_start_yuan": _decimal_to_float(sel_eq_start.value_yuan),
                "equity_start_status": sel_eq_start.status,
            }
        )
        if sel_eq_end.source_file:
            row["balancesheet_source_file"] = sel_eq_end.source_file
        elif sel_eq_start.source_file:
            row["balancesheet_source_file"] = sel_eq_start.source_file

        reasons: list[str] = []
        if profit_rec["profit_status"] != "ok":
            reasons.append(profit_rec["profit_missing_reason"])

        if sel_eq_end.status != "ok":
            reasons.append(f"equity_end_{sel_eq_end.status}")
        if sel_eq_start.status != "ok":
            reasons.append(f"equity_start_{sel_eq_start.status}")

        if sel_eq_end.status == "ok" and sel_eq_start.status == "ok":
            assert sel_eq_end.value_yuan is not None and sel_eq_start.value_yuan is not None
            eq_avg_dec = (sel_eq_end.value_yuan + sel_eq_start.value_yuan) / Decimal("2")
            row["equity_avg_yuan"] = float(eq_avg_dec)

            if sel_eq_end.value_yuan <= 0:
                reasons.append("equity_end_nonpositive")
            if sel_eq_start.value_yuan <= 0:
                reasons.append("equity_start_nonpositive")

            if not reasons:
                assert profit_ttm_dec is not None
                roe_dec = profit_ttm_dec / eq_avg_dec
                row["roe_ttm_raw"] = float(roe_dec)
                row["status"] = "ok"
                row["missing_reason"] = ""
                return row

        row["status"] = "missing"
        row["missing_reason"] = ";".join(reasons)
        return row

    def compute_ep_asof(self, formation_date: str, stock_codes: Sequence[str]) -> list[dict[str, Any]]:
        return compute_ep_asof(formation_date, stock_codes, store=self)

    def compute_roe_asof(
        self,
        formation_date: str,
        stock_codes: Sequence[str],
    ) -> list[dict[str, Any]]:
        fdate = require_valid_date(formation_date, "formation_date")
        _validate_unique_stock_codes(stock_codes)
        return [self.compute_roe_for_stock(fdate, code) for code in stock_codes]


def _validate_unique_stock_codes(stock_codes: Sequence[str]) -> None:
    seen: set[str] = set()
    duplicates: list[str] = []
    for code in stock_codes:
        if code in seen:
            duplicates.append(code)
        seen.add(code)
    if duplicates:
        raise ValueError(f"Duplicate stock_codes violate unique (formation_date, ts_code) key: {duplicates[:5]}")


_DEFAULT_STORES: dict[tuple[str, str], FinancialDataStore] = {}


def get_default_store(
    data_root: Path | str = DEFAULT_DATA_ROOT,
    calendar_path: Path | str = DEFAULT_CALENDAR_PATH,
) -> FinancialDataStore:
    root_calendar = Path(data_root) / 'reference' / 'market_open_dates.csv'
    if Path(calendar_path) == DEFAULT_CALENDAR_PATH and root_calendar.exists():
        calendar_path = root_calendar
    key = (str(Path(data_root).resolve()), str(Path(calendar_path).resolve()))
    store = _DEFAULT_STORES.get(key)
    if store is None:
        store = FinancialDataStore(data_root=data_root, calendar_path=calendar_path)
        _DEFAULT_STORES[key] = store
    return store


def compute_ttm_profit_asof(
    formation_date: str,
    stock_codes: Sequence[str],
    *,
    store: FinancialDataStore | None = None,
    data_root: Path | str = DEFAULT_DATA_ROOT,
    calendar_path: Path | str = DEFAULT_CALENDAR_PATH,
) -> list[dict[str, Any]]:
    active_store = store if store is not None else get_default_store(data_root, calendar_path)
    return active_store.compute_ttm_profit_asof(formation_date, stock_codes)


def compute_roe_asof(
    formation_date: str,
    stock_codes: Sequence[str],
    *,
    store: FinancialDataStore | None = None,
    data_root: Path | str = DEFAULT_DATA_ROOT,
    calendar_path: Path | str = DEFAULT_CALENDAR_PATH,
) -> list[dict[str, Any]]:
    active_store = store if store is not None else get_default_store(data_root, calendar_path)
    return active_store.compute_roe_asof(formation_date, stock_codes)


def compute_ep_asof(
    formation_date: str,
    stock_codes: Sequence[str],
    *,
    store: FinancialDataStore | None = None,
    data_root: Path | str = DEFAULT_DATA_ROOT,
    calendar_path: Path | str = DEFAULT_CALENDAR_PATH,
) -> list[dict[str, Any]]:
    active = store if store is not None else get_default_store(data_root, calendar_path)
    results = active.compute_ttm_profit_asof(formation_date, stock_codes)
    for row in results:
        code, fdate = row['ts_code'], row['formation_date']
        if code not in active._market_cache:
            by_date: dict[str, list[dict[str, Any]]] = {}
            for path in sorted((active.data_root / 'daily_basic' / code).glob('*.csv')):
                with path.open(encoding='utf-8-sig', newline='') as stream:
                    for raw in csv.DictReader(stream):
                        if raw.get('ts_code') != code:
                            raise ValueError(f'Stock code mismatch in {path}')
                        date = require_valid_date(raw.get('trade_date', ''), 'trade_date')
                        by_date.setdefault(date, []).append(dict(
                            total_mv=raw.get('total_mv'), pe_ttm=raw.get('pe_ttm'),
                            _source_file=str(path)))
            active._market_cache[code] = by_date
        candidates = active._market_cache[code].get(fdate, [])
        row.update(market_cap_date=fdate, total_mv_wan=None, market_cap_yuan=None,
                   ep_raw=None, status='missing', missing_reason='',
                   market_cap_source_files=sorted({r['_source_file'] for r in candidates}),
                   pe_ttm_reference=None, pe_ttm_ref=None)
        reasons = [row['profit_missing_reason']] if row['profit_status'] != 'ok' else []
        parsed = [_parse_decimal(r.get('total_mv')) for r in candidates]
        cap = None
        if not candidates:
            reasons.append('market_cap_missing_daily_basic')
        elif any(s != 'ok' for s, _ in parsed):
            reasons.append('market_cap_nonfinite_value' if any(s == 'nonfinite_value' for s, _ in parsed)
                           else 'market_cap_missing_value')
        elif len({v for _, v in parsed}) != 1:
            reasons.append('market_cap_conflict')
        else:
            cap = parsed[0][1]
            assert cap is not None
            row['total_mv_wan'] = float(cap)
            row['market_cap_yuan'] = float(cap * Decimal('10000'))
            if cap <= 0:
                reasons.append('market_cap_nonpositive')
        pes = [_parse_decimal(r.get('pe_ttm')) for r in candidates]
        if pes and all(s == 'ok' for s, _ in pes) and len({v for _, v in pes}) == 1:
            row['pe_ttm_reference'] = float(pes[0][1])
            row['pe_ttm_ref'] = row['pe_ttm_reference']
        if not reasons:
            assert cap is not None and cap > 0
            row['ep_raw'] = float(Decimal(str(row['profit_ttm_yuan'])) / (cap * Decimal('10000')))
            row['status'] = 'ok'
        row['missing_reason'] = ';'.join(reasons)
    return results


def load_csi300_weight_snapshots(
    data_root: Path | str = DEFAULT_DATA_ROOT,
) -> list[tuple[str, str, list[str]]]:
    weights_dir = Path(data_root) / "weights"
    if not weights_dir.exists():
        raise FileNotFoundError(f"Weights directory not found: {weights_dir}")
    snapshots: list[tuple[str, str, list[str]]] = []
    for path in sorted(weights_dir.glob("*.csv")):
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        dates = {require_valid_date(r["trade_date"], "trade_date") for r in rows}
        if len(dates) != 1:
            raise ValueError(f"Expected single trade_date in {path.name}, got {sorted(dates)}")
        fdate = next(iter(dates))
        codes = [r["con_code"].strip() for r in rows]
        _validate_unique_stock_codes(codes)
        snapshots.append((path.name, fdate, codes))
    snapshots.sort(key=lambda item: item[1])
    return snapshots
