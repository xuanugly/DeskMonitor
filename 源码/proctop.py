# -*- coding: utf-8 -*-
"""进程占用 Top 面板。

点主面板的 CPU / 内存环弹出来，回答那句「到底是谁在吃我的 CPU / 内存」。
风格与端口面板一致：深色玻璃卡、圆角、无边框、常驻置顶、光标离开自动收起。

设计约束：
  · 采集在工作线程里（要遍历全部进程），绝不卡 UI
  · 面板关掉就停定时器，关掉期间零开销
  · 结束进程复用端口面板那套「两段确认 + 按需提权」，不引入第二套心智
"""

from __future__ import annotations

import threading
import time

import memtrend

from PySide6.QtCore import QPointF, QRectF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

import ports
import sensors
from eyecare import (
    FONT_NUM,
    FONT_UI,
    TEXT_DIM,
    TEXT_HI,
    TEXT_LOW,
    TEXT_MID,
    ensure_fonts,
)

PANEL_W = 306
PAD = 16
ROW_H = 34
HEAD_H = 50
TAB_H = 30
FOOT_H = 20

TEAL = QColor("#5EEAD4")
RED = QColor("#FB7185")
AMBER = QColor("#FBBF24")
CPU_C1 = QColor("#38BDF8")
CPU_C2 = QColor("#6366F1")
MEM_C1 = QColor("#C084FC")
MEM_C2 = QColor("#F472B6")
ARM_SECONDS = 3.0

# 内存涨幅：三道线决定怎么显示，而不是"涨了就报警"。
#   100MB 以下不显示 —— 进程收缩扩张几下是日常，标出来只是噪音
#   300MB 起转黄   —— 值得看一眼，但常见于索引、编译缓存，未必是坏事
#   800MB 起转红   —— 半小时涨这么多，基本可以按泄漏处理了
GROW_W = 46
TREND_SHOW = 100 * 1024**2
TREND_WARN = 300 * 1024**2
TREND_BAD = 800 * 1024**2
GROW_KEEP = 7          # 涨幅页只留前 7 名，和另外两页的行数对齐，面板高度不跳

TAB_LABEL = {"cpu": "按 CPU", "mem": "按内存", "grow": "涨幅"}
VIEWS = ("cpu", "mem", "grow")


def _fmt_grow(num: int) -> str:
    """涨幅的短写法。行里只有 46px，写不下 "1.2 GB"。"""
    mb = num / 1048576.0
    if mb >= 1024:
        return f"{mb / 1024:.1f}G"
    return f"{mb:.0f}M"


def _rounded(rect: QRectF, r: float) -> QPainterPath:
    p = QPainterPath()
    p.addRoundedRect(rect, r, r)
    return p


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def human_rss(rss: int) -> str:
    if rss >= 1024**3:
        return f"{rss / 1024**3:.1f} GB"
    if rss >= 1024**2:
        return f"{rss / 1024**2:.0f} MB"
    return f"{rss / 1024:.0f} KB"


def fmt_pct(val: float) -> str:
    """整机占比的数字：两位数以上不留小数，个位数留一位。

    归一化到整机后，12 核机器上「单核跑满」只有 8.3%，全用整数会显示成 8%，
    看不出差别；全用一位小数又让 42% 变成 42.0% 显得啰嗦。分档最好读。
    """
    val = max(0.0, float(val))
    if val < 0.05:
        return "0%"
    return f"{val:.0f}%" if val >= 9.95 else f"{val:.1f}%"


# ---------------------------------------------------------------- 工作线程


class TopWorker(QThread):
    """遍历全部进程 + 0.4 秒基线等待，只能在后台线程里跑。"""

    done = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self._wake = threading.Event()
        self._stop = False
        self._pending = False

    def request(self) -> None:
        self._pending = True
        self._wake.set()

    def run(self) -> None:  # noqa: D401
        while not self._stop:
            self._wake.wait(0.4)
            if self._stop:
                break
            if not self._pending:
                continue
            self._pending = False
            self._wake.clear()
            try:
                data = sensors.top_processes()
            except Exception as exc:
                data = {"error": str(exc)}
            self.done.emit(data)

    def stop(self) -> None:
        self._stop = True
        self._wake.set()


