import { openInviteLink, renderAccountCards, showStartupTips } from "./account.js";
import { openBill, openImage } from "./bill.js";
import { prepareImageFile } from "./compress.js";
import {
  $,
  AuthError,
  api,
  closeModal,
  escapeHtml,
  guarded,
  lastMeta,
  openModal,
  rememberMeta,
  retireLegacyToken,
  showToast,
  state,
  todayStr,
} from "./core.js";
import { loadHints } from "./hints.js";
import { UI_ICONS, getCategoryVisual } from "./icons.js";
import { ledgerChanged, offerUndo, orderNote, when, yuan } from "./parts.js";
import { openRecord, openRecords } from "./records.js";
import { cancelPicking, isPicking, syncPicks, togglePick } from "./tidy.js";
import { initVoiceRecorder } from "./voice.js";

const LAST_CAT_KEY = "jz_last_cat_id";

// 记账、流水、统计、设置这几页自己用的状态
Object.assign(state, {
  selectedCatId: Number(localStorage.getItem(LAST_CAT_KEY)) || null,
  calcExpr: "",
  reviewOpen: false,
  statsMode: "month", // "month" | "year"
  statsPeriod: "", // 自己挑的月份或年份。没挑过是空的，每次都按今天算，跨了月不会还停在上个月
  topExpExpanded: false,
  filterDay: "", // 从统计趋势图点某一天跳到流水页时精确筛当天
  availableMonths: [],
  pollTimer: null,
  watchedJobs: new Set(), // 本机刚提交、等待播报识别结果的收件箱任务
});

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

