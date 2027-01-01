// 登录页，以及设置页里和自己账号有关的部分：通行密钥、密码（仅开启密码登录时显示）、设备、最近操作。成员、密钥、备份在管理后台，见 admin.js。

import {
  $,
  api,
  closeModal,
  copyText,
  escapeHtml,
  forgetAccount,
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
  passkeyRows,
  passwordInput,
  post,
  signOut,
} from "./parts.js";
import {
  browserSupportsPasskey,
  createPasskeyCredential,
  getPasskeyAssertion,
  isWeChatBrowser,
} from "./passkey.js";

/* ================= 登录页：登录 / 首次设置 / 打开一次性链接 ================= */

const NEW_PASSWORD_HINT = "设一个密码，至少 8 位";
let authMode = "login"; // login | setup | invite
let inviteToken = "";
let activePasswordLogin = true;
let authStatus = { needs_setup: false, password_login: true, has_passkeys: false, webauthn: { available: false, reason: "" } };

const canUsePasskeyHere = (webauthn) => Boolean(webauthn?.available) && browserSupportsPasskey() && !isWeChatBrowser();

function passkeyUnavailableReason(webauthn, forInvite = false) {
  if (isWeChatBrowser()) {
    return forInvite
      ? "微信内置浏览器无法创建系统通行密钥。请点右上角「…」，选择在 Safari 或系统浏览器中打开（当前链接未消耗，切换后依然有效）。"
      : "微信内置浏览器无法调用系统通行密钥。请点右上角「…」，选择在 Safari 或系统浏览器中打开。";
  }
  if (!browserSupportsPasskey()) {
    return "当前浏览器或网址不支持通行密钥，请通过受信任的 HTTPS 域名并用 Safari、Chrome 或 Edge 打开。";
  }
  return webauthn?.reason || "当前访问地址不支持通行密钥，请改用 HTTPS 域名访问。";
}

function finishSignInRedirect(welcomeKind = "") {
  forgetAccount();
  if (welcomeKind && !isStandalone()) sessionStorage.setItem("jz_welcome", welcomeKind);
  const next = new URLSearchParams(location.search).get("next") || "";
  // 只回这两处，都是自己的页面。别的一律不认，免得有人拿登录页把人带去别的网站
  if (next === "admin") location.replace("/admin");
  else location.replace(next.startsWith("/oauth/authorize?") ? next : "/");
}

