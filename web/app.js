import { prepareImageFile } from "./compress.js";
import { UI_ICONS, getCategoryVisual } from "./icons.js";

const TOKEN_KEY = "jz_auth_token";
const LAST_CAT_KEY = "jz_last_cat_id";

const state = {
  token: localStorage.getItem(TOKEN_KEY) || "",
  actor: null,
  users: [],
  categories: [],
  ai: null, // 谁来识别截图和一句话：见 /meta 的 ai.recognizer
  selectedCatId: Number(localStorage.getItem(LAST_CAT_KEY)) || null,
  calcExpr: "",
  reviewOpen: false,
  rulesExpanded: false,
  statsMode: "month", // "month" | "year"
  statsPeriod: "",
  availableMonths: [],
  pollTimer: null,
  watchedJobs: new Set(), // 本机刚提交、等待播报识别结果的收件箱任务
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

function formatDayLabel(dayStr) {
  const curYear = todayStr().slice(0, 4);
  const [y, m, d] = dayStr.split("-");
  const datePart = y === curYear ? `${Number(m)}月${Number(d)}日` : `${y}年${Number(m)}月${Number(d)}日`;
  return datePart;
}

function formatAmountHtml(yuan, prefix = "", decClass = "amt-dec") {
  const fixed = Number(yuan || 0).toLocaleString("zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  const [intPart, decPart] = fixed.split(".");
  return `${prefix}¥${intPart}<span class="${decClass}">.${decPart}</span>`;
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

/** 给按钮事件统一兜底：任何接口失败都要让人看到原因，而不是点了没反应。 */
function guarded(fn) {
  return async (...args) => {
    try {
      return await fn(...args);
    } catch (err) {
      showToast(err.message || "操作失败，请重试");
    }
  };
}

function newRequestId(prefix) {
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

class AuthError extends Error {}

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
  let resp;
  try {
    resp = await fetch(path, { ...options, headers });
  } catch {
    throw new Error("网络不通，请稍后重试");
  }
  if (resp.status === 401) {
    state.token = "";
    localStorage.removeItem(TOKEN_KEY);
    showPairScreen();
    throw new AuthError("请先输入家庭配对码");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `请求失败 (${resp.status})`);
  }
  return data;
}

/* ================= 首次配对登录 ================= */

async function showPairScreen() {
  // 从设置页主动“切换身份”时仍持有凭证，允许反悔返回
  const cancelBtn = $("pair-cancel-btn");
  cancelBtn.classList.toggle("hidden", !state.token);
  cancelBtn.onclick = () => {
    $("pair-screen").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
  };
  $("app-shell").classList.add("hidden");
  $("pair-screen").classList.remove("hidden");
  const res = await fetch("/api/v1/auth/members").then((r) => r.json()).catch(() => ({ members: [] }));
  const members = res.members || [];
  let chosen = state.actor?.user_name || members[0]?.name || "";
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

  const submitPair = async () => {
    $("pair-error").textContent = "";
    const code = $("pair-code-input")
      .value.trim()
      .replace(/[０-９]/g, (ch) => String.fromCharCode(ch.charCodeAt(0) - 0xfee0));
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

  $("pair-submit-btn").onclick = submitPair;
  $("pair-code-input").onkeydown = (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submitPair();
    }
  };
}

/* ================= 主界面初始化 ================= */

async function refreshMeta() {
  const meta = await api("/api/v1/meta");
  state.actor = meta.actor;
  state.users = meta.users;
  state.categories = meta.categories;
  state.ai = meta.ai;
  applyAiMode();

  const activeCats = state.categories.filter((c) => c.is_active);
  if (!activeCats.some((c) => c.id === state.selectedCatId)) {
    const defCat = activeCats.find((c) => c.name === "日常吃喝") || activeCats[0];
    state.selectedCatId = defCat ? defCat.id : null;
  }

  updateBadgeCount(meta.counts.review_queue_count + meta.counts.waiting_inbox_count);
  const uname = state.actor.user_name || "-";
  $("current-actor-name").textContent = uname;
  if ($("current-actor-avatar")) {
    $("current-actor-avatar").textContent = uname.slice(0, 1).toUpperCase();
  }
  if ($("record-actor-chip")) {
    $("record-actor-chip").textContent = uname;
  }
  return meta;
}

/** AI 是可选的：没有任何一方能识别时收起相关入口，只留手动记账，免得点了才发现用不了。 */
function applyAiMode() {
  $("inbox-drop-bar").classList.toggle("hidden", state.ai.recognizer === "none");
  $("reclassify-wrap").classList.toggle("hidden", state.ai.recognizer !== "model");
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
  if (!state.token) return showPairScreen();
  try {
    await refreshMeta();
  } catch (err) {
    // 地铁里断网不等于退出登录：保留凭证，等网络恢复后重试
    if (!(err instanceof AuthError)) {
      showToast(err.message, "重试", bootApp, 24 * 3600 * 1000);
    }
    return;
  }
  $("pair-screen").classList.add("hidden");
  $("app-shell").classList.remove("hidden");
  resetManualDate();
  renderRecordCategories();
  populateFilterSelects();
}

/* 记账日期：WebApp 常驻后台几天不重载，日期必须在回到前台时跟着翻到今天，否则会悄悄记到旧日期 */
let manualDateSetOn = "";
function resetManualDate() {
  manualDateSetOn = todayStr();
  $("manual-date-input").value = manualDateSetOn;
  $("manual-date-input").max = manualDateSetOn;
  markBackdated();
}

function markBackdated() {
  const val = $("manual-date-input").value;
  const isBack = Boolean(val) && val !== todayStr();
  $("date-capsule-wrap")?.classList.toggle("backdated", isBack);
  if ($("date-display-text")) {
    $("date-display-text").textContent = isBack ? `补记 ${val.slice(5)}` : "今天";
  }
}

$("manual-date-input").addEventListener("change", markBackdated);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && manualDateSetOn && manualDateSetOn !== todayStr()) {
    resetManualDate();
  }
});

