const $ = (id) => document.getElementById(id);
const esc = (v) =>
  String(v ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );

const store = window.ChatStore;
let data = { assets: [], files: [] };
let state = store
  ? store.load()
  : { version: 1, activeId: null, conversations: [] };
let toastTimer = 0;
let saveWarned = false;
let catalogLoading = true;
const SIDEBAR_KEY = "equipment_sidebar_v1";
const app = $("app");
const sidebar = $("sidebar");
const historyList = $("history-list");
const conversationTitle = $("conversation-title");
const sidebarToggle = document.querySelector("[data-sidebar-toggle]");
const sidebarClose = document.querySelector("[data-sidebar-close]");
const sidebarBackdrop = document.querySelector("[data-sidebar-backdrop]");
const thread = $("thread");
const qEl = $("q");
const composer = $("composer");
const dialog = $("dialog");
const dialogTitle = $("dialog-title");
const dialogBody = $("body");
const statusEl = $("status");
const mobileQuery = window.matchMedia("(max-width: 840px)");
const CONTACT_RE =
  /(报修|故障|联系|找谁|电话|售后|厂家|厂商|维保|客服|供应商|坏了|坏掉|失灵|不工作|没反应|损坏|无读数)/;
const GEN_ERROR = {
  disabled: "未配置 DeepSeek 密钥，已保留本地结果。",
  unavailable: "DeepSeek 暂时不可用，已保留本地结果。",
};

function isMobile() {
  return mobileQuery.matches;
}

function say(message) {
  statusEl.textContent = message || "";
}

function toast(message, duration) {
  const el = $("toast");
  if (!message) {
    el.hidden = true;
    return;
  }
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, duration || 3200);
}

async function api(url, body) {
  const form = body instanceof FormData;
  const init = body
    ? {
        method: "POST",
        headers: {
          "X-Equipment": "local",
          ...(form ? {} : { "Content-Type": "application/json" }),
        },
        body: form ? body : JSON.stringify(body),
      }
    : {};
  let r;
  try {
    r = await fetch("/api/" + url, init);
  } catch (e) {
    throw new Error("网络不可用，请检查服务是否运行。");
  }
  let result = null;
  try {
    result = await r.json();
  } catch (e) {
    result = null;
  }
  if (!r.ok) {
    throw new Error(
      (result && typeof result.detail === "string" && result.detail) ||
        "服务返回错误（" + r.status + "）。",
    );
  }
  return result;
}

const assetOf = (code) => data.assets.find((a) => a.code === code) || null;
const telHref = (n) => "tel:" + String(n || "").replace(/[^0-9+]/g, "");
const safeUrl = (u) => (/^https?:\/\//i.test(u || "") ? u : "#");

function activeConversation() {
  return state.conversations.find((c) => c.id === state.activeId) || null;
}

function findConversation(id) {
  return state.conversations.find((c) => c.id === id) || null;
}

function findMessage(conv, id) {
  return (conv && conv.messages.find((m) => m.id === id)) || null;
}

function isBusy(conv) {
  return (
    !!conv &&
    conv.messages.some(
      (m) => m.role === "assistant" && (m.pending || m.generating),
    )
  );
}

function newMessageId() {
  return store ? store.newId("m") : "m_" + Date.now() + "_" + Math.random();
}

function makeTitle(text) {
  const clean = String(text || "")
    .replace(/\s+/g, " ")
    .trim();
  return clean.length > 80 ? clean.slice(0, 80) + "…" : clean || "新对话";
}

function formatTime(ts) {
  const d = new Date(Number(ts) || Date.now());
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) {
    return (
      String(d.getHours()).padStart(2, "0") +
      ":" +
      String(d.getMinutes()).padStart(2, "0")
    );
  }
  const yesterday = new Date(
    now.getFullYear(),
    now.getMonth(),
    now.getDate() - 1,
  );
  if (
    d.getFullYear() === yesterday.getFullYear() &&
    d.getMonth() === yesterday.getMonth() &&
    d.getDate() === yesterday.getDate()
  ) {
    return "昨天";
  }
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return d.getFullYear() === now.getFullYear()
    ? month + "-" + day
    : d.getFullYear() + "-" + month + "-" + day;
}

function saveState() {
  if (!store) {
    if (!saveWarned) {
      saveWarned = true;
      toast("历史记录不可用：浏览器存储模块未加载。", 6000);
    }
    return false;
  }
  const ok = store.save(state);
  if (ok) {
    saveWarned = false;
    return true;
  }
  if (!saveWarned) {
    saveWarned = true;
    toast("历史记录保存失败：浏览器存储不可用或空间不足。", 6000);
  }
  return false;
}

function scrollBottom() {
  requestAnimationFrame(() => {
    if (thread.clientHeight === 0) return;
    thread.scrollTop = thread.scrollHeight;
  });
}

function setEmpty(empty) {
  app.dataset.empty = empty ? "true" : "false";
}

function autoGrow() {
  qEl.style.height = "auto";
  qEl.style.height = Math.min(qEl.scrollHeight, 180) + "px";
}

function readSidebarPref() {
  try {
    return localStorage.getItem(SIDEBAR_KEY) !== "closed";
  } catch (e) {
    return true;
  }
}

function writeSidebarPref(open) {
  try {
    localStorage.setItem(SIDEBAR_KEY, open ? "open" : "closed");
  } catch (e) {}
}

