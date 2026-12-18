# -*- coding: utf-8 -*-
"""右下角的端口事件卡：开始工作 / 停止工作 / 外部连入。

它和 `toast.BoostToast`、`eyecare.RestReminder` 是同一族：深色玻璃卡、
直角阴影、从下往上滑入。差别在信息密度 —— 这张卡只讲一件事，
所以做得更矮（78px）、左边一个图标盘，一眼扫过去就知道是"好事还是坏事"：

    ↑ 绿   8080 开始工作      后端服务 · java · PID 17652
    ↓ 红   8080 停止工作      后端服务 · java · 连接已断开
    → 青   外部连接 · 48080    192.168.1.23 连进来了 · 后端服务

标题写"开始工作"而不是"已启动"，是因为它判定的根本不是进程起没起，
而是"这个端口上有第一笔连接进来"——进程可能几分钟前就起来了，一直在空转。
说"已启动"会和用户看到的实际情况对不上（而且和右键菜单"服务开始工作时提醒"是两种说法）。

多张同时来会往上叠（最多 3 张），最新的在最下面 —— 视线本来就落在右下角。
"""

from __future__ import annotations

import time

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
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

from eyecare import FONT_NUM, FONT_UI, TEXT_DIM, TEXT_HI, TEXT_MID, _rounded, ensure_fonts

CARD_W = 344          # 和加速提示、用眼提醒同宽：右边缘对齐才像一家人
CARD_H = 78
MARGIN = 24
GAP = 10
MAX_CARDS = 3

ACCENT = {
    "up": QColor("#34D399"),
    "down": QColor("#FB7185"),
    "ext": QColor("#5EEAD4"),
    # 每日待办：昨天没做完 = 琥珀（提醒但不刺眼）；到点事件 = 紫（和待办面板一致）；
    # 周五汇总 = 天蓝（和端口卡的青/绿分开，一眼知道是"周报"那件事）
    "todo_yesterday": QColor("#FBBF24"),
    "todo_event": QColor("#A78BFA"),
    "todo_weekly": QColor("#38BDF8"),
}


def _fmt_time(ts: float | None = None) -> str:
    return time.strftime("%H:%M", time.localtime(ts or time.time()))


