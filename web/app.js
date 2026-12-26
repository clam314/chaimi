import { compressImageFile } from "./compress.js";

const TOKEN_KEY = "jz_auth_token";
const LAST_CAT_KEY = "jz_last_cat_id";

const state = {
  token: localStorage.getItem(TOKEN_KEY) || "",
  actor: null,
  users: [],
  categories: [],
  selectedCatId: Number(localStorage.getItem(LAST_CAT_KEY)) || null,
  calcExpr: "",
  reviewOpen: false,
  statsMode: "month", // "month" | "year"
  statsPeriod: "",
  availableMonths: [],
  pollTimer: null,
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function todayStr() {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function showToast(msg, actionText = "", onAction = null, duration = 3200) {
  const box = $("toast-container");
  const el = document.createElement("div");
  el.className = "toast";
  const span = document.createElement("span");
  span.textContent = msg;
  el.appendChild(span);
  if (actionText && onAction) {
    const btn = document.createElement("button");
    btn.className = "toast-action";
    btn.textContent = actionText;
    btn.onclick = () => {
      el.remove();
      onAction();
    };
    el.appendChild(btn);
  }
  box.appendChild(el);
  setTimeout(() => el.remove(), duration);
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) {
    headers["Authorization"] = `Bearer ${state.token}`;
  }
  if (options.json !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(options.json);
    delete options.json;
  }
  const resp = await fetch(path, { ...options, headers });
  if (resp.status === 401) {
    state.token = "";
    localStorage.removeItem(TOKEN_KEY);
    showPairScreen();
    throw new Error("请先输入家庭配对码");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `请求失败 (${resp.status})`);
  }
  return data;
}

/* ================= 首次配对登录 ================= */

async function showPairScreen() {
  $("app-shell").classList.add("hidden");
  $("pair-screen").classList.remove("hidden");
  const res = await fetch("/api/v1/auth/members").then((r) => r.json()).catch(() => ({ members: [] }));
  const members = res.members || [];
  let chosen = members[0]?.name || "";
  const container = $("pair-members");

  const renderChoices = () => {
    container.innerHTML = members
      .map(
        (m) =>
          `<button type="button" class="member-choice-btn ${m.name === chosen ? "selected" : ""}" data-name="${escapeHtml(m.name)}">${escapeHtml(m.name)}</button>`
      )
      .join("");
    container.querySelectorAll(".member-choice-btn").forEach((btn) => {
      btn.onclick = () => {
        chosen = btn.dataset.name;
        renderChoices();
      };
    });
  };
  renderChoices();

  $("pair-submit-btn").onclick = async () => {
    $("pair-error").textContent = "";
    const code = $("pair-code-input").value.trim();
    if (!chosen || !code) {
      $("pair-error").textContent = "请选择成员并输入家庭口令";
      return;
    }
    try {
      const data = await api("/api/v1/auth/pair", {
        method: "POST",
        json: { pair_code: code, user_name: chosen, device_label: navigator.userAgent },
      });
      state.token = data.token;
      localStorage.setItem(TOKEN_KEY, data.token);
      $("pair-code-input").value = "";
      await bootApp();
    } catch (err) {
      $("pair-error").textContent = err.message;
    }
  };
}

/* ================= 主界面初始化 ================= */

async function refreshMeta() {
  const meta = await api("/api/v1/meta");
  state.actor = meta.actor;
  state.users = meta.users;
  state.categories = meta.categories;

  const activeCats = state.categories.filter((c) => c.is_active);
  if (!activeCats.some((c) => c.id === state.selectedCatId)) {
    const defCat = activeCats.find((c) => c.name === "日常吃喝") || activeCats[0];
    state.selectedCatId = defCat ? defCat.id : null;
  }

  updateBadgeCount(meta.counts.review_queue_count + meta.counts.waiting_inbox_count);
  $("current-actor-name").textContent = state.actor.user_name;
  return meta;
}

function updateBadgeCount(cnt) {
  const dot = $("nav-review-dot");
  if (cnt > 0) {
    dot.textContent = cnt > 99 ? "99+" : String(cnt);
    dot.classList.remove("hidden");
  } else {
    dot.classList.add("hidden");
  }
}

async function bootApp() {
  try {
    await refreshMeta();
  } catch {
    return showPairScreen();
  }
  $("pair-screen").classList.add("hidden");
  $("app-shell").classList.remove("hidden");
  $("manual-date-input").value = todayStr();
  renderRecordCategories();
  populateFilterSelects();
}

/* ================= Tab 切换 ================= */

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

async function switchTab(tabId) {
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
  document.querySelectorAll(".tab-page").forEach((p) => p.classList.toggle("active", p.id === tabId));

  if (tabId === "tab-record") {
    renderRecordCategories();
  } else if (tabId === "tab-list") {
    await Promise.all([loadInboxStatus(), loadReviewQueue(), loadExpensesList()]);
  } else if (tabId === "tab-stats") {
    await loadStatsPage();
  } else if (tabId === "tab-settings") {
    await loadSettingsPage();
  }
}

