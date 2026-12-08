# -*- coding: utf-8 -*-
"""智能加速引擎：回收进程工作集 + 清理陈旧临时文件。

设计原则（安全优先）：
1. 只调用 EmptyWorkingSet 释放进程的工作集（不结束任何进程、不动用户数据）
2. 临时文件只删除 24 小时之前的文件，且只删文件不删目录，删除失败直接跳过
3. 不碰回收站、不碰用户目录（桌面/下载/文档）
"""
from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

import psutil
from PySide6.QtCore import QThread, Signal

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_SET_QUOTA = 0x0100

_kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
_psapi = ctypes.WinDLL("psapi.dll", use_last_error=True)
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_psapi.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
_psapi.EmptyWorkingSet.restype = wintypes.BOOL

TEMP_DIRS = [
    os.environ.get("TEMP") or "",
    os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Temp"),
]

# 保护：绝不清理这些目录下的任何东西
PROTECTED_MARKERS = ("desktop", "downloads", "documents", "桌面", "下载", "文档", "pictures")


def trim_process(pid: int) -> bool:
    """回收单个进程的工作集。无权限时返回 False。"""
    handle = _kernel32.OpenProcess(
        PROCESS_QUERY_INFORMATION | PROCESS_SET_QUOTA, False, pid
    )
    if not handle:
        return False
    try:
        return bool(_psapi.EmptyWorkingSet(handle))
    finally:
        _kernel32.CloseHandle(handle)


def _is_protected(path: str) -> bool:
    low = path.lower()
    return any(marker in low for marker in PROTECTED_MARKERS)


class Booster(QThread):
    progress = Signal(float, str)
    done = Signal(dict)

    def __init__(self, min_age_hours: float = 24.0) -> None:
        super().__init__()
        self.min_age_hours = min_age_hours
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:  # noqa: D401
        result = {
            "freed": 0,
            "trimmed": 0,
            "skipped": 0,
            "temp_bytes": 0,
            "temp_files": 0,
            "seconds": 0.0,
        }
        started = time.perf_counter()
        try:
            self._run(result, started)
        except Exception:
            pass
        finally:
            result["seconds"] = time.perf_counter() - started
            self.done.emit(result)

    def _run(self, result: dict, started: float) -> None:
        before = psutil.virtual_memory().available

        # ---------- 1. 进程工作集回收 ----------
        pids = []
        me = os.getpid()
        for proc in psutil.process_iter(["pid"]):
            if proc.pid in (0, 4, me):
                continue
            pids.append(proc.pid)
        total = max(len(pids), 1)
        for idx, pid in enumerate(pids):
            if self._cancel:
                return
            try:
                if trim_process(pid):
                    result["trimmed"] += 1
                else:
                    result["skipped"] += 1
            except Exception:
                result["skipped"] += 1
            if idx % 6 == 0:
                self.progress.emit(0.06 + 0.5 * idx / total, "释放进程内存")

        # ---------- 2. 清理陈旧临时文件（限时 3 秒） ----------
        cutoff = time.time() - self.min_age_hours * 3600
        deadline = time.perf_counter() + 3.0
        seen = set()
        walked = 0
        for root in TEMP_DIRS:
            if self._cancel or time.perf_counter() > deadline:
                break
            if not root or not os.path.isdir(root):
                continue
            real = os.path.realpath(root).lower()
            if real in seen or _is_protected(real):
                continue
            seen.add(real)
            for dirpath, _dirnames, filenames in os.walk(root, topdown=True):
                if self._cancel or time.perf_counter() > deadline:
                    break
                walked += 1
                if walked % 60 == 0:
                    self.progress.emit(0.6 + min(0.25, walked / 2400.0), "清理临时文件")
                for name in filenames:
                    path = os.path.join(dirpath, name)
                    try:
                        stat = os.stat(path)
                        if stat.st_mtime >= cutoff:
                            continue
                        os.remove(path)
                        result["temp_bytes"] += stat.st_size
                        result["temp_files"] += 1
                    except (OSError, PermissionError):
                        continue

        self.progress.emit(0.97, "汇总结果")
        after = psutil.virtual_memory().available
        result["freed"] = max(0, after - before)
