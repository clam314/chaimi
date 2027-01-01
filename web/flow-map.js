// 运转全景的地图：站点摆在哪、线怎么走、每笔账落在账本的什么位置。只算位置，画在 flow-stage.js。
//
// 宽屏从左往右流，窄屏从上往下流。账本是一圈开着口的炉子，所有的线都从口子进去，绕着炉心走到自己那一类。

export const SAMPLES = 128; // 每条线存多少个点

export const SOURCES = ["manual", "assistant", "csv_import", "ai_image", "ai_voice", "ai_text"]; // 顺序和 app/flow.py 里的一样
export const SKIPS = ["overlap", "family", "income", "repayment", "refund"];
export const STEPS = ["inbox", "read", "sift", "check", "sort"]; // 要识别的账依次经过的站点
export const isRead = (source) => source.startsWith("ai_");

const TAU = Math.PI * 2;
const MOUTH = 0.36; // 口子有多大（半边的弧度）
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const mix = (a, b, t) => a + (b - a) * t;
const smooth = (from, to, v) => {
  const t = clamp((v - from) / (to - from), 0, 1);
  return t * t * (3 - 2 * t);
};

/** 一条线。一段段往前接，最后烘成 SAMPLES 个时间间隔相等的点：越靠近站点走得越慢，像是停下来在处理。 */
class Route {
  constructor(x, y, dx, dy, wide = 3, tint = 0) {
    Object.assign(this, { x, y, dx, dy, wide, tint, slow: false });
    this.points = [[0, x, y, wide, tint]];
    this.marks = {};
  }

  #step(x, y, wide, tint, drag = 0) {
    const [time, px, py] = this.points.at(-1);
    this.points.push([time + Math.hypot(x - px, y - py) * (1 + drag), x, y, wide, tint]);
  }

  /** 平滑地走到一个点，到的时候朝着 (dx, dy)。belly 是中间鼓出来多宽，mark 是给这个站点起的名字 */
  to(x, y, dx, dy, { wide = this.wide, tint = this.tint, belly = 0, out = 0.42, into = 0.42, mark = "" } = {}) {
    const far = Math.hypot(x - this.x, y - this.y);
    const p = [
      [this.x, this.y],
      [this.x + this.dx * far * out, this.y + this.dy * far * out],
      [x - dx * far * into, y - dy * far * into],
      [x, y],
    ];
    for (let i = 1; i <= 40; i++) {
      const t = i / 40;
      const u = 1 - t;
      const at = (k) => u ** 3 * p[0][k] + 3 * u * u * t * p[1][k] + 3 * u * t * t * p[2][k] + t ** 3 * p[3][k];
      const near = (on, d) => (on ? 1.9 * Math.exp(-((d / 26) ** 2)) : 0);
      const s = smooth(0, 1, t);
      this.#step(
        at(0), at(1), mix(this.wide, wide, s) + belly * 4 * t * u, mix(this.tint, tint, s),
        near(this.slow, t * far) + near(mark, u * far)
      );
    }
    if (mark) this.marks[mark] = this.points.at(-1)[0];
    Object.assign(this, { x, y, dx, dy, wide, tint, slow: Boolean(mark) });
    return this;
  }

  /** 原地转个方向 */
  turn(dx, dy) {
    return Object.assign(this, { dx, dy });
  }

  /** 绕着圆心走：path(0..1) 给出角度和半径 */
  around(core, path, { wide = this.wide, tint = this.tint } = {}) {
    for (let i = 1; i <= 60; i++) {
      const [angle, r] = path(i / 60);
      this.#step(core.x + Math.cos(angle) * r, core.y + Math.sin(angle) * r, mix(this.wide, wide, i / 60), mix(this.tint, tint, i / 60));
    }
    const [[, ax, ay], [, x, y]] = this.points.slice(-2);
    const d = Math.hypot(x - ax, y - ay) || 1;
    return Object.assign(this, { x, y, dx: (x - ax) / d, dy: (y - ay) / d, wide, tint, slow: false });
  }

  bake(out, row) {
    const total = this.points.at(-1)[0] || 1;
    for (let k = 0, i = 1; k < SAMPLES; k++) {
      const time = (total * k) / (SAMPLES - 1);
      while (i < this.points.length - 1 && this.points[i][0] < time) i++;
      const [a, b] = [this.points[i - 1], this.points[i]];
      const t = clamp((time - a[0]) / (b[0] - a[0] || 1), 0, 1);
      for (let c = 0; c < 4; c++) out[(row * SAMPLES + k) * 4 + c] = mix(a[c + 1], b[c + 1], t);
    }
    for (const name of Object.keys(this.marks)) this.marks[name] /= total;
    return { row, cost: total, marks: this.marks };
  }
}

