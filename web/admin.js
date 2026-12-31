// 管理后台：概览（运转全景在这一栏）、支出统计、分类与归类、成员与设备、AI 与助理、备份与恢复、导入账单、操作记录。主要在电脑上用，手机也能打开。
//
// 每一栏是一个返回 HTML 的函数，只读 state；按钮和下拉框用 data-do / data-change 标明动作，统一在 ACTIONS 里处理。
// 改动之后一律 refresh()：重新取数据、重画当前栏目，不去猜页面上哪里要跟着变。

import { RULES_ACTIONS, loadAdminRules, renderAdminRules } from "./admin-rules.js";
import { STATS_ACTIONS, loadAdminStats, renderAdminStats } from "./admin-stats.js";
import {
  $,
  api,
  closeModal,
  copyText,
  escapeHtml,
  guarded,
  isStandalone,
  openModal,
  retireLegacyToken,
  saveFile,
  showToast,
  state,
  todayStr,
} from "./core.js";
import { FLOW_ACTIONS, closeFlow, renderFlow, showFlow } from "./flow.js";
import { UI_ICONS } from "./icons.js";
import {
  DAY_MS,
  activityRows,
  adminProblems,
  describeAi,
  describeSchedule,
  deviceRows,
  deviceSeen,
  elapsed,
  expandActivity,
  lastUsed,
  offerUndo,
  passkeyRows,
  passwordInput,
  post,
  signOut,
  when,
  yuan,
} from "./parts.js";
import { browserSupportsPasskey, createPasskeyCredential, isWeChatBrowser } from "./passkey.js";

const BACKUPS_SHOWN = 8;

Object.assign(state, {
  members: [],
  invites: [],
  devices: [],
  passkeys: [],
  memberAuth: null,
  keys: [],
  models: null, // { slots: { main, fallback }, problems, saved, env_available }
  review: null, // 每晚复核：{ by, time, last, error, running, assistants, problem }，last 是识别模型的，助理各记各的
  modelTests: {}, // main / fallback -> 最近一次“测试连接”的结果
  backup: null,
  showAllBackups: false,
  toReview: [],
  jobs: [],
  recent: [],
  log: { show: "", by: "", items: null, hasMore: false }, // items 是 null 表示还没翻过
  importing: null, // 选好了还没导入的文件：{ name, data, choices, preview }
  imported: "", // 刚导入完说的那句话
});

/* ================= 取数据 ================= */

async function loadState() {
  const noBackupInfo = (err) => ({
    error: err.message,
    last_at: "",
    count: 0,
    files: [],
    copied_at: "",
    schedule: null,
    storage: null,
  });
  const get = (path) => api(`/api/v1${path}`);
  const [meta, people, { devices }, { passkeys }, { keys }, models, review, backup, queue, inbox, activity] = await Promise.all([
    get("/meta"),
    get("/members"),
    get("/devices?all=1"),
    get("/passkeys?all=1"),
    get("/keys"),
    get("/ai"),
    get("/review"),
    get("/backups").catch(noBackupInfo), // 磁盘出了问题时，正要靠这个页面看到原因
    get("/review-queue"),
    get("/inbox/recent"),
    get("/changes"),
  ]);
  Object.assign(state, {
    actor: meta.actor,
    auth: meta.auth,
    users: meta.users,
    categories: meta.categories,
    ai: meta.ai,
    members: people.members,
    invites: people.invites,
    memberAuth: people.auth,
    devices,
    passkeys,
    keys,
    models,
    review,
    backup,
    toReview: queue.items,
    jobs: inbox.jobs,
    recent: activity.items,
  });
  // 第一次翻操作记录时先用这一页，免得还没读到就说“没有符合条件的记录”
  if (!state.log.items) Object.assign(state.log, { items: activity.items, hasMore: activity.has_more });
}

const fetchLog = (before = 0) => {
  const { show, by } = state.log;
  const what = show === "all" ? { all: 1 } : { topic: show };
  return api(`/api/v1/changes?${new URLSearchParams({ ...what, by, before })}`);
};

/** 重新取已经翻到的那些操作记录，免得恢复一条之后又要从头往下翻。fromTop 是换了筛选，从头看起 */
async function reloadLog(fromTop = false) {
  const { show, by, items: old } = state.log;
  const oldest = (!fromTop && old?.at(-1)?.id) || Infinity;
  let items = [];
  let page;
  do {
    page = await fetchLog(items.at(-1)?.id);
    items = items.concat(page.items);
  } while (page.has_more && items.at(-1).id > oldest);
  if (state.log.show !== show || state.log.by !== by) return; // 等结果时又换了筛选
  Object.assign(state.log, { items, hasMore: page.has_more });
}

async function refresh() {
  const sec = currentSection();
  await Promise.all([
    loadState(),
    sec === "activity" && reloadLog(),
    sec === "stats" && loadAdminStats(),
    sec === "rules" && loadAdminRules(),
  ]);
  render();
}

/* ================= 页面骨架 ================= */

const SECTIONS = {
  overview: renderOverview,
  stats: renderAdminStats,
  rules: renderAdminRules,
  members: renderMembers,
  ai: renderAi,
  backup: renderBackup,
  import: renderImport,
  activity: renderActivity,
};

function currentSection() {
  const name = location.hash.slice(1); // 全景以前单独一栏，存着 #flow 的老链接也落到概览
  return Object.hasOwn(SECTIONS, name) ? name : "overview";
}

// 一栏可以分成几块，哪块变了只重画哪块：概览的全景一直在动，上下的数字变了不能让它从头来
let shown = { section: "", blocks: [] };
function render() {
  const section = currentSection();
  const nav = $("admin-nav");
  const here = nav.querySelector(`a[href="#${section}"]`);
  if (!here.hasAttribute("aria-current")) {
    nav.querySelector("[aria-current]")?.removeAttribute("aria-current");
    here.setAttribute("aria-current", "page");
    nav.scrollLeft = here.offsetLeft - (nav.clientWidth - here.offsetWidth) / 2; // 手机上栏目排成一行放不下，滚到当前这一栏
  }
  $("admin-me").textContent = state.actor.user_name;
  const blocks = [SECTIONS[section]()].flat();
  const moved = section !== shown.section;
  const changed = blocks.map((html, i) => moved || html !== shown.blocks[i]);
  if (changed.includes(true)) redraw(blocks, changed, moved); // 没变化就不重画，免得打断正在操作的下拉框
  shown = { section, blocks };
  if (section === "overview") showFlow(() => refresh().catch(() => {})); // 没取到就算了，全景上会写着没连上
}

function redraw(blocks, changed, moved) {
  const main = $("admin-main");
  const controls = () => [...main.querySelectorAll("[data-change]")];
  const at = controls().indexOf(document.activeElement);
  const { do: action, id } = (main.contains(document.activeElement) && document.activeElement.dataset) || {};
  const place = main.querySelector(".astats-table-wrap")?.scrollLeft;
  if (moved) {
    closeFlow();
    main.innerHTML = "<div></div>".repeat(blocks.length);
  }
  blocks.forEach((html, i) => changed[i] && (main.children[i].innerHTML = html));
  // 用键盘的人可以接着往下选；横着滚过的大表格，停在原来那几个月
  const again = action && [...main.querySelectorAll(`button[data-do="${action}"]`)].find((el) => el.dataset.id === id);
  (controls()[at] || again)?.focus({ preventScroll: true });
  if (place) main.querySelector(".astats-table-wrap")?.scrollTo(place, 0);
}

const pageHead = (title, hint = "", side = "") => `
  <header class="page-header">
    <div><h2>${title}</h2>${hint ? `<p class="page-subtitle">${hint}</p>` : ""}</div>
    ${side}
  </header>`;

const card = (title, hint, body, side = "") => `
  <section class="section-card">
    <div class="section-header">
      <div><h3>${title}</h3>${hint ? `<p class="hint-text">${hint}</p>` : ""}</div>
      ${side}
    </div>
    ${body}
  </section>`;

/** 够宽时并排放的几张卡片；要上下叠成一列的先用 <div> 包起来 */
const sideBySide = (...cards) => (cards.some(Boolean) ? `<div class="card-grid">${cards.join("")}</div>` : "");

/** 一行：左边标题和说明，右边按钮。title、hint 是已经转义过的 HTML */
const row = (title, hint, side = "") => `
  <div class="rule-row">
    <div class="row-main"><strong>${title}</strong>${hint ? `<div class="hint-text">${hint}</div>` : ""}</div>
    ${side}
  </div>`;

const button = (text, action, id = "", style = "btn-mini") =>
  `<button type="button" class="${style}" data-do="${action}" data-id="${escapeHtml(id)}">${text}</button>`;

const tag = (text) => `<span class="mini-tag">${text}</span>`;
const avatar = (name) => `<span class="member-avatar">${escapeHtml([...name][0].toUpperCase())}</span>`;

/* ================= 概览 ================= */

/** 交上来还没识别成的。配了模型时，刚交的正在识别，不算；没配模型时都在等助理。 */
function stuckJobs() {
  const waiting = state.ai.recognizer === "model" ? ["waiting_retry", "failed"] : ["pending", "waiting_retry", "failed"];
  return state.jobs.filter((j) => waiting.includes(j.status));
}

function renderOverview() {
  const { backup, toReview, ai, review } = state;
  const oldest = (items) => when(items.map((x) => x.created_at).sort()[0]);
  const tile = (label, value, hint, { href = "", action = "", isWarn = false, isPending = false } = {}) => `
    <div class="tile ${isWarn ? "is-warn" : ""}">
      <div class="tile-head">
        <span class="tile-label">${label}</span>
        <span class="tile-dot ${isPending ? "is-pending" : ""}"></span>
      </div>
      <strong class="tile-value">${value}</strong>
      <span class="hint-text">${hint}</span>
      ${href ? `<a class="tile-link" href="${href}" aria-label="${label}"></a>` : ""}
      ${action}
    </div>`;

  const stuck = stuckJobs();
  const byModel = ai.recognizer === "model";
  const reason = stuck.find((j) => j.error_msg)?.error_msg;
  const stuckHint = !stuck.length
    ? "交上来的都识别好了"
    : byModel
      ? escapeHtml(reason || "原图都在，会自动再试")
      : `最早一份 ${oldest(stuck)} 交上来`;
  const schedHint = backup.schedule ? describeSchedule(backup.schedule) : "读不到备份情况";

  const top = [
    pageHead("概览"),
    ...adminProblems(backup, ai, review).map(
      (p) => `<a class="notice is-alert" href="#${p.section}">${escapeHtml(p.text)}<span class="notice-go">去看看</span></a>`
    ),
    `<div class="tiles is-slim">
      ${tile(
        "上次备份",
        backup.last_at ? when(backup.last_at) : "还没有",
        backup.last_at ? `保留着 ${backup.count} 份 · ${schedHint}` : schedHint,
        { href: "#backup", isWarn: Boolean(backup.error) }
      )}
      ${tile(
        "待核对",
        toReview.length ? `${toReview.length} 笔` : "没有",
        toReview.length ? `最早一笔 ${oldest(toReview)} 记的，去核对` : "都核对过了",
        { href: "/?tab=list", isPending: toReview.length > 0 }
      )}
      ${tile(byModel ? "识别失败" : "等着识别", stuck.length ? `${stuck.length} 份` : "没有", stuckHint, {
        isWarn: byModel && stuck.length > 0,
        isPending: !byModel && stuck.length > 0,
        action: byModel && stuck.length ? button("重试", "retry-jobs") : "",
      })}
    </div>`,
  ].join("");
  const rest = sideBySide(
    card(
      "成员与登录设备",
      "",
      state.members
        .filter((m) => !m.disabled_at)
        .map((m) => memberLine(m))
        .concat(
          state.keys
            .filter((k) => k.scope === "assistant")
            .map((k) => row(`${escapeHtml(k.name)} ${tag("AI 助理")}`, keySeen(k), `<a class="btn-mini" href="#ai">管理</a>`))
        )
        .join(""),
      button("邀请成员", "invite")
    ),
    card(
      "最近操作",
      "新记的账不列在这里",
      activityRows(state.recent.slice(0, 5)) || `<p class="hint-text">还没有记录</p>`,
      `<a class="btn-mini" href="#activity">全部记录</a>`
    )
  );
  return [top, renderFlow(), rest];
}

