# -*- coding: utf-8 -*-
"""进程内存趋势：找出那个「在慢慢变大」的进程。

为什么要单独一个模块：现有的进程面板只回答「此刻谁最大」。但 24G 内存被吃光，
极少是某个进程一口气占 10G —— 更多是好几个进程各自每小时涨几百兆：
Idea 的索引缓存、浏览器的标签页、某个后台服务攒下来的对象。
这种涨法**任何瞬间看起来都不异常**，任务管理器也看不出差别，
只有把「现在」和「半小时前」摆在一起才看得见。

采样成本：每 30 秒遍历一次进程、只读 rss。实测 300 个进程约 8~15ms，
放在独立线程里，和界面线程完全无关。窗口 30 分钟 = 每个进程最多 60 个点，
300 个进程加起来约 1MB，可以忽略。

刻意不做的事：
  · 不主动弹卡。Idea 涨内存、JVM 还没 GC 的时候涨幅很正常，
    按阈值弹卡会天天喊狼来了。涨幅只做「看得见」，要不要动手由人决定。
  · 不改任何进程。这里是观察器，不是清理器。
"""

from __future__ import annotations

import threading
import time
from collections import deque

import psutil

WINDOW = 1800.0       # 观察窗口：30 分钟
STEP = 30.0           # 采样间隔
MIN_SPAN = 120.0      # 观察不满 2 分钟不谈趋势（两次采样的差值噪音太大）

_LOCK = threading.Lock()
_HIST: dict[int, deque] = {}      # pid -> deque[(ts, rss)]
_META: dict[int, tuple[str, float]] = {}   # pid -> (进程名, 创建时间)
_WORKER: threading.Thread | None = None
_STOP = threading.Event()


def _one_round() -> dict[int, tuple[str, float, int]]:
    """采一轮：pid -> (名字, 创建时间, 常驻内存)。"""
    out: dict[int, tuple[str, float, int]] = {}
    try:
        for proc in psutil.process_iter(["pid", "name", "memory_info", "create_time"]):
            try:
                info = proc.info
                pid = int(info["pid"])
                mem = info.get("memory_info")
                if mem is None:
                    continue
                name = (info.get("name") or "").strip()
                if not name:
                    continue
                out[pid] = (name, float(info.get("create_time") or 0.0), int(mem.rss))
            except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, ValueError):
                continue
    except Exception:
        return {}
    return out


def sample() -> None:
    """采一轮并写进历史。后台线程每 STEP 秒调一次，也允许手工调用（测试用）。"""
    cur = _one_round()
    if not cur:
        return
    now = time.monotonic()
    with _LOCK:
        for pid, (name, born, rss) in cur.items():
            meta = _META.get(pid)
            # PID 复用：同一个号换了进程（创建时间变了），旧历史必须丢掉，
            # 否则会把前一个进程的 800M 记到新进程头上 —— 那是纯误报。
            if meta is not None and abs(meta[1] - born) > 1.0:
                _HIST.pop(pid, None)
            _META[pid] = (name, born)
            dq = _HIST.get(pid)
            if dq is None:
                dq = deque()
                _HIST[pid] = dq
            dq.append((now, rss))
            while dq and now - dq[0][0] > WINDOW:
                dq.popleft()

        dead = [pid for pid in _HIST if pid not in cur]
        for pid in dead:
            _HIST.pop(pid, None)
            _META.pop(pid, None)


def _loop(interval: float) -> None:
    # 立刻先采一次，否则刚启动的前 30 秒面板上是空的
    sample()
    while not _STOP.wait(interval):
        sample()


def start(interval: float = STEP) -> None:
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    _STOP.clear()
    _WORKER = threading.Thread(target=_loop, args=(interval,), daemon=True,
                               name="memtrend")
    _WORKER.start()


def stop() -> None:
    _STOP.set()


def deltas() -> dict[int, dict]:
    """每个进程「窗口内涨了多少」。只在观察够久、且确实在涨时才返回。

    返回 {pid: {"name", "delta", "span", "rss"}}：
      delta 为正 = 这半小时胖了这么多字节（负数是变瘦，这里不返回）
    """
    now = time.monotonic()
    out: dict[int, dict] = {}
    with _LOCK:
        for pid, dq in _HIST.items():
            if len(dq) < 2:
                continue
            t0, r0 = dq[0]
            t1, r1 = dq[-1]
            span = t1 - t0
            if span < MIN_SPAN:
                continue
            # 只拿窗口内最早的那个点比，中间的小起伏不看 —— 关心的是趋势
            delta = r1 - r0
            if delta <= 0:
                continue
            name = _META.get(pid, ("", 0.0))[0]
            out[pid] = {"name": name, "delta": int(delta), "span": float(span),
                        "rss": int(r1), "now": now}
    return out


def observed() -> float:
    """当前最长的一条历史有多久（秒）。

    只用来回答一句「怎么还没出结果」：观察不满 MIN_SPAN 时面板要给个交代，
    写明「已 1 分 20 秒，满 2 分钟出结论」，否则用户会以为功能坏了。
    """
    with _LOCK:
        best = 0.0
        for dq in _HIST.values():
            if len(dq) >= 2:
                span = dq[-1][0] - dq[0][0]
                if span > best:
                    best = span
    return best


def reset() -> None:
    """测试用：清空历史。"""
    with _LOCK:
        _HIST.clear()
        _META.clear()