/* ================= 站点摆在哪 ================= */

/** 宽屏：左边入口，中间一条流水线，右边是账本和分类。k 是放大几倍，投到大屏上远远地也看得清字 */
function wideSpots(w, h) {
  const k = clamp(Math.min(w / 1160, h / 590), 0.92, 1.9);
  const list = 116 * k;
  const r = Math.min(w * 0.143, h * 0.272);
  const core = { x: w - list - w * 0.074 - r, y: h * 0.55, r };
  const gap = Math.min(96 * k, (core.y - 48 * k) / 4); // 最上面那站离画面顶上留够，不然光圈会被切掉
  const left = 142 * k;
  const spots = { core };
  SOURCES.forEach((key, i) => (spots[key] = { x: left, y: core.y + (i - 4) * gap, r: 20 * k })); // 要识别的三个围着收件箱，语音正对着它
  const [from, to] = [left + 80 * k, core.x - r - w * 0.055];
  STEPS.forEach((key, i) => (spots[key] = { x: mix(from, to, i / 4), y: core.y, r: 25 * k }));
  const low = core.y + Math.min(196 * k, (h - core.y) * 0.74);
  SKIPS.forEach((key, i) => (spots[key] = { x: spots.sift.x + (i - 2.3) * 33 * k, y: low }));
  spots.held = { x: mix(spots.check.x, spots.sort.x, 0.72), y: low - 20 * k, r: 24 * k };
  spots.review = { x: core.x, y: (core.y - r - 34) / 2, r: 17 * k }; // 悬在账本正上方，34 是分类的线绕圈时最远到哪
  spots.backup = { x: core.x - r * 0.62, y: h - 30 * k, r: 15 * k };
  spots.hints = { x: core.x + r * 0.42, y: h - 30 * k, r: 15 * k };
  return { spots, k, mouth: Math.PI, listX: w - list };
}

/** 窄屏：上面一排入口，流水线靠右往下走，账本在最下面 */
function tallSpots(w, h) {
  const r = Math.min(w * 0.33, h * 0.185, 170);
  const core = { x: w / 2, y: h - r - 20, r };
  const spots = { core };
  SOURCES.forEach((key, i) => (spots[key] = { x: (w * (i + 0.5)) / SOURCES.length, y: 34, r: 17 }));
  const [from, to] = [146, core.y - r - 62];
  STEPS.forEach((key, i) => (spots[key] = { x: w * 0.74, y: mix(from, to, i / 4), r: 18 }));
  const side = Math.max(w - 34, w * 0.9);
  SKIPS.forEach((key, i) => (spots[key] = { x: side + (i - 2) * 7, y: spots.sift.y + 14 }));
  spots.held = { x: side, y: mix(spots.check.y, spots.sort.y, 0.62), r: 13 };
  spots.review = { x: Math.max(34, core.x - r - 96), y: h - 52, r: 14 };
  return { spots, k: 1, mouth: -Math.PI / 2 };
}

/* ================= 线怎么走 ================= */