class EventToast(QWidget):
    """一张事件卡。自己管动画、倒计时、悬停暂停。"""

    closed = Signal(object)     # 传出自己，让 stack 把它从列表里摘掉
    clicked = Signal(dict)

    def __init__(self, event: dict, on_click=None) -> None:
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
        self.setWindowTitle("端口提醒")
        # 不设尺寸的话 QWidget 默认 640x480 —— 卡只画在左上角 344x78，
        # 剩下 400x400 的透明区却照样吃鼠标事件，底下的桌面就点不动了
        self.setFixedSize(CARD_W, CARD_H)
        ensure_fonts()

        self.ev = event
        self.kind = event.get("kind", "up")
        self.accent = ACCENT.get(self.kind, ACCENT["up"])
        self._on_click = on_click

        # 待办三类卡信息少一个"消化的过程"，多留一点阅读时间
        self._total = (
            8.0 if self.kind in ("todo_yesterday", "todo_event", "todo_weekly")
            else (6.5 if self.kind != "ext" else 7.5)
        )
        self._left = self._total
        self._t = 0.0
        self._phase = "in"            # in / show / out
        self._hover = False
        self._hover_close = False
        self._y_now = 0.0
        self._y_to = 0.0
        self._last = 0.0
        self._close_rect = QRectF(CARD_W - 34, 8, 26, 24)

        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

    # ------------------------------------------------------------------ 控制

    def place(self, x: int, y: int, animate: bool = True) -> None:
        self._y_to = float(y)
        if not animate or not self.isVisible():
            self._y_now = float(y)
            self.move(x, int(y))
        else:
            self.setGeometry(x, int(self._y_now), CARD_W, CARD_H)

    def show_at(self, x: int, y: int) -> None:
        """第一次出现：从下方 26px 处淡入。"""
        self._y_to = float(y)
        self._y_now = float(y) + 26.0
        self.move(x, int(self._y_now))
        self.setWindowOpacity(0.0)
        self._phase = "in"
        self._t = 0.0
        self.show()
        self.raise_()
        self._last = time.perf_counter()
        self._timer.start()

    def dismiss(self) -> None:
        if self._phase != "out":
            self._phase = "out"

    def is_alive(self) -> bool:
        return self._phase != "out"

    # ------------------------------------------------------------------ 动画

    def _tick(self) -> None:
        now = time.perf_counter()
        dt = now - self._last if self._last else 0.04
        self._last = now
        dt = max(0.0, min(0.15, dt))

        # y 用指数逼近，位置变化（别的卡关掉、往上挪）也是滑过去而不是跳过去
        k = 1.0 - pow(2.718281828, -dt / 0.10)
        self._y_now += (self._y_to - self._y_now) * k

        if self._phase == "in":
            self._t = min(1.0, self._t + dt / 0.32)
            e = 1 - (1 - self._t) ** 4
            self.setWindowOpacity(e)
            if self._t >= 1.0:
                self._phase = "show"
        elif self._phase == "show":
            if not self._hover:
                self._left -= dt
                if self._left <= 0:
                    self._phase = "out"
                    self._t = 1.0
        elif self._phase == "out":
            self._t = max(0.0, self._t - dt / 0.24)
            self.setWindowOpacity(self._t)
            if self._t <= 0.0:
                self._timer.stop()
                self.hide()
                self.closed.emit(self)
                return

        self.move(self.x(), int(round(self._y_now)))
        self.update()

    # ------------------------------------------------------------------ 交互

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        hover_close = self._close_rect.contains(pos)
        if not self._hover or hover_close != self._hover_close:
            self._hover = True
            self._hover_close = hover_close
            self.setCursor(Qt.PointingHandCursor if hover_close else Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover:
            self._hover = False
            self._hover_close = False
            self.setCursor(Qt.ArrowCursor)
            self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        if self._close_rect.contains(event.position()):
            self.dismiss()
            return
        # 点卡片正文：事件卡带 on_click 的走自己的跳转（如打开待办面板并定位日期、
        # 打开端口面板）；没带的回退到 stack 的默认回调 —— 老端口卡行为不变。
        handler = self.ev.get("on_click") or self._on_click
        if handler is not None:
            try:
                handler()
            except Exception:
                pass
        self.dismiss()

    # ------------------------------------------------------------------ 绘制

    def _txt(
        self, p: QPainter, x: float, y: float, w: float, text: str, size: float,
        color: QColor, weight=QFont.Normal, align=Qt.AlignLeft, num: bool = False,
    ) -> None:
        f = QFont(FONT_NUM if num else FONT_UI)
        f.setPixelSize(max(8, int(round(size))))
        f.setWeight(weight)
        p.setFont(f)
        p.setPen(color)
        p.drawText(QRectF(x, y, w, size * 1.8), int(align) | int(Qt.AlignVCenter), text)

    def _elide(self, text: str, size: float, width: float) -> str:
        f = QFont(FONT_UI)
        f.setPixelSize(max(8, int(round(size))))
        return QFontMetrics(f).elidedText(text, Qt.ElideRight, int(width))

    def _glyph(self, p: QPainter, cx: float, cy: float, color: QColor) -> None:
        pen = QPen(color, 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        if self.kind == "up":
            p.drawLine(QPointF(cx, cy + 6.5), QPointF(cx, cy - 6.5))
            p.drawLine(QPointF(cx - 5.0, cy - 1.4), QPointF(cx, cy - 6.5))
            p.drawLine(QPointF(cx + 5.0, cy - 1.4), QPointF(cx, cy - 6.5))
        elif self.kind == "down":
            p.drawLine(QPointF(cx, cy - 6.5), QPointF(cx, cy + 6.5))
            p.drawLine(QPointF(cx - 5.0, cy + 1.4), QPointF(cx, cy + 6.5))
            p.drawLine(QPointF(cx + 5.0, cy + 1.4), QPointF(cx, cy + 6.5))
        elif self.kind == "todo_yesterday":
            # 待办方框 + 一个勾：昨天没做完，今天接着做
            p.drawRoundedRect(QRectF(cx - 5.4, cy - 5.4, 10.8, 10.8), 2.8, 2.8)
            chk = QPainterPath()
            chk.moveTo(cx - 2.8, cy + 0.2)
            chk.lineTo(cx - 0.8, cy + 2.3)
            chk.lineTo(cx + 3.1, cy - 2.4)
            p.drawPath(chk)
        elif self.kind == "todo_weekly":
            # 清单：左侧一个小勾 + 三条横线（周五汇总本周记录）
            chk = QPainterPath()
            chk.moveTo(cx - 5.6, cy - 3.7)
            chk.lineTo(cx - 4.1, cy - 2.2)
            chk.lineTo(cx - 1.5, cy - 5.2)
            p.drawPath(chk)
            p.drawLine(QPointF(cx + 0.8, cy - 3.7), QPointF(cx + 6.2, cy - 3.7))
            p.drawLine(QPointF(cx - 5.6, cy + 0.5), QPointF(cx + 6.2, cy + 0.5))
            p.drawLine(QPointF(cx - 5.6, cy + 4.5), QPointF(cx + 6.2, cy + 4.5))
        elif self.kind == "todo_event":
            # 小铃铛：一句提醒到点了
            bell = QPainterPath()
            bell.moveTo(cx - 4.8, cy + 2.7)
            bell.lineTo(cx - 3.6, cy + 0.9)
            bell.lineTo(cx - 3.6, cy - 1.7)
            bell.cubicTo(cx - 3.6, cy - 5.4, cx - 1.9, cy - 6.7, cx, cy - 6.7)
            bell.cubicTo(cx + 1.9, cy - 6.7, cx + 3.6, cy - 5.4, cx + 3.6, cy - 1.7)
            bell.lineTo(cx + 3.6, cy + 0.9)
            bell.lineTo(cx + 4.8, cy + 2.7)
            bell.closeSubpath()
            p.drawPath(bell)
            p.drawArc(QRectF(cx - 1.7, cy + 2.6, 3.4, 3.2), 180 * 16, 180 * 16)
        else:
            # 左边一个"本机"的括号，一支箭头从右边扎进去 = 别人的连接进来了
            p.drawLine(QPointF(cx - 5.6, cy - 6.2), QPointF(cx - 5.6, cy + 6.2))
            p.drawLine(QPointF(cx - 5.6, cy - 6.2), QPointF(cx - 2.6, cy - 6.2))
            p.drawLine(QPointF(cx - 5.6, cy + 6.2), QPointF(cx - 2.6, cy + 6.2))
            p.drawLine(QPointF(cx + 7.4, cy), QPointF(cx - 1.0, cy))
            p.drawLine(QPointF(cx + 2.6, cy - 4.4), QPointF(cx - 1.4, cy))
            p.drawLine(QPointF(cx + 2.6, cy + 4.4), QPointF(cx - 1.4, cy))

    def _title_sub(self) -> tuple[str, str]:
        if self.kind in ("todo_yesterday", "todo_event", "todo_weekly"):
            # 待办三类卡的文案由 monitor._check_todos 给全，这里不做二次拼装
            return (
                str(self.ev.get("title", "") or ""),
                str(self.ev.get("sub", "") or ""),
            )
        port = self.ev.get("port", 0)
        label = self.ev.get("label") or ""
        proc = self.ev.get("proc") or ""
        pid = int(self.ev.get("pid") or 0)
        if self.kind == "up":
            title = f"{port} 开始工作"
            bits = [b for b in (label, proc) if b]
            sub = " · ".join(bits) if bits else "开始有连接了"
            if pid:
                sub = f"{sub} · PID {pid}"
            return title, sub
        if self.kind == "down":
            title = f"{port} 停止工作"
            bits = [b for b in (label, proc) if b]
            return title, (" · ".join(bits) + " · 连接已断开") if bits else "连接已全部断开"
        ips = self.ev.get("ips") or []
        total = int(self.ev.get("total") or len(ips))
        title = f"外部连接 · {port}"
        head = ips[0] if ips else "外部设备"
        if total > 1:
            head = f"{head} 等 {total} 台"
        bits = [head]
        if label:
            bits.append(label)
        return title, " · ".join(bits)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        rect = QRectF(0, 0, CARD_W, CARD_H)
        a = self.accent

        # 影子：一层层往外画，越远越淡
        p.setPen(Qt.NoPen)
        for i in range(11, 0, -1):
            alpha = int(26 * (1 - i / 11) ** 1.7)
            if alpha <= 0:
                continue
            p.setBrush(QColor(0, 0, 0, alpha))
            p.drawPath(_rounded(rect.adjusted(-i, -i + 3, i, i + 3), 15 + i * 0.5))

        path = _rounded(rect, 15)
        p.setBrush(QColor(15, 19, 25))
        p.drawPath(path)
        p.save()
        p.setClipPath(path)
        bg = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        bg.setColorAt(0.0, QColor(26, 32, 41))
        bg.setColorAt(0.55, QColor(17, 22, 29))
        bg.setColorAt(1.0, QColor(13, 16, 22))
        p.fillRect(rect, bg)
        glow = QRadialGradient(QPointF(24, 16), 150)
        glow.setColorAt(0.0, QColor(a.red(), a.green(), a.blue(), 40))
        glow.setColorAt(1.0, QColor(a.red(), a.green(), a.blue(), 0))
        p.fillRect(rect, glow)
        p.restore()

        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(a.red(), a.green(), a.blue(), 96 if self._hover else 62), 1))
        p.drawPath(_rounded(rect.adjusted(0.5, 0.5, -0.5, -0.5), 15))
        # 顶部内侧一道极淡高光，让卡面像有一层玻璃，而不是一块纯色
        p.setPen(QPen(QColor(255, 255, 255, 10), 1))
        p.drawLine(QPointF(16, 1.2), QPointF(CARD_W - 16, 1.2))

        # 图标盘
        plate = QRectF(15, (CARD_H - 34) / 2, 34, 34)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(a.red(), a.green(), a.blue(), 26))
        p.drawPath(_rounded(plate, 11))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(a.red(), a.green(), a.blue(), 74), 1))
        p.drawPath(_rounded(plate.adjusted(0.5, 0.5, -0.5, -0.5), 11))
        self._glyph(p, plate.center().x(), plate.center().y(), a)

        # 文案
        title, sub = self._title_sub()
        tx = 61.0
        tw = CARD_W - tx - 56
        self._txt(p, tx, 17, tw, title, 12.2, TEXT_HI, QFont.DemiBold)
        self._txt(p, tx, 37, tw, self._elide(sub, 9.6, tw), 9.6, TEXT_MID)

        # 右上角：平时是时间，hover 时换成关闭
        fade_time = 0.0 if self._hover else 1.0
        fade_close = 1.0 - fade_time
        if fade_time > 0.01:
            c = QColor(TEXT_DIM)
            c.setAlpha(int(150 * fade_time))
            self._txt(p, CARD_W - 62, 15, 46, _fmt_time(self.ev.get("ts")), 8.6, c,
                      QFont.Normal, Qt.AlignRight, num=True)
        if fade_close > 0.01:
            x, y = CARD_W - 21, 20
            c = QColor(255, 255, 255, int((200 if self._hover_close else 150) * fade_close))
            p.setPen(QPen(c, 1.3, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(QPointF(x - 3.2, y - 3.2), QPointF(x + 3.2, y + 3.2))
            p.drawLine(QPointF(x + 3.2, y - 3.2), QPointF(x - 3.2, y + 3.2))

        # 底部倒计时：一条会自己缩短的细线，比环形更省地方
        rx = 16.0
        rw = CARD_W - 32
        ry = CARD_H - 10
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 14))
        p.drawPath(_rounded(QRectF(rx, ry, rw, 1.8), 0.9))
        ratio = max(0.0, min(1.0, self._left / max(self._total, 1e-6)))
        if ratio > 0.002:
            p.setBrush(QColor(a.red(), a.green(), a.blue(), 104))
            p.drawPath(_rounded(QRectF(rx, ry, rw * ratio, 1.8), 0.9))
        p.end()


