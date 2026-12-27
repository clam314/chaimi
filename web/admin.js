// 管理后台：概览、成员与设备、AI 与助理、备份与恢复、导入账单、操作记录。主要在电脑上用，手机也能打开。
//
// 每一栏是一个返回 HTML 的函数，只读 state；按钮和下拉框用 data-do / data-change 标明动作，统一在 ACTIONS 里处理。
// 改动之后一律 refresh()：重新取数据、重画当前栏目，不去猜页面上哪里要跟着变。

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
import { UI_ICONS } from "./icons.js";
import {
  DAY_MS,
  activityRows,
  adminProblems,
  describeAi,
  deviceRows,
  deviceSeen,
  elapsed,
  expandActivity,
  lastUsed,
  offerUndo,
  passwordInput,
  post,
  signOut,
  when,
} from "./parts.js";

const BACKUPS_SHOWN = 8;

Object.assign(state, {
  members: [],
  invites: [],
  devices: [],
  keys: [],
  models: null, // { slots: { main, fallback }, problems, saved, env_available }
  modelTests: {}, // main / fallback -> 最近一次“测试连接”的结果
  backup: null,
  flow: null,
  showAllBackups: false,
  toReview: [],
  jobs: [],
  recent: [],
  log: { show: "", by: "", items: [], hasMore: false },
  importing: null, // 选好了还没导入的文件：{ name, data, choices, preview }
  imported: "", // 刚导入完说的那句话
});

/* ================= 取数据 ================= */

async function loadState() {
  const noBackupInfo = (err) => ({ error: err.message, last_at: "", count: 0, files: [], copied_at: "" });
  const get = (path) => api(`/api/v1${path}`);
  const [meta, people, { devices }, { keys }, models, backup, review, inbox, activity, flow] = await Promise.all([
    get("/meta"),
    get("/members"),
    get("/devices?all=1"),
    get("/keys"),
    get("/ai"),
    get("/backups").catch(noBackupInfo), // 磁盘出了问题时，正要靠这个页面看到原因
    get("/review-queue"),
    get("/inbox/recent"),
    get("/changes"),
    get("/flow"),
  ]);
  Object.assign(state, {
    actor: meta.actor,
    users: meta.users,
    categories: meta.categories,
    ai: meta.ai,
    members: people.members,
    invites: people.invites,
    devices,
    keys,
    models,
    backup,
    toReview: review.items,
    jobs: inbox.jobs,
    recent: activity.items,
    flow,
  });
}

const fetchLog = (before = 0) => {
  const { show, by } = state.log;
  const what = show === "all" ? { all: 1 } : { topic: show };
  return api(`/api/v1/changes?${new URLSearchParams({ ...what, by, before })}`);
};

/** 重新取已经翻到的那些操作记录，免得恢复一条之后又要从头往下翻。 */
async function reloadLog() {
  const { show, by, items: old } = state.log;
  const oldest = old.at(-1)?.id ?? Infinity;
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
  await Promise.all([loadState(), currentSection() === "activity" && reloadLog()]);
  render();
}

/* ================= 页面骨架 ================= */

const SECTIONS = {
  overview: renderOverview,
  flow: renderFlow,
  members: renderMembers,
  ai: renderAi,
  backup: renderBackup,
  import: renderImport,
  activity: renderActivity,
};

function currentSection() {
  const name = location.hash.slice(1);
  return Object.hasOwn(SECTIONS, name) ? name : "overview";
}

