#!/usr/bin/env python3
"""
core/terminal/render.py — 渲染 terminal TUI 到工作区

1. pyinstaller --onefile 把 terminal.py 打成独立 ELF
2. 生成 run_terminal.sh wrapper（从 config.json 填充 --tz-offset）

输出目录: $worker_workspace/user_tools/terminal/，完全自包含
用户直接在该目录下执行 ./run_terminal.sh 启动 TUI。
"""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(os.path.dirname(SCRIPT_DIR))
CONFIG_PATH = os.path.join(ROOT_DIR, "config.json")
BUILD_DIR = os.path.join(ROOT_DIR, "tmp", "pyi-build-terminal")

# terminal.py 在模块级 import 这些模块。PyInstaller 只打包「构建环境里已安装」的模块：
# 缺包时它只把缺的模块写进 build/<name>/warn-<name>.txt，退出码仍然是 0，
# 于是产出一个启动即 ModuleNotFoundError 的 ELF（用户只看到 "PYI-xxxx: ERROR"）。
# 因此构建前显式检查依赖，构建后用 --help 做冒烟验证。
REQUIRED_MODULES = ["textual", "rich", "core.terminal.realtime_board"]

if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


# ── 加载 ────────────────────────────────────────────────────────


def load_config(path: str) -> dict:
    try:
        with open(path, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"❌ 未找到 config 文件: {path}", file=sys.stderr)
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"❌ config 格式错误: {e}", file=sys.stderr)
        sys.exit(1)


def _validate_config(config: dict):
    required = ["worker_workspace"]
    missing = [k for k in required if not config.get(k)]
    if missing:
        print(f"❌ config.json 缺少必要配置: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


# ── pyinstaller 打包 ────────────────────────────────────────────


def _make_executable(path: str):
    st = os.stat(path)
    os.chmod(path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _module_available(name: str) -> bool:
    """判断模块是否能被构建用的解释器导入（不看能否成功导入它的子属性）。"""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _check_required_modules():
    """构建前检查 REQUIRED_MODULES，缺任何一个就中止。

    必须在 pyinstaller 之前执行：这是唯一能在“打包看似成功”时就拦住问题的时机。
    """
    missing = [name for name in REQUIRED_MODULES if not _module_available(name)]
    if missing:
        print(f"❌ 构建环境缺少模块: {', '.join(missing)}", file=sys.stderr)
        print("   pyinstaller 缺模块时不会报错，只会打出缺依赖的 ELF。", file=sys.stderr)
        print("   先安装依赖: pip install -r requirements.txt", file=sys.stderr)
        sys.exit(1)


def _smoke_test(elf_path: str):
    """用 --help 验证产物能启动。

    terminal.py 的第三方 import 全在模块级，模块级 import 失败才会非 0 退出；
    --help 只走 argparse 就结束，不会进入 TUI，因此可以无人值守跑。
    """
    try:
        result = subprocess.run(
            [elf_path, "--help"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        print(f"❌ 冒烟测试超时: {elf_path}", file=sys.stderr)
        sys.exit(1)
    if result.returncode != 0:
        print(f"❌ 打包产物无法启动（exit {result.returncode}）: {elf_path}", file=sys.stderr)
        print(result.stderr.strip(), file=sys.stderr)
        sys.exit(1)


def build_onefile(py_path: str, work_dir: str) -> str:
    """用 pyinstaller --onefile 打包单个 .py 脚本。返回输出的 ELF 路径。

    terminal.py 依赖同目录下的 realtime_board.py，通过 --hidden-import
    确保 PyInstaller 在打包时追踪到该模块。
    """
    _check_required_modules()

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--onefile",
            "--hidden-import=core.terminal.realtime_board",
            "--distpath",
            work_dir,
            "--workpath",
            os.path.join(work_dir, "build"),
            "--specpath",
            work_dir,
            "--log-level",
            "WARN",
            py_path,
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        print(f"❌ pyinstaller 打包失败: {py_path}", file=sys.stderr)
        print(result.stderr, file=sys.stderr)
        sys.exit(1)

    name = os.path.basename(py_path).rsplit(".", 1)[0]
    return os.path.join(work_dir, name)


def _cleanup_build(work_dir: str):
    """清理 pyinstaller 构建中间产物。"""
    if not os.path.isdir(work_dir):
        return
    build_dir = os.path.join(work_dir, "build")
    if os.path.isdir(build_dir):
        shutil.rmtree(build_dir, ignore_errors=True)
    for f in os.listdir(work_dir):
        if f.endswith(".spec"):
            os.remove(os.path.join(work_dir, f))


# ── sh wrapper 渲染 ──────────────────────────────────────────


def _render_run_sh(config: dict, dst_dir: str) -> str:
    """生成 run_terminal.sh，从 config.json 填充参数。"""
    tz_offset = config.get("tz_offset", 8)
    workspace = config.get("worker_workspace", "")
    cron_workdir = os.path.join(workspace, "user_tools", "cron_daemon") if workspace else ""
    tools_dir = os.path.join(workspace, "tools") if workspace else ""

    script = f"""#!/bin/bash
# run_terminal.sh — 由 core/terminal/render.py 自动生成
set -euo pipefail
cd "$(dirname "$0")"
exec ./terminal --tz-offset {tz_offset} --cron-workdir "{cron_workdir}" --tools-dir "{tools_dir}"
"""

    sh_path = os.path.join(dst_dir, "run_terminal.sh")
    with open(sh_path, "w") as f:
        f.write(script)
    _make_executable(sh_path)
    return sh_path


# ── 部署 ────────────────────────────────────────────────────────


def deploy_terminal(config: dict) -> str:
    workspace_dir = config["worker_workspace"]
    dst_dir = os.path.join(workspace_dir, "user_tools", "terminal")

    # 清空并重建目标目录
    if os.path.exists(dst_dir):
        shutil.rmtree(dst_dir)
    os.makedirs(dst_dir, exist_ok=True)

    # 1. pyinstaller 打包 terminal.py → ELF
    src_py = os.path.join(SCRIPT_DIR, "terminal.py")
    if not os.path.exists(src_py):
        print(f"❌ 未找到源文件: {src_py}", file=sys.stderr)
        sys.exit(1)

    print("🔨 pyinstaller 打包 terminal...")
    sys.stdout.flush()
    elf_path = build_onefile(src_py, BUILD_DIR)
    _smoke_test(elf_path)
    size = os.path.getsize(elf_path)
    size_str = f"{size / 1024 / 1024:.1f}MB" if size > 1024 * 1024 else f"{size / 1024:.0f}KB"
    print(f"   ✅ {size_str}")

    dst_elf = os.path.join(dst_dir, "terminal")
    if os.path.exists(dst_elf):
        os.remove(dst_elf)
    shutil.move(elf_path, dst_elf)
    _make_executable(dst_elf)
    print(f"   → {dst_elf}")

    # 2. 生成 run_terminal.sh wrapper
    sh_path = _render_run_sh(config, dst_dir)
    print(f"   ✅ {sh_path}")

    # 清理构建中间产物
    _cleanup_build(BUILD_DIR)

    print(f"\n📍 terminal 已部署到: {dst_dir}")
    print(f"   启动: cd {dst_dir} && ./run_terminal.sh")
    print(f"   退出: Ctrl+C 或 Ctrl+C")

    return dst_dir


def main():
    config = load_config(CONFIG_PATH)
    _validate_config(config)

    print("🔧 [terminal] 渲染到工作区...")
    deploy_terminal(config)


if __name__ == "__main__":
    main()