function newRequestId(prefix) {
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

/* ================= 主界面初始化 ================= */

let lastMetaSyncAt = 0;
let offlineToast = null; // 打开时没连上的那条“重试”，连上了就收掉

async function refreshMeta() {
  const meta = await api("/api/v1/meta");
  lastMetaSyncAt = Date.now();
  offlineToast?.remove();
  useMeta(meta);
  rememberMeta(meta);
}

/** 按成员、分类、AI 和登录方式把页面上相应的地方画好 */
function useMeta(meta) {
  state.actor = meta.actor;
  state.auth = meta.auth;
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
  const isAdmin = state.actor.role === "admin";
  const pwOn = Boolean(state.auth?.password_login);
  $("current-actor-name").textContent = uname;
  if ($("current-actor-avatar")) {
    $("current-actor-avatar").textContent = ([...uname][0] || "-").toUpperCase();
  }
  if ($("record-actor-chip")) {
    $("record-actor-chip").textContent = uname;
  }
  $("stats-admin-link").classList.toggle("hidden", !isAdmin);
  $("tab-settings-label").textContent = isAdmin ? "设置" : "我的";
  $("settings-page-title").textContent = isAdmin ? "账号与管理" : "我的账号";
  $("settings-page-subtitle").textContent = isAdmin
    ? "个人安全与管理后台快捷入口"
    : pwOn
      ? "通行密钥、密码、登录设备与操作记录"
      : "通行密钥、登录设备与操作记录";
}

/** AI 是可选的：没有任何一方能识别时收起相关入口，只留手动记账，免得点了才发现用不了。 */
function applyAiMode() {
  const noAi = state.ai.recognizer === "none";
  $("inbox-drop-bar").classList.toggle("hidden", noAi);
  if (noAi) toggleQuickTextDrawer(false);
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

const shellOpen = () => !$("app-shell").classList.contains("hidden");

/** 手机上存着上次的成员和分类，就先把页面打开，能马上记账，再去问有没有变；第一次打开和刚登录时要等问到才有得画 */
async function bootApp() {
  if (await openInviteLink()) return;
  const meta = lastMeta();
  if (meta) {
    useMeta(meta);
    openShell();
  }
  await connect();
}

async function connect() {
  try {
    if (shellOpen()) {
      await syncAfterReturn();
    } else {
      await refreshMeta();
      openShell();
      loadRecordPulse();
      showStartupTips();
    }
  } catch (err) {
    // 地铁里断网不等于退出登录：等网络恢复后重试。真的没登录时，登录页已经显示出来了
    if (!(err instanceof AuthError)) offlineToast = showToast(err.message, "重试", connect, 24 * 3600 * 1000);
    return;
  }
  retireLegacyToken();
}

function openShell() {
  $("auth-screen").classList.add("hidden");
  $("app-shell").classList.remove("hidden");
  resetManualDate();
  renderRecordCategories();
  populateFilterSelects();
  // 管理后台里点“去核对”“去看统计”过来的，直接打开那一页
  const tab = new URLSearchParams(location.search).get("tab");
  if (["list", "stats", "settings"].includes(tab)) {
    history.replaceState(null, "", "/");
    guarded(() => switchTab(`tab-${tab}`))();
  }
}

// 弹窗里改了账单、撤销了操作、整理了一批：现在这一页和待核对的数字都要跟着变
document.addEventListener(
  "ledger-changed",
  guarded(async () => {
    await refreshMeta();
    populateFilterSelects();
    await switchTab(document.querySelector(".tab-page.active").id);
  })
);

/*
 * 记账日期：WebApp 常驻后台几天不重载，回到前台时要翻回今天，否则会悄悄记到旧日期。
 * 同一天里隔了半小时以上再打开，也多半是来记新的一笔了，不再停在上次补记的那天。
 */
const BACKDATE_KEEP_MS = 30 * 60000;
let manualDateSetOn = "";
let manualDateUsedAt = 0;

const offsetDayStr = (deltaDays) => todayStr(deltaDays);

const yesterdayStr = () => offsetDayStr(-1);

function resetManualDate() {
  manualDateSetOn = todayStr();
  $("manual-date-input").value = manualDateSetOn;
  markBackdated();
}

/** 从漏记提示过来：日期、分类、备注先填好，只差金额 */
async function recordMissed({ date, category_id: categoryId, note = "" }) {
  resetManualDate();
  $("manual-date-input").value = date;
  markBackdated();
  $("manual-note-input").value = note;
  if (categoryId) state.selectedCatId = categoryId;
  await switchTab("tab-record");
}

function markBackdated() {
  manualDateUsedAt = Date.now();
  const val = $("manual-date-input").value;
  const today = todayStr();
  const yest = offsetDayStr(-1);
  const beforeYest = offsetDayStr(-2);
  const isBack = Boolean(val) && val !== today;
  $("date-capsule-wrap")?.classList.toggle("backdated", isBack);
  if ($("date-display-text")) {
    const shortDate = val && val.slice(0, 4) !== today.slice(0, 4) ? val : val.slice(5);
    $("date-display-text").textContent = !isBack
      ? "今天"
      : val === yest
        ? "补记 昨天"
        : val === beforeYest
          ? "补记 前天"
          : `补记 ${shortDate}`;
  }
  const quickBtn = $("date-quick-btn");
  if (quickBtn) {
    quickBtn.classList.toggle("is-reset", isBack);
    quickBtn.textContent = isBack ? "回今天 ×" : "昨天";
  }
}

function openDatePickerModal() {
  const today = todayStr();
  const selected = $("manual-date-input").value || today;
  let [viewY, viewM] = selected.split("-").map(Number);
  const [maxY, maxM] = today.split("-").map(Number);

  const pickDate = (dayStr) => {
    $("manual-date-input").value = dayStr;
    markBackdated();
    closeModal();
  };

  const renderCal = () => {
    const daysInMonth = new Date(viewY, viewM, 0).getDate();
    // 周一为第一列：getDay() 周日是 0 -> 偏移 6，周一是 1 -> 偏移 0
    const firstWeekday = (new Date(viewY, viewM - 1, 1).getDay() + 6) % 7;
    const ymPrefix = `${viewY}-${String(viewM).padStart(2, "0")}`;
    const atMaxMonth = viewY > maxY || (viewY === maxY && viewM >= maxM);

    const quickItems = [
      { label: "今天", date: today },
      { label: "昨天", date: offsetDayStr(-1) },
      { label: "前天", date: offsetDayStr(-2) },
    ];

    let cells = "";
    for (let i = 0; i < firstWeekday; i++) {
      cells += `<span class="cal-day-empty"></span>`;
    }
    for (let d = 1; d <= daysInMonth; d++) {
      const dStr = `${ymPrefix}-${String(d).padStart(2, "0")}`;
      const isFuture = dStr > today;
      const cls = [
        "cal-day-btn",
        dStr === today ? "is-today" : "",
        dStr === selected ? "is-selected" : "",
      ]
        .filter(Boolean)
        .join(" ");
      cells += `<button type="button" class="${cls}" data-pick-day="${dStr}" ${isFuture ? "disabled" : ""}>${d}</button>`;
    }

    openModal(
      `
      <h3>选择记账日期</h3>
      <div class="cal-quick-row">
        ${quickItems
          .map(
            (q) => `
          <button type="button" class="cal-quick-pill ${selected === q.date ? "is-selected" : ""}" data-pick-day="${q.date}">
            <span>${q.label}</span>
            <small>${q.date.slice(5)}</small>
          </button>`
          )
          .join("")}
      </div>
      <div class="cal-nav-bar">
        <button type="button" id="cal-prev-btn" class="cal-nav-btn" aria-label="上个月">‹</button>
        <span class="cal-month-title">${viewY}年 ${viewM}月</span>
        <button type="button" id="cal-next-btn" class="cal-nav-btn" aria-label="下个月" ${atMaxMonth ? "disabled" : ""}>›</button>
      </div>
      <div class="cal-weekdays">
        <span>一</span><span>二</span><span>三</span><span>四</span><span>五</span><span>六</span><span>日</span>
      </div>
      <div class="cal-grid">${cells}</div>
      <button type="button" id="cal-close-btn" class="btn-outline full-width mt-14">取消</button>
      `,
      { name: "date-picker" }
    );

    $("cal-prev-btn").onclick = () => {
      viewM -= 1;
      if (viewM < 1) {
        viewM = 12;
        viewY -= 1;
      }
      renderCal();
    };
    $("cal-next-btn").onclick = () => {
      if (atMaxMonth) return;
      viewM += 1;
      if (viewM > 12) {
        viewM = 1;
        viewY += 1;
      }
      renderCal();
    };
    $("cal-close-btn").onclick = closeModal;
    $("modal-sheet").querySelectorAll("[data-pick-day]").forEach((btn) => {
      btn.onclick = () => pickDate(btn.dataset.pickDay);
    });
  };

  renderCal();
}

$("date-capsule-wrap").addEventListener("click", openDatePickerModal);
$("date-quick-btn").addEventListener("click", () => {
  if ($("manual-date-input").value !== todayStr()) {
    resetManualDate();
  } else {
    $("manual-date-input").value = yesterdayStr();
    markBackdated();
  }
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (manualDateSetOn && (manualDateSetOn !== todayStr() || Date.now() - manualDateUsedAt > BACKDATE_KEEP_MS)) {
    resetManualDate();
  }
  // 停在登录页时不同步：去别处复制密码或口令再回来，不能把填到一半的清掉
  if (state.actor && shellOpen() && Date.now() - lastMetaSyncAt > 30000) syncAfterReturn().catch(() => {}); // 没网就下次再说
});

/** 主屏幕 WebApp 常驻后台不重载：切回前台时同步一次。后台刚关了密码登录的，要收起密码入口并提醒补绑通行密钥。 */
async function syncAfterReturn() {
  const shown = JSON.stringify(state.categories);
  if (document.querySelector("#tab-record.active")) loadRecordPulse(); // 家人可能记了新的，也可能已经过了一天
  await refreshMeta();
  // 分类可能在后台被停用或改名了：选中的换了，格子上高亮的也得跟着换，否则会悄悄记到另一类。没变就不重画，免得正点着的那一下落空
  if (document.querySelector("#tab-record.active") && JSON.stringify(state.categories) !== shown) renderRecordCategories();
  populateFilterSelects();
  if (document.querySelector("#tab-settings.active")) await renderAccountCards();
  if (!document.querySelector("#modal-backdrop:not(.hidden)")) showStartupTips();
}

/* ================= Tab 切换 ================= */

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", guarded(() => switchTab(btn.dataset.tab)));
});

async function switchTab(tabId) {
  setPulsePopover(false);
  if (tabId !== "tab-list" && isPicking()) cancelPicking();
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
  document.querySelectorAll(".tab-page").forEach((p) => p.classList.toggle("active", p.id === tabId));

  if (tabId === "tab-record") {
    renderRecordCategories();
    loadRecordPulse();
  } else if (tabId === "tab-list") {
    await refreshListTab();
  } else if (tabId === "tab-stats") {
    await loadStatsPage();
  } else if (tabId === "tab-settings") {
    await loadSettingsPage();
  }
}

/* ================= Tab 1: 记账首屏 ================= */

