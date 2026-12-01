"use strict";

const byId = (id) => document.getElementById(id);
const priceFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 8 });
const pnlFormat = new Intl.NumberFormat("zh-CN", {
  minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: "exceptZero",
});
const studyAmountFormat = new Intl.NumberFormat("zh-CN", {
  minimumFractionDigits: 2, maximumFractionDigits: 2,
});
const reasons = {
  rsi_mid: "RSI 回到中轨",
  rsi_timeout: "持仓到期",
  rsi_time: "持仓到期",
};
const dayMs = 86400000;
const dateTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const actions = { enter_now: "立即进", wait_one_bar: "等一根", skip: "跳过" };
const panelVersions = new Map();
let snapshot;
let period = 7;
let curveIndex = null;
let curveGeometry;

function numberText(value, format = priceFormat) {
  return Number.isFinite(value) ? format.format(value) : "—";
}

function pnlText(value) {
  return Number.isFinite(value) ? numberText(value, pnlFormat) + " USDT" : "—";
}

function setPnl(node, value) {
  const text = pnlText(value);
  if (node.textContent !== text) {
    const hadValue = node.dataset.pnlReady === "yes";
    node.textContent = text;
    if (hadValue) playMotion(node, [{ opacity: .55, transform: "translateY(2px)" }, { opacity: 1, transform: "none" }], 240);
  }
  node.dataset.pnlReady = "yes";
  node.classList.toggle("positive", value > 0);
  node.classList.toggle("negative", value < 0);
}