class EventToastStack(QObject):
    """把事件卡摞在右下角：最新的贴底，旧的往上让。"""

    def __init__(self, on_click=None, avoid=None) -> None:
        super().__init__()
        self._cards: list[EventToast] = []
        self._on_click = on_click
        self._avoid = avoid

    def push(self, event: dict) -> None:
        card = EventToast(event, self._on_click)
        card.closed.connect(self._on_closed)
        self._cards.insert(0, card)        # 0 = 最下面（最新）
        while len(self._cards) > MAX_CARDS:
            self._cards[-1].dismiss()      # 最老的那张先走
        self._layout(animate_new=True)

    def _on_closed(self, card) -> None:
        if card in self._cards:
            self._cards.remove(card)
        self._layout()

    def _layout(self, animate_new: bool = False) -> None:
        scr = QGuiApplication.primaryScreen().availableGeometry()
        x = scr.right() - CARD_W - MARGIN
        base = scr.bottom() - CARD_H - MARGIN
        if self._avoid is not None:
            try:
                base -= int(self._avoid())
            except Exception:
                pass
        for i, card in enumerate(self._cards):
            y = base - i * (CARD_H + GAP)
            if not card.isVisible():
                card.show_at(x, y)
            else:
                card.place(x, y, animate=not (animate_new and i == 0))