function setSidebar(open, opts) {
  opts = opts || {};
  const wasOpen = app.dataset.sidebar === "open";
  app.dataset.sidebar = open ? "open" : "closed";
  if (sidebar) {
    sidebar.inert = !open;
    if (open) {
      sidebar.removeAttribute("aria-hidden");
    } else {
      sidebar.setAttribute("aria-hidden", "true");
    }
  }
  if (sidebarToggle) {
    sidebarToggle.setAttribute("aria-expanded", String(open));
    sidebarToggle.setAttribute("aria-label", open ? "收起侧栏" : "展开侧栏");
  }
  if (open && !wasOpen && isMobile() && opts.focus !== false) {
    requestAnimationFrame(() => {
      const target = sidebar && sidebar.querySelector("[data-sidebar-close]");
      if (target) target.focus();
    });
  }
  if (!open && wasOpen && sidebar && sidebar.contains(document.activeElement)) {
    if (sidebarToggle) sidebarToggle.focus();
  }
  if (opts.persist !== false && !isMobile()) writeSidebarPref(open);
}

function closeMobileSidebar() {
  if (isMobile() && app.dataset.sidebar === "open") setSidebar(false);
}

function onMobileChange() {
  if (isMobile()) {
    setSidebar(false, { persist: false, focus: false });
  } else {
    setSidebar(readSidebarPref(), { persist: false, focus: false });
  }
}

function initSidebar() {
  if (isMobile()) {
    setSidebar(false, { persist: false, focus: false });
  } else {
    setSidebar(readSidebarPref(), { persist: false, focus: false });
  }
  if (mobileQuery.addEventListener) {
    mobileQuery.addEventListener("change", onMobileChange);
  } else if (mobileQuery.addListener) {
    mobileQuery.addListener(onMobileChange);
  }
}

function hitButton(h) {
  return (
    'data-file="' + esc(h.file_id) + '" data-part="' + esc(h.id) + '"'
  );
}

function citeBlock(h, i) {
  return (
    '<button type="button" class="evidence-row" ' +
    hitButton(h) +
    ">" +
    '<span class="num">[' +
    i +
    "]</span>" +
    '<span class="ev-main"><b>' +
    esc(h.title || "资料") +
    "</b><small>" +
    esc(h.loc || "") +
    (h.kind ? " · " + esc(h.kind) : "") +
    "</small></span></button>"
  );
}

function evidenceBlock(r) {
  if (!r.hits || !r.hits.length) return "";
  if (r.hits.every((h) => h.kind === "现场 SOP")) {
    return (
      '<div class="evidence sop"><div class="evidence-title">SOP 原文</div>' +
      r.hits
        .map(
          (h, i) =>
            '<div class="sop-part"><p>' +
            esc(h.text || "") +
            "</p>" +
            citeBlock(h, i + 1) +
            "</div>",
        )
        .join("") +
      "</div>"
    );
  }
  return (
    '<div class="evidence"><div class="evidence-title">依据</div>' +
    r.hits.map((h, i) => citeBlock(h, i + 1)).join("") +
    "</div>"
  );
}

function relatedBlock(r) {
  if (
    r.state !== "answer" ||
    !r.files ||
    !r.files.length ||
    (r.hits && r.hits.length)
  ) {
    return "";
  }
  const rows = r.files
    .map(
      (d) =>
        '<button type="button" class="evidence-row" data-file="' +
        esc(d.id) +
        '"><span class="ev-main"><b>' +
        esc(d.title || d.name || "资料") +
        "</b><small>" +
        esc(d.kind || "") +
        (d.revision ? " · 版本 " + esc(d.revision) : "") +
        "</small></span></button>",
    )
    .join("");
  return (
    '<div class="evidence"><div class="evidence-title">相关资料</div>' +
    rows +
    "</div>"
  );
}

function refCite(r) {
  if (!r.ref) return "";
  const idx = r.hits ? r.hits.findIndex((h) => h.id === r.ref) : -1;
  if (idx < 0) return "";
  return (
    ' <button type="button" class="ref" ' +
    hitButton(r.hits[idx]) +
    ' aria-label="查看第 ' +
    (idx + 1) +
    ' 条依据">[' +
    (idx + 1) +
    "]</button>"
  );
}

function contactsBlock(asset) {
  if (!asset) return "";
  const s = asset.supplier;
  const m = asset.maker;
  let html = '<div class="contacts">';
  html +=
    '<div class="contact-item"><div class="contact-head">签约维保商</div>';
  if (s && (s.company || s.phone)) {
    html +=
      '<div class="contact-body"><b>' +
      esc(s.company || "") +
      "</b>" +
      (s.person ? "<span>" + esc(s.person) + "</span>" : "") +
      '<div class="contact-links">' +
      (s.phone
        ? '<a href="' + esc(telHref(s.phone)) + '">' + esc(s.phone) + "</a>"
        : "") +
      (s.file_id
        ? '<button type="button" class="link" data-file="' +
          esc(s.file_id) +
          '">查看登记来源</button>'
        : "") +
      '<button type="button" class="link" data-contact="' +
      esc(asset.code) +
      '">更新联系人</button>' +
      "</div></div>";
  } else {
    html +=
      '<div class="contact-body"><span class="muted">未登记签约维保商</span>' +
      '<button type="button" class="link" data-contact="' +
      esc(asset.code) +
      '">登记联系人</button></div>';
  }
  html += "</div>";
  if (m && (m.title || m.phone)) {
    html +=
      '<div class="contact-item"><div class="contact-head">厂家售后</div><div class="contact-body"><b>' +
      esc(m.title || "") +
      "</b>" +
      '<div class="contact-links">' +
      (m.phone
        ? '<a href="' + esc(telHref(m.phone)) + '">' + esc(m.phone) + "</a>"
        : "") +
      (m.email
        ? '<a href="mailto:' + esc(m.email) + '">邮件联系厂家</a>'
        : "") +
      (m.source
        ? '<a href="' +
          esc(safeUrl(m.source)) +
          '" target="_blank" rel="noopener">官网来源</a>'
        : "") +
      "</div></div></div>";
  }
  html += "</div>";
  return html;
}