function playMotion(node, frames, duration) {
  if (!window.matchMedia || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  node.getAnimations?.().forEach(animation => animation.cancel());
  node.animate?.(frames, { duration, easing: "cubic-bezier(.2,.7,.2,1)" });
}

function moveIndicator(container, target) {
  if (!container || !target || !target.offsetWidth) return;
  let indicator = container.querySelector(".pill-indicator");
  if (!indicator) {
    indicator = element("span", "", "pill-indicator");
    indicator.setAttribute("aria-hidden", "true");
    container.prepend(indicator);
    container.classList.add("has-indicator");
  }
  indicator.style.width = target.offsetWidth + "px";
  indicator.style.transform = "translateX(" + target.offsetLeft + "px)";
}

function wireSlider(track, getControls, selected, scrollEdges = false) {
  let drag, suppressClick = false;
  function updateDrag(continueScroll = true) {
    if (!drag?.active) return;
    if (scrollEdges && continueScroll) {
      const rect = track.getBoundingClientRect();
      const edge = 28;
      if (drag.clientX < rect.left + edge) track.scrollLeft -= 9;
      else if (drag.clientX > rect.right - edge) track.scrollLeft += 9;
    }
    const controls = getControls();
    if (controls.length) {
      const distance = node => {
        const rect = node.getBoundingClientRect();
        return Math.abs(drag.clientX - rect.left - rect.width / 2);
      };
      drag.target = controls.reduce((nearest, item) => distance(item) < distance(nearest) ? item : nearest);
      moveIndicator(track, drag.target);
    }
    if (scrollEdges && continueScroll) drag.frame = requestAnimationFrame(() => updateDrag());
  }
  track.addEventListener("pointerdown", event => {
    if (!event.isPrimary || event.button !== 0) return;
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY, active: false };
    suppressClick = false;
  });
  track.addEventListener("pointermove", event => {
    if (!drag || drag.id !== event.pointerId) return;
    const distance = Math.abs(event.clientX - drag.x);
    if (!drag.active && (distance < 8 || distance < Math.abs(event.clientY - drag.y))) return;
    drag.clientX = event.clientX;
    if (!drag.active) {
      track.setPointerCapture(event.pointerId);
      track.dataset.sliding = "";
      drag.active = true;
      updateDrag();
    } else if (!scrollEdges) updateDrag();
  });
  const endDrag = (event, commit) => {
    if (!drag || drag.id !== event.pointerId) return;
    if (commit && drag.active && Number.isFinite(event.clientX)) {
      drag.clientX = event.clientX;
      updateDrag(false);
    }
    const target = drag.active && drag.target;
    if (drag.frame) cancelAnimationFrame(drag.frame);
    drag = null;
    delete track.dataset.sliding;
    if (!target) return;
    if (commit) {
      target.click();
      suppressClick = true;
    } else moveIndicator(track, getControls().find(selected));
  };
  track.addEventListener("pointerup", event => endDrag(event, true));
  track.addEventListener("pointercancel", event => endDrag(event, false));
  track.addEventListener("lostpointercapture", event => endDrag(event, false));
  track.addEventListener("click", event => {
    if (!suppressClick || !event.detail) return;
    suppressClick = false;
    event.preventDefault();
    event.stopPropagation();
  }, true);
  track.addEventListener("keydown", event => {
    const controls = getControls();
    const index = controls.indexOf(event.target);
    if (index < 0 || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const last = controls.length - 1;
    const next = {ArrowLeft: Math.max(0, index - 1), ArrowRight: Math.min(last, index + 1), Home: 0, End: last}[event.key];
    controls[next].click();
    controls[next].focus({ preventScroll: true });
  });
}

const dropdowns = new WeakMap();

function enhanceSelect(select) {
  const wrap = element("div", "", "dropdown");
  const trigger = element("button", "", "dropdown-trigger");
  const caption = element("span");
  const list = element("div", "", "dropdown-menu");
  const label = select.labels[0]?.textContent.trim() || "";
  trigger.type = "button";
  trigger.append(caption, element("span", "", "dropdown-chevron"));
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-expanded", "false");
  list.id = select.id + "-menu";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", label);
  trigger.setAttribute("aria-controls", list.id);
  list.hidden = true;
  select.before(wrap);
  wrap.append(select, trigger, list);
  select.hidden = true;
  let options = [], signature;

  function close(restoreFocus = false) {
    list.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    if (restoreFocus) trigger.focus();
  }

  function sync() {
    const choices = Array.from(select.options);
    const next = JSON.stringify(choices.map(o => [o.value, o.text, o.disabled]));
    if (signature !== next) {
      close(list.contains(document.activeElement));
      signature = next;
      options = choices.map(choice => {
        const option = element("button", choice.text, "dropdown-option");
        option.type = "button";
        option.disabled = choice.disabled;
        option.tabIndex = -1;
        option.setAttribute("role", "option");
        option.addEventListener("click", () => {
          select.value = choice.value;
          close(true);
          sync();
          select.dispatchEvent(new Event("change", { bubbles: true }));
        });
        return option;
      });
      list.replaceChildren(...options);
    }
    caption.textContent = choices[select.selectedIndex]?.text || "—";
    trigger.setAttribute("aria-label", label + " " + caption.textContent);
    trigger.disabled = select.disabled || !options.some(option => !option.disabled);
    options.forEach((option, index) => option.setAttribute("aria-selected", String(index === select.selectedIndex)));
  }

  function open() {
    list.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    (options[select.selectedIndex] || options.find(option => !option.disabled))?.focus();
  }

  trigger.addEventListener("click", () => list.hidden ? open() : close(true));
  document.addEventListener("pointerdown", event => { if (!wrap.contains(event.target)) close(); });
  wrap.addEventListener("focusout", event => { if (!wrap.contains(event.relatedTarget)) close(); });
  wrap.addEventListener("keydown", event => {
    if (event.key === "Escape" && !list.hidden) {
      event.preventDefault();
      close(true);
      return;
    }
    if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    if (list.hidden) {
      open();
      return;
    }
    const available = options.filter(option => !option.disabled);
    const index = available.indexOf(document.activeElement);
    const last = available.length - 1;
    const next = { ArrowUp: Math.max(0, index - 1), ArrowDown: Math.min(last, index + 1), Home: 0, End: last }[event.key];
    available[next]?.focus();
  });
  dropdowns.set(select, sync);
  sync();
}

function syncDropdown(select) {
  dropdowns.get(select)?.();
}

function timeText(value) {
  return value ? value.slice(0, 19).replace("T", " ") : "—";
}

function cell(row, value) {
  const node = document.createElement("td");
  node.textContent = value;
  row.append(node);
  return node;
}

function sideCell(row, side) {
  const badge = document.createElement("span");
  badge.className = side === "LONG" ? "side long" : "side short";
  badge.textContent = side === "LONG" ? "多" : side === "SHORT" ? "空" : "—";
  cell(row, "").append(badge);
}

function table(id, data, width, placeholder, render) {
  const rows = document.createDocumentFragment();
  for (const item of data) {
    const row = document.createElement("tr");
    render(row, item);
    rows.append(row);
  }
  if (!data.length) {
    const row = document.createElement("tr");
    const placeholderCell = cell(row, placeholder);
    placeholderCell.colSpan = width;
    placeholderCell.className = "empty";
    rows.append(row);
  }
  byId(id).replaceChildren(rows);
}

function status(text, live = false) {
  const node = byId("status");
  if (node.textContent !== text) node.textContent = text;
  node.classList.toggle("live", live);
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function canvasContext(canvas) {
  const { width, height } = canvas.getBoundingClientRect();
  const scale = window.devicePixelRatio || 1;
  const pixelWidth = Math.round(width * scale);
  const pixelHeight = Math.round(height * scale);
  if (canvas.width !== pixelWidth) canvas.width = pixelWidth;
  if (canvas.height !== pixelHeight) canvas.height = pixelHeight;
  const ctx = canvas.getContext("2d");
  if (ctx) {
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    ctx.clearRect(0, 0, width, height);
  }
  return [ctx, width, height];
}

function drawCurve() {
  if (!snapshot) return;
  const canvas = byId("curve");
  const [ctx, width, height] = canvasContext(canvas);
  if (!ctx || width < 80) return;
  const records = new Map(snapshot.ledger.map((row) => [row.day, row]));
  const today = Date.parse(snapshot.updated.slice(0, 10) + "T00:00:00Z");
  let total = 0;
  let trades = 0;
  const points = Array.from({ length: period }, (_, i) => {
    const day = new Date(today - (period - 1 - i) * dayMs).toISOString().slice(0, 10);
    const record = records.get(day);
    total += record?.pnl ?? 0;
    trades += record?.trades ?? 0;
    return { day, total, pnl: record?.pnl ?? 0, count: record?.trades ?? 0 };
  });
  byId("curve-empty").hidden = !!trades;
  byId("curve-empty").textContent = snapshot.view === "mainnet" ? "实盘成交账本未接入" : "该区间暂无平仓";
  byId("curve-summary").textContent = trades ? (period + " 天 · " + trades + " 笔主平仓 · " + pnlText(total)) :
    snapshot.view === "mainnet" ? "实盘成交账本未接入" : snapshot.ledger_ready ? "0 笔主平仓" : "暂时无法读取账本";
  canvas.setAttribute("aria-label", byId("curve-summary").textContent);
  if (!trades) {
    curveGeometry = null;
    byId("curve-tip").hidden = true;
    return;
  }

  const values = [0, ...points.map((p) => p.total)];
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const padding = Math.max(0.1, (hi - lo) * 0.15);
  const left = 50, right = width - 15, top = 13, bottom = height - 35;
  const y = (value) => bottom - (value - lo + padding) * (bottom - top) / (hi - lo + 2 * padding);
  const dx = (right - left) / period;
  curveGeometry = { left, dx, length: points.length };
  ctx.font = "12px system-ui";
  ctx.fillStyle = "#68647b";
  for (const level of new Set([lo, 0, hi])) {
    ctx.strokeStyle = level === 0 ? "#b3a7bd" : "#e5dfe8";
    ctx.beginPath();
    ctx.moveTo(left, y(level));
    ctx.lineTo(right, y(level));
    ctx.stroke();
    ctx.fillText(numberText(level, pnlFormat), 1, y(level) + 4);
  }
  ctx.beginPath();
  ctx.moveTo(left, y(0));
  points.forEach((p, i) => ctx.lineTo(left + (i + 1) * dx, y(p.total)));
  ctx.strokeStyle = "#653dcc";
  ctx.lineWidth = 2.4;
  ctx.stroke();
  ctx.lineTo(right, y(0));
  ctx.closePath();
  ctx.fillStyle = "rgba(101, 61, 204, 0.12)";
  ctx.fill();
  ctx.fillStyle = "#68647b";
  ctx.fillText(points[0].day.slice(5), left, height - 11);
  const end = points.at(-1).day.slice(5);
  ctx.fillText(end, right - ctx.measureText(end).width, height - 11);
  const tip = byId("curve-tip");
  const point = points[curveIndex];
  tip.hidden = !point;
  if (point) {
    const x = left + (curveIndex + 1) * dx;
    ctx.strokeStyle = "#89769f";
    ctx.lineWidth = 1;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(x, top);
    ctx.lineTo(x, bottom);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#653dcc";
    ctx.beginPath();
    ctx.arc(x, y(point.total), 4, 0, 2 * Math.PI);
    ctx.fill();
    tip.textContent = point.day + "｜累计 " + pnlText(point.total) +
      "｜当日 " + pnlText(point.pnl) + "｜" + point.count + " 笔";
    tip.style.left = Math.max(4, Math.min(x + 10, width - tip.offsetWidth - 5)) + "px";
  }
}

function exposures(rows) {
  const box = byId("exposure");
  const ordered = [...rows].sort((a, b) => Math.abs(b.estimated_pnl) - Math.abs(a.estimated_pnl));
  const max = Math.max(1, ...ordered.map((p) => Math.abs(p.estimated_pnl)));
  box.replaceChildren();
  if (!rows.length) box.append(element("p", "当前空仓", "muted"));
  for (const pos of ordered) {
    const row = element("div", "", "exposure-row");
    const canvas = element("canvas", "", "bar");
    canvas.setAttribute("aria-hidden", "true");
    const pnl = element("span");
    setPnl(pnl, pos.estimated_pnl);
    row.append(element("strong", pos.symbol), canvas, pnl);
    box.append(row);
    const [ctx, width, height] = canvasContext(canvas);
    if (!ctx) continue;
    ctx.fillStyle = "#eae0e3";
    ctx.fillRect(0, 4, width, height - 8);
    const length = (pos.estimated_pnl || 0) * width / (max * 2);
    ctx.fillStyle = length > 0 ? "#2a9d7b" : "#d45b71";
    ctx.fillRect(width / 2 + Math.min(0, length), 2, Math.abs(length), height - 4);
    ctx.fillStyle = "#968794";
    ctx.fillRect(width / 2, 0, 1, height);
  }
}

function timestamp(ms) {
  return Number.isFinite(ms) ? dateTime.format(ms) : "—";
}

function storyNode(title, url) {
  try {
    const parsed = new URL(url);
    if (["https:", "http:"].includes(parsed.protocol)) {
      const link = element("a", title, "story");
      link.href = parsed.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      return link;
    }
  } catch {}
  return element("span", title, "story");
}

function updatePanel(id, rows, empty, create, placeholder) {
  const version = JSON.stringify([rows, empty]);
  if (panelVersions.get(id) === version) return;
  panelVersions.set(id, version);
  byId(id).replaceChildren(...(rows.length ? rows.map(create) : [element(placeholder, empty, "muted")]));
}

const auditGateLabels = {
  timely_confirmed: "及时且已确认", timely_unconfirmed: "及时，证据待确认",
  late_news: "消息到达过晚", market_only: "行情异动，仅观察",
  unmatched: "未识别到事件与标的", invalid_timing: "发布时间无效",
};
let newsAudit;
let auditLimit = 12;

function auditDelay(ms) {
  if (!Number.isFinite(ms)) return "—";
  const seconds = Math.floor(ms / 1000);
  return seconds >= 60 ? Math.floor(seconds / 60) + " 分 " + seconds % 60 + " 秒" : seconds + " 秒";
}

function renderAuditItems() {
  if (!newsAudit) return;
  const gate = byId("news-audit-filter").value;
  const items = newsAudit.headlines.slice().reverse().filter(item =>
    !gate || item.gate === gate || item.targets.some(target => target.gate === gate));
  byId("news-audit-more").hidden = items.length <= auditLimit;
  updatePanel("news-audit-items", items.slice(0, auditLimit), "这一类暂无记录", (item) => {
    const row = element("li");
    row.append(storyNode(item.headline, item.url), element("p",
      item.source + " · " + timestamp(item.observed_ms) + " 到站 · 延迟 " + auditDelay(item.delay_ms), "meta"));
    const targets = gate ? item.targets.filter(target => target.gate === gate) : item.targets;
    for (const target of targets) {
      const model = { wait: "AI 建议等待", skip: "AI 建议跳过", long: "AI 建议做多", short: "AI 建议做空" }[target.action];
      const recorded = {
        catalog_unavailable: "合约目录不可用", no_testnet_contract: "测试网无合约",
        model_error: "分析失败", model_retrying: "等待模型重试",
        stale_decision: "判断超时", needs_confirmation: "等待核验证据",
        no_quote: "盘口报价缺失", wide_spread: "盘口价差过宽", thin_book: "可成交数量不足",
        testnet_queued: "已排队", testnet_expired: "下单时窗已过",
        testnet_open: "已成交", testnet_closed: "已平仓", testnet_rejected: "测试网未成交",
      }[target.recorded_status];
      const state = model || (target.model_started ? "有分析记录" : target.indexed ? "未作为 AI 证据" : "未写入事件库");
      row.append(element("p", [target.symbol, auditGateLabels[target.gate], state, recorded].filter(Boolean).join(" · "), "meta"));
    }
    if (item.gate) row.append(element("p", auditGateLabels[item.gate], "meta"));
    return row;
  }, "li");
}

function renderNewsAudit(data) {
  const headline = data.counts;
  const model = data.recorded_model;
  const orders = data.recorded_testnet;
  const stages = [
    ["到站快讯", headline.headlines, "条"],
    ["识别事件与标的", headline.recognized_headlines, "条"],
    ["启动 AI 分析", model.started, "次"],
    ["通过核验并排队", orders.queued, "笔"],
    ["测试网成交", orders.filled, "笔"],
  ];
  updatePanel("news-audit-stages", stages, "", ([label, total, unit]) => {
    const tile = element("div");
    tile.append(element("dt", label), element("dd", (total || 0) + " " + unit));
    return tile;
  }, "div");
  const note = "截至 " + timestamp(Date.parse(data.until)) + " · 识别按实际到站时间回放，分析和成交取自账本。";
  byId("news-audit-status").textContent = note;
  updatePanel("news-audit-sources", Object.entries(data.by_source).sort(([a], [b]) => a.localeCompare(b)),
    "", ([source, record]) => {
      const row = element("tr");
      row.append(element("th", source), element("td", (record.within_window || 0) + " / " + (record.timed || 0)),
        element("td", auditDelay(record.p50_ms)), element("td", auditDelay(record.p90_ms)));
      row.firstChild.scope = "row";
      return row;
    }, "tr");
  renderAuditItems();
}

async function refreshNewsAudit() {
  try {
    const response = await fetch("/api/news-audit", { signal: AbortSignal.timeout(4500) });
    if (!response.ok) throw new Error("news audit unavailable");
    newsAudit = await response.json();
    if (marketView !== "mainnet") renderNewsAudit(newsAudit);
  } catch {
    if (marketView !== "mainnet") byId("news-audit-status").textContent = newsAudit ? "回放更新中断 · 保留上次结果" : "暂时无法读取回放";
  } finally {
    setTimeout(refreshNewsAudit, 60_000);
  }
}

const rankPercentage = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2, minimumFractionDigits: 2, signDisplay: "exceptZero" });
const rankVolume = new Intl.NumberFormat("zh-CN", { notation: "compact", maximumFractionDigits: 2 });

