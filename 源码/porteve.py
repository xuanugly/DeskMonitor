# -*- coding: utf-8 -*-
"""端口事件：谁起来了、谁断了、哪台机器连进来了。

拆成两半：
  · `EventState` —— 纯逻辑，喂快照、吐事件，不碰 Qt、不碰时间函数（now 由外部传），
    这样可以直接拿假数据跑单元测试（见 _diag/porteve_test.py）。
  · `PortWatcher` —— 后台线程，定时取 `ports.watch_snapshot()` 交给 EventState，
    有事件就 emit 到主线程去弹卡。

几条刻意的克制：
  · "开工"看的是有没有已建立的连接，不是端口在不在听 —— 挂在那儿没人连的端口
    跟没启动是同一个状态，弹「开始工作」只会让人以为出事了
  · 启动的第一帧只记基线，不报警 —— 否则每次开程序都会被自己的 7 个端口刷屏
  · 收工要等满 GRACE 秒才报 —— nodemon / 热重载每次重启都会短暂掉一下，不防抖就是狼来了
  · 同一个外部 IP 三分钟内只说一次 —— 浏览器、IDE 会不停地重连，每连一次弹一次没法用
"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import QThread, Signal

import ports

GRACE_DOWN = 6.0      # 没活干了多久才认定"真的收工"（避开连接池抖动 / 热重载）
# 同一个外部对端，多久之内不重复报。原来 3 分钟，调接口调试时一晚弹十几次；
# 现在 10 分钟 —— 持续在线的连接每帧都会刷新这个时间戳，所以真正的长连接
# 不会因为变长而重复弹，只有"断了又连上"才会重新计。
PEER_TTL = 600.0
SAME_GAP = 3.0        # 同一端口同一类事件的最短间隔
MAX_PER_TICK = 3      # 一次最多吐几条，剩下的宁可丢掉也不连弹


class EventState:
    """把「上一帧」和「这一帧」的"有没有活干"做差，产出事件。

    判定只认一件事：这个端口此刻有没有**已建立的连接**。
      · 开工（没活干 → 有活干）→ 弹「开始工作」
      · 收工（有活干 → 没活干）→ 弹「停止工作」
      · 来的这台机器不在本机 → 换成「外部连接」那张卡，带 IP

    只"在听"不算开工：一个挂在那儿没人连的 8080，和没启动的 8080，
    在用户眼里是同一个状态 —— 都不该弹「开始工作」。这是 2026-11-03 改的口径，
    之前按 LISTEN 判断，导致"3306 明明在听、我连上去却没反应"。
    """

    def __init__(self) -> None:
        self._busy: set[int] = set()               # 上一帧有活干的关注端口
        self._known: dict[int, tuple[int, str]] = {}   # 最后一次见到的 pid/进程名，收工时用它说话
        self._gone: dict[int, float] = {}          # 端口 -> 第一次发现它停手的时刻
        self._peer_seen: dict[tuple[int, str], float] = {}
        self._last_emit: dict[tuple[str, str], float] = {}
        self._focus: set[int] = set()              # 上一帧的关注列表，用来识别"刚被加进来"
        self._started = False

    # ------------------------------------------------------------------

    def feed(self, snap: dict, now: float) -> list[dict]:
        if not snap.get("ok", True):
            return []
        listen: dict[int, tuple[int, str]] = snap.get("listen") or {}
        conns: dict[int, int] = snap.get("conn") or {}
        recent: dict[int, dict] = snap.get("recent") or {}
        focus = ports.FOCUS_LABEL
        focus_now = set(focus)
        cur = {p: info for p, info in listen.items() if p in focus}

        # 「还在工作」不等于「这一帧恰好有连接」。
        #
        # HTTP 接口一次调用，TCP 只活几十毫秒，而采样是几百毫秒一帧 —— 按帧判，
        # 每次调用都会被读成「没活干 → 有活干 → 没活干」，右下角弹一次开始、
        # 过几秒再弹一次停止，别人调十次就弹二十次。
        #
        # 所以判据换成"最近一分钟内有没有人来过"：连续调试算同一段工作，
        # 只有真的安静满一分钟，才算这一段活干完了。
        busy: dict[int, int] = {}
        for p in cur:
            n = int(conns.get(p, 0))
            r = recent.get(p)
            if n > 0 or (r is not None and r.get("age", 1e9) <= ports.CONN_TTL):
                busy[p] = n

        if not self._started:
            # 第一帧只当基线：程序启动时已经有人在用的端口，不该被当成"刚刚开工"
            self._started = True
            self._busy = set(busy)
            self._known.update(cur)
            self._focus = focus_now
            return []

        # ---- 关注列表本身变了 ----
        # 从「其它监听」里挑一个正在干活的端口加进来，它不是"刚刚开工"，
        # 只是"刚刚开始看它"—— 报一条「开始工作」纯属冤枉。反过来移出关注，
        # 也不能被当成"停止工作"。所以列表一变动就直接改基线。
        if focus_now != self._focus:
            added = focus_now - self._focus
            dropped = self._focus - focus_now
            self._focus = focus_now
            for port in added:
                if port in busy:                   # 本来就在干活：静默收编，不弹卡
                    self._busy.add(port)
                if port in cur:
                    self._known[port] = cur[port]
                self._gone.pop(port, None)
            for port in dropped:
                self._busy.discard(port)
                self._gone.pop(port, None)
                self._known.pop(port, None)

        # ---- 外部对端去重 ----
        # 同一个 IP 三分钟内只算一次"新来的"：浏览器、IDE 会不停地重连，
        # 每连一次弹一次没法用。
        peers: dict[int, set[str]] = snap.get("peers") or {}
        fresh_ext: dict[int, list[str]] = {}
        for port, ips in peers.items():
            if port not in listen:                 # 端口已经不在听了，对端也谈不上
                continue
            new_ips = []
            for ip in ips:
                key = (port, ip)
                last = self._peer_seen.get(key)
                self._peer_seen[key] = now
                if last is None or now - last > PEER_TTL:
                    new_ips.append(ip)
            if new_ips:
                fresh_ext[port] = sorted(new_ips)
        ext_total = {port: len(ips) for port, ips in peers.items()}

        out: list[dict] = []
        prev = self._busy

        # ---- 开工 ----
        for port in sorted(busy):
            if port in prev:
                continue
            if port in self._gone:                 # 掉了一下又回来（连接池抖动），安静
                del self._gone[port]
                continue
            pid, proc = cur.get(port, (0, ""))
            ips = fresh_ext.pop(port, [])
            if ips:
                # 第一次的活就是外面来的：直接说"外部连接"，不重复报两条
                out.append(self._event(
                    "ext", port, now, pid=pid, proc=proc,
                    ips=ips, total=ext_total.get(port, len(ips)),
                ))
            elif peers.get(port):
                # 外面这台机器还连着，只是还在 PEER_TTL 的静默期内。
                # 这时候再补一条「开始工作」是纯噪音：用户刚看过"外部连接"，
                # 过一会儿又收到"开始工作"，会以为服务重启了。
                continue
            else:
                out.append(self._event("up", port, now, pid=pid, proc=proc))

        # ---- 本来就在干活，外面又来了新机器 ----
        for port in sorted(fresh_ext):
            if port not in busy:
                continue
            pid, proc = cur.get(port, (0, ""))
            out.append(self._event(
                "ext", port, now, pid=pid, proc=proc,
                ips=fresh_ext[port], total=ext_total.get(port, len(fresh_ext[port])),
            ))

        # ---- 收工：没活干了先记一笔时间，够久才认定真的收工 ----
        for port in sorted(prev - set(busy)):
            self._gone.setdefault(port, now)
        for port in sorted(self._gone):
            if port in busy:                       # 又忙起来了，撤销
                del self._gone[port]
                continue
            if now - self._gone[port] < GRACE_DOWN:
                continue
            del self._gone[port]
            pid, proc = self._known.get(port, (0, ""))
            out.append(self._event("down", port, now, pid=pid, proc=proc))

        self._busy = set(busy)
        self._known.update(cur)

        # 清理：太久没出现的对端记录，别让字典无限长
        if len(self._peer_seen) > 256:
            for key, ts in list(self._peer_seen.items()):
                if now - ts > PEER_TTL:
                    self._peer_seen.pop(key, None)

        return self._apply_gate(out, now)

    # ------------------------------------------------------------------

    def _event(self, kind: str, port: int, _now: float, **kw) -> dict:
        ev = {
            "kind": kind,
            "port": port,
            "label": ports.FOCUS_LABEL.get(port, ""),
            # 显示用的是墙上时间；now 是 monotonic，拿来算间隔可以，拿去格式化就成了 12:01
            "ts": time.time(),
            "pid": 0,
            "proc": "",
            "ips": [],
            "total": 0,
        }
        ev.update(kw)
        return ev

    def _apply_gate(self, events: list[dict], now: float) -> list[dict]:
        """同类事件在 SAME_GAP 内只留一条，且一次最多 MAX_PER_TICK 条。"""
        kept: list[dict] = []
        for ev in events:
            gate = (ev["kind"], str(ev["port"]))
            if now - self._last_emit.get(gate, -1e9) < SAME_GAP:
                continue
            self._last_emit[gate] = now
            kept.append(ev)
            if len(kept) >= MAX_PER_TICK:
                break
        return kept


class PortWatcher(QThread):
    """后台定时取快照 → 算事件。

    0.5 秒一拍。不追求"每一毫秒都看见"——那要靠 ETW，轮询做不到：
    实测 0.25 秒一次要吃掉 9% 的单核，而 0.5 秒只要 1.2%，抓到的信息却没差。
    短连接靠的是 TCP 留下的 TIME_WAIT（能躺两分钟），慢一点也跑不掉。
    """

    events = Signal(list)

    def __init__(self, interval: float = 0.5) -> None:
        super().__init__()
        self.interval = max(0.2, float(interval))
        self._stop = threading.Event()
        self.state = EventState()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # noqa: D401
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                evs = self.state.feed(ports.watch_snapshot(), started)
                if evs:
                    self.events.emit(evs)
            except Exception:
                pass
            elapsed = time.monotonic() - started
            self._stop.wait(max(self.interval - elapsed, 0.2))
