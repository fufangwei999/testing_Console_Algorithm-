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
    dirList: $("dirList"),
    btnStop: $("btnStop"),
    lockTip: $("lockTip"),
    lockTipText: $("lockTipText"),
    btnForce: $("btnForce"),
    termLockTip: $("termLockTip"),
    termLockText: $("termLockText"),
    btnTermForce: $("btnTermForce"),
    toast: $("toast"),
  };

  const state = {
    cfg: null,
    stages: [],
    packages: [],
    selected: null,
    deployTaskId: null,
    deploySource: null,
    target: "",          // 当前终端对应的服务器
    targets: [],
    sessions: {},        // 服务器名 -> 会话（cwd / 任务 / 输出元素 / 历史）
    running: false,
    targetBtns: [],
    locks: [],           // 服务端当前占用的部署锁（别的网页/用户的任务）
    lockSource: null,    // 全局锁事件流
    quick: null,         // 模板指令待补全：{run, dir, suffix}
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

  // ---------- 输出渲染：先攒队列，一帧刷一次，避免逐行回流 ----------
  const MAX_LINES = 3000;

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
    const pending = [];
    let raf = 0, chars = 0;

    function flush() {
      raf = 0;
      if (!pending.length) return;
      // 追加前判断是否贴底，贴底才自动跟随，用户翻看历史时不动
      const stick = el.autoScroll.checked && nearBottom(node);
      const frag = document.createDocumentFragment();
      for (const it of pending) frag.appendChild(buildLine(it.text, it.cls, it.ts));
      pending.length = 0;
      chars = 0;
      node.appendChild(frag);
      while (node.childNodes.length > MAX_LINES) node.removeChild(node.firstChild);
      if (stick) node.scrollTop = node.scrollHeight;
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
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      node.textContent = "";
    }

    return { push, flush, reset };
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
  function renderPackages() {
    el.pkgList.innerHTML = "";
    if (!state.packages.length) {
      const li = document.createElement("li");
      li.className = "pkg-item pkg-empty";
      li.innerHTML = '<span class="name">没有匹配的包</span>';
      el.pkgList.appendChild(li);
      return;
    }
    state.packages.forEach((p) => {
      const li = document.createElement("li");
      li.className = "pkg-item";
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", state.selected === p.rel ? "true" : "false");
      li.tabIndex = 0;
      li.innerHTML = `
        <span class="name">${p.name}${p.is_tar ? '<span class="tag">tar</span>' : ""}</span>
        <span class="size">${fmtSize(p.size)}</span>
        <span class="meta">${p.path}</span>`;
      const pick = () => {
        // 用 rel（含子目录）当选中值：桶里同名包在不同目录时也能区分
        state.selected = p.rel;
        renderPackages();
        syncActions();
      };
      li.addEventListener("click", pick);
      li.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(); }
      });
      el.pkgList.appendChild(li);
    });
    el.pkgCount.textContent = `${state.packages.length} 个`;
  }

  async function loadPackages(refresh = false) {
    el.pkgCount.textContent = "加载中…";
    try {
      const kw = encodeURIComponent(el.pkgSearch.value.trim());
      const data = await api(`/api/packages?kw=${kw}${refresh ? "&refresh=1" : ""}`);
      state.packages = data.items || [];
      renderPackages();
    } catch (e) {
      state.packages = [];
      renderPackages();
      el.pkgCount.textContent = "失败";
      toast(`读取包列表失败：${e.message}`, "err");
    }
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
    el.progressBar.style.width = "0%";
    el.progressText.textContent = "";
    el.planBox.hidden = true;
    el.planText.textContent = "";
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

  // 本机在跑测试指令时锁住输入框并显示倒计时
  function syncTermLock() {
    const tl = testLock();
    const s = activeSession();
    if (!s) return;
    const running = !!s.taskId;
    if (tl) {
      el.termLockTip.hidden = false;
      el.termLockText.textContent =
        `${tl.owner} 正在执行 ${tl.note || "测试指令"}，预计 ${fmtLeft(tl)}后可输入`;
      el.btnTermForce.hidden = false;
      el.btnTermForce.dataset.taskId = tl.task_id;
      if (!running) {
        el.termInput.disabled = true;
        el.termInput.placeholder = `${fmtLeft(tl)}后可输入命令`;
      }
    } else {
      el.termLockTip.hidden = true;
      el.btnTermForce.hidden = true;
      el.btnTermForce.dataset.taskId = "";
      if (!running) {
        el.termInput.disabled = false;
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

  function renderLockUi() {
    const lb = lockFor("");
    if (lb) {
      el.lockTip.hidden = false;
      if (lb.kind === "test") {
        el.lockTipText.textContent =
          `${lb.owner} 正在执行测试指令，预计 ${fmtLeft(lb)}后可部署`;
      } else {
        el.lockTipText.textContent = lb.awaiting_confirm
          ? `${lb.owner} 的任务正在等待人工确认，${fmtLeft(lb)}后自动释放`
          : `${lb.owner} 正在执行部署，预计 ${fmtLeft(lb)}后可执行（卡住会超时自动释放）`;
      }
      el.btnForce.hidden = false;
      el.btnForce.dataset.taskId = lb.task_id;
    } else {
      el.lockTip.hidden = true;
      el.btnForce.hidden = true;
      el.btnForce.dataset.taskId = "";
    }
    syncActions();
    syncTermLock();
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
    } catch (e) { /* 未登录或网络抖动：保持现状，不打扰用户 */ }
  }

  function tickLocks() {
    let changed = false;
    (state.locks || []).forEach((it) => {
      if (it._left > 0) { it._left -= 1; changed = true; }
    });
    if (changed) renderLockUi();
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

  function attachDeployStream(taskId) {
    if (state.deploySource) {
      try { state.deploySource.close(); } catch (e) { /* 已断开 */ }
    }
    state.deploySource = openStream(taskId, {
      log: (ev) => appendLine(el.logConsole, ev.msg, ev.level),
      phase: (ev) => setStage(ev.phase),
      progress: (ev) => {
        el.progressWrap.hidden = false;
        const pct = ev.total > 0 ? Math.min(100, (ev.done * 100) / ev.total) : 0;
        el.progressBar.style.width = `${pct.toFixed(1)}%`;
        el.progressText.textContent = `${ev.label}  ${fmtSize(ev.done)} / ${fmtSize(ev.total)}  ${pct.toFixed(0)}%`;
      },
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
    el.termOutputs.appendChild(pre);
    sess.out = pre;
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

  function renderDir() {
    const s = activeSession();
    if (!s) return;
    el.dirList.innerHTML = "";
    if (!s.dirLoaded) { el.dirList.textContent = "加载中…"; return; }
    if (!s.items.length) { el.dirList.textContent = "空目录"; return; }
    const frag = document.createDocumentFragment();
    s.items.forEach((it) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = `dir-item${it.dir ? " dir" : ""}`;
      b.textContent = `${it.dir ? "📁" : "📄"} ${it.name}`;
      const here = s.cwd.replace(/\/$/, "");
      if (it.dir) {
        b.title = state.quick
          ? `Shift/Ctrl+点击填入命令：${it.name}`
          : `进入 ${it.name}`;
        b.addEventListener("click", async (e) => {
          // 模板模式下 Shift 或 Ctrl 点文件夹 = 把它当第三参数补全
          if ((e.shiftKey || e.ctrlKey || e.metaKey) && state.quick) {
            e.preventDefault();
            if (await pickQuickFile(it.name)) return;
          }
          gotoPath(`${here}/${it.name}`);
        });
      } else {
        const sz = document.createElement("span");
        sz.className = "sz";
        sz.textContent = fmtSize(it.size);
        b.appendChild(sz);
        b.title = state.quick
          ? `${it.name}（点击填入命令）`
          : `${it.name}  ${fmtSize(it.size)}（点击复制完整路径）`;
        b.addEventListener("click", async () => {
          if (await pickQuickFile(it.name)) return;   // 模板模式：补全命令
          const full = `${here}/${it.name}`;
          try {
            await navigator.clipboard.writeText(full);
            toast(`已复制：${full}`, "ok");
          } catch (e) { toast(full, ""); }
        });
      }
      frag.appendChild(b);
    });
    el.dirList.appendChild(frag);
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
      if (data.path) sess.cwd = data.path;
      if (isActive()) { renderCrumbs(); renderDir(); }
    } catch (e) {
      if (isActive()) el.dirList.textContent = `读取失败：${e.message}`;
    }
  }

  function gotoPath(path) {
    const s = activeSession();
    if (!s || !path) return;
    // 模板保留：命令里的 ./Ai/det/Yy 是固定前缀，换目录不影响拼接
    s.cwd = path;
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

    el.btnReload.addEventListener("click", async () => {
      try {
        await loadConfig();
        loadPackages(true);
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

    el.btnPkgRefresh.addEventListener("click", () => loadPackages(true));
    el.pkgSearch.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); loadPackages(true); }
    });
    el.pkgSearch.addEventListener("input", () => renderPackages());

    el.btnDry.addEventListener("click", () => startDeploy(true));
    el.btnDeploy.addEventListener("click", () => startDeploy(false));
    el.btnConfirm.addEventListener("click", () => answerConfirm(true));
    el.btnCancelConfirm.addEventListener("click", () => answerConfirm(false));

    el.btnClearLog.addEventListener("click", () => { sinkFor(el.logConsole).reset(); });
    el.btnCopyLog.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(el.logConsole.innerText);
        toast("日志已复制", "ok");
      } catch (e) { toast("复制失败，请手动选中", "err"); }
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
      if (e.key === "Escape") { el.termInput.value = ""; clearQuick(); }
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
    loadPackages(false);
  })();
})();