function renderMarketRanking(ranking, signals = []) {
  const rows = ranking?.rows || [];
  const stale = ranking && Date.now() - ranking.checked_ms > 35_000;
  const window = ranking?.window_minutes === 5 ? "按 5 分钟涨跌幅绝对值排名" : "短时预热中 · 暂按 24 小时涨跌幅排名";
  byId("market-ranking-mode").textContent = !ranking ? "等待主网行情" : stale ? "行情更新中断 · 显示上次排名" : window;
  byId("market-ranking-time").textContent = ranking ? timestamp(ranking.checked_ms) : "";
  const key = "market-ranking-body";
  const tagged = new Set(signals.map(item => item.symbol));
  const version = JSON.stringify([rows, [...tagged].sort()]);
  if (panelVersions.get(key) === version) return;
  panelVersions.set(key, version);
  if (!rows.length) {
    const row = element("tr");
    const cell = element("td", "暂无可排名的行情", "empty");
    cell.colSpan = 8;
    row.append(cell);
    byId(key).replaceChildren(row);
    return;
  }
  const percent = value => element("td", Number.isFinite(value) ? rankPercentage.format(value) + "%" : "—",
    value > 0 ? "positive" : value < 0 ? "negative" : "");
  byId(key).replaceChildren(...rows.map((item, index) => {
    const row = element("tr");
    const contract = element("th");
    const label = element("span", item.symbol, "trade-symbol");
    if (tagged.has(item.symbol)) label.append(element("span", "有信号", "trade-tag trade-tag-scan"));
    contract.append(label);
    contract.scope = "row";
    const group = { PERPETUAL: "加密", TRADIFI_PERPETUAL: "传统资产" }[item.contract_type] || "类型待确认";
    const amount = Number.isFinite(item.quote_volume_24h) ? rankVolume.format(item.quote_volume_24h) + " U" : "—";
    row.append(element("td", String(index + 1)), contract, element("td", group), element("td", numberText(item.last_price)),
      percent(item.change_5m), percent(item.change_15m), percent(item.change_24h), element("td", amount));
    return row;
  }));
}

function renderMoverStudies(scan, liveView) {
  function amount(id, value, signed = false) {
    const node = byId(id);
    node.textContent = numberText(value, signed ? pnlFormat : studyAmountFormat);
    node.classList.toggle("positive", signed && value > 0);
    node.classList.toggle("negative", signed && value < 0);
  }
  const horizons = new Map((scan?.exit_comparison || []).map(row => [String(row.minutes), row]));
  byId("market-exit-shadow").hidden = !liveView && !horizons.size;
  if (liveView) {
    byId("exit-study-samples").textContent = "实盘暂无执行样本";
    for (const minutes of ["30", "60", "120"]) amount("exit-" + minutes, null);
  }
  if (horizons.size) {
    byId("exit-study-samples").textContent = "今日估算净盈亏 · " + horizons.values().next().value.samples + " 笔 · USDT";
    for (const minutes of ["30", "60", "120"]) amount("exit-" + minutes, horizons.get(minutes)?.pnl, true);
  }
  const protection = scan?.profit_protection;
  byId("market-profit-shadow").hidden = !liveView && !protection;
  if (liveView) {
    byId("profit-study-samples").textContent = "实盘暂无执行样本";
    for (const id of ["base", "trail"]) for (const field of ["net", "giveback", "drawdown"]) {
      amount("profit-" + id + "-" + field, null);
    }
  }
  if (protection) {
    byId("profit-study-samples").textContent = "今日影子回放 · " + protection.samples + " 笔 · USDT";
    for (const [id, rule] of [["base", protection.baseline], ["trail", protection.trailing]]) {
      amount("profit-" + id + "-net", rule.net_usdt, true);
      amount("profit-" + id + "-giveback", rule.average_giveback_usdt);
      amount("profit-" + id + "-drawdown", rule.max_drawdown_usdt);
    }
  }
}

