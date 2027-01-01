// 运转全景：一笔账从手机、截图、语音、助理那里进来，一路被识别、筛掉不算的、对一遍有没有重复、归好类，最后汇进账本。
// 进了账本还没完：每晚复核把最近的取出来再看一遍，归错的换到该去的那一类。
//
// 画面上的每个光点都是一笔真实的账。打开时把账本从第一笔开始重新“入库”一遍，之后轮流重演最近几次记账；
// 开着的时候隔几秒问一次服务器，手机上刚记的账几秒后就会流进来。
//
// 站点摆在哪、线怎么走在 flow-map.js，画成什么样在 flow-stage.js，这里管的是什么时候流什么、每一站正在做什么。

import { $, api, escapeHtml, guarded, openModal, state } from "./core.js";
import { SKIPS, SOURCES, STEPS, dice, drawMap, homes, isRead, pileHome } from "./flow-map.js";
import { INK, MAX_ARCS, createStage, drawStill } from "./flow-stage.js";
import { UI_ICONS, getCategoryVisual } from "./icons.js";
import { DAY_MS, elapsed, when, yuan } from "./parts.js";

const POLL_MS = 4000;
const NAP_MS = 3 * 60_000; // 这么久没人动鼠标键盘，就先停下，省电
const PATIENCE = 45; // 正在识别的最多等这么多秒，再久就先演别的
const BACKLOG = 6; // 一下子攒了比这更多没演的，就不演了，直接更新数字
const SLIP_LINES = 5; // 小票上一次看得见几行
const SCAN = 1.9; // 光从小票上扫过去要多少秒
const GLANCED = 10; // 复核时没问题的账，最多演这么多笔
const REWIND = 600 * Math.PI; // 画面上的摆动都是这么多秒的整数分之一，往回拨这么久看不出来

const NAMES = {
  manual: "手机手记", assistant: "AI 助理", csv_import: "账单导入", ai_image: "拍截图", ai_voice: "语音记账", ai_text: "一句话",
  inbox: "收件箱", read: "AI 识别", sift: "筛一遍", check: "对一遍", sort: "归类",
  held: "等你点头", review: "每晚复核", backup: "自动备份", hints: "漏记提醒",
  overlap: "重复", family: "互转", income: "收入", repayment: "还款", refund: "退款",
};
const ICONS = {
  manual: UI_ICONS.phone, assistant: UI_ICONS.assistant, csv_import: UI_ICONS.uploadCsv, ai_image: UI_ICONS.image,
  ai_voice: UI_ICONS.mic, ai_text: UI_ICONS.chat, inbox: UI_ICONS.inboxRecords, read: UI_ICONS.sparkle, sift: UI_ICONS.sieve,
  check: UI_ICONS.compare, sort: UI_ICONS.sortInto, held: UI_ICONS.handUp, review: UI_ICONS.moon, backup: UI_ICONS.backup, hints: UI_ICONS.bell,
};
const SIDE_JOBS = ["held", "review", "backup", "hints"];
const SIDE_INK = { held: INK.held, review: INK.moon, backup: INK.ember, hints: INK.ember };
/** 没有另记一笔，是因为 */
const BECAUSE = { overlap: "已经记过", family: "家里人互转", income: "是收入", repayment: "还款、理财", refund: "是退款" };
const SIFTED = { overlap: "记过了，不再记", family: "家里人互转，不记", income: "是收入，不记", repayment: "不是花掉的，不记", refund: "是退款，不另记" };
/** 要识别的三种素材，交上来、送进收件箱、正在认、认出来时各怎么说 */
const HANDED = {
  ai_image: { did: (n) => `传了 ${n} 张`, told: (n) => `传了 ${n} 张截图`, got: (n) => `收到 ${n} 张`, busy: "正在看图", found: (n) => `认出 ${n} 行` },
  ai_voice: { did: () => "说了一段", told: () => "说了一段话", got: () => "收到录音", busy: "正在听录音", found: (n) => `听出 ${n} 笔` },
  ai_text: { did: () => "写了一句", told: () => "写了一句话", got: () => "收到一句话", busy: "正在读这句话", found: (n) => `认出 ${n} 笔` },
};
const HOLD = { duplicate: "像是记过了", transfer: "大额转给个人", refund: "整笔退了" };

/** 看哪段时间的账，按消费日期算，和 flow.py 的 PERIODS 一样 */
const PERIODS = { month: "本月", year: "全年", all: "全部" };
const SPAN = { month: "本月", year: "今年", all: "" }; // 写进句子里时这样叫

const count = (n) => n.toLocaleString("zh-CN");
const roughly = (n) => `¥${Math.round(n).toLocaleString("zh-CN")}`;
const sum = (list) => list.reduce((a, b) => a + b, 0);
const calm = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

/* ================= 页面骨架 ================= */

const spotHtml = (key) => `
  <button type="button" class="flow-spot is-${SOURCES.includes(key) ? "source" : SIDE_JOBS.includes(key) ? "side" : "step"}"
    data-spot="${key}" data-do="flow-about" data-id="${key}" ${SOURCES.includes(key) ? `data-source="${SOURCES.indexOf(key)}"` : ""}>
    <span class="flow-icon">${ICONS[key]}</span>
    <span class="flow-text"><strong>${NAMES[key]}</strong><span class="flow-say"></span></span>
  </button>`;

const cupHtml = (key) => `
  <button type="button" class="flow-spot flow-cup" data-spot="${key}" data-do="flow-about" data-id="sift">
    <span class="flow-text"><span>${NAMES[key]}</span><b class="flow-say"></b></span>
  </button>`;

const tool = (action, icon, label) =>
  `<button type="button" class="flow-tool" data-do="flow-${action}" aria-label="${label}" title="${label}">${icon}</button>`;

export const renderFlow = () => `
  <section id="flow-panel" class="flow" aria-label="运转全景">
    <header class="flow-bar">
      <strong class="flow-name">运转全景</strong>
      <span id="flow-live" class="flow-live">实时</span>
      <div class="flow-range" role="group" aria-label="看哪段时间的账">
        ${Object.entries(PERIODS)
          .map(([key, text]) => `<button type="button" data-do="flow-period" data-id="${key}">${text}</button>`)
          .join("")}
      </div>
      <div class="flow-tools">
        ${tool("replay", UI_ICONS.history, "从第一笔重新入库")}
        ${tool("pause", UI_ICONS.pause, "暂停")}
        ${tool("full", UI_ICONS.expand, "铺满整个屏幕")}
      </div>
    </header>
    <div id="flow-scene" class="flow-scene">
      <canvas id="flow-canvas" aria-hidden="true"></canvas>
      ${[...SOURCES, ...STEPS, ...SIDE_JOBS].map(spotHtml).join("")}
      ${SKIPS.map(cupHtml).join("")}
      <button type="button" id="flow-stopped" class="flow-stopped" data-do="flow-about" data-id="sift"></button>
      <button type="button" id="flow-core" class="flow-core" data-do="flow-about" data-id="core">
        <span id="flow-core-label">家庭账本</span>
        <strong id="flow-total"></strong>
        <span id="flow-count"></span>
        <span id="flow-latest" class="flow-latest"></span>
      </button>
      <div id="flow-slip" class="flow-slip hidden" aria-hidden="true"></div>
      <div id="flow-riders" aria-hidden="true"></div>
      <div id="flow-tip" class="flow-tip hidden"></div>
      <div id="flow-shelves" class="flow-shelves"></div>
      <div class="flow-cover"><p id="flow-wait">正在读取账本…</p></div>
    </div>
    <footer class="flow-foot">
      <p id="flow-caption" class="flow-caption"></p>
      <div id="flow-reel" class="flow-reel" aria-label="最近几次记账，点一下跟着走一遍"></div>
    </footer>
  </section>
  <details id="flow-figures" class="section-card flow-figures"><summary>数字明细<span class="banner-chevron"></span></summary><div></div></details>`;

/* ================= 画面 ================= */

let period = "month"; // 平时先关心这个月
let latest = null; // 上次取到的数据
let view = null; // 开着的全景图。离开概览就整个丢掉
let welcomed = false; // 开场只演一遍，再回来直接看结果

class Panorama {
  /** changed：账本或收件箱变了、数字也对好了以后叫一声，好让页面上别处的数字跟着变 */
  constructor(changed) {
    this.changed = changed;
    this.root = $("flow-panel");
    this.scene = $("flow-scene");
    this.spots = Object.fromEntries([...this.root.querySelectorAll("[data-spot]")].map((el) => [el.dataset.spot, el]));
    this.time = 0;
    this.events = []; // 到点要做的事：{ at, run, act }
    this.says = new Map(); // 哪一站正在说什么、说到什么时候
    this.riders = []; // 跟着光点走的网页元素：写着是哪笔账的小旗子、飞进收件箱的截图
    this.gates = [];
    this.busy = {}; // 每一站多忙，0 到 1
    this.hits = {}; // 每一站上次有东西经过的时间
    this.fresh = []; // 刚发生、还没演的
    this.awaiting = new Map(); // 已经演到“正在识别”、还没等到结果的：第几份 -> 从什么时候开始等
    this.warm = 0;
    this.focus = { category: -1, source: -1, level: 0, on: false };
    this.hover = -1;
    this.paused = calm();
    this.napping = false; // 没人看，先歇着
    this.seenAt = performance.now(); // 上次有人动鼠标键盘
    this.act = 0; // 正在演第几段，0 是没在演
    this.acts = 0;
    this.restUntil = 0;
    this.nextDrift = 0;
    this.raisedAt = -9; // 上一面旗子什么时候插的
    this.raised = 0;
    this.ratio = Math.min(2, devicePixelRatio || 1);
    this.pace = { frames: 0, since: 0, before: 0 };

    this.light(createStage($("flow-canvas")));
    this.gone = new AbortController();
    this.listen(this.gone.signal);
    this.sized = new ResizeObserver(() => this.relayout());
    this.sized.observe(this.scene);
    this.sized.observe(this.root);
    this.watched = new IntersectionObserver(([entry]) => this.shift({ onScreen: entry.isIntersecting }));
    this.watched.observe(this.scene);
    this.showTools();
    this.showPeriod();
    this.shift({});
  }

  close() {
    this.closed = true;
    cancelAnimationFrame(this.raf);
    clearTimeout(this.polling);
    this.sized.disconnect();
    this.watched.disconnect();
    this.gone.abort();
    this.awake?.release().catch(() => {});
    this.stage?.close();
    if (document.fullscreenElement) document.exitFullscreen();
  }

