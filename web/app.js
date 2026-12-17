/* AI 算法测试控制台前端：SSE 拉事件，纯原生实现，无外部依赖 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const el = {
    btnTheme: $("btnTheme"),
    themeIco: $("themeIco"),
    themeLabel: $("themeLabel"),
    envChips: $("envChips"),
    pkgList: $("pkgList"),
    pkgSearch: $("pkgSearch"),
    pkgCount: $("pkgCount"),
    pkgNote: $("pkgNote"),
    btnSortTime: $("btnSortTime"),
    btnSortSize: $("btnSortSize"),
    pkgLoadState: $("pkgLoadState"),
    btnPkgRefresh: $("btnPkgRefresh"),
    btnDry: $("btnDry"),
    btnDeploy: $("btnDeploy"),
    targetActions: $("targetActions"),
    btnReload: $("btnReload"),
    btnLogout: $("btnLogout"),
    stages: $("stages"),
    flowState: $("flowState"),
    progressWrap: $("progressWrap"),
    progressBar: $("progressBar"),
    progressText: $("progressText"),
    planBox: $("planBox"),
    planText: $("planText"),
    btnConfirm: $("btnConfirm"),
    btnCancelConfirm: $("btnCancelConfirm"),
    logConsole: $("logConsole"),
    autoScroll: $("autoScroll"),
    btnCopyLog: $("btnCopyLog"),
    btnClearLog: $("btnClearLog"),
    termForm: $("termForm"),
    termInput: $("termInput"),
    termTabs: $("termTabs"),
    termCrumbs: $("termCrumbs"),
    termOutputs: $("termOutputs"),
    termMeta: $("termMeta"),
    btnUp: $("btnUp"),
    btnBrowse: $("btnBrowse"),
    btnCopyMode: $("btnCopyMode"),
    dirList: $("dirList"),
    dirSearch: $("dirSearch"),
    btnDirDeep: $("btnDirDeep"),
    btnDirClear: $("btnDirClear"),
    dirSearchInfo: $("dirSearchInfo"),
    btnStop: $("btnStop"),
    lockTip: $("lockTip"),
    lockTipText: $("lockTipText"),
    btnForce: $("btnForce"),
    termLockTip: $("termLockTip"),
    termLockText: $("termLockText"),
    btnTermForce: $("btnTermForce"),
    toast: $("toast"),
    dataDirBox: $("dataDirBox"),
    addrRows: $("addrRows"),
    btnCopyAddr: $("btnCopyAddr"),
    linkPipeline: $("linkPipeline"),
    viewConsole: $("viewConsole"),
    viewPipeline: $("viewPipeline"),
    pipeFrame: $("pipeFrame"),
  };

  const state = {
    cfg: null,
    stages: [],
    packages: [],
    pkgSort: (() => {          // time | size：记住上次选择
      try { return localStorage.getItem("pkg-sort") === "size" ? "size" : "time"; }
      catch (e) { return "time"; }
    })(),
    pkgTotal: 0,               // 服务端过滤后的总数（分页显示用）
    pkgLoading: false,
    pkgSeq: 0,                 // 包列表请求序号：旧响应回来一律丢弃
    pkgCtrl: null,             // 当前包列表请求的 AbortController
    selected: null,
    deployTaskId: null,
    deploySource: null,
    reattaching: false,  // 本页是否在「接回」别的页面/上次的部署任务
    progressLatest: null, // 进度事件只留最新一条，按帧合并写 DOM
    progressRaf: 0,
    target: "",          // 当前终端对应的服务器
    targets: [],
    sessions: {},        // 服务器名 -> 会话（cwd / 任务 / 输出元素 / 历史）
    running: false,
    targetBtns: [],
    locks: [],           // 服务端当前占用的部署锁（别的网页/用户的任务）
    lockSource: null,    // 全局锁事件流
    quick: null,         // 模板指令待补全：{run, dir, suffix}
    copyMode: false,     // 复制模式：Ctrl+点文件夹复制名称
    lastAddr: "",        // 最近一次部署完成给出的数据目录（第二页可直接用）
  };

  const QUICK_DIR = "./Ai/det/Yy";          // 第四参数后缀的来源目录
  const TERM_PLACEHOLDER = "Enter 运行；↑↓ 历史，Tab 补全，Ctrl+C 中断";

  // ---------- 主题（默认白天，可切黑夜，选择记在 localStorage） ----------
  const THEME_KEY = "console-theme";

  function currentTheme() {
    return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }

  function renderThemeBtn() {
    const isDark = currentTheme() === "dark";
    el.themeIco.textContent = isDark ? "☀" : "☾";
    el.themeLabel.textContent = isDark ? "白天" : "黑夜";
    el.btnTheme.setAttribute("aria-pressed", isDark ? "true" : "false");
  }

  function setTheme(theme) {
    const t = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", t);
    try { localStorage.setItem(THEME_KEY, t); } catch (e) { /* 隐私模式忽略 */ }
    renderThemeBtn();
    notifyPipeTheme(t);      // 内嵌的报告台跟着换色
  }

  // ---------- 小工具 ----------
  const fmtSize = (n) => {
    if (n === null || n === undefined || n < 0) return "-";
    const u = ["B", "KB", "MB", "GB", "TB"];
    let v = n, i = 0;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return i === 0 ? `${v}B` : `${v.toFixed(1)}${u[i]}`;
  };

  const hhmmss = (t) => {
    const d = t ? new Date(t * 1000) : new Date();
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  };

  let toastTimer = 0;
  function toast(msg, kind = "") {
    el.toast.textContent = msg;
    el.toast.className = `toast ${kind}`;
    el.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.toast.hidden = true; }, 6000);
  }

  // ---------- 页内视图切换：控制台 / 报告生成台（iframe 常驻，切走不卸载） ----------
  // 首页的 DOM、SSE、终端输出原样留在内存里，只是 display 互斥，
  // 所以「打开生成台再切回来」不会清掉第一页的任何数据。
  const NAV_VIEW_BTNS = Array.from(document.querySelectorAll(".nav-tab[data-view]"));
  const PIPE_SRC_DEFAULT = "/pipeline?embed=1";

  function sizePipeFrame() {
    if (!el.pipeFrame) return;
    const bar = document.querySelector(".topbar");
    const h = Math.max(240, document.documentElement.clientHeight - (bar ? bar.offsetHeight : 56));
    el.pipeFrame.style.height = `${h}px`;
  }

  function showView(view) {
    const pipe = view === "pipeline";
    el.viewConsole.hidden = pipe;
    el.viewPipeline.hidden = !pipe;
    NAV_VIEW_BTNS.forEach((b) => {
      const on = (b.dataset.view === "pipeline") === pipe;
      b.classList.toggle("active", on);
      if (on) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    if (pipe) {
      sizePipeFrame();
      // 告诉 iframe「我又显示出来了」，让它把自己的日志滚到底
      try { el.pipeFrame.contentWindow.postMessage({ type: "shown" }, location.origin); }
      catch (e) { /* 还没加载 */ }
    } else {
      // 隐藏期间浏览器会丢掉 scrollTop，切回控制台补一次到底
      if (el.autoScroll.checked) {
        el.logConsole.scrollTop = el.logConsole.scrollHeight;
        const s = activeSession();
        if (s && s.out) s.out.scrollTop = s.out.scrollHeight;
      }
    }
    const want = pipe ? "#pipeline" : "#console";
    try {
      // 只改 hash：不触发重新加载，刷新/收藏后仍停在同一个视图
      if (location.hash !== want) history.replaceState(null, "", want);
    } catch (e) { /* 忽略 */ }
  }

  // 打开报告台：iframe 已有内容就只切显示；只有带了新的数据目录参数才重载它（首页不受影响）
  function openPipeline(query) {
    const q = String(query || "").replace(/^\?/, "");
    const src = q ? `${PIPE_SRC_DEFAULT}&${q}` : PIPE_SRC_DEFAULT;
    if (el.pipeFrame.dataset.src !== src) {
      el.pipeFrame.dataset.src = src;
      el.pipeFrame.src = src;
    }
    showView("pipeline");
  }

  function notifyPipeTheme(theme) {
    try {
      if (el.pipeFrame && el.pipeFrame.dataset.src && el.pipeFrame.contentWindow) {
        el.pipeFrame.contentWindow.postMessage({ type: "theme", theme }, location.origin);
      }
    } catch (e) { /* iframe 还没就绪 */ }
  }

  // 内嵌的报告台点「部署控制台」：只切视图，谁都不重载
  window.addEventListener("message", (e) => {
    if (e.origin !== location.origin) return;
    const d = e.data || {};
    if (d.type === "nav" && d.view === "console") showView("console");
  });

  // ---------- 输出渲染：先攒队列，一帧刷一次，避免逐行回流 ----------
  const MAX_LINES = 3000;

  // ---------- 日志持久化：切到报告台再切回来 / 刷新页面后把日志接回来 ----------
  // 用 sessionStorage 而不是 localStorage：它是「单标签页」级，
  // 站内两个页面来回切会保留，关掉标签页就清掉，不会把旧日志留给下一次会话。
  const LOG_KEY_PREFIX = "console.log.";
  const LOG_KEEP_LINES = 1200;         // 每块日志最多存这么多行
  const LOG_KEEP_BYTES = 700 * 1024;   // 超了就只留后半段，别撑爆 sessionStorage
  const ALL_SINKS = new Set();         // 页面隐藏前统一落盘

  function readStoredLog(key) {
    try {
      const raw = sessionStorage.getItem(LOG_KEY_PREFIX + key);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.filter((x) => Array.isArray(x) && x.length >= 3) : [];
    } catch (e) { return []; }
  }

  function writeStoredLog(key, lines) {
    if (!key) return;
    try {
      let text = JSON.stringify(lines);
      if (text.length > LOG_KEEP_BYTES) {
        text = JSON.stringify(lines.slice(-Math.floor(LOG_KEEP_LINES / 2)));
      }
      sessionStorage.setItem(LOG_KEY_PREFIX + key, text);
    } catch (e) { /* 隐私模式 / 配额满：日志只留在内存里 */ }
  }

  function dropStoredLog(key) {
    if (!key) return;
    try { sessionStorage.removeItem(LOG_KEY_PREFIX + key); } catch (e) { /* 忽略 */ }
  }

  // 页面切走 / 关闭前把还没落盘的日志写掉
  function flushAllLogs() {
    ALL_SINKS.forEach((s) => {
      try { s.flush(); s.save(); } catch (e) { /* 忽略 */ }
    });
  }

  function buildLine(text, cls, ts) {
    const span = document.createElement("span");
    span.className = `ln ${cls || "INFO"}`;
    const t = document.createElement("span");
    t.className = "ts";
    t.textContent = `[${ts || hhmmss()}]`;
    span.appendChild(t);
    span.appendChild(document.createTextNode(text));
    return span;
  }

  function nearBottom(node) {
    return node.scrollHeight - node.scrollTop - node.clientHeight < 80;
  }

  function makeSink(node) {
    // 节点上带 data-log-key 的才做持久化（部署日志 / 各服务器终端输出）
    const key = (node.dataset && node.dataset.logKey) || "";
    const pending = [];
    let raf = 0, chars = 0, saveTimer = 0;
    let lines = key ? readStoredLog(key) : [];

    let savedLen = -1;        // 上次落盘的行数：没新增就不重复序列化
    function save(force) {
      saveTimer = 0;
      if (!key) return;
      if (!force && lines.length === savedLen) return;
      writeStoredLog(key, lines);
      savedLen = lines.length;
    }

    function scheduleSave() {
      if (!key || saveTimer) return;
      // 部署期日志增长很快，2 秒写一次足够；切页/隐藏时会强制落盘
      saveTimer = setTimeout(save, 2000);
    }

    function flush() {
      raf = 0;
      if (!pending.length) return;
      // 追加前判断是否贴底，贴底才自动跟随，用户翻看历史时不动
      const stick = el.autoScroll.checked && nearBottom(node);
      const frag = document.createDocumentFragment();
      for (const it of pending) {
        const ts = it.ts || hhmmss();
        frag.appendChild(buildLine(it.text, it.cls, ts));
        if (key) lines.push([ts, it.cls || "INFO", it.text]);
      }
      pending.length = 0;
      chars = 0;
      node.appendChild(frag);
      while (node.childNodes.length > MAX_LINES) node.removeChild(node.firstChild);
      if (key) {
        if (lines.length > LOG_KEEP_LINES) lines.splice(0, lines.length - LOG_KEEP_LINES);
        scheduleSave();
      }
      if (stick) node.scrollTop = node.scrollHeight;
    }

    // 首次创建时把上次存的日志补回 DOM（切页面回来就是靠这个）
    function restore() {
      if (!lines.length) return;
      const frag = document.createDocumentFragment();
      for (const [ts, cls, text] of lines) frag.appendChild(buildLine(text, cls, ts));
      node.appendChild(frag);
      while (node.childNodes.length > MAX_LINES) node.removeChild(node.firstChild);
      if (el.autoScroll.checked) node.scrollTop = node.scrollHeight;
    }

    function push(text, cls, ts) {
      const s = String(text);
      if (!s) return;
      pending.push({ text: s, cls, ts });
      chars += s.length;
      if (chars > 80000) { flush(); return; }   // 大输出别攒太大，避免单帧过重
      if (!raf) raf = requestAnimationFrame(flush);
    }

    function reset() {
      pending.length = 0;
      chars = 0;
      lines = [];
      savedLen = 0;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      if (saveTimer) { clearTimeout(saveTimer); saveTimer = 0; }
      node.textContent = "";
      dropStoredLog(key);     // 用户点「清空」就真的清掉，不留在缓存里
    }

    const sink = { push, flush, reset, save, restore };
    ALL_SINKS.add(sink);
    restore();                // 新建即恢复：切页面回来能直接看到上次的日志
    return sink;
  }

  const SINKS = new WeakMap();
  function sinkFor(node) {
    let s = SINKS.get(node);
    if (!s) { s = makeSink(node); SINKS.set(node, s); }
    return s;
  }
  function appendLine(container, text, cls, ts) {
    sinkFor(container).push(text, cls, ts);
  }

  async function api(url, opts) {
    const res = await fetch(url, Object.assign({ headers: { "Content-Type": "application/json" } }, opts));
    let data = {};
    try { data = await res.json(); } catch (e) { /* 忽略非 JSON */ }
    if (!res.ok || data.ok === false) {
      const err = new Error(data.error || `请求失败 (${res.status})`);
      err.status = res.status;
      err.data = data;          // 409 时带上 busy 详情，供倒计时使用
      throw err;
    }
    return data;
  }

  // ---------- 环境信息 ----------
  function renderEnv() {
    const c = state.cfg;
    if (!c) return;
    const chip = (label, value, cls = "") =>
      `<span class="chip-env ${cls}"><span class="dot"></span>${label} <b>${value}</b></span>`;
    const src = c.source || {};
    const targets = c.targets || [];
    const srcLabel = src.protocol === "s3"
      ? `s3://${src.bucket}${src.root ? "/" + src.root : ""} @ ${src.host}`
      : `${src.user}@${src.host}:${src.port} (${src.protocol})`;
    el.envChips.innerHTML = [
      chip("源", srcLabel),
      ...targets.map((t) =>
        chip(`${t.name} 目标`, `${t.user}@${t.host}:${t.port} (sftp)`)),
      chip("产物根", c.match.payload_root || "-"),
      chip("AI 目录", c.match.ai_dir_name || "-"),
      chip("so", c.match.so_name || "-"),
      chip("sudo", c.behavior.sudo ? "开" : "关"),
    ].join("");
  }

  // 每个目标一个按钮：A 源拉包，只落地到该服务器
  function renderTargetButtons() {
    const targets = (state.cfg && state.cfg.targets) || [];
    el.targetActions.innerHTML = "";
    state.targetBtns = [];
    targets.forEach((t) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ghost";
      btn.textContent = `A 落地 ${t.name}${t.note ? `（${t.note}）` : ""}`;
      btn.title = `从源服务器拉包，只落地到 ${t.name} 服务器`
        + (t.landing ? `\n落地目录：${t.landing}` : "\n（未配置落地目录，只分发 AI/lib）");
      btn.dataset.baseTitle = btn.title;
      btn.disabled = true;
      btn.addEventListener("click", () => startDeploy(false, t.name));
      el.targetActions.appendChild(btn);
      state.targetBtns.push(btn);
    });
  }

  async function loadConfig() {
    state.cfg = await api("/api/config");
    state.stages = state.cfg.stages || [];
    state.targets = state.cfg.targets || [];
    renderEnv();
    renderStages();
    renderTargetButtons();
    buildTerminals();
    const t0 = state.targets.find((t) => t.name === state.cfg.default_target)
      || state.targets[0] || {};
    el.pkgNote.textContent = `落地目录：${t0.landing || "-"}`;
  }

  // ---------- 包列表 ----------
  const PKG_PAGE = 100;                 // 每批渲染/请求的条数
  const PKG_SORT_KEY = "pkg-sort";      // 排序选择记忆

  function fmtAbsTime(ts) {
    if (!ts) return "无修改时间";
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} `
      + `${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function fmtRelTime(ts) {
    if (!ts) return "-";
    const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (s < 60) return "刚刚";
    if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
    if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
    if (s < 86400 * 30) return `${Math.floor(s / 86400)} 天前`;
    if (s < 86400 * 365) return `${Math.floor(s / (86400 * 30))} 个月前`;
    return `${Math.floor(s / (86400 * 365))} 年前`;
  }

  function escHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function pkgItemHtml(p) {
    const abs = fmtAbsTime(p.mtime);
    return `
        <span class="name">${escHtml(p.name)}${p.is_tar ? '<span class="tag">tar</span>' : ""}</span>
        <span class="time" title="${escHtml(abs)}">${fmtRelTime(p.mtime)}</span>
        <span class="size">${fmtSize(p.size)}</span>
        <span class="meta">${escHtml(p.path)}</span>`;
  }

  function makePkgItem(p) {
    const li = document.createElement("li");
    li.className = "pkg-item";
    li.setAttribute("role", "option");
    li.setAttribute("aria-selected", state.selected === p.rel ? "true" : "false");
    li.dataset.rel = p.rel;
    li.tabIndex = 0;
    li.innerHTML = pkgItemHtml(p);
    const pick = () => {
      // 用 rel（含子目录）当选中值：桶里同名包在不同目录时也能区分
      state.selected = p.rel;
      updateSelection();
      syncActions();
    };
    li.addEventListener("click", pick);
    li.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(); }
    });
    return li;
  }

  function updateSelection() {
    el.pkgList.querySelectorAll(".pkg-item").forEach((li) => {
      li.setAttribute("aria-selected", li.dataset.rel === state.selected ? "true" : "false");
    });
  }

  function updatePkgCount() {
    if (!state.pkgTotal) {
      el.pkgCount.textContent = "0 个";
      return;
    }
    el.pkgCount.textContent = state.pkgTotal > state.packages.length
      ? `${state.packages.length} / ${state.pkgTotal} 个`
      : `${state.pkgTotal} 个`;
  }

  function renderPackages() {
    el.pkgList.innerHTML = "";
    if (!state.packages.length) {
      const li = document.createElement("li");
      li.className = "pkg-item pkg-empty";
      li.innerHTML = '<span class="name">没有匹配的包</span>';
      el.pkgList.appendChild(li);
      updatePkgCount();
      return;
    }
    const frag = document.createDocumentFragment();
    state.packages.forEach((p) => frag.appendChild(makePkgItem(p)));
    el.pkgList.appendChild(frag);
    updatePkgCount();
  }

  function appendPackages(list) {
    if (!list.length) return;
    const frag = document.createDocumentFragment();
    list.forEach((p) => frag.appendChild(makePkgItem(p)));
    el.pkgList.appendChild(frag);
    updatePkgCount();
  }

  // reset=true：从第一批重新加载（搜索/排序/刷新）；false：滚动到底续加载
  // 搜索/排序/刷新会打断上一次未返回的请求，避免旧请求卡住后“一直在加载中”
  async function loadPackages(refresh = false, reset = true) {
    if (!reset && state.pkgLoading) return;
    const seq = ++state.pkgSeq;
    if (reset && state.pkgCtrl) {
      try { state.pkgCtrl.abort(); } catch (e) { /* 忽略 */ }
    }
    const ctrl = new AbortController();
    state.pkgCtrl = ctrl;
    state.pkgLoading = true;
    const offset = reset ? 0 : state.packages.length;
    if (reset) el.pkgCount.textContent = "加载中…";
    else setText(el.pkgLoadState, "加载中…");
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; ctrl.abort(); }, 30000);
    try {
      const kwRaw = el.pkgSearch.value.trim();
      if (kwRaw && state.pkgSort !== "time") {
        state.pkgSort = "time";        // 搜索时按最近更新倒序（由近到远）
        syncSortBtns();
      }
      const kw = encodeURIComponent(kwRaw);
      const data = await api(`/api/packages?kw=${kw}&sort=${state.pkgSort}`
        + `&offset=${offset}&limit=${PKG_PAGE}${refresh ? "&refresh=1" : ""}`,
        { signal: ctrl.signal, cache: "no-store" });
      if (seq !== state.pkgSeq) return;       // 已被更新的请求取代
      const items = data.items || [];
      state.pkgTotal = Number(data.total || items.length);
      if (reset) {
        state.packages = items;
        renderPackages();
        el.pkgList.scrollTop = 0;
      } else {
        state.packages = state.packages.concat(items);
        appendPackages(items);
      }
      setText(el.pkgLoadState, data.stale ? "服务器A 暂不可用，显示上次缓存" : "");
      if (data.stale && reset) toast("服务器A 暂不可用，已展示上次缓存", "");
    } catch (e) {
      if (seq !== state.pkgSeq) return;       // 已被中断/取代，交给新请求处理
      if (reset) {
        state.packages = [];
        state.pkgTotal = 0;
        renderPackages();
      }
      el.pkgCount.textContent = "失败";
      toast(timedOut ? "读取包列表超时，请重试" : `读取包列表失败：${e.message}`, "err");
    } finally {
      clearTimeout(timer);
      if (seq === state.pkgSeq) {
        state.pkgLoading = false;
        if (state.pkgCtrl === ctrl) state.pkgCtrl = null;
      }
    }
  }

  function setPkgSort(sort) {
    state.pkgSort = sort === "size" ? "size" : "time";
    try { localStorage.setItem(PKG_SORT_KEY, state.pkgSort); } catch (e) { /* 忽略 */ }
    syncSortBtns();
    loadPackages(false, true);
  }

  function syncSortBtns() {
    if (!el.btnSortTime) return;
    el.btnSortTime.setAttribute("aria-pressed", state.pkgSort === "time" ? "true" : "false");
    el.btnSortSize.setAttribute("aria-pressed", state.pkgSort === "size" ? "true" : "false");
  }

  // ---------- 流水线 ----------
  function renderStages() {
    el.stages.innerHTML = "";
    state.stages.forEach(([key, label]) => {
      const li = document.createElement("li");
      li.className = "stage";
      li.dataset.key = key;
      li.textContent = label;
      el.stages.appendChild(li);
    });
  }

  function setStage(phase) {
    const nodes = [...el.stages.children];
    const idx = nodes.findIndex((n) => n.dataset.key === phase);
    if (idx < 0) return;
    if (phase === "failed") {
      const active = nodes.find((n) => n.classList.contains("active"));
      if (active) { active.classList.remove("active"); active.classList.add("error"); }
      el.flowState.textContent = "失败";
      return;
    }
    if (phase === "cancelled") {
      const active = nodes.find((n) => n.classList.contains("active"));
      if (active) active.classList.remove("active");
      el.flowState.textContent = "已取消";
      return;
    }
    nodes.forEach((n, i) => {
      n.classList.remove("active", "error");
      if (i < idx) n.classList.add("done");
      if (i === idx) n.classList.add("active");
    });
    if (phase === "done") {
      nodes.forEach((n) => { n.classList.remove("active"); n.classList.add("done"); });
      el.flowState.textContent = "已上线";
    } else {
      el.flowState.textContent = "执行中";
    }
  }

  function resetFlow() {
    el.stages.querySelectorAll(".stage").forEach((n) => n.classList.remove("active", "done", "error"));
    el.flowState.textContent = "执行中";
    el.progressWrap.hidden = true;
    el.progressBar.style.transform = "scaleX(0)";
    el.progressText.textContent = "";
    state.progressLatest = null;
    el.planBox.hidden = true;
    el.planText.textContent = "";
    if (el.dataDirBox) el.dataDirBox.hidden = true;
  }

  // ---------- 部署锁：谁在占用、还要多久 ----------
  // target 为空表示“全部部署”：只剩全量锁和该目标的锁会挡住
  function lockFor(target) {
    return (state.locks || []).find((it) => {
      if (state.deployTaskId && it.task_id === state.deployTaskId) return false;
      if (it.resource === "global") return true;
      return target ? it.resource === `target:${target}` : true;
    }) || null;
  }

  // 只看当前这台服务器有没有测试指令在跑（别的机器跑不影响这里）
  function testLock() {
    const s = activeSession();
    if (!s) return null;
    return (state.locks || []).find(
      (it) => it.kind === "test" && it.resource === `target:${s.name}`) || null;
  }

  // 只在内容真的变了才写 DOM：倒计时每秒走一次，避免无意义的样式失效
  function setText(node, text) {
    if (node && node.textContent !== text) node.textContent = text;
  }

  // 本机在跑测试指令时锁住输入框并显示倒计时（幂等：重复调用不产生额外重排）
  function syncTermLock() {
    const tl = testLock();
    const s = activeSession();
    if (!s) return;
    const running = !!s.taskId;
    if (tl) {
      if (el.termLockTip.hidden) el.termLockTip.hidden = false;
      setText(el.termLockText,
        `${tl.owner} 正在执行 ${tl.note || "测试指令"}，预计 ${fmtLeft(tl)}后可输入`);
      if (el.btnTermForce.hidden) el.btnTermForce.hidden = false;
      if (el.btnTermForce.dataset.taskId !== tl.task_id) {
        el.btnTermForce.dataset.taskId = tl.task_id;
      }
      if (!running) {
        if (!el.termInput.disabled) el.termInput.disabled = true;
        const ph = `${fmtLeft(tl)}后可输入命令`;
        if (el.termInput.placeholder !== ph) el.termInput.placeholder = ph;
      }
    } else {
      if (!el.termLockTip.hidden) el.termLockTip.hidden = true;
      if (!el.btnTermForce.hidden) el.btnTermForce.hidden = true;
      if (el.btnTermForce.dataset.taskId) el.btnTermForce.dataset.taskId = "";
      if (!running) {
        if (el.termInput.disabled) el.termInput.disabled = false;
        if (el.termInput.placeholder.indexOf("后可输入命令") >= 0) {
          el.termInput.placeholder = TERM_PLACEHOLDER;
        }
      }
    }
  }

  function fmtLeft(it) {
    const s = Math.max(0, Math.round(it._left != null ? it._left : it.remaining_sec || 0));
    if (s >= 60) return `${Math.floor(s / 60)} 分 ${String(s % 60).padStart(2, "0")} 秒`;
    return `${s} 秒`;
  }

  // 每秒只刷新「会变的文字」，不碰按钮与结构（syncActions 留到锁集合变化时）
  function updateLockText() {
    const lb = lockFor("");
    if (lb && !el.lockTip.hidden) {
      setText(el.lockTipText, lb.kind === "test"
        ? `${lb.owner} 正在执行测试指令，预计 ${fmtLeft(lb)}后可部署`
        : (lb.awaiting_confirm
            ? `${lb.owner} 的任务正在等待人工确认，${fmtLeft(lb)}后自动释放`
            : `${lb.owner} 正在执行部署，预计 ${fmtLeft(lb)}后可执行（卡住会超时自动释放）`));
    }
    syncTermLock();
  }

  // 完整刷新：结构 + 文本 + 按钮可用性。只在锁集合变化（setLocks）时调用
  function renderLockUi() {
    const lb = lockFor("");
    if (lb) {
      el.lockTip.hidden = false;
      el.btnForce.hidden = false;
      el.btnForce.dataset.taskId = lb.task_id;
    } else {
      el.lockTip.hidden = true;
      el.btnForce.hidden = true;
      el.btnForce.dataset.taskId = "";
    }
    updateLockText();
    syncActions();
  }

  function setLocks(list) {
    state.locks = (list || []).map((it) => Object.assign({}, it, {
      _left: it.remaining_sec != null ? it.remaining_sec : 0,
    }));
    renderLockUi();
  }

  async function refreshLock() {
    try {
      const d = await api("/api/deploy/status");
      setLocks(d.busy || []);
      maybeReattachDeploy(d.deploy);      // 部署还在跑：把日志流接回来
    } catch (e) { /* 未登录或网络抖动：保持现状，不打扰用户 */ }
  }

  // 切到报告台再切回来 / 换了标签页：若服务器端部署仍在执行，
  // 接回 /api/stream/<tid>（从 0 号事件回放），日志、阶段、进度继续走。
  // 每个任务只接一次，避免每次 5 秒轮询都清空日志重放。
  let reattachMiss = "";
  function maybeReattachDeploy(info) {
    if (!info || !info.task_id) {
      reattachMiss = "";
      // 接过流但服务端已没有任务、又没收到 end（例如后端重启）：恢复空闲，别卡住按钮
      if (state.reattaching) {
        state.reattaching = false;
        setBusy(false);
        el.flowState.textContent = "空闲";
      }
      return;
    }
    if (state.running) return;                                              // 本页正在发起/跟踪
    if (state.deployTaskId === info.task_id && state.deploySource) return;   // 本页已在跟
    if (reattachMiss === info.task_id) return;
    reattachMiss = info.task_id;
    resetFlow();
    sinkFor(el.logConsole).reset();     // 回放会重发全部日志，先清空免得重复
    state.deployTaskId = info.task_id;
    state.reattaching = true;
    setBusy(true);
    el.flowState.textContent = "接入中…";
    appendLine(el.logConsole,
      `已接入执行中的部署任务 ${info.task_id}（${info.title || ""}，日志回放中）`, "sys");
    attachDeployStream(info.task_id);
  }

  function tickLocks() {
    let changed = false;
    (state.locks || []).forEach((it) => {
      if (it._left > 0) { it._left -= 1; changed = true; }
    });
    if (changed) updateLockText();     // 只走文字，不重刷按钮
  }

  // 任一网页完成/放弃/被回收，这里立刻恢复按钮，不用手动刷新
  function startLockWatch() {
    if (state.lockSource) state.lockSource.close();
    const es = new EventSource("/api/deploy/events");
    state.lockSource = es;
    es.onmessage = (msg) => {
      let ev;
      try { ev = JSON.parse(msg.data); } catch (e) { return; }
      if (ev.type === "zombie_reaped" && ev.reason !== "force") {
        toast("上一次部署异常中断，锁已自动释放", "ok");
      }
      if (ev.type === "acquired" || ev.type === "released"
          || ev.type === "zombie_reaped" || ev.type === "force_released") {
        refreshLock();
      }
    };
    es.onerror = () => { /* 浏览器会自动重连 */ };
  }

  function syncActions(busy = state.running) {
    const dis = busy || !state.selected;
    const lb = lockFor("");
    el.btnDeploy.disabled = dis || !!lb;
    el.btnDry.disabled = dis || !!lb;
    (state.targetBtns || []).forEach((b, i) => {
      const t = (state.targets || [])[i];
      const held = lockFor(t ? t.name : "");
      b.disabled = dis || !!held;
      if (held) b.title = `${held.owner} 正在执行，${fmtLeft(held)}后可执行`;
      else if (b.dataset.baseTitle) b.title = b.dataset.baseTitle;
    });
    if (busy) el.btnDeploy.textContent = "部署中…";
    else if (lb) el.btnDeploy.textContent = `${fmtLeft(lb)}后可执行`;
    else el.btnDeploy.textContent = "全部部署";
  }

  function setBusy(busy) {
    state.running = busy;
    syncActions(busy);
    el.btnPkgRefresh.disabled = busy;
    el.btnReload.disabled = busy;
  }

  // ---------- SSE ----------
  function openStream(taskId, handlers) {
    const es = new EventSource(`/api/stream/${taskId}`);
    es.onmessage = (msg) => {
      let ev;
      try { ev = JSON.parse(msg.data); } catch (e) { return; }
      const fn = handlers[ev.type];
      if (fn) fn(ev);
      if (ev.type === "end") {
        es.close();
        if (handlers.end) handlers.end(ev);
      }
    };
    es.onerror = () => { /* 浏览器会自动重连，任务结束后端会断流 */ };
    return es;
  }

  // ---------- 部署 ----------
  // 浏览器标识：同一浏览器的多个标签页共用一个，用来识别“其实是我自己”
  function clientId() {
    try {
      let id = localStorage.getItem("ai_console_client");
      if (!id) {
        id = Math.random().toString(36).slice(2) + Date.now().toString(36);
        localStorage.setItem("ai_console_client", id);
      }
      return id;
    } catch (e) {
      return "anon";     // 隐私模式下 localStorage 不可用时退化为不幂等
    }
  }

  // ---------- 部署完成后的「数据目录地址」：复制给第二页用 ----------
  function machineTagOf(t) {
    const note = String((t && t.note) || "");
    if (note.indexOf("60T") >= 0) return "60T";
    if (note.indexOf("40T") >= 0) return "40T";
    return (t && t.name) || "机器";
  }

  function renderAddrBox(ev) {
    const targets = (ev.targets || []).filter((t) => t && t.data_dir);
    if (!targets.length) { el.dataDirBox.hidden = true; return; }
    el.addrRows.innerHTML = "";
    targets.forEach((t) => {
      const row = document.createElement("div");
      row.className = "addr-row";

      const badge = document.createElement("span");
      badge.className = "machine-badge";
      badge.textContent = `${machineTagOf(t)} · ${t.name}`;
      badge.title = `主机 ${t.host || "-"}　AI 父目录 ${t.ai_parent || "-"}`;

      const code = document.createElement("code");
      code.textContent = t.data_dir;
      code.title = [
        `数据目录：${t.data_dir}`,
        `输出目录建议：${t.out_dir || "-"}`,
        `落地文件：${(ev.dropped || []).join("\n") || "-"}`,
      ].join("\n");

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ghost small";
      btn.textContent = "复制";
      btn.addEventListener("click", () => copyAndToast(t.data_dir, `已复制：${t.data_dir}`));

      row.append(badge, code, btn);
      el.addrRows.appendChild(row);
    });

    const first = targets[0];
    state.lastAddr = first.data_dir;
    el.btnCopyAddr.hidden = targets.length !== 1;
    el.btnCopyAddr.onclick = () => copyAndToast(state.lastAddr || "", "已复制数据目录");

    const params = new URLSearchParams({ addr: first.data_dir, machine: machineTagOf(first) });
    if (first.out_dir) params.set("out", first.out_dir);
    el.linkPipeline.href = `/pipeline?${params.toString()}`;
    el.dataDirBox.hidden = false;
  }

  // 进度事件可能每秒几十条：只记住最新一条，一帧最多写一次 DOM
  function renderProgress(ev) {
    state.progressLatest = ev;
    if (state.progressRaf) return;
    state.progressRaf = requestAnimationFrame(() => {
      state.progressRaf = 0;
      const p = state.progressLatest;
      if (!p) return;
      const total = Number(p.total) || 0;
      const done = Number(p.done) || 0;
      const pct = total > 0 ? Math.min(100, (done * 100) / total) : 0;
      if (el.progressWrap.hidden) el.progressWrap.hidden = false;
      el.progressBar.style.transform = `scaleX(${(pct / 100).toFixed(4)})`;
      el.progressText.textContent =
        `${p.label}  ${fmtSize(done)} / ${fmtSize(total)}  ${pct.toFixed(0)}%`;
    });
  }

  function attachDeployStream(taskId) {
    if (state.deploySource) {
      try { state.deploySource.close(); } catch (e) { /* 已断开 */ }
    }
    state.deploySource = openStream(taskId, {
      result: (ev) => renderAddrBox(ev),
      log: (ev) => appendLine(el.logConsole, ev.msg, ev.level),
      phase: (ev) => setStage(ev.phase),
      progress: (ev) => renderProgress(ev),
      plan: (ev) => {
        el.planBox.hidden = false;
        el.planText.textContent = (ev.lines || []).join("\n").trim();
      },
      await_confirm: () => {
        el.btnConfirm.disabled = false;
        el.btnCancelConfirm.disabled = false;
        toast("请确认执行计划", "");
        el.btnConfirm.focus();
      },
      choices: (ev) => {
        const lines = (ev.items || []).map((i) => `  [${i.idx}] ${i.rel}  (${fmtSize(i.size)})`);
        el.planBox.hidden = false;
        el.planText.textContent += `\n匹配到多个候选，请指定更精确的名字：\n${lines.join("\n")}`;
      },
      end: (ev) => {
        const rc = ev.rc;
        state.deploySource = null;
        state.reattaching = false;
        setBusy(false);
        refreshLock();   // 服务端锁已释放，立刻同步按钮状态
        if (rc === 0) {
          el.flowState.textContent = "已完成";
          toast("部署流程结束（成功）", "ok");
        } else {
          el.flowState.textContent = `结束（rc=${rc}）`;
          toast(`部署失败，退出码 ${rc}，详见日志`, "err");
        }
      },
    });
  }

  async function startDeploy(dryRun, target = "") {
    if (!state.selected) { toast("请先在左侧选一个包", "err"); return; }
    resetFlow();
    sinkFor(el.logConsole).reset();
    setBusy(true);
    try {
      const data = await api("/api/deploy", {
        method: "POST",
        body: JSON.stringify({
          name: state.selected,
          dry_run: dryRun,
          target,
          client: clientId(),
        }),
      });
      state.deployTaskId = data.task_id;
      if (data.reused) {
        // 双击/重试/另一个标签页：接上已有任务，不重复发起
        appendLine(el.logConsole, `该任务已在执行，已接入 ${data.task_id} 的实时进度`, "sys");
        attachDeployStream(data.task_id);
        return;
      }
      appendLine(el.logConsole,
        `任务 ${data.task_id} 已创建${dryRun ? "（预演）" : ""}，目标：${target || "全部"}`, "sys");
      attachDeployStream(data.task_id);
    } catch (e) {
      setBusy(false);
      // 409：别的任务占着锁，直接用它给出的剩余时间做倒计时
      if (e.data && e.data.busy) setLocks([e.data.busy]);
      toast(e.message, "err");
    }
  }

  async function answerConfirm(ok) {
    if (!state.deployTaskId) return;
    el.btnConfirm.disabled = true;
    el.btnCancelConfirm.disabled = true;
    try {
      await api(`/api/task/${state.deployTaskId}/confirm`, {
        method: "POST",
        body: JSON.stringify({ approve: ok }),
      });
      if (!ok) {
        el.planBox.hidden = true;
        el.flowState.textContent = "已取消";
      }
    } catch (e) {
      toast(e.message, "err");
    }
  }

  // ============================================================
  // 终端：每台目标服务器一个会话（cwd / 输出 / 历史各自独立）
  // ============================================================
  const HIST_KEY = (name) => `term-hist-${name}`;

  function loadHist(name) {
    try {
      const v = JSON.parse(localStorage.getItem(HIST_KEY(name)) || "[]");
      return Array.isArray(v) ? v.slice(0, 100) : [];
    } catch (e) { return []; }
  }

  function pushHist(sess, cmd) {
    sess.hist = [cmd, ...sess.hist.filter((c) => c !== cmd)].slice(0, 100);
    sess.histIdx = -1;
    sess.draft = "";
    try { localStorage.setItem(HIST_KEY(sess.name), JSON.stringify(sess.hist)); } catch (e) { /* 忽略 */ }
  }

  function newSession(t) {
    return {
      name: t.name,
      host: `${t.user}@${t.host}:${t.port}`,
      base: t.ai_parent || "",
      cwd: t.ai_parent || "",
      taskId: null,
      source: null,
      buf: "",
      out: null,
      items: [],
      total: 0,          // 目录项总数（后端可能截断）
      truncated: false,
      q: "",             // 本层过滤关键字
      deep: null,        // 深度搜索结果 {items, kw, path, truncated, timeout}
      meta: "",
      dirLoaded: false,
      hist: loadHist(t.name),
      histIdx: -1,
      draft: "",
    };
  }

  function ensureOut(sess) {
    if (sess.out) return sess.out;
    const pre = document.createElement("pre");
    pre.className = "term-output";
    pre.setAttribute("aria-live", "polite");
    pre.setAttribute("aria-label", `${sess.name} 命令输出`);
    pre.hidden = true;
    pre.dataset.logKey = `term.${sess.name}`;   // 切页面回来接着显示上次的输出
    el.termOutputs.appendChild(pre);
    sess.out = pre;
    sinkFor(pre);                               // 建 sink 并回填缓存
    return pre;
  }

  function buildTerminals() {
    const prev = state.sessions;
    const next = {};
    state.targets.forEach((t) => {
      const old = prev[t.name];
      const sess = (old && old.base === (t.ai_parent || "")) ? old : newSession(t);
      sess.host = `${t.user}@${t.host}:${t.port}`;
      ensureOut(sess);
      next[t.name] = sess;
    });
    // 配置里已删掉的目标，连输出一起清掉
    Object.keys(prev).forEach((name) => {
      if (!next[name] && prev[name].out) prev[name].out.remove();
    });
    state.sessions = next;
    if (!next[state.target]) state.target = (state.targets[0] || {}).name || "";
    renderTabs();
    syncTermUI();
  }

  function activeSession() {
    return state.sessions[state.target] || null;
  }

  function renderTabs() {
    el.termTabs.innerHTML = "";
    state.targets.forEach((t) => {
      const sess = state.sessions[t.name];
      const b = document.createElement("button");
      b.type = "button";
      b.className = `tab${t.name === state.target ? " active" : ""}`;
      b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", t.name === state.target ? "true" : "false");
      b.title = `${t.user}@${t.host}:${t.port}\n${t.ai_parent}`;
      const label = document.createTextNode(t.name);
      b.appendChild(label);
      if (t.note) {
        const note = document.createElement("span");
        note.className = "tab-note";
        note.textContent = t.note;
        b.appendChild(note);
      }
      if (sess && sess.taskId) {
        const live = document.createElement("span");
        live.className = "tab-live";
        live.setAttribute("aria-hidden", "true");
        b.appendChild(live);
      }
      b.addEventListener("click", () => switchTarget(t.name));
      el.termTabs.appendChild(b);
    });
  }

  function switchTarget(name) {
    if (!state.sessions[name] || state.target === name) return;
    state.target = name;
    // 每台服务器各自记住搜索态；切过去时同步输入框与深度按钮
    const sess = state.sessions[name];
    if (el.dirSearch) el.dirSearch.value = sess.q || "";
    if (el.btnDirDeep) el.btnDirDeep.setAttribute("aria-pressed", sess.deep ? "true" : "false");
    renderTabs();
    syncTermUI();
    if (!state.sessions[name].dirLoaded) refreshDir(name);
  }

  function updateMeta() {
    const s = activeSession();
    if (!s) return;
    const bits = [];
    if (s.meta) bits.push(s.meta);
    bits.push(`${s.name} · ${s.host}`);
    el.termMeta.textContent = bits.join("   |   ");
  }

  function syncTermUI() {
    const s = activeSession();
    if (!s) return;
    Object.values(state.sessions).forEach((x) => {
      if (x.out) x.out.hidden = x !== s;
    });
    // 隐藏状态下恢复/追加的输出拿不到正确 scrollHeight，切过来时补一次到底
    if (s.out && el.autoScroll.checked) s.out.scrollTop = s.out.scrollHeight;
    el.termInput.disabled = !!s.taskId;
    el.termInput.placeholder = `在 ${s.host} 的 ${s.cwd || s.base} 下执行；↑↓ 历史，Tab 补全，Ctrl+C 中断`;
    el.btnStop.disabled = !s.taskId;
    updateMeta();
    renderCrumbs();
    renderDir();
    syncTermLock();      // 切换服务器后，测试指令锁的状态要跟着刷新
  }

  function renderCrumbs() {
    const s = activeSession();
    if (!s) return;
    el.termCrumbs.innerHTML = "";
    const base = s.base || "";
    const add = (label, path, cls) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = `crumb ${cls || ""}`.trim();
      b.textContent = label;
      b.title = path;
      b.addEventListener("click", () => gotoPath(path));
      el.termCrumbs.appendChild(b);
    };
    const sep = () => {
      const sp = document.createElement("span");
      sp.className = "sep";
      sp.textContent = "/";
      el.termCrumbs.appendChild(sp);
    };
    const baseLabel = base === "/" ? "/" : (base.split("/").filter(Boolean).pop() || base || "-");
    const rest = (s.cwd && base && s.cwd.startsWith(base)) ? s.cwd.slice(base.length) : "";
    const segs = rest.split("/").filter(Boolean);
    add(`🏠 ${baseLabel}`, base, segs.length ? "" : "last");
    segs.forEach((name, i) => {
      sep();
      const path = `${base}/${segs.slice(0, i + 1).join("/")}`;
      add(name, path, i === segs.length - 1 ? "last" : "");
    });
  }

  // 复制文本：分级降级，任何浏览器都要有兜底，不留「复制失败」死路
  //   1) 异步剪贴板 API：https / localhost 才有安全上下文（页面还得有焦点）
  //   2) execCommand("copy")：http://192.168.x.x 局域网访问走这里；
  //      注意必须先把 textarea 放到视野内可渲染区并 focus()，
  //      否则部分浏览器（含 IE 内核 / 国产双核浏览器）会直接返回 false
  //   3) window.clipboardData：老 IE 内核
  //   4) prompt 弹框：上面全被拒时，把文本选中给用户自己 Ctrl+C
  // 返回 "ok"=已写入剪贴板；"manual"=已弹框手动复制；""=彻底失败
  async function copyText(text) {
    const s = String(text == null ? "" : text);
    if (!s) return "";
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(s);
        return "ok";
      } catch (e) { /* 继续降级 */ }
    }
    let ta = null;
    try {
      ta = document.createElement("textarea");
      ta.value = s;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "0";
      ta.style.left = "-9999px";
      ta.style.width = "1px";
      ta.style.height = "1px";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      ta.setSelectionRange(0, s.length);
      if (document.execCommand("copy")) return "ok";
    } catch (e) { /* 继续降级 */ } finally {
      if (ta && ta.parentNode) ta.parentNode.removeChild(ta);
    }
    try {
      if (window.clipboardData && window.clipboardData.setData("Text", s)) return "ok";
    } catch (e) { /* 继续降级 */ }
    try {
      window.prompt("当前浏览器不允许自动写入剪贴板，请按 Ctrl+C 复制：", s);
      return "manual";
    } catch (e) { /* 忽略 */ }
    return "";
  }

  // 统一「复制 + 提示」，避免每个调用点各写一遍三态判断
  async function copyAndToast(text, okMsg) {
    const r = await copyText(text);
    if (r === "ok") {
      toast(okMsg, "ok");
    } else if (r === "manual") {
      toast("浏览器禁止自动复制：已弹框选中内容，按 Ctrl+C 即可", "");
    } else {
      toast(`复制失败：${text}`, "err");
    }
    return r === "ok";
  }

  function updateCopyBtn() {
    el.btnCopyMode.setAttribute("aria-pressed", state.copyMode ? "true" : "false");
    el.btnCopyMode.title = state.copyMode
      ? "复制模式已开启：按住 Ctrl 点文件夹复制名称（再点一次关闭）"
      : "复制模式：开启后按住 Ctrl 点文件夹复制名称";
  }

  function setCopyMode(on) {
    state.copyMode = !!on;
    updateCopyBtn();
    if (state.copyMode) {
      clearQuick();       // 和模板指令互斥，Ctrl+点击只做一件事
      toast("复制模式：按住 Ctrl 点文件夹即可复制名称", "");
    } else {
      toast("复制模式已关闭", "");
    }
    if (activeSession()) renderDir();
  }

  // 目录项统一成 {name,label,dir,size,abs,deep}：本层过滤与深度结果共用一套渲染
  function visibleEntries(s) {
    if (s.deep) {
      const base = String(s.deep.path || "").replace(/\/$/, "");
      return (s.deep.items || []).map((it) => ({
        name: it.name || it.rel,
        label: it.rel,
        dir: !!it.dir,
        size: it.size,
        abs: `${base}/${it.rel}`,
        deep: true,
      }));
    }
    const q = (s.q || "").toLowerCase();
    const here = String(s.cwd || "").replace(/\/$/, "");
    return (s.items || [])
      .filter((it) => !q || String(it.name).toLowerCase().includes(q))
      .map((it) => ({
        name: it.name,
        label: it.name,
        dir: !!it.dir,
        size: it.size,
        abs: `${here}/${it.name}`,
        deep: false,
      }));
  }

  function updateDirSearchInfo(s, shown) {
    if (!el.dirSearchInfo) return;
    if (s.deep) {
      const bits = [`深度搜索「${s.deep.kw}」：${shown} 条`];
      if (s.deep.truncated) bits.push("结果已截断");
      if (s.deep.timeout) bits.push("已超时，结果不完整");
      setText(el.dirSearchInfo, bits.join(" · "));
      return;
    }
    const q = (s.q || "").trim();
    setText(el.dirSearchInfo, q ? `匹配 ${shown} / 共 ${(s.items || []).length}` : "");
  }

  function renderDir() {
    const s = activeSession();
    if (!s) return;
    el.dirList.innerHTML = "";
    if (!s.dirLoaded && !s.deep) { el.dirList.textContent = "加载中…"; return; }
    const entries = visibleEntries(s);
    updateDirSearchInfo(s, entries.length);
    if (!entries.length) {
      el.dirList.textContent = s.deep
        ? `没有匹配「${s.deep.kw}」的项`
        : ((s.q || "").trim() ? "无匹配项" : "空目录");
      return;
    }
    const frag = document.createDocumentFragment();
    entries.forEach((it) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = `dir-item${it.dir ? " dir" : ""}`;
      b.textContent = `${it.dir ? "📁" : "📄"} ${it.label}`;
      const full = it.abs;
      if (it.dir) {
        b.title = state.copyMode
          ? `Ctrl+点击复制名称，右键复制完整路径：${it.name}`
          : it.deep
            ? `进入 ${it.label}（右键复制名称）`
            : state.quick
              ? `Shift/Ctrl+点击填入命令：${it.name}（右键复制名称）`
              : `进入 ${it.label}（右键复制名称）`;
        b.addEventListener("click", async (e) => {
          // 复制模式：Ctrl+点 = 复制名称，不进目录
          if ((e.ctrlKey || e.metaKey) && state.copyMode) {
            e.preventDefault();
            await copyAndToast(it.name, `已复制名称：${it.name}`);
            return;
          }
          // 模板模式下 Shift 或 Ctrl 点文件夹 = 把它当第三参数补全（深度结果不参与）
          if (!it.deep && (e.shiftKey || e.ctrlKey || e.metaKey) && state.quick) {
            e.preventDefault();
            if (await pickQuickFile(it.name)) return;
          }
          gotoPath(full);
        });
      } else {
        const sz = document.createElement("span");
        sz.className = "sz";
        sz.textContent = fmtSize(it.size);
        b.appendChild(sz);
        b.title = state.copyMode
          ? `Ctrl+点击复制名称，右键复制完整路径：${it.name}`
          : it.deep
            ? `${it.label}（点击复制路径，右键复制名称）`
            : state.quick
              ? `${it.name}（点击填入命令，右键复制名称）`
              : `${it.name}  ${fmtSize(it.size)}（点击复制路径，右键复制名称）`;
        b.addEventListener("click", async (e) => {
          if ((e.ctrlKey || e.metaKey) && state.copyMode) {
            e.preventDefault();
            await copyAndToast(it.name, `已复制名称：${it.name}`);
            return;
          }
          if (!it.deep && await pickQuickFile(it.name)) return;   // 模板模式：补全命令
          await copyAndToast(full, `已复制：${full}`);
        });
      }
      // 右键：复制模式开启时复制完整路径，否则复制名称
      b.addEventListener("contextmenu", async (e) => {
        e.preventDefault();
        e.stopPropagation();
        const text = state.copyMode ? full : it.name;
        await copyAndToast(text, `已复制${state.copyMode ? "路径" : "名称"}：${text}`);
      });
      frag.appendChild(b);
    });
    if (s.deep) {
      const tip = document.createElement("div");
      tip.className = "hint dir-more";
      tip.textContent = `深度搜索范围：${s.deep.path}（最多 3 层）`;
      frag.appendChild(tip);
    } else if (s.truncated) {
      const tip = document.createElement("div");
      tip.className = "hint dir-more";
      tip.textContent = `共 ${s.total} 项，仅显示前 ${s.items.length} 项（其余请用命令行 ls 查看）`;
      frag.appendChild(tip);
    }
    el.dirList.appendChild(frag);
  }

  // 切换目录/服务器/刷新时清掉搜索态，避免残留上一次的结果
  function resetDirSearch(sess, clearInput) {
    if (!sess) return;
    sess.q = "";
    sess.deep = null;
    if (clearInput && el.dirSearch) el.dirSearch.value = "";
    if (el.btnDirDeep) el.btnDirDeep.setAttribute("aria-pressed", "false");
  }

  // 深度搜索：在目标机上递归查找（只读，限 ai_parent 之下）
  async function runDeepSearch() {
    const s = activeSession();
    if (!s) return;
    const kw = (el.dirSearch.value || "").trim();
    if (!kw) { toast("先输入要搜索的关键字", "err"); el.dirSearch.focus(); return; }
    const path = String(s.cwd || s.base || "").replace(/\/$/, "");
    el.btnDirDeep.setAttribute("aria-pressed", "true");
    setText(el.dirSearchInfo, "深度搜索中…");
    try {
      const d = await api(`/api/search?target=${encodeURIComponent(s.name)}`
        + `&path=${encodeURIComponent(path)}`
        + `&kw=${encodeURIComponent(kw)}&depth=3&limit=200`);
      s.deep = {
        items: d.items || [],
        kw: d.kw || kw,
        path: d.path || path,
        truncated: !!d.truncated,
        timeout: !!d.timeout,
      };
      s.q = kw;
      if (state.target === s.name) {
        el.dirList.hidden = false;      // 结果要能看见（首次进入目录时列表可能是隐藏的）
        renderDir();
      }
      if (d.timeout) toast("深度搜索超时，已返回部分结果", "");
    } catch (e) {
      el.btnDirDeep.setAttribute("aria-pressed", "false");
      setText(el.dirSearchInfo, "");
      toast(`深度搜索失败：${e.message}`, "err");
    }
  }

  function toggleDeepSearch() {
    const s = activeSession();
    if (!s) return;
    if (s.deep) {                    // 关掉深度结果，回到本层过滤
      s.deep = null;
      el.btnDirDeep.setAttribute("aria-pressed", "false");
      renderDir();
      return;
    }
    runDeepSearch();
  }

  function clearDirSearch(render) {
    const s = activeSession();
    if (!s) return;
    resetDirSearch(s, true);
    if (render) renderDir();
  }

  async function refreshDir(name) {
    const sess = state.sessions[name || state.target];
    if (!sess) return;
    const isActive = () => state.target === sess.name;
    el.dirList.hidden = false;
    if (isActive()) {
      if (!sess.dirLoaded) el.dirList.textContent = "加载中…";
    }
    try {
      const path = sess.cwd || sess.base;
      const data = await api(`/api/browse?target=${encodeURIComponent(sess.name)}&path=${encodeURIComponent(path)}`);
      sess.items = data.items || [];
      sess.dirLoaded = true;
      sess.total = Number(data.total || (data.items || []).length);
      sess.truncated = !!data.truncated;
      sess.deep = null;                    // 刷新后不再展示上一次的深度结果
      if (data.path) sess.cwd = data.path;
      if (isActive()) {
        el.btnDirDeep.setAttribute("aria-pressed", "false");
        renderCrumbs();
        renderDir();
      }
    } catch (e) {
      if (isActive()) el.dirList.textContent = `读取失败：${e.message}`;
    }
  }

  function gotoPath(path) {
    const s = activeSession();
    if (!s || !path) return;
    // 模板保留：命令里的 ./Ai/det/Yy 是固定前缀，换目录不影响拼接
    s.cwd = path;
    resetDirSearch(s, true);      // 换目录：搜索关键字与深度结果都清掉
    renderCrumbs();
    refreshDir(s.name);
  }

  function gotoParent() {
    const s = activeSession();
    if (!s) return;
    if (s.cwd === s.base) { toast("已在根目录", ""); return; }
    const parent = s.cwd.replace(/\/[^/]+$/, "");
    gotoPath(parent.startsWith(s.base) ? parent : s.base);
  }

  // 终端按行对齐：SSE 分片可能把一行切两半，先攒在 buffer 里
  function pushTermOut(sess, text) {
    sess.buf += String(text || "").replace(/\r/g, "");
    const parts = sess.buf.split("\n");
    sess.buf = parts.pop();
    parts.forEach((line) => appendLine(sess.out, line, "out"));
    if (sess.buf.length > 8000) {
      appendLine(sess.out, sess.buf, "out");
      sess.buf = "";
    }
  }

  function flushTermBuf(sess) {
    if (sess.buf) {
      appendLine(sess.out, sess.buf, "out");
      sess.buf = "";
    }
    sinkFor(sess.out).flush();
  }

  const MUTATING = /(^|[\s;|&])(mkdir|rm|rmdir|mv|cp|touch|tar|unzip|chmod|chown|ln|ln -s)\b/;

  // ---------- 模板指令：./xxx ./Ai/det/Yy ./文件 ./文件out<suffix> ----------
  // 文件名里有空格/引号时补单引号，避免在远端 shell 里被拆成多个参数
  function quickArg(name) {
    const v = `./${name}`;
    return /[\s'"$`]/.test(name) ? `'${v.replace(/'/g, "'\\''")}'` : v;
  }

  function buildQuickCmd(run, dir, name, suffix) {
    return `${run} ${dir} ${quickArg(name)} ${quickArg(`${name}out${suffix}`)}`;
  }

  function clearQuick() {
    state.quick = null;
    el.termInput.placeholder = TERM_PLACEHOLDER;
  }

  // 读 ./Ai/det/Yy 下第一个名称，作为第四参数 out 后面的后缀
  async function loadQuickSuffix() {
    const s = activeSession();
    const q = state.quick;
    if (!s || !q) return "";
    try {
      // 交给后端做多候选探测：cwd 末级已经是 Ai 时不会再拼成 /Ai/Ai/...
      const d = await api(`/api/quick/probe?target=${encodeURIComponent(s.name)}`
        + `&cwd=${encodeURIComponent(s.cwd || "")}`
        + `&rel=${encodeURIComponent(QUICK_DIR)}`);
      q.suffix = d.name;
      q.path = d.path;
      return d.name;
    } catch (e) {
      const tried = (((e.data || {}).tried) || [])
        .map((t) => `${t.path}${t.error ? "（" + t.error + "）" : ""}`)
        .slice(0, 2).join("；");
      let msg = `读取 ${QUICK_DIR} 失败：${e.message}`;
      if (tried) msg += `｜试过 ${tried}`;
      toast(msg.length > 160 ? msg.slice(0, 157) + "..." : msg, "err");
      return "";
    }
  }

  async function armQuick(run) {
    const s = activeSession();
    if (!s) { toast("请先选择目标服务器", "err"); return; }
    state.copyMode = false;      // 模板指令和复制模式互斥
    updateCopyBtn();
    state.quick = { run, dir: QUICK_DIR, suffix: "" };
    el.termInput.value = `${run} ${QUICK_DIR} ./`;
    el.termInput.placeholder = "点文件名，或 Shift/Ctrl+点文件夹，补全后两个参数";
    el.termInput.focus();
    if (state.target === s.name) renderDir();   // 文件/文件夹项的提示语跟着切换
    toast("点文件名补全；要选文件夹请按住 Shift 或 Ctrl 点", "");
    const suffix = await loadQuickSuffix();
    if (suffix && state.quick) {
      el.termInput.placeholder =
        `点文件名或 Shift+点文件夹，第四参数后缀：${suffix}`;
    }
  }

  // 返回 true 表示这次点击已被模板逻辑消费
  async function pickQuickFile(name) {
    const q = state.quick;
    if (!q) return false;
    if (!q.suffix) await loadQuickSuffix();
    if (!q.suffix) {
      // loadQuickSuffix 失败时已经提示过具体原因（含试过的路径），这里不重复
      return true;
    }
    el.termInput.value = buildQuickCmd(q.run, q.dir, name, q.suffix);
    el.termInput.focus();
    toast("已填入，确认无误按 Enter 执行", "ok");
    clearQuick();
    return true;
  }

  async function runCommand(cmd) {
    const s = activeSession();
    if (!s) return;
    const text = String(cmd || "").trim();
    if (!text) return;
    clearQuick();
    if (s.taskId) { toast(`${s.name} 上一条命令还在执行，可先点停止`, "err"); return; }

    flushTermBuf(s);
    appendLine(s.out, `$ ${text}`, "cmd");
    pushHist(s, text);
    const before = s.cwd;
    s.meta = "执行中…";
    if (state.target === s.name) {
      updateMeta();
      el.termInput.disabled = true;
      el.btnStop.disabled = false;
    }

    try {
      const data = await api("/api/exec", {
        method: "POST",
        body: JSON.stringify({ command: text, cwd: s.cwd, target: s.name }),
      });
      s.taskId = data.task_id;
      if (data.cwd) s.cwd = data.cwd;
      renderTabs();
      s.source = openStream(data.task_id, {
        out: (ev) => pushTermOut(s, ev.text),
        log: (ev) => appendLine(s.out, ev.msg,
          ev.level === "ERROR" ? "ERROR" : (ev.level === "WARNING" ? "WARNING" : "sys")),
        // 命令正常结束后，后端从日志提取出输出图像绝对路径 → 更新数据目录卡片
        data_dir: (ev) => renderAddrBox(ev),
        exit: (ev) => {
          flushTermBuf(s);
          s.meta = `退出码 ${ev.rc}`;
          if (ev.cwd) s.cwd = ev.cwd;
        },
        end: () => {
          flushTermBuf(s);
          s.taskId = null;
          s.source = null;
          renderTabs();
          refreshLock();     // 测试指令结束后立刻同步其它服务器的输入状态
          if (state.target === s.name) {
            el.termInput.disabled = false;
            el.btnStop.disabled = true;
            updateMeta();
            el.termInput.focus();
          }
          // 目录变了、或命令可能改动文件时才重新拉目录，否则省一次往返
          if (s.cwd !== before || MUTATING.test(text) || !s.dirLoaded) refreshDir(s.name);
        },
      });
    } catch (e) {
      s.taskId = null;
      s.meta = "";
      if (state.target === s.name) {
        el.termInput.disabled = false;
        el.btnStop.disabled = true;
        updateMeta();
      }
      // 409：别的服务器在跑测试指令，用它给的剩余时间进入倒计时
      if (e.data && e.data.busy) setLocks([e.data.busy]);
      toast(e.message, "err");
    }
  }

  async function stopCommand() {
    const s = activeSession();
    if (!s || !s.taskId) return;
    try {
      await api(`/api/task/${s.taskId}/stop`, { method: "POST" });
      appendLine(s.out, "已请求中断", "WARNING");
    } catch (e) { toast(e.message, "err"); }
  }

  // ---------- 命令行手感：历史 / 补全 ----------
  function histStep(s, dir) {
    if (!s.hist.length) return;
    if (s.histIdx === -1 && dir > 0) s.draft = el.termInput.value;
    let idx = s.histIdx + dir;
    if (idx >= s.hist.length) idx = s.hist.length - 1;
    if (idx < -1) idx = -1;
    s.histIdx = idx;
    el.termInput.value = idx === -1 ? s.draft : s.hist[idx];
    el.termInput.setSelectionRange(el.termInput.value.length, el.termInput.value.length);
  }

  // 取某个相对目录下的条目（Tab 补全用），10 秒缓存避免连按 Tab 反复请求
  async function listDirItems(dirPart) {
    const s = activeSession();
    if (!s) return [];
    if (!dirPart || dirPart === "./" || dirPart === ".") return s.items || [];
    s.dirCache = s.dirCache || {};
    const hit = s.dirCache[dirPart];
    if (hit && Date.now() - hit.at < 10000) return hit.items;
    try {
      const d = await api(`/api/quick/probe?target=${encodeURIComponent(s.name)}`
        + `&cwd=${encodeURIComponent(s.cwd || "")}`
        + `&rel=${encodeURIComponent(dirPart)}`);
      const items = d.items || [];
      s.dirCache[dirPart] = { at: Date.now(), items };
      return items;
    } catch (e) {
      return [];
    }
  }

  async function completePath() {
    const s = activeSession();
    if (!s) return;
    const v = el.termInput.value;
    const m = v.match(/(\S*)$/);
    const token = m ? m[1] : "";
    if (token.startsWith("-")) return;

    // 拆成「目录部分（含结尾 /）」+「待补全的词」
    const slash = token.lastIndexOf("/");
    const dirPart = slash >= 0 ? token.slice(0, slash + 1) : "";
    const word = slash >= 0 ? token.slice(slash + 1) : token;

    const items = await listDirItems(dirPart);
    if (!items.length) {
      toast(dirPart ? `${dirPart} 读不到或为空` : "当前目录为空", "");
      return;
    }
    const cands = items.filter(
      (it) => it.name.toLowerCase().startsWith(word.toLowerCase()));
    if (!cands.length) return;

    if (cands.length === 1) {
      // 唯一匹配：目录补 / 继续往下走，文件补空格
      const only = cands[0];
      const fill = only.name + (only.dir ? "/" : " ");
      el.termInput.value = v.slice(0, v.length - word.length) + fill;
      return;
    }
    let prefix = cands[0].name;
    for (const c of cands.slice(1)) {
      let i = 0;
      while (i < prefix.length && i < c.name.length && prefix[i] === c.name[i]) i++;
      prefix = prefix.slice(0, i);
    }
    if (prefix.length > word.length) {
      el.termInput.value = v.slice(0, v.length - word.length) + prefix;
    }
    toast(cands.slice(0, 8).map((c) => c.name + (c.dir ? "/" : "")).join("   "), "");
  }

  // ---------- 事件绑定 ----------
  function bind() {
    el.btnTheme.addEventListener("click", () => {
      setTheme(currentTheme() === "dark" ? "light" : "dark");
    });

    // 顶部导航：页内切换，不跳转、不重载
    NAV_VIEW_BTNS.forEach((b) => {
      b.addEventListener("click", () => {
        if (b.dataset.view !== "pipeline") { showView("console"); return; }
        // 已经开着就只切回来（保留 iframe 里的数据目录参数和正在跑的任务）
        if (el.pipeFrame.dataset.src) showView("pipeline");
        else openPipeline("");
      });
    });

    // 「去第二页 →」：把数据目录参数交给内嵌的报告台，控制台保持运行
    el.linkPipeline.addEventListener("click", (e) => {
      e.preventDefault();
      const href = el.linkPipeline.getAttribute("href") || "/pipeline";
      openPipeline(href.split("?")[1] || "");
    });

    window.addEventListener("resize", () => {
      if (!el.viewPipeline.hidden) sizePipeFrame();
    });

    el.btnReload.addEventListener("click", async () => {
      try {
        await loadConfig();
        loadPackages(true, true);
        refreshDir(state.target);
        toast("状态已刷新", "ok");
      } catch (e) { toast(e.message, "err"); }
    });

    el.btnLogout.addEventListener("click", async () => {
      try {
        await fetch("/logout", { method: "POST" });
      } catch (e) { /* 忽略，直接跳登录页 */ }
      window.location.href = "/login";
    });

    el.btnPkgRefresh.addEventListener("click", () => loadPackages(true, true));
    el.pkgSearch.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); loadPackages(true, true); }
    });
    // 输入即搜（250ms 防抖），不再要求回车；回车仍然立即刷新
    let pkgSearchTimer = 0;
    el.pkgSearch.addEventListener("input", () => {
      clearTimeout(pkgSearchTimer);
      pkgSearchTimer = setTimeout(() => loadPackages(false, true), 250);
    });

    el.btnSortTime.addEventListener("click", () => {
      if (state.pkgSort !== "time") setPkgSort("time");
    });
    el.btnSortSize.addEventListener("click", () => {
      if (state.pkgSort !== "size") setPkgSort("size");
    });
    // 滚到底自动加载下一批（服务端分页，每批 100 条）
    el.pkgList.addEventListener("scroll", () => {
      if (state.pkgLoading || state.packages.length >= state.pkgTotal) return;
      if (el.pkgList.scrollTop + el.pkgList.clientHeight >= el.pkgList.scrollHeight - 60) {
        loadPackages(false, false);
      }
    });
    // 相对时间每分钟自动刷新（只改文字，不重建列表）
    setInterval(() => {
      if (!state.packages.length) return;
      const map = new Map(state.packages.map((p) => [p.rel, p]));
      el.pkgList.querySelectorAll(".pkg-item").forEach((li) => {
        const p = map.get(li.dataset.rel);
        const node = li.querySelector(".time");
        if (p && node) node.textContent = fmtRelTime(p.mtime);
      });
    }, 60000);

    el.btnDry.addEventListener("click", () => startDeploy(true));
    el.btnDeploy.addEventListener("click", () => startDeploy(false));
    el.btnConfirm.addEventListener("click", () => answerConfirm(true));
    el.btnCancelConfirm.addEventListener("click", () => answerConfirm(false));

    el.btnClearLog.addEventListener("click", () => { sinkFor(el.logConsole).reset(); });
    el.btnCopyLog.addEventListener("click", () => copyAndToast(el.logConsole.innerText, "日志已复制"));
    // 切页面 / 关标签页前把日志落盘（sessionStorage 只在同一标签页内有效）
    window.addEventListener("pagehide", flushAllLogs);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") flushAllLogs();
    });

    el.termForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const cmd = el.termInput.value;
      el.termInput.value = "";
      const s = activeSession();
      if (s) s.histIdx = -1;
      runCommand(cmd);
    });

    el.termInput.addEventListener("keydown", (e) => {
      const s = activeSession();
      if (!s) return;
      if (e.key === "Tab") { e.preventDefault(); completePath(); return; }
      if (e.key === "ArrowUp" && e.ctrlKey) { e.preventDefault(); gotoParent(); return; }
      if (e.key === "ArrowUp" && !e.altKey && !e.metaKey) { e.preventDefault(); histStep(s, 1); return; }
      if (e.key === "ArrowDown" && !e.altKey && !e.metaKey) { e.preventDefault(); histStep(s, -1); return; }
      if (e.key.toLowerCase() === "c" && e.ctrlKey) {
        if (s.taskId) { e.preventDefault(); stopCommand(); }
        return;
      }
      if (e.key.toLowerCase() === "l" && e.ctrlKey) {
        e.preventDefault();
        sinkFor(s.out).reset();
        return;
      }
      if (e.key === "Escape") {
        el.termInput.value = "";
        clearQuick();
        if (state.copyMode) setCopyMode(false);
      }
    });

    // 手动改了输入框就说明不要模板补全了
    el.termInput.addEventListener("input", () => {
      if (state.quick) clearQuick();
    });

    el.btnStop.addEventListener("click", stopCommand);

    el.btnForce.addEventListener("click", async () => {
      const tid = el.btnForce.dataset.taskId || "";
      if (!tid) return;
      if (!window.confirm("强制结束该部署任务？旧任务可能已经写入了一半文件。")) return;
      try {
        await api("/api/deploy/force", {
          method: "POST",
          body: JSON.stringify({ task_id: tid }),
        });
        toast("已强制结束，可以重新部署", "ok");
      } catch (e) {
        toast(e.message, "err");
      } finally {
        refreshLock();
      }
    });

    el.btnTermForce.addEventListener("click", async () => {
      const tid = el.btnTermForce.dataset.taskId || "";
      if (!tid) return;
      if (!window.confirm("强制结束这条测试指令？目标机上跑了一半的进程可能需要手动处理。")) return;
      try {
        await api("/api/deploy/force", {
          method: "POST",
          body: JSON.stringify({ task_id: tid }),
        });
        toast("已强制结束，可以继续输入命令", "ok");
      } catch (e) {
        toast(e.message, "err");
      } finally {
        refreshLock();
      }
    });

    el.btnBrowse.addEventListener("click", () => refreshDir(state.target));
    el.btnUp.addEventListener("click", gotoParent);
    el.btnCopyMode.addEventListener("click", () => setCopyMode(!state.copyMode));
    updateCopyBtn();

    // 目录搜索：默认只过滤本层（纯前端），「深度搜索」才走远端递归
    let searchTimer = 0;
    el.dirSearch.addEventListener("input", () => {
      const s = activeSession();
      if (!s) return;
      const v = el.dirSearch.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        s.q = v.trim();
        s.deep = null;              // 改了关键字就退出上一次的深度结果
        el.btnDirDeep.setAttribute("aria-pressed", "false");
        renderDir();
      }, 120);
    });
    el.dirSearch.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      clearDirSearch(true);
    });
    el.btnDirClear.addEventListener("click", () => clearDirSearch(true));
    el.btnDirDeep.addEventListener("click", toggleDeepSearch);

    document.querySelectorAll(".chip[data-cmd]").forEach((b) => {
      b.addEventListener("click", (e) => {
        if (e.shiftKey) {
          el.termInput.value = b.dataset.cmd;
          el.termInput.focus();
          return;
        }
        runCommand(b.dataset.cmd);
      });
    });

    // 模板指令：只填入前缀，等点上方文件名补全，不自动执行
    document.querySelectorAll(".chip[data-run]").forEach((b) => {
      b.addEventListener("click", () => armQuick(b.dataset.run));
    });
  }

  // ---------- 启动 ----------
  (async function init() {
    bind();
    renderThemeBtn();
    // 地址栏带 #pipeline（刷新/收藏/外部链接）就直接显示报告台；否则留在控制台
    if (location.hash === "#pipeline") openPipeline("");
    else showView("console");
    el.logConsole.dataset.logKey = "deploy";    // 部署日志：切页面回来不丢
    sinkFor(el.logConsole);
    el.btnDeploy.disabled = true;
    el.btnDry.disabled = true;
    el.btnStop.disabled = true;
    try {
      await loadConfig();
    } catch (e) {
      toast(`初始化失败：${e.message}`, "err");
      return;
    }
    // 锁状态：先拉一次全量，再订阅事件流；断线时 5 秒轮询兜底
    refreshLock();
    startLockWatch();
    setInterval(tickLocks, 1000);
    setInterval(refreshLock, 5000);

    // 终端优先可用，包列表（要拉源仓库列表）放后台，不挡操作
    refreshDir(state.target);
    syncSortBtns();
    loadPackages(false, true);
  })();
})();
