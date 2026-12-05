// Живая оценка стоимости на нодах PiAPI.
// Цена рисуется в правой части заголовка ноды и пересчитывается
// по текущим значениям виджетов ещё до запуска генерации.
// Тарифы актуальны на 08.09.2026 (docs PiAPI).
import { app } from "../../scripts/app.js";

// --- Seedance: $ за секунду результата -------------------------------------
const PRICE = {
  "seedance-2":      { "480p": 0.10,  "720p": 0.20,  "1080p": 0.50 },
  "seedance-2-fast": { "480p": 0.048, "720p": 0.096 },
  "seedance-2-mini": { "480p": 0.042, "720p": 0.084 },
  "seedance-2.5":    { "480p": 0.15,  "720p": 0.35,  "1080p": 0.80 },
  "seedance-2.5-flash": { "480p": 0.14, "720p": 0.30 },
};
const PRICE_LR = {
  "seedance-2":      { "480p": 0.11,  "720p": 0.22,  "1080p": 0.55 },
  "seedance-2-fast": { "480p": 0.053, "720p": 0.106 },
  "seedance-2-mini": { "480p": 0.046, "720p": 0.092 },
  "seedance-2.5":    { "480p": 0.165, "720p": 0.385, "1080p": 0.88 },
  "seedance-2.5-flash": { "480p": 0.15, "720p": 0.33 },
};
const TIER_TASK = { pro: "seedance-2", fast: "seedance-2-fast", mini: "seedance-2-mini" };

// --- MiniMax H3: $ за секунду ----------------------------------------------
const H3_PRICE = { "480p": 0.03, "512p": 0.03, "768p": 0.05, "1080p": 0.07 };
const H3_PRICE_NSFW = { "480p": 0.04, "512p": 0.04, "768p": 0.06, "1080p": 0.08 };

// --- Seedream 5: $ за картинку ---
const SEEDREAM_PRICE = {
  "seedream-5-lite": { "2K": 0.052, "3K": 0.052 },
  "seedream-5-lite-less-restriction": { "2K": 0.065, "3K": 0.065 },
  "seedream-5-pro": { "1K": 0.068, "2K": 0.136 },
  "seedream-5-pro-less-restriction": { "1K": 0.085, "2K": 0.17 },
};
const SEEDREAM_SIZES = {
  "seedream-5-lite": ["2K", "3K"],
  "seedream-5-pro": ["1K", "2K"],
};
const SEEDREAM_DEFAULT_SIZE = { "seedream-5-lite": "2K", "seedream-5-pro": "1K" };

// --- Hailuo 2.3: $ за ролик -------------------------------------------------
const HAILUO_PRICE = {
  "v2.3|6|768": 0.23, "v2.3|10|768": 0.45, "v2.3|6|1080": 0.40,
  "v2.3-fast|6|768": 0.16, "v2.3-fast|10|768": 0.26, "v2.3-fast|6|1080": 0.26,
};

function widgetValues(node) {
  const vals = {};
  for (const w of node.widgets || []) vals[w.name] = w.value;
  return vals;
}

function fmt(x) {
  return "$" + (x < 0.1 ? x.toFixed(3) : x.toFixed(2));
}

function pickDuration(v, fallback) {
  const d = v.duration_override > 0 ? v.duration_override : v.duration;
  return parseInt(d, 10) || fallback;
}

function seedance2Cost(v) {
  const base = TIER_TASK[v.tier] || "seedance-2";
  const table = (v.less_restriction ? PRICE_LR : PRICE)[base];
  const res = table[v.resolution] !== undefined ? v.resolution : "720p";
  const per = table[res] ?? 0.2;
  const suffix = res !== v.resolution ? " ⚠1080p→720p" : "";
  return `≈ ${fmt(per * pickDuration(v, 5))}${suffix}`;
}

function seedance25Cost(v) {
  const flash = v.variant === "flash";
  if (flash && (v.draft || v.resolution === "1080p")) return "⚠ Flash: только 480p/720p, без draft";
  const table = (v.less_restriction ? PRICE_LR : PRICE)[flash ? "seedance-2.5-flash" : "seedance-2.5"];
  const res = v.draft ? "480p" : v.resolution;
  const per = table[res] ?? table["720p"];
  if (v.omni_task_type === "edit") return "≈ по длине исходника";
  const label = v.draft ? " (черновик 480p)" : "";
  const duration = Math.max(4, Math.min(30, Math.round(Number(v.duration_override) > 0 ? Number(v.duration_override) : Number(v.duration) || 5)));
  return `≈ ${fmt(per * duration)}${label} + видео`;
}

function h3Cost(v) {
  const table = v.nsfw_model ? H3_PRICE_NSFW : H3_PRICE;
  const per = table[v.resolution] ?? 0.05;
  return `≈ ${fmt(per * (parseInt(v.duration, 10) || 5))}`;
}

function hailuoCost(v) {
  const price = HAILUO_PRICE[`${v.version}|${parseInt(v.duration, 10)}|${parseInt(v.resolution, 10)}`];
  if (price === undefined) return "⚠ нет такой комбинации";
  return `≈ ${fmt(price)}`;
}

function seedreamCost(v) {
  const base = v.tier === "pro" ? "seedream-5-pro" : "seedream-5-lite";
  const task = base + (v.less_restriction ? "-less-restriction" : "");
  const size = SEEDREAM_SIZES[base].includes(v.size)
    ? v.size : SEEDREAM_DEFAULT_SIZE[base];
  const per = SEEDREAM_PRICE[task][size];
  const n = base === "seedream-5-pro" ? 1 : Math.max(1, v.batch_images || 1);
  const suffix = size !== v.size ? ` ⚠${v.size}→${size}` : "";
  return `≈ ${fmt(per * n)}${suffix}`;
}

const CALCS = {
  PiAPISeedance2TextToVideo: seedance2Cost,
  PiAPISeedance2FirstLastFrame: seedance2Cost,
  PiAPISeedance2OmniReference: seedance2Cost,
  PiAPISeedance25: seedance25Cost,
  PiAPIMiniMaxH3: h3Cost,
  PiAPIHailuo23: hailuoCost,
  PiAPISeedream5: seedreamCost,
};

app.registerExtension({
  name: "piapi.costEstimate",
  beforeRegisterNodeDef(nodeType, nodeData) {
    const calc = CALCS[nodeData.name];
    if (!calc) return;
    const origDraw = nodeType.prototype.onDrawForeground;
    nodeType.prototype.onDrawForeground = function (ctx) {
      origDraw?.apply(this, arguments);
      if (this.flags.collapsed) return;
      let text;
      try {
        text = calc(widgetValues(this));
      } catch (e) {
        return;
      }
      ctx.save();
      ctx.font = "bold 12px Arial";
      ctx.fillStyle = "#8f8";
      ctx.textAlign = "right";
      ctx.fillText(text, this.size[0] - 12, -9);
      ctx.restore();
    };
  },
});