let shown = "";
function render() {
  const section = currentSection();
  document.querySelectorAll("#admin-nav a").forEach((a) => {
    if (a.hash === `#${section}`) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  $("admin-me").textContent = state.actor.user_name;
  const html = SECTIONS[section]();
  if (html === shown) return; // 没变化就不重画，免得打断正在操作的下拉框
  const controls = () => [...$("admin-main").querySelectorAll("[data-change]")];
  const at = controls().indexOf(document.activeElement);
  $("admin-main").innerHTML = shown = html;
  controls()[at]?.focus({ preventScroll: true }); // 用键盘的人可以接着往下选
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
  const { backup, toReview, ai } = state;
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
    ? "交上来的截图都识别好了"
    : byModel
      ? escapeHtml(reason || "原图都在，会自动再试")
      : `最早一份 ${oldest(stuck)} 交上来`;

  return [
    pageHead("概览", "", `<a class="btn-outline" href="#flow">查看运转全景图 →</a>`),
    ...adminProblems(backup, ai).map(
      (p) => `<a class="notice is-alert" href="#${p.section}">${escapeHtml(p.text)}<span class="notice-go">去看看</span></a>`
    ),
    `<div class="tiles">
      ${tile(
        "上次备份",
        backup.last_at ? when(backup.last_at) : "还没有",
        backup.last_at ? `保留着 ${backup.count} 份` : "每天凌晨 3 点后自动进行",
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
    ),
  ].join("");
}

function memberLine(m) {
  const latest = new Map(); // 每种设备只说最近用的那台；接口已经按最近使用排好
  for (const d of devicesOf(m)) {
    const platform = d.device.split(" · ")[0];
    if (!latest.has(platform)) latest.set(platform, `${escapeHtml(platform)} ${deviceSeen(d)}`);
  }
  const hint = [...latest.values()].join("，") || (m.has_password ? "没有登录着的设备" : "还没设密码，登录不了");
  return row(memberTitle(m), hint, `<a class="btn-mini" href="#members">管理</a>`);
}

/* ================= 运转全景 ================= */

const FLOW_ARROW_SVG = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 12h15m0 0-5-5m5 5-5 5"/></svg>`;

function flowSourceCount(src) {
  return state.flow?.ledger?.by_source?.[src]?.count || 0;
}

function renderFlow() {
  const { ai, models, backup, keys, devices } = state;
  const flow = state.flow || {
    ledger: { active_count: 0, active_yuan: 0, deleted_count: 0, active_categories: 0, by_source: {} },
    review: { question_count: 0, held_count: 0 },
    inbox: { jobs_done: 0, jobs_waiting: 0, jobs_failed: 0, rows_recorded: 0, rows_filtered: 0, rows_refund: 0 },
    rules: { total: 0, user_taught: 0, hits: 0 },
  };
  const mainModel = models?.slots?.main;
  const spareModel = models?.slots?.fallback;
  const assistantOn = Boolean(ai?.assistant?.enabled);
  const assistantName = ai?.assistant?.name || "外部 AI 助理";
  const backupKeys = keys.filter((k) => k.scope === "backup").length;
  const stuck = stuckJobs();
  const hasAttention = Boolean(backup.error || ai.problems.length || stuck.length);

  const inboxActive = ai.recognizer !== "none";
  const waitingCnt = flow.inbox.jobs_waiting + flow.inbox.jobs_failed;
  const aiEntryCount = flowSourceCount("ai_image") + flowSourceCount("ai_text");

  const nodeCard = ({ id, icon, title, pill, pillCls = "", desc, metric, idle = false, warn = false, body = "" }) => `
    <button type="button" class="flow-node ${idle ? "is-idle" : ""} ${warn ? "is-warn" : ""}" data-do="flow-node" data-id="${id}">
      <div class="flow-node-top">
        <span class="flow-node-title-wrap">
          <span class="flow-node-icon">${icon}</span>
          <span class="flow-node-title">${title}</span>
        </span>
        <span class="flow-pill ${pillCls}">${pill}</span>
      </div>
      <div class="flow-node-desc">${desc}</div>
      ${body}
      ${metric ? `<span class="flow-node-metric">${metric}</span>` : ""}
    </button>`;

  const relayBody = `
    <div class="relay-steps">
      <div class="relay-step ${mainModel ? "" : "is-off"}">
        <span class="relay-step-left">
          <span class="relay-dot"></span>
          <span class="relay-step-name">① 主模型：${escapeHtml(mainModel ? mainModel.model : "未配置")}</span>
        </span>
        <span>${mainModel ? "主力优先" : "已跳过"}</span>
      </div>
      <div class="relay-arrow">↓ 超时或报错时自动切换</div>
      <div class="relay-step ${spareModel ? "" : "is-off"}">
        <span class="relay-step-left">
          <span class="relay-dot"></span>
          <span class="relay-step-name">② 备用模型：${escapeHtml(spareModel ? spareModel.model : "未配置（可选）")}</span>
        </span>
        <span>${spareModel ? "双保险" : "未启用"}</span>
      </div>
      <div class="relay-arrow">↓ 模型断联兜底 / 纯助理模式</div>
      <div class="relay-step ${assistantOn ? "" : "is-off"}">
        <span class="relay-step-left">
          <span class="relay-dot"></span>
          <span class="relay-step-name">③ 助理代识图：${escapeHtml(assistantOn ? assistantName : "未接助理")}</span>
        </span>
        <span>${assistantOn ? "拉取回填" : "未启用"}</span>
      </div>
    </div>`;

  const funnelBody = `
    <div class="funnel-lanes">
      <div class="funnel-lane">
        <strong>自动静默过滤（已拦 ${flow.inbox.rows_filtered} 行）</strong>
        长截图重叠行、家人互转、收入与还款自动跳过，留底在识别记录可查
      </div>
      <div class="funnel-lane lane-ask">
        <strong>先入账再打问号（当前 ${flow.review.question_count} 笔）</strong>
        只写“拼多多/美团”看不出买啥的：先算进总额，72 小时不管自动消标
      </div>
      <div class="funnel-lane lane-hold">
        <strong>挂起防重复算钱（当前 ${flow.review.held_count} 笔）</strong>
        先手记后传图撞车、≥¥200 陌生个人转账、全额退款：确认前不计入总支出
      </div>
    </div>`;

  return [
    pageHead("运转全景", "一图看懂家里人怎么记账、AI 与外部助理怎么接力处理，以及数据最终落到哪里"),
    `<div class="flow-pulse-card">
      <div class="flow-pulse-top">
        <div style="flex:1;min-width:240px;">
          <span class="flow-live-pill ${hasAttention ? "is-warn" : ""}">${
            hasAttention ? "有待处理提醒" : "全链路正常运转"
          }</span>
          <h3 class="flow-pulse-title">${escapeHtml(describeAi(ai))}</h3>
          <p class="flow-pulse-sub">轻点下方任意模块卡片，可查看三句大白话说明并直达对应设置。</p>
        </div>
        <div class="flow-kpis">
          <div class="flow-kpi"><span>正式入账支出</span><strong>${flow.ledger.active_count} 笔</strong></div>
          <div class="flow-kpi"><span>熟店自动归类</span><strong>${flow.rules.hits} 次</strong></div>
          <div class="flow-kpi"><span>本机备份快照</span><strong>${backup.count} 份</strong></div>
        </div>
      </div>
    </div>`,
    `<div class="flow-legend-bar">
      <span class="flow-legend-item"><span class="flow-line-sample"></span>实线框：当前已接通生效</span>
      <span class="flow-legend-item"><span class="flow-line-sample is-dashed"></span>虚线框：可选能力（未配置，不影响日常记账）</span>
    </div>`,
    `<div class="flow-board">
      <div class="flow-col">
        <div class="flow-col-head"><span class="flow-step-num">1</span><span>家人怎么记进来（客户端入口）</span></div>
        ${nodeCard({
          id: "manual",
          icon: UI_ICONS.tabRecord,
          title: "手机随手记",
          pill: "随时可用",
          desc: "手机主屏幕点选分类敲数字键盘，不经 AI，毫秒级直接写入账本。",
          metric: `累计手记 ${flowSourceCount("manual")} 笔 · 登录设备 ${devices.length} 台`,
        })}
        ${nodeCard({
          id: "inbox",
          icon: UI_ICONS.camera,
          title: "拍截图 / 一句话",
          pill: !inboxActive ? "已收起" : waitingCnt ? `待处理 ${waitingCnt} 份` : "丢完即走",
          pillCls: !inboxActive ? "is-idle" : waitingCnt ? "is-warn" : "",
          idle: !inboxActive,
          warn: waitingCnt > 0,
          desc: "微信/支付宝长图自动在手机本地切片压缩上传，进收件箱异步排队识别。",
          metric: inboxActive ? `已识别入账 ${aiEntryCount} 笔（共处理 ${flow.inbox.jobs_done} 批）` : "接入模型或助理后自动开启",
        })}
        ${nodeCard({
          id: "assistant",
          icon: UI_ICONS.sparkle,
          title: "AI 助理对话记账",
          pill: assistantOn ? "已接入" : "可选接入",
          pillCls: assistantOn ? "" : "is-idle",
          idle: !assistantOn,
          desc: assistantOn
            ? `已接入「${escapeHtml(assistantName)}」，家人语音或聊天报账可直接入库。`
            : "在家跟语音助理或聊天机器人随口说花销，持专属受限密钥直接入账。",
          metric: assistantOn ? `已代记 ${flowSourceCount("assistant")} 笔 · 支持代识图与查漏` : "点此了解助理能帮家里做什么",
        })}
        ${nodeCard({
          id: "import",
          icon: UI_ICONS.uploadCsv,
          title: "历史 CSV 导入",
          pill: "搬家工具",
          pillCls: "is-neutral",
          desc: "钱迹、微信、支付宝导出的表格先预览映射再入库，导错可一键整批撤销。",
          metric: `累计导入 ${flowSourceCount("csv_import")} 笔`,
        })}
      </div>

      <div class="flow-connector" aria-hidden="true">${FLOW_ARROW_SVG}</div>

      <div class="flow-col">
        <div class="flow-col-head"><span class="flow-step-num">2</span><span>中间怎么识别与防重把关</span></div>
        ${nodeCard({
          id: "relay",
          icon: UI_ICONS.sparkle,
          title: "AI 识图接力舱",
          pill: ai.recognizer === "none" ? "未启用" : ai.recognizer === "model" ? "模型主跑" : "助理主跑",
          pillCls: ai.recognizer === "none" ? "is-idle" : ai.problems.length ? "is-warn" : "",
          idle: ai.recognizer === "none",
          warn: ai.problems.length > 0,
          desc: "按从上到下顺序接力：谁通就谁认；哪怕全断网，原图也安全存在收件箱里不丢。",
          body: relayBody,
        })}
        ${nodeCard({
          id: "funnel",
          icon: UI_ICONS.multiSelect,
          title: "去重与三级裁决",
          pill: flow.review.held_count + flow.review.question_count ? `待看 ${flow.review.held_count + flow.review.question_count} 笔` : "全部清爽",
          pillCls: flow.review.held_count ? "is-warn" : "is-neutral",
          warn: flow.review.held_count > 0,
          desc: "AI 只负责提取文字，该不该算钱、重没重复全部由本地硬规则拍板，绝不乱算总额：",
          body: funnelBody,
        })}
      </div>

      <div class="flow-connector" aria-hidden="true">${FLOW_ARROW_SVG}</div>

      <div class="flow-col">
        <div class="flow-col-head"><span class="flow-step-num">3</span><span>最终落库与安全守护</span></div>
        ${nodeCard({
          id: "ledger",
          icon: UI_ICONS.tabList,
          title: "正式账本 & 记忆",
          pill: "本地自托管",
          desc: "所有统计只算正式入账（active）净额；人工核对过的商户自动记住，下次直接归好类。",
          metric: `${flow.rules.total} 条归类记忆（自教 ${flow.rules.user_taught} 条）· 已命中 ${flow.rules.hits} 次`,
        })}
        ${nodeCard({
          id: "hints",
          icon: UI_ICONS.clock,
          title: "漏记温和检测",
          pill: "零推送打扰",
          pillCls: "is-neutral",
          desc: "自动对比个人记账断档日和每月固定账单（水电物业等），只在打开流水页或问助理时温和提醒。",
          metric: `${flow.ledger.active_categories} 个启用分类 · 回收站暂存 ${flow.ledger.deleted_count} 笔`,
        })}
        ${nodeCard({
          id: "backup",
          icon: UI_ICONS.backup,
          title: "凌晨快照 & 备份",
          pill: backup.error ? "备份异常" : backupKeys ? "本机 + 异地" : "本机自动",
          pillCls: backup.error ? "is-warn" : "",
          warn: Boolean(backup.error),
          desc: "每天凌晨 3 点自动给账本和新增原图留快照；可给家里 NAS 发只读备份密钥定时拉走。",
          metric: `${backup.last_at ? "最近 " + when(backup.last_at) : "等待首次自动备份"} · 异地密钥 ${backupKeys} 个`,
        })}
      </div>
    </div>`,
    card(
      "平时 3 种最常见的情况，系统是怎么跑的？",
      "不用记规则，了解下面这三条就够全家用",
      `<div class="scenario-grid">
        <div class="scenario-card">
          <span class="scenario-tag">场景一 · 随手花销</span>
          <strong>买杯咖啡，或跟助理说一声</strong>
          <p>手机主屏幕点开选分类敲金额，或者跟助理语音说“刚买菜花了 38 块 5” → 命中熟店规则 → <strong>直接进正式账本</strong>，点错了随时一键撤销。</p>
        </div>
        <div class="scenario-card">
          <span class="scenario-tag">场景二 · 周末集中传截图</span>
          <strong>微信、支付宝截几张长图丢进去</strong>
          <p>手机自动把滚动长图切片压缩 → AI 逐行认账 → <strong>相邻截图重叠行、转给另一半的钱自动过滤</strong> → 熟店自动归类，只写“拼多多”的先入账留个问号。</p>
        </div>
        <div class="scenario-card">
          <span class="scenario-tag">场景三 · 手记和截图撞车</span>
          <strong>当天手记过 89 元，截图里又出现</strong>
          <p>系统发现同一个人、前后一天有同额人工记录 → <strong>截图这笔自动挂起不重复算钱</strong> → 你在流水页点一下“确认重复·合并”，截图原图自动补到手记账单上。</p>
        </div>
      </div>`
    ),
  ].join("");
}

function openFlowNode(id) {
  const assistantOn = Boolean(state.ai?.assistant?.enabled);
  const assistantName = state.ai?.assistant?.name || "外部 AI 助理";
  const specs = {
    manual: {
      title: "手机网页 / 主屏幕手记",
      points: [
        "把网页「添加到主屏幕」后打开和原生 App 一样，本机长期免登录（400 天有效）。",
        "支持加减计算（如 38.5+12）、一键切「昨天」补记，提交带幂等编号，弱网连点也不会记出双份。",
        "完全不依赖任何 AI 服务，哪怕外网断了也能照常记账查账。",
      ],
      go: ["/", "去记账首屏看看"],
    },
    inbox: {
      title: "拍账单截图 / 一句话快记",
      points: [
        "支持一次选几十张账单图或超长滚动截图：浏览器本地先压缩切片成一两百 KB 再上传，省流量且字迹清晰。",
        "传完就能直接关页面，后台队列逐张识别；同一张图不小心重传会自动按文件指纹跳过。",
        "在流水页点「识别记录」，能看到每一张图认出了哪几行、哪行记了、哪行为什么跳过，跳过错了点一下就能补记。",
      ],
      go: ["/?tab=list", "去流水页看识别记录"],
    },
    assistant: {
      title: `外部 AI 助理（${assistantOn ? `当前已接入：${assistantName}` : "当前未接入"}）`,
      points: [
        "职责一（对话随手记）：家人跟助理语音或打字报账，助理调用记账接口直接入库，还能指定记在谁名下。",
        "职责二（识图兜底）：当服务端没配视觉模型，或主备模型都超时断联时，助理可拉取待识别队列代为看图回填。",
        "职责三（晚间巡检与查漏）：助理可读取待核对队列与近两天流水帮你复核分类、查询断档日或月度汇总；它拿的是受限密钥，改不了密码也删不了备份。",
      ],
      go: ["#ai", "去管理 AI 与助理密钥"],
    },
    import: {
      title: "外部历史账单 CSV 导入",
      points: [
        "支持钱迹导出的 CSV，也兼容微信、支付宝或其它表头带“时间/日期 + 金额”的账单表格。",
        "导入前先在页面上预览会导进几笔、分类和成员怎么对应；账本里同一天同人同额已有的账默认跳过防重。",
        "导入后如果发现选错了映射，在「操作记录」里点一下撤销就能整批无痕退回。",
      ],
      go: ["#import", "去导入账单栏目"],
    },
    relay: {
      title: "AI 收件箱识图三级接力舱",
      points: [
        "第一棒「主模型」：推荐配置响应快、看图准的视觉模型（如 Gemini 或阿里云百炼 Qwen-VL），后台保存即生效。",
        "第二棒「备用模型」：主模型欠费、限流或连不上时自动无缝切换，建议选不同服务商（例如海外模型配国内模型互备）。",
        "第三棒「外部助理」：如果两棒模型都没配或全挂了，原图一直安全留在收件箱里自动退避重试，同时开放给外部助理拉取接管。",
      ],
      go: ["#ai", "去配置主备识别模型"],
    },
    funnel: {
      title: "确定性防重与三级裁决漏斗",
      points: [
        "为什么不会乱算钱：AI 只干“把图上的字读成结构化行”这一件事，去重、互转过滤、退款核销全由本地硬代码执行。",
        "拿不准分类的（如微信账单只写“拼多多”没写买啥）：先计入总支出不漏算，只在流水页留个问号；忙得没空管，72 小时后自动消掉问号。",
        "拿不准该不该算的（和手记同额撞车、≥¥200 个人转账、全额退款）：先挂起不计入总额，绝不悄悄算双份，等你点一下合并或确认。",
      ],
      go: ["/?tab=list", "去流水页看核对队列"],
    },
    ledger: {
      title: "家庭正式账本 & 熟店记忆",
      points: [
        "金额全程以整数“分”存储在本地 SQLite（WAL 模式），所有统计严格只汇总正式有效（active）且扣除部分退款后的净支出。",
        "核对账单时勾选“记住该商户”，下次再扫这家店或这个菜摊收款码就自动归好类（拼多多、淘宝、美团等综合平台会被系统自动拦截，防止把整个平台绑死到一个分类）。",
        "所有改账、删账、批量改分类都有触发器留痕，随时可按批次恢复。",
      ],
      go: ["#activity", "查看账本操作记录"],
    },
    hints: {
      title: "漏记检测与晚间复核",
      points: [
        "纯本地规律计算，不发手机推送烦人：只有当你打开流水页或主动问助理时才安静提示。",
        "断档提示：根据每个人自己的记账频率，连续多天一笔没记时问一句，点“这几天没花钱”就收起。",
        "固定账单提示：像电费、物业、话费这种连着几期固定日子出现的账单，到了日子还没记会提醒一键补记。",
      ],
      go: ["/?tab=list", "去流水页看看"],
    },
    backup: {
      title: "凌晨快照与异地备份",
      points: [
        "每天凌晨 3 点后自动做一次在线一致性快照并增量备份新截图（最近 30 天每天留一份，更早每月留一份）。",
        "升级表结构前、执行备份恢复前，系统都会强制先留一份当时的原样快照，后悔了随时能换回来。",
        "强烈建议在「备份与恢复」里生成一个只读备份密钥，让家里 NAS 每天一条 curl 定时拉走一份，防服务器硬盘损坏。",
      ],
      go: ["#backup", "去管理备份与恢复"],
    },
  };
  const info = specs[id];
  if (!info) return;
  const [href, label] = info.go;
  openModal(`
    <h3>${escapeHtml(info.title)}</h3>
    <ul class="sheet-steps">
      ${info.points.map((p) => `<li>${escapeHtml(p)}</li>`).join("")}
    </ul>
    <div class="btn-row">
      <a class="btn-primary grow" href="${href}">${escapeHtml(label)}</a>
      ${button("关闭", "close", "", "btn-outline")}
    </div>
  `);
}

/* ================= 成员与设备 ================= */

const devicesOf = (m) => state.devices.filter((d) => d.user_id === m.id);
const memberById = (id) => state.members.find((m) => m.id === Number(id));
const isMe = (m) => m.id === state.actor.user_id;
const memberTitle = (m) =>
  `${escapeHtml(m.name)}${m.role === "admin" ? ` ${tag("管理员")}` : ""}${isMe(m) ? ` ${tag("你")}` : ""}`;

function renderMembers() {
  const active = state.members.filter((m) => !m.disabled_at);
  const disabled = state.members.filter((m) => m.disabled_at);
  const memberCard = (m) => {
    const devs = devicesOf(m);
    return `
    <section class="section-card">
      <div class="member-head">
        ${avatar(m.name)}
        <div class="row-main">
          <strong>${memberTitle(m)}</strong>
          <div class="hint-text">${m.payment_aliases.length ? `支付昵称：${escapeHtml(m.payment_aliases.join("、"))}` : "没有填支付昵称"}</div>
        </div>
        <div class="btn-row">
          ${button("编辑", "edit-member", m.id)}
          ${isMe(m) ? "" : button(m.has_password ? "重置密码" : "发设密码链接", "send-link", m.id)}
          ${isMe(m) ? "" : button("停用", "disable-member", m.id, "btn-mini danger")}
        </div>
      </div>
      ${
        devs.length
          ? `<div class="member-devices-box">${deviceRows(devs)}</div>`
          : `<p class="hint-text member-empty">${m.has_password ? "没有登录着的设备" : "还没设密码，登录不了"}</p>`
      }
    </section>`;
  };
  return [
    pageHead("成员与设备", "不认识的设备，或者手机丢了，点「下线」", button("邀请成员", "invite", "", "btn-primary")),
    ...active.map(memberCard),
    state.invites.length
      ? card(
          "发出去还没用的链接",
          "只能用一次，发错人了就撤回",
          state.invites
            .map((i) =>
              row(
                `给「${escapeHtml(i.name)}」的`,
                `${i.user_id ? "设密码" : "新成员"}，${when(i.expires_at)} 前有效`,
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
      : "",
  ].join("");
}

function openInvite() {
  const body = `
    <div class="field-group">
      <label for="invite-name">新成员的名字</label>
      <input id="invite-name" type="text" maxlength="20" placeholder="登录时要用，记账时也显示它" autocomplete="off" required />
    </div>`;
  openForm({ title: "邀请成员", body, submit: "生成链接" }, async () => {
    showLink(await post("/members/invites", { name: $("invite-name").value }));
  });
}

function showLink({ token, name }) {
  const url = `${location.origin}/#invite=${token}`;
  openModal(`
    <h3>把链接发给「${escapeHtml(name)}」</h3>
    <p class="sheet-text">对方打开后自己设密码。24 小时内有效，只能用一次；谁拿到链接谁就能设，请单独发给本人。</p>
    <div class="copy-box">${escapeHtml(url)}</div>
    <div class="btn-row">
      <button type="button" id="link-copy-btn" class="btn-primary grow">复制链接</button>
      ${navigator.share ? `<button type="button" id="link-send-btn" class="btn-outline">发送…</button>` : ""}
      ${button("完成", "close", "", "btn-outline")}
    </div>
  `);
  $("link-copy-btn").onclick = copier(url, "链接已复制");
  if (navigator.share) {
    const text = `${name}，打开链接设个密码就能一起记账`;
    $("link-send-btn").onclick = () => navigator.share({ title: "柴米记账", text, url }).catch(() => {}); // 取消了发送不用提示
  }
  return refresh();
}

const copier = (text, done) =>
  guarded(async () => showToast((await copyText(text)) ? done : "复制不了，请选中后手动复制"));

function openMemberForm(m) {
  const body = `
    <div class="field-group">
      <label for="member-name">名字</label>
      <input id="member-name" type="text" maxlength="20" value="${escapeHtml(m.name)}" autocomplete="off" required />
      <p class="hint-text">改了以后登录要用新名字。以前的账跟着改，助理里写着旧名字的也还认得</p>
    </div>
    <div class="field-group">
      <label for="member-aliases">微信、支付宝里的昵称</label>
      <input id="member-aliases" type="text" value="${escapeHtml(m.payment_aliases.join("、"))}" placeholder="几个昵称用顿号隔开" autocomplete="off" />
      <p class="hint-text">截图里转给这些名字的钱算家里人互转，不会记成支出</p>
    </div>
    <div class="field-group">
      <label for="member-role">身份</label>
      <select id="member-role">
        <option value="member">成员：记账、改账、管分类</option>
        <option value="admin" ${m.role === "admin" ? "selected" : ""}>管理员：还能进这个后台</option>
      </select>
    </div>`;
  openForm({ title: `编辑「${escapeHtml(m.name)}」`, body, submit: "保存" }, async () => {
    const role = $("member-role").value;
    const losesAccess = isMe(m) && m.role === "admin" && role !== "admin";
    if (losesAccess && !window.confirm("把自己改成普通成员后，就进不了这个后台了。确定吗？")) return;
    const aliases = $("member-aliases").value.split(/[、,，;；\n]/);
    const json = { name: $("member-name").value, payment_aliases: aliases, role };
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
  return [
    pageHead("AI 与助理", escapeHtml(describeAi(state.ai))),
    card(
      "识别模型",
      "换了马上生效，不用重启。密钥只存在服务器上，这里只显示末 4 位，也不进备份",
      `${problems.map((p) => `<p class="form-error">${escapeHtml(p)}</p>`).join("")}
       ${slotRow("main")}${slotRow("fallback")}
       ${source ? `<p class="hint-text card-note">${source}</p>` : ""}`
    ),
    card(
      "AI 助理",
      "语音音箱、聊天机器人用密钥连进来，只能记账、查账、核对和识别截图",
      keyRows("assistant") || `<p class="hint-text">还没有接助理</p>`,
      button("接入助理", "new-key", "assistant")
    ),
  ].join("");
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
      return row(
        escapeHtml(k.name),
        `密钥末 4 位 ${escapeHtml(k.key_hint)} · ${keySeen(k)}${scope === "assistant" ? owner : ""}`,
        button("停用", "revoke-key", k.id, "btn-mini danger")
      );
    })
    .join("");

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
           </div>`
        : ""
    }`;
  openForm({ title: forAssistant ? "接入 AI 助理" : "让别的设备定时取备份", body, submit: "生成密钥" }, async () => {
    const { key } = await post("/keys", { scope, name: $("key-name").value, user_id: $("key-owner")?.value });
    const address = `${location.origin}/api/v1`;
    const command = `curl -fOJ -H "Authorization: Bearer ${key}" ${address}/admin/backup`;
    const [text, usage, label] = forAssistant
      ? [key, `把密钥、服务地址 ${escapeHtml(address)} 和项目里的 ASSISTANT_SKILL.md 一起交给助理。`, "复制密钥"]
      : [command, "在那台设备上每天定时运行这条命令，密钥已经写在里面；文件存到运行时所在的文件夹，名字带日期。", "复制命令"];
    openModal(
      `
      <h3>密钥已生成</h3>
      <p class="sheet-text"><strong>只显示这一次</strong>，关掉后就看不到了，请现在复制保存。${usage}</p>
      <div class="copy-box">${escapeHtml(text)}</div>
      <div class="btn-row">
        <button type="button" id="key-copy-btn" class="btn-primary grow">${label}</button>
        ${button("已保存，关闭", "close", "", "btn-outline")}
      </div>`,
      { sticky: true }
    );
    $("key-copy-btn").onclick = copier(text, "已复制");
    await refresh();
  });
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
    : `<p class="sheet-text">${backup.last_at ? `上次备份 ${when(backup.last_at)}，保留着 ${backup.count} 份。` : "还没有备份。"}</p>`;
  return [
    pageHead("备份与恢复", "每天凌晨 3 点后自动备份账本和截图，存在服务器的 data/backups 里"),
    copied
      ? ""
      : `<p class="notice">这些备份和账本在同一台服务器上，硬盘坏了会一起丢。请隔一阵子下载一份存到别的机器，或者让 NAS 定时来取。已经用别的办法同步了 data/backups 的，可以不管这条。</p>`,
    card(
      "备份",
      "",
      `${status}
       <div class="btn-row">
         <a class="btn-primary" href="/api/v1/admin/backup" download data-do="download">下载完整备份</a>
         ${button("立即备份", "backup-now", "", "btn-outline")}
       </div>
       <p class="hint-text card-note">压缩包里有全家的账单和截图，请妥善保管。${backup.copied_at ? `上次存到别处是 ${when(backup.copied_at)}` : ""}</p>`
    ),
    card(
      "恢复到以前的样子",
      `改错几笔账不用这样，在<a href="#activity">操作记录</a>里恢复就行`,
      `${files
        .map((f) =>
          row(
            `${when(f.at)}${KIND_NAMES[f.kind] ? ` ${tag(KIND_NAMES[f.kind])}` : ""}`,
            fileSize(f.size),
            button("恢复…", "preview-backup", f.name)
          )
        )
        .join("") || `<p class="hint-text">还没有备份</p>`}
       ${files.length < backup.files.length ? button(`全部 ${backup.files.length} 份`, "all-backups", "", "btn-ghost full-width") : ""}`,
      `<label class="btn-mini">用下载过的恢复…<input type="file" accept=".zip,.db" class="sr-only" data-change="upload-backup" /></label>`
    ),
    card(
      "让别的设备定时来取",
      "NAS 或另一台电脑用密钥自动下载完整备份。这种密钥只能下载备份，看不了也改不了账",
      keyRows("backup") || `<p class="hint-text">还没有设备来取</p>`,
      button("生成密钥", "new-key", "backup")
    ),
  ].join("");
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
           <strong>拖拽 CSV 文件到这里，或点击下方选择文件</strong>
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
          "最近的几笔预览。对不上的话，先调整下方映射再导入",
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
                     `<td>${escapeHtml(s.note)}</td>` +
                     `<td>${escapeHtml(s.amount)}</td>` +
                     `</tr>`
                 )
                 .join("")}</tbody>
             </table>
           </div>`
        )
      : "",
    p.members.length ? card("是谁的账", "", p.members.map((m) => picker('data-change="import-member"', m, people, "文件里没写是谁的")).join("")) : "",
    p.categories.length
      ? card(
          "归到哪个分类",
          "左边是文件里的分类。几个并成一个的，原来的叫法会留在备注里",
          p.categories.map((c) => picker('data-change="import-category"', c, categories, "文件里没写分类的")).join("")
        )
      : "",
    p.twins.count
      ? card(
          `${p.twins.count} 笔疑似已经记过`,
          "同一个人、同一天、同样的金额，账本里已经有了，所以不导入",
          `${list(p.twins)}
           <label class="check-line"><input type="checkbox" data-change="import-twins" ${choices.twins ? "checked" : ""} />也导入，放到「待核对」里逐笔看</label>`
        )
      : "",
    p.problems.count ? card(`${p.problems.count} 行没法导入`, "需要的话，导入后手动补记", list(p.problems)) : "",
  ].join("");
}

function sendImport(path, { name, data, choices }) {
  const form = new FormData();
  form.append("file", data, name);
  form.append("choices", JSON.stringify(choices));
  return api(`/api/v1${path}`, { method: "POST", body: form });
}

/** 换了文件或选项，都让服务器重新算一遍会导入什么 */
async function previewImport(draft) {
  try {
    state.importing = { ...draft, preview: await sendImport("/import/preview", draft) };
  } finally {
    shown = ""; // 没成的话，下拉框要退回原来选的
    render();
  }
}

const chooseImport = (kind) => (name, select) => {
  const { choices, ...draft } = state.importing;
  const to = select.value === "new" ? "new" : Number(select.value);
  return previewImport({ ...draft, choices: { ...choices, [kind]: { ...choices[kind], [name]: to } } });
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
  const people = [
    ["", "所有人"],
    ...state.users.map((u) => [`user:${u.id}`, `${u.name}${u.is_active ? "" : "（已停用）"}`]),
    ["assistant", "AI 助理"],
    ["system", "自动识别等后台任务"],
  ];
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
  Object.assign(state.log, change, { items: [] });
  await reloadLog();
  render();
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
  "flow-node": (id) => openFlowNode(id),

  "retry-jobs": (_, btn) =>
    whileBusy(btn, "重试中…", async () => {
      for (const j of stuckJobs()) await post(`/inbox/${j.id}/retry`); // 每份都等到识别完才返回
      await refresh();
      const left = stuckJobs().length;
      showToast(left ? `还有 ${left} 份没识别成，原图都在，会自动再试` : "都识别好了");
    }),

  invite: openInvite,
  "edit-member": (id) => openMemberForm(memberById(id)),
  "send-link": async (id) => showLink(await post("/members/invites", { user_id: Number(id) })),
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
    showToast(memberById(id).has_password ? "已恢复，用原来的密码就能登录" : "已恢复，发个链接让 TA 设密码");
    await refresh();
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
  async "revoke-key"(id) {
    const key = state.keys.find((k) => k.id === Number(id));
    if (!window.confirm(`停用「${key.name}」的密钥？它会立刻连不上，已经记的账不受影响。`)) return;
    await del(`/keys/${id}`);
    showToast("已停用");
    await refresh();
  },

  async download(_, link, e) {
    if (isStandalone()) {
      e.preventDefault(); // 主屏幕打开的没有下载管理，要走系统的分享面板存到“文件”
      showToast("正在打包，截图多的话要等一会儿…", "", null, 6000);
      await saveFile(link.href, `chaimi-${todayStr()}.zip`, "application/zip");
    }
    setTimeout(guarded(refresh), 3000); // 更新“上次存到别处”
  },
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
    if (!file) return;
    // 先读进内存：选完又去改了这个文件的话，浏览器就不让再读了
    const data = new Blob([await file.arrayBuffer()]);
    await previewImport({ name: file.name, data, choices: { categories: {}, members: {}, twins: false } });
  },
  "import-member": chooseImport("members"),
  "import-category": chooseImport("categories"),
  "import-twins": (_, box) =>
    previewImport({ ...state.importing, choices: { ...state.importing.choices, twins: box.checked } }),
  "cancel-import"() {
    state.importing = null;
    render();
  },
  "run-import": (_, btn) =>
    whileBusy(btn, "正在导入…", async () => {
      const done = await sendImport("/import", state.importing);
      const review = done.to_review ? `，其中 ${done.to_review} 笔要核对一下` : "";
      state.imported = `从 ${state.importing.name} 导入了 ${done.count} 笔${review}。导错了，在操作记录里撤销就行。`;
      state.importing = null;
      await refresh();
      window.scrollTo(0, 0);
      offerUndo(`导入了 ${done.count} 笔${review}`, done.batch, () => {
        state.imported = "";
        return refresh();
      });
    }),

  async undo(id) {
    await post(`/changes/${id}/undo`);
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
  "older-log": (_, btn) =>
    whileBusy(btn, "正在读取…", async () => {
      const page = await fetchLog(state.log.items.at(-1)?.id);
      Object.assign(state.log, { items: state.log.items.concat(page.items), hasMore: page.has_more });
      render();
    }),
};

for (const [event, attr] of [
  ["click", "do"],
  ["change", "change"],
]) {
  document.addEventListener(event, (e) => {
    const el = e.target.closest(`[data-${attr}]`);
    if (el) guarded(ACTIONS[el.dataset[attr]])(el.dataset.id, el, e);
  });
}

// 电脑上支持直接把 CSV 账单拖进导入区
document.addEventListener("dragover", (e) => {
  const zone = e.target.closest?.("#import-dropzone");
  if (!zone) return;
  e.preventDefault();
  zone.classList.add("is-dragover");
});
document.addEventListener("dragleave", (e) => {
  const zone = e.target.closest?.("#import-dropzone");
  if (zone && !zone.contains(e.relatedTarget)) zone.classList.remove("is-dragover");
});
document.addEventListener("drop", (e) => {
  const zone = e.target.closest?.("#import-dropzone");
  if (!zone) return;
  e.preventDefault();
  zone.classList.remove("is-dragover");
  const [file] = e.dataTransfer?.files || [];
  if (!file) return;
  guarded(async () => {
    const data = new Blob([await file.arrayBuffer()]);
    await previewImport({ name: file.name, data, choices: { categories: {}, members: {}, twins: false } });
  })();
});

/* ================= 启动 ================= */

document.addEventListener("signed-out", () => location.replace("/?next=admin"));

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
    state.actor = (await api("/api/v1/meta")).actor;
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