/* ================= Tab 1: 记账首屏 ================= */

function getSelectedCategory() {
  const activeCats = state.categories.filter((c) => c.is_active);
  return activeCats.find((c) => c.id === state.selectedCatId) || activeCats[0];
}

function renderRecordCategories() {
  const activeCats = state.categories.filter((c) => c.is_active);
  const sel = getSelectedCategory();
  if (sel) {
    state.selectedCatId = sel.id;
    $("selected-cat-badge").textContent = `${sel.icon} ${sel.name}`;
  }

  $("record-cat-grid").innerHTML = activeCats
    .map(
      (c) => `
      <button type="button" class="cat-cell ${c.id === state.selectedCatId ? "selected" : ""}" data-id="${c.id}">
        <span class="cat-cell-icon">${escapeHtml(c.icon)}</span>
        <span class="cat-cell-name">${escapeHtml(c.name)}</span>
      </button>`
    )
    .join("");

  $("record-cat-grid").querySelectorAll(".cat-cell").forEach((el) => {
    el.onclick = () => {
      state.selectedCatId = Number(el.dataset.id);
      localStorage.setItem(LAST_CAT_KEY, String(state.selectedCatId));
      renderRecordCategories();
    };
  });

  renderQuickTags(sel ? sel.quick_tags : []);
}

function renderQuickTags(tags) {
  const curNote = $("manual-note-input").value.trim();
  $("quick-tags-bar").innerHTML = (tags || [])
    .map(
      (t) =>
        `<button type="button" class="tag-chip ${curNote === t ? "active" : ""}" data-tag="${escapeHtml(t)}">${escapeHtml(t)}</button>`
    )
    .join("");

  $("quick-tags-bar").querySelectorAll(".tag-chip").forEach((chip) => {
    chip.onclick = () => {
      const t = chip.dataset.tag;
      const input = $("manual-note-input");
      input.value = input.value.trim() === t ? "" : t;
      renderQuickTags(tags);
    };
  });
}

$("manual-note-input").addEventListener("input", () => {
  const sel = getSelectedCategory();
  renderQuickTags(sel ? sel.quick_tags : []);
});

/* 计算器逻辑（支持 15+23.5-2 简单加减） */
function evalExpression(expr) {
  if (!expr) return 0;
  const cleaned = expr.replace(/[+\-.]+$/, "");
  if (!cleaned) return 0;
  const tokens = cleaned.match(/[+-]?\d+(?:\.\d+)?/g);
  if (!tokens) return 0;
  const sum = tokens.reduce((acc, t) => acc + parseFloat(t), 0);
  return Math.max(0, Math.round(sum * 100) / 100);
}

function updateCalcDisplay() {
  const expr = state.calcExpr;
  const hasOp = /[+-]/.test(expr.slice(1));
  const val = evalExpression(expr);
  if (!expr) {
    $("calc-expr-hint").textContent = "";
    $("calc-amount-text").textContent = "0";
  } else if (hasOp) {
    $("calc-expr-hint").textContent = expr + " =";
    $("calc-amount-text").textContent = val.toFixed(2).replace(/\.00$/, "");
  } else {
    $("calc-expr-hint").textContent = "";
    $("calc-amount-text").textContent = expr;
  }
}

$("keypad").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-key]");
  if (!btn) return;
  const key = btn.dataset.key;

  if (key === "CLEAR") {
    state.calcExpr = "";
    updateCalcDisplay();
    return;
  }
  if (key === "BACK") {
    state.calcExpr = state.calcExpr.slice(0, -1);
    updateCalcDisplay();
    return;
  }
  if (key === "SUBMIT") {
    await submitManualExpense();
    return;
  }
  if (key === "+" || key === "-") {
    if (!state.calcExpr) return;
    if (/[+-]$/.test(state.calcExpr)) {
      state.calcExpr = state.calcExpr.slice(0, -1) + key;
    } else {
      state.calcExpr += key;
    }
    updateCalcDisplay();
    return;
  }
  if (key === ".") {
    const parts = state.calcExpr.split(/[+-]/);
    const curPart = parts[parts.length - 1];
    if (curPart.includes(".")) return;
    state.calcExpr += curPart ? "." : "0.";
    updateCalcDisplay();
    return;
  }
  // 数字 0-9：限制小数点后最多 2 位、单笔不超过 7 位整数
  const parts = state.calcExpr.split(/[+-]/);
  const curPart = parts[parts.length - 1];
  if (curPart.includes(".") && curPart.split(".")[1].length >= 2) return;
  if (!curPart.includes(".") && curPart.length >= 7) return;
  if (curPart === "0") {
    state.calcExpr = state.calcExpr.slice(0, -1) + key;
  } else {
    state.calcExpr += key;
  }
  updateCalcDisplay();
});

