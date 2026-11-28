/* 极简 SVG 图表库：donut / bars / line — 零依赖，纯 DOM 渲染，离线可用 */
"use strict";

const PALETTE = ["#4f8cff", "#34c98f", "#ffb020", "#ff6b6b", "#a06bff", "#22c3d6", "#f270a4", "#8fd460"];
const SAFE_COLOR_RE = /^(#[0-9a-fA-F]{3,8}|var\(--[a-zA-Z0-9_-]+\))$/;

function safeColor(color, fallback = "#4f8cff") {
  const s = String(color || "").trim();
  return SAFE_COLOR_RE.test(s) ? s : fallback;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function svgEl(tag, attrs) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, String(v));
  return el;
}

/* 真正空心环形图 items: [{label, value}] */
function donut(el, items) {
  el.replaceChildren();
  const list = Array.isArray(items) ? items : [];
  const total = list.reduce((s, i) => s + Math.max(0, Number(i.value) || 0), 0);
  const size = 180;
  const cx = size / 2;
  const cy = size / 2;
  const R = 72;
  const rIn = 46;
  const rMid = (R + rIn) / 2; // 59
  const ringWidth = R - rIn;  // 26

  const svg = svgEl("svg", { viewBox: `0 0 ${size} ${size}`, width: size, height: size });

  if (total === 0) {
    svg.appendChild(
      svgEl("circle", {
        cx,
        cy,
        r: rMid,
        fill: "none",
        stroke: "#242c36",
        "stroke-width": ringWidth,
      })
    );
  } else {
    const positive = list
      .map((it, idx) => ({
        label: String(it.label ?? ""),
        value: Math.max(0, Number(it.value) || 0),
        color: PALETTE[idx % PALETTE.length],
      }))
      .filter(it => it.value > 0);

    if (positive.length === 1) {
      svg.appendChild(
        svgEl("circle", {
          cx,
          cy,
          r: rMid,
          fill: "none",
          stroke: positive[0].color,
          "stroke-width": ringWidth,
        })
      );
    } else {
      let angle = -90;
      positive.forEach(it => {
        const frac = it.value / total;
        const a1 = angle;
        const a2 = angle + frac * 360;
        const rad1 = (a1 * Math.PI) / 180;
        const rad2 = (a2 * Math.PI) / 180;
        const ox1 = cx + R * Math.cos(rad1);
        const oy1 = cy + R * Math.sin(rad1);
        const ox2 = cx + R * Math.cos(rad2);
        const oy2 = cy + R * Math.sin(rad2);
        const ix2 = cx + rIn * Math.cos(rad2);
        const iy2 = cy + rIn * Math.sin(rad2);
        const ix1 = cx + rIn * Math.cos(rad1);
        const iy1 = cy + rIn * Math.sin(rad1);
        const large = frac > 0.5 ? 1 : 0;
        const d =
          `M ${ox1} ${oy1} A ${R} ${R} 0 ${large} 1 ${ox2} ${oy2} ` +
          `L ${ix2} ${iy2} A ${rIn} ${rIn} 0 ${large} 0 ${ix1} ${iy1} Z`;
        svg.appendChild(svgEl("path", { d, fill: it.color }));
        angle = a2;
      });
    }
  }

  const totalText = svgEl("text", { x: cx, y: cy - 2, "text-anchor": "middle", class: "donut-total" });
  totalText.textContent = total.toLocaleString();
  svg.appendChild(totalText);

  const labelText = svgEl("text", { x: cx, y: cy + 16, "text-anchor": "middle", class: "donut-label" });
  labelText.textContent = "总计";
  svg.appendChild(labelText);
  el.appendChild(svg);

  const legend = document.createElement("div");
  legend.className = "legend";
  list.forEach((it, i) => {
    const val = Math.max(0, Number(it.value) || 0);
    const row = document.createElement("div");
    row.className = "legend-row";

    const dot = document.createElement("span");
    dot.className = "dot";
    dot.style.backgroundColor = PALETTE[i % PALETTE.length];

    const name = document.createElement("span");
    name.textContent = String(it.label ?? "");

    const num = document.createElement("b");
    num.textContent = val.toLocaleString();

    row.append(dot, name, num);
    legend.appendChild(row);
  });
  el.appendChild(legend);
}