function reportCite(r, i) {
  const h = r.hits ? r.hits[i - 1] : null;
  if (!h) return "[" + esc(i) + "]";
  return (
    '<button type="button" class="ref" ' +
    hitButton(h) +
    ' aria-label="查看引用 ' +
    esc(i) +
    '">[' +
    esc(i) +
    "]</button>"
  );
}

function reportBlock(r, generating) {
  const g = r.generation;
  let html = '<div class="report">';
  if (g && g.answer) {
    html +=
      '<div class="report-head">DeepSeek 报修建议</div>' +
      '<div class="report-body">' +
      esc(g.answer).replace(/\n/g, "<br>") +
      "</div>" +
      '<small class="report-meta">' +
      esc(g.model || "") +
      " · " +
      esc(g.tokens ?? "") +
      " tokens" +
      (g.citations && g.citations.length
        ? " · 引用 " + g.citations.map((i) => reportCite(r, i)).join(" ")
        : "") +
      "</small>";
  } else {
    html +=
      '<button type="button" class="primary" data-generate' +
      (generating ? " disabled" : "") +
      ">" +
      (generating ? "DeepSeek 正在生成…" : "用 DeepSeek 生成报修建议") +
      "</button>" +
      '<small class="hint">只发送标准化报修问题和公开摘录，可能产生 API 费用。</small>';
    if (r.generation_error && !generating) {
      html +=
        '<div class="error" role="alert">' +
        esc(
          GEN_ERROR[r.generation_error] ||
            "模型答复未通过校验，已保留本地结果。",
        ) +
        "</div>";
    }
  }
  html += "</div>";
  return html;
}

function stripContactStatus(text) {
  return String(text || "")
    .split("\n")
    .filter(
      (line) =>
        !/(未登记签约维保商|已找到登记的维保联系人|请联系下方登记的签约维保商|可先咨询下方厂家支持|请补充维保联系人)/.test(
          line,
        ),
    )
    .join("\n")
    .trim();
}

function renderAssistant(el, r, question, generating) {
  const asset = r.asset || null;
  const showContacts =
    !!asset && (CONTACT_RE.test(question || "") || !!r.report_available);
  let html = "";
  if (asset) {
    html +=
      '<div class="answer-meta">' +
      esc(asset.code || "") +
      (asset.name ? " · " + esc(asset.name) : "") +
      (r.method === "deepseek" && !r.report_available
        ? " · AI 生成"
        : "") +
      "</div>";
  } else if (r.intent === "chat") {
    html +=
      '<div class="answer-meta">维册助手' +
      (r.method === "deepseek_chat" ? " · AI 生成" : "") +
      "</div>";
  }
  if (r.state === "answer") {
    let text =
      r.text ||
      (asset
        ? "已确认 " + asset.code + "。请继续说明要查询的参数或现场问题。"
        : "没有足够的文字证据，请查阅原件或补充资料。");
    if (showContacts) text = stripContactStatus(text);
    const cite = refCite(r);
    if (text || cite) {
      html +=
        '<div class="answer">' +
        esc(text).replace(/\n/g, "<br>") +
        cite +
        "</div>";
    }
  } else if (r.state === "missing") {
    const text = showContacts
      ? stripContactStatus(r.text || "没有找到足够的依据。")
      : r.text || "没有找到足够的依据。";
    if (text) {
      html += '<div class="answer missing">' + esc(text) + "</div>";
    }
  } else if (r.state === "choose") {
    const text = r.text || "请选择设备型号。";
    html += '<div class="answer">' + esc(text) + "</div>";
    const choices = (r.choices || [])
      .map((code) => {
        const a = assetOf(code);
        return (
          '<button type="button" class="choice" data-code="' +
          esc(code) +
          '"><b>' +
          esc(code) +
          "</b>" +
          (a && a.name ? "<small>" + esc(a.name) + "</small>" : "") +
          "</button>"
        );
      })
      .join("");
    if (choices) html += '<div class="choices">' + choices + "</div>";
  }
  if (showContacts) html += contactsBlock(asset);
  if (r.generation_error && !r.report_available) {
    html +=
      '<div class="hint" role="status">' +
      esc(
        GEN_ERROR[r.generation_error] ||
          "AI 生成未通过校验，已回退本地依据。",
      ) +
      "</div>";
  }
  if (r.report_available) html += reportBlock(r, generating);
  html += evidenceBlock(r) + relatedBlock(r);
  el.innerHTML = html;
}

function renderAssistantMessage(el, msg) {
  if (msg.pending) {
    el.innerHTML =
      '<div class="answer loading"><span class="spinner" aria-hidden="true"></span><span>正在核对设备与资料…</span></div>';
    return;
  }
  if (msg.response) {
    renderAssistant(el, msg.response, msg.question || "", !!msg.generating);
    if (msg.error) {
      const error = document.createElement("div");
      error.className = "answer error";
      error.setAttribute("role", "alert");
      error.textContent = msg.error;
      el.appendChild(error);
    }
    return;
  }
  if (msg.error) {
    el.innerHTML =
      '<div class="answer error" role="alert">' + esc(msg.error) + "</div>";
    return;
  }
  el.innerHTML =
    '<div class="answer loading"><span class="spinner" aria-hidden="true"></span><span>正在核对设备与资料…</span></div>';
}

