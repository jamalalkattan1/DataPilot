/* Minimal, dependency-free SVG charts (bar / donut / line) for the Dashboard
   tab. Chart.js was loaded from a CDN that corporate proxies/AV commonly
   block (the same class of issue as the Gemini SSL error) -- rendering our
   own keeps the dashboard working with zero external network calls. */
(function (global) {
  const NS = "http://www.w3.org/2000/svg";
  const PALETTE = ["#17634d", "#a75a32", "#62834b", "#936610", "#9a4d69", "#21677f", "#59548f", "#a24143"];
  const INK = "#152720";
  const INK_DIM = "#425c52";
  const INK_FAINT = "#52685d";
  const GRID = "#dee6df";
  const ACCENT = PALETTE[0];
  const MAX_SLICES = 7;

  function svgEl(tag, attrs, parent) {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }

  function textEl(attrs, parent, content) {
    const t = svgEl("text", attrs, parent);
    t.textContent = content;
    return t;
  }

  function truncate(s, n) {
    s = String(s);
    return s.length > n ? s.slice(0, n - 1) + "…" : s;
  }

  function niceMax(v) {
    if (v <= 0) return 1;
    const mag = Math.pow(10, Math.floor(Math.log10(v)));
    const norm = v / mag;
    // finer steps keep the bars tall: 2,044 -> 2,500 (was 5,000, which left 60 % of the plot empty)
    const step = [1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find(s => norm <= s) || 10;
    return step * mag;
  }

  function fmt(v) {
    if (typeof v !== "number") return String(v);
    if (Math.abs(v) >= 1000) return v.toLocaleString();
    return String(Math.round(v * 100) / 100);
  }

  function baseSvg(container, w, h) {
    container.innerHTML = "";
    container.classList.add("mc-container");
    const scroll = document.createElement("div");
    scroll.className = "mc-scroll";
    const plot = document.createElement("div");
    plot.className = "mc-plot";
    plot.style.aspectRatio = `${w} / ${h}`;
    const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, width: "100%", height: "100%", preserveAspectRatio: "xMidYMid meet" });
    svg.setAttribute("role", "img");
    plot.appendChild(svg);
    scroll.appendChild(plot);
    container.appendChild(scroll);
    return svg;
  }

  function makeTooltip(container) {
    const tip = document.createElement("div");
    tip.className = "mc-tooltip";
    container.appendChild(tip);
    return tip;
  }

  // value/label are trusted to be inserted via textContent only -- never innerHTML.
  function showTip(tip, container, clientX, clientY, valueText, labelText) {
    tip.innerHTML = "";
    const v = document.createElement("div");
    v.className = "mc-tt-value";
    v.textContent = valueText;
    tip.appendChild(v);
    if (labelText) {
      const l = document.createElement("div");
      l.className = "mc-tt-label";
      l.textContent = labelText;
      tip.appendChild(l);
    }
    const box = container.getBoundingClientRect();
    let left = clientX - box.left + 14;
    let top = clientY - box.top - 12;
    tip.style.left = left + "px";
    tip.style.top = top + "px";
    tip.classList.add("show");
    // clamp after layout so we know its rendered width
    requestAnimationFrame(() => {
      const tw = tip.offsetWidth, th = tip.offsetHeight;
      if (left + tw > box.width) tip.style.left = Math.max(4, clientX - box.left - tw - 14) + "px";
      if (top < 0) tip.style.top = (clientY - box.top + 14) + "px";
      if (top + th > box.height) tip.style.top = Math.max(4, box.height - th - 4) + "px";
    });
  }

  function hideTip(tip) {
    tip.classList.remove("show");
  }

  // ---------------- Bar chart (single series; one accent color, per dataviz
  // convention -- categorical rainbow on one series would double-encode) ----
  function barChart(container, cfg) {
    const labels = cfg.labels || [];
    const data = (cfg.datasets && cfg.datasets[0] && cfg.datasets[0].data) || [];
    const seriesLabel = (cfg.datasets && cfg.datasets[0] && cfg.datasets[0].label) || "Value";
    const longLabels = labels.some(l => String(l).length > 6);
    const W = 520, H = 285;
    const padL = 49, padR = 12, padT = 12, padB = longLabels ? 69 : 29;
    const svg = baseSvg(container, W, H);
    svg.setAttribute("aria-label", cfg.title || "Query result chart");
    const tip = makeTooltip(container);
    if (longLabels || labels.length > 10) {
      const plot = svg.parentElement;
      const scroll = plot.parentElement;
      plot.classList.add("long-labels");
      scroll.tabIndex = 0;
      scroll.setAttribute("role", "region");
      scroll.setAttribute("aria-label", "Scrollable chart");
      const hint = document.createElement("p");
      hint.className = "mc-scroll-hint";
      hint.textContent = "Scroll sideways to see the full chart.";
      container.prepend(hint);
    }
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const max = niceMax(Math.max(1, ...data.map(v => v || 0)));
    const n = Math.max(1, data.length);
    const step = plotW / n;
    const bw = Math.max(4, Math.min(24, step * 0.6));

    const steps = 4;
    for (let i = 0; i <= steps; i++) {
      const y = padT + plotH - (plotH * i) / steps;
      svgEl("line", { x1: padL, x2: W - padR, y1: y, y2: y, stroke: GRID, "stroke-width": 1 }, svg);
      textEl({ x: padL - 8, y: y + 3, "text-anchor": "end", "font-size": 10, fill: INK_FAINT }, svg, fmt((max * i) / steps));
    }
    svgEl("line", { x1: padL, x2: padL, y1: padT, y2: padT + plotH, stroke: GRID, "stroke-width": 1 }, svg);

    data.forEach((v, i) => {
      const val = v || 0;
      const x = padL + step * i + (step - bw) / 2;
      const bh = max ? (plotH * val) / max : 0;
      const y = padT + plotH - bh;
      const rect = svgEl("rect", { x, y, width: bw, height: Math.max(bh, 1), rx: 4, ry: 4, fill: ACCENT }, svg);
      svgEl("title", {}, rect).textContent = String(labels[i]) + ": " + fmt(val) + " " + seriesLabel;
      rect.addEventListener("pointerenter", () => rect.setAttribute("fill", "#0f493a"));
      rect.addEventListener("pointerleave", () => { rect.setAttribute("fill", ACCENT); hideTip(tip); });
      rect.addEventListener("pointermove", (e) => showTip(tip, container, e.clientX, e.clientY, `${fmt(val)} ${seriesLabel}`, String(labels[i])));

      const lx = x + bw / 2, ly = H - padB + 14;
      const lab = textEl({ x: lx, y: ly, "font-size": 10, fill: INK_DIM }, svg, truncate(labels[i], longLabels ? 12 : 10));
      if (longLabels) {
        lab.setAttribute("text-anchor", "end");
        lab.setAttribute("transform", `rotate(-38 ${lx} ${ly})`);
      } else {
        lab.setAttribute("text-anchor", "middle");
      }
    });
  }

  // ---------------- Donut chart (categorical identity per slice) ----------
  function donutChart(container, cfg) {
    const labels = cfg.labels || [];
    const data = (cfg.datasets && cfg.datasets[0] && cfg.datasets[0].data) || [];
    const total = data.reduce((a, b) => a + (b || 0), 0) || 1;

    // Fold long tails into "Other" so slice count/colors stay legible.
    let entries = labels.map((l, i) => ({ label: l, value: data[i] || 0 }));
    if (entries.length > MAX_SLICES) {
      entries.sort((a, b) => b.value - a.value);
      const head = entries.slice(0, MAX_SLICES - 1);
      const tailSum = entries.slice(MAX_SLICES - 1).reduce((a, e) => a + e.value, 0);
      entries = head.concat([{ label: "Other", value: tailSum }]);
    }

    const W = 300, H = 300;
    const cx = W / 2, cy = 118, r = 92, rInner = 56;
    const svg = baseSvg(container, W, H);
    svg.setAttribute("aria-label", cfg.title || "Query result chart");
    const tip = makeTooltip(container);

    let angle = -Math.PI / 2;
    const GAP = 0.02; // radians, the "surface gap" between slices
    entries.forEach((e, i) => {
      const frac = e.value / total;
      const a0 = angle + GAP / 2;
      const a1 = angle + frac * Math.PI * 2 - GAP / 2;
      angle += frac * Math.PI * 2;
      if (a1 <= a0) return;
      const large = a1 - a0 > Math.PI ? 1 : 0;
      const p = (ang, rad) => [cx + rad * Math.cos(ang), cy + rad * Math.sin(ang)];
      const [x0, y0] = p(a0, r), [x1, y1] = p(a1, r);
      const [ix1, iy1] = p(a1, rInner), [ix0, iy0] = p(a0, rInner);
      const d = `M ${x0} ${y0} A ${r} ${r} 0 ${large} 1 ${x1} ${y1} L ${ix1} ${iy1} A ${rInner} ${rInner} 0 ${large} 0 ${ix0} ${iy0} Z`;
      const color = PALETTE[i % PALETTE.length];
      const path = svgEl("path", { d, fill: color }, svg);
      path.style.cursor = "pointer";
      const pct = Math.round(frac * 100);
      path.addEventListener("pointerenter", () => path.setAttribute("opacity", "0.85"));
      path.addEventListener("pointerleave", () => { path.removeAttribute("opacity"); hideTip(tip); });
      path.addEventListener("pointermove", (ev) => showTip(tip, container, ev.clientX, ev.clientY, `${fmt(e.value)} (${pct}%)`, String(e.label)));
    });

    textEl({ x: cx, y: cy - 4, "text-anchor": "middle", "font-size": 20, "font-weight": 700, fill: INK }, svg, fmt(total));
    textEl({ x: cx, y: cy + 14, "text-anchor": "middle", "font-size": 10, fill: INK_FAINT }, svg, "total");

    // Legend (always present for 2+ segments).
    const legend = document.createElement("div");
    legend.className = "mc-legend";
    entries.forEach((e, i) => {
      const item = document.createElement("span");
      item.className = "mc-legend-item";
      const sw = document.createElement("i");
      sw.style.background = PALETTE[i % PALETTE.length];
      const lab = document.createElement("span");
      lab.textContent = truncate(e.label, 16);
      item.appendChild(sw);
      item.appendChild(lab);
      legend.appendChild(item);
    });
    container.appendChild(legend);
  }

  // ---------------- Line / area chart (single series + crosshair) ---------
  function lineChart(container, cfg) {
    const labels = cfg.labels || [];
    const data = (cfg.datasets && cfg.datasets[0] && cfg.datasets[0].data) || [];
    const seriesLabel = (cfg.datasets && cfg.datasets[0] && cfg.datasets[0].label) || "Value";
    const W = 480, H = 260;
    const padL = 40, padR = 14, padT = 14, padB = 26;
    const svg = baseSvg(container, W, H);
    svg.setAttribute("aria-label", cfg.title || "Query result chart");
    const tip = makeTooltip(container);
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const vals = data.map(v => (v == null ? 0 : v));
    const max = niceMax(Math.max(1, ...vals));
    const min = Math.min(0, ...vals);
    const n = Math.max(1, vals.length - 1);
    const xAt = (i) => padL + (n ? (plotW * i) / n : plotW / 2);
    const yAt = (v) => padT + plotH - (plotH * (v - min)) / (max - min || 1);

    const steps = 4;
    for (let i = 0; i <= steps; i++) {
      const y = padT + (plotH * i) / steps;
      svgEl("line", { x1: padL, x2: W - padR, y1: y, y2: y, stroke: GRID, "stroke-width": 1 }, svg);
      textEl({ x: padL - 8, y: y + 3, "text-anchor": "end", "font-size": 10, fill: INK_FAINT }, svg, fmt(max - ((max - min) * i) / steps));
    }

    const pts = vals.map((v, i) => [xAt(i), yAt(v)]);
    const linePath = pts.map((p, i) => `${i ? "L" : "M"} ${p[0]} ${p[1]}`).join(" ");
    const areaPath = `${linePath} L ${pts[pts.length - 1][0]} ${padT + plotH} L ${pts[0][0]} ${padT + plotH} Z`;
    svgEl("path", { d: areaPath, fill: ACCENT, opacity: 0.1 }, svg);
    svgEl("path", { d: linePath, fill: "none", stroke: ACCENT, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);

    const crosshair = svgEl("line", { x1: 0, x2: 0, y1: padT, y2: padT + plotH, stroke: INK_FAINT, "stroke-width": 1, opacity: 0 }, svg);
    const dot = svgEl("circle", { r: 4, fill: ACCENT, stroke: "#fff", "stroke-width": 2, opacity: 0 }, svg);

    // Sparse x-axis labels (start, middle, end) to avoid crowding.
    const tickIdx = n === 0 ? [0] : [0, Math.round(n / 2), n];
    [...new Set(tickIdx)].forEach(i => {
      textEl({ x: xAt(i), y: H - 8, "text-anchor": i === 0 ? "start" : i === n ? "end" : "middle", "font-size": 10, fill: INK_DIM }, svg, truncate(labels[i], 12));
    });

    const hit = svgEl("rect", { x: padL, y: padT, width: plotW, height: plotH, fill: "transparent" }, svg);
    hit.style.cursor = "crosshair";
    hit.addEventListener("pointermove", (e) => {
      const rect = svg.getBoundingClientRect();
      const px = ((e.clientX - rect.left) / rect.width) * W;
      let idx = n ? Math.round(((px - padL) / plotW) * n) : 0;
      idx = Math.max(0, Math.min(n, idx));
      const [x, y] = pts[idx];
      crosshair.setAttribute("x1", x); crosshair.setAttribute("x2", x); crosshair.setAttribute("opacity", 1);
      dot.setAttribute("cx", x); dot.setAttribute("cy", y); dot.setAttribute("opacity", 1);
      showTip(tip, container, e.clientX, e.clientY, `${fmt(vals[idx])} ${seriesLabel}`, String(labels[idx]));
    });
    hit.addEventListener("pointerleave", () => { crosshair.setAttribute("opacity", 0); dot.setAttribute("opacity", 0); hideTip(tip); });
  }

  function render(container, cfg) {
    if (!cfg.labels || !cfg.labels.length) {
      container.innerHTML = '<div class="mc-empty">No data to chart.</div>';
      return;
    }
    if (cfg.type === "pie") donutChart(container, cfg);
    else if (cfg.type === "line") lineChart(container, cfg);
    else barChart(container, cfg);
    appendChartData(container, cfg);
  }

  function appendChartData(container, cfg) {
    const values = cfg.datasets?.[0];
    if (!values?.data?.length) return;
    const disclosure = document.createElement("details");
    disclosure.className = "mc-data";
    const summary = document.createElement("summary");
    summary.textContent = "View chart data";
    const region = document.createElement("div");
    region.className = "table-wrap";
    region.tabIndex = 0;
    region.setAttribute("role", "region");
    region.setAttribute("aria-label", "Chart data");
    const table = document.createElement("table");
    const header = table.createTHead().insertRow();
    for (const label of ["Category", values.label || "Value"]) {
      const cell = document.createElement("th");
      cell.scope = "col";
      cell.textContent = label;
      header.appendChild(cell);
    }
    const body = table.createTBody();
    cfg.labels.forEach((label, index) => {
      const row = body.insertRow();
      row.insertCell().textContent = label;
      row.insertCell().textContent = values.data[index] ?? "";
    });
    region.appendChild(table);
    disclosure.append(summary, region);
    container.appendChild(disclosure);
  }

  global.MiniCharts = { render };
})(window);