/* 横向条形图 items: [{label, value}] */
function bars(el, items, color = "#4f8cff") {
  el.replaceChildren();
  const list = Array.isArray(items) ? items : [];
  if (!list.length) {
    const empty = document.createElement("div");
    empty.className = "empty-inline";
    empty.textContent = "暂无数据";
    el.appendChild(empty);
    return;
  }
  const fillCol = safeColor(color);
  const max = Math.max(...list.map(i => Number(i.value) || 0), 1);
  list.forEach(it => {
    const val = Number(it.value) || 0;
    const pct = Math.max(0, Math.min(100, (val / max) * 100));
    const row = document.createElement("div");
    row.className = "bar-row";

    const lab = document.createElement("span");
    lab.className = "bar-label";
    lab.textContent = String(it.label ?? "");
    lab.title = String(it.label ?? "");

    const track = document.createElement("span");
    track.className = "bar-track";
    const fill = document.createElement("span");
    fill.className = "bar-fill";
    fill.style.width = `${pct}%`;
    fill.style.backgroundColor = fillCol;
    track.appendChild(fill);

    const valEl = document.createElement("span");
    valEl.className = "bar-value";
    valEl.textContent = val.toLocaleString();

    row.append(lab, track, valEl);
    el.appendChild(row);
  });
}

/* 折线图 series: [{name, values[], color?}] */
function line(el, labels, series) {
  el.replaceChildren();
  const xLabels = Array.isArray(labels) ? labels : [];
  const lines = Array.isArray(series) ? series : [];
  const W = 720;
  const H = 220;
  const pad = { l: 36, r: 12, t: 16, b: 24 };
  const max = Math.max(...lines.flatMap(s => (s.values || []).map(v => Number(v) || 0)), 1);
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%", preserveAspectRatio: "xMidYMid meet" });
  const ix = i =>
    xLabels.length <= 1
      ? (pad.l + (W - pad.r)) / 2
      : pad.l + (i * (W - pad.l - pad.r)) / (xLabels.length - 1);
  const iy = v => H - pad.b - (v / max) * (H - pad.t - pad.b);

  for (let g = 0; g <= 4; g++) {
    const y = pad.t + (g * (H - pad.t - pad.b)) / 4;
    svg.appendChild(svgEl("line", { x1: pad.l, y1: y, x2: W - pad.r, y2: y, class: "grid" }));
    const yText = svgEl("text", { x: 4, y: y + 4, class: "axis" });
    yText.textContent = String(Math.round(max * (1 - g / 4)));
    svg.appendChild(yText);
  }

  lines.forEach((s, si) => {
    const col = safeColor(s.color, PALETTE[si % PALETTE.length]);
    const vals = Array.isArray(s.values) ? s.values : [];
    let d = "";
    vals.forEach((rawV, i) => {
      const v = Number(rawV) || 0;
      d += `${i ? "L" : "M"} ${ix(i)} ${iy(v)} `;
    });
    if (d) {
      svg.appendChild(svgEl("path", { d, fill: "none", stroke: col, "stroke-width": 2 }));
    }
    vals.forEach((rawV, i) => {
      const v = Number(rawV) || 0;
      svg.appendChild(svgEl("circle", { cx: ix(i), cy: iy(v), r: 2.5, fill: col }));
    });
  });

  if (xLabels.length === 0) {
    const emptyText = svgEl("text", { x: W / 2, y: H / 2, "text-anchor": "middle", class: "axis" });
    emptyText.textContent = "暂无时间序列数据";
    svg.appendChild(emptyText);
  } else {
    const step = Math.max(1, Math.ceil(xLabels.length / 8));
    xLabels.forEach((lb, i) => {
      if (i % step === 0 || i === xLabels.length - 1) {
        const xText = svgEl("text", { x: ix(i), y: H - 6, "text-anchor": "middle", class: "axis" });
        xText.textContent = String(lb ?? "");
        svg.appendChild(xText);
      }
    });
  }
  el.appendChild(svg);

  const legend = document.createElement("div");
  legend.className = "legend inline";
  lines.forEach((s, si) => {
    const col = safeColor(s.color, PALETTE[si % PALETTE.length]);
    const item = document.createElement("span");
    const dot = document.createElement("span");
    dot.className = "dot";
    dot.style.backgroundColor = col;
    item.append(dot, document.createTextNode(String(s.name ?? "")));
    legend.appendChild(item);
  });
  el.appendChild(legend);
}
