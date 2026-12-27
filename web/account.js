// 登录页，以及设置页里和自己账号有关的部分：密码、设备、最近操作。成员、密钥、备份在管理后台，见 admin.js。

import {
  $,
  api,
  closeModal,
  escapeHtml,
  forgetLegacyToken,
  guarded,
  isStandalone,
  openModal,
  saveFile,
  showToast,
  state,
  todayStr,
} from "./core.js";
import { UI_ICONS } from "./icons.js";
import {
  activityRows,
  adminProblems,
  deviceRows,
  expandActivity,
  ledgerChanged,
  onEach,
  passwordInput,
  post,
  signOut,
} from "./parts.js";

/* ================= 登录页：登录 / 首次设置 / 打开设密码链接 ================= */

const NEW_PASSWORD_HINT = "设一个密码，至少 8 位";
let authMode = "login"; // login | setup | invite
let inviteToken = "";
let needsSetup = false;

function renderAuth(mode, { sub, name = "", error = "" }) {
  authMode = mode;
  $("app-shell").classList.add("hidden");
  $("auth-screen").classList.remove("hidden");
  $("auth-mode-badge").textContent = {
    login: "CHAIMI · 账本登录",
    setup: "CHAIMI · 首次初始化",
    invite: "CHAIMI · 成员加入",
  }[mode];
  $("auth-sub").textContent = sub;
  $("auth-code").classList.toggle("hidden", mode !== "setup");
  $("auth-code").required = mode === "setup";
  $("auth-name").readOnly = mode === "invite";
  if (name) $("auth-name").value = name;
  $("auth-password").autocomplete = mode === "login" ? "current-password" : "new-password";
  $("auth-password").placeholder = mode === "login" ? "密码" : NEW_PASSWORD_HINT;
  $("auth-submit-btn").textContent = { login: "登录", setup: "完成设置", invite: "设好密码，进入账本" }[mode];
  $("auth-submit-btn").disabled = false;
  $("auth-error").textContent = error;
  $("auth-help").textContent = {
    login: "没有密码或忘了密码，请管理员发个链接给你",
    setup: "口令在服务器的启动日志里（docker compose logs 可以看到），每次启动都会换",
    invite: "以后换手机或重新登录，都用这个名字和密码",
  }[mode];
  $("auth-switch-btn").classList.toggle("hidden", mode === "invite" || !needsSetup);
  $("auth-switch-btn").textContent = mode === "setup" ? "已经有密码了，直接登录" : "首次设置管理员";
}

const renderLogin = (error = "") => renderAuth("login", { sub: "用名字和密码登录，之后本机长期免登录", error });
const renderSetup = () => renderAuth("setup", { sub: "还没有管理员，先来设置一位" });

async function showSignIn(error = "") {
  closeModal();
  const status = await fetch("/api/v1/auth/status").then((r) => r.json()).catch(() => ({}));
  needsSetup = Boolean(status.needs_setup);
  if (needsSetup && !error) renderSetup();
  else renderLogin(error);
}

document.addEventListener("signed-out", () => showSignIn());
$("auth-switch-btn").onclick = () => (authMode === "setup" ? renderLogin() : renderSetup());

/** 地址里带着设密码链接时显示设密码页。返回是否已接管页面。 */
export async function openInviteLink() {
  inviteToken = new URLSearchParams(location.hash.slice(1)).get("invite") || "";
  if (!inviteToken) return false;
  try {
    const invite = await post("/auth/invite", { token: inviteToken });
    const sub = invite.is_new ? `欢迎，${invite.name}。设好密码就能一起记账` : `${invite.name}，请设置你的密码`;
    renderAuth("invite", { sub, name: invite.name });
  } catch (err) {
    await showSignIn(err.message);
  }
  return true;
}
// 账本已经开着时，在同一个标签页里粘贴链接只会改变 # 后面的部分，页面不会自己重新打开
window.addEventListener("hashchange", () => location.reload());

$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("auth-submit-btn").disabled = true;
  $("auth-error").textContent = "";
  const path = { login: "/auth/login", setup: "/auth/setup", invite: "/auth/invite/accept" }[authMode];
  try {
    await post(path, {
      code: $("auth-code").value,
      token: inviteToken,
      name: $("auth-name").value,
      password: $("auth-password").value,
      home_screen: isStandalone(),
    });
    forgetLegacyToken();
    if (authMode !== "login" && !isStandalone()) sessionStorage.setItem("jz_welcome", "1");
    // 真正跳转一次，浏览器才会提示把密码存起来；同时去掉地址里的一次性链接
    const next = new URLSearchParams(location.search).get("next");
    location.replace(next === "admin" ? "/admin" : "/"); // 从管理后台过来登录的，登录后送回去
  } catch (err) {
    $("auth-submit-btn").disabled = false;
    $("auth-error").textContent = err.message;
  }
});