function renderMarketScan(scan, liveView) {
  const health = scan?.health;
  const live = health?.status === "live" && Date.now() - health.checked_ms < 150_000;
  byId("market-scan-state").textContent = live
    ? "监测 " + health.universe + " 个合约 · 详细订阅 " + health.subscriptions + " 个"
    : health?.status === "disabled" ? "扫描已关闭" : "等待行情或重新连接";
  renderMoverStudies(scan, liveView);
  table("market-fast-rows", scan?.fast_entry || [], 4, "等待成对样本", (row, item) => {
    cell(row, item.method === "confirm" ? "15 秒内确认" : "30 秒内回踩收回");
    cell(row, item.entries + " / " + item.paired);
    setPnl(cell(row, ""), item.immediate);
    setPnl(cell(row, ""), item.alternative);
  });
  const states = {
    detected: "待分析", wait: "AI 建议等待", skip: "AI 跳过", model_error: "AI 分析异常",
    checking_book: "核对盘口", stale_decision: "入场过期", no_quote: "测试网报价缺失",
    wide_spread: "价差过宽", thin_book: "盘口不足", testnet_price_deviation: "测试网价格偏离",
    testnet_queued: "已提交执行队列", testnet_order_pending: "委托待对账",
    testnet_open: "已成交 · 待保护", testnet_protected: "持仓保护已确认",
    testnet_closing: "退出待确认", testnet_closed: "已平仓", testnet_rejected: "订单未成交",
    testnet_capacity: "共享仓位已满", testnet_position_conflict: "同币已有仓位",
    no_testnet_contract: "测试网未开放", testnet_expired: "队列已过期",
    market_not_regular: "底层市场时段不符", schedule_unavailable: "缺少交易时段",
    corporate_action_blackout: "公司行为窗口", analysis_budget: "本轮分析额度已用完",
    low_entry_volume: "成交额未达开仓门槛", mainnet_observation: "实盘盘口观察",
    testnet_quantity: "不符合交易精度", testnet_setup_failed: "保证金或杠杆设置失败",
    testnet_disabled: "测试网委托关闭", expired_or_duplicate: "委托超时或已处理",
  };
  updatePanel("market-scan-signals", scan?.signals || [], liveView ? "实盘仅观察 · 自动开仓关闭" : "等待已确认的异动", item => {
    const row = element("article");
    const title = element("div", "", "signal-head");
    title.append(element("strong", item.symbol), element("time", timestamp(item.detected_ms)));
    const labels = element("div", "", "mover-labels");
    labels.append(element("span", item.setup === "rebound" ? "急跌反弹" : "放量突破", "mover-pill mover-setup"),
      element("span", states[item.status] || item.status, "mover-pill mover-status"));
    row.append(title, labels);
    if (item.reason) row.append(element("p", item.reason, "meta"));
    if (item.mainnet_book) {
      const book = item.mainnet_book;
      const side = item.action === "long" ? "做多观察" : "做空观察";
      const entry = book.quote
        ? " · 价差 " + numberText(book.spread_bps) + " bps · 最优档 " + numberText(book.top_depth_usdt) + " U"
        : " · 暂无有效报价";
      row.append(element("p", side + entry, "meta"));
      for (const [minutes, values] of Object.entries(item.paired || {})) {
        row.append(element("p", minutes + " 分钟估算 · 实盘 " + pnlText(values.mainnet_net_usdt) +
          " / 测试网 " + pnlText(values.testnet_net_usdt), "meta"));
      }
    }
    const quoteLabels = {connect_timeout: "连接测试网超时", connection_error: "测试网连接错误",
      stale: "收到过期报价", invalid: "收到无效盘口", close: "报价流提前关闭", no_updates: "已连接，窗口内无报价更新"};
    if (item.status === "no_quote" && item.quote_status) {
      row.append(element("p", quoteLabels[item.quote_status] || "未取得有效报价", "meta"));
    }
    const outcomes = Object.entries(JSON.parse(item.markouts_json || "{}")).filter(([, value]) => value !== null);
    if (outcomes.length) {
      const metrics = element("div", "", "mover-markouts");
      metrics.setAttribute("aria-label", "主网信号后涨跌");
      for (const [horizon, value] of outcomes) {
        const tone = value > 0 ? "positive" : value < 0 ? "negative" : "";
        const metric = element("span", "", "mover-markout");
        metric.append(element("span", horizon + " 分"), element("b", numberText(value, pnlFormat) + "%", tone));
        metrics.append(metric);
      }
      row.append(metrics);
    }
    return row;
  }, "p");
}

