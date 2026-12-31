/**
 * 柴米 (Chaimi) 定制线性矢量图标库与分类色彩视觉系统
 * 统一 20x20 视口、1.8px 圆角描边，零外部字体/CDN 依赖。
 */
import { escapeHtml } from "./core.js";

export const UI_ICONS = {
  tabRecord: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/><rect x="3.5" y="3.5" width="17" height="17" rx="5" stroke-opacity="0.28"/></svg>`,
  tabList: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M8 7h11M8 12h11M8 17h7"/><circle cx="4.5" cy="7" r="1" fill="currentColor"/><circle cx="4.5" cy="12" r="1" fill="currentColor"/><circle cx="4.5" cy="17" r="1" fill="currentColor"/></svg>`,
  tabStats: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M5 19V11M12 19V5M19 19v-8"/></svg>`,
  tabSettings: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h10M18 7h2M4 17h4M12 17h8"/><circle cx="16" cy="7" r="2.3"/><circle cx="10" cy="17" r="2.3"/></svg>`,
  camera: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 4h-5L7.5 6.5H4.8A2.3 2.3 0 0 0 2.5 8.8v8.9A2.3 2.3 0 0 0 4.8 20h14.4a2.3 2.3 0 0 0 2.3-2.3V8.8a2.3 2.3 0 0 0-2.3-2.3h-2.7L14.5 4Z"/><circle cx="12" cy="13" r="3.4"/></svg>`,
  mic: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3.5" width="6" height="11" rx="3"/><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v2.8M8.8 20.8h6.4"/></svg>`,
  sparkleSend: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h13M13 6l6 6-6 6"/></svg>`,
  sparkle: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3Z"/><path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8L19 16Z"/></svg>`,
  calendar: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="5" width="17" height="15.5" rx="3.2"/><path d="M8 3.2v3.3M16 3.2v3.3M3.5 9.8h17"/></svg>`,
  backspace: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6H9.2a2 2 0 0 0-1.5.7L3.3 12l4.4 5.3a2 2 0 0 0 1.5.7H20a1.8 1.8 0 0 0 1.8-1.8V7.8A1.8 1.8 0 0 0 20 6Z"/><path d="m15.5 9.8-4.4 4.4M11.1 9.8l4.4 4.4"/></svg>`,
  search: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="6.8"/><path d="m20 20-3.9-3.9"/></svg>`,
  chevronDown: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>`,
  chevronRight: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 6 6 6-6 6"/></svg>`,
  alert: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 8v4.5"/><circle cx="12" cy="16" r="0.8" fill="currentColor"/></svg>`,
  clock: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8.8"/><path d="M12 7.5v4.8l3.2 1.8"/></svg>`,
  download: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0-4-4m4 4 4-4M4.5 18.5h15"/></svg>`,
  trash: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 7h15M9.5 3.8h5M6.8 7l.9 12a2 2 0 0 0 2 1.8h4.6a2 2 0 0 0 2-1.8l.9-12"/></svg>`,
  image: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="4.5" width="17" height="15" rx="3"/><circle cx="9" cy="9.5" r="1.4"/><path d="m20.5 15.5-4.7-4.5L7 19.5"/></svg>`,
  multiSelect: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="4.5" width="17" height="15" rx="4"/><path d="m8.5 12 2.4 2.4 4.8-4.8"/></svg>`,
  inboxRecords: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M4 13.5V6.8A2.3 2.3 0 0 1 6.3 4.5h11.4A2.3 2.3 0 0 1 20 6.8v10.4a2.3 2.3 0 0 1-2.3 2.3H6.3A2.3 2.3 0 0 1 4 17.2v-3.7Z"/><path d="M4 13.5h4.6l1.4 2h4l1.4-2H20"/><path d="M8.5 9h7"/></svg>`,
  lock: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="4.5" y="10.5" width="15" height="10" rx="3"/><path d="M8 10.5V7.8a4 4 0 0 1 8 0v2.7"/></svg>`,
  passkey: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><circle cx="8.5" cy="11.5" r="4.2"/><path d="M12.7 11.5H21m-2.5 0v3.2m-3-3.2v2.2"/><circle cx="8.5" cy="11.5" r="1.2" fill="currentColor"/></svg>`,
  devices: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="4.5" width="12" height="15" rx="2.5"/><rect x="13.5" y="8.5" width="7" height="11" rx="2" fill="var(--surface, #fff)"/><path d="M8.5 16.5h2"/></svg>`,
  history: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M3.8 12a8.2 8.2 0 1 0 2.3-5.7L3.8 8.5"/><path d="M3.8 4.5v4h4"/><path d="M12 8.2v4.1l2.7 1.6"/></svg>`,
  adminPortal: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="3.5" width="7.2" height="7.2" rx="2"/><rect x="13.3" y="3.5" width="7.2" height="7.2" rx="2"/><rect x="3.5" y="13.3" width="7.2" height="7.2" rx="2"/><rect x="13.3" y="13.3" width="7.2" height="7.2" rx="2"/></svg>`,
  users: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><circle cx="9.5" cy="8.5" r="3.2"/><path d="M3.8 19a5.7 5.7 0 0 1 11.4 0"/><circle cx="16.8" cy="9.5" r="2.4"/><path d="M16.5 14.5a4.5 4.5 0 0 1 4 4.5"/></svg>`,
  backup: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="6.2" rx="7.5" ry="2.7"/><path d="M4.5 6.2v5.6c0 1.5 3.4 2.7 7.5 2.7s7.5-1.2 7.5-2.7V6.2"/><path d="M4.5 11.8v5.8c0 1.5 3.4 2.7 7.5 2.7s7.5-1.2 7.5-2.7v-5.8"/></svg>`,
  uploadCsv: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3.5H7.2A2.2 2.2 0 0 0 5 5.7v12.6a2.2 2.2 0 0 0 2.2 2.2h9.6a2.2 2.2 0 0 0 2.2-2.2V8.5L14 3.5Z"/><path d="M14 3.5v5h5"/><path d="M12 16.5v-5m0 0-2.3 2.3M12 11.5l2.3 2.3"/></svg>`,
  chat: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M5.5 4.5h13a2.3 2.3 0 0 1 2.3 2.3v7.4a2.3 2.3 0 0 1-2.3 2.3h-6.2L7.6 20v-3.5H5.5a2.3 2.3 0 0 1-2.3-2.3V6.8a2.3 2.3 0 0 1 2.3-2.3Z"/><path d="M8 9.2h8M8 12.4h5"/></svg>`,
  assistant: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 13.5v-1.8a7.5 7.5 0 0 1 15 0v1.8"/><rect x="3.4" y="12.6" width="4" height="6" rx="1.9"/><rect x="16.6" y="12.6" width="4" height="6" rx="1.9"/><path d="M18.6 18.6c0 1.4-1.8 2.3-4.4 2.3"/></svg>`,
  phone: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="7" y="2.8" width="10" height="18.4" rx="2.6"/><path d="M10.8 18.2h2.4"/></svg>`,
  sieve: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M3.8 5h16.4l-6.3 7.4v5.4l-3.8 1.9v-7.3L3.8 5Z"/></svg>`,
  compare: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="3.6" y="6.8" width="11" height="13" rx="2.4"/><path d="M9.4 6.8V6a2.4 2.4 0 0 1 2.4-2.4H18A2.4 2.4 0 0 1 20.4 6v8.2a2.4 2.4 0 0 1-2.4 2.4h-3.4"/><path d="m6.7 13.4 1.7 1.7 3-3.4"/></svg>`,
  sortInto: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 12h5.2M8.7 12c3.4 0 3.4-6 7-6h4.6M8.7 12h11.6M8.7 12c3.4 0 3.4 6 7 6h4.6"/></svg>`,
  handUp: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M8 12.2V6.4a1.5 1.5 0 0 1 3 0v4.4m0 0V4.9a1.5 1.5 0 0 1 3 0v6m0-.2V6.8a1.5 1.5 0 0 1 3 0v7c0 3.9-2.3 6.7-5.9 6.7-2.7 0-4.2-1.2-5.4-3.4l-2-3.6a1.5 1.5 0 0 1 2.5-1.6L8 14"/></svg>`,
  bell: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M6.2 10.2a5.8 5.8 0 0 1 11.6 0c0 4.8 1.9 6.1 1.9 6.1H4.3s1.9-1.3 1.9-6.1Z"/><path d="M10.2 19.6a2 2 0 0 0 3.6 0"/></svg>`,
  moon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M19.8 14.6A8.3 8.3 0 1 1 10.4 4a6.6 6.6 0 0 0 9.4 10.6Z"/><path d="m14.6 6.9 1.6 1.6 3.2-3.4"/></svg>`,
  pause: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M9 5.5v13M15 5.5v13"/></svg>`,
  play: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M8 5.2v13.6l10.6-6.8L8 5.2Z"/></svg>`,
  expand: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M9 4H4v5M15 4h5v5M9 20H4v-5M15 20h5v-5"/></svg>`,
  shrink: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9h5V4M20 9h-5V4M4 15h5v5M20 15h-5v5"/></svg>`,
  emptyLedger: `<svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="14" y="10" width="36" height="44" rx="8" stroke-opacity="0.35"/><path d="M23 24h18M23 33h12M23 42h8" stroke-opacity="0.5"/><circle cx="44" cy="42" r="9" fill="#F4F4F2" stroke="#18181B"/><path d="M41 42h6M44 39v6" stroke="#18181B"/></svg>`,
  brandMark: `<svg viewBox="0 0 40 40" fill="none"><rect width="40" height="40" rx="12" fill="#18181B"/><circle cx="20" cy="16.5" r="6.5" fill="#E07A38"/><path d="M17.6 13.8 20 16.5l2.4-2.7M20 16.5v4.3M17.8 17.6h4.4M17.8 19.4h4.4" stroke="#FFF9F2" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/><path d="M12.5 27.2h15M15 31.2h10" stroke="#F5F3EE" stroke-opacity="0.55" stroke-width="2" stroke-linecap="round"/></svg>`,
};

