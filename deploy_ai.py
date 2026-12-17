#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
deploy_ai.py —— 从源服务器拉取产物，分发到一个或多个目标服务器

用法:
    python deploy_ai.py                       # 交互式输入包名
    python deploy_ai.py ai_pkg_20261107       # 只给主名，自动补 .tar.gz/.tar/.tgz
    python deploy_ai.py ai_pkg.tar.gz -y      # 跳过确认
    python deploy_ai.py ai_pkg --dry-run      # 只打印计划，不动服务器
    python deploy_ai.py ai_pkg --config other.yaml

流程:
    预检 -> 匹配 -> 下载到本地 -> 安全解压 -> 进入 sorting_algorithm/
    -> 定位 AI/ 与 lib/libai_service.so
    -> 打印清单确认 -> 上传临时区 -> sha256 校验 -> 备份旧文件 -> 切换 -> 清理备份 -> 报告

退出码:
    0 成功 / 1 未匹配 / 2 连接失败 / 3 解压失败 / 4 权限不足
    5 校验失败 / 6 已回滚 / 7 配置或参数错误
"""

import argparse
import datetime
import difflib
import email.utils
import fnmatch
import hashlib
import hmac
import logging
import os
import posixpath
import re
import shlex
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Tuple

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

try:
    import paramiko
except ImportError:  # pragma: no cover
    paramiko = None

try:
    import ftplib
except ImportError:  # pragma: no cover
    ftplib = None


# ============================================================
# 常量
# ============================================================
EXIT_OK = 0
EXIT_NOMATCH = 1
EXIT_CONNECT = 2
EXIT_EXTRACT = 3
EXIT_PERM = 4
EXIT_VERIFY = 5
EXIT_ROLLBACK = 6
EXIT_CONFIG = 7

log = logging.getLogger("deploy")


class DeployError(Exception):
    """带退出码的业务异常"""

    def __init__(self, msg: str, code: int = EXIT_CONFIG, detail: str = ""):
        super().__init__(msg)
        self.code = code
        self.detail = detail


# ============================================================
# 工具函数
# ============================================================
def human_size(n: Optional[int]) -> str:
    if n is None:
        return "-"
    units = ["B", "KB", "MB", "GB", "TB"]
    v = float(n)
    for u in units:
        if v < 1024 or u == units[-1]:
            return f"{v:.1f}{u}" if u != "B" else f"{int(v)}B"
        v /= 1024
    return f"{v:.1f}TB"


def ts_now() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


_BAK_TS_RE = re.compile(r"\.bak\.(\d{8})_?(\d{6})")


def bak_tag(tag: str) -> str:
    """备份名的时间戳统一成 14 位数字，例如 20261124205054。"""
    return str(tag).replace("_", "")


def bak_timestamp(name: str) -> Optional[float]:
    """从 xxx.bak.<时间戳> 里解析出时间，兼容旧的 YYYYMMDD_HHMMSS。

    链式名字（A.bak.1.bak.2）取最后一个，也就是最近一次备份的时间。
    """
    hits = _BAK_TS_RE.findall(name)
    if not hits:
        return None
    day, clock = hits[-1]
    try:
        return time.mktime(time.strptime(day + clock, "%Y%m%d%H%M%S"))
    except ValueError:
        return None


def guard_path(p: str, what: str = "路径") -> str:
    """拒绝明显危险的删除 / 覆盖目标，防止配置写错把根目录干掉。"""
    norm = str(p).replace("\\", "/").rstrip("/")
    parts = PurePosixPath(norm).parts
    if not norm or len(parts) < 2:
        raise DeployError(f"{what}不合法，拒绝操作: {p!r}", EXIT_CONFIG)
    if re.fullmatch(r"[A-Za-z]:", norm):
        raise DeployError(f"{what}是盘符根目录，拒绝操作: {p!r}", EXIT_CONFIG)
    return norm


def sha256_file(path: str, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(chunk), b""):
            h.update(blk)
    return h.hexdigest()


def setup_logging(log_dir: str, verbose: bool) -> str:
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, f"deploy_{ts_now()}.log")
    log.setLevel(logging.DEBUG)
    log.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.DEBUG if verbose else logging.INFO)
    ch.setFormatter(fmt)
    log.addHandler(ch)

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(fh)
    return log_file


# ============================================================
# 传输层抽象：sftp / ftp / s3 / local
# ============================================================
# 进度回调：(已完成字节, 总字节)，Web 界面用来画进度条
ProgressCB = Callable[[int, int], None]


class Transport:
    name = "base"

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def exists(self, p: str) -> bool:
        raise NotImplementedError

    def isdir(self, p: str) -> bool:
        raise NotImplementedError

    def size(self, p: str) -> int:
        raise NotImplementedError

    def mtime(self, p: str) -> float:
        raise NotImplementedError

    def listdir(self, p: str) -> List[Tuple[str, bool]]:
        raise NotImplementedError

    def listdir_attr(self, p: str) -> List[Tuple[str, bool, int]]:
        """返回 [(名字, 是否目录, 字节数)]；目录的字节数给 -1。

        默认实现会逐个 stat，比较慢；SFTP / FTP / local 都覆写成一次往返。
        """
        out: List[Tuple[str, bool, int]] = []
        for name, is_dir in self.listdir(p):
            size = -1
            if not is_dir:
                try:
                    size = int(self.size(posixpath.join(p, name)))
                except Exception:
                    size = -1
            out.append((name, is_dir, size))
        return out

    def keepalive(self, seconds: int = 30) -> None:
        """连接的保活心跳；默认无操作，SSH 会覆写。"""
        return None

    def walk_files(self, root: str, depth: int = 1) -> List[Tuple[str, str, int]]:
        """返回 [(相对路径, 绝对路径, 字节数)]，只含普通文件。"""
        out: List[Tuple[str, str, int]] = []
        queue: List[Tuple[str, str, int]] = [(root, "", 0)]
        while queue:
            cur, rel, lvl = queue.pop(0)
            try:
                entries = self.listdir(cur)
            except PermissionError:
                raise DeployError(f"目录无读权限: {cur}", EXIT_PERM)
            for name, is_dir in entries:
                ap = posixpath.join(cur, name)
                rp = posixpath.join(rel, name) if rel else name
                if is_dir:
                    if lvl < depth:
                        queue.append((ap, rp, lvl + 1))
                else:
                    try:
                        out.append((rp, ap, self.size(ap)))
                    except OSError:
                        out.append((rp, ap, -1))
        return out

    def walk_files_meta(self, root: str, depth: int = 1) -> List[Tuple[str, str, int, float]]:
        """带修改时间的递归列举：[(相对路径, 绝对路径, 字节数, mtime)]。

        默认实现逐个 mtime()，对 S3/SFTP 偏慢；这几类都覆写成
        「一次列举就带时间」，不额外发请求。
        """
        out: List[Tuple[str, str, int, float]] = []
        for rel, ap, size in self.walk_files(root, depth):
            try:
                mt = float(self.mtime(ap))
            except Exception:
                mt = 0.0
            out.append((rel, ap, size, mt))
        return out

    def makedirs(self, p: str) -> None:
        raise NotImplementedError

    def put(self, local: str, remote: str,
            progress: Optional["ProgressCB"] = None) -> None:
        raise NotImplementedError

    def get(self, remote: str, local: str,
            progress: Optional["ProgressCB"] = None) -> None:
        raise NotImplementedError

    def remove(self, p: str) -> None:
        raise NotImplementedError

    def rename(self, src: str, dst: str) -> None:
        raise NotImplementedError

    def run(self, cmd: str, timeout: int = 600) -> Tuple[int, str, str]:
        raise NotImplementedError

    def sha256_many(self, paths: List[str]) -> Dict[str, Optional[str]]:
        raise NotImplementedError

    def free_space(self, p: str) -> Optional[int]:
        """返回所在分区剩余字节数，取不到返回 None。"""
        try:
            rc, out, _ = self.run(f"df -Pk {shlex.quote(p)} 2>/dev/null | tail -1")
            if rc == 0 and out.split():
                return int(out.split()[3]) * 1024
        except Exception:
            return None
        return None


class SFTPTransport(Transport):
    name = "sftp"

    def __init__(self, cfg: dict, sudo: bool = False, timeout: int = 20):
        self.cfg = cfg or {}
        self.sudo = sudo
        self.timeout = timeout
        self._cli = None
        self._sftp = None
        self._sha_warned = False

    # ---------- 连接 ----------
    def connect(self) -> None:
        if paramiko is None:
            raise DeployError("缺少 paramiko，请执行: python -m pip install paramiko", EXIT_CONFIG)

        host = self.cfg.get("host")
        if not host:
            raise DeployError("server 配置缺少 host", EXIT_CONFIG)
        user = self.cfg.get("user")
        port = int(self.cfg.get("port", 22))
        pwd = self.cfg.get("password") or None
        keyf = self.cfg.get("key_file") or None

        cli = paramiko.SSHClient()
        cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kw = dict(
            hostname=host,
            port=port,
            username=user,
            timeout=self.timeout,
            banner_timeout=self.timeout,
            auth_timeout=self.timeout,
            allow_agent=True,
            look_for_keys=pwd is None,
        )
        if pwd:
            kw["password"] = pwd
        if keyf and os.path.isfile(os.path.expanduser(keyf)):
            kw["key_filename"] = os.path.expanduser(keyf)

        try:
            cli.connect(**kw)
        except paramiko.AuthenticationException as e:
            raise DeployError(f"认证失败 {user}@{host}:{port}", EXIT_PERM, str(e))
        except Exception as e:
            raise DeployError(f"无法连接 {user}@{host}:{port}", EXIT_CONNECT, str(e))

        self._cli = cli
        try:
            self._sftp = cli.open_sftp()
        except Exception as e:
            raise DeployError(f"SFTP 子系统不可用 {host}", EXIT_CONNECT, str(e))

    def close(self) -> None:
        for obj in (self._sftp, self._cli):
            try:
                obj and obj.close()
            except Exception:
                pass
        self._sftp = self._cli = None

    # ---------- 基础操作 ----------
    def exists(self, p: str) -> bool:
        try:
            self._sftp.stat(p)
            return True
        except IOError:
            return False

    def isdir(self, p: str) -> bool:
        try:
            return stat.S_ISDIR(self._sftp.stat(p).st_mode)
        except IOError:
            return False

    def size(self, p: str) -> int:
        return int(self._sftp.stat(p).st_size)

    def mtime(self, p: str) -> float:
        return float(self._sftp.stat(p).st_mtime)

    def listdir(self, p: str) -> List[Tuple[str, bool]]:
        try:
            return [(a.filename, stat.S_ISDIR(a.st_mode)) for a in self._sftp.listdir_attr(p)]
        except PermissionError as e:
            raise DeployError(f"目录无读权限: {p}", EXIT_PERM, str(e))
        except IOError as e:
            raise DeployError(f"目录不可访问: {p}", EXIT_CONNECT, str(e))

    def listdir_attr(self, p: str) -> List[Tuple[str, bool, int]]:
        """listdir_attr 本身带 size / mode，一次往返即可，别再逐个 stat。"""
        try:
            out: List[Tuple[str, bool, int]] = []
            for a in self._sftp.listdir_attr(p):
                is_dir = stat.S_ISDIR(a.st_mode or 0)
                out.append((a.filename, is_dir, -1 if is_dir else int(a.st_size or 0)))
            return out
        except PermissionError as e:
            raise DeployError(f"目录无读权限: {p}", EXIT_PERM, str(e))
        except IOError as e:
            raise DeployError(f"目录不可访问: {p}", EXIT_CONNECT, str(e))

    def walk_files_meta(self, root: str, depth: int = 1) -> List[Tuple[str, str, int, float]]:
        """listdir_attr 一次往返就带 size/mtime，避免逐文件 stat（原来每个文件 2 次往返）。"""
        out: List[Tuple[str, str, int, float]] = []
        queue: List[Tuple[str, str, int]] = [(root, "", 0)]
        while queue:
            cur, rel, lvl = queue.pop(0)
            try:
                attrs = self._sftp.listdir_attr(cur)
            except PermissionError as e:
                raise DeployError(f"目录无读权限: {cur}", EXIT_PERM, str(e))
            except IOError as e:
                raise DeployError(f"目录不可访问: {cur}", EXIT_CONNECT, str(e))
            for a in attrs:
                is_dir = stat.S_ISDIR(a.st_mode or 0)
                ap = posixpath.join(cur, a.filename)
                rp = posixpath.join(rel, a.filename) if rel else a.filename
                if is_dir:
                    if lvl < depth:
                        queue.append((ap, rp, lvl + 1))
                else:
                    out.append((rp, ap, int(a.st_size or 0), float(a.st_mtime or 0)))
        return out

    def keepalive(self, seconds: int = 30) -> None:
        """长连接心跳，避免终端空闲几分钟后再敲命令要重连。"""
        if self._cli is None:
            return
        try:
            self._cli.get_transport().set_keepalive(int(seconds))
        except Exception:
            pass

    def makedirs(self, p: str) -> None:
        parts, cur = [], ""
        for seg in p.strip("/").split("/"):
            parts.append(seg)
        for seg in parts:
            cur = cur + "/" + seg
            if not seg:
                continue
            try:
                self._sftp.stat(cur)
            except IOError:
                try:
                    self._sftp.mkdir(cur)
                except PermissionError as e:
                    raise DeployError(f"创建目录权限不足: {cur}", EXIT_PERM, str(e))
                except IOError as e:
                    # 并发创建已存在则忽略
                    if not self.isdir(cur):
                        raise DeployError(f"创建目录失败: {cur}", EXIT_PERM, str(e))

    def _progress(self, label: str, hook: Optional[ProgressCB] = None):
        last = [0]

        def cb(done, total):
            if total <= 0:
                return
            pct = int(done * 100 / total)
            if hook is not None:
                hook(int(done), int(total))
            if pct >= last[0] + 20 or pct == 100:
                last[0] = pct
                log.debug("    %s %3d%% (%s/%s)", label, pct, human_size(done), human_size(total))

        return cb

    def put(self, local: str, remote: str,
            progress: Optional[ProgressCB] = None) -> None:
        cb = self._progress(os.path.basename(local), progress)
        for attempt in range(1, 4):
            try:
                self._sftp.put(local, remote, callback=cb)
                return
            except PermissionError as e:
                raise DeployError(f"上传权限不足: {remote}", EXIT_PERM, str(e))
            except Exception as e:
                if attempt >= 3:
                    raise DeployError(f"上传失败: {local} -> {remote}", EXIT_CONNECT, str(e))
                log.warning("上传中断，第 %d 次重试: %s", attempt, e)
                time.sleep(1.5 * attempt)

    def get(self, remote: str, local: str,
            progress: Optional[ProgressCB] = None) -> None:
        cb = self._progress(os.path.basename(remote), progress)
        for attempt in range(1, 4):
            try:
                self._sftp.get(remote, local, callback=cb)
                return
            except PermissionError as e:
                raise DeployError(f"下载权限不足: {remote}", EXIT_PERM, str(e))
            except Exception as e:
                if attempt >= 3:
                    raise DeployError(f"下载失败: {remote}", EXIT_CONNECT, str(e))
                log.warning("下载中断，第 %d 次重试: %s", attempt, e)
                time.sleep(1.5 * attempt)

    def open_exec(self, cmd: str, combine_stderr: bool = True):
        """开一个 SSH 会话执行命令，返回 channel 供调用方流式读取输出。"""
        if self._cli is None:
            raise DeployError("SSH 连接未建立", EXIT_CONNECT)
        chan = self._cli.get_transport().open_session()
        chan.settimeout(None)
        if combine_stderr:
            chan.set_combine_stderr(True)
        chan.exec_command(cmd)
        return chan

    def remove(self, p: str) -> None:
        guard_path(p, "删除目标")
        rc, out, err = self.run(f"rm -rf -- {shlex.quote(p)}")
        if rc != 0:
            raise DeployError(f"删除失败: {p}", EXIT_PERM, err.strip())

    def rename(self, src: str, dst: str) -> None:
        if self.exists(dst):
            self.remove(dst)
        # 不需要 root 时优先走 SFTP rename，不依赖远端 shell / sudo
        if not self.sudo:
            try:
                fn = getattr(self._sftp, "posix_rename", None) or self._sftp.rename
                fn(src, dst)
                return
            except Exception as e:
                log.debug("SFTP rename 失败，改用 mv: %s", e)
        rc, out, err = self.run(f"mv -f -- {shlex.quote(src)} {shlex.quote(dst)}")
        if rc != 0:
            raise DeployError(
                f"重命名失败: {src} -> {dst}", EXIT_PERM, err.strip() or out.strip()
            )

    def _exec(self, full_cmd: str, timeout: int = 600) -> Tuple[int, str, str]:
        if self._cli is None:
            raise DeployError("SSH 连接未建立", EXIT_CONNECT)
        try:
            _stdin, stdout, stderr = self._cli.exec_command(full_cmd, timeout=timeout)
            out = stdout.read().decode("utf-8", "replace")
            err = stderr.read().decode("utf-8", "replace")
            rc = stdout.channel.recv_exit_status()
            return rc, out, err
        except Exception as e:
            raise DeployError(f"远端命令执行失败: {full_cmd}", EXIT_CONNECT, str(e))

    def sudo_ok(self) -> bool:
        """sudo -n（免密）是否真的可用。"""
        if not self.sudo:
            return True
        try:
            rc, _out, _err = self._exec("sudo -n true", timeout=30)
            return rc == 0
        except DeployError:
            return False

    def run(self, cmd: str, timeout: int = 600) -> Tuple[int, str, str]:
        full = f"sudo -n {cmd}" if self.sudo else cmd
        return self._exec(full, timeout)

    def sha256_many(self, paths: List[str]) -> Dict[str, Optional[str]]:
        res: Dict[str, Optional[str]] = {}
        for i in range(0, len(paths), 40):
            batch = paths[i:i + 40]
            cmd = "sha256sum -- " + " ".join(shlex.quote(p) for p in batch)
            try:
                rc, out, err = self.run(cmd, timeout=1800)
            except DeployError:
                rc, out, err = 1, "", "exec failed"
            if rc != 0:
                if not self._sha_warned:
                    log.warning("远端 sha256sum 不可用（已降级为大小校验）: %s", err.strip()[:160])
                    self._sha_warned = True
                for p in batch:
                    res[p] = None
                continue
            for line in out.splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2:
                    res[parts[1].strip()] = parts[0].strip()
        return res


class FTPTransport(Transport):
    """标准 FTP（明文）传输层，用于只提供 FTP 服务的源服务器。

    只做只读操作：列目录 / 取文件大小 / 下载。写入、删除、执行命令
    一律拒绝，避免在 FTP 服务器上造成误操作。
    """

    name = "ftp"

    def __init__(self, cfg: dict, timeout: int = 20):
        self.cfg = cfg or {}
        self.timeout = timeout
        self._ftp = None

    # ---------- 连接 ----------
    def connect(self) -> None:
        if ftplib is None:
            raise DeployError("缺少 ftplib", EXIT_CONFIG)

        host = self.cfg.get("host")
        if not host:
            raise DeployError("server 配置缺少 host", EXIT_CONFIG)
        user = self.cfg.get("user") or "anonymous"
        pwd = self.cfg.get("password") or ""
        port = int(self.cfg.get("port", 21))
        passive = bool(self.cfg.get("passive", True))

        ftp = ftplib.FTP()
        try:
            ftp.encoding = self.cfg.get("encoding") or "utf-8"
        except Exception:
            pass
        try:
            ftp.connect(host, port, timeout=self.timeout)
        except Exception as e:
            raise DeployError(f"无法连接 {host}:{port} (FTP)", EXIT_CONNECT, str(e))
        try:
            ftp.login(user, pwd)
        except ftplib.error_perm as e:
            ftp.close()
            raise DeployError(f"FTP 认证失败 {user}@{host}:{port}", EXIT_PERM, str(e))
        except Exception as e:
            ftp.close()
            raise DeployError(f"FTP 登录失败 {user}@{host}:{port}", EXIT_CONNECT, str(e))
        try:
            ftp.set_pasv(passive)
            ftp.voidcmd("TYPE I")  # 二进制模式，避免下载后被转换行尾
        except Exception as e:
            ftp.close()
            raise DeployError(f"FTP 初始化失败 {host}", EXIT_CONNECT, str(e))
        self._ftp = ftp

    def close(self) -> None:
        try:
            if self._ftp is not None:
                try:
                    self._ftp.quit()
                except Exception:
                    self._ftp.close()
        except Exception:
            pass
        self._ftp = None

    def _f(self):
        if self._ftp is None:
            raise DeployError("FTP 连接未建立", EXIT_CONNECT)
        return self._ftp

    @staticmethod
    def _norm(p: str) -> str:
        return str(p).replace("\\", "/")

    # ---------- 基础操作 ----------
    def exists(self, p: str) -> bool:
        try:
            self._f().size(self._norm(p))
            return True
        except ftplib.error_perm:
            pass
        except Exception:
            pass
        # 兼容不支持 SIZE 的服务器
        try:
            cwd = self._f().pwd()
            self._f().cwd(self._norm(p))
            self._f().cwd(cwd)
            return True
        except Exception:
            return False

    def isdir(self, p: str) -> bool:
        try:
            cwd = self._f().pwd()
            self._f().cwd(self._norm(p))
            self._f().cwd(cwd)
            return True
        except Exception:
            return False

    def size(self, p: str) -> int:
        return int(self._f().size(self._norm(p)))

    def _mlsd(self, p: str) -> Optional[List[Tuple[str, bool, int]]]:
        try:
            entries = list(self._f().mlsd(self._norm(p)))
        except Exception:
            return None
        out: List[Tuple[str, bool, int]] = []
        for name, facts in entries:
            if name in (".", ".."):
                continue
            kind = facts.get("type", "").lower()
            is_dir = kind in ("dir", "cdir", "pdir")
            try:
                sz = int(facts.get("size", -1))
            except (TypeError, ValueError):
                sz = -1
            out.append((name, is_dir, sz))
        return out

    def _mlsd_meta(self, p: str) -> Optional[List[Tuple[str, bool, int, float]]]:
        """同 _mlsd，但额外解析 modify 时间；服务器不支持 MLSD 时返回 None。"""
        try:
            entries = list(self._f().mlsd(self._norm(p)))
        except Exception:
            return None
        out: List[Tuple[str, bool, int, float]] = []
        for name, facts in entries:
            if name in (".", ".."):
                continue
            kind = facts.get("type", "").lower()
            is_dir = kind in ("dir", "cdir", "pdir")
            try:
                sz = int(facts.get("size", -1))
            except (TypeError, ValueError):
                sz = -1
            out.append((name, is_dir, sz, _epoch_from_mlsd(facts.get("modify", ""))))
        return out

    def _list_fallback(self, p: str) -> List[Tuple[str, bool, int]]:
        """MLSD 不可用时用 LIST 解析（UNIX 风格）。"""
        lines: List[str] = []
        try:
            self._f().retrlines(f"LIST {self._norm(p)}", lines.append)
        except ftplib.error_perm as e:
            raise DeployError(f"目录无读权限: {p}", EXIT_PERM, str(e))
        except Exception as e:
            raise DeployError(f"目录不可访问: {p}", EXIT_CONNECT, str(e))
        out: List[Tuple[str, bool, int]] = []
        for ln in lines:
            parts = ln.split(None, 8)
            if len(parts) < 9:
                continue
            name = parts[8].split(" -> ")[0]
            if name in (".", ".."):
                continue
            is_dir = parts[0].startswith("d")
            try:
                sz = int(parts[4])
            except ValueError:
                sz = -1
            out.append((name, is_dir, sz))
        return out

    def listdir_attr(self, p: str) -> List[Tuple[str, bool, int]]:
        got = self._mlsd(p)
        if got is None:
            got = self._list_fallback(p)
        return got

    def listdir(self, p: str) -> List[Tuple[str, bool]]:
        return [(n, d) for n, d, _ in self.listdir_attr(p)]

    def walk_files(self, root: str, depth: int = 1) -> List[Tuple[str, str, int]]:
        """FTP 的 LIST/MLSD 已带大小，覆写以省掉逐个 SIZE 请求。"""
        out: List[Tuple[str, str, int]] = []
        queue: List[Tuple[str, str, int]] = [(self._norm(root), "", 0)]
        while queue:
            cur, rel, lvl = queue.pop(0)
            try:
                entries = self.listdir_attr(cur)
            except PermissionError:
                raise DeployError(f"目录无读权限: {cur}", EXIT_PERM)
            for name, is_dir, sz in entries:
                ap = posixpath.join(cur, name)
                rp = posixpath.join(rel, name) if rel else name
                if is_dir:
                    if lvl < depth:
                        queue.append((ap, rp, lvl + 1))
                else:
                    out.append((rp, ap, sz))
        return out

    def walk_files_meta(self, root: str, depth: int = 1) -> List[Tuple[str, str, int, float]]:
        """MLSD 的 facts 里带 modify 时间；服务器不支持 MLSD 时回退（时间为 0）。"""
        out: List[Tuple[str, str, int, float]] = []
        queue: List[Tuple[str, str, int]] = [(self._norm(root), "", 0)]
        while queue:
            cur, rel, lvl = queue.pop(0)
            entries = self._mlsd_meta(cur)
            if entries is None:
                return super().walk_files_meta(root, depth)
            for name, is_dir, sz, mt in entries:
                ap = posixpath.join(cur, name)
                rp = posixpath.join(rel, name) if rel else name
                if is_dir:
                    if lvl < depth:
                        queue.append((ap, rp, lvl + 1))
                else:
                    out.append((rp, ap, sz, mt))
        return out

    def makedirs(self, p: str) -> None:
        raise DeployError("FTP 传输层不支持创建目录（源服务器只读）", EXIT_CONFIG)

    def put(self, local: str, remote: str,
            progress: Optional[ProgressCB] = None) -> None:
        raise DeployError("FTP 传输层不支持上传（源服务器只读）", EXIT_CONFIG)

    def get(self, remote: str, local: str,
            progress: Optional[ProgressCB] = None) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
        try:
            total = self.size(remote)
        except Exception:
            total = 0
        done = [0]

        for attempt in range(1, 4):
            try:
                done[0] = 0
                with open(local, "wb") as f:
                    def _write(buf, _f=f, _d=done):
                        _f.write(buf)
                        _d[0] += len(buf)
                        if progress is not None:
                            progress(_d[0], total)

                    self._f().retrbinary(f"RETR {self._norm(remote)}", _write, blocksize=256 * 1024)
                return
            except ftplib.error_perm as e:
                try:
                    if os.path.exists(local):
                        os.remove(local)
                except OSError:
                    pass
                raise DeployError(f"下载被拒绝: {remote}", EXIT_PERM, str(e))
            except Exception as e:
                if attempt >= 3:
                    raise DeployError(f"下载失败: {remote}", EXIT_CONNECT, str(e))
                log.warning("下载中断，第 %d 次重试: %s", attempt, e)
                time.sleep(1.5 * attempt)

    def remove(self, p: str) -> None:
        raise DeployError("FTP 传输层不支持删除（源服务器只读）", EXIT_CONFIG)

    def rename(self, src: str, dst: str) -> None:
        raise DeployError("FTP 传输层不支持重命名（源服务器只读）", EXIT_CONFIG)

    def run(self, cmd: str, timeout: int = 600) -> Tuple[int, str, str]:
        raise DeployError("FTP 传输层不支持执行远程命令", EXIT_CONFIG)

    def sha256_many(self, paths: List[str]) -> Dict[str, Optional[str]]:
        # FTP 无法远端计算校验和，全部降级为大小校验
        return {p: None for p in paths}

    def free_space(self, p: str) -> Optional[int]:
        return None


# ============================================================
# S3 传输层（只读源仓库；标准 SigV4，不依赖 boto3）
# ============================================================
def _s3_quote(s: str) -> str:
    """RFC3986 编码：空格编成 %20（不是 +）。"""
    return urllib.parse.quote(str(s), safe="-_.~")


def _local_tag(tag: str) -> str:
    """去掉 XML 命名空间，只留标签名（S3 有的实现带 xmlns，有的不带）。"""
    return str(tag).rsplit("}", 1)[-1]


def _epoch_from_iso(raw: str) -> float:
    """S3 ListObjectsV2 的 LastModified（ISO8601，可能带 Z）→ epoch 秒。"""
    s = str(raw or "").strip()
    if not s:
        return 0.0
    try:
        return email.utils.parsedate_to_datetime(s).timestamp()
    except Exception:
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _epoch_from_mlsd(raw: str) -> float:
    """FTP MLSD 的 modify 事实（UTC：YYYYMMDDHHMMSS[.sss]）→ epoch 秒。"""
    s = str(raw or "").strip()
    if len(s) < 14:
        return 0.0
    try:
        dt = datetime.strptime(s[:14], "%Y%m%d%H%M%S")
        return dt.replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


class S3Transport(Transport):
    """S3 兼容对象存储传输层（只读），用于包仓库（SeaweedFS / MinIO / 阿里云 OSS ...）。

    只实现 ListObjectsV2 / HeadObject / GetObject 三个只读接口，签名用标准
    AWS SigV4（路径风格 http://endpoint/bucket/key）。刻意不依赖 boto3：
    部署机少装一个包，start_web.bat 的依赖检查也不用改。

    配置写在 servers.source（root 由 resolve_endpoints 单独取出）::

        protocol:   s3
        endpoint:   http://seaweedfs-s3.proxy.com     # 可带端口 / 路径前缀
        bucket:     algorithm-packages
        access_key: ...
        secret_key: ...
        region:     us-east-1                         # 可选，默认 us-east-1
        root:       ""                                # 桶内前缀，空=桶根
        verify:     true                              # https 证书校验；自签证书可设 false

    写入 / 删除 / 执行命令一律拒绝，避免误改源仓库。
    """

    name = "s3"
    _ALGO = "AWS4-HMAC-SHA256"
    _EMPTY_SHA256 = ("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
    _BLOCK = 256 * 1024

    def __init__(self, cfg: dict, timeout: int = 20):
        self.cfg = cfg or {}
        self.timeout = timeout
        self._op = None

        endpoint = str(self.cfg.get("endpoint") or "").strip()
        if not endpoint:
            raise DeployError("servers.source.endpoint 未配置", EXIT_CONFIG)
        if "://" not in endpoint:
            endpoint = "http://" + endpoint
        u = urllib.parse.urlsplit(endpoint)
        self._scheme = (u.scheme or "http").lower()
        self._host = u.netloc
        self._base_path = (u.path or "").rstrip("/")
        if not self._host:
            raise DeployError(f"servers.source.endpoint 不合法: {endpoint!r}", EXIT_CONFIG)

        self.bucket = str(self.cfg.get("bucket") or "").strip().strip("/")
        if not self.bucket:
            raise DeployError("servers.source.bucket 未配置", EXIT_CONFIG)
        # 配置里不写明文时，也可以用环境变量 S3_ACCESS_KEY / S3_SECRET_KEY
        self.ak = str(self.cfg.get("access_key")
                      or os.environ.get("S3_ACCESS_KEY") or "").strip()
        self.sk = str(self.cfg.get("secret_key")
                      or os.environ.get("S3_SECRET_KEY") or "").strip()
        if not self.ak or not self.sk:
            raise DeployError(
                "servers.source.access_key / secret_key 未配置"
                "（也可以设环境变量 S3_ACCESS_KEY / S3_SECRET_KEY）", EXIT_CONFIG)
        # endpoint 只有 IP（或 DNS 不可用）时，用 host_header 指定签名用的域名：
        # 网关是按 Host 头路由的，直连 IP 会 404，但 Host 写域名就正常
        self.host_header = str(self.cfg.get("host_header") or "").strip()
        self.region = str(self.cfg.get("region") or "us-east-1").strip() or "us-east-1"
        self.verify = bool(self.cfg.get("verify", True))

    # ---------- 连接 ----------
    def connect(self) -> None:
        # 一次 ListObjectsV2(max-keys=1) 同时验证：网络可达 / 签名正确 / 桶存在
        try:
            self._list("", delimiter="/", max_keys=1)
        except DeployError as e:
            hint = ""
            if e.code == EXIT_NOMATCH:
                hint = ("（桶不存在，或 endpoint / Host 头不对："
                        "若 endpoint 写的是 IP，请加 host_header: <域名>）")
            raise DeployError(f"S3 不可用 {self._host}/{self.bucket}: {e}{hint}",
                              e.code, e.detail)
        log.debug("S3 就绪: %s/%s", self._host, self.bucket)

    def close(self) -> None:
        self._op = None

    def _opener(self):
        if self._op is None:
            handlers = []
            if self._scheme == "https" and not self.verify:
                handlers.append(urllib.request.HTTPSHandler(
                    context=ssl._create_unverified_context()))
            self._op = urllib.request.build_opener(*handlers)
        return self._op

    # ---------- 签名 ----------
    def _sign(self, method: str, key: str, query: List[Tuple[str, str]]) -> Tuple[str, dict]:
        path = f"{self._base_path}/{self.bucket}"
        if key:
            path += "/" + key
        canon_uri = urllib.parse.quote(path, safe="/-_.~")
        pairs = sorted((str(k), "" if v is None else str(v)) for k, v in (query or []))
        canon_query = "&".join(f"{_s3_quote(k)}={_s3_quote(v)}" for k, v in pairs)

        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        signed_host = self.host_header or self._host
        hdrs = {
            "host": signed_host,
            "x-amz-content-sha256": self._EMPTY_SHA256,
            "x-amz-date": amz_date,
        }
        signed_headers = ";".join(sorted(hdrs))
        canon_headers = "".join(f"{k}:{hdrs[k]}\n" for k in sorted(hdrs))
        creq = "\n".join([method, canon_uri, canon_query, canon_headers,
                          signed_headers, self._EMPTY_SHA256])
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        sts = "\n".join([self._ALGO, amz_date, scope,
                         hashlib.sha256(creq.encode("utf-8")).hexdigest()])

        k = hmac.new(("AWS4" + self.sk).encode("utf-8"),
                     date_stamp.encode("utf-8"), hashlib.sha256).digest()
        k = hmac.new(k, self.region.encode("utf-8"), hashlib.sha256).digest()
        k = hmac.new(k, b"s3", hashlib.sha256).digest()
        k = hmac.new(k, b"aws4_request", hashlib.sha256).digest()
        sig = hmac.new(k, sts.encode("utf-8"), hashlib.sha256).hexdigest()

        url = f"{self._scheme}://{self._host}{canon_uri}"
        if canon_query:
            url += "?" + canon_query
        headers = {
            "Host": signed_host,
            "x-amz-content-sha256": self._EMPTY_SHA256,
            "x-amz-date": amz_date,
            "Authorization": (f"{self._ALGO} Credential={self.ak}/{scope}, "
                              f"SignedHeaders={signed_headers}, Signature={sig}"),
        }
        return url, headers

    def _http_error(self, e, method: str, key: str) -> DeployError:
        try:
            body = e.read(8192).decode("utf-8", "replace")
        except Exception:
            body = ""
        m = re.search(r"<Code>([^<]+)</Code>", body)
        s3code = m.group(1).strip() if m else ""
        m = re.search(r"<Message>([^<]*)</Message>", body)
        detail = m.group(1).strip() if m else str(getattr(e, "reason", "") or "")
        target = f"{self.bucket}/{key}" if key else f"{self.bucket}（桶）"
        if s3code in ("NoSuchKey", "NoSuchBucket", "NotFound"):
            return DeployError(f"S3 对象不存在: {target}", EXIT_NOMATCH, detail or s3code)
        if s3code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch",
                      "InvalidBucketName"):
            return DeployError(
                f"S3 认证/权限不足: {target}（检查 access_key / secret_key / 桶权限）",
                EXIT_PERM, detail or s3code)
        if e.code in (401, 403):
            return DeployError(f"S3 认证/权限不足: {target}（HTTP {e.code}）",
                               EXIT_PERM, detail or f"HTTP {e.code}")
        if e.code == 404:
            return DeployError(f"S3 对象不存在: {target}", EXIT_NOMATCH, detail)
        return DeployError(f"S3 请求失败: {method} {target} HTTP {e.code}",
                           EXIT_CONNECT, detail or s3code or f"HTTP {e.code}")

    def _request(self, method: str, key: str = "", query=None, allow_404: bool = False):
        url, headers = self._sign(method, key, query or [])
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            return self._opener().open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            if allow_404 and e.code == 404:
                return None
            raise self._http_error(e, method, key)
        except DeployError:
            raise
        except Exception as e:
            msg = str(e)
            low = msg.lower()
            if any(k in low for k in ("name or service not known", "nodename nor servname",
                                      "getaddrinfo", "temporary failure in name resolution",
                                      "name resolution")):
                raise DeployError(
                    f"S3 域名解析失败: {self._host}（这台机器没有该域名的 DNS）",
                    EXIT_CONNECT,
                    f'解决方式任选其一：① 在 /etc/hosts 里把 {self._host} 指向 S3 网关 IP；'
                    f'② 把 endpoint 改成网关 IP 并加 host_header: "{self._host}"'
                    '（网关按 Host 头路由，只改 IP 会 404）')
            raise DeployError(f"无法连接 S3 {self._host}: {msg}", EXIT_CONNECT, msg)

    # ---------- 列目录 ----------
    def _list(self, prefix: str, delimiter: Optional[str] = None,
              max_keys: int = 1000) -> Tuple[List[Tuple[str, int, str]], List[str]]:
        """翻页拉全，返回 (文件 [(key, size, last_modified)], 子目录前缀 [prefix])。"""
        files: List[Tuple[str, int, str]] = []
        dirs: List[str] = []
        token = ""
        while True:
            q = [("list-type", "2"), ("max-keys", str(max_keys))]
            if prefix:
                q.append(("prefix", prefix))
            if delimiter:
                q.append(("delimiter", delimiter))
            if token:
                q.append(("continuation-token", token))
            resp = self._request("GET", "", q)
            try:
                body = resp.read()
            finally:
                resp.close()
            if not body:
                raise DeployError("S3 列表返回空响应", EXIT_CONNECT)
            try:
                node = ET.fromstring(body)
            except ET.ParseError as e:
                raise DeployError("S3 列表返回无法解析（endpoint 是否指向 S3 接口？）",
                                  EXIT_CONNECT, str(e))

            truncated, nxt = False, ""
            for child in node:
                tag = _local_tag(child.tag)
                if tag == "Contents":
                    ckey, size, lm = "", -1, ""
                    for f in child:
                        ft = _local_tag(f.tag)
                        if ft == "Key":
                            ckey = f.text or ""
                        elif ft == "Size":
                            try:
                                size = int(f.text or "-1")
                            except ValueError:
                                size = -1
                        elif ft == "LastModified":
                            lm = f.text or ""
                    files.append((ckey, size, lm))
                elif tag == "CommonPrefixes":
                    for f in child:
                        if _local_tag(f.tag) == "Prefix":
                            dirs.append(f.text or "")
                elif tag == "IsTruncated":
                    truncated = (child.text or "").strip().lower() == "true"
                elif tag == "NextContinuationToken":
                    nxt = (child.text or "").strip()
            if not truncated:
                break
            if not nxt:
                log.warning("S3 列表被标记截断但没有 continuation-token，先按已取到的处理")
                break
            token = nxt
        return files, dirs

    @staticmethod
    def _key(p: str) -> str:
        """把路径规范成 S3 对象 key：反斜杠转正斜杠，去掉首尾的 /。"""
        return str(p or "").replace("\\", "/").strip("/")

    # ---------- 基础操作 ----------
    def exists(self, p: str) -> bool:
        key = self._key(p)
        if not key:
            return True
        resp = self._request("HEAD", key, allow_404=True)
        if resp is not None:
            resp.close()
            return True
        files, dirs = self._list(key + "/", delimiter="/", max_keys=1)
        return bool(files or dirs)

    def isdir(self, p: str) -> bool:
        key = self._key(p)
        if not key:
            return True
        files, dirs = self._list(key + "/", delimiter="/", max_keys=1)
        return bool(files or dirs)

    def size(self, p: str) -> int:
        key = self._key(p)
        if not key:
            return -1
        resp = self._request("HEAD", key, allow_404=True)
        if resp is None:
            raise DeployError(f"S3 对象不存在: {self.bucket}/{key}", EXIT_NOMATCH)
        try:
            return int(resp.headers.get("Content-Length") or -1)
        finally:
            resp.close()

    def mtime(self, p: str) -> float:
        key = self._key(p)
        if not key:
            return 0.0
        resp = self._request("HEAD", key, allow_404=True)
        if resp is None:
            return 0.0
        try:
            raw = resp.headers.get("Last-Modified") or ""
        finally:
            resp.close()
        try:
            return email.utils.parsedate_to_datetime(raw).timestamp()
        except Exception:
            return 0.0

    def listdir_attr(self, p: str) -> List[Tuple[str, bool, int]]:
        base = self._key(p)
        prefix = base + "/" if base else ""
        files, dirs = self._list(prefix, delimiter="/")

        out: List[Tuple[str, bool, int]] = []
        for d in dirs:
            name = d[len(prefix):].rstrip("/")
            if name:
                out.append((name, True, -1))
        for key, size, _lm in files:
            name = key[len(prefix):]
            if not name or key == prefix or name.endswith("/") or "/" in name:
                continue      # 目录占位对象（xxx/）不算文件
            out.append((name, False, size))
        out.sort(key=lambda x: x[0])
        return out

    def listdir(self, p: str) -> List[Tuple[str, bool]]:
        return [(n, d) for n, d, _ in self.listdir_attr(p)]

    def walk_files(self, root: str, depth: int = 1) -> List[Tuple[str, str, int]]:
        """一次递归 LIST（自动翻页），再按层数过滤，避免逐文件 HEAD。"""
        base = self._key(root)
        prefix = base + "/" if base else ""
        files, _dirs = self._list(prefix)
        out: List[Tuple[str, str, int]] = []
        for key, size, _lm in files:
            rel = key[len(prefix):] if prefix else key
            if not rel or rel.endswith("/"):
                continue      # 目录占位对象
            if rel.count("/") > max(0, int(depth)):
                continue
            out.append((rel, key, size))
        return out

    def walk_files_meta(self, root: str, depth: int = 1) -> List[Tuple[str, str, int, float]]:
        """复用一次递归 LIST：LastModified 已经在响应里，不用再 HEAD 每个对象。"""
        base = self._key(root)
        prefix = base + "/" if base else ""
        files, _dirs = self._list(prefix)
        out: List[Tuple[str, str, int, float]] = []
        for key, size, lm in files:
            rel = key[len(prefix):] if prefix else key
            if not rel or rel.endswith("/"):
                continue
            if rel.count("/") > max(0, int(depth)):
                continue
            out.append((rel, key, size, _epoch_from_iso(lm)))
        return out

    def makedirs(self, p: str) -> None:
        raise DeployError("S3 传输层不支持创建目录（源仓库只读）", EXIT_CONFIG)

    def put(self, local: str, remote: str,
            progress: Optional[ProgressCB] = None) -> None:
        raise DeployError("S3 传输层不支持上传（源仓库只读）", EXIT_CONFIG)

    def get(self, remote: str, local: str,
            progress: Optional[ProgressCB] = None) -> None:
        key = self._key(remote)
        os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
        try:
            total = self.size(remote)
        except DeployError:
            total = 0
        if total is None or total < 0:
            total = 0

        last_err: Optional[BaseException] = None
        for attempt in range(1, 4):
            done = 0
            resp = None
            try:
                resp = self._request("GET", key)
                with open(local, "wb") as f:
                    while True:
                        blk = resp.read(self._BLOCK)
                        if not blk:
                            break
                        f.write(blk)
                        done += len(blk)
                        if progress is not None:
                            progress(done, total)
                if total and done != total:
                    raise DeployError(
                        f"下载不完整: 期望 {total} 字节，实际 {done} 字节", EXIT_CONNECT)
                return
            except DeployError as e:
                last_err = e
                self._unlink(local)
                if e.code in (EXIT_PERM, EXIT_NOMATCH, EXIT_CONFIG):
                    raise
            except Exception as e:
                last_err = e
                self._unlink(local)
            finally:
                try:
                    resp and resp.close()
                except Exception:
                    pass
            if attempt >= 3:
                break
            log.warning("S3 下载中断，第 %d 次重试: %s", attempt, last_err)
            time.sleep(1.5 * attempt)
        raise DeployError(f"下载失败: {remote}", EXIT_CONNECT, str(last_err or ""))

    @staticmethod
    def _unlink(path: str) -> None:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    def remove(self, p: str) -> None:
        raise DeployError("S3 传输层不支持删除（源仓库只读）", EXIT_CONFIG)

    def rename(self, src: str, dst: str) -> None:
        raise DeployError("S3 传输层不支持重命名（源仓库只读）", EXIT_CONFIG)

    def run(self, cmd: str, timeout: int = 600) -> Tuple[int, str, str]:
        raise DeployError("S3 传输层不支持执行远程命令", EXIT_CONFIG)

    def sha256_many(self, paths: List[str]) -> Dict[str, Optional[str]]:
        # S3 的 ETag 不是 sha256（分片上传后连 md5 都不是），统一降级为大小校验
        return {p: None for p in paths}

    def free_space(self, p: str) -> Optional[int]:
        return None


class LocalTransport(Transport):
    """本地路径模式，用于自测或已挂载盘符场景。"""

    name = "local"

    def _p(self, p: str) -> str:
        return os.path.normpath(str(p))

    def exists(self, p: str) -> bool:
        return os.path.exists(self._p(p))

    def isdir(self, p: str) -> bool:
        return os.path.isdir(self._p(p))

    def size(self, p: str) -> int:
        return os.path.getsize(self._p(p))

    def mtime(self, p: str) -> float:
        return os.path.getmtime(self._p(p))

    def listdir(self, p: str) -> List[Tuple[str, bool]]:
        real = self._p(p)
        if not os.path.isdir(real):
            raise DeployError(f"目录不存在: {p}", EXIT_NOMATCH)
        try:
            with os.scandir(real) as it:
                return [(e.name, e.is_dir(follow_symlinks=False)) for e in it]
        except PermissionError as e:
            raise DeployError(f"目录无读权限: {p}", EXIT_PERM, str(e))

    def listdir_attr(self, p: str) -> List[Tuple[str, bool, int]]:
        real = self._p(p)
        if not os.path.isdir(real):
            raise DeployError(f"目录不存在: {p}", EXIT_NOMATCH)
        try:
            out: List[Tuple[str, bool, int]] = []
            with os.scandir(real) as it:
                for e in it:
                    is_dir = e.is_dir(follow_symlinks=False)
                    try:
                        size = -1 if is_dir else int(e.stat().st_size)
                    except OSError:
                        size = -1
                    out.append((e.name, is_dir, size))
            return out
        except PermissionError as e:
            raise DeployError(f"目录无读权限: {p}", EXIT_PERM, str(e))

    def walk_files_meta(self, root: str, depth: int = 1) -> List[Tuple[str, str, int, float]]:
        """scandir 的 DirEntry 自带 stat，一次遍历就拿到 size 与 mtime。"""
        out: List[Tuple[str, str, int, float]] = []
        queue: List[Tuple[str, str, int]] = [(root, "", 0)]
        while queue:
            cur, rel, lvl = queue.pop(0)
            real = self._p(cur)
            if not os.path.isdir(real):
                raise DeployError(f"目录不存在: {cur}", EXIT_NOMATCH)
            try:
                with os.scandir(real) as it:
                    entries = list(it)
            except PermissionError as e:
                raise DeployError(f"目录无读权限: {cur}", EXIT_PERM, str(e))
            for e in entries:
                is_dir = e.is_dir(follow_symlinks=False)
                ap = posixpath.join(cur, e.name)
                rp = posixpath.join(rel, e.name) if rel else e.name
                if is_dir:
                    if lvl < depth:
                        queue.append((ap, rp, lvl + 1))
                else:
                    try:
                        st = e.stat()
                        out.append((rp, ap, int(st.st_size), float(st.st_mtime)))
                    except OSError:
                        out.append((rp, ap, -1, 0.0))
        return out

    def makedirs(self, p: str) -> None:
        try:
            os.makedirs(self._p(p), exist_ok=True)
        except PermissionError as e:
            raise DeployError(f"创建目录权限不足: {p}", EXIT_PERM, str(e))

    def put(self, local: str, remote: str,
            progress: Optional[ProgressCB] = None) -> None:
        self.makedirs(posixpath.dirname(remote))
        shutil.copy2(self._p(local), self._p(remote))
        if progress is not None:
            n = os.path.getsize(self._p(remote))
            progress(n, n)

    def get(self, remote: str, local: str,
            progress: Optional[ProgressCB] = None) -> None:
        os.makedirs(os.path.dirname(self._p(local)), exist_ok=True)
        shutil.copy2(self._p(remote), self._p(local))
        if progress is not None:
            n = os.path.getsize(self._p(local))
            progress(n, n)

    def remove(self, p: str) -> None:
        real = self._p(p)
        guard_path(real, "删除目标")
        if os.path.isdir(real) and not os.path.islink(real):
            shutil.rmtree(real)
        elif os.path.lexists(real):
            os.remove(real)

    def rename(self, src: str, dst: str) -> None:
        if self.exists(dst):
            self.remove(dst)
        os.replace(self._p(src), self._p(dst))

    def run(self, cmd: str, timeout: int = 600) -> Tuple[int, str, str]:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr

    def sha256_many(self, paths: List[str]) -> Dict[str, Optional[str]]:
        return {p: sha256_file(self._p(p)) for p in paths}

    def free_space(self, p: str) -> Optional[int]:
        try:
            return shutil.disk_usage(self._p(p)).free
        except Exception:
            return None


# ============================================================
# 匹配：在 C 目录按名字找文件 / 包
# ============================================================
class Matcher:
    def __init__(self, tr: Transport):
        self.tr = tr

    def find(self, root: str, keyword: str, depth: int, auto_ext: List[str],
             fuzzy: bool) -> List[Tuple[int, str, str, int]]:
        """返回 [(优先级, 相对路径, 绝对路径, 大小)]，优先级越小越匹配。"""
        files = self.tr.walk_files(root, depth)
        if not files:
            return []

        kw = keyword.strip()

        # 关键词正好等于某个相对路径（Web 界面点选就是这种情况）时，只认这一个：
        # 同一个文件在桶里存了多份（如根目录 + bottle-rgb/）也能精确选中。
        norm = kw.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm.strip("/")
        if norm:
            exact = [(rel, ap, size) for rel, ap, size in files
                     if rel.replace("\\", "/") == norm]
            if exact:
                return [(0, rel, ap, size) for rel, ap, size in exact]

        low = kw.lower()
        exts = [e if e.startswith(".") else "." + e for e in auto_ext]
        out: List[Tuple[int, str, str, int]] = []

        for rel, ap, size in files:
            base = posixpath.basename(rel)
            bl = base.lower()
            pri = None
            if base == kw or rel == kw:
                pri = 0
            elif any(bl == (low + e) for e in exts):
                pri = 1
            elif fuzzy:
                if any(ch in kw for ch in "*?[]"):
                    if fnmatch.fnmatch(bl, low):
                        pri = 2
                elif low in bl:
                    pri = 3 if not bl.startswith(low) else 2
            if pri is not None:
                out.append((pri, rel, ap, size))

        out.sort(key=lambda x: (x[0], x[1]))
        if not out:
            return []
        best = min(p[0] for p in out)
        return [p for p in out if p[0] == best]

    @staticmethod
    def suggest(keyword: str, files: List[Tuple[str, str, int]], n: int = 5) -> List[str]:
        names = [posixpath.basename(r) for r, _, _ in files]
        return difflib.get_close_matches(posixpath.basename(keyword.strip()), names, n=n, cutoff=0.4)


# ============================================================
# 安全解压 + 产物定位
# ============================================================
TAR_EXT = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")


def is_tar_name(name: str) -> bool:
    return name.lower().endswith(TAR_EXT)


def safe_extract(tar_path: str, dest: str) -> Tuple[int, int]:
    """校验成员路径后解压，返回 (文件数, 总字节)。"""
    total_files = 0
    total_size = 0
    try:
        with tarfile.open(tar_path, "r:*") as tf:
            members = tf.getmembers()
            if not members:
                raise DeployError("tar 包内容为空", EXIT_EXTRACT)
            for m in members:
                name = m.name
                if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                    raise DeployError(f"包内存在绝对路径成员，已阻止: {name}", EXIT_EXTRACT)
                norm = posixpath.normpath(name)
                if norm == ".." or norm.startswith("../"):
                    raise DeployError(f"包内存在路径穿越成员，已阻止: {name}", EXIT_EXTRACT)
                if m.isdev():
                    raise DeployError(f"包内存在设备文件，已阻止: {name}", EXIT_EXTRACT)
                if m.issym() or m.islnk():
                    tgt = m.linkname
                    if tgt.startswith("/") or re.match(r"^[A-Za-z]:", tgt):
                        raise DeployError(f"包内链接指向绝对路径，已阻止: {name} -> {tgt}", EXIT_EXTRACT)
                    base_dir = posixpath.dirname(norm)
                    resolved = posixpath.normpath(posixpath.join(base_dir, tgt))
                    if resolved == ".." or resolved.startswith("../"):
                        raise DeployError(f"包内链接越出解压目录，已阻止: {name} -> {tgt}", EXIT_EXTRACT)
                if m.isfile():
                    total_files += 1
                    total_size += m.size

            if hasattr(tarfile, "data_filter"):
                tf.extractall(dest, filter="data")
            else:
                tf.extractall(dest)
    except (tarfile.ReadError, tarfile.CompressionError, zlib.error, EOFError) as e:
        # 截断 / 损坏的包在不同 Python 版本上抛的异常不同：
        # tarfile.ReadError、gzip.BadGzipFile(OSError)、zlib.error、EOFError 都算包坏了
        raise DeployError("解压失败：包损坏或被截断（CRC 校验不通过）", EXIT_EXTRACT, str(e))
    except DeployError:
        raise
    except OSError as e:
        if e.errno == 28:
            raise DeployError("解压失败：本地磁盘空间不足", EXIT_EXTRACT, str(e))
        raise DeployError(f"解压失败: {e}", EXIT_EXTRACT, str(e))
    return total_files, total_size


def _name_eq(name: str, target: str, ci: bool) -> bool:
    """名字比较；ci=True 时忽略大小写（包里常见 Ai / ai / AI 混用）。"""
    return name.lower() == target.lower() if ci else name == target


def locate_payload(root: str, ai_name: str, lib_name: str, so_name: str,
                   max_depth: int, ci: bool = True) -> Tuple[Optional[str], Optional[str]]:
    """在匹配根目录下找 AI 目录与 lib/<so>，同层多个则报错要求人工指定。"""
    ai_hits: List[Tuple[int, str]] = []
    so_hits: List[Tuple[int, str]] = []

    queue: List[Tuple[str, int]] = [(root, 0)]
    while queue:
        cur, lvl = queue.pop(0)
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                if _name_eq(e.name, ai_name, ci):
                    ai_hits.append((lvl, e.path))
                if lvl < max_depth:
                    queue.append((e.path, lvl + 1))
            elif e.is_file(follow_symlinks=False):
                if _name_eq(e.name, so_name, ci):
                    is_lib = _name_eq(os.path.basename(os.path.dirname(e.path)), lib_name, ci)
                    so_hits.append((0 if is_lib else 1, e.path))

    ai_dir = _pick_unique(ai_hits, f"{ai_name} 目录")
    so_path = _pick_unique(so_hits, so_name)
    return ai_dir, so_path


def resolve_payload_root(dest: str, root_name: str, max_depth: int, ci: bool = True) -> str:
    """定位解压后真正用于匹配 AI/lib 的目录。

    root_name 为空时直接用解压根；否则在解压根下最多 max_depth 层内
    找同名子目录（兼容包内多套一层父目录），取层级最浅的一个。
    找不到返回空串。
    """
    if not root_name:
        return dest

    hits: List[Tuple[int, str]] = []
    queue: List[Tuple[str, int]] = [(dest, 0)]
    while queue:
        cur, lvl = queue.pop(0)
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            if not e.is_dir(follow_symlinks=False):
                continue
            if _name_eq(e.name, root_name, ci):
                hits.append((lvl, e.path))
                # 命中后不再下钻，避免把更深层的同名目录也算成候选
            elif lvl < max_depth:
                queue.append((e.path, lvl + 1))
    if not hits:
        return ""
    return _pick_unique(hits, f"{root_name} 目录") or ""


def _pick_unique(hits: List[Tuple[int, str]], label: str) -> Optional[str]:
    if not hits:
        return None
    best = min(h[0] for h in hits)
    top = [h[1] for h in hits if h[0] == best]
    if len(top) > 1:
        listing = "\n".join(f"    - {p}" for p in top)
        raise DeployError(
            f"包内匹配到多个 {label}，无法自动判断，请手工指定或整理包结构：\n{listing}",
            EXIT_EXTRACT,
        )
    return top[0]


# ============================================================
# 事务：备份 / 就位 / 回滚
# ============================================================
class Transaction:
    def __init__(self, tr: Transport, tag: str):
        self.tr = tr
        self.tag = tag
        self.actions: List[Tuple[str, str, str]] = []
        self.temps: List[str] = []

    def backup(self, path: str) -> str:
        base = f"{path}.bak.{bak_tag(self.tag)}"
        bak = base
        seq = 1
        # 同一秒内重复备份时加序号，避免把上一份同名备份覆盖掉
        while self.tr.exists(bak):
            bak = f"{base}_{seq}"
            seq += 1
        self.tr.rename(path, bak)
        self.actions.append(("backup", path, bak))
        log.debug("    备份 %s -> %s", path, bak)
        return bak

    def place(self, tmp: str, final: str) -> None:
        self.tr.rename(tmp, final)
        self.actions.append(("place", tmp, final))
        log.debug("    就位 %s -> %s", tmp, final)

    def rollback(self) -> None:
        for kind, a, b in reversed(self.actions):
            try:
                if kind == "place":
                    if self.tr.exists(b):
                        self.tr.remove(b)
                    log.warning("    [回滚] 移除 %s", b)
                else:
                    if self.tr.exists(a):
                        self.tr.remove(a)
                    self.tr.rename(b, a)
                    log.warning("    [回滚] 恢复 %s", a)
            except Exception as e:  # 回滚失败必须让人看到
                log.error("    [回滚失败] %s: %s（请手工处理）", a, e)
        for t in self.temps:
            try:
                if self.tr.exists(t):
                    self.tr.remove(t)
            except Exception:
                pass
        self.actions.clear()


# ============================================================
# 服务器 / 目录解析
# ============================================================
class Target:
    """一个目标服务器，以及它自己那套目录。"""

    def __init__(self, name: str, conn: dict, landing: str, ai_parent: str, lib: str,
                 note: str = ""):
        self.name = name
        self.conn = conn
        self.landing = landing        # 落地目录，可为空字符串（只分发不落包）
        self.ai_parent = ai_parent    # AI 目录的父目录
        self.lib = lib                # .so 目标目录
        self.note = note              # 备注（如磁盘容量 60T），只用于界面展示
        self.tr: Optional[Transport] = None

    def label(self) -> str:
        return f"{self.name}（{self.note}）" if self.note else self.name


def resolve_endpoints(cfg: dict) -> Tuple[dict, str, List[Target]]:
    """把配置统一解析成 (源连接, 源目录, 目标列表)。

    新结构（推荐，服务器与目录彻底分开）::

        transport: "s3"          # 开关：用下面哪一套源配置（s3 / ftp / sftp）
        servers:
          source:
            s3:  {protocol: s3, endpoint: ..., bucket: ..., access_key: ..., root: ""}
            ftp: {protocol: ftp, host: ..., user: ..., root: /packages/...}
          targets:
            - name: "B"
              protocol: sftp
              host: ...
              paths: {landing: ..., ai_parent: ..., lib: ...}

    source 也可以不平铺（只有一套源时直接把 protocol / host 写在一起即可，旧写法兼容）::

        servers:
          source: {protocol, host, ..., root: <源目录>}

    旧结构（仍然兼容）::

        server_a: {...}      paths:
        server_b: {...}        C: <源目录>
                               D: <落地>  F: <AI 父目录>  G: <.so 目录>
    """
    servers = cfg.get("servers") or {}
    if servers:
        src_raw = dict(servers.get("source") or {})
        # 开关式配置：source 下按名字放多套连接（s3 / ftp / sftp），
        # 由顶层 transport 决定用哪套；顶层没写就退回 source.protocol。
        nested = {k: v for k, v in src_raw.items()
                  if k in ("s3", "ftp", "sftp") and isinstance(v, dict)}
        if nested:
            mode = str(cfg.get("transport") or "").lower()
            want = mode if mode in nested else str(src_raw.get("protocol") or "").lower()
            if want not in nested:
                hint = ""
                if mode == "local":
                    hint = ("；本地自测请用旧结构的 _config_local.yaml，"
                            "或在 servers.source 下补 local: {root: <本地目录>}")
                raise DeployError(
                    f"顶部的 transport={mode or '(空)'} 在 servers.source 下找不到对应配置"
                    f"（可用: {', '.join(sorted(nested))}，"
                    f"例如 servers.source.{sorted(nested)[0]}）{hint}", EXIT_CONFIG)
            src = dict(nested[want])
            src.setdefault("protocol", want)
            # 允许 source 上的公共字段（如 connect_timeout）作为默认值
            for k, v in src_raw.items():
                if k not in nested and k != "protocol":
                    src.setdefault(k, v)
            log.debug("源配置: 开关 transport=%s -> servers.source.%s", want, want)
        else:
            src = src_raw
        src_dir = str(src.pop("root", "") or "").rstrip("/")
        proto_src = str(src.get("protocol") or "sftp").lower()
        # S3 的 root 是桶内前缀，留空表示桶根（合法）；其它协议必须给目录
        if not src_dir and proto_src != "s3":
            raise DeployError("配置缺少 servers.source.root（源目录）", EXIT_CONFIG)
        raw = servers.get("targets") or []
        if not isinstance(raw, list) or not raw:
            raise DeployError("配置缺少 servers.targets（至少配置一个目标服务器）", EXIT_CONFIG)

        targets: List[Target] = []
        for i, item in enumerate(raw, 1):
            if not isinstance(item, dict):
                raise DeployError(f"servers.targets[{i}] 必须是字典", EXIT_CONFIG)
            name = str(item.get("name") or f"T{i}")
            conn = {k: v for k, v in item.items() if k not in ("name", "paths", "note")}
            p = item.get("paths") or {}
            t = Target(
                name=name,
                conn=conn,
                landing=str(p.get("landing") or "").rstrip("/"),
                ai_parent=str(p.get("ai_parent") or "").rstrip("/"),
                lib=str(p.get("lib") or "").rstrip("/"),
                note=str(item.get("note") or ""),
            )
            for label, val in (("ai_parent", t.ai_parent), ("lib", t.lib)):
                if not val:
                    raise DeployError(f"目标 {name} 缺少 paths.{label}", EXIT_CONFIG)
            targets.append(t)
        return src, src_dir, targets

    # ---- 旧结构（paths.C/D/F/G）----
    paths = cfg.get("paths") or {}
    src_dir = str(paths.get("C") or "").rstrip("/")
    if not src_dir:
        raise DeployError("配置缺少 paths.C（源目录）", EXIT_CONFIG)
    old = Target(
        name="B",
        conn=dict(cfg.get("server_b") or {}),
        landing=str(paths.get("D") or "").rstrip("/"),
        ai_parent=str(paths.get("F") or "").rstrip("/"),
        lib=str(paths.get("G") or "").rstrip("/"),
    )
    for label, val in (("F", old.ai_parent), ("G", old.lib)):
        if not val:
            raise DeployError(f"配置缺少 paths.{label}", EXIT_CONFIG)
    return dict(cfg.get("server_a") or {}), src_dir, [old]


def primary_target(cfg: dict) -> Target:
    """Web 控制台终端 / 文件浏览默认操作的那个目标（targets 里的第一个）。"""
    _src, _src_dir, targets = resolve_endpoints(cfg)
    return targets[0]


# ============================================================
# 主流程
# ============================================================
class Deployer:
    def __init__(self, cfg: dict, opts: argparse.Namespace):
        self.cfg = cfg
        self.opts = opts
        self.match_cfg = cfg.get("match") or {}
        self.behavior = cfg.get("behavior") or {}
        self.tag = ts_now()
        self.local_work = ""
        self.a: Optional[Transport] = None
        self.source_dir = ""                      # 源服务器上的包目录
        self.targets: List[Target] = []           # 目标服务器（每个都带自己的目录）
        self.summary = {"package": "", "ai_files": 0, "ai_size": 0, "so_size": 0,
                        "bak": [], "done": [], "dropped": []}
        # ---- 供 Web 界面注入的钩子（CLI 下均为 None，行为不变）----
        self.progress_hook: Optional[Callable[[str, int, int], None]] = None
        self.confirm_hook: Optional[Callable[[List[str]], bool]] = None
        self.phase_hook: Optional[Callable[[str], None]] = None
        self.ask_hook: Optional[Callable[[List[Tuple[int, str, str, int]]], Optional[int]]] = None

    # ---------- 钩子 ----------
    def _phase(self, name: str) -> None:
        if self.phase_hook is not None:
            try:
                self.phase_hook(name)
            except Exception:
                pass

    def _progress_cb(self, label: str) -> ProgressCB:
        """把传输层回调转成界面事件（仅 Web 用；CLI 走 _progress，行为不变）。

        SFTP 每 32KB 回调一次，一个百 MB 包会产生上万个回调，
        直接转发会把浏览器打爆。这里按「距上次 ≥150ms 或百分比前进 ≥1%」
        节流，100% 一定上报；界面仍是连续增长，只是事件量降一个数量级。
        """
        state = {"ts": 0.0, "pct": -1}

        def cb(done: int, total: int) -> None:
            if self.progress_hook is None:
                return
            if total and total > 0:
                pct = int(done * 100 / total)
                now = time.monotonic()
                if pct < 100 and now - state["ts"] < 0.15 and pct - state["pct"] < 1:
                    return
                state["ts"] = now
                state["pct"] = pct
            try:
                self.progress_hook(label, done, total)
            except Exception:
                pass

        return cb

    # ---------- 构建 ----------
    def _build(self) -> None:
        src_conn, self.source_dir, self.targets = resolve_endpoints(self.cfg)

        if self.opts.transport == "local":
            self.a = LocalTransport()
            for t in self.targets:
                t.tr = LocalTransport()
        else:
            sudo = bool(self.behavior.get("sudo", False))
            to = int(self.behavior.get("connect_timeout", 20))

            proto_a = str(src_conn.get("protocol") or "sftp").lower()
            if proto_a == "s3":
                self.a = S3Transport(src_conn, timeout=to)
            elif proto_a == "ftp":
                self.a = FTPTransport(src_conn, timeout=to)
            elif proto_a == "sftp":
                self.a = SFTPTransport(src_conn, sudo=False, timeout=to)
            else:
                raise DeployError(
                    f"servers.source.protocol 不支持: {proto_a}（可选 sftp / ftp / s3）",
                    EXIT_CONFIG)

            if paramiko is None:
                raise DeployError("缺少 paramiko，请执行: python -m pip install paramiko", EXIT_CONFIG)
            for t in self.targets:
                proto = str(t.conn.get("protocol") or "sftp").lower()
                if proto != "sftp":
                    raise DeployError(
                        f"目标 {t.name} 的 protocol 只支持 sftp（ftp / s3 不可写）", EXIT_CONFIG)
                t.tr = SFTPTransport(t.conn, sudo=sudo, timeout=to)

        self._select_targets()

    def _select_targets(self) -> None:
        """按 opts.target 只保留指定目标（名字，可逗号分隔；空 / all 表示全部）。"""
        only = str(getattr(self.opts, "target", "") or "").strip()
        if not only or only.lower() in ("all", "*"):
            return
        names = [s for s in re.split(r"[,，\s]+", only) if s]
        chosen = [t for t in self.targets if t.name in names]
        missing = [n for n in names if not any(t.name == n for t in self.targets)]
        if missing:
            raise DeployError(
                f"配置中没有目标 {', '.join(missing)}"
                f"（现有目标: {', '.join(t.name for t in self.targets)}）", EXIT_CONFIG)
        self.targets = chosen
        log.info("  本次只分发到: %s", ", ".join(t.label() for t in self.targets))

    def _all_transports(self) -> List[Tuple[str, Transport]]:
        out: List[Tuple[str, Transport]] = [("source", self.a)] if self.a is not None else []
        for t in self.targets:
            if t.tr is not None:
                out.append((t.name, t.tr))
        return out

    # ---------- 预检辅助 ----------
    def _check_sudo(self) -> None:
        """sudo 要求密码时提前暴露，避免下载完 140MB 才在 mv 失败。

        默认自动降级为当前账号直接操作（目标目录本来就属于登录用户时够用），
        把 behavior.sudo_fallback 置 false 可改为直接报错退出。
        """
        for label, tr in self._all_transports():
            if not getattr(tr, "sudo", False):
                continue
            if tr.sudo_ok():
                log.info("  服务器%s sudo 免密可用", label)
                continue
            if not bool(self.behavior.get("sudo_fallback", True)):
                raise DeployError(
                    f"服务器{label} 的 sudo 需要密码（sudo -n 不可用）；"
                    "请在服务器上配置免密 sudo，或把 behavior.sudo 改为 false",
                    EXIT_PERM,
                )
            log.warning(
                "  服务器%s sudo 需要密码（sudo -n 不可用），已自动关闭 sudo，"
                "改用当前账号直接读写；若后续报权限不足，请配置免密 sudo 后再开 behavior.sudo",
                label,
            )
            tr.sudo = False

    # ---------- Phase 1: 预检 ----------
    def preflight(self) -> None:
        log.info("=== 预检 ===")
        src = self.source_dir

        for label, tr in self._all_transports():
            try:
                tr.connect()
                log.info("  服务器%s 连接成功", label)
            except DeployError as e:
                raise DeployError(f"服务器{label} 连接失败: {e}", EXIT_CONNECT, e.detail)

        self._check_sudo()

        if not self.a.exists(src):
            where = (f"（S3 桶 {self.a.bucket} 内前缀 {src!r} 不存在）"
                     if getattr(self.a, "name", "") == "s3" else "")
            raise DeployError(f"源服务器 源目录不存在: {src}{where}", EXIT_NOMATCH)
        if not self.a.isdir(src):
            raise DeployError(f"源服务器 源路径不是目录: {src}", EXIT_NOMATCH)
        try:
            self.a.listdir(src)
        except DeployError:
            raise
        log.info("  源目录可读: %s", self._src_label())

        for t in self.targets:
            assert t.tr is not None
            # 落地目录缺失可自动创建；ai_parent / lib 是生产目标，缺失必须人工确认
            if not t.landing:
                log.warning("  目标 %s 未配置落地目录（paths.landing 为空），只分发 AI/lib、不落包", t.name)
            elif not t.tr.exists(t.landing):
                log.warning("  目标 %s 落地目录不存在，自动创建: %s", t.name, t.landing)
                t.tr.makedirs(t.landing)
            if t.ai_parent.rstrip("/") == t.lib.rstrip("/"):
                raise DeployError(f"目标 {t.name} 的 ai_parent 与 lib 不能相同（{t.ai_parent}）", EXIT_CONFIG)
            checks = [("ai_parent", t.ai_parent), ("lib", t.lib)]
            if t.landing:
                checks.insert(0, ("landing", t.landing))
            for label, p in checks:
                if not t.tr.exists(p):
                    raise DeployError(
                        f"目标 {t.name} 目录不存在: {p}（paths.{label}）", EXIT_NOMATCH)
                if not t.tr.isdir(p):
                    raise DeployError(
                        f"目标 {t.name} 路径不是目录: {p}（paths.{label}）", EXIT_NOMATCH)
            log.info("  目标 %s 目录就绪: landing=%s ai_parent=%s lib=%s",
                     t.name, t.landing or "-", t.ai_parent, t.lib)

        # 工作区
        self.local_work = os.path.join(os.getcwd(), self.cfg.get("work", {}).get("dir", "_work"), self.tag)
        os.makedirs(self.local_work, exist_ok=True)

    def _src_label(self) -> str:
        """源位置的可读名字：S3 显示 桶+前缀，其它协议就是目录。"""
        if getattr(self.a, "name", "") == "s3":
            return (f"S3 桶 {self.a.bucket}"
                    + (f" 前缀 {self.source_dir}/" if self.source_dir else "（桶根）"))
        return self.source_dir

    # ---------- Phase 2: 匹配 ----------
    def resolve(self) -> Tuple[str, str, int]:
        C = self.source_dir
        kw = self.opts.name
        depth = int(self.match_cfg.get("search_depth", 1))
        auto_ext = self.match_cfg.get("auto_ext", [".tar", ".tar.gz", ".tgz"])
        fuzzy = bool(self.match_cfg.get("fuzzy", True))

        matcher = Matcher(self.a)
        hits = matcher.find(C, kw, depth, auto_ext, fuzzy)
        if not hits:
            all_files = self.a.walk_files(C, depth)
            sugg = matcher.suggest(kw, all_files)
            tip = f"；相近的候选: {', '.join(sugg)}" if sugg else ""
            raise DeployError(
                f'未在源服务器的 {self._src_label()} 中找到匹配 "{kw}" 的文件'
                f'（查找深度 {depth} 层）{tip}',
                EXIT_NOMATCH,
            )

        if len(hits) > 1:
            log.warning("匹配到 %d 个候选：", len(hits))
            for i, (_, rel, ap, size) in enumerate(hits, 1):
                log.warning("  [%d] %s  (%s)  %s", i, rel, human_size(size), ap)
            pick = None
            if self.ask_hook is not None:
                pick = self.ask_hook(hits)
            if pick is None:
                if self.opts.yes or not sys.stdin.isatty():
                    raise DeployError(
                        "匹配到多个文件，非交互模式下无法选择。请给出更精确的名字，"
                        "例如带上目录或完整文件名。",
                        EXIT_NOMATCH,
                    )
                idx = input("请输入序号（直接回车取消）: ").strip()
                if not idx.isdigit() or not (1 <= int(idx) <= len(hits)):
                    raise DeployError("已取消：未选择有效序号", EXIT_NOMATCH)
                pick = int(idx)
            if not (1 <= pick <= len(hits)):
                raise DeployError("已取消：未选择有效序号", EXIT_NOMATCH)
            hits = [hits[pick - 1]]

        pri, rel, ap, size = hits[0]
        log.info("  命中: %s (%s)", ap, human_size(size))
        return rel, ap, size

    # ---------- Phase 3: 下载 ----------
    def download(self, remote: str, name: str, size: int) -> str:
        local = os.path.join(self.local_work, name)
        log.info("  下载中: %s", name)
        self._phase("download")
        self.a.get(remote, local, progress=self._progress_cb(name))
        got = os.path.getsize(local)
        if size >= 0 and got != size:
            raise DeployError(f"下载不完整: 期望 {size} 字节，实际 {got} 字节", EXIT_CONNECT)
        log.info("  下载完成: %s", human_size(got))
        return local

    # ---------- Phase 4: 解压 ----------
    def extract(self, local_pkg: str) -> Tuple[str, int, int]:
        dest = os.path.join(self.local_work, "extract")
        os.makedirs(dest, exist_ok=True)
        log.info("  校验包结构并解压...")
        self._phase("extract")
        n, sz = safe_extract(local_pkg, dest)
        log.info("  解压完成: %d 个文件, %s", n, human_size(sz))
        return dest, n, sz

    def locate(self, dest: str) -> Tuple[str, str]:
        self._phase("locate")
        ai_name = self.match_cfg.get("ai_dir_name", "AI")
        lib_name = self.match_cfg.get("lib_dir_name", "lib")
        so_name = self.match_cfg.get("so_name", "libai_service.so")
        max_depth = int(self.match_cfg.get("payload_max_depth", 3))
        ci = bool(self.match_cfg.get("case_insensitive", True))

        # 包解压后真正的产物在 sorting_algorithm/ 里，先切到该目录再匹配
        root_name = str(self.match_cfg.get("payload_root") or "").strip().strip("/")
        base = resolve_payload_root(dest, root_name, max_depth, ci)
        if not base:
            tops: List[str] = []
            try:
                with os.scandir(dest) as it:
                    tops = sorted(e.name for e in it if e.is_dir(follow_symlinks=False))
            except OSError:
                pass
            raise DeployError(
                f"解压目录中未找到 {root_name} 目录，包结构可能变了"
                f"（可用 match.payload_root 调整；当前顶层目录: {', '.join(tops) or '无'}）",
                EXIT_EXTRACT,
            )
        if root_name:
            log.info("  进入目录: %s", os.path.relpath(base, dest))

        ai, so = locate_payload(base, ai_name, lib_name, so_name, max_depth, ci)
        rel_base = os.path.relpath(base, dest)
        if not ai:
            listing = self._list_brief(base)
            raise DeployError(
                f"{rel_base} 中未找到 {ai_name} 文件夹，包结构可能变了"
                f"（忽略大小写={ci}；该目录下有: {listing}）",
                EXIT_EXTRACT,
            )
        if not so:
            listing = self._list_brief(base)
            raise DeployError(
                f"{rel_base} 中未找到 {so_name}"
                f"（忽略大小写={ci}；预期位置 */{lib_name}/；该目录下有: {listing}）",
                EXIT_EXTRACT,
            )

        log.info("  产物定位: AI=%s", os.path.relpath(ai, base))
        log.info("  产物定位: so=%s", os.path.relpath(so, base))
        if os.path.basename(ai) != ai_name:
            log.warning(
                "  包内 AI 目录实际名为 %r（配置 ai_dir_name=%r），目标服务器上仍按配置名就位；"
                "若业务要保留原来的大小写，请把 ai_dir_name 改成 %r",
                os.path.basename(ai), ai_name, os.path.basename(ai),
            )
        return ai, so

    @staticmethod
    def _list_brief(root: str, limit: int = 12) -> str:
        try:
            with os.scandir(root) as it:
                names = sorted(f"{e.name}/" if e.is_dir(follow_symlinks=False) else e.name for e in it)
        except OSError:
            return "无法读取"
        if not names:
            return "空目录"
        more = f" ...（共 {len(names)} 项）" if len(names) > limit else ""
        return ", ".join(names[:limit]) + more

    # ---------- 工具 ----------
    def _tree(self, root: str) -> List[Tuple[str, str, int]]:
        out = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for fn in sorted(filenames):
                fp = os.path.join(dirpath, fn)
                rel = os.path.relpath(fp, root).replace("\\", "/")
                out.append((rel, fp, os.path.getsize(fp)))
        return out

    def _upload_tree(self, tr: Transport, local_dir: str, remote_dir: str) -> List[Tuple[str, str]]:
        items = self._tree(local_dir)
        tr.makedirs(remote_dir)
        pairs = []
        for i, (rel, lp, _sz) in enumerate(items, 1):
            rp = posixpath.join(remote_dir, rel)
            tr.makedirs(posixpath.dirname(rp))
            log.debug("  上传 %d/%d %s", i, len(items), rel)
            tr.put(lp, rp, progress=self._progress_cb(f"{rel}（{i}/{len(items)}）"))
            pairs.append((lp, rp))
        return pairs

    def _verify(self, tr: Transport, pairs: List[Tuple[str, str]], label: str) -> None:
        if not pairs:
            raise DeployError(f"{label} 待校验列表为空", EXIT_VERIFY)
        if not self.behavior.get("verify_sha256", True):
            for lp, rp in pairs:
                if os.path.getsize(lp) != tr.size(rp):
                    raise DeployError(f"{label} 大小不一致: {rp}", EXIT_VERIFY)
            log.info("  %s 大小校验通过（%d 个文件）", label, len(pairs))
            return

        remote_hashes = tr.sha256_many([rp for _, rp in pairs])
        bad, skipped = [], 0
        for lp, rp in pairs:
            rh = remote_hashes.get(rp)
            if rh is None:
                skipped += 1
                if os.path.getsize(lp) != tr.size(rp):
                    bad.append(rp)
                continue
            if rh != sha256_file(lp):
                bad.append(rp)
        if bad:
            raise DeployError(
                f"{label} sha256 校验失败 {len(bad)} 个文件: " + ", ".join(bad[:3]),
                EXIT_VERIFY,
            )
        extra = f"（{skipped} 个仅大小校验）" if skipped else ""
        log.info("  %s 校验通过：%d 个文件%s", label, len(pairs), extra)

    def _keep_bak_days(self) -> float:
        """备份保留天数，默认 7 天。"""
        try:
            return float(self.behavior.get("keep_bak_days", 7))
        except (TypeError, ValueError):
            return 7.0

    def _cleanup_expired_baks(self, tr: Transport, parent: str, pattern: str) -> None:
        """删掉超过保留天数的 .bak 备份。

        pattern 只匹配本库自己的备份（如 libai_service.so*.bak.*），
        同目录下别的库不会被误删；解析不出时间的文件也保持不动。
        """
        days = self._keep_bak_days()
        if days <= 0:
            return
        cutoff = time.time() - days * 86400
        try:
            names = [n for n, is_dir in tr.listdir(parent)
                     if not is_dir and fnmatch.fnmatch(n, pattern) and ".bak." in n]
        except Exception:
            return

        for n in names:
            ts = bak_timestamp(n)
            if ts is None or ts >= cutoff:
                continue
            try:
                tr.remove(posixpath.join(parent, n))
                log.info("  清理过期备份（%g 天前）: %s", days, n)
            except Exception as e:
                log.warning("  清理备份失败 %s: %s", n, e)

    # ---------- Phase 5: 执行 ----------
    def execute(self, ai_local: str, so_local: str) -> None:
        """按配置顺序把产物分发到每个目标服务器。"""
        done: List[str] = []
        for tgt in self.targets:
            try:
                self._execute_target(tgt, ai_local, so_local)
            except DeployError as e:
                if done:
                    raise DeployError(
                        f"{e}（已完成的目标: {', '.join(done)}；目标 {tgt.name} 之后未执行）",
                        e.code,
                        e.detail,
                    ) from e
                raise
            done.append(tgt.name)
            self.summary["done"].append(tgt.name)

    def _execute_target(self, tgt: Target, ai_local: str, so_local: str) -> None:
        tr = tgt.tr
        assert tr is not None
        name = tgt.name
        F, G = tgt.ai_parent, tgt.lib
        ai_name = self.match_cfg.get("ai_dir_name", "AI")
        so_name = self.match_cfg.get("so_name", "libai_service.so")
        clean_glob = self.match_cfg.get("so_cleanup_glob", "libai_service.so*")

        log.info("=== 分发到服务器%s ===", name)
        final_ai = posixpath.join(F, ai_name)
        tmp_ai = posixpath.join(F, f".tmp_{ai_name}_{self.tag}")
        tmp_so = posixpath.join(G, f".tmp_{so_name}_{self.tag}")

        # 目标侧合法性
        if tr.exists(final_ai) and not tr.isdir(final_ai):
            raise DeployError(f"服务器{name} 上 {final_ai} 已存在但不是目录，请先人工处理", EXIT_CONFIG)
        if tr.exists(posixpath.join(G, so_name)) and tr.isdir(posixpath.join(G, so_name)):
            raise DeployError(f"服务器{name} 上 {posixpath.join(G, so_name)} 是目录，请先人工处理", EXIT_CONFIG)

        tx = Transaction(tr, self.tag)
        tx.temps += [tmp_ai, tmp_so]

        try:
            log.info("=== 上传到服务器%s 临时区 ===", name)
            self._phase("upload")
            pairs_ai = self._upload_tree(tr, ai_local, tmp_ai)
            tr.put(so_local, tmp_so, progress=self._progress_cb(so_name))
            pairs_so = [(so_local, tmp_so)]

            log.info("=== 校验（服务器%s）===", name)
            self._phase("verify")
            self._verify(tr, pairs_ai, f"{name}:{ai_name}/")
            self._verify(tr, pairs_so, f"{name}:{so_name}")

            log.info("=== 切换（备份 -> 就位，服务器%s）===", name)
            self._phase("switch")
            if tr.exists(final_ai):
                tx.backup(final_ai)
            tx.place(tmp_ai, final_ai)

            # 只备份当前正在用的这一个 so：
            # 每次部署给它加一个 .bak.<14位时间戳>，历史备份和旧版本文件都不动，
            # 名字不会滚雪球，也就不会撞上 Linux 255 字节上限
            final_so = posixpath.join(G, so_name)
            if tr.exists(final_so) and not tr.isdir(final_so):
                tx.backup(final_so)
                self.summary["bak"].append(final_so)
            else:
                log.debug("  %s 不存在，跳过备份", final_so)

            tx.place(tmp_so, final_so)

            # 故障注入点：仅用于回归测试回滚链路，生产环境不会触发
            if os.environ.get("DEPLOY_TEST_FAIL") == "after_place":
                raise DeployError("注入故障：切换完成后失败（测试回滚）", EXIT_CONFIG)

            log.info("=== 收尾（服务器%s）===", name)
            self._cleanup_expired_baks(tr, F, f"{ai_name}.bak.*")
            self._cleanup_expired_baks(tr, G, f"{clean_glob}.bak.*")
            log.info("  已清理过期备份（保留 %s 天）", self._keep_bak_days())

        except (DeployError, PermissionError, OSError) as e:
            log.error("服务器%s 执行失败，开始回滚: %s", name, e)
            tx.rollback()
            code = getattr(e, "code", EXIT_PERM if isinstance(e, PermissionError) else EXIT_CONFIG)
            raise DeployError(
                f"服务器{name} 执行失败已回滚：{e}",
                EXIT_VERIFY if code == EXIT_VERIFY else EXIT_ROLLBACK,
                getattr(e, "detail", ""),
            )
        finally:
            for tmp in (tmp_ai, tmp_so):
                try:
                    if tr.exists(tmp):
                        tr.remove(tmp)
                except Exception:
                    pass

    # ---------- 落包到落地目录 ----------
    def drop_package(self, local_pkg: str, name: str) -> List[str]:
        """把包落到每个目标的 landing 目录；landing 为空的目标跳过。"""
        out: List[str] = []
        for tgt in self.targets:
            if not tgt.landing:
                log.info("  目标 %s 未配置落地目录，跳过落包", tgt.name)
                continue
            out.append(self.drop_to_target(tgt, local_pkg, name))
        return out

    def drop_to_d(self, local_pkg: str, name: str) -> str:
        """兼容旧接口：落包到第一个目标。"""
        return self.drop_to_target(self.targets[0], local_pkg, name)

    def drop_to_target(self, tgt: Target, local_pkg: str, name: str) -> str:
        tr = tgt.tr
        assert tr is not None
        D = tgt.landing
        target = posixpath.join(D, name)
        log.info("=== 落地到服务器%s: %s ===", tgt.name, D)
        self._phase("drop")
        if tr.exists(target) and tr.isdir(target):
            raise DeployError(
                f"服务器{tgt.name} 落地目录下同名路径是目录而非文件: {target}，请先人工处理", EXIT_CONFIG)
        if tr.exists(target):
            same = tr.size(target) == os.path.getsize(local_pkg)
            if same and self.behavior.get("verify_sha256", True):
                rh = tr.sha256_many([target]).get(target)
                same = rh == sha256_file(local_pkg)
            if same:
                log.info("  %s 已存在且内容一致，跳过", target)
                return target
            bak = f"{target}.bak.{bak_tag(self.tag)}"
            tr.rename(target, bak)
            log.info("  旧包已备份: %s", posixpath.basename(bak))
        self._cleanup_stale_tmp(tr, D, name)
        tmp = posixpath.join(D, f".tmp_{name}_{self.tag}")
        try:
            tr.put(local_pkg, tmp)
            self._verify(tr, [(local_pkg, tmp)], f"{tgt.name}:{name}")
            tr.rename(tmp, target)
        except Exception:
            try:
                if tr.exists(tmp):
                    tr.remove(tmp)
            except Exception:
                pass
            raise
        # 落包后顺手清掉这个包过期的 .bak
        self._cleanup_expired_baks(tr, D, f"{name}.bak.*")
        log.info("  已放入: %s", target)
        return target

    def _cleanup_stale_tmp(self, tr: Transport, parent: str, name: str) -> None:
        """清掉上次失败残留的 .tmp_<name>_<tag>，避免把落地目录塞满。"""
        try:
            names = [n for n, is_dir in tr.listdir(parent)
                     if not is_dir and n.startswith(f".tmp_{name}_")]
        except Exception:
            return
        for n in names:
            p = posixpath.join(parent, n)
            try:
                tr.remove(p)
                log.info("  清理残留临时文件: %s", n)
            except Exception as e:
                log.warning("  清理残留临时文件失败 %s: %s", n, e)

    # ---------- 预览 ----------
    def build_plan(self, remote_pkg: str, size: int, ai_local: Optional[str],
                   so_local: Optional[str], drop) -> List[str]:
        """生成执行计划文本行，CLI 打印、Web 界面原样展示。

        drop 可以是 str（单目标）或 [(目标名, 落地路径), ...]（多目标）。
        """
        ai_name = self.match_cfg.get("ai_dir_name", "AI")
        so_name = self.match_cfg.get("so_name", "libai_service.so")

        drops: Dict[str, str] = {}
        if isinstance(drop, str):
            if len(self.targets) == 1:
                drops[self.targets[0].name] = drop
        else:
            for n, p in drop or []:
                drops[str(n)] = str(p)

        lines = ["", "=" * 62, " 执行计划预览", "=" * 62,
                 f" 源包      : {remote_pkg}  ({human_size(size)})",
                 f" 目标服务器: {', '.join(t.name for t in self.targets)}"]
        if ai_local:
            items = self._tree(ai_local)
            total = sum(s for _, _, s in items)
            lines.append(f" AI 目录   : {len(items)} 个文件, {human_size(total)}")
        if so_local:
            lines.append(f" so 文件   : {human_size(os.path.getsize(so_local))}")

        for tgt in self.targets:
            tr = tgt.tr
            lines.append("-" * 62)
            lines.append(f" 【目标 {tgt.label()}】 {str(tgt.conn.get('host') or '')}")
            lines.append(f" 落地目录  : {drops.get(tgt.name) or '（未配置，只分发不落包）'}")
            if ai_local:
                lines.append(f" AI 写入   : {tgt.ai_parent}/{ai_name}")
                if tr is not None and tr.exists(posixpath.join(tgt.ai_parent, ai_name)):
                    lines.append(f" 将备份    : {tgt.ai_parent}/{ai_name}"
                                 f" -> {ai_name}.bak.{bak_tag(self.tag)}")
            if so_local:
                lines.append(f" so 写入   : {tgt.lib}/{so_name}")
                if tr is not None and tr.exists(posixpath.join(tgt.lib, so_name)):
                    lines.append(f" 将备份    : {tgt.lib}/{so_name}"
                                 f" -> {so_name}.bak.{bak_tag(self.tag)}")
                lines.append(f" 备份清理  : 超过 {self._keep_bak_days():g} 天的 .bak 自动删除")

        lines.append("=" * 62)
        return lines

    def preview(self, remote_pkg: str, size: int, ai_local: Optional[str],
                so_local: Optional[str], drop: str) -> bool:
        lines = self.build_plan(remote_pkg, size, ai_local, so_local, drop)
        print("\n".join(lines))

        if self.opts.dry_run:
            log.info("dry-run 模式，未做任何修改")
            return False
        if self.opts.yes or not self.behavior.get("confirm", True):
            return True
        if self.confirm_hook is not None:
            ok = bool(self.confirm_hook(lines))
            if not ok:
                log.info("已取消，未做任何修改")
            return ok
        try:
            ans = input("确认执行？输入 y 继续，其他任意键取消: ").strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            log.info("已取消，未做任何修改")
            return False
        return True

    # ---------- 入口 ----------
    def run(self) -> int:
        self._build()
        try:
            self._phase("preflight")
            self.preflight()

            log.info("=== 匹配 ===")
            self._phase("match")
            rel, remote_pkg, size = self.resolve()
            name = posixpath.basename(rel)

            pkg_local = self.download(remote_pkg, name, size)

            drop_plan = [(t.name, posixpath.join(t.landing, name)) for t in self.targets if t.landing]

            if not is_tar_name(name):
                log.info("命中文件不是 tar 包（%s），只落地到目标服务器，不做分发", name)
                if self.opts.dry_run:
                    for n, p in drop_plan:
                        log.info("dry-run：将把 %s 放入 服务器%s: %s", name, n, p)
                    return EXIT_OK
                if not self.preview(remote_pkg, size, None, None, drop_plan):
                    return EXIT_OK
                self.drop_package(pkg_local, name)
                self._phase("done")
                self.summary["package"] = remote_pkg
                self.summary["dropped"] = [p for _, p in drop_plan]
                self.report()
                return EXIT_OK

            dest, _n, _sz = self.extract(pkg_local)
            ai_local, so_local = self.locate(dest)

            if not self.preview(remote_pkg, size, ai_local, so_local, drop_plan):
                self._phase("cancelled")
                return EXIT_OK

            self.summary["dropped"] = self.drop_package(pkg_local, name)
            self.execute(ai_local, so_local)
            self._phase("done")

            self.summary.update({
                "package": remote_pkg,
                "ai_files": len(self._tree(ai_local)),
                "ai_size": sum(s for _, _, s in self._tree(ai_local)),
                "so_size": os.path.getsize(so_local),
            })
            self.report()
            return EXIT_OK

        except DeployError as e:
            self._phase("failed")
            log.error("✗ %s", e)
            if e.detail:
                log.warning("详情: %s", e.detail.strip()[:500])
            log.error("日志: %s", getattr(self, "log_file", "-"))
            return e.code
        except KeyboardInterrupt:
            self._phase("failed")
            log.error("用户中断")
            return EXIT_ROLLBACK
        finally:
            for _label, tr in self._all_transports():
                try:
                    tr and tr.close()
                except Exception:
                    pass
            if self.local_work and os.path.isdir(self.local_work) and not self.opts.keep_work:
                # Windows 上文件句柄可能延迟释放，重试几次再放弃
                for _ in range(3):
                    shutil.rmtree(self.local_work, ignore_errors=True)
                    if not os.path.exists(self.local_work):
                        break
                    time.sleep(0.3)
                if os.path.exists(self.local_work):
                    log.warning("临时目录未能完全清理，请手工删除: %s", self.local_work)

    def report(self) -> None:
        ai_name = self.match_cfg.get("ai_dir_name", "AI")
        so_name = self.match_cfg.get("so_name", "libai_service.so")
        pkg = self.summary.get("package", "")
        print("\n" + "=" * 62)
        print(" 部署完成")
        print("=" * 62)
        print(f" 源包      : {pkg or '-'}")
        for p in self.summary.get("dropped") or []:
            print(f" 落地      : {p}")
        for t in self.targets:
            print("-" * 62)
            print(f" 【目标 {t.label()}】 {str(t.conn.get('host') or '')}")
            if self.summary.get("ai_files"):
                print(f" AI 目录   : {self.summary['ai_files']} 个文件, {human_size(self.summary['ai_size'])}")
                print(f"             -> {t.ai_parent}/{ai_name}")
            if self.summary.get("so_size"):
                print(f" so        : {human_size(self.summary['so_size'])}")
                print(f"             -> {t.lib}/{so_name}")
        if self.summary.get("bak"):
            print("-" * 62)
            print(f" 备份      : {len(self.summary['bak'])} 个旧文件已改名为 *.bak.{self.tag}")
        print("=" * 62)


# ============================================================
# CLI
# ============================================================
def load_config(path: str) -> dict:
    if yaml is None:
        raise DeployError("缺少 pyyaml，请执行: python -m pip install pyyaml", EXIT_CONFIG)
    if not os.path.isfile(path):
        raise DeployError(f"配置文件不存在: {path}", EXIT_CONFIG)
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if not isinstance(cfg, dict):
        raise DeployError("配置文件格式错误：顶层必须是字典", EXIT_CONFIG)
    return cfg


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="从源服务器查找文件/tar 包并分发到目标服务器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例: python deploy_ai.py ai_pkg_20261107 --dry-run",
    )
    p.add_argument("name", nargs="?", help="文件名或包名（无需后缀，会自动补 .tar.gz/.tar/.tgz）")
    p.add_argument("-c", "--config", default="config.yaml", help="配置文件路径，默认 config.yaml")
    p.add_argument("-y", "--yes", action="store_true", help="跳过确认，直接执行")
    p.add_argument("--dry-run", action="store_true", help="只打印计划，不改动任何文件")
    p.add_argument("--keep-work", action="store_true", help="保留本地临时目录（排查用）")
    p.add_argument("--transport", choices=["sftp", "ftp", "s3", "local"], help="覆盖配置里的传输方式")
    p.add_argument("-t", "--target", default="", help="只分发到指定目标（targets 里的 name，逗号分隔；默认全部）")
    p.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    args = parse_args(argv)

    try:
        cfg = load_config(args.config)
        log_dir = cfg.get("logs", {}).get("dir", "logs")
        log_file = setup_logging(log_dir, args.verbose)
        log.info("配置文件: %s", os.path.abspath(args.config))
        log.info("日志文件: %s", log_file)

        if not args.transport:
            args.transport = cfg.get("transport", "sftp")
        else:
            # --transport 同时决定用哪一套 servers.source.<名字>
            cfg["transport"] = args.transport

        if not args.name:
            if not sys.stdin.isatty():
                raise DeployError("非交互模式必须提供文件名，例如: python deploy_ai.py ai_pkg", EXIT_CONFIG)
            args.name = input("请输入要分发的文件名或包名: ").strip()
        if not args.name:
            raise DeployError("文件名不能为空", EXIT_CONFIG)

        d = Deployer(cfg, args)
        d.log_file = log_file
        return d.run()
    except DeployError as e:
        logging.getLogger("deploy").error("✗ %s", e)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