function researchPanels(data) {
  const live = data.view === "mainnet";
  byId("news-execution-note").textContent = live ? "实盘仅观察公开资讯，新闻自动开仓关闭。" : "新闻 AI 入场建议与币安测试网成交结果。";
  byId("event-observation-note").textContent = live ? "从公开快讯识别交易对。" : "从快讯识别交易对，记录测试网盘口观察结果。";
  byId("news-audit-title").textContent = live ? "今日开仓漏斗 · 实盘只读" : "今日开仓漏斗";
  byId("news-audit-stages").hidden = live;
  byId("news-audit-details").hidden = live;
  if (live) byId("news-audit-status").textContent = "实盘未启用策略开仓";
  else if (newsAudit) renderNewsAudit(newsAudit);
  renderMarketScan(data.market_scan, live);
  const filter = byId("news-source");
  const feeds = data.news_by_source || {};
  const sources = Object.keys(feeds).sort();
  if (filter.dataset.sources !== JSON.stringify(sources)) {
    const prev = filter.value;
    filter.replaceChildren(new Option("全部来源", ""), ...sources.map((name) => new Option(name, name)));
    if (sources.includes(prev)) filter.value = prev;
    filter.dataset.sources = JSON.stringify(sources);
    syncDropdown(filter);
  }
  const visibleNews = filter.value ? feeds[filter.value] || [] : data.news;
  updatePanel("news", visibleNews, "暂无采集快讯", (item) => {
    const row = element("li");
    const lag = Number.isFinite(item.published_ms) ? Math.round((item.observed_ms - item.published_ms) / 1000) : null;
    const timing = lag !== null && lag >= 0 ? " · " + (lag < 60 ? lag + " 秒" :
      Math.floor(lag / 60) + " 分 " + lag % 60 + " 秒") : "";
    row.append(storyNode(item.title, item.url),
      element("p", item.source + " · " + (item.source === "Equation News" ? "收录 " : "发布 ") + (Number.isFinite(item.published_ms) ? timestamp(item.published_ms) : item.published) +
        " · 收到 " + timestamp(item.observed_ms) + timing, "meta"));
    return row;
  }, "li");
  updatePanel("rsi-opens", data.rsi_opens || [], "暂无 RSI 开仓账本记录", (item) => {
    const row = element("article");
    const header = element("div", "", "signal-head");
    header.append(element("strong", item.symbol + (item.side === "SHORT" ? " · 开空" : " · 开多")),
      element("time", timestamp(item.opened_ms)));
    const status = { pending: "等待影子分析", missing: "未匹配到影子结果", complete: "分析完成",
      no_news: "无可用时效新闻", model_error: "模型结果异常" }[item.status];
    const picks = element("div", "", "actions");
    picks.append(element("span", status, "pill"));
    for (const [label, result] of [["纯行情", item.market], ["加新闻", item.with_news]]) {
      if (result?.status === "ok") picks.append(element("span", label + " · " +
        (actions[result.action] || "已分析"), "pill"));
    }
    row.append(header, picks, element("p",
      (item.exact ? "信号已关联" : "按开仓小时推算信号") + " · " + timestamp(item.signal_ms), "meta"));
    return row;
  }, "p");
  updatePanel("shadow", data.shadow, "暂无 RSI 影子记录", (item) => {
    const row = element("article");
    const head = element("div", "", "signal-head");
    head.append(element("strong", item.symbol + (item.side === "SHORT" ? " · 开空信号" : " · 开多信号")),
      element("time", timestamp(item.signal_ms)));
    const picks = element("div", "", "actions");
    const details = element("details");
    details.append(element("summary", "分析依据"));
    for (const [name, result] of [["纯行情", item.market], ["加新闻", item.with_news]]) {
      const label = result?.status === "no_news" ? "无新闻" : result ? actions[result.action] || "不可用" : "待处理";
      picks.append(element("span", name + " · " + label, "pill"));
      if (result?.reason) details.append(element("p", name + " · " + result.reason));
    }
    let summary = "RSI " + numberText(item.rsi, pnlFormat) + " · " + item.news_count + " 条新闻";
    if (item.next?.close) summary += " · 下一小时收盘 " + numberText(item.next.close);
    row.append(head, element("p", summary, "meta"), picks);
    if (details.childElementCount > 1) row.append(details);
    return row;
  }, "p");
  const grouped = new Map();
  for (const item of data.events) {
    if (item.quote_status === "invalid_ticker") continue;
    const key = item.event_key + "|" + item.stage;
    const existing = grouped.get(key);
    const first = existing && existing.observed_ms < item.observed_ms ? existing : item;
    grouped.set(key, { ...first, count: (existing?.count ?? 0) + 1 });
  }
  const events = [...grouped.values()].sort((a, b) => b.observed_ms - a.observed_ms);
  updatePanel("events", events, "暂无动态事件记录", (item) => {
    const row = element("li");
    const stage = { watch: "待跟踪", reported: "媒体报道", confirmed: "已确认" }[item.stage] || item.stage;
    row.append(element("strong", item.symbol + " · " + stage + " · " + item.title),
      element("p", item.source + " · 发布 " + timestamp(item.published_ms) + " · 收到 " +
        timestamp(item.observed_ms) + (item.count > 1 ? " · " + item.count + " 条同阶段报道" : ""), "meta"));
    const quoteStatus = {
      watch: "等待后续确认", pending: "等待盘口", monitoring: "观察中", complete: "盘口观察完成",
      incomplete: "盘口观察不完整", no_testnet_contract: "测试网无可交易合约",
      late_news: "消息到达已晚", expired: "错过初始盘口", no_quote: "未获取有效买卖报价",
    }[item.quote_status];
    if (quoteStatus) row.append(element("p", quoteStatus, "meta"));
    if (item.book) {
      const horizon = item.book.horizons;
      const samples = [60, 300, 900].map((s) => horizon[s] ?
        (s / 60 + " 分钟 · 多 " + numberText(horizon[s].long_pct, pnlFormat) + "% / 空 " +
          numberText(horizon[s].short_pct, pnlFormat) + "%") : (s / 60 + " 分钟 · 暂无"));
      row.append(element("p", "首笔买卖价 " + numberText(item.book.entry.bid) + " / " +
        numberText(item.book.entry.ask) + " · 价差 " + numberText(item.book.spread_bps) + " bps", "meta"),
        element("p", samples.join(" · "), "meta"));
    }
    return row;
  }, "li");
  const account = data.news_model_account;
  const accountLabel = { available: "DeepSeek API 账户可用", unavailable: "DeepSeek API 账户不可用",
    check_failed: "DeepSeek API 账户检查失败", unsupported: "当前服务商未提供账户检查",
    stale: "API 账户状态已过期" }[account?.status] || "等待 API 账户检查";
  const accountText = account?.checked_ms ? accountLabel + " · 检查于 " + timestamp(account.checked_ms) : accountLabel;
  const accountNode = byId("news-model-account");
  if (accountNode.textContent !== accountText) accountNode.textContent = accountText;
  const { push, replay, rest } = data.benzinga || {};
  const transportParts = [];
  if (push?.last_article_ms) transportParts.push("最近推送 " + timestamp(push.last_article_ms));
  else if (push?.last_heartbeat_ms) transportParts.push("心跳 " + timestamp(push.last_heartbeat_ms) + " · 尚无新闻推送");
  if (push?.status?.startsWith("HTTP ")) transportParts.push("推送 " + push.status);
  if (replay?.last_article_ms) transportParts.push("最近回放 " + timestamp(replay.last_article_ms));
  if (rest?.status === "ok") transportParts.push("REST 补采检查 " + timestamp(rest.last_ok_ms));
  else if (rest) transportParts.push("REST 补采异常" + (rest.status.startsWith("HTTP ") ? " · " + rest.status : ""));
  byId("benzinga-transport").textContent = transportParts.length
    ? "Benzinga · " + transportParts.join(" · ") : "等待 Benzinga 采集状态";
  const acceptance = data.news_acceptance;
  const phase = {
    waiting: "等待首笔自然信号", pending: "首笔信号已进入测试网执行队列",
    filled: "首笔已成交，等待平仓", closing: "首笔等待平仓确认",
    reconciling: "首笔已平仓，等待账本对账", verified: "首笔已成交、平仓并入账",
  }[acceptance?.status];
  const acceptanceText = live ? "实盘新闻执行关闭" : phase
    ? "新闻测试网 · " + phase + (acceptance.symbol ? " · " + acceptance.symbol : "")
    : "等待新闻测试网验收状态";
  const acceptanceNode = byId("news-trade-acceptance");
  if (acceptanceNode.textContent !== acceptanceText) acceptanceNode.textContent = acceptanceText;
  updatePanel("news-entries", data.news_entries || [], "等待有足够时效的新事件", (item) => {
    const row = element("article");
    const head = element("div", "", "signal-head");
    head.append(element("strong", item.symbol), element("time", timestamp(item.decision_ms ?? item.started_ms)));
    const bias = { long: "做多", short: "做空", wait: "等待", skip: "跳过" }[item.action] ||
      (item.status === "model_error" ? "无结果" : "待分析");
    const stage = { watch: "线索", reported: "媒体报道", confirmed: "已确认" }[item.stage] || item.stage;
    const state = {
      testnet_queued: "等待交易进程", testnet_order_pending: "等待币安成交确认",
      testnet_open: "测试网持仓中", testnet_closed: "测试网已平仓", testnet_closing: "平仓待确认",
      testnet_expired: "下单时窗已过", testnet_capacity: "已达持仓上限",
      testnet_position_conflict: "存在同币持仓或持仓冲突", testnet_quantity: "数量不满足合约规则",
      testnet_setup_failed: "币安杠杆或保证金设置失败", testnet_rejected: "测试网订单未成交",
      testnet_disabled: "测试网新闻交易未启用", testnet_close_unverified: "等待平仓对账",
      queued: "等待筛选", market_only: "行情异动，仅观察", window_expired: "入场时窗已过",
      analyzing: "分析中", wait: "等新证据", skip: "AI 跳过", needs_confirmation: "证据待确认",
      late_news: "消息到达过晚", catalog_unavailable: "合约目录不可用", no_testnet_contract: "测试网无可交易合约",
      stale_decision: "判断窗口已过", checking_book: "核对盘口", no_quote: "未取得新报价",
      wide_spread: "价差过宽", thin_book: "盘口数量不足", duplicate_entry: "同一事件已有模拟",
      paper_capacity: "模拟仓位已满", paper_open: "模拟观察中", paper_closed: "模拟已结算",
      paper_incomplete: "盘口结果不完整", model_error: "本次分析失败", model_retrying: "等待模型重试", interrupted: "处理曾中断",
    }[item.status] || item.status;
    const picks = element("div", "", "actions");
    const result = item.order_id ? "测试网成交" : item.paper?.entry ? "已模拟开仓" :
      ["queued", "analyzing", "model_retrying", "checking_book", "testnet_queued", "testnet_order_pending"].includes(item.status) ? "待完成" : "未开仓";
    const verdict = item.observation_reason ? "规则观察" : "AI 建议 · " + bias;
    picks.append(element("span", verdict, "pill signal-verdict"),
      element("span", result + " · " + state, "pill"), element("span", stage, "pill"));
    row.append(head, picks);
    if (item.observation_reason) row.append(element("p", item.observation_reason, "meta"));
    if (item.reason) row.append(element("p",
      item.status === "model_error" && !item.model_error ? item.reason + " · 历史记录无 HTTP 状态" : item.reason, "meta"));
    if (item.model_error) {
      const error = item.model_error;
      const code = error.http_status ? "HTTP " + error.http_status : error.kind;
      const detail = (item.status === "model_retrying" || item.status === "model_error" ? "模型请求" : "此前请求") +
        " · 第 " + error.attempt + " 次 · " + code +
        (item.status === "model_retrying" ? " · 下次 " + timestamp(error.next_retry_ms) : "");
      row.append(element("p", detail, "meta"));
    }
    if (item.order_id) row.append(element("p", "订单 " + item.order_id + " · 成交量 " +
      numberText(item.quantity) + " · 均价 " + numberText(item.entry_price), "meta"));
    const entry = item.paper?.entry;
    const book = entry?.quote || item.gate;
    if (book) {
      const text = "买一 / 卖一 " + numberText(book.bid) + " / " + numberText(book.ask) +
        (entry ? " · 模拟入场 " + numberText(entry.price) + " · 名义 " + numberText(entry.notional_usdt) + " USDT" : "");
      row.append(element("p", text, "meta"));
    }
    if (item.paper) {
      const outcome = [60, 300, 900].map(s => {
        const value = item.paper.outcomes?.[s];
        return s / 60 + " 分钟 " + (value?.status === "ok" ? pnlText(value.net_usdt) :
          value ? "缺有效报价" : "待观察");
      });
      row.append(element("p", "估算净盈亏 · " + outcome.join(" · "), "meta"));
      const exit = item.paper.outcomes?.[900];
      if (exit?.status === "ok") row.append(element("p", "15 分钟成本 · 手续费 " +
        numberText(exit.fee_usdt) + " · 滑点 " + numberText(exit.slippage_usdt) + " USDT", "meta"));
    }
    if (item.evidence.length) {
      const details = element("details");
      details.append(element("summary", "查看原始新闻"));
      for (const source of item.evidence) {
        details.append(storyNode(source.source + " · " + source.title, source.url));
      }
      row.append(details);
    }
    return row;
  }, "p");
}

const tradeTags = { market_scan: ["异动", "scan"], rsi: ["RSI", "rsi"], news_trend: ["新闻", "news"] };
const COLLAPSED_CLOSES = 8;
let showAllCloses = false;

function tradeSymbol(row, item) {
  const node = cell(row, "");
  const label = element("span", item.symbol, "trade-symbol");
  const tag = tradeTags[item.regime];
  if (tag) label.append(element("span", tag[0], "trade-tag trade-tag-" + tag[1]));
  node.append(label);
}

function renderMarketRealized(stats) {
  const month = byId("market-realized-month");
  month.dateTime = stats?.month || "";
  month.textContent = stats?.month || "";
  setPnl(byId("market-realized-today"), stats?.today_pnl);
  setPnl(byId("market-realized-total"), stats?.month_pnl);
  const version = JSON.stringify(stats ?? null);
  if (panelVersions.get("market-realized") === version) return;
  panelVersions.set("market-realized", version);
  table("market-realized-days", stats?.days || [], 3, stats ? "本月暂无异动平仓" : "暂时无法读取账本", (row, item) => {
    cell(row, item.day);
    cell(row, String(item.trades));
    setPnl(cell(row, ""), item.pnl);
  });
}