  listen(signal) {
    const focusOn = (e) => {
      const el = e.target.closest?.("[data-shelf], [data-source]");
      if (el) this.lookAt({ category: Number(el.dataset.shelf ?? -1), source: Number(el.dataset.source ?? -1) });
      else if (this.focus.on) this.lookAt(null);
    };
    this.root.addEventListener("pointerover", focusOn, { signal });
    this.root.addEventListener("focusin", (e) => e.target.matches(":focus-visible") && focusOn(e), { signal }); // 用键盘选到的
    for (const event of ["pointerleave", "focusout"]) this.root.addEventListener(event, () => this.lookAt(null), { signal });
    this.scene.addEventListener("pointermove", (e) => this.point(e), { signal });
    this.scene.addEventListener("pointerleave", () => this.point(null), { signal });
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState !== "visible") return;
      this.seen();
      if (this.data) this.poll();
    }, { signal });
    let spot = "";
    for (const event of ["pointermove", "pointerdown", "keydown", "wheel"]) document.addEventListener(event, (e) => {
      if (event === "pointermove" && spot === (spot = `${e.screenX},${e.screenY}`)) return; // 鼠标没动，是画面在它下面动
      this.seen();
    }, { signal, passive: true });
    document.addEventListener("fullscreenchange", () => document.fullscreenElement || this.full(false), { signal });
    const escape = (e) => e.key === "Escape" && $("modal-backdrop").classList.contains("hidden") && this.full(false);
    document.addEventListener("keydown", escape, { signal, capture: true }); // 开着弹窗时按 Esc 是关弹窗
    const canvas = $("flow-canvas");
    canvas.addEventListener("webglcontextlost", (e) => {
      e.preventDefault(); // 不拦下，浏览器就不会再还给我们
      canvas.hidden = true; // 断掉的画布是一块白
      this.light(null);
    }, { signal });
    canvas.addEventListener("webglcontextrestored", () => {
      canvas.hidden = false;
      this.light(createStage(canvas));
      this.relayout(true);
    }, { signal });
  }

  /** 换画布：显卡不让用时是 null，只画一张不动的 */
  light(stage) {
    this.stage = stage;
    this.root.classList.toggle("is-still", !stage);
  }

  /* ---------- 数据 ---------- */

  /** 刚打开。没连上就隔几秒再试，不让人对着一块黑的干等 */
  async open(opening) {
    if (!opening && latest?.period === period) this.show(latest); // 切回来时先照上次的画，再去取新的
    try {
      await this.load({ opening });
    } catch {
      if (this.closed) return;
      this.live(false);
      $("flow-wait").textContent = "没读到账本，过几秒自动再试";
      this.polling = setTimeout(() => (this.data ? this.poll() : this.open(opening)), POLL_MS);
    }
  }

  /** opening：从第一笔开始重新入库一遍；否则直接是记好的样子 */
  async load({ opening = false } = {}) {
    const data = await api(`/api/v1/flow?period=${period}`);
    if (this.closed || data.period !== period) return;
    this.live(true);
    this.show(data, opening);
    clearTimeout(this.polling);
    this.polling = setTimeout(() => this.poll(), POLL_MS);
  }

  show(data, opening = false) {
    const anew = opening || this.data?.dates !== data.dates;
    this.data = latest = data;
    this.shelves = shelve(data.categories);
    this.shelfOf = new Map(this.shelves.flatMap((s, i) => s.ids.map((id) => [id, i])));
    this.place = data.categories.map((c) => this.shelfOf.get(c.id)); // bills 里的分类下标 -> 右边清单第几行
    this.heat = this.shelves.map(() => 0);
    if (anew) { // 换了时间范围，或者要从头来：正在演的、等着演的都算在新取的数里了
      this.stop();
      this.stage?.clear(); // 还在飞的光点记的是原来那张图上的线
      this.events = [];
      this.busy = {};
      this.hits = {};
      this.fresh = [];
      this.awaiting.clear();
      this.turn = undefined;
    }
    this.build(opening && !calm() && this.stage && data.bills.length > 0);
  }

  build(opening) {
    $("flow-shelves").innerHTML = this.shelves.map(shelfHtml).join("");
    this.rowsOfShelf = [...$("flow-shelves").children].map((el) => el.querySelector(".flow-shelf-num"));
    this.showPeriod();
    $("flow-reel").innerHTML = reelHtml(this.data.stories);
    $("flow-figures").querySelector("div").innerHTML = figuresHtml(this.data, this.shelves);
    this.settled = !opening;
    this.stale = false;
    $("flow-latest").className = "flow-latest"; // 上次入账的那行字是淡出去的，不还原就看不见日期
    $("flow-latest").textContent = "";
    this.turn ??= Math.max(0, this.data.stories.findLastIndex((s) => s.images)); // 先演一次截图，每一站都走得到
    if (opening) {
      this.shift({ paused: false, napping: false });
      this.showTools();
      this.opened = this.time + 0.9;
      this.tally = { left: 0, out: SOURCES.map(() => 0), next: 0, count: 0, yuan: 0, day: 0, shelves: this.shelves.map(() => 0), sources: SOURCES.map(() => 0) };
      this.restUntil = Infinity;
      this.tell([`把 ${count(this.data.total.count)} 笔账从第一笔开始重新入库`]);
    } else {
      this.tally = this.totals();
      if (!this.act && !this.awaiting.size) this.rest();
    }
    this.relayout(true);
    this.describe();
    this.hover = undefined; // 鼠标底下可能换了一笔
    this.point(this.pointer);
  }

  totals() {
    const { total, sources } = this.data;
    return { count: total.count, yuan: total.yuan, shelves: this.shelves.map((s) => s.yuan), sources: sources.map((s) => s.count) };
  }

  async poll() {
    clearTimeout(this.polling);
    if (this.closed) return;
    if (document.visibilityState === "visible") {
      try {
        this.take(await api(`/api/v1/flow/news?after=${this.data.cursor}`));
        this.live(true);
      } catch {
        this.live(false); // 网断了就显示没连上，下次再问，不必弹提示
      }
    }
    if (!this.closed) this.polling = setTimeout(() => this.poll(), POLL_MS);
  }

  take({ cursor, today, arrived, stories, review, ...queue }) {
    if (this.closed) return;
    const news = this.reviewNews(review);
    const changed = cursor !== this.data.cursor;
    const line = ({ waiting, retrying, failed }) => `${waiting},${retrying},${failed}`;
    const moved = line(queue) !== line(this.data);
    Object.assign(this.data, { cursor, review, ...queue });
    if (moved) this.changed();
    const done = new Set(stories.map((s) => s.job));
    this.fresh.push(...arrived.filter((a) => !done.has(a.job)).map((a) => ({ ...a, rows: null })), ...stories, ...news);
    if (changed && !stories.length && !arrived.length) this.stale = true; // 有人改了账、删了账：不用演，对一遍数就行
    if (today !== this.data.today) this.stale = true; // 开着过了夜：“今天”成了昨天，本月也可能换了一个月
    if ((this.fresh.length && this.paused) || this.fresh.length > BACKLOG) return this.catchUp();
    if (this.fresh.length && this.settled) {
      if (this.act && !this.acting.live) this.stop(); // 重演先让一让
      if (!this.act) this.restUntil = 0;
      this.shift({ napping: false }); // 歇着也醒过来演，演完没人看再接着歇
    }
    this.letGo();
    this.describe();
    const busy = this.awaiting.size || this.fresh.length || this.acting?.live; // 刚发生的那笔演完了自己会对数；重演的不用等它
    if (this.stale && this.settled && (this.paused || !busy)) this.catchUp();
  }

  /** 刚有人来复核，或者来了以后又改了几笔（助理是边看边改的）：只演还没演过的 */
  reviewNews(review) {
    const had = this.data.review;
    if (!review) return [];
    if (had?.at !== review.at) return elapsed(review.at) < DAY_MS / 24 ? [review] : []; // 换了人来做时，给的是他以前那次，不算刚发生
    const rows = review.rows.slice(had.rows.length);
    return rows.length ? [{ ...review, rows, count: rows.length, more: true }] : [];
  }

  /** 不演了，数字直接更新 */
  catchUp() {
    this.stop();
    this.fresh = [];
    this.awaiting.clear();
    return guarded(() => this.load().then(this.changed))();
  }

  /** 等不到结果的就不等了：没认出账来、没连上 AI，或者要等助理来取 */
  letGo() {
    if (this.act) return;
    const { working, waiting, retrying } = this.data;
    for (const [job, since] of this.awaiting) {
      if (this.fresh.some((s) => s.job === job) || ((working || waiting) && this.time - since < PATIENCE)) continue;
      this.awaiting.delete(job);
      const how = working || waiting ? "还没轮到，先排着队" : retrying ? "没连上 AI，过会儿自动再试" : "没认出账来";
      this.reading = false;
      this.closeSlip();
      this.say("read", how, 5);
      this.tell([...this.story, how]);
      this.restUntil = this.time + 4;
      this.later(3.8, () => this.act || this.rest());
    }
  }

  /** 刚发生的演完了，和服务器上的对一遍数。先问一声有没有更新的，免得刚好夹在中间的那笔没演就算进去了 */
  async settle() {
    await this.poll();
    if (!this.closed && !this.fresh.length && !this.act) await this.load().then(this.changed);
  }

  live(on) {
    if (this.closed) return; // 问的时候还在这一栏，答案回来时已经走了
    $("flow-live").classList.toggle("is-off", !on);
    $("flow-live").textContent = on ? "实时" : "没连上";
  }

  /* ---------- 布局 ---------- */

  relayout(force = false) {
    if (!this.data || this.closed) return;
    const full = this.root.classList.contains("is-full");
    const bar = full ? Math.min(this.root.clientWidth / 1280, this.root.clientHeight / 760) : 1;
    this.root.style.setProperty("--bar", Math.min(1.8, Math.max(1, bar)).toFixed(2)); // 投到大屏上，上下两条的字也跟着放大
    const w = this.scene.clientWidth;
    if (!w) return;
    const tall = w < 900;
    this.root.classList.toggle("is-tall", tall);
    this.root.classList.toggle("is-roomy", tall && w > 560);
    const shelves = $("flow-shelves");
    if (tall === (shelves.parentElement === this.scene)) tall ? this.scene.after(shelves) : this.scene.append(shelves);
    const h = this.scene.clientHeight;
    if (!force && this.map && this.map.w === w && this.map.h === h) return;
    const turned = this.map && this.map.tall !== tall;
    const total = sum(this.shelves.map((s) => s.yuan)) || 1;
    this.map = { ...drawMap({ w, h, tall, shares: this.shelves.map((s) => (s.count ? s.yuan / total || 1e-6 : 0)) }), w, h };
    this.placeLabels();
    this.makeDots();
    if (this.stage) {
      this.stage.resize(w, h, this.ratio);
      this.stage.setPaths(this.map.points, this.map.rows);
      this.shelves.forEach((s, i) => this.stage.setColor(i, s.glow));
      for (const [name, hex] of [["plain", "#FFE6C8"], ["held", "#FAB219"], ["dropped", "#8E8379"], ["ember", "#FF8A3C"], ["moon", "#BCD0FF"]])
        this.stage.setColor(INK[name], hex);
      this.stage.setStrands(this.strands());
      this.stage.setDots(this.dots);
      this.placeGates();
    }
    this.redraw();
    this.numbers();
    if (turned) this.describe();
    this.root.classList.add("is-ready"); // 每一站都摆好了再揭开
  }

  placeLabels() {
    const { spots, core, tall, room } = this.map;
    for (const [key, el] of Object.entries(this.spots)) {
      const { x, y, r = 0 } = spots[key] || {};
      el.classList.toggle("hidden", x === undefined);
      el.style.cssText = `left:${x}px;top:${y}px;--r:${r}px;`;
    }
    this.scene.style.setProperty("--room", `${Math.round(room)}px`);
    this.root.style.setProperty("--k", this.map.k.toFixed(3));
    this.scene.style.setProperty("--slot", `${Math.floor(spots.assistant.x - spots.manual.x)}px`); // 窄屏一排入口，每个能占多宽
    $("flow-core").style.cssText = `left:${core.x}px;top:${core.y}px;--r:${core.r * 0.5}px`;
    $("flow-slip").style.cssText = `left:${spots.read.x}px;top:${spots.read.y - spots.read.r}px`;
    $("flow-stopped").style.cssText = `left:${spots.income.x}px;top:${spots.income.y + 5}px`;
    [...$("flow-shelves").children].forEach((el, c) => {
      el.style.left = tall ? "" : `${this.map.listX}px`;
      el.style.top = tall ? "" : `${this.map.rowY(c)}px`;
    });
  }

  /** 有多少笔走这条路，就画多少股线（按平方根收一收，不然全是截图的） */
  strands() {
    const { map, shelves, data } = this;
    const roll = dice(3);
    const list = [];
    const add = (way, color, n, light, extra = {}) => {
      for (let i = 0; i < n; i++) {
        list.push({
          path: way.row, color, light: light * (0.7 + roll() * 0.6), half: 0.9 + roll() * 0.7, phase: roll() * 40, source: -1, lane: roll() * 2 - 1, ...extra,
          ...(extra.lane === undefined ? {} : { lane: extra.lane + (roll() - 0.5) * (1.7 / Math.max(2, shelves.length)) }),
        });
      }
    };
    SOURCES.forEach((source, s) => {
      add(map.way(source, Math.floor(shelves.length / 2)), INK.plain, 1, 0.07, { source: s }); // 还没走过账的入口，也看得出路在哪
      const n = shelves.map(() => 0);
      for (const [from, c, amount] of data.links) if (from === s) n[this.place[c]] += amount;
      n.forEach((amount, c) => amount && add(map.way(source, c), c, Math.min(7, Math.ceil(Math.sqrt(amount) * 0.75)), 0.29, { source: s, lane: map.lane(c) }));
    });
    for (const [source, kind] of data.skipped) add(map.way(source, kind), INK.dropped, 2, 0.12);
    if (isOpen("ai_image")) add(map.way("ai_image", "held"), INK.held, 2, data.held.count ? 0.2 : 0.07);
    add(map.way("review"), INK.moon, isOpen("review") ? 3 : 1, isOpen("review") ? 0.22 : 0.07);
    for (const { from, to } of data.review?.rows || []) { // 上次复核给哪几笔换了类
      const [out, back] = [this.shelfOf.get(from), this.shelfOf.get(to)];
      if (from === to || out === undefined || back === undefined) continue;
      add(map.way("out", out), out, 1, 0.2);
      add(map.way("back", back), back, 1, 0.2);
    }
    if (!map.tall) {
      shelves.forEach((s, c) => s.count && add(map.way("shelf", c), c, 2, 0.3));
      for (const name of ["backup", "hints"]) add(map.way(name), INK.ember, 1, 0.22);
    }
    return list;
  }

  /** 会留在画面上的光点：账本里的每一笔、被拦下的、等点头的 */
  makeDots() {
    const { map, data } = this;
    const { bills, skipped, held } = data;
    const roll = dice(11);
    const spread = Math.min(5.8, 0.6 + bills.length * 0.02);
    const pace = this.speed(460);
    const start = (part) => (this.settled ? -1000 : this.opened + spread * part);
    const spots = homes(map, bills.map((b) => this.place[b[1]]));
    this.departures = bills.map((_, i) => i).sort((a, b) => bills[a][3] - bills[b][3]); // 开场按日子先后出发
    const turn = [];
    this.departures.forEach((i, n) => (turn[i] = n));
    const scale = map.core.r / 155;
    this.dots = bills.map(([s, c, amount], i) => {
      const way = map.way(SOURCES[s], this.place[c]);
      return {
        path: way.row, birth: start(turn[i] / bills.length), lasts: (way.cost / pace) * (0.92 + roll() * 0.2),
        lane: map.lane(this.place[c]) + (roll() - 0.5) * 0.2, size: dotSize(amount) * scale, color: this.place[c],
        home: spots[i], source: s,
      };
    });
    this.landings = this.settled ? [] : this.dots.map((d, i) => [d.birth + d.lasts, i]).sort((a, b) => a[0] - b[0]);
    this.perSource = SOURCES.map((_, s) => bills.filter((b) => b[0] === s).length || 1);
    const pile = (source, kind, n, color) => {
      for (let i = 0; i < n; i++) {
        const way = map.way(source, kind);
        this.dots.push({
          path: way.row, birth: start(roll()), lasts: way.cost / pace, lane: roll() * 2 - 1,
          size: (kind === "held" ? 3.2 : 1.5) * (map.tall ? 0.8 : map.k), color, home: pileHome(map, kind, i), source: SOURCES.indexOf(source), light: kind === "held" ? 0.98 : 0.8,
        });
      }
    };
    const perKind = new Map();
    for (const [source, kind, n] of skipped) perKind.set(kind, { source, n: (perKind.get(kind)?.n || 0) + n });
    const each = Math.ceil(Math.max(0, ...[...perKind.values()].map((k) => k.n)) / (map.tall ? 7 : 45)) || 1; // 堆太高就一点代表好几行
    for (const [kind, { source, n }] of perKind) pile(source, kind, Math.ceil(n / each), INK.dropped);
    pile("ai_image", "held", Math.min(24, held.count), INK.held);
  }

  placeGates() {
    const { spots } = this.map;
    this.gates = [...SOURCES, ...STEPS, ...SIDE_JOBS].filter((key) => spots[key]);
    this.stage.gates.count = this.gates.length;
    this.gates.forEach((key, i) => {
      const { x, y, r } = spots[key];
      this.stage.gates.set(i, [x, y, r, SIDE_INK[key] ?? INK.plain]);
    });
  }

  /* ---------- 每一站平时写着什么 ---------- */

  describe() {
    if (!this.data) return;
    const { seen, held, memory, working, waiting, retrying, failed } = this.data;
    const { ai, backup } = state;
    const reader = ai?.recognizer === "assistant" ? "助理识别" : NAMES.read;
    this.spots.read.querySelector("strong").textContent = reader;
    this.idle = {
      inbox: waiting ? `${waiting} 份在排队` : retrying ? `${retrying} 份待重试` : failed ? `${failed} 份没认出来` : seen.jobs ? `收过 ${seen.jobs} 份` : "放下就能走",
      read: working ? "正在看…" : seen.rows ? `认出 ${count(seen.rows)} 行` : "把字读成账",
      sift: "不算的拦下",
      check: "别记成两遍",
      sort: memory.shops ? `记得 ${memory.shops} 家店` : "放进各自的类",
      held: this.map?.tall ? `等你看 ${held.count}` : held.count ? `${held.count} 笔 ${roughly(held.yuan)}` : "现在没有",
      backup: backup?.error ? "上次没备份成" : backup?.last_at ? when(backup.last_at) : "还没备份过",
      hints: "哪天忘了会问一句",
      review: reviewIdle(this.data),
    };
    for (const step of ["inbox", "read"]) if (!isOpen("ai_image")) this.idle[step] = "没接 AI，没开";
    for (const [key, el] of Object.entries(this.spots)) {
      el.classList.toggle("is-closed", !isOpen(key));
      if (!this.says.has(key) && this.idle[key]) this.write(key, this.idle[key]);
    }
    this.spots.held.classList.toggle("has-some", held.count > 0);
    this.spots.backup.classList.toggle("is-alert", Boolean(backup?.error));
    this.spots.review.classList.toggle("is-alert", Boolean(state.review.problem));
  }

  write(key, text) {
    const el = this.spots[key].querySelector(".flow-say");
    if (el.textContent !== text) el.textContent = text;
  }

  /** 这一站正在做什么。过一会儿没有新的，就变回平时的样子 */
  say(key, text, hold = 2.6) {
    this.write(key, text);
    this.spots[key].classList.add("is-on");
    this.says.set(key, this.time + hold);
  }

  hush(key) {
    this.says.delete(key);
    this.spots[key].classList.remove("is-on");
    if (this.idle[key]) this.write(key, this.idle[key]);
    else this.numbers();
  }

  hit(key, busy = 1) {
    this.hits[key] = this.time;
    this.busy[key] = Math.max(this.busy[key] || 0, busy);
  }

  /** 一步一步把这次记账讲出来，最后一步是亮的 */
  tell(steps) {
    this.story = steps;
    $("flow-caption").innerHTML = steps.map((s) => `<span>${escapeHtml(s)}</span>`).join("");
  }

  rest() {
    const { per_dot, bills } = this.data;
    const span = SPAN[this.data.period];
    this.root.classList.remove("is-now");
    const mouse = matchMedia("(hover: hover)").matches;
    if (this.napping) return this.tell([`没人动，先歇着。${mouse ? "动一下鼠标" : "碰一下屏幕"}接着演，有新账也会自己醒`]);
    if (!bills.length) return this.tell([`${span}还没有账。记下第一笔，就会从左边流进来`]);
    const look = mouse && this.stage ? "，指着它能看到是哪笔" : "，颜色是它归的类";
    this.tell([per_dot > 1 ? `每 ${per_dot} 笔账画一个光点${look}` : `每个光点都是一笔真实的账${look}`]);
  }

  numbers() {
    const { tally, data } = this;
    $("flow-total").textContent = tally.yuan >= 1e6 ? roughly(tally.yuan) : yuan(tally.yuan);
    $("flow-count").textContent = `${count(tally.count)} 笔`;
    this.rowsOfShelf.forEach((el, i) => {
      el.parentElement.classList.toggle("is-empty", !this.filled(i));
      const text = this.filled(i) ? `${roughly(tally.shelves[i])} · ${Math.round((tally.shelves[i] / (tally.yuan || 1)) * 100)}%` : "";
      if (el.textContent !== text) el.textContent = text;
    });
    SOURCES.forEach((key, i) => this.says.has(key) || this.write(key, isOpen(key) || tally.sources[i] ? `${count(tally.sources[i])} 笔` : "没开"));
    const part = this.settled ? 1 : tally.next / data.bills.length;
    let stopped = 0;
    SKIPS.forEach((kind) => {
      const n = sum(data.skipped.filter((s) => s[1] === kind).map((s) => s[2]));
      stopped += n;
      this.write(kind, String(Math.round(n * part)));
      this.spots[kind].classList.toggle("is-empty", !n);
    });
    $("flow-stopped").textContent = `拦下 ${count(Math.round(stopped * part))}`; // 窄屏放不下五个格子，合成一个数
  }

  /** 这一类在这段时间里有没有账，刚落进来的也算 */
  filled(shelf) {
    return this.shelves[shelf].count > 0 || this.tally.shelves[shelf] > 0;
  }

  /** 这一笔在不在正看着的这段时间里 */
  counts(row) {
    return row.day.startsWith(this.data.dates);
  }

  /* ---------- 一帧一帧往前走 ---------- */

  /** 按了暂停、没人看、滚出画面，都不动 */
  get moving() {
    return !this.paused && !this.napping && this.onScreen !== false;
  }

  /** 改这三样都从这里走：停的时候网页元素的动画一起停，不然显卡照样闲不下来 */
  shift(change) {
    Object.assign(this, change);
    this.root.classList.toggle("is-idle", !this.moving);
    this.redraw();
  }

  /** 画面变了，至少要重画一次。不动的时候没有循环在跑，要靠它叫醒 */
  redraw() {
    this.dirty = true;
    if (this.raf || this.closed) return;
    this.last = this.pace.since = 0;
    this.raf = requestAnimationFrame((t) => this.frame(t));
  }

  frame(now) {
    this.raf = 0;
    const dt = Math.min(0.05, (now - (this.last || now)) / 1000);
    this.last = now;
    if (!this.map || this.onScreen === false) return; // 摆好了、滚回来了，会再叫醒
    const { focus } = this;
    const easing = focus.on ? focus.level < 1 : focus.level > 0;
    if (easing) focus.level = Math.min(1, Math.max(0, focus.level + (focus.on ? dt : -dt) * 6));
    if (this.moving) this.advance(dt);
    if (this.dirty || (this.stage && (easing || this.moving))) this.paint();
    this.dirty = false;
    if (this.moving) this.keepPace(now);
    if (this.moving || easing) this.raf ||= requestAnimationFrame((t) => this.frame(t));
  }

  /** 有人在：歇着的话接着演 */
  seen() {
    this.seenAt = performance.now();
    if (!this.napping) return;
    this.shift({ napping: false });
    this.restUntil = this.time + 0.8;
    this.rest();
  }

  /** 演完一段、没有新账时才歇，停下的画面不会卡在半路。当大屏挂着的不歇 */
  nap() {
    if (performance.now() - this.seenAt < NAP_MS || this.says.size || this.root.classList.contains("is-full")) return false;
    this.shift({ napping: true });
    this.rest();
    return true;
  }

  advance(dt) {
    this.time += dt;
    if (this.time > REWIND + 60 && this.settled) this.rewind();
    const due = this.events.filter((e) => e.at <= this.time);
    if (due.length) {
      this.events = this.events.filter((e) => e.at > this.time);
      due.sort((a, b) => a.at - b.at).forEach((e) => (e.act && e.act !== this.act) || e.run());
    }
    for (const [key, until] of this.says) {
      if (until <= this.time) this.hush(key);
    }
    const fade = Math.exp(-dt * 2.1);
    for (const key of Object.keys(this.busy)) this.busy[key] *= fade;
    this.heat = this.heat.map((h) => h * Math.exp(-dt * 2.6));
    this.warm *= Math.exp(-dt * 1.4);
    if (this.settled) {
      this.drift();
      this.cue();
    } else {
      this.pour();
    }
    this.carry();
  }

  later(delay, run, act = 0) {
    this.events.push({ at: this.time + delay, run, act });
  }

  /** 开场：账按日子先后涌进账本，数字跟着往上滚 */
  pour() {
    const { tally, data, dots, landings } = this;
    const { bills, total } = data;
    const all = (tally.all ||= sum(bills.map((b) => b[2])) || 1);
    while (tally.left < bills.length && dots[this.departures[tally.left]].birth <= this.time) {
      const s = bills[this.departures[tally.left++]][0];
      tally.sources[s] = Math.round((++tally.out[s] / this.perSource[s]) * data.sources[s].count);
      this.hit(SOURCES[s], 0.8);
    }
    while (tally.next < landings.length && landings[tally.next][0] <= this.time) {
      const [s, c, amount, day] = bills[landings[tally.next][1]];
      tally.next++;
      tally.count = Math.round((total.count * tally.next) / bills.length);
      tally.yuan += (amount / all) * total.yuan;
      tally.shelves[this.place[c]] += (amount / all) * total.yuan;
      tally.day = Math.max(tally.day, day);
      this.heat[this.place[c]] = Math.min(1, this.heat[this.place[c]] + 0.16);
      this.warm = Math.min(1.3, this.warm + 0.05);
      if (isRead(SOURCES[s])) for (const step of STEPS) this.hit(step, 0.8);
    }
    if (tally.next) $("flow-latest").textContent = dayText(data.from, tally.day);
    if (tally.next === landings.length) {
      this.settled = true;
      this.tally = this.totals();
      this.warm = 1.6;
      this.stage?.ripple(this.time, INK.ember);
      this.later(1.6, () => ($("flow-latest").textContent = ""));
      this.restUntil = this.time + 2.2;
      this.rest();
    }
    this.numbers();
  }

  /** 平时：把账本里的账一笔笔淡淡地重放，落到哪笔，哪笔就亮一下 */
  drift() {
    const { bills } = this.data;
    if (!this.stage || !bills.length || this.time < this.nextDrift) return;
    const { map } = this;
    this.nextDrift = this.time + Math.max(0.16, Math.min(0.9, 30 / bills.length));
    const i = (this.drifting = ((this.drifting ?? -1) + 1) % bills.length);
    const [s, c, amount] = bills[i];
    const shelf = this.place[c];
    const way = map.way(SOURCES[s], shelf);
    const lasts = way.cost / this.speed(210);
    this.stage.launch({ path: way.row, birth: this.time, lasts, lane: map.lane(shelf), size: Math.min(2.8, dotSize(amount)) * map.k, color: shelf, source: s, light: 0.72 });
    this.stage.flash(i, this.time + lasts);
    this.later(lasts, () => (this.heat[shelf] = Math.max(this.heat[shelf] || 0, 0.3)));
  }

  paint() {
    const { stage, map } = this;
    if (!stage) return drawStill($("flow-canvas"), {
      map, dots: this.dots, strands: this.strands(), ratio: this.ratio,
      colors: this.shelves.map((s) => s.glow), filled: this.shelves.map((_, c) => this.filled(c)),
    });
    this.gates.forEach((key, i) => {
      const scan = (key === "read" && (this.data.working || this.reading)) || (key === "review" && (this.data.reviewing || this.reviewing)) ? 1 : 0;
      stage.gates.set(i, [Math.max(this.busy[key] || 0, scan * 0.9), this.hits[key] ?? -99, key === "held" ? -1 : scan, isOpen(key) ? 1 : 0.35], 4);
    });
    const arcs = new Float32Array(map.arcs.flatMap(([a, b], c) => [a, b, c, this.filled(c) || this.heat[c] > 0.05 ? this.heat[c] : -1]));
    const { category, source, level } = this.focus;
    stage.draw({
      time: this.time, core: map.core, mouth: map.mouth, arcs, warm: this.warm, hover: this.hover,
      focus: [category, source, level], grown: this.settled ? 2 : (this.time - this.opened + 0.9) * 0.75,
    });
  }

  /** 跟不上时把画面画粗一点；画粗了也没变快，说明不是显卡的事（比如手机在省电），就还原 */
  keepPace(now) {
    const { pace } = this;
    if (pace.given || !this.stage) return;
    if (!pace.since || now - pace.since > 5000) return Object.assign(pace, { since: now, frames: 0 });
    pace.frames++;
    if (now - pace.since < 2000) return;
    const fps = (pace.frames * 1000) / (now - pace.since);
    Object.assign(pace, { since: now, frames: 0 });
    if (fps < 10 || (!pace.before && (fps > 48 || this.ratio <= 1))) return;
    if (!pace.before) Object.assign(pace, { before: fps, full: this.ratio });
    else if (fps < pace.before * 1.15) [this.ratio, pace.given] = [pace.full, true];
    else return void (pace.before = fps > 48 ? 0 : fps);
    if (!pace.given) this.ratio = Math.max(1, this.ratio * 0.7);
    this.stage.resize(this.map.w, this.map.h, this.ratio);
  }

  rewind() {
    this.time -= REWIND;
    this.stage?.rewind(REWIND);
    this.events.forEach((e) => (e.at -= REWIND));
    this.riders.forEach((r) => (r.birth -= REWIND));
    this.awaiting.forEach((since, job) => this.awaiting.set(job, since - REWIND));
    this.says.forEach((until, key) => this.says.set(key, until - REWIND));
    for (const key of Object.keys(this.hits)) this.hits[key] -= REWIND;
    this.restUntil -= REWIND;
    this.nextDrift -= REWIND;
    this.raisedAt -= REWIND;
  }

  /* ---------- 重演一次记账 ---------- */

  /** 没在演就接着演下一段：刚发生的排在最前，没有就轮流重演最近几次 */
  cue() {
    if (this.act || this.time < this.restUntil) return;
    const next = this.fresh.shift();
    if (next) return this.perform(next, true);
    const { stories, working } = this.data;
    if (working || this.awaiting.size || this.nap()) return;
    if (stories.length) this.perform(stories[this.turn++ % stories.length], false);
  }

  stop() {
    this.act = 0;
    this.acting = null;
    this.reading = this.reviewing = false;
    this.riders.forEach((r) => r.el.remove());
    this.riders = [];
    for (const key of [...this.says.keys()]) this.hush(key); // 演到一半停下的，那一站别还说着
    this.closeSlip();
    this.markReel(null);
  }

  perform(story, live) {
    if (!this.awaiting.has(story.job)) this.stop(); // 等到结果了就接着刚才停下的地方演
    this.act = ++this.acts;
    this.acting = { story, live };
    this.markReel(story);
    this.root.classList.toggle("is-now", live);
    const { kind, rows } = story;
    if (kind === "review") return this.review(story, live);
    const ready = isRead(kind) ? this.arrive(story) : 0.3;
    if (rows) this.handle(story, ready, live);
    else {
      this.awaiting.set(story.job, this.time);
      this.later(ready, () => ((this.act = 0), (this.acting = null)), this.act); // 停在“正在识别”，等结果
    }
  }

  /** 一份素材从入口到识别。返回多久之后认出来 */
  arrive(story) {
    const { kind, who, images, job } = story;
    const act = this.act;
    if (this.awaiting.delete(job)) return 0.1; // 前半段已经演过了
    const way = this.map.way(kind, 0);
    const pace = this.speed(175);
    const pieces = Math.min(6, Math.max(1, images));
    const { did, told, got, busy } = HANDED[kind];
    const shape = { ai_voice: " is-voice", ai_text: " is-words" }[kind] || "";
    const leg = (from, to, delay) => {
      const lasts = (way.cost * (to - from)) / pace;
      for (let i = 0; i < pieces; i++) {
        const lane = ((i % 3) - 1) * 0.8;
        this.later(delay + i * 0.2, () => {
          this.fly(way, { from, to, lasts, size: 3, color: INK.plain, lane, kind });
          this.ride(`<i class="flow-sheet${shape}"></i>`, way, { from, to, lasts, lane });
        }, act);
      }
      return delay + (pieces - 1) * 0.2 + lasts;
    };
    this.later(0.05, () => {
      this.hit(kind);
      this.say(kind, this.by(who) + did(images), 4);
      this.tell([who + told(images)]);
    }, act);
    const inbox = leg(0, way.marks.inbox, 0.2);
    this.later(inbox, () => (this.hit("inbox"), this.say("inbox", got(images))), act);
    const read = leg(way.marks.inbox, way.marks.read, inbox + 0.35);
    this.later(read, () => {
      this.reading = true;
      this.hit("read");
      this.say("read", `${busy}…`, 60);
      this.tell([...this.story, busy]);
      this.openSlip(story);
    }, act);
    return read + SCAN;
  }

  /** 识别出来的（或直接记的）一行行往下走，每到一站说一句在做什么 */
  handle(story, start, live) {
    const { kind, who, rows, checked, count: total } = story;
    const act = this.act;
    const read = isRead(kind);
    const pace = this.speed(185);
    const gap = Math.max(0.2, Math.min(0.75, 7 / rows.length));
    const passed = { kept: 0, yuan: 0, dropped: 0, held: 0, outside: 0 };
    let last = start;
    // 开头这几句说到最后都留着
    const one = total === 1 ? `「${rows[0].name}」` : ` ${count(total)} 笔`;
    const opening = read
      ? [who + HANDED[kind].told(story.images), HANDED[kind].found(total), ...(checked ? ["本人核对过"] : [])]
      : [{ manual: `${who}在手机上记了${one}`, assistant: `${who}跟助理说了一声，记了${one}`, csv_import: `导入了 ${count(total)} 笔旧账` }[kind]];

    if (read) this.later(start, () => {
      this.hit("read");
      this.fillSlip(story);
      this.say("read", HANDED[kind].found(total), 4);
      this.tell(opening);
    }, act);
    else this.later(0.05, () => {
      this.hit(kind);
      this.say(kind, kind === "csv_import" ? `导入 ${count(total)} 笔` : `${this.by(who)}记了${total === 1 ? "一" : ` ${count(total)} `}笔`, 4);
      this.tell([...opening, "分类已经有了，直接进账本"]);
    }, act);

    rows.forEach((row, i) => {
      const shelf = typeof row.to === "number" ? (this.shelfOf.get(row.to) ?? this.shelves.length - 1) : -1;
      const way = this.map.way(kind, shelf < 0 ? row.to : shelf);
      if (!way) return;
      const from = read ? way.marks.read : 0;
      const lasts = (way.cost * (1 - from)) / pace;
      const birth = start + 0.25 + i * gap;
      const at = (mark) => birth + (lasts * (way.marks[mark] - from)) / (1 - from);
      const color = shelf >= 0 ? shelf : row.to === "held" ? INK.held : INK.dropped;
      const lane = shelf >= 0 ? this.map.lane(shelf) : 0;
      const flag = {}; // 旗子插上了才有 el
      this.later(birth, () => {
        this.fly(way, { from, to: 1, lasts, size: Math.max(2.8, dotSize(row.yuan)), color, lane, kind });
        const until = shelf >= 0 ? way.marks.mouth : way.marks[row.to === "held" ? "check" : "sift"];
        const end = shelf >= 0 ? "" : row.to === "held" ? "is-held" : "is-dropped"; // 被拦下的划掉，要问的变黄
        flag.el = this.raise(row, way, { from, lasts, lane, until, end }, { torn: read ? this.tear(i) : undefined });
        if (!read) this.tint(flag, shelf);
      }, act);
      if (read) this.passSteps(row, shelf, at, flag, act, checked);
      this.later(birth + lasts, () => this.land(row, shelf, kind, live, passed), act);
      last = Math.max(last, birth + lasts);
      if (read && i === rows.length - 1) this.later(birth, () => (this.reading = false), act);
    });
    if (read) this.later(start + 0.25 + (rows.length - 1) * gap + 0.7, () => this.closeSlip(true), act);

    this.finish(last, () => [...opening, ...outcome(passed, SPAN[this.data.period])], live);
  }

  /** 演到 last 就完了：说一句结果，歇一会儿。刚发生的还要对一遍数 */
  finish(last, story, live) {
    this.later(last + 0.3, () => this.tell(story()), this.act);
    this.later(last + 2.6, () => {
      this.stop();
      this.restUntil = this.time + 1;
      if ((live || this.stale) && !this.fresh.length) guarded(() => this.settle())();
      else this.rest();
    }, this.act);
  }

  /** 每晚复核：最近的账从账本里取出来再看一遍，没问题的放回去，归错的换到该去的那一类 */
  review(story, live) {
    const { who, rows, looked, more } = story; // more 是这一趟里后来又改的，前面看账的那段已经演过了
    const act = this.act;
    const saw = more ? "边看边改" : looked === 0 ? "没有新记的账要看" : `把${looked ? ` ${count(looked)} 笔账` : "最近的账"}再看一遍`;
    const asked = rows.filter((r) => r.why).length;
    const found = [rows.length > asked && `改了 ${rows.length - asked} 笔`, asked && `${asked} 笔拿不准，先问你`].filter(Boolean);
    if (!found.length && looked !== 0 && !(live && looked === null)) found.push("都没问题"); // 助理刚来，还没看完，先不下结论
    this.later(0.05, () => {
      this.reviewing = true;
      this.hit("review");
      this.say("review", saw, 60);
      this.tell([`${who}来复核`, saw]);
    }, act);

    const { bills } = this.data;
    const glanced = more ? [] : this.glanced(story);
    let last = 1;
    glanced.forEach((i, n) => {
      const shelf = this.place[bills[i][1]];
      const start = 0.4 + n * 0.17;
      this.later(start, () => this.stage?.flash(i, this.time), act);
      const seen = this.shuttle("out", shelf, start, bills[i][2]);
      last = Math.max(last, this.shuttle("back", shelf, seen + 0.35, bills[i][2]));
    });
    const gap = Math.max(0.35, Math.min(1.5, 9 / (rows.length || 1)));
    let decided = 0;
    rows.forEach((row, n) => {
      const [from, to] = [this.shelfOf.get(row.from), this.shelfOf.get(row.to)];
      const flag = (shelf, from, end) => (way, lasts) => this.later(lasts * from, () => {
        const el = this.raise(row, way, { from, lasts: lasts * (1 - from), until: 0.94, end }, { aside: true });
        if (el) this.tint({ el }, shelf);
        if (el && row.why && end) el.classList.add(end);
      }, act);
      const seen = this.shuttle("out", from, 0.4 + glanced.length * 0.1 + n * gap, row.yuan, flag(from, 0, row.to === "gone" ? "is-dropped" : ""));
      decided = Math.max(seen + 0.4, decided + gap); // 一笔一笔地说，不抢话
      this.later(decided, () => {
        this.hit("review");
        this.say("review", `${row.name}：${verdict(row)}`, 60);
      }, act);
      const landed = this.shuttle("back", to, decided, row.yuan, flag(to, 0.22, row.why ? "is-held" : "")); // 离开这一站再插旗子，免得盖住图标
      this.later(landed, () => this.putBack(row, from, to, live), act);
      last = Math.max(last, landed);
    });
    this.later(last, () => {
      this.reviewing = false;
      this.say("review", found.join("，") || saw, 2.4);
    }, act);
    this.finish(last, () => [`${who}来复核`, saw, ...found], live);
  }

  /** 那次复核还看过哪些没问题的：那两天里记进来的。识别模型只看认出来的，手记的它不看 */
  glanced({ at, looked, rows }) {
    const { bills, from } = this.data;
    const today = (new Date(at.slice(0, 10)) - new Date(from)) / DAY_MS;
    const most = looked === null ? GLANCED : Math.min(GLANCED, looked - rows.length);
    const near = bills.flatMap(([s, , amount, , name, booked], i) => {
      const its = booked <= today && booked >= today - 1 && (looked === null || isRead(SOURCES[s]));
      return its && !rows.some((r) => r.name === name && r.yuan === amount) ? [i] : [];
    });
    return most > 0 ? near.slice(-most) : [];
  }

  /** 在账本和复核之间飞一趟，返回什么时候到。没有这条路就当已经到了：本来就没计入的，或者原来那一类已经空了 */
  shuttle(leg, shelf, start, amount, ride = () => {}) {
    const way = this.map.way(leg, shelf);
    if (!way || shelf === undefined) return start;
    const lasts = way.cost / this.speed(190);
    this.later(start, () => {
      this.fly(way, { from: 0, to: 1, lasts, size: Math.max(2.6, dotSize(amount)), color: shelf, lane: 0, kind: "review" });
      ride(way, lasts);
    }, this.act);
    return start + lasts;
  }

  /** 看完放回账本 */
  putBack(row, from, to, live) {
    if (to !== undefined) {
      this.heat[to] = 1;
      this.warm = Math.min(1.6, this.warm + 0.35);
      this.stage?.ripple(this.time, to);
    }
    if (!live || !this.counts(row)) return;
    const { tally } = this;
    if (from !== undefined) tally.shelves[from] -= row.yuan;
    if (to !== undefined) tally.shelves[to] += row.yuan;
    const more = (typeof row.to === "number") - (typeof row.from === "number"); // 去掉一笔是 -1，原来没计入、现在计入的是 1
    tally.count += more;
    tally.yuan += more * row.yuan;
    this.numbers();
  }

  /** 入口下面那句话要不要带上名字：窄屏六个入口挤在一排，带了会折行压到线上，下面的说明里反正有 */
  by(who) {
    return this.map.tall ? "" : who;
  }

  passSteps(row, shelf, at, flag, act, checked) {
    this.later(at("sift"), () => {
      this.hit("sift", 0.8);
      if (row.to in SIFTED) this.say("sift", `${row.name}：${SIFTED[row.to]}`);
    }, act);
    if (row.to in SIFTED) return;
    this.later(at("check"), () => {
      this.hit("check", 0.8);
      this.say("check", row.to === "held" ? `${row.name}：${HOLD[row.why] || "拿不准"}，先问` : checked ? "本人核对过" : "没重复，放行");
    }, act);
    if (shelf < 0) return;
    this.later(at("sort"), () => {
      this.hit("sort", 0.8);
      this.tint(flag, shelf);
      const name = categoryName(row.to);
      const shop = `认得\u200b${row.shop}`; // 店名太长时在“认得”后面换行（那里藏着一个零宽空格）
      this.say("sort", row.why ? `${row.name} → ${name}，打个问号` : row.shop ? `${shop} → ${name}` : `${row.name} → ${name}`);
    }, act);
  }

  land(row, shelf, kind, live, passed) {
    if (shelf < 0) {
      this.hit(row.to);
      passed[row.to === "held" ? "held" : "dropped"]++;
      if (live) {
        const { held, skipped } = this.data;
        if (row.to === "held") Object.assign(held, { count: held.count + 1, yuan: held.yuan + row.yuan });
        else if (this.counts(row)) skipped.push([kind, row.to, 1]);
        this.describe();
        this.numbers();
      }
      this.spots[row.to].classList.add("is-on");
      this.says.set(row.to, this.time + 1.2);
      return;
    }
    passed.kept++;
    passed.yuan += row.yuan;
    this.heat[shelf] = 1;
    this.warm = Math.min(1.6, this.warm + 0.55);
    this.stage?.ripple(this.time, shelf);
    if (!this.counts(row)) return void passed.outside++;
    if (live) {
      this.tally.count++;
      this.tally.yuan += row.yuan;
      if (this.shelfOf.has(row.to)) this.tally.shelves[shelf] += row.yuan; // 头一回用的分类，清单上还没有
      this.tally.sources[SOURCES.indexOf(kind)]++;
      this.numbers();
    }
    const latest = $("flow-latest");
    latest.textContent = `${live ? "＋" : ""}${yuan(row.yuan)}`;
    latest.classList.remove("is-new");
    void latest.offsetWidth; // 让动画从头再放一次
    latest.classList.add("is-new");
    const stamp = (this.stamp = this.time);
    this.later(1.8, () => stamp === this.stamp && (latest.textContent = ""));
  }

  fly(way, { from, to, lasts, size, color, lane, kind }) {
    this.stage?.launch({ path: way.row, birth: this.time, lasts, from, to, size: size * this.map.k, color, lane, source: SOURCES.indexOf(kind), light: 0.98 });
  }

  /** 每秒走多少像素：画面大就走快些，走完一趟的时间差不多 */
  speed(base) {
    return base * (this.map.tall ? 0.62 : this.map.w / 1160);
  }

  /* ---------- 跟着光点走的网页元素 ---------- */

  ride(html, way, { from, to = 1, lasts, lane = 0, until = to, end = "" }) {
    const layer = $("flow-riders");
    layer.insertAdjacentHTML("beforeend", html);
    const el = layer.lastElementChild;
    this.riders.push({ el, way, from, to, lasts, lane, until, end, birth: this.time });
    return el;
  }

  /** 带着它们往前走，到了地方就收起来。后面的旗子要盖上来时，前面那面先收：它已经亮过相了 */
  carry() {
    const shown = []; // 从后往前看，旗子占了哪些地方
    const covers = (a, b) => Math.abs(a.x - b.x) < (a.w + b.w) / 2 && Math.abs(a.y - b.y) < (a.h + b.h) / 2;
    const onward = [...this.riders].reverse().filter(({ el, way, from, to, lasts, lane, until, end, birth, label }) => {
      const t = from + ((to - from) * (this.time - birth)) / lasts;
      // 光点有的贴着线束上沿走，有的贴着下沿。旗子都插在正中，高低才错得开；过了最后一站线散开了，再跟着自己的光点
      const spread = label ? Math.min(1, Math.max(0, t - (way.marks.sort ?? 0)) * 25) : 1;
      const [x, y] = this.map.at(way, Math.min(t, until), lane * spread);
      el.style.transform = `translate(${x.toFixed(1)}px, ${y.toFixed(1)}px)`;
      const box = label && { x: x + label.dx, y: y + label.dy, w: label.w, h: label.h };
      if (t < until && !(box && shown.some((b) => covers(b, box)))) {
        if (box) shown.push(box);
        return true;
      }
      el.classList.add("is-leaving", ...(end && t >= until ? [end] : []));
      setTimeout(() => el.remove(), 900);
      return false;
    });
    this.riders = onward.reverse();
  }

  /** 给光点插一面写着是哪笔账的小旗子。挤在一起时错开高低，太密就隔几个插一面。torn 是从小票上撕下来的地方，aside 是写在光点左边：复核贴着画面顶上，上面没地方插 */
  raise(row, way, trip, { torn, aside = false } = {}) {
    if (this.map.tall || this.riders.length > 7 || (!aside && this.time - this.raisedAt < 0.42)) return null;
    const name = `<span>${escapeHtml(row.name)} <b>${yuan(row.yuan)}</b></span>`;
    if (aside) {
      const el = this.ride(`<div class="flow-flag is-aside">${name}</div>`, way, trip);
      const { offsetWidth: w, offsetHeight: h } = el.firstElementChild;
      this.riders.at(-1).label = { dx: -14 * this.map.k - w / 2, dy: 0, w, h };
      return el;
    }
    this.raisedAt = this.time;
    const up = (34 + (++this.raised % 3) * 26) * this.map.k;
    const rise = torn === undefined ? 8 : torn + up + 11 * this.map.k;
    const el = this.ride(`<div class="flow-flag" style="--up:${up}px;--rise:${rise}px">${name}</div>`, way, trip);
    const { offsetWidth: w, offsetHeight: h } = el.firstElementChild;
    this.riders.at(-1).label = { dx: 0, dy: -up - h / 2, w, h };
    return el;
  }

  /** 归好类了：旗子描上这一类的颜色 */
  tint(flag, shelf) {
    flag.el?.style.setProperty("--tint", this.shelves[shelf].glow);
    flag.el?.classList.add("is-sorted");
  }

  /* ---------- 小票：正在识别的那张图 ---------- */

  /** 浮在「AI 识别」上面。光扫过去，一行行认出来，再一行行撕下来往下送。还没等到结果时每行都是灰条；语音先是一段声波，听完才有字 */
  openSlip({ job, kind, rows, said, images }) {
    if (this.map.tall) return;
    this.slipOf = job;
    const voice = kind === "ai_voice";
    const lines = rows?.slice(0, SLIP_LINES) || Array.from({ length: voice ? 2 : said ? 1 : SLIP_LINES }, () => null);
    const slip = $("flow-slip");
    slip.innerHTML = `<div class="flow-stack">
      ${`<i class="flow-under"></i>`.repeat(Math.min(2, Math.max(0, images - 1)))}
      <div class="flow-paper${voice ? " is-voice" : ""}">
        ${voice ? `<div class="flow-wave">${"<i></i>".repeat(19)}<i class="flow-beam"></i></div>` : ""}
        <p class="flow-said">${said ? saidHtml(said, voice) : ""}</p>
        <div class="flow-lines"><ol>${(rows || lines).map(slipLine).join("")}</ol></div>
        ${voice ? "" : `<i class="flow-beam"></i>`}
      </div>
    </div>`;
    slip.className = "flow-slip";
    const items = [...slip.querySelectorAll("li")];
    if (rows) lines.forEach((_, i) => this.later((SCAN * (i + 1)) / (lines.length + 1), () => items[i].classList.add("is-read"), this.act));
  }

  fillSlip(story) {
    const slip = $("flow-slip");
    if (this.map.tall) return;
    if (this.slipOf !== story.job || slip.classList.contains("hidden")) this.openSlip(story);
    if (slip.querySelector("li:empty")) slip.querySelector("ol").innerHTML = story.rows.map(slipLine).join("");
    if (story.said && slip.querySelector(".flow-said:empty")) slip.querySelector(".flow-said").innerHTML = saidHtml(story.said);
    slip.classList.add("is-done");
  }

  /** 撕下第 i 行，返回它在站点上方多远（负数），旗子就从那里升起来 */
  tear(i) {
    const slip = $("flow-slip");
    const line = slip.querySelectorAll("li")[i];
    if (!line || slip.classList.contains("hidden")) return undefined;
    const list = line.parentElement;
    const at = line.getBoundingClientRect();
    const base = slip.getBoundingClientRect();
    line.classList.add("is-gone");
    const more = list.children.length - SLIP_LINES;
    list.style.transform = `translateY(${-Math.max(0, Math.min(i, more)) * line.offsetHeight}px)`;
    return at.top + at.height / 2 - base.top - this.map.spots.read.r;
  }

  /** 收起来。gently 是演完了慢慢收，不给就是立刻让位 */
  closeSlip(gently = false) {
    const slip = $("flow-slip");
    slip.classList.add(gently ? "is-leaving" : "hidden");
  }

  markReel(story) {
    const { stories } = this.data;
    const reel = $("flow-reel");
    [...reel.children].forEach((el, i) => {
      el.classList.toggle("is-on", stories[i] === story);
      if (stories[i] === story) reel.scrollTo({ left: el.offsetLeft - reel.offsetLeft - 40, behavior: "smooth" });
    });
  }

  /* ---------- 人来看、来点 ---------- */

  /** 只看某一类或某个入口，别的暗下去 */
  lookAt(target) {
    this.focus.on = Boolean(target);
    if (target) Object.assign(this.focus, target);
    this.redraw();
  }

  /** 鼠标指着账本里的哪笔 */
  point(e) {
    this.pointer = e;
    const tip = $("flow-tip");
    let found = -1;
    if (e && this.map && this.settled && e.pointerType !== "touch") {
      const box = this.scene.getBoundingClientRect();
      const [x, y] = [e.clientX - box.left, e.clientY - box.top];
      let near = 100;
      for (let i = 0; i < this.data.bills.length; i++) {
        const [hx, hy] = this.dots[i].home;
        const d = (hx - x) ** 2 + (hy - y) ** 2;
        if (d < near) [near, found] = [d, i];
      }
    }
    if (found === this.hover) return;
    this.hover = found;
    this.redraw();
    tip.classList.toggle("hidden", found < 0);
    if (found < 0) return;
    const [s, c, amount, day, name] = this.data.bills[found];
    const shelf = this.shelves[this.place[c]];
    const [x, y] = this.dots[found].home;
    tip.innerHTML = `<strong>${escapeHtml(name || this.data.categories[c].name)} ${yuan(amount)}</strong>
      <span><i style="background:${shelf.glow}"></i>${escapeHtml(this.data.categories[c].name)} · ${NAMES[SOURCES[s]]} · ${dayText(this.data.from, day)}</span>`;
    tip.style.left = `${Math.min(this.map.w - 120, Math.max(120, x))}px`;
    tip.style.top = `${y}px`;
  }

  replay(i) {
    const story = this.data.stories[i];
    if (this.paused) this.pause(false);
    if (this.settled) return this.perform(story, false);
    this.turn = i; // 开场还没完：先记着，一完就从点的这条演起
    this.markReel(story);
  }

  pause(on = !this.paused) {
    this.shift({ paused: on });
    this.showTools();
    if (!on && this.fresh.length) this.restUntil = 0;
  }

  full(on = !this.root.classList.contains("is-full")) {
    if (on === this.root.classList.contains("is-full")) return;
    this.root.classList.toggle("is-full", on);
    if (on) {
      document.documentElement.requestFullscreen?.().catch(() => {}); // iPhone 不支持，那就只铺满网页
      navigator.wakeLock?.request("screen").then((lock) => (this.awake = lock), () => {}); // 当大屏挂着时别熄屏
    } else {
      if (document.fullscreenElement) document.exitFullscreen();
      this.awake?.release().catch(() => {});
      this.awake = null;
    }
    this.showTools();
  }

  showPeriod() {
    this.root.querySelectorAll("[data-do=flow-period]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.id === period));
  }

  showTools() {
    const set = (action, icon, label) => {
      const btn = this.root.querySelector(`[data-do=flow-${action}]`);
      btn.innerHTML = icon;
      btn.title = label;
      btn.setAttribute("aria-label", label);
    };
    set("pause", this.paused ? UI_ICONS.play : UI_ICONS.pause, this.paused ? "继续" : "暂停");
    const full = this.root.classList.contains("is-full");
    set("full", full ? UI_ICONS.shrink : UI_ICONS.expand, full ? "退出全屏" : "铺满整个屏幕");
  }
}