class KillPidWorker(QThread):
    """terminate 最长等 4 秒，必须挪出主线程。"""

    done = Signal(bool, str, bool)

    def __init__(self, pid: int) -> None:
        super().__init__()
        self.pid = pid

    def run(self) -> None:  # noqa: D401
        try:
            ok, msg, need_admin = ports.stop_pid(self.pid)
        except Exception as exc:
            ok, msg, need_admin = False, f"结束失败：{exc}", False
        self.done.emit(ok, msg, need_admin)


class ElevateWorker(QThread):
    """拉起提权子进程后，盯着目标进程是否真的没了。"""

    done = Signal(bool, str)

    def __init__(self, pid: int) -> None:
        super().__init__()
        self.pid = pid

    def run(self) -> None:  # noqa: D401
        ok, msg = ports.elevate_kill_pid(self.pid)
        if not ok:
            self.done.emit(False, msg)
            return
        import psutil

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                alive = psutil.pid_exists(self.pid) and not _is_zombie(self.pid)
            except Exception:
                alive = False
            if not alive:
                self.done.emit(True, "已结束（管理员权限）")
                return
            time.sleep(0.25)
        self.done.emit(False, "提权后仍未结束，可能被服务恢复策略拉起")


def _is_zombie(pid: int) -> bool:
    try:
        import psutil

        proc = psutil.Process(pid)
        return proc.status() == psutil.STATUS_ZOMBIE
    except Exception:
        return True


# ---------------------------------------------------------------- 面板