function renderClosed(data) {
  const toggle = byId("closed-toggle");
  const total = data.closed.length;
  toggle.hidden = total <= COLLAPSED_CLOSES;
  toggle.textContent = showAllCloses ? "收起" : "全部 " + total + " 笔";
  toggle.setAttribute("aria-expanded", String(showAllCloses));
  const visible = showAllCloses ? data.closed : data.closed.slice(0, COLLAPSED_CLOSES);
  const status = data.view === "mainnet" ? "实盘成交账本未接入" : data.ledger_ready ? "暂无平仓记录" : "暂时无法读取平仓账本";
  const version = JSON.stringify([visible, status]);
  if (panelVersions.get("closed") === version) return;
  panelVersions.set("closed", version);
  table("closed", visible, 5, status, (row, item) => {
    tradeSymbol(row, item);
    sideCell(row, item.direction);
    const fullTime = timeText(item.close_ts);
    cell(row, fullTime.length > 10 ? fullTime.slice(5) : fullTime).title = fullTime;
    const reason = Object.hasOwn(reasons, item.close_reason) ? reasons[item.close_reason] : (item.close_reason || "—");
    cell(row, reason === "news_15m" ? "15 分钟到期" : reason);
    setPnl(cell(row, ""), item.pnl_usdt);
  });
}

function renderOps(data) {
  const ops = data.ops_health;
  const live = data.view === "mainnet";
  if (data.loading) return renderOpsCards([["数据", "正在读取快照", "", "warn"]], []);
  if (live) {
    const account = data.account?.account;
    const [accountState, accountFresh] = mainnetAccountState(account, data.checked_ms, 90000);
    const model = data.news_model_account;
    const rank = data.market_ranking;
    const rankFresh = rank?.rows.length && Date.now() - rank.checked_ms <= 35_000;
    const lines = [
      ["币安行情", data.fresh ? "主网行情在线" : "主网行情待恢复", "", data.fresh ? "good" : "warn"],
      ["开仓模式", "只读 · 自动开仓关闭", "", "good"],
      ["AI 模型", model?.status === "available" ? "账户可用" : "可用性待确认", "共用资讯服务", model?.status === "available" ? "good" : "warn"],
      ["异动行情", rankFresh ? "实时更新" : "等待有效排名", "币安主网公开行情", rankFresh ? "good" : "warn"],
      ["新闻采集", "共用公开快讯", "", "good"],
      ["实盘账户", accountFresh ? "账户快照正常" : "账户快照待确认", accountState, accountFresh ? "good" : "warn"],
    ];
    const events = account?.error ? [{channel:"实盘账户",label:"账户快照更新失败",at_ms:account.checked_ms}] : [];
    return renderOpsCards(lines, events);
  }
  if (!ops) return renderOpsCards([], []);
  const lines = [];
  const add = (name, label, detail, tone = "good") => lines.push([name, label, detail, tone]);
  const rest = ops.rest;
  const timing = rest.until_ms ? "预计至 " + timestamp(rest.until_ms) : "";
  if (rest.status === "limited") add("币安 REST", "限流封禁中", timing, "bad");
  else if (rest.status === "recovering") add("币安 REST", "解封确认中", timing, "warn");
  else if (rest.status === "clear") add("币安 REST", "限流闸门未触发", "");
  else add("币安 REST", "限流状态未知", "", "warn");

  const count = data.positions.length;
  const capacity = data.capacity;
  const use = Number.isFinite(capacity) ? count + " / " + capacity + " 仓" : count + " 仓";
  const pending = ops.orders_pending > 0 ? " · " + ops.orders_pending + " 笔待处理" : "";
  if (!data.fresh) add("共享仓位", "待确认", use + " · 快照过期或未同步", "warn");
  else if (ops.pause_until_ms) add("共享仓位", "熔断暂停开仓", use + " · 至 " + timestamp(ops.pause_until_ms), "bad");
  else if (Number.isFinite(capacity) && count >= capacity) add("共享仓位", "已满", use + pending, "warn");
  else add("共享仓位", "有空位", use + pending);

  const model = data.news_model_account;
  const modelChecked = model?.checked_ms ? "检查于 " + timestamp(model.checked_ms) : "";
  const modelHttp = Number.isInteger(model?.http_status) ? "HTTP " + model.http_status : "";
  if (model?.status === "available") add("AI 模型", "账户可用", modelChecked);
  else if (model?.status === "unavailable") add("AI 模型", "账户不可用", [modelHttp, modelChecked].filter(Boolean).join(" · "), "bad");
  else if (model?.status === "check_failed") add("AI 模型", "账户检查失败", [modelHttp || "未收到有效响应", modelChecked].filter(Boolean).join(" · "), "warn");
  else add("AI 模型", model?.status === "stale" ? "状态过期" : "可用性待确认", modelChecked, "warn");

  const scan = data.market_scan?.health;
  const rank = data.market_ranking;
  if (scan?.status === "disabled") add("异动行情", "已关闭", "", "warn");
  else if (scan?.status === "live" && ops.checked_ms - scan.checked_ms < 150000 &&
           rank?.rows.length && ops.checked_ms - rank.checked_ms <= 35000) {
    add("异动行情", "实时更新", scan.universe + " 个合约 · " + scan.subscriptions + " 个详细订阅");
  } else {
    add("异动行情", "更新中断或预热", rank?.checked_ms ? "榜单 " + timestamp(rank.checked_ms) : "等待有效排名", "warn");
  }

  const sources = ops.news_sources;
  if (!data.ledger_ready) add("新闻采集", "状态读取失败", "", "warn");
  else if (sources.length) {
    const quota = sources.filter(source => source.status === "quota_exhausted");
    const retrying = sources.filter(source => source.status === "retrying");
    const errors = sources.filter(source => !["quota_exhausted", "retrying"].includes(source.status));
    const detail = [
      ...quota.map(source => source.source + "额度耗尽"),
      ...errors.map(source => source.source + "抓取失败"),
      ...retrying.map(source => source.source + "重试中"),
    ].join("、");
    const label = errors.length ? errors.length + " 个来源异常" : quota.length ? "来源额度耗尽" : "部分来源重试中";
    add("新闻采集", label, detail, "warn");
  } else {
    add("新闻采集", "暂无来源错误", "");
  }

  if (!data.fresh || !data.ledger_ready) add("交易监控", data.fresh ? "账本不可读" : "快照未就绪", "", "bad");
  else add("交易监控", "快照与账本正常", "");

  const events = [...ops.events, ...sources.map(source => ({
    at_ms: source.checked_ms, channel: source.source,
    label: source.error === "quota_exhausted" ? "调用额度受限" : "新闻抓取失败",
    detail: source.last_ok_ms ? "上次成功 " + timestamp(source.last_ok_ms) : "",
  }))].sort((a, b) => b.at_ms - a.at_ms);
  renderOpsCards(lines, events);
}

function renderOpsCards(lines, events) {
  const flags = lines.filter(item => item[3] !== "good").length;
  const message = flags ? flags + " 项需关注" : "当前无异常状态";
  if (byId("ops-status").textContent !== message) byId("ops-status").textContent = message;
  if (panelVersions.get("ops-cards") !== JSON.stringify(lines)) {
    panelVersions.set("ops-cards", JSON.stringify(lines));
    byId("ops-cards").replaceChildren(...lines.map(([name, label, detail, tone]) => {
      const card = element("article", "", "ops-card");
      card.append(element("p", name, "muted"), element("strong", label, "ops-" + tone));
      if (detail) card.append(element("small", detail, "muted"));
      return card;
    }));
  }

  const version = JSON.stringify(events);
  if (panelVersions.get("ops-events") === version) return;
  panelVersions.set("ops-events", version);
  byId("ops-count").textContent = events.length ? " · " + events.length + " 条" : "";
  byId("ops-events").replaceChildren(...(events.length ? events.map(event => {
    const row = element("li");
    row.append(element("span", [event.channel, event.symbol, event.label].filter(Boolean).join(" · ")),
      element("time", timestamp(event.at_ms), "muted"));
    if (event.detail) row.append(element("small", event.detail, "muted"));
    return row;
  }) : [element("li", "近期暂无异常记录", "muted")]));
}

