#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pipeline_runner.py —— 报告生成台执行适配层

第二页「报告生成台」真正干活的入口，被 web 控制台以**子进程**方式调用
（本地起 Popen，或上传到 60T/40T 目标机后 SSH 执行），两个业务脚本保持原样不改：

    2_all算法单独品类统计_ffw迭代5.py   → 按 check_error 整理 right/mistake/miss/LouXuan
    3_分析数据迭代16_HTML生成.py        → 扫描上一步产物，生成 HTML 分析报告

为什么需要这一层：
  * 两个脚本的文件名以数字开头，无法直接 import；
  * check_error / ROOT_DIR / OUTPUT_DIR 等都写死在模块级全局里；
  * 脚本 3 的 main(root_dir=...) 会把输出目录强制改成 <root>/analysis_output，
    想支持"自定义输出目录"只能直接改模块全局后调用无参 main()。

与 web 层的约定（stdout 逐行）：
  __PHASE__:check|stat|report|done|error     阶段标记
  __ARTIFACT__:{json}                        产物（name/path/kind）
  __SUMMARY__:{json}                         right/mistake/miss/LouXuan 数量
  其它行                                     普通日志

退出码：
  0  成功
  1  业务失败（目录不存在 / 脚本报错 / 子步骤非 0）
  2  依赖缺失（pandas / openpyxl / PIL）
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

LABELS = ("right", "mistake", "miss", "LouXuan")

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_DEPS = 2


class RunnerError(RuntimeError):
    """可预期的业务错误（打印成日志，不抛堆栈）。"""


# ============================================================
# 输出协议
# ============================================================
def _phase(name: str) -> None:
    print(f"__PHASE__:{name}", flush=True)


def _artifact(name: str, path: str, kind: str = "file") -> None:
    print("__ARTIFACT__:" + json.dumps(
        {"name": name, "path": path, "kind": kind}, ensure_ascii=False), flush=True)


def _summary(counts: Dict[str, int]) -> None:
    print("__SUMMARY__:" + json.dumps(counts, ensure_ascii=False), flush=True)


def _log(msg: str) -> None:
    print(msg, flush=True)


# ============================================================
# 依赖自检（只报告，不自动安装）
# ============================================================
def check_deps() -> Tuple[bool, List[str]]:
    """检查报告步骤需要的第三方库，返回 (是否齐全, 缺失模块名列表)。"""
    missing: List[str] = []
    for mod in ("pandas", "openpyxl", "PIL"):
        if importlib.util.find_spec(mod) is None:
            missing.append(mod)
    return (not missing), missing


def _pip_hint(missing: List[str]) -> str:
    pkgs = {"pandas": "pandas", "openpyxl": "openpyxl", "PIL": "pillow"}
    names = " ".join(pkgs.get(m, m) for m in missing)
    return (f"缺少依赖: {', '.join(missing)} —— 请先安装: "
            f"{sys.executable} -m pip install {names}"
            "（也可以在控制台第二页点「检测环境」换一个已装好依赖的解释器）")


def _print_env() -> None:
    """自检阶段打印实际使用的解释器与依赖版本，便于事后确认跑在哪个环境。"""
    _log(f"[自检] 解释器: {sys.executable}")
    _log(f"[自检] Python: {sys.version.split()[0]}")
    try:
        import openpyxl
        import pandas
        from PIL import __version__ as pillow_ver
        _log(f"[自检] 依赖: pandas {pandas.__version__} / "
             f"openpyxl {openpyxl.__version__} / pillow {pillow_ver}")
    except ImportError as e:
        _log(f"[自检] 依赖版本读取失败: {e}")


