# -*- coding: utf-8 -*-
"""离屏自检：把 PyInstaller 的单文件解包目录挪到 D 盘，跑完立刻清干净。

背景：--onefile 每次运行会把 111.7MB 依赖解到 %TEMP%\\_MEIxxxxx。
进程被强杀或不正常退出时这个目录不会被删，一天跑十几次就是 1.8GB。
本脚本把 TEMP/TMP 指到 D 盘，并在结束后主动扫掉本次留下的 _MEI*。

用法（在「重新打包」目录下）：
    .venv\\Scripts\\python.exe 自检.py
    .venv\\Scripts\\python.exe 自检.py --state ports-live --out ..\\预览\\ports.png
"""
import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
# 默认校验「刚打出来的那个」：dist 里的产物。以前这里写的是 ROOT/系统监控.exe，
# 也就是上一版部署在桌面的旧 exe —— 打包成功、自检通过，结果验的是旧文件，
# 新版界面根本没被跑过一次。dist 不存在时才回落到部署位置。
DIST_EXE = HERE / "dist" / "系统监控.exe"
DEPLOY_EXE = ROOT / "系统监控.exe"
SPILL = pathlib.Path(os.environ.get("DESKMON_SPILL", r"D:\Temp\smoke"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default="ports-live", help="expanded/ports-live/...")
    ap.add_argument("--out", default="", help="截图输出路径，默认落在 D 盘临时目录")
    ap.add_argument("--timeout", type=int, default=90)
    ap.add_argument("--exe", default="", help="指定要校验的 exe，默认 dist\\系统监控.exe")
    a = ap.parse_args()

    if a.exe:
        exe = pathlib.Path(a.exe)
    elif DIST_EXE.exists():
        exe = DIST_EXE
    else:
        exe = DEPLOY_EXE
    if not exe.exists():
        sys.exit("[x] 找不到 %s，先打包" % exe)
    print("[exe] %s  (%.1f MB, %s)" % (
        exe, exe.stat().st_size / 1048576,
        time.strftime("%H:%M:%S", time.localtime(exe.stat().st_mtime))))

    SPILL.mkdir(parents=True, exist_ok=True)
    out = pathlib.Path(a.out) if a.out else SPILL / ("shot-%s.png" % a.state)
    out.parent.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(SPILL)
    before = {p.name for p in SPILL.glob("_MEI*")}

    timed_out = False
    try:
        subprocess.run(
            [str(exe), "--shot", str(out), "--state", a.state],
            env=env, timeout=a.timeout,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        timed_out = True
        print("[!] 超过 %ss，已强制结束" % a.timeout)
    finally:
        freed = 0
        for p in SPILL.glob("_MEI*"):
            if p.name in before:
                continue
            freed += sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            shutil.rmtree(p, ignore_errors=True)
        if freed:
            print("[清理] 解包残留 %.0f MB 已删除" % (freed / 1048576))

    if out.exists():
        print("[ok] %s  %.0f KB%s" % (out, out.stat().st_size / 1024,
                                      "（超时但已出图）" if timed_out else ""))
    else:
        sys.exit("[x] 没有生成截图，exe 可能没起来")


if __name__ == "__main__":
    main()