function render(data) {
  const live = data.view === "mainnet";
  renderMarketRanking(data.market_ranking, data.market_scan?.signals);
  snapshot = data;
  renderOps(data);
  const count = data.positions.length;
  byId("testnet-venue").textContent = data.market + " · 只读 · 北京时区";
  byId("timestamp").textContent = timeText(data.updated);
  status(data.loading ? "正在读取快照" : live ? (data.fresh ? "主网行情在线" : "主网行情待恢复") :
    (data.fresh ? "快照正常" : data.counts_match ? "快照已过期" : "持仓同步中"), data.fresh);
  const accountKnown = data.account_available !== false;
  byId("position-count").textContent = accountKnown
    ? count + (Number.isFinite(data.capacity) ? " / " + data.capacity : " 笔") : "—";
  byId("daily-pnl-source").textContent = live ? "实盘成交账本未接入" : "RSI · 新闻 · 异动";
  byId("quote-label").textContent = live && data.quotes_delayed ? "主网收盘价 · 1 小时" : "1 小时 · 已收盘";
  const longs = data.positions.filter((row) => row.side === "LONG").length;
  const shorts = data.positions.filter((row) => row.side === "SHORT").length;
  byId("position-detail").textContent = accountKnown ? longs + " 多 · " + shorts + " 空" : "账户数据暂不可用";
  byId("open-summary").textContent = count ? ("共 " + count + " 笔") : "";
  setPnl(byId("floating-pnl"), data.estimated_pnl ?? data.partial_estimated_pnl);
  const priced = data.priced_positions ?? count;
  byId("floating-detail").textContent = live ? "币安实盘账户快照" : priced < count
    ? "仅计入 " + priced + " / " + count + " 笔 · 缺少有效数据"
    : "按持仓行情估算";
  setPnl(byId("daily-pnl"), data.daily_pnl);
  const showExposure = count > 0;
  byId("exposure").closest(".exposure").hidden = !showExposure;
  table("positions", data.positions, 7, accountKnown ? "当前空仓" : "账户数据暂不可用", (row, item) => {
    tradeSymbol(row, item);
    sideCell(row, item.side);
    cell(row, numberText(item.quantity));
    const entry = cell(row, numberText(item.entry_price));
    if (item.entry_source && item.entry_source !== "成交归因") {
      entry.append(element("small", item.entry_source));
    }
    const lastPrice = cell(row, numberText(item.last_price));
    if (item.last_price_source === "mark") lastPrice.title = "币安测试网标记价";
    setPnl(cell(row, ""), item.estimated_pnl);
    cell(row, timeText(item.entry_time));
  });
  renderAccountDetails(data.account, data.checked_ms, live);
  renderRsiComparison(data);
  renderClosed(data);
  renderMarketRealized(data.market_realized_pnl);
  drawCurve();
  if (showExposure) exposures(data.positions);
  researchPanels(data);
  window.dispatchEvent(new CustomEvent("morgan:snapshot", { detail: data }));
}

let marketView = "testnet";
let refreshController, refreshTimer;
const viewSnapshots = new Map();
const hourMs = 3600000;

function mainnetAccountState(group, now, maxAge) {
  const updated = group?.updated_ms;
  if (!Number.isFinite(updated) || group.data == null) return ["暂不可用", false];
  const fresh = !group.error && now - updated <= maxAge;
  return [timestamp(updated) + (fresh ? "" : " · 显示上次快照"), fresh];
}

function renderAccountDetails(groups, now, live) {
  const account = groups?.account;
  const [status] = mainnetAccountState(account, now, 90000);
  const accountData = account?.data;
  byId("mainnet-account-state").textContent = live ? status : "测试网余额快照未接入";
  byId("main-wallet").textContent = pnlText(accountData?.wallet_balance).replace(/^\+/, "");
  byId("main-available").textContent = pnlText(accountData?.available_balance).replace(/^\+/, "");
  setPnl(byId("main-unrealized"), accountData?.unrealized_pnl);
  byId("main-count").textContent = snapshot.account_available === false ? "—" : snapshot.positions.length + " 笔";
  const plain = groups?.orders;
  const conditional = groups?.algo_orders;
  const [plainStatus, plainFresh] = mainnetAccountState(plain, now, 160000);
  const [conditionalStatus, conditionalFresh] = mainnetAccountState(conditional, now, 160000);
  byId("main-order-state").textContent = live ? "普通 " + plainStatus + " · 条件 " + conditionalStatus : "测试网挂单快照未接入";
  const orders = [...(plain?.data ?? []), ...(conditional?.data ?? [])];
  const complete = plainFresh && conditionalFresh;
  byId("main-order-count").textContent = complete ? orders.length + " 笔" : "待确认";
  const version = JSON.stringify([orders, complete]);
  if (panelVersions.get("mainnet-account") === version) return;
  panelVersions.set("mainnet-account", version);
  const orderTypes = {LIMIT: "限价", MARKET: "市价", STOP: "止损限价", STOP_MARKET: "止损市价",
    TAKE_PROFIT: "止盈限价", TAKE_PROFIT_MARKET: "止盈市价", TRAILING_STOP_MARKET: "跟踪止损"};
  const orderStatus = {NEW: "待成交", PARTIALLY_FILLED: "部分成交", TRIGGERING: "触发中", TRIGGERED: "已触发"};
  table("main-orders", orders, 7, complete ? "当前无挂单" : "挂单状态待确认", (row, item) => {
    cell(row, item.symbol);
    cell(row, Object.hasOwn(orderTypes, item.type) ? orderTypes[item.type] : item.type);
    const tradeSide = item.side === "BUY" ? "买" : item.side === "SELL" ? "卖" : "—";
    const positionSide = item.position_side === "LONG" ? "多仓" : item.position_side === "SHORT" ? "空仓" : "";
    cell(row, positionSide ? tradeSide + " · " + positionSide : tradeSide);
    cell(row, numberText(item.quantity));
    cell(row, numberText(item.price > 0 ? item.price : null));
    cell(row, numberText(item.trigger_price > 0 ? item.trigger_price : null));
    cell(row, Object.hasOwn(orderStatus, item.status) ? orderStatus[item.status] : item.status);
  });
}

function renderRsiComparison(data) {
  const markets = data.markets || [];
  byId("mainnet-comparison-time").textContent = markets.length
    ? timestamp(data.latest_closed_ms + hourMs) + " 收盘" : "";
  const version = JSON.stringify([data.latest_closed_ms, markets]);
  if (panelVersions.get("mainnet-rows") !== version) {
    panelVersions.set("mainnet-rows", version);
    const rsi = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2});
    const signal = {LONG: "多", SHORT: "空"};
    table("mainnet-rows", markets, 5, "等待主网观察数据", (row, item) => {
      cell(row, item.symbol + "/USDT");
      cell(row, item.open_ms === data.latest_closed_ms ? numberText(item.close) : "—");
      cell(row, numberText(item.mainnet_rsi, rsi));
      cell(row, numberText(item.testnet_rsi, rsi));
      if (!Number.isFinite(item.mainnet_rsi) || !Number.isFinite(item.testnet_rsi)) {
        cell(row, "等待对照");
      } else if (item.mainnet_signal === item.testnet_signal) {
        cell(row, item.mainnet_signal ? "一致 · " + signal[item.mainnet_signal] : "一致 · 无信号");
      } else {
        cell(row, "主网 " + (signal[item.mainnet_signal] ?? "无信号") + " / 测试网 " + (signal[item.testnet_signal] ?? "无信号"))
          .classList.add("mainnet-mismatch");
      }
    });
  }
}

async function refresh() {
  const controller = new AbortController();
  refreshController = controller;
  const view = marketView;
  try {
    const url = view === "mainnet" ? "/api/dashboard?market=mainnet" : "/api/dashboard";
    const response = await fetch(url, {
      cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(4500)]),
    });
    if (!response.ok) throw new Error("无法读取快照");
    const data = await response.json();
    if (controller.signal.aborted || view !== marketView) return;
    viewSnapshots.set(view, data);
    render(data);
  } catch {
    if (controller.signal.aborted || view !== marketView) return;
    status(viewSnapshots.has(view) ? "连接中断 · 保留上次快照" : "暂时无法读取快照");
    byId("ops-status").textContent = "状态暂未更新";
  } finally {
    if (!controller.signal.aborted) refreshTimer = setTimeout(refresh, 5000);
  }
}

function restartRefresh() {
  refreshController?.abort();
  clearTimeout(refreshTimer);
  refresh();
}

