import { CustomSelect } from "./custom-select.js?v=1.0.0";

const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);
const PLATFORMS = {
  aiocqhttp: "QQ", qq_official: "QQ 官方", qq_official_webhook: "QQ 官方", telegram: "Telegram", discord: "Discord",
  lark: "飞书", dingtalk: "钉钉", slack: "Slack", kook: "KOOK", wecom: "企业微信", weixin_oc: "微信", webchat: "WebChat", webui: "面板用户",
};
const KINDS = { image: "图片", video: "视频", record: "语音", file: "文件" };
const TITLES = {
  "": ["全部漂流瓶", "每个瓶子的内容、去向和漂了多久"],
  floating: ["漂流中", "还没有被拾取的漂流瓶"],
  picked: ["已拾取", "由谁拾取、漂流了多久"],
  reported: ["举报处理", "核实后删除漂流瓶，或忽略举报"],
};

const state = { status: "", q: "", scope: "", sort: "newest", page: 1, selected: null, listRun: 0, detailRun: 0 };
const checked = new Set(); // 批量管理时选中的编号
let batching = false;
let latest = null; // 最近一次列表接口的返回
let scopeSelect;
let editorScope;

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

const drifted = (bottle) => duration((bottle.picked?.at ?? Date.now() / 1000) - bottle.sea_at);
const badge = (bottle) => el("span", { class: `badge ${bottle.picked ? "ok" : bottle.sealed ? "" : "drift"}` }, bottle.picked ? "已拾取" : bottle.sealed ? "定时" : "漂流中");
const opening = (bottle) => `${time(bottle.open_at)} 以后才能被捡到`;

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
    latest = data;
    renderSummary(data);
    renderBatch();
  } catch (error) {
    if (run !== state.listRun) return;
    $("list-count").textContent = "读取失败";
    $("list").replaceChildren(el("p", { class: "empty-list" }, error.message || "读取失败，请稍后刷新"));
    $("pager").classList.add("hidden");
  }
}

