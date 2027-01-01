// 运转全景的画布：线、光点、站点的光圈和中间的账本。只管画成什么样，流的是什么、什么时候流在 flow.js。
//
// 每条线事先算成 SAMPLES 个点存进一张贴图，光点在显卡里按时间查表定位，所以几百个同时飞也不占脚本时间。
// 所有位置都是页面像素，原点在左上角；颜色一律相加，叠得越多越亮。

import { SAMPLES } from "./flow-map.js";

const COMETS = 512; // 最多同时有多少个路过的光点，满了就顶掉最早的
const TAIL = 12; // 拖尾分几节
const STRAND_STEPS = 110;
export const MAX_ARCS = 12;
/** 分类以外的几种颜色，排在分类后面 */
export const INK = { plain: MAX_ARCS, held: MAX_ARCS + 1, dropped: MAX_ARCS + 2, ember: MAX_ARCS + 3, moon: MAX_ARCS + 4 };
const COLORS = MAX_ARCS + 5;
const WAVES = 4;

const SHARED = `#version 300 es
precision highp float;
precision highp int;
uniform vec2 uSize;
uniform float uTime;
uniform vec3 uColors[${COLORS}];
uniform vec3 uFocus; // 只看哪一类、哪个入口（-1 是不限），以及别的要暗下去多少
const float TAU = 6.2831853;
`;

const VERTEX = `${SHARED}
uniform highp sampler2D uPaths; // 一行是一条线，每个点是：x、y、这里散开多宽、上了几分颜色

vec4 spot(float path, float t) {
  float at = clamp(t, 0., 1.) * ${SAMPLES - 1}.;
  float i = min(floor(at), ${SAMPLES - 2}.);
  ivec2 p = ivec2(int(i), int(path));
  return mix(texelFetch(uPaths, p, 0), texelFetch(uPaths, p + ivec2(1, 0), 0), at - i);
}
vec2 side(float path, float t) { // 垂直于前进方向
  vec2 d = spot(path, t + .006).xy - spot(path, t - .006).xy;
  return vec2(-d.y, d.x) / max(length(d), 1e-4);
}
vec4 place(vec2 p) { return vec4(p / uSize * vec2(2., -2.) + vec2(-1., 1.), 0., 1.); }
float seen(float color, float source) {
  bool match = (uFocus.x < 0. || uFocus.x == color) && (uFocus.y < 0. || uFocus.y == source);
  return match ? 1. + .5 * uFocus.z : 1. - .9 * uFocus.z;
}
`;

const PIXEL = `${SHARED}
out vec4 outColor;
`;

/* 底：暖黑色，账本周围有一圈炉火的光，细点阵里有光从左往右漾过去 */
const BACKDROP = [
  `${SHARED}
void main() { gl_Position = vec4(vec2(gl_VertexID & 1, gl_VertexID >> 1) * 4. - 1., 0., 1.); }`,
  `${PIXEL}
uniform float uScale;
uniform vec4 uCore; // 账本的圆心、半径，和这会儿炉火多旺
void main() {
  vec2 p = vec2(gl_FragCoord.x, uSize.y * uScale - gl_FragCoord.y) / uScale;
  float d = length(p - uCore.xy) / uCore.z;
  vec3 c = vec3(.047, .040, .034) + vec3(.62, .27, .09) * (.17 + .10 * uCore.w) * exp(-d * d * .34);
  vec2 cell = abs(fract(p / 26.) - .5) * 26.;
  float wave = pow(.5 + .5 * sin(p.x * .011 + p.y * .004 - uTime * .9), 6.);
  c += vec3(1., .86, .7) * smoothstep(1.15, .35, length(cell - 13.)) * (.045 + .10 * wave) * smoothstep(1.05, 1.8, d);
  vec2 edge = min(p, uSize - p) / 90.;
  c *= .72 + .28 * smoothstep(0., 1., min(edge.x, edge.y));
  float grain = fract(sin(dot(gl_FragCoord.xy, vec2(12.9898, 78.233))) * 43758.5453);
  outColor = vec4(c + (grain - .5) / 160., 1.);
}`,
];