class ProcTopPanel(QWidget):
    closed = Signal()

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setWindowTitle("进程占用")
        ensure_fonts()

        self.data: dict | None = None
        self._trend: dict[int, dict] = {}   # pid -> 近 30 分钟的内存涨幅
        self._view = "cpu"              # cpu / mem / grow
        self._h = 260
        self._hover_row = -1
        self._hover_tab = ""
        self._hot = ""                  # close
        self._armed_pid = 0             # 已点过一次「释放」、等待确认
        self._arm_until = 0.0
        self._note = ""
        self._note_until = 0.0
        self._last_hover = time.monotonic()
        self._appear = 0.0
        self._closing = False
        self._anchor = QRectF(0, 0, 0, 0)
        self._kill_worker: KillPidWorker | None = None
        self._elev_worker: ElevateWorker | None = None

        self._worker = TopWorker()
        self._worker.done.connect(self._on_data)
        self._worker.start()

        self._refresh = QTimer(self)
        self._refresh.setInterval(2000)
        self._refresh.timeout.connect(self.request)

        self._logic = QTimer(self)
        self._logic.setInterval(200)
        self._logic.timeout.connect(self._tick)

        self._anim = QTimer(self)
        self._anim.setInterval(16)
        self._anim.timeout.connect(self._fade)

        self.resize(PANEL_W, self._h)

    # ------------------------------------------------------------ 数据

    def request(self) -> None:
        self._worker.request()

    def _on_data(self, data: dict) -> None:
        self.data = data
        # 涨幅只在数据刷新时算一次，不放进 paintEvent：面板每帧重绘，
        # 每次都在锁里复制三百个进程的历史，纯属浪费。
        try:
            self._trend = memtrend.deltas()
        except Exception:
            self._trend = {}
        self._reflow()
        self.update()

    # ------------------------------------------------------------ 显示 / 隐藏

    def open_at(self, anchor: QRectF, view: str = "cpu") -> None:
        try:
            self._anchor = QRectF(
                float(anchor.x()), float(anchor.y()),
                float(anchor.width()), float(anchor.height()),
            )
        except (AttributeError, TypeError):
            self._anchor = QRectF(0, 0, 0, 0)
        self._view = view if view in VIEWS else "cpu"
        self._last_hover = time.monotonic()
        self._armed_pid = 0
        self._note = ""
        self.data = None
        self._reflow()
        self._place()
        self._closing = False
        self._appear = 0.0
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._anim.start()
        self.request()
        self._refresh.start()
        self._logic.start()

    def set_view(self, view: str) -> None:
        if view in VIEWS and view != self._view:
            self._view = view
            self._armed_pid = 0
            self.update()

    def dismiss(self) -> None:
        if not self.isVisible() or self._closing:
            return
        self._closing = True
        self._anim.start()

    def shutdown(self) -> None:
        self._refresh.stop()
        self._logic.stop()
        self._anim.stop()
        try:
            self._worker.stop()
            self._worker.wait(1000)
        except Exception:
            pass
        for attr in ("_kill_worker", "_elev_worker"):
            w = getattr(self, attr)
            if w is not None:
                try:
                    w.wait(1500)
                except Exception:
                    pass
                setattr(self, attr, None)
        self.close()

    def _fade(self) -> None:
        if self._closing:
            self._appear = max(0.0, self._appear - 0.14)
            if self._appear <= 0.0:
                self._anim.stop()
                self._refresh.stop()
                self._logic.stop()
                self.hide()
                self._closing = False
                self.closed.emit()
                return
        else:
            self._appear = min(1.0, self._appear + 0.14)
            if self._appear >= 1.0:
                self._anim.stop()
        self.setWindowOpacity(self._appear)
        self.update()

    def hovered(self) -> bool:
        return self._under_cursor()

    def _place(self) -> None:
        scr = QGuiApplication.primaryScreen().availableGeometry()
        a = self._anchor
        if a.width() <= 0 or a.height() <= 0:
            x = int(scr.right()) - PANEL_W - 40
            y = int(scr.center().y() - self._h / 2)
        else:
            # 卡片贴右边缘，所以优先放在卡片左侧
            x = int(a.x()) - PANEL_W - 12
            if x < scr.left() + 8:
                x = int(a.x() + a.width()) + 12
            y = int(a.y() + (a.height() - self._h) / 2)
        x = max(scr.left() + 8, min(x, scr.right() - PANEL_W - 8))
        y = max(scr.top() + 8, min(y, scr.bottom() - self._h - 8))
        self.move(x, y)

    def _reflow(self) -> None:
        d = self.data
        n = 0
        if d and "error" not in d:
            n = max(len(d.get("cpu") or []), len(d.get("mem") or []))
        n = max(n, len(self._grow_rows()))
        n = max(n, 5)                  # 空数据时也留个稳定高度，别塌成一条
        h = HEAD_H + TAB_H + 10 + n * ROW_H + FOOT_H + 8
        if h != self._h:
            self._h = h
            self.resize(PANEL_W, h)
            if self.isVisible():
                self._place()

    # ------------------------------------------------------------ 计时

    def _tick(self) -> None:
        now = time.monotonic()
        if self._armed_pid and now > self._arm_until:
            self._armed_pid = 0
            self.update()
        if self._note and now > self._note_until:
            self._note = ""
            self.update()
        if self._under_cursor():
            self._last_hover = now
        elif now - self._last_hover > 5.0 and not self._closing:
            self.dismiss()

    def _under_cursor(self) -> bool:
        try:
            if not self.isVisible():
                return False
            return self.rect().contains(self.mapFromGlobal(QCursor.pos()))
        except Exception:
            return False

    # ------------------------------------------------------------ 命中

    def _btn_rect(self) -> QRectF:
        return QRectF(PANEL_W - PAD - 14, 16, 20, 20)

    def _tab_rects(self) -> dict[str, QRectF]:
        w = (PANEL_W - 2 * PAD) / 3
        return {
            "cpu": QRectF(PAD, HEAD_H, w, TAB_H),
            "mem": QRectF(PAD + w, HEAD_H, w, TAB_H),
            "grow": QRectF(PAD + 2 * w, HEAD_H, w, TAB_H),
        }

    def _rows_top(self) -> float:
        return HEAD_H + TAB_H + 10

    def _row_at(self, pos: QPointF) -> int:
        rows = self._current_rows()
        top = self._rows_top()
        for i in range(len(rows)):
            if top + i * ROW_H <= pos.y() <= top + (i + 1) * ROW_H:
                return i
        return -1

    def _current_rows(self) -> list[dict]:
        if self._view == "grow":
            return self._grow_rows()
        d = self.data or {}
        if not d or "error" in d:
            return []
        return d.get(self._view) or []

    def _grow_rows(self) -> list[dict]:
        """按「近半小时涨了多少」排的行。

        这一页存在的理由：CPU/内存两页都按「此刻多大」排名，一个总共 300M、
        半小时涨 250M 的进程永远进不了 TOP 7，可它才是在慢慢吃光内存的那个。
        """
        rows = [
            {"pid": pid, "name": info.get("name") or "?", "delta": int(info.get("delta") or 0),
             "rss": int(info.get("rss") or 0), "span": float(info.get("span") or 0.0)}
            for pid, info in self._trend.items()
        ]
        rows.sort(key=lambda r: r["delta"], reverse=True)
        return rows[:GROW_KEEP]

    def _in_pill(self, pos: QPointF) -> bool:
        return pos.x() >= PANEL_W - PAD - 48

    # ------------------------------------------------------------ 交互

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        hot = "close" if self._btn_rect().contains(pos) else ""
        tab = ""
        for key, r in self._tab_rects().items():
            if r.contains(pos):
                tab = key
        idx = self._row_at(pos)
        if hot != self._hot or idx != self._hover_row or tab != self._hover_tab:
            self._hot = hot
            self._hover_row = idx
            self._hover_tab = tab
            if hot or tab or idx >= 0:
                self.setCursor(Qt.PointingHandCursor)
            else:
                self.setCursor(Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover_row >= 0 or self._hot or self._hover_tab:
            self._hover_row = -1
            self._hot = ""
            self._hover_tab = ""
            self.setCursor(Qt.ArrowCursor)
            self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        pos = event.position()
        if self._btn_rect().contains(pos):
            self.dismiss()
            return
        for key, r in self._tab_rects().items():
            if r.contains(pos):
                self.set_view(key)
                return

        idx = self._row_at(pos)
        rows = self._current_rows()
        if not (0 <= idx < len(rows)):
            return
        row = rows[idx]

        # 右侧「释放」热区：两段确认，和端口面板一致
        if self._in_pill(pos):
            pid = int(row.get("pid") or 0)
            if self._armed_pid == pid and time.monotonic() <= self._arm_until:
                self._kill(row)
            else:
                self._armed_pid = pid
                self._arm_until = time.monotonic() + ARM_SECONDS
                self.update()
            return

        name = row.get("name") or "?"
        QGuiApplication.clipboard().setText(name)
        self._set_note(f"已复制 {name}")

    def _set_note(self, text: str, bad: bool = False) -> None:
        self._note = text
        self._note_until = time.monotonic() + 2.2
        self._note_bad = bad
        self.update()

    def _kill(self, row: dict) -> None:
        pid = int(row.get("pid") or 0)
        name = row.get("name") or "?"
        self._armed_pid = 0
        if pid == 0:
            self._set_note("没有进程号", bad=True)
            return
        self._set_note(f"正在结束 {name}…")
        worker = KillPidWorker(pid)
        worker.done.connect(lambda ok, msg, need: self._on_killed(pid, name, ok, msg, need))
        worker.finished.connect(self._on_kill_done)
        self._kill_worker = worker
        worker.start()

    def _on_killed(self, pid: int, name: str, ok: bool, msg: str, need_admin: bool) -> None:
        if ok:
            self._set_note(msg)
            QTimer.singleShot(400, self.request)
            return
        if not need_admin:
            self._set_note(msg, bad=True)
            return
        self._set_note(f"{name} 需要管理员权限，正在请求…")
        elev = ElevateWorker(pid)
        elev.done.connect(self._on_elevated)
        elev.finished.connect(self._on_elev_done)
        self._elev_worker = elev
        elev.start()

    def _on_elevated(self, ok: bool, msg: str) -> None:
        self._set_note(msg, bad=not ok)
        if ok:
            QTimer.singleShot(400, self.request)

    def _on_kill_done(self) -> None:
        if self._kill_worker is not None:
            self._kill_worker.deleteLater()
            self._kill_worker = None

    def _on_elev_done(self) -> None:
        if self._elev_worker is not None:
            self._elev_worker.deleteLater()
            self._elev_worker = None

    # ------------------------------------------------------------ 绘制

    def _txt(
        self,
        p: QPainter,
        x: float,
        y: float,
        text: str,
        size: float,
        color: QColor,
        weight: QFont.Weight = QFont.Normal,
        spacing: float = 0.0,
        width: float = 0.0,
        align=Qt.AlignLeft,
        num: bool = False,
        height: float = 0.0,
    ) -> None:
        f = QFont(FONT_NUM if num else FONT_UI)
        f.setPixelSize(max(8, int(round(size))))
        f.setWeight(weight)
        if spacing:
            f.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
        p.setFont(f)
        p.setPen(color)
        if width:
            p.drawText(
                QRectF(x, y, width, height or size * 1.6),
                int(align) | int(Qt.AlignVCenter),
                text,
            )
        else:
            p.drawText(QPointF(x, y), text)

    def _elide(self, text: str, size: float, width: float, num: bool = False) -> str:
        f = QFont(FONT_NUM if num else FONT_UI)
        f.setPixelSize(max(8, int(round(size))))
        return QFontMetrics(f).elidedText(text, Qt.ElideRight, int(width))

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        rect = QRectF(0, 0, PANEL_W, self._h)

        p.setPen(Qt.NoPen)
        for i in range(14, 0, -1):
            a = int(26 * (1 - i / 14) ** 1.8)
            if a <= 0:
                continue
            p.setBrush(QColor(0, 0, 0, a))
            p.drawPath(_rounded(rect.adjusted(-i, -i + 3, i, i + 3), 20 + i * 0.5))

        path = _rounded(rect, 20)
        p.setBrush(QColor(15, 17, 23))
        p.drawPath(path)
        p.save()
        p.setClipPath(path)
        bg = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        bg.setColorAt(0.0, QColor(30, 39, 46))
        bg.setColorAt(0.42, QColor(19, 24, 30))
        bg.setColorAt(1.0, QColor(11, 14, 19))
        p.fillRect(rect, bg)
        glow = QRadialGradient(QPointF(rect.center().x(), 26), 230)
        glow.setColorAt(0.0, QColor(94, 234, 212, 22))
        glow.setColorAt(1.0, QColor(94, 234, 212, 0))
        p.fillRect(rect, glow)
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawPath(_rounded(rect.adjusted(0.5, 0.5, -0.5, -0.5), 20))

        self._paint_head(p)
        self._paint_tabs(p)
        self._paint_rows(p)
        self._paint_foot(p)
        p.end()

    def _paint_head(self, p: QPainter) -> None:
        # 标题走渐变字，和主卡片的字标同一套色（天蓝 → 靛蓝 → 淡紫）
        title = "进程占用"
        f = QFont(FONT_UI)
        f.setPixelSize(13)
        f.setWeight(QFont.DemiBold)
        f.setLetterSpacing(QFont.AbsoluteSpacing, 0.5)
        w_title = QFontMetrics(f).horizontalAdvance(title)
        grad = QLinearGradient(PAD, 0, PAD + w_title, 0)
        grad.setColorAt(0.0, QColor("#7DD3FC"))
        grad.setColorAt(0.55, QColor("#A5B4FC"))
        grad.setColorAt(1.0, QColor("#C4B5FD"))
        p.setFont(f)
        p.setPen(QPen(grad, 1))
        p.drawText(QPointF(PAD, 24), title)

        # 右上角一枚 TOP 7 小徽章，说明这个列表的长度口径（靠右放，别压到副标题）
        rows = self._current_rows()
        if rows:
            chip = QRectF(PANEL_W - PAD - 14 - 10 - 44, 12, 44, 15)
            p.setPen(QPen(QColor(94, 234, 212, 90), 1))
            p.setBrush(QColor(94, 234, 212, 18))
            p.drawRoundedRect(chip, 7.5, 7.5)
            self._txt(
                p, chip.x(), chip.y(), f"TOP {len(rows)}", 7.5, TEAL,
                QFont.DemiBold, 0.8, chip.width(), Qt.AlignHCenter,
                num=True, height=chip.height(),
            )

        live = bool(rows)
        if self._view == "grow":
            sub = "近 30 分钟涨得最多" if live else "正在观察…"
        elif live:
            ncpu = int((self.data or {}).get("ncpu") or 0)
            sub = f"整机 {ncpu} 核 · 点行复制 · 悬停释放" if ncpu else "点行复制 · 悬停释放"
        else:
            sub = "正在读取进程…"
        self._txt(p, PAD, 38, sub, 9, TEXT_LOW, QFont.Normal, 0.1)

        br = self._btn_rect()
        hot = self._hot == "close"
        cx, cy = br.center().x(), br.center().y()
        if hot:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 22))
            p.drawEllipse(QPointF(cx, cy), 10, 10)
        p.setPen(QPen(TEXT_HI if hot else TEXT_LOW, 1.4, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(cx - 3.4, cy - 3.4), QPointF(cx + 3.4, cy + 3.4))
        p.drawLine(QPointF(cx + 3.4, cy - 3.4), QPointF(cx - 3.4, cy + 3.4))

    def _paint_tabs(self, p: QPainter) -> None:
        for key, r in self._tab_rects().items():
            active = self._view == key
            hover = self._hover_tab == key
            if active:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 16))
                p.drawRoundedRect(r.adjusted(1, 2, -1, -2), 8, 8)
            elif hover:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 8))
                p.drawRoundedRect(r.adjusted(1, 2, -1, -2), 8, 8)
            label = TAB_LABEL.get(key, key)
            color = TEXT_HI if active else (TEXT_MID if hover else TEXT_LOW)
            self._txt(
                p, r.x(), r.y(), label, 10, color,
                QFont.DemiBold if active else QFont.Normal, 0.2,
                r.width(), Qt.AlignHCenter, height=r.height(),
            )

    def _paint_rows(self, p: QPainter) -> None:
        if self._view == "grow":
            self._paint_grow_rows(p)
            return
        rows = self._current_rows()
        top = self._rows_top()
        d = self.data or {}

        if d and "error" in d:
            self._txt(
                p, PAD, top + 4, f"读取失败：{d['error']}", 9.5, RED,
                QFont.Normal, 0.1, PANEL_W - 2 * PAD,
            )
            return
        if not rows:
            self._txt(
                p, PAD, top + 4, "正在读取进程…", 9.5, TEXT_LOW,
                QFont.Normal, 0.1, PANEL_W - 2 * PAD,
            )
            return

        is_cpu = self._view == "cpu"
        c1, c2 = (CPU_C1, CPU_C2) if is_cpu else (MEM_C1, MEM_C2)

        # 条形按「当前列表第一名」归一：两个标签页的口径不同（CPU 是整机占比、
        # 内存是占总内存），绝对刻度画出来 CPU 页永远一片矮桩，条形就白画了。
        vals = [
            float((r.get("cpu") if is_cpu else r.get("mem_pct")) or 0.0) for r in rows
        ]
        peak = max(vals) if vals else 0.0

        for i, row in enumerate(rows):
            y = top + i * ROW_H
            pid = int(row.get("pid") or 0)
            armed = bool(self._armed_pid) and pid == self._armed_pid
            hover = i == self._hover_row

            if armed:
                p.setPen(QPen(QColor(251, 113, 133, 110), 1))
                p.setBrush(QColor(251, 113, 133, 28))
                p.drawRoundedRect(
                    QRectF(PAD - 4, y + 1, PANEL_W - 2 * PAD + 8, ROW_H - 2), 7, 7
                )
            elif hover:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 11))
                p.drawRoundedRect(
                    QRectF(PAD - 4, y + 1, PANEL_W - 2 * PAD + 8, ROW_H - 2), 7, 7
                )

            # 排名
            self._txt(
                p, PAD, y, f"{i + 1}", 10.5, TEXT_HI if i < 3 else TEXT_DIM,
                QFont.DemiBold, 0.2, 20, Qt.AlignLeft, num=True, height=ROW_H,
            )

            name = row.get("name") or "?"
            if armed:
                self._txt(
                    p, PAD + 22, y, self._elide(f"再点一次结束 {name}", 9.5, PANEL_W - 2 * PAD - 30),
                    9.5, RED, QFont.Medium, 0, PANEL_W - 2 * PAD - 30, height=ROW_H,
                )
                continue

            # 近半小时的涨幅。只在内存页出现 —— CPU 本来就该忽高忽低，
            # 给它算"趋势"是误导；而内存只涨不落，才是能据以动手的信号。
            delta = 0
            if not is_cpu and not hover:
                info = self._trend.get(pid) or {}
                delta = int(info.get("delta") or 0)
                if delta < TREND_SHOW:
                    delta = 0
            grow_w = GROW_W if delta else 0.0

            # 进程名（悬停时右侧让位给「释放」药丸）
            name_w = PANEL_W - 2 * PAD - 22 - (52 if hover else 56) - grow_w
            self._txt(
                p, PAD + 22, y, self._elide(name, 10, name_w),
                10, TEXT_MID, QFont.Normal, 0, name_w, height=ROW_H,
            )

            if delta:
                if delta >= TREND_BAD:
                    gcolor = RED
                elif delta >= TREND_WARN:
                    gcolor = AMBER
                else:
                    gcolor = TEXT_LOW     # 涨了一点，但还不到该警惕的量级
                self._txt(
                    p, PANEL_W - PAD - 52 - GROW_W, y, f"+{_fmt_grow(delta)}", 9,
                    gcolor, QFont.Medium, 0, GROW_W - 6, Qt.AlignRight,
                    num=True, height=ROW_H,
                )

            if is_cpu:
                val = float(row.get("cpu") or 0.0)
            else:
                val = float(row.get("mem_pct") or 0.0)
            val_txt = fmt_pct(val)

            if hover:
                pill = QRectF(PANEL_W - PAD - 44, y + ROW_H / 2 - 9, 44, 18)
                p.setPen(QPen(QColor(255, 255, 255, 42), 1))
                p.setBrush(QColor(255, 255, 255, 10))
                p.drawRoundedRect(pill, 9, 9)
                self._txt(
                    p, pill.x(), pill.y(), "释放", 9, TEXT_MID, QFont.Medium, 0.4,
                    pill.width(), Qt.AlignHCenter, height=pill.height(),
                )
            else:
                self._txt(
                    p, PANEL_W - PAD - 52, y, val_txt, 10, TEXT_HI, QFont.Medium,
                    0, 52, Qt.AlignRight, num=True, height=ROW_H,
                )

            # 迷你条
            bar_x = PAD + 22
            bar_w = PANEL_W - 2 * PAD - 22 - 8
            bar_y = y + ROW_H - 7
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 16))
            p.drawRoundedRect(QRectF(bar_x, bar_y, bar_w, 3), 1.5, 1.5)
            ratio = _clamp(val / peak if peak > 0 else 0.0, 0.0, 1.0)
            if ratio > 0.02:
                grad = QLinearGradient(bar_x, 0, bar_x + bar_w, 0)
                grad.setColorAt(0.0, c1)
                grad.setColorAt(1.0, c2)
                p.setBrush(grad)
                p.drawRoundedRect(
                    QRectF(bar_x, bar_y, bar_w * ratio, 3), 1.5, 1.5
                )

    def _grow_color(self, delta: int) -> QColor:
        if delta >= TREND_BAD:
            return RED
        if delta >= TREND_WARN:
            return AMBER
        if delta >= TREND_SHOW:
            return TEXT_LOW
        return TEXT_DIM

    def _paint_grow_rows(self, p: QPainter) -> None:
        """涨幅页：横轴换成「半小时涨了多少」，专抓体积小但一直长的那种。"""
        rows = self._grow_rows()
        top = self._rows_top()
        if not rows:
            span = 0.0
            try:
                span = memtrend.observed()
            except Exception:
                pass
            if span < memtrend.MIN_SPAN:
                # 观察期占满整个列表区域，别让面板空成一张纸：
                # 居中给一句交代 + 一条进度，用户才知道这是「在等」而不是「坏了」
                avail = max(60.0, self._h - top - FOOT_H - 8)
                cy = top + avail * 0.40
                self._txt(
                    p, PAD, cy - 14, "还在观察", 11, TEXT_MID,
                    QFont.Medium, 0.4, PANEL_W - 2 * PAD, Qt.AlignHCenter, height=18,
                )
                bw = 132.0
                bx = (PANEL_W - bw) / 2
                by = cy + 10
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 16))
                p.drawRoundedRect(QRectF(bx, by, bw, 3), 1.5, 1.5)
                ratio = _clamp(span / memtrend.MIN_SPAN, 0.0, 1.0)
                if ratio > 0.02:
                    grad = QLinearGradient(bx, 0, bx + bw, 0)
                    grad.setColorAt(0.0, MEM_C1)
                    grad.setColorAt(1.0, MEM_C2)
                    p.setBrush(grad)
                    p.drawRoundedRect(QRectF(bx, by, bw * ratio, 3), 1.5, 1.5)
                self._txt(
                    p, PAD, by + 10,
                    f"已看 {int(span)} 秒 · 满 {int(memtrend.MIN_SPAN / 60)} 分钟才出结论",
                    8.5, TEXT_LOW, QFont.Normal, 0.1, PANEL_W - 2 * PAD,
                    Qt.AlignHCenter, height=14,
                )
            else:
                avail = max(60.0, self._h - top - FOOT_H - 8)
                cy = top + avail * 0.40
                self._txt(
                    p, PAD, cy - 14, "这半小时没有进程在变胖", 10, TEXT_MID,
                    QFont.Medium, 0.2, PANEL_W - 2 * PAD, Qt.AlignHCenter, height=18,
                )
                self._txt(
                    p, PAD, cy + 8, "继续观察，有变化会自动排上来",
                    8.5, TEXT_LOW, QFont.Normal, 0.1, PANEL_W - 2 * PAD,
                    Qt.AlignHCenter, height=14,
                )
            return

        peak = max(int(r["delta"]) for r in rows) or 1

        for i, row in enumerate(rows):
            y = top + i * ROW_H
            pid = int(row.get("pid") or 0)
            armed = bool(self._armed_pid) and pid == self._armed_pid
            hover = i == self._hover_row

            if armed:
                p.setPen(QPen(QColor(251, 113, 133, 110), 1))
                p.setBrush(QColor(251, 113, 133, 28))
                p.drawRoundedRect(
                    QRectF(PAD - 4, y + 1, PANEL_W - 2 * PAD + 8, ROW_H - 2), 7, 7
                )
            elif hover:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 11))
                p.drawRoundedRect(
                    QRectF(PAD - 4, y + 1, PANEL_W - 2 * PAD + 8, ROW_H - 2), 7, 7
                )

            self._txt(
                p, PAD, y, f"{i + 1}", 10.5, TEXT_HI if i < 3 else TEXT_DIM,
                QFont.DemiBold, 0.2, 20, Qt.AlignLeft, num=True, height=ROW_H,
            )

            name = row.get("name") or "?"
            if armed:
                self._txt(
                    p, PAD + 22, y, self._elide(f"再点一次结束 {name}", 9.5, PANEL_W - 2 * PAD - 30),
                    9.5, RED, QFont.Medium, 0, PANEL_W - 2 * PAD - 30, height=ROW_H,
                )
                continue

            delta = int(row.get("delta") or 0)
            rss = int(row.get("rss") or 0)
            span = float(row.get("span") or 0.0)

            name_w = PANEL_W - 2 * PAD - 22 - 58
            self._txt(
                p, PAD + 22, y + 1, self._elide(name, 10, name_w),
                10, TEXT_MID, QFont.Normal, 0, name_w, height=18,
            )
            # 副行：哪一号进程 + 此刻多大 + 观察了多久。同名进程（浏览器、
            # 编辑器各开一堆）光看名字分不清是谁，PID 是唯一的抓手；
            # 300M 涨 250M 和 8G 涨 250M 也差得远，得把现在的体积摆出来。
            sub = f"#{pid} · {human_rss(rss)}"
            if span >= 60:
                sub += f" · 观察 {int(span / 60)} 分"
            self._txt(
                p, PAD + 22, y + 18, sub, 7.5, TEXT_LOW,
                QFont.Normal, 0.2, name_w, height=10,
            )

            if hover:
                pill = QRectF(PANEL_W - PAD - 44, y + ROW_H / 2 - 9, 44, 18)
                p.setPen(QPen(QColor(255, 255, 255, 42), 1))
                p.setBrush(QColor(255, 255, 255, 10))
                p.drawRoundedRect(pill, 9, 9)
                self._txt(
                    p, pill.x(), pill.y(), "释放", 9, TEXT_MID, QFont.Medium, 0.4,
                    pill.width(), Qt.AlignHCenter, height=pill.height(),
                )
            else:
                self._txt(
                    p, PANEL_W - PAD - 58, y + 1, f"+{_fmt_grow(delta)}", 10.5,
                    self._grow_color(delta), QFont.Medium, 0, 58, Qt.AlignRight,
                    num=True, height=20,
                )

            bar_x = PAD + 22
            bar_w = PANEL_W - 2 * PAD - 22 - 8
            bar_y = y + ROW_H - 4
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 16))
            p.drawRoundedRect(QRectF(bar_x, bar_y, bar_w, 2.5), 1.2, 1.2)
            ratio = _clamp(delta / peak if peak > 0 else 0.0, 0.0, 1.0)
            if ratio > 0.02:
                grad = QLinearGradient(bar_x, 0, bar_x + bar_w, 0)
                grad.setColorAt(0.0, MEM_C1)
                grad.setColorAt(1.0, MEM_C2)
                p.setBrush(grad)
                p.drawRoundedRect(QRectF(bar_x, bar_y, bar_w * ratio, 2.5), 1.2, 1.2)

    def _paint_foot(self, p: QPainter) -> None:
        y = self._h - FOOT_H
        if self._note:
            color = RED if getattr(self, "_note_bad", False) else TEAL
            self._txt(
                p, PAD, y, self._note, 9, color, QFont.Medium, 0.2, PANEL_W - 2 * PAD
            )
        else:
            ncpu = int((self.data or {}).get("ncpu") or 0)
            if self._view == "grow":
                hint = "30 秒采一次 · 条形按涨幅归一"
            else:
                hint = (f"整机 {ncpu} 核 · " if ncpu else "") + "条形按第一名归一 · 2 秒刷新"
            if self._view == "mem":
                # 内存页右边多了个小数字，不解释一句就没人知道它是什么
                hint += " · ↑ 为近半小时涨幅"
            self._txt(
                p, PAD, y, hint, 8.5, TEXT_DIM,
                QFont.Normal, 0.1, PANEL_W - 2 * PAD,
            )