/* ================= Tab 切换 ================= */

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", guarded(() => switchTab(btn.dataset.tab)));
});

async function switchTab(tabId) {
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
  document.querySelectorAll(".tab-page").forEach((p) => p.classList.toggle("active", p.id === tabId));

  if (tabId === "tab-record") {
    renderRecordCategories();
  } else if (tabId === "tab-list") {
    await refreshListTab();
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
    const selVis = getCategoryVisual(sel.name, sel.icon);
    $("selected-cat-badge").innerHTML = `
      <span class="mini-cat-dot">${selVis.html}</span>
      <span>${escapeHtml(sel.name)}</span>
    `;
  }

  $("record-cat-grid").innerHTML = activeCats
    .map((c) => {
      const vis = getCategoryVisual(c.name, c.icon);
      return `
      <button type="button" class="cat-cell ${c.id === state.selectedCatId ? "selected" : ""}" data-id="${c.id}">
        <span class="cat-squircle">${vis.html}</span>
        <span class="cat-cell-name">${escapeHtml(c.name)}</span>
      </button>`;
    })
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
  const bar = $("quick-tags-bar");
  const list = tags || [];
  bar.classList.toggle("hidden", list.length === 0);
  bar.innerHTML = list
    .map(
      (t) =>
        `<button type="button" class="tag-chip ${curNote === t ? "active" : ""}" data-tag="${escapeHtml(t)}">${escapeHtml(t)}</button>`
    )
    .join("");

  bar.querySelectorAll(".tag-chip").forEach((chip) => {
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
  const amtEl = $("calc-amount-text");
  const clearBtn = $("amount-clear-btn");
  const submitBtn = $("key-submit-btn");

  if (!expr) {
    $("calc-expr-hint").textContent = "";
    amtEl.textContent = "0";
    amtEl.classList.add("is-zero");
    clearBtn?.classList.add("hidden");
  } else if (hasOp) {
    $("calc-expr-hint").textContent = expr.replace(/-/g, " − ").replace(/\+/g, " + ") + " =";
    amtEl.textContent = val.toFixed(2).replace(/\.00$/, "");
    amtEl.classList.remove("is-zero");
    clearBtn?.classList.remove("hidden");
  } else {
    $("calc-expr-hint").textContent = "";
    amtEl.textContent = expr;
    amtEl.classList.remove("is-zero");
    clearBtn?.classList.remove("hidden");
  }

  submitBtn?.classList.toggle("is-ready", val > 0);
}

$("amount-clear-btn")?.addEventListener("click", () => {
  state.calcExpr = "";
  updateCalcDisplay();
});

$("quick-text-input")?.addEventListener("input", () => {
  $("quick-text-form")?.classList.toggle("has-text", Boolean($("quick-text-input").value.trim()));
});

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
// 提交失败后原样重试必须沿用同一个 request_id：上一次可能其实已入账，只是回包丢了
let lastFailedSubmit = null; // { fingerprint, requestId }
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
  const fingerprint = JSON.stringify([amt, cat.id, note, dateVal]);
  const requestId = lastFailedSubmit?.fingerprint === fingerprint ? lastFailedSubmit.requestId : newRequestId("web");

  submittingManual = true;
  $("key-submit-btn").disabled = true;
  try {
    const res = await api("/api/v1/expenses", {
      method: "POST",
      json: {
        request_id: requestId,
        amount_yuan: amt,
        category_id: cat.id,
        note,
        occurred_at: dateVal === todayStr() ? undefined : `${dateVal} 12:00:00`,
      },
    });
    lastFailedSubmit = null;
    state.calcExpr = "";
    $("manual-note-input").value = "";
    updateCalcDisplay();
    renderQuickTags(cat.quick_tags);
    const undo = guarded(async () => {
      await api(`/api/v1/expenses/${res.expense.id}`, { method: "DELETE" });
      showToast("已撤销刚才那笔记录");
    });
    const dayHint = dateVal === todayStr() ? "" : `（${dateVal.slice(5)}）`;
    const saved = `已记${dayHint} · ${cat.name} ¥${res.expense.amount_yuan.toFixed(2)}`;
    const dup = res.expense.possible_duplicates?.[0];
    if (dup) {
      const what = dup.note || dup.merchant || dup.category_name;
      showToast(`${saved}\n当天已有一笔同额「${what}」，重复可撤销`, "撤销", undo, 8000);
    } else {
      showToast(saved, "撤销", undo);
    }
  } catch (err) {
    lastFailedSubmit = { fingerprint, requestId };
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
    const fd = new FormData();
    // 逐张处理：十几张原图同时解码会撑爆 iPhone Safari 的内存
    for (const raw of rawFiles) {
      for (const f of await prepareImageFile(raw)) fd.append("files", f, f.name);
    }
    const extraNote = $("quick-text-input").value.trim();
    if (extraNote) fd.append("text", extraNote);
    const res = await api("/api/v1/inbox", { method: "POST", body: fd });
    if (extraNote) $("quick-text-input").value = "";
    const skipped = res.job_id && res.skipped_files?.length ? `（跳过 ${res.skipped_files.length} 张传过的）` : "";
    showToast((res.message || "已放入收件箱，后台识别中") + skipped);
    watchInboxJob(res.job_id);
  } catch (err) {
    showToast(err.message);
  }
});

