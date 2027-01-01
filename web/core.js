// 各页面共用的基础：状态、接口请求、轻提示、弹窗。

export const $ = (id) => document.getElementById(id);

// 浏览器可能还缓存着上一版的网页，和新脚本对不上时自动刷新一次，免得从主屏幕打开是白屏
if (!$("auth-screen") && !$("admin-shell") && !sessionStorage.getItem("jz_reloaded")) {
  sessionStorage.setItem("jz_reloaded", "1");
  location.reload();
}

export const state = {
  actor: null, // 我是谁：{ user_id, user_name, role, has_password }
  auth: null, // 登录方式与通行密钥状态：{ password_login, passkey_count, rp_id, webauthn }
  users: [],
  categories: [],
  ai: null, // 谁来识别截图、语音和一句话：见 /meta 的 ai.recognizer
};

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/** 服务器和账本统一用北京时间（UTC+8），手机在别的时区也按北京时间算今天/昨天。 */
export function todayStr(deltaDays = 0) {
  return new Date(Date.now() + (8 * 3600 + deltaDays * 86400) * 1000).toISOString().slice(0, 10);
}

/** 是不是从主屏幕图标打开的。iPhone 上它和 Safari 各存各的登录状态。 */
export function isStandalone() {
  return Boolean(navigator.standalone) || matchMedia("(display-mode: standalone)").matches;
}

/** duration 不给就按字数算，长的报错多留一会儿才读得完。返回这条提示，事情过去了可以提前 remove() */
export function showToast(msg, actionText = "", onAction = null, duration = Math.max(3200, msg.length * 110)) {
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
  return el;
}

/** 给按钮事件统一兜底：任何接口失败都要让人看到原因，而不是点了没反应。 */
export function guarded(fn) {
  return async (...args) => {
    try {
      return await fn(...args);
    } catch (err) {
      showToast(err.message || "操作失败，请重试");
    }
  };
}

/* ================= 接口请求 ================= */

export class AuthError extends Error {}

// 旧版把登录凭证存在 localStorage 里；现在只用 Cookie，网页脚本读不到，更安全。
// 升级后第一次打开时旧凭证先留着兜底，确认 Cookie 可用就删掉。
const LEGACY_TOKEN_KEY = "jz_auth_token";
let legacyToken = localStorage.getItem(LEGACY_TOKEN_KEY) || "";

function forgetLegacyToken() {
  legacyToken = "";
  localStorage.removeItem(LEGACY_TOKEN_KEY);
}

export async function retireLegacyToken() {
  if (!legacyToken) return;
  const resp = await fetch("/api/v1/meta").catch(() => null);
  if (resp?.ok) forgetLegacyToken();
}

// 上次看到的成员、分类这些，下次打开先拿来把页面画出来，不用等网络。没有账目，也没有登录凭证。
// 换了新版网页就不用旧的（网址里有版本号），免得内容对不上。
const LAST_META_KEY = "jz_last_meta";

export function rememberMeta(meta) {
  try {
    localStorage.setItem(LAST_META_KEY, JSON.stringify({ by: import.meta.url, meta }));
  } catch {
    // 存不下就算了，下次打开照旧等网络
  }
}

export function lastMeta() {
  try {
    const { by, meta } = JSON.parse(localStorage.getItem(LAST_META_KEY));
    return by === import.meta.url ? meta : null;
  } catch {
    return null;
  }
}

/** 这台设备上换人、退出或登录失效了：和上一个人有关的都不留 */
export function forgetAccount() {
  forgetLegacyToken();
  localStorage.removeItem(LAST_META_KEY);
}

async function request(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (legacyToken) headers["Authorization"] = `Bearer ${legacyToken}`;
  let resp;
  try {
    resp = await fetch(path, { ...options, headers });
  } catch {
    throw new Error("网络不通，请稍后重试");
  }
  if (resp.status === 401) {
    forgetAccount();
    document.dispatchEvent(new Event("signed-out")); // 记账页显示登录框，管理后台跳去登录
    throw new AuthError("请重新登录");
  }
  return resp;
}

export async function api(path, { json, ...options } = {}) {
  if (json !== undefined) {
    options.headers = { ...(options.headers || {}), "Content-Type": "application/json" };
    options.body = JSON.stringify(json);
  }
  const resp = await request(path, options);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `请求失败 (${resp.status})`);
  }
  return data;
}

/** iPhone 和 iPad。iPad 默认自称 Mac，靠能不能多点触控分辨。 */
const isAppleMobile = () =>
  /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);

function downloadFile(file) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(file);
  link.download = file.name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
}

