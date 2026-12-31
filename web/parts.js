// 几个页面都要用的部分：时间和账单的说法、撤销、密码框、退出登录、服务器状况、设备列表、操作记录。

import { $, api, escapeHtml, forgetLegacyToken, guarded, showToast, state, todayStr } from "./core.js";

export const DAY_MS = 86400000;

export const post = (path, json = {}) => api(`/api/v1${path}`, { method: "POST", json });

/* ================= 时间 ================= */

/** 服务器给的时间都是北京时间，手机在别的时区也要按北京时间算是哪一天。 */
const serverToday = () => todayStr();

/** 从服务器时间到现在过了多少毫秒 */
export const elapsed = (text) => Date.now() - new Date(`${text.replace(" ", "T")}+08:00`);

/** 2026-12-26 14:03:00 -> 今天 14:03 / 昨天 14:03 / 12-20 14:03 / 2025-12-20 */
export function when(text) {
  if (!text) return "";
  const today = serverToday();
  const days = (new Date(today) - new Date(text.slice(0, 10))) / DAY_MS;
  const day = { [-1]: "明天", 0: "今天", 1: "昨天" }[days];
  if (day) return `${day} ${text.slice(11, 16)}`;
  return text.slice(0, 4) === today.slice(0, 4) ? text.slice(5, 16) : text.slice(0, 10);
}

/** 设备和密钥的使用时间只精确到十分钟，刚用过的不必报出几点几分 */
export const lastUsed = (text) => (elapsed(text) < 15 * 60000 ? "刚刚用过" : `${when(text)} 用过`);
/** 旧版登录的设备没有记使用时间 */
export const deviceSeen = (d) => (d.last_seen_at ? lastUsed(d.last_seen_at) : `${when(d.created_at)} 登录`);

/* ================= 账单和按钮 ================= */