byId("closed-toggle").addEventListener("click", () => {
  showAllCloses = !showAllCloses;
  if (snapshot) renderClosed(snapshot);
});
document.querySelectorAll("[data-days]").forEach((button) => {
  button.addEventListener("click", () => {
    period = Number(button.dataset.days);
    curveIndex = null;
    document.querySelectorAll("[data-days]").forEach((peer) => peer.setAttribute("aria-pressed", String(peer === button)));
    drawCurve();
  });
});
const curve = byId("curve");
curve.addEventListener("pointermove", (event) => {
  if (!curveGeometry) return;
  const { left, dx, length } = curveGeometry;
  const next = Math.max(0, Math.min(length - 1, Math.round((event.clientX - curve.getBoundingClientRect().left - left) / dx) - 1));
  if (next === curveIndex) return;
  curveIndex = next;
  drawCurve();
});
function resetCurve() {
  curveIndex = null;
  drawCurve();
}
curve.addEventListener("pointerleave", resetCurve);
curve.addEventListener("blur", resetCurve);
curve.addEventListener("keydown", (event) => {
  if (!curveGeometry || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  const last = curveGeometry.length - 1;
  curveIndex = Math.max(0, Math.min(last, (curveIndex ?? last) + (event.key === "ArrowLeft" ? -1 : 1)));
  drawCurve();
});
for (const id of ["news-source", "market-symbol", "news-audit-filter"]) enhanceSelect(byId(id));
byId("news-source").addEventListener("change", () => { if (snapshot) researchPanels(snapshot); });
const navTrack = document.querySelector("nav.slide-control");
const navLinks = [...navTrack.querySelectorAll("a")];
const navSections = navLinks.map(link => byId(link.hash.slice(1)));
const masthead = document.querySelector(".masthead");
let scrollFrame = 0;
let navDestination = null, navFallback;

function selectNav(active) {
  for (const link of navLinks) {
    link.classList.toggle("selected", link === active);
    if (link === active) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  }
  moveIndicator(navTrack, active);
}

function syncNavToScroll() {
  if (navDestination !== null) {
    if (Math.abs(window.scrollY - navDestination) > 2) return;
    clearNavDestination();
  }
  const inset = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
  const edge = Math.max(masthead.getBoundingClientRect().bottom + 36, inset + 3);
  const atBottom = window.scrollY > 0 &&
    document.documentElement.scrollHeight - window.innerHeight - window.scrollY <= 2;
  const index = atBottom ? navSections.length - 1 : navSections.findLastIndex(section =>
    section.getBoundingClientRect().top <= edge);
  selectNav(navLinks[Math.max(index, 0)]);
}

function scheduleNavSync() {
  if (scrollFrame) return;
  scrollFrame = requestAnimationFrame(() => {
    scrollFrame = 0;
    syncNavToScroll();
  });
}

function clearNavDestination() {
  navDestination = null;
  clearTimeout(navFallback);
}

function syncNavToHash() {
  clearNavDestination();
  selectNav(navLinks.find(link => link.hash === window.location.hash) || navLinks[0]);
}

for (const [index, link] of navLinks.entries()) {
  link.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey) return;
    event.preventDefault();
    clearNavDestination();
    const root = document.documentElement;
    const inset = parseFloat(getComputedStyle(root).scrollPaddingTop) || 0;
    const end = Math.max(0, root.scrollHeight - window.innerHeight);
    const target = window.scrollY + navSections[index].getBoundingClientRect().top - inset;
    const top = Math.min(end, Math.max(0, target));
    const animate = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (window.location.hash !== link.hash) history.pushState(null, "", link.hash);
    selectNav(link);
    if (animate && Math.abs(window.scrollY - top) > 2) {
      navDestination = top;
      navFallback = setTimeout(() => {
        clearNavDestination();
        scheduleNavSync();
      }, 1400);
    }
    window.scrollTo({ top, behavior: animate ? "smooth" : "instant" });
  });
}

for (const event of ["wheel", "touchstart", "pointerdown"]) {
  window.addEventListener(event, clearNavDestination, { passive: true });
}
window.addEventListener("keydown", event => {
  if (!event.defaultPrevented && ["PageDown", "PageUp", "ArrowDown", "ArrowUp", "Home", "End", " "].includes(event.key)) {
    clearNavDestination();
  }
});
wireSlider(navTrack, () => navLinks, link => link.classList.contains("selected"));
window.addEventListener("hashchange", syncNavToHash);
window.addEventListener("scroll", scheduleNavSync, { passive: true });
window.addEventListener("resize", () => {
  scheduleNavSync();
  if (snapshot) {
    drawCurve();
    exposures(snapshot.positions);
  }
  moveIndicator(marketSwitch, marketButtons.find(button => button.dataset.marketView === marketView));
});
window.addEventListener("pageshow", scheduleNavSync);
byId("news-audit-filter").addEventListener("change", () => {
  auditLimit = 12;
  renderAuditItems();
});
byId("news-audit-more").addEventListener("click", () => {
  auditLimit += 12;
  renderAuditItems();
});
function setupRoadmap() {
  const root = byId("roadmap");
  const toggle = byId("roadmap-toggle");
  const panel = byId("roadmap-panel");
  const list = byId("roadmap-items");
  const message = byId("roadmap-message");
  const showPending = byId("roadmap-open-items");
  const showCompleted = byId("roadmap-done-items");
  const statusLabel = { shadow: "影子测试", verify: "待验收", blocked: "待条件", planned: "待开发", released: "✓ 已落地" };
  let pinned = false;
  let hovered = false;
  let showReleased = false;
  let loading = false;
  let items;

  function renderItems() {
    showPending.setAttribute("aria-pressed", String(!showReleased));
    showCompleted.setAttribute("aria-pressed", String(showReleased));
    if (!items) return;
    const active = items.filter(item => (item.status === "released") === showReleased);
    message.hidden = active.length > 0;
    if (!active.length) message.textContent = "这一栏暂无项目";
    list.replaceChildren(...active.map(item => {
      const head = element("div", "", "roadmap-item-head");
      head.append(element("strong", item.title), element("span", statusLabel[item.status], "roadmap-tag " + item.status));
      const row = element("li");
      row.append(head, element("p", item.detail));
      if (item.url && item.linkLabel) row.append(storyNode(item.linkLabel, item.url));
      return row;
    }));
    list.scrollTop = 0;
  }

  async function loadPlan() {
    if (loading || items) return;
    loading = true;
    message.textContent = "正在读取开发计划";
    try {
      const response = await fetch("/development-plan.json", {signal: AbortSignal.timeout(5000)});
      if (!response.ok) throw new Error("plan unavailable");
      const plan = await response.json();
      items = plan.items.filter(item => Object.hasOwn(statusLabel, item.status));
      const date = byId("roadmap-date");
      date.dateTime = plan.updated;
      date.textContent = "更新 " + plan.updated;
      const count = byId("roadmap-count");
      count.textContent = items.filter(item => item.status !== "released").length;
      count.hidden = false;
      renderItems();
    } catch {
      message.textContent = "暂时无法读取开发计划，重新展开可重试";
    } finally {
      loading = false;
    }
  }

  function setOpen(open) {
    root.toggleAttribute("data-open", open);
    toggle.setAttribute("aria-expanded", String(open));
    panel.inert = !open;
    if (open) loadPlan();
  }

  root.addEventListener("pointerenter", event => {
    if (event.pointerType !== "mouse") return;
    hovered = true;
    setOpen(true);
  });
  root.addEventListener("pointerleave", event => {
    if (event.pointerType !== "mouse") return;
    hovered = false;
    if (!pinned && !panel.contains(document.activeElement)) setOpen(false);
  });
  root.addEventListener("focusout", event => {
    if (!root.contains(event.relatedTarget) && !pinned && !hovered) setOpen(false);
  });
  toggle.addEventListener("click", () => {
    pinned = !pinned;
    setOpen(pinned);
  });
  showPending.addEventListener("click", () => { showReleased = false; renderItems(); });
  showCompleted.addEventListener("click", () => { showReleased = true; renderItems(); });
  document.addEventListener("pointerdown", event => {
    if (root.contains(event.target)) return;
    pinned = false;
    hovered = false;
    setOpen(false);
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !root.hasAttribute("data-open")) return;
    pinned = false;
    setOpen(false);
    if (root.contains(document.activeElement)) toggle.focus();
  });
  loadPlan();
}

setupRoadmap();

const marketSwitch = byId("market-switch");
const marketButtons = [...marketSwitch.querySelectorAll("button")];
for (const button of marketButtons) {
  button.addEventListener("click", () => {
    const next = button.dataset.marketView;
    if (next === marketView) return;
    marketView = next;
    const live = marketView === "mainnet";
    marketButtons.forEach(peer => peer.setAttribute("aria-pressed", String(peer === button)));
    moveIndicator(marketSwitch, button);
    curveIndex = null;
    showAllCloses = false;
    render(viewSnapshots.get(next) || {
      view: next, market: live ? "实盘 · 币安主网" : "测试网",
      updated: new Date().toISOString(), loading: true, account_available: false,
      positions: [], closed: [], ledger: [], news: [], shadow: [], events: [], quotes: {},
    });
    restartRefresh();
  });
}
wireSlider(marketSwitch, () => marketButtons, button => button.dataset.marketView === marketView);
moveIndicator(marketSwitch, marketButtons[0]);
syncNavToHash();
refresh();
refreshNewsAudit();