function memberLine(m) {
  const latest = new Map(); // 每种设备只说最近用的那台；接口已经按最近使用排好
  for (const d of devicesOf(m)) {
    const platform = d.device.split(" · ")[0];
    if (!latest.has(platform)) latest.set(platform, `${escapeHtml(platform)} ${deviceSeen(d)}`);
  }
  const pwOn = Boolean(state.memberAuth?.password_login);
  const canSignIn = m.passkey_count > 0 || (pwOn && m.has_password);
  const fallbackHint = canSignIn
    ? "没有登录着的设备"
    : pwOn
      ? "还没设密码或通行密钥，登录不了"
      : "还没绑通行密钥，登录不了";
  const hint = [...latest.values()].join("，") || fallbackHint;
  return row(memberTitle(m), hint, `<a class="btn-mini" href="#members">管理</a>`);
}

/* ================= 成员与设备 ================= */

const devicesOf = (m) => state.devices.filter((d) => d.user_id === m.id);
const passkeysOf = (m) => state.passkeys.filter((p) => p.user_id === m.id);
const memberById = (id) => state.members.find((m) => m.id === Number(id));
const isMe = (m) => m.id === state.actor.user_id;
const memberTitle = (m) =>
  `${escapeHtml(m.name)}${m.role === "admin" ? ` ${tag("管理员")}` : ""}${isMe(m) ? ` ${tag("你")}` : ""}`;
const canBindPasskeyHere = () =>
  Boolean(state.memberAuth?.webauthn?.available) && browserSupportsPasskey() && !isWeChatBrowser();

function renderAuthPolicyCard() {
  const auth = state.memberAuth || { password_login: true, rp_id: "", webauthn: { available: false, reason: "" } };
  const pwOn = Boolean(auth.password_login);
  const rpNote = auth.rp_id ? `绑定域名：${escapeHtml(auth.rp_id)} · ` : "";
  if (!pwOn) {
    return card(
      `登录方式：仅通行密钥 ${tag("密码登录已关闭")}`,
      `${rpNote}已隐藏全部密码入口并停用密码登录接口；新成员或新设备通过一次性链接绑定通行密钥`,
      "",
      button("开启密码登录", "toggle-password-login", "", "btn-outline")
    );
  }
  const hint = auth.webauthn?.available
    ? `${rpNote}当前同时支持通行密钥与密码；绑定通行密钥后可关闭密码登录，彻底关闭公网试密码入口`
    : `当前仅使用密码（${escapeHtml(auth.webauthn?.reason || "需配好 HTTPS 域名才能用通行密钥")}）${
        auth.rp_id && state.passkeys.length ? "。换了域名的话，把下面的通行密钥都删掉，就能在新域名重新绑定" : ""
      }`;
  return card(
    "登录方式：通行密钥与密码",
    hint,
    "",
    auth.webauthn?.available ? button("关闭密码登录", "toggle-password-login", "", "btn-outline") : ""
  );
}

function renderMembers() {
  const active = state.members.filter((m) => !m.disabled_at);
  const disabled = state.members.filter((m) => m.disabled_at);
  const pwOn = Boolean(state.memberAuth?.password_login);
  const canBindHere = canBindPasskeyHere();
  const canLinkHere = Boolean(state.memberAuth?.webauthn?.available);
  const memberCard = (m) => {
    const devs = devicesOf(m);
    const pks = passkeysOf(m);
    const sendLabel = !pwOn
      ? "发绑定链接"
      : m.has_password || m.passkey_count
        ? "重置 / 绑新设备"
        : "发登录链接";
    return `
    <section class="section-card">
      <div class="member-head">
        ${avatar(m.name)}
        <div class="row-main">
          <strong>${memberTitle(m)}</strong>
          <div class="hint-text">${m.payment_aliases.length ? `支付昵称：${escapeHtml(m.payment_aliases.join("、"))}` : "没有填支付昵称"} · 语音：${m.voice_mode === "confirm" ? "先确认再入账" : "直接入账"}</div>
        </div>
        <div class="btn-row">
          ${button("编辑", "edit-member", m.id)}
          ${isMe(m) && canBindHere ? button("绑本机密钥", "bind-my-passkey") : ""}
          ${isMe(m) ? (canLinkHere ? button("新设备链接", "link-my-device") : "") : button(sendLabel, "send-link", m.id)}
          ${isMe(m) ? "" : button("停用", "disable-member", m.id, "btn-mini danger")}
        </div>
      </div>
      ${pks.length ? `<p class="member-box-title">通行密钥</p><div class="member-devices-box">${passkeyRows(pks)}</div>` : ""}
      ${devs.length ? `<p class="member-box-title">登录着的设备</p><div class="member-devices-box">${deviceRows(devs)}</div>` : ""}
      ${
        !pks.length && !devs.length
          ? `<p class="hint-text member-empty">${
              !pwOn
                ? "还没绑通行密钥，也没有登录着的设备"
                : m.has_password
                  ? "没有登录着的设备"
                  : "还没设密码或通行密钥，登录不了"
            }</p>`
          : ""
      }
    </section>`;
  };
  return [
    pageHead("成员与设备", "不认识的设备点「下线」，丢失设备的通行密钥点「删除」", button("邀请成员", "invite", "", "btn-primary")),
    renderAuthPolicyCard(),
    sideBySide(...active.map(memberCard)),
    sideBySide(
      state.invites.length
        ? card(
            "发出去还没用的链接",
            "只能用一次，发错人了就撤回",
            state.invites
              .map((i) =>
                row(
                  `给「${escapeHtml(i.name)}」的`,
                  `${i.user_id ? (pwOn && !i.passkey_only ? "绑密钥 / 设密码" : "绑定通行密钥") : "新成员"}，${when(i.expires_at)} 前有效`,
                  button("撤回", "cancel-invite", i.id, "btn-mini danger")
                )
              )
              .join("")
          )
        : "",
      disabled.length
        ? card(
            "已停用",
            "登录不了，也不能再记到 TA 名下；以前的账都还在",
            disabled
              .map((m) => row(escapeHtml(m.name), `${when(m.disabled_at)} 停用`, button("恢复", "enable-member", m.id)))
              .join("")
          )
        : ""
    ),
  ].join("");
}

function openInvite() {
  const pwOn = Boolean(state.memberAuth?.password_login);
  const body = `
    <div class="field-group">
      <label for="invite-name">新成员的名字</label>
      <input id="invite-name" type="text" maxlength="20" placeholder="${pwOn ? "登录时要用，记账时也显示它" : "记账时显示的名字"}" autocomplete="off" required />
    </div>`;
  openForm({ title: "邀请成员", body, submit: "生成链接" }, async () => {
    showLink(await post("/members/invites", { name: $("invite-name").value }));
  });
}

function showLink({ token, name }, { forSelf = false } = {}) {
  const url = `${location.origin}/#invite=${token}`;
  const pwOn = Boolean(state.memberAuth?.password_login);
  const title = forSelf ? "给你的其他设备绑定" : `把链接发给「${escapeHtml(name)}」`;
  const desc = forSelf
    ? "在另一台电脑或手机的系统浏览器里打开这条一次性链接（24 小时内有效），即可为那台设备加绑通行密钥，不影响当前设备。"
    : pwOn
      ? "对方打开后可绑定通行密钥或设密码。24 小时内有效，只能用一次；谁拿到链接谁就能绑定，请单独发给本人。"
      : "对方用系统浏览器（如 Safari、Chrome）打开后即可绑定通行密钥。24 小时内有效，只能用一次，请单独发给本人。";
  openModal(`
    <h3>${title}</h3>
    <p class="sheet-text">${desc}</p>
    <div class="copy-box">${escapeHtml(url)}</div>
    <div class="btn-row">
      <button type="button" id="link-copy-btn" class="btn-primary grow">复制链接</button>
      ${navigator.share ? `<button type="button" id="link-send-btn" class="btn-outline">发送…</button>` : ""}
      ${button("完成", "close", "", "btn-outline")}
    </div>
  `);
  $("link-copy-btn").onclick = copier(url, "链接已复制");
  if (navigator.share) {
    const text = forSelf
      ? "打开链接为这台设备绑定柴米记账通行密钥"
      : pwOn
        ? `${name}，打开链接设好登录方式就能一起记账`
        : `${name}，用浏览器打开链接绑定通行密钥就能一起记账`;
    $("link-send-btn").onclick = () => navigator.share({ title: "柴米记账", text, url }).catch(() => {}); // 取消了发送不用提示
  }
  return refresh();
}

const copier = (text, done) =>
  guarded(async () => showToast((await copyText(text)) ? done : "复制不了，请选中后手动复制"));

function openMemberForm(m) {
  const pwOn = Boolean(state.memberAuth?.password_login);
  const body = `
    <div class="field-group">
      <label for="member-name">名字</label>
      <input id="member-name" type="text" maxlength="20" value="${escapeHtml(m.name)}" autocomplete="off" required />
      <p class="hint-text">${pwOn ? "改了以后密码登录要用新名字。以前的账跟着改，助理里写着旧名字的也还认得" : "以前的账会跟着改，通行密钥不受影响，助理里写着旧名字的也还认得"}</p>
    </div>
    <div class="field-group">
      <label for="member-aliases">微信、支付宝里的昵称</label>
      <input id="member-aliases" type="text" value="${escapeHtml(m.payment_aliases.join("、"))}" placeholder="几个昵称用顿号隔开" autocomplete="off" />
      <p class="hint-text">截图里转给这些名字的钱算家里人互转，不会记成支出</p>
    </div>
    <div class="field-group">
      <label for="member-role">身份</label>
      <select id="member-role">
        <option value="member">成员：记账、改账、核对</option>
        <option value="admin" ${m.role === "admin" ? "selected" : ""}>管理员：还能进这个后台</option>
      </select>
    </div>
    <div class="field-group">
      <label for="member-voice-mode">语音记账方式</label>
      <select id="member-voice-mode">
        <option value="direct">直接入账：说完即进收件箱异步识别，记完可一键撤销</option>
        <option value="confirm" ${m.voice_mode === "confirm" ? "selected" : ""}>先确认再入账：先识别出金额和分类，本人核对后再入账</option>
      </select>
    </div>`;
  openForm({ title: `编辑「${escapeHtml(m.name)}」`, body, submit: "保存" }, async () => {
    const role = $("member-role").value;
    const voiceMode = $("member-voice-mode").value;
    const losesAccess = isMe(m) && m.role === "admin" && role !== "admin";
    if (losesAccess && !window.confirm("把自己改成普通成员后，就进不了这个后台了。确定吗？")) return;
    const aliases = $("member-aliases").value.split(/[、,，;；\n]/);
    const json = { name: $("member-name").value, payment_aliases: aliases, role, voice_mode: voiceMode };
    await api(`/api/v1/members/${m.id}`, { method: "PATCH", json });
    if (losesAccess) return location.reload();
    closeModal();
    showToast("已保存");
    await refresh();
  });
}