/* 收件箱：一句话快记 */
let lastFailedText = null; // { text, requestId }
$("quick-text-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const txt = $("quick-text-input").value.trim();
  if (!txt) return;
  $("quick-text-input").value = "";
  $("quick-text-form")?.classList.remove("has-text");
  const requestId = lastFailedText?.text === txt ? lastFailedText.requestId : newRequestId("txt");
  try {
    const res = await api("/api/v1/inbox", { method: "POST", json: { text: txt, request_id: requestId } });
    lastFailedText = null;
    showToast(res.message || "已收进收件箱，后台识别归类中");
    watchInboxJob(res.job_id);
  } catch (err) {
    lastFailedText = { text, requestId };
    $("quick-text-input").value = txt;
    showToast(err.message);
  }
});

function watchInboxJob(jobId) {
  if (!jobId) return;
  state.watchedJobs.add(jobId);
  clearTimeout(state.pollTimer);
  let checks = 0;
  const tick = async () => {
    checks += 1;
    try {
      const { jobs } = await api("/api/v1/inbox/recent");
      announceFinishedJobs(jobs);
      await refreshMeta();
      if (document.querySelector("#tab-list.active")) await refreshListTab();
    } catch {
      /* ignore transient poll error */
    }
    // 多张截图逐张识别可能要一两分钟，先密后疏地查
    if (state.watchedJobs.size && checks < 40) {
      state.pollTimer = setTimeout(tick, checks < 10 ? 2200 : 6000);
    }
  };
  state.pollTimer = setTimeout(tick, 2000);
}

/** 后台静默去重/过滤都要有交代，尤其“一笔都没识别到”不能让人以为记上了。 */
function announceFinishedJobs(jobs) {
  for (const job of jobs || []) {
    if (!state.watchedJobs.has(job.id) || ["pending", "processing"].includes(job.status)) continue;
    state.watchedJobs.delete(job.id);
    const s = job.summary;
    if (job.status !== "done") {
      showToast(`识别暂时没成功，素材已保存${job.status === "waiting_retry" ? "，稍后自动重试" : ""}`, "", null, 5000);
      continue;
    }
    const skipped = [];
    if (s.skipped_overlap) skipped.push(`重复 ${s.skipped_overlap}`);
    if (s.skipped_non_expense) skipped.push(`非消费 ${s.skipped_non_expense}`);
    const parts = [];
    if (s.inserted_count) parts.push(`识别入账 ${s.inserted_count} 笔`);
    if (s.flagged_review) parts.push(`${s.flagged_review} 笔待核对`);
    if (s.refunds_matched) parts.push(`${s.refunds_matched} 笔疑似已退款`);
    if (skipped.length) parts.push(`跳过${skipped.join("、")}`);
    showToast(
      parts.length ? parts.join("，") : "未识别到有效账单，可换张清晰的图或手动记一笔",
      s.inserted_count || s.refunds_matched ? "查看" : "",
      () => switchTab("tab-list"),
      6000
    );
  }
}

async function refreshListTab() {
  await Promise.all([loadInboxStatus(), loadReviewQueue(), loadExpensesList()]);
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
    state.categories.map((c) => `<option value="${c.id}">${escapeHtml(c.name)}</option>`).join("");
}

async function loadMonthFilterOptions() {
  const stats = await api("/api/v1/stats/monthly");
  state.availableMonths = stats.available_months || [];
  const sel = $("filter-month");
  const cur = sel.value;
  const years = Array.from(new Set(state.availableMonths.map((m) => m.slice(0, 4))));
  sel.innerHTML =
    `<option value="">全部时间</option>` +
    years.map((y) => `<option value="${y}">${y} 全年</option>`).join("") +
    state.availableMonths.map((m) => `<option value="${m}">${m}</option>`).join("");
  if (cur) sel.value = cur;
}

["filter-month", "filter-user", "filter-category"].forEach((id) => {
  $(id).addEventListener("change", guarded(() => loadExpensesList()));
});

let kwTimer = null;
$("filter-keyword").addEventListener("input", () => {
  clearTimeout(kwTimer);
  kwTimer = setTimeout(guarded(() => loadExpensesList()), 250);
});