function renderAuth(mode, { sub, name = "", error = "", passwordLogin = authStatus.password_login, webauthn = authStatus.webauthn }) {
  authMode = mode;
  const pwOn = Boolean(passwordLogin);
  activePasswordLogin = pwOn;
  const pkReady = canUsePasskeyHere(webauthn);
  const showPasskeyLogin = mode === "login" && (!pwOn || (pkReady && authStatus.has_passkeys));
  const showPasswordInputs = pwOn;
  const blockedWithoutPassword = !pwOn && !pkReady;

  $("app-shell").classList.add("hidden");
  $("auth-screen").classList.remove("hidden");
  $("auth-mode-badge").textContent = {
    login: "CHAIMI · 账本登录",
    setup: "CHAIMI · 首次初始化",
    invite: "CHAIMI · 成员绑定",
  }[mode];
  $("auth-sub").textContent = sub;

  // 微信内点开链接或未走 HTTPS 域名、且已关闭密码登录时，直接给出明确指引
  $("auth-wechat-tip").classList.toggle("hidden", !blockedWithoutPassword);
  $("auth-wechat-tip").textContent = blockedWithoutPassword ? passkeyUnavailableReason(webauthn, mode === "invite") : "";

  // 登录页顶部的「使用通行密钥登录」主按钮
  $("auth-passkey-box").classList.toggle("hidden", !showPasskeyLogin || blockedWithoutPassword);
  $("auth-passkey-btn").innerHTML = `${UI_ICONS.passkey}<span>使用通行密钥登录</span>`;
  $("auth-passkey-btn").disabled = false;
  $("auth-divider").classList.toggle("hidden", !(showPasskeyLogin && showPasswordInputs));

  // 首次设置口令
  $("auth-code").classList.toggle("hidden", mode !== "setup" || blockedWithoutPassword);
  $("auth-code").required = mode === "setup" && !blockedWithoutPassword;

  // 名字输入框：仅通行密钥的日常登录不需要填名字，由系统钥匙串自动识别身份
  const needName = !(mode === "login" && !pwOn) && !blockedWithoutPassword;
  const wasInviteName = $("auth-name").readOnly;
  $("auth-name").classList.toggle("hidden", !needName);
  $("auth-name").required = needName;
  $("auth-name").readOnly = mode === "invite";
  if (name) $("auth-name").value = name;
  else if (mode !== "invite" && wasInviteName) $("auth-name").value = "";

  // 密码输入框：关闭密码登录时彻底隐藏、不参与校验；切换模式时清空并收起明文显示
  $("auth-password-box").classList.toggle("hidden", !showPasswordInputs);
  $("auth-password").required = showPasswordInputs;
  $("auth-password").value = "";
  $("auth-password").type = "password";
  const revealBtn = $("auth-password-box").querySelector(".reveal-btn");
  if (revealBtn) revealBtn.textContent = "显示";
  $("auth-password").autocomplete = mode === "login" ? "current-password" : "new-password";
  $("auth-password").placeholder = mode === "login" ? "密码" : NEW_PASSWORD_HINT;

  // 主提交按钮：关闭密码登录时，login 页只留上面的通行密钥按钮；setup / invite 页提交即绑定通行密钥
  const showSubmit = (pwOn || mode !== "login") && !blockedWithoutPassword;
  $("auth-submit-btn").classList.toggle("hidden", !showSubmit);
  $("auth-submit-btn").disabled = false;
  $("auth-submit-btn").textContent = pwOn
    ? { login: "登录", setup: "完成设置", invite: "设好密码，进入账本" }[mode]
    : { login: "使用通行密钥登录", setup: "创建通行密钥，完成设置", invite: "绑定通行密钥，进入账本" }[mode];

  // 兼容模式下，首次设置和邀请页也允许不设密码、直接绑定通行密钥
  const showAltPasskey = pwOn && pkReady && (mode === "setup" || mode === "invite");
  $("auth-passkey-alt-btn").classList.toggle("hidden", !showAltPasskey);
  $("auth-passkey-alt-btn").disabled = false;

  $("auth-error").textContent = error;
  $("auth-help").textContent = {
    login: pwOn
      ? "没有登录凭证或忘了密码，请管理员发个链接给你"
      : "新设备登录可用已绑定的手机扫码，或请管理员发一条绑定链接",
    setup: "口令在服务器的启动日志里（docker compose logs 可以看到），每次启动都会换",
    invite: pwOn ? "以后换手机或重新登录，都用这次设好的方式" : "私钥保存在你设备的系统钥匙串里，服务器只保存公钥",
  }[mode];

  const canSwitchSetup = mode !== "invite" && Boolean(authStatus.needs_setup);
  $("auth-switch-btn").classList.toggle("hidden", !canSwitchSetup);
  $("auth-switch-btn").textContent =
    mode === "setup" ? (pwOn ? "已经有凭证了，直接登录" : "已绑通行密钥，直接登录") : "首次设置管理员";
}

const renderLogin = (error = "") =>
  renderAuth("login", {
    sub: authStatus.password_login
      ? authStatus.has_passkeys && canUsePasskeyHere(authStatus.webauthn)
        ? "支持通行密钥一键登录，或用名字和密码登录"
        : "用名字和密码登录，之后本机长期免登录"
      : "点下方按钮，用面容、指纹或设备锁屏验证登录",
    error,
  });

const renderSetup = (error = "") =>
  renderAuth("setup", {
    sub: authStatus.password_login ? "还没有管理员，先来设置一位" : "还没有管理员，输入口令和名字绑定通行密钥",
    error,
  });

async function showSignIn(error = "") {
  closeModal();
  const status = await fetch("/api/v1/auth/status").then((r) => r.json()).catch(() => null);
  if (status && typeof status.needs_setup === "boolean") authStatus = status;
  if (authStatus.needs_setup && !error) renderSetup();
  else renderLogin(error);
}

// 几个请求会同时发现登录失效，只认第一次：再画一遍会把刚填的密码清掉。登录成功后整页会重新打开
document.addEventListener("signed-out", () => showSignIn(), { once: true });
$("auth-switch-btn").onclick = () => (authMode === "setup" ? renderLogin() : renderSetup());

