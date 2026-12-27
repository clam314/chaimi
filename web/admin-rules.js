// 管理后台 · 分类与归类：全局记账/统计阈值参数、支出分类与 AI 判定边界、商户自动归类规则（含搜索/金额条件/命中次数）及不再提醒账单管理。

import { $, api, closeModal, escapeHtml, guarded, openModal, showToast, state } from "./core.js";
import { getCategoryVisual } from "./icons.js";
import { offerUndo, post, yuan } from "./parts.js";

const EXPIRE_OPTIONS = [
  [24, "24 小时后自动消标"],
  [48, "48 小时后自动消标"],
  [72, "72 小时后自动消标（默认）"],
  [168, "7 天后自动消标"],
  [0, "永不自动消标（始终等人工确认）"],
];

Object.assign(state, {
  prefs: null,
  merchantRules: [],
  mutedBills: [],
  rulesQuery: "",
  rulesCatFilter: 0,
  lastReclassifyRes: null,
});

function rerenderAdmin() {
  document.dispatchEvent(new CustomEvent("admin-rerender"));
}

function reloadAdmin() {
  document.dispatchEvent(new CustomEvent("admin-reload"));
}

/** 做的时候按钮按不动，没做成的还能再按 */
async function onceOnly(btn, work) {
  btn.disabled = true;
  try {
    return await work();
  } finally {
    btn.disabled = false;
  }
}

export async function loadAdminRules() {
  const [prefs, rulesData, hintsData] = await Promise.all([
    api("/api/v1/preferences"),
    api("/api/v1/merchant-rules"),
    api("/api/v1/hints"),
  ]);
  state.prefs = prefs;
  state.merchantRules = rulesData.rules || [];
  state.mutedBills = hintsData.muted || [];
}

/* ================= 1. 核心记账与统计阈值参数 ================= */

function renderPrefsCard() {
  const r = state.prefs?.rules;
  if (!r) return "";
  const aliasesText = (r.couple_aliases || []).join("、");

  return `
    <section class="section-card">
      <div class="section-header">
        <div>
          <h3>记账与统计判定参数</h3>
          <p class="hint-text">调整后立即对新识别的截图、待核对队列与双端统计页生效，无需重启服务</p>
        </div>
        <button type="button" class="btn-primary" data-do="rules-save-prefs">保存参数</button>
      </div>
      <div class="arules-prefs-grid">
        <div class="field-group">
          <label for="pref-transfer-yuan">个人转账核对阈值（元）</label>
          <input id="pref-transfer-yuan" type="number" min="20" max="100000" step="10" value="${r.large_transfer_yuan}" />
          <p class="hint-text">截图里转给个人收款方满此金额、且未命中熟店规则时，挂起到「待核对」</p>
        </div>
        <div class="field-group">
          <label for="pref-major-yuan">统计“偶发大额”分界线（元）</label>
          <input id="pref-major-yuan" type="number" min="20" max="100000" step="50" value="${r.major_expense_yuan}" />
          <p class="hint-text">单笔满此金额归入“偶发大额”，低于此金额计入家庭“日常高频开销”</p>
        </div>
        <div class="field-group">
          <label for="pref-expire-hours">分类存疑自动转正时长</label>
          <select id="pref-expire-hours">
            ${EXPIRE_OPTIONS.map(
              ([val, label]) => `<option value="${val}" ${r.review_expire_hours === val ? "selected" : ""}>${label}</option>`
            ).join("")}
          </select>
          <p class="hint-text">仅针对已入账但分类拿不准的黄标；疑似重复和退款始终需人工拍板</p>
        </div>
        <div class="field-group">
          <label for="pref-couple-aliases">家人互转公共备注词</label>
          <input id="pref-couple-aliases" type="text" value="${escapeHtml(aliasesText)}" placeholder="如：老婆、老公" />
          <p class="hint-text">多个称呼用顿号隔开；转给这些名字或成员昵称的钱自动按内部互转跳过</p>
        </div>
      </div>
    </section>`;
}

/* ================= 2. 支出分类与 AI 判定边界 ================= */