/**
 * 下载文件。iPhone 主屏幕全屏模式下直接打开文件会没有返回键，所以那边用系统分享面板存到“文件”。
 * 别的设备一律直接下载：电脑和安卓的 Chrome 也说自己能分享，真分享 .zip、.md 时却会拒绝。
 */
export async function saveFile(path, filename, type) {
  const resp = await request(path);
  if (!resp.ok) {
    const data = await resp.json().catch(() => ({}));
    throw new Error(data.error || `下载失败 (${resp.status})`);
  }
  const file = new File([await resp.blob()], filename, { type });
  if (!isAppleMobile() || !navigator.canShare?.({ files: [file] })) {
    downloadFile(file);
    return;
  }
  const share = (onBlocked) =>
    navigator.share({ files: [file] }).catch((err) => {
      if (err.name === "AbortError") return;
      if (err.name !== "NotAllowedError") throw err;
      onBlocked();
    });
  // 文件大、下载久了，系统会忘记这是用户点出来的，需要再点一下；还是不让分享就直接下载，不能反复弹同一条
  await share(() => showToast("文件准备好了", "保存", guarded(() => share(() => downloadFile(file))), 60000));
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // 用 IP 访问时不是 HTTPS，浏览器不给剪贴板接口，退回老办法
    const box = document.createElement("textarea");
    box.value = text;
    box.className = "sr-only";
    document.body.append(box);
    box.select();
    const ok = document.execCommand("copy");
    box.remove();
    return ok;
  }
}

/* ================= 弹窗 ================= */

/** 现在开着的是不是叫这个名字的弹窗 */
export const isModalOpen = (name) => Boolean(name) && $("modal-sheet").dataset.name === name;

/**
 * name：给弹窗起个名字，同一个弹窗重画时还停在原来滚到的地方，如往下翻出更早的、处理完其中一行。
 * sticky：点空白处或按 Esc 不会关，用在关掉就找不回来的内容上，如只显示一次的密钥
 */
export function openModal(innerHtml, { name = "", sticky = false } = {}) {
  const sheet = $("modal-sheet");
  const place = isModalOpen(name) ? sheet.scrollTop : 0;
  sheet.style.cssText = "";
  sheet.innerHTML = innerHtml;
  sheet.dataset.name = name;
  sheet.scrollTop = place;
  $("modal-backdrop").classList.remove("hidden");
  $("modal-backdrop").classList.toggle("is-sticky", sticky);
}

export function closeModal() {
  $("modal-backdrop").classList.add("hidden");
  $("modal-sheet").innerHTML = "";
  $("modal-sheet").dataset.name = "";
}

const dismiss = () => $("modal-backdrop").classList.contains("is-sticky") || closeModal();
$("modal-backdrop").addEventListener("click", (e) => {
  if (e.target === $("modal-backdrop")) dismiss();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") dismiss();
});

/* 手机上弹窗从底下升起来，在最上面按住往下拉就跟着手指收回去 */
{
  const sheet = $("modal-sheet");
  const ENOUGH = 90; // 拉过这么多像素松手就关，不到就弹回去
  let from = null; // 手指从哪里开始拉的，null 是没在拉
  let pulled = 0;

  sheet.addEventListener("touchstart", (e) => {
    let inside = e.target.closest("input, textarea, select, audio"); // 在输入框或语音进度条里拖不触发下拉关弹窗
    for (let el = e.target; el && !inside; el = el === sheet ? null : el.parentElement) inside = el.scrollTop > 0; // 还没翻到顶
    from = inside || e.touches.length > 1 ? null : e.touches[0].clientY;
    pulled = 0;
  }, { passive: true });

  sheet.addEventListener("touchmove", (e) => {
    if (from === null) return;
    pulled = e.touches[0].clientY - from;
    if (pulled <= 0 && !sheet.style.transform) return void (from = null); // 往上推是翻内容
    e.preventDefault();
    sheet.style.transition = "none";
    sheet.style.transform = `translateY(${Math.max(0, pulled)}px)`;
  }, { passive: false });

  const release = () => {
    if (from === null || !sheet.style.transform) return;
    from = null;
    sheet.style.transition = "transform 0.18s ease-out";
    if (pulled > ENOUGH && !$("modal-backdrop").classList.contains("is-sticky")) {
      sheet.style.transform = "translateY(100%)";
      setTimeout(dismiss, 160);
    } else {
      sheet.style.transform = "translateY(0)";
      setTimeout(() => (sheet.style.cssText = ""), 200);
    }
  };
  sheet.addEventListener("touchend", release);
  sheet.addEventListener("touchcancel", release);
}