/** 每一类在圈上占多少：从口子起顺时针排，太小的也留一点，免得看不见 */
function slices(shares) {
  const room = TAU - 2 * MOUTH;
  const least = Math.min(0.1, room / shares.length / 2);
  const widths = shares.map((s) => (s ? Math.max(least, s * room) : least * 0.3)); // 没有账的只留一道缝，有账进来时好有地方落
  const fit = room / widths.reduce((a, b) => a + b, 0);
  let at = MOUTH;
  return widths.map((width) => {
    const from = at;
    at += width * fit;
    return [from + 0.012, at - 0.012];
  });
}

/**
 * w、h 是画面大小，tall 是窄屏，shares 是各分类占多少（从多到少）。
 * way(入口, 分类下标 / 没记的原因 / "held") 是那条线，way("shelf", 分类下标) 是从账本到右边清单的。
 * 每晚复核：way("out", 分类下标) 从账本里取出来，way("back", 分类下标) 看完放回去，way("review") 是圈外那一段来回。
 */
export function drawMap({ w, h, tall, shares }) {
  const { spots, k, mouth, listX } = tall ? tallSpots(w, h) : wideSpots(w, h);
  const { core } = spots;
  const arcs = slices(shares);
  const forward = tall ? [0, 1] : [1, 0];
  const lane = (c) => (shares.length > 1 ? (c / (shares.length - 1)) * 2 - 1 : 0); // 先分出去的走外侧，线就不会交叉
  const gate = { x: core.x + Math.cos(mouth) * core.r, y: core.y + Math.sin(mouth) * core.r };
  const gateWide = core.r * Math.sin(MOUTH) * 0.62;
  const routes = new Map();

  const start = (r) => (tall ? r + 38 : r); // 窄屏时入口的名字写在图标下面，线从字的下面出发
  // 窄屏：直接记的账贴着左边下去，把中间让给流水线的说明
  const aside = (source) => Math.max(w * (0.045 + SOURCES.indexOf(source) * 0.04), spots[source].x - 150);
  const room = tall ? spots.read.x - spots.read.r - aside("csv_import") - 24 : spots.read.x - spots.inbox.x - 2; // 说明最多写多宽
  const leave = (source) => {
    const { x, y, r } = spots[source];
    return new Route(x + forward[0] * start(r), y + forward[1] * start(r), ...forward, 2);
  };
  const upTo = (source, last) => {
    const route = leave(source);
    for (const step of STEPS.slice(0, STEPS.indexOf(last) + 1)) {
      route.to(spots[step].x, spots[step].y, ...forward, { wide: 4, belly: 6, mark: step });
    }
    return route;
  };

  for (const source of SOURCES) {
    shares.forEach((_, c) => {
      const route = isRead(source) ? upTo(source, "sort") : leave(source);
      if (!isRead(source) && tall) {
        const x = aside(source);
        route.to(x, spots.read.y, 0, 1, { wide: 5, tint: 0.35, belly: 3 }).to(x, spots.sort.y + 12, 0, 1, { tint: 0.8 });
      }
      route.to(gate.x, gate.y, ...forward, {
        wide: gateWide, tint: 1, mark: "mouth",
        // 窄屏时从最后一站出来先往下走一段再拐，不压到它左边的字
        ...(isRead(source) ? { belly: 5, out: tall ? 0.64 : 0.42 } : tall ? { out: 0.5, into: 0.3 } : { belly: 14, out: 0.72, into: 0.3 }),
      });
      const middle = (arcs[c][0] + arcs[c][1]) / 2;
      const [turn, far] = middle <= Math.PI ? [1, middle] : [-1, TAU - middle]; // 哪边近走哪边
      const inner = core.r * mix(0.64, 0.555, far / Math.PI);
      route.around(core, (t) => [
        mouth + turn * far * smooth(0, 1, t),
        mix(mix(core.r, inner, smooth(0, 0.36, t)), core.r * 0.7, smooth(0.7, 1, t)),
      ], { wide: 2 });
      routes.set(`${source}:${c}`, route);
    });
  }
  for (const source of SOURCES.filter(isRead)) {
    for (const skip of SKIPS) {
      const [dx, dy] = tall ? [1, 0] : [0, 1];
      routes.set(`${source}:${skip}`, upTo(source, "sift").turn(dx, dy).to(spots[skip].x, spots[skip].y - 8, 0, 1, { wide: 2, tint: 1 }));
    }
    const [dx, dy] = tall ? [1, 0] : [0.5, 0.85];
    routes.set(`${source}:held`, upTo(source, "check").turn(dx, dy).to(spots.held.x, spots.held.y, 0, 1, { wide: 2, tint: 1 }));
  }
  routes.set("csv_import:held", leave("csv_import").to(spots.held.x, spots.held.y, 0, 1, { tint: 1 }));

  for (const [name, route] of toReview(core, spots.review, shares.map((_, c) => mouth + (arcs[c][0] + arcs[c][1]) / 2))) routes.set(name, route);

  // 分类清单和账本对齐居中；画面矮时整个往上挪，免得最后一类挤出底边
  const step = Math.min(46 * k, (h - 24) / shares.length);
  const top = Math.min(core.y - (step * (shares.length - 1)) / 2, h - 24 * k - step * (shares.length - 1));
  const rowY = (c) => top + c * step;
  if (!tall) {
    shares.forEach((_, c) => routes.set(`shelf:${c}`, toShelf(core, mouth, arcs, c, listX - 10, rowY(c))));
    for (const name of ["backup", "hints"]) {
      const { x, y, r } = spots[name];
      routes.set(name, new Route(mix(core.x, x, 0.4), core.y + core.r * 1.02, 0, 1, 1).to(x, y - r, 0, 1));
    }
  }

  const points = new Float32Array(routes.size * SAMPLES * 4);
  const ways = new Map([...routes].map(([name, route], row) => [name, route.bake(points, row)]));
  return {
    tall, k, spots, core, mouth, arcs, points, lane, listX, rowY, room,
    rows: routes.size,
    way: (from, to) => ways.get(to === undefined ? from : `${from}:${to}`),
    /** 线上某处的坐标，给跟着光点走的文字用 */
    at({ row }, t, side = 0) {
      const f = clamp(t, 0, 1) * (SAMPLES - 1);
      const i = Math.min(Math.floor(f), SAMPLES - 2);
      const o = (row * SAMPLES + i) * 4;
      const [x0, y0, wide, , x1, y1] = points.subarray(o, o + 6);
      const d = Math.hypot(x1 - x0, y1 - y0) || 1;
      return [mix(x0, x1, f - i) - ((y1 - y0) / d) * side * wide, mix(y0, y1, f - i) + ((x1 - x0) / d) * side * wide];
    },
  };
}

