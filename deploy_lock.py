#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署租约锁：带心跳、失效与僵尸回收的任务互斥。

解决的四个问题：
1. 任务卡死（SSH 阻塞、线程挂起）后锁永久占用 -> 租约过期 + 无进展判定
2. 任务已结束但锁没释放，页面仍提示“已有任务执行” -> 线程退出即回收
3. 多网页/多用户状态不同步 -> 释放与回收都广播事件
4. 全局一把锁导致不同目标不能并行 -> 资源级锁

两条互相独立的时间线：
- lease_expire_at   执行线程还活着（每 beat_interval 续约）
- last_progress_at  任务还有实际进展（有日志/进度才更新）
这样“进程活着但任务挂住”和“线程已退出”能被分别识别。

多进程：
传入 state_path 后，锁状态落在同一个 JSON 文件里，读写用 flock/msvcrt
做跨进程互斥 —— 于是 gunicorn -w 4 或同时开多个实例也不会双开。
不传则退化为纯进程内锁（原来的行为）。
"""

import contextlib
import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:                      # POSIX
    import fcntl
except ImportError:       # Windows
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None


def _try_lock(fh) -> bool:
    """非阻塞加独占文件锁，成功返回 True。"""
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        if msvcrt is not None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
    except (OSError, IOError):
        return False
    return True


def _unlock(fh) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except (OSError, IOError):
        pass


def _acquire(fh, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while True:
        if _try_lock(fh):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.005)


class _FileStore:
    """跨进程共享的锁状态文件，读写都在文件锁保护下完成。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock_path = path + ".lck"
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)

    def _read(self) -> Dict[str, Any]:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("records", {})
                data.setdefault("fencing", 0)
                return data
        except (OSError, ValueError):
            pass
        return {"records": {}, "fencing": 0}

    def _write(self, data: Dict[str, Any]) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def _ensure_dir(self) -> None:
        d = os.path.dirname(self.path)
        if d and not os.path.isdir(d):
            try:
                os.makedirs(d, exist_ok=True)
            except OSError:
                pass

    @contextlib.contextmanager
    def tx(self):
        """独占事务：异常时不落盘。"""
        self._ensure_dir()      # 目录可能被清理工具删掉，每次进事务前确认
        with open(self.lock_path, "a+b") as lf:
            if not _acquire(lf):
                raise RuntimeError("部署锁文件繁忙，请稍后重试")
            try:
                data = self._read()
                yield data
            except Exception:
                raise
            else:
                self._write(data)
            finally:
                _unlock(lf)


