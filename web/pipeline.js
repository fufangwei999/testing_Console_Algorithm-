/* 第二页「报告生成台」：参数表单 + SSE 日志 + 产物列表，纯原生实现 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const el = {
    btnTheme: $("btnTheme"),
    themeIco: $("themeIco"),
    themeLabel: $("themeLabel"),
    envChips: $("envChips"),
    btnReload: $("btnReload"),
    btnLogout: $("btnLogout"),
    cfgState: $("cfgState"),
    machineSeg: $("machineSeg"),
    machineHint: $("machineHint"),
    btnEnvProbe: $("btnEnvProbe"),
    envStatus: $("envStatus"),
    envPanel: $("envPanel"),
    pythonPath: $("pythonPath"),
    pythonHint: $("pythonHint"),
    checkError: $("checkError"),
    idHint: $("idHint"),
    presetCount: $("presetCount"),
    btnPresetNew: $("btnPresetNew"),
    presetList: $("presetList"),
    presetHint: $("presetHint"),
    presetModal: $("presetModal"),
    presetModalTitle: $("presetModalTitle"),
    presetName: $("presetName"),
    presetIds: $("presetIds"),
    presetIdHint: $("presetIdHint"),
    btnPresetSave: $("btnPresetSave"),
    btnPresetCancel: $("btnPresetCancel"),
    btnPresetClose: $("btnPresetClose"),
    rootDir: $("rootDir"),
    rootDirHint: $("rootDirHint"),
    dataDir: $("dataDir"),
    dataDirHint: $("dataDirHint"),
    outDir: $("outDir"),
    outDirHint: $("outDirHint"),
    whereSeg: $("whereSeg"),
    whereHint: $("whereHint"),
    address: $("address"),
    pinglei: $("pinglei"),
    mode: $("mode"),
    autoMode: $("autoMode"),
    statRoot: $("statRoot"),
    xlsx: $("xlsx"),
    sampleLimit: $("sampleLimit"),
    depWarn: $("depWarn"),
    btnRun: $("btnRun"),
    btnReport: $("btnReport"),
    btnStop: $("btnStop"),
    pathNote: $("pathNote"),
    pipeStages: $("pipeStages"),
    pipeState: $("pipeState"),
    pipeMeta: $("pipeMeta"),
    pipeLog: $("pipeLog"),
    logCount: $("logCount"),
    autoScroll: $("autoScroll"),
    btnCopyLog: $("btnCopyLog"),
    btnClearLog: $("btnClearLog"),
    artifactHint: $("artifactHint"),
    sumChips: $("sumChips"),
    artifactList: $("artifactList"),
    navConsole: $("navConsole"),
    toast: $("toast"),
  };

  // 被首页 iframe 内嵌时（?embed=1）：隐藏自己的顶栏，导航交给父页面
  const EMBED = new URLSearchParams(location.search).get("embed") === "1";
  if (EMBED) document.body.classList.add("embed-view");

  const SAVE_KEY = "pipeline-form-v1";
  const THEME_KEY = "console-theme";

  const state = {
    cfg: null,
    machines: [],
    machine: "",
    where: "auto",
    taskId: "",
    es: null,
    running: false,
    startedAt: 0,
    timer: 0,
    idleDataDir: "",
    idleOutDir: "",
    idlePython: "",
    idleRoot: "",
    presets: [],
    presetLimit: 10,
    expandedPreset: "",
    editingPresetId: "",
    artifacts: [],
    logLines: 0,
    pathTimers: {},
  };

  // ---------- 主题 ----------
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
  let toastTimer = 0;
  function toast(msg, kind) {
    if (!el.toast) return;
    el.toast.textContent = msg;
    el.toast.className = "toast" + (kind ? " " + kind : "");
    el.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.toast.hidden = true; }, 3200);
  }

  const hhmmss = () => new Date().toLocaleTimeString("zh-CN", { hour12: false });

  async function api(path, opts) {
    const res = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts));
    let data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    if (!res.ok || data.ok === false) {
      const err = new Error(data.error || `请求失败（${res.status}）`);
      err.data = data;
      throw err;
    }
    return data;
  }

  // 复制文本：与首页同一套分级降级（剪贴板 API → execCommand → IE clipboardData → prompt 兜底）
  // 返回 "ok"=已写入剪贴板；"manual"=已弹框让用户 Ctrl+C；""=彻底失败
  async function copyText(text) {
    const s = String(text == null ? "" : text);
    if (!s) return "";
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(s);
        return "ok";
      } catch (e) { /* 降级到 execCommand */ }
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

  async function copyAndToast(text, okMsg) {
    const r = await copyText(text);
    if (r === "ok") toast(okMsg, "ok");
    else if (r === "manual") toast("浏览器禁止自动复制：已弹框选中内容，按 Ctrl+C 即可", "");
    else toast(`复制失败：${text}`, "err");
    return r === "ok";
  }

  // ---------- 表单记忆 ----------
  function collectForm() {
    return {
      machine: state.machine,
      where: state.where,
      check_error: el.checkError.value,
      root_dir: el.rootDir.value,
      data_dir: el.dataDir.value,
      out_dir: el.outDir.value,
      address: el.address.value,
      pinglei: el.pinglei.value,
      mode: el.mode.value,
      auto_mode: el.autoMode.value,
      python: el.pythonPath.value,
      stat_root: el.statRoot.value,
      xlsx: el.xlsx.value,
      sample_limit: el.sampleLimit.value,
    };
  }

  function saveForm() {
    try { localStorage.setItem(SAVE_KEY, JSON.stringify(collectForm())); } catch (e) { /* 忽略 */ }
  }

  function loadSaved() {
    try {
      const raw = localStorage.getItem(SAVE_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (e) {
      return null;
    }
  }

  // ---------- check_error ----------
  function parseIds(rawValue) {
    const raw = rawValue == null ? (el.checkError.value || "") : String(rawValue);
    const items = raw.split(/[,;\s]+/).filter(Boolean);
    const bad = items.filter((x) => !/^\d+$/.test(x));
    return { items, bad, joined: items.join(",") };
  }

  function renderIdHint() {
    const { items, bad } = parseIds();
    if (bad.length) {
      el.idHint.textContent = `存在非数字内容：${bad.slice(0, 6).join("、")}`;
      el.idHint.className = "field-hint bad";
      return false;
    }
    if (!items.length) {
      el.idHint.textContent = "必填：逗号 / 分号 / 空格分隔，例如 83,86,109";
      el.idHint.className = "field-hint";
      return false;
    }
    el.idHint.textContent = `已解析 ${items.length} 个品类ID`;
    el.idHint.className = "field-hint ok";
    return true;
  }

  // ---------- 常用方案（服务端持久化，跨 IP 共享） ----------
  function renderPresetIdHint() {
    const { items, bad } = parseIds(el.presetIds.value);
    if (bad.length) {
      el.presetIdHint.textContent = `存在非数字内容：${bad.slice(0, 6).join("、")}`;
      el.presetIdHint.className = "field-hint bad";
      return false;
    }
    if (!items.length) {
      el.presetIdHint.textContent = "必填：逗号 / 分号 / 空格分隔，例如 83,86,109";
      el.presetIdHint.className = "field-hint";
      return false;
    }
    el.presetIdHint.textContent = `已解析 ${items.length} 个品类ID`;
    el.presetIdHint.className = "field-hint ok";
    return true;
  }

  function renderPresets() {
    el.presetCount.textContent = `${state.presets.length}/${state.presetLimit}`;
    el.btnPresetNew.disabled = state.presets.length >= state.presetLimit;
    el.btnPresetNew.title = state.presets.length >= state.presetLimit
      ? `方案数量已达上限（最多 ${state.presetLimit} 个）`
      : "新建方案";
    el.presetList.innerHTML = "";
    if (!state.presets.length) {
      const empty = document.createElement("p");
      empty.className = "preset-empty";
      empty.textContent = "暂无方案，点击「＋ 新建方案」添加";
      el.presetList.appendChild(empty);
      return;
    }
    const cur = parseIds().joined;
    state.presets.forEach((p) => {
      const idsKey = parseIds(p.ids).joined;
      const expanded = state.expandedPreset === p.id;
      const active = !!cur && cur === idsKey;
      const item = document.createElement("div");
      item.className = "preset-item" + (expanded ? " open" : "") + (active ? " active" : "");

      const row = document.createElement("div");
      row.className = "preset-row";

      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "preset-name";
      toggle.setAttribute("aria-expanded", expanded ? "true" : "false");
      toggle.title = "点击查看品类ID";
      const caret = document.createElement("span");
      caret.className = "preset-caret";
      caret.textContent = "▸";
      const label = document.createElement("b");
      label.textContent = p.name;
      toggle.append(caret, label);
      if (active) {
        const badge = document.createElement("span");
        badge.className = "preset-badge";
        badge.textContent = "使用中";
        toggle.appendChild(badge);
      }
      toggle.addEventListener("click", () => {
        state.expandedPreset = expanded ? "" : p.id;
        renderPresets();
      });

      const use = document.createElement("button");
      use.type = "button";
      use.className = "ghost small preset-use";
      use.textContent = "使用方案";
      use.addEventListener("click", () => applyPreset(p));

      row.append(toggle, use);
      item.appendChild(row);

      if (expanded) {
        const detail = document.createElement("div");
        detail.className = "preset-detail";
        const ids = document.createElement("code");
        ids.className = "preset-ids";
        ids.textContent = p.ids;

        const foot = document.createElement("div");
        foot.className = "preset-detail-foot";
        const count = document.createElement("span");
        count.className = "field-hint ok";
        count.textContent = `共 ${parseIds(p.ids).items.length} 个品类ID`;
        const actions = document.createElement("div");
        actions.className = "preset-actions";
        const edit = document.createElement("button");
        edit.type = "button";
        edit.className = "ghost small";
        edit.textContent = "编辑";
        edit.addEventListener("click", () => openPresetEditor(p));
        const del = document.createElement("button");
        del.type = "button";
        del.className = "ghost small danger";
        del.textContent = "删除";
        del.addEventListener("click", () => deletePreset(p));
        actions.append(edit, del);

        foot.append(count, actions);
        detail.append(ids, foot);
        item.appendChild(detail);
      }
      el.presetList.appendChild(item);
    });
  }

  function openPresetEditor(preset) {
    if (!preset && state.presets.length >= state.presetLimit) {
      toast(`方案数量已达上限（最多 ${state.presetLimit} 个），请先删除旧方案`, "err");
      return;
    }
    state.editingPresetId = preset ? preset.id : "";
    el.presetModalTitle.textContent = preset ? "编辑方案" : "新建方案";
    el.presetName.value = preset ? preset.name : "";
    if (preset) {
      el.presetIds.value = preset.ids;
    } else {
      const cur = parseIds();
      el.presetIds.value = cur.items.length && !cur.bad.length ? cur.joined : "";
    }
    renderPresetIdHint();
    el.presetModal.hidden = false;
    setTimeout(() => el.presetName.focus(), 0);
  }

  function closePresetEditor() {
    el.presetModal.hidden = true;
    state.editingPresetId = "";
  }

  async function savePreset() {
    const name = el.presetName.value.trim();
    if (!name) {
      toast("请填写方案名称", "err");
      el.presetName.focus();
      return;
    }
    const { items, bad, joined } = parseIds(el.presetIds.value);
    if (bad.length) {
      toast(`品类ID 只能填数字：${bad.slice(0, 4).join("、")}`, "err");
      return;
    }
    if (!items.length) {
      toast("请至少填写一个品类ID", "err");
      el.presetIds.focus();
      return;
    }
    const editingId = state.editingPresetId;
    const old = editingId ? state.presets.find((x) => x.id === editingId) : null;
    const url = editingId
      ? `/api/pipeline/presets/${encodeURIComponent(editingId)}`
      : "/api/pipeline/presets";
    el.btnPresetSave.disabled = true;
    try {
      const data = await api(url, {
        method: editingId ? "PUT" : "POST",
        body: JSON.stringify({ name, ids: joined }),
      });
      state.presets = data.presets || state.presets;
      state.presetLimit = data.max || state.presetLimit;
      const saved = data.preset || state.presets.find((x) => x.id === editingId);
      if (saved) state.expandedPreset = saved.id;
      closePresetEditor();

      // 修改后影响：当前 check_error 若正是该方案的旧 ID，则同步为新的 ID；
      // 品类名若仍是该方案的旧名称（未被手动改过），也同步为新名称
      let synced = false;
      if (old && saved) {
        const cur = parseIds().joined;
        if (cur && cur === parseIds(old.ids).joined && parseIds(saved.ids).joined !== cur) {
          el.checkError.value = saved.ids;
          renderIdHint();
          flashField(el.checkError);
          synced = true;
        }
        if (el.pinglei.value.trim() === old.name && saved.name && saved.name !== old.name) {
          el.pinglei.value = saved.name;
          flashField(el.pinglei);
          synced = true;
        }
        if (synced) saveForm();
      }
      renderPresets();
      if (old) toast(synced ? `方案「${(saved && saved.name) || name}」已更新，当前品类ID 已同步` : "方案已更新", "ok");
      else toast(`方案「${name}」已保存`, "ok");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      el.btnPresetSave.disabled = false;
    }
  }

  async function deletePreset(p) {
    let okToGo = true;
    try {
      okToGo = window.confirm(`确定删除方案「${p.name}」吗？`);
    } catch (e) { okToGo = true; }
    if (!okToGo) return;
    try {
      const data = await api(`/api/pipeline/presets/${encodeURIComponent(p.id)}`, {
        method: "DELETE",
        body: "{}",
      });
      state.presets = data.presets || state.presets.filter((x) => x.id !== p.id);
      state.presetLimit = data.max || state.presetLimit;
      if (state.expandedPreset === p.id) state.expandedPreset = "";
      renderPresets();
      toast(`方案「${p.name}」已删除`, "ok");
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function loadPresets() {
    try {
      const data = await api("/api/pipeline/presets");
      state.presets = data.presets || [];
      state.presetLimit = data.max || 10;
    } catch (e) {
      state.presets = [];
      toast(`方案加载失败：${e.message}`, "err");
    }
    renderPresets();
  }

  function applyPreset(p) {
    const { joined } = parseIds(p.ids);
    el.checkError.value = joined;
    // 使用方案时，高级设置里的「品类名」默认改为该方案名称（之后仍可手动修改）
    el.pinglei.value = p.name;
    renderIdHint();
    saveForm();
    flashField(el.checkError);
    renderPresets();
    toast(`已使用方案「${p.name}」，品类名已设为「${p.name}」`, "ok");
  }

  // ---------- 根路径与目录解析 ----------
  const PATH_HINT_DEFAULT = {
    dataDir: "填相对路径时拼在根路径下；可从第一页复制后粘贴到这里",
    outDir: "报告与统计数据写到这里，留空则用默认值；填相对路径时拼在根路径下",
  };

  function machineRootDir() {
    const m = state.machines.find((x) => x.tag === state.machine);
    return (m && (m.root_dir || m.ai_parent)) || "";
  }

  function effectiveRoot() {
    const cur = el.rootDir.value.trim();
    return cur || machineRootDir();
  }

  function joinRootPath(root, rel) {
    const r = String(root || "").trim().replace(/\/+$/, "");
    const p = String(rel || "").trim().replace(/^\/+/, "");
    if (!r || !p) return "";
    return `${r}/${p}`;
  }

  function toRelativePath(abs, root) {
    const a = String(abs || "").trim();
    const r = String(root || "").trim().replace(/\/+$/, "");
    if (!a) return "";
    if (r && a.startsWith(`${r}/`)) return a.slice(r.length + 1);
    return a;
  }

  function resolveUserPath(value) {
    const v = String(value || "").trim();
    if (!v) return { abs: "", rel: "" };
    if (v.startsWith("/")) return { abs: v, rel: v };
    const root = effectiveRoot();
    if (!root.startsWith("/")) {
      return { abs: "", rel: v, error: "填了相对路径，需要先设置以 / 开头的根路径" };
    }
    return { abs: joinRootPath(root, v), rel: v };
  }

  function renderRootHint() {
    const def = machineRootDir();
    const cur = el.rootDir.value.trim();
    const eff = effectiveRoot();
    if (cur && !cur.startsWith("/")) {
      el.rootDirHint.textContent = "根路径需以 / 开头（仅对数据目录和输出目录生效）";
      el.rootDirHint.className = "field-hint bad";
      return;
    }
    const parts = ["仅对数据目录和输出目录生效", `当前根路径：${eff || "未配置"}`];
    if (def && eff && def !== eff) parts.push(`机器默认：${def}`);
    else if (!cur && def) parts.push("留空自动使用该机器的服务器输入目录");
    el.rootDirHint.textContent = parts.join("　·　");
    el.rootDirHint.className = "field-hint";
  }

  function flashField(node) {
    if (!node) return;
    node.classList.add("flash");
    setTimeout(() => node.classList.remove("flash"), 900);
  }

  // ---------- 地址提示 ----------
  function renderPathHint(target, data) {
    const hint = target === "dataDir" ? el.dataDirHint : el.outDirHint;
    if (!data || data.error) {
      hint.textContent = (data && data.error) || PATH_HINT_DEFAULT[target];
      hint.className = "field-hint";
      return;
    }
    const parts = [];
    if (data.local && data.local.exists) {
      if (target === "dataDir") {
        parts.push(data.local.isdir ? "本地可见" : "本地存在（不是目录）");
      } else {
        parts.push(data.local.isdir
          ? (data.local.writable ? "本地可写" : "本地存在但不可写")
          : "本地存在（不是目录）");
      }
    } else {
      parts.push("本地不可见");
    }
    if (state.where !== "local" && data.remote) {
      if (data.remote.error) parts.push("远端检查失败");
      else if (data.remote.exists) parts.push(data.remote.isdir ? "远端可见" : "远端存在（不是目录）");
      else parts.push("远端不存在");
    }
    const prefix = data._display ? `实际路径：${data._display}　·　` : "";
    hint.textContent = prefix + parts.join("　·　");
    hint.className = "field-hint";
  }

  async function checkPath(target) {
    const raw = (target === "dataDir" ? el.dataDir : el.outDir).value.trim();
    const hint = target === "dataDir" ? el.dataDirHint : el.outDirHint;
    if (!raw) {
      hint.textContent = PATH_HINT_DEFAULT[target];
      hint.className = "field-hint";
      return;
    }
    const res = resolveUserPath(raw);
    if (res.error) {
      renderPathHint(target, { error: res.error });
      return;
    }
    if (!res.abs.startsWith("/")) {
      renderPathHint(target, { error: "需要绝对路径（以 / 开头），或设置根路径后填相对路径" });
      return;
    }
    const q = new URLSearchParams({ path: res.abs });
    if (state.where !== "local" && state.machine) {
      q.set("machine", state.machine);
      q.set("remote", "1");
    }
    try {
      const data = await api(`/api/pipeline/pathinfo?${q.toString()}`);
      data._display = res.abs;
      renderPathHint(target, data);
    } catch (e) {
      renderPathHint(target, { error: "检查失败" });
    }
  }

  function schedulePathCheck(target) {
    clearTimeout(state.pathTimers[target]);
    state.pathTimers[target] = setTimeout(() => checkPath(target), 450);
  }

  // ---------- 机器选择 ----------
  function renderMachines() {
    el.machineSeg.innerHTML = "";
    state.machines.forEach((m) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "machine-btn" + (m.tag === state.machine ? " active" : "");
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", m.tag === state.machine ? "true" : "false");
      btn.title = `${m.label}　${m.host || ""}\nAI 父目录：${m.ai_parent || "-"}`;

      const name = document.createElement("b");
      name.textContent = m.tag;
      const sub = document.createElement("span");
      sub.textContent = `${m.target} · ${m.host || "-"}`;
      btn.append(name, sub);
      btn.addEventListener("click", () => selectMachine(m.tag, true));
      el.machineSeg.appendChild(btn);
    });
  }

  function selectMachine(tag, byUser) {
    const m = state.machines.find((x) => x.tag === tag);
    if (!m) return;
    const prev = state.machine;
    state.machine = tag;

    // 根路径：用户没改过就跟着机器走（默认 = 该机器的服务器输入目录）
    const mRoot = m.root_dir || m.ai_parent || "";
    const curRoot = el.rootDir.value.trim();
    if (!curRoot || curRoot === state.idleRoot || !byUser) {
      el.rootDir.value = mRoot;
    }
    state.idleRoot = mRoot;

    // 用户没改过默认地址时，切换机器自动换成该机器的默认地址（相对根路径）
    const effRoot = effectiveRoot();
    const defData = toRelativePath(m.data_dir || "", effRoot);
    const defOut = toRelativePath(m.out_dir || "", effRoot);
    const dataDir = el.dataDir.value.trim();
    const outDir = el.outDir.value.trim();
    if (!dataDir || dataDir === state.idleDataDir || !byUser) {
      el.dataDir.value = defData;
    }
    if (!outDir || outDir === state.idleOutDir || !byUser) {
      el.outDir.value = defOut;
    }
    if (!el.xlsx.value.trim() && m.category_xlsx) el.xlsx.value = m.category_xlsx;
    if (!el.pinglei.value.trim() && m.pinglei_name) el.pinglei.value = m.pinglei_name;

    // 解释器：用户没改过就跟着机器走
    const py = el.pythonPath.value.trim();
    if (!py || py === state.idlePython || !byUser) {
      el.pythonPath.value = m.python || "";
    }
    state.idlePython = m.python || "";

    state.idleDataDir = defData;
    state.idleOutDir = defOut;
    el.machineHint.textContent = mRoot
      ? `默认根路径（服务器输入目录）：${mRoot}`
      : `${m.label}：未配置默认输入目录，请手动填写根路径`;
    // 换机器后旧的探测结果作废
    el.envPanel.hidden = true;
    el.envPanel.innerHTML = "";
    el.envStatus.textContent = "检测该机器上可用的 Python 解释器";
    renderMachineEnv();
    renderMachines();
    renderRootHint();
    renderPathHint("dataDir", null);
    renderPathHint("outDir", null);
    schedulePathCheck("dataDir");
    schedulePathCheck("outDir");
    saveForm();
  }

  function renderMachineEnv() {
    const m = state.machines.find((x) => x.tag === state.machine);
    el.envChips.innerHTML = "";
    if (!m) return;
    [
      ["机器", `${m.tag}（${m.target}）`],
      ["主机", `${m.host || "-"}:${m.port || 22}`],
      ["AI 父目录", m.ai_parent || "-"],
    ].forEach(([k, v]) => {
      const chip = document.createElement("span");
      chip.className = "chip-env";
      const dot = document.createElement("span");
      dot.className = "dot ok";
      const strong = document.createElement("b");
      strong.textContent = v;
      chip.append(dot, document.createTextNode(`${k}：`), strong);
      chip.title = `${k}：${v}`;
      el.envChips.appendChild(chip);
    });
  }

  // ---------- 执行位置 ----------
  function setWhere(where) {
    state.where = where;
    el.whereSeg.querySelectorAll("button").forEach((b) => {
      b.classList.toggle("active", b.dataset.where === where);
    });
    el.whereHint.textContent = where === "local"
      ? "只在控制台所在机器执行；数据目录不可见会直接报错"
      : where === "remote"
        ? "只在所选机器上执行（脚本与依赖需在目标机可用）"
        : "本机能访问数据目录就本地跑，本地失败会自动回退远端";
    saveForm();
    schedulePathCheck("dataDir");
    schedulePathCheck("outDir");
  }

  // ---------- 环境检测 ----------
  function envSource() {
    return state.where === "local" ? "local" : "remote";
  }

  function renderEnvPanel(data) {
    el.envPanel.hidden = false;
    el.envPanel.innerHTML = "";

    const head = document.createElement("div");
    head.className = "env-head";
    const title = document.createElement("b");
    title.textContent = `${data.label || data.machine} · ${data.source === "local" ? "本机" : "远端"}`;
    const count = document.createElement("span");
    count.className = "hint";
    count.textContent = `${(data.candidates || []).length} 个候选${data.cached ? "（缓存 60s）" : ""}`;
    head.append(title, count);
    el.envPanel.appendChild(head);

    (data.candidates || []).forEach((it) => {
      const row = document.createElement("div");
      row.className = "env-row" + (it.python === data.recommended ? " recommended" : "");

      const path = document.createElement("code");
      path.className = "env-path";
      path.textContent = it.python;
      path.title = it.error || it.python;

      if (it.python === data.recommended) {
        const tag = document.createElement("span");
        tag.className = "env-recommend";
        tag.textContent = "推荐";
        row.appendChild(tag);
      }

      const ver = document.createElement("span");
      ver.className = "env-ver";
      ver.textContent = it.version ? `py ${it.version}` : "—";

      const deps = document.createElement("span");
      deps.className = "dep-chip " + (it.ok ? "ok" : "bad");
      deps.textContent = it.ok
        ? `pandas ${it.deps.pandas} · openpyxl ${it.deps.openpyxl} · pillow ${it.deps.PIL}`
        : (it.error || "不可用");

      const use = document.createElement("button");
      use.type = "button";
      use.className = "ghost small env-use";
      use.textContent = it.python === data.recommended ? "采用" : "使用";
      use.disabled = !it.exists;
      use.addEventListener("click", () => {
        el.pythonPath.value = it.python;
        el.pythonPath.classList.add("flash");
        setTimeout(() => el.pythonPath.classList.remove("flash"), 900);
        saveForm();
        toast("已切换解释器，下次执行生效", "ok");
      });

      row.append(path, ver, deps, use);
      el.envPanel.appendChild(row);
    });

    if (!(data.candidates || []).length) {
      const empty = document.createElement("p");
      empty.className = "hint";
      empty.textContent = "没有找到候选解释器";
      el.envPanel.appendChild(empty);
    }
  }

  async function probeEnv(refresh) {
    if (!state.machine) { toast("请先选择机器", "err"); return; }
    const q = new URLSearchParams({
      machine: state.machine,
      source: envSource(),
      python: el.pythonPath.value.trim(),
    });
    if (refresh) q.set("refresh", "1");

    el.btnEnvProbe.disabled = true;
    el.envStatus.textContent = "检测中…";
    try {
      const data = await api(`/api/pipeline/env?${q.toString()}`);
      renderEnvPanel(data);
      const usable = (data.candidates || []).filter((x) => x.ok);
      el.envStatus.textContent = usable.length
        ? `可用 ${usable.length} 个，推荐：${shortPath(data.recommended)}`
        : "没有可用解释器，需要安装 pandas/openpyxl/pillow";
      if (!el.pythonPath.value.trim() && data.recommended) {
        el.pythonPath.value = data.recommended;
        saveForm();
      }
    } catch (e) {
      el.envStatus.textContent = e.message;
      toast(e.message, "err");
    } finally {
      el.btnEnvProbe.disabled = false;
    }
  }

  function shortPath(p) {
    const s = String(p || "");
    const parts = s.split("/");
    return parts.length > 4 ? "…/" + parts.slice(-2).join("/") : s;
  }

  // ---------- 阶段条 ----------
  function renderStages() {
    const stages = (state.cfg && state.cfg.stages) || [
      ["check", "自检"], ["stat", "统计整理"], ["report", "生成报告"], ["done", "完成"],
    ];
    el.pipeStages.innerHTML = "";
    stages.forEach(([key, name]) => {
      const li = document.createElement("li");
      li.className = "stage";
      li.dataset.phase = key;
      li.textContent = name;
      el.pipeStages.appendChild(li);
    });
  }

  function setStage(phase) {
    const items = Array.from(el.pipeStages.querySelectorAll(".stage"));
    const idx = items.findIndex((n) => n.dataset.phase === phase);
    if (idx < 0) return;
    items.forEach((n, i) => {
      n.classList.remove("active", "done", "error");
      if (i < idx) n.classList.add("done");
      if (i === idx) n.classList.add("active");
    });
    el.pipeState.textContent = items[idx].textContent;
  }

  function markStagesDone() {
    el.pipeStages.querySelectorAll(".stage").forEach((n) => {
      n.classList.remove("active", "error");
      n.classList.add("done");
    });
    el.pipeState.textContent = "已完成";
  }

  function markStagesError() {
    let active = el.pipeStages.querySelector(".stage.active");
    if (!active) {
      active = el.pipeStages.querySelector(".stage:not(.done)");
    }
    if (active) {
      active.classList.remove("active");
      active.classList.add("error");
      el.pipeState.textContent = `失败于「${active.textContent}」`;
    } else {
      el.pipeState.textContent = "失败";
    }
  }

  function renderBusy() {
    const busy = state.cfg && state.cfg.busy;
    if (!state.running && busy) {
      el.pipeState.textContent = `其他任务执行中（${busy.machine}）`;
    }
  }

  function tick() {
    if (!state.running) return;
    const sec = Math.max(0, Math.round((Date.now() - state.startedAt) / 1000));
    el.pipeMeta.textContent = `运行中 · 已用时 ${sec}s`;
  }

  function setRunning(on) {
    state.running = on;
    el.btnRun.disabled = on;
    el.btnReport.disabled = on;
    el.btnEnvProbe.disabled = on;
    el.btnStop.hidden = !on;
    el.btnRun.textContent = on ? "执行中…" : "开始统计并生成报告";
    clearInterval(state.timer);
    if (on) {
      state.startedAt = Date.now();
      state.timer = setInterval(tick, 1000);
      tick();
    }
  }

  // ---------- 日志 ----------
  // 切到第一页再切回来时，日志不该消失：写一份到 sessionStorage（单标签页级），
  // 回来先画缓存的，再按需要接上还在跑的任务事件流。
  const LOG_KEY = "pipeline.log";
  const LOG_KEEP_LINES = 1200;
  const LOG_KEEP_BYTES = 700 * 1024;
  const logStore = [];        // [ts, level, src, msg]
  let logSaveTimer = 0;

  function saveLog() {
    logSaveTimer = 0;
    try {
      let text = JSON.stringify(logStore);
      if (text.length > LOG_KEEP_BYTES) {
        text = JSON.stringify(logStore.slice(-Math.floor(LOG_KEEP_LINES / 2)));
      }
      sessionStorage.setItem(LOG_KEY, text);
    } catch (e) { /* 隐私模式 / 配额满：只留内存 */ }
  }

  function scheduleSaveLog() {
    if (logSaveTimer) return;
    logSaveTimer = setTimeout(saveLog, 400);
  }

  function dropSavedLog() {
    if (logSaveTimer) { clearTimeout(logSaveTimer); logSaveTimer = 0; }
    try { sessionStorage.removeItem(LOG_KEY); } catch (e) { /* 忽略 */ }
  }

  const LOG_KEEP_DOM = 4000;      // 页面上最多留多少行
  const logQueue = [];
  let logTimer = 0;

  function buildLogLine(ts, level, msg, src) {
    const line = document.createElement("span");
    line.className = "ln " + (level || "INFO");
    if (src) {
      const badge = document.createElement("span");
      badge.className = "src-badge";
      badge.textContent = src;
      line.appendChild(badge);
    }
    const t = document.createElement("span");
    t.className = "ts";
    t.textContent = ts;
    line.appendChild(t);
    line.appendChild(document.createTextNode(msg));
    return line;
  }

  // 单条直绘：只用于「恢复上次日志」这类一次性批量，不必再排队
  function drawLog(ts, level, msg, src) {
    el.pipeLog.appendChild(buildLogLine(ts, level, msg, src));
    state.logLines += 1;
    el.logCount.textContent = `${state.logLines} 行`;
    if (el.pipeLog.childNodes.length > LOG_KEEP_DOM) {
      el.pipeLog.removeChild(el.pipeLog.firstChild);
    }
  }

  // 批量追加：SSE 一行一个事件，逐条 append + 改计数 + 滚动会触发大量重排；
  // 攒 ~30ms 合成一次 DOM 写入，计数与滚动每批只做一次。
  // 用 setTimeout 而不是 rAF：页面被隐藏（切到控制台视图）时 rAF 会被暂停。
  function flushLogs() {
    logTimer = 0;
    if (!logQueue.length) return;
    const batch = logQueue.length;
    const frag = document.createDocumentFragment();
    for (const it of logQueue) {
      frag.appendChild(buildLogLine(it.ts, it.level, it.msg, it.src));
      logStore.push([it.ts, it.level, it.src, it.msg]);
    }
    logQueue.length = 0;
    el.pipeLog.appendChild(frag);
    let drop = el.pipeLog.childNodes.length - LOG_KEEP_DOM;
    while (drop-- > 0) el.pipeLog.removeChild(el.pipeLog.firstChild);
    if (logStore.length > LOG_KEEP_LINES) logStore.splice(0, logStore.length - LOG_KEEP_LINES);
    state.logLines += batch;
    el.logCount.textContent = `${state.logLines} 行`;
    if (el.autoScroll.checked) el.pipeLog.scrollTop = el.pipeLog.scrollHeight;
    scheduleSaveLog();
  }

  function appendLog(level, msg, src) {
    logQueue.push({ ts: hhmmss(), level: level || "INFO", src: src || "", msg });
    if (!logTimer) logTimer = setTimeout(flushLogs, 30);
  }

  // 页面加载时把上次的日志画回来（任务已结束的情况）
  function restoreSavedLog() {
    let arr = [];
    try { arr = JSON.parse(sessionStorage.getItem(LOG_KEY) || "[]") || []; } catch (e) { arr = []; }
    if (!Array.isArray(arr) || !arr.length) return;
    for (const it of arr) {
      if (Array.isArray(it) && it.length >= 4) {
        drawLog(it[0], it[1], it[3], it[2]);
        logStore.push(it);
      }
    }
    if (el.autoScroll.checked) el.pipeLog.scrollTop = el.pipeLog.scrollHeight;
  }

  function clearLog() {
    logQueue.length = 0;
    if (logTimer) { clearTimeout(logTimer); logTimer = 0; }
    el.pipeLog.textContent = "";
    state.logLines = 0;
    el.logCount.textContent = "0 行";
    logStore.length = 0;
    dropSavedLog();
  }

  // 切页面期间任务还在跑：接回事件流，从 0 号事件回放，日志/阶段/产物一起复原
  function reattach(busy) {
    state.taskId = busy.task_id;
    clearLog();                       // 回放会重发全部日志，先清掉免得重复
    state.artifacts = [];
    renderArtifacts();
    renderSummary(null);
    setRunning(true);
    state.startedAt = Date.now() - Math.max(0, Number(busy.running_sec || 0)) * 1000;
    el.pipeState.textContent = "接入中…";   // 回放拿到 phase 事件后会被覆盖
    tick();
    appendLog("sys", `已接入执行中的任务 ${state.taskId}（${busy.machine || "-"}），日志回放中`, "");
    attachStream(state.taskId);
  }

  // ---------- 产物 ----------
  const KIND_LABEL = {
    report: "报告（本机版）",
    report_share: "报告（分享版）",
    text: "明细文本",
  };

  function renderArtifacts() {
    el.artifactList.innerHTML = "";
    if (!state.artifacts.length) {
      const empty = document.createElement("p");
      empty.className = "hint";
      empty.textContent = "尚未生成报告";
      el.artifactList.appendChild(empty);
      el.artifactHint.textContent = "尚未生成报告";
      return;
    }
    el.artifactHint.textContent = `共 ${state.artifacts.length} 个文件`;
    state.artifacts.forEach((art) => {
      const row = document.createElement("div");
      row.className = "artifact-row";

      const badge = document.createElement("span");
      badge.className = "machine-badge";
      badge.textContent = art.machine || "-";

      const info = document.createElement("div");
      info.className = "artifact-info";
      const name = document.createElement("b");
      name.textContent = art.name;
      name.title = art.path;
      const kind = document.createElement("span");
      kind.className = "hint";
      kind.textContent = `${KIND_LABEL[art.kind] || art.kind}${art.remote ? "　·　远端取回" : ""}`;
      info.append(name, kind);

      const open = document.createElement("a");
      open.className = "ghost small";
      open.href = art.open_url;
      open.target = "_blank";
      open.rel = "noopener";
      open.textContent = "打开";

      const dl = document.createElement("a");
      dl.className = "ghost small";
      dl.href = art.download_url;
      dl.textContent = "下载";

      row.append(badge, info, open, dl);
      el.artifactList.appendChild(row);
    });
  }

  const SUM_LABEL = { right: "right", mistake: "mistake", miss: "miss", LouXuan: "LouXuan" };

  function renderSummary(counts) {
    el.sumChips.innerHTML = "";
    if (!counts) return;
    Object.keys(SUM_LABEL).forEach((key) => {
      const chip = document.createElement("span");
      chip.className = `sum-chip ${key}`;
      const label = document.createElement("span");
      label.textContent = SUM_LABEL[key];
      const val = document.createElement("b");
      val.textContent = Number(counts[key] || 0).toLocaleString();
      chip.append(label, val);
      el.sumChips.appendChild(chip);
    });
  }

  // ---------- SSE ----------
  function attachStream(taskId) {
    if (state.es) {
      try { state.es.close(); } catch (e) { /* 忽略 */ }
    }
    const es = new EventSource(`/api/stream/${taskId}`);
    state.es = es;
    es.onmessage = (msg) => {
      let ev;
      try { ev = JSON.parse(msg.data); } catch (e) { return; }
      if (ev.type === "log") {
        appendLog(ev.level, ev.msg, ev.src);
      } else if (ev.type === "phase") {
        setStage(ev.phase);
      } else if (ev.type === "artifact") {
        state.artifacts.push(ev);
        renderArtifacts();
      } else if (ev.type === "summary") {
        renderSummary(ev.counts);
      } else if (ev.type === "end") {
        es.close();
        state.es = null;
        flushLogs();          // 收尾时把还在队列里的最后几行落下来
        saveLog();
        setRunning(false);
        el.pipeMeta.textContent = "";
        if (ev.rc === 0) {
          markStagesDone();
          toast("流水线执行完成", "ok");
        } else if (ev.rc === 130) {
          markStagesError();
          toast("已停止", "");
        } else {
          markStagesError();
          toast(`执行失败（rc=${ev.rc}），详见日志`, "err");
          // rc=2 表示缺报告依赖：自动探测一次环境，方便直接换解释器重跑
          if (ev.rc === 2) probeEnv(true);
        }
      }
    };
    es.onerror = () => { /* 浏览器会自动重连；任务结束后端断流 */ };
  }

  // ---------- 提交 ----------
  function buildBody(stage) {
    const { items, bad } = parseIds();
    if (stage !== "report") {
      if (!items.length) throw new Error("请先填写 check_error");
      if (bad.length) throw new Error(`check_error 只能填数字：${bad.slice(0, 4).join("、")}`);
    }
    const dataRaw = el.dataDir.value.trim();
    const dataRes = resolveUserPath(dataRaw);
    if (!dataRes.abs) {
      throw new Error(dataRes.error || "请填写数据目录（可填相对根路径的相对路径）");
    }
    if (!dataRes.abs.startsWith("/")) {
      throw new Error("数据目录必须是绝对路径，或设置根路径后填相对路径");
    }
    const outRaw = el.outDir.value.trim();
    const outRes = resolveUserPath(outRaw);
    if (outRaw && !outRes.abs.startsWith("/")) {
      throw new Error(outRes.error || "输出目录必须是绝对路径，或设置根路径后填相对路径");
    }
    if (!state.machine) throw new Error("请先选择 60T 或 40T 机器");
    return {
      stage,
      machine: state.machine,
      where: state.where,
      check_error: items.join(","),
      data_dir: dataRes.abs,
      out_dir: outRes.abs,
      stat_root: el.statRoot.value.trim(),
      address: el.address.value.trim(),
      pinglei_name: el.pinglei.value.trim(),
      python: el.pythonPath.value.trim(),
      mode: Number(el.mode.value || 1),
      auto_mode: Number(el.autoMode.value || 0),
      category_xlsx: el.xlsx.value.trim(),
      sample_image_limit: Number(el.sampleLimit.value || 100),
    };
  }

  async function run(stage) {
    if (state.running) return;
    let body;
    try {
      body = buildBody(stage);
    } catch (e) {
      toast(e.message, "err");
      return;
    }
    saveForm();
    clearLog();
    state.artifacts = [];
    renderArtifacts();
    renderSummary(null);
    el.pipeStages.querySelectorAll(".stage").forEach((n) => {
      n.classList.remove("active", "done", "error");
    });
    el.pipeState.textContent = "提交中…";
    setRunning(true);
    try {
      const data = await api("/api/pipeline/run", { method: "POST", body: JSON.stringify(body) });
      state.taskId = data.task_id;
      appendLog("sys", `任务 ${data.task_id} 已创建 · ${data.machine} · ${data.where === "remote" ? "远端执行" : "本地执行"}`, "");
      if (data.stages) {
        state.cfg.stages = data.stages;
        renderStages();
      }
      attachStream(data.task_id);
    } catch (e) {
      setRunning(false);
      el.pipeState.textContent = "未启动";
      appendLog("ERROR", e.message, "");
      toast(e.message, "err");
    }
  }

  async function stop() {
    if (!state.taskId) return;
    try {
      await api(`/api/pipeline/stop/${state.taskId}`, { method: "POST", body: "{}" });
      toast("已发送停止请求", "");
    } catch (e) {
      toast(e.message, "err");
    }
  }

  // ---------- 配置加载 ----------
  function applyDefaults(defaults) {
    el.address.value = defaults.address || "";
    el.mode.value = String(defaults.mode || 1);
    el.autoMode.value = String(defaults.auto_mode || 0);
    el.sampleLimit.value = String(defaults.sample_image_limit || 100);
    el.xlsx.value = defaults.category_xlsx || "";
    el.pinglei.value = defaults.pinglei_name || "";
    el.pathNote.textContent =
      `脚本目录：${defaults.scripts_dir || "-"}　·　解释器：${defaults.python || "-"}`;
  }

  function renderDeps(cfg) {
    const missing = cfg.missing || [];
    if (!missing.length) {
      el.depWarn.hidden = true;
      return;
    }
    el.depWarn.hidden = false;
    el.depWarn.textContent =
      `本地解释器缺少报告依赖：${missing.join("、")} —— 请执行 python -m pip install ${missing.join(" ")}`
      + "。统计步骤仍可执行；若走远端执行，会在目标机上单独检测依赖。";
  }

  async function loadConfig() {
    el.cfgState.textContent = "加载中…";
    try {
      const cfg = await api("/api/pipeline/config");
      state.cfg = cfg;
      state.machines = cfg.machines || [];
      if (!state.machines.length) {
        el.cfgState.textContent = "未配置机器";
        toast("config.yaml 里没有可用的 targets / machine_map", "err");
        return;
      }
      renderStages();
      applyDefaults(cfg.defaults || {});
      renderDeps(cfg);
      await loadPresets();
      el.cfgState.textContent = "就绪";

      // 优先级：URL 参数 > 上次保存 > 第一台机器默认
      const params = new URLSearchParams(location.search);
      const saved = loadSaved();
      const urlMachine = params.get("machine") || "";
      const tag = state.machines.some((m) => m.tag === urlMachine)
        ? urlMachine
        : (saved && state.machines.some((m) => m.tag === saved.machine) ? saved.machine : state.machines[0].tag);

      state.machine = "";
      selectMachine(tag, false);

      if (saved) {
        if (saved.check_error) el.checkError.value = saved.check_error;
        if (saved.where) setWhere(saved.where);
        if (saved.address) el.address.value = saved.address;
        if (saved.pinglei) el.pinglei.value = saved.pinglei;
        if (saved.mode) el.mode.value = String(saved.mode);
        if (saved.auto_mode) el.autoMode.value = String(saved.auto_mode);
        if (saved.python) el.pythonPath.value = saved.python;
        if (saved.stat_root) el.statRoot.value = saved.stat_root;
        if (saved.sample_limit) el.sampleLimit.value = String(saved.sample_limit);
        if (saved.root_dir) el.rootDir.value = saved.root_dir;
        // 兼容旧版本保存的绝对路径：在根路径下的转成相对路径显示
        const root = effectiveRoot();
        if (saved.data_dir) el.dataDir.value = toRelativePath(saved.data_dir, root);
        if (saved.out_dir) el.outDir.value = toRelativePath(saved.out_dir, root);
        if (saved.xlsx) el.xlsx.value = saved.xlsx;
      }

      // URL 参数：从第一页「去第二页」带过来
      const addr = params.get("addr") || "";
      const out = params.get("out") || "";
      const check = params.get("check") || "";
      if (addr) el.dataDir.value = addr;
      if (out) el.outDir.value = out;
      if (check) el.checkError.value = check;

      if (cfg.busy) {
        renderBusy();
        toast(`已有任务在执行：${cfg.busy.machine}`, "");
        // 从第一页切回来时任务还没结束：接上事件流，别让日志停在半截
        if (cfg.busy.task_id && !state.running) reattach(cfg.busy);
      }
      renderIdHint();
      renderPresets();
      renderRootHint();
      checkPath("dataDir");
      checkPath("outDir");
      saveForm();
    } catch (e) {
      el.cfgState.textContent = "加载失败";
      toast(e.message, "err");
    }
  }

  // ---------- 绑定 ----------
  function bind() {
    renderThemeBtn();
    el.btnTheme.addEventListener("click", () => setTheme(currentTheme() === "dark" ? "light" : "dark"));

    // 内嵌在首页里：点「部署控制台」通知父页面切视图，不跳转、不重载
    if (el.navConsole) {
      el.navConsole.addEventListener("click", (e) => {
        if (!EMBED) return;          // 独立打开时按普通链接回首页
        e.preventDefault();
        try {
          parent.postMessage({ type: "nav", view: "console" }, location.origin);
        } catch (err) { location.href = "/"; }
      });
    }
    // 父页面发来的两类消息：换主题 / 又切回这个视图（补滚到底）
    window.addEventListener("message", (e) => {
      if (e.origin !== location.origin) return;
      const d = e.data || {};
      if (d.type === "theme" && (d.theme === "dark" || d.theme === "light")) {
        setTheme(d.theme);
      } else if (d.type === "shown") {
        flushLogs();                     // 隐藏期间排队没画的日志，显示时补上
        if (el.autoScroll.checked) el.pipeLog.scrollTop = el.pipeLog.scrollHeight;
      }
    });

    el.btnLogout.addEventListener("click", async () => {
      try { await fetch("/logout", { method: "POST" }); } catch (e) { /* 忽略 */ }
      location.href = "/login";
    });
    el.btnReload.addEventListener("click", () => loadConfig());

    el.whereSeg.querySelectorAll("button").forEach((b) => {
      b.addEventListener("click", () => setWhere(b.dataset.where));
    });

    document.querySelectorAll("[data-paste]").forEach((b) => {
      b.addEventListener("click", async () => {
        const input = $(b.dataset.paste);
        try {
          const text = await navigator.clipboard.readText();
          if (text) {
            input.value = text.trim();
            input.dispatchEvent(new Event("input"));
            toast("已粘贴", "ok");
            return;
          }
        } catch (e) { /* 浏览器不给读剪贴板 */ }
        input.focus();
        toast("浏览器不允许读取剪贴板，请手动 Ctrl+V", "err");
      });
    });

    document.querySelectorAll("[data-clear]").forEach((b) => {
      b.addEventListener("click", () => {
        const input = $(b.dataset.clear);
        input.value = "";
        input.dispatchEvent(new Event("input"));
      });
    });

    el.checkError.addEventListener("input", () => {
      renderIdHint();
      renderPresets();
      saveForm();
    });
    el.rootDir.addEventListener("input", () => {
      renderRootHint();
      saveForm();
      schedulePathCheck("dataDir");
      schedulePathCheck("outDir");
    });
    ["dataDir", "outDir"].forEach((key) => {
      const input = $(key);
      input.addEventListener("input", () => {
        saveForm();
        schedulePathCheck(key);
      });
    });
    [el.address, el.pinglei, el.mode, el.autoMode, el.statRoot, el.xlsx, el.sampleLimit]
      .forEach((node) => node.addEventListener("change", saveForm));

    // 方案管理
    el.btnPresetNew.addEventListener("click", () => openPresetEditor(null));
    el.btnPresetSave.addEventListener("click", savePreset);
    el.btnPresetCancel.addEventListener("click", closePresetEditor);
    el.btnPresetClose.addEventListener("click", closePresetEditor);
    el.presetIds.addEventListener("input", renderPresetIdHint);
    el.presetName.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); savePreset(); }
    });
    el.presetModal.addEventListener("click", (e) => {
      if (e.target === el.presetModal) closePresetEditor();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !el.presetModal.hidden) closePresetEditor();
    });

    el.btnEnvProbe.addEventListener("click", () => probeEnv(true));

    el.btnRun.addEventListener("click", () => run("all"));
    el.btnReport.addEventListener("click", () => run("report"));
    el.btnStop.addEventListener("click", stop);

    el.btnClearLog.addEventListener("click", clearLog);
    el.btnCopyLog.addEventListener("click", () => {
      flushLogs();          // 先落盘再复制，避免漏掉最后一批
      copyAndToast(el.pipeLog.innerText, "日志已复制");
    });

    window.addEventListener("beforeunload", () => {
      if (state.es) {
        try { state.es.close(); } catch (e) { /* 忽略 */ }
      }
    });
    // 切页面 / 关标签页前把日志落盘（sessionStorage 只在同一标签页内有效）
    window.addEventListener("pagehide", () => {
      flushLogs();
      saveLog();
      if (state.es) {
        try { state.es.close(); } catch (e) { /* 忽略 */ }
      }
    });

    renderArtifacts();
  }

  bind();
  restoreSavedLog();    // 先画出上次的日志，再按配置决定要不要接上正在跑的任务
  loadConfig();
})();