function renderHistory() {
  if (!historyList) return;
  const top = historyList.scrollTop;
  const items = state.conversations
    .slice()
    .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  if (!items.length) {
    historyList.innerHTML = '<p class="history-empty">还没有历史对话</p>';
    return;
  }
  historyList.innerHTML = items
    .map((conv) => {
      const active = conv.id === state.activeId;
      const pending = conv.messages.some(
        (m) => m.role === "assistant" && m.pending,
      );
      const generating = conv.messages.some(
        (m) => m.role === "assistant" && m.generating,
      );
      const meta = pending
        ? "正在回答…"
        : generating
          ? "正在生成…"
          : formatTime(conv.updatedAt);
      return (
        '<div class="history-item' +
        (active ? " active" : "") +
        '" data-conversation-item="' +
        esc(conv.id) +
        '">' +
        '<button type="button" class="history-open" data-conversation="' +
        esc(conv.id) +
        '" aria-current="' +
        (active ? "true" : "false") +
        '" title="' +
        esc(conv.title) +
        '">' +
        '<span class="history-title">' +
        esc(conv.title) +
        "</span>" +
        '<span class="history-meta">' +
        esc(meta) +
        "</span></button>" +
        '<button type="button" class="history-delete" data-delete-conversation="' +
        esc(conv.id) +
        '" aria-label="删除对话：' +
        esc(conv.title) +
        '" title="删除对话">' +
        '<svg aria-hidden="true" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="m7 7 10 10M17 7 7 17"/></svg>' +
        "</button></div>"
      );
    })
    .join("");
  historyList.scrollTop = top;
  const activeItem = historyList.querySelector(".history-item.active");
  if (activeItem) {
    const listRect = historyList.getBoundingClientRect();
    const itemRect = activeItem.getBoundingClientRect();
    if (itemRect.top < listRect.top) {
      historyList.scrollTop -= listRect.top - itemRect.top;
    } else if (itemRect.bottom > listRect.bottom) {
      historyList.scrollTop += itemRect.bottom - listRect.bottom;
    }
  }
}

function renderTitle() {
  const conv = activeConversation();
  const title = conv ? conv.title : "新对话";
  if (conversationTitle) {
    conversationTitle.textContent = title;
    conversationTitle.title = title;
  }
}

function renderThread() {
  thread.replaceChildren();
  const conv = activeConversation();
  if (!conv || !conv.messages.length) {
    setEmpty(true);
    return;
  }
  setEmpty(false);
  for (const msg of conv.messages) {
    const el = document.createElement("div");
    el.className = "msg " + (msg.role === "user" ? "user" : "assistant");
    el.dataset.msgId = msg.id;
    if (msg.role === "user") {
      el.innerHTML = '<div class="bubble">' + esc(msg.text) + "</div>";
    } else {
      renderAssistantMessage(el, msg);
    }
    thread.appendChild(el);
  }
}

function updateComposer() {
  const conv = activeConversation();
  const blocked = catalogLoading || isBusy(conv);
  qEl.disabled = blocked;
  const send = composer.querySelector(".send");
  if (send) send.disabled = blocked;
  if (!blocked) autoGrow();
}

function renderActive(opts) {
  opts = opts || {};
  const keepScroll = !!opts.keepScroll;
  const top = thread.scrollTop;
  renderThread();
  renderTitle();
  updateComposer();
  if (keepScroll) {
    requestAnimationFrame(() => {
      thread.scrollTop = top;
    });
  } else {
    scrollBottom();
  }
}

function newChat() {
  state.activeId = null;
  saveState();
  qEl.value = "";
  autoGrow();
  say("");
  closeMobileSidebar();
  if (dialog.open) dialog.close();
  renderHistory();
  renderActive();
  qEl.focus();
}

function selectConversation(id) {
  const conv = findConversation(id);
  if (!conv) return;
  if (state.activeId === id) {
    closeMobileSidebar();
    return;
  }
  state.activeId = id;
  saveState();
  qEl.value = "";
  autoGrow();
  say("");
  closeMobileSidebar();
  renderHistory();
  renderActive();
}

function deleteConversation(id) {
  const conv = findConversation(id);
  if (!conv) return;
  if (!window.confirm("删除这个历史对话？删除后无法恢复。")) return;
  const wasActive = state.activeId === id;
  store.remove(state, id);
  if (wasActive) {
    const next = state.conversations
      .slice()
      .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))[0];
    state.activeId = next ? next.id : null;
  }
  saveState();
  renderHistory();
  if (wasActive) {
    qEl.value = "";
    autoGrow();
    say("");
    renderActive();
  }
}