/* ================= AI 与助理 ================= */

const SLOT_NAMES = { main: "主模型", fallback: "备用模型" };

// 只是帮着填接口格式和地址，和 .env.example 里列的一致；保存的是地址，不是服务商
const PROVIDERS = [
  ["阿里云百炼", "openai", "https://dashscope.aliyuncs.com/compatible-mode/v1"],
  ["火山方舟", "openai", "https://ark.cn-beijing.volces.com/api/v3"],
  ["OpenAI", "openai", "https://api.openai.com/v1"],
  ["Claude", "openai", "https://api.anthropic.com/v1"],
  ["Google Gemini", "gemini", "https://generativelanguage.googleapis.com"],
  ["本机 Ollama", "openai", "http://localhost:11434/v1"],
  ["其他，接口兼容 OpenAI 的", "openai", ""],
];

function renderAi() {
  const { slots, problems, saved, env_available: hasEnv } = state.models;
  const slotRow = (slot) => {
    const m = slots[slot];
    if (!m) {
      const hint = slot === "main" ? "没有配置" : "没有配置。主模型出错时自动换它，最好选另一家";
      return row(SLOT_NAMES[slot], hint, button("添加", "edit-model", slot));
    }
    const test = state.modelTests[slot];
    const key = m.has_key ? (m.key_hint ? `密钥末 4 位 ${escapeHtml(m.key_hint)}` : "有密钥") : "没有密钥";
    return `
      <div class="rule-row model-row">
        <div class="row-main">
          <span class="model-slot-badge is-live">${SLOT_NAMES[slot]}</span>
          <strong>${escapeHtml(m.model)}</strong>
          <div class="hint-text model-meta-mono">${escapeHtml(m.host)} · ${key}</div>
          ${test ? `<div class="test-result ${test.ok ? "" : "is-alert"}">${escapeHtml(test.message)}${test.ok ? `，耗时 ${test.seconds} 秒` : ""}</div>` : ""}
        </div>
        <div class="btn-row">
          ${button("测试", "test-model", slot)}
          ${button("更换", "edit-model", slot)}
          ${button("不用了", "remove-model", slot, "btn-mini danger")}
        </div>
      </div>`;
  };
  const source = saved
    ? `以这里保存的为准，.env 里的 AI_* 不生效。${hasEnv ? button("改回用 .env 里的", "use-env", "", "link-btn") : ""}`
    : slots.main || slots.fallback
      ? "现在用的是 .env 里的配置。在这里改过之后，就以这里为准"
      : "";
  const stuck = stuckJobs();
  const byModel = state.ai.recognizer === "model";
  const jobSkipped = (j) =>
    (j.summary?.skipped_overlap || 0) + (j.summary?.skipped_non_expense || 0) + (j.summary?.refunds_matched || 0);
  const jobBadge = (j) => {
    if (j.status === "failed") return `<span class="mini-tag tag-danger">识别失败</span>`;
    if (j.status === "waiting_retry") return `<span class="mini-tag tag-warn">等待重试</span>`;
    if (j.status === "pending" || j.status === "processing") return `<span class="mini-tag tag-warn">${j.status === "processing" ? "识别中" : "排队中"}</span>`;
    if (j.status === "discarded") return `<span class="mini-tag">已放弃</span>`;
    return `<span class="mini-tag tag-ok">已完成</span>`;
  };
  const jobSummary = (j) => {
    if (j.status === "discarded") return "已人工放弃识别";
    if (j.status === "failed" || j.status === "waiting_retry") {
      return j.error_msg ? `原因：${j.error_msg}` : "未识别成功，原图已保留";
    }
    if (j.status !== "done") {
      return state.ai.recognizer === "assistant" ? `等待 ${state.ai.assistant.name || "助理"} 拉取识别` : "正在后台队列处理中";
    }
    const sk = jobSkipped(j);
    if (!j.parsed_count && !sk) return "未认出有效消费行";
    return `入账 ${j.parsed_count} 笔${sk ? `，过滤/抵扣 ${sk} 行` : ""}${j.provider_used ? ` · ${j.provider_used}` : ""}`;
  };

  const queueHtml = state.jobs.length
    ? state.jobs
        .map((j) => {
          const canAct = ["pending", "waiting_retry", "failed"].includes(j.status);
          const thumb =
            j.input_type === "images" && j.files.length
              ? `<img src="${escapeHtml(j.files[0].url)}" class="record-thumb" loading="lazy" alt="" />`
              : `<span class="record-thumb record-thumb-text">${j.input_type === "voice" ? UI_ICONS.mic : UI_ICONS.sparkle}</span>`;
          const titleText =
            j.input_type === "images"
              ? `${j.files.length} 张截图`
              : j.input_type === "voice"
                ? j.raw_text_input
                  ? `语音「${j.raw_text_input}」`
                  : "1 条语音"
                : `「${j.raw_text_input}」`;
          return `
            <div class="rule-row ajob-row">
              <div class="ajob-left">
                ${thumb}
                <div class="row-main">
                  <div class="ajob-title-line">
                    <strong>${escapeHtml(titleText)}</strong>
                    ${jobBadge(j)}
                  </div>
                  <div class="hint-text ${j.status === "failed" ? "is-alert" : ""}">${escapeHtml(jobSummary(j))}</div>
                  <div class="hint-text">${escapeHtml(j.user_name)} · ${when(j.created_at)}</div>
                </div>
              </div>
              <div class="btn-row">
                ${button("详情", "inspect-job", j.id)}
                ${canAct && byModel ? button("重试", "retry-one-job", j.id, "btn-mini primary") : ""}
                ${canAct ? button("放弃", "discard-job", j.id, "btn-mini danger") : ""}
              </div>
            </div>`;
        })
        .join("")
    : `<p class="hint-text">还没有交过截图或一句话记账任务。</p>`;

  return [
    pageHead("AI 与助理", "截图、语音和一句话由谁来认，晚上由谁复核，哪些助理能连进来记账"),
    sideBySide(
      card(
        "识别模型",
        "换了马上生效，不用重启。密钥只存在服务器上，这里只显示末 4 位，也不进备份",
        `<p class="sheet-text">${escapeHtml(describeAi(state.ai))}。</p>
         ${problems.map((p) => `<p class="form-error">${escapeHtml(p)}</p>`).join("")}
         ${slotRow("main")}${slotRow("fallback")}
         ${source ? `<p class="hint-text card-note">${source}</p>` : ""}`
      ),
      card(
        "AI 助理",
        "聊天助理、语音音箱、聊天机器人都能连进来，只能记账、查账、核对和识别截图",
        `${keyRows("assistant") || `<p class="hint-text">还没有接助理</p>`}
         <p class="hint-text card-note">Skill 是写给助理看的说明书，教它怎么记账、查账和每晚核对。升级柴米以后，重新下载一份给它。用 MCP 连的不用 Skill。</p>`,
        `<div class="btn-row">${button("下载 Skill", "get-skill")}${button("接入助理", "connect")}</div>`
      )
    ),
    reviewCard(),
    card(
      "识别队列与近期记录",
      "未完成的任务全部置顶，下方展示最近 25 次提交；点「详情」可看原图与逐行去向",
      queueHtml,
      byModel && stuck.length ? button(`全部重试 (${stuck.length})`, "retry-jobs", "", "btn-primary") : ""
    ),
  ].join("");
}

const REVIEWERS = { assistant: "AI 助理", model: "识别模型", off: "关闭" };

/** 复核做到哪了，没人在做的要说出来 */
function reviewProgress() {
  const { by, time, last, error, running, assistants, problem } = state.review;
  if (by === "off") return "";
  const line = (text, isAlert = false) => `<p class="hint-text card-note ${isAlert ? "is-alert" : ""}">${text}</p>`;
  if (by === "assistant") {
    if (!assistants.length) return line("还没有接助理，现在没有人在复核", true);
    const came = assistants.filter((a) => a.came_at);
    const absent = assistants.filter((a) => !a.came_at).map((a) => `「${escapeHtml(a.name)}」`).join("");
    if (!came.length) return line(`${absent}${assistants.length > 1 ? "都" : ""}还没有来复核过，现在没有人在复核`, true);
    const visits = came.map((a) =>
      row(
        escapeHtml(a.name),
        `上次复核：${when(a.came_at)}，${a.changed ? `改了 ${a.changed} 笔` : "没有改账"}`,
        button("看它的操作", "log-of", `assistant:${a.id}`)
      )
    );
    return visits.join("") + (problem ? line(escapeHtml(problem), true) : "") + (absent ? line(`${absent}没有来复核过`) : "");
  }
  if (!state.models.slots.main && !state.models.slots.fallback) return line("识别模型已经不用了，现在没有人在复核", true);
  if (running) return line("正在复核…");
  if (error) return line(`上次没做成，账都没有动，到点会自动再做。${escapeHtml(error)}`, true);
  if (!last) return line(`还没有复核过，到 ${time} 开始第一次`);
  const found = [last.fixed && `改了 ${last.fixed} 笔的分类`, last.asked && `${last.asked} 笔放进了待核对`].filter(Boolean);
  const seen = last.looked ? `看了 ${last.looked} 笔，${found.join("，") || "都没问题"}` : "没有新记的账要看";
  return line(`上次复核：${when(last.at)}，${last.by ? `${escapeHtml(last.by)} ` : ""}${seen}`);
}

function reviewCard() {
  const { by, time, running } = state.review;
  const { main, fallback } = state.models.slots;
  const what = {
    assistant: `助理每晚看一遍最近两天的账：明显归错的直接改，拿不准的合成一条消息问你们。要在助理那边设好每晚 ${time} 的定时任务，它的说明书里写了怎么做。`,
    model: `每晚 ${time}，由 ${escapeHtml((main || fallback)?.model || "识别模型")} 把当天认出来的账再看一遍：明显归错的直接改，拿不准的放进手机上的「待核对」，不发消息。你们自己选的、改过的分类它都不动。这些账，还有金额相近、用来查重的账，文字会发给它。`,
    off: "认完就算，不看第二遍。识别时就拿不准的，照样会放进「待核对」。",
  };
  const choice = (key) =>
    `<button type="button" class="seg-btn ${key === by ? "active" : ""}" aria-pressed="${key === by}" data-do="review-by" data-id="${key}">${REVIEWERS[key]}</button>`;
  return card(
    "每晚复核",
    "识别时已经归好类的账，晚上再看一遍，挑出归错的和记重的",
    `<div class="seg-control review-by" role="group" aria-label="每晚复核由谁来做">${Object.keys(REVIEWERS).map(choice).join("")}</div>
     <p class="sheet-text">${what[by]}</p>
     ${reviewProgress()}`,
    by === "model" && (main || fallback) && !running ? button("现在复核一次", "review-now") : ""
  );
}