function setPulsePopover(open) {
  const box = $("record-pulse-box");
  const backdrop = $("pulse-backdrop");
  const btn = $("pulse-trigger-btn");
  if (!box || !backdrop || !btn) return;
  box.classList.toggle("hidden", !open);
  backdrop.classList.toggle("hidden", !open);
  btn.classList.toggle("is-open", open);
  btn.setAttribute("aria-expanded", String(open));
}

$("pulse-trigger-btn")?.addEventListener("click", () => {
  const open = $("record-pulse-box")?.classList.contains("hidden");
  setPulsePopover(Boolean(open));
});
$("pulse-backdrop")?.addEventListener("click", () => setPulsePopover(false));

let pulseTurn = 0; // 刚打开就记了一笔时，先问的可能后到，只认最后一次问的

async function loadRecordPulse({ highlightId = 0 } = {}) {
  const box = $("record-pulse-box");
  const summaryEl = $("record-pulse-summary");
  if (!box || !summaryEl) return;
  const turn = ++pulseTurn;
  try {
    const today = todayStr();
    const curYm = today.slice(0, 7);
    const [todayData, monthData] = await Promise.all([
      api(`/api/v1/expenses?from=${today}&to=${today}&limit=3`),
      api(`/api/v1/expenses?month=${curYm}&limit=3`),
    ]);
    let recent = monthData.expenses || [];
    if (recent.length < 3) {
      const latestAll = await api("/api/v1/expenses?limit=3");
      recent = latestAll.expenses || recent;
    }
    if (turn !== pulseTurn) return;

    const fmtCompact = (n) =>
      `¥${Number(n || 0).toLocaleString("zh-CN", {
        minimumFractionDigits: n % 1 ? 2 : 0,
        maximumFractionDigits: 2,
      })}`;

    summaryEl.innerHTML = `
      <span>今日 <strong>${fmtCompact(todayData.active_sum_yuan)}</strong></span>
      <span class="pulse-sep">·</span>
      <span>本月 <strong>${fmtCompact(monthData.active_sum_yuan)}</strong></span>
    `;

    if (highlightId) {
      const pillBtn = $("pulse-trigger-btn");
      pillBtn?.classList.remove("is-fresh-pulse");
      void pillBtn?.offsetWidth;
      pillBtn?.classList.add("is-fresh-pulse");
    }

    const multiUser = state.users.filter((u) => u.is_active).length > 1;
    const rowsHtml = recent.length
      ? `<div class="pulse-list">
          ${recent
            .slice(0, 3)
            .map((it) => {
              const vis = getCategoryVisual(it.category_name, it.category_icon);
              const label = it.note || it.merchant || it.category_name;
              const metaParts = [when(it.occurred_at)];
              if (multiUser && it.user_name) metaParts.push(it.user_name);
              return `
                <button type="button" class="pulse-item ${it.id === highlightId ? "is-fresh" : ""}" data-pulse-id="${it.id}">
                  <span class="pulse-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</span>
                  <span class="pulse-main">
                    <span class="pulse-title">${escapeHtml(label)}</span>
                    <span class="pulse-meta">${escapeHtml(metaParts.join(" · "))}</span>
                  </span>
                  <span class="pulse-amt">−${yuan(it.amount_yuan)}</span>
                </button>`;
            })
            .join("")}
        </div>`
      : `<div class="pulse-empty">选好分类输入金额即可记下第一笔</div>`;

    box.innerHTML = `
      <div class="pulse-head">
        <span class="pulse-pop-title">最近刚记（轻点可修改）</span>
        <div class="pulse-head-actions">
          <button type="button" id="pulse-go-list-btn" class="pulse-more-btn">
            <span>全部流水</span>
            ${UI_ICONS.chevronRight}
          </button>
          <button type="button" id="pulse-close-btn" class="pulse-close-btn">收起 ×</button>
        </div>
      </div>
      ${rowsHtml}
    `;

    $("pulse-go-list-btn").onclick = guarded(() => {
      setPulsePopover(false);
      return switchTab("tab-list");
    });
    $("pulse-close-btn").onclick = () => setPulsePopover(false);
    const byId = new Map(recent.map((x) => [x.id, x]));
    box.querySelectorAll("[data-pulse-id]").forEach((btn) => {
      btn.onclick = () => {
        const exp = byId.get(Number(btn.dataset.pulseId));
        setPulsePopover(false);
        if (exp) openBill(exp);
      };
    });
  } catch {
    // 没连上时不打断手记。从没读到过的，点开也要说一声，不能是一块空白
    if (!box.children.length) box.innerHTML = `<div class="pulse-empty">没连上，稍后再看</div>`;
  }
}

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
      <span class="mini-cat-icon">${selVis.html}</span>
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
    amtEl.classList.toggle("is-zero", val <= 0);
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

/** 拇指区「一句话」快记输入抽屉开关 */
const showSend = () => $("quick-text-form").classList.toggle("has-text", Boolean($("quick-text-input").value.trim()));
$("quick-text-input").addEventListener("input", showSend);

function toggleQuickTextDrawer(open) {
  $("ai-thumb-track")?.classList.toggle("hidden", open);
  $("quick-text-form")?.classList.toggle("hidden", !open);
  if (open) {
    showSend();
    $("quick-text-input")?.focus(); // 要在这次点击里直接聚焦，晚一点 iPhone 就不弹键盘了
  }
}

$("ai-text-open-btn")?.addEventListener("click", () => toggleQuickTextDrawer(true));
$("ai-text-close-btn")?.addEventListener("click", () => {
  $("quick-text-input").value = "";
  showSend();
  toggleQuickTextDrawer(false);
});

function setQuickText(text) {
  $("quick-text-input").value = text;
  showSend();
  if (text) toggleQuickTextDrawer(true);
}

async function handleKeypadKey(key) {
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
    if (!state.calcExpr || /^0\.?0*$/.test(state.calcExpr)) return;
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
}

$("keypad").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-key]");
  if (btn) await handleKeypadKey(btn.dataset.key);
});