function sendQuestion(text) {
  const question = String(text || "").trim();
  if (!question) return;
  let conv = activeConversation();
  if (conv && isBusy(conv)) return;
  if (!conv) conv = store.create(state, makeTitle(question));
  if (!conv) return;
  const previous = conv.messages.at(-1);
  const choice = previous?.role === "assistant" ? previous.response : null;
  const typedCode = question.toUpperCase().replace(/[－–]/g, "-");
  const code =
    previous?.question &&
    choice?.state === "choose" &&
    choice.can_select &&
    assetOf(typedCode) &&
    (!choice.choices?.length || choice.choices.includes(typedCode))
      ? typedCode
      : undefined;
  const requestQuestion = code ? previous.question : question;
  conv.updatedAt = Date.now();
  const userMessage = {
    id: newMessageId(),
    role: "user",
    text: question,
  };
  const assistantMessage = {
    id: newMessageId(),
    role: "assistant",
    question: requestQuestion,
    code,
    response: null,
    pending: true,
    generating: false,
    error: null,
  };
  conv.messages.push(userMessage, assistantMessage);
  saveState();
  qEl.value = "";
  autoGrow();
  closeMobileSidebar();
  renderHistory();
  renderActive();
  say("正在核对设备与资料…");
  requestAnswer(conv.id, assistantMessage.id, requestQuestion, code, false);
}

function chooseCode(convId, msgId, code) {
  const conv = findConversation(convId);
  if (!conv) return;
  const msg = findMessage(conv, msgId);
  if (!msg || msg.role !== "assistant" || msg.pending || msg.generating) return;
  msg.code = code;
  msg.error = null;
  msg.pending = true;
  conv.updatedAt = Date.now();
  saveState();
  renderHistory();
  renderActive();
  say("正在核对设备与资料…");
  requestAnswer(convId, msgId, msg.question || "", code, false);
}

function generateReport(convId, msgId) {
  const conv = findConversation(convId);
  if (!conv) return;
  const msg = findMessage(conv, msgId);
  if (
    !msg ||
    msg.role !== "assistant" ||
    !msg.response ||
    msg.pending ||
    msg.generating
  ) {
    return;
  }
  if (!msg.response.report_available || msg.response.generation) return;
  msg.generating = true;
  msg.error = null;
  conv.updatedAt = Date.now();
  saveState();
  renderHistory();
  renderActive();
  say("正在生成报修建议…");
  const code =
    msg.code || (msg.response.asset && msg.response.asset.code) || undefined;
  requestAnswer(convId, msgId, msg.question || "", code, true);
}

function collectHistory(conv, beforeMsgId) {
  if (!conv || !Array.isArray(conv.messages)) return [];
  const turns = [];
  for (const m of conv.messages) {
    if (m.id === beforeMsgId) break;
    if (m.role === "user") {
      const t = String(m.text || "").trim();
      if (t) turns.push({ role: "user", content: t.slice(0, 600) });
    } else if (m.role === "assistant" && m.response && !m.pending) {
      const ans = String(m.response.text || "").trim();
      const codePrefix =
        m.response.asset && m.response.asset.code
          ? `[${m.response.asset.code}] `
          : "";
      if (ans) {
        turns.push({
          role: "assistant",
          content: (codePrefix + ans).slice(0, 600),
        });
      }
    }
  }
  // 去掉紧贴当前待回答消息的本轮用户提问，只保留之前的历史轮次（最多 6 条 = 3 轮）
  if (turns.length && turns[turns.length - 1].role === "user") {
    turns.pop();
  }
  return turns.slice(-6);
}

async function requestAnswer(convId, msgId, question, code, deepseek) {
  const body = { question };
  if (code) body.code = code;
  if (deepseek) {
    body.deepseek = true;
  } else {
    body.generate = true;
    const convForHistory = findConversation(convId);
    const history = collectHistory(convForHistory, msgId);
    if (history.length) body.history = history;
  }
  let response;
  try {
    response = await api("ask", body);
  } catch (e) {
    const conv = findConversation(convId);
    if (!conv) return;
    const msg = findMessage(conv, msgId);
    if (!msg) return;
    if (deepseek) {
      msg.generating = false;
      msg.response = Object.assign({}, msg.response || {}, {
        generation: null,
        generation_error: "unavailable",
      });
    } else {
      msg.pending = false;
      msg.error = e.message || "请求失败，请重试。";
    }
    conv.updatedAt = Date.now();
    saveState();
    renderHistory();
    if (state.activeId === convId) {
      renderActive();
      say(deepseek ? "模型生成失败，已保留本地结果。" : msg.error);
    } else {
      updateComposer();
    }
    toast(
      deepseek
        ? "DeepSeek 暂时不可用，已保留本地结果。"
        : e.message || "请求失败，请重试。",
      6000,
    );
    return;
  }

  const conv = findConversation(convId);
  if (!conv) return;
  const msg = findMessage(conv, msgId);
  if (!msg) return;
  if (deepseek) {
    msg.response = Object.assign({}, msg.response || {}, {
      generation: response.generation || null,
      generation_error: response.generation_error || null,
    });
    msg.generating = false;
    msg.error = null;
  } else {
    msg.response = response;
    msg.pending = false;
    msg.generating = false;
    msg.error = null;
    if (response.asset && response.asset.code) msg.code = response.asset.code;
  }
  conv.updatedAt = Date.now();
  saveState();
  renderHistory();
  if (state.activeId === convId) {
    renderActive();
    if (deepseek) {
      say(
        msg.response.generation_error
          ? "模型生成失败，已保留本地结果。"
          : "报修建议已生成。",
      );
    } else {
      say(
        response.state === "choose"
          ? response.text || "请选择设备型号。"
          : response.state === "missing"
            ? "没有找到足够依据。"
            : response.method === "deepseek"
              ? "AI 回答已生成。"
              : response.method === "deepseek_chat"
                ? "AI 回复已生成。"
              : "回答已更新。",
      );
    }
  } else {
    updateComposer();
  }
}