/* 线：细的发光丝，亮处顺着流向慢慢移动 */
const STRANDS = [
  `${VERTEX}
layout(location = 0) in vec4 aLine; // 哪条线、偏向哪边、颜色、多亮
layout(location = 1) in vec3 aMore; // 半宽、相位、入口
uniform float uGrown; // 开场时线从入口往账本长到哪了
out vec3 vColor;
out float vAcross;
void main() {
  float t = float(gl_VertexID / 2) / ${STRAND_STEPS}.;
  vAcross = float(gl_VertexID % 2) * 2. - 1.;
  vec4 p = spot(aLine.x, t);
  gl_Position = place(p.xy + side(aLine.x, t) * (aLine.y * p.z + vAcross * aMore.x));
  float flow = .58 + .42 * sin(t * 26. - uTime * 2.2 + aMore.y);
  vColor = mix(uColors[${INK.plain}], uColors[int(aLine.z)], p.w) * aLine.w * flow
    * smoothstep(uGrown, uGrown - .12, t) * seen(aLine.z, aMore.z);
}`,
  `${PIXEL}
in vec3 vColor;
in float vAcross;
void main() {
  float a = 1. - abs(vAcross);
  outColor = vec4(vColor * a * a, 0.);
}`,
];

const DOT_INPUT = `
layout(location = 0) in vec4 aTrip; // 哪条线、几点出发、走多久、偏向哪边
layout(location = 1) in vec4 aLook; // 从线上哪里到哪里、多大、颜色
layout(location = 2) in vec4 aHome; // 到了之后落在哪（x 小于 0 是路过，不留下）、上次被点亮的时间、入口 + 多亮

float light() { return fract(aHome.w); }
float source() { return floor(aHome.w); }
/** 某一刻在哪。z 是上了几分颜色，w 是到了之后又过了多久（负的是还在路上） */
vec4 whereAt(float time) {
  float gone = (time - aTrip.y) / aTrip.z;
  float t = mix(aLook.x, aLook.y, clamp(gone, 0., 1.));
  vec4 p = spot(aTrip.x, t);
  vec2 at = p.xy + side(aTrip.x, t) * aTrip.w * p.z;
  float since = time - aTrip.y - aTrip.z;
  if (aHome.x >= 0.) {
    vec2 drift = 1.1 * vec2(sin(time * .7 + aTrip.w * 40.), cos(time * .9 + aHome.x));
    at = mix(at, aHome.xy + drift, smoothstep(-.12, .75, since));
  }
  return vec4(at, p.w, since);
}
`;

/* 光点的拖尾：沿着刚走过的位置拉出来，停下时自己收回去 */
const TAILS = [
  `${VERTEX}${DOT_INPUT}
out vec3 vColor;
out float vAcross;
void main() {
  float k = float(gl_VertexID / 2) / ${TAIL}.;
  vAcross = float(gl_VertexID % 2) * 2. - 1.;
  float then = max(uTime - k * .42, aTrip.y);
  vec4 now = whereAt(then);
  if (uTime < aTrip.y || now.w > .9) { gl_Position = vec4(2., 2., 0., 1.); return; }
  vec2 d = whereAt(then + .02).xy - whereAt(then - .02).xy;
  vec2 n = vec2(-d.y, d.x) / max(length(d), 1e-3);
  gl_Position = place(now.xy + n * vAcross * aLook.z * (1. - k) * 1.15);
  float fade = aHome.x < 0. ? smoothstep(.45, 0., now.w) : smoothstep(.9, .3, now.w);
  vColor = mix(uColors[${INK.plain}], uColors[int(aLook.w)], now.z) * light() * pow(1. - k, 1.7) * fade
    * min(1., length(d) * .8) * seen(aLook.w, source()) * .75;
}`,
  STRANDS[1],
];