function renderCategoriesCard() {
  const cats = state.categories || [];
  const activeCount = cats.filter((c) => c.is_active).length;
  const canReclassify = state.ai?.recognizer === "model";

  const itemsHtml = cats
    .map((c) => {
      const vis = getCategoryVisual(c.name, c.icon);
      const tags = (c.quick_tags || []).length
        ? c.quick_tags.map((t) => `<span class="arules-tag-chip">${escapeHtml(t)}</span>`).join("")
        : `<span class="hint-text">未设手填快捷词</span>`;
      const canMerge = activeCount > 1 || (!c.is_active && activeCount >= 1);

      return `
        <div class="arules-cat-card ${c.is_active ? "" : "is-disabled-cat"}">
          <div class="arules-cat-top">
            <div class="set-cat-left">
              <div class="stat-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
              <div class="row-main">
                <div class="arules-cat-title-row">
                  <strong>${escapeHtml(c.name)}</strong>
                  <span class="mini-tag">排序 ${c.sort_order}</span>
                  ${c.is_active ? "" : `<span class="mini-tag tag-danger">已停用</span>`}
                </div>
                <div class="arules-tags-row">${tags}</div>
              </div>
            </div>
            <div class="btn-row">
              <button type="button" class="btn-mini" data-do="rules-edit-cat" data-id="${c.id}">编辑</button>
              ${canMerge ? `<button type="button" class="btn-mini" data-do="rules-merge-cat" data-id="${c.id}">合并…</button>` : ""}
            </div>
          </div>
          <p class="arules-ai-hint">${
            c.ai_hint ? `AI 归类说明：${escapeHtml(c.ai_hint)}` : "未填写 AI 归类说明（仅按分类名语义识别）"
          }</p>
        </div>`;
    })
    .join("");

  return `
    <section class="section-card">
      <div class="section-header">
        <div>
          <h3>支出分类与 AI 归类边界</h3>
          <p class="hint-text">共 ${cats.length} 个分类（${activeCount} 个启用中）。清晰的「AI 归类说明」能显著提升截图与语音自动归类准确率</p>
        </div>
        <div class="btn-row">
          ${
            canReclassify
              ? `<button type="button" class="btn-soft-accent" data-do="rules-reclassify">让 AI 复查历史账单分类</button>`
              : ""
          }
          <button type="button" class="btn-primary" data-do="rules-edit-cat" data-id="0">+ 新增分类</button>
        </div>
      </div>
      <div class="arules-cat-grid">${itemsHtml}</div>
    </section>`;
}

/* ================= 3. 商户与收款人自动归类规则 ================= */

function formatRuleRange(r) {
  const minY = r.min_amount_cents != null ? r.min_amount_cents / 100 : null;
  const maxY = r.max_amount_cents != null ? r.max_amount_cents / 100 : null;
  if (minY != null && maxY != null) return `¥${minY} ~ ¥${maxY}`;
  if (minY != null) return `≥ ¥${minY}`;
  if (maxY != null) return `≤ ¥${maxY}`;
  return "不限金额";
}

function filteredRules() {
  const q = (state.rulesQuery || "").trim().toLowerCase();
  const cid = Number(state.rulesCatFilter) || 0;
  return (state.merchantRules || []).filter((r) => {
    if (cid > 0 && r.category_id !== cid) return false;
    if (!q) return true;
    const hay = `${r.pattern}\n${r.default_note || ""}\n${r.category_name || ""}`.toLowerCase();
    return hay.includes(q);
  });
}

