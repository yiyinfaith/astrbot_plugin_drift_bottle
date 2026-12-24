import { CustomSelect } from "./custom-select.js?v=1.0.0";

const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);
const PLATFORMS = {
  aiocqhttp: "QQ", qq_official: "QQ 官方", qq_official_webhook: "QQ 官方", telegram: "Telegram", discord: "Discord",
  lark: "飞书", dingtalk: "钉钉", slack: "Slack", kook: "KOOK", wecom: "企业微信", weixin_oc: "微信", webchat: "WebChat",
};
const KINDS = { image: "图片", video: "视频", record: "语音", file: "文件" };
const TITLES = {
  "": ["全部漂流瓶", "每个瓶子的内容、去向和漂了多久"],
  floating: ["还在漂的漂流瓶", "还没有被人捡走的瓶子"],
  picked: ["已捡走的漂流瓶", "被谁捡走、漂了多久"],
};

const state = { status: "", q: "", scope: "", sort: "newest", page: 1, selected: null, listRun: 0, detailRun: 0 };
let scopeSelect;
let sortSelect;

/** 建元素：el("p", { class: "x", onclick }, ...子节点)。文字都走 textContent，群友写的内容不会被当成 HTML。 */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value !== undefined && value !== false) node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.filter((child) => child !== null && child !== undefined && child !== ""));
  return node;
}

function duration(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s} 秒`;
  const [m, h, d] = [Math.floor(s / 60), Math.floor(s / 3600), Math.floor(s / 86400)];
  if (m < 60) return `${m} 分钟`;
  if (h < 24) return m % 60 ? `${h} 小时 ${m % 60} 分钟` : `${h} 小时`;
  return h % 24 ? `${d} 天 ${h % 24} 小时` : `${d} 天`;
}

function size(bytes) {
  let value = bytes;
  for (const unit of ["B", "KB", "MB"]) {
    if (value < 1024) return `${unit === "B" ? value : value.toFixed(1)} ${unit}`;
    value /= 1024;
  }
  return `${value.toFixed(2)} GB`;
}

function time(timestamp, seconds = false) {
  const d = new Date(timestamp * 1000);
  const two = (n) => String(n).padStart(2, "0");
  const text = `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())} ${two(d.getHours())}:${two(d.getMinutes())}`;
  return seconds ? `${text}:${two(d.getSeconds())}` : text;
}

const drifted = (bottle) => duration((bottle.picked?.at ?? Date.now() / 1000) - bottle.thrown.at);
const badge = (bottle) => el("span", { class: `badge ${bottle.picked ? "ok" : "drift"}` }, bottle.picked ? "已捡走" : "还在漂");

let snackbarTimer;
function notify(message, kind = "") {
  const bar = $("snackbar");
  bar.textContent = message;
  bar.className = `snackbar ${kind}`;
  clearTimeout(snackbarTimer);
  snackbarTimer = setTimeout(() => bar.classList.add("hidden"), 4000);
}

// ---------- 列表 ----------

async function load() {
  const run = ++state.listRun;
  const { status, q, scope, sort, page } = state;
  try {
    const data = await bridge.apiGet("bottles", { status, q, scope, sort, page });
    if (run !== state.listRun) return; // 已经有更新的一次请求
    state.page = data.page;
    renderSummary(data);
    renderList(data);
  } catch (error) {
    if (run !== state.listRun) return;
    $("list-count").textContent = "读取失败";
    $("list").replaceChildren(el("p", { class: "empty-list" }, error.message || "读取失败，请稍后刷新"));
    $("pager").classList.add("hidden");
  }
}

function renderSummary({ summary, isolated }) {
  for (const node of document.querySelectorAll("[data-count]")) node.textContent = summary[node.dataset.count];
  $("metric-floating").textContent = summary.floating;
  $("metric-picked").textContent = summary.picked;
  $("metric-rate").textContent = summary.total ? `占全部的 ${Math.round((summary.picked / summary.total) * 100)}%` : "还没有漂流瓶";
  $("metric-average").textContent = summary.average_seconds === null ? "—" : duration(summary.average_seconds);
  $("metric-size").textContent = size(summary.bytes);
  $("metric-files").textContent = `${summary.files} 个附件`;
  $("sea-mode").textContent = isolated ? "群隔离已打开：每个群只能捡到本群的瓶子" : "所有群共享漂流瓶，可在插件配置里打开群隔离";

  const options = [el("option", { value: "" }, "全部群聊和私聊")];
  for (const item of summary.scopes) options.push(el("option", { value: item.scope }, `${item.name}（${item.count} 个）`));
  if (state.scope && !summary.scopes.some((item) => item.scope === state.scope)) {
    state.scope = ""; // 这个群的瓶子刚被删光
    queueMicrotask(load);
  }
  $("scope").replaceChildren(...options);
  $("scope").value = state.scope;
  // 菜单开着时不重画，免得正要点的选项被换掉
  if (!scopeSelect.openState) scopeSelect.sync();
}

function renderList({ items, total, page, pages }) {
  const filtered = state.q || state.scope;
  $("list-count").textContent = `${filtered ? "找到" : "共"} ${total} 个`;
  $("list").replaceChildren(...items.map(row));
  if (!items.length) {
    const text = filtered ? "没有符合条件的漂流瓶" : state.status === "picked" ? "还没有漂流瓶被捡走" : "海面上空空的，在群里发送「扔漂流瓶」试试";
    $("list").append(el("p", { class: "empty-list" }, text));
  }
  $("pager").classList.toggle("hidden", pages <= 1);
  $("page-label").textContent = `${page} / ${pages}`;
  $("prev").disabled = page <= 1;
  $("next").disabled = page >= pages;
}

function row(bottle) {
  const files = Object.entries(bottle.kinds).map(([kind, count]) =>
    el("span", { class: "file-tag" }, count > 1 ? `${KINDS[kind]} ×${count}` : KINDS[kind]));
  const fate = bottle.picked
    ? el("span", { class: "row-fate" }, "漂了 ", el("b", {}, drifted(bottle)), "，被 ", el("b", {}, bottle.picked.name), " 捡走")
    : el("span", { class: "row-fate" }, "已经漂了 ", el("b", {}, drifted(bottle)));
  return el("button", {
    type: "button", class: `bottle-item${bottle.id === state.selected ? " active" : ""}`, "data-id": bottle.id,
    onclick: () => open(bottle.id),
  },
    el("span", { class: "row-head" }, el("span", { class: "row-id" }, `#${bottle.id}`), el("span", { class: "row-name" }, bottle.thrown.name), badge(bottle)),
    el("span", { class: "row-text" }, bottle.preview ? el("span", { class: "row-preview" }, bottle.preview) : null, ...files),
    el("span", { class: "row-meta" }, el("span", {}, `${bottle.thrown.place} · ${time(bottle.thrown.at)}`), fate));
}