async function openJobDetail(jobId) {
  const { job } = await api(`/api/v1/inbox/${jobId}`);
  const canRecheck = state.ai.recognizer !== "none" && !["pending", "processing", "waiting_retry"].includes(job.status);

  const rowLine = (r) => {
    const isPlus = r.tx_type === "income" || (r.tx_type === "refund" && r.refunded_yuan < r.amount_yuan);
    const time = r.occurred_at.slice(5, r.has_clock ? 16 : 10);
    const outcome = r.split_into.length
      ? `按商品拆成 ${r.split_into.map((b) => `${b.category_name} ${yuan(b.amount_yuan)}${b.status === "deleted" ? "（已删）" : ""}`).join("、")}`
      : r.expense && r.expense.status !== "deleted"
      ? `${r.outcome_text}（${r.expense.category_name}${r.expense.needs_review ? " · 待核对" : ""}）`
      : r.outcome_text;
    return `
      <div class="record-row">
        <div class="row-main">
          <strong>${escapeHtml(r.merchant || r.note || r.raw_excerpt || "未注明商户")}</strong>
          <div class="hint-text">${escapeHtml(`${time} · ${outcome}`)}</div>
        </div>
        <strong class="record-amt ${isPlus ? "is-plus" : ""}">${isPlus ? "+" : ""}${yuan(r.amount_yuan)}</strong>
      </div>`;
  };

  const shotsHtml = job.files
    .map((f) => {
      const fRows = job.rows.filter((r) => r.file_index === f.file_index);
      if (job.input_type === "voice") {
        return `
          <div class="record-shot record-shot-voice">
            <div class="record-shot-head">
              <strong>原始录音</strong>
              <audio controls preload="metadata" src="${escapeHtml(f.url)}" class="voice-audio-player"></audio>
            </div>
            ${canRecheck ? button("重新识别", "recheck-job-shot", `${job.id}:${f.file_index}`) : ""}
          </div>
          ${fRows.map(rowLine).join("")}`;
      }
      const title = job.files.length > 1 ? `第 ${f.file_index + 1} 张截图` : "上传原图";
      return `
        <div class="record-shot">
          <button type="button" class="record-pic" data-do="zoom-job-pic" aria-label="${title}，点击放大或收起">
            <img src="${escapeHtml(f.url)}" loading="lazy" alt="" />
          </button>
          <div class="record-shot-head">
            <strong>${title}</strong>
            <span class="hint-text">${fRows.length ? `解析出 ${fRows.length} 行 · 点缩略图可放大` : "点缩略图可放大查看原图"}</span>
          </div>
          ${canRecheck ? button("重新识别", "recheck-job-shot", `${job.id}:${f.file_index}`) : ""}
        </div>
        ${fRows.map(rowLine).join("")}`;
    })
    .join("");

  const looseRows = job.rows.filter((r) => r.file_index === null).map(rowLine).join("");

  openModal(`
    <h3>识别详情 #${job.id} · ${escapeHtml(job.user_name)}</h3>
    <p class="sheet-text">提交时间：${escapeHtml(job.created_at)}${job.provider_used ? ` · 识别方：${escapeHtml(job.provider_used)}` : ""}</p>
    ${job.error_msg ? `<p class="notice is-alert">${escapeHtml(job.error_msg)}</p>` : ""}
    ${job.raw_text_input ? `<div class="copy-box">${escapeHtml(job.raw_text_input)}</div>` : ""}
    ${shotsHtml}
    ${looseRows}
    ${!job.rows.length && !job.files.length ? `<p class="hint-text">暂无解析出的账单行。</p>` : ""}
    <div class="btn-row mt-14">
      ${button("关闭", "close", "", "btn-primary full-width")}
    </div>
  `);
}

const origin = (url) => {
  try {
    return new URL(url).origin;
  } catch {
    return "";
  }
};

function openModelForm(slot) {
  const old = state.models.slots[slot];
  let current = PROVIDERS.findIndex(([, protocol, url]) =>
    old?.protocol === "gemini" ? protocol === "gemini" : url === (old?.base_url ?? PROVIDERS[0][2])
  );
  if (current < 0) current = PROVIDERS.length - 1;
  const body = `
    <div class="field-group">
      <label for="model-provider">服务商</label>
      <select id="model-provider">
        ${PROVIDERS.map(([name], i) => `<option value="${i}" ${i === current ? "selected" : ""}>${name}</option>`).join("")}
      </select>
    </div>
    <div class="field-group">
      <label for="model-url">服务地址</label>
      <input id="model-url" type="url" value="${escapeHtml(old ? old.base_url : PROVIDERS[current][2])}" placeholder="https://…/v1" autocomplete="off" spellcheck="false" required />
      <p id="model-url-hint" class="hint-text"></p>
    </div>
    <div class="field-group">
      <label for="model-name">模型名称</label>
      <input id="model-name" type="text" value="${escapeHtml(old?.model)}" placeholder="照服务商控制台里的写，要能看图的" autocomplete="off" autocapitalize="off" spellcheck="false" required />
    </div>
    <div class="field-group">
      <label for="model-key">密钥（API Key）</label>
      ${passwordInput('id="model-key" autocomplete="off" spellcheck="false"')}
    </div>`;
  const saveAnyway = `<button type="button" id="model-save-anyway" class="btn-mini mt-8 hidden">不管它，仍然保存</button>`;

  const read = () => {
    const [, protocol] = PROVIDERS[Number($("model-provider").value)];
    const form = { protocol, base_url: $("model-url").value, model: $("model-name").value };
    const key = $("model-key").value.trim();
    // 密钥留空：地址没换就沿用原来的；换了地址就是没有密钥，不能把这家的发给另一家
    return key || !keepsKey() ? { ...form, api_key: key } : form;
  };
  const keepsKey = () => Boolean(old?.has_key) && origin($("model-url").value) === origin(old.base_url);
  const save = async (form) => {
    await api(`/api/v1/ai/${slot}`, { method: "PUT", json: form });
    delete state.modelTests[slot];
    closeModal();
    showToast(`${SLOT_NAMES[slot]}已换成 ${form.model.trim()}`);
    await refresh();
  };

  const title = `${old ? "更换" : "添加"}${SLOT_NAMES[slot]}`;
  openForm(
    { title, body, submit: "测试并保存", busy: "正在用一张假账单测试…", belowError: saveAnyway },
    async () => {
      const form = read();
      const result = await post(`/ai/${slot}/test`, form);
      if (!anyway.isConnected) return; // 等结果时点了取消
      if (result.ok) return save(form);
      anyway.classList.remove("hidden");
      throw new Error(`没有保存：${result.message}`);
    }
  );
  const anyway = $("model-save-anyway");
  const updateHints = () => {
    const local = /\/\/(localhost|127\.0\.0\.1)\b/.test($("model-url").value);
    $("model-url-hint").textContent = local ? "用 Docker 部署时，这里要填宿主机的地址，不能用 localhost" : "";
    $("model-key").placeholder = keepsKey()
      ? `不换就留空，现在用的${old.key_hint ? `末 4 位是 ${old.key_hint}` : "会保留"}`
      : "从服务商控制台复制；本机部署的没有就留空";
  };
  $("model-provider").onchange = () => {
    $("model-url").value = PROVIDERS[Number($("model-provider").value)][2];
    updateHints();
  };
  $("model-url").oninput = updateHints;
  anyway.onclick = guarded(() => save(read()));
  updateHints();
}

/* ================= 密钥 ================= */

const keySeen = (k) => (k.last_used_at ? lastUsed(k.last_used_at) : "还没用过");
const activeUsers = () => state.users.filter((u) => u.is_active);
const memberOptions = (selectedId) =>
  activeUsers()
    .map((u) => `<option value="${u.id}" ${u.id === selectedId ? "selected" : ""}>${escapeHtml(u.name)}</option>`)
    .join("");

const keyRows = (scope) =>
  state.keys
    .filter((k) => k.scope === scope)
    .map((k) => {
      const owner = `
        <label class="key-owner">没说是谁花的，记给
          <select data-change="key-owner" data-id="${k.id}">
            ${k.user_id ? "" : `<option value="">没指定，算 ${escapeHtml(activeUsers()[0].name)} 的</option>`}${memberOptions(k.user_id)}
          </select>
        </label>`;
      const how =
        k.origin !== "oauth" ? `密钥末 4 位 ${escapeHtml(k.key_hint)}` : k.connected ? "登录授权接入" : "授权已断开，要在助理那边重新连接";
      return row(
        escapeHtml(k.name),
        `${how} · ${keySeen(k)}${scope === "assistant" ? owner : ""}`,
        button("停用", "revoke-key", k.id, "btn-mini danger")
      );
    })
    .join("");

const mcpAddress = () => `${location.origin}/mcp`;

/** 助理看到的地址和浏览器里的对不上，登录授权就走不通，多半是反向代理少传了东西。对得上就返回空的 */
async function mcpProblem() {
  const seen = await fetch("/.well-known/oauth-protected-resource/mcp").then((r) => r.json());
  if (seen.resource === mcpAddress()) return "";
  return `柴米以为自己的地址是 ${seen.resource}，和现在打开的不一样，助理会连不上。请让反向代理把 Host 和 X-Forwarded-Proto 传过来，或者在 .env 里写上 WEBAUTHN_ORIGIN=${location.origin}`;
}

/** 接助理有两条路：支持 MCP 的填个地址就行，其他的用密钥加 Skill */
async function openConnect() {
  const reachable = !addressHint(location.origin);
  const problem = await mcpProblem().catch(() => "");
  openModal(`
    <h3>接入 AI 助理</h3>
    <p class="sheet-text"><strong>Gemini、Claude、ChatGPT 这类支持 MCP 的聊天助理</strong><br />
      在助理的设置里找到自定义应用或连接器，新建一个，填上这个地址，再按提示登录柴米、点「允许」。不用密钥，要填客户端 ID 的地方都留空。</p>
    <div class="copy-box">${escapeHtml(mcpAddress())}</div>
    ${reachable ? "" : `<p class="form-error">这些助理在云端，连不上本机、内网和 http 的地址。请从外网能访问的 https 地址打开后台，再来复制。</p>`}
    ${problem ? `<p class="form-error">${escapeHtml(problem)}</p>` : ""}
    <p class="sheet-text"><strong>其他助理</strong><br />
      语音音箱、自己搭的机器人，或者 MCP 只能填密钥的，生成一把密钥给它。</p>
    <div class="btn-row">
      <button type="button" id="mcp-copy-btn" class="btn-primary grow">复制 MCP 地址</button>
      ${button("用密钥接入", "new-key", "assistant", "btn-outline")}
      ${button("关闭", "close", "", "btn-outline")}
    </div>`);
  $("mcp-copy-btn").onclick = copier(mcpAddress(), "已复制");
}