async function loadInboxStatus() {
  const data = await api("/api/v1/inbox/recent");
  const byModel = state.ai.recognizer === "model";
  const unfinished = (data.jobs || []).filter((j) => !["done", "discarded"].includes(j.status));
  // 没配模型时服务端不会自己识别，所有未完成的素材都在等助理，不存在“正在识别”或“重试”
  const running = byModel ? unfinished.filter((j) => ["pending", "processing"].includes(j.status)) : [];
  const stuck = unfinished.filter((j) => !running.includes(j));
  const card = $("inbox-status-card");
  if (!stuck.length && !running.length) {
    card.classList.add("hidden");
    return;
  }
  const lines = [];
  if (running.length) lines.push(`${running.length} 条收件箱素材正在后台识别…`);
  if (stuck.length) {
    const waiting = {
      model: `${stuck.length} 条素材识别暂未成功，原图已安全保存`,
      assistant: `${stuck.length} 条素材等待 ${escapeHtml(state.ai.assistant.name)} 识别（最早 ${stuck.at(-1).created_at.slice(5, 16)}）`,
      none: `${stuck.length} 条素材待处理：尚未接入 AI 模型或助理`,
    };
    lines.push(waiting[state.ai.recognizer]);
  }
  const errSample = (byModel && stuck.find((j) => j.error_msg)?.error_msg) || "";
  card.classList.remove("hidden");
  card.innerHTML = `
    <div>
      ${lines.map((l) => `<div>${l}</div>`).join("")}
      ${errSample ? `<div class="banner-sub">原因：${escapeHtml(errSample)}</div>` : ""}
    </div>
    ${
      stuck.length
        ? `<div class="btn-row">
             ${byModel ? `<button type="button" id="retry-inbox-now-btn" class="btn-mini primary">重试</button>` : ""}
             <button type="button" id="discard-inbox-btn" class="btn-mini danger">放弃</button>
           </div>`
        : ""
    }
  `;
  if (!stuck.length) return;
  const retryBtn = $("retry-inbox-now-btn");
  if (retryBtn)
    retryBtn.onclick = guarded(async () => {
      retryBtn.disabled = true;
      retryBtn.textContent = "重试中…";
      try {
        for (const j of stuck) await api(`/api/v1/inbox/${j.id}/retry`, { method: "POST" });
      } finally {
        await refreshMeta();
        await refreshListTab();
      }
    });
  $("discard-inbox-btn").onclick = guarded(async () => {
    if (!window.confirm(`放弃这 ${stuck.length} 条还没识别的素材？已经入账的部分不受影响。`)) return;
    for (const j of stuck) await api(`/api/v1/inbox/${j.id}/discard`, { method: "POST" });
    await refreshMeta();
    await refreshListTab();
  });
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
  $("review-banner-title").textContent = `有 ${data.count} 笔账单待顺手核对`;
  list.classList.toggle("hidden", !state.reviewOpen);
  $("review-chevron").textContent = state.reviewOpen ? "收起 ▴" : "展开 ▾";

  list.innerHTML = data.items
    .map((it) => {
      const isHeld = it.status === "pending_confirm";
      const isDup = it.review_kind === "duplicate" && it.duplicate_target;
      const isRefund = it.review_kind === "refund";
      const target = it.duplicate_target;
      const vis = getCategoryVisual(it.category_name, it.category_icon);
      const pill = isHeld
        ? `<span class="status-pill pill-held">暂未计入总额</span>`
        : `<span class="status-pill pill-counted">已按 ${escapeHtml(it.category_name)} 计入</span>`;
      const title = it.note || it.merchant || it.category_name;

      return `
        <div class="review-item-card ${isHeld ? "is-held" : ""}" data-id="${it.id}">
          <div class="review-top">
            <div class="review-head-left">
              <div class="exp-badge" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
              <div>
                ${pill}
                <div class="review-title">${escapeHtml(title)}</div>
                <div class="review-meta">${escapeHtml(it.occurred_at.slice(0, 16))} · ${escapeHtml(it.user_name)}</div>
              </div>
            </div>
            <span class="review-amt">${formatAmountHtml(it.amount_yuan)}</span>
          </div>
          <div class="review-reason">${escapeHtml(it.review_reason || "请顺手核对分类或用途")}</div>
          ${
            isDup
              ? `<div class="dup-target">对照已有记录：${escapeHtml(
                  [target.note, target.merchant].filter(Boolean).join(" · ") || target.category_name
                )}（${escapeHtml(target.occurred_at.slice(0, 16))} · ${escapeHtml(target.user_name)}${
                  target.status === "deleted" ? " · 已删除" : ""
                }）</div>`
              : ""
          }
          <div class="review-actions">
            ${
              isRefund
                ? `<button type="button" class="btn-mini primary" data-act="discard" data-id="${it.id}">确认已退·移除</button>
                   <button type="button" class="btn-mini" data-act="confirm" data-id="${it.id}">未退款·保留</button>`
                : isDup
                ? `<button type="button" class="btn-mini primary" data-act="merge" data-id="${it.id}">确认重复·合并</button>
                   <button type="button" class="btn-mini" data-act="confirm" data-id="${it.id}">非重复·留两笔</button>`
                : `<button type="button" class="btn-mini primary" data-act="confirm" data-id="${it.id}">${isHeld ? "计入支出" : "确认无误"}</button>
                   <button type="button" class="btn-mini" data-act="edit" data-id="${it.id}">修改分类</button>
                   <button type="button" class="btn-mini danger" data-act="discard" data-id="${it.id}">忽略删除</button>`
            }
            ${it.image_url ? `<button type="button" class="btn-mini" data-act="img" data-url="${escapeHtml(it.image_url)}">原图</button>` : ""}
          </div>
        </div>
      `;
    })
    .join("");

  list.querySelectorAll("[data-act]").forEach((btn) => {
    btn.onclick = guarded(async () => {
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
      try {
        await api(`/api/v1/expenses/${id}/resolve`, {
          method: "POST",
          json: { action: actionMap[act] },
        });
        showToast("已核对处理");
      } finally {
        // 即使失败（如另一半刚处理过同一条）也刷新，别让人对着过期的卡片反复点
        await refreshMeta();
        await Promise.all([loadReviewQueue(), loadExpensesList()]);
      }
    });
  });
}

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
const SOURCE_LABELS = { ai_image: "识图", ai_text: "快记", assistant: "助理" };

const LIST_PAGE_SIZE = 200;
let listedExpenses = [];