# ============================================================
# 工具
# ============================================================
def load_module(path: Path, alias: str):
    """按绝对路径加载文件名以数字开头的业务脚本。"""
    path = Path(path)
    if not path.is_file():
        raise RunnerError(f"脚本不存在: {path}")
    spec = importlib.util.spec_from_file_location(alias, str(path))
    if spec is None or spec.loader is None:
        raise RunnerError(f"无法加载脚本: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


def safe_tag(text: str) -> str:
    """机器标签 → 文件名安全片段（60T · B → 60T_B）。"""
    tag = re.sub(r"[^\w\u4e00-\u9fa5]+", "_", str(text or "").strip())
    return tag.strip("_") or "machine"


def patch_pandas_excel_engine() -> None:
    """兼容老版本 pandas：0.25 默认用 xlrd 读 xlsx，而目标机不一定装了 xlrd。

    业务脚本是 `import pandas as pd` + `pd.read_excel(path)`，这里在 runner 里给
    `pd.read_excel` 套一层：扩展名是 .xlsx/.xlsm 且未显式指定引擎时强制用 openpyxl。
    属于运行环境适配，不改业务脚本本身。
    """
    try:
        import pandas as pd
    except ImportError:
        return
    if getattr(pd.read_excel, "_bottle_engine_patch", False):
        return
    original = pd.read_excel

    def read_excel(io, *args, **kwargs):
        if not kwargs.get("engine") and str(io).lower().endswith((".xlsx", ".xlsm")):
            kwargs["engine"] = "openpyxl"
        return original(io, *args, **kwargs)

    read_excel._bottle_engine_patch = True          # type: ignore[attr-defined]
    pd.read_excel = read_excel                      # type: ignore[assignment]


def count_label_files(stat_root: Path) -> Dict[str, int]:
    """统计 数据结果统计/<品类>/<label> 下的文件数量（用于报告摘要徽章）。"""
    counts = {name: 0 for name in LABELS}
    try:
        if not stat_root.is_dir():
            return counts
        for cat_dir in stat_root.iterdir():
            if not cat_dir.is_dir():
                continue
            for name in LABELS:
                label_dir = cat_dir / name
                if not label_dir.is_dir():
                    continue
                for _root, _dirs, files in os.walk(label_dir):
                    counts[name] += len(files)
    except OSError:
        pass
    return counts


def inject_machine_badge(html_path: Path, machine: str) -> None:
    """在报告顶栏版本徽标后追加机器标记（找不到结构就跳过，绝不猜 HTML）。"""
    if not machine:
        return
    try:
        text = html_path.read_text(encoding="utf-8")
    except OSError:
        return
    needle = '<span class="version-badge">'
    start = text.find(needle)
    if start < 0:
        return
    end = text.find("</span>", start)
    if end < 0:
        return
    if machine in text[start:end]:
        return
    text = text[:end] + f" · {machine}" + text[end:]
    try:
        html_path.write_text(text, encoding="utf-8")
    except OSError:
        pass


# ============================================================
# 第一步：品类统计整理（脚本 2）
# ============================================================
def run_stat(args: argparse.Namespace) -> None:
    _phase("stat")
    data_dir = Path(args.data_dir).expanduser()
    if not data_dir.is_absolute():
        data_dir = (Path.cwd() / data_dir).resolve()

    _log(f"[统计] 数据目录: {data_dir}")
    _log(f"[统计] 子目录:   {args.address}")
    _log(f"[统计] check_error: {args.check_error}")
    if not data_dir.is_dir():
        raise RunnerError(f"数据目录不存在: {data_dir}")
    if not (data_dir / args.address).is_dir():
        raise RunnerError(f"数据目录下找不到 {args.address}: {data_dir / args.address}")

    mod = load_module(Path(args.stat_script), "bottle_stat")

    # 注入顺序：MODE -> 当前模式的配置字典 -> 品类名（脚本内部按全局取值）
    mod.MODE = int(args.mode)
    mod.AUTO_MODE = int(args.auto_mode)
    cfg = mod.get_current_mode_config()
    if not isinstance(cfg, dict):
        raise RunnerError(f"MODE={args.mode} 没有对应的配置字典")
    cfg["target_folder"] = str(data_dir)
    cfg["address"] = args.address
    cfg["check_error"] = args.check_error
    mod.pinglei_name = args.pinglei_name or data_dir.name

    _log(f"[统计] 模式: MODE={args.mode} AUTO_MODE={args.auto_mode} "
         f"输出品类: {mod.pinglei_name}")
    started = time.time()
    mod.main()
    _log(f"[统计] 完成，用时 {time.time() - started:.1f}s")


# ============================================================
# 第二步：生成 HTML 报告（脚本 3）
# ============================================================
def run_report(args: argparse.Namespace) -> Dict[str, str]:
    _phase("report")
    stat_root = Path(args.stat_root or (Path(args.data_dir) / "数据结果统计")).expanduser()
    if not stat_root.is_absolute():
        stat_root = (Path.cwd() / stat_root).resolve()
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else stat_root / "analysis_output"
    if not out_dir.is_absolute():
        out_dir = (Path.cwd() / out_dir).resolve()
    xlsx = Path(args.category_xlsx).expanduser() if args.category_xlsx else None

    _log(f"[报告] 分析目录: {stat_root}")
    _log(f"[报告] 输出目录: {out_dir}")
    _log(f"[报告] 品类表:   {xlsx if xlsx else '（未配置）'}")
    if not stat_root.is_dir():
        raise RunnerError(f"分析目录不存在: {stat_root}（请先执行统计整理）")
    if xlsx is None:
        raise RunnerError("未配置品类编码表 xlsx，无法生成报告")
    if not xlsx.is_file():
        raise RunnerError(f"品类编码表不存在: {xlsx}")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise RunnerError(f"输出目录无法创建: {out_dir} ({e})")

    patch_pandas_excel_engine()
    mod = load_module(Path(args.report_script), "bottle_report")

    # 直接改模块全局后调用无参 main()：
    # 一旦给 main(root_dir=...) 传参，它会强制把 OUTPUT_DIR 重置成 <root>/analysis_output
    mod.ROOT_DIR = stat_root
    mod.OUTPUT_DIR = out_dir
    mod.CATEGORY_XLSX_PATH = xlsx
    mod.AUTO_OPEN_BROWSER = False
    if args.sample_limit:
        mod.SAMPLE_IMAGE_LIMIT = int(args.sample_limit)

    # PNG 图表是可选步骤，业务脚本只捕获 ImportError；老版本 matplotlib 的其它
    # 异常（如字体/颜色后端差异）会中断整份报告，这里套一层保护，失败就跳过。
    original_plot = getattr(mod, "try_plot_charts", None)
    if callable(original_plot):
        def _safe_plot(*p_args, **p_kwargs):
            try:
                return original_plot(*p_args, **p_kwargs)
            except Exception as e:                 # noqa: BLE001 - 任何绘图问题都不该毁掉报告
                _log(f"[报告] 跳过 PNG 图表：{type(e).__name__}: {e}")
                return None
        mod.try_plot_charts = _safe_plot

    started = time.time()
    report_path = mod.main()
    _log(f"[报告] 完成，用时 {time.time() - started:.1f}s")

    if not report_path:
        raise RunnerError("报告脚本没有返回报告路径")
    hp = Path(report_path)
    if not hp.is_file():
        raise RunnerError(f"报告文件不存在: {hp}")

    machine = args.machine_label or ""
    tag = safe_tag(machine) if machine else safe_tag(stat_root.name)
    # 脚本 3 的分享版文件名取 ROOT_DIR.parent.name（这里即包目录名，如 TEST_xxx）
    pkg = stat_root.parent.name or stat_root.name

    # 本机版（相对图片，体积小）：复制一份带机器后缀的副本，并注入机器徽标
    local_copy = out_dir / f"{pkg}_{tag}_report.html"
    try:
        shutil.copy2(hp, local_copy)
        inject_machine_badge(local_copy, machine)
    except OSError as e:
        _log(f"[报告] 生成带机器后缀的副本失败（忽略）: {e}")
        local_copy = hp

    # 分享版（base64 自包含）：直接改名，避免复制超大文件
    share_src = out_dir / f"{pkg}.html"
    share_final = out_dir / f"{pkg}_{tag}_share.html"
    if share_src.is_file() and share_src != share_final:
        try:
            os.replace(share_src, share_final)
        except OSError as e:
            _log(f"[报告] 分享版改名失败（忽略）: {e}")
            share_final = share_src

    _artifact(local_copy.name, str(local_copy), "report")
    if share_final.is_file():
        _artifact(share_final.name, str(share_final), "report_share")

    txt = out_dir / "report.txt"
    if txt.is_file():
        _artifact(txt.name, str(txt), "text")

    txt_dir = out_dir / "category_txt"
    if txt_dir.is_dir():
        for item in sorted(txt_dir.glob("*.txt")):
            _artifact(item.name, str(item), "text")

    return {"report": str(local_copy), "share": str(share_final)}


# ============================================================
# 参数
# ============================================================
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="报告生成台执行器（供 Web 控制台调用）")
    p.add_argument("--stage", choices=("stat", "report", "all"), default="all")
    p.add_argument("--stat-script", required=True, help="2_all算法单独品类统计 脚本路径")
    p.add_argument("--report-script", required=True, help="3_分析数据迭代16_HTML生成 脚本路径")
    p.add_argument("--data-dir", required=True, help="数据目录（脚本2 的 target_folder）")
    p.add_argument("--stat-root", default="", help="数据结果统计目录，默认 <data_dir>/数据结果统计")
    p.add_argument("--out-dir", default="", help="报告输出目录，默认 <stat_root>/analysis_output")
    p.add_argument("--address", default="00_output_pred_label_distribute_revised")
    p.add_argument("--check-error", default="", help="品类ID，逗号/分号分隔")
    p.add_argument("--mode", type=int, default=1, help="1=纯可见光 2=纯高光谱 3=高光谱可见光")
    p.add_argument("--auto-mode", type=int, default=0, help="0=手动单次 1=自动遍历 2=混合批量")
    p.add_argument("--pinglei-name", default="", help="输出品类目录名，默认取数据目录名")
    p.add_argument("--category-xlsx", default="", help="品类编码表 xlsx")
    p.add_argument("--sample-limit", type=int, default=100, help="二级明细样例图上限")
    p.add_argument("--machine-label", default="", help="机器标签，如 60T · B")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.data_dir = str(Path(args.data_dir).expanduser())
    _phase("check")

    # 脚本存在性预检（远端上传失败时能立即给出可读原因）
    for key, label in (("stat_script", "统计脚本"), ("report_script", "报告脚本")):
        path = Path(getattr(args, key))
        if not path.is_file():
            _log(f"[自检] 找不到{label}: {path}")
            return EXIT_FAIL
        _log(f"[自检] {label}: {path.name}")

    _print_env()

    need_report = args.stage in ("report", "all")
    deps_ok = True
    if need_report:
        deps_ok, missing = check_deps()
        if deps_ok:
            _log("[自检] 依赖齐全: pandas / openpyxl / PIL")
        else:
            _log("[自检] " + _pip_hint(missing))
            if args.stage == "report":
                _phase("error")
                return EXIT_DEPS

    try:
        if args.stage in ("stat", "all"):
            run_stat(args)
            counts = count_label_files(
                Path(args.stat_root or (Path(args.data_dir) / "数据结果统计")))
            _summary(counts)

        if args.stage in ("stat",):
            _phase("done")
            return EXIT_OK

        if need_report:
            if not deps_ok:
                # all 模式：统计已完成，报告因依赖缺失跳过（退出码 2 便于前端区分）
                _log("[报告] 已跳过：缺少依赖，安装后可单独重跑「仅生成报告」")
                _phase("error")
                return EXIT_DEPS
            run_report(args)
            counts = count_label_files(
                Path(args.stat_root or (Path(args.data_dir) / "数据结果统计")))
            _summary(counts)

        _phase("done")
        return EXIT_OK
    except RunnerError as e:
        _log(f"[错误] {e}")
    except SystemExit as e:                       # 业务脚本里的 sys.exit(1)
        _log(f"[错误] 脚本提前退出（code={e.code}）")
    except Exception as e:                        # 兜底：把堆栈写进日志，便于页面排查
        _log(f"[错误] 未捕获异常: {e}")
        _log(traceback.format_exc())
    _phase("error")
    return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