/** 助理连过来用的地址，会写进 Skill 里。这台电脑能打开的地址，助理不一定连得上 */
const skillFields = () => `
  <div class="field-group">
    <label for="skill-base">助理用哪个地址连过来</label>
    <input id="skill-base" type="text" inputmode="url" value="${escapeHtml(location.origin)}" autocomplete="off" spellcheck="false" required />
    <p id="skill-base-hint" class="hint-text"></p>
  </div>
  <div class="field-group">
    <label for="skill-format">Skill 的格式</label>
    <select id="skill-format">
      <option value="zip">Skill 包（.zip），助理支持导入 Skill 的选这个</option>
      <option value="md">一个文件（.md），贴进助理的说明或知识库</option>
    </select>
  </div>`;

function watchSkillAddress() {
  const show = () => {
    $("skill-base-hint").textContent = addressHint($("skill-base").value.trim());
  };
  $("skill-base").oninput = show;
  show();
}

const isWebAddress = (text) => /^https?:\/\/[^\s/]/i.test(text) && origin(text) !== "";

function addressHint(text) {
  if (!isWebAddress(text)) return "";
  const url = new URL(text);
  const host = url.hostname;
  if (/^(localhost|127\..*|\[::1\])$/.test(host)) return "这个地址只有运行柴米的这台电脑自己连得上，请换成助理能访问到的";
  if (/^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(host) || !host.includes(".") || host.endsWith(".local"))
    return "这是家里的内网地址。助理要是在云端运行（多数聊天助理都是），得换成外网能访问的";
  return url.protocol === "http:" ? "http 不加密，密钥会明文经过网络，外网使用请换成 https 的地址" : "";
}

/** 先把表单里选的记下来，弹窗换掉以后还能下载 */
const skillDownload = () => {
  const [base, format] = [$("skill-base").value.trim(), $("skill-format").value];
  if (!isWebAddress(base)) throw new Error("地址要写全，像 https://jz.example.com 或 http://192.168.1.10:8000 这样");
  const type = format === "md" ? "text/markdown" : "application/zip";
  return () => saveFile(`/api/v1/assistant-skill?${new URLSearchParams({ base, format })}`, `chaimi-skill.${format}`, type);
};

function openSkillForm() {
  const body = `<p class="sheet-text">里面没有密钥，密钥要另外给助理。</p>${skillFields()}`;
  openForm({ title: "下载 Skill", body, submit: "下载" }, async () => {
    await skillDownload()();
    closeModal();
  });
  watchSkillAddress();
}

function openKeyForm(scope) {
  const forAssistant = scope === "assistant";
  const body = `
    <div class="field-group">
      <label for="key-name">${forAssistant ? "助理叫什么" : "哪台设备用"}</label>
      <input id="key-name" type="text" maxlength="20" placeholder="${forAssistant ? "如：客厅音箱" : "如：家里的 NAS"}" autocomplete="off" required />
    </div>
    ${
      forAssistant
        ? `<div class="field-group">
             <label for="key-owner">没说是谁花的，记给</label>
             <select id="key-owner">${memberOptions(state.actor.user_id)}</select>
           </div>
           ${skillFields()}`
        : ""
    }`;
  openForm({ title: forAssistant ? "用密钥接入助理" : "让别的设备定时取备份", body, submit: "生成密钥" }, async () => {
    const download = forAssistant && skillDownload();
    const mcp = forAssistant && `${origin($("skill-base").value.trim())}/mcp`;
    const { key } = await post("/keys", { scope, name: $("key-name").value, user_id: $("key-owner")?.value });
    const address = `${location.origin}/api/v1`;
    const command = `curl -fOJ -H "Authorization: Bearer ${key}" ${address}/admin/backup`;
    const [text, usage, label] = forAssistant
      ? [key, `再下载 Skill，两样一起交给助理：Skill 教它怎么用，密钥让它连得上。助理支持 MCP 的不用 Skill，地址填 ${escapeHtml(mcp)}，请求头填 Authorization: Bearer 加上密钥。`, "复制密钥"]
      : [command, "在那台设备上每天定时运行这条命令，密钥已经写在里面；文件存到运行时所在的文件夹，名字带日期。", "复制命令"];
    openModal(
      `
      <h3>密钥已生成</h3>
      <p class="sheet-text"><strong>只显示这一次</strong>，关掉后就看不到了，请现在复制保存。${usage}</p>
      <div class="copy-box">${escapeHtml(text)}</div>
      <div class="btn-row">
        <button type="button" id="key-copy-btn" class="btn-primary grow">${label}</button>
        ${download ? `<button type="button" id="key-skill-btn" class="btn-outline">下载 Skill</button>` : ""}
        ${button("已保存，关闭", "close", "", "btn-outline")}
      </div>`,
      { sticky: true }
    );
    $("key-copy-btn").onclick = copier(text, "已复制");
    if (download) $("key-skill-btn").onclick = guarded(download);
    await refresh();
  });
  if (forAssistant) watchSkillAddress();
}

/* ================= 备份与恢复 ================= */

const KIND_NAMES = { daily: "", "before-upgrade": "升级前留的", "before-restore": "恢复前留的", uploaded: "上传的" };
const fileSize = (n) => (n < 1024 ** 2 ? `${Math.ceil(n / 1024)} KB` : `${(n / 1024 ** 2).toFixed(1)} MB`);

function renderBackup() {
  const { backup } = state;
  const copied = backup.copied_at && elapsed(backup.copied_at) < 30 * DAY_MS;
  const files = state.showAllBackups ? backup.files : backup.files.slice(0, BACKUPS_SHOWN);
  const status = backup.error
    ? `<p class="sheet-text is-alert">上次备份失败：${escapeHtml(backup.error)}</p>`
    : `<p class="sheet-text">${backup.last_at ? `上次备份 ${when(backup.last_at)}，保留着 ${backup.count} 份自动快照。` : "还没有自动备份记录。"}</p>`;

  const sched = backup.schedule; // 读不到备份情况时是空的

  const st = backup.storage;
  const storageTiles = st
    ? `<div class="tiles">
        <div class="tile">
          <span class="tile-label">账本数据库</span>
          <strong class="tile-value">${fileSize(st.db_bytes)}</strong>
          <span class="hint-text">全部账单、分类和操作记录都在里面</span>
        </div>
        <div class="tile">
          <span class="tile-label">上传凭证截图</span>
          <strong class="tile-value">${st.uploads_count} 张 · ${fileSize(st.uploads_bytes)}</strong>
          <span class="hint-text">${st.orphan_images_count ? `其中 ${st.orphan_images_count} 张（${fileSize(st.orphan_images_bytes)}）已经用不着` : "都还用得着"}</span>
        </div>
        <div class="tile">
          <span class="tile-label">本地备份与回收站</span>
          <strong class="tile-value">${fileSize(st.backups_bytes)}</strong>
          <span class="hint-text">${backup.files.length} 份快照 · ${st.trash_count ? `回收站有 ${st.trash_count} 笔已删账单` : "回收站为空"}</span>
        </div>
      </div>`
    : "";

  const cleanable = st && (st.trash_count > 0 || st.discarded_jobs_count > 0 || st.orphan_images_count > 0);
  const cleanupCard = st
    ? card(
        "回收站与闲置空间清理",
        "清掉已删除的账单、放弃的识别任务和用不着的截图。正常的账单不受影响，清掉的账重传截图时也不会再记回来",
        `<p class="sheet-text">${
          cleanable
            ? `现在能清理的：回收站里 ${st.trash_count} 笔已删账单、${st.discarded_jobs_count} 条已放弃任务、${st.orphan_images_count} 张用不着的截图。`
            : "回收站是空的，也没有用不着的截图。"
        }</p>
        <div class="btn-row">
          ${button("清理 30 天前已删项", "cleanup-storage", "30", "btn-outline")}
          ${cleanable ? button("立即清空全部回收站", "cleanup-storage", "0", "btn-mini danger") : ""}
        </div>`
      )
    : "";

  return [
    pageHead("备份与恢复", "自动快照计划、异机下载、存储空间占用与历史恢复"),
    copied
      ? ""
      : `<p class="notice">这些备份和账本在同一台服务器上，硬盘坏了会一起丢。请隔一阵子下载一份存到别的机器，或者让 NAS 定时来取。已经用别的办法同步了 data/backups 的，可以不管这条。</p>`,
    storageTiles,
    sideBySide(
      `<div>${card(
        "立即备份与导出",
        "",
        `${status}
         <div class="btn-row">
           <a class="btn-primary" href="/api/v1/admin/backup" download data-do="download">下载完整备份 (.zip)</a>
           ${button("立即备份", "backup-now", "", "btn-outline")}
         </div>
         <p class="hint-text card-note">压缩包里有全家的账单和截图，请妥善保管。${backup.copied_at ? `上次存到别处是 ${when(backup.copied_at)}` : ""}</p>`
      )}${
        sched
          ? card(
              "自动备份策略",
              "到了设定时间若服务器正好休眠或关机，下次启动后会自动补上",
              row(
                describeSchedule(sched),
                sched.enabled ? `最近 ${sched.keep_days} 天的都留着，更早的每月留一份` : "只有手动备份，以及别的设备来取的",
                button("修改策略", "backup-schedule")
              )
            )
          : ""
      }${card(
        "让别的设备定时来取",
        "NAS 或另一台电脑用密钥自动下载完整备份。这种密钥只能下载备份，看不了也改不了账",
        keyRows("backup") || `<p class="hint-text">还没有设备来取</p>`,
        button("生成密钥", "new-key", "backup")
      )}${cleanupCard}</div>`,
      card(
        "历史快照与恢复",
        `改错几笔账不用整库恢复，在<a href="#activity">操作记录</a>里单条撤销就行`,
        `${files
          .map((f) =>
            row(
              `${when(f.at)}${KIND_NAMES[f.kind] ? ` ${tag(KIND_NAMES[f.kind])}` : ""}`,
              `${fileSize(f.size)} · ${escapeHtml(f.name)}`,
              `<div class="btn-row">
                <a class="btn-mini" href="/api/v1/backups/${encodeURIComponent(f.name)}/download" download data-do="download">下载</a>
                ${button("恢复…", "preview-backup", f.name)}
                ${button("删除", "delete-backup", f.name, "btn-mini danger")}
              </div>`
            )
          )
          .join("") || `<p class="hint-text">还没有备份</p>`}
         ${files.length < backup.files.length ? button(`全部 ${backup.files.length} 份`, "all-backups", "", "btn-ghost full-width") : ""}`,
        `<label class="btn-mini">用下载过的恢复…<input type="file" accept=".zip,.db" class="sr-only" data-change="upload-backup" /></label>`
      )
    ),
  ].join("");
}