/** 地址里带着一次性邀请/绑定链接时接管页面。返回是否已接管。 */
export async function openInviteLink() {
  inviteToken = new URLSearchParams(location.hash.slice(1)).get("invite") || "";
  if (!inviteToken) return false;
  try {
    const [status, invite] = await Promise.all([
      fetch("/api/v1/auth/status").then((r) => r.json()).catch(() => null),
      post("/auth/invite", { token: inviteToken }),
    ]);
    if (status && typeof status.needs_setup === "boolean") authStatus = status;
    const pwOn = Boolean(invite.password_login); // 给自己另一台设备的链接只能绑通行密钥，这里就是 false
    const sub = pwOn
      ? invite.is_new
        ? `欢迎，${invite.name}。设好登录凭证就能一起记账`
        : `${invite.name}，请设置新的登录凭证`
      : invite.is_new
        ? `欢迎，${invite.name}。绑定通行密钥就能一起记账`
        : `${invite.name}，请为当前设备绑定通行密钥`;
    renderAuth("invite", { sub, name: invite.name, passwordLogin: pwOn, webauthn: invite.webauthn });
    return true;
  } catch (err) {
    inviteToken = "";
    history.replaceState(null, "", location.pathname + location.search);
    const metaResp = await fetch("/api/v1/meta").catch(() => null);
    if (metaResp?.ok) {
      showToast(err.message || "这个链接已经失效");
      return false;
    }
    await showSignIn(err.message);
    return true;
  }
}
window.addEventListener("hashchange", () => location.reload());

async function runUnauthPasskeyRegister() {
  if (authMode === "setup") {
    if (!$("auth-code").value.trim()) throw new Error("请先填写首次设置口令");
    if (!$("auth-name").value.trim()) throw new Error("请先填写你的名字");
  }
  const payload =
    authMode === "invite"
      ? { token: inviteToken }
      : { code: $("auth-code").value, name: $("auth-name").value };
  const { options } = await post("/auth/passkey/register/begin", payload);
  const credential = await createPasskeyCredential(options);
  await post("/auth/passkey/register/finish", {
    mode: authMode,
    token: authMode === "invite" ? inviteToken : "",
    credential,
    home_screen: isStandalone(),
  });
  finishSignInRedirect("passkey");
}

async function runPasskeyLogin() {
  $("auth-passkey-btn").disabled = true;
  $("auth-error").textContent = "";
  try {
    const { options } = await post("/auth/passkey/login/begin");
    const credential = await getPasskeyAssertion(options);
    await post("/auth/passkey/login/finish", { credential, home_screen: isStandalone() });
    finishSignInRedirect();
  } catch (err) {
    $("auth-passkey-btn").disabled = false;
    $("auth-error").textContent = err.message;
  }
}

$("auth-passkey-btn").onclick = runPasskeyLogin;

$("auth-passkey-alt-btn").onclick = async () => {
  $("auth-passkey-alt-btn").disabled = true;
  $("auth-submit-btn").disabled = true;
  $("auth-error").textContent = "";
  try {
    await runUnauthPasskeyRegister();
  } catch (err) {
    $("auth-passkey-alt-btn").disabled = false;
    $("auth-submit-btn").disabled = false;
    $("auth-error").textContent = err.message;
  }
};

$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("auth-submit-btn").disabled = true;
  $("auth-passkey-alt-btn").disabled = true;
  $("auth-error").textContent = "";
  try {
    if (!activePasswordLogin) {
      if (authMode === "login") {
        await runPasskeyLogin();
      } else {
        await runUnauthPasskeyRegister();
      }
      return;
    }
    const path = { login: "/auth/login", setup: "/auth/setup", invite: "/auth/invite/accept" }[authMode];
    await post(path, {
      code: $("auth-code").value,
      token: inviteToken,
      name: $("auth-name").value,
      password: $("auth-password").value,
      home_screen: isStandalone(),
    });
    finishSignInRedirect(authMode !== "login" ? "password" : "");
  } catch (err) {
    $("auth-submit-btn").disabled = false;
    $("auth-passkey-alt-btn").disabled = false;
    $("auth-error").textContent = err.message;
  }
});

$("sign-out-btn").onclick = guarded(signOut);