/* 光点本身：白热的芯，外面一圈自己颜色的光 */
const HEADS = [
  `${VERTEX}${DOT_INPUT}
uniform float uHover; // 鼠标指着第几个
out vec3 vColor;
out vec2 vAt;
out float vCore;
out float vHot;
void main() {
  vAt = vec2(gl_VertexID & 1, gl_VertexID >> 1) * 2. - 1.;
  vec4 p = whereAt(uTime);
  if (uTime < aTrip.y || (aHome.x < 0. && p.w > 0.)) { gl_Position = vec4(2., 2., 0., 1.); return; }
  float home = aHome.x < 0. ? 0. : smoothstep(0., 1.4, p.w); // 落定了就安静下来，只微微闪
  float flash = aHome.x < 0. ? 0. : exp(-max(uTime - aHome.z, 0.) * 2.6) * step(aHome.z, uTime);
  float me = uHover == float(gl_InstanceID) ? 1. : 0.;
  vHot = mix(1., .16 + .84 * max(flash, me), home);
  float size = aLook.z * (1. + .7 * flash + .6 * me);
  float glow = mix(6.5, 2.9 + 3. * max(flash, me), home);
  vCore = 1. / glow;
  float twinkle = mix(1., .78 + .22 * sin(uTime * 1.3 + aHome.x * 3.1 + aHome.y), home);
  vColor = mix(uColors[${INK.plain}], uColors[int(aLook.w)], max(p.z, home)) * light() * twinkle * seen(aLook.w, source());
  gl_Position = place(p.xy + vAt * size * glow);
}`,
  `${PIXEL}
in vec3 vColor;
in vec2 vAt;
in float vCore;
in float vHot;
void main() {
  float r = length(vAt);
  if (r > 1.) discard;
  float core = smoothstep(vCore * 1.12, vCore * .72, r);
  float glow = pow(1. - r, 3.) * .62;
  outColor = vec4(vColor * glow + mix(vColor, vec3(1., .97, .92) * max(max(vColor.r, vColor.g), vColor.b), vHot * .72) * core, 0.);
}`,
];

/* 站点：一圈光，忙的时候外圈转起来，有东西经过就漾开一道 */
const GATES = [
  `${VERTEX}
layout(location = 0) in vec4 aGate; // 圆心、半径、颜色
layout(location = 1) in vec4 aBusy; // 多忙、上次有东西经过的时间、1 是正在扫描 -1 是中间透明、有多亮
out vec2 vAt;
flat out vec4 vGate;
flat out vec4 vBusy;
void main() {
  vec2 corner = vec2(gl_VertexID & 1, gl_VertexID >> 1) * 2. - 1.;
  vAt = corner * (aGate.z + 46.);
  vGate = aGate;
  vBusy = aBusy;
  gl_Position = place(aGate.xy + vAt);
}`,
  `${PIXEL}
in vec2 vAt;
flat in vec4 vGate;
flat in vec4 vBusy;
void main() {
  float r = length(vAt), R = vGate.z, turn = atan(vAt.y, vAt.x) / TAU + .5;
  vec3 color = uColors[int(vGate.w)];
  float disc = smoothstep(R + .5, R - 1., r) * step(0., vBusy.z);
  float busy = vBusy.x;
  float light = smoothstep(1.5, .3, abs(r - R)) * (.42 + .58 * busy);
  float teeth = smoothstep(.42, .5, abs(fract(turn * 14. - uTime * .16) - .5) * 2.);
  light += teeth * smoothstep(1.4, .4, abs(r - R - 5.5)) * (.16 + .74 * busy);
  light += exp(-max(r - R, 0.) / 9.) * (1. - disc) * .34 * busy;
  light += pow(fract(turn - uTime * .8), 5.) * disc * vBusy.z * .5; // 识别时像雷达一样扫
  float age = uTime - vBusy.y;
  if (age > 0. && age < 1.1) light += smoothstep(2.4, .4, abs(r - R - age * 38.)) * (1. - age / 1.1) * .7;
  light *= vBusy.w;
  outColor = vec4(color * light + vec3(.075, .062, .052) * disc, disc * .9);
}`,
];