/** 从圈外沿到右边清单的线：左半圈的先贴着外面绕到顶上或底下，再往右走 */
function toShelf(core, mouth, arcs, c, x, y) {
  const middle = (arcs[c][0] + arcs[c][1]) / 2;
  const angle = mouth + middle;
  const point = (a, r) => [core.x + Math.cos(a) * r, core.y + Math.sin(a) * r];
  const route = new Route(...point(angle, core.r + 3), Math.cos(angle), Math.sin(angle), 1, 1);
  const upper = middle <= Math.PI;
  const left = Math.cos(angle) < 0.1; // 在左半边
  if (left) {
    const before = arcs.filter(([a, b]) => (upper ? (a + b) / 2 < middle : (a + b) / 2 > middle)).length; // 越靠近口子的越在外圈
    const orbit = core.r + 34 - before * 6.5;
    const top = mouth + (upper ? Math.PI / 2 : (3 * Math.PI) / 2) + (upper ? 0.15 : -0.15);
    route.around(core, (t) => [mix(angle, top, t), mix(core.r + 3, orbit, smooth(0, 0.4, t))]);
  } else {
    route.turn(Math.cos(angle) + 0.7, Math.sin(angle));
    const d = Math.hypot(route.dx, route.dy);
    route.turn(route.dx / d, route.dy / d);
  }
  return route.to(x, y, 1, 0, { out: 0.45, into: 0.45 });
}