$("sign-out-btn").onclick = guarded(signOut);

/** 刚在浏览器里设好密码：提醒放到主屏幕，并说明那边要再登录一次。 */
function showHomeScreenTip() {
  if (!sessionStorage.getItem("jz_welcome")) return false;
  sessionStorage.removeItem("jz_welcome");
  if (!/iPhone|iPad|Android/.test(navigator.userAgent)) return false;
  const inWeChat = /MicroMessenger/.test(navigator.userAgent);
  openModal(`
    <h3>密码设好了</h3>
    <p class="sheet-text">建议把账本放到手机主屏幕，用起来和 App 一样：</p>
    <ol class="sheet-steps">
      ${inWeChat ? "<li>点右上角「…」，选择用浏览器打开（iPhone 请用 Safari）</li>" : ""}
      <li>点浏览器的「分享」按钮，选「添加到主屏幕」</li>
      <li>从主屏幕打开，再用名字和密码登录一次。主屏幕图标和浏览器各记各的登录状态，只有第一次需要</li>
    </ol>
    <button type="button" id="tip-ok-btn" class="btn-primary full-width">知道了</button>
  `);
  $("tip-ok-btn").onclick = closeModal;
  return true;
}

/** 打开账本后的提醒：旧版升级上来还没设密码的，每天提醒一次，不挡着记账。 */
export function showStartupTips() {
  if (showHomeScreenTip() || state.actor.has_password) return;
  if (localStorage.getItem("jz_password_reminded_on") === todayStr()) return;
  localStorage.setItem("jz_password_reminded_on", todayStr());
  openPasswordSheet();
}

function openPasswordSheet() {
  const { user_name: name, has_password: hasPassword } = state.actor;
  openModal(`
    <h3>${hasPassword ? "修改密码" : `给「${escapeHtml(name)}」设个密码`}</h3>
    <p class="sheet-text">${
      hasPassword ? "改好后，其他登录着的设备都会退出。" : "家庭口令已经停用，以后换手机或重新登录，都用名字和密码。"
    }</p>
    <form id="password-form">
      <input type="text" name="username" autocomplete="username" value="${escapeHtml(name)}" class="sr-only" readonly tabindex="-1" />
      ${
        hasPassword
          ? `<div class="field-group"><label for="pw-current">现在的密码</label>${passwordInput('id="pw-current" autocomplete="current-password" required')}</div>`
          : ""
      }
      <div class="field-group">
        <label for="pw-new">新密码</label>
        ${passwordInput('id="pw-new" autocomplete="new-password" placeholder="至少 8 位，别用生日或 12345678" required')}
      </div>
      <div class="btn-row">
        <button type="submit" id="pw-save-btn" class="btn-primary" style="flex:1;">保存密码</button>
        <button type="button" id="pw-later-btn" class="btn-outline">${hasPassword ? "取消" : "以后再说"}</button>
      </div>
      <div id="pw-error" class="form-error"></div>
    </form>
    ${
      hasPassword
        ? ""
        : `<p class="hint-text mt-12">你不是「${escapeHtml(name)}」？先不要设，请<button type="button" id="pw-not-me-btn" class="link-btn">退出登录</button>，让管理员给你发链接。</p>`
    }
  `);
  $("pw-later-btn").onclick = closeModal;
  if (!hasPassword) $("pw-not-me-btn").onclick = guarded(signOut);
  $("password-form").onsubmit = async (e) => {
    e.preventDefault();
    $("pw-save-btn").disabled = true;
    try {
      const res = await post("/auth/password", {
        current_password: $("pw-current")?.value,
        new_password: $("pw-new").value,
      });
      state.actor.has_password = true;
      closeModal();
      showToast(res.signed_out_devices ? `密码已保存，另外 ${res.signed_out_devices} 台设备已退出` : "密码已保存");
      await refreshCards();
    } catch (err) {
      if (!$("pw-error")) return showToast(err.message); // 弹窗已经被关掉了
      $("pw-error").textContent = err.message;
      $("pw-save-btn").disabled = false;
    }
  };
}

/* ================= 设置页里的入口 ================= */

function renderRows(box, rows) {
  box.innerHTML = rows
    .map(
      (r, i) => `
      <button type="button" class="nav-row" data-row="${i}">
        ${r.icon ? `<span class="nav-row-icon ${r.alert ? "is-alert-icon" : ""}">${r.icon}</span>` : ""}
        <span class="nav-row-main">
          <strong>${escapeHtml(r.title)}</strong>
          <span class="hint-text ${r.alert ? "is-alert" : ""}">${escapeHtml(r.hint)}</span>
        </span>
        <span class="nav-row-chevron">${UI_ICONS.chevronRight}</span>
      </button>`
    )
    .join("");
  box.querySelectorAll("[data-row]").forEach((el) => {
    el.onclick = guarded(() => rows[Number(el.dataset.row)].open());
  });
}