function openBackupScheduleForm() {
  const s = state.backup.schedule;
  const modeVal = s.enabled ? String(s.interval_days) : "off";
  const modes = [
    ["1", "每天自动备份（推荐）"],
    ["3", "每 3 天自动备份"],
    ["7", "每 7 天（每周）自动备份"],
    ["14", "每 14 天自动备份"],
    ["off", "关闭定时自动备份"],
  ];
  const keeps = [
    [7, "最近 7 天每日全留，更早按月留 1 份"],
    [14, "最近 14 天每日全留，更早按月留 1 份"],
    [30, "最近 30 天每日全留，更早按月留 1 份（默认）"],
    [90, "最近 90 天每日全留，更早按月留 1 份"],
    [180, "最近 180 天每日全留，更早按月留 1 份"],
  ];
  const hours = Array.from({ length: 24 }, (_, h) => [
    h,
    `${String(h).padStart(2, "0")}:00 之后${h === 3 ? "（默认凌晨空闲时段）" : ""}`,
  ]);

  const body = `
    <div class="field-group">
      <label for="bak-mode">自动备份频率</label>
      <select id="bak-mode">
        ${modes.map(([v, label]) => `<option value="${v}" ${v === modeVal ? "selected" : ""}>${label}</option>`).join("")}
      </select>
    </div>
    <div id="bak-detail-fields" class="${s.enabled ? "" : "hidden"}">
      <div class="field-group">
        <label for="bak-hour">每日触发时间点</label>
        <select id="bak-hour">
          ${hours.map(([h, label]) => `<option value="${h}" ${h === s.hour ? "selected" : ""}>${label}</option>`).join("")}
        </select>
        <p class="hint-text">若家里 NAS 夜间定时关机休眠，可改为白天开机后的时段</p>
      </div>
      <div class="field-group">
        <label for="bak-keep">快照完整保留天数</label>
        <select id="bak-keep">
          ${keeps.map(([d, label]) => `<option value="${d}" ${d === s.keep_days ? "selected" : ""}>${label}</option>`).join("")}
        </select>
      </div>
    </div>`;

  openForm({ title: "自动备份策略", body, submit: "保存策略" }, async () => {
    const mode = $("bak-mode").value;
    const enabled = mode !== "off";
    state.backup = await api("/api/v1/backups/schedule", {
      method: "PUT",
      json: {
        enabled,
        interval_days: enabled ? Number(mode) : s.interval_days,
        hour: Number($("bak-hour").value),
        keep_days: Number($("bak-keep").value),
      },
    });
    closeModal();
    showToast("自动备份策略已更新");
    await refresh();
  });
  $("bak-mode").onchange = () => {
    $("bak-detail-fields").classList.toggle("hidden", $("bak-mode").value === "off");
  };
}

async function openPreview(name) {
  const p = await api(`/api/v1/backups/${encodeURIComponent(name)}`);
  const total = (t) => {
    const yuan = t.total_yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2 });
    return `${t.count} 笔，共 ¥${yuan}${t.last_at ? `，记到 ${t.last_at.slice(0, 10)}` : ""}`;
  };
  const list = (title, { count, lines }) =>
    count
      ? `<div class="diff-group">
           <strong>${title} ${count} 笔</strong>
           ${lines.map((l) => `<div class="activity-line">${escapeHtml(l)}</div>`).join("")}
           ${count > lines.length ? `<div class="activity-line">还有 ${count - lines.length} 笔</div>` : ""}
         </div>`
      : "";
  const changes = list("会没有的", p.lost) + list("会变回去的", p.changed) + list("会回来的", p.returned);
  const back = p.new_members.length
    ? `备份里的「${escapeHtml(p.new_members.join("、"))}」现在不在成员里，会一起加回来，没有密码。`
    : "";
  openModal(`
    <h3>${p.kind === "uploaded" ? "换成上传的这份账本？" : `恢复到 ${when(p.at)} 的账本？`}</h3>
    <table class="diff-totals">
      <tr><th>现在</th><td>${total(p.now)}</td></tr>
      <tr><th>恢复后</th><td>${total(p.then)}</td></tr>
    </table>
    ${changes ? `<div class="diff-list">${changes}</div>` : ""}
    <p class="sheet-text">${changes ? "" : "账单和现在一样，只会把分类和商户记忆换回那时的样子。"}${back}成员、密码、登录设备和密钥都不变。恢复前会自动留一份现在的账本，后悔了可以再恢复回来。</p>
    <div class="btn-row">
      ${button("恢复到这一份", "restore-backup", name, "btn-primary grow")}
      ${button("取消", "close", "", "btn-outline")}
    </div>
  `);
}

/** 传回一份下载过的备份，返回它在清单里的名字。用 XMLHttpRequest 是因为 fetch 看不到上传进度。 */
function uploadBackup(file) {
  openModal(
    `
    <h3>上传备份</h3>
    <p id="upload-state" class="sheet-text">正在上传…</p>
    <button type="button" id="upload-cancel" class="btn-outline full-width">取消</button>`,
    { sticky: true }
  );
  return new Promise((resolve, reject) => {
    const limit = "。文件比较大的话，可能是服务器前面的反向代理限制了大小，Nginx 要调 client_max_body_size";
    const status = $("upload-state");
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/v1/backups/upload");
    xhr.responseType = "json";
    xhr.upload.onprogress = (e) => {
      const percent = Math.floor((e.loaded / e.total) * 100);
      status.textContent = percent < 100 ? `正在上传，${percent}%` : "传好了，正在检查…";
    };
    xhr.onload = () => {
      if (xhr.status === 201) resolve(xhr.response.name);
      else reject(new Error(xhr.response?.error || `上传失败 (${xhr.status})${xhr.status === 413 ? limit : ""}`));
    };
    xhr.onerror = () => reject(new Error(`上传中断了${limit}`));
    xhr.onabort = () => reject(new Error("已取消上传"));
    $("upload-cancel").onclick = () => xhr.abort();
    xhr.send(file);
  }).finally(closeModal);
}

/* ================= 导入账单 ================= */

const csvButton = (text, style) =>
  `<label class="${style}">${text}<input type="file" accept=".csv,.txt" class="sr-only" data-change="pick-csv" /></label>`;

function renderImport() {
  const head = pageHead("导入账单", "从别的记账软件搬过来时用。先看清楚会导入什么，确认了才写进账本");
  if (!state.importing) {
    return [
      head,
      state.imported ? `<p class="notice is-ok">${escapeHtml(state.imported)}</p>` : "",
      card(
        "导入外部账单表格",
        "钱迹导出的 CSV 可直接导入；其他软件或平台账单，只要表头含有“时间”（或“日期”）和“金额”即可识别。Excel 请先另存为 CSV",
        `<div class="import-dropzone" id="import-dropzone">
           <div class="import-dropzone-icon">${UI_ICONS.uploadCsv}</div>
           <strong>把 CSV 文件拖到这里，或者点下面选</strong>
           <div class="import-dropzone-tags">
             <span class="mini-tag">钱迹 CSV</span>
             <span class="mini-tag">微信支付账单</span>
             <span class="mini-tag">支付宝账单</span>
             <span class="mini-tag">通用收支表格</span>
           </div>
           ${csvButton("选择 CSV 文件", "btn-primary")}
         </div>`
      ),
    ].join("");
  }

  const { name, preview: p, choices } = state.importing;
  const undecided = [...p.members, ...p.categories].filter((x) => x.to === null).length;
  const total = p.total_yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2 });
  const skipped = [
    p.known ? `${p.known} 笔以前导入过` : "",
    p.skipped ? `${p.skipped} 行是收入、转账或已经全退了的` : "",
  ].filter(Boolean);
  const doubtful = choices.twins ? p.twins.count : 0;
  const count = p.count + doubtful;
  const submit = undecided
    ? `<button type="button" class="btn-primary" disabled>还有 ${undecided} 项没选</button>`
    : count
      ? button(`导入 ${count} 笔`, "run-import", "", "btn-primary")
      : "";

  /** 文件里的一种叫法归到哪里。没选好的标出来 */
  const picker = (attrs, x, options, unnamed) => `
    <div class="rule-row">
      <div class="row-main"><strong>${escapeHtml(x.name || unnamed)}</strong> <span class="hint-text">${x.count} 笔</span></div>
      <select class="pill-select ${x.to === null ? "is-missing" : ""}" aria-label="${escapeHtml(x.name || unnamed)}归到哪里" ${attrs} data-id="${escapeHtml(x.name)}">
        ${x.to === null ? `<option value="">请选择</option>` : ""}
        ${options.map((o) => `<option value="${o.id}" ${o.id === x.to ? "selected" : ""}>${escapeHtml(o.name)}</option>`).join("")}
        ${x.name && !options.some((o) => o.name === x.name) ? `<option value="new" ${x.to === "new" ? "selected" : ""}>新建「${escapeHtml(x.name)}」</option>` : ""}
      </select>
    </div>`;
  const people = state.users.map((u) => ({ id: u.id, name: `${u.name}${u.is_active ? "" : "（已停用）"}` }));
  const categories = state.categories.filter((c) => c.is_active);
  const list = ({ count: n, lines }) =>
    `<div class="diff-list">${lines.map((l) => `<div class="activity-line">${escapeHtml(l)}</div>`).join("")}
      ${n > lines.length ? `<div class="activity-line">还有 ${n - lines.length} 条</div>` : ""}</div>`;

  return [
    head,
    card(
      escapeHtml(name),
      "",
      `<p class="sheet-text">${p.count ? `会导入 ${p.count} 笔，共 ¥${total}，从 ${p.first} 到 ${p.last}。` : "没有新的支出要导入。"}${
        doubtful ? `另外 ${doubtful} 笔疑似记过的放到「待核对」。` : ""
      }${skipped.length ? `${skipped.join("，")}，跳过。` : ""}</p>
      <div class="btn-row">${submit}${csvButton("换个文件", "btn-outline")}${button("取消", "cancel-import", "", "btn-outline")}</div>`
    ),
    p.samples.length
      ? card(
          "导入后是这样",
          "先看最近的几笔。不对的话，在下面改好再导入",
          `<div class="table-scroll">
             <table class="sample-table">
               <thead><tr><th>日期</th><th>成员</th><th>分类</th><th>备注 / 商户</th><th>金额</th></tr></thead>
               <tbody>${p.samples
                 .map(
                   (s) =>
                     `<tr>` +
                     `<td>${escapeHtml(s.date)}</td>` +
                     `<td class="${s.member ? "" : "is-unmapped"}">${escapeHtml(s.member || "没选是谁")}</td>` +
                     `<td class="${s.category ? "" : "is-unmapped"}">${escapeHtml(s.category || "没选分类")}</td>` +
                     `<td>${escapeHtml(s.note || "没写备注")}</td>` +
                     `<td>${escapeHtml(s.amount)}</td>` +
                     `</tr>`
                 )
                 .join("")}</tbody>
             </table>
           </div>`
        )
      : "",
    sideBySide(
      p.members.length ? card("是谁的账", "", p.members.map((m) => picker('data-change="import-member"', m, people, "文件里没写是谁的")).join("")) : "",
      p.categories.length
        ? card(
            "归到哪个分类",
            "左边是文件里的分类。几个并成一个的，原来的叫法会留在备注里",
            p.categories.map((c) => picker('data-change="import-category"', c, categories, "文件里没写分类的")).join("")
          )
        : ""
    ),
    sideBySide(
      p.twins.count
        ? card(
            `${p.twins.count} 笔疑似已经记过`,
            "同一个人、同一天、同样的金额，账本里已经有了，所以不导入",
            `${list(p.twins)}
             <label class="check-line"><input type="checkbox" data-change="import-twins" ${choices.twins ? "checked" : ""} />也导入，放到「待核对」里逐笔看</label>`
          )
        : "",
      p.problems.count ? card(`${p.problems.count} 行没法导入`, "需要的话，导入后手动补记", list(p.problems)) : ""
    ),
  ].join("");
}