/** 每晚复核的来回：账沿着圈里绕到离它最近的边上，出去绕它一圈，再从旁边进来，回到该在的那一类。angles 是各分类在圈上的方向 */
function toReview(core, { x, y }, angles) {
  const door = Math.atan2(y - core.y, x - core.x);
  const [exit, entry] = [door - 0.2, door + 0.2];
  const [ox, oy] = [Math.cos(door), Math.sin(door)]; // 从账本往外
  const rim = (a) => [core.x + Math.cos(a) * core.r * 1.04, core.y + Math.sin(a) * core.r * 1.04, Math.cos(a), Math.sin(a)];
  const nearest = (a) => door + Math.atan2(Math.sin(a - door), Math.cos(a - door)); // 哪边近走哪边
  const home = (a, r) => [core.x + Math.cos(a) * core.r * r, core.y + Math.sin(a) * core.r * r];
  const inside = (t) => mix(0.82, 0.63, smooth(0, 0.3, t)); // 从光点铺开的地方走到里面那圈空道上
  const leave = (route) => route.to(x, y, -oy, ox, { mark: "review", out: 0.5, into: 0.5 });
  const enter = (route) => {
    const [ex, ey, dx, dy] = rim(entry);
    route.slow = true;
    return route.to(ex, ey, -dx, -dy, { out: 0.5, into: 0.5 });
  };
  const routes = new Map([["review", enter(leave(new Route(...rim(exit), 3)))]]);
  angles.map(nearest).forEach((angle, c) => {
    const out = new Route(...home(angle, 0.82), -Math.cos(angle), -Math.sin(angle), 2, 1);
    routes.set(`out:${c}`, leave(out.around(core, (t) => [mix(angle, exit, smooth(0, 0.85, t)), core.r * mix(inside(t), 1.04, smooth(0.72, 1, t))])));
    const back = enter(new Route(x, y, -oy, ox, 2, 1));
    routes.set(`back:${c}`, back.around(core, (t) => [mix(entry, angle, smooth(0.15, 1, t)), core.r * mix(inside(1 - t), 1.04, smooth(0.28, 0, t))]));
  });
  return routes;
}

/* ================= 每笔账落在哪 ================= */

/** 同一个种子每次都给出同样的一串数，刷新之后每笔账还在原来的位置 */
export function dice(seed) {
  let a = seed | 0;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** 账本里的位置：落在自己那一类的弧段里，挑几个备选取离别人最远的，就铺得匀 */
export function homes(map, shelfOf) {
  const { core, arcs, mouth } = map;
  const placed = arcs.map(() => []);
  const roll = dice(7);
  return shelfOf.map((c) => {
    const [from, to] = arcs[c];
    let best = null;
    let room = -1;
    for (let i = 0; i < 9; i++) {
      const r = core.r * Math.sqrt(mix(0.7 ** 2, 0.945 ** 2, roll()));
      const edge = Math.min(4 / r, (to - from) / 3);
      const a = mouth + mix(from + edge, to - edge, roll());
      const p = [core.x + Math.cos(a) * r, core.y + Math.sin(a) * r];
      const near = placed[c].reduce((d, q) => Math.min(d, (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2), Infinity);
      if (near > room) [best, room] = [p, near];
    }
    placed[c].push(best);
    return best;
  });
}

/** 被拦下的在格子里从下往上堆；等点头的围成一团 */
export function pileHome(map, kind, i) {
  const { x, y } = map.spots[kind];
  if (kind === "held") {
    const [r, a] = [(map.tall ? 3.2 : 5 * map.k) * Math.sqrt(i + 0.4), i * 2.4];
    return [x + Math.cos(a) * r, y + Math.sin(a) * r];
  }
  const across = map.tall ? 1 : 5;
  const gap = map.tall ? 3.4 : 4.8 * map.k;
  return [x + ((i % across) - (across - 1) / 2) * gap, y - Math.floor(i / across) * gap];
}