// ---------- 详情 ----------

function renderEmptyDetail() {
  state.selected = null;
  state.detailRun += 1;
  document.body.classList.remove("detail-open");
  $("detail").className = "panel detail-panel empty-state";
  $("detail").replaceChildren(el("h3", {}, "选择一个漂流瓶"), el("p", {}, "查看完整内容、附件，以及被谁捡走"));
}

async function open(id) {
  const run = ++state.detailRun;
  state.selected = id;
  for (const node of document.querySelectorAll(".bottle-item")) node.classList.toggle("active", Number(node.dataset.id) === id);
  try {
    const bottle = await bridge.apiGet("bottle", { id });
    if (run !== state.detailRun) return;
    renderDetail(bottle, run);
    if (!document.body.classList.contains("detail-open")) {
      document.body.classList.add("detail-open");
      if (window.matchMedia("(max-width: 820px)").matches) window.scrollTo(0, 0);
    }
  } catch (error) {
    if (run !== state.detailRun) return;
    renderEmptyDetail();
    notify(error.message || "读取失败", "error");
    load();
  }
}

function person({ name, user_id, platform }) {
  return el("span", {}, el("strong", {}, name), el("span", { class: "muted-inline" }, ` ${PLATFORMS[platform] || platform} ${user_id}`));
}

function facts(...pairs) {
  return el("dl", { class: "facts" }, ...pairs.flatMap(([label, value]) => [el("dt", {}, label), el("dd", {}, value)]));
}

function renderDetail(bottle, run) {
  const back = el("button", { type: "button", class: "row-action back", onclick: closeDetail }, "← 返回列表");
  const remove = el("button", { type: "button", class: "text-danger", onclick: () => askDelete(bottle.id) }, "删除");
  const nodes = [
    back,
    el("div", { class: "detail-head" }, el("h3", {}, `${bottle.id} 号漂流瓶`), badge(bottle), remove),
    bottle.content ? el("div", { class: "detail-content" }, bottle.content) : null,
  ];
  if (bottle.attachments.length) {
    nodes.push(el("div", { class: "attachments" }, ...bottle.attachments.map((item) => attachment(item, run))));
  }
  nodes.push(el("h4", {}, "扔出"), facts(
    ["谁扔的", person(bottle.thrown)], ["在哪里", bottle.thrown.place], ["时间", time(bottle.thrown.at, true)],
    ...(bottle.poke ? [["附加", "捡到时戳一戳"]] : []),
  ));
  nodes.push(el("h4", {}, "捡走"));
  nodes.push(bottle.picked
    ? facts(["谁捡的", person(bottle.picked)], ["在哪里", bottle.picked.place], ["时间", time(bottle.picked.at, true)], ["漂了多久", drifted(bottle)])
    : el("p", { class: "muted" }, `还没有人捡到，已经漂了 ${drifted(bottle)}`));
  $("detail").className = "panel detail-panel";
  $("detail").replaceChildren(...nodes.filter(Boolean));
}