async function loadExpensesList(append = false) {
  if (!$("filter-month").options.length) {
    await loadMonthFilterOptions();
  }
  const params = new URLSearchParams({
    limit: String(LIST_PAGE_SIZE),
    offset: String(append ? listedExpenses.length : 0),
  });
  if ($("filter-month").value) params.set("month", $("filter-month").value);
  if ($("filter-user").value) params.set("user_id", $("filter-user").value);
  if ($("filter-category").value) params.set("category_id", $("filter-category").value);
  if ($("filter-keyword").value.trim()) params.set("keyword", $("filter-keyword").value.trim());

  const data = await api(`/api/v1/expenses?${params.toString()}`);
  $("filter-summary-pill").textContent = `${data.total_count} 笔 · ¥${data.active_sum_yuan.toLocaleString("zh-CN", { maximumFractionDigits: 0 })}`;

  listedExpenses = append ? listedExpenses.concat(data.expenses) : data.expenses;
  const hasMore = listedExpenses.length < data.total_count;

  const listEl = $("expenses-timeline");
  if (!listedExpenses.length) {
    listEl.innerHTML = `
      <div class="empty-state">
        ${UI_ICONS.emptyLedger}
        <p>暂无符合筛选条件的支出记录</p>
      </div>`;
    return;
  }

  // Group by YYYY-MM-DD
  const groups = new Map();
  for (const e of listedExpenses) {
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
          <span>${formatDayLabel(day)} · ${wk}</span>
          <span>¥${daySum.toFixed(2)}</span>
        </div>
        <div class="day-card">
          ${items
            .map((it) => {
              const vis = getCategoryVisual(it.category_name, it.category_icon);
              const title = it.note
                ? `${it.category_name} · ${it.note}`
                : it.merchant
                ? `${it.category_name} · ${it.merchant}`
                : it.category_name;
              const srcTag = SOURCE_LABELS[it.source]
                ? `<span class="mini-tag">${SOURCE_LABELS[it.source]}</span>`
                : "";
              const qMark = it.needs_review
                ? `<span class="mini-tag tag-warn">待核对</span>`
                : "";
              return `
                <div class="exp-row" data-exp-id="${it.id}">
                  <div class="exp-badge" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
                  <div class="exp-main">
                    <div class="exp-title-line">
                      <span class="exp-title">${escapeHtml(title)}</span>
                    </div>
                    <div class="exp-sub">
                      <span>${it.occurred_at.slice(11, 16)}</span>
                      <span>·</span>
                      <span>${escapeHtml(it.user_name)}</span>
                      ${it.merchant && it.note ? `<span>· ${escapeHtml(it.merchant)}</span>` : ""}
                      ${srcTag}
                      ${qMark}
                    </div>
                  </div>
                  <div class="exp-amt">${formatAmountHtml(it.amount_yuan, "−")}</div>
                </div>
              `;
            })
            .join("")}
        </div>
      </div>
    `;
  }
  if (hasMore) {
    html += `<button type="button" id="list-more-btn" class="btn-outline full-width">
      加载更多（已显示 ${listedExpenses.length} / ${data.total_count} 笔）</button>`;
  }
  listEl.innerHTML = html;
  if (hasMore) $("list-more-btn").onclick = guarded(() => loadExpensesList(true));

  const byId = new Map(listedExpenses.map((x) => [x.id, x]));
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
    <button type="button" class="btn-outline full-width" id="close-img-modal">关闭预览</button>
  `);
  $("close-img-modal").onclick = closeModal;
}

function openEditExpenseModal(exp, isResolving = false) {
  const catOpts = state.categories
    .filter((c) => c.is_active || c.id === exp.category_id)
    .map(
      (c) =>
        `<option value="${c.id}" ${c.id === exp.category_id ? "selected" : ""}>${escapeHtml(c.name)}</option>`
    )
    .join("");
  // 只有核对“陌生商户/收款人”时才默认勾选记住；平时改个金额不应顺带教会一条规则
  const suggestRemember = isResolving && ["category", "transfer"].includes(exp.review_kind);
  const userOpts = state.users
    .map((u) => `<option value="${u.id}" ${u.id === exp.user_id ? "selected" : ""}>${escapeHtml(u.name)}</option>`)
    .join("");

  openModal(`
    <h3>${isResolving ? "核对并入账" : "账单详情"}</h3>
    ${exp.image_url ? `<img src="${escapeHtml(exp.image_url)}" class="receipt-preview-img" alt="凭证原图" />` : ""}
    <div class="field-group">
      <label>支出金额 (元)</label>
      <input id="edit-amt" type="number" step="0.01" value="${exp.amount_yuan}" />
    </div>
    <div class="field-group">
      <label>所属分类</label>
      <select id="edit-cat">${catOpts}</select>
    </div>
    <div class="field-group">
      <label>物品或用途备注</label>
      <input id="edit-note" type="text" value="${escapeHtml(exp.note)}" placeholder="如：插排、停车费、托育餐费" />
    </div>
    <div class="field-group">
      <label>商户或收款方</label>
      <input id="edit-merchant" type="text" value="${escapeHtml(exp.merchant)}" placeholder="选填" />
    </div>
    <div class="field-group">
      <label>消费时间</label>
      <input id="edit-date" type="datetime-local" value="${escapeHtml(exp.occurred_at.slice(0, 16).replace(" ", "T"))}" />
    </div>
    <div class="field-group">
      <label>记账成员</label>
      <select id="edit-user">${userOpts}</select>
    </div>
    ${
      exp.merchant
        ? `<label class="check-line">
             <input id="edit-save-rule" type="checkbox" ${suggestRemember ? "checked" : ""} />
             <span>记住「${escapeHtml(exp.merchant)}」，今后自动归入所选分类</span>
           </label>`
        : ""
    }
    <div class="btn-row">
      <button type="button" id="edit-save-btn" class="btn-primary" style="flex:1;">保存修改</button>
      <button type="button" id="edit-del-btn" class="btn-outline" style="color:var(--danger);">删除</button>
      <button type="button" id="edit-cancel-btn" class="btn-outline">取消</button>
    </div>
  `);

  $("edit-cancel-btn").onclick = closeModal;

  $("edit-save-btn").onclick = guarded(async () => {
    const dateInput = $("edit-date").value;
    const wantRule = Boolean($("edit-save-rule")?.checked);
    const payload = {
      amount_yuan: parseFloat($("edit-amt").value),
      category_id: Number($("edit-cat").value),
      note: $("edit-note").value.trim(),
      merchant: $("edit-merchant").value.trim(),
      // 控件只精确到分钟，没改动时保留原来的秒
      occurred_at:
        dateInput === exp.occurred_at.slice(0, 16).replace(" ", "T") ? exp.occurred_at : dateInput,
      user_id: Number($("edit-user").value),
      needs_review: false,
      status: "active",
      save_merchant_rule: wantRule,
    };
    const res = isResolving
      ? await api(`/api/v1/expenses/${exp.id}/resolve`, { method: "POST", json: { action: "update", ...payload } })
      : await api(`/api/v1/expenses/${exp.id}`, { method: "PATCH", json: payload });
    closeModal();
    showToast(
      wantRule && !res.saved_merchant_rule_id
        ? "已保存（综合电商平台品类不固定，未写入固定规则）"
        : "已保存修改"
    );
    await refreshMeta();
    await Promise.all([loadReviewQueue(), loadExpensesList()]);
  });

  $("edit-del-btn").onclick = guarded(async () => {
    await api(`/api/v1/expenses/${exp.id}`, { method: "DELETE" });
    closeModal();
    showToast(
      "已删除该笔账单",
      "撤销",
      guarded(async () => {
        await api(`/api/v1/expenses/${exp.id}/restore`, { method: "POST" });
        await Promise.all([loadReviewQueue(), loadExpensesList()]);
      }),
      6000
    );
    await refreshMeta();
    await Promise.all([loadReviewQueue(), loadExpensesList()]);
  });
}