/* 账本：左边开着口的一圈，每段弧是一类；中间是炉火 */
const LEDGER = [
  `${VERTEX}
uniform vec4 uCore;
out vec2 vAt;
void main() {
  vAt = (vec2(gl_VertexID & 1, gl_VertexID >> 1) * 2. - 1.) * uCore.z * 1.75;
  gl_Position = place(uCore.xy + vAt);
}`,
  `${PIXEL}
uniform vec4 uCore;
uniform float uMouth; // 口子朝哪边
uniform vec4 uArcs[${MAX_ARCS}]; // 从口子起顺时针：起点、终点、颜色、刚进了账有多亮（-1 是还没有账）
uniform int uArcCount;
uniform vec2 uWaves[${WAVES}]; // 漾开的光圈：什么时候、什么颜色
uniform float uGrown;
in vec2 vAt;
void main() {
  float r = length(vAt), R = uCore.z, q = r / R;
  float turn = mod(atan(vAt.y, vAt.x) - uMouth, TAU);
  float shown = smoothstep(0., 1., uGrown);
  vec3 ember = uColors[${INK.ember}];
  vec3 c = ember * (.15 + .22 * uCore.w) * exp(-q * q * 5.) * shown;
  c += ember * smoothstep(1.3, .2, abs(r - R * .53)) * (.12 + .3 * uCore.w) * shown;
  for (int i = 0; i < uArcCount; i++) {
    vec4 arc = uArcs[i];
    float edge = min(turn - arc.x, arc.y - turn) * r; // 离这一段的两头还有多少像素
    float inside = smoothstep(-.4, 1.1, edge);
    float near = smoothstep(-16., 16., edge); // 光晕不能一刀切齐，和旁边的融在一起
    if (near <= 0.) continue;
    float hot = max(arc.w, 0.);
    float dim = uFocus.x < 0. || uFocus.x == arc.z ? 1. + .4 * uFocus.z : 1. - .85 * uFocus.z;
    if (arc.w < 0.) dim *= .16;
    float rim = smoothstep(2.6, 1.1, abs(r - R)) * (.8 + .9 * hot);
    float halo = exp(-abs(r - R) / (7. + 16. * hot)) * (.16 + .5 * hot);
    float bed = smoothstep(.57, .68, q) * smoothstep(1.01, .97, q) * (.045 + .16 * hot);
    c += uColors[int(arc.z)] * ((rim + bed) * inside + halo * near) * dim * shown;
  }
  float tick = smoothstep(.36, .5, abs(fract(turn / TAU * 90. + uTime * .01) - .5)) * smoothstep(1.4, .5, abs(q - 1.145) * R / 3.2);
  c += uColors[${INK.plain}] * tick * .13 * shown; // 外面一圈刻度，慢慢转
  for (int i = 0; i < ${WAVES}; i++) {
    float age = uTime - uWaves[i].x;
    if (age < 0. || age > 1.6) continue;
    float at = R * (1.02 + .55 * (1. - pow(1. - age / 1.6, 2.)));
    c += uColors[int(uWaves[i].y)] * smoothstep(5., .5, abs(r - at)) * pow(1. - age / 1.6, 2.) * .5;
  }
  outColor = vec4(c * smoothstep(1.75, 1.6, q), 0.);
}`,
];

function compile(gl, [vertex, pixel]) {
  const program = gl.createProgram();
  for (const [type, code] of [
    [gl.VERTEX_SHADER, vertex],
    [gl.FRAGMENT_SHADER, pixel],
  ]) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, code);
    gl.compileShader(shader);
    gl.attachShader(program, shader);
  }
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    const logs = gl.getAttachedShaders(program).map((s) => gl.getShaderInfoLog(s));
    throw new Error(["着色器没编译成", gl.getProgramInfoLog(program), ...logs].join("\n"));
  }
  const at = {};
  for (let i = 0; i < gl.getProgramParameter(program, gl.ACTIVE_UNIFORMS); i++) {
    const { name } = gl.getActiveUniform(program, i);
    at[name.replace("[0]", "")] = gl.getUniformLocation(program, name);
  }
  return { program, at };
}

/** 一批同样的东西，每个占 sizes 之和那么多个数。改了哪几个就只传哪几个 */
class Batch {
  constructor(gl, sizes, room) {
    this.gl = gl;
    this.stride = sizes.reduce((a, b) => a + b);
    this.data = new Float32Array(this.stride * room);
    this.count = 0;
    this.vao = gl.createVertexArray();
    this.buffer = gl.createBuffer();
    gl.bindVertexArray(this.vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.buffer);
    gl.bufferData(gl.ARRAY_BUFFER, this.data.byteLength, gl.DYNAMIC_DRAW);
    let offset = 0;
    sizes.forEach((size, i) => {
      gl.enableVertexAttribArray(i);
      gl.vertexAttribPointer(i, size, gl.FLOAT, false, this.stride * 4, offset * 4);
      gl.vertexAttribDivisor(i, 1);
      offset += size;
    });
    this.dirty = [Infinity, 0];
  }

