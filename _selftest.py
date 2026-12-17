#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地回归测试：用 local 传输模式模拟 A/B 两台机器，覆盖正常与异常路径。
运行: python _selftest.py
"""

import os
import shutil
import subprocess
import sys
import tarfile
import io

HERE = os.path.dirname(os.path.abspath(__file__))
MOCK = os.path.join(HERE, "_mock")
A_PKGS = os.path.join(MOCK, "a", "pkgs")
B_IN = os.path.join(MOCK, "b", "incoming")
B_F = os.path.join(MOCK, "b", "target")
B_G = os.path.join(B_F, "lib")
CFG = os.path.join(HERE, "_config_local.yaml")

# 备份清理基准：1 小时前应保留，8 天前应被清掉
import time as _time

BAK_RECENT = _time.strftime("%Y%m%d%H%M%S", _time.localtime(_time.time() - 3600))
BAK_OLD = _time.strftime("%Y%m%d%H%M%S", _time.localtime(_time.time() - 8 * 86400))

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  [PASS] " if cond else "  [FAIL] ") + name + (("  " + extra) if extra and not cond else ""))


def _mp_grab(state_path, idx, barrier, q):
    """多进程抢锁的子进程入口（必须定义在顶层，spawn 模式才能 pickle）。"""
    import deploy_lock
    lk = deploy_lock.DeployLock(state_path=state_path)
    barrier.wait()
    ok, _info = lk.acquire(["shared"], "mp-%d" % idx, "proc-%d" % idx)
    q.put(bool(ok))


def build_env():
    shutil.rmtree(MOCK, ignore_errors=True)
    # 锁状态文件跨进程共享，测试开始前清掉，避免上次运行的残留挡住部署
    shutil.rmtree(os.path.join(HERE, "_state"), ignore_errors=True)
    for d in (A_PKGS, B_IN, B_F, B_G):
        os.makedirs(d, exist_ok=True)

    # 目标机 lib 目录预置备份，验证两条新规则：
    # 1 小时前的备份应保留，8 天前的应被清理
    with open(os.path.join(B_G, f"libai_service.so.bak.{BAK_RECENT}"), "wb") as f:
        f.write(b"RECENT_BAK")
    with open(os.path.join(B_G, f"libai_service.so.bak.{BAK_OLD}"), "wb") as f:
        f.write(b"OLD_BAK")
    # 不带 .bak 的旧版本文件：新规则下不再被备份，应原样保留
    with open(os.path.join(B_G, "libai_service.so-4.2.1"), "wb") as f:
        f.write(b"OLD_VERSION_SO")

    # 解压源：release/sorting_algorithm/AI/* + release/sorting_algorithm/lib/libai_service.so
    src = os.path.join(MOCK, "_src")
    base = os.path.join(src, "release", "sorting_algorithm")
    os.makedirs(os.path.join(base, "AI"), exist_ok=True)
    os.makedirs(os.path.join(base, "lib"), exist_ok=True)
    with open(os.path.join(base, "AI", "model.bin"), "wb") as f:
        f.write(b"NEW_AI_MODEL" * 1000)
    with open(os.path.join(base, "AI", "config.json"), "w", encoding="utf-8") as f:
        f.write('{"version": "2.0"}')
    with open(os.path.join(base, "lib", "libai_service.so"), "wb") as f:
        f.write(b"NEW_SO_CONTENT" * 500)

    # A 服务器：正常包 + 干扰文件
    pkg = os.path.join(A_PKGS, "ai_pkg_20261107.tar.gz")
    with tarfile.open(pkg, "w:gz") as tf:
        tf.add(os.path.join(src, "release"), arcname="release")
    with open(os.path.join(A_PKGS, "readme.txt"), "w", encoding="utf-8") as f:
        f.write("not a package")

    # 缺少 sorting_algorithm 的包（AI/lib 直接在顶层）
    src2 = os.path.join(MOCK, "_src2", "release")
    os.makedirs(os.path.join(src2, "AI"), exist_ok=True)
    os.makedirs(os.path.join(src2, "lib"), exist_ok=True)
    with open(os.path.join(src2, "AI", "model.bin"), "wb") as f:
        f.write(b"NOSUB_AI")
    with open(os.path.join(src2, "lib", "libai_service.so"), "wb") as f:
        f.write(b"NOSUB_SO")
    with tarfile.open(os.path.join(A_PKGS, "nosub_pkg.tar.gz"), "w:gz") as tf:
        tf.add(src2, arcname="release")

    # 大小写不一致的包：Ai / Lib
    src3 = os.path.join(MOCK, "_src3", "release", "sorting_algorithm")
    os.makedirs(os.path.join(src3, "Ai"), exist_ok=True)
    os.makedirs(os.path.join(src3, "Lib"), exist_ok=True)
    with open(os.path.join(src3, "Ai", "model.bin"), "wb") as f:
        f.write(b"CASE_AI")
    with open(os.path.join(src3, "Lib", "libai_service.so"), "wb") as f:
        f.write(b"CASE_SO")
    with tarfile.open(os.path.join(A_PKGS, "case_pkg.tar.gz"), "w:gz") as tf:
        tf.add(os.path.join(MOCK, "_src3", "release"), arcname="release")

    # 损坏包
    with open(os.path.join(A_PKGS, "broken_pkg.tar.gz"), "wb") as f:
        f.write(b"\x1f\x8b\x08\x00" + b"garbage" * 200)

    # 非 tar 的普通文件
    with open(os.path.join(A_PKGS, "plain_20261107.bin"), "wb") as f:
        f.write(b"PLAIN" * 50)

    # B 服务器：旧版本内容
    os.makedirs(os.path.join(B_F, "AI"), exist_ok=True)
    with open(os.path.join(B_F, "AI", "old.txt"), "w", encoding="utf-8") as f:
        f.write("OLD_AI")
    with open(os.path.join(B_G, "libai_service.so"), "wb") as f:
        f.write(b"OLD_SO")
    with open(os.path.join(B_G, "libai_service.so.1.0"), "wb") as f:
        f.write(b"OLD_SO_VER")
    with open(os.path.join(B_G, "libother.so"), "wb") as f:
        f.write(b"KEEP_ME")

    with open(CFG, "w", encoding="utf-8") as f:
        f.write(f"""transport: "local"
server_a: {{host: "", user: ""}}
server_b: {{host: "", user: ""}}
paths:
  C: "{A_PKGS.replace(chr(92), '/')}"
  D: "{B_IN.replace(chr(92), '/')}"
  F: "{B_F.replace(chr(92), '/')}"
  G: "{B_G.replace(chr(92), '/')}"