function sendImport(path, { name, data, choices }) {
  const form = new FormData();
  form.append("file", data, name);
  form.append("choices", JSON.stringify(choices));
  return api(`/api/v1${path}`, { method: "POST", body: form });
}

// state.importing 永远是画面上看到的那一份；选了新的、结果还没回来时先记在 draftImport
let draftImport = null;
let importTurn = 0; // 选得快时，先问的可能后到，只认最后一次问的

/** 换了文件或选项，都让服务器重新算一遍会导入什么 */
async function previewImport(draft) {
  const turn = ++importTurn;
  draftImport = draft;
  try {
    const preview = await sendImport("/import/preview", draft);
    if (turn === importTurn) state.importing = { ...draft, preview };
  } finally {
    if (turn === importTurn) {
      draftImport = null;
      shown = ""; // 没成的话，下拉框也要退回原来选的
      render();
    }
  }
}

function leaveImport() {
  importTurn += 1; // 还没回来的结果不要了
  draftImport = state.importing = null;
}

/** 接着刚选的往下改：前一项的结果还没回来，也不会丢 */
const changeImport = (change) => {
  const now = draftImport ?? state.importing;
  return previewImport({ ...now, choices: change(now.choices) });
};

const chooseImport = (kind) => (name, select) => {
  const to = select.value === "new" ? "new" : Number(select.value);
  return changeImport((choices) => ({ ...choices, [kind]: { ...choices[kind], [name]: to } }));
};

const pickCsv = async (file) => {
  // 先读进内存：选完又去改了这个文件的话，浏览器就不让再读了
  const data = new Blob([await file.arrayBuffer()]);
  await previewImport({ name: file.name, data, choices: { categories: {}, members: {}, twins: false } });
};

/* ================= 操作记录 ================= */

const LOG_KINDS = [
  ["", "修改和删除"],
  ["expense", "只看账单的修改"],
  ["ledger", "只看分类和商户记忆"],
  ["account", "只看成员、密钥和备份"],
  ["all", "全部，包括新记的账"],
];

function renderActivity() {
  const { show, by, items, hasMore } = state.log;
  const helpers = state.keys.filter((k) => k.scope === "assistant");
  const people = [
    ["", "所有人"],
    ...state.users.map((u) => [`user:${u.id}`, `${u.name}${u.is_active ? "" : "（已停用）"}`]),
    ["assistant", "AI 助理"],
    ...helpers.map((k) => [`assistant:${k.id}`, `AI 助理 · ${k.name}`]),
    ["system", "自动识别等后台任务"],
  ];
  if (!people.some(([v]) => v === by)) people.push([by, "AI 助理（已停用）"]); // 正筛着它的时候把它停用了
  const select = (label, name, options, current) => `
    <select class="pill-select" aria-label="${label}" data-change="${name}">
      ${options.map(([v, text]) => `<option value="${v}" ${v === current ? "selected" : ""}>${escapeHtml(text)}</option>`).join("")}
    </select>`;
  return `
    ${pageHead("操作记录", "谁在什么时候改了什么。改错的账点「恢复」就能回到改之前")}
    <section class="section-card">
      <div class="btn-row log-filters">
        ${select("看哪些操作", "log-show", LOG_KINDS, show)}
        ${select("看谁的操作", "log-by", people, by)}
      </div>
      ${activityRows(items) || `<p class="hint-text">没有符合条件的记录</p>`}
      ${hasMore ? button("加载更早的", "older-log", "", "btn-outline full-width mt-12") : ""}
    </section>`;
}

async function filterLog(change) {
  const { show, by } = state.log;
  Object.assign(state.log, change);
  try {
    await reloadLog(true);
  } catch (err) {
    Object.assign(state.log, { show, by }); // 没读到，下拉框要退回原来选的
    shown = "";
    throw err;
  } finally {
    render();
  }
}

/* ================= 弹窗表单与动作 ================= */

/** 弹窗里的表单：提交时按钮变灰；出错就把原因写在表单里，填好的内容不会丢。 */
function openForm({ title, body, submit, busy = "请稍等…", belowError = "" }, onSubmit) {
  openModal(`
    <h3>${title}</h3>
    <form id="sheet-form">
      ${body}
      <div class="btn-row">
        <button type="submit" id="sheet-submit" class="btn-primary grow">${submit}</button>
        ${button("取消", "close", "", "btn-outline")}
      </div>
      <div id="sheet-error" class="form-error" role="alert"></div>
      ${belowError}
    </form>
  `);
  const [form, submitBtn, error] = [$("sheet-form"), $("sheet-submit"), $("sheet-error")];
  form.querySelector("input, select").focus();
  form.onsubmit = async (e) => {
    e.preventDefault();
    error.textContent = "";
    try {
      await whileBusy(submitBtn, busy, onSubmit);
    } catch (err) {
      if (form.isConnected) error.textContent = err.message;
      else showToast(err.message); // 等结果时弹窗已经被关掉了
    }
  };
}