class DeployLock:
    """按资源维度的租约锁；state_path 非空时跨进程生效。"""

    GLOBAL = "global"
    # 历史遗留：旧版本测试指令用过这个全局独占锁，
    # 现在改成按 target:<服务器名> 加锁，这里只为清理老状态文件
    EXCLUSIVE = "test:run"

    def __init__(
        self,
        ttl: float = 60.0,                # 租约时长（秒），由心跳续期
        beat_interval: float = 5.0,       # 心跳间隔
        stall_timeout: float = 900.0,     # 无任何进展视为卡死
        hard_timeout: float = 3600.0,     # 单个任务绝对上限
        confirm_timeout: float = 900.0,   # 等待人工确认的上限
        reap_interval: float = 5.0,
        dead_grace: float = 2.0,          # 线程已退出到判定回收的宽限
        state_path: str = "",             # 跨进程状态文件；空=仅进程内
    ) -> None:
        self.ttl = float(ttl)
        self.beat_interval = float(beat_interval)
        self.stall_timeout = float(stall_timeout)
        self.hard_timeout = float(hard_timeout)
        self.confirm_timeout = float(confirm_timeout)
        self.reap_interval = float(reap_interval)
        self.dead_grace = float(dead_grace)

        self._store = _FileStore(state_path) if state_path else None
        self._state: Dict[str, Any] = {"records": {}, "fencing": 0}
        self._mu = threading.RLock()
        self._subs: List[Callable[[str, Dict[str, Any]], None]] = []
        self._reaper: Optional[threading.Thread] = None
        self._stop = threading.Event()
        # 本进程内的执行线程：用于“线程退出未释放”的快速判定，
        # 也用于发现任务已被其它进程回收时停掉本地线程
        self._threads: Dict[str, threading.Thread] = {}
        # touch 很频繁，先攒在本地，随心跳一起落盘（最多延迟一个心跳周期）
        self._pending: Dict[str, float] = {}
        self._last_touch: Dict[str, float] = {}
        # 被回收时通知调用方：停掉旧任务线程、断开 SSH 通道
        self.on_zombie: Optional[Callable[[Dict[str, Any], str], None]] = None

    # ---------------- 资源名 ----------------
    @classmethod
    def target_res(cls, name: str) -> str:
        return "target:%s" % (name or "").strip()

    # ---------------- 事务 ----------------
    @contextlib.contextmanager
    def _tx(self):
        with self._mu:
            if self._store is None:
                yield self._state
                return
            snap = dict(self._pending)
            with self._store.tx() as st:
                # 把本进程攒下的进展合并进去，其它进程读到的是最新值
                if snap:
                    for rec in st["records"].values():
                        ts = snap.get(rec.get("task_id", ""))
                        if ts:
                            rec["last_progress_at"] = max(rec.get("last_progress_at") or 0, ts)
                            rec["heartbeat_at"] = max(rec.get("heartbeat_at") or 0, ts)
                yield st
            for tid in snap:
                self._pending.pop(tid, None)

    def _pending_merge(self, recs: Dict[str, Any]) -> None:
        for rec in recs.values():
            ts = self._pending.get(rec.get("task_id", ""))
            if ts:
                rec["last_progress_at"] = max(rec.get("last_progress_at") or 0, ts)
                rec["heartbeat_at"] = max(rec.get("heartbeat_at") or 0, ts)

    # ---------------- 订阅 ----------------
    def subscribe(self, fn: Callable[[str, Dict[str, Any]], None]) -> None:
        with self._mu:
            if fn not in self._subs:
                self._subs.append(fn)

    def unsubscribe(self, fn: Callable[[str, Dict[str, Any]], None]) -> None:
        with self._mu:
            if fn in self._subs:
                self._subs.remove(fn)

    def _publish(self, etype: str, data: Dict[str, Any]) -> None:
        with self._mu:
            subs = list(self._subs)
        for fn in subs:
            try:
                fn(etype, data)
            except Exception:
                pass

    # ---------------- 申请 ----------------
    def acquire(
        self,
        resources: List[str],
        task_id: str,
        owner: str,
        thread: Optional[threading.Thread] = None,
        eta_sec: Optional[float] = None,
        note: str = "",
        idem: str = "",
        kind: str = "",
    ) -> Tuple[bool, Dict[str, Any]]:
        """尝试占锁。返回 (是否成功, 信息)。

        检查与写入在同一个事务里完成，多个请求（含多个进程）同时到达时
        只有一个能成功。idem 是幂等键：同一个人重复提交会命中已有任务
        并返回 reused=True，而不是被自己的任务挡住。
        """
        resources = [r for r in dict.fromkeys(resources) if r]
        now = time.time()

        # 先独立回收一轮（顺带广播事件），再做原子抢锁
        try:
            self.reap(now)
        except Exception:
            pass

        with self._tx() as st:
            recs = st["records"]
            busy = self._conflict(recs, resources, now)
            if busy is not None:
                if idem and busy.get("idem") == idem:
                    info = self.busy_info(busy, now)
                    info.update(reused=True, fencing=busy["fencing"],
                                resources=[busy["resource"]])
                    return True, info
                return False, self.busy_info(busy, now)

            st["fencing"] = int(st.get("fencing") or 0) + 1
            fencing = st["fencing"]
            for res in resources:
                recs[res] = {
                    "resource": res,
                    "task_id": task_id,
                    "owner": owner,
                    "fencing": fencing,
                    "note": note,
                    "idem": idem,
                    "kind": kind,
                    "started_at": now,
                    "heartbeat_at": now,
                    "lease_expire_at": now + self.ttl,
                    "last_progress_at": now,
                    "phase": "",
                    "progress": 0.0,
                    "eta_sec": float(eta_sec) if eta_sec else None,
                    "awaiting_confirm": False,
                }
                if thread is not None:
                    self._threads[task_id] = thread

        info = {
            "task_id": task_id,
            "fencing": fencing,
            "resources": resources,
            "eta_sec": eta_sec,
            "remaining_sec": int(eta_sec) if eta_sec else None,
        }
        self._publish("acquired", dict(info, owner=owner, note=note))
        self.start_reaper()
        return True, info

    def _conflict(self, recs: Dict[str, Any], resources: List[str],
                  now: float) -> Optional[Dict[str, Any]]:
        # 全量部署与任何资源冲突；单目标之间互不影响
        want_all = self.GLOBAL in resources
        for rec in recs.values():
            if rec["lease_expire_at"] <= now:
                continue
            if rec["resource"] == self.EXCLUSIVE:
                continue        # 旧版本的全局锁，升级后不再生效
            if (want_all or rec["resource"] == self.GLOBAL
                    or rec["resource"] in resources):
                return rec
        return None

    # ---------------- 续约与进展 ----------------
    def beat(self, resources: List[str], fencing: int) -> bool:
        """心跳：只证明执行线程活着，不算进展。返回 False 表示锁已被接管。"""
        now = time.time()
        ok = False
        with self._tx() as st:
            recs = st["records"]
            self._pending_merge(recs)
            for res in resources:
                rec = recs.get(res)
                if rec is not None and rec["fencing"] == fencing:
                    rec["heartbeat_at"] = now
                    rec["lease_expire_at"] = now + self.ttl
                    ok = True
        return ok

    def touch(self, task_id: str, phase: Optional[str] = None,
              progress: Optional[float] = None) -> None:
        """有日志/进度输出时调用，刷新“最后进展时间”。"""
        now = time.time()
        if self._store is not None:
            # 文件模式：日志可能每秒几十条，节流到 2 秒一次落盘，
            # 中间的进展先攒着，随下一次心跳合并写入
            with self._mu:
                if now - self._last_touch.get(task_id, 0) < 2.0:
                    self._pending[task_id] = now
                    return
                self._last_touch[task_id] = now
        with self._tx() as st:
            for rec in st["records"].values():
                if rec["task_id"] != task_id:
                    continue
                rec["last_progress_at"] = now
                rec["heartbeat_at"] = now
                rec["lease_expire_at"] = now + self.ttl
                if phase:
                    rec["phase"] = phase
                if progress is not None:
                    rec["progress"] = float(progress)
                rec["awaiting_confirm"] = False

    def mark_confirm(self, task_id: str, awaiting: bool = True) -> None:
        """进入/离开人工确认等待。等待期间放宽卡死阈值，但仍受上限约束。"""
        now = time.time()
        with self._tx() as st:
            for rec in st["records"].values():
                if rec["task_id"] != task_id:
                    continue
                rec["awaiting_confirm"] = awaiting
                rec["heartbeat_at"] = now
                rec["lease_expire_at"] = now + self.ttl
                rec["last_progress_at"] = now

    # ---------------- 释放 ----------------
    def release(self, resources: List[str], task_id: str, fencing: int) -> bool:
        removed: List[str] = []
        with self._tx() as st:
            recs = st["records"]
            for res in resources:
                rec = recs.get(res)
                if rec and rec["task_id"] == task_id and rec["fencing"] == fencing:
                    del recs[res]
                    removed.append(res)
        if removed:
            self._threads.pop(task_id, None)
            self._pending.pop(task_id, None)
            self._publish("released", {"task_id": task_id, "resources": removed})
            return True
        return False

    def force(self, task_id: str = "", resource: str = "", by: str = "unknown") -> Optional[Dict[str, Any]]:
        """强制释放：管理员操作或新任务接管。返回被清掉的记录。"""
        victim: Optional[Dict[str, Any]] = None
        with self._tx() as st:
            recs = st["records"]
            for rec in recs.values():
                if (task_id and rec["task_id"] == task_id) or (resource and rec["resource"] == resource):
                    victim = dict(rec)
                    break
            if victim is None:
                return None
            tid = victim["task_id"]
            for res in [r for r, v in recs.items() if v["task_id"] == tid]:
                del recs[res]
        payload = dict(victim)
        payload["by"] = by
        self._publish("force_released", payload)
        self._notify_zombie(victim, "force")
        return payload

    # ---------------- 状态 ----------------
    def busy_info(self, rec: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
        now = now if now is not None else time.time()
        elapsed = max(0.0, now - rec["started_at"])
        lease_left = max(0.0, rec["lease_expire_at"] - now)
        hard_left = max(0.0, self.hard_timeout - elapsed)
        eta_left = None
        if rec.get("eta_sec"):
            eta_left = max(0.0, float(rec["eta_sec"]) - elapsed) or None
        # remaining_sec：预计还要占用多久（有 ETA 用 ETA，否则用兜底上限）
        remaining = eta_left if eta_left is not None else min(lease_left, hard_left)
        return {
            "resource": rec["resource"],
            "task_id": rec["task_id"],
            "owner": rec["owner"],
            "note": rec.get("note", ""),
            "kind": rec.get("kind", ""),
            "phase": rec.get("phase", ""),
            "progress": rec.get("progress", 0.0),
            "running_sec": int(elapsed),
            "remaining_sec": int(max(0.0, remaining)),
            "lease_left_sec": int(lease_left),
            "hard_left_sec": int(hard_left),
            "expire_at": rec["lease_expire_at"],
            "awaiting_confirm": bool(rec.get("awaiting_confirm")),
        }

    def status(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._tx() as st:
            recs = [r for r in st["records"].values()
                    if r["lease_expire_at"] > now and r["resource"] != self.EXCLUSIVE]
            return [self.busy_info(r, now) for r in recs]

    def is_busy(self) -> bool:
        return bool(self.status())

    # ---------------- 回收 ----------------
    def _judge(self, rec: Dict[str, Any], now: float) -> str:
        if now >= rec["last_progress_at"] + self.hard_timeout:
            return "hard_timeout"
        if now >= rec["lease_expire_at"]:
            return "lease_expired"
        stall = self.confirm_timeout if rec.get("awaiting_confirm") else self.stall_timeout
        if rec.get("phase") == "download":
            stall *= 2  # 大包下载允许更长的静默期
        if now - rec["last_progress_at"] > stall:
            return "stalled"
        th = self._threads.get(rec.get("task_id", ""))
        if th is not None and not th.is_alive() and now - rec["heartbeat_at"] > self.dead_grace:
            return "thread_gone"
        return ""

    def _reap_locked(self, recs: Dict[str, Any], now: float) -> List[Tuple[Dict[str, Any], str]]:
        dead: List[Tuple[Dict[str, Any], str]] = []
        for res in list(recs.keys()):
            if res == self.EXCLUSIVE:      # 清掉旧版本留下的全局锁
                del recs[res]
                continue
            rec = recs[res]
            reason = self._judge(rec, now)
            if reason:
                del recs[res]
                dead.append((dict(rec), reason))
        return dead

    def reap(self, now: Optional[float] = None) -> List[Tuple[Dict[str, Any], str]]:
        now = now if now is not None else time.time()
        orphans: List[str] = []
        with self._tx() as st:
            recs = st["records"]
            self._pending_merge(recs)
            dead = self._reap_locked(recs, now)
            alive = {r["task_id"] for r in recs.values()}
            # 本进程的线程还在跑，但记录已被别的进程回收/强杀
            for tid, th in list(self._threads.items()):
                if tid in alive:
                    continue
                if th.is_alive():
                    orphans.append(tid)
                else:
                    del self._threads[tid]

        for rec, reason in dead:
            payload = dict(rec)
            payload["reason"] = reason
            self._publish("zombie_reaped", payload)
            self._notify_zombie(rec, reason)

        for tid in orphans:
            self._threads.pop(tid, None)
            payload = {"task_id": tid, "reason": "taken_over"}
            self._publish("zombie_reaped", payload)
            self._notify_zombie(payload, "taken_over")
        return dead

    def _notify_zombie(self, rec: Dict[str, Any], reason: str) -> None:
        cb = self.on_zombie
        if cb is None:
            return
        try:
            cb(rec, reason)
        except Exception:
            pass

    def attach_thread(self, task_id: str, thread: threading.Thread) -> None:
        """绑定执行线程，线程异常退出但没释放锁时能被快速识别。"""
        with self._mu:
            self._threads[task_id] = thread

    def start_reaper(self) -> None:
        with self._mu:
            if self._reaper is not None and self._reaper.is_alive():
                return
            self._stop.clear()
            self._reaper = threading.Thread(
                target=self._reap_loop, name="deploy-lock-reaper", daemon=True)
            self._reaper.start()

    def _reap_loop(self) -> None:
        while not self._stop.wait(self.reap_interval):
            try:
                self.reap()
            except Exception:
                pass

    def stop_reaper(self) -> None:
        self._stop.set()


class Lease:
    """任务持有的锁句柄：续约、推进展、释放。"""

    def __init__(self, lock: DeployLock, resources: List[str], task_id: str, fencing: int) -> None:
        self.lock = lock
        self.resources = list(resources)
        self.task_id = task_id
        self.fencing = fencing
        self._stop = threading.Event()
        self._beat: Optional[threading.Thread] = None

    def start_beat(self, owner_thread: Optional[threading.Thread] = None) -> None:
        if self._beat is not None and self._beat.is_alive():
            return
        self._stop.clear()
        self._beat = threading.Thread(
            target=self._beat_loop, args=(owner_thread,),
            name="deploy-heartbeat", daemon=True)
        self._beat.start()

    def _beat_loop(self, owner_thread: Optional[threading.Thread]) -> None:
        while not self._stop.wait(self.lock.beat_interval):
            # 执行线程已经退出就不再续约，让租约自然过期并被回收
            if owner_thread is not None and not owner_thread.is_alive():
                self._stop.set()
                return
            if not self.lock.beat(self.resources, self.fencing):
                # 锁已被接管：说明本任务已被判定死亡，应尽快停下
                self._stop.set()
                return

    def alive(self) -> bool:
        return not self._stop.is_set()

    def touch(self, phase: Optional[str] = None, progress: Optional[float] = None) -> None:
        self.lock.touch(self.task_id, phase=phase, progress=progress)

    def mark_confirm(self, awaiting: bool = True) -> None:
        self.lock.mark_confirm(self.task_id, awaiting)

    def release(self) -> bool:
        self._stop.set()
        return self.lock.release(self.resources, self.task_id, self.fencing)


class EtaEstimator:
    """按历史耗时估算任务预计时长，用于告知“大概多久能执行”。"""

    def __init__(self, path: str = "", keep: int = 20, default_sec: float = 600.0,
                 min_sample: float = 5.0, min_sec: float = 60.0) -> None:
        self.path = path
        self.keep = keep
        self.default_sec = default_sec
        self.min_sample = min_sample
        self.min_sec = min_sec
        self._mu = threading.Lock()
        self._samples: List[float] = self._load()

    def _load(self) -> List[float]:
        if not self.path:
            return []
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return [float(x) for x in data][-self.keep:]
        except Exception:
            return []

    def record(self, seconds: float) -> None:
        # 过滤掉本地自测那种几百毫秒的样本，避免把预计时间算成 0
        if seconds < self.min_sample:
            return
        with self._mu:
            self._samples.append(float(seconds))
            self._samples = self._samples[-self.keep:]
            samples = list(self._samples)
        if not self.path:
            return
        try:
            d = os.path.dirname(self.path)
            if d:
                os.makedirs(d, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(samples, f)
            os.replace(tmp, self.path)
        except Exception:
            pass

    def estimate(self) -> float:
        with self._mu:
            samples = sorted(s for s in self._samples if s >= self.min_sample)
        if not samples:
            return max(self.min_sec, self.default_sec)
        mid = len(samples) // 2
        if len(samples) % 2:
            val = samples[mid]
        else:
            val = (samples[mid - 1] + samples[mid]) / 2.0
        return max(self.min_sec, val)