/**
 * 10 大内置分类及常见扩展分类（如宠物）的专属色彩与矢量图标定义。glow 是深色底（运转全景）上用的
 */
const CATEGORY_THEMES = {
  日常吃喝: {
    color: "#D96B27",
    glow: "#EA7A25",
    bg: "#FFF3EB",
    defaultEmoji: "🍚",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M4 11.5h16a8 8 0 0 1-16 0Z"/><path d="M9 19.5h6M7.5 7.5c0-1.2.8-2 .8-3M12 7.5c0-1.2.8-2 .8-3M16.5 7.5c0-1.2.8-2 .8-3"/></svg>`,
  },
  孩子: {
    color: "#E14D67",
    glow: "#EC4885",
    bg: "#FFF0F3",
    defaultEmoji: "👶",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12.5" r="7.5"/><path d="M12 5c1.5 0 2.6 1 2.2 2.2-.3.9-1.4 1.3-2.2 1"/><circle cx="9.4" cy="11.8" r="0.9" fill="currentColor"/><circle cx="14.6" cy="11.8" r="0.9" fill="currentColor"/><path d="M9.6 15.2a3.2 3.2 0 0 0 4.8 0"/></svg>`,
  },
  车与交通: {
    color: "#0284C7",
    glow: "#08A0E2",
    bg: "#EDF8FF",
    defaultEmoji: "🚗",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M5.2 11 7 6.6A2 2 0 0 1 8.8 5.4h6.4A2 2 0 0 1 17 6.6L18.8 11"/><rect x="3.5" y="11" width="17" height="6.2" rx="2.2"/><path d="M6 17.2v2M18 17.2v2"/><circle cx="7.3" cy="14.1" r="1" fill="currentColor"/><circle cx="16.7" cy="14.1" r="1" fill="currentColor"/></svg>`,
  },
  固定账单: {
    color: "#4F46E5",
    glow: "#5E60EF",
    bg: "#EEF2FF",
    defaultEmoji: "🏠",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M4 10.5 12 4l8 6.5"/><path d="M6.2 9.2V19a1.5 1.5 0 0 0 1.5 1.5h8.6a1.5 1.5 0 0 0 1.5-1.5V9.2"/><path d="M12.4 11.2 10.3 14.5h3.4l-2.1 3.3"/></svg>`,
  },
  居家百货: {
    color: "#0D9488",
    glow: "#18B3A1",
    bg: "#EBFAF8",
    defaultEmoji: "🛒",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M6.2 8.5h11.6l-1 10.3a2 2 0 0 1-2 1.8H9.2a2 2 0 0 1-2-1.8l-1-10.3Z"/><path d="M9 8.5V6.8a3 3 0 0 1 6 0v1.7"/></svg>`,
  },
  孝亲人情: {
    color: "#D9383A",
    glow: "#DD2729",
    bg: "#FFF1F1",
    defaultEmoji: "🧧",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19.5s-6.8-4.2-8.2-8.4A4.6 4.6 0 0 1 12 7.3a4.6 4.6 0 0 1 8.2 3.8c-1.4 4.2-8.2 8.4-8.2 8.4Z"/></svg>`,
  },
  服饰美妆: {
    color: "#9333EA",
    glow: "#B151E3",
    bg: "#F8F0FF",
    defaultEmoji: "👗",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="m8.8 4.8 3.2 2 3.2-2 4.3 3.2-2.1 3.4-2.2-1.2V19a1.2 1.2 0 0 1-1.2 1.2h-4A1.2 1.2 0 0 1 8.8 19v-8.8l-2.2 1.2-2.1-3.4 4.3-3.2Z"/></svg>`,
  },
  聚餐玩乐: {
    color: "#CA8A04",
    glow: "#C09800",
    bg: "#FEF9E7",
    defaultEmoji: "🎉",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M8 4.5h8l-1.2 5.6a2.8 2.8 0 0 1-5.6 0L8 4.5Z"/><path d="M12 12.8v6.2M8.8 19h6.4M6 8.5h12"/></svg>`,
  },
  数码与自我: {
    color: "#475569",
    glow: "#5382BE",
    bg: "#F1F5F9",
    defaultEmoji: "💻",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="5" width="16" height="11" rx="2"/><path d="M2.5 19h19"/></svg>`,
  },
  医疗健康: {
    color: "#16A34A",
    glow: "#21AE4C",
    bg: "#ECFDF3",
    defaultEmoji: "💊",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="4.5"/><path d="M12 8.5v7M8.5 12h7"/></svg>`,
  },
  宠物: {
    color: "#B45309",
    glow: "#9D6228",
    bg: "#FEF3C7",
    defaultEmoji: "🐱",
    svg: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="15.5" rx="4.2" ry="3.4"/><circle cx="6.8" cy="10.5" r="1.6"/><circle cx="10.2" cy="7.6" r="1.6"/><circle cx="13.8" cy="7.6" r="1.6"/><circle cx="17.2" cy="10.5" r="1.6"/></svg>`,
  },
};

const FALLBACK_PALETTES = [
  { color: "#D96B27", glow: "#EA7A25", bg: "#FFF3EB" },
  { color: "#0284C7", glow: "#08A0E2", bg: "#EDF8FF" },
  { color: "#0D9488", glow: "#18B3A1", bg: "#EBFAF8" },
  { color: "#9333EA", glow: "#B151E3", bg: "#F8F0FF" },
  { color: "#E14D67", glow: "#EC4885", bg: "#FFF0F3" },
  { color: "#4F46E5", glow: "#5E60EF", bg: "#EEF2FF" },
];

/** 图标是家里人自己填的，要当文字放进网页 */
const glyphHtml = (text) => `<span class="emoji-glyph">${escapeHtml(text)}</span>`;

export function getCategoryVisual(name = "", rawEmoji = "") {
  const theme = CATEGORY_THEMES[name];
  if (theme) {
    // 如果用户在设置里特意把图标改成了别的自定义 Emoji，尊重用户自定义图标，同时保留专属高级配色
    const customEmoji = rawEmoji && rawEmoji !== theme.defaultEmoji && rawEmoji !== "📌";
    return {
      color: theme.color,
      glow: theme.glow,
      bg: theme.bg,
      html: customEmoji ? glyphHtml(rawEmoji) : theme.svg,
    };
  }
  let hash = 0;
  for (let i = 0; i < name.length; i++) hash = (hash * 31 + name.charCodeAt(i)) | 0;
  const pal = FALLBACK_PALETTES[Math.abs(hash) % FALLBACK_PALETTES.length];
  return {
    color: pal.color,
    glow: pal.glow,
    bg: pal.bg,
    html: glyphHtml(rawEmoji || [...name][0] || "•"),
  };
}