  set(i, values, offset = 0) {
    const from = i * this.stride + offset;
    this.data.set(values, from);
    this.dirty = [Math.min(this.dirty[0], from), Math.max(this.dirty[1], from + values.length)];
  }

  draw(vertices) {
    const { gl, data } = this;
    const [from, to] = this.dirty;
    if (!this.count) return;
    gl.bindVertexArray(this.vao);
    if (from < to) {
      gl.bindBuffer(gl.ARRAY_BUFFER, this.buffer);
      gl.bufferSubData(gl.ARRAY_BUFFER, from * 4, data.subarray(from, to));
      this.dirty = [Infinity, 0];
    }
    gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, vertices, this.count);
  }
}

const trip = ({ path, birth, lasts, lane = 0, from = 0, to = 1, size = 2, color, home, flash = -99, source = 0, light = 0.95 }) => [
  path, birth, lasts, lane,
  from, to, size, color,
  home ? home[0] : -1, home ? home[1] : -1, flash, source + Math.min(0.99, light),
];

/** 建不起来（浏览器不支持、显卡不让用）时返回 null */
export function createStage(canvas) {
  const gl = canvas.getContext("webgl2", { alpha: false, antialias: false, powerPreference: "high-performance" });
  if (!gl) return null;

  const programs = Object.entries({ BACKDROP, LEDGER, STRANDS, TAILS, HEADS, GATES }).map(([name, code]) => [name, compile(gl, code)]);
  const use = Object.fromEntries(programs);
  const empty = gl.createVertexArray();
  const paths = gl.createTexture();
  const strands = new Batch(gl, [4, 3], 700);
  const dots = new Batch(gl, [4, 4, 4], 1400);
  const comets = new Batch(gl, [4, 4, 4], COMETS);
  const gates = new Batch(gl, [4, 4], 24);
  const colors = new Float32Array(COLORS * 3);
  const waves = new Float32Array(WAVES * 2).fill(-99);
  let size = [1, 1];
  let scale = 1;
  let next = 0; // 下一个路过的光点放在哪一格
  let wave = 0;

  const clear = () => {
    for (let i = 0; i < COMETS; i++) comets.set(i, trip({ path: 0, birth: 1e9, lasts: 1, color: 0 }));
    waves.fill(-99);
  };
  comets.count = COMETS;
  clear();
  gl.enable(gl.BLEND);
  gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA); // 透明度给 0 就是相加，给 1 就是盖住

  return {
    strands,
    dots,
    gates,

    resize(width, height, ratio) {
      size = [width, height];
      scale = ratio;
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
      gl.viewport(0, 0, canvas.width, canvas.height);
    },

    setPaths(points, rows) {
      gl.bindTexture(gl.TEXTURE_2D, paths);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA32F, SAMPLES, rows, 0, gl.RGBA, gl.FLOAT, points);
      for (const side of [gl.TEXTURE_MIN_FILTER, gl.TEXTURE_MAG_FILTER]) gl.texParameteri(gl.TEXTURE_2D, side, gl.NEAREST);
      for (const side of [gl.TEXTURE_WRAP_S, gl.TEXTURE_WRAP_T]) gl.texParameteri(gl.TEXTURE_2D, side, gl.CLAMP_TO_EDGE);
    },

    setColor(i, hex) {
      const n = parseInt(hex.slice(1), 16);
      colors.set([n >> 16, (n >> 8) & 255, n & 255].map((v) => v / 255), i * 3);
    },

    setStrands(list) {
      strands.count = Math.min(list.length, 700);
      list.slice(0, 700).forEach((s, i) => strands.set(i, [s.path, s.lane, s.color, s.light, s.half, s.phase, s.source]));
    },

    /** 会留在画面上的光点 */
    setDots(list) {
      dots.count = Math.min(list.length, 1400);
      list.slice(0, 1400).forEach((d, i) => dots.set(i, trip(d)));
    },

    /** 放一个路过的光点 */
    launch(comet) {
      comets.set(next, trip(comet));
      next = (next + 1) % COMETS;
    },

    /** 路过的光点和荡开的圈都收掉 */
    clear,

    flash: (i, time) => dots.set(i, [time], 10),

    ripple(time, color) {
      waves.set([time, color], wave * 2);
      wave = (wave + 1) % WAVES;
    },

    /** 画面开着好几天时，时间太大会不准，隔一阵把所有时间往回拨 */
    rewind(seconds) {
      for (const batch of [dots, comets]) {
        for (let i = 0; i < batch.count; i++) {
          batch.data[i * 12 + 1] -= seconds;
          batch.data[i * 12 + 10] -= seconds;
        }
        batch.dirty = [0, batch.count * 12];
      }
      for (let i = 0; i < WAVES; i++) waves[i * 2] -= seconds;
    },

    draw({ time, core, mouth, arcs, warm, focus, grown, hover }) {
      gl.bindTexture(gl.TEXTURE_2D, paths);
      const begin = ({ program, at }) => {
        gl.useProgram(program);
        gl.uniform2fv(at.uSize, size);
        gl.uniform1f(at.uTime, time);
        gl.uniform3fv(at.uColors, colors);
        gl.uniform3fv(at.uFocus, focus);
        gl.uniform1f(at.uGrown, grown);
        gl.uniform4f(at.uCore, core.x, core.y, core.r, warm);
        return at;
      };
      const quad = () => {
        gl.bindVertexArray(empty);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      };
      let at = begin(use.BACKDROP);
      gl.uniform1f(at.uScale, scale);
      quad();
      at = begin(use.LEDGER);
      gl.uniform1f(at.uMouth, mouth);
      gl.uniform4fv(at.uArcs, arcs);
      gl.uniform1i(at.uArcCount, arcs.length / 4);
      gl.uniform2fv(at.uWaves, waves);
      quad();
      begin(use.STRANDS);
      strands.draw((STRAND_STEPS + 1) * 2);
      begin(use.TAILS);
      dots.draw((TAIL + 1) * 2);
      comets.draw((TAIL + 1) * 2);
      at = begin(use.HEADS);
      gl.uniform1f(at.uHover, hover);
      dots.draw(4);
      gl.uniform1f(at.uHover, -1);
      comets.draw(4);
      begin(use.GATES);
      gates.draw(4);
    },

    close: () => gl.getExtension("WEBGL_lose_context")?.loseContext(),
  };
}