function renderSummary({ summary, isolated, storage }) {
  for (const node of document.querySelectorAll("[data-count]")) node.textContent = summary[node.dataset.count];
  $("metric-floating").textContent = summary.floating;
  $("metric-sealed").textContent = summary.sealed ? `其中 ${summary.sealed} 个还没到时间` : "等待拾取";
  $("metric-picked").textContent = summary.picked;
  $("metric-rate").textContent = summary.total ? `占全部的 ${Math.round((summary.picked / summary.total) * 100)}%` : "还没有漂流瓶";
  $("metric-average").textContent = summary.average_seconds === null ? "—" : duration(summary.average_seconds);
  $("metric-size").textContent = size(summary.bytes);
  $("metric-files").textContent = `${summary.files} 个附件`;
  renderStorage(storage);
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

// ---------- 数据存储位置 ----------

const NOT_CONFIGURED = "还没有配置存储桶，请先在插件配置的「第三方存储桶」里填写并启用";
let storageTimer;

/** 这些按钮一直显示，现在用不了的点了会说明原因。 */
function renderStorage(storage) {
  const { home, target, switching, moving, syncing, synced, old, error } = storage;
  clearTimeout(storageTimer);
  if (switching || moving || (home && (syncing || !synced)) || old.some((item) => item.purging || item.left)) storageTimer = setTimeout(refreshStorage, error ? 15000 : 3000);
  const place = (name) => (name ? `存储桶 ${name}` : "本地");
  let progress = "";
  if (switching) progress = `，正在移到${place(target)}`;
  else if (moving) progress = `，正在移动附件，已完成 ${moving.done} / ${moving.total}`;
  else if (home && syncing) progress = "，正在同步";
  else if (home) progress = synced ? "，数据已全部同步" : "，有改动等待同步";
  const line = (title, note, ...actions) => el("div", { class: "storage-row" },
    el("div", { class: "attachment-info" }, el("strong", {}, title), el("small", {}, note)),
    el("div", { class: "attachment-actions" }, ...actions));
  const action = (text, onclick, extra = "") => el("button", { type: "button", class: `row-action ${extra}`, onclick }, text);
  const note = (item) => {
    if (!item) return "无";
    if (item.purging) return `${item.name}，正在删除里面的漂流瓶文件`;
    return `${item.name}，${item.left ? `还有 ${item.left} 个附件没移完，先别停用` : "已经全部移走，不再使用"}`;
  };
  const rows = [line("漂流瓶数据存储位置", place(home) + progress,
    action("移到存储桶", () => askSendOut(storage)), action("移回本地", () => askBringHome(storage)),
    action("删除本地数据", () => askClearLocal(storage), "danger-action"))];
  for (const item of old.length ? old : [null]) {
    rows.push(line("旧存储桶", note(item),
      action("保留旧桶文件", () => askLeave(storage, item, false)),
      action("删除旧桶文件", () => askLeave(storage, item, true), "danger-action")));
  }
  if (error) rows.push(el("p", { class: "report-box", role: "alert" }, `存储桶出错：${error}`));
  $("storage").replaceChildren(...rows);
  $("storage").classList.remove("hidden");
}

async function refreshStorage() {
  try {
    renderStorage(await bridge.apiGet("storage", {}));
  } catch {
    storageTimer = setTimeout(refreshStorage, 15000); // 插件可能正在重载
  }
}

/** 移到存储桶；已经在桶里或正在移动时，马上同步一次。 */
async function askSendOut({ configured, target }) {
  if (!configured) return notify(NOT_CONFIGURED);
  if (!target) {
    return ask({
      title: "把漂流瓶移到存储桶？", ok: "移到存储桶",
      text: "文字、状态和附件都会移到存储桶，核对无误后删掉本地的，同时打开配置里的存储桶开关。移动的时候照样能扔能捡",
      run: async () => {
        await bridge.apiPost("send_out", {});
        return "开始移到存储桶";
      },
    });
  }
  await startStorage("send_out", "开始同步");
}

/** 不用确认，马上开始。 */
async function startStorage(path, message) {
  try {
    await bridge.apiPost(path, {});
    notify(message, "success");
  } catch (error) {
    notify(error.message || "操作失败", "error");
  }
  await refreshStorage();
}

async function askBringHome({ configured, home, target, old }) {
  if (!home && !target && old.some((item) => item.left)) return startStorage("bring_home", "继续把旧存储桶里的附件移回本地");
  if (!home && !target) return notify(configured ? "数据已经存储在本地，不用移动" : NOT_CONFIGURED);
  if (!target) return notify("正在移回本地，请稍等");
  ask({
    title: home ? "把漂流瓶移回本地？" : "不移到存储桶了？", ok: home ? "移回本地" : "留在本地",
    text: home ? "文字、状态和附件都会移回来，同时关掉配置里的存储桶开关。移动的时候照样能扔能捡" : "数据继续存在本地，同时关掉配置里的存储桶开关",
    run: async () => {
      await bridge.apiPost("bring_home", {});
      return home ? "开始移回本地" : "数据继续存在本地";
    },
  });
}

/** 数据只在本地时等于清空全部漂流瓶；已经在桶里时只清理临时文件。 */
function askClearLocal({ home, target, synced }) {
  const { total, banned } = latest.summary;
  if (!home && !total && !banned) return notify("本地没有漂流瓶数据");
  if (home && !target) return notify("正在移回本地，不能删除本地数据");
  if (home && !synced) return notify("还有改动没同步到存储桶，请先点「移到存储桶」");
  ask({
    title: home ? "删除本地的临时文件？" : `清空全部 ${total} 个漂流瓶？`, ok: home ? "删除" : "全部删除", danger: true,
    text: home
      ? "清掉捡漂流瓶时临时下载到本地的附件，存储桶里的数据不受影响"
      : "漂流瓶现在只存在本地，删除后所有内容、附件、回应和黑名单都没有了，不能恢复",
    run: async () => {
      const { count } = await bridge.apiPost("clear_local", { everything: !home });
      if (home) return "本地的临时文件已删除";
      checked.clear();
      closeDetail();
      return `已删除本地的 ${count} 个漂流瓶`;
    },
  });
}

function askLeave({ configured, home }, item, remove) {
  if (!item) return notify(configured || home ? "没有旧存储桶，更换存储桶或移回本地后才需要处理" : NOT_CONFIGURED);
  if (item.purging && remove) return notify("正在删除旧桶文件，请稍等");
  if (item.left && remove) return notify(`旧存储桶里还有 ${item.left} 个附件没移完，移完后再处理`);
  const { key, name, left } = item;
  if (left) {
    return ask({
      title: `放弃没移完的 ${left} 个附件？`, ok: "放弃附件", danger: true,
      text: `只有 ${name} 已经连不上、不会再恢复时才需要这样做，正常情况会自动移完。放弃后，这些附件不能再查看，漂流瓶的文字还在，只装了附件又没人拾取的会一起删掉，插件也会忘掉旧桶的密钥`,
      run: async () => {
        await bridge.apiPost("leave", { key, delete: false, abandon: true });
        return "已放弃没移完的附件";
      },
    });
  }
  ask({
    title: remove ? "删除旧桶里的漂流瓶文件？" : "保留旧桶里的文件？", ok: remove ? "删除" : "保留", danger: remove,
    text: remove
      ? `只删除 ${name} 里属于漂流瓶的文件，不能恢复，桶里的其他文件不受影响`
      : `${name} 里的文件不动，插件会忘掉它的密钥，以后要删只能自己去桶里删`,
    run: async () => {
      await bridge.apiPost("leave", { key, delete: remove });
      return remove ? "开始删除旧桶里的文件" : "已保留旧桶里的文件";
    },
  });
}

function renderList({ items, total, page, pages }) {
  const filtered = state.q || state.scope;
  $("list-count").textContent = `${filtered ? "找到" : "共"} ${total} 个`;
  $("list").replaceChildren(...items.map(row));
  if (!items.length) {
    const text = filtered ? "没有符合条件的漂流瓶" : state.status === "picked" ? "还没有漂流瓶被拾取" : state.status === "reported" ? "没有被举报的漂流瓶" : "海面上空空的，在群里发送「扔漂流瓶」，或者点右上角新建一个";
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
  if (bottle.reply_count) files.push(el("span", { class: "file-tag" }, `回应 ×${bottle.reply_count}`));
  if (bottle.report_count) files.push(el("span", { class: "file-tag alert" }, `举报 ×${bottle.report_count}`));
  const fate = bottle.picked
    ? el("span", { class: "row-fate" }, "漂了 ", el("b", {}, drifted(bottle)), "，被 ", el("b", {}, bottle.picked.name), " 拾取")
    : bottle.sealed ? el("span", { class: "row-fate" }, opening(bottle)) : el("span", { class: "row-fate" }, "已经漂了 ", el("b", {}, drifted(bottle)));
  const active = batching ? checked.has(bottle.id) : bottle.id === state.selected;
  return el("button", {
    type: "button", class: `bottle-item${active ? " active" : ""}`, "data-id": bottle.id, "aria-pressed": batching ? String(active) : undefined,
    onclick: () => (batching ? toggle(bottle.id) : open(bottle.id)),
  },
    el("span", { class: "row-head" }, batching ? el("span", { class: "row-check", "aria-hidden": "true" }) : null, el("span", { class: "row-id" }, `#${bottle.id}`), el("span", { class: "row-name" }, bottle.thrown.name), badge(bottle)),
    el("span", { class: "row-text" }, bottle.preview ? el("span", { class: "row-preview" }, bottle.preview) : null, ...files),
    el("span", { class: "row-meta" }, el("span", {}, `${bottle.thrown.place} · ${time(bottle.thrown.at)}`), fate));
}

// ---------- 详情 ----------

function renderEmptyDetail() {
  state.selected = null;
  state.detailRun += 1;
  document.body.classList.remove("detail-open");
  $("detail").className = "panel detail-panel empty-state";
  $("detail").replaceChildren(el("h3", {}, "选择一个漂流瓶"), el("p", {}, "查看完整内容、附件，以及由谁拾取"));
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

/** 一个人；传了 banned 时后面带黑名单按钮。 */
function person(user, banned) {
  const { name, user_id, platform } = user;
  const toggle = banned === undefined || platform === "webui" ? null : el("button", {
    type: "button", class: `link-action${banned ? "" : " danger"}`, onclick: () => (banned ? setBan(user, false) : askBan(user)),
  }, banned ? "移出黑名单" : "加入黑名单");
  return el("span", {}, el("strong", {}, name), el("span", { class: "muted-inline" }, ` ${PLATFORMS[platform] || platform} ${user_id} `), toggle);
}

function reportBox(bottle) {
  return el("div", { class: "report-box" },
    ...bottle.reports.map((note) => el("p", {}, person(note), el("span", {}, `举报于 ${time(note.at)}`), el("br"), note.content || "没有写原因")),
    el("button", { type: "button", class: "row-action", onclick: () => dismiss(bottle.id) }, "忽略举报"));
}

/** 双方的回应；从管理页面扔的瓶子可以在这里接着回。 */
function thread(bottle) {
  const own = bottle.thrown.platform === "webui";
  if (!bottle.replies.length && !own) return [];
  const nodes = [el("h4", {}, bottle.replies.length ? `回应（${bottle.replies.length} 条）` : "回应")];
  for (const note of bottle.replies) {
    const bySender = note.platform === bottle.thrown.platform && note.user_id === bottle.thrown.user_id;
    nodes.push(el("div", { class: `reply${bySender ? " by-sender" : ""}` },
      el("small", {}, `${note.name} · ${bySender ? "扔瓶子的人" : "捡到的人"} · ${time(note.at)}`), el("p", {}, note.content)));
  }
  if (own) {
    const input = el("textarea", { rows: 2, maxlength: 500, placeholder: "写一条回应，送给捡到瓶子的人", "aria-label": "回应内容" });
    const send = el("button", { type: "submit", class: "btn primary" }, "发送回应");
    nodes.push(el("form", {
      class: "field reply-form",
      onsubmit: async (event) => {
        event.preventDefault();
        send.disabled = true;
        try {
          const { sent } = await bridge.apiPost("reply", { id: bottle.id, content: input.value });
          notify(sent ? "回应已经送到" : "回应已经保存，对方不一定会收到提醒，查看这个瓶子时能看到", sent ? "success" : "");
          await reload();
        } catch (error) {
          notify(error.message || "发送失败", "error"); // 留着写好的内容
        }
        send.disabled = false;
      },
    }, input, send));
  }
  return nodes;
}

function facts(...pairs) {
  return el("dl", { class: "facts" }, ...pairs.flatMap(([label, value]) => [el("dt", {}, label), el("dd", {}, value)]));
}

function renderDetail(bottle, run) {
  const action = (text, onclick, extra = "") => el("button", { type: "button", class: `row-action ${extra}`, onclick }, text);
  const back = action("← 返回列表", closeDetail, "back");
  const nodes = [
    back,
    el("div", { class: "detail-head" }, el("h3", {}, `${bottle.id} 号漂流瓶`), badge(bottle)),
    el("div", { class: "detail-actions" },
      action("编辑", () => openEditor(bottle)),
      bottle.picked ? action("放回海里", () => askRelease([bottle.id])) : null,
      action("删除", () => askDelete([bottle.id]), "danger-action")),
    bottle.reports.length ? reportBox(bottle) : null,
    bottle.content ? el("div", { class: "detail-content" }, bottle.content) : null,
    bottle.cleaned ? el("p", { class: "muted" }, `有 ${bottle.cleaned} 个附件已经清理`) : null,
  ];
  if (bottle.attachments.length) {
    nodes.push(el("div", { class: "attachments" }, ...bottle.attachments.map((item) => attachment(item, run))));
  }
  nodes.push(el("h4", {}, "扔出"), facts(
    ["谁扔的", person(bottle.thrown, bottle.banned.thrown)], ["在哪里", bottle.thrown.place], ["时间", time(bottle.thrown.at, true)],
    ...(bottle.open_at ? [["定时开放", time(bottle.open_at)]] : []),
    ...(bottle.poke ? [["附加", "捡到时戳一戳"]] : []),
  ));
  nodes.push(el("h4", {}, "拾取"));
  nodes.push(bottle.picked
    ? facts(["谁捡的", person(bottle.picked, bottle.banned.picked)], ["在哪里", bottle.picked.place], ["时间", time(bottle.picked.at, true)], ["漂了多久", drifted(bottle)])
    : el("p", { class: "muted" }, bottle.sealed ? `还没到时间，${opening(bottle)}` : `还没有人捡到，已经漂了 ${drifted(bottle)}`));
  if (bottle.picked) nodes.push(...thread(bottle));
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

// ---------- 确认框 ----------

let confirming = null;
let returnFocus = null;

function ask({ title, text, ok, danger, run }) {
  confirming = run;
  returnFocus = document.activeElement;
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm-ok").textContent = ok;
  $("confirm-ok").className = `btn ${danger ? "danger" : "primary"}`;
  $("confirm").classList.remove("hidden");
  $("confirm-cancel").focus();
}

function closeConfirm() {
  confirming = null;
  $("confirm").classList.add("hidden");
  returnFocus?.focus();
}

async function runConfirm() {
  const run = confirming;
  $("confirm-ok").disabled = true;
  try {
    const message = await run();
    closeConfirm();
    notify(message, "success");
  } catch (error) {
    closeConfirm();
    notify(error.message || "操作失败", "error");
  } finally {
    $("confirm-ok").disabled = false;
  }
  await reload();
}

const label = (ids) => (ids.length === 1 ? `${ids[0]} 号漂流瓶` : `选中的 ${ids.length} 个漂流瓶`);

function askDelete(ids) {
  ask({
    title: `删除${ids.length === 1 ? " " : ""}${label(ids)}？`, ok: "删除", danger: true,
    text: "内容和附件都会删掉，不能恢复。扔它和捡到它的人也看不到了",
    run: async () => {
      const { count } = await bridge.apiPost("delete", { ids });
      for (const id of ids) checked.delete(id);
      if (ids.includes(state.selected)) closeDetail();
      return ids.length === 1 ? `${ids[0]} 号漂流瓶已删除` : `已删除 ${count} 个漂流瓶`;
    },
  });
}

function askRelease(ids) {
  ask({
    title: `把${ids.length === 1 ? " " : ""}${label(ids)}放回海里？`, ok: "放回海里",
    text: "拾取记录、双方的回应和举报都会清除，之后可以再次被拾取。漂流中的瓶子不受影响",
    run: async () => {
      const { count } = await bridge.apiPost("release", { ids });
      checked.clear();
      return ids.length === 1 ? `${ids[0]} 号漂流瓶已放回海里` : `已把 ${count} 个漂流瓶放回海里`;
    },
  });
}

async function dismiss(id) {
  try {
    await bridge.apiPost("dismiss", { id });
    notify("已忽略举报", "success");
  } catch (error) {
    notify(error.message || "操作失败", "error");
  }
  await reload();
}

// ---------- 黑名单 ----------

function askBan(user) {
  ask({
    title: `把 ${user.name} 加入黑名单？`, ok: "加入黑名单", danger: true,
    text: "加入后不能再扔漂流瓶，也不能回应。已经扔出的瓶子不受影响",
    run: async () => {
      await bridge.apiPost("ban", { ...user, banned: true });
      return `${user.name} 已加入黑名单`;
    },
  });
}

async function setBan(user, banned) {
  try {
    await bridge.apiPost("ban", { ...user, banned });
    notify(`${user.name} 已移出黑名单`, "success");
  } catch (error) {
    notify(error.message || "操作失败", "error");
  }
  await reload();
}

async function openBans() {
  try {
    const { items } = await bridge.apiGet("bans", {});
    $("bans-list").replaceChildren(...items.map((user) => el("div", { class: "attachment" }, el("div", { class: "attachment-row" },
      el("div", { class: "attachment-info" }, el("strong", {}, user.name), el("small", {}, `${PLATFORMS[user.platform] || user.platform} ${user.user_id} · ${time(user.at)} 加入`)),
      el("button", {
        type: "button", class: "row-action",
        onclick: async () => {
          await setBan(user, false);
          await openBans();
        },
      }, "移出")))));
    if (!items.length) $("bans-list").append(el("p", { class: "empty-list" }, "黑名单是空的"));
    if ($("bans").classList.contains("hidden")) {
      $("bans").classList.remove("hidden");
      $("bans-close").focus();
    }
  } catch (error) {
    notify(error.message || "读取失败", "error");
  }
}

function closeBans() {
  $("bans").classList.add("hidden");
  $("bans-open").focus();
}

// ---------- 批量管理 ----------

function setBatch(on) {
  batching = on;
  checked.clear();
  $("batch").textContent = on ? "退出批量管理" : "批量管理";
  $("batch").classList.toggle("active", on);
  $("batch").setAttribute("aria-pressed", String(on));
  $("batch-bar").classList.toggle("hidden", !on);
  if (on) closeDetail();
  renderBatch();
}

function renderBatch() {
  if (latest) renderList(latest);
  $("batch-count").textContent = `已选 ${checked.size} 个`;
  $("batch-release").disabled = $("batch-delete").disabled = !checked.size;
  const ids = latest?.items.map((item) => item.id) ?? [];
  $("batch-all").disabled = !ids.length;
  $("batch-all").textContent = ids.length && ids.every((id) => checked.has(id)) ? "取消本页" : "选中本页";
}

function toggle(id) {
  if (!checked.delete(id)) checked.add(id);
  renderBatch();
  document.querySelector(`.bottle-item[data-id="${id}"]`)?.focus();
}

function togglePage() {
  const ids = latest.items.map((item) => item.id);
  const all = ids.every((id) => checked.has(id));
  for (const id of ids) all ? checked.delete(id) : checked.add(id);
  renderBatch();
}

// ---------- 新建和编辑 ----------

/** 时间戳和 datetime-local 输入框的值互转，都按浏览器所在时区。 */
const toLocal = (timestamp) => (timestamp ? time(timestamp).replace(" ", "T") : "");

let editing = null; // { id, files: [{ id 或 token, name, kind, size }], uploading }

function openEditor(bottle = null) {
  const limits = latest?.limits;
  if (!limits) return notify("还没有读取完，请稍后再试", "error");
  editing = { id: bottle?.id ?? null, files: (bottle?.attachments ?? []).map((item) => ({ ...item })), uploading: 0, openAt: bottle?.open_at ?? 0 };
  returnFocus = document.activeElement;
  $("editor-title").textContent = bottle ? `编辑 ${bottle.id} 号漂流瓶` : "新建漂流瓶";
  $("editor-save").textContent = bottle ? "保存" : "扔进海里";
  $("editor-content").value = bottle?.content ?? "";
  $("editor-name").value = bottle?.thrown.name ?? "";
  $("editor-poke").checked = Boolean(bottle?.poke);
  $("editor-open").value = toLocal(editing.openAt);
  $("editor-open-field").classList.toggle("hidden", Boolean(bottle?.picked)); // 捡走以后定时没有意义了
  $("editor-limits").textContent = `最多 ${limits.images} 张图片，单个文件最大 ${limits.file_mb} MB`;
  // 没开群隔离时所有群都能捡到，不用选
  $("editor-scope-field").classList.toggle("hidden", Boolean(bottle) || !latest.isolated);
  const scopes = latest.summary.scopes.filter((item) => item.scope !== "*");
  $("editor-scope").replaceChildren(el("option", { value: "*" }, "所有群聊和私聊"), ...scopes.map((item) => el("option", { value: item.scope }, item.name)));
  editorScope.sync();
  renderLength();
  renderEditorFiles();
  $("editor").classList.remove("hidden");
  $("editor-content").focus();
}

function renderLength() {
  const length = [...$("editor-content").value.trim()].length; // 按字符数，和后端一致
  $("editor-length").textContent = `${length} / ${latest.limits.text} 字`;
  $("editor-length").classList.toggle("over", length > latest.limits.text);
}

function renderEditorFiles() {
  const rows = editing.files.map((item) => el("div", { class: "attachment" }, el("div", { class: "attachment-row" },
    el("div", { class: "attachment-info" }, el("strong", { title: item.name }, item.name), el("small", {}, `${KINDS[item.kind]} · ${size(item.size)}`)),
    el("button", {
      type: "button", class: "row-action danger-action",
      onclick: () => {
        editing.files = editing.files.filter((other) => other !== item);
        if (item.token) discard([item.token]);
        renderEditorFiles();
      },
    }, "移除"))));
  $("editor-files").replaceChildren(...rows);
  $("editor-files").classList.toggle("hidden", !rows.length);
  const busy = editing.uploading > 0;
  $("editor-add").disabled = $("editor-save").disabled = busy;
  $("editor-add").textContent = busy ? `正在上传，还剩 ${editing.uploading} 个…` : "添加图片或文件";
}

const discard = (tokens) => bridge.apiPost("discard", { tokens }).catch(() => {}); // 清理失败也没关系，后台会定期清

async function uploadFiles(files) {
  const session = editing;
  session.uploading = files.length;
  renderEditorFiles();
  for (const file of files) {
    if (session !== editing) return; // 上传途中关掉了编辑框
    try {
      if (file.size > latest.limits.file_mb * 1024 * 1024) throw new Error(`单个文件最大 ${latest.limits.file_mb} MB`);
      const item = await bridge.upload("upload", file);
      if (session !== editing) {
        discard([item.token]);
        return;
      }
      session.files.push(item);
    } catch (error) {
      if (session !== editing) return;
      notify(`${file.name} 上传失败：${error.message || "请重试"}`, "error");
    }
    session.uploading -= 1;
    renderEditorFiles();
  }
}

function closeEditor(saved = false) {
  const tokens = editing.files.map((item) => item.token).filter(Boolean);
  if (!saved && tokens.length) discard(tokens);
  editing = null;
  $("editor").classList.add("hidden");
  returnFocus?.focus();
}

async function saveEditor(event) {
  event.preventDefault();
  if (!editing || editing.uploading) return;
  const { id, files, openAt } = editing;
  const chosen = $("editor-open").value;
  $("editor-form").inert = true; // 保存期间不能取消或再加附件
  try {
    const result = await bridge.apiPost("save", {
      ...(id === null ? { scope: $("editor-scope").value } : { id }),
      content: $("editor-content").value,
      sender_name: $("editor-name").value,
      poke: $("editor-poke").checked,
      // 没改过就传回原来的时间，输入框只精确到分钟
      open_at: chosen === toLocal(openAt) ? openAt : chosen ? Math.floor(new Date(chosen).getTime() / 1000) : 0,
      keep: files.filter((item) => !item.token).map((item) => item.id),
      uploads: files.filter((item) => item.token).map((item) => item.token),
    });
    closeEditor(true);
    notify(id === null ? `${result.id} 号漂流瓶已经扔进海里` : `${id} 号漂流瓶已保存`, "success");
    if (!batching) state.selected = result.id;
    await reload();
  } catch (error) {
    notify(error.message || "保存失败", "error"); // 留在编辑框里，写好的内容不会丢
  } finally {
    $("editor-form").inert = false;
  }
}

// ---------- 启动 ----------

async function reload() {
  await Promise.all([load(), state.selected ? open(state.selected) : null]);
}

function filter(changes) {
  checked.clear();
  Object.assign(state, changes, { page: 1 });
  load();
}

function turn(step) {
  state.page += step;
  load();
}

function bind() {
  scopeSelect = new CustomSelect($("scope"));
  new CustomSelect($("sort"), { alignRight: true });
  editorScope = new CustomSelect($("editor-scope"));
  $("nav").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.id === "bans-open") return openBans();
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
    await reload();
    $("refresh").disabled = false;
  });
  $("confirm-cancel").addEventListener("click", closeConfirm);
  $("confirm-ok").addEventListener("click", runConfirm);
  $("confirm").addEventListener("click", (event) => event.target === $("confirm") && closeConfirm());
  $("bans-close").addEventListener("click", closeBans);
  $("bans").addEventListener("click", (event) => event.target === $("bans") && closeBans());
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (confirming) closeConfirm();
    else if (!$("bans").classList.contains("hidden")) closeBans();
  });

  $("batch").addEventListener("click", () => setBatch(!batching));
  $("batch-all").addEventListener("click", togglePage);
  $("batch-release").addEventListener("click", () => askRelease([...checked]));
  $("batch-delete").addEventListener("click", () => askDelete([...checked]));

  $("create").addEventListener("click", () => openEditor());
  $("editor-form").addEventListener("submit", saveEditor);
  $("editor-cancel").addEventListener("click", () => closeEditor());
  $("editor-content").addEventListener("input", renderLength);
  $("editor-add").addEventListener("click", () => $("editor-input").click());
  $("editor-input").addEventListener("change", (event) => {
    const files = [...event.target.files];
    event.target.value = ""; // 同一个文件移除后还能再选
    if (files.length) uploadFiles(files);
  });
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
    document.title = bridge.t("views.dashboard.title", "漂流瓶管理");
  });
  await load();
}

start();