function renderRulesTableInner() {
  const list = filteredRules();
  if (!list.length) {
    return `<p class="astats-empty">没有匹配的商户自动归类规则。</p>`;
  }

  const rows = list
    .map((r) => {
      const vis = getCategoryVisual(r.category_name, r.category_icon);
      const hasBound = r.min_amount_cents != null || r.max_amount_cents != null;
      return `
        <tr>
          <td>
            <strong>${escapeHtml(r.pattern)}</strong>
            ${r.match_type === "exact" ? ` <span class="mini-tag">完全匹配</span>` : ""}
          </td>
          <td>
            <span class="mini-tag" style="background:${vis.bg};color:${vis.color}">${escapeHtml(r.category_name)}</span>
            ${r.default_note ? `<span class="arules-note-text">${escapeHtml(r.default_note)}</span>` : ""}
          </td>
          <td>
            <span class="${hasBound ? "mini-tag" : "hint-text"}">${escapeHtml(formatRuleRange(r))}</span>
          </td>
          <td class="hint-text">
            ${r.hit_count ? `命中 ${r.hit_count} 次` : "尚未触发"} · ${r.origin === "builtin" ? "内置" : "自建"}
          </td>
          <td class="arules-act-col">
            <div class="btn-row" style="justify-content:flex-end;">
              <button type="button" class="btn-mini" data-do="rules-edit-rule" data-id="${r.id}">编辑</button>
              <button type="button" class="btn-mini danger" data-do="rules-del-rule" data-id="${r.id}">删除</button>
            </div>
          </td>
        </tr>`;
    })
    .join("");

  return `
    <div class="table-scroll">
      <table class="sample-table arules-table">
        <thead>
          <tr>
            <th>商户 / 收款人关键词</th>
            <th>自动归入分类 &amp; 默认备注</th>
            <th>金额条件</th>
            <th>来源与命中</th>
            <th style="text-align:right;">操作</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

function renderRulesCard() {
  const total = (state.merchantRules || []).length;
  const catFilter = Number(state.rulesCatFilter) || 0;
  const catOpts = [
    `<option value="0" ${catFilter === 0 ? "selected" : ""}>全部分类（${total} 条）</option>`,
    ...(state.categories || []).map((c) => {
      const cnt = (state.merchantRules || []).filter((r) => r.category_id === c.id).length;
      return `<option value="${c.id}" ${catFilter === c.id ? "selected" : ""}>${escapeHtml(c.name)}（${cnt}）</option>`;
    }),
  ].join("");

  return `
    <section class="section-card">
      <div class="section-header">
        <div>
          <h3>商户与收款人自动归类记忆</h3>
          <p class="hint-text">识别截图或语音时优先按此表直接归类（不劳烦 AI 猜）；支持按金额上限区分“零散停车费 vs 大额物业费”</p>
        </div>
        <button type="button" class="btn-primary" data-do="rules-edit-rule" data-id="0">+ 新增规则</button>
      </div>
      <div class="arules-filter-bar">
        <input id="arules-search-input" type="search" class="arules-search-input"
          value="${escapeHtml(state.rulesQuery)}"
          placeholder="搜索关键词、分类或默认备注…"
          data-input="rules-search" />
        <select class="pill-select astats-select ${catFilter > 0 ? "is-active-filter" : ""}"
          data-change="rules-cat-filter" aria-label="按分类筛选商户规则">
          ${catOpts}
        </select>
      </div>
      <div id="arules-table-box">${renderRulesTableInner()}</div>
    </section>`;
}

/* ================= 4. 不再提醒的固定账单 ================= */

function renderMutedCard() {
  const muted = state.mutedBills || [];
  if (!muted.length) return "";
  return `
    <section class="section-card">
      <div class="section-header">
        <div>
          <h3>已屏蔽的固定账单提醒</h3>
          <p class="hint-text">曾点过「不再提醒」的周期性账单；恢复后若当月未出现会在流水页温和提示</p>
        </div>
      </div>
      ${muted
        .map(
          (label, i) => `
          <div class="rule-row">
            <strong>${escapeHtml(label)}</strong>
            <button type="button" class="btn-mini" data-do="rules-unmute" data-id="${i}">恢复提醒</button>
          </div>`
        )
        .join("")}
    </section>`;
}

/* ================= 弹窗：编辑分类 / 合并分类 / AI 重整 / 编辑商户规则 ================= */

function openCategoryForm(cat) {
  openModal(`
    <h3>${cat ? `编辑分类「${escapeHtml(cat.name)}」` : "新增支出分类"}</h3>
    <form id="arules-cat-form">
      <div class="field-pair">
        <div class="field-group">
          <label for="acat-name">分类名称</label>
          <input id="acat-name" type="text" maxlength="20" value="${escapeHtml(cat?.name || "")}" placeholder="如：宠物" required />
        </div>
        <div class="field-group">
          <label for="acat-sort">排列顺序（越小越靠前）</label>
          <input id="acat-sort" type="number" min="1" max="999" value="${cat?.sort_order ?? 100}" />
        </div>
      </div>
      <div class="field-group">
        <label for="acat-icon">图标 Emoji（内置分类保持默认即显示专属矢量图标）</label>
        <input id="acat-icon" type="text" maxlength="16" value="${escapeHtml(cat?.icon || "📌")}" />
      </div>
      <div class="field-group">
        <label for="acat-tags">手填快捷标签（逗号或顿号分隔）</label>
        <input id="acat-tags" type="text" value="${escapeHtml((cat?.quick_tags || []).join("、"))}" placeholder="如：猫粮、猫砂、驱虫体检" />
      </div>
      <div class="field-group">
        <label for="acat-hint">AI 归类边界说明（告诉模型哪些消费优先归入此类）</label>
        <textarea id="acat-hint" rows="3" placeholder="写出典型场景或优先级说明…">${escapeHtml(cat?.ai_hint || "")}</textarea>
      </div>
      ${
        cat
          ? `<label class="check-line">
               <input id="acat-active" type="checkbox" ${cat.is_active ? "checked" : ""} />
               <span>启用此分类（停用后不在手记面板显示，历史账单保留原样）</span>
             </label>`
          : ""
      }
      <div class="btn-row">
        <button type="submit" id="acat-submit" class="btn-primary grow">保存分类</button>
        <button type="button" class="btn-outline" data-do="close">取消</button>
      </div>
      <div id="acat-error" class="form-error" role="alert"></div>
    </form>
  `);
  $("acat-name").focus();
  $("arules-cat-form").onsubmit = async (e) => {
    e.preventDefault();
    $("acat-error").textContent = "";
    $("acat-submit").disabled = true;
    try {
      const payload = {
        name: $("acat-name").value.trim(),
        sort_order: Number($("acat-sort").value) || 100,
        icon: $("acat-icon").value.trim() || "📌",
        quick_tags: $("acat-tags")
          .value.split(/[、,，]/)
          .map((s) => s.trim())
          .filter(Boolean),
        ai_hint: $("acat-hint").value.trim(),
      };
      if (cat) {
        payload.is_active = $("acat-active").checked;
        await api(`/api/v1/categories/${cat.id}`, { method: "PATCH", json: payload });
      } else {
        await api("/api/v1/categories", { method: "POST", json: payload });
      }
      closeModal();
      showToast(cat ? "分类已更新" : "新分类已创建");
      reloadAdmin();
    } catch (err) {
      if ($("acat-error")) {
        $("acat-error").textContent = err.message;
        $("acat-submit").disabled = false;
      } else {
        showToast(err.message);
      }
    }
  };
}

function openMergeModal(cat) {
  const targets = (state.categories || []).filter((c) => c.is_active && c.id !== cat.id);
  if (!targets.length) return showToast("没有其他启用中的分类可供合并");
  openModal(`
    <h3>合并分类「${escapeHtml(cat.name)}」</h3>
    <p class="sheet-text">将「${escapeHtml(cat.name)}」名下的历史账单与商户记忆规则全部搬入目标分类，并停用「${escapeHtml(cat.name)}」。合并后可在操作记录中一键撤销。</p>
    <div class="field-group">
      <label for="amerge-target">并入目标分类</label>
      <select id="amerge-target">
        ${targets.map((t) => `<option value="${t.id}">${escapeHtml(t.name)}</option>`).join("")}
      </select>
    </div>
    <div class="btn-row">
      <button type="button" class="btn-primary grow" data-do="rules-confirm-merge" data-id="${cat.id}">确认合并</button>
      <button type="button" class="btn-outline" data-do="close">取消</button>
    </div>
  `);
}

function openRuleForm(rule) {
  const activeCats = (state.categories || []).filter((c) => c.is_active || c.id === rule?.category_id);
  const minVal = rule?.min_amount_cents != null ? rule.min_amount_cents / 100 : "";
  const maxVal = rule?.max_amount_cents != null ? rule.max_amount_cents / 100 : "";

  openModal(`
    <h3>${rule ? `编辑规则「${escapeHtml(rule.pattern)}」` : "新增商户自动归类规则"}</h3>
    <form id="arules-rule-form">
      <div class="field-pair">
        <div class="field-group">
          <label for="arule-pat">商户或收款方关键词</label>
          <input id="arule-pat" type="text" value="${escapeHtml(rule?.pattern || "")}" placeholder="如：特来电、物业、(*强)" required />
        </div>
        <div class="field-group">
          <label for="arule-match">匹配方式</label>
          <select id="arule-match">
            <option value="contains" ${rule?.match_type !== "exact" ? "selected" : ""}>包含关键词（推荐）</option>
            <option value="exact" ${rule?.match_type === "exact" ? "selected" : ""}>名称完全一致</option>
          </select>
        </div>
      </div>
      <div class="field-pair">
        <div class="field-group">
          <label for="arule-cat">自动归入分类</label>
          <select id="arule-cat">
            ${activeCats
              .map((c) => `<option value="${c.id}" ${c.id === rule?.category_id ? "selected" : ""}>${escapeHtml(c.name)}</option>`)
              .join("")}
          </select>
        </div>
        <div class="field-group">
          <label for="arule-note">默认补充备注（选填）</label>
          <input id="arule-note" type="text" maxlength="80" value="${escapeHtml(rule?.default_note || "")}" placeholder="如：停车费、买菜" />
        </div>
      </div>
      <div class="field-pair">
        <div class="field-group">
          <label for="arule-min">最低金额（元，选填）</label>
          <input id="arule-min" type="number" min="0" step="0.01" value="${minVal}" placeholder="留空不限下限" />
        </div>
        <div class="field-group">
          <label for="arule-max">最高金额（元，选填）</label>
          <input id="arule-max" type="number" min="0.01" step="0.01" value="${maxVal}" placeholder="如填 70 表示 ≤¥70 命中" />
        </div>
      </div>
      <div class="btn-row">
        <button type="submit" id="arule-submit" class="btn-primary grow">保存规则</button>
        <button type="button" class="btn-outline" data-do="close">取消</button>
      </div>
      <div id="arule-error" class="form-error" role="alert"></div>
    </form>
  `);
  $("arule-pat").focus();
  $("arules-rule-form").onsubmit = async (e) => {
    e.preventDefault();
    $("arule-error").textContent = "";
    $("arule-submit").disabled = true;
    try {
      const minRaw = $("arule-min").value.trim();
      const maxRaw = $("arule-max").value.trim();
      const payload = {
        pattern: $("arule-pat").value.trim(),
        match_type: $("arule-match").value,
        category_id: Number($("arule-cat").value),
        default_note: $("arule-note").value.trim(),
        min_amount_yuan: minRaw === "" ? null : Number(minRaw),
        max_amount_yuan: maxRaw === "" ? null : Number(maxRaw),
      };
      if (rule) {
        await api(`/api/v1/merchant-rules/${rule.id}`, { method: "PATCH", json: payload });
      } else {
        await api("/api/v1/merchant-rules", { method: "POST", json: payload });
      }
      closeModal();
      showToast(rule ? "规则已修改" : "规则已添加");
      await loadAdminRules();
      rerenderAdmin();
    } catch (err) {
      if ($("arule-error")) {
        $("arule-error").textContent = err.message;
        $("arule-submit").disabled = false;
      } else {
        showToast(err.message);
      }
    }
  };
}

function openReclassifyResultModal(res) {
  state.lastReclassifyRes = res;
  openModal(`
    <h3>AI 建议调整 ${res.changes.length} 笔（共检查 ${res.scanned_count} 笔）</h3>
    <p class="sheet-text">勾选需要采纳的建议，确认后才会改动分类；改完后可随时撤销。</p>
    <div id="areclass-list" class="reclass-list">
      ${res.changes
        .map(
          (c, i) => `
          <label class="reclass-row">
            <input type="checkbox" data-reclass-idx="${i}" checked />
            <span class="reclass-main">
              <span><strong>${escapeHtml(c.label)}</strong> · ${yuan(c.amount_yuan)}</span>
              <span class="hint-text">${c.occurred_at.slice(0, 10)} · ${escapeHtml(c.from_category_name)} → <strong>${escapeHtml(c.to_category_name)}</strong></span>
            </span>
          </label>`
        )
        .join("")}
    </div>
    <div class="btn-row">
      <button type="button" class="btn-primary grow" data-do="rules-apply-reclassify">应用勾选的调整</button>
      <button type="button" class="btn-outline" data-do="close">取消</button>
    </div>
  `);
}

/* ================= 主渲染入口与动作 ================= */

export function renderAdminRules() {
  const head = `
    <header class="page-header">
      <div>
        <h2>分类与归类</h2>
        <p class="page-subtitle">全局判定参数、分类边界与商户自动归类规则</p>
      </div>
    </header>`;

  if (!state.prefs) {
    return head + `<section class="section-card"><p class="hint-text">正在读取分类与规则设置…</p></section>`;
  }

  return [
    head,
    renderPrefsCard(),
    renderCategoriesCard(),
    renderRulesCard(),
    renderMutedCard(),
  ].join("");
}

export const RULES_ACTIONS = {
  async "rules-save-prefs"(_, btn) {
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "保存中…";
    try {
      const aliases = $("pref-couple-aliases")
        .value.split(/[、,，;；\n]/)
        .map((s) => s.trim())
        .filter(Boolean);
      state.prefs = await api("/api/v1/preferences", {
        method: "PUT",
        json: {
          large_transfer_yuan: Number($("pref-transfer-yuan").value),
          major_expense_yuan: Number($("pref-major-yuan").value),
          review_expire_hours: Number($("pref-expire-hours").value),
          couple_aliases: aliases,
        },
      });
      showToast("判定参数已保存并立即生效");
      rerenderAdmin();
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  },
  "rules-edit-cat"(idStr) {
    const id = Number(idStr);
    const cat = id ? (state.categories || []).find((c) => c.id === id) : null;
    openCategoryForm(cat);
  },
  "rules-merge-cat"(idStr) {
    const cat = (state.categories || []).find((c) => c.id === Number(idStr));
    if (cat) openMergeModal(cat);
  },
  async "rules-confirm-merge"(sourceIdStr, btn) {
    const sourceId = Number(sourceIdStr);
    const targetId = Number($("amerge-target").value);
    const source = (state.categories || []).find((c) => c.id === sourceId);
    const target = (state.categories || []).find((c) => c.id === targetId);
    if (!source || !target) return;
    const { changed, batch } = await onceOnly(btn, () => post(`/categories/${sourceId}/merge`, { into_category_id: targetId }));
    closeModal();
    reloadAdmin();
    offerUndo(`「${source.name}」已并入「${target.name}」（搬移 ${changed} 笔）`, batch, reloadAdmin);
  },
  async "rules-reclassify"(_, btn) {
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "AI 正在逐笔复查，请稍候…";
    try {
      const res = await post("/categories/reclassify", {});
      if (!res.changes.length) {
        showToast(`已检查 ${res.scanned_count} 笔账单，分类均合理无需调整`);
      } else {
        openReclassifyResultModal(res);
      }
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  },
  async "rules-apply-reclassify"(_, btn) {
    const res = state.lastReclassifyRes;
    if (!res) return closeModal();
    const picked = [...$("areclass-list").querySelectorAll("[data-reclass-idx]:checked")].map(
      (el) => res.changes[Number(el.dataset.reclassIdx)]
    );
    if (!picked.length) return closeModal();
    const done = await onceOnly(btn, () => post("/categories/reclassify", { apply: picked }));
    closeModal();
    reloadAdmin();
    showToast(
      `已批量调整 ${done.changed_count} 笔账单分类`,
      "撤销",
      guarded(async () => {
        await post("/categories/reclassify", {
          apply: picked.map((c) => ({
            id: c.id,
            from_category_id: c.to_category_id,
            to_category_id: c.from_category_id,
          })),
        });
        showToast("已恢复原来的分类");
        reloadAdmin();
      }),
      10000
    );
  },
  "rules-search"(_, input) {
    state.rulesQuery = input.value;
    const box = $("arules-table-box");
    if (box) box.innerHTML = renderRulesTableInner();
  },
  "rules-cat-filter"(_, select) {
    // 只换表格里的内容，不重画整栏：上面的参数可能改了还没保存
    state.rulesCatFilter = Number(select.value) || 0;
    select.classList.toggle("is-active-filter", state.rulesCatFilter > 0);
    $("arules-table-box").innerHTML = renderRulesTableInner();
  },
  "rules-edit-rule"(idStr) {
    const id = Number(idStr);
    const rule = id ? (state.merchantRules || []).find((r) => r.id === id) : null;
    openRuleForm(rule);
  },
  async "rules-del-rule"(idStr) {
    const rule = (state.merchantRules || []).find((r) => r.id === Number(idStr));
    if (!rule) return;
    if (!window.confirm(`删除自动归类规则「${rule.pattern} → ${rule.category_name}」？`)) return;
    await api(`/api/v1/merchant-rules/${rule.id}`, { method: "DELETE" });
    showToast(`已移除规则「${rule.pattern}」`);
    await loadAdminRules();
    rerenderAdmin();
  },
  async "rules-unmute"(idxStr) {
    const label = (state.mutedBills || [])[Number(idxStr)];
    if (!label) return;
    await post("/hints/bills", { label, skip: false });
    showToast(`已恢复「${label}」的固定账单提醒`);
    await loadAdminRules();
    rerenderAdmin();
  },
};
