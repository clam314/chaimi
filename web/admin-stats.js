// 管理后台 · 支出统计：桌面端宽屏类别跨月对比走势、月度固定/日常/大额消费结构堆叠图与分类×月份热力对比矩阵。

import { api, escapeHtml, openModal, saveFile, showToast, state, todayStr } from "./core.js";
import { getCategoryVisual } from "./icons.js";
import { yuan } from "./parts.js";

const STRUCT_COLORS = {
  fixed: "#3F3F46", // 固定账单底盘
  everyday: "#0D9488", // 日常高频开销
  major: "#EA580C", // 单笔满“偶发大额”分界线的
  baseline: "#18181B", // 剔除大额后的日常底盘折线
};

Object.assign(state, {
  adminStats: null,
  statsFilter: {
    window: "12m", // "6m" | "12m" | "YYYY"
    userId: 0, // 0 = 全部成员
  },
  statsSelectedCats: [], // 上方跨月对比走势选中的分类 ID（1~3 个）
  statsFocusYm: "", // 焦点月份 YYYY-MM
});

function rerenderAdmin() {
  document.dispatchEvent(new CustomEvent("admin-rerender"));
}

function fmtCompact(val) {
  const n = Number(val || 0);
  if (n === 0) return "0";
  if (Math.abs(n) >= 100 || Number.isInteger(n)) {
    return Math.round(n).toLocaleString("zh-CN");
  }
  return n.toLocaleString("zh-CN", { minimumFractionDigits: 0, maximumFractionDigits: 1 });
}

function fmtAxisYuan(val) {
  if (val <= 0) return "¥0";
  if (val >= 10000) {
    const w = val / 10000;
    return `¥${w % 1 === 0 ? w.toFixed(0) : w.toFixed(1)}w`;
  }
  return `¥${Math.round(val).toLocaleString("zh-CN")}`;
}

function niceCeiling(maxVal) {
  if (maxVal <= 0) return 100;
  const rough = maxVal * 1.12;
  const mag = 10 ** Math.floor(Math.log10(rough));
  const norm = rough / mag;
  const step = norm <= 1.2 ? 1.2 : norm <= 1.5 ? 1.5 : norm <= 2 ? 2 : norm <= 3 ? 3 : norm <= 5 ? 5 : norm <= 8 ? 8 : 10;
  return step * mag;
}

function syncSelections(data) {
  const validCids = data.categories.map((c) => c.category_id);
  let picked = state.statsSelectedCats.filter((id) => validCids.includes(id));
  if (!picked.length && validCids.length) {
    picked = validCids.slice(0, Math.min(2, validCids.length));
  }
  state.statsSelectedCats = picked.slice(0, 3);

  const monthKeys = data.months.map((m) => m.ym);
  if (!monthKeys.includes(state.statsFocusYm)) {
    const lastActive = [...data.months].reverse().find((m) => m.count > 0 && !m.is_future);
    const lastElapsed = [...data.months].reverse().find((m) => !m.is_future);
    state.statsFocusYm = (lastActive || lastElapsed || data.months.at(-1) || { ym: "" }).ym;
  }
}

let fetchSeq = 0;

/** 换一个筛选条件。没取到数据就退回原来的，不能让选中的是一个、看到的数字却是另一个 */
async function changeFilter(change) {
  const old = state.statsFilter;
  const next = (state.statsFilter = { ...old, ...change });
  try {
    await loadAdminStats();
  } catch (err) {
    if (state.statsFilter === next) state.statsFilter = old;
    throw err;
  } finally {
    rerenderAdmin();
  }
}

export async function loadAdminStats() {
  const seq = ++fetchSeq;
  const { window: win, userId } = state.statsFilter;
  const qs = new URLSearchParams({ window: win });
  if (userId > 0) qs.set("user_id", String(userId));
  const data = await api(`/api/v1/admin/stats?${qs}`);
  if (seq !== fetchSeq) return;
  state.adminStats = data;
  syncSelections(data);
}

/* ================= 顶部栏与指标卡 ================= */