export async function renderAccountCards() {
  const me = state.actor;
  const isAdmin = me.role === "admin";
  $("current-actor-role").textContent = isAdmin ? "管理员" : "成员";

  const { devices } = await api("/api/v1/devices");
  const rows = [
    me.has_password
      ? { title: "修改密码", hint: "改好后其他设备都会退出", icon: UI_ICONS.lock, open: openPasswordSheet }
      : { title: "设置密码", hint: "还没有设，换手机后会登不上", icon: UI_ICONS.lock, alert: true, open: openPasswordSheet },
    { title: "登录设备", hint: `登录着 ${devices.length} 台`, icon: UI_ICONS.devices, open: openDevicesSheet },
    { title: "最近操作", hint: "谁改了什么，改错了可以恢复", icon: UI_ICONS.history, open: () => openActivitySheet(false) },
  ];
  if (isAdmin) {
    const backup = await api("/api/v1/backups").catch((err) => ({ error: err.message })); // 读不到也不能让整页空着
    const [problem] = adminProblems(backup, state.ai);
    rows.push(
      {
        title: "管理后台",
        hint: problem?.text || "成员、AI 与助理、自动备份与运转全景",
        icon: UI_ICONS.adminPortal,
        alert: Boolean(problem),
        open: () => location.assign(`/admin#${problem?.section || "overview"}`),
      },
      {
        title: "分类与归类规则",
        hint: "分类标签、AI 判定说明、商户自动记忆与阈值参数",
        icon: UI_ICONS.sortInto,
        open: () => location.assign("/admin#rules"),
      },
      {
        title: "跨月支出统计",
        hint: "类别跨月对比热力矩阵与月度消费结构看板",
        icon: UI_ICONS.tabStats,
        open: () => location.assign("/admin#stats"),
      },
      {
        title: "导出全部账单 CSV",
        hint: "下载标准 UTF-8 CSV 表格供本地存档或分析",
        icon: UI_ICONS.download,
        open: () => saveFile("/api/v1/export/csv", `chaimi_${todayStr()}.csv`, "text/csv"),
      }
    );
  }
  renderRows($("account-rows"), rows);
}

const refreshCards = guarded(async () => {
  if (document.querySelector("#tab-settings.active")) await renderAccountCards();
});

/* ================= 设备 ================= */

async function openDevicesSheet() {
  const { devices } = await api("/api/v1/devices");
  openModal(`
    <h3>登录设备</h3>
    <p class="sheet-text">不认识的，或者手机丢了，点「下线」。</p>
    ${deviceRows(devices)}
  `);
  onEach("kick", async (id) => {
    await api(`/api/v1/devices/${id}`, { method: "DELETE" });
    showToast("已让这台设备下线");
    refreshCards();
    await openDevicesSheet();
  });
}

/* ================= 操作记录 ================= */

async function openActivitySheet(showAll) {
  let items = [];
  const loadMore = async () => {
    const page = await api(`/api/v1/changes?all=${showAll ? 1 : 0}&before=${items.at(-1)?.id || 0}`);
    items = items.concat(page.items);
    render(page.has_more);
  };
  const render = (hasMore) => {
    const html = `
      <h3>最近操作</h3>
      <div class="seg-control mb-8">
        <button type="button" class="seg-btn ${showAll ? "" : "active"}" data-all="">修改和删除</button>
        <button type="button" class="seg-btn ${showAll ? "active" : ""}" data-all="1">全部</button>
      </div>
      ${activityRows(items) || `<p class="sheet-text">还没有记录。从这一版开始，每次修改和删除都会记在这里。</p>`}
      ${hasMore ? `<button type="button" id="activity-more-btn" class="btn-outline full-width mt-12">加载更早的</button>` : ""}`;
    openModal(html, { name: `activity-${showAll}` });
    document.querySelectorAll("[data-all]").forEach((btn) => {
      btn.onclick = guarded(() => openActivitySheet(Boolean(btn.dataset.all)));
    });
    onEach("undo", async (id) => {
      await post(`/changes/${id}/undo`);
      showToast("已恢复到这次操作之前");
      ledgerChanged();
      await openActivitySheet(showAll);
    });
    onEach("expand", async (id) => {
      items = await expandActivity(items, Number(id));
      render(hasMore);
    });
    if (hasMore) $("activity-more-btn").onclick = guarded(loadMore);
  };
  await loadMore();
}