/** 没有 WebGL 时画一张不动的：线、每笔账、分类的圈 */
export function drawStill(canvas, { map, dots, strands, colors, filled, ratio }) {
  const { w, h, core, mouth, arcs } = map;
  Object.assign(canvas, { width: w * ratio, height: h * ratio });
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const color = (i) => colors[i] || { [INK.held]: "#FAB219", [INK.dropped]: "#8E8379", [INK.moon]: "#BCD0FF" }[i] || "#FFE6C8";
  ctx.scale(ratio, ratio);
  ctx.globalCompositeOperation = "lighter";
  for (const s of strands) {
    ctx.beginPath();
    for (let k = 0; k <= 90; k++) ctx.lineTo(...map.at({ row: s.path }, k / 90, s.lane));
    ctx.globalAlpha = s.light * 0.8;
    ctx.strokeStyle = color(s.color);
    ctx.stroke();
  }
  for (const d of dots) {
    ctx.beginPath();
    ctx.arc(...d.home, d.size, 0, 7);
    ctx.globalAlpha = 0.8;
    ctx.fillStyle = color(d.color);
    ctx.fill();
  }
  ctx.lineWidth = 3;
  arcs.forEach(([from, to], i) => {
    ctx.beginPath();
    ctx.arc(core.x, core.y, core.r, mouth + from, mouth + to);
    ctx.globalAlpha = filled[i] ? 1 : 0.2;
    ctx.strokeStyle = color(i);
    ctx.stroke();
  });
}