function renderToolbar(data) {
  const { window: win, userId } = state.statsFilter;
  const isYearMode = /^\d{4}$/.test(win);
  const years = data?.available_years || [todayStr().slice(0, 4)];

  const yearOptions = [
    `<option value="" ${isYearMode ? "" : "selected"}>自然年…</option>`,
    ...years.map((y) => `<option value="${escapeHtml(y)}" ${win === y ? "selected" : ""}>${escapeHtml(y)} 全年</option>`),
  ].join("");

  const users = state.users || [];
  const userOptions = [
    `<option value="0" ${userId === 0 ? "selected" : ""}>全部成员</option>`,
    ...users.map(
      (u) =>
        `<option value="${u.id}" ${userId === u.id ? "selected" : ""}>${escapeHtml(u.name)}${u.is_active ? "" : " (已停用)"}</option>`
    ),
  ].join("");

  return `
    <div class="astats-toolbar">
      <div class="seg-control" role="group" aria-label="统计时间跨度">
        <button type="button" class="seg-btn ${win === "6m" ? "active" : ""}" data-do="stats-window" data-id="6m">近 6 个月</button>
        <button type="button" class="seg-btn ${win === "12m" ? "active" : ""}" data-do="stats-window" data-id="12m">近 12 个月</button>
      </div>
      <select class="pill-select astats-select ${isYearMode ? "is-active-filter" : ""}" data-change="stats-year" aria-label="按年份查看">
        ${yearOptions}
      </select>
      <select class="pill-select astats-select ${userId > 0 ? "is-active-filter" : ""}" data-change="stats-user" aria-label="按成员筛选">
        ${userOptions}
      </select>
      <button type="button" class="btn-outline astats-export-btn" data-do="stats-export" title="导出当前这几个月、当前成员的账单">导出 CSV</button>
    </div>`;
}

function renderKpiStrip(data) {
  const s = data.summary;
  const peakText = s.peak_month
    ? `峰值 ${s.peak_month.ym}（¥${fmtCompact(s.peak_month.amount_yuan)}）`
    : "区间内暂无支出";
  const fixedName = s.fixed_category || "固定账单";

  return `
    <div class="astats-kpis">
      <div class="tile">
        <span class="tile-label">区间总支出</span>
        <strong class="tile-value">¥${fmtCompact(s.total_yuan)}</strong>
        <span class="hint-text">共 ${s.total_count} 笔正式入账 · ${data.active_month_count} 个有账月份</span>
      </div>
      <div class="tile">
        <span class="tile-label">全口径月均</span>
        <strong class="tile-value">¥${fmtCompact(s.monthly_avg_yuan)}<small class="astats-unit"> /月</small></strong>
        <span class="hint-text">按 ${data.effective_months} 个有效月计 · ${escapeHtml(peakText)}</span>
      </div>
      <div class="tile">
        <span class="tile-label">日常底盘月均（不含大额）</span>
        <strong class="tile-value">¥${fmtCompact(s.baseline_avg_yuan)}<small class="astats-unit"> /月</small></strong>
        <span class="hint-text">${escapeHtml(fixedName)} + &lt;¥${fmtCompact(s.major_threshold_yuan)} 日常，占 ${s.baseline_pct}%</span>
      </div>
      <div class="tile">
        <span class="tile-label">偶发大额（单笔 ≥¥${fmtCompact(s.major_threshold_yuan)}）</span>
        <strong class="tile-value">¥${fmtCompact(s.major_total_yuan)}</strong>
        <span class="hint-text">共 ${s.major_count} 笔大件或集中开销 · 占 ${s.major_pct}%</span>
      </div>
    </div>`;
}

/* ================= 左图：单类 / 多类跨月对比走势 ================= */