/* ================= Tab 3: 统计看板 ================= */

$("mode-month-btn").onclick = () => {
  state.statsMode = "month";
  state.statsPeriod = "";
  $("mode-month-btn").classList.add("active");
  $("mode-year-btn").classList.remove("active");
  guarded(loadStatsPage)();
};

$("mode-year-btn").onclick = () => {
  state.statsMode = "year";
  state.statsPeriod = "";
  $("mode-year-btn").classList.add("active");
  $("mode-month-btn").classList.remove("active");
  guarded(loadStatsPage)();
};

$("stats-period-select").onchange = () => {
  state.statsPeriod = $("stats-period-select").value;
  guarded(loadStatsPage)();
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

  const prevLabel = data.is_partial ? `${data.prev_period} 同期` : data.prev_period;
  let diffText = `${prevLabel} 无记录`;
  let diffClass = "";
  if (data.compare_total_yuan > 0) {
    const isUp = data.diff_yuan >= 0;
    const arrow = isUp ? "↑" : "↓";
    diffClass = isUp ? "up" : "down";
    diffText = `较 ${prevLabel} ${arrow} ¥${Math.abs(data.diff_yuan).toFixed(0)} (${Math.abs(data.diff_pct)}%)`;
  }

  const spectrumHtml = data.by_category.length
    ? `<div class="spectrum-bar">
         ${data.by_category
           .map((c) => {
             const vis = getCategoryVisual(c.category_name, c.icon);
             return `<span class="spectrum-seg" style="width:${Math.max(1.5, c.share_pct)}%;background:${vis.color}" title="${escapeHtml(c.category_name)} ${c.share_pct}%"></span>`;
           })
           .join("")}
       </div>`
    : "";

  $("stats-hero-card").innerHTML = `
    <div class="hero-top-row">
      <span class="hero-label">${escapeHtml(data.period)} 支出总计</span>
      <span class="hero-diff-pill ${diffClass}">${escapeHtml(diffText)}</span>
    </div>
    <div class="hero-total">${formatAmountHtml(data.total_yuan, "", "hero-dec")}</div>
    <div class="hero-subcount">共 ${data.total_count} 笔正式入账支出</div>
    ${spectrumHtml}
    ${
      data.pending_count
        ? `<button type="button" id="hero-pending-btn" class="hero-pending">
             <span>另有 ${data.pending_count} 笔（¥${data.pending_yuan.toFixed(2)}）待确认未计入</span>
             <span>去处理 →</span>
           </button>`
        : ""
    }
    <div class="hero-users">
      ${data.by_user
        .map(
          (u) => `
          <div class="hero-user-chip">
            <span class="hero-user-dot">${escapeHtml((u.user_name || "?").slice(0, 1).toUpperCase())}</span>
            <div class="hero-user-meta">
              <strong>${escapeHtml(u.user_name)} · ¥${u.amount_yuan.toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</strong>
              <small>${u.count} 笔 · 占 ${u.share_pct}%</small>
            </div>
          </div>`
        )
        .join("")}
    </div>
  `;

  if (data.pending_count) {
    $("hero-pending-btn").onclick = guarded(async () => {
      state.reviewOpen = true;
      await switchTab("tab-list");
    });
  }

  const catList = $("stats-category-list");
  if (!data.by_category.length) {
    catList.innerHTML = `<p class="hint-text">本期暂无支出记录</p>`;
  } else {
    catList.innerHTML = data.by_category
      .map((c) => {
        const vis = getCategoryVisual(c.category_name, c.icon);
        return `
        <div class="stat-cat-item" id="stat-item-${c.category_id}">
          <div class="stat-cat-head" data-cid="${c.category_id}">
            <div class="stat-cat-left">
              <div class="stat-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
              <div>
                <div class="stat-cat-title">${escapeHtml(c.category_name)}</div>
                <div class="stat-cat-sub">${c.count} 笔 · ${c.share_pct}%</div>
              </div>
            </div>
            <div class="stat-cat-right">
              <span class="stat-cat-amt">${formatAmountHtml(c.amount_yuan)}</span>
              <span class="stat-chevron">${UI_ICONS.chevronDown}</span>
            </div>
          </div>
          <div class="stat-bar-track">
            <div class="stat-bar-fill" style="width:${Math.max(2, c.share_pct)}%;background:${vis.color}"></div>
          </div>
          <div class="stat-cat-detail hidden" id="cat-detail-${c.category_id}">
            ${c.top_items
              .map(
                (t) => `
                <div class="sub-item-row">
                  <span><span class="sub-item-name">${escapeHtml(t.label)}</span><span class="sub-item-cnt">${t.count}笔</span></span>
                  <span class="sub-item-amt">¥${t.amount_yuan.toFixed(2)}</span>
                </div>`
              )
              .join("")}
            <div style="margin-top:10px;text-align:right;">
              <button type="button" class="btn-mini" data-jump-cat="${c.category_id}">查看该类全部流水 →</button>
            </div>
          </div>
        </div>`;
      })
      .join("");

    catList.querySelectorAll(".stat-cat-head").forEach((head) => {
      head.onclick = () => {
        const cid = head.dataset.cid;
        const det = $(`cat-detail-${cid}`);
        const wrapItem = $(`stat-item-${cid}`);
        det.classList.toggle("hidden");
        wrapItem?.classList.toggle("expanded", !det.classList.contains("hidden"));
      };
    });

    catList.querySelectorAll("[data-jump-cat]").forEach((btn) => {
      btn.onclick = guarded(async () => {
        await loadMonthFilterOptions();
        $("filter-month").value = state.statsPeriod;
        $("filter-category").value = btn.dataset.jumpCat;
        $("filter-user").value = "";
        $("filter-keyword").value = "";
        await switchTab("tab-list");
      });
    });
  }

  $("stats-top-expenses").innerHTML = data.top_expenses.length
    ? data.top_expenses
        .map((e, idx) => {
          const vis = getCategoryVisual(e.category_name, e.category_icon);
          const rankCls = idx < 3 ? `top-${idx + 1}` : "";
          return `
          <div class="top-rank-row">
            <span class="rank-num ${rankCls}">${idx + 1}</span>
            <div class="stat-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
            <div style="flex:1;min-width:0;">
              <div class="exp-title">${escapeHtml(e.note || e.merchant || e.category_name)}</div>
              <div class="hint-text">${e.occurred_at.slice(0, 10)} · ${escapeHtml(e.user_name)} · ${escapeHtml(e.category_name)}</div>
            </div>
            <strong style="font-size:15px;">${formatAmountHtml(e.amount_yuan)}</strong>
          </div>`;
        })
        .join("")
    : `<p class="hint-text">暂无数据</p>`;
}

/* ================= Tab 4: 设置页 ================= */

$("switch-user-btn").onclick = () => showPairScreen();

$("export-csv-btn").onclick = guarded(async () => {
  const resp = await fetch("/api/v1/export/csv", { headers: { Authorization: `Bearer ${state.token}` } });
  if (!resp.ok) throw new Error(`导出失败 (${resp.status})`);
  const file = new File([await resp.blob()], `chaimi_${todayStr()}.csv`, { type: "text/csv" });
  // 主屏幕全屏模式下直接打开文件会没有返回键，iPhone 上优先用系统分享面板存到“文件”
  if (navigator.canShare?.({ files: [file] })) {
    await navigator.share({ files: [file] }).catch((err) => {
      if (err.name !== "AbortError") throw err;
    });
    return;
  }
  const link = document.createElement("a");
  link.href = URL.createObjectURL(file);
  link.download = file.name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
});

function renderAiStatus() {
  const { recognizer, models, problems, assistant } = state.ai;
  const row = (title, value, isOn) =>
    `<div class="rule-row">
       <strong><span class="status-dot ${isOn ? "on" : "off"}"></span>${escapeHtml(title)}</strong>
       <span class="hint-text">${escapeHtml(value)}</span>
     </div>`;
  const summary = {
    model: assistant.enabled ? `截图和一句话由模型自动识别，模型断联时 ${assistant.name} 可接手` : "截图和一句话由服务端模型自动识别",
    assistant: `未配置内置模型，截图和一句话交由 ${assistant.name} 识别`,
    none: "暂未配置 AI，截图与一句话入口已自动隐藏，纯手动记账正常使用",
  };
  $("ai-status-list").innerHTML = [
    `<p class="hint-text mb-8">${escapeHtml(summary[recognizer])}</p>`,
    ...models.map((m) => row(m.role, `${m.model} · ${m.host}`, true)),
    models.length ? "" : row("内置识别模型", "未配置", false),
    row("外部助理接口", assistant.enabled ? `${assistant.name}（已启用）` : "未接入", assistant.enabled),
    ...problems.map((p) => `<p class="form-error">${escapeHtml(p)}</p>`),
  ].join("");
}

async function loadSettingsPage() {
  await refreshMeta();
  renderAiStatus();
  const rulesData = await api("/api/v1/merchant-rules");

  const allRules = rulesData.rules || [];
  const visibleRules = state.rulesExpanded ? allRules : allRules.slice(0, 6);

  $("rules-list").innerHTML =
    visibleRules
      .map((r) => {
        const vis = getCategoryVisual(r.category_name, r.category_icon);
        return `
        <div class="rule-row">
          <div style="min-width:0;">
            <strong>${escapeHtml(r.pattern)}</strong>
            <span style="color:var(--ink-3);margin:0 4px;">→</span>
            <span class="mini-tag" style="background:${vis.bg};color:${vis.color};">${escapeHtml(r.category_name)}</span>
            ${r.default_note ? `<span class="hint-text" style="display:inline;margin-left:4px;">(${escapeHtml(r.default_note)})</span>` : ""}
            ${r.max_amount_cents ? `<span class="mini-tag" style="margin-left:4px;">≤¥${r.max_amount_cents / 100}</span>` : ""}
          </div>
          <button type="button" class="btn-mini danger" data-del-rule="${r.id}">移除</button>
        </div>`;
      })
      .join("") +
    (allRules.length > 6
      ? `<button type="button" id="toggle-rules-more-btn" class="btn-ghost full-width mt-8" style="font-size:13px;">
           ${state.rulesExpanded ? "收起规则列表 ▴" : `展开全部 ${allRules.length} 条记忆规则 ▾`}
         </button>`
      : "");

  const toggleRulesBtn = $("toggle-rules-more-btn");
  if (toggleRulesBtn) {
    toggleRulesBtn.onclick = () => {
      state.rulesExpanded = !state.rulesExpanded;
      loadSettingsPage();
    };
  }

  $("rules-list").querySelectorAll("[data-del-rule]").forEach((btn) => {
    btn.onclick = guarded(async () => {
      await api(`/api/v1/merchant-rules/${btn.dataset.delRule}`, { method: "DELETE" });
      await loadSettingsPage();
    });
  });

  $("settings-cat-list").innerHTML = state.categories
    .map((c) => {
      const vis = getCategoryVisual(c.name, c.icon);
      return `
      <div class="set-cat-row">
        <div class="set-cat-left">
          <div class="stat-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
          <div style="min-width:0;">
            <div>
              <strong>${escapeHtml(c.name)}</strong>
              ${c.is_active ? "" : `<span class="mini-tag" style="margin-left:6px;">已停用</span>`}
            </div>
            <div class="hint-text" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
              ${escapeHtml((c.quick_tags || []).join(" · ") || "暂无快捷标签")}
            </div>
          </div>
        </div>
        <button type="button" class="btn-mini" data-edit-cat="${c.id}">编辑</button>
      </div>`;
    })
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
    .map((c) => `<option value="${c.id}">${escapeHtml(c.name)}</option>`)
    .join("");
  openModal(`
    <h3>新增自动归类记忆</h3>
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
      <input id="rule-note" type="text" placeholder="选填" />
    </div>
    <div class="btn-row">
      <button type="button" id="rule-save-btn" class="btn-primary" style="flex:1;">保存规则</button>
      <button type="button" id="rule-cancel-btn" class="btn-outline">取消</button>
    </div>
  `);
  $("rule-cancel-btn").onclick = closeModal;
  $("rule-save-btn").onclick = guarded(async () => {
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
  });
};

$("add-cat-open-btn").onclick = () => openCategoryModal(null);

function openCategoryModal(cat) {
  openModal(`
    <h3>${cat ? "编辑分类" : "新增分类"}</h3>
    <div class="field-group">
      <label>分类名称</label>
      <input id="cat-name" type="text" value="${escapeHtml(cat?.name || "")}" placeholder="如：宠物" />
    </div>
    <div class="field-group">
      <label>自定义符号 / Emoji（内置分类留默认即可显示矢量图标）</label>
      <input id="cat-icon" type="text" value="${escapeHtml(cat?.icon || "🐱")}" />
    </div>
    <div class="field-group">
      <label>手填快捷标签（用逗号分隔）</label>
      <input id="cat-tags" type="text" value="${escapeHtml((cat?.quick_tags || []).join(", "))}" placeholder="如：猫粮, 猫砂, 看病" />
    </div>
    <div class="field-group">
      <label>AI 归类说明（告诉 AI 哪些消费归入此类）</label>
      <textarea id="cat-hint" rows="3">${escapeHtml(cat?.ai_hint || "")}</textarea>
    </div>
    ${
      cat
        ? `<label class="check-line">
             <input id="cat-active" type="checkbox" ${cat.is_active ? "checked" : ""} />
             <span>启用此分类（停用后不在记账页展示，历史账单保留）</span>
           </label>`
        : ""
    }
    <div class="btn-row">
      <button type="button" id="cat-save-btn" class="btn-primary" style="flex:1;">保存分类</button>
      <button type="button" id="cat-cancel-btn" class="btn-outline">取消</button>
    </div>
  `);
  $("cat-cancel-btn").onclick = closeModal;
  $("cat-save-btn").onclick = guarded(async () => {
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
      payload.is_active = $("cat-active").checked;
      await api(`/api/v1/categories/${cat.id}`, { method: "PATCH", json: payload });
    } else {
      await api("/api/v1/categories", { method: "POST", json: payload });
    }
    closeModal();
    showToast("分类已更新");
    await loadSettingsPage();
    populateFilterSelects();
  });
}