/** 刚在浏览器里设好凭证：提醒放到主屏幕，并说明那边第一次打开怎么登。 */
function showHomeScreenTip() {
  const kind = sessionStorage.getItem("jz_welcome");
  if (!kind) return false;
  sessionStorage.removeItem("jz_welcome");
  if (!/iPhone|iPad|Android/.test(navigator.userAgent)) return false;
  const inWeChat = isWeChatBrowser();
  const byPasskey = kind === "passkey" || !state.auth?.password_login;
  openModal(`
    <h3>${byPasskey ? "通行密钥绑好了" : "密码设好了"}</h3>
    <p class="sheet-text">建议把账本放到手机主屏幕，用起来和 App 一样：</p>
    <ol class="sheet-steps">
      ${inWeChat ? "<li>点右上角「…」，选择用浏览器打开（iPhone 请用 Safari）</li>" : ""}
      <li>点浏览器的「分享」按钮，选「添加到主屏幕」</li>
      <li>${
        byPasskey
          ? "从主屏幕打开，点一下「使用通行密钥登录」刷脸或指纹即可。主屏幕图标和浏览器各记各的登录状态，只有第一次需要点一下"
          : "从主屏幕打开，再登录一次。主屏幕图标和浏览器各记各的登录状态，只有第一次需要"
      }</li>
    </ol>
    <button type="button" id="tip-ok-btn" class="btn-primary full-width">知道了</button>
  `);
  $("tip-ok-btn").onclick = closeModal;
  return true;
}

/** 打开账本后的提醒：已关闭密码登录但还没绑通行密钥时提醒绑定；兼容模式下旧设备没设任何凭证的每天提醒一次。 */
export function showStartupTips() {
  if (showHomeScreenTip()) return;
  const pwOn = Boolean(state.auth?.password_login);
  const pkCount = state.auth?.passkey_count || 0;
  if (!pwOn) {
    if (pkCount > 0) return;
    if (localStorage.getItem("jz_passkey_reminded_on") === todayStr()) return;
    localStorage.setItem("jz_passkey_reminded_on", todayStr());
    guarded(openPasskeysSheet)();
    return;
  }
  if (state.actor.has_password || pkCount > 0) return;
  if (localStorage.getItem("jz_password_reminded_on") === todayStr()) return;
  localStorage.setItem("jz_password_reminded_on", todayStr());
  openPasswordSheet();
}

/* ================= 通行密钥与密码弹窗 ================= */

async function openPasskeysSheet() {
  const { passkeys } = await api("/api/v1/passkeys");
  if (state.auth) state.auth.passkey_count = passkeys.length;
  const pwOn = Boolean(state.auth?.password_login);
  const canAddHere = canUsePasskeyHere(state.auth?.webauthn);
  // 链接用的就是当前地址：这个地址本身用不了通行密钥的话，发到别的设备上也绑不了
  const canLink = Boolean(state.auth?.webauthn?.available);

  openModal(
    `
    <h3>通行密钥</h3>
    <p class="sheet-text">${
      !pwOn && !passkeys.length
        ? "账本已关闭密码登录，请尽快绑定通行密钥，否则退出或换手机后无法自行登录。"
        : "私钥保存在设备的系统钥匙串里，免输名字和密码，刷脸或按指纹即可登录。"
    }</p>
    ${passkeyRows(passkeys) || `<p class="hint-text mb-8">还没有绑定通行密钥。</p>`}
    ${
      canAddHere
        ? ""
        : `<div class="auth-notice mt-12">${escapeHtml(passkeyUnavailableReason(state.auth?.webauthn))}</div>`
    }
    ${
      canLink
        ? `<div class="btn-row mt-12">
      ${canAddHere ? `<button type="button" id="pk-add-btn" class="btn-primary" style="flex:1;">在本机添加通行密钥</button>` : ""}
      <button type="button" id="pk-link-btn" class="btn-outline" ${canAddHere ? "" : 'style="flex:1;"'}>给其他设备生成链接</button>
    </div>`
        : ""
    }
    `,
    { name: "my-passkeys" }
  );

  if (canAddHere) {
    $("pk-add-btn").onclick = guarded(async () => {
      const btn = $("pk-add-btn");
      btn.disabled = true;
      btn.textContent = "请验证设备…";
      try {
        const { options } = await post("/passkeys/register/begin");
        const credential = await createPasskeyCredential(options);
        await post("/passkeys/register/finish", { credential, home_screen: isStandalone() });
        showToast("通行密钥已绑定");
        await openPasskeysSheet();
        await refreshCards();
      } finally {
        if ($("pk-add-btn")) {
          $("pk-add-btn").disabled = false;
          $("pk-add-btn").textContent = "在本机添加通行密钥";
        }
      }
    });
  }

  if (canLink) $("pk-link-btn").onclick = guarded(async () => {
    const { token, name } = await post("/passkeys/link");
    const url = `${location.origin}/#invite=${token}`;
    openModal(`
      <h3>给「${escapeHtml(name)}」的其他设备绑定</h3>
      <p class="sheet-text">在另一台电脑或手机的系统浏览器里打开这条一次性链接（24 小时内有效），即可为那台设备加绑一把通行密钥，不影响当前手机。</p>
      <div class="copy-box">${escapeHtml(url)}</div>
      <div class="btn-row">
        <button type="button" id="self-link-copy-btn" class="btn-primary" style="flex:1;">复制链接</button>
        ${navigator.share ? `<button type="button" id="self-link-share-btn" class="btn-outline">发送…</button>` : ""}
        <button type="button" id="self-link-back-btn" class="btn-outline">返回</button>
      </div>
    `);
    $("self-link-copy-btn").onclick = guarded(async () => {
      showToast((await copyText(url)) ? "链接已复制" : "复制不了，请选中后手动复制");
    });
    if (navigator.share) {
      $("self-link-share-btn").onclick = () => navigator.share({ title: "柴米记账 · 绑定新设备", url }).catch(() => {});
    }
    $("self-link-back-btn").onclick = guarded(openPasskeysSheet);
  });

  onEach("delete-passkey", async (id) => {
    const isLast = passkeys.length <= 1 && (!pwOn || !state.actor.has_password);
    const ask = isLast
      ? "这是你当前唯一的登录凭证，删除后退出将无法自行登录（需管理员重发链接）。确定删除吗？"
      : "删除这把通行密钥？删掉后对应的设备钥匙串不能再用它登录。";
    if (!window.confirm(ask)) return;
    await api(`/api/v1/passkeys/${id}`, { method: "DELETE" });
    showToast("已删除这把通行密钥");
    await openPasskeysSheet();
    await refreshCards();
  });
}