function renderCategoryCompareCard(data) {
  const cats = data.categories;
  if (!cats.length) {
    return `
      <section class="section-card astats-chart-card">
        <div class="section-header">
          <div>
            <h3>类别跨月对比走势</h3>
            <p class="hint-text">当前筛选范围内暂无入账支出</p>
          </div>
        </div>
        <div class="astats-empty">记账或切换时间跨度后，这里会展示各分类每个月的横向走势对比。</div>
      </section>`;
  }

  const selected = state.statsSelectedCats
    .map((id) => cats.find((c) => c.category_id === id))
    .filter(Boolean);
  const months = data.months;
  const focusYm = state.statsFocusYm;
  const focusIdx = Math.max(0, months.findIndex((m) => m.ym === focusYm));

  const pillsHtml = cats
    .map((c) => {
      const vis = getCategoryVisual(c.category_name, c.icon);
      const isOn = state.statsSelectedCats.includes(c.category_id);
      const style = isOn
        ? `background:${vis.bg};color:${vis.color};border-color:${vis.color};`
        : "";
      return `
        <button type="button" class="astats-cat-pill ${isOn ? "is-on" : ""}" style="${style}"
          data-do="stats-toggle-cat" data-id="${c.category_id}">
          <span class="astats-pill-dot" style="background:${vis.color}"></span>
          <span>${escapeHtml(c.category_name)}</span>
        </button>`;
    })
    .join("");

  // SVG 坐标参数
  const W = 580;
  const H = 216;
  const left = 48;
  const right = 12;
  const top = 16;
  const baseY = 186;
  const plotW = W - left - right;
  const plotH = baseY - top;

  let rawMax = 0;
  for (const c of selected) {
    for (const m of c.by_month) {
      if (m.amount_yuan > rawMax) rawMax = m.amount_yuan;
    }
    if (selected.length === 1 && c.monthly_avg_yuan > rawMax) rawMax = c.monthly_avg_yuan;
  }
  const maxVal = niceCeiling(rawMax);

  const gridLines = [0, 0.5, 1]
    .map((t) => {
      const val = maxVal * t;
      const y = (baseY - t * plotH).toFixed(1);
      return `
        <line x1="${left}" y1="${y}" x2="${W - right}" y2="${y}" stroke="rgba(24,24,27,0.07)" stroke-width="1" />
        <text class="astats-axis-y" x="${left - 6}" y="${Number(y) + 3.5}" text-anchor="end">${fmtAxisYuan(val)}</text>`;
    })
    .join("");

  const slotW = months.length ? plotW / months.length : plotW;
  const seriesCount = Math.max(1, selected.length);
  const groupW = Math.min(seriesCount * 18, slotW * 0.74);
  const gap = seriesCount > 1 ? 2.2 : 0;
  const barW = Math.max(4.5, (groupW - gap * (seriesCount - 1)) / seriesCount);

  const barsSvg = months
    .map((m, mi) => {
      const slotX = left + mi * slotW;
      const groupStart = slotX + (slotW - groupW) / 2;
      const isFocused = mi === focusIdx;

      const focusBg = isFocused
        ? `<rect x="${(slotX + 2).toFixed(1)}" y="${top - 4}" width="${(slotW - 4).toFixed(1)}" height="${plotH + 8}" rx="7" fill="rgba(24,24,27,0.045)" />`
        : "";

      const colBars = selected
        .map((c, si) => {
          const vis = getCategoryVisual(c.category_name, c.icon);
          const cell = c.by_month[mi];
          const amt = cell?.amount_yuan || 0;
          const hasVal = amt > 0;
          const h = hasVal ? Math.max(3.5, (amt / maxVal) * plotH) : 1.8;
          const y = baseY - h;
          const bx = groupStart + si * (barW + gap);
          const opacity = m.is_future ? "0.25" : isFocused ? "1" : "0.84";
          return `<rect x="${bx.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}"
            rx="${Math.min(4, barW / 2).toFixed(1)}" fill="${hasVal ? vis.color : "#E4E4E7"}" opacity="${opacity}" />`;
        })
        .join("");

      const lbl = m.short_ym;
      return `
        <g class="astats-col-hit ${isFocused ? "is-focused" : ""}" data-do="stats-focus-month" data-id="${m.ym}">
          ${focusBg}
          <rect x="${slotX.toFixed(1)}" y="${top - 6}" width="${slotW.toFixed(1)}" height="${H - top}" fill="transparent" />
          ${colBars}
          <text class="astats-axis-x ${isFocused ? "is-bold" : ""}" x="${(slotX + slotW / 2).toFixed(1)}" y="${baseY + 17}" text-anchor="middle">${escapeHtml(lbl)}</text>
          ${m.is_current ? `<circle cx="${(slotX + slotW / 2).toFixed(1)}" cy="${baseY + 24}" r="2.2" fill="#EA580C" />` : ""}
        </g>`;
    })
    .join("");

  // 单选分类时额外画出该分类的月均基准虚线
  let avgLineSvg = "";
  if (selected.length === 1 && selected[0].monthly_avg_yuan > 0) {
    const avg = selected[0].monthly_avg_yuan;
    const vis = getCategoryVisual(selected[0].category_name, selected[0].icon);
    const ay = (baseY - Math.min(1, avg / maxVal) * plotH).toFixed(1);
    avgLineSvg = `
      <line x1="${left}" y1="${ay}" x2="${W - right}" y2="${ay}" stroke="${vis.color}" stroke-width="1.3" stroke-dasharray="4 3.5" opacity="0.78" />
      <rect x="${W - right - 84}" y="${Number(ay) - 17}" width="82" height="15" rx="4" fill="rgba(255,255,255,0.9)" />
      <text x="${W - right - 4}" y="${Number(ay) - 6}" text-anchor="end" font-size="10" font-weight="650" fill="${vis.color}">月均 ¥${fmtCompact(avg)}</text>`;
  }

  const focusMonth = months[focusIdx];
  const focusItems = selected
    .map((c) => {
      const vis = getCategoryVisual(c.category_name, c.icon);
      const cell = c.by_month[focusIdx];
      const amt = cell?.amount_yuan || 0;
      const cnt = cell?.count || 0;
      if (!cnt) {
        return `<span class="astats-focus-item is-muted"><i style="background:${vis.color}"></i>${escapeHtml(c.category_name)} ¥0</span>`;
      }
      return `
        <button type="button" class="astats-focus-chip" data-do="stats-drill" data-id="${c.category_id}:${focusMonth.ym}" title="点击查看明细账单">
          <i style="background:${vis.color}"></i>
          <span>${escapeHtml(c.category_name)}</span>
          <strong>¥${fmtCompact(amt)}</strong>
          <small>${cnt}笔 ›</small>
        </button>`;
    })
    .join("");

  return `
    <section class="section-card astats-chart-card">
      <div class="section-header">
        <div>
          <h3>类别跨月对比走势</h3>
          <p class="hint-text">勾选 1～3 个分类同屏对比每月起伏，点柱子切换焦点月份或穿透看账单</p>
        </div>
        ${
          selected.length > 1
            ? `<button type="button" class="btn-mini" data-do="stats-only-cat" data-id="${selected[0].category_id}">只看首项</button>`
            : cats.length > 1
              ? `<button type="button" class="btn-mini" data-do="stats-top-cats">对比前二</button>`
              : ""
        }
      </div>
      <div class="astats-cat-pills">${pillsHtml}</div>
      <div class="astats-focus-bar">
        <span class="astats-focus-ym">${escapeHtml(focusMonth.ym)}${focusMonth.is_current ? " (本月)" : ""}</span>
        <div class="astats-focus-chips">${focusItems}</div>
      </div>
      <svg class="astats-svg" viewBox="0 0 ${W} ${H}" aria-label="类别跨月对比柱状图">
        ${gridLines}
        ${barsSvg}
        ${avgLineSvg}
      </svg>
    </section>`;
}

