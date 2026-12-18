#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
webapp.py —— 部署可视化 Web 控制台

在浏览器里完成：选包 -> 预演/部署 -> 流水线进度 + 实时日志
外加每台目标服务器一个终端：在各自 ai_parent 目录下执行命令并实时回显输出，
cwd 跨命令保留，多台服务器可以同时在各自终端里跑命令。

启动:
    python webapp.py                          # http://127.0.0.1:8770
    python webapp.py --host 0.0.0.0           # 局域网/外网可访问
    python webapp.py --host 0.0.0.0 --port 9000 --token mykey

注意:
    * 终端会在服务器B 上执行任意命令；默认只监听 127.0.0.1。
    * 监听非本机地址时，若没配 web.access_token 会自动生成临时 token，
      URL 形如 http://192.168.13.15:8770/?token=xxxxx，浏览器会记住 cookie。
    * 部署复用 deploy_ai.py 的全部逻辑（备份、校验、回滚都在）。
执行：
    cd /home/nvidia/Documents/testing_console_algorithm
    *./stop.sh
    *nohup ./start_bg.sh > /dev/null 2>&1 &
"""

import argparse
import base64
import codecs
import hashlib
import hmac
import importlib.util
import json
import logging
import logging.handlers
import mimetypes
import os
import posixpath
import queue
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import deploy_ai as core
import deploy_lock
from flask import (Flask, Response, jsonify, redirect, request, send_file,
                   send_from_directory)
from markupsafe import escape

HERE = os.path.dirname(os.path.abspath(__file__))
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
WEB_DIR = os.path.join(HERE, "web")
# 允许用 DEPLOY_CONFIG 指向别的配置文件（自测 / 多环境切换）
DEFAULT_CONFIG = os.environ.get("DEPLOY_CONFIG") or os.path.join(HERE, "config.yaml")

app = Flask(__name__, static_folder=None)
TASKS: Dict[str, "Task"] = {}

# 已完成任务保留策略：产物下载链接用 tid 做白名单，不能立刻删；
# 但每个任务最多攒 2 万条事件，长期运行不回收会把内存吃满。
TASK_TTL_SEC = 6 * 3600        # 结束超过 6 小时回收
TASK_KEEP_MAX = 120            # 最多留 120 个任务（含运行中的）

# 单次目录列举上限：超大目录（几千个 TEST_xxx）一次全量返回会让 JSON 和 DOM 都很重
BROWSE_MAX = 2000


# 部署锁：带租约。卡死的任务会在租约过期/长时间无进展后被回收，
# 而不是让按钮一直显示“已有部署任务在执行”。
DEPLOY_LOCK = deploy_lock.DeployLock(
    ttl=60.0,              # 心跳续约有效期
    beat_interval=5.0,     # 执行线程每 5 秒续约
    stall_timeout=900.0,   # 15 分钟没有任何日志/进度 -> 判定卡死
    hard_timeout=3600.0,   # 单任务绝对上限 1 小时
    confirm_timeout=900.0, # 等待人工确认最多 15 分钟
    reap_interval=5.0,
    # 锁状态落盘，多进程（gunicorn -w N / 多实例）之间也能互斥
    state_path=os.path.join(HERE, "_state", "deploy_lock.json"),
)
ETA = deploy_lock.EtaEstimator(
    os.path.join(HERE, "_logs", "deploy_times.json"), default_sec=600.0)

# 正在执行的部署任务 id：首页切页面 / 换标签页回来后靠它接回事件流（继续看日志）。
# 任务一结束就清空，避免前端接到已经结束的旧任务。
DEPLOY_ACTIVE: Dict[str, Any] = {"task_id": ""}

# ---------- 访问控制状态（由 main() 填充） ----------
TOKEN_COOKIE = "ai_console_token"
SESSION_COOKIE = "ai_console_session"
ACCESS_TOKEN = ""          # 脚本/接口令牌，空=不用
AUTH_USER = ""             # 登录用户名，空=不用密码登录
AUTH_PASS_SHA = ""         # 登录密码的 sha256（十六进制）
SESSION_SECRET = ""        # 会话签名密钥
SESSION_DAYS = 1          # 「记住我」有效期（天）
AUTH_REQUIRED = False
LOGIN_FAILS: Dict[str, List[float]] = {}
FAIL_LIMIT = 5             # 5 次失败
FAIL_WINDOW = 300          # 5 分钟内锁

# 流水线阶段（与 deploy_ai 里 phase_hook 发出来的名字一一对应）
STAGES = [
    ("preflight", "预检"),
    ("match", "匹配"),
    ("download", "下载"),
    ("extract", "解压"),
    ("locate", "定位产物"),
    ("drop", "落包"),
    ("upload", "上传临时区"),
    ("verify", "校验"),
    ("switch", "切换"),
    ("done", "完成"),
]


# ============================================================
# 任务模型：所有输出都进事件队列，前端用 SSE 拉
# ============================================================
class Task:
    def __init__(self, kind: str, title: str = ""):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.title = title
        self.created = time.time()
        self.done = False
        self.rc: Optional[int] = None
        self.stop_flag = False
        self.chan = None            # 终端任务持有的 SSH channel
        self.lock = threading.Lock()
        self._cond = threading.Condition(self.lock)   # SSE 推送：有事件立刻唤醒
        self._events: List[dict] = []
        self._seq = 0
        self._base_seq = 1          # _events[0] 的 seq（seq 从 1 开始）；裁剪后同步更新
        self._gate = threading.Event()
        self._answer: Optional[bool] = None
        self.lease: Optional[deploy_lock.Lease] = None   # 持有的部署锁

    # ---------- 事件 ----------
    def emit(self, etype: str, **data: Any) -> None:
        with self._cond:
            self._seq += 1
            self._events.append(dict(data, seq=self._seq, type=etype, t=time.time()))
            # 防止长时间任务把内存吃满
            if len(self._events) > 20000:
                del self._events[:5000]
                self._base_seq = self._events[0]["seq"]
            self._cond.notify_all()
        # 有实际输出才算“任务有进展”，卡死判定看的是这个时间
        if self.lease is not None:
            phase = data.get("phase") if etype == "phase" else None
            prog = None
            if etype == "progress" and data.get("total"):
                try:
                    prog = float(data["done"]) / float(data["total"])
                except (TypeError, ZeroDivisionError):
                    prog = None
            self.lease.touch(phase=phase, progress=prog)

    def _slice_from(self, seq: int) -> List[dict]:
        """返回 seq 之后的事件（内部用，调用方需已持有 self.lock）。

        seq 单调连续、_events 只追加，所以按 _base_seq 偏移直接切片即可，
        复杂度 O(新增条数)；原来是每次全量扫描，日志多时会退化成 O(N²)。
        """
        if not self._events:
            return []
        start = seq + 1 - self._base_seq
        if start <= 0:
            return self._events[:]          # 请求点已被裁剪，退化为从头回放
        if start >= len(self._events):
            return []
        return self._events[start:]

    def since(self, seq: int) -> List[dict]:
        with self.lock:
            return self._slice_from(seq)

    def wait_since(self, seq: int, timeout: float = 15.0) -> List[dict]:
        """阻塞等到有新事件（或超时），返回 seq 之后的所有事件。

        比「每 0.2s 轮询一次」快得多：输出一到就推给浏览器。
        """
        with self._cond:
            evs = self._slice_from(seq)
            if evs or self.done:
                return evs
            self._cond.wait(timeout)
            return self._slice_from(seq)

    def last_seq(self) -> int:
        with self.lock:
            return self._seq

    def finish(self, rc: int) -> None:
        # 幂等：锁回收和任务线程可能同时收尾，只发一次 end
        with self.lock:
            if self.done:
                return
            self.done = True
            self.rc = rc
        self.emit("end", rc=rc)

    # ---------- 人工确认闸门 ----------
    def ask(self, lines: List[str], timeout: int = 900) -> bool:
        self.emit("plan", lines=lines)
        self._answer = None
        self._gate.clear()
        self.emit("await_confirm")
        if self.lease is not None:
            self.lease.mark_confirm(True)
        ok = self._gate.wait(timeout)
        if self.lease is not None:
            self.lease.mark_confirm(False)
        if not ok:
            self.emit("log", level="WARNING",
                      msg=f"等待确认超时（{timeout} 秒），已自动取消并释放部署锁")
        return bool(ok and self._answer)

    def answer(self, ok: bool) -> None:
        self._answer = bool(ok)
        self._gate.set()


class TaskLogHandler(logging.Handler):
    """把 deploy_ai 的日志原样搬进事件流。"""

    def __init__(self, task: Task):
        super().__init__(logging.DEBUG)
        self.task = task

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        self.task.emit("log", level=record.levelname, msg=msg)


# ============================================================
# 部署任务
# ============================================================
class WebDeployer(core.Deployer):
    """只换交互方式：确认弹窗、阶段、进度都走事件流，其余逻辑完全复用。"""

    def __init__(self, cfg: dict, opts: argparse.Namespace, task: Task):
        super().__init__(cfg, opts)
        self.task = task
        self._stopped = False
        self.confirm_hook = lambda lines: task.ask(lines)
        self.phase_hook = self._on_phase
        self.progress_hook = self._on_progress

    def _guard_stop(self) -> None:
        """锁被回收或用户点停止后，在下一个回调点尽早退出，避免继续写远端。"""
        if self.task.stop_flag and not self._stopped:
            self._stopped = True
            raise core.DeployError("任务已被停止", 130)

    def _on_phase(self, name: str) -> None:
        self.task.emit("phase", phase=name)
        self._guard_stop()

    def _on_progress(self, label: str, done: int, total: int) -> None:
        self.task.emit("progress", label=label, done=done, total=total)
        self._guard_stop()

    def preview(self, remote_pkg: str, size: int, ai_local, so_local, drop) -> bool:
        """Web 端总是先给计划、等人工点确认，不打印到服务端控制台。"""
        lines = self.build_plan(remote_pkg, size, ai_local, so_local, drop)
        if self.opts.dry_run:
            self.task.emit("log", level="INFO", msg="dry-run 模式，未做任何修改")
            return False
        return bool(self.confirm_hook(lines))

    def report(self) -> None:
        """CLI 是 print，Web 改成事件，避免污染服务端输出。"""
        s = self.summary
        ai_name = self.match_cfg.get("ai_dir_name", "AI")
        so_name = self.match_cfg.get("so_name", "libai_service.so")
        out = [f"部署完成：{s.get('package') or '-'}"]
        for p in s.get("dropped") or []:
            out.append(f"落地 -> {p}")
        for t in self.targets:
            if s.get("ai_files"):
                out.append(f"[{t.label()}] AI {s['ai_files']} 个文件 / "
                           f"{core.human_size(s['ai_size'])} -> {t.ai_parent}/{ai_name}")
            if s.get("so_size"):
                out.append(f"[{t.label()}] so {core.human_size(s['so_size'])} -> {t.lib}/{so_name}")
        if s.get("bak"):
            out.append(f"备份 {len(s['bak'])} 个旧文件（*.bak.{self.tag}）")
        self.task.emit("log", level="INFO", msg="\n".join(out))
        self._emit_result()

    def _emit_result(self) -> None:
        """给第二页用的数据目录地址：<目标 ai_parent>/<包目录名>。

        包名去掉 .tar/.tar.gz 后缀就是目标机上的包目录名，与第二页脚本 2 的
        target_folder 完全对应，用户复制后直接粘贴到第二页即可。
        """
        s = self.summary
        base = posixpath.basename(str(s.get("package") or "").strip())
        low = base.lower()
        for ext in sorted(core.TAR_EXT, key=len, reverse=True):
            if low.endswith(ext):
                base = base[: -len(ext)]
                break
        targets_info = []
        done = set(s.get("done") or [])
        for t in self.targets:
            # 只提示本次真正部署到的机器；done 为空（只落地/预演）时退回全量
            if done and t.name not in done:
                continue
            data_dir = posixpath.join(t.ai_parent, base) if (t.ai_parent and base) else ""
            targets_info.append({
                "name": t.name,
                "label": t.label(),
                "note": t.note,
                "host": t.conn.get("host"),
                "ai_parent": t.ai_parent,
                "landing": t.landing,
                "data_dir": data_dir,
                "out_dir": (posixpath.join(data_dir, "数据结果统计", "analysis_output")
                            if data_dir else ""),
            })
        self.task.emit("result", package=str(s.get("package") or ""),
                       dropped=list(s.get("dropped") or []),
                       targets=targets_info)

    def _ask_choice(self, hits) -> Optional[int]:
        self.task.emit("choices", items=[
            {"idx": i, "rel": rel, "path": ap, "size": size}
            for i, (_pri, rel, ap, size) in enumerate(hits, 1)
        ])
        raise core.DeployError(
            "匹配到多个文件，请在左侧列表里选择具体文件（带完整文件名）后再执行",
            core.EXIT_NOMATCH,
        )


def _make_opts(cfg: dict, name: str, dry_run: bool, target: str = "") -> argparse.Namespace:
    return argparse.Namespace(
        name=name,
        config=DEFAULT_CONFIG,
        yes=False,          # 必须让 confirm_hook 生效，不能走默认放行
        dry_run=dry_run,
        keep_work=False,
        transport=cfg.get("transport", "sftp"),
        target=target,
        verbose=True,
    )


def run_deploy(task: Task, name: str, dry_run: bool, target: str = "",
               lease: Optional[deploy_lock.Lease] = None) -> None:
    handler: Optional[TaskLogHandler] = None
    old_level = core.log.level
    started = time.time()
    rc = 99
    try:
        cfg = core.load_config(DEFAULT_CONFIG)
        opts = _make_opts(cfg, name, dry_run, target)
        core.log.setLevel(logging.DEBUG)
        handler = TaskLogHandler(task)
        core.log.addHandler(handler)

        d = WebDeployer(cfg, opts, task)
        d.ask_hook = d._ask_choice
        d.log_file = "-"
        rc = d.run()
    except core.DeployError as e:
        task.emit("log", level="ERROR", msg=str(e))
        rc = e.code
    except Exception as e:  # 兜底，避免线程静默死掉
        task.emit("log", level="ERROR", msg=f"未捕获异常: {e}")
        rc = 99
    finally:
        if handler is not None:
            core.log.removeHandler(handler)
        core.log.setLevel(old_level)
        # 先释放锁再发结束事件：前端收到 end 时服务端一定已经可再次执行
        if lease is not None:
            try:
                lease.release()
            except Exception:
                pass
            task.lease = None
        if rc == 0 and not dry_run:
            ETA.record(time.time() - started)
        # 先摘掉「正在执行」标记再发 end：前端收到 end 后不会再被接回这个任务
        if str(DEPLOY_ACTIVE.get("task_id") or "") == task.id:
            DEPLOY_ACTIVE["task_id"] = ""
        task.finish(rc)


_ZOMBIE_REASON = {
    "lease_expired": "心跳中断",
    "stalled": "长时间没有任何进展",
    "hard_timeout": "超过最长执行时间",
    "thread_gone": "执行线程已退出但未释放锁",
    "force": "被手动强制结束",
}


def _on_zombie(rec: Dict[str, Any], reason: str) -> None:
    """锁被回收：停掉旧任务，避免它继续往目标机写东西。"""
    task = TASKS.get(rec.get("task_id") or "")
    if task is None:
        return
    if not task.done:
        task.emit("log", level="WARNING",
                  msg=f"部署锁已自动回收：{_ZOMBIE_REASON.get(reason, reason)}")
    task.stop_flag = True
    if task.chan is not None:
        try:
            task.chan.close()
        except Exception:
            pass
    if not task.done:
        task.finish(98)


DEPLOY_LOCK.on_zombie = _on_zombie


# ============================================================
# 配置缓存：终端每次点击都读一遍 YAML 太浪费，按文件 mtime 失效
# ============================================================
_CFG_LOCK = threading.Lock()
_CFG_CACHE: Dict[str, Any] = {"key": None, "cfg": None, "targets": None}


def _load_cfg() -> dict:
    try:
        st = os.stat(DEFAULT_CONFIG)
        key = (DEFAULT_CONFIG, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (DEFAULT_CONFIG, 0, 0)
    with _CFG_LOCK:
        if _CFG_CACHE["key"] == key and _CFG_CACHE["cfg"] is not None:
            return _CFG_CACHE["cfg"]
    cfg = core.load_config(DEFAULT_CONFIG)
    with _CFG_LOCK:
        _CFG_CACHE.update(key=key, cfg=cfg, targets=None)
    return cfg


def _targets() -> List[core.Target]:
    """按配置文件缓存解析结果（改 config.yaml 后自动失效）。"""
    cfg = _load_cfg()
    with _CFG_LOCK:
        key = _CFG_CACHE["key"]
        if _CFG_CACHE["targets"] is not None:
            return _CFG_CACHE["targets"]
    _src, _src_dir, targets = core.resolve_endpoints(cfg)
    with _CFG_LOCK:
        _CFG_CACHE.update(key=key, targets=targets)
    return targets


def _target(name: str = "") -> core.Target:
    targets = _targets()
    if not name:
        return targets[0]
    for t in targets:
        if t.name == name:
            return t
    raise core.DeployError(f"未知目标服务器 {name}", core.EXIT_CONFIG)


# ============================================================
# 终端：每台目标服务器一条常驻 SSH 连接 + 自己的 cwd
#
# 每条命令都是 `cd <cwd>; <命令>; printf <标记> $PWD $?`，
# 标记里带回执行后的目录和退出码 —— 于是 `cd` 能跨命令生效，
# 又不用维护交互式 shell（更稳、可随时中断）。
# ============================================================
MARK = "\x1eWEBTERM\x1f"     # 行首记录分隔符，正常输出里不会出现


class Terminal:
    def __init__(self, tgt: core.Target):
        self.name = tgt.name
        self.conn = dict(tgt.conn)
        self.base = tgt.ai_parent
        self.cwd = tgt.ai_parent
        self.lock = threading.Lock()          # 同一台服务器串行执行
        self._tr_lock = threading.Lock()
        self.tr: Optional[core.SFTPTransport] = None

    def transport(self) -> core.SFTPTransport:
        with self._tr_lock:
            if self.tr is None:
                tr = core.SFTPTransport(dict(self.conn), sudo=False, timeout=15)
                tr.connect()
                tr.keepalive(30)
                self.tr = tr
            return self.tr

    def reset(self) -> None:
        with self._tr_lock:
            tr, self.tr = self.tr, None
        if tr is not None:
            try:
                tr.close()
            except Exception:
                pass

    def limited(self, path: str) -> str:
        """目录必须在 ai_parent 之下，越界直接报错（不偷偷改）。"""
        p = posixpath.normpath(path or self.base)
        if not p.startswith("/"):
            p = posixpath.normpath(posixpath.join(self.base, p))
        if not (p == self.base or p.startswith(self.base + "/")):
            raise core.DeployError(f"目录必须位于 {self.base} 之下", core.EXIT_CONFIG)
        return p


TERMS: Dict[str, Terminal] = {}
TERMS_LOCK = threading.Lock()


def get_terminal(name: str = "") -> Terminal:
    tgt = _target(name)
    if not tgt.ai_parent:
        raise core.DeployError("config.yaml 未配置该目标的 ai_parent 目录", core.EXIT_CONFIG)
    with TERMS_LOCK:
        term = TERMS.get(tgt.name)
        if (term is None or term.base != tgt.ai_parent
                or term.conn != dict(tgt.conn)):
            if term is not None:
                term.reset()
            term = Terminal(tgt)
            TERMS[tgt.name] = term
        return term


def _script(command: str, cwd: str) -> str:
    """把一条命令包成「切目录 -> 执行 -> 打印 pwd/rc 标记」。"""
    return (
        f"cd {shlex.quote(cwd)} 2>/dev/null || exit 97\n"
        f"{command}\n"
        "__wt_rc=$?\n"
        "printf '\\036WEBTERM\\037%s\\037%s\\n' \"$PWD\" \"$__wt_rc\"\n"
    )


# 测试程序日志里的输出图像路径，例如：输出图像路径: ./xxxout3.13.62.15
_OUT_DIR_RE = re.compile(
    r"输出图像路径(?:\s*(?:[:：=]|为|是))*\s*([^\r\n]+)")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _extract_output_dir(text: str) -> str:
    """从命令输出日志中提取「输出图像路径」后面的路径（取最后一条）。"""
    clean = _ANSI_RE.sub("", str(text or ""))
    found = ""
    for m in _OUT_DIR_RE.finditer(clean):
        rest = m.group(1).strip()
        if not rest:
            continue
        if rest[0] in ("'", '"'):
            q = rest[0]
            end = rest.find(q, 1)
            raw = rest[1:end] if end > 1 else rest[1:]
        else:
            mm = re.match(r"[^\s，,;；。]+", rest)
            raw = mm.group(0) if mm else ""
        raw = raw.strip().strip("'\"")
        if raw:
            found = raw
    return found


def _abs_output_dir(raw: str, cwd: str) -> str:
    """把日志里的相对/绝对输出路径解析成目标机上的绝对路径。"""
    p = str(raw or "").strip().strip("'\"")
    if not p:
        return ""
    if not p.startswith("/"):
        p = posixpath.join(cwd or "/", p)
    p = posixpath.normpath(p)
    return p if p.startswith("/") else ""


def _terminal_data_dir_event(term: "Terminal", out_dir: str) -> dict:
    """终端命令完成后的数据目录事件，结构与部署结果的 targets 一致。"""
    tgt = _target(term.name)
    return {
        "package": posixpath.basename(out_dir) or out_dir,
        "dropped": [],
        "targets": [{
            "name": tgt.name,
            "label": tgt.label(),
            "note": tgt.note,
            "host": tgt.conn.get("host"),
            "ai_parent": tgt.ai_parent,
            "landing": tgt.landing,
            "data_dir": out_dir,
            "out_dir": posixpath.join(out_dir, "数据结果统计", "analysis_output"),
        }],
    }


def run_command(task: Task, command: str, cwd: str, target: str = "") -> None:
    rc = -1
    term: Optional[Terminal] = None
    try:
        term = get_terminal(target)
        if not term.lock.acquire(timeout=30):
            task.emit("log", level="ERROR", msg="该服务器上一条命令还在执行，请稍候")
            return
        try:
            try:
                want = term.limited(cwd or term.cwd)
            except core.DeployError as e:
                task.emit("log", level="ERROR", msg=str(e))
                return
            script = _script(command, want)
            inc = codecs.getincrementaldecoder("utf-8")("replace")
            buf = ""
            seen: Dict[str, Any] = {"cwd": "", "rc": None}
            out_parts: List[str] = []
            out_chars = 0

            def emit_out(text: str) -> None:
                """发出去的同时留存一份日志，命令完成后提取输出图像路径。"""
                nonlocal out_chars
                if not text:
                    return
                task.emit("out", text=text)
                out_parts.append(text)
                out_chars += len(text)
                if out_chars > 2_000_000:       # 只保留尾部，够找最后一条路径
                    joined = "".join(out_parts)[-1_000_000:]
                    out_parts.clear()
                    out_parts.append(joined)
                    out_chars = len(joined)

            def feed(text: str, eof: bool = False) -> None:
                nonlocal buf
                buf += text
                m = buf.find(MARK)
                if m >= 0:
                    nl = buf.find("\n", m)
                    if nl >= 0:
                        meta = buf[m + len(MARK):nl]
                        rest = buf[nl + 1:]
                        buf = buf[:m] + rest
                        pwd, _, rc_s = meta.partition("\x1f")
                        if pwd:
                            seen["cwd"] = pwd
                        rc_s = rc_s.strip()
                        if rc_s.lstrip("-").isdigit():
                            seen["rc"] = int(rc_s)
                if eof:
                    if buf:
                        emit_out(buf)
                        buf = ""
                elif len(buf) > 128:
                    # 留一小截，避免把标记的前半段先发给浏览器
                    cut = len(buf) - 128
                    emit_out(buf[:cut])
                    buf = buf[cut:]

            chan = None
            for attempt in (1, 2):
                try:
                    chan = term.transport().open_exec(script)
                    break
                except Exception as e:
                    term.reset()
                    if attempt == 2:
                        raise
                    task.emit("log", level="WARNING", msg=f"连接重建中: {e}")
            task.chan = chan
            chan.settimeout(0.1)

            stopped = False
            while True:
                if task.stop_flag:
                    try:
                        chan.close()
                    except Exception:
                        pass
                    task.emit("log", level="WARNING", msg="已中断")
                    stopped = True
                    break
                try:
                    data = chan.recv(32768)
                except socket.timeout:
                    continue
                except EOFError:
                    break
                except Exception:
                    if task.stop_flag:      # 停止时通道被关，正常收尾
                        break
                    raise
                if not data:
                    break
                feed(inc.decode(data))
            feed(inc.decode(b"", True))
            feed("", eof=True)

            if task.stop_flag and not stopped:
                task.emit("log", level="WARNING", msg="已中断")
            if not task.stop_flag:
                try:
                    # 命令可能 fork 子进程占着管道，别无限等退出码
                    if chan.status_event.wait(2.0):
                        rc = chan.recv_exit_status()
                except Exception:
                    rc = -1
            if seen["rc"] is not None:
                rc = int(seen["rc"])
            if rc == 97:
                task.emit("log", level="ERROR", msg=f"目录不存在：{want}")
            try:
                chan.close()
            except Exception:
                pass

            # 服务器命令正常完成后，把日志里的输出图像路径作为数据目录发给前端
            if not task.stop_flag and rc == 0:
                raw_out = _extract_output_dir("".join(out_parts))
                if raw_out:
                    base_cwd = str(seen["cwd"] or want)
                    abs_out = _abs_output_dir(raw_out, base_cwd)
                    if abs_out:
                        try:
                            task.emit("data_dir",
                                      **_terminal_data_dir_event(term, abs_out))
                        except Exception as e:
                            task.emit("log", level="WARNING",
                                      msg=f"解析数据目录失败: {e}")

            new_cwd = str(seen["cwd"] or "")
            if new_cwd:
                try:
                    checked = term.limited(new_cwd)
                except core.DeployError:
                    task.emit("log", level="WARNING",
                              msg=f"已回到 {term.base}（终端只能在该目录下活动）")
                    checked = term.base
                term.cwd = checked
        finally:
            task.chan = None
            term.lock.release()
    except Exception as e:
        task.emit("log", level="ERROR", msg=f"执行失败: {e}")
        if term is not None:
            term.reset()
        rc = -1
    finally:
        task.emit("exit", rc=rc, cwd=(term.cwd if term is not None else ""),
                  target=(term.name if term is not None else target))
        # 测试指令占的独占锁：命令结束（含被停止）必须立刻释放
        if task.lease is not None:
            try:
                task.lease.release()
            except Exception:
                pass
            task.lease = None
        task.finish(rc)


def _source_brief(src_conn: dict, src_dir: str) -> dict:
    """给前端展示用的源信息；S3 没有 host/port，换成 endpoint + 桶名。"""
    proto = str(src_conn.get("protocol") or "sftp").lower()
    if proto == "s3":
        ep = str(src_conn.get("endpoint") or "")
        host = ep.split("://", 1)[-1].rstrip("/")
        return {"protocol": "s3", "host": host, "port": "",
                "user": src_conn.get("access_key") or "",
                "bucket": src_conn.get("bucket") or "", "root": src_dir}
    return {"host": src_conn.get("host"), "port": src_conn.get("port", 21),
            "user": src_conn.get("user"), "protocol": proto, "root": src_dir}


# ============================================================
# 服务器A 包列表（带短缓存，避免每次刷新都跑一遍列表）
# ============================================================
_PKG_CACHE: Dict[str, Any] = {"at": 0.0, "items": [], "stale": False}
_PKG_TTL = 60.0            # 列表缓存时长：后台每 60s 预热一次，命中时直接回内存
_PKG_LOCK = threading.Lock()          # 保护 _PKG_CACHE / _PKG_WARMER 状态
_PKG_FETCH_LOCK = threading.Lock()    # 同一时刻只允许一次源端列目录
_PKG_WARMER: Dict[str, Any] = {"started": False, "refreshing": False}


def _fetch_packages() -> List[dict]:
    """真去源端列一次，返回带 mtime 的包列表（不走缓存）。"""
    cfg = _load_cfg()
    src_conn, C, _tgs = core.resolve_endpoints(cfg)
    match_cfg = cfg.get("match") or {}
    depth = int(match_cfg.get("search_depth", 1))

    mode = str(cfg.get("transport") or "sftp").lower()
    proto = str(src_conn.get("protocol") or "sftp").lower()
    tr: core.Transport
    if mode == "local":
        tr = core.LocalTransport()
    elif proto == "s3" or mode == "s3":
        tr = core.S3Transport(src_conn, timeout=15)
    elif proto == "ftp" or mode == "ftp":
        tr = core.FTPTransport(src_conn, timeout=15)
    else:
        tr = core.SFTPTransport(src_conn, sudo=False, timeout=15)

    tr.connect()
    try:
        # 带时间的列举：S3/SFTP/local 都是一次往返就能拿到 mtime，别额外 HEAD/stat
        files = tr.walk_files_meta(C, depth)
    finally:
        tr.close()

    items = []
    for rel, ap, size, mt in files:
        items.append({
            "name": posixpath.basename(rel),
            "rel": rel,
            "path": ap,
            "size": size,
            "mtime": float(mt or 0.0),      # 源端最后修改时间（epoch 秒）；FTP 无 MLSD 时为 0
            "is_tar": core.is_tar_name(rel),
        })
    return items


def _pkg_snapshot():
    with _PKG_LOCK:
        return (list(_PKG_CACHE["items"]), float(_PKG_CACHE["at"] or 0.0),
                bool(_PKG_CACHE["stale"]))


def _pkg_fetch_store() -> List[dict]:
    """真正拉一次并写缓存；失败时保留旧缓存。"""
    now = time.time()
    try:
        items = _fetch_packages()
    except core.DeployError:
        with _PKG_LOCK:
            if _PKG_CACHE["items"]:    # 源端抖动：先给旧数据，别把列表清空
                _PKG_CACHE["stale"] = True
                return list(_PKG_CACHE["items"])
        raise
    with _PKG_LOCK:
        _PKG_CACHE.update(at=now, items=items, stale=False)
    return items


def _pkg_refresh_bg() -> None:
    """后台刷新一次包列表；已在刷新则直接返回，避免并发拖慢源端。"""
    with _PKG_LOCK:
        if _PKG_WARMER.get("refreshing"):
            return
        _PKG_WARMER["refreshing"] = True

    def work() -> None:
        try:
            _pkg_fetch_store()
        except Exception as e:
            log.debug("包列表后台刷新失败（忽略）: %s", e)
        finally:
            with _PKG_LOCK:
                _PKG_WARMER["refreshing"] = False

    threading.Thread(target=work, name="pkg-refresh", daemon=True).start()


def list_packages(force: bool = False) -> List[dict]:
    """取包列表：缓存新鲜直接返回；缓存过期但可用时先回旧数据并后台刷新。

    只有首次（无缓存）或用户主动刷新（force=True）才同步等待源端，且同一时刻
    只允许一次列目录，避免远程抖动时搜索请求一直卡在“加载中”。
    """
    now = time.time()
    items, at, _stale = _pkg_snapshot()
    if items and not force:
        if now - at < _PKG_TTL:
            return items
        _pkg_refresh_bg()
        return items
    with _PKG_FETCH_LOCK:
        # 等锁期间别的线程可能已经刷新完成
        items, at, _stale = _pkg_snapshot()
        if items and (not force or at > now):
            return items
        return _pkg_fetch_store()


def _pkg_warm_once() -> None:
    try:
        list_packages(force=True)
    except Exception as e:      # 预热失败不影响请求路径
        log.debug("包列表预热失败（忽略）: %s", e)


def _pkg_warm_loop() -> None:
    while True:
        time.sleep(_PKG_TTL)
        try:
            if time.time() - float(_PKG_CACHE["at"] or 0) >= _PKG_TTL:
                _pkg_warm_once()
        except Exception:
            pass


def start_pkg_warmer() -> None:
    """启动时拉一次 + 之后每 TTL 刷新一次，让首屏永远命中内存。"""
    if _PKG_WARMER["started"]:
        return
    _PKG_WARMER["started"] = True
    threading.Thread(target=_pkg_warm_once, name="pkg-warm-first", daemon=True).start()
    threading.Thread(target=_pkg_warm_loop, name="pkg-warm", daemon=True).start()


# ============================================================
# 第二页：报告生成台
#
# 浏览器只填 check_error 与地址；真正干活的是 pipeline_runner.py 子进程：
#   本地可见数据目录 -> 本机 Popen
#   本机看不到      -> SFTP 上传脚本到目标机(60T/B 或 40T/C)，SSH 执行并流式回读
# 两个业务脚本保持原样，参数全部由 runner 注入。
# ============================================================
RUNNER = os.path.join(HERE, "pipeline_runner.py")

PIPELINE_DEFAULTS: Dict[str, Any] = {
    "python": "",
    "scripts_dir": "/home/nvidia/Documents/testing_bottle_pipline",
    "script_stat": "2_all算法单独品类统计_ffw迭代5.py",
    "script_report": "3_分析数据迭代16_HTML生成.py",
    "address": "00_output_pred_label_distribute_revised",
    "mode": 1,
    "auto_mode": 0,
    "pinglei_name": "",
    "package_name": "",
    "category_xlsx": "",
    "sample_image_limit": 100,
    "auto_chain": True,
    "remote_work_dir": "/tmp/ai_console_pipeline",
    "remote_python": "python3",
    "root_dir": "",
    "machine_map": {},
    "machines": {},
}

PIPELINE_GUARD = threading.Lock()
PIPELINE_STATE: Dict[str, Any] = {"task_id": "", "started": 0.0, "machine": ""}

_PIPELINE_DEP_MODULES = {"pandas": "pandas", "openpyxl": "openpyxl", "PIL": "pillow"}
_PIPELINE_ID_SPLIT = re.compile(r"[,;\s]+")


def _pipeline_cfg() -> Dict[str, Any]:
    """config.yaml 的 pipeline 段 + 内置默认，按文件 mtime 自动生效。"""
    pcfg: Dict[str, Any] = {k: v for k, v in PIPELINE_DEFAULTS.items()}
    raw: Dict[str, Any] = {}
    try:
        raw = _load_cfg().get("pipeline") or {}
    except Exception:
        raw = {}
    if isinstance(raw, dict):
        for key, val in raw.items():
            if key in ("machines", "machine_map") and isinstance(val, dict):
                merged = dict(pcfg.get(key) or {})
                merged.update({str(k): v for k, v in val.items()})
                pcfg[key] = merged
            else:
                pcfg[key] = val
    pcfg["python"] = str(pcfg.get("python") or "").strip() or sys.executable
    pcfg["remote_python"] = str(pcfg.get("remote_python") or "python3").strip() or "python3"
    try:
        pcfg["mode"] = int(pcfg.get("mode") or 1)
        pcfg["auto_mode"] = int(pcfg.get("auto_mode") or 0)
        pcfg["sample_image_limit"] = int(pcfg.get("sample_image_limit") or 100)
    except (TypeError, ValueError):
        pcfg["mode"], pcfg["auto_mode"], pcfg["sample_image_limit"] = 1, 0, 100
    return pcfg


def _pipeline_machines(pcfg: Optional[dict] = None) -> List[dict]:
    """60T / 40T 机器清单：代号取自 pipeline.machine_map，连接信息取自 targets。"""
    pcfg = pcfg or _pipeline_cfg()
    try:
        targets = _targets()
    except core.DeployError:
        targets = []
    by_name = {t.name: t for t in targets}
    overrides = pcfg.get("machines") or {}
    mapping = pcfg.get("machine_map") or {}

    # machine_map 没配（或配的目标不存在）时，用 targets 顺序兜底，tag 取 note 里的 60T/40T
    pairs: List[Any] = [(str(tag), str(name)) for tag, name in mapping.items()
                        if str(name) in by_name]
    if not pairs:
        for t in targets:
            note = str(t.note or "")
            tag = "60T" if "60T" in note else ("40T" if "40T" in note else t.name)
            pairs.append((tag, t.name))

    out: List[dict] = []
    for tag, tname in pairs:
        t = by_name.get(tname)
        if t is None:
            continue
        ov = overrides.get(tag) or {}
        pkg = str(ov.get("package_name") or pcfg.get("package_name") or "").strip()
        ai_parent = str(t.ai_parent or "")
        # 根路径默认 = 该目标服务器的输入目录（config.yaml 的 paths.ai_parent），可按机器覆盖
        root_dir = str(ov.get("root_dir") or pcfg.get("root_dir") or ai_parent).strip() or ai_parent
        data_dir = posixpath.join(ai_parent, pkg) if (ai_parent and pkg) else ""
        out.append({
            "tag": tag,
            "target": t.name,
            "label": f"{tag} · {t.name}",
            "note": t.note or "",
            "host": t.conn.get("host"),
            "port": t.conn.get("port", 22),
            "user": t.conn.get("user"),
            "ai_parent": ai_parent,
            "root_dir": root_dir,
            "landing": t.landing or "",
            "package_name": pkg,
            "python": str(ov.get("python") or pcfg.get("remote_python") or "python3"),
            "category_xlsx": str(ov.get("category_xlsx") or pcfg.get("category_xlsx") or ""),
            "pinglei_name": str(ov.get("pinglei_name") or pcfg.get("pinglei_name") or ""),
            "data_dir": data_dir,
            "out_dir": (posixpath.join(data_dir, "数据结果统计", "analysis_output")
                        if data_dir else ""),
        })
    return out


_DEP_CACHE: Dict[Any, Any] = {}


def _pipeline_deps(pcfg: Optional[dict] = None) -> Dict[str, bool]:
    """流水线解释器（pipeline.python）里报告依赖是否齐全。

    注意：不能只查控制台进程自己的解释器 —— 控制台可能跑在系统 python 上，
    而实际执行用的是配置里指向的 miniforge/conda 环境。
    """
    pcfg = pcfg or _pipeline_cfg()
    py = str(pcfg.get("python") or sys.executable)
    now = time.time()
    cached = _DEP_CACHE.get(py)
    if cached and now - float(cached[0]) < _ENV_CACHE_TTL:
        return dict(cached[1])
    info = _probe_env(py)
    deps = {mod: bool((info.get("deps") or {}).get(mod)) for mod in _PIPELINE_DEP_MODULES}
    _DEP_CACHE[py] = (now, deps)
    return deps


def _pipeline_busy() -> Optional[dict]:
    with PIPELINE_GUARD:
        tid = str(PIPELINE_STATE.get("task_id") or "")
        if not tid:
            return None
        task = TASKS.get(tid)
        if task is not None and not task.done:
            return {"task_id": tid, "machine": PIPELINE_STATE.get("machine") or "",
                    "running_sec": int(time.time() - float(PIPELINE_STATE.get("started") or 0))}
        PIPELINE_STATE.update(task_id="", started=0.0, machine="")
        return None


def _pipeline_claim(task_id: str, machine: str) -> None:
    with PIPELINE_GUARD:
        PIPELINE_STATE.update(task_id=task_id, machine=machine, started=time.time())


def _pipeline_release(task_id: str) -> None:
    with PIPELINE_GUARD:
        if PIPELINE_STATE.get("task_id") == task_id:
            PIPELINE_STATE.update(task_id="", started=0.0, machine="")


def _pipeline_args(req: dict, stat_script: str, report_script: str) -> List[str]:
    """拼 runner 参数（本地/远端共用，脚本路径由调用方给）。"""
    return [
        "--stage", req["stage"],
        "--stat-script", stat_script,
        "--report-script", report_script,
        "--data-dir", req["data_dir"],
        "--stat-root", req["stat_root"],
        "--out-dir", req["out_dir"],
        "--address", req["address"],
        "--check-error", req["check_error"],
        "--mode", str(req["mode"]),
        "--auto-mode", str(req["auto_mode"]),
        "--pinglei-name", req["pinglei_name"],
        "--category-xlsx", req["category_xlsx"],
        "--sample-limit", str(req["sample_image_limit"]),
        "--machine-label", req["machine_label"],
    ]


def _pipeline_emit_artifact(task: Task, item: dict, meta: dict) -> None:
    """记录产物并给出打开/下载地址（远端文件的读取也走同一接口）。"""
    path = str(item.get("path") or "")
    if not path:
        return
    store = getattr(task, "pipeline", None)
    if not isinstance(store, dict):
        return
    query = {
        "tid": task.id,
        "path": path,
        "machine": meta.get("machine") or "",
        "remote": "1" if meta.get("remote") else "0",
    }
    open_url = "/api/pipeline/report?" + urlencode(query)
    art = {
        "name": str(item.get("name") or posixpath.basename(path)),
        "path": path,
        "kind": str(item.get("kind") or "file"),
        "machine": meta.get("machine") or "",
        "machine_tag": meta.get("tag") or "",
        "target": meta.get("target") or "",
        "remote": bool(meta.get("remote")),
        "open_url": open_url,
        "download_url": open_url + "&download=1",
    }
    store.setdefault("artifacts", []).append(art)
    task.emit("artifact", **art)


def _pipeline_consume(task: Task, line: str, meta: dict) -> None:
    """解析 runner 的一行输出：阶段标记 / 产物 / 摘要 / 普通日志。"""
    text = _ANSI.sub("", line).rstrip("\r")
    if not text.strip():
        return
    if text.startswith("__PHASE__:"):
        task.emit("phase", phase=text.split(":", 1)[1].strip(), src=meta.get("src", ""))
        return
    if text.startswith("__ARTIFACT__:"):
        try:
            item = json.loads(text.split(":", 1)[1])
        except (ValueError, IndexError):
            return
        if isinstance(item, dict):
            _pipeline_emit_artifact(task, item, meta)
        return
    if text.startswith("__SUMMARY__:"):
        try:
            counts = json.loads(text.split(":", 1)[1])
        except (ValueError, IndexError):
            return
        if isinstance(counts, dict):
            task.emit("summary", counts=counts, machine=meta.get("machine") or "")
        return

    # 只按明确的错误标记判级，避免 check_error 这类字段名被误判成 ERROR
    low = text.lower()
    stripped = text.lstrip()
    if ("[错误]" in text or stripped.startswith("错误") or "traceback" in low
            or low.startswith("error") or " error:" in low):
        level = "ERROR"
    elif "[警告]" in text or stripped.startswith("警告") or " warning" in low:
        level = "WARNING"
    else:
        level = "INFO"
    task.emit("log", level=level, msg=text, src=meta.get("src", ""))


def _pipeline_kill_local(task: Task) -> None:
    """结束本地 runner 进程组（runner 里还可能拉起别的进程）。"""
    pid = int(getattr(task, "pipeline_pid", 0) or 0)
    if not pid:
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass


def _pipeline_pump(task: Task, stream, meta: dict) -> None:
    """逐行转发子进程输出；同时响应停止请求。"""
    fd = stream.fileno()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    buf = ""
    try:
        while True:
            if task.stop_flag:
                _pipeline_kill_local(task)
                break
            try:
                ready, _, _ = select.select([fd], [], [], 0.5)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += decoder.decode(chunk)
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                _pipeline_consume(task, line, meta)
    finally:
        buf += decoder.decode(b"", True)
        if buf.strip():
            _pipeline_consume(task, buf, meta)


def _pipeline_run_local(task: Task, req: dict, pcfg: dict) -> int:
    scripts = Path(str(pcfg["scripts_dir"]))
    python = str(req.get("python") or pcfg.get("python") or sys.executable)
    cmd = [python, "-u", RUNNER] + _pipeline_args(
        req,
        str(scripts / str(pcfg["script_stat"])),
        str(scripts / str(pcfg["script_report"])),
    )
    meta = {"src": "本地", "machine": req["machine_label"], "tag": req["machine"],
            "target": req["target"], "remote": False}
    task.emit("log", level="INFO", src="本地", msg=f"[本地] 解释器: {python}")
    task.emit("log", level="INFO", src="本地",
              msg="[本地] " + " ".join(shlex.quote(c) for c in cmd))
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    # 编辑器/IDE 塞进来的 PYTHONPATH 与 ~/.local 的包会污染目标环境，这里一律隔离
    env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    cwd = str(scripts) if scripts.is_dir() else HERE
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, shell=False,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    task.pipeline_pid = proc.pid
    try:
        assert proc.stdout is not None
        _pipeline_pump(task, proc.stdout, meta)
        try:
            return proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            _pipeline_kill_local(task)
            return -1
    finally:
        task.pipeline_pid = 0
        try:
            if proc.poll() is None:
                _pipeline_kill_local(task)
        except Exception:
            pass


def _pipeline_remote_python(pcfg: dict) -> str:
    return str(pcfg.get("remote_python") or "python3")


# ---------- 解释器：校验 / 选择 / 探测 ----------
_PY_NAME_RE = re.compile(r"^python(\d+(\.\d+)*)?$")
_PY_BAD_CHARS = set(" \t\r\n;&|$`<>(){}[]*?!#\\'\"")


def _pipeline_python_ok(value: str) -> bool:
    """解释器只允许绝对路径或 python / python3 / python3.x，拒绝 shell 元字符。"""
    val = str(value or "").strip()
    if not val:
        return True
    if val.startswith("/"):
        return not (set(val) & _PY_BAD_CHARS) and ".." not in val
    return bool(_PY_NAME_RE.match(val))


def _pipeline_pick_python(body_py: str, machine: Optional[dict], pcfg: dict,
                          remote: bool) -> str:
    """优先级：页面传入 > 该机器配置 > 兜底解释器。"""
    fallback = pcfg.get("remote_python") if remote else pcfg.get("python")
    for cand in (body_py, (machine or {}).get("python"), fallback):
        val = str(cand or "").strip()
        if val:
            return val
    return "python3" if remote else sys.executable


_ENV_CACHE: Dict[Any, Any] = {}
_ENV_CACHE_TTL = 60.0
_ENV_PROBE_PY = (
    "import json,sys\n"
    "r={'python':sys.executable,'version':sys.version.split()[0],"
    "'deps':{},'missing':[]}\n"
    "for m in ('pandas','openpyxl','PIL'):\n"
    "    try:\n"
    "        mod=__import__(m)\n"
    "        r['deps'][m]=getattr(mod,'__version__','?')\n"
    "    except Exception:\n"
    "        r['missing'].append(m)\n"
    "print('__ENV__'+json.dumps(r))\n"
)


def _probe_env(python: str, timeout: float = 8.0) -> dict:
    """跑一次 `python -c` 看版本与三个依赖；解释器本身不存在时 exists=False。"""
    py = str(python or "").strip()
    if not py:
        return {"python": "", "exists": False, "ok": False, "error": "未指定解释器"}
    if "/" in py and not os.path.isfile(py):
        return {"python": py, "exists": False, "ok": False, "error": "解释器不存在"}
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run([py, "-c", _ENV_PROBE_PY], capture_output=True,
                              timeout=timeout, env=env)
        out = (proc.stdout or b"").decode("utf-8", "replace")
        line = next((ln for ln in out.splitlines() if ln.startswith("__ENV__")), "")
        if not line:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip() or "无法运行"
            return {"python": py, "exists": True, "ok": False, "error": err[:140]}
        info = json.loads(line[len("__ENV__"):])
        info["exists"] = True
        info["ok"] = not info.get("missing")
        info["error"] = "" if info["ok"] else "缺依赖: " + "、".join(info["missing"])
        return info
    except subprocess.TimeoutExpired:
        return {"python": py, "exists": True, "ok": False, "error": "探测超时"}
    except Exception as e:
        return {"python": py, "exists": True, "ok": False, "error": str(e)[:140]}


def _local_env_candidates(extra: str = "") -> List[str]:
    """本机候选：指定项、~/.venv、各 conda 发行版 envs、项目里的 .venv、系统 python。"""
    cands: List[str] = []

    def add(p: str) -> None:
        p = str(p or "").strip()
        if p and p not in cands:
            cands.append(p)

    add(extra)
    home = os.path.expanduser("~")
    add(os.path.join(home, ".venv", "bin", "python"))
    for root in ("miniforge3", "miniconda3", "anaconda3", "mambaforge"):
        envs = os.path.join(home, root, "envs")
        if not os.path.isdir(envs):
            continue
        try:
            names = sorted(n for n in os.listdir(envs) if not n.startswith("."))[:20]
        except OSError:
            continue
        for name in names:
            add(os.path.join(envs, name, "bin", "python"))

    # 项目内的 .venv（限深、跳过隐藏目录，避免全盘扫描）
    def add_venvs_under(root: str, max_depth: int = 6, limit: int = 8) -> None:
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            return
        base_depth = root.rstrip("/").count("/")
        found = 0
        for dirpath, dirnames, _files in os.walk(root):
            depth = dirpath.rstrip("/").count("/") - base_depth
            if depth > max_depth:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".") or d == ".venv"]
            if os.path.basename(dirpath) == ".venv":
                add(os.path.join(dirpath, "bin", "python"))
                dirnames[:] = []
                found += 1
                if found >= limit:
                    return

    add_venvs_under(os.path.join(home, "Documents"))
    add_venvs_under(home, max_depth=4, limit=4)
    add(shutil.which("python3") or "")
    add(shutil.which("python") or "")
    return cands


_REMOTE_ENV_SH = r'''
export PATH="$HOME/.local/bin:$PATH"
{
  echo "@@EXTRA@@"
  echo "$HOME/.venv/bin/python"
  ls -1d "$HOME"/miniforge3/envs/*/bin/python "$HOME"/miniconda3/envs/*/bin/python \
         "$HOME"/anaconda3/envs/*/bin/python "$HOME"/mambaforge/envs/*/bin/python 2>/dev/null
  find "$HOME" -maxdepth 7 -type d -name .venv 2>/dev/null | head -8 | sed 's|$|/bin/python|'
  command -v python3 2>/dev/null
  command -v python 2>/dev/null
} | sed '/^$/d' | awk '!seen[$0]++' | while IFS= read -r p; do
  if [ ! -x "$p" ]; then
    printf '%s\n' "__CAND__${p}|0"
    continue
  fi
  PROBE="$(printf '%s' "@@PROBE_B64@@" | base64 -d 2>/dev/null)"
  out=$(timeout 8 "$p" -c "$PROBE" 2>/dev/null | grep '^__ENV__' | head -1)
  printf '%s\n' "__CAND__${p}|1|${out}"
done
'''


def _remote_env_candidates(machine: dict, extra: str = "") -> List[dict]:
    """在目标机上一次性扫描候选解释器并逐个探测（只读）。"""
    tgt = _target(machine["target"])
    tr = core.SFTPTransport(dict(tgt.conn), sudo=False, timeout=15)
    tr.connect()
    tr.keepalive(30)
    try:
        # 探测代码用 base64 传输，避免 shell 引号/换行转义问题
        probe_b64 = base64.b64encode(_ENV_PROBE_PY.encode("utf-8")).decode("ascii")
        script = (_REMOTE_ENV_SH
                  .replace("@@EXTRA@@", str(extra or "").replace("\n", " "))
                  .replace("@@PROBE_B64@@", probe_b64))
        chan = tr.open_exec(script)
        chan.settimeout(40)
        buf = b""
        while True:
            try:
                data = chan.recv(65536)
            except Exception:
                break
            if not data:
                break
            buf += data
        text = buf.decode("utf-8", "replace")
    finally:
        try:
            tr.close()
        except Exception:
            pass

    out: List[dict] = []
    for line in text.splitlines():
        if not line.startswith("__CAND__"):
            continue
        body = line[len("__CAND__"):]
        py, _, rest = body.partition("|")
        exists = rest.startswith("1")
        if not exists:
            out.append({"python": py, "exists": False, "ok": False, "error": "解释器不存在"})
            continue
        payload = ""
        if "|" in rest:
            payload = rest.split("|", 1)[1].strip()
        if payload.startswith("__ENV__"):
            try:
                info = json.loads(payload[len("__ENV__"):])
                info["exists"] = True
                info["ok"] = not info.get("missing")
                info["error"] = "" if info["ok"] else "缺依赖: " + "、".join(info["missing"])
                out.append(info)
                continue
            except ValueError:
                pass
        out.append({"python": py, "exists": True, "ok": False, "error": "探测失败"})
    return out


def _pipeline_run_remote(task: Task, req: dict, pcfg: dict) -> int:
    """上传 runner + 两个脚本到目标机，SSH 执行并流式回读。"""
    scripts = Path(str(pcfg["scripts_dir"]))
    tgt = _target(req["target"])
    workdir = posixpath.join(str(pcfg.get("remote_work_dir") or "/tmp/ai_console_pipeline"),
                             task.id)
    meta = {"src": f"远端 {req['machine_label']}", "machine": req["machine_label"],
            "tag": req["machine"], "target": req["target"], "remote": True}

    tr = core.SFTPTransport(dict(tgt.conn), sudo=False, timeout=20)
    task.emit("log", level="INFO", src="本地",
              msg=f"[远端] 连接 {tgt.label()} {tgt.conn.get('host')} ...")
    tr.connect()
    tr.keepalive(30)
    try:
        tr.makedirs(workdir)
        uploads: List[tuple] = [
            (RUNNER, "pipeline_runner.py"),
            (str(scripts / str(pcfg["script_stat"])), posixpath.basename(str(pcfg["script_stat"]))),
            (str(scripts / str(pcfg["script_report"])), posixpath.basename(str(pcfg["script_report"]))),
        ]
        # 品类表在本机能读到就一起传过去，远端路径由 runner 使用（远端已有则跳过上传）
        xlsx_local = Path(req["category_xlsx"])
        xlsx_remote = req["category_xlsx"]
        if req["category_xlsx"] and xlsx_local.is_file():
            xlsx_remote = posixpath.join(workdir, xlsx_local.name)
            uploads.append((str(xlsx_local), xlsx_local.name))

        for local_path, name in uploads:
            if not os.path.isfile(local_path):
                raise core.DeployError(f"待上传文件不存在: {local_path}", core.EXIT_CONFIG)
            task.emit("log", level="INFO", src=meta["src"],
                      msg=f"上传 {name} -> {posixpath.join(workdir, name)}")
            tr.put(local_path, posixpath.join(workdir, name))

        remote_args = _pipeline_args(
            dict(req, category_xlsx=xlsx_remote),
            posixpath.join(workdir, posixpath.basename(str(pcfg["script_stat"]))),
            posixpath.join(workdir, posixpath.basename(str(pcfg["script_report"]))),
        )
        py = str(req.get("python") or _pipeline_remote_python(pcfg))
        cmd = (f"cd {shlex.quote(workdir)} && "
               f"{shlex.quote(py)} -u pipeline_runner.py "
               + " ".join(shlex.quote(a) for a in remote_args))
        task.emit("log", level="INFO", src=meta["src"], msg=f"[远端] 解释器: {py}")
        task.emit("log", level="INFO", src=meta["src"], msg="[远端] " + cmd)

        inc = codecs.getincrementaldecoder("utf-8")("replace")
        buf = ""
        chan = tr.open_exec(cmd)
        task.chan = chan
        chan.settimeout(0.5)
        stopped = False
        try:
            while True:
                if task.stop_flag:
                    stopped = True
                    break
                try:
                    data = chan.recv(65536)
                except socket.timeout:
                    continue
                except EOFError:
                    break
                except Exception:
                    if task.stop_flag:
                        stopped = True
                    break
                if not data:
                    break
                buf += inc.decode(data)
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    _pipeline_consume(task, line, meta)
            buf += inc.decode(b"", True)
            if buf.strip():
                _pipeline_consume(task, buf, meta)

            rc = -1
            if not stopped:
                try:
                    if chan.status_event.wait(5.0):
                        rc = chan.recv_exit_status()
                except Exception:
                    rc = -1
            if stopped:
                task.emit("log", level="WARNING", src=meta["src"], msg="已请求停止，正在结束远端进程")
                try:
                    kill = tr.open_exec(f"pkill -f {shlex.quote(task.id)} || true")
                    kill.settimeout(0.5)
                    kill.close()
                except Exception:
                    pass
                rc = 130
            return rc
        finally:
            task.chan = None
            try:
                chan.close()
            except Exception:
                pass
    finally:
        try:
            tr.close()
        except Exception:
            pass


def _pipeline_thread(task: Task, req: dict, pcfg: dict) -> None:
    rc = 99
    try:
        local_ok = os.path.isdir(req["data_dir"])
        where = req["where"]
        if where == "remote" or (where == "auto" and not local_ok):
            if where == "auto":
                task.emit("log", level="INFO", src="本地",
                          msg=f"[自动] 本机看不到数据目录 {req['data_dir']}，"
                              f"改在 {req['machine_label']} 上执行")
            rc = _pipeline_run_remote(task, req, pcfg)
        else:
            rc = _pipeline_run_local(task, req, pcfg)
            if rc != 0 and where == "auto" and not task.stop_flag:
                task.emit("log", level="WARNING", src="本地",
                          msg="[自动] 本地执行失败，改为在远端重试一次")
                # 上一轮留下的失败产物不要带进远端结果
                if isinstance(getattr(task, "pipeline", None), dict):
                    task.pipeline["artifacts"] = []
                rc = _pipeline_run_remote(task, req, pcfg)
    except core.DeployError as e:
        task.emit("log", level="ERROR", src="本地", msg=str(e))
        rc = e.code
    except Exception as e:                       # 兜底，避免线程静默死掉
        task.emit("log", level="ERROR", src="本地", msg=f"未捕获异常: {e}")
        rc = 99
    finally:
        if task.stop_flag and rc == 0:
            rc = 130
        _pipeline_release(task.id)
        task.finish(rc)


# ============================================================
# 访问控制：账号密码登录（浏览器可记住） + 接口令牌
# 终端 = 服务器B 的远程 shell，公网开放必须启用其中一种
# ============================================================
def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _session_value(user: str, ts: int) -> str:
    sig = hmac.new(SESSION_SECRET.encode(), f"{user}|{ts}".encode(), hashlib.sha256).hexdigest()
    return f"{user}|{ts}|{sig}"


def _session_ok(val: str) -> bool:
    if not (val and SESSION_SECRET and AUTH_USER):
        return False
    try:
        user, ts_s, sig = val.split("|")
        ts = int(ts_s)
    except ValueError:
        return False
    if not hmac.compare_digest(user, AUTH_USER):
        return False
    if not hmac.compare_digest(sig, _session_value(user, ts).rsplit("|", 1)[1]):
        return False
    return (time.time() - ts) <= SESSION_DAYS * 86400


def _token_ok(given: str) -> bool:
    return bool(ACCESS_TOKEN and given and secrets.compare_digest(given, ACCESS_TOKEN))


def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For") or ""
    return (fwd.split(",")[0].strip() or request.remote_addr or "-")


def _blocked(ip: str) -> bool:
    now = time.time()
    hits = [t for t in LOGIN_FAILS.get(ip, []) if now - t < FAIL_WINDOW]
    LOGIN_FAILS[ip] = hits
    return len(hits) >= FAIL_LIMIT


def _record_fail(ip: str) -> None:
    LOGIN_FAILS.setdefault(ip, []).append(time.time())


@app.before_request
def _guard():
    if not AUTH_REQUIRED:
        return None
    p = request.path
    if p == "/login" or p == "/logout" or p.startswith("/static/"):
        return None
    if _token_ok(request.cookies.get(TOKEN_COOKIE) or request.args.get("token")
                 or (request.headers.get("X-Auth-Token") or "")):
        return None
    if _session_ok(request.cookies.get(SESSION_COOKIE) or ""):
        return None
    if p.startswith("/api/"):
        return jsonify(ok=False, error="未授权：请先登录"), 401
    nxt = request.full_path if request.query_string else p
    return redirect(f"/login?next={nxt}")


# ============================================================
# 路由
# ============================================================
@app.get("/login")
def login_page():
    try:
        with open(os.path.join(WEB_DIR, "login.html"), encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return Response("login.html 缺失", status=500, mimetype="text/plain")
    html = (html.replace("{{error}}", escape(request.args.get("err") or ""))
                .replace("{{next}}", escape(request.args.get("next") or "/"))
                .replace("{{user}}", escape(AUTH_USER)))
    return Response(html, mimetype="text/html")


@app.post("/login")
def login_submit():
    ip = _client_ip()
    if _blocked(ip):
        return redirect("/login?err=" + "尝试过于频繁，请 5 分钟后再试")
    user = (request.form.get("username") or "").strip()
    pwd = request.form.get("password") or ""
    nxt = request.form.get("next") or "/"
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"

    if (AUTH_USER and hmac.compare_digest(user, AUTH_USER)
            and hmac.compare_digest(_sha256(pwd), AUTH_PASS_SHA)):
        LOGIN_FAILS.pop(ip, None)
        remember = request.form.get("remember") in ("1", "on", "true")
        resp = redirect(nxt)
        # 浏览器密码管理器会把这个表单的账号密码记下来（autocomplete 已标注）
        resp.set_cookie(
            SESSION_COOKIE, _session_value(user, int(time.time())),
            httponly=True, samesite="Lax",
            max_age=SESSION_DAYS * 86400 if remember else None,
        )
        return resp

    _record_fail(ip)
    return redirect("/login?err=账号或密码不正确&next=" + nxt)


@app.post("/logout")
def logout():
    resp = jsonify(ok=True)
    resp.delete_cookie(SESSION_COOKIE)
    resp.delete_cookie(TOKEN_COOKIE)
    return resp


@app.get("/")
def index():
    resp = send_from_directory(WEB_DIR, "index.html")
    tok = request.args.get("token") or ""
    if _token_ok(tok):
        # 首次带 token 打开后记住，后续接口和 SSE 都能直接用
        resp.set_cookie(TOKEN_COOKIE, tok, httponly=True,
                        samesite="Lax", max_age=7 * 24 * 3600)
    return resp


@app.get("/static/<path:fname>")
def static_files(fname: str):
    return send_from_directory(WEB_DIR, fname)


@app.get("/pipeline")
def pipeline_page():
    """第二页：报告生成台（与首页共用同一套登录鉴权）。"""
    return send_from_directory(WEB_DIR, "pipeline.html")


@app.get("/api/config")
def api_config():
    req = request.args.get("config", DEFAULT_CONFIG)
    try:
        cfg = core.load_config(req)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e)), 400
    match_cfg, behavior = cfg.get("match") or {}, cfg.get("behavior") or {}
    try:
        src_conn, src_dir, targets = core.resolve_endpoints(cfg)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(
        ok=True,
        transport=cfg.get("transport", "sftp"),
        source=_source_brief(src_conn, src_dir),
        targets=[{
            "name": t.name,
            "note": t.note,
            "host": t.conn.get("host"),
            "port": t.conn.get("port", 22),
            "user": t.conn.get("user"),
            "protocol": "sftp",
            "landing": t.landing,
            "ai_parent": t.ai_parent,
            "lib": t.lib,
        } for t in targets],
        match={k: match_cfg.get(k) for k in
               ("payload_root", "ai_dir_name", "so_name", "case_insensitive")},
        behavior={"sudo": behavior.get("sudo"), "keep_bak": behavior.get("keep_bak"),
                  "verify_sha256": behavior.get("verify_sha256")},
        stages=STAGES,
        default_target=(targets[0].name if targets else ""),
    )


@app.get("/api/packages")
def api_packages():
    """候选包列表：支持关键字过滤、分页、两种排序，并对重复请求返回 304。

    参数：kw / offset(默认0) / limit(默认300, 上限500) / sort=time|size / refresh=1
    旧调用（不带 offset/limit）行为不变：等价于 offset=0&limit=300。
    """
    force = request.args.get("refresh") == "1"
    kw = (request.args.get("kw") or "").strip().lower()
    sort = (request.args.get("sort") or "time").strip().lower()
    if sort not in ("time", "size"):
        sort = "time"
    if kw:      # 搜索时固定按最近更新时间倒序（由近到远）
        sort = "time"
    try:
        offset = max(0, int(request.args.get("offset") or 0))
        limit = int(request.args.get("limit") or 300)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="offset / limit 必须是数字"), 400
    limit = max(1, min(500, limit))

    try:
        items = list_packages(force=force)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e), code=e.code), 200

    if kw:
        # 搜索只返回可部署的压缩包（tar），.pt/.engine 之类不过滤掉
        items = [i for i in items
                 if i.get("is_tar")
                 and (kw in i["name"].lower() or kw in i["rel"].lower())]
    if sort == "size":
        items = sorted(items, key=lambda x: (-int(x.get("size") or 0), x["name"]))
    else:   # 默认按最后修改时间倒序，时间缺失的排最后
        items = sorted(items, key=lambda x: (-float(x.get("mtime") or 0.0), x["rel"].lower()))

    total = len(items)
    page = items[offset:offset + limit]

    digest = hashlib.sha1(json.dumps(
        [kw, sort, offset, limit, total,
         [[i["rel"], i.get("size"), round(float(i.get("mtime") or 0.0), 3)] for i in page]],
        ensure_ascii=False).encode("utf-8")).hexdigest()
    etag = f'"{digest}"'
    inm = request.headers.get("If-None-Match") or ""
    if etag in inm or "*" in inm:
        return Response(status=304)

    resp = jsonify(ok=True, items=page, total=total, offset=offset, limit=limit,
                   sort=sort, stale=bool(_PKG_CACHE["stale"]),
                   cached_at=_PKG_CACHE["at"])
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
    return resp


def _deploy_resources(target: str) -> List[str]:
    """全量部署占全局锁 + 全部目标；单目标只占该目标，目标之间可并行。"""
    if target:
        return [deploy_lock.DeployLock.target_res(target)]
    names = [t.name for t in _targets()]
    return [deploy_lock.DeployLock.GLOBAL] + [
        deploy_lock.DeployLock.target_res(n) for n in names]


def _lock_owner() -> str:
    """锁的持有者：登录用户优先，否则用来源 IP。"""
    ip = _client_ip()
    val = request.cookies.get(SESSION_COOKIE) or ""
    user = val.split("|")[0] if "|" in val else ""
    if user and _session_ok(val):
        return f"{user}@{ip}"
    return ip


# 终端里的跨服务器互斥指令：一台在跑，其它机器的输入框先锁住
# 终端里的测试指令：只锁执行它的那台服务器，不影响别的机器部署
TEST_CMDS = ("./mainCalPercision", "./lyzh_test_execute")
TEST_ETA = 900.0        # 倒计时基准，到点后回落到租约时间


def _prune_tasks() -> int:
    """回收已结束的旧任务，防止 TASKS 无限增长（每个任务最多 2 万条事件）。

    只删 done 的任务；运行中的永远保留。产物下载靠 tid 白名单，
    所以 TTL 给得比较宽（6 小时），超量时再按时间从旧到新补删。
    """
    now = time.time()
    done = [(t.created, tid) for tid, t in TASKS.items() if t.done]
    drop = {tid for created, tid in done if now - created > TASK_TTL_SEC}
    left = len(TASKS) - len(drop)
    if left > TASK_KEEP_MAX:
        for _created, tid in sorted(done):
            if left <= TASK_KEEP_MAX:
                break
            if tid in drop:
                continue
            drop.add(tid)
            left -= 1
    for tid in drop:
        TASKS.pop(tid, None)
        if str(DEPLOY_ACTIVE.get("task_id") or "") == tid:
            DEPLOY_ACTIVE["task_id"] = ""
    return len(drop)


def _deploy_active() -> Optional[dict]:
    """当前正在跑的部署任务（没有则 None）：给首页接回日志流用。"""
    tid = str(DEPLOY_ACTIVE.get("task_id") or "")
    if not tid:
        return None
    task = TASKS.get(tid)
    if task is not None and not task.done:
        return {
            "task_id": tid,
            "title": task.title,
            "running_sec": int(max(0.0, time.time() - task.created)),
        }
    DEPLOY_ACTIVE["task_id"] = ""     # 已经结束/被清理，别再让前端接
    return None


def _busy_text(info: Dict[str, Any]) -> str:
    who = info.get("owner") or "其他用户"
    res = str(info.get("resource") or "")
    kind = "测试指令" if info.get("kind") == "test" else "部署"
    if info.get("awaiting_confirm"):
        return f"{who} 的任务正在等待人工确认，剩余 {info.get('remaining_sec', 0)} 秒"
    return (f"{who} 正在执行{kind}（{info.get('note') or res}），"
            f"已运行 {info.get('running_sec', 0)} 秒，预计 {info.get('remaining_sec', 0)} 秒后可执行")


@app.post("/api/deploy")
def api_deploy():
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify(ok=False, error="请先选择一个包"), 400

    target = (body.get("target") or "").strip()
    dry = bool(body.get("dry_run"))
    try:
        resources = _deploy_resources(target)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e)), 400

    # 幂等键：同一个人对同一个包/目标重复提交（双击、重试、另一个标签页）
    # 会命中自己已有的任务，而不是被自己挡住
    client = (body.get("client") or "").strip()[:64]
    idem = f"{client}|{name}|{target}|{int(dry)}" if client else ""

    task = Task("deploy", title=f"{name} → {target or '全部目标'}")
    ok, info = DEPLOY_LOCK.acquire(
        resources, task.id, owner=_lock_owner(), eta_sec=ETA.estimate(),
        note=f"{name} → {target or '全部目标'}", idem=idem)
    if not ok:
        # 409 里带上持有者与剩余时间，前端据此显示倒计时而不是一句“请等待”
        return jsonify(ok=False, code="BUSY", error=_busy_text(info), busy=info), 409
    if info.get("reused"):
        # 重复点击：直接复用正在跑的任务，前端切到它的日志流
        return jsonify(ok=True, task_id=info["task_id"], dry_run=dry,
                       target=target or "all", reused=True,
                       remaining_sec=info.get("remaining_sec"))

    lease = deploy_lock.Lease(DEPLOY_LOCK, resources, task.id, info["fencing"])
    task.lease = lease
    _prune_tasks()
    TASKS[task.id] = task
    DEPLOY_ACTIVE["task_id"] = task.id     # 供首页切页面回来后接回日志流
    th = threading.Thread(target=run_deploy, args=(task, name, dry, target, lease),
                          daemon=True)
    DEPLOY_LOCK.attach_thread(task.id, th)
    lease.start_beat(owner_thread=th)
    th.start()
    return jsonify(ok=True, task_id=task.id, dry_run=dry, target=target or "all",
                   fencing=info["fencing"], eta_sec=info.get("eta_sec"),
                   remaining_sec=info.get("remaining_sec"))


@app.get("/api/deploy/status")
def api_deploy_status():
    """当前占用的部署锁 + 预计时长，供多网页同步按钮状态。

    deploy 字段给首页用：从报告台切回来时若部署还在跑，
    前端据此接回 /api/stream/<tid>，日志与进度继续（而不是停在切走那一刻）。
    """
    return jsonify(ok=True, busy=DEPLOY_LOCK.status(), deploy=_deploy_active(),
                   eta_sec=int(ETA.estimate()), server_time=time.time())


@app.post("/api/deploy/force")
def api_deploy_force():
    """强制结束卡住的任务：先停线程，再释放锁。"""
    body = request.get_json(silent=True) or {}
    task_id = (body.get("task_id") or "").strip()
    target = (body.get("target") or "").strip()
    if not task_id and not target:
        return jsonify(ok=False, error="缺少 task_id 或 target"), 400
    rec = DEPLOY_LOCK.force(
        task_id=task_id,
        resource=deploy_lock.DeployLock.target_res(target) if target else "",
        by=_lock_owner(),
    )
    if rec is None:
        return jsonify(ok=False, error="没有正在执行的部署任务"), 404
    if task_id and str(DEPLOY_ACTIVE.get("task_id") or "") == task_id:
        DEPLOY_ACTIVE["task_id"] = ""      # 强制结束：别再让页面接回这个任务
    return jsonify(ok=True, released=rec)


@app.get("/api/deploy/events")
def api_deploy_events():
    """全局锁事件流：任一网页完成/放弃/被回收，其它网页立即恢复按钮。"""
    def gen():
        q: "queue.Queue" = queue.Queue(maxsize=256)

        def push(etype: str, data: Dict[str, Any]) -> None:
            try:
                q.put_nowait(dict(data, type=etype, t=time.time()))
            except queue.Full:
                pass

        DEPLOY_LOCK.subscribe(push)
        try:
            yield ": connected\n\n"
            while True:
                try:
                    ev = q.get(timeout=15)
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            DEPLOY_LOCK.unsubscribe(push)

    return Response(gen(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })


@app.post("/api/exec")
def api_exec():
    body = request.get_json(silent=True) or {}
    command = (body.get("command") or "").strip()
    cwd = (body.get("cwd") or "").strip()
    target = (body.get("target") or "").strip()
    if not command:
        return jsonify(ok=False, error="命令不能为空"), 400

    try:
        term = get_terminal(target)
        want = term.limited(cwd or term.cwd)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e)), 400

    is_test = any(k in command for k in TEST_CMDS)
    task = Task("exec", title=f"[{term.name}] {command}")
    # 锁粒度跟部署一致：只锁这一台服务器，别的机器照常部署
    res = deploy_lock.DeployLock.target_res(term.name)

    # 普通命令：这台服务器上有测试指令在跑就拦下
    if not is_test:
        held = [b for b in DEPLOY_LOCK.status()
                if b["resource"] == res and b.get("kind") == "test"]
        if held:
            return jsonify(ok=False, code="BUSY", error=_busy_text(held[0]),
                           busy=held[0]), 409

    _prune_tasks()
    TASKS[task.id] = task

    if not is_test:
        threading.Thread(target=run_command, args=(task, command, want, term.name),
                         daemon=True).start()
        return jsonify(ok=True, task_id=task.id, cwd=want, target=term.name)

    # 测试指令：占本目标的锁，owner 用服务器名，方便前端提示是谁在跑
    ok, info = DEPLOY_LOCK.acquire(
        [res], task.id, owner=term.name, eta_sec=TEST_ETA,
        note=command[:80], kind="test")
    if not ok:
        TASKS.pop(task.id, None)
        return jsonify(ok=False, code="BUSY", error=_busy_text(info), busy=info), 409

    lease = deploy_lock.Lease(DEPLOY_LOCK, [res], task.id, info["fencing"])
    task.lease = lease
    th = threading.Thread(target=run_command, args=(task, command, want, term.name),
                          daemon=True)
    DEPLOY_LOCK.attach_thread(task.id, th)
    lease.start_beat(owner_thread=th)
    th.start()
    return jsonify(ok=True, task_id=task.id, cwd=want, target=term.name,
                   fencing=info["fencing"], eta_sec=info.get("eta_sec"))


@app.post("/api/task/<tid>/confirm")
def api_confirm(tid: str):
    task = TASKS.get(tid)
    if task is None:
        return jsonify(ok=False, error="任务不存在"), 404
    body = request.get_json(silent=True) or {}
    task.answer(bool(body.get("approve")))
    return jsonify(ok=True)


@app.post("/api/task/<tid>/stop")
def api_stop(tid: str):
    task = TASKS.get(tid)
    if task is None:
        return jsonify(ok=False, error="任务不存在"), 404
    task.stop_flag = True
    if task.chan is not None:
        try:
            task.chan.close()
        except Exception:
            pass
    if not task.done and task.kind == "deploy":
        task.answer(False)
    return jsonify(ok=True)


@app.get("/api/browse")
def api_browse():
    try:
        term = get_terminal((request.args.get("target") or "").strip())
        want = term.limited(request.args.get("path") or term.base)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e)), 400
    try:
        # listdir_attr 自带 size，整目录只花一次往返（原来每个文件要 stat 两次）
        entries = [{"name": n, "dir": d, "size": s}
                   for n, d, s in term.transport().listdir_attr(want)]
    except core.DeployError as e:
        term.reset()
        return jsonify(ok=False, error=str(e)), 200
    entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    total = len(entries)
    if total > BROWSE_MAX:
        entries = entries[:BROWSE_MAX]      # 优先保留目录，其次文件名序
    return jsonify(ok=True, path=want, base=term.base, cwd=term.cwd,
                   target=term.name, items=entries, total=total,
                   truncated=total > BROWSE_MAX)


SEARCH_MAX_DEPTH = 6
SEARCH_MAX_LIMIT = 500
SEARCH_TIMEOUT = 15.0


def _search_kw(raw: str) -> str:
    """搜索关键字清洗：只做字面包含匹配，去掉通配符与控制字符。"""
    kw = "".join(ch for ch in str(raw or "") if ch.isprintable()).strip()
    for ch in ("*", "?", "[", "]", "\\", "\t", "\n"):
        kw = kw.replace(ch, "")
    return kw[:64]


def _parse_search_output(text: str, root: str, limit: int):
    """解析 `find -printf '%y\\t%s\\t%p\\n'` 的输出 → (items, truncated)。"""
    base = root.rstrip("/") + "/"
    items: List[dict] = []
    for line in text.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        kind, size_s, path = parts
        if path == root or not path.startswith(base):
            continue
        rel = path[len(base):]
        if not rel:
            continue
        try:
            size = int(size_s)
        except ValueError:
            size = 0
        items.append({"rel": rel, "name": posixpath.basename(rel),
                      "dir": kind == "d", "size": size})
    truncated = len(items) > limit
    if truncated:
        items = items[:limit]
    items.sort(key=lambda x: (not x["dir"], x["rel"].lower()))
    return items, truncated


@app.get("/api/search")
def api_search():
    """在目标机上递归查找文件名（只读，限 ai_parent 之下）。

    参数：target / path / kw / depth(1-6) / limit(1-500)
    返回：{ok, path, kw, depth, items:[{rel,name,dir,size}], total, truncated, timeout, took_ms}
    """
    kw = _search_kw(request.args.get("kw"))
    if not kw:
        return jsonify(ok=False, error="搜索关键字不能为空"), 400
    try:
        depth = int(request.args.get("depth") or 3)
        limit = int(request.args.get("limit") or 200)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="depth / limit 必须是数字"), 400
    depth = max(1, min(SEARCH_MAX_DEPTH, depth))
    limit = max(1, min(SEARCH_MAX_LIMIT, limit))

    try:
        term = get_terminal((request.args.get("target") or "").strip())
        root = term.limited(request.args.get("path") or term.cwd)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e)), 400

    # 只读命令；-P 不跟随符号链接；head 多取一条用于判定截断
    cmd = (f"find -P {shlex.quote(root)} -maxdepth {depth} -iname {shlex.quote('*' + kw + '*')} "
           f"-printf '%y\\t%s\\t%p\\n' 2>/dev/null | head -n {limit + 1}")
    started = time.time()
    deadline = started + SEARCH_TIMEOUT
    timeout = False
    buf = b""
    chan = None
    try:
        chan = term.transport().open_exec(cmd)
        chan.settimeout(0.5)
        while True:
            try:
                data = chan.recv(65536)
            except socket.timeout:
                if time.time() > deadline:
                    timeout = True
                    break
                continue
            except EOFError:
                break
            if not data:
                break
            buf += data
    except Exception as e:
        term.reset()
        return jsonify(ok=False, error=f"搜索失败：{e}")
    finally:
        if chan is not None:
            try:
                chan.close()
            except Exception:
                pass

    items, truncated = _parse_search_output(buf.decode("utf-8", "replace"), root, limit)
    return jsonify(ok=True, path=root, kw=kw, depth=depth, items=items,
                   total=len(items), truncated=truncated, timeout=timeout,
                   took_ms=int((time.time() - started) * 1000))


def _probe_candidates(term, cwd: str, rel: str) -> List[str]:
    """把 ./Ai/det/Yy 这类相对路径展开成几个候选绝对路径。

    终端当前目录可能已经是 .../Ai，再拼一段 Ai 就错了（/Ai/Ai/det/Yy）。
    所以末级目录名和第一段相同时，去掉重复的那一段。
    """
    segs = [s for s in rel.strip().replace("\\", "/").strip("/").split("/")
            if s and s != "."]
    if not segs:
        return []
    bases: List[str] = []
    for b in (cwd, term.base):
        b = posixpath.normpath(b) if b else ""
        if b and b not in bases:
            bases.append(b)

    out: List[str] = []
    for b in bases:
        cands = [posixpath.normpath(posixpath.join(b, *segs))]
        if posixpath.basename(b).lower() == segs[0].lower():
            rest = segs[1:]
            cands.append(posixpath.normpath(posixpath.join(b, *rest)) if rest else b)
        for p in cands:
            if p not in out:
                out.append(p)
    return out


@app.get("/api/quick/probe")
def api_quick_probe():
    """按相对路径找到目录并返回第一个条目名（给快捷指令的第四参数用）。"""
    target = (request.args.get("target") or "").strip()
    rel = (request.args.get("rel") or "./Ai/det/Yy").strip()
    cwd = (request.args.get("cwd") or "").strip()
    try:
        term = get_terminal(target)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e), tried=[]), 200

    tried: List[Dict[str, Any]] = []
    last = ""
    for cand in _probe_candidates(term, cwd, rel):
        try:
            want = term.limited(cand)
        except core.DeployError as e:
            tried.append({"path": cand, "error": str(e)})
            continue
        try:
            items = [{"name": n, "dir": d, "size": s}
                     for n, d, s in term.transport().listdir_attr(want)]
        except Exception as e:
            last = str(e)
            tried.append({"path": want, "error": last})
            term.reset()
            continue
        items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        items = [i for i in items if not i["name"].startswith(".")]
        if not items:
            last = "目录为空"
            tried.append({"path": want, "error": last})
            continue
        return jsonify(ok=True, path=want, name=items[0]["name"],
                       items=items[:300], tried=tried)

    return jsonify(ok=False, error=last or "未找到该目录", tried=tried), 200


# ============================================================
# 第二页接口：报告生成台
# ============================================================
PIPELINE_STAGES = [
    ("check", "自检"),
    ("stat", "统计整理"),
    ("report", "生成报告"),
    ("done", "完成"),
]


# ---------- 方案管理（跨 IP 共享：落盘到服务端 _state/pipeline_presets.json） ----------
PRESET_LIMIT = 10
PRESET_FILE = os.path.join(HERE, "_state", "pipeline_presets.json")
_PRESET_LOCK = threading.Lock()
DEFAULT_PRESETS = [
    {
        "name": "优质3A",
        "ids": "83,86,109,110,111,112,113,114,115,116,117,118,125,126,127,128,"
               "130,131,134,135,136,137,138,139,140,141,142,143,144,145,146,147,148,149",
    },
]


def _preset_normalize(preset: Any) -> Optional[dict]:
    if not isinstance(preset, dict):
        return None
    pid = str(preset.get("id") or "").strip()
    name = str(preset.get("name") or "").strip()
    raw = str(preset.get("ids") or "").strip()
    if not pid or not name:
        return None
    ids = [x for x in _PIPELINE_ID_SPLIT.split(raw) if x and x.isdigit()]
    if not ids:
        return None
    out = {"id": pid, "name": name, "ids": ",".join(ids)}
    if preset.get("updatedAt"):
        out["updatedAt"] = str(preset.get("updatedAt"))
    return out


def _preset_load() -> List[dict]:
    """读取方案列表；文件不存在时写入默认方案（优质3A）。调用方需持 _PRESET_LOCK。"""
    items: List[dict] = []
    exists = os.path.isfile(PRESET_FILE)
    if exists:
        try:
            with open(PRESET_FILE, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            seq = raw.get("presets") if isinstance(raw, dict) else raw
            for it in (seq or []):
                norm = _preset_normalize(it)
                if norm and all(norm["id"] != x["id"] for x in items):
                    items.append(norm)
        except Exception:
            items = []
    if not exists:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        items = [{"id": uuid.uuid4().hex[:12], "name": p["name"], "ids": p["ids"],
                  "updatedAt": now} for p in DEFAULT_PRESETS]
        _preset_write(items)
    return items


def _preset_write(items: List[dict]) -> None:
    os.makedirs(os.path.dirname(PRESET_FILE), exist_ok=True)
    tmp = PRESET_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"presets": items}, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, PRESET_FILE)


def _preset_payload(body: dict) -> Any:
    """校验方案名称与品类ID，返回 (name, ids, error)。"""
    name = str(body.get("name") if isinstance(body, dict) else "").strip()
    raw_ids = str(body.get("ids") if isinstance(body, dict) else "").strip()
    if not name:
        return "", "", "请填写方案名称"
    if len(name) > 40:
        return "", "", "方案名称不能超过 40 个字符"
    parts = [x for x in _PIPELINE_ID_SPLIT.split(raw_ids) if x]
    if not parts:
        return "", "", "请至少填写一个品类ID"
    bad = [x for x in parts if not x.isdigit()]
    if bad:
        return "", "", "品类ID 只能填数字（逗号/分号/空格分隔）：" + "、".join(bad[:5])
    return name, ",".join(parts), None


def _preset_result(items: List[dict], **extra: Any):
    return jsonify(ok=True, presets=items, max=PRESET_LIMIT, **extra)


@app.get("/api/pipeline/presets")
def api_pipeline_presets():
    with _PRESET_LOCK:
        items = _preset_load()
    return _preset_result(items)


@app.post("/api/pipeline/presets")
def api_pipeline_preset_create():
    body = request.get_json(silent=True) or {}
    name, ids, err = _preset_payload(body)
    if err:
        return jsonify(ok=False, error=err), 400
    with _PRESET_LOCK:
        items = _preset_load()
        if len(items) >= PRESET_LIMIT:
            return jsonify(ok=False, error=f"方案数量已达上限（最多 {PRESET_LIMIT} 个）",
                           max=PRESET_LIMIT, presets=items), 400
        if any(x["name"] == name for x in items):
            return jsonify(ok=False, error=f"方案名称「{name}」已存在"), 400
        preset = {"id": uuid.uuid4().hex[:12], "name": name, "ids": ids,
                  "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
        items.append(preset)
        try:
            _preset_write(items)
        except Exception as e:
            return jsonify(ok=False, error=f"保存方案失败: {e}"), 500
    return _preset_result(items, preset=preset)


@app.put("/api/pipeline/presets/<pid>")
def api_pipeline_preset_update(pid: str):
    body = request.get_json(silent=True) or {}
    name, ids, err = _preset_payload(body)
    if err:
        return jsonify(ok=False, error=err), 400
    with _PRESET_LOCK:
        items = _preset_load()
        cur = next((x for x in items if x["id"] == pid), None)
        if cur is None:
            return jsonify(ok=False, error="方案不存在或已被删除"), 404
        if any(x["id"] != pid and x["name"] == name for x in items):
            return jsonify(ok=False, error=f"方案名称「{name}」已存在"), 400
        cur["name"] = name
        cur["ids"] = ids
        cur["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            _preset_write(items)
        except Exception as e:
            return jsonify(ok=False, error=f"保存方案失败: {e}"), 500
    return _preset_result(items, preset=dict(cur))


@app.delete("/api/pipeline/presets/<pid>")
def api_pipeline_preset_delete(pid: str):
    with _PRESET_LOCK:
        items = _preset_load()
        if not any(x["id"] == pid for x in items):
            return jsonify(ok=False, error="方案不存在或已被删除"), 404
        items = [x for x in items if x["id"] != pid]
        try:
            _preset_write(items)
        except Exception as e:
            return jsonify(ok=False, error=f"保存方案失败: {e}"), 500
    return _preset_result(items)


@app.get("/api/pipeline/config")
def api_pipeline_config():
    pcfg = _pipeline_cfg()
    deps = _pipeline_deps(pcfg)
    local_env = _probe_env(str(pcfg.get("python") or sys.executable))
    return jsonify(
        ok=True,
        machines=_pipeline_machines(pcfg),
        stages=PIPELINE_STAGES,
        defaults={
            "address": pcfg["address"],
            "mode": pcfg["mode"],
            "auto_mode": pcfg["auto_mode"],
            "sample_image_limit": pcfg["sample_image_limit"],
            "pinglei_name": pcfg["pinglei_name"],
            "category_xlsx": pcfg["category_xlsx"],
            "scripts_dir": pcfg["scripts_dir"],
            "python": pcfg["python"],
            "remote_python": pcfg["remote_python"],
            "root_dir": str(pcfg.get("root_dir") or ""),
            "auto_chain": bool(pcfg.get("auto_chain")),
        },
        deps={mod: {"ok": ok, "package": _PIPELINE_DEP_MODULES[mod]}
              for mod, ok in deps.items()},
        missing=[_PIPELINE_DEP_MODULES[m] for m, ok in deps.items() if not ok],
        local_env=local_env,
        local_python=str(pcfg.get("python") or sys.executable),
        busy=_pipeline_busy(),
    )


@app.get("/api/pipeline/env")
def api_pipeline_env():
    """探测候选解释器（本机或目标机），返回版本与依赖，供页面推荐/一键采用。"""
    tag = (request.args.get("machine") or "").strip()
    extra = (request.args.get("python") or "").strip()
    source = "local" if (request.args.get("source") or "") == "local" else "remote"
    refresh = request.args.get("refresh") == "1"

    machine = next((m for m in _pipeline_machines() if m["tag"] == tag), None)
    if machine is None:
        return jsonify(ok=False, error="请选择 60T / 40T 机器"), 400
    if extra and not _pipeline_python_ok(extra):
        return jsonify(ok=False, error="解释器路径不合法（只允许绝对路径或 python3）"), 400

    key = (machine["target"], source, extra)
    now = time.time()
    cached = _ENV_CACHE.get(key)
    if cached and not refresh and now - float(cached[0]) < _ENV_CACHE_TTL:
        payload = dict(cached[1])
        payload["cached"] = True
        return jsonify(ok=True, **payload)

    try:
        if source == "local":
            cands = [_probe_env(p) for p in _local_env_candidates(extra)]
        else:
            cands = _remote_env_candidates(machine, extra)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e)), 502
    except Exception as e:
        return jsonify(ok=False, error=f"探测失败: {e}"), 500

    # 去重 + 排序：推荐的（机器配置且可用）在最前，可用的其次
    uniq: Dict[str, dict] = {}
    for it in cands:
        p = str(it.get("python") or "")
        if not p:
            continue
        if p not in uniq or (it.get("ok") and not uniq[p].get("ok")):
            uniq[p] = it
    items = list(uniq.values())
    pref = str((machine or {}).get("python") or _pipeline_cfg().get("remote_python") or "")
    recommended = ""
    for it in items:
        if it.get("ok") and it["python"] == pref:
            recommended = it["python"]
            break
    if not recommended:
        recommended = next((it["python"] for it in items if it.get("ok")),
                           next((it["python"] for it in items if it["python"] == extra), ""))
    items.sort(key=lambda it: (not it.get("ok"), it["python"] != recommended,
                               not it.get("exists"), it["python"]))

    payload = {
        "machine": machine["tag"],
        "target": machine["target"],
        "label": machine["label"],
        "source": source,
        "requested": extra,
        "python": extra or pref,
        "recommended": recommended,
        "candidates": items,
    }
    _ENV_CACHE[key] = (now, payload)
    return jsonify(ok=True, cached=False, **payload)


@app.post("/api/pipeline/run")
def api_pipeline_run():
    body = request.get_json(silent=True) or {}
    pcfg = _pipeline_cfg()

    stage = str(body.get("stage") or "all").strip().lower()
    if stage not in ("all", "stat", "report"):
        return jsonify(ok=False, error="stage 只能是 all / stat / report"), 400

    raw_ids = str(body.get("check_error") or "").strip()
    ids = [x for x in _PIPELINE_ID_SPLIT.split(raw_ids) if x]
    if stage != "report":
        if not ids:
            return jsonify(ok=False, error="check_error 不能为空"), 400
        bad = [x for x in ids if not x.isdigit()]
        if bad:
            return jsonify(ok=False, error="check_error 只允许数字（逗号/分号/空格分隔）："
                                           + "、".join(bad[:5])), 400
    check_error = ",".join(ids)

    machine_tag = str(body.get("machine") or "").strip()
    machine = next((m for m in _pipeline_machines(pcfg) if m["tag"] == machine_tag), None)
    if machine is None:
        return jsonify(ok=False, error="请选择 60T 或 40T 机器"), 400

    where = str(body.get("where") or "auto").strip().lower()
    if where not in ("auto", "local", "remote"):
        where = "auto"

    data_dir = str(body.get("data_dir") or "").strip()
    if not data_dir.startswith("/"):
        return jsonify(ok=False, error="数据目录必须是绝对路径（可从第一页复制）"), 400
    data_dir = posixpath.normpath(data_dir)

    stat_root = str(body.get("stat_root") or "").strip() \
        or posixpath.join(data_dir, "数据结果统计")
    out_dir = str(body.get("out_dir") or "").strip() \
        or posixpath.join(stat_root, "analysis_output")
    if not stat_root.startswith("/") or not out_dir.startswith("/"):
        return jsonify(ok=False, error="统计目录/输出目录必须是绝对路径"), 400
    stat_root = posixpath.normpath(stat_root)
    out_dir = posixpath.normpath(out_dir)

    scripts = Path(str(pcfg["scripts_dir"]))
    for key, label in (("script_stat", "统计脚本"), ("script_report", "报告脚本")):
        if not (scripts / str(pcfg[key])).is_file():
            return jsonify(ok=False, error=f"找不到{label}：{scripts / str(pcfg[key])}"), 400
    if not os.path.isfile(RUNNER):
        return jsonify(ok=False, error="pipeline_runner.py 缺失"), 500

    busy = _pipeline_busy()
    if busy:
        return jsonify(ok=False, code="BUSY",
                       error=f"已有流水线任务在执行（{busy['machine']}，已运行 {busy['running_sec']} 秒）",
                       busy=busy), 409

    def _int(value: Any, default: int, low: int, high: int) -> int:
        try:
            return max(low, min(high, int(value)))
        except (TypeError, ValueError):
            return default

    python_arg = str(body.get("python") or "").strip()
    if not _pipeline_python_ok(python_arg):
        return jsonify(ok=False, error="解释器路径不合法（只允许绝对路径或 python3）"), 400
    run_remote = where == "remote" or (where == "auto" and not os.path.isdir(data_dir))
    python = _pipeline_pick_python(python_arg, machine, pcfg, run_remote)
    if not run_remote and "/" in python and not os.path.isfile(python):
        return jsonify(ok=False, error=f"本机解释器不存在: {python}"), 400
    if not run_remote and os.path.isdir(data_dir):
        probed = _probe_env(python)
        if not probed.get("ok"):
            return jsonify(ok=False, error=(
                f"本机解释器不可用于生成报告：{probed.get('error') or '未知错误'}"
                f"（{python}）。可在页面点「检测环境」换一个，或 "
                f"python -m pip install pandas openpyxl pillow")), 400

    req = {
        "stage": stage,
        "check_error": check_error,
        "machine": machine["tag"],
        "machine_label": machine["label"],
        "target": machine["target"],
        "where": where,
        "python": python,
        "data_dir": data_dir,
        "stat_root": stat_root,
        "out_dir": out_dir,
        "address": str(body.get("address") or pcfg["address"]).strip() or pcfg["address"],
        "mode": _int(body.get("mode"), int(pcfg["mode"]), 1, 3),
        "auto_mode": _int(body.get("auto_mode"), int(pcfg["auto_mode"]), 0, 2),
        "pinglei_name": str(body.get("pinglei_name") or "").strip()
                        or posixpath.basename(data_dir) or data_dir,
        "category_xlsx": str(body.get("category_xlsx") or machine["category_xlsx"]
                            or pcfg["category_xlsx"]).strip(),
        "sample_image_limit": _int(body.get("sample_image_limit"),
                                   int(pcfg["sample_image_limit"]), 0, 2000),
    }
    if stage != "stat" and not req["category_xlsx"]:
        return jsonify(ok=False, error="生成报告需要品类编码表 xlsx，请填写后再执行"), 400

    task = Task("pipeline",
                title=f"[{machine['label']}] {posixpath.basename(data_dir) or data_dir}")
    task.pipeline = {"machine": machine, "req": req, "artifacts": []}
    _prune_tasks()
    TASKS[task.id] = task
    _pipeline_claim(task.id, machine["label"])
    threading.Thread(target=_pipeline_thread, args=(task, req, pcfg), daemon=True).start()
    return jsonify(ok=True, task_id=task.id, machine=machine["label"],
                   python=python, where="remote" if run_remote else "local",
                   stages=PIPELINE_STAGES)


@app.post("/api/pipeline/stop/<tid>")
def api_pipeline_stop(tid: str):
    task = TASKS.get(tid)
    if task is None:
        return jsonify(ok=False, error="任务不存在"), 404
    task.stop_flag = True
    _pipeline_kill_local(task)
    if task.chan is not None:
        try:
            task.chan.close()
        except Exception:
            pass
    return jsonify(ok=True)


@app.get("/api/pipeline/report")
def api_pipeline_report():
    """打开/下载本次任务产出的文件（本地白名单；远端按需 SFTP 取回后发送）。"""
    tid = (request.args.get("tid") or "").strip()
    want = (request.args.get("path") or "").strip()
    download = request.args.get("download") == "1"

    task = TASKS.get(tid)
    store = getattr(task, "pipeline", None) if task is not None else None
    if not isinstance(store, dict):
        return jsonify(ok=False, error="任务不存在或已过期"), 404
    art = next((a for a in (store.get("artifacts") or []) if a.get("path") == want), None)
    if art is None:
        return jsonify(ok=False, error="该文件不属于当前任务，拒绝访问"), 403

    name = str(art.get("name") or posixpath.basename(want))
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if name.endswith(".html"):
        mime = "text/html; charset=utf-8"
    elif name.endswith(".txt"):
        mime = "text/plain; charset=utf-8"

    if art.get("remote"):
        try:
            tgt = _target(str(art.get("target") or ""))
        except core.DeployError as e:
            return jsonify(ok=False, error=str(e)), 400
        cache_dir = os.path.join(HERE, "_work", "pipeline", tid)
        os.makedirs(cache_dir, exist_ok=True)
        local = os.path.join(cache_dir, name)
        part = local + ".part"
        if not (os.path.isfile(local) and os.path.getsize(local) > 0):
            tr = core.SFTPTransport(dict(tgt.conn), sudo=False, timeout=20)
            try:
                tr.connect()
                tr.get(want, part)
            except core.DeployError as e:
                return jsonify(ok=False, error=f"远端读取失败: {e}"), 502
            finally:
                try:
                    tr.close()
                except Exception:
                    pass
            os.replace(part, local)
        path = local
    else:
        path = os.path.realpath(want)
        allowed = {os.path.realpath(str(a.get("path")))
                   for a in (store.get("artifacts") or []) if not a.get("remote")}
        if path not in allowed or not os.path.isfile(path):
            return jsonify(ok=False, error="文件不存在或不在允许目录内"), 403

    try:
        return send_file(path, mimetype=mime, as_attachment=download, download_name=name)
    except Exception as e:
        return jsonify(ok=False, error=f"读取文件失败: {e}"), 500


_PATHINFO_CACHE: Dict[Any, Any] = {}


@app.get("/api/pipeline/pathinfo")
def api_pipeline_pathinfo():
    """地址存在性提示：本地 stat + 可选远端 SFTP stat（10 秒缓存）。"""
    raw = (request.args.get("path") or "").strip()
    if not raw.startswith("/"):
        return jsonify(ok=True, local={"exists": False, "isdir": False},
                       remote=None, error="需要绝对路径")
    path = posixpath.normpath(raw)
    local = {"exists": False, "isdir": False, "writable": False}
    try:
        local = {
            "exists": True,
            "isdir": os.path.isdir(path),
            "writable": os.access(path, os.W_OK) if os.path.isdir(path) else False,
        }
    except OSError:
        pass

    remote = None
    if request.args.get("remote") == "1":
        tag = (request.args.get("machine") or "").strip()
        machine = next((m for m in _pipeline_machines() if m["tag"] == tag), None)
        if machine is not None:
            key = (machine["target"], path)
            cached = _PATHINFO_CACHE.get(key)
            now = time.time()
            if cached and now - float(cached[0]) < 10.0:
                remote = cached[1]
            else:
                tr = None
                try:
                    tgt = _target(machine["target"])
                    tr = core.SFTPTransport(dict(tgt.conn), sudo=False, timeout=8)
                    tr.connect()
                    exists = tr.exists(path)
                    remote = {"exists": bool(exists),
                              "isdir": bool(exists and tr.isdir(path))}
                except Exception as e:
                    remote = {"error": str(e)[:140]}
                finally:
                    if tr is not None:
                        try:
                            tr.close()
                        except Exception:
                            pass
                _PATHINFO_CACHE[key] = (now, remote)
    return jsonify(ok=True, path=path, local=local, remote=remote)


@app.get("/api/stream/<tid>")
def api_stream(tid: str):
    task = TASKS.get(tid)
    if task is None:
        return jsonify(ok=False, error="任务不存在"), 404

    # 必须在生成器外取，流式响应期间 request 上下文可能已失效
    hdr = request.headers.get("Last-Event-ID") or request.args.get("from") or ""
    start = int(hdr) if hdr.isdigit() else 0

    def gen():
        seq = start
        while True:
            evs = task.wait_since(seq, timeout=15)
            for ev in evs:
                seq = ev["seq"]
                yield f"id: {seq}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            if evs:
                continue
            if task.done:
                break
            yield ": ping\n\n"

    return Response(gen(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })


# ============================================================
# 启动
# ============================================================
def local_ips() -> List[str]:
    """本机所有 IPv4，用于启动时打印可访问地址。"""
    ips = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))          # 不会真的发包
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def _load_or_create_secret() -> str:
    """会话签名密钥：优先 config，其次 .web_secret 文件，都没有就生成并落盘。"""
    path = os.path.join(HERE, ".web_secret")
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                s = f.read().strip()
            if s:
                return s
        s = secrets.token_urlsafe(32)
        with open(path, "w", encoding="utf-8") as f:
            f.write(s)
        return s
    except OSError:
        return secrets.token_urlsafe(32)


def public_ip(timeout: float = 4.0) -> str:
    """查本机公网出口 IP，失败返回空串（不影响启动）。"""
    for url in ("https://api.ipify.org", "https://ipv4.icanhazip.com"):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                ip = r.read().decode("utf-8", "replace").strip()
            if ip and len(ip) <= 45:
                return ip
        except Exception:
            continue
    return ""


def make_self_signed(cert_path: str, key_path: str, names: List[str]) -> None:
    """生成自签证书（浏览器会提示不受信任，但链路是加密的）。"""
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, names[0] if names else "ai-console"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "AI Deploy Console"),
    ])
    sans = []
    for n in names:
        try:
            import ipaddress
            sans.append(x509.IPAddress(ipaddress.ip_address(n)))
        except ValueError:
            sans.append(x509.DNSName(n))
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(subject).issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=825))
            .add_extension(x509.SubjectAlternativeName(sans or [x509.DNSName("localhost")]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))

    os.makedirs(os.path.dirname(os.path.abspath(cert_path)) or ".", exist_ok=True)
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM,
                                  serialization.PrivateFormat.TraditionalOpenSSL,
                                  serialization.NoEncryption()))
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))


def _apply_auth(web_cfg: dict, token_arg: Optional[str]) -> int:
    """把 config 里的 web.auth 落到全局，返回退出码（0 表示可以继续）。"""
    global ACCESS_TOKEN, AUTH_USER, AUTH_PASS_SHA, SESSION_SECRET, AUTH_REQUIRED, SESSION_DAYS

    auth_cfg = web_cfg.get("auth") or {}
    ACCESS_TOKEN = (token_arg or str(web_cfg.get("access_token") or "")).strip()
    AUTH_USER = str(auth_cfg.get("username") or "").strip()
    pwd = str(auth_cfg.get("password") or "")
    pwd_sha = str(auth_cfg.get("password_sha256") or "").strip().lower()
    AUTH_PASS_SHA = pwd_sha or (_sha256(pwd) if pwd else "")
    SESSION_SECRET = str(web_cfg.get("secret_key") or "").strip() or _load_or_create_secret()
    SESSION_DAYS = int(web_cfg.get("session_days") or 30)

    if AUTH_USER and not AUTH_PASS_SHA:
        print("[x] web.auth.username 已设置，但 web.auth.password 为空", file=sys.stderr)
        return core.EXIT_CONFIG
    if not AUTH_USER and AUTH_PASS_SHA:
        print("[x] 设置了 web.auth.password 但没有 username", file=sys.stderr)
        return core.EXIT_CONFIG
    AUTH_REQUIRED = bool(AUTH_USER or ACCESS_TOKEN)
    return core.EXIT_OK


def _setup_error_log(path: str) -> None:
    """把服务自身的日志写到指定文件：werkzeug、Flask、线程里没接住的异常。

    和 core.setup_logging 的部署流水日志是两回事：那个只记部署细节，
    这个记“服务本身出了什么事”，后台运行（没有控制台）时靠它排查。
    """
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    pattern = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

    class _Plain(logging.Formatter):
        """werkzeug 的启动提示带 ANSI 颜色，写进文件会变成乱码。"""

        def format(self, record: logging.LogRecord) -> str:
            return _ANSI.sub("", super().format(record))

    fh = logging.handlers.RotatingFileHandler(
        path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(_Plain(pattern))
    root.addHandler(fh)

    fmt = logging.Formatter(pattern)

    if sys.stderr is not None:      # pythonw 下没有 stderr，跳过
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    def _hook(exc_type, exc, tb) -> None:
        root.error("未捕获异常", exc_info=(exc_type, exc, tb))

    sys.excepthook = _hook

    def _thread_hook(args) -> None:
        root.error("线程未捕获异常: %s", getattr(args, "thread", None),
                   exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_hook


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="部署可视化 Web 控制台")
    p.add_argument("--host", help="监听地址，默认取 config.yaml 的 web.host（127.0.0.1）")
    p.add_argument("--port", type=int, help="端口，默认取 config.yaml 的 web.port（8770）")
    p.add_argument("--log", help="服务日志文件（含错误堆栈），建议放在固定目录，"
                                 "如 D:\\logs\\ai-console\\error.log")
    p.add_argument("--token", help="接口令牌；留空则取 web.access_token")
    p.add_argument("--cert", help="HTTPS 证书路径（PEM）；配合 --key")
    p.add_argument("--key", help="HTTPS 私钥路径（PEM）")
    p.add_argument("--self-signed", action="store_true",
                   help="自动生成自签证书并启用 HTTPS（浏览器会提示不受信任）")
    p.add_argument("--debug", action="store_true")
    args = p.parse_args(argv)
    if args.log:
        # 在 chdir 之前固化，避免相对路径被改到 HERE 下
        args.log = os.path.abspath(args.log)

    os.chdir(HERE)
    if args.log:
        _setup_error_log(args.log)
        logging.getLogger().info("服务日志: %s", args.log)

    try:
        cfg = core.load_config(DEFAULT_CONFIG)
        log_file = core.setup_logging((cfg.get("logs") or {}).get("dir", "logs"), False)
        core.log.setLevel(logging.DEBUG)
        core.log.info("Web 控制台启动，日志: %s", log_file)
    except core.DeployError as e:
        print(f"配置读取失败: {e}", file=sys.stderr)
        return e.code

    web_cfg = cfg.get("web") or {}
    host = args.host or str(web_cfg.get("host") or "127.0.0.1")
    port = int(args.port or web_cfg.get("port") or 8770)

    rc = _apply_auth(web_cfg, args.token)
    if rc != core.EXIT_OK:
        return rc

    public = not _is_loopback(host)
    if public and not AUTH_REQUIRED:
        if not bool(web_cfg.get("allow_insecure", False)):
            print("[x] 监听非本机地址，但没有任何鉴权配置，拒绝启动。\n"
                  "    请在 config.yaml 里设置：\n"
                  "      web:\n"
                  "        auth:\n"
                  "          username: \"admin\"\n"
                  "          password: \"改成你自己的密码\"\n"
                  "    或临时用 --token 指定令牌；确实不要鉴权时设 web.allow_insecure: true",
                  file=sys.stderr)
            return core.EXIT_CONFIG
        print("[!] 危险：对外监听且没有鉴权，任何能连到该端口的人都能在服务器B 上执行命令")

    # ---------- HTTPS ----------
    tls_cfg = web_cfg.get("tls") or {}
    cert = args.cert or str(tls_cfg.get("cert") or "")
    key = args.key or str(tls_cfg.get("key") or "")
    if args.self_signed and not (cert and key):
        cert = os.path.join(HERE, "_cert", "web.crt")
        key = os.path.join(HERE, "_cert", "web.key")
        if not (os.path.isfile(cert) and os.path.isfile(key)):
            names = ["localhost", "127.0.0.1"] + local_ips()
            ext = public_ip()
            if ext:
                names.append(ext)
            try:
                make_self_signed(cert, key, names)
                print(f"[i] 已生成自签证书: {cert}")
            except Exception as e:
                print(f"[x] 生成自签证书失败: {e}", file=sys.stderr)
                return core.EXIT_CONFIG
    if bool(cert) != bool(key):
        print("[x] --cert 与 --key 必须同时提供", file=sys.stderr)
        return core.EXIT_CONFIG
    use_tls = bool(cert and key)
    scheme = "https" if use_tls else "http"

    suffix = f"?token={ACCESS_TOKEN}" if ACCESS_TOKEN else ""
    print("=" * 62)
    print(f"  监听地址  : {host}:{port}  ({scheme})")
    print(f"  本机访问  : {scheme}://127.0.0.1:{port}/{suffix}")
    if public:
        for ip in local_ips():
            print(f"  局域网访问: {scheme}://{ip}:{port}/{suffix}")
        ext = public_ip()
        if ext:
            print(f"  公网 IP   : {ext}   （路由器需把 TCP {port} 映射到本机，公网才能访问）")
            print(f"  公网访问  : {scheme}://{ext}:{port}/{suffix}")
        print("  防火墙    : 若连不上，用管理员运行 open_firewall.bat 放行该端口")
    print(f"  配置文件  : {DEFAULT_CONFIG}")
    if args.log:
        print(f"  服务日志  : {args.log}")
    if AUTH_USER:
        print(f"  登录账号  : {AUTH_USER}（密码取自 web.auth.password，浏览器可记住）")
    if ACCESS_TOKEN:
        print(f"  接口令牌  : {ACCESS_TOKEN}")
    if not AUTH_REQUIRED:
        print("  鉴权      : 未启用（仅限本机或受信网络使用）")
    if public and not use_tls and AUTH_USER:
        print("  [!] 当前是 HTTP，密码与会话在公网上是明文传输；"
              "建议加 --self-signed 或走反向代理/隧道启用 HTTPS")
    print("  终端会在服务器B 上执行任意命令；公网暴露请用强密码")
    print("=" * 62)
    start_pkg_warmer()      # 后台预热包列表，首屏直接命中内存
    app.run(host=host, port=port, threaded=True, debug=args.debug, use_reloader=False,
            ssl_context=(cert, key) if use_tls else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