export const yuan = (n) => `¥${Number(n).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

/** 一笔账叫什么：备注最具体，其次是商户 */
export const billName = (e) => e.note || e.merchant || e.category_name;

/** 一单里有几类商品、拆成几笔记的，说明这笔出自多少钱的一单。没拆过、或者只剩这一笔的是空的 */
export const orderNote = (e) => (e.order_yuan && e.order_yuan !== e.paid_yuan ? `拆自 ${yuan(e.order_yuan)}` : "");

/** 账单有变动：记账页会跟着刷新当前这一页、待核对的数字，还有正开着的识别记录 */
export const ledgerChanged = () => document.dispatchEvent(new Event("ledger-changed"));

/** 说一声做完了什么，带一个“撤销”，把这次操作整个恢复回去。after 是撤销之后还要做的事 */
export function offerUndo(text, batch, after = () => {}) {
  const undo = guarded(async () => {
    await post(`/changes/${batch}/undo`);
    showToast("已撤销");
    ledgerChanged();
    await after();
  });
  showToast(text, batch ? "撤销" : "", undo, 8000);
}

/** 弹窗里 data-do 标着这个名字的按钮，点了执行 fn(data-id, 按钮) */
export function onEach(name, fn) {
  $("modal-sheet").querySelectorAll(`[data-do=${name}]`).forEach((btn) => {
    btn.onclick = guarded(() => fn(btn.dataset.id, btn));
  });
}

/* ================= 密码框 ================= */

/* 旁边的“显示”按钮：手机上打密码容易错，比要求输两遍省事 */
export const passwordInput = (attrs) => `
  <div class="password-wrap">
    <input type="password" ${attrs} />
    <button type="button" class="reveal-btn">显示</button>
  </div>`;

document.addEventListener("click", (e) => {
  if (!e.target.matches(".reveal-btn")) return;
  const input = e.target.previousElementSibling;
  input.type = input.type === "password" ? "text" : "password";
  e.target.textContent = input.type === "password" ? "显示" : "隐藏";
});

/* ================= 退出登录 ================= */

export async function signOut() {
  const { user_name: name, has_password: hasPassword, role } = state.actor;
  const pwOn = state.auth ? Boolean(state.auth.password_login) : true;
  const hasPasskey = (state.auth?.passkey_count || 0) > 0;
  const wayBack = role === "admin" ? "要用服务器启动日志里的首次设置口令（或命令行生成链接）才能再登录" : "要等管理员发链接才能再登录";
  let ask;
  if (!pwOn) {
    ask = hasPasskey ? "退出后，再打开用通行密钥即可登录。" : `「${name}」还没有绑定通行密钥，退出后${wayBack}。`;
  } else if (hasPasskey && hasPassword) {
    ask = "退出后，再打开可用通行密钥或密码登录。";
  } else if (hasPasskey) {
    ask = "退出后，再打开用通行密钥即可登录。";
  } else if (hasPassword) {
    ask = "退出后，再打开需要输入名字和密码。";
  } else {
    ask = `「${name}」还没有设密码或绑定通行密钥，退出后${wayBack}。`;
  }
  if (!window.confirm(ask)) return;
  await post("/auth/logout");
  forgetLegacyToken();
  location.replace("/");
}

/* ================= 服务器状况 ================= */

/** 要管理员处理的问题。手机设置页的入口只提醒第一件，管理后台首页全部列出。section 是后台里对应的栏目。 */
export function adminProblems(backup, ai, review) {
  const found = ai.problems.map((p) => ({ section: "ai", text: `AI 配置有问题：${p}` }));
  if (backup.error) found.unshift({ section: "backup", text: `上次备份失败：${backup.error}` });
  else if (backup.last_at && isBackupLate(backup))
    found.unshift({ section: "backup", text: `${when(backup.last_at)} 之后没有再备份成` });
  if (review.problem) found.push({ section: "ai", text: review.problem });
  return found;
}

/** 过了该备份的日子一整天还没有新的，才算没备份成。自己关掉了自动备份的不提醒 */
const isBackupLate = ({ last_at: lastAt, schedule }) =>
  schedule?.enabled && elapsed(lastAt) > (schedule.interval_days + 1) * DAY_MS;

/** 自动备份的安排，写成一句话 */
export const describeSchedule = ({ enabled, interval_days: days, hour }) =>
  enabled ? `${days === 1 ? "每天" : `每 ${days} 天`} ${String(hour).padStart(2, "0")}:00 后自动备份` : "自动备份已关闭";

/** 现在由谁识别截图、语音和一句话 */
export function describeAi({ recognizer, models, assistant }) {
  if (recognizer === "none") return "没有接 AI，截图、语音和一句话的入口已收起，手动记账不受影响";
  if (recognizer === "assistant") return `没有配 AI 模型，截图、语音和一句话交给助理「${assistant.name}」识别`;
  const [main, spare] = models.map((m) => m.model);
  const standIns = [spare && `换 ${spare}`, assistant.enabled && `交给助理「${assistant.name}」`].filter(Boolean);
  return `截图、语音和一句话由 ${main} 识别${standIns.length ? `；它出错时${standIns.join("，再不行就")}` : ""}`;
}

/* ================= 设备列表、操作记录 ================= */

// 按钮只标明要做什么（data-do）和对象（data-id），具体怎么做由各自的页面决定

export const passkeyRows = (passkeys) =>
  passkeys
    .map(
      (p) => `
      <div class="rule-row">
        <div class="row-main">
          <strong>${escapeHtml(p.label)}</strong>${p.backed_up ? ` <span class="mini-tag">云同步</span>` : ""}
          <div class="hint-text">${p.last_used_at ? lastUsed(p.last_used_at) : `${when(p.created_at)} 绑定`}</div>
        </div>
        <button type="button" class="btn-mini danger" data-do="delete-passkey" data-id="${p.id}">删除</button>
      </div>`
    )
    .join("");

export const deviceRows = (devices) =>
  devices
    .map(
      (d) => `
      <div class="rule-row">
        <div>
          <strong>${escapeHtml(d.device)}</strong>${d.current ? ` <span class="mini-tag">本机</span>` : ""}
          <div class="hint-text">${deviceSeen(d)}</div>
        </div>
        ${d.current ? "" : `<button type="button" class="btn-mini danger" data-do="kick" data-id="${d.id}">下线</button>`}
      </div>`
    )
    .join("");

export const activityRows = (items) =>
  items
    .map(
      (it) => `
      <div class="activity-row">
        <div class="activity-main">
          <strong>${escapeHtml(it.title)}</strong>
          ${it.lines.map((l) => `<div class="activity-line">${escapeHtml(l)}</div>`).join("")}
          ${it.more_lines ? `<button type="button" class="link-btn activity-line" data-do="expand" data-id="${it.id}">还有 ${it.more_lines} 条，全部展开</button>` : ""}
          <div class="hint-text">${escapeHtml(it.actor_name)} · ${when(it.at)}</div>
        </div>
        ${it.undone ? `<span class="mini-tag">已恢复</span>` : ""}
        ${it.can_undo ? `<button type="button" class="btn-mini" data-do="undo" data-id="${it.id}">${/^(记了|挂起|恢复|导入)/.test(it.title) ? "撤销" : "恢复"}</button>` : ""}
      </div>`
    )
    .join("");

/** 把某一条换成带全部明细的 */
export async function expandActivity(items, id) {
  const { item } = await api(`/api/v1/changes/${id}`);
  return items.map((it) => (it.id === item.id ? item : it));
}