function openDialog(title, content, size) {
  dialogTitle.textContent = title;
  dialog.classList.toggle("wide", size === "wide");
  dialog.classList.toggle("viewer", size === "viewer");
  dialogBody.onclick = null;
  dialogBody.onchange = null;
  dialogBody.innerHTML = content;
  if (!dialog.open) dialog.showModal();
  dialogBody.scrollTop = 0;
}

async function openReader(fileId, partId) {
  openDialog(
    "正在加载资料…",
    '<div class="loading"><span class="spinner" aria-hidden="true"></span><span>正在读取原件…</span></div>',
    "viewer",
  );
  try {
    const doc = await api("files/" + encodeURIComponent(fileId));
    renderReader(doc, partId);
  } catch (e) {
    dialogBody.innerHTML =
      '<div class="answer error" role="alert">' +
      esc(e.message || "资料加载失败。") +
      "</div>";
  }
}

function versionSelect(doc) {
  if (!doc.history || doc.history.length <= 1) return "";
  return (
    '<select class="version" aria-label="资料版本">' +
    doc.history
      .map(
        (d, i) =>
          '<option value="' +
          esc(d.id) +
          '"' +
          (d.id === doc.id ? " selected" : "") +
          ">版本 " +
          esc(d.revision) +
          (i === 0 ? "（当前）" : "") +
          "</option>",
      )
      .join("") +
    "</select>"
  );
}

function renderReader(doc, partId) {
  openDialog(doc.title || doc.name || "资料", "", "viewer");
  const target =
    (doc.parts || []).find((p) => String(p.id) === String(partId)) ||
    (doc.parts || [])[0] ||
    null;
  const isPdf = /\.pdf$/i.test(doc.name || "");
  const tools =
    '<div class="reader-tools">' +
    versionSelect(doc) +
    '<a class="link" download href="/api/files/' +
    encodeURIComponent(doc.id) +
    '/original">下载原件</a></div>';
  const onVersion = (e) => {
    if (e.target.matches(".version")) {
      openReader(e.target.value, partId);
    }
  };

  if (!isPdf) {
    const partsHtml = (doc.parts || [])
      .map(
        (p) =>
          '<article class="passage' +
          (target && p.id === target.id ? " selected" : "") +
          '" data-part-id="' +
          esc(p.id) +
          '"><small>' +
          esc(p.loc || "") +
          "</small><p>" +
          esc(p.text || "").replace(/\n/g, "<br>") +
          "</p></article>",
      )
      .join("");
    dialogBody.innerHTML =
      tools +
      '<div class="passages" tabindex="-1">' +
      (partsHtml || '<p class="muted">无可显示正文。</p>') +
      "</div>";
    dialogBody.onchange = onVersion;
    const selected = dialogBody.querySelector(".passage.selected");
    if (selected) {
      requestAnimationFrame(() => selected.scrollIntoView({ block: "center" }));
    }
    return;
  }

  const pageOf = (p) => {
    const m = String((p && p.loc) || "").match(/\d+/);
    return m ? Number(m[0]) : null;
  };
  let start = pageOf(target);
  if (!start) start = 1;
  const count =
    doc.pages || Math.max(1, ...(doc.parts || []).map(pageOf).filter(Boolean));
  let page = Math.min(Math.max(1, start), count);
  let zoomed = false;

  const draw = () => {
    dialogBody.innerHTML =
      tools +
      '<div class="pdf-bar"><button type="button" class="ghost" data-prev' +
      (page <= 1 ? " disabled" : "") +
      ">上一页</button><span class=\"page-ind\">第 " +
      page +
      " / " +
      count +
      " 页</span><button type=\"button\" class=\"ghost\" data-next" +
      (page >= count ? " disabled" : "") +
      ">下一页</button></div>" +
      '<figure class="paper' +
      (zoomed ? " zoomed" : "") +
      '"><img src="/api/files/' +
      encodeURIComponent(doc.id) +
      "/pages/" +
      page +
      '" alt="' +
      esc((doc.title || doc.name || "资料") + " 第 " + page + " 页") +
      '" title="点击缩放"></figure>';
    dialogBody.scrollTop = 0;
  };
  draw();

  dialogBody.onclick = (e) => {
    const t = e.target;
    if (t.closest("[data-prev]") && page > 1) {
      page--;
      draw();
      return;
    }
    if (t.closest("[data-next]") && page < count) {
      page++;
      draw();
      return;
    }
    if (t.tagName === "IMG") {
      zoomed = !zoomed;
      const fig = t.closest("figure");
      if (fig) fig.classList.toggle("zoomed", zoomed);
    }
  };
  dialogBody.onchange = onVersion;
}

function fileRow(d) {
  const ext = String(d.name || "").split(".").pop().toUpperCase() || "FILE";
  return (
    '<button type="button" class="file" data-file="' +
    esc(d.id) +
    '"><em class="ext' +
    (ext === "PDF" ? " pdf" : "") +
    '">' +
    esc(ext) +
    "</em><span>" +
    esc(d.title || d.name || "资料") +
    "<small>" +
    esc((d.scopes || []).join(" / ")) +
    (d.kind ? " · " + esc(d.kind) : "") +
    " · 版本 " +
    esc(d.revision ?? 1) +
    "</small></span></button>"
  );
}