/** 越贵的点越大，差距收一收：几块钱的看得见，几千块的也不至于盖住别人 */
const dotSize = (amount) => Math.min(6.4, Math.max(1.05, 0.6 * amount ** 0.29));

/** 这一站现在开着没有：没接 AI 时，截图、语音和一句话那条路是关着的 */
function isOpen(key) {
  const { ai } = state;
  if (["ai_image", "ai_voice", "ai_text", "inbox", "read", "sift", "check", "sort"].includes(key)) return ai?.recognizer !== "none";
  if (key === "assistant") return Boolean(ai?.assistant?.enabled);
  if (key === "review") return state.review.by === "model" || (state.review.by === "assistant" && state.review.assistants.length > 0);
  return true;
}

/** 每晚复核平时写着什么。该做没做成的要说出来，详细的点开看 */
function reviewIdle({ review, reviewing }) {
  const { by, problem, error } = state.review;
  if (reviewing) return "正在再看一遍…";
  if (problem) return by === "model" && error ? "上次没做成" : "现在没有人在做";
  if (!isOpen("review")) return by === "off" ? "没开" : "没接助理，没开";
  return review ? `${when(review.at)} ${reviewFound() || "都没问题"}` : "归错的再挑一遍";
}

/** 上次复核的结果。数字和「AI 与助理」里写的一样 */
function reviewFound() {
  const { by, last, assistants } = state.review;
  const { fixed, asked } = by === "model" ? last || {} : { fixed: assistants[0]?.changed };
  return [fixed && `改了 ${fixed} 笔`, asked && `问了 ${asked} 笔`].filter(Boolean).join("，").replaceAll(" ", "\u00a0"); // 折行时数字和字不拆开
}

