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
"""

import argparse
import codecs
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import posixpath
import queue
import re
import secrets
import shlex
import socket
import sys
import threading
import time
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

import deploy_ai as core
import deploy_lock
from flask import Flask, Response, jsonify, redirect, request, send_from_directory
from markupsafe import escape

HERE = os.path.dirname(os.path.abspath(__file__))
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
WEB_DIR = os.path.join(HERE, "web")
# 允许用 DEPLOY_CONFIG 指向别的配置文件（自测 / 多环境切换）
DEFAULT_CONFIG = os.environ.get("DEPLOY_CONFIG") or os.path.join(HERE, "config.yaml")

app = Flask(__name__, static_folder=None)
TASKS: Dict[str, "Task"] = {}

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

    def since(self, seq: int) -> List[dict]:
        with self.lock:
            return [e for e in self._events if e["seq"] > seq]

    def wait_since(self, seq: int, timeout: float = 15.0) -> List[dict]:
        """阻塞等到有新事件（或超时），返回 seq 之后的所有事件。

        比「每 0.2s 轮询一次」快得多：输出一到就推给浏览器。
        """
        with self._cond:
            evs = [e for e in self._events if e["seq"] > seq]
            if evs or self.done:
                return evs
            self._cond.wait(timeout)
            return [e for e in self._events if e["seq"] > seq]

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
                        task.emit("out", text=buf)
                        buf = ""
                elif len(buf) > 128:
                    # 留一小截，避免把标记的前半段先发给浏览器
                    cut = len(buf) - 128
                    task.emit("out", text=buf[:cut])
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
_PKG_CACHE: Dict[str, Any] = {"at": 0.0, "items": []}
_PKG_TTL = 15.0


def list_packages(force: bool = False) -> List[dict]:
    now = time.time()
    if not force and _PKG_CACHE["items"] and now - _PKG_CACHE["at"] < _PKG_TTL:
        return _PKG_CACHE["items"]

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
        files = tr.walk_files(C, depth)
    finally:
        tr.close()

    items = []
    for rel, ap, size in files:
        items.append({
            "name": posixpath.basename(rel),
            "rel": rel,
            "path": ap,
            "size": size,
            "is_tar": core.is_tar_name(rel),
        })
    items.sort(key=lambda x: (-x["size"], x["name"]))
    _PKG_CACHE.update(at=now, items=items)
    return items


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
    force = request.args.get("refresh") == "1"
    kw = (request.args.get("kw") or "").strip().lower()
    try:
        items = list_packages(force=force)
    except core.DeployError as e:
        return jsonify(ok=False, error=str(e), code=e.code), 200
    if kw:
        items = [i for i in items if kw in i["name"].lower() or kw in i["rel"].lower()]
    return jsonify(ok=True, items=items[:300], total=len(items))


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
    TASKS[task.id] = task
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
    """当前占用的部署锁 + 预计时长，供多网页同步按钮状态。"""
    return jsonify(ok=True, busy=DEPLOY_LOCK.status(),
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
    return jsonify(ok=True, path=want, base=term.base, cwd=term.cwd,
                   target=term.name, items=entries)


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
    app.run(host=host, port=port, threaded=True, debug=args.debug, use_reloader=False,
            ssl_context=(cert, key) if use_tls else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