function openLibrary() {
  const list = () => {
    const filter = dialogBody.querySelector("#filter");
    const k = filter ? filter.value.trim().toLowerCase() : "";
    const rows = data.files
      .filter((d) =>
        [d.name, d.title, d.kind, ...(d.scopes || [])]
          .join(" ")
          .toLowerCase()
          .includes(k),
      )
      .map(fileRow)
      .join("");
    dialogBody.querySelector("#files").innerHTML =
      rows || '<p class="muted">未找到匹配资料</p>';
  };
  openDialog(
    "资料库",
    '<div class="library-bar"><input id="filter" type="search" aria-label="筛选资料" placeholder="按型号、文件名、标题、类别筛选" autocomplete="off"><button type="button" class="primary" data-add>添加资料</button></div><div id="files" class="file-list"></div>',
    "wide",
  );
  const input = dialogBody.querySelector("#filter");
  input.oninput = list;
  list();
  input.focus();
}

function openUpload() {
  const opts =
    data.assets
      .map(
        (a) =>
          '<option value="' +
          esc(a.code) +
          '">' +
          esc(a.code + " · " + (a.name || "")) +
          "</option>",
      )
      .join("") + '<option value="">＋ 新增型号</option>';
  openDialog(
    "添加资料",
    '<form id="upload" class="fields" novalidate>' +
      '<label>型号<select name="code" required>' +
      opts +
      "</select></label>" +
      '<div class="new-model" hidden>' +
      '<label>新型号（字母、数字、点、短横线或下划线）<input name="model" maxlength="60" autocomplete="off"></label>' +
      '<label>设备名称<input name="name" maxlength="80" autocomplete="off"></label>' +
      '<label>厂家<input name="brand" maxlength="80" autocomplete="off"></label>' +
      "</div>" +
      '<label>类别<select name="kind"><option>使用手册</option><option>产品资料</option><option>安装说明</option><option>现场 SOP</option></select></label>' +
      '<label class="check" hidden><input type="checkbox" name="approved" value="true"> 已由现场负责人确认规程适用此型号</label>' +
      '<label>文件<input required name="file" type="file" accept=".pdf,.txt,.md,.docx,.xlsx,.html,.htm"></label>' +
      '<small class="hint">支持 PDF、DOCX、XLSX、TXT、Markdown、HTML；同型号同类同名资料更新时保留旧版。</small>' +
      '<div class="error" role="alert"></div>' +
      '<button type="submit" class="primary">保存并建立索引</button>' +
      "</form>",
  );
  const f = dialogBody.querySelector("#upload");
  const sel = f.elements.code;
  const newBox = f.querySelector(".new-model");
  const kind = f.elements.kind;
  const checkBox = f.querySelector(".check");
  sel.onchange = () => {
    newBox.hidden = sel.value !== "";
  };
  kind.onchange = () => {
    const sop = kind.value === "现场 SOP";
    checkBox.hidden = !sop;
    f.elements.approved.required = sop;
    if (!sop) f.elements.approved.checked = false;
  };
  f.onsubmit = async (e) => {
    e.preventDefault();
    const err = f.querySelector(".error");
    err.textContent = "";
    const codeRaw = sel.value
      ? sel.value
      : String(f.elements.model.value || "")
          .trim()
          .toUpperCase();
    if (!codeRaw) {
      err.textContent = "请填写新型号。";
      return;
    }
    if (!sel.value && !/^[A-Z0-9._-]{1,60}$/.test(codeRaw)) {
      err.textContent = "型号只能包含字母、数字、点、短横线或下划线。";
      return;
    }
    if (kind.value === "现场 SOP" && !f.elements.approved.checked) {
      err.textContent = "现场 SOP 需由负责人确认适用此型号。";
      return;
    }
    const file = f.elements.file.files && f.elements.file.files[0];
    if (!file) {
      err.textContent = "请选择要上传的文件。";
      return;
    }
    const fd = new FormData();
    fd.set("file", file);
    fd.set("code", codeRaw);
    fd.set("kind", kind.value);
    fd.set(
      "name",
      sel.value ? "" : String(f.elements.name.value || "").trim(),
    );
    fd.set(
      "brand",
      sel.value ? "" : String(f.elements.brand.value || "").trim(),
    );
    if (kind.value === "现场 SOP") {
      fd.set("approved", f.elements.approved.checked ? "true" : "false");
    }
    const btn = f.querySelector('button[type="submit"]');
    btn.disabled = true;
    btn.textContent = "正在保存…";
    try {
      await api("files", fd);
      await loadCatalog(true);
      if (dialog.open) dialog.close();
      toast("资料已归档，可查询原文。");
    } catch (ex) {
      err.textContent = ex.message || "保存失败。";
      btn.disabled = false;
      btn.textContent = "重试";
    }
  };
}