/** 要等一会儿的操作：按钮先变灰、换句话，做完恢复原样。 */
async function whileBusy(btn, text, work) {
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = text;
  try {
    return await work();
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

const del = (path) => api(`/api/v1${path}`, { method: "DELETE" });
const patch = (path, json) => api(`/api/v1${path}`, { method: "PATCH", json });

/** 名字对应 data-do / data-change；参数是 data-id、元素本身、事件 */
const ACTIONS = {
  close: closeModal,
  "sign-out": signOut,
  ...FLOW_ACTIONS,
  ...STATS_ACTIONS,
  ...RULES_ACTIONS,

  "retry-jobs": (_, btn) =>
    whileBusy(btn, "重试中…", async () => {
      for (const j of stuckJobs()) await post(`/inbox/${j.id}/retry`); // 每份都等到识别完才返回
      await refresh();
      const left = stuckJobs().length;
      showToast(left ? `还有 ${left} 份没识别成，原图都在，会自动再试` : "都识别好了");
    }),
  async "review-by"(by) {
    if (by === state.review.by) return;
    if (by === "model" && !state.models.slots.main && !state.models.slots.fallback) {
      return showToast("还没有识别模型，先在上面添加一个");
    }
    await api("/api/v1/review", { method: "PUT", json: { by } });
    showToast(by === "off" ? "已关闭每晚复核" : `每晚复核改由${REVIEWERS[by]}来做`);
    await refresh();
  },
  "review-now": (_, btn) =>
    whileBusy(btn, "正在复核…", async () => {
      try {
        const { done } = await post("/review/run");
        const found = [done.fixed && `改了 ${done.fixed} 笔`, done.asked && `${done.asked} 笔要你们看一眼`].filter(Boolean);
        showToast(done.looked ? `看了 ${done.looked} 笔，${found.join("，") || "都没问题"}` : "最近两天没有要复核的账", "", null, 6000);
      } finally {
        await refresh();
      }
    }),
  "inspect-job": (id) => openJobDetail(Number(id)),
  "zoom-job-pic": (_, btn) => btn.classList.toggle("is-full"),
  "recheck-job-shot": (raw, btn) =>
    whileBusy(btn, "识别中…", async () => {
      const [jobId, idx] = String(raw).split(":").map(Number);
      const res = await post(`/inbox/${jobId}/recheck`, { file_index: idx });
      await refresh();
      await openJobDetail(jobId);
      showToast(res.status === "done" ? `重新识别完成（新增 ${res.inserted_count || 0} 笔）` : res.message || "已提交");
    }),
  "retry-one-job": (id, btn) =>
    whileBusy(btn, "识别中…", async () => {
      const res = await post(`/inbox/${id}/retry`);
      await refresh();
      showToast(res.status === "done" ? `识别完成，记了 ${res.inserted_count || 0} 笔` : `仍未识别成功：${res.error || "稍后自动再试"}`);
    }),
  async "discard-job"(id) {
    if (!window.confirm("放弃这条识别任务？不再自动重试，已入账的部分不受影响。")) return;
    await post(`/inbox/${id}/discard`);
    showToast("已放弃该条识别任务");
    await refresh();
  },

  invite: openInvite,
  "edit-member": (id) => openMemberForm(memberById(id)),
  "send-link": async (id) => showLink(await post("/members/invites", { user_id: Number(id) })),
  "link-my-device": async () => showLink(await post("/passkeys/link"), { forSelf: true }),
  async "cancel-invite"(id) {
    await del(`/members/invites/${id}`);
    showToast("链接已作废");
    await refresh();
  },
  async "disable-member"(id) {
    const { id: userId, name } = memberById(id);
    const helpers = state.keys.filter((k) => k.user_id === userId).map((k) => k.name);
    const heir = activeUsers().find((u) => u.id !== userId);
    const effects = [
      "TA 的设备会全部退出，不能再登录，也不能再记到 TA 名下。",
      helpers.length ? `助理「${helpers.join("、")}」默认记给 TA 的账，以后记给「${heir.name}」。` : "",
      "以前的账都还在，之后可以恢复。",
    ];
    if (!window.confirm(`停用「${name}」？${effects.join("")}`)) return;
    await patch(`/members/${id}`, { disabled: true });
    showToast(`已停用「${name}」`);
    await refresh();
  },
  async "enable-member"(id) {
    await patch(`/members/${id}`, { disabled: false });
    const m = memberById(id);
    const pwOn = Boolean(state.memberAuth?.password_login);
    const canSignIn = m.passkey_count > 0 || (pwOn && m.has_password);
    showToast(
      canSignIn
        ? "已恢复，用原有的凭证就能登录"
        : pwOn
          ? "已恢复，发个链接让 TA 设置登录凭证"
          : "已恢复，发个绑定链接让 TA 绑定通行密钥"
    );
    await refresh();
  },
  "bind-my-passkey": (_, btn) =>
    whileBusy(btn, "请验证设备…", async () => {
      const { options } = await post("/passkeys/register/begin");
      const credential = await createPasskeyCredential(options);
      await post("/passkeys/register/finish", { credential, home_screen: isStandalone() });
      showToast("通行密钥已绑定");
      await refresh();
    }),
  async "delete-passkey"(id) {
    const pk = state.passkeys.find((p) => p.id === Number(id));
    if (!pk) return;
    const ownerPks = state.passkeys.filter((p) => p.user_id === pk.user_id);
    const mine = pk.user_id === state.actor.user_id;
    const owner = memberById(pk.user_id);
    const lastWayIn = ownerPks.length <= 1 && !(state.memberAuth?.password_login && owner?.has_password);
    const ask = `删除「${pk.user_name}」的通行密钥（${pk.label}）？`;
    const after = mine ? "这是你唯一的登录方式，删掉后一退出就登不上了。" : "这是 TA 唯一的登录方式，删掉后要重新发链接才能再登录。";
    const warn = lastWayIn ? `${ask}\n\n${after}` : ask;
    if (!window.confirm(warn)) return;
    await del(`/passkeys/${id}`);
    showToast("已删除这把通行密钥");
    await refresh();
  },
  async "toggle-password-login"() {
    const pwOn = Boolean(state.memberAuth?.password_login);
    if (!pwOn) {
      if (!window.confirm("重新开启密码登录？开启后登录页和个人设置会恢复显示密码功能。")) return;
      await api("/api/v1/auth/policy", { method: "PUT", json: { password_login_enabled: true } });
      showToast("已开启密码登录");
      await refresh();
      return;
    }
    const me = memberById(state.actor.user_id);
    if (!me?.passkey_count) {
      showToast("请先点你卡片上的「绑本机密钥」绑定至少一把通行密钥，再关闭密码登录");
      return;
    }
    const unbound = state.members.filter((m) => !m.disabled_at && !m.passkey_count).map((m) => m.name);
    const body = `
      <p class="sheet-text">关闭后，登录页与个人设置将彻底隐藏密码功能，服务端同时停用密码登录和改密接口，只允许通过通行密钥登录。</p>
      ${
        unbound.length
          ? `<div class="auth-notice">「${escapeHtml(unbound.join("、"))}」还没有绑定通行密钥：已登录的手机不会掉线并会提示补绑，未登录设备需由你发绑定链接。</div>`
          : ""
      }
      <label class="check-line mb-8">
        <input id="clear-old-passwords" type="checkbox" ${unbound.length ? "" : "checked"} />
        <span>同时清除数据库里已保存的旧密码（以后若重新开启密码登录，需重发链接设密码）</span>
      </label>`;
    openForm({ title: "关闭密码登录", body, submit: "确认关闭密码登录" }, async () => {
      await api("/api/v1/auth/policy", {
        method: "PUT",
        json: { password_login_enabled: false, clear_passwords: $("clear-old-passwords").checked },
      });
      closeModal();
      showToast("已关闭密码登录，现在仅使用通行密钥");
      await refresh();
    });
  },
  async kick(id) {
    await del(`/devices/${id}`);
    showToast("已让这台设备下线");
    await refresh();
  },

  "edit-model": openModelForm,
  "test-model": (slot, btn) =>
    whileBusy(btn, "测试中…", async () => {
      const { protocol, base_url, model } = state.models.slots[slot];
      state.modelTests[slot] = await post(`/ai/${slot}/test`, { protocol, base_url, model });
      render();
    }),
  async "remove-model"(slot) {
    if (!window.confirm(`不再使用${SLOT_NAMES[slot]}？这里保存的密钥会一起删掉，以后再用要重新填。`)) return;
    await del(`/ai/${slot}`);
    delete state.modelTests[slot];
    await refresh();
  },
  async "use-env"() {
    if (!window.confirm("改回用 .env 里的配置？在这里保存的模型和密钥会删掉。")) return;
    await del("/ai");
    state.modelTests = {};
    await refresh();
  },

  connect: openConnect,
  "new-key": openKeyForm,
  async "key-owner"(id, select) {
    try {
      await patch(`/keys/${id}`, { user_id: select.value });
      showToast("已修改");
    } finally {
      shown = ""; // 没改成的话，下拉框要退回原来的
      await refresh();
    }
  },
  "get-skill": openSkillForm,
  async "revoke-key"(id) {
    const key = state.keys.find((k) => k.id === Number(id));
    const what = key.origin === "oauth" ? `「${key.name}」` : `「${key.name}」的密钥`;
    if (!window.confirm(`停用${what}？它会立刻连不上，已经记的账不受影响。`)) return;
    await del(`/keys/${id}`);
    showToast("已停用");
    await refresh();
  },

  async download(_, link, e) {
    if (isStandalone()) {
      e.preventDefault(); // 主屏幕打开的没有下载管理，要走系统的分享面板存到“文件”
      const isDb = link.href.endsWith("/download");
      const fname = isDb ? decodeURIComponent(link.href.split("/").at(-2)) : `chaimi-${todayStr()}.zip`;
      showToast("正在准备备份文件…", "", null, 5000);
      await saveFile(link.href, fname, isDb ? "application/octet-stream" : "application/zip");
    }
    setTimeout(guarded(refresh), 3000); // 更新“上次存到别处”
  },
  "backup-schedule": openBackupScheduleForm,
  async "delete-backup"(name) {
    if (!window.confirm(`删除历史备份快照「${name}」？删除后不可找回（不影响当前账本）。`)) return;
    state.backup = await del(`/backups/${encodeURIComponent(name)}`);
    showToast("已删除该份备份快照");
    await refresh();
  },
  "cleanup-storage": (daysStr, btn) =>
    whileBusy(btn, "清理中…", async () => {
      const days = Number(daysStr) || 0;
      const msg =
        days === 0
          ? "清空整个回收站，连同放弃的识别任务和用不着的截图？清掉的账单不能再恢复。"
          : `清掉 ${days} 天前删除的账单、放弃的识别任务，还有用不着的截图？清掉的账单不能再恢复。`;
      if (!window.confirm(msg)) return;
      const res = await post("/storage/cleanup", { older_than_days: days });
      state.backup = res.backup;
      showToast(
        res.purged_bills || res.purged_images || res.purged_jobs
          ? `清掉了 ${res.purged_bills} 笔已删账单、${res.purged_jobs} 条放弃的任务、${res.purged_images} 张截图，腾出 ${fileSize(res.freed_bytes)}`
          : "没有需要清理的过期项"
      );
      await refresh();
    }),
  "backup-now": (_, btn) =>
    whileBusy(btn, "正在备份…", async () => {
      try {
        await post("/backups");
        showToast("备份好了");
      } finally {
        await refresh();
      }
    }),
  "all-backups"() {
    state.showAllBackups = true;
    render();
  },
  "preview-backup": (name, btn) => whileBusy(btn, "正在比较…", () => openPreview(name)),
  "restore-backup": (name, btn) =>
    whileBusy(btn, "正在恢复…", async () => {
      const after = await post(`/backups/${encodeURIComponent(name)}/restore`);
      closeModal();
      showToast(`恢复好了，现在有 ${after.count} 笔账。原来的留在清单最上面`, "", null, 8000);
      await refresh();
    }),
  async "upload-backup"(_, input) {
    const [file] = input.files;
    input.value = ""; // 同一个文件再选一次也要有反应
    if (!file) return;
    const name = await uploadBackup(file);
    await refresh();
    await openPreview(name);
  },

  async "pick-csv"(_, input) {
    const [file] = input.files;
    input.value = "";
    if (file) await pickCsv(file);
  },
  "import-member": chooseImport("members"),
  "import-category": chooseImport("categories"),
  "import-twins": (_, box) => changeImport((choices) => ({ ...choices, twins: box.checked })),
  "cancel-import"() {
    leaveImport();
    render();
  },
  "run-import"(_, btn) {
    if (draftImport) return showToast("正在按刚选的重新算，等数字变了再点导入"); // 看到的是什么，导入的就是什么
    const chosen = state.importing;
    return whileBusy(btn, "正在导入…", async () => {
      const done = await sendImport("/import", chosen);
      const review = done.to_review ? `，其中 ${done.to_review} 笔要核对一下` : "";
      state.imported = `从 ${chosen.name} 导入了 ${done.count} 笔${review}。导错了，在操作记录里撤销就行。`;
      leaveImport();
      await refresh();
      window.scrollTo(0, 0);
      offerUndo(`导入了 ${done.count} 笔${review}`, done.batch, () => {
        state.imported = "";
        return refresh();
      });
    });
  },

  async undo(id) {
    await post(`/changes/${id}/undo`);
    state.imported = ""; // 撤销的可能就是刚才那次导入
    showToast("已恢复到这次操作之前");
    await refresh();
  },
  async expand(id) {
    const list = currentSection() === "activity" ? state.log : { items: state.recent };
    const items = await expandActivity(list.items, Number(id));
    if (list === state.log) state.log.items = items;
    else state.recent = items;
    render();
  },
  "log-show": (_, select) => filterLog({ show: select.value }),
  "log-by": (_, select) => filterLog({ by: select.value }),
  async "log-of"(who) {
    await filterLog({ show: "", by: who });
    location.hash = "activity";
  },
  "older-log": (_, btn) =>
    whileBusy(btn, "正在读取…", async () => {
      const { items } = state.log;
      const page = await fetchLog(items.at(-1)?.id);
      if (state.log.items !== items) return; // 等的时候换了筛选，接上去就混了
      Object.assign(state.log, { items: items.concat(page.items), hasMore: page.has_more });
      render();
    }),
};

for (const [event, attr] of [
  ["click", "do"],
  ["change", "change"],
  ["input", "input"],
]) {
  document.addEventListener(event, (e) => {
    const el = e.target.closest(`[data-${attr}]`);
    if (el) guarded(ACTIONS[el.dataset[attr]])(el.dataset.id, el, e);
  });
}

// 电脑上可以直接把 CSV 账单拖进导入区。没拖准也要拦下，不然浏览器会离开后台，去打开那个文件
const draggingFile = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
document.addEventListener("dragover", (e) => {
  if (!draggingFile(e)) return;
  e.preventDefault();
  e.target.closest?.("#import-dropzone")?.classList.add("is-dragover");
});
document.addEventListener("dragleave", (e) => {
  const zone = e.target.closest?.("#import-dropzone");
  if (zone && !zone.contains(e.relatedTarget)) zone.classList.remove("is-dragover");
});
document.addEventListener("drop", (e) => {
  if (!draggingFile(e)) return;
  e.preventDefault();
  const zone = e.target.closest?.("#import-dropzone");
  zone?.classList.remove("is-dragover");
  const [file] = e.dataTransfer.files;
  if (zone && file) guarded(pickCsv)(file);
});

/* ================= 启动 ================= */

document.addEventListener("signed-out", () => location.replace("/?next=admin"));
document.addEventListener("admin-rerender", () => {
  shown = { section: "", blocks: [] };
  render();
});
document.addEventListener("admin-reload", guarded(refresh));

window.addEventListener(
  "hashchange",
  guarded(async () => {
    closeModal();
    if (!state.models) return; // 还没取到数据，或者不是管理员
    render(); // 先用手头的数据画出来，再去取新的
    window.scrollTo(0, 0);
    await refresh();
  })
);

// 页面可能开着好几天，切回来时更新一下
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && state.models) guarded(refresh)();
});

async function boot() {
  try {
    const meta = await api("/api/v1/meta");
    state.actor = meta.actor;
    state.auth = meta.auth;
    if (state.actor.role !== "admin") {
      $("admin-nav").classList.add("hidden");
      $("admin-me").textContent = state.actor.user_name;
      $("admin-main").innerHTML = `${pageHead("只有管理员能进")}
        <p class="sheet-text">你现在用「${escapeHtml(state.actor.user_name)}」登录着，是普通成员。需要的话，请管理员在这里把你设为管理员。</p>`;
      return;
    }
    retireLegacyToken();
    await refresh();
  } catch (err) {
    showToast(err.message, "重试", boot, 24 * 3600 * 1000);
  }
}

boot();