// 电脑或 iPad 接外接键盘时，在记账首屏可直接敲数字和回车入账
document.addEventListener("keydown", (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (!$("modal-backdrop").classList.contains("hidden")) return;
  if (!document.querySelector("#tab-record.active")) return;
  if ($("inbox-drop-bar")?.classList.contains("is-recording")) return;
  if (e.target === $("quick-text-input") && e.key === "Escape") {
    e.preventDefault();
    toggleQuickTextDrawer(false);
    $("quick-text-input").blur();
    return;
  }
  if (!$("record-pulse-box")?.classList.contains("hidden") && e.key === "Escape") {
    e.preventDefault();
    setPulsePopover(false);
    return;
  }
  if (e.target === $("manual-note-input") && e.key === "Enter") {
    e.preventDefault();
    if (evalExpression(state.calcExpr) > 0) submitManualExpense();
    else $("manual-note-input").blur();
    return;
  }
  if (e.target.matches("input, textarea, select")) return;
  if (e.key === "Enter" && e.target.closest("button")) return; // 用键盘选到了某个分类或按钮，回车是按它，不是入账
  if (/^[0-9.+-]$/.test(e.key)) {
    e.preventDefault();
    document.activeElement?.blur(); // 开始敲金额了，之后的回车就是入账
    handleKeypadKey(e.key);
  } else if (e.key === "Backspace") {
    e.preventDefault();
    handleKeypadKey("BACK");
  } else if (e.key === "Escape" && state.calcExpr) {
    e.preventDefault();
    handleKeypadKey("CLEAR");
  } else if (e.key === "Enter" && evalExpression(state.calcExpr) > 0) {
    e.preventDefault();
    handleKeypadKey("SUBMIT");
  }
});

// 鼠标点完按钮不留焦点，接着按回车就是入账。detail 为 0 是用键盘按的，焦点要留着
$("tab-record").addEventListener("click", (e) => e.detail && e.target.closest("button")?.blur());

// 流水、排行、分类这些整行都能点的，用键盘选到时按回车或空格也算点
document.addEventListener("keydown", (e) => {
  if (!["Enter", " "].includes(e.key) || e.target.getAttribute?.("role") !== "button") return;
  e.preventDefault();
  e.target.click();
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
    manualDateUsedAt = Date.now(); // 一连补记好几笔时，日期不要半路跳回今天
    state.calcExpr = "";
    $("manual-note-input").value = "";
    updateCalcDisplay();
    renderQuickTags(cat.quick_tags);
    loadRecordPulse({ highlightId: res.expense.id });
    const undo = guarded(async () => {
      await api(`/api/v1/expenses/${res.expense.id}`, { method: "DELETE" });
      showToast("已撤销刚才那笔记录");
      ledgerChanged();
    });
    const dayHint = dateVal === todayStr() ? "" : `（${dateVal.slice(5)}）`;
    const saved = `已记${dayHint} · ${cat.name} ${yuan(res.expense.amount_yuan)}`;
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
    // 只带上看得见的那句：收起来时里面可能还留着上次没发的字
    const extraNote = $("quick-text-form").classList.contains("hidden") ? "" : $("quick-text-input").value.trim();
    if (extraNote) fd.append("text", extraNote);
    const res = await api("/api/v1/inbox", { method: "POST", body: fd });
    if (extraNote) {
      setQuickText("");
      toggleQuickTextDrawer(false);
    }
    const skipped = res.job_id && res.skipped_files?.length ? `（跳过 ${res.skipped_files.length} 张传过的）` : "";
    showToast((res.message || "已放入收件箱，后台识别中") + skipped);
    watchInboxJob(res.job_id);
  } catch (err) {
    showToast(err.message);
  }
});

initVoiceRecorder({
  onDirectQueued: (jobId) => watchInboxJob(jobId),
  onConfirmed: (res) => loadRecordPulse({ highlightId: res.expenses?.[0]?.id || 0 }),
  onOpenRecord: (jobId) => showRecord(jobId),
});

/* 收件箱：一句话快记 */
let lastFailedText = null; // { text, requestId }
$("quick-text-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const txt = $("quick-text-input").value.trim();
  if (!txt) {
    $("quick-text-input").focus();
    return;
  }
  setQuickText("");
  toggleQuickTextDrawer(false);
  const requestId = lastFailedText?.text === txt ? lastFailedText.requestId : newRequestId("txt");
  try {
    const res = await api("/api/v1/inbox", { method: "POST", json: { text: txt, request_id: requestId } });
    lastFailedText = null;
    showToast(res.message || "已收进收件箱，后台识别归类中");
    watchInboxJob(res.job_id);
  } catch (err) {
    lastFailedText = { text: txt, requestId };
    setQuickText(txt);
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
      if (document.querySelector("#tab-record.active")) loadRecordPulse();
      if (document.querySelector("#tab-list.active")) await refreshListTab();
    } catch (err) {
      if (err instanceof AuthError) return;
      /* 其他多半是网络抖动，下一轮再查 */
    }
    // 多张截图逐张识别可能要一两分钟，先密后疏地查
    if (state.watchedJobs.size && checks < 40) {
      state.pollTimer = setTimeout(tick, checks < 10 ? 2200 : 6000);
    }
  };
  state.pollTimer = setTimeout(tick, 2000);
}

/** 去流水页打开某一批的识别记录 */
const showRecord = guarded(async (jobId) => {
  await switchTab("tab-list");
  await openRecord(jobId);
});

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
    const viewJob = () => showRecord(job.id);
    const isSpoken = job.input_type === "voice";
    if (!s.inserted_count && !s.refunds_matched && !s.refunds_unmatched && isSpoken) {
      const heard = job.raw_text_input ? `（「${job.raw_text_input.slice(0, 22)}」）` : "";
      showToast(`没听出具体支出金额${heard}，未入账`, "查看", viewJob, 8000);
      continue;
    }
    if (
      (isSpoken || job.input_type === "text") &&
      s.inserted_count > 0 &&
      s.batch &&
      !s.refunds_matched &&
      !s.refunds_unmatched
    ) {
      const prefix = isSpoken ? "语音" : "快记";
      const preview = s.items_preview || [];
      const reviewSuffix = s.flagged_review ? `（${s.flagged_review} 笔待核对）` : "";
      const text =
        s.inserted_count === 1 && preview[0]
          ? `${prefix}已记：${preview[0].label} ${yuan(preview[0].amount_yuan)}（${preview[0].category_name}${s.flagged_review ? " · 待核对" : ""}）`
          : `${prefix}记了 ${s.inserted_count} 笔 共 ${yuan(s.total_yuan)}：${preview.map((p) => p.label).join("、")}${reviewSuffix}`;
      offerUndo(text, s.batch);
      continue;
    }
    const skipped = [];
    if (s.skipped_overlap) skipped.push(`重复 ${s.skipped_overlap}`);
    if (s.skipped_non_expense) skipped.push(`非消费 ${s.skipped_non_expense}`);
    const parts = [];
    if (s.inserted_count) parts.push(`识别入账 ${s.inserted_count} 笔${s.split_orders ? `（${s.split_orders} 单按商品拆开记）` : ""}`);
    if (s.flagged_review) parts.push(`${s.flagged_review} 笔待核对`);
    if (s.refunds_matched) parts.push(`${s.refunds_matched} 笔有退款`);
    if (s.refunds_unmatched) parts.push(`${s.refunds_unmatched} 笔退款没找到原来那笔`);
    if (skipped.length) parts.push(`跳过${skipped.join("、")}`);
    showToast(
      parts.length ? parts.join("，") : "未识别到有效账单，可换张清晰的图或手动记一笔",
      "查看",
      viewJob,
      8000
    );
  }
}

