"""右下角悬浮通知（加速完成等主动提示）。

视觉语言刻意和 `eyecare.RestReminder`（用眼提醒）保持一致：深色圆角卡、
左侧环形倒计时、右上角关闭、从右下角滑入再滑出。差别在于它只是"通知"：
鼠标移上去会暂停倒计时，点一下整卡即关，不需要用户做选择。
"""

from __future__ import annotations

import time

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

from eyecare import (
    FONT_NUM,
    FONT_UI,
    TEXT_HI,
    TEXT_MID,
    _rounded,
    clamp,
    ensure_fonts,
)

TOAST_W = 344
TOAST_H = 104
TOAST_MARGIN = 24


def human_amount(n: float) -> str:
    """字节数转成人话：< 1GB 用 MB，>= 1GB 用 GB。"""
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.0f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{int(n)} B"


class BoostToast(QWidget):
    """加速结果提示卡。内容由 popup() 传入，显示若干秒后自动淡出。"""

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
        self.setWindowTitle("加速提示")
        ensure_fonts()

        self._title = "智能加速完成"
        self._sub = ""
        self._note = ""
        self._accent = QColor("#34D399")
        self._total = 6.0
        self._left = 6.0
        self._t = 0.0
        self._phase = "idle"        # idle / in / show / out
        self._hover = False
        self._hover_close = False
        self._base = QPoint(0, 0)
        self._close_rect = QRectF(TOAST_W - 30, 2, 28, 26)
        self._last_tick = 0.0

        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

    # -------- 控制

    def popup(
        self,
        title: str,
        sub: str,
        note: str = "",
        accent: QColor | str = "#34D399",
        seconds: float = 6.0,
        lift: int = 0,
    ) -> None:
        """显示提示。lift 用于避让已经在右下角的其它浮层（比如用眼提醒）。"""
        self._title = title
        self._sub = sub
        self._note = note
        self._accent = QColor(accent)
        self._total = max(2.5, float(seconds))
        self._left = self._total
        self._t = 0.0
        self._phase = "in"
        self._hover = False
        self._hover_close = False

        scr = QGuiApplication.primaryScreen().availableGeometry()
        self._base = QPoint(
            scr.right() - TOAST_W - TOAST_MARGIN,
            scr.bottom() - TOAST_H - TOAST_MARGIN - int(lift),
        )
        self.setGeometry(self._base.x(), self._base.y() + 40, TOAST_W, TOAST_H)
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._last_tick = time.perf_counter()
        self._timer.start()
        self.setCursor(Qt.ArrowCursor)

    def dismiss(self) -> None:
        if self._phase in ("in", "show"):
            self._phase = "out"

    # -------- 动画与倒计时

    def _tick(self) -> None:
        # 用真实流逝时间，别用定时器的名义间隔：40ms 的 QTimer 在 Windows 上
        # 常常 45~60ms 才回调一次，按名义值累加会让"6 秒"变成 8 秒。
        now = time.perf_counter()
        dt = now - self._last_tick if self._last_tick else 0.04
        self._last_tick = now
        dt = max(0.0, min(0.15, dt))

        if self._phase == "in":
            self._t = min(1.0, self._t + dt / 0.34)
            e = 1 - (1 - self._t) ** 4
            self.move(self._base.x(), self._base.y() + int((1 - e) * 40))
            self.setWindowOpacity(e)
            if self._t >= 1.0:
                self._phase = "show"
        elif self._phase == "show":
            if not self._hover:          # 来了就看，别在人家读到一半时消失
                self._left -= dt
                if self._left <= 0:
                    self._phase = "out"
        elif self._phase == "out":
            self._t = max(0.0, self._t - dt / 0.26)
            e = 1 - (1 - self._t) ** 3
            self.move(self._base.x(), self._base.y() + int((1 - e) * 34))
            self.setWindowOpacity(e)
            if self._t <= 0.0:
                self._timer.stop()
                self.hide()
                self.closed.emit()
                return
        self.update()

    # -------- 交互

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        hover = self.rect().contains(event.position().toPoint())
        hover_close = self._close_rect.contains(event.position())
        if hover != self._hover or hover_close != self._hover_close:
            self._hover = hover
            self._hover_close = hover_close
            self.setCursor(Qt.PointingHandCursor if hover_close else Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover or self._hover_close:
            self._hover = False
            self._hover_close = False
            self.setCursor(Qt.ArrowCursor)
            self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.dismiss()

    # -------- 绘制

    def _text(
        self, p: QPainter, x: float, y: float, text: str, size: float, color: QColor,
        weight=QFont.Normal, width: float = 0.0, align=Qt.AlignLeft, num: bool = False,
    ) -> None:
        f = QFont(FONT_NUM if num else FONT_UI)
        f.setPixelSize(int(round(size)))
        f.setWeight(weight)
        p.setFont(f)
        p.setPen(color)
        if width:
            p.drawText(QRectF(x, y, width, size * 1.7), int(align) | int(Qt.AlignVCenter), text)
        else:
            p.drawText(QPointF(x, y), text)

    def _paint_bolt(self, p: QPainter, cx: float, cy: float, color: QColor) -> None:
        bolt = QPolygonF([
            QPointF(cx + 2.4, cy - 11.0),
            QPointF(cx - 6.4, cy + 1.6),
            QPointF(cx - 1.2, cy + 1.6),
            QPointF(cx - 2.6, cy + 11.0),
            QPointF(cx + 6.4, cy - 1.4),
            QPointF(cx + 1.2, cy - 1.4),
        ])
        path = QPainterPath()
        path.addPolygon(bolt)
        path.closeSubpath()
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPath(path)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        rect = QRectF(0, 0, TOAST_W, TOAST_H)
        accent = self._accent

        # 阴影
        p.setPen(Qt.NoPen)
        for i in range(12, 0, -1):
            a = int(30 * (1 - i / 12) ** 1.8)
            if a <= 0:
                continue
            p.setBrush(QColor(0, 0, 0, a))
            p.drawPath(_rounded(rect.adjusted(-i, -i + 3, i, i + 3), 17 + i * 0.5))

        # 卡面
        path = _rounded(rect, 17)
        p.setBrush(QColor(16, 20, 20))
        p.drawPath(path)
        p.save()
        p.setClipPath(path)
        bg = QLinearGradient(rect.topLeft(), rect.bottomRight())
        bg.setColorAt(0.0, QColor(24, 40, 34))
        bg.setColorAt(0.55, QColor(20, 25, 26))
        bg.setColorAt(1.0, QColor(14, 17, 20))
        p.fillRect(rect, bg)
        glow = QRadialGradient(QPointF(30, 22), 200)
        glow.setColorAt(0.0, QColor(accent.red(), accent.green(), accent.blue(), 54))
        glow.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
        p.fillRect(rect, glow)
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), 68), 1))
        p.drawPath(_rounded(rect.adjusted(0.5, 0.5, -0.5, -0.5), 17))

        # 左侧环形倒计时 + 闪电
        cx, cy, r = 44, TOAST_H / 2, 21
        p.setPen(QPen(QColor(255, 255, 255, 26), 3.6, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(QRectF(cx - r, cy - r, 2 * r, 2 * r), 90 * 16, -360 * 16)
        ratio = clamp(self._left / max(self._total, 1e-6), 0.0, 1.0)
        if ratio > 0.001:
            grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
            grad.setColorAt(0.0, accent.lighter(118))
            grad.setColorAt(1.0, accent)
            p.setPen(QPen(grad, 3.6, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(QRectF(cx - r, cy - r, 2 * r, 2 * r), 90 * 16, -int(ratio * 360 * 16))
        self._paint_bolt(p, cx, cy, QColor(accent.red(), accent.green(), accent.blue(), 240))

        # 文案
        self._text(p, 78, 33, self._title, 12.5, TEXT_HI, QFont.DemiBold, width=232)
        if self._sub:
            self._text(p, 78, 55, self._sub, 10, TEXT_MID, width=232)
        if self._note:
            c = QColor(accent.red(), accent.green(), accent.blue(), 220)
            self._text(p, 78, 77, self._note, 9, c, QFont.Medium, width=232, num=True)

        # 关闭
        x = TOAST_W - 17
        y = 15
        a = 150 if self._hover_close else 90
        p.setPen(QPen(QColor(255, 255, 255, a), 1.3, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(x - 3.2, y - 3.2), QPointF(x + 3.2, y + 3.2))
        p.drawLine(QPointF(x + 3.2, y - 3.2), QPointF(x - 3.2, y + 3.2))
        p.end()