/* ================= 右图：月度固定 / 日常 / 大额三层堆叠 ================= */

function renderStructureCompareCard(data) {
  const months = data.months;
  const s = data.summary;
  const fixedName = s.fixed_category || "固定账单";
  const focusYm = state.statsFocusYm;
  const focusIdx = Math.max(0, months.findIndex((m) => m.ym === focusYm));
  const focusMonth = months[focusIdx];

  const W = 540;
  const H = 216;
  const left = 48;
  const right = 12;
  const top = 16;
  const baseY = 186;
  const plotW = W - left - right;
  const plotH = baseY - top;

  const rawMax = Math.max(...months.map((m) => m.total_yuan), 0);
  const maxVal = niceCeiling(rawMax);

  const gridLines = [0, 0.5, 1]
    .map((t) => {
      const val = maxVal * t;
      const y = (baseY - t * plotH).toFixed(1);
      return `
        <line x1="${left}" y1="${y}" x2="${W - right}" y2="${y}" stroke="rgba(24,24,27,0.07)" stroke-width="1" />
        <text class="astats-axis-y" x="${left - 6}" y="${Number(y) + 3.5}" text-anchor="end">${fmtAxisYuan(val)}</text>`;
    })
    .join("");

  const slotW = months.length ? plotW / months.length : plotW;
  const barW = Math.min(26, Math.max(10, slotW * 0.52));

  const baselinePts = [];
  const barsSvg = months
    .map((m, mi) => {
      const slotX = left + mi * slotW;
      const cx = slotX + slotW / 2;
      const bx = cx - barW / 2;
      const isFocused = mi === focusIdx;

      const hFixed = (m.fixed_yuan / maxVal) * plotH;
      const hEvery = (m.everyday_yuan / maxVal) * plotH;
      const hMajor = (m.major_yuan / maxVal) * plotH;

      const yFixed = baseY - hFixed;
      const yEvery = yFixed - hEvery;
      const yMajor = yEvery - hMajor;

      if (!m.is_future) {
        const baseYPos = baseY - (m.baseline_yuan / maxVal) * plotH;
        baselinePts.push({ x: cx, y: baseYPos, val: m.baseline_yuan });
      }

      const focusBg = isFocused
        ? `<rect x="${(slotX + 2).toFixed(1)}" y="${top - 4}" width="${(slotW - 4).toFixed(1)}" height="${plotH + 8}" rx="7" fill="rgba(24,24,27,0.045)" />`
        : "";
      const opacity = m.is_future ? "0.25" : isFocused ? "1" : "0.86";

      const emptyTick =
        m.total_yuan <= 0
          ? `<rect x="${bx.toFixed(1)}" y="${baseY - 2}" width="${barW.toFixed(1)}" height="2" rx="1" fill="#E4E4E7" />`
          : "";

      return `
        <g class="astats-col-hit ${isFocused ? "is-focused" : ""}" data-do="stats-focus-month" data-id="${m.ym}">
          ${focusBg}
          <rect x="${slotX.toFixed(1)}" y="${top - 6}" width="${slotW.toFixed(1)}" height="${H - top}" fill="transparent" />
          ${emptyTick}
          ${hFixed > 0 ? `<rect x="${bx.toFixed(1)}" y="${yFixed.toFixed(1)}" width="${barW.toFixed(1)}" height="${hFixed.toFixed(1)}" fill="${STRUCT_COLORS.fixed}" opacity="${opacity}" />` : ""}
          ${hEvery > 0 ? `<rect x="${bx.toFixed(1)}" y="${yEvery.toFixed(1)}" width="${barW.toFixed(1)}" height="${hEvery.toFixed(1)}" fill="${STRUCT_COLORS.everyday}" opacity="${opacity}" />` : ""}
          ${hMajor > 0 ? `<rect x="${bx.toFixed(1)}" y="${yMajor.toFixed(1)}" width="${barW.toFixed(1)}" height="${hMajor.toFixed(1)}" rx="2.5" fill="${STRUCT_COLORS.major}" opacity="${opacity}" />` : ""}
          <text class="astats-axis-x ${isFocused ? "is-bold" : ""}" x="${cx.toFixed(1)}" y="${baseY + 17}" text-anchor="middle">${escapeHtml(m.short_ym)}</text>
          ${m.is_current ? `<circle cx="${cx.toFixed(1)}" cy="${baseY + 24}" r="2.2" fill="#EA580C" />` : ""}
        </g>`;
    })
    .join("");

  let baselineSvg = "";
  if (baselinePts.length >= 2 && s.total_yuan > 0) {
    const pathD = baselinePts
      .map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)} ${p.y.toFixed(1)}`)
      .join(" ");
    const dots = baselinePts
      .map(
        (p) =>
          `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="2.6" fill="#FFFFFF" stroke="${STRUCT_COLORS.baseline}" stroke-width="1.6" pointer-events="none" />`
      )
      .join("");
    baselineSvg = `
      <path d="${pathD}" fill="none" stroke="${STRUCT_COLORS.baseline}" stroke-width="1.6" stroke-dasharray="3.5 2.5" pointer-events="none" />
      ${dots}`;
  }

  return `
    <section class="section-card astats-chart-card">
      <div class="section-header">
        <div>
          <h3>月度消费结构堆叠</h3>
          <p class="hint-text">拆解每月生活底盘与偶发大额，虚线为剔除 ≥¥${fmtCompact(s.major_threshold_yuan)} 大额后的日常基线</p>
        </div>
      </div>
      <div class="astats-struct-legend">
        <span><i style="background:${STRUCT_COLORS.fixed}"></i>${escapeHtml(fixedName)}</span>
        <span><i style="background:${STRUCT_COLORS.everyday}"></i>日常高频 (&lt;¥${fmtCompact(s.major_threshold_yuan)})</span>
        <span><i style="background:${STRUCT_COLORS.major}"></i>偶发大额 (≥¥${fmtCompact(s.major_threshold_yuan)})</span>
        <span><i class="is-line"></i>日常底盘线</span>
      </div>
      <div class="astats-focus-bar">
        <span class="astats-focus-ym">${escapeHtml(focusMonth.ym)} 合计 ¥${fmtCompact(focusMonth.total_yuan)}</span>
        <div class="astats-focus-chips">
          <span class="astats-focus-text">
            固定 ¥${fmtCompact(focusMonth.fixed_yuan)} · 日常 ¥${fmtCompact(focusMonth.everyday_yuan)} · 大额 ¥${fmtCompact(focusMonth.major_yuan)}（${focusMonth.major_count}笔）
          </span>
          ${
            focusMonth.count > 0
              ? `<button type="button" class="btn-mini" data-do="stats-drill" data-id="0:${focusMonth.ym}">当月明细 →</button>`
              : ""
          }
        </div>
      </div>
      <svg class="astats-svg" viewBox="0 0 ${W} ${H}" aria-label="月度消费结构堆叠柱状图">
        ${gridLines}
        ${barsSvg}
        ${baselineSvg}
      </svg>
    </section>`;
}

/* ================= 底部全宽：分类 × 月份横向对比热力矩阵 ================= */

function renderMatrixCard(data) {
  const { months, categories, summary } = data;
  if (!categories.length) {
    return "";
  }

  const headCols = months
    .map(
      (m) => `
      <th class="num-col ${m.ym === state.statsFocusYm ? "is-focus-col" : ""}">
        <button type="button" class="astats-th-btn" data-do="stats-focus-month" data-id="${m.ym}">
          <span>${escapeHtml(m.short_ym)}</span>
          ${m.is_current ? `<small class="astats-cur-tag">本月</small>` : ""}
        </button>
      </th>`
    )
    .join("");

  const bodyRows = categories
    .map((c) => {
      const vis = getCategoryVisual(c.category_name, c.icon);
      const isPlotted = state.statsSelectedCats.includes(c.category_id);

      const cells = c.by_month
        .map((cell) => {
          const isFocusCol = cell.ym === state.statsFocusYm;
          if (!cell.count) {
            return `<td class="num-col is-empty-cell ${isFocusCol ? "is-focus-col" : ""}">—</td>`;
          }
          const heatCls = cell.heat === 2 ? "is-hot-2" : cell.heat === 1 ? "is-hot-1" : "";
          const subText = cell.heat >= 1 ? `${cell.ratio_to_avg}×均` : `${cell.count}笔`;
          return `
            <td class="num-col ${heatCls} ${isFocusCol ? "is-focus-col" : ""}">
              <button type="button" class="astats-cell-btn" data-do="stats-drill" data-id="${c.category_id}:${cell.ym}"
                title="${escapeHtml(c.category_name)} · ${cell.ym}：${yuan(cell.amount_yuan)}（${cell.count} 笔，点击查看明细）">
                <span class="astats-cell-amt">¥${fmtCompact(cell.amount_yuan)}</span>
                <small class="astats-cell-sub">${escapeHtml(subText)}</small>
              </button>
            </td>`;
        })
        .join("");

      return `
        <tr class="${isPlotted ? "is-plotted-row" : ""}">
          <th scope="row" class="sticky-col">
            <div class="astats-row-cat">
              <button type="button" class="astats-row-pick" data-do="stats-only-cat" data-id="${c.category_id}"
                title="点击在上方走势图中单独查看「${escapeHtml(c.category_name)}」">
                <span class="stat-cat-icon astats-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</span>
                <span class="astats-cat-meta">
                  <strong>${escapeHtml(c.category_name)}${c.is_active ? "" : " (停用)"}</strong>
                  <small>${c.total_count} 笔</small>
                </span>
              </button>
              <button type="button" class="astats-pin-btn ${isPlotted ? "is-on" : ""}"
                style="${isPlotted ? `color:${vis.color};border-color:${vis.color};background:${vis.bg};` : ""}"
                data-do="stats-toggle-cat" data-id="${c.category_id}"
                title="${isPlotted ? "从上方对比图中移除" : "加入上方跨月对比图"}">
                ${isPlotted ? "对比中" : "+对比"}
              </button>
            </div>
          </th>
          ${cells}
          <td class="num-col summary-col">¥${fmtCompact(c.monthly_avg_yuan)}</td>
          <td class="num-col summary-col is-strong">¥${fmtCompact(c.total_yuan)}</td>
          <td class="share-col summary-col">
            <div class="astats-share-wrap">
              <span>${c.share_pct}%</span>
              <div class="astats-share-bar"><i style="width:${Math.max(3, c.share_pct)}%;background:${vis.color}"></i></div>
            </div>
          </td>
        </tr>`;
    })
    .join("");

  const footCols = months
    .map((m) => {
      const isFocusCol = m.ym === state.statsFocusYm;
      if (!m.count) {
        return `<td class="num-col is-empty-cell ${isFocusCol ? "is-focus-col" : ""}">—</td>`;
      }
      return `
        <td class="num-col ${isFocusCol ? "is-focus-col" : ""}">
          <button type="button" class="astats-cell-btn is-foot-btn" data-do="stats-drill" data-id="0:${m.ym}"
            title="点击查看 ${m.ym} 全部 ${m.count} 笔明细">
            <span class="astats-cell-amt">¥${fmtCompact(m.total_yuan)}</span>
            <small class="astats-cell-sub">${m.count}笔</small>
          </button>
        </td>`;
    })
    .join("");

  return `
    <section class="section-card astats-matrix-card">
      <div class="section-header">
        <div>
          <h3>分类 × 月份横向对比矩阵</h3>
          <p class="hint-text">点左侧分类名可在上方单独看该类走势，点「+对比」可多类叠加；点任意月份金额格子直接穿透查看账单明细</p>
        </div>
        <div class="astats-heat-legend">
          <span class="heat-chip is-hot-1">≥ 1.3× 该类月均</span>
          <span class="heat-chip is-hot-2">≥ 1.75× 明显偏高</span>
        </div>
      </div>
      <div class="astats-table-wrap">
        <table class="astats-matrix">
          <thead>
            <tr>
              <th class="sticky-col">支出分类</th>
              ${headCols}
              <th class="num-col summary-col">月均</th>
              <th class="num-col summary-col">区间合计</th>
              <th class="share-col summary-col">占比</th>
            </tr>
          </thead>
          <tbody>
            ${bodyRows}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row" class="sticky-col">月度总计</th>
              ${footCols}
              <td class="num-col summary-col is-strong">¥${fmtCompact(summary.monthly_avg_yuan)}</td>
              <td class="num-col summary-col is-strong">¥${fmtCompact(summary.total_yuan)}</td>
              <td class="share-col summary-col">100%</td>
            </tr>
          </tfoot>
        </table>
      </div>
    </section>`;
}

/* ================= 单元格穿透弹窗 ================= */

async function openDrillModal(rawId) {
  const [cidStr, ym] = String(rawId || "").split(":");
  if (!ym) return;
  const cid = Number(cidStr) || 0;
  const userId = state.statsFilter.userId;

  const qs = new URLSearchParams({ month: ym, limit: "200" });
  if (cid > 0) qs.set("category_id", String(cid));
  if (userId > 0) qs.set("user_id", String(userId));

  const res = await api(`/api/v1/expenses?${qs}`);
  const items = res.expenses || [];
  const catObj = state.adminStats?.categories.find((c) => c.category_id === cid);
  const userObj = (state.users || []).find((u) => u.id === userId);
  const scopeTitle = [
    ym,
    catObj ? catObj.category_name : "全部分类",
    userObj ? userObj.name : "",
  ]
    .filter(Boolean)
    .join(" · ");

  const listHtml = items.length
    ? `<div class="astats-drill-list">
        ${items
          .map((e) => {
            const vis = getCategoryVisual(e.category_name, e.category_icon);
            const title = e.note || e.merchant || e.category_name;
            const subParts = [e.occurred_at.slice(5, 16), e.user_name];
            if (!cid) subParts.push(e.category_name);
            if (e.merchant && e.note && e.merchant !== e.note) subParts.push(e.merchant);
            return `
              <div class="astats-drill-row">
                <span class="stat-cat-icon astats-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</span>
                <div class="astats-drill-main">
                  <strong>${escapeHtml(title)}</strong>
                  <span class="hint-text">${escapeHtml(subParts.join(" · "))}</span>
                </div>
                <div class="astats-drill-amt">
                  <strong>${yuan(e.amount_yuan)}</strong>
                  ${e.refunded_yuan > 0 ? `<small class="hint-text">已退 ${yuan(e.refunded_yuan)}</small>` : ""}
                </div>
              </div>`;
          })
          .join("")}
      </div>`
    : `<p class="sheet-text">没有找到对应的入账明细。</p>`;

  openModal(`
    <h3>${escapeHtml(scopeTitle)}</h3>
    <p class="sheet-text">共 ${res.total_count} 笔正式入账，合计 <strong>${yuan(res.active_sum_yuan)}</strong>${
      res.total_count > items.length ? `（当前展示最近 ${items.length} 笔）` : ""
    }</p>
    ${listHtml}
    <div class="btn-row mt-14">
      <a href="/?tab=list" class="btn-outline grow">去流水页管理账单 →</a>
      <button type="button" class="btn-primary" data-do="close">关闭</button>
    </div>
  `);
}

/* ================= 主入口与动作表 ================= */

export function renderAdminStats() {
  const data = state.adminStats;
  const header = `
    <header class="page-header astats-header">
      <div>
        <h2>支出统计</h2>
        <p class="page-subtitle">类别跨月横向对比与家庭日常开销结构</p>
      </div>
      ${renderToolbar(data)}
    </header>`;

  if (!data) {
    return (
      header +
      `<section class="section-card"><p class="hint-text">正在汇总跨月账本数据…</p></section>`
    );
  }

  return [
    header,
    renderKpiStrip(data),
    `<div class="astats-charts-grid">
      ${renderCategoryCompareCard(data)}
      ${renderStructureCompareCard(data)}
    </div>`,
    renderMatrixCard(data),
  ].join("");
}

export const STATS_ACTIONS = {
  async "stats-window"(win) {
    if (win && state.statsFilter.window !== win) await changeFilter({ window: win });
  },
  async "stats-year"(_, select) {
    await changeFilter({ window: select.value || "12m" });
  },
  async "stats-user"(_, select) {
    await changeFilter({ userId: Number(select.value) || 0 });
  },
  "stats-toggle-cat"(idStr) {
    const cid = Number(idStr);
    if (!cid) return;
    const cur = state.statsSelectedCats;
    if (cur.includes(cid)) {
      if (cur.length === 1) return showToast("至少保留一个分类用于展示走势");
      state.statsSelectedCats = cur.filter((x) => x !== cid);
    } else if (cur.length >= 3) {
      state.statsSelectedCats = [...cur.slice(1), cid];
    } else {
      state.statsSelectedCats = [...cur, cid];
    }
    rerenderAdmin();
  },
  "stats-only-cat"(idStr) {
    const cid = Number(idStr);
    if (!cid) return;
    state.statsSelectedCats = [cid];
    rerenderAdmin();
  },
  "stats-top-cats"() {
    const cats = state.adminStats?.categories || [];
    state.statsSelectedCats = cats.slice(0, 2).map((c) => c.category_id);
    rerenderAdmin();
  },
  "stats-focus-month"(ym) {
    if (!ym || state.statsFocusYm === ym) return;
    state.statsFocusYm = ym;
    rerenderAdmin();
  },
  async "stats-drill"(rawId) {
    await openDrillModal(rawId);
  },
  async "stats-export"() {
    if (!state.adminStats) return;
    // 页面上看的是哪几个月、谁的账，导出的就是哪些
    const { months, user_id: userId } = state.adminStats;
    const [from, to] = [months[0].ym, months.at(-1).ym];
    const qs = new URLSearchParams({ from: `${from}-01`, to: `${to}-31` });
    if (userId) qs.set("user_id", userId);
    const who = userId ? `_${state.users.find((u) => u.id === userId)?.name || userId}` : "";
    await saveFile(`/api/v1/export/csv?${qs}`, `chaimi_${from}_${to}${who}.csv`, "text/csv");
  },
};