async function refreshListTab() {
  await Promise.all([
    loadMonthFilterOptions(),
    loadHints(recordMissed),
    loadInboxStatus(),
    loadReviewQueue(),
    loadExpensesList({ keep: true }),
  ]);
}

/* ================= Tab 2: 流水与核对 ================= */

/** 换掉下拉框里的选项，原来选着的还在就继续选着 */
function setOptions(select, html) {
  const chosen = select.value;
  select.innerHTML = html;
  if (chosen) select.value = chosen;
  if (select.selectedIndex < 0) select.selectedIndex = 0;
}

function populateFilterSelects() {
  const options = (all, items) =>
    `<option value="">${all}</option>` + items.map((x) => `<option value="${x.id}">${escapeHtml(x.name)}</option>`).join("");
  setOptions($("filter-user"), options("全部成员", state.users));
  setOptions($("filter-category"), options("全部分类", state.categories));
}

async function loadMonthFilterOptions() {
  const stats = await api("/api/v1/stats/monthly");
  state.availableMonths = stats.available_months || [];
  const years = Array.from(new Set(state.availableMonths.map((m) => m.slice(0, 4))));
  setOptions(
    $("filter-month"),
    `<option value="">全部时间</option>` +
      years.map((y) => `<option value="${y}">${y} 全年</option>`).join("") +
      state.availableMonths.map((m) => `<option value="${m}">${m}</option>`).join("")
  );
}

function hasActiveFilters() {
  return Boolean(
    state.filterDay ||
      $("filter-month").value ||
      $("filter-user").value ||
      $("filter-category").value ||
      $("filter-keyword").value.trim()
  );
}

function syncFilterUi() {
  ["filter-month", "filter-user", "filter-category"].forEach((id) => {
    $(id).classList.toggle("has-value", Boolean($(id).value));
  });
  const dayChip = $("filter-day-chip");
  dayChip.classList.toggle("hidden", !state.filterDay);
  if (state.filterDay) dayChip.textContent = state.filterDay.slice(5);
  $("filter-reset-btn").classList.toggle("hidden", !hasActiveFilters());
}

function resetAllFilters() {
  state.filterDay = "";
  $("filter-month").value = "";
  $("filter-user").value = "";
  $("filter-category").value = "";
  $("filter-keyword").value = "";
  syncFilterUi();
  return loadExpensesList();
}

["filter-month", "filter-user", "filter-category"].forEach((id) => {
  $(id).addEventListener("change", guarded(() => {
    if (id === "filter-month") state.filterDay = "";
    return loadExpensesList();
  }));
});

let kwTimer = null;
$("filter-keyword").addEventListener("input", () => {
  syncFilterUi();
  clearTimeout(kwTimer);
  kwTimer = setTimeout(guarded(() => loadExpensesList()), 250);
});

$("filter-reset-btn").addEventListener("click", guarded(resetAllFilters));