match:
  auto_ext: [".tar.gz", ".tar", ".tgz"]
  fuzzy: true
  search_depth: 1
  payload_root: "sorting_algorithm"
  ai_dir_name: "AI"
  lib_dir_name: "lib"
  so_name: "libai_service.so"
  so_cleanup_glob: "libai_service.so*"
  payload_max_depth: 3
  case_insensitive: true
behavior:
  confirm: false
  keep_bak_days: 7
  sudo: false
  lock_hours: 2
  verify_sha256: true
  retries: 2
work: {{dir: "_work"}}
logs: {{dir: "_logs"}}
""")


def run(args, expect):
    # Windows 下子进程默认按 cp936 输出，父进程按 utf-8 解码会变乱码
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, os.path.join(HERE, "deploy_ai.py")] + args,
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=env)
    return r


def wait_event(task, etype, timeout=30):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if any(e["type"] == etype for e in task.since(0)):
            return True
        if task.done:
            return False
        time.sleep(0.05)
    return False


def main():
    print("构建测试环境...")
    build_env()
    tag_ok = True

    # ---------- 用例1：正常分发（只给主名，fuzzy + 扩展名补全）----------
    print("\n用例1 正常分发: ai_pkg")
    r = run(["--config", CFG, "-y", "ai_pkg"], 0)
    check("退出码 0", r.returncode == 0, f"rc={r.returncode}\n{r.stdout[-1500:]}\n{r.stderr[-800:]}")
    ai_new = os.path.join(B_F, "AI", "model.bin")
    check("F/AI/model.bin 已就位", os.path.isfile(ai_new))
    check("F/AI/config.json 已就位", os.path.isfile(os.path.join(B_F, "AI", "config.json")))
    check("旧 AI 内容已消失", not os.path.isfile(os.path.join(B_F, "AI", "old.txt")))
    baks = [n for n in os.listdir(B_F) if n.startswith("AI.bak.")]
    check("旧 AI 目录有备份", len(baks) == 1, str(baks))
    if baks:
        check("备份里保留了旧内容", os.path.isfile(os.path.join(B_F, baks[0], "old.txt")))
    so = os.path.join(B_G, "libai_service.so")
    check("G 新 so 已就位", open(so, "rb").read().startswith(b"NEW_SO_CONTENT"))
    check("G 的 libother.so 未被误删", os.path.isfile(os.path.join(B_G, "libother.so")))
    g_names = os.listdir(B_G)
    baks = [n for n in g_names if n.startswith("libai_service.so.bak.")]
    check("部署时只备份当前 so", len(baks) == 2, str(baks))
    check("备份名是 14 位时间戳",
          all(len(n.split(".bak.")[-1]) == 14 for n in baks), str(baks))
    check("超过 7 天的备份被清掉",
          f"libai_service.so.bak.{BAK_OLD}" not in g_names,
          str([n for n in g_names if "bak" in n])[:200])
    check("7 天内的备份保留",
          f"libai_service.so.bak.{BAK_RECENT}" in g_names)
    check("旧版本 so 不再被备份",
          not any(n.startswith("libai_service.so.1.0.bak.") for n in g_names))
    check("旧版本文件原样保留",
          "libai_service.so-4.2.1" in g_names and "libai_service.so.1.0" in g_names)
    check("D 中有原始包", os.path.isfile(os.path.join(B_IN, "ai_pkg_20261107.tar.gz")))
    check("本地临时目录已清理", not os.path.isdir(os.path.join(HERE, "_work", "")) or
          not os.listdir(os.path.join(HERE, "_work")))

    # ---------- 用例2：未匹配 ----------
    print("\n用例2 未匹配: 不存在的名字")
    r = run(["--config", CFG, "-y", "no_such_pkg"], 1)
    check("退出码 1", r.returncode == 1, f"rc={r.returncode}\n{r.stdout[-1200:]}")
    check("提示中含未匹配说明", "找到匹配" in r.stdout or "找到匹配" in r.stderr)

    # ---------- 用例3：损坏包 ----------
    print("\n用例3 损坏包")
    r = run(["--config", CFG, "-y", "broken_pkg"], 3)
    check("退出码 3", r.returncode == 3, f"rc={r.returncode}\n{r.stdout[-1200:]}")
    check("提示解压失败", "解压失败" in r.stdout or "解压失败" in r.stderr)

    # ---------- 用例4：dry-run 不改动 ----------
    print("\n用例4 dry-run")
    before_so = open(so, "rb").read()
    r = run(["--config", CFG, "--dry-run", "ai_pkg"], 0)
    check("退出码 0", r.returncode == 0, f"rc={r.returncode}\n{r.stdout[-1200:]}")
    check("dry-run 打印了计划", "执行计划预览" in r.stdout)
    check("dry-run 未改动 so", open(so, "rb").read() == before_so)
    check("dry-run 未上传到 D", len([n for n in os.listdir(B_IN) if n.startswith("ai_pkg")]) == 1)

    # ---------- 用例5：非 tar 文件只落地 ----------
    print("\n用例5 非 tar 文件")
    r = run(["--config", CFG, "-y", "plain_20261107.bin"], 0)
    check("退出码 0", r.returncode == 0, f"rc={r.returncode}\n{r.stdout[-1200:]}")
    check("文件已落地 D", os.path.isfile(os.path.join(B_IN, "plain_20261107.bin")))
    check("未触碰 AI 目录", os.path.isfile(os.path.join(B_F, "AI", "model.bin")))

    # ---------- 用例6：目录不存在 ----------
    print("\n用例6 目标目录缺失")
    cfg2 = os.path.join(HERE, "_config_bad.yaml")
    txt = open(CFG, encoding="utf-8").read().replace(
        B_G.replace("\\", "/"), B_G.replace("\\", "/") + "/not_exist")
    open(cfg2, "w", encoding="utf-8").write(txt)
    r = run(["--config", cfg2, "-y", "ai_pkg"], 1)
    check("退出码 1（目录不存在）", r.returncode == 1, f"rc={r.returncode}\n{r.stdout[-1200:]}")
    check("提示目录不存在", "目录不存在" in r.stdout or "目录不存在" in r.stderr)
    os.remove(cfg2)

    # ---------- 用例7：切换后失败 -> 自动回滚 ----------
    print("\n用例7 回滚（切换完成后注入失败）")
    build_env()
    env = dict(os.environ, DEPLOY_TEST_FAIL="after_place")
    r = subprocess.run([sys.executable, os.path.join(HERE, "deploy_ai.py"),
                        "--config", CFG, "-y", "ai_pkg"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    check("退出码 6（已回滚）", r.returncode == 6, f"rc={r.returncode}\n{r.stdout[-2000:]}")
    check("旧 AI 已恢复", os.path.isfile(os.path.join(B_F, "AI", "old.txt")))
    check("新 AI 已撤销", not os.path.isfile(os.path.join(B_F, "AI", "model.bin")))
    check("G 旧 so 已恢复", open(os.path.join(B_G, "libai_service.so"), "rb").read() == b"OLD_SO")
    check("G 版本库已恢复原名", os.path.isfile(os.path.join(B_G, "libai_service.so.1.0")))
    check("无残留备份目录", not [n for n in os.listdir(B_F) if n.startswith("AI.bak.")])
    check("无残留临时目录", not [n for n in os.listdir(B_F) if n.startswith(".tmp_")])

    # ---------- 用例8：SFTP 层路径分解 ----------
    print("\n用例8 SFTP makedirs 路径分解")
    import deploy_ai as mod

    class FakeSFTP:
        def __init__(self):
            self.exists = set(["/"])
            self.made = []

        def stat(self, p):
            if p in self.exists:
                return type("S", (), {"st_mode": 0o40755, "st_size": 0})()
            raise IOError("no such file")

        def mkdir(self, p):
            self.made.append(p)
            self.exists.add(p)

    tr = mod.SFTPTransport({"host": "x", "user": "y"})
    tr._sftp = FakeSFTP()
    tr.makedirs("/opt/app/AI")
    check("目录创建顺序正确", tr._sftp.made == ["/opt", "/opt/app", "/opt/app/AI"], str(tr._sftp.made))
    tr.makedirs("/opt/app/AI")
    check("已存在目录不重复创建", len(tr._sftp.made) == 3)

    # ---------- 用例9：包内缺少 sorting_algorithm ----------
    print("\n用例9 缺少 payload_root 目录")
    r = run(["--config", CFG, "-y", "nosub_pkg"], 3)
    check("退出码 3", r.returncode == 3, f"rc={r.returncode}\n{r.stdout[-1500:]}")
    out = r.stdout + r.stderr
    check("提示未找到 sorting_algorithm", "sorting_algorithm" in out)
    check("未把包当成成功分发", not os.path.isfile(os.path.join(B_F, "AI", "model.bin"))
          or open(os.path.join(B_F, "AI", "model.bin"), "rb").read() != b"NOSUB_AI")

    # ---------- 用例10：payload_root 定位（含多套一层父目录）----------
    print("\n用例10 payload_root 定位")
    tmp_root = os.path.join(MOCK, "_root_probe")
    os.makedirs(os.path.join(tmp_root, "outer", "sorting_algorithm", "AI"), exist_ok=True)
    got = mod.resolve_payload_root(tmp_root, "sorting_algorithm", 3)
    check("隔着父目录也能找到", os.path.normpath(got) ==
          os.path.normpath(os.path.join(tmp_root, "outer", "sorting_algorithm")), got)
    check("为空时直接用解压根", mod.resolve_payload_root(tmp_root, "", 3) == tmp_root)
    check("找不到返回空串", mod.resolve_payload_root(tmp_root, "no_such_dir", 3) == "")

    # ---------- 用例11：包内目录名大小写不一致（Ai / Lib）----------
    print("\n用例11 大小写不一致的包")
    r = run(["--config", CFG, "-y", "case_pkg"], 0)
    check("退出码 0", r.returncode == 0, f"rc={r.returncode}\n{r.stdout[-1500:]}\n{r.stderr[-800:]}")
    model = os.path.join(B_F, "AI", "model.bin")
    check("Ai 目录已被识别并上传", os.path.isfile(model))
    if os.path.isfile(model):
        check("上传的是新内容", open(model, "rb").read() == b"CASE_AI")
    so = os.path.join(B_G, "libai_service.so")
    check("Lib 下的 so 已被识别", open(so, "rb").read() == b"CASE_SO")
    check("提示了实际目录名", "实际名为" in r.stdout)

    # ---------- 用例12：sudo 需密码时自动降级 ----------
    print("\n用例12 sudo 降级")

    class FakeTr:
        def __init__(self, ok):
            self.sudo = True
            self._ok = ok

        def sudo_ok(self):
            return self._ok

    def _mk(tr_a, tr_b, fallback):
        d = mod.Deployer.__new__(mod.Deployer)
        d.a = tr_a
        d.targets = [mod.Target("B", {}, "", "", "")]
        d.targets[0].tr = tr_b
        d.behavior = {"sudo_fallback": fallback}
        return d

    d = _mk(FakeTr(True), FakeTr(False), True)
    d._check_sudo()
    check("可用的一端保持 sudo", d.a.sudo is True)
    check("不可用的一端自动关闭 sudo", d.targets[0].tr.sudo is False)

    d2 = _mk(FakeTr(False), FakeTr(True), False)
    try:
        d2._check_sudo()
        check("sudo_fallback=false 时报错退出", False)
    except mod.DeployError as e:
        check("sudo_fallback=false 时报错退出", e.code == mod.EXIT_PERM, str(e.code))

    # ---------- 用例13：非 sudo 时 rename 走 SFTP，不依赖远端 shell ----------
    print("\n用例13 rename 走 SFTP")

    class FakeSFTP2:
        def __init__(self):
            self.renamed = []
            self.files = {"/tmp/a"}

        def stat(self, p):
            if p in self.files:
                return type("S", (), {"st_mode": 0o100644, "st_size": 1, "st_mtime": 0})()
            raise IOError("no such file")

        def rename(self, s, d):
            self.renamed.append((s, d))

    tr2 = mod.SFTPTransport({"host": "x", "user": "y"})
    tr2._sftp = FakeSFTP2()
    tr2.rename("/tmp/a", "/data/a")
    check("SFTP rename 被调用", tr2._sftp.renamed == [("/tmp/a", "/data/a")], str(tr2._sftp.renamed))

    # ---------- 用例14：Web 控制台（local 传输，含确认闸门与 SSE）----------
    print("\n用例14 Web 控制台部署流程")
    try:
        import webapp
    except ImportError as e:
        webapp = None
        check("flask 可用", False, str(e))

    if webapp is not None:
        build_env()
        webapp.DEFAULT_CONFIG = CFG
        webapp._PKG_CACHE.update(at=0.0, items=[])
        c = webapp.app.test_client()

        r = c.get("/")
        check("首页可访问", r.status_code == 200 and b"/static/app.js" in r.data)
        check("样式可访问", c.get("/static/style.css").status_code == 200)

        d = c.get("/api/config").get_json() or {}
        check("配置接口正常", bool(d.get("ok")), str(d)[:200])
        check("阶段定义齐全", len(d.get("stages") or []) == 10, str(len(d.get("stages") or [])))

        d = c.get("/api/packages").get_json() or {}
        names = [i["name"] for i in (d.get("items") or [])]
        check("包列表可读", "ai_pkg_20261107.tar.gz" in names, str(names)[:200])

        r = c.post("/api/deploy", json={"name": "ai_pkg_20261107.tar.gz"})
        d = r.get_json() or {}
        check("部署任务已创建", r.status_code == 200 and bool(d.get("task_id")), str(r.status_code))
        tid = d.get("task_id")
        task = webapp.TASKS.get(tid)

        check("流程停在人工确认", wait_event(task, "await_confirm", 60))
        check("并发部署被拒绝", c.post("/api/deploy", json={"name": "x"}).status_code == 409)
        check("确认接口可用", c.post(f"/api/task/{tid}/confirm", json={"approve": True}).status_code == 200)

        for _ in range(600):
            if task.done:
                break
            import time as _t
            _t.sleep(0.1)
        check("任务已结束", task.done)
        check("退出码 0", task.rc == 0, f"rc={task.rc}")
        check("F/AI 已就位", os.path.isfile(os.path.join(B_F, "AI", "model.bin")))
        check("部署结束后锁已释放", not webapp.DEPLOY_LOCK.status(),
              str(webapp.DEPLOY_LOCK.status())[:200])
        r = c.post("/api/deploy", json={"name": "ai_pkg_20261107.tar.gz", "dry_run": True})
        check("结束后可立即再次部署", r.status_code == 200, str(r.status_code))
        t2 = webapp.TASKS.get((r.get_json() or {}).get("task_id") or "")
        for _ in range(600):        # 等这个 dry-run 任务收尾，避免影响后续用例
            if t2 is None or t2.done:
                break
            import time as _t
            _t.sleep(0.05)

        body = b"".join(c.get(f"/api/stream/{tid}").response).decode("utf-8", "replace")
        check("SSE 含阶段事件", '"type": "phase"' in body)
        check("SSE 含日志事件", '"type": "log"' in body)
        check("SSE 含结束事件", '"type": "end"' in body)

        check("空包名被拒绝", c.post("/api/deploy", json={}).status_code == 400)
        check("未知任务返回 404", c.get("/api/stream/nope").status_code == 404)
        check("工作目录越界被拒绝",
              c.post("/api/exec", json={"command": "ls", "cwd": "/root"}).status_code == 400)

    # ---------- 用例15：账号密码登录 ----------
    if webapp is not None:
        print("\n用例15 登录鉴权")
        webapp.AUTH_USER = "admin"
        webapp.AUTH_PASS_SHA = webapp._sha256("p@ss")
        webapp.SESSION_SECRET = "unit-test-secret"
        webapp.ACCESS_TOKEN = ""
        webapp.AUTH_REQUIRED = True
        webapp.LOGIN_FAILS.clear()

        c = webapp.app.test_client()
        check("未登录首页跳登录页", c.get("/").status_code == 302)
        check("登录页可访问", c.get("/login").status_code == 200)
        check("未登录接口 401", c.get("/api/config").status_code == 401)
        check("未知路径也拦截", c.get("/api/packages").status_code == 401)

        r = c.post("/login", data={"username": "admin", "password": "wrong"})
        check("密码错误被拒", "err" in (r.headers.get("Location") or ""), r.headers.get("Location", ""))
        r = c.post("/login", data={"username": "admin", "password": "p@ss", "remember": "1"})
        check("密码正确放行", r.headers.get("Location") == "/", r.headers.get("Location", ""))
        check("登录后首页 200", c.get("/").status_code == 200)
        check("登录后接口 200", c.get("/api/config").status_code == 200)

        c.post("/logout")
        check("退出后接口 401", c.get("/api/config").status_code == 401)

        c2 = webapp.app.test_client()
        c2.set_cookie("ai_console_session", "admin|1|deadbeef")
        check("伪造会话被拒", c2.get("/api/config").status_code == 401)

        webapp.LOGIN_FAILS.clear()
        for _ in range(webapp.FAIL_LIMIT):
            c.post("/login", data={"username": "admin", "password": "x"})
        r = c.post("/login", data={"username": "admin", "password": "p@ss"})
        check("连续失败后被锁", "err" in (r.headers.get("Location") or ""))

        webapp.AUTH_REQUIRED = False
        webapp.LOGIN_FAILS.clear()

    # ---------- 用例16：部署锁（租约 / 卡死判定 / 多网页同步）----------
    print("\n用例16 部署锁")
    dl = None
    try:
        import deploy_lock as dl
    except ImportError as e:
        check("deploy_lock 可用", False, str(e))

    if dl is not None:
        import threading as _th
        import time as _t

        # 16.1 资源粒度：同目标互斥、不同目标并行、全量被单目标挡住
        lk = dl.DeployLock(ttl=2.0, beat_interval=0.05, stall_timeout=0.4,
                           hard_timeout=10.0, confirm_timeout=0.3, reap_interval=10.0)
        ta = dl.DeployLock.target_res("A")
        tc = dl.DeployLock.target_res("C")
        ok, i1 = lk.acquire([ta], "t1", "u1", eta_sec=60)
        check("首次占锁成功", ok and i1.get("fencing") == 1, str(i1))
        ok2, busy = lk.acquire([ta], "t2", "u2")
        check("同目标被拒绝", not ok2)
        check("拒绝信息带剩余时间", int(busy.get("remaining_sec", 0)) > 0, str(busy))
        check("拒绝信息带持有者", busy.get("owner") == "u1", str(busy))
        ok3, _ = lk.acquire([tc], "t3", "u3")
        check("不同目标可并行", ok3)
        ok4, _ = lk.acquire([dl.DeployLock.GLOBAL, ta, tc], "t4", "u4")
        check("全量部署被占用目标挡住", not ok4)

        # 16.2 正常释放后立即可用
        check("释放成功", lk.release([ta], "t1", i1["fencing"]))
        ok5, i5 = lk.acquire([ta], "t5", "u5")
        check("释放后可再次占锁", ok5)
        check("fencing 单调递增", i5["fencing"] > i1["fencing"], str(i5))

        # 16.3 持续心跳 + 进展不会被误判
        for _ in range(6):
            _t.sleep(0.1)
            lk.beat([ta], i5["fencing"])
            lk.touch("t5")
        dead = lk.reap()
        check("持续心跳不会被误判",
              not any(r["task_id"] == "t5" for r, _ in dead),
              str([(r["task_id"], why) for r, why in dead]))

        # 16.4 无进展（线程还活着）-> 判定卡死
        _t.sleep(0.6)
        dead = lk.reap()
        check("无进展任务被判卡死", any(r == "stalled" for _, r in dead),
              str([r for _, r in dead]))
        ok6, _ = lk.acquire([ta], "t6", "u6")
        check("卡死回收后可再次占锁", ok6)

        # 16.5 心跳停止 -> 租约过期回收
        lk2 = dl.DeployLock(ttl=0.2, stall_timeout=10.0, hard_timeout=10.0,
                            reap_interval=10.0)
        lk2.acquire(["x"], "l1", "u1")
        _t.sleep(0.35)
        check("心跳中断后租约过期",
              any(r == "lease_expired" for _, r in lk2.reap()))

        # 16.6 线程已退出但没释放锁 -> 立即回收（“执行完还提示占用”）
        lk3 = dl.DeployLock(ttl=10.0, stall_timeout=10.0, hard_timeout=10.0,
                            reap_interval=10.0, dead_grace=0.05)
        th = _th.Thread(target=lambda: None)
        th.start()
        th.join()
        lk3.acquire(["y"], "l2", "u2", thread=th)
        _t.sleep(0.15)
        check("线程退出未释放会被回收",
              any(r == "thread_gone" for _, r in lk3.reap()))

        # 16.7 超过绝对上限 -> 强制回收
        lk4 = dl.DeployLock(ttl=10.0, stall_timeout=10.0, hard_timeout=0.3,
                            reap_interval=10.0)
        lk4.acquire(["z"], "l3", "u3")
        _t.sleep(0.45)
        check("超硬超时被回收", any(r == "hard_timeout" for _, r in lk4.reap()))

        # 16.8 强制结束 + 事件广播
        lk.reap()          # 清掉前面用例残留的锁
        seen = []
        lk.subscribe(lambda e, d: seen.append(e))
        ok7, i7 = lk.acquire([dl.DeployLock.target_res("F")], "t7", "u7")
        lk.release([dl.DeployLock.target_res("F")], "t7", i7["fencing"])
        check("占锁/释放有事件", "acquired" in seen and "released" in seen, str(seen))
        lk.acquire([dl.DeployLock.target_res("G")], "t8", "u8")
        rec = lk.force(task_id="t8", by="admin")
        check("强制结束返回被清记录", bool(rec) and rec.get("task_id") == "t8", str(rec))
        check("强制结束后锁为空", not lk.status())

        # 16.9 HTTP 层：409 带倒计时、状态查询、强制结束
        if webapp is not None:
            build_env()
            webapp.DEFAULT_CONFIG = CFG
            webapp._PKG_CACHE.update(at=0.0, items=[])
            c = webapp.app.test_client()
            for it in webapp.DEPLOY_LOCK.status():
                webapp.DEPLOY_LOCK.force(task_id=it["task_id"], by="selftest")
            tname = webapp._targets()[0].name
            okf, _ = webapp.DEPLOY_LOCK.acquire(
                [dl.DeployLock.target_res(tname)], "fake-16",
                owner="tester@127.0.0.1", eta_sec=90, note="假任务")
            check("模拟其他网页占锁", okf)
            st = c.get("/api/deploy/status").get_json() or {}
            check("状态接口能查到占用",
                  any(b["task_id"] == "fake-16" for b in (st.get("busy") or [])),
                  str(st)[:200])
            r = c.post("/api/deploy", json={"name": "ai_pkg_20261107.tar.gz"})
            d409 = r.get_json() or {}
            check("并发部署返回 409", r.status_code == 409, str(r.status_code))
            check("409 带剩余秒数",
                  int((d409.get("busy") or {}).get("remaining_sec", 0)) > 0,
                  str(d409)[:300])
            check("409 提示语说明谁在占用",
                  "正在执行部署" in (d409.get("error") or ""), str(d409.get("error")))
            r = c.post("/api/deploy/force", json={"task_id": "fake-16"})
            check("强制结束接口可用", r.status_code == 200, str(r.status_code))
            check("强制结束后不再占用", not webapp.DEPLOY_LOCK.status())
            check("状态接口带 deploy 字段（页面接回日志流用）",
                  "deploy" in st, str(st)[:200])

            # 切页面回来接回正在跑的部署：有任务时给出 task_id，结束后立刻收回
            fake = webapp.Task("deploy", title="假部署（接回测试）")
            webapp.TASKS[fake.id] = fake
            webapp.DEPLOY_ACTIVE["task_id"] = fake.id
            s2 = c.get("/api/deploy/status").get_json() or {}
            check("部署执行中能报出 task_id",
                  (s2.get("deploy") or {}).get("task_id") == fake.id, str(s2)[:200])
            fake.finish(0)
            s3 = c.get("/api/deploy/status").get_json() or {}
            check("部署结束后不再接回旧任务", s3.get("deploy") is None, str(s3)[:200])
            webapp.TASKS.pop(fake.id, None)

            # 任务回收：结束且超期的删掉，运行中的留着
            old = webapp.Task("exec", title="旧任务")
            old.created = _time.time() - webapp.TASK_TTL_SEC - 10
            old.finish(0)
            live = webapp.Task("exec", title="运行中")
            webapp.TASKS[old.id] = old
            webapp.TASKS[live.id] = live
            removed = webapp._prune_tasks()
            check("过期结束任务被回收", old.id not in webapp.TASKS, f"removed={removed}")
            check("运行中任务不被回收", live.id in webapp.TASKS)
            webapp.TASKS.pop(live.id, None)

            rules = {r.rule for r in webapp.app.url_map.iter_rules()}
            check("锁事件流路由已注册", "/api/deploy/events" in rules, str(sorted(rules))[:300])
            check("状态接口路由已注册", "/api/deploy/status" in rules)
            check("强制结束路由已注册", "/api/deploy/force" in rules)

            html = c.get("/").data.decode("utf-8", "replace")
            check("页面含占用提示条", 'id="lockTip"' in html and 'id="btnForce"' in html)
            js = c.get("/static/app.js").data.decode("utf-8", "replace")
            check("前端有倒计时与自动解锁",
                  "lockFor" in js and "/api/deploy/status" in js
                  and "/api/deploy/events" in js)
            check("目录项支持右键复制名称",
                  "contextmenu" in js and "copyText" in js
                  and "execCommand" in js)
            check("页面含复制模式开关", 'id="btnCopyMode"' in html)
            check("复制模式下 Ctrl+点复制名称",
                  "setCopyMode" in js and "state.copyMode" in js
                  and "copy-mode" in html)
            check("复制模式下右键复制完整路径",
                  "state.copyMode ? full : it.name" in js)

            # 终端模板指令：./xxx ./Ai/det/Yy ./文件 ./文件out<suffix>
            check("页面含两条模板指令",
                  'data-run="./lyzh_test_execute"' in html
                  and 'data-run="./mainCalPercision"' in html)
            check("模板支持 Shift/Ctrl+点文件夹补全",
                  "e.shiftKey || e.ctrlKey || e.metaKey" in js and "state.quick" in js)
            check("快捷指令探测路由已注册", "/api/quick/probe" in rules)

            class _T:  # 只用到 base 属性的假终端
                base = "/Ai"

            c1 = webapp._probe_candidates(_T(), "/Ai", "./Ai/det/Yy")
            check("路径重复段会被去掉", "/Ai/det/Yy" in c1, str(c1))
            c2 = webapp._probe_candidates(_T(), "/data", "./Ai/det/Yy")
            check("cwd 不含 Ai 时原样拼接", "/data/Ai/det/Yy" in c2, str(c2))

            # 端到端：用假 transport 模拟远端目录，验证重复段能自动跳过
            from urllib.parse import quote as _q

            class _FakeTr:
                def listdir_attr(self, path):
                    if path.endswith("/det/Yy") and "/Ai/Ai/" not in path:
                        return [("426", False, 120), ("other.txt", False, 3)]
                    raise RuntimeError("no such dir")

            tpath = webapp._targets()[0].ai_parent
            orig_tr = webapp.Terminal.transport
            webapp.Terminal.transport = lambda self: _FakeTr()
            try:
                url = (f"/api/quick/probe?target=B&rel={_q('./Ai/det/Yy')}"
                       f"&cwd={_q(tpath)}")
                d = c.get(url).get_json() or {}
                check("探测接口返回第一个名称",
                      bool(d.get("ok")) and d.get("name") == "426", str(d)[:200])
                # 当前目录末级已经是 Ai：第一个候选会失败，应自动用去重后的路径
                url2 = (f"/api/quick/probe?target=B&rel={_q('./Ai/det/Yy')}"
                        f"&cwd={_q(tpath + '/Ai')}")
                d2 = c.get(url2).get_json() or {}
                check("当前目录已在 Ai 下也能读到",
                      bool(d2.get("ok")) and d2.get("name") == "426", str(d2)[:200])
            finally:
                webapp.Terminal.transport = orig_tr
            try:
                import quickjs as _qjs
            except ImportError:
                _qjs = None
            if _qjs is not None:
                seg = js[js.index("function quickArg"):js.index("async function runCommand")]
                qctx = _qjs.Context()
                qctx.eval(seg)
                line = qctx.eval(
                    'buildQuickCmd("./lyzh_test_execute", "./Ai/det/Yy", "model.bin", "426")')
                check("模板命令拼接正确",
                      line == "./lyzh_test_execute ./Ai/det/Yy ./model.bin ./model.binout426",
                      line)
                quoted = qctx.eval(
                    'buildQuickCmd("./mainCalPercision", "./Ai/det/Yy", "a b.bin", "426")')
                check("文件名含空格自动加引号", "'./a b.bin'" in quoted, quoted)

            # 16.10 多人同时点击：原子性 + 幂等
            import concurrent.futures as _cf
            lk5 = dl.DeployLock(ttl=10.0, stall_timeout=10.0, hard_timeout=10.0,
                                reap_interval=10.0)
            with _cf.ThreadPoolExecutor(max_workers=10) as ex:
                outs = list(ex.map(
                    lambda i: lk5.acquire(["shared"], f"c{i}", f"u{i}")[0], range(10)))
            check("10 人同时占锁只有 1 个成功", sum(bool(x) for x in outs) == 1, str(outs))

            okA, iA = lk5.acquire(["idem"], "tA", "uA", idem="same")
            okB, iB = lk5.acquire(["idem"], "tB", "uA", idem="same")
            check("同一幂等键复用原任务",
                  okA and okB and iB.get("reused") and iB["task_id"] == "tA", str(iB))
            okC, _ = lk5.acquire(["idem"], "tC", "uB", idem="other")
            check("不同幂等键仍被拒", not okC)

            # 16.11 HTTP 层：同一浏览器重复提交不报 409，另一个浏览器才报
            for it in webapp.DEPLOY_LOCK.status():
                webapp.DEPLOY_LOCK.force(task_id=it["task_id"], by="selftest")
            pkg = "ai_pkg_20261107.tar.gz"
            idem16 = f"cid16|{pkg}||1"
            webapp.DEPLOY_LOCK.acquire(
                [dl.DeployLock.target_res(tname)], "idem-task", owner="other",
                idem=idem16)
            r = c.post("/api/deploy", json={"name": pkg, "dry_run": True, "client": "cid16"})
            d = r.get_json() or {}
            check("同一浏览器重复提交复用任务",
                  r.status_code == 200 and d.get("reused") and d.get("task_id") == "idem-task",
                  str(d)[:200])
            r = c.post("/api/deploy", json={"name": pkg, "dry_run": True,
                                            "client": "cid-other"})
            check("另一个浏览器点击被拒绝", r.status_code == 409, str(r.status_code))
            webapp.DEPLOY_LOCK.force(task_id="idem-task", by="selftest")
            check("清理后不再占用", not webapp.DEPLOY_LOCK.status())

            # 16.12 多进程：状态文件共享后，跨进程也只允许一个进入
            import multiprocessing as _mp
            mp_state = os.path.join(HERE, "_state", "mp_test.json")
            ctx = _mp.get_context("spawn")
            barrier = ctx.Barrier(4)
            mq = ctx.Queue()
            procs = [ctx.Process(target=_mp_grab, args=(mp_state, i, barrier, mq))
                     for i in range(4)]
            [p.start() for p in procs]
            [p.join(30) for p in procs]
            outs = []
            for _ in range(4):
                try:
                    outs.append(mq.get(timeout=10))
                except Exception:
                    outs.append(False)
            check("4 个进程同时抢锁只有 1 个成功", sum(outs) == 1, str(outs))

    # ---------- 用例17：测试指令跨服务器互斥 ----------
    print("\n用例17 测试指令互斥")
    if webapp is not None and dl is not None:
        import time as _t2
        build_env()
        webapp.DEFAULT_CONFIG = CFG
        webapp._PKG_CACHE.update(at=0.0, items=[])
        c = webapp.app.test_client()

        # 测试指令锁只锁执行它的那台服务器，不影响别的目标
        lkz = dl.DeployLock(ttl=10.0, stall_timeout=10.0, hard_timeout=10.0,
                            reap_interval=10.0)
        res_b = dl.DeployLock.target_res("B")
        res_c = dl.DeployLock.target_res("C")
        okz, _ = lkz.acquire([res_b], "t-x", "srv-B", kind="test")
        check("测试指令锁可获取", okz)
        okz2, _ = lkz.acquire([res_c], "t-y", "srv-C")
        check("其它目标不受测试锁影响", okz2, "另一台服务器应该能正常占锁")
        okz3, _ = lkz.acquire([res_b], "t-z", "srv-B2")
        check("同目标被测试锁挡住", not okz3)
        check("状态里能区分测试锁",
              any(b.get("kind") == "test" for b in lkz.status()))

        # HTTP：一台在跑，另一台连普通命令都发不出去
        for it in webapp.DEPLOY_LOCK.status():
            webapp.DEPLOY_LOCK.force(task_id=it["task_id"], by="selftest")

        orig_run = webapp.run_command

        def _fake_run(task, command, cwd, target=""):
            _t2.sleep(0.8)
            if task.lease is not None:
                task.lease.release()
                task.lease = None
            task.finish(0)

        webapp.run_command = _fake_run
        try:
            r = c.post("/api/exec", json={
                "command": "./mainCalPercision ./Ai/det/Yy ./a ./aout426", "target": "B"})
            d = r.get_json() or {}
            check("测试指令创建成功",
                  r.status_code == 200 and bool(d.get("task_id")), str(d)[:200])
            st = webapp.DEPLOY_LOCK.status()
            check("测试指令只占本目标的锁",
                  any(b["resource"] == dl.DeployLock.target_res("B")
                      and b.get("kind") == "test" for b in st), str(st)[:200])

            r2 = c.post("/api/exec", json={"command": "ls -lh", "target": "B"})
            d2 = r2.get_json() or {}
            check("运行时普通命令被拒", r2.status_code == 409, str(r2.status_code))
            check("拒绝信息带倒计时",
                  int((d2.get("busy") or {}).get("remaining_sec", 0)) > 0, str(d2)[:200])
            check("拒绝信息说明是测试指令",
                  "测试指令" in (d2.get("error") or ""), str(d2.get("error")))

            r3 = c.post("/api/exec", json={
                "command": "./lyzh_test_execute ./Ai/det/Yy ./b ./bout426", "target": "B"})
            check("第二条测试指令也被拒", r3.status_code == 409, str(r3.status_code))

            r6 = c.post("/api/deploy", json={"name": "ai_pkg_20261107.tar.gz",
                                             "target": "B"})
            check("测试指令期间不能部署到同一目标",
                  r6.status_code == 409, str(r6.status_code))

            r4 = c.post("/api/deploy/force", json={"task_id": d.get("task_id")})
            check("强制结束测试指令", r4.status_code == 200, str(r4.status_code))
            check("强制结束后锁释放",
                  not any(b["resource"] == dl.DeployLock.target_res("B")
                          for b in webapp.DEPLOY_LOCK.status()))

            r5 = c.post("/api/exec", json={"command": "ls", "target": "B"})
            check("结束后普通命令可执行", r5.status_code == 200, str(r5.status_code))
        finally:
            webapp.run_command = orig_run
            for it in webapp.DEPLOY_LOCK.status():
                webapp.DEPLOY_LOCK.force(task_id=it["task_id"], by="selftest")

    # ---------- 用例18：--log 服务日志 ----------
    print("\n用例18 服务日志")
    if webapp is not None:
        import logging as _lg
        log_path = os.path.join(HERE, "_logs", "selftest_service.log")
        try:
            os.remove(log_path)
        except OSError:
            pass
        webapp._setup_error_log(log_path)
        _lg.getLogger("selftest").error("测试错误: boom")
        for h in _lg.getLogger().handlers[:]:
            h.flush()
        body = ""
        if os.path.isfile(log_path):
            with open(log_path, encoding="utf-8") as f:
                body = f.read()
        check("服务日志写入指定文件", "boom" in body, body[-200:])
        check("日志不带 ANSI 颜色码", "\x1b[" not in body)
        for h in _lg.getLogger().handlers[:]:
            _lg.getLogger().removeHandler(h)
            try:
                h.close()
            except Exception:
                pass

    # ---------- 用例19：备份命名与同秒去重 ----------
    print("\n用例19 备份命名")
    try:
        import deploy_ai as _c
    except ImportError as e:
        _c = None
        check("deploy_ai 可用", False, str(e))

    if _c is not None:
        import tempfile as _tmp
        d = _tmp.mkdtemp(prefix="bakt_")
        try:
            tr = _c.LocalTransport()
            p = os.path.join(d, "libai_service.so")
            with open(p, "wb") as f:
                f.write(b"A")
            tx = _c.Transaction(tr, "20261124_205054")
            b1 = tx.backup(p)
            check("备份名是 原文件名.bak.14位时间戳",
                  os.path.basename(b1) == "libai_service.so.bak.20261124205054",
                  os.path.basename(b1))
            check("备份后原文件被移走", not os.path.exists(p))

            with open(p, "wb") as f:
                f.write(b"B")
            b2 = tx.backup(p)
            check("同一秒重复备份不覆盖",
                  os.path.basename(b2) == "libai_service.so.bak.20261124205054_1",
                  os.path.basename(b2))
            check("第一份备份仍然保留",
                  os.path.isfile(os.path.join(d, "libai_service.so.bak.20261124205054")))

            check("新格式时间戳可解析",
                  _c.bak_timestamp("x.bak.20261124205054") is not None)
            check("旧格式时间戳也兼容",
                  _c.bak_timestamp("x.bak.20261124_205054") is not None)
            check("解析不出时间的不删", _c.bak_timestamp("x.bak") is None)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    test_pipeline_web()
    test_dir_search()
    test_pkg_list()

    print("\n" + "=" * 50)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
    print("=" * 50)
    return 0 if not FAIL else 1


def test_pkg_list():
    """候选包列表：时间字段、分页、排序、ETag 与旧调用兼容。"""
    print("\n[服务器A] 候选包列表")
    import webapp as w

    webapp = w
    webapp._PKG_CACHE.update(at=0.0, items=[], stale=False)
    c = webapp.app.test_client()

    d = c.get("/api/packages").get_json() or {}
    items = d.get("items") or []
    check("包列表可读", bool(items), str(d)[:200])
    check("返回 total/offset/limit/sort",
          all(k in d for k in ("total", "offset", "limit", "sort")), str(d)[:200])
    check("每项带 mtime 字段",
          all("mtime" in i for i in items), str(items[:2])[:200])
    check("本地文件的 mtime 非 0",
          any(float(i.get("mtime") or 0) > 0 for i in items), str(items[:2])[:200])

    r = c.get("/api/packages?limit=1")
    d1 = r.get_json() or {}
    check("limit=1 只返回 1 条", len(d1.get("items") or []) == 1, str(d1)[:160])
    check("total 不受分页影响", int(d1.get("total") or 0) >= 2, str(d1)[:160])
    r = c.get("/api/packages?offset=9999")
    d2 = r.get_json() or {}
    check("offset 超界返回空页", (d2.get("items") or []) == [], str(d2)[:160])

    dtime = (c.get("/api/packages?sort=time&limit=2").get_json() or {}).get("items") or []
    if len(dtime) >= 2:
        check("sort=time 按修改时间倒序",
              float(dtime[0].get("mtime") or 0) >= float(dtime[1].get("mtime") or 0),
              str(dtime)[:200])
    dsize = (c.get("/api/packages?sort=size&limit=2").get_json() or {}).get("items") or []
    if len(dsize) >= 2:
        check("sort=size 按体积倒序",
              int(dsize[0].get("size") or 0) >= int(dsize[1].get("size") or 0),
              str(dsize)[:200])

    check("非法 limit 被拒绝（400）",
          c.get("/api/packages?limit=abc").status_code == 400)

    etag = c.get("/api/packages?limit=2").headers.get("ETag") or ""
    check("响应带 ETag", bool(etag), etag)
    r304 = c.get("/api/packages?limit=2", headers={"If-None-Match": etag})
    check("命中 ETag 返回 304", r304.status_code == 304, str(r304.status_code))


def test_dir_search():
    """终端目录搜索：关键字清洗、find 输出解析、接口参数校验。"""
    print("\n[终端] 目录搜索接口")
    import webapp as w

    check("关键字里的通配符被清掉", w._search_kw("a*b?c[d]\\e") == "abcde",
          w._search_kw("a*b?c[d]\\e"))
    check("关键字长度上限 64", len(w._search_kw("x" * 200)) == 64)

    root = "/data/bin/TEST_x"
    text = (
        "/data/bin/TEST_x\n"
        "d\t4096\t/data/bin/TEST_x/sub\n"
        "f\t12\t/data/bin/TEST_x/a.txt\n"
        "f\t0\t/data/bin/TEST_x/sub/b.log\n"
        "garbage-line\n"
    )
    items, truncated = w._parse_search_output(text, root, 200)
    check("解析出 3 条（忽略根目录与坏行）", len(items) == 3, str(items))
    check("目录排在文件前面", [i["rel"] for i in items][0] == "sub", str(items))
    check("相对路径与大小正确",
          any(i["rel"] == "sub/b.log" and i["size"] == 0 and not i["dir"] for i in items),
          str(items))
    items2, truncated2 = w._parse_search_output(text, root, 1)
    check("超过上限时截断", len(items2) == 1 and truncated2, str(items2))

    client = w.app.test_client()
    r = client.get("/api/search?kw=")
    check("空关键字被拒绝（400）", r.status_code == 400, str(r.status_code))
    r = client.get("/api/search?kw=abc&depth=abc")
    check("depth 非数字被拒绝（400）", r.status_code == 400, str(r.status_code))
    r = client.get("/api/search?kw=abc&path=/etc")
    check("越界路径被拒绝（400）",
          r.status_code == 400
          and "目录必须位于" in ((r.get_json() or {}).get("error") or ""),
          str(r.get_json())[:160])


def test_pipeline_web():
    """第二页（报告生成台）：页面可达、参数校验、产物越权拦截。"""
    print("\n[第二页] 报告生成台接口")
    os.environ["DEPLOY_CONFIG"] = CFG
    try:
        import webapp as w
    except Exception as e:                      # 依赖缺失不应让整个自检失败
        check("webapp 可导入", False, str(e))
        return

    client = w.app.test_client()
    check("/pipeline 返回 200", client.get("/pipeline").status_code == 200)
    check("/static/pipeline.js 返回 200",
          client.get("/static/pipeline.js").status_code == 200)

    cfg = client.get("/api/pipeline/config")
    data = cfg.get_json() or {}
    check("/api/pipeline/config 返回 200 且 ok",
          cfg.status_code == 200 and data.get("ok") is True, str(data)[:120])
    check("配置返回机器清单字段", isinstance(data.get("machines"), list))

    r = client.post("/api/pipeline/run", json={"machine": "60T", "check_error": ""})
    check("空 check_error 被拒绝（400）", r.status_code == 400, str(r.get_json())[:120])

    r = client.post("/api/pipeline/run",
                    json={"machine": "60T", "check_error": "83,abc"})
    check("非数字 check_error 被拒绝（400）", r.status_code == 400)

    r = client.post("/api/pipeline/run",
                    json={"machine": "60T", "check_error": "83",
                          "data_dir": "relative/path"})
    check("相对路径数据目录被拒绝（400）", r.status_code == 400)

    # 解释器：配置回显 / 非法值拒绝 / 本机探测
    mlist = data.get("machines") or []
    check("机器清单带 python 字段",
          all("python" in m for m in mlist) if mlist else True,
          str(mlist)[:80])

    r = client.post("/api/pipeline/run",
                    json={"machine": "60T", "check_error": "83",
                          "data_dir": "/tmp/x", "python": "rm -rf /"})
    check("非法解释器被拒绝（400）", r.status_code == 400,
          str(r.get_json())[:100])

    # 环境探测：自检配置里没有 60T/40T，这里注入一台假机器只验证接口逻辑
    orig_machines = w._pipeline_machines
    w._pipeline_machines = lambda pcfg=None: [{
        "tag": "60T", "target": "B", "label": "60T · B",
        "python": "/usr/bin/python3", "category_xlsx": "",
    }]
    try:
        r = client.get("/api/pipeline/env?machine=60T&source=local&refresh=1")
        env = r.get_json() or {}
        check("环境探测返回候选列表",
              r.status_code == 200 and isinstance(env.get("candidates"), list)
              and len(env.get("candidates") or []) > 0,
              str(env)[:120])
        check("环境探测给出 recommended 字段",
              "recommended" in env)
    finally:
        w._pipeline_machines = orig_machines

    task = w.Task("pipeline", "selftest")
    task.pipeline = {"artifacts": [{"name": "ok.html", "path": "/tmp/selftest_ok.html",
                                    "remote": False, "target": "B"}]}
    w.TASKS[task.id] = task
    try:
        r = client.get(f"/api/pipeline/report?tid={task.id}&path=/etc/passwd")
        check("非任务产物的路径被拒绝（403）", r.status_code == 403,
              str(r.status_code))
        r = client.get("/api/pipeline/report?tid=nope&path=/etc/passwd")
        check("未知任务读取被拒绝（404）", r.status_code == 404)
    finally:
        w.TASKS.pop(task.id, None)

    r = client.get("/api/pipeline/pathinfo?path=relative")
    check("pathinfo 对相对路径给出提示",
          (r.get_json() or {}).get("error", "") != "")


if __name__ == "__main__":
    sys.exit(main())
