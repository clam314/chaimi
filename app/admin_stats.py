"""管理后台桌面端深度统计：跨月分类对比热力矩阵与月度固定/日常/大额消费结构。"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from typing import Any

from starlette.exceptions import HTTPException

from app.api_common import yuan
from app.db import CST

MAJOR_CENTS = 30000  # 单笔满 300 元归入偶发大额
FIXED_CATEGORY = "固定账单"


def _shift_ym(ym: str, delta_months: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    total = y * 12 + (m - 1) + delta_months
    ny, nm = divmod(total, 12)
    return f"{ny:04d}-{nm + 1:02d}"


def _ym_diff(older_ym: str, newer_ym: str) -> int:
    y1, m1 = int(older_ym[:4]), int(older_ym[5:7])
    y2, m2 = int(newer_ym[:4]), int(newer_ym[5:7])
    return (y2 - y1) * 12 + (m2 - m1)


def _month_label(ym: str, cross_year: bool) -> str:
    m = int(ym[5:7])
    if cross_year and (m == 1):
        return f"{ym[2:4]}年1月"
    return f"{m}月"


def resolve_window_months(
    window: str,
    today_ym: str,
    last_active_ym: str | None,
) -> tuple[str, list[str]]:
    """把 6m / 12m / YYYY 解析成连续的 YYYY-MM 列表（从早到晚）。"""
    raw = (window or "12m").strip().lower()
    if raw in ("6m", "12m"):
        count = 6 if raw == "6m" else 12
        anchor = today_ym
        if last_active_ym:
            if last_active_ym > today_ym or _ym_diff(last_active_ym, today_ym) > 2:
                anchor = last_active_ym
        months = [_shift_ym(anchor, i - (count - 1)) for i in range(count)]
        return raw, months
    if re.fullmatch(r"[12]\d{3}", raw):
        return raw, [f"{raw}-{m:02d}" for m in range(1, 13)]
    raise HTTPException(status_code=400, detail="时间范围格式应为 6m、12m 或四位年份")


def build_admin_stats(
    conn: sqlite3.Connection,
    window: str = "12m",
    user_id: int = 0,
    today: date | None = None,
    major_cents: int = MAJOR_CENTS,
) -> dict[str, Any]:
    now_date = today or datetime.now(CST).date()
    today_ym = f"{now_date.year:04d}-{now_date.month:02d}"

    if user_id > 0:
        member = conn.execute("SELECT id, name FROM users WHERE id = ?", (user_id,)).fetchone()
        if not member:
            raise HTTPException(status_code=400, detail="找不到指定的成员")

    span_row = conn.execute(
        """
        SELECT MIN(substr(occurred_at, 1, 7)) AS first_ym,
               MAX(substr(occurred_at, 1, 7)) AS last_ym
        FROM expenses
        WHERE status = 'active'
        """
    ).fetchone()
    first_ym_all: str | None = span_row["first_ym"] if span_row else None
    last_ym_all: str | None = span_row["last_ym"] if span_row else None

    avail_years = [
        r["y"]
        for r in conn.execute(
            """
            SELECT DISTINCT substr(occurred_at, 1, 4) AS y
            FROM expenses
            WHERE status = 'active'
            ORDER BY y DESC
            """
        ).fetchall()
        if r["y"]
    ]
    cur_year = f"{now_date.year:04d}"
    if cur_year not in avail_years:
        avail_years.insert(0, cur_year)
        avail_years.sort(reverse=True)

    norm_window, months = resolve_window_months(window, today_ym, last_ym_all)
    cross_year = len({ym[:4] for ym in months}) > 1

    # 计算均值的有效月份数：不把还没到来的月份、以及账本启用之前的空白月份算进分母摊薄
    elapsed_months = [
        ym
        for ym in months
        if ym <= today_ym and (not first_ym_all or ym >= first_ym_all)
    ]
    if not elapsed_months and last_ym_all:
        # 查看历史归档年份或特殊区间时，按区间内有实际账本生命周期的月份算
        elapsed_months = [ym for ym in months if not first_ym_all or ym >= first_ym_all]
    denom_months = max(1, len(elapsed_months))

    fixed_row = conn.execute(
        "SELECT id, name FROM categories WHERE name = ? AND is_active = 1",
        (FIXED_CATEGORY,),
    ).fetchone()
    fixed_cat_id = fixed_row["id"] if fixed_row else -1

    start_bound = f"{months[0]}-01 00:00:00"
    end_bound = f"{months[-1]}-31 23:59:59"

    where_sql = "WHERE e.status = 'active' AND e.occurred_at >= ? AND e.occurred_at <= ?"
    params: list[Any] = [start_bound, end_bound]
    if user_id > 0:
        where_sql += " AND e.user_id = ?"
        params.append(user_id)

    # 一次聚合拿到 (月份, 分类) 的总金额、笔数，以及固定/日常/大额三层切分
    agg_rows = conn.execute(
        f"""
        SELECT substr(e.occurred_at, 1, 7) AS ym,
               e.category_id,
               COUNT(*) AS cnt,
               COALESCE(SUM(e.amount_cents), 0) AS sum_cents,
               COALESCE(SUM(CASE WHEN e.category_id = ? THEN e.amount_cents ELSE 0 END), 0) AS fixed_cents,
               SUM(CASE WHEN e.category_id = ? THEN 1 ELSE 0 END) AS fixed_cnt,
               COALESCE(SUM(CASE WHEN e.category_id != ? AND e.amount_cents >= ? THEN e.amount_cents ELSE 0 END), 0) AS major_cents,
               SUM(CASE WHEN e.category_id != ? AND e.amount_cents >= ? THEN 1 ELSE 0 END) AS major_cnt
        FROM expenses e
        {where_sql}
        GROUP BY ym, e.category_id
        """,
        [fixed_cat_id, fixed_cat_id, fixed_cat_id, major_cents, fixed_cat_id, major_cents, *params],
    ).fetchall()

    month_set = set(months)
    cell_map: dict[tuple[str, int], tuple[int, int]] = {}
    month_totals: dict[str, dict[str, int]] = {
        ym: {
            "total_cents": 0,
            "count": 0,
            "fixed_cents": 0,
            "fixed_cnt": 0,
            "major_cents": 0,
            "major_cnt": 0,
            "everyday_cents": 0,
            "everyday_cnt": 0,
        }
        for ym in months
    }
    cat_totals: dict[int, tuple[int, int]] = {}

    for r in agg_rows:
        ym = r["ym"]
        if ym not in month_set:
            continue
        cid = r["category_id"]
        cents = int(r["sum_cents"] or 0)
        cnt = int(r["cnt"] or 0)
        f_cents = int(r["fixed_cents"] or 0)
        f_cnt = int(r["fixed_cnt"] or 0)
        m_cents = int(r["major_cents"] or 0)
        m_cnt = int(r["major_cnt"] or 0)
        e_cents = cents - f_cents - m_cents
        e_cnt = cnt - f_cnt - m_cnt

        cell_map[(ym, cid)] = (cents, cnt)
        mt = month_totals[ym]
        mt["total_cents"] += cents
        mt["count"] += cnt
        mt["fixed_cents"] += f_cents
        mt["fixed_cnt"] += f_cnt
        mt["major_cents"] += m_cents
        mt["major_cnt"] += m_cnt
        mt["everyday_cents"] += e_cents
        mt["everyday_cnt"] += e_cnt

        prev_c, prev_n = cat_totals.get(cid, (0, 0))
        cat_totals[cid] = (prev_c + cents, prev_n + cnt)

    grand_cents = sum(mt["total_cents"] for mt in month_totals.values())
    grand_count = sum(mt["count"] for mt in month_totals.values())
    fixed_total_cents = sum(mt["fixed_cents"] for mt in month_totals.values())
    fixed_total_cnt = sum(mt["fixed_cnt"] for mt in month_totals.values())
    everyday_total_cents = sum(mt["everyday_cents"] for mt in month_totals.values())
    everyday_total_cnt = sum(mt["everyday_cnt"] for mt in month_totals.values())
    major_total_cents = sum(mt["major_cents"] for mt in month_totals.values())
    major_total_cnt = sum(mt["major_cnt"] for mt in month_totals.values())
    baseline_total_cents = fixed_total_cents + everyday_total_cents

    months_out: list[dict[str, Any]] = []
    peak_ym = ""
    peak_cents = 0
    active_month_count = 0

    for ym in months:
        mt = month_totals[ym]
        tc = mt["total_cents"]
        if tc > 0:
            active_month_count += 1
        if tc > peak_cents:
            peak_cents = tc
            peak_ym = ym
        base_c = mt["fixed_cents"] + mt["everyday_cents"]
        months_out.append(
            {
                "ym": ym,
                "label": _month_label(ym, cross_year),
                "short_ym": f"{ym[2:4]}-{ym[5:7]}" if cross_year else f"{int(ym[5:7])}月",
                "is_current": ym == today_ym,
                "is_future": ym > today_ym,
                "total_yuan": yuan(tc),
                "count": mt["count"],
                "fixed_yuan": yuan(mt["fixed_cents"]),
                "fixed_count": mt["fixed_cnt"],
                "everyday_yuan": yuan(mt["everyday_cents"]),
                "everyday_count": mt["everyday_cnt"],
                "major_yuan": yuan(mt["major_cents"]),
                "major_count": mt["major_cnt"],
                "baseline_yuan": yuan(base_c),
            }
        )

    cat_meta = {
        r["id"]: r
        for r in conn.execute(
            "SELECT id, name, icon, sort_order, is_active FROM categories ORDER BY sort_order ASC, id ASC"
        ).fetchall()
    }

    sorted_cids = sorted(
        [cid for cid, (c_cents, _) in cat_totals.items() if c_cents > 0 and cid in cat_meta],
        key=lambda cid: (-cat_totals[cid][0], cat_meta[cid]["sort_order"], cid),
    )

    categories_out: list[dict[str, Any]] = []
    for cid in sorted_cids:
        meta = cat_meta[cid]
        c_total_cents, c_total_cnt = cat_totals[cid]
        c_avg_cents = round(c_total_cents / denom_months)
        c_max_cents = 0
        c_peak_ym = ""
        by_month: list[dict[str, Any]] = []

        for idx, ym in enumerate(months):
            m_cents, m_cnt = cell_map.get((ym, cid), (0, 0))
            if m_cents > c_max_cents:
                c_max_cents = m_cents
                c_peak_ym = ym
            ratio = round(m_cents / c_avg_cents, 2) if c_avg_cents > 0 else 0.0
            heat = 0
            if denom_months >= 2 and ym <= today_ym and c_avg_cents > 0:
                if m_cents >= c_avg_cents * 1.75 and (m_cents - c_avg_cents) >= 10000:
                    heat = 2
                elif m_cents >= c_avg_cents * 1.30 and (m_cents - c_avg_cents) >= 5000:
                    heat = 1

            prev_cents = cell_map.get((months[idx - 1], cid), (0, 0))[0] if idx > 0 else 0
            mom_pct = (
                round((m_cents - prev_cents) / prev_cents * 100, 1)
                if idx > 0 and prev_cents > 0
                else None
            )

            by_month.append(
                {
                    "ym": ym,
                    "amount_yuan": yuan(m_cents),
                    "count": m_cnt,
                    "ratio_to_avg": ratio,
                    "heat": heat,
                    "mom_pct": mom_pct,
                }
            )

        categories_out.append(
            {
                "category_id": cid,
                "category_name": meta["name"],
                "icon": meta["icon"],
                "is_active": bool(meta["is_active"]),
                "total_yuan": yuan(c_total_cents),
                "total_count": c_total_cnt,
                "share_pct": round(c_total_cents / grand_cents * 100, 1) if grand_cents else 0.0,
                "monthly_avg_yuan": yuan(c_avg_cents),
                "max_month_yuan": yuan(c_max_cents),
                "peak_ym": c_peak_ym,
                "by_month": by_month,
            }
        )

    fixed_pct = round(fixed_total_cents / grand_cents * 100, 1) if grand_cents else 0.0
    everyday_pct = round(everyday_total_cents / grand_cents * 100, 1) if grand_cents else 0.0
    major_pct = round(max(0.0, 100.0 - fixed_pct - everyday_pct), 1) if grand_cents else 0.0
    baseline_pct = round(baseline_total_cents / grand_cents * 100, 1) if grand_cents else 0.0

    return {
        "window": norm_window,
        "user_id": user_id,
        "available_years": avail_years,
        "effective_months": denom_months,
        "active_month_count": active_month_count,
        "months": months_out,
        "summary": {
            "total_yuan": yuan(grand_cents),
            "total_count": grand_count,
            "monthly_avg_yuan": yuan(round(grand_cents / denom_months)),
            "baseline_total_yuan": yuan(baseline_total_cents),
            "baseline_avg_yuan": yuan(round(baseline_total_cents / denom_months)),
            "baseline_pct": baseline_pct,
            "fixed_total_yuan": yuan(fixed_total_cents),
            "fixed_count": fixed_total_cnt,
            "fixed_pct": fixed_pct,
            "fixed_category": fixed_row["name"] if fixed_row else "",
            "everyday_total_yuan": yuan(everyday_total_cents),
            "everyday_count": everyday_total_cnt,
            "everyday_pct": everyday_pct,
            "major_total_yuan": yuan(major_total_cents),
            "major_count": major_total_cnt,
            "major_pct": major_pct,
            "major_threshold_yuan": yuan(major_cents),
            "peak_month": {
                "ym": peak_ym,
                "amount_yuan": yuan(peak_cents),
            }
            if peak_ym
            else None,
        },
        "categories": categories_out,
    }