/** 复核时这一笔怎么处理的。from、to、why 见 review.py 的 story() */
function verdict({ from, to, why }) {
  if (why) return why === "duplicate" ? "像是记了两遍，先问" : "拿不准分类，先问";
  if (to === "gone") return "记重了或不该算，去掉";
  if (to === "held") return "先不计入，等你点头";
  if (from === "held") return "该算，计入";
  return from === to ? "内容改好了" : `${categoryName(from)} → ${categoryName(to)}`;
}

const categoryName = (id) => state.categories.find((c) => c.id === id)?.name || "原来那类";

/** 从某天起第几天，写成 2026年8月12日 */
function dayText(from, offset) {
  const d = new Date(`${from}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + offset);
  return `${d.getUTCFullYear()}年${d.getUTCMonth() + 1}月${d.getUTCDate()}日`;
}

function outcome({ kept, yuan: total, dropped, held, outside }, span) {
  return [
    dropped && `拦下 ${dropped} 行`,
    held && `${held} 笔等你点头`,
    kept ? `入账 ${kept} 笔 ${yuan(total)}` : "没有新的账",
    outside && `${outside < kept ? `其中 ${outside} 笔` : ""}不是${span}花的，不算在内`,
  ].filter(Boolean);
}

/** 圈上最多放得下 MAX_ARCS 段，再多的分类合成一个“其它” */
function shelve(categories) {
  const own = categories.map((c) => ({ ...c, ids: [c.id], ...getCategoryVisual(c.name, c.icon) }));
  if (!own.length) return [{ ids: [], name: "还没有账", html: "", glow: "#8E8379", count: 0, yuan: 0 }];
  if (own.length <= MAX_ARCS) return own;
  const rest = own.slice(MAX_ARCS - 1);
  return [
    ...own.slice(0, MAX_ARCS - 1),
    { ids: rest.map((c) => c.id), name: `其它 ${rest.length} 类`, html: "", glow: "#8E8379", count: sum(rest.map((c) => c.count)), yuan: sum(rest.map((c) => c.yuan)) },
  ];
}

const shelfHtml = (s, i) => `
  <button type="button" class="flow-shelf" data-do="flow-shelf" data-id="${i}" data-shelf="${i}" style="--glow:${s.glow}">
    <strong>${escapeHtml(s.name)}</strong><span class="flow-shelf-num"></span>
  </button>`;

const slipLine = (row) => (row ? `<li><span>${escapeHtml(row.name)}</span><b>${yuan(row.yuan)}</b></li>` : "<li></li>");

/** 说的那句话。typing 是听写：一个字一个字地出来，光扫完刚好写完 */
const saidHtml = (said, typing = false) => {
  const words = [...`“${said}”`];
  if (!typing) return escapeHtml(words.join(""));
  return words.map((w, i) => `<span style="animation-delay:${((SCAN * 0.9 * i) / words.length).toFixed(2)}s">${escapeHtml(w)}</span>`).join("");
};

/** 一次记账或复核，几个字说完 */
function brief({ kind, who, images, count: total, rows }) {
  if (kind === "review") return total ? `复核挑出 ${total} 笔` : "复核没挑出错";
  return `${who} ${images ? `${images} 张截图` : total === 1 ? rows[0].name : `${total} 笔`}`;
}

const reelHtml = (stories) =>
  stories
    .map(
      (s, i) => `
      <button type="button" class="flow-chip" data-do="flow-story" data-id="${i}">
        ${ICONS[s.kind]}<span>${escapeHtml(brief(s))}</span>
        <time>${when(s.at)}</time>
      </button>`
    )
    .join("");

/** 画面看不了、或者要抄数字时用的表 */
function figuresHtml({ sources, skipped, total, review }, shelves) {
  const table = (title, rows) => `
    <table><caption>${title}</caption><tbody>
      ${rows.map(([name, ...cells]) => `<tr><th scope="row">${escapeHtml(name)}</th>${cells.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}
    </tbody></table>`;
  const byKind = SKIPS.map((k) => [k, sum(skipped.filter((s) => s[1] === k).map((s) => s[2]))]);
  return `<div class="flow-tables">
    ${table("从哪里进来", [...sources.map((s) => [NAMES[s.key], `${count(s.count)} 笔`, yuan(s.yuan)]), ["一共", `${count(total.count)} 笔`, yuan(total.yuan)]])}
    ${table("归到哪一类", shelves.filter((s) => s.count).map((s) => [s.name, `${count(s.count)} 笔`, yuan(s.yuan)]))}
    ${table("认出来但没有另记", byKind.map(([k, n]) => [BECAUSE[k], `${count(n)} 行`]))}
    ${review ? table(`${when(review.at)} 复核`, review.rows.length ? review.rows.map((r) => [r.name, verdict(r), yuan(r.yuan)]) : [["都没问题"]]) : ""}
  </div>`;
}

/* ================= 点开一站，看它在做什么 ================= */

const ABOUT = {
  manual: {
    points: [
      "在手机网页上点分类、敲金额。不经过 AI，AI 出了问题也照样能记。",
      "分类是自己选的，不用识别也不用归类，直接进账本。",
      "当天已经有同样金额的账，记完会提醒一句，免得和截图记重。",
    ],
    go: ["/", "去记账页"],
  },
  assistant: {
    points: [
      "跟助理说一句或打一行字，它就替你记上，记在谁名下都可以。",
      "服务器没配识图模型，或者模型都连不上时，截图也由它来看。",
      "它用的是专门的密钥，改不了密码，也动不了备份。",
    ],
    go: ["#ai", "管理助理"],
  },
  csv_import: {
    points: [
      "别的记账软件、微信和支付宝导出的 CSV 都能导。",
      "导入前先看预览：能导几笔、分类和成员对到谁。已经记过的默认跳过。",
      "导错了，在操作记录里点一下就整批撤销。",
    ],
    go: ["#import", "去导入"],
  },
  ai_image: {
    points: [
      "订单页、付款凭证、微信和支付宝的账单列表，截下来就能传，一次可以选好几张。",
      "一单里买了几类东西的，按类别拆成几笔，各归各的类。",
      "想补一句说明，在记账页点「一句话」写好，再点旁边的相机选图。",
    ],
    go: ["/", "去记账页"],
  },
  ai_voice: {
    points: [
      "在记账页点「语音」说一段，最长一分钟，可以一口气说好几笔。说错了当场改口，只记最后说的。",
      "每个人可以各选一种：说完直接入账，或者先核对金额和分类再入账。",
      "原录音和听写都留着，在账单详情里能重新听。",
    ],
    go: ["#members", "设置语音记账方式"],
  },
  ai_text: {
    points: [
      "在记账页点「一句话」，写「插排 89，停车 10」这样的话，一次可以写好几笔。",
      "发出去就能关掉页面，认出来的金额、用途和分类会自己记上。",
    ],
    go: ["/", "去记账页"],
  },
  inbox: {
    points: [
      "截图、语音和一句话先放在这里排队，交完就能关掉页面，不用等。",
      "同一张图、同一段录音传了两遍会认出来，不会再识别一次。",
      "连不上 AI 时原图和原录音一直留着，过一会儿自动再试。",
    ],
    go: ["/?tab=list", "去看识别记录"],
  },
  read: {
    points: ["只做一件事：把图上的字、录音里的话读成一行行的账。算不算支出、有没有重复，由后面几站按固定的规则决定。"],
    go: ["#ai", "管理识图模型"],
  },
  sift: {
    points: [
      "收入、还款、理财，还有家里人之间转来转去的钱，都不是花掉的，拦在这里。",
      "长截图前后重叠的行只算一次；退款会找到当初那笔，从那笔里减掉。",
      "拦错了也不丢：在识别记录里点一下就能补记。",
    ],
    go: ["/?tab=list", "去看识别记录"],
  },
  check: {
    points: [
      "和手记、和之前的截图比：日子接近、金额一样的，多半是同一笔，先不计入总额，问你一声。",
      "一大笔转给个人、看不出用途的，也先问。",
      "一笔手记只会顶掉一行截图，真买了两次同样的东西不会少算。",
    ],
    go: ["/?tab=list", "去看待核对的"],
  },
  sort: {
    points: [
      "先看有没有记住这家店：核对时勾过「记住这家店」的，直接照旧归类。",
      "没见过的按 AI 读出来的内容归类；看不出买了什么的先记上、打个问号，过一阵没人改就自动消掉。",
    ],
    go: ["#rules", "去看记住了哪些店"],
  },
  held: {
    points: ["这几笔拿不准该不该算，还没计入总额。点「重复」就合并，点「计入」就进账本。"],
    go: ["/?tab=list", "去核对"],
  },
  review: {
    points: [
      "进了账本还会再看一遍，每晚一次：挑出归错类的，和同一笔钱记了两遍的。",
      "有十足把握的直接改分类，在操作记录里能撤销；拿不准的只问，不动账。",
      "由助理做、由识别模型做，或者关掉，都可以选。",
    ],
    go: ["#ai", "选由谁来复核"],
  },
  core: {
    points: [
      "所有的账最后都汇到这里。总额只算确认计入的，退掉的钱已经减去。",
      "改账、删账都留了记录，随时能恢复到之前的样子。",
    ],
    go: ["#activity", "看操作记录"],
  },
  backup: {
    points: [
      "按设好的时间自动备份账本和新的截图。升级、恢复备份之前也会先留一份。",
      "再给家里的电脑或 NAS 发一个只读密钥，每天来拉一份，服务器坏了也不怕。",
    ],
    go: ["#backup", "管理备份"],
  },
  hints: {
    points: [
      "按每个人平时多久记一次，好几天没记就问一句是不是漏了。",
      "电费、物业这类每月都有的，到了日子还没出现也会提醒。",
      "只在打开流水页时安静地提示，不发通知。",
    ],
    go: ["/?tab=list", "去流水页看看"],
  },
};

/** 弹窗里“现在怎么样”那几行 */
function factsOf(id) {
  const { data, shelves } = view;
  const { ai, models, backup } = state;
  const source = data.sources.find((s) => s.key === id);
  if (source) return [[`${count(source.count)} 笔`, yuan(source.yuan)]];
  const skipped = (kind) => sum(data.skipped.filter((s) => s[1] === kind).map((s) => s[2]));
  const slot = (name) => models?.slots?.[name]?.model || "没配";
  return {
    inbox: [["看完的", `${data.seen.jobs} 份，里面有 ${data.seen.images} 张图、${data.seen.voices} 段语音`], ["排队的", `${data.waiting + data.working} 份`], ["没连上、等着再试的", `${data.retrying} 份`], ["一直没成的", `${data.failed} 份`]],
    read: [["主模型", slot("main")], ["它出错时换", slot("fallback")], ["再不行交给助理", ai?.assistant?.enabled ? ai.assistant.name : "没接"], ["认出来的", `${count(data.seen.rows)} 行`]],
    sift: SKIPS.map((kind) => [BECAUSE[kind], `${skipped(kind)} 行`]),
    check: [["等你点头", `${data.held.count} 笔`], ["打了问号的", `${data.asked} 笔`]],
    sort: [["记得的店", `${data.memory.shops} 家`], ["其中自己教的", `${data.memory.taught} 家`], ["认出过", `${count(data.memory.hits)} 次`]],
    held: state.toReview.filter((e) => e.status === "pending_confirm").slice(0, 6).map((e) => [e.note || e.merchant || e.category_name, yuan(e.amount_yuan)]),
    core: [["看的是", PERIODS[data.period]], ["笔数", count(data.total.count)], ["金额", yuan(data.total.yuan)], ["分类", `${shelves.filter((s) => s.count).length} 个`]],
    backup: [["上一次", backup?.last_at ? when(backup.last_at) : "还没有"], ["留着", `${backup?.count ?? 0} 份`], ...(backup?.error ? [["没备份成", backup.error]] : [])],
    hints: [],
    review: reviewFacts(data.review),
  }[id];
}

function reviewFacts(review) {
  const { by, problem, assistants } = state.review;
  const who = { off: "关掉了", model: "识别模型", assistant: assistants.map((a) => a.name).join("、") || "AI 助理，还没接" }[by];
  return [
    ["由谁来做", who],
    ...(problem ? [["现在", problem]] : []),
    ...(review ? [["上一次", `${when(review.at)}${assistants.length > 1 && by === "assistant" ? ` ${review.who}` : ""}`]] : []),
    ...(review ? [["结果", [review.looked !== null && `看了 ${count(review.looked)} 笔`, reviewFound() || "没有要改的"].filter(Boolean).join("，")]] : []),
    ...(review?.rows || []).slice(0, 6).map((r) => [`${r.name} ${yuan(r.yuan)}`, verdict(r)]),
  ];
}

const sheet = (title, facts, points, go) =>
  openModal(`
    <h3>${escapeHtml(title)}</h3>
    ${facts.length ? `<dl class="flow-facts">${facts.map(([k, v]) => `<div><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`).join("")}</dl>` : ""}
    ${points.length ? `<ul class="sheet-steps">${points.map((p) => `<li>${escapeHtml(p)}</li>`).join("")}</ul>` : ""}
    <div class="btn-row">
      ${go ? `<a class="btn-primary grow" href="${go[0]}">${go[1]}</a>` : ""}
      <button type="button" class="btn-outline${go ? "" : " grow"}" data-do="close">关闭</button>
    </div>`);

function openShelf(i) {
  const s = view.shelves[i];
  if (!s.ids.length) return;
  const { links, bills, per_dot, total } = view.data;
  const whole = PERIODS[view.data.period];
  if (!s.count) return sheet(s.name, [[whole, "还没有账"]], [], ["/?tab=stats", "去看统计"]);
  const mine = (c) => view.place[c] === i;
  const from = SOURCES.map((key, n) => [NAMES[key], sum(links.filter(([src, c]) => src === n && mine(c)).map((l) => l[2]))]);
  const top = per_dot === 1 && bills.filter((b) => mine(b[1])).reduce((a, b) => (b[2] > a[2] ? b : a)); // 只取了一部分账时说不准哪笔最大
  sheet(s.name, [
    [whole, `${count(s.count)} 笔 ${yuan(s.yuan)}`],
    ["占支出", `${Math.round((s.yuan / (total.yuan || 1)) * 100)}%`],
    ...(top ? [["最大的一笔", `${top[4] || s.name} ${yuan(top[2])}`]] : []),
    ...from.filter(([, n]) => n).map(([source, n]) => [source, `${count(n)} 笔`]),
  ], [], ["/?tab=stats", "去看统计"]);
}

/* ================= 给后台页面用的 ================= */

/** 页面上有全景时调用；已经开着就只更新说明（模型、备份那些可能刚改过）。changed 见 Panorama */
export function showFlow(changed) {
  if (view) return view.describe();
  view = new Panorama(changed);
  view.open(!welcomed);
  welcomed = true;
}

export function closeFlow() {
  view?.close();
  view = null;
}

export const FLOW_ACTIONS = {
  async "flow-period"(key) {
    const wanted = (period = key);
    const here = view;
    try {
      await here.load({ opening: true });
    } catch (err) {
      if (period === wanted) {
        period = latest?.period ?? "month"; // 没换成，画面上还是原来那段。等的时候又点了别的，就听后点的
        if (here === view && !here.data) here.open(true); // 刚打开、什么都还没读到就点了：接着读，不能一直黑着
      }
      throw err;
    }
  },
  "flow-replay": () => view.load({ opening: true }),
  "flow-pause": () => view.pause(),
  "flow-full": () => view.full(),
  "flow-story": (id) => view.replay(Number(id)),
  "flow-shelf": (id) => openShelf(Number(id)),
  "flow-about": (id) => {
    if (!view?.data) return;
    const { points, go } = ABOUT[id];
    sheet(id === "core" ? "家庭账本" : view.spots[id].querySelector("strong").textContent, factsOf(id), points, go);
  },
};