$("reclassify-btn").onclick = guarded(async () => {
  const btn = $("reclassify-btn");
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "AI 正在逐笔检查，约需一两分钟…";
  try {
    const res = await api("/api/v1/categories/reclassify", { method: "POST", json: {} });
    if (!res.changes.length) {
      showToast(`已检查 ${res.scanned_count} 笔，无需调整`);
    } else {
      openReclassifyModal(res);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
});

/** AI 只提建议，勾选确认后才真正改分类，改完还能一键撤销。 */
function openReclassifyModal(res) {
  openModal(`
    <h3>建议调整 ${res.changes.length} 笔（共检查 ${res.scanned_count} 笔）</h3>
    <div class="reclass-list">
      ${res.changes
        .map(
          (c, i) => `
          <label class="reclass-row">
            <input type="checkbox" data-change="${i}" checked />
            <span class="reclass-main">
              <span>${escapeHtml(c.label)} · ¥${c.amount_yuan.toFixed(2)}</span>
              <span class="hint-text">${c.occurred_at.slice(0, 10)} · ${escapeHtml(c.from_category_name)} → <strong>${escapeHtml(c.to_category_name)}</strong></span>
            </span>
          </label>`
        )
        .join("")}
    </div>
    <div class="btn-row">
      <button type="button" id="reclass-apply-btn" class="btn-primary" style="flex:1;">应用勾选的调整</button>
      <button type="button" id="reclass-cancel-btn" class="btn-outline">取消</button>
    </div>
  `);
  $("reclass-cancel-btn").onclick = closeModal;
  $("reclass-apply-btn").onclick = guarded(async () => {
    const picked = Array.from(document.querySelectorAll("[data-change]:checked")).map(
      (el) => res.changes[Number(el.dataset.change)]
    );
    if (!picked.length) return closeModal();
    const submit = (apply) => api("/api/v1/categories/reclassify", { method: "POST", json: { apply } });
    const done = await submit(picked);
    closeModal();
    const undo = guarded(async () => {
      await submit(
        picked.map((c) => ({ id: c.id, from_category_id: c.to_category_id, to_category_id: c.from_category_id }))
      );
      showToast("已恢复原来的分类");
    });
    showToast(`已调整 ${done.changed_count} 笔分类`, "撤销", undo, 10000);
  });
}

/* 启动 */
bootApp();