async function loadInboxStatus() {
  const data = await api("/api/v1/inbox/recent");
  $("records-btn").classList.toggle("hidden", !data.jobs.length); // 从没交过截图的，不必多看一个按钮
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
    try {
      for (const j of stuck) await api(`/api/v1/inbox/${j.id}/discard`, { method: "POST" });
    } finally {
      await refreshMeta(); // 中间有一条没放弃成，前面几条也已经放弃了
      await refreshListTab();
    }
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
      const isPartialRefund = it.review_kind === "partial_refund";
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
                <div class="review-meta">${escapeHtml([it.occurred_at.slice(0, 16), it.user_name, orderNote(it)].filter(Boolean).join(" · "))}</div>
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
                  orderNote(target) ? ` · ${orderNote(target)}` : ""
                }${target.status === "deleted" ? " · 已删除" : ""
                }）</div>`
              : ""
          }
          ${
            it.audio_url
              ? `<audio controls preload="metadata" src="${escapeHtml(it.audio_url)}" class="voice-audio-player mt-8"></audio>`
              : ""
          }
          <div class="review-actions">
            ${
              isRefund
                ? `<button type="button" class="btn-mini primary" data-act="discard" data-id="${it.id}">确认已退·移除</button>
                   <button type="button" class="btn-mini" data-act="confirm" data-id="${it.id}">未退款·保留</button>`
                : isPartialRefund
                ? `<button type="button" class="btn-mini primary" data-act="confirm" data-id="${it.id}">没错</button>
                   <button type="button" class="btn-mini" data-act="edit" data-id="${it.id}">改一下</button>`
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
        openImage(btn.dataset.url);
        return;
      }
      if (act === "edit" && item) {
        openBill(item, true);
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
        ledgerChanged();
      }
    });
  });
}

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
const SOURCE_LABELS = { ai_image: "识图", ai_text: "快记", ai_voice: "语音", assistant: "助理" };

const LIST_PAGE_SIZE = 200;
let listedExpenses = [];
let listTurn = 0; // 筛选改得快时，先问的可能后到，只认最后一次问的

/** append：接着往下翻；keep：只是刷新，已经翻出来的还照样列着，不用重新往下翻 */
async function loadExpensesList({ append = false, keep = false } = {}) {
  syncFilterUi();
  const limit = keep ? Math.max(LIST_PAGE_SIZE, listedExpenses.length) : LIST_PAGE_SIZE;
  const params = new URLSearchParams({ limit, offset: append ? listedExpenses.length : 0 });
  if (state.filterDay) {
    params.set("from", state.filterDay);
    params.set("to", state.filterDay);
  } else if ($("filter-month").value) {
    params.set("month", $("filter-month").value);
  }
  if ($("filter-user").value) params.set("user_id", $("filter-user").value);
  if ($("filter-category").value) params.set("category_id", $("filter-category").value);
  if ($("filter-keyword").value.trim()) params.set("keyword", $("filter-keyword").value.trim());

  const turn = ++listTurn;
  const data = await api(`/api/v1/expenses?${params.toString()}`);
  if (turn !== listTurn) return;
  $("filter-summary-pill").textContent = `${data.total_count} 笔 · ¥${data.active_sum_yuan.toLocaleString("zh-CN", { maximumFractionDigits: 0 })}`;

  listedExpenses = append ? listedExpenses.concat(data.expenses) : data.expenses;
  const hasMore = listedExpenses.length < data.total_count;

  const listEl = $("expenses-timeline");
  if (!listedExpenses.length) {
    const filtered = hasActiveFilters();
    listEl.innerHTML = `
      <div class="empty-state">
        ${UI_ICONS.emptyLedger}
        <p>${filtered ? "没有找到符合筛选条件的支出记录" : "还没有支出记录，去记第一笔吧"}</p>
        ${filtered ? `<button type="button" id="empty-clear-filter-btn" class="btn-outline mt-12">清除筛选条件</button>` : ""}
      </div>`;
    if (filtered) $("empty-clear-filter-btn").onclick = guarded(resetAllFilters);
    syncPicks([]);
    return;
  }

  // Group by YYYY-MM-DD
  const groups = new Map();
  for (const e of listedExpenses) {
    const day = e.occurred_at.slice(0, 10);
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day).push(e);
  }

  const lastDay = [...groups.keys()].at(-1);
  let html = "";
  for (const [day, items] of groups.entries()) {
    const dt = new Date(day + "T00:00:00");
    const wk = WEEKDAYS[dt.getDay()] || "";
    const daySum = items.reduce((s, x) => s + x.amount_yuan, 0);
    html += `
      <div class="day-group">
        <div class="day-header">
          <span>${formatDayLabel(day)} · ${wk}</span>
          <span>${hasMore && day === lastDay ? "" : yuan(daySum)}</span>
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
              const refundTag = it.refunded_cents ? `<span class="mini-tag">已退 ${yuan(it.refunded_yuan)}</span>` : "";
              const qMark = it.needs_review
                ? `<span class="mini-tag tag-warn">待核对</span>`
                : "";
              return `
                <div class="exp-row" data-exp-id="${it.id}" role="button" tabindex="0">
                  <span class="exp-check"></span>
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
                      ${orderNote(it) ? `<span class="mini-tag">${orderNote(it)}</span>` : ""}
                      ${refundTag}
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
  if (hasMore) $("list-more-btn").onclick = guarded(() => loadExpensesList({ append: true }));
  syncPicks(listedExpenses);

  const byId = new Map(listedExpenses.map((x) => [x.id, x]));
  listEl.querySelectorAll(".exp-row").forEach((row) => {
    row.onclick = () => {
      const exp = byId.get(Number(row.dataset.expId));
      if (isPicking()) togglePick(exp.id);
      else openBill(exp);
    };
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

let statsTurn = 0; // 连着切换月份时，先问的可能后到，只认最后一次问的

async function loadStatsPage() {
  const turn = ++statsTurn;
  const size = state.statsMode === "month" ? 7 : 4; // 2026-12 或 2026
  const now = todayStr().slice(0, size);
  const statsOf = (period) => api(`/api/v1/stats/monthly?month=${encodeURIComponent(period)}`);
  let data = await statsOf(state.statsPeriod || now);
  // 这个月还没记过账，就先看最近有账的那个月，免得一片空白
  const latest = data.available_months[0]?.slice(0, size);
  if (!state.statsPeriod && !data.total_count && latest) data = await statsOf(latest);
  if (turn !== statsTurn) return;

  const periods = [...new Set([now, data.period, ...data.available_months.map((m) => m.slice(0, size))])].sort().reverse();
  const sel = $("stats-period-select");
  sel.innerHTML = periods.map((p) => `<option value="${p}">${p}${size === 4 ? " 全年" : ""}</option>`).join("");
  sel.value = data.period;

  const prevLabel = data.is_partial ? `${data.prev_period} 同期` : data.prev_period;
  let diffText = `${prevLabel} 无记录`;
  let diffClass = "";
  if (data.compare_total_yuan > 0) {
    const isUp = data.diff_yuan >= 0;
    const arrow = isUp ? "↑" : "↓";
    diffClass = isUp ? "up" : "down";
    const shortPrev = data.prev_period.length === 7 ? `${Number(data.prev_period.slice(5))}月` : data.prev_period;
    const shortLabel = data.is_partial ? `${shortPrev}同期` : shortPrev;
    const pctPart = Math.abs(data.diff_pct) <= 300 ? ` (${Math.abs(data.diff_pct)}%)` : "";
    diffText = `较${shortLabel} ${arrow} ¥${Math.round(Math.abs(data.diff_yuan)).toLocaleString("zh-CN")}${pctPart}`;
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

  const st = data.structure;
  const fmtRound = (n) => `¥${Math.round(n || 0).toLocaleString("zh-CN")}`;
  const metricsHtml = data.total_count
    ? `<div class="hero-metrics-strip">
         <div class="hero-metric-box">
           <span class="hero-metric-label">日均支出</span>
           <strong class="hero-metric-val">${fmtRound(st.daily_avg_yuan)}</strong>
           <span class="hero-metric-sub">${st.days} 天平均</span>
         </div>
         <div class="hero-metric-box">
           <span class="hero-metric-label">日常开销 (&lt;¥${st.major_threshold_yuan})</span>
           <strong class="hero-metric-val">${st.everyday_pct}%</strong>
           <span class="hero-metric-sub">${fmtRound(st.everyday_yuan)}<span> · ${st.everyday_count} 笔</span></span>
         </div>
         <div class="hero-metric-box">
           <span class="hero-metric-label">${st.fixed_category ? `大额与${escapeHtml(st.fixed_category)}` : `大额 (≥¥${st.major_threshold_yuan})`}</span>
           <strong class="hero-metric-val">${st.major_pct}%</strong>
           <span class="hero-metric-sub">${fmtRound(st.major_yuan)}<span> · ${st.major_count} 笔</span></span>
         </div>
       </div>`
    : "";

  $("stats-hero-card").innerHTML = `
    <div class="hero-top-row">
      <span class="hero-label">${escapeHtml(data.period)} 支出总计</span>
      <span class="hero-diff-pill ${diffClass}">${escapeHtml(diffText)}</span>
    </div>
    <div class="hero-total">${formatAmountHtml(data.total_yuan, "", "hero-dec")}</div>
    <div class="hero-subcount">共 ${data.total_count} 笔正式入账支出</div>
    ${metricsHtml}
    ${spectrumHtml}
    ${
      data.pending_count
        ? `<button type="button" id="hero-pending-btn" class="hero-pending">
             <span>另有 ${data.pending_count} 笔（${yuan(data.pending_yuan)}）待确认未计入</span>
             <span>去处理 →</span>
           </button>`
        : ""
    }
    <div class="hero-users">
      ${data.by_user
        .map(
          (u) => `
          <div class="hero-user-chip">
            <span class="hero-user-dot">${escapeHtml(([...(u.user_name || "?")][0] || "?").toUpperCase())}</span>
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

  renderTrendCard(data);
  renderCategoryBreakdown(data);
  renderTopExpenses(data.top_expenses);
}

function renderTopExpenses(items) {
  const box = $("stats-top-expenses");
  if (!items.length) {
    box.innerHTML = `<p class="hint-text">暂无数据</p>`;
    return;
  }
  const limit = state.topExpExpanded ? items.length : 5;
  const shown = items.slice(0, limit);
  const rest = items.length - shown.length;
  box.innerHTML =
    shown
      .map((e, idx) => {
        const vis = getCategoryVisual(e.category_name, e.category_icon);
        const rankCls = idx < 3 ? `top-${idx + 1}` : "";
        return `
        <div class="top-rank-row" data-top-idx="${idx}" role="button" tabindex="0">
          <span class="rank-num ${rankCls}">${idx + 1}</span>
          <div class="stat-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
          <div style="flex:1;min-width:0;">
            <div class="exp-title">${escapeHtml(e.note || e.merchant || e.category_name)}</div>
            <div class="hint-text">${e.occurred_at.slice(5, 10)} · ${escapeHtml(e.user_name)} · ${escapeHtml(e.category_name)}</div>
          </div>
          <strong style="font-size:15px;">${formatAmountHtml(e.amount_yuan)}</strong>
        </div>`;
      })
      .join("") +
    (items.length > 5
      ? `<button type="button" id="toggle-top-exp-btn" class="btn-ghost full-width mt-8" style="font-size:13px;">
           ${state.topExpExpanded ? "收起 ▴" : `展开其余 ${rest} 笔 ▾`}
         </button>`
      : "");
  box.querySelectorAll("[data-top-idx]").forEach((row) => {
    row.onclick = () => openBill(items[Number(row.dataset.topIdx)]);
  });
  const moreBtn = $("toggle-top-exp-btn");
  if (moreBtn) {
    moreBtn.onclick = () => {
      state.topExpExpanded = !state.topExpExpanded;
      renderTopExpenses(items);
    };
  }
}

/**
 * 柱子最高画到多少钱。有一两天特别大（交房租、买家电）时，按它来定高度，其余的都会被压成一条线，
 * 所以最高只画到剩下那些的上面一点，那一两天的柱子断开一截。
 */
function trendCeiling(amounts) {
  const sorted = amounts.filter((n) => n > 0).sort((a, b) => b - a);
  for (let big = Math.min(3, sorted.length - 4); big > 0; big--) {
    if (sorted[big - 1] > sorted[big] * 2.5) return sorted[big] * 1.25;
  }
  return sorted[0] || 0;
}

function renderTrendCard(data) {
  const box = $("stats-trend-card");
  const series = data.series || [];
  const isYear = state.statsMode === "year";
  const avg = data.structure.bucket_avg_yuan;
  const maxVal = Math.max(avg * 1.15, trendCeiling(series.map((s) => s.amount_yuan)), 1);

  let peakIdx = -1;
  let peakAmt = 0;
  series.forEach((s, i) => {
    if (s.amount_yuan > peakAmt) {
      peakAmt = s.amount_yuan;
      peakIdx = i;
    }
  });
  let selectedIdx = peakIdx >= 0 ? peakIdx : Math.max(0, series.findLastIndex((s) => !s.is_future));

  const W = 340;
  const left = 4;
  const plotW = 332;
  const baseY = 102;
  const plotH = 88;
  const slotW = series.length ? plotW / series.length : plotW;
  const barW = isYear ? Math.min(18, slotW * 0.6) : Math.max(4.5, slotW * 0.64);
  const barRx = isYear ? 4.5 : 2.2;
  const avgY = avg > 0 ? Math.round(baseY - Math.min(1, avg / maxVal) * plotH) : null;

  const tickIndices = isYear
    ? series.map((_, i) => i)
    : Array.from(new Set([0, 7, 14, 21, Math.max(0, series.length - 1)]));

  const barsSvg = series
    .map((s, i) => {
      const slotX = left + i * slotW;
      const x = slotX + (slotW - barW) / 2;
      const hasVal = s.amount_yuan > 0;
      const h = hasVal ? Math.max(4, Math.round(Math.min(1, s.amount_yuan / maxVal) * plotH)) : 2;
      const y = baseY - h;
      const cut = s.amount_yuan > maxVal; // 画不下，断开一截
      const cls = [
        "trend-bar-hit",
        i === selectedIdx ? "is-selected" : "",
        i === peakIdx && peakAmt > 0 ? "is-peak" : "",
      ]
        .filter(Boolean)
        .join(" ");
      const rectCls = hasVal ? "trend-bar-rect" : `trend-bar-rect ${s.is_future ? "is-future-tick" : "is-zero-tick"}`;
      return `
        <g class="${cls}" data-bidx="${i}">
          <rect x="${slotX.toFixed(1)}" y="4" width="${slotW.toFixed(1)}" height="114" fill="transparent" />
          <rect class="${rectCls}" x="${x.toFixed(1)}" y="${y}" width="${barW.toFixed(1)}" height="${h}" rx="${hasVal ? barRx : 1}" />
          ${cut ? `<path class="trend-cut" d="M${(x - 1).toFixed(1)} ${y + 15}l${(barW + 2).toFixed(1)} -4" />` : ""}
        </g>`;
    })
    .join("");
  const isCut = peakAmt > maxVal;

  const labelsSvg = tickIndices
    .map((i) => {
      const s = series[i];
      if (!s) return "";
      const cx = left + i * slotW + slotW / 2;
      const anchor = !isYear && i === 0 ? "start" : !isYear && i === series.length - 1 ? "end" : "middle";
      const lx = !isYear && i === 0 ? left : !isYear && i === series.length - 1 ? left + plotW : cx;
      const txt = isYear ? s.label.replace("月", "") + "月" : `${s.label}日`;
      return `<text class="trend-axis-label" x="${lx.toFixed(1)}" y="117" text-anchor="${anchor}">${escapeHtml(txt)}</text>`;
    })
    .join("");

  const avgLabel = isYear ? "月均" : "日均";
  box.innerHTML = `
    <div class="trend-head">
      <div>
        <h3 style="margin:0;font-size:16px;font-weight:700;">${isYear ? "月度支出趋势" : "每日支出趋势"}</h3>
        <p class="hint-text">${
          avg > 0 ? `虚线为${avgLabel} ¥${Math.round(avg).toLocaleString("zh-CN")} · 橙色为峰值${isCut ? "，断开的没按比例画" : ""}` : "轻点柱子查看明细"
        }</p>
      </div>
    </div>
    <div class="trend-focus-bar">
      <span id="trend-focus-text" class="trend-focus-text"></span>
      <button type="button" id="trend-jump-btn" class="trend-jump-btn hidden"></button>
    </div>
    <svg class="trend-svg" viewBox="0 0 ${W} 122" aria-label="支出趋势柱状图">
      <line x1="${left}" y1="${baseY}" x2="${left + plotW}" y2="${baseY}" stroke="rgba(24,24,27,0.08)" stroke-width="1" />
      ${
        avgY !== null
          ? `<line x1="${left}" y1="${avgY}" x2="${left + plotW}" y2="${avgY}" stroke="#A1A1AA" stroke-width="1" stroke-dasharray="3.5 3.5" />`
          : ""
      }
      ${barsSvg}
      ${labelsSvg}
    </svg>
  `;

  const updateFocus = (idx) => {
    selectedIdx = idx;
    box.querySelectorAll(".trend-bar-hit").forEach((g) => {
      g.classList.toggle("is-selected", Number(g.dataset.bidx) === idx);
    });
    const b = series[idx];
    if (!b) return;
    const prefix = idx === peakIdx && peakAmt > 0 ? "峰值 · " : "";
    const amtText = b.amount_yuan.toLocaleString("zh-CN", {
      minimumFractionDigits: b.amount_yuan % 1 ? 2 : 0,
      maximumFractionDigits: 2,
    });
    $("trend-focus-text").textContent = b.count
      ? `${prefix}${b.title}：¥${amtText}（${b.count} 笔）`
      : `${b.title}：${b.is_future ? "尚未到来" : "无支出记录"}`;
    const jumpBtn = $("trend-jump-btn");
    jumpBtn.classList.toggle("hidden", !b.count);
    jumpBtn.textContent = isYear ? "看该月 →" : "看流水 →";
  };

  box.querySelectorAll(".trend-bar-hit").forEach((g) => {
    g.onclick = () => updateFocus(Number(g.dataset.bidx));
  });

  $("trend-jump-btn").onclick = guarded(async () => {
    const b = series[selectedIdx];
    if (!b || !b.count) return;
    if (isYear) {
      state.statsMode = "month";
      state.statsPeriod = b.key;
      $("mode-month-btn").classList.add("active");
      $("mode-year-btn").classList.remove("active");
      await loadStatsPage();
    } else {
      await loadMonthFilterOptions();
      state.filterDay = b.key;
      $("filter-month").value = b.key.slice(0, 7);
      $("filter-category").value = "";
      $("filter-user").value = "";
      $("filter-keyword").value = "";
      await switchTab("tab-list");
    }
  });

  if (series.length) updateFocus(selectedIdx);
}

function renderCategoryBreakdown(data) {
  const catList = $("stats-category-list");
  if (!data.by_category.length) {
    catList.innerHTML = `<p class="hint-text">本期暂无支出记录</p>`;
    return;
  }

  const hasCompare = data.compare_total_yuan > 0;
  const deltaBadge = (c) => {
    if (!hasCompare || c.diff_yuan === undefined) return "";
    const d = Math.round(c.diff_yuan);
    if (Math.abs(d) < 1) return `<span class="cat-delta is-flat">持平</span>`;
    return d > 0
      ? `<span class="cat-delta is-up">↑ ¥${d.toLocaleString("zh-CN")}</span>`
      : `<span class="cat-delta is-down">↓ ¥${Math.abs(d).toLocaleString("zh-CN")}</span>`;
  };

  catList.innerHTML = data.by_category
    .map((c) => {
      const vis = getCategoryVisual(c.category_name, c.icon);
      return `
      <div class="stat-cat-item" id="stat-item-${c.category_id}">
        <div class="stat-cat-head" data-cid="${c.category_id}" role="button" tabindex="0" aria-expanded="false">
          <div class="stat-cat-left">
            <div class="stat-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
            <div>
              <div class="stat-cat-title">${escapeHtml(c.category_name)}${deltaBadge(c)}</div>
              <div class="stat-cat-sub">${c.count} 笔 · 占 ${c.share_pct}%</div>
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
                <span class="sub-item-amt">${yuan(t.amount_yuan)}</span>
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

  const focusCat = (cid) => {
    const det = $(`cat-detail-${cid}`);
    const wrapItem = $(`stat-item-${cid}`);
    if (!det || !wrapItem) return;
    det.classList.toggle("hidden");
    const open = !det.classList.contains("hidden");
    wrapItem.classList.toggle("expanded", open);
    wrapItem.querySelector(".stat-cat-head").setAttribute("aria-expanded", open);
  };

  catList.querySelectorAll(".stat-cat-head").forEach((head) => {
    head.onclick = () => focusCat(head.dataset.cid);
  });

  catList.querySelectorAll("[data-jump-cat]").forEach((btn) => {
    btn.onclick = guarded(async () => {
      await loadMonthFilterOptions();
      state.filterDay = "";
      $("filter-month").value = data.period;
      $("filter-category").value = btn.dataset.jumpCat;
      $("filter-user").value = "";
      $("filter-keyword").value = "";
      await switchTab("tab-list");
    });
  });
}

/* ================= Tab 4: 设置 / 我的 ================= */

async function loadSettingsPage() {
  await refreshMeta();
  await renderAccountCards();
}

$("records-btn").onclick = guarded(openRecords);

/**
 * 把网页存在手机上，下次打开不等网络，见 sw.js。服务器更新后，第一次打开的还是旧版，新版在后台存好了就问一声。
 * 本机开发时不存，改了文件一刷新就要看到。只有 HTTPS 才有这个功能。
 */
function keepPageOnDevice() {
  if (!navigator.serviceWorker || ["localhost", "127.0.0.1"].includes(location.hostname)) return;
  navigator.serviceWorker.addEventListener("controllerchange", () =>
    showToast("柴米有新版了", "刷新", () => location.reload(), 10000)
  );
  navigator.serviceWorker.register("/sw.js").catch(() => {}); // 存不了就照旧每次从网络打开
}

/* 启动 */
bootApp().finally(keepPageOnDevice);