function openContact(code) {
  const a = assetOf(code) || { code };
  const s = a.supplier || {};
  const fields = [
    ["company", "签约单位"],
    ["person", "联系人或值班岗位"],
    ["phone", "联系电话"],
    ["source", "依据（合同编号、来源与核实日期）"],
  ];
  openDialog(
    "登记维保联系人 · " + code,
    '<form id="supplier" class="fields" novalidate>' +
      fields
        .map(
          ([k, label]) =>
            "<label>" +
            label +
            '<input required name="' +
            k +
            '" value="' +
            esc(s[k] || "") +
            '"' +
            (k === "phone" ? ' type="tel"' : "") +
            ' autocomplete="off"></label>',
        )
        .join("") +
      '<small class="hint">联系人保存在本机服务，仅此浏览器可见。</small>' +
      '<div class="error" role="alert"></div>' +
      '<button type="submit" class="primary">保存联系人</button></form>',
  );
  const f = dialogBody.querySelector("#supplier");
  f.onsubmit = async (e) => {
    e.preventDefault();
    const err = f.querySelector(".error");
    err.textContent = "";
    const payload = { code };
    let ok = true;
    fields.forEach(([k, label]) => {
      const v = String(f.elements[k].value || "").trim();
      if (!v) {
        if (!err.textContent) err.textContent = "请填写" + label + "。";
        ok = false;
      }
      payload[k] = v;
    });
    if (!ok) return;
    const btn = f.querySelector('button[type="submit"]');
    btn.disabled = true;
    btn.textContent = "正在保存…";
    try {
      await api("supplier", payload);
      const refreshed = await loadCatalog(true);
      if (dialog.open) dialog.close();
      toast(
        refreshed
          ? "维保联系人已保存。"
          : "联系人已保存，但目录刷新失败，请刷新页面。",
      );
    } catch (ex) {
      err.textContent = ex.message || "保存失败。";
      btn.disabled = false;
      btn.textContent = "重试";
    }
  };
}

function refreshStoredAssets() {
  let changed = false;
  for (const conv of state.conversations) {
    for (const msg of conv.messages) {
      if (
        msg.role !== "assistant" ||
        !msg.response ||
        !msg.response.asset
      ) {
        continue;
      }
      const asset = assetOf(msg.response.asset.code);
      if (!asset) continue;
      if (msg.response.asset !== asset) changed = true;
      msg.response.asset = asset;
      if (asset.code && msg.code !== asset.code) msg.code = asset.code;
    }
  }
  return changed;
}

async function loadCatalog(silent) {
  try {
    const v = await api("catalog");
    data = {
      assets: (v && v.assets) || [],
      files: (v && v.files) || [],
    };
    const changed = refreshStoredAssets();
    if (changed) saveState();
    if (activeConversation()) renderActive({ keepScroll: true });
    return true;
  } catch (e) {
    toast(
      (silent ? "资料目录刷新失败：" : "资料目录加载失败：") +
        (e.message || "请稍后重试。"),
      6000,
    );
    return false;
  }
}

composer.addEventListener("submit", (e) => {
  e.preventDefault();
  const question = qEl.value.trim();
  if (!question) return;
  sendQuestion(question);
});

qEl.addEventListener("keydown", (e) => {
  if (
    e.key === "Enter" &&
    !e.shiftKey &&
    !e.isComposing &&
    e.keyCode !== 229
  ) {
    e.preventDefault();
    composer.requestSubmit
      ? composer.requestSubmit()
      : composer.dispatchEvent(new Event("submit", { cancelable: true }));
  }
});
qEl.addEventListener("input", autoGrow);

function closeDialog() {
  if (dialog.open) dialog.close();
}

document.addEventListener("click", async (e) => {
  const btn = e.target.closest(
    "button, [data-close], [data-sidebar-backdrop]",
  );
  if (!btn) return;
  const d = btn.dataset;
  try {
    if ("close" in d) {
      closeDialog();
      return;
    }
    if ("sidebarToggle" in d) {
      setSidebar(app.dataset.sidebar !== "open");
      return;
    }
    if ("sidebarClose" in d) {
      setSidebar(false);
      return;
    }
    if ("sidebarBackdrop" in d) {
      setSidebar(false);
      if (sidebarToggle) sidebarToggle.focus();
      return;
    }
    if ("new" in d) {
      newChat();
      return;
    }
    if ("library" in d) {
      closeMobileSidebar();
      openLibrary();
      return;
    }
    if (d.add !== undefined) {
      openUpload();
      return;
    }
    if (d.file) {
      await openReader(d.file, d.part || null);
      return;
    }
    if (d.part && !d.file) return;
    if (d.contact) {
      openContact(d.contact);
      return;
    }
    if ("generate" in d) {
      const box = btn.closest(".msg.assistant");
      const msgId = box && box.dataset.msgId;
      const conv = activeConversation();
      if (!msgId || !conv) return;
      generateReport(conv.id, msgId);
      return;
    }
    if (d.code) {
      const box = btn.closest(".msg.assistant");
      const msgId = box && box.dataset.msgId;
      const conv = activeConversation();
      if (!msgId || !conv) return;
      chooseCode(conv.id, msgId, d.code);
      return;
    }
    if (d.ask) {
      sendQuestion(d.ask);
      return;
    }
    if (d.conversation) {
      selectConversation(d.conversation);
      return;
    }
    if (d.deleteConversation) {
      deleteConversation(d.deleteConversation);
      return;
    }
  } catch (ex) {
    say(ex.message || "操作失败");
    toast(ex.message || "操作失败");
  }
});

document.addEventListener("keydown", (e) => {
  if (
    e.key === "Escape" &&
    !dialog.open &&
    isMobile() &&
    app.dataset.sidebar === "open"
  ) {
    setSidebar(false);
    if (sidebarToggle) sidebarToggle.focus();
  }
});

dialog.addEventListener("close", () => {
  dialogBody.onclick = null;
  dialogBody.onchange = null;
  dialogBody.innerHTML = "";
});

(async function init() {
  initSidebar();
  autoGrow();
  renderHistory();
  renderActive();
  const ok = await loadCatalog();
  catalogLoading = false;
  updateComposer();
  if (ok && activeConversation()) scrollBottom();
  if (app.dataset.empty === "true" && !isMobile()) qEl.focus();
})();