function openPasswordSheet() {
  if (!state.auth?.password_login) return;
  const { user_name: name, has_password: hasPassword } = state.actor;
  openModal(`
    <h3>${hasPassword ? "修改密码" : `给「${escapeHtml(name)}」设个密码`}</h3>
    <p class="sheet-text">${
      hasPassword ? "改好后，其他登录着的设备都会退出。" : "设好后换手机或重新登录，可用名字和密码登录。"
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
      if (!$("pw-error")) return showToast(err.message);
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
  const pwOn = Boolean(state.auth?.password_login);
  const pkCount = state.auth?.passkey_count || 0;
  const webauthnOk = canUsePasskeyHere(state.auth?.webauthn);
  $("current-actor-role").textContent = isAdmin ? "管理员" : "成员";

  const { devices } = await api("/api/v1/devices");
  const rows = [];

  if (!pwOn || pkCount > 0 || webauthnOk) {
    rows.push({
      title: "通行密钥",
      hint: pkCount
        ? `已绑定 ${pkCount} 把，刷脸或指纹免密登录`
        : !pwOn
          ? "还没有绑定，退出或换设备后会登不上"
          : "绑定后免输名字和密码，刷脸或指纹直接登录",
      icon: UI_ICONS.passkey,
      alert: !pwOn && pkCount === 0,
      open: openPasskeysSheet,
    });
  }

  // 关闭密码登录时，彻底不展示任何密码设置/修改入口
  if (pwOn) {
    rows.push(
      me.has_password
        ? { title: "修改密码", hint: "改好后其他设备都会退出", icon: UI_ICONS.lock, open: openPasswordSheet }
        : pkCount > 0
          ? { title: "设置备用密码", hint: "已绑通行密钥，可不设", icon: UI_ICONS.lock, open: openPasswordSheet }
          : { title: "设置密码", hint: "还没有设，换手机后会登不上", icon: UI_ICONS.lock, alert: true, open: openPasswordSheet }
    );
  }

  rows.push(
    { title: "登录设备", hint: `登录着 ${devices.length} 台`, icon: UI_ICONS.devices, open: openDevicesSheet },
    { title: "最近操作", hint: "谁改了什么，改错了可以恢复", icon: UI_ICONS.history, open: () => openActivitySheet(false) }
  );

  if (isAdmin) {
    const [backup, review] = await Promise.all([
      api("/api/v1/backups").catch((err) => ({ error: err.message })),
      api("/api/v1/review").catch(() => ({})), // 读不到就先不提醒，别的照常显示
    ]);
    const [problem] = adminProblems(backup, state.ai, review);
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