function attachment(item, run) {
  const download = el("button", {
    type: "button", class: "row-action", disabled: item.missing,
    onclick: async () => {
      download.disabled = true;
      try {
        await bridge.download("file", { id: item.id }, item.name);
      } catch (error) {
        notify(error.message || "下载失败", "error");
      }
      download.disabled = false;
    },
  }, "下载");
  const box = el("div", { class: "attachment" });
  const canPreview = item.previewable && !item.missing;
  const show = async (button) => {
    if (button) button.disabled = true;
    try {
      const { url } = await bridge.apiGet("preview", { id: item.id });
      if (run !== state.detailRun) return;
      const media = item.type === "image" ? el("img", { src: url, alt: item.name }) : el(item.type, { src: url, controls: true });
      button?.remove();
      box.prepend(media);
    } catch (error) {
      if (button) button.disabled = false;
      notify(`${item.name} 预览失败：${error.message || "请下载查看"}`, "error");
    }
  };
  let preview = null;
  if (canPreview && item.type === "image") show();
  else if (canPreview) {
    preview = el("button", { type: "button", class: "row-action", onclick: () => show(preview) }, "播放");
  }
  box.append(el("div", { class: "attachment-row" },
    el("div", { class: "attachment-info" }, el("strong", { title: item.name }, item.name),
      el("small", {}, `${KINDS[item.kind]} · ${size(item.size)}${item.missing ? " · 文件已丢失" : ""}`)),
    el("div", { class: "attachment-actions" }, preview, download)));
  return box;
}

function closeDetail() {
  renderEmptyDetail();
  document.querySelector(".bottle-item.active")?.classList.remove("active");
}

// ---------- 删除 ----------

let deleting = null;
let returnFocus = null;

function askDelete(id) {
  deleting = id;
  returnFocus = document.activeElement;
  $("confirm-title").textContent = `删除 ${id} 号漂流瓶？`;
  $("confirm").classList.remove("hidden");
  $("confirm-cancel").focus();
}

function closeConfirm() {
  deleting = null;
  $("confirm").classList.add("hidden");
  returnFocus?.focus();
}

async function confirmDelete() {
  const id = deleting;
  $("confirm-ok").disabled = true;
  try {
    await bridge.apiPost("delete", { id });
    closeConfirm();
    if (state.selected === id) closeDetail();
    notify(`${id} 号漂流瓶已删除`, "success");
    await load();
  } catch (error) {
    closeConfirm();
    notify(error.message || "删除失败", "error");
  } finally {
    $("confirm-ok").disabled = false;
  }
}

// ---------- 启动 ----------

function filter(changes) {
  Object.assign(state, changes, { page: 1 });
  load();
}

function turn(step) {
  state.page += step;
  load();
  $("list").scrollTop = 0;
}

function bind() {
  scopeSelect = new CustomSelect($("scope"));
  sortSelect = new CustomSelect($("sort"), { alignRight: true });
  $("nav").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    for (const node of $("nav").children) {
      node.classList.toggle("active", node === button);
      if (node === button) node.setAttribute("aria-current", "page");
      else node.removeAttribute("aria-current");
    }
    [$("page-title").textContent, $("page-hint").textContent] = TITLES[button.dataset.status];
    closeDetail();
    filter({ status: button.dataset.status });
  });
  let typing;
  $("search").addEventListener("input", (event) => {
    clearTimeout(typing);
    typing = setTimeout(() => filter({ q: event.target.value.trim() }), 300);
  });
  $("scope").addEventListener("change", (event) => filter({ scope: event.target.value }));
  $("sort").addEventListener("change", (event) => filter({ sort: event.target.value }));
  $("prev").addEventListener("click", () => turn(-1));
  $("next").addEventListener("click", () => turn(1));
  $("refresh").addEventListener("click", async () => {
    $("refresh").disabled = true;
    await Promise.all([load(), state.selected ? open(state.selected) : null]);
    $("refresh").disabled = false;
  });
  $("confirm-cancel").addEventListener("click", closeConfirm);
  $("confirm-ok").addEventListener("click", confirmDelete);
  $("confirm").addEventListener("click", (event) => event.target === $("confirm") && closeConfirm());
  document.addEventListener("keydown", (event) => event.key === "Escape" && deleting !== null && closeConfirm());
}

async function start() {
  bind();
  renderEmptyDetail();
  if (!bridge) {
    $("list-count").textContent = "请在 AstrBot 面板里打开这个页面";
    return;
  }
  await bridge.ready();
  bridge.onContext((context) => {
    if (typeof context?.isDark === "boolean") document.documentElement.dataset.theme = context.isDark ? "dark" : "light";
    document.title = bridge.t("views.dashboard.title", "漂流瓶");
  });
  await load();
}

start();