let submittingManual = false;
async function submitManualExpense() {
  if (submittingManual) return;
  const amt = evalExpression(state.calcExpr);
  if (amt <= 0) {
    showToast("请输入大于 0 的金额");
    return;
  }
  const cat = getSelectedCategory();
  if (!cat) return;

  const note = $("manual-note-input").value.trim();
  const dateVal = $("manual-date-input").value || todayStr();
  const reqId = `web_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;

  submittingManual = true;
  $("key-submit-btn").disabled = true;
  try {
    const res = await api("/api/v1/expenses", {
      method: "POST",
      json: {
        request_id: reqId,
        amount_yuan: amt,
        category_id: cat.id,
        note,
        occurred_at: dateVal === todayStr() ? undefined : `${dateVal} 12:00:00`,
      },
    });
    state.calcExpr = "";
    $("manual-note-input").value = "";
    updateCalcDisplay();
    renderQuickTags(cat.quick_tags);
    showToast(`✅ 已记：${cat.icon} ${cat.name} ¥${res.expense.amount_yuan.toFixed(2)}`, "撤销", async () => {
      await api(`/api/v1/expenses/${res.expense.id}`, { method: "DELETE" });
      showToast("已撤销刚才那笔记录");
    });
  } catch (err) {
    showToast(err.message);
  } finally {
    submittingManual = false;
    $("key-submit-btn").disabled = false;
  }
}

/* 收件箱：批量传截图（前端压缩后上传，丢完即走） */
$("inbox-file-input").addEventListener("change", async (e) => {
  const rawFiles = Array.from(e.target.files || []);
  e.target.value = "";
  if (!rawFiles.length) return;

  showToast(`正在压缩并上传 ${rawFiles.length} 张截图…`);
  try {
    const compressed = await Promise.all(rawFiles.map((f) => compressImageFile(f)));
    const fd = new FormData();
    compressed.forEach((f) => fd.append("files", f, f.name));
    const extraNote = $("quick-text-input").value.trim();
    if (extraNote) {
      fd.append("text", extraNote);
      $("quick-text-input").value = "";
    }
    const res = await api("/api/v1/inbox", { method: "POST", body: fd });
    showToast(res.message || "已放入收件箱，后台识别中");
    pollInboxUntilSettled();
  } catch (err) {
    showToast(err.message);
  }
});

/* 收件箱：一句话快记 */
$("quick-text-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const txt = $("quick-text-input").value.trim();
  if (!txt) return;
  $("quick-text-input").value = "";
  try {
    const res = await api("/api/v1/inbox", { method: "POST", json: { text: txt } });
    showToast(res.message || "已收进收件箱，后台识别归类中");
    pollInboxUntilSettled();
  } catch (err) {
    $("quick-text-input").value = txt;
    showToast(err.message);
  }
});

function pollInboxUntilSettled() {
  clearTimeout(state.pollTimer);
  let checks = 0;
  const tick = async () => {
    checks += 1;
    try {
      const meta = await refreshMeta();
      if (document.querySelector("#tab-list.active")) {
        await Promise.all([loadInboxStatus(), loadReviewQueue(), loadExpensesList()]);
      }
      if (meta.counts.waiting_inbox_count > 0 && checks < 10) {
        state.pollTimer = setTimeout(tick, 2200);
      }
    } catch {
      /* ignore transient poll error */
    }
  };
  state.pollTimer = setTimeout(tick, 2000);
}

/* ================= Tab 2: 流水与核对 ================= */

function populateFilterSelects() {
  const userSel = $("filter-user");
  userSel.innerHTML =
    `<option value="">全部成员</option>` +
    state.users.map((u) => `<option value="${u.id}">${escapeHtml(u.name)}</option>`).join("");

  const catSel = $("filter-category");
  catSel.innerHTML =
    `<option value="">全部分类</option>` +
    state.categories.map((c) => `<option value="${c.id}">${escapeHtml(c.icon)} ${escapeHtml(c.name)}</option>`).join("");
}

async function loadMonthFilterOptions() {
  const stats = await api("/api/v1/stats/monthly");
  state.availableMonths = stats.available_months || [];
  const sel = $("filter-month");
  const cur = sel.value;
  sel.innerHTML =
    `<option value="">全部时间</option>` +
    state.availableMonths.map((m) => `<option value="${m}">${m}</option>`).join("");
  if (cur && state.availableMonths.includes(cur)) {
    sel.value = cur;
  }
}

["filter-month", "filter-user", "filter-category"].forEach((id) => {
  $(id).addEventListener("change", () => loadExpensesList());
});

let kwTimer = null;
$("filter-keyword").addEventListener("input", () => {
  clearTimeout(kwTimer);
  kwTimer = setTimeout(() => loadExpensesList(), 250);
});

async function loadInboxStatus() {
  const data = await api("/api/v1/inbox/recent");
  const waiting = (data.jobs || []).filter((j) =>
    ["pending", "processing", "waiting_retry"].includes(j.status)
  );
  const card = $("inbox-status-card");
  if (!waiting.length) {
    card.classList.add("hidden");
    return;
  }
  const hasRetry = waiting.some((j) => j.status === "waiting_retry");
  const errSample = waiting.find((j) => j.error_msg)?.error_msg || "";
  card.classList.remove("hidden");
  card.innerHTML = `
    <div>
      <div>⏳ 有 ${waiting.length} 条收件箱素材${hasRetry ? "等待重试识别" : "正在识别中…"}</div>
      ${errSample ? `<div style="font-size:12px;font-weight:400;margin-top:3px;">原因：${escapeHtml(errSample)}</div>` : ""}
    </div>
    ${hasRetry ? `<button type="button" id="retry-inbox-now-btn" class="btn-mini primary">立即重试</button>` : ""}
  `;
  const rbtn = $("retry-inbox-now-btn");
  if (rbtn) {
    rbtn.onclick = async () => {
      rbtn.disabled = true;
      rbtn.textContent = "重试中…";
      for (const j of waiting) {
        await api(`/api/v1/inbox/${j.id}/retry`, { method: "POST" }).catch(() => {});
      }
      await refreshMeta();
      await Promise.all([loadInboxStatus(), loadReviewQueue(), loadExpensesList()]);
    };
  }
}

$("review-toggle-btn").addEventListener("click", () => {
  state.reviewOpen = !state.reviewOpen;
  $("review-list-container").classList.toggle("hidden", !state.reviewOpen);
  $("review-chevron").textContent = state.reviewOpen ? "收起 ▴" : "展开 ▾";
});

async function loadReviewQueue() {
  const data = await api("/api/v1/review-queue");
  const wrap = $("review-banner-wrap");
  const list = $("review-list-container");

  if (!data.count) {
    wrap.classList.add("hidden");
    await refreshMeta();
    return;
  }

  wrap.classList.remove("hidden");
  $("review-banner-title").textContent = `📋 有 ${data.count} 笔账单待顺手核对`;
  list.classList.toggle("hidden", !state.reviewOpen);
  $("review-chevron").textContent = state.reviewOpen ? "收起 ▴" : "展开 ▾";

  list.innerHTML = data.items
    .map((it) => {
      const isHeld = it.status === "pending_confirm";
      const pill = isHeld
        ? `<span class="status-pill pill-held">暂挂起未计入总额</span>`
        : `<span class="status-pill pill-counted">已暂按[${escapeHtml(it.category_name)}]计入</span>`;
      const title = it.note || it.merchant || it.category_name;
      const hasDupTarget = Boolean(it.duplicate_of_id);

      return `
        <div class="review-item-card" data-id="${it.id}">
          <div class="review-top">
            <div>
              ${pill}
              <span class="review-title">${escapeHtml(it.category_icon)} ${escapeHtml(title)}</span>
              <div style="font-size:12px;color:var(--text-sub);margin-top:2px;">
                ${escapeHtml(it.occurred_at.slice(0, 16))} · ${escapeHtml(it.user_name)}
              </div>
            </div>
            <span class="review-amt">¥${it.amount_yuan.toFixed(2)}</span>
          </div>
          <div class="review-reason">${escapeHtml(it.review_reason || "请顺手核对")}</div>
          <div class="review-actions">
            ${
              hasDupTarget
                ? `<button type="button" class="btn-mini primary" data-act="merge" data-id="${it.id}">确认重复·合并删重</button>
                   <button type="button" class="btn-mini" data-act="confirm" data-id="${it.id}">不是重复·保留两笔</button>`
                : `<button type="button" class="btn-mini primary" data-act="confirm" data-id="${it.id}">${isHeld ? "计入家庭支出" : "没问题"}</button>
                   <button type="button" class="btn-mini" data-act="edit" data-id="${it.id}">改分类/备注</button>
                   <button type="button" class="btn-mini danger" data-act="discard" data-id="${it.id}">忽略删除</button>`
            }
            ${it.image_url ? `<button type="button" class="btn-mini" data-act="img" data-url="${escapeHtml(it.image_url)}">看原图</button>` : ""}
          </div>
        </div>
      `;
    })
    .join("");

  list.querySelectorAll("[data-act]").forEach((btn) => {
    btn.onclick = async () => {
      const act = btn.dataset.act;
      const id = Number(btn.dataset.id);
      const item = data.items.find((x) => x.id === id);
      if (act === "img") {
        openImageModal(btn.dataset.url);
        return;
      }
      if (act === "edit" && item) {
        openEditExpenseModal(item, true);
        return;
      }
      const actionMap = {
        confirm: "confirm",
        merge: "merge_into_existing",
        discard: "discard",
      };
      await api(`/api/v1/expenses/${id}/resolve`, {
        method: "POST",
        json: { action: actionMap[act] },
      });
      showToast("已处理");
      await refreshMeta();
      await Promise.all([loadReviewQueue(), loadExpensesList()]);
    };
  });
}

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
const SOURCE_LABELS = { ai_image: "📷识图", ai_text: "🤖快记", muse: "🗣️Muse" };

async function loadExpensesList() {
  if (!$("filter-month").options.length) {
    await loadMonthFilterOptions();
  }
  const params = new URLSearchParams({ limit: "200" });
  if ($("filter-month").value) params.set("month", $("filter-month").value);
  if ($("filter-user").value) params.set("user_id", $("filter-user").value);
  if ($("filter-category").value) params.set("category_id", $("filter-category").value);
  if ($("filter-keyword").value.trim()) params.set("keyword", $("filter-keyword").value.trim());

  const data = await api(`/api/v1/expenses?${params.toString()}`);
  $("filter-summary-pill").textContent = `${data.total_count} 笔 · ¥${data.active_sum_yuan.toFixed(0)}`;

  const listEl = $("expenses-timeline");
  if (!data.expenses.length) {
    listEl.innerHTML = `<div style="text-align:center;color:var(--text-sub);padding:40px 0;">暂无匹配的支出记录</div>`;
    return;
  }

  // Group by YYYY-MM-DD
  const groups = new Map();
  for (const e of data.expenses) {
    const day = e.occurred_at.slice(0, 10);
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day).push(e);
  }

  let html = "";
  for (const [day, items] of groups.entries()) {
    const dt = new Date(day + "T00:00:00");
    const wk = WEEKDAYS[dt.getDay()] || "";
    const daySum = items.reduce((s, x) => s + x.amount_yuan, 0);
    html += `
      <div class="day-group">
        <div class="day-header">
          <span>${day} ${wk}</span>
          <span>支出 ¥${daySum.toFixed(2)}</span>
        </div>
        <div class="day-card">
          ${items
            .map((it) => {
              const title = it.note
                ? `${it.category_name} · ${it.note}`
                : it.merchant
                ? `${it.category_name} · ${it.merchant}`
                : it.category_name;
              const srcTag = SOURCE_LABELS[it.source]
                ? `<span class="mini-tag">${SOURCE_LABELS[it.source]}</span>`
                : "";
              const qMark = it.needs_review ? `<span class="mini-tag" style="background:#FEF3C7;color:#92400E;">❓待核对</span>` : "";
              return `
                <div class="exp-row" data-exp-id="${it.id}">
                  <div class="exp-icon">${escapeHtml(it.category_icon)}</div>
                  <div class="exp-main">
                    <div class="exp-title-line">
                      <span class="exp-title">${escapeHtml(title)}</span>
                    </div>
                    <div class="exp-sub">
                      <span>${it.occurred_at.slice(11, 16)}</span>
                      <span>${escapeHtml(it.user_name)}</span>
                      ${it.merchant && it.note ? `<span>${escapeHtml(it.merchant)}</span>` : ""}
                      ${srcTag}
                      ${qMark}
                    </div>
                  </div>
                  <div class="exp-amt">-¥${it.amount_yuan.toFixed(2)}</div>
                </div>
              `;
            })
            .join("")}
        </div>
      </div>
    `;
  }
  listEl.innerHTML = html;

  const byId = new Map(data.expenses.map((x) => [x.id, x]));
  listEl.querySelectorAll(".exp-row").forEach((row) => {
    row.onclick = () => {
      const exp = byId.get(Number(row.dataset.expId));
      if (exp) openEditExpenseModal(exp, false);
    };
  });
}

/* ================= 账单详情编辑弹窗 & 原图查看 ================= */

function openModal(innerHtml) {
  $("modal-sheet").innerHTML = innerHtml;
  $("modal-backdrop").classList.remove("hidden");
}

function closeModal() {
  $("modal-backdrop").classList.add("hidden");
  $("modal-sheet").innerHTML = "";
}

$("modal-backdrop").addEventListener("click", (e) => {
  if (e.target === $("modal-backdrop")) closeModal();
});

function openImageModal(url) {
  openModal(`
    <h3>原始账单凭证</h3>
    <img src="${escapeHtml(url)}" class="receipt-preview-img" alt="凭证原图" />
    <button type="button" class="btn-outline full-width" id="close-img-modal">关闭</button>
  `);
  $("close-img-modal").onclick = closeModal;
}

function openEditExpenseModal(exp, isResolving = false) {
  const catOpts = state.categories
    .filter((c) => c.is_active || c.id === exp.category_id)
    .map(
      (c) =>
        `<option value="${c.id}" ${c.id === exp.category_id ? "selected" : ""}>${escapeHtml(c.icon)} ${escapeHtml(c.name)}</option>`
    )
    .join("");
  const userOpts = state.users
    .map((u) => `<option value="${u.id}" ${u.id === exp.user_id ? "selected" : ""}>${escapeHtml(u.name)}</option>`)
    .join("");

  openModal(`
    <h3>${isResolving ? "核对并入账" : "编辑账单明细"}</h3>
    ${exp.image_url ? `<img src="${escapeHtml(exp.image_url)}" class="receipt-preview-img" alt="凭证原图" />` : ""}
    <div class="field-group">
      <label>金额 (元)</label>
      <input id="edit-amt" type="number" step="0.01" value="${exp.amount_yuan}" />
    </div>
    <div class="field-group">
      <label>分类</label>
      <select id="edit-cat">${catOpts}</select>
    </div>
    <div class="field-group">
      <label>物品 / 用途备注</label>
      <input id="edit-note" type="text" value="${escapeHtml(exp.note)}" placeholder="如：插排、停车费、托育餐费" />
    </div>
    <div class="field-group">
      <label>商户 / 收款方</label>
      <input id="edit-merchant" type="text" value="${escapeHtml(exp.merchant)}" placeholder="选填" />
    </div>
    <div class="field-group">
      <label>日期时间</label>
      <input id="edit-date" type="text" value="${escapeHtml(exp.occurred_at)}" />
    </div>
    <div class="field-group">
      <label>记账成员</label>
      <select id="edit-user">${userOpts}</select>
    </div>
    ${
      exp.merchant
        ? `<label style="display:flex;align-items:center;gap:6px;font-size:13px;margin-bottom:14px;">
             <input id="edit-save-rule" type="checkbox" checked style="width:auto;" />
             记住「${escapeHtml(exp.merchant)}」以后自动归入所选分类
           </label>`
        : ""
    }
    <div class="btn-row">
      <button type="button" id="edit-save-btn" class="btn-primary" style="flex:1;">保存</button>
      <button type="button" id="edit-del-btn" class="btn-outline" style="color:var(--danger);">删除</button>
      <button type="button" id="edit-cancel-btn" class="btn-outline">取消</button>
    </div>
  `);

  $("edit-cancel-btn").onclick = closeModal;

  $("edit-save-btn").onclick = async () => {
    const payload = {
      amount_yuan: parseFloat($("edit-amt").value),
      category_id: Number($("edit-cat").value),
      note: $("edit-note").value.trim(),
      merchant: $("edit-merchant").value.trim(),
      occurred_at: $("edit-date").value.trim(),
      user_id: Number($("edit-user").value),
      needs_review: false,
      status: "active",
      save_merchant_rule: Boolean($("edit-save-rule")?.checked),
    };
    if (isResolving) {
      await api(`/api/v1/expenses/${exp.id}/resolve`, {
        method: "POST",
        json: { action: "update", ...payload },
      });
    } else {
      await api(`/api/v1/expenses/${exp.id}`, { method: "PATCH", json: payload });
    }
    closeModal();
    showToast("已保存更新");
    await refreshMeta();
    await Promise.all([loadReviewQueue(), loadExpensesList()]);
  };

  $("edit-del-btn").onclick = async () => {
    await api(`/api/v1/expenses/${exp.id}`, { method: "DELETE" });
    closeModal();
    showToast("已删除该笔账单", "撤销", async () => {
      await api(`/api/v1/expenses/${exp.id}/restore`, { method: "POST" });
      await loadExpensesList();
    });
    await refreshMeta();
    await Promise.all([loadReviewQueue(), loadExpensesList()]);
  };
}

/* ================= Tab 3: 统计看板 ================= */

$("mode-month-btn").onclick = () => {
  state.statsMode = "month";
  state.statsPeriod = "";
  $("mode-month-btn").classList.add("active");
  $("mode-year-btn").classList.remove("active");
  loadStatsPage();
};

$("mode-year-btn").onclick = () => {
  state.statsMode = "year";
  state.statsPeriod = "";
  $("mode-year-btn").classList.add("active");
  $("mode-month-btn").classList.remove("active");
  loadStatsPage();
};

$("stats-period-select").onchange = () => {
  state.statsPeriod = $("stats-period-select").value;
  loadStatsPage();
};

async function loadStatsPage() {
  const probe = await api("/api/v1/stats/monthly");
  const months = probe.available_months || [];
  const curYm = todayStr().slice(0, 7);
  const years = Array.from(new Set(months.map((m) => m.slice(0, 4))));
  if (!years.includes(curYm.slice(0, 4))) years.unshift(curYm.slice(0, 4));

  const sel = $("stats-period-select");
  if (state.statsMode === "month") {
    const opts = months.includes(curYm) ? months : [curYm, ...months];
    if (!state.statsPeriod) {
      // 默认优先展示最新有数据的月份，避免当月0数据时一片空白
      state.statsPeriod = months[0] || curYm;
    }
    sel.innerHTML = opts.map((m) => `<option value="${m}">${m}</option>`).join("");
  } else {
    if (!state.statsPeriod) state.statsPeriod = years[0];
    sel.innerHTML = years.map((y) => `<option value="${y}">${y} 全年</option>`).join("");
  }
  sel.value = state.statsPeriod;

  const data = await api(`/api/v1/stats/monthly?month=${encodeURIComponent(state.statsPeriod)}`);

  let diffText = "上期无记录";
  if (data.prev_total_yuan > 0) {
    const sign = data.diff_yuan >= 0 ? "+" : "";
    diffText = `较 ${data.prev_period} ${sign}¥${data.diff_yuan.toFixed(0)} (${sign}${data.diff_pct}%)`;
  }

  $("stats-hero-card").innerHTML = `
    <div class="hero-label">${escapeHtml(data.period)} 总支出</div>
    <div class="hero-total">¥${data.total_yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</div>
    <div class="hero-meta">
      <span>共 ${data.total_count} 笔支出</span>
      <span>${escapeHtml(diffText)}</span>
    </div>
    <div class="hero-users">
      ${data.by_user
        .map((u) => `<span>${escapeHtml(u.user_name)}：¥${u.amount_yuan.toFixed(0)} (${u.share_pct}%)</span>`)
        .join("")}
    </div>
  `;

  const catList = $("stats-category-list");
  if (!data.by_category.length) {
    catList.innerHTML = `<p class="hint-text">本期暂无支出记录</p>`;
  } else {
    catList.innerHTML = data.by_category
      .map(
        (c) => `
        <div class="stat-cat-item">
          <div class="stat-cat-head" data-cid="${c.category_id}">
            <div>
              <strong>${escapeHtml(c.icon)} ${escapeHtml(c.category_name)}</strong>
              <span class="hint-text" style="margin-left:6px;">${c.count} 笔 · ${c.share_pct}%</span>
            </div>
            <strong>¥${c.amount_yuan.toFixed(2)}</strong>
          </div>
          <div class="stat-bar-track">
            <div class="stat-bar-fill" style="width:${Math.max(2, c.share_pct)}%"></div>
          </div>
          <div class="stat-cat-detail hidden" id="cat-detail-${c.category_id}">
            ${c.top_items
              .map(
                (t) => `
                <div class="sub-item-row">
                  <span>${escapeHtml(t.label)} (${t.count}笔)</span>
                  <span>¥${t.amount_yuan.toFixed(2)}</span>
                </div>`
              )
              .join("")}
            <div style="margin-top:8px;text-align:right;">
              <button type="button" class="btn-mini" data-jump-cat="${c.category_id}">查看该类全部流水 →</button>
            </div>
          </div>
        </div>`
      )
      .join("");

    catList.querySelectorAll(".stat-cat-head").forEach((head) => {
      head.onclick = () => {
        const det = $(`cat-detail-${head.dataset.cid}`);
        det.classList.toggle("hidden");
      };
    });

    catList.querySelectorAll("[data-jump-cat]").forEach((btn) => {
      btn.onclick = async () => {
        await loadMonthFilterOptions();
        $("filter-month").value = state.statsMode === "month" ? state.statsPeriod : "";
        $("filter-category").value = btn.dataset.jumpCat;
        $("filter-user").value = "";
        $("filter-keyword").value = "";
        await switchTab("tab-list");
      };
    });
  }

  $("stats-top-expenses").innerHTML = data.top_expenses.length
    ? data.top_expenses
        .map(
          (e) => `
          <div class="rule-row">
            <div>
              <strong>${escapeHtml(e.category_icon)} ${escapeHtml(e.note || e.merchant || e.category_name)}</strong>
              <div class="hint-text">${e.occurred_at.slice(0, 10)} · ${escapeHtml(e.user_name)}</div>
            </div>
            <strong>¥${e.amount_yuan.toFixed(2)}</strong>
          </div>`
        )
        .join("")
    : `<p class="hint-text">暂无数据</p>`;
}

/* ================= Tab 4: 设置页 ================= */

$("switch-user-btn").onclick = () => showPairScreen();

$("export-csv-btn").onclick = () => {
  window.location.href = `/api/v1/export/csv?token=${encodeURIComponent(state.token)}`;
};

async function loadSettingsPage() {
  await refreshMeta();
  const rulesData = await api("/api/v1/merchant-rules");

  $("rules-list").innerHTML = (rulesData.rules || [])
    .map(
      (r) => `
      <div class="rule-row">
        <div>
          <strong>${escapeHtml(r.pattern)}</strong>
          <span> → ${escapeHtml(r.category_icon)} ${escapeHtml(r.category_name)}</span>
          ${r.default_note ? `<span class="hint-text">(${escapeHtml(r.default_note)})</span>` : ""}
          ${r.max_amount_cents ? `<span class="mini-tag">≤¥${r.max_amount_cents / 100}</span>` : ""}
        </div>
        <button type="button" class="btn-mini danger" data-del-rule="${r.id}">删</button>
      </div>`
    )
    .join("");

  $("rules-list").querySelectorAll("[data-del-rule]").forEach((btn) => {
    btn.onclick = async () => {
      await api(`/api/v1/merchant-rules/${btn.dataset.delRule}`, { method: "DELETE" });
      await loadSettingsPage();
    };
  });

  $("settings-cat-list").innerHTML = state.categories
    .map(
      (c) => `
      <div class="set-cat-row">
        <div>
          <strong>${escapeHtml(c.icon)} ${escapeHtml(c.name)}</strong>
          <div class="hint-text">快捷词：${escapeHtml((c.quick_tags || []).join(" / ") || "无")}</div>
        </div>
        <button type="button" class="btn-mini" data-edit-cat="${c.id}">编辑</button>
      </div>`
    )
    .join("");

  $("settings-cat-list").querySelectorAll("[data-edit-cat]").forEach((btn) => {
    btn.onclick = () => {
      const cat = state.categories.find((x) => x.id === Number(btn.dataset.editCat));
      if (cat) openCategoryModal(cat);
    };
  });
}

$("add-rule-open-btn").onclick = () => {
  const catOpts = state.categories
    .filter((c) => c.is_active)
    .map((c) => `<option value="${c.id}">${escapeHtml(c.icon)} ${escapeHtml(c.name)}</option>`)
    .join("");
  openModal(`
    <h3>新增商户/收款人自动归类</h3>
    <div class="field-group">
      <label>商户或收款人关键词（如：(*强)、李老师、特来电）</label>
      <input id="rule-pat" type="text" placeholder="输入包含的文字" />
    </div>
    <div class="field-group">
      <label>自动归入分类</label>
      <select id="rule-cat">${catOpts}</select>
    </div>
    <div class="field-group">
      <label>默认补充备注（选填，如：买菜、托育）</label>
      <input id="rule-note" type="text" />
    </div>
    <div class="btn-row">
      <button type="button" id="rule-save-btn" class="btn-primary" style="flex:1;">保存规则</button>
      <button type="button" id="rule-cancel-btn" class="btn-outline">取消</button>
    </div>
  `);
  $("rule-cancel-btn").onclick = closeModal;
  $("rule-save-btn").onclick = async () => {
    const pattern = $("rule-pat").value.trim();
    if (!pattern) return showToast("请填写关键词");
    await api("/api/v1/merchant-rules", {
      method: "POST",
      json: {
        pattern,
        category_id: Number($("rule-cat").value),
        default_note: $("rule-note").value.trim(),
      },
    });
    closeModal();
    showToast("规则已添加");
    await loadSettingsPage();
  };
};

$("add-cat-open-btn").onclick = () => openCategoryModal(null);

function openCategoryModal(cat) {
  openModal(`
    <h3>${cat ? "编辑分类" : "新增分类"}</h3>
    <div class="field-group">
      <label>图标 (Emoji)</label>
      <input id="cat-icon" type="text" value="${escapeHtml(cat?.icon || "🐱")}" />
    </div>
    <div class="field-group">
      <label>分类名称</label>
      <input id="cat-name" type="text" value="${escapeHtml(cat?.name || "")}" placeholder="如：宠物" />
    </div>
    <div class="field-group">
      <label>手填快捷词（逗号分隔）</label>
      <input id="cat-tags" type="text" value="${escapeHtml((cat?.quick_tags || []).join(","))}" placeholder="如：猫粮,猫砂,看病" />
    </div>
    <div class="field-group">
      <label>AI 判定说明（告诉 AI 什么账单归入此类）</label>
      <textarea id="cat-hint" rows="3">${escapeHtml(cat?.ai_hint || "")}</textarea>
    </div>
    <div class="btn-row">
      <button type="button" id="cat-save-btn" class="btn-primary" style="flex:1;">保存</button>
      <button type="button" id="cat-cancel-btn" class="btn-outline">取消</button>
    </div>
  `);
  $("cat-cancel-btn").onclick = closeModal;
  $("cat-save-btn").onclick = async () => {
    const payload = {
      icon: $("cat-icon").value.trim() || "📌",
      name: $("cat-name").value.trim(),
      quick_tags: $("cat-tags")
        .value.split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean),
      ai_hint: $("cat-hint").value.trim(),
    };
    if (!payload.name) return showToast("分类名不能为空");
    if (cat) {
      await api(`/api/v1/categories/${cat.id}`, { method: "PATCH", json: payload });
    } else {
      await api("/api/v1/categories", { method: "POST", json: payload });
    }
    closeModal();
    showToast("分类已更新");
    await loadSettingsPage();
  };
}

$("reclassify-btn").onclick = async () => {
  const btn = $("reclassify-btn");
  btn.disabled = true;
  btn.textContent = "AI 正在按备注整理历史账单…";
  try {
    const res = await api("/api/v1/categories/reclassify", { method: "POST", json: {} });
    showToast(`整理完成：扫描 ${res.scanned_count} 笔，更新了 ${res.changed_count} 笔分类`);
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "✨ 按最新分类规则 AI 重新整理历史账单";
  }
};

/* 启动 */
bootApp();
