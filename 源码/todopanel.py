# -*- coding: utf-8 -*-
"""每日待办面板。

一块从主面板侧面弹出的深色玻璃卡，回答三件事：
  · 今天要做什么（待办 / 到点提醒），做完打勾
  · 前几天记了什么（周历条点哪天看哪天）
  · 昨天没做完的，今天顺手顺延过来

设计约束：
  · 数据全走 `todo.py` 的模块级缓存，paintEvent 里不碰文件系统；
  · 输入框用 QLineEdit（中文 IME 必须靠它），不像端口看板那样
    WindowDoesNotAcceptFocus —— 点了输入框窗口会激活；
  · 面板弹出时不抢焦点（WA_ShowWithoutActivating），鼠标离开 3 秒多自动收，
    但输入框有焦点 / 有字 / 右键菜单开着时绝不收；
  · 暖色身份：日期与"今天"用琥珀 #FBBF24，待办主色紫 #A78BFA→粉 #F472B6，
    完成态用青 #5EEAD4→天蓝 #38BDF8（和主面板的环呼应）。
"""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QLineEdit, QMenu, QWidget

import todo
from eyecare import (
    FONT_NUM,
    FONT_UI,
    TEXT_DIM,
    TEXT_HI,
    TEXT_MID,
    _rounded,
    ensure_fonts,
)

# ---------------------------------------------------------------- 版式

PANEL_W = 344
PAD = 16

HEADER_TOP = 16
CLOSE_CY = 25

WEEK_NAV_TOP = 68          # 左右箭头 24x24 热区
WEEK_NAV_CY = 80
WEEK_LABEL_TOP = 90        # 星期字（一 二 三 ...）
WEEK_CELL_TOP = 102        # 日期格（药丸 32x36）
WEEK_CELL_H = 36
WEEK_BOTTOM = 142          # 周历下方分隔线

BANNER_TOP = 150
BANNER_H = 30
BANNER_GAP = 6             # 横幅底 → 列表视口顶
ROW_H = 36                 # 一行条目（每天 5 条左右要能一屏放下，见 PANEL_H 注释）
SEC_H = 20                 # 「已完成 · N」分区标题
EMPTY_H = 148
COMPOSER_H = 94            # 底部输入区总高（含顶部 hairline）：输入框 36 + 模式行 + 提示行 + 呼吸
# 面板固定高度：496 = 头部 + 周历 + 5 条（含 1 条已完成分区）+ 底部输入区。
# 目标：默认「今天 5 条 + 昨天横幅」一屏完整显示不滚动，6 条刚好放下、7 条起才出滚动条；
# 条目再多卡片也不长高，只在列表区内滚动。
PANEL_H = 496
INPUT_H = 36
SCROLL_STEP = 48.0

# 行尾 hover 按钮：铅笔（编辑）+ ×（删除），各 26px 热区，靠右对齐
ROW_BTN_W = 26
ROW_BTN_RESERVE = 2 * ROW_BTN_W          # 文本/事件药丸要给它俩让出的宽度

# 行首状态徽章（圆形，直径 20）：未完成=紫环 / 已完成=青实心+白勾 / 顺延=琥珀小胶囊
BADGE_R = 10.0
# 顺延徽章：「↷ 顺延」小胶囊（高 17，和时间药丸同一行、同一高度）
CARRIED_PILL_H = 17
CARRIED_PAD = 7.0          # 左右内边距
CARRIED_ICON_W = 10.0      # 弧形箭头图标宽
CARRIED_GAP = 3.0          # 图标 → 文字
PILL_GAP = 6.0             # 顺延胶囊 ↔ 时间药丸

# 环：和主面板的完成环同一种语言，只是小一号
RING_CX = PANEL_W - PAD - 20
RING_CY = 50.0
RING_R = 17.5
RING_THICK = 3.6

COL_W = (PANEL_W - 2 * PAD) / 7.0

AMBER = QColor("#FBBF24")
AMBER_LIGHT = QColor("#FCD34D")
PURPLE = QColor("#A78BFA")
PINK = QColor("#F472B6")
MINT = QColor("#5EEAD4")
SKY = QColor("#38BDF8")
ROSE = QColor("#FB7185")

# 小字对比度：承载信息的小号字至少给到白 a138~150，a92 在真机深色壁纸上基本看不清
SMALL = QColor(255, 255, 255, 150)
WEEKDAY = QColor(255, 255, 255, 138)
HINT = QColor(255, 255, 255, 128)
DONE_INK = QColor(255, 255, 255, 138)

WEEK_CHARS = ("一", "二", "三", "四", "五", "六", "日")

_MENU_ICONS: dict[str, QIcon] = {}      # 右键菜单图标缓存（画一次就够了）

MENU_QSS = """
QMenu {
    background-color: #1b1f27;
    color: #e7edf6;
    border: 1px solid rgba(255,255,255,0.10);
    border-radius: 10px;
    padding: 6px;
    font-size: 12px;
}
QMenu::item { padding: 6px 26px 6px 10px; border-radius: 6px; }
QMenu::item:selected { background: rgba(167,139,250,0.26); }
QMenu::item:disabled { color: rgba(255,255,255,0.35); }
QMenu::separator { height: 1px; background: rgba(255,255,255,0.08); margin: 5px 8px; }
"""

EDIT_QSS = """
QLineEdit {
    background: transparent;
    border: none;
    color: #EDF2FA;
    font-size: 12px;
    selection-background-color: rgba(167,139,250,0.45);
}
"""

TIME_QSS = """
QLineEdit {
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.16);
    border-radius: 6px;
    padding: 0px 6px;
    color: #FDE68A;
    font-size: 11px;
    selection-background-color: rgba(251,191,36,0.40);
}
QLineEdit:focus {
    border: 1px solid rgba(251,191,36,0.60);
    background: rgba(251,191,36,0.08);
}
"""


class TodoPanel(QWidget):
    closed = Signal()

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setWindowTitle("每日待办")
        ensure_fonts()

        # ---- 状态 ----------------------------------------------------
        self._day: str = todo.today_str()
        self._mode: str = "todo"          # todo / event
        self._h: int = PANEL_H
        self._side = "left"
        self._anchor = QRectF(0, 0, 0, 0)
        self._appear = 0.0
        self._closing = False
        self._keep_alive = None
        self._changed = None
        # 编辑态："" = 正在新增；否则是被编辑条目的 id（按 id 跟踪，重排后不会错位）
        self._edit_id: str = ""

        # 悬停 / 命中
        self._hit_kind = ""
        self._hit_data = ""
        self._hover_id = ""
        self._hover_part = ""
        self._last_hover = time.monotonic()
        self._menu_open = False

        # 列表 / 滚动 / 横幅
        self._rows: list[dict] = []
        self._list_top: float = WEEK_BOTTOM + 8
        self._list_nat: float = EMPTY_H
        self._view_h: float = 300.0
        self._scroll: float = 0.0
        self._scroll_max: float = 0.0
        self._scroll_drag: bool = False     # 正在拖滚动条滑块
        self._scroll_grab: float = 0.0      # 抓点相对滑块顶端的偏移
        self._banner_count: int = 0
        self._yday: str = todo.shift_day(todo.today_str(), -1)

        # 勾选小动画：id -> 当前进度 0..1（0 = 未完成样式，1 = 完成样式）
        self._check_anim: dict[str, float] = {}
        self._check_target: dict[str, bool] = {}
        # 勾线播完（170ms）才重排沉入已完成区；期间切日/重开/关闭都会让 token 失效
        self._rebuild_token: int = 0

        # 提示（时间和输入框共用淡出计时）
        self._err_text = ""
        self._err_until = 0.0
        self._flash_until = 0.0
        # 「复制本周 / 复制该周」的短暂反馈（优先级：错误提示 > 复制反馈 > 默认提示）
        self._note_text = ""
        self._note_color = QColor("#7DD3FC")
        self._note_until = 0.0

        # ---- 输入控件 ------------------------------------------------
        self._edit = QLineEdit(self)
        self._edit.setStyleSheet(EDIT_QSS)
        self._edit.setMaxLength(todo.TEXT_MAX)
        f = QFont(FONT_UI)
        f.setPixelSize(12)
        self._edit.setFont(f)
        pal = self._edit.palette()
        pal.setColor(QPalette.PlaceholderText, QColor(255, 255, 255, 110))
        self._edit.setPalette(pal)
        self._edit.returnPressed.connect(self._submit)
        self._edit.installEventFilter(self)

        self._time_edit = QLineEdit(self)
        self._time_edit.setStyleSheet(TIME_QSS)
        self._time_edit.setMaxLength(5)
        self._time_edit.setPlaceholderText("09:00")
        f2 = QFont(FONT_NUM)
        f2.setPixelSize(11)
        self._time_edit.setFont(f2)
        pal2 = self._time_edit.palette()
        pal2.setColor(QPalette.PlaceholderText, QColor(255, 255, 255, 92))
        self._time_edit.setPalette(pal2)
        self._time_edit.returnPressed.connect(self._submit)
        self._time_edit.installEventFilter(self)
        self._time_edit.hide()

        # ---- 定时器 --------------------------------------------------
        self._anim = QTimer(self)
        self._anim.setInterval(16)
        self._anim.timeout.connect(self._tick_anim)

        self._logic = QTimer(self)
        self._logic.setInterval(200)
        self._logic.timeout.connect(self._tick_logic)

        self.resize(PANEL_W, self._h)
        self._sync_mode_widgets()
        self._rebuild()

    # ================================================================ 生命周期

    def open_at(self, anchor, side: str = "left", day: str | None = None) -> None:
        """从主面板旁边弹出来。`day` 可指定打开时选中的日期（提醒卡点进来用）。"""
        try:
            self._anchor = QRectF(
                float(anchor.x()), float(anchor.y()),
                float(anchor.width()), float(anchor.height()),
            )
        except (AttributeError, TypeError):
            self._anchor = QRectF(0, 0, 0, 0)
        self._side = side
        self._day = day if day else todo.today_str()
        self._mode = "todo"
        self._scroll = 0.0
        self._err_text = ""
        self._flash_until = 0.0
        self._note_text = ""
        self._note_until = 0.0
        self._check_anim.clear()
        self._check_target.clear()
        self._rebuild_token += 1
        self._exit_edit()
        self._edit.clear()
        self._time_edit.clear()
        self._hit_kind = ""
        self._hit_data = ""
        self._hover_id = ""
        self._hover_part = ""
        self._last_hover = time.monotonic()
        self._closing = False
        self._appear = 0.0
        self._sync_mode_widgets()
        self._rebuild()
        self._place()
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._anim.start()
        self._logic.start()

    def dismiss(self) -> None:
        if not self.isVisible() or self._closing:
            return
        self._closing = True
        self._note_text = ""            # 关面板不留旧反馈，下次打开从默认提示开始
        self._note_until = 0.0
        self._exit_edit()               # 关面板不留半截编辑态
        self._rebuild_token += 1        # 关面板：待触发的勾选后重排作废
        self._anim.start()

    def shutdown(self) -> None:
        """退出程序时调用：停掉定时器并关窗（隐藏状态下 QLineEdit 不会抢焦点）。"""
        self._rebuild_token += 1
        self._exit_edit()
        self._anim.stop()
        self._logic.stop()
        try:
            self._edit.clearFocus()
            self._time_edit.clearFocus()
        except Exception:
            pass
        self.close()

    def hovered(self) -> bool:
        return self._under_cursor()

    def set_keep_alive(self, fn) -> None:
        """宿主注入：光标还在主卡片上也算"还在看"（和 PortPanel 同款约定）。"""
        self._keep_alive = fn

    def set_changed(self, fn) -> None:
        """数据被改后回调宿主，好让主面板那行状态立刻刷新。"""
        self._changed = fn

    def selected_day(self) -> str:
        return self._day

    def set_day(self, day: str) -> None:
        if not day or day == self._day:
            return
        self._day = day
        self._scroll = 0.0
        self._note_text = ""
        self._note_until = 0.0
        self._exit_edit()              # 切日期：正在编辑的那条不在当前日期了
        self._rebuild_token += 1
        self._check_anim.clear()
        self._check_target.clear()
        self._sync_mode_widgets()
        self._rebuild()
        self.update()

    def set_mode(self, mode: str) -> None:
        if mode not in ("todo", "event") or mode == self._mode:
            return
        self._mode = mode
        self._err_text = ""
        self._sync_mode_widgets()
        self.update()

    def set_data(
        self,
        days: dict,
        meta: dict | None = None,
        day: str | None = None,
        mode: str = "todo",
    ) -> None:
        """离屏截图 / 测试入口：灌 mock 数据（内存态，不写盘）。"""
        todo.set_data(days, meta or {})
        self._day = day or todo.today_str()
        self._mode = mode
        self._scroll = 0.0
        self._note_text = ""
        self._note_until = 0.0
        self._exit_edit()
        self._rebuild_token += 1
        self._check_anim.clear()
        self._check_target.clear()
        self._appear = 1.0
        self._closing = False
        self.setWindowOpacity(1.0)
        self._sync_mode_widgets()
        self._rebuild()

    def _sync_mode_widgets(self) -> None:
        """按模式 / 选中日期 / 是否在编辑切 placeholder。

        看历史日期时写的是"补记"：不说明的话用户会以为写进了今天。
        编辑态换一套占位：空输入框不能和"新增"混淆。
        """
        if self._edit_id:
            if self._mode == "event":
                self._edit.setPlaceholderText("编辑提醒内容，回车保存…")
                self._time_edit.show()
                return
            self._time_edit.hide()
            self._edit.setPlaceholderText("编辑待办内容，回车保存…")
            return
        if self._mode == "event":
            self._edit.setPlaceholderText("事件提醒内容，如：交房租…")
            self._time_edit.show()
            return
        self._time_edit.hide()
        if self._day == todo.today_str():
            self._edit.setPlaceholderText("写下今天的待办，回车添加…")
            return
        try:
            _, m, d = self._day.split("-")
            self._edit.setPlaceholderText(f"补记 {int(m)}月{int(d)}日 的待办，回车添加…")
        except (ValueError, AttributeError):
            self._edit.setPlaceholderText("补记这天的待办，回车添加…")

    # ================================================================ 定时器

    def _tick_anim(self) -> None:
        active = False
        if self._closing:
            self._appear = max(0.0, self._appear - 0.16)
            if self._appear <= 0.001:
                self._appear = 0.0
                self._anim.stop()
                self._logic.stop()
                try:
                    self._edit.clearFocus()
                    self._time_edit.clearFocus()
                except Exception:
                    pass
                self.setWindowOpacity(1.0)
                self.hide()
                self._closing = False
                self.closed.emit()
                return
            active = True
        elif self._appear < 1.0:
            self._appear = min(1.0, self._appear + 0.16)
            active = True

        if self._check_anim:
            step = 16.0 / 170.0
            for key in list(self._check_anim.keys()):
                target = 1.0 if self._check_target.get(key, False) else 0.0
                cur = self._check_anim[key]
                if cur < target:
                    cur = min(target, cur + step)
                elif cur > target:
                    cur = max(target, cur - step)
                if abs(cur - target) < 1e-4:
                    # 到位了就撤掉动画条目，之后按 item 的静态状态画
                    self._check_anim.pop(key, None)
                    self._check_target.pop(key, None)
                else:
                    self._check_anim[key] = cur
                    active = True

        self.setWindowOpacity(self._appear)
        self.update()
        if not active and not self._closing and self._appear >= 1.0:
            self._anim.stop()

    def _tick_logic(self) -> None:
        now = time.monotonic()
        changed = False
        if self._err_text and now > self._err_until:
            self._err_text = ""
            changed = True
        if self._flash_until and now > self._flash_until:
            self._flash_until = 0.0
            changed = True
        if self._note_text and now > self._note_until:
            self._note_text = ""
            changed = True

        if (
            self._input_busy()
            or self._under_cursor()
            or self._keep_alive_hit()
            or self._menu_open
            or self._scroll_drag
        ):
            self._last_hover = now
        elif now - self._last_hover > 3.2 and not self._closing:
            # 光标离开 3.2 秒就收 —— 够看完一屏，但又不会一直杵在桌面上
            self.dismiss()
            return
        if changed:
            self.update()

    # ================================================================ 命中工具

    def _input_busy(self) -> bool:
        """输入框有焦点 / 有字时绝不能自动收起，否则用户打字打到一半面板没了。"""
        try:
            if self._edit_id:
                # 编辑态：正在改一条已有的，面板必须一直在
                return True
            if self._edit.hasFocus() or self._time_edit.hasFocus():
                return True
            if self._edit.text().strip():
                return True
            if self._mode == "event" and self._time_edit.text().strip():
                return True
        except Exception:
            pass
        return False

    def _keep_alive_hit(self) -> bool:
        if self._keep_alive is None:
            return False
        try:
            return bool(self._keep_alive())
        except Exception:
            return False

    def _under_cursor(self) -> bool:
        try:
            if not self.isVisible():
                return False
            return self.rect().contains(self.mapFromGlobal(QCursor.pos()))
        except Exception:
            return False

    # ---- 几何（paint 与命中共用同一套坐标） --------------------------

    def _rect_close(self) -> QRectF:
        return QRectF(PANEL_W - PAD - 23, 10, 26, 24)

    def _rect_today(self) -> QRectF:
        w = self._text_w("回到今天", 9.5, QFont.Medium) + 18
        ring_left = RING_CX - RING_R - 2.0
        return QRectF(ring_left - 10 - w, 40, w, 18)

    def _rect_prev(self) -> QRectF:
        return QRectF(PAD, WEEK_NAV_TOP, 24, 24)

    def _rect_next(self) -> QRectF:
        return QRectF(PANEL_W - PAD - 24, WEEK_NAV_TOP, 24, 24)

    def _week_days(self) -> list[str]:
        start = todo.shift_day(self._day, -todo.weekday(self._day))
        return [todo.shift_day(start, i) for i in range(7)]

    def _rect_cell(self, i: int) -> QRectF:
        x = PAD + i * COL_W
        return QRectF(x + (COL_W - 32) / 2, WEEK_CELL_TOP, 32, WEEK_CELL_H)

    def _rect_carry(self) -> QRectF:
        # 22 高的药丸在 30 高的横幅里上下各留 4：跟着 BANNER_H 走，不写死偏移
        off = (BANNER_H - 22) / 2.0
        return QRectF(PANEL_W - PAD - 30 - 72, BANNER_TOP + off, 72, 22)

    def _rect_carry_x(self) -> QRectF:
        off = (BANNER_H - 22) / 2.0
        return QRectF(PANEL_W - PAD - 26, BANNER_TOP + off, 22, 22)

    def _composer_top(self) -> float:
        return float(self._h - COMPOSER_H)

    def _input_top(self) -> float:
        """自绘输入框外框的顶边（外框高 INPUT_H 不变）。"""
        return self._composer_top() + 8

    def _mode_top(self) -> float:
        """模式行（待办 / 提醒 药丸 + 时间框）的顶边。"""
        return self._composer_top() + 48

    def _hint_top(self) -> float:
        """最底一行提示文字与「复制本周」药丸所在行的顶边。"""
        return self._composer_top() + 73

    def _rect_mode(self, i: int) -> QRectF:
        return QRectF(PAD + i * 52, self._mode_top(), 48, 20)

    def _rect_add(self) -> QRectF:
        # 圆心对齐输入框中线：input_top(8) + INPUT_H/2(18) - 16 = 10
        return QRectF(PANEL_W - PAD - 32, self._composer_top() + 10, 32, 32)

    def _rect_copy_week(self) -> QRectF:
        """底行右侧「复制本周 / 复制该周」小玻璃药丸（18 高，和提示文字同一条中线）。"""
        return QRectF(PANEL_W - PAD - 66, self._hint_top() - 3, 66, 18)

    def _rect_row_edit(self, ry: float) -> QRectF:
        """行尾铅笔（编辑）热区：紧挨在删除 × 左边。"""
        return QRectF(PANEL_W - PAD - ROW_BTN_RESERVE, ry, ROW_BTN_W, ROW_H)

    def _rect_row_del(self, ry: float) -> QRectF:
        """行尾删除 × 热区：最右一个 26px。"""
        return QRectF(PANEL_W - PAD - ROW_BTN_W, ry, ROW_BTN_W, ROW_H)

    def _hit(self, pos: QPointF) -> tuple[str, str]:
        """返回 (命中类型, 附加数据)。"" 表示空白区。"""
        if self._rect_close().contains(pos):
            return ("close", "")
        if self._day != todo.today_str() and self._rect_today().contains(pos):
            return ("today", "")
        if self._rect_prev().contains(pos):
            return ("prev", "")
        if self._rect_next().contains(pos):
            return ("next", "")
        week = self._week_days()
        for i in range(7):
            # 列宽不相交，格子热区放宽到整列更"好点"
            col = QRectF(PAD + i * COL_W, WEEK_CELL_TOP - 10, COL_W, WEEK_CELL_H + 14)
            if col.contains(pos):
                return ("cell", week[i])
        if self._banner_count > 0:
            if self._rect_carry().contains(pos):
                return ("carry", "")
            if self._rect_carry_x().contains(pos):
                return ("carry_x", "")
        # 滚动条优先于列表行：它压在列表视口右缘，不能被当成行/删除热区
        geo = self._scrollbar_geom()
        if geo is not None:
            track, _thumb = geo
            if track.adjusted(-3, 0, 3, 0).contains(pos):
                return ("scrollbar", "")
        # 待办列表（裁剪在视口里，命中也要按视口来）
        vr = QRectF(0, self._list_top, PANEL_W, self._view_h)
        if vr.contains(pos):
            ly = pos.y() - self._list_top + self._scroll
            for row in self._rows:
                if row["kind"] != "row":
                    continue
                ry = row["y"]
                if not (ry <= ly < ry + ROW_H):
                    continue
                iid = row["item"]["id"]
                at = QPointF(pos.x(), ly)
                if QRectF(PAD + 2, ry, 30, ROW_H).contains(at):
                    return ("check", iid)
                # 正在编辑的那一行右侧显示「编辑中」胶囊，两个按钮让位给它
                if iid != self._edit_id:
                    if self._rect_row_edit(ry).contains(at):
                        return ("edit", iid)
                    if self._rect_row_del(ry).contains(at):
                        return ("del", iid)
                return ("row", iid)
        if self._rect_add().contains(pos):
            return ("add", "")
        if self._rect_copy_week().contains(pos):
            return ("copy_week", "")
        for i, key in enumerate(("todo", "event")):
            if self._rect_mode(i).contains(pos):
                return ("mode", key)
        return ("", "")

    # ================================================================ 鼠标 / 键盘

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._scroll_drag:
            if event.buttons() & Qt.LeftButton:
                self._drag_scroll_to(event.position().y())
                return
            self._scroll_drag = False
        pos = event.position()
        kind, data = self._hit(pos)
        if kind in ("row", "check", "del", "edit"):
            self._hover_id = data
            self._hover_part = kind
        else:
            self._hover_id = ""
            self._hover_part = ""
        if kind != self._hit_kind or data != self._hit_data:
            self._hit_kind = kind
            self._hit_data = data
            pointing = kind in ("close", "today", "prev", "next", "cell", "carry",
                                "carry_x", "check", "del", "edit", "add", "mode",
                                "copy_week", "scrollbar")
            # 行本身现在也是"可点"的（点文字打勾），所以给手型；正在编辑的那行除外
            if kind == "row" and data != self._edit_id:
                pointing = True
            self.setCursor(Qt.PointingHandCursor if pointing else Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._scroll_drag:
            return
        if self._hit_kind or self._hit_data or self._hover_id:
            self._hit_kind = ""
            self._hit_data = ""
            self._hover_id = ""
            self._hover_part = ""
            self.setCursor(Qt.ArrowCursor)
            self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        if self._scroll_max <= 0:
            return
        dy = event.angleDelta().y()
        if not dy:
            dy = event.pixelDelta().y() * 8
        if not dy:
            return
        self._scroll = max(
            0.0, min(self._scroll - dy / 120.0 * SCROLL_STEP, self._scroll_max)
        )
        self.update()
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self._last_hover = time.monotonic()
        pos = event.position()
        kind, data = self._hit(pos)
        if event.button() == Qt.RightButton:
            if kind in ("row", "check", "del", "edit"):
                self._open_menu(data, event.globalPosition().toPoint())
            return
        if event.button() != Qt.LeftButton:
            return
        if kind == "close":
            self.dismiss()
        elif kind == "today":
            self._select_day(todo.today_str())
        elif kind == "prev":
            self._select_day(todo.shift_day(self._day, -7))
        elif kind == "next":
            self._select_day(todo.shift_day(self._day, 7))
        elif kind == "cell":
            self._select_day(data)
        elif kind == "carry":
            self._do_carry()
        elif kind == "carry_x":
            todo.set_carry_dismissed()
            self._rebuild()
            self._notify_changed()
        elif kind == "check":
            self._toggle_item(data)
        elif kind == "row":
            # 点行内任何地方（文字 / 事件时间药丸 / 顺延徽章 / 空白）都能打勾 ——
            # 用户："完成的时候不要只点前边的框才可以，点那个文字也行"。
            # 正在编辑的那一行例外：那儿正在改字，点一下不该把它勾掉。
            if data != self._edit_id:
                self._toggle_item(data)
        elif kind == "del":
            self._delete_item(data)
        elif kind == "edit":
            self.begin_edit(data)
        elif kind == "mode":
            self.set_mode(data)
        elif kind == "add":
            self._submit()
        elif kind == "copy_week":
            self._copy_week()
        elif kind == "scrollbar":
            self._begin_scroll_drag(pos)
        elif kind == "":
            # 点在输入框外框的留白上也算点了输入框（外框是我们自绘的，不是 QLineEdit）
            fr = QRectF(
                PAD, self._input_top(),
                PANEL_W - 2 * PAD - 40, INPUT_H,
            )
            if fr.contains(pos):
                self._edit.setFocus()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._scroll_drag:
            self._scroll_drag = False
            self._last_hover = time.monotonic()
            self.setCursor(
                Qt.PointingHandCursor if self._hit_kind == "scrollbar"
                else Qt.ArrowCursor
            )
            self.update()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        """双击不再进编辑（编辑只留 悬停铅笔 + 右键「编辑」）。

        为什么取消：单击行文字现在是"打勾"，必须按下就生效、不能为等双击延迟；
        双击如果也当编辑入口就会互相误触。这里把第二次按下直接吞掉，
        免得"双击 = 勾两次"闪两下（净效果虽然一样，但看着像抽搐）。
        """
        if event.button() == Qt.LeftButton:
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            # 编辑态：Esc 只退出编辑，不关面板（编辑到一半手滑不该丢面板）
            if self._edit_id:
                self._cancel_edit()
            else:
                self.dismiss()
            return
        super().keyPressEvent(event)

    def eventFilter(self, obj, event) -> bool:
        if obj is self._edit or obj is self._time_edit:
            et = event.type()
            if et == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                if self._edit_id:
                    self._cancel_edit()
                else:
                    self.dismiss()
                return True
            if et in (QEvent.FocusIn, QEvent.FocusOut):
                self._last_hover = time.monotonic()
                # FocusIn 时绘制还没刷，下一轮事件循环再重画边框
                QTimer.singleShot(0, self.update)
        return super().eventFilter(obj, event)

    # ================================================================ 交互动作

    def _notify_changed(self) -> None:
        if self._changed is not None:
            try:
                self._changed()
            except Exception:
                pass

    # ---- 编辑态 ------------------------------------------------------
    #
    # 编辑不新开弹窗：复用底部输入区（同一个 QLineEdit / 时间框 / 模式药丸），
    # `_edit_id` 非空即"正在改某一条"，空则回到"新增"语义。状态一律按 id 跟踪，
    # 所以打勾沉到已完成区、重排、滚动之后都不会认错行。

    def begin_edit(self, iid: str) -> bool:
        """进入编辑态（公开入口：右键「编辑」/ 悬停铅笔 / --shot 都走它）。

        已有一条在编辑时再调一次 = 切换目标：丢弃手上没保存的文本、清掉错误态。
        找不到该条目返回 False，且不改动当前编辑态。
        """
        item = next((it for it in todo.items(self._day) if it["id"] == iid), None)
        if item is None:
            return False
        kind = "event" if item.get("kind") == "event" else "todo"
        self._edit_id = iid
        self._mode = kind
        self._err_text = ""
        self._err_until = 0.0
        self._flash_until = 0.0
        self._note_text = ""
        self._note_until = 0.0
        self._edit.setText(str(item.get("text") or ""))
        if kind == "event":
            self._time_edit.setText(str(item.get("time") or ""))
        else:
            self._time_edit.clear()
        self._sync_mode_widgets()          # 占位、时间框显隐都跟着编辑态/模式走
        self._rebuild()
        self._ensure_visible(iid)
        self._last_hover = time.monotonic()
        self._edit.setFocus(Qt.OtherFocusReason)
        # 全选：编辑已有内容最常见的是"整条替换"，直接打字就覆盖；
        # 想改几个字也可以按一下方向键取消选中。
        self._edit.selectAll()
        self.update()
        return True

    def _save_edit(self) -> bool:
        """把编辑态提交给 `todo.edit()`。成功才退出编辑态，失败留着原样可改。"""
        iid = self._edit_id
        if not iid:
            return False
        text = self._edit.text().strip()
        if not text:
            self._set_error("待办内容不能为空")
            return False
        mode = self._mode
        tval = ""
        if mode == "event":
            raw = self._time_edit.text().strip()
            if raw:
                if not todo.valid_time(raw):
                    self._set_error("时间格式应为 HH:MM（00:00–23:59）")
                    return False
                tval = raw
        try:
            upd = todo.edit(self._day, iid, text=text, kind=mode, time=tval)
        except ValueError as exc:
            self._set_error(str(exc))
            return False
        if upd is None:
            # 条目已经不在了（被删 / 被顺延走）：静默退出编辑态，别把输入区卡住
            self._exit_edit()
            self._rebuild()
            self._notify_changed()
            return False
        self._err_text = ""
        self._err_until = 0.0
        self._flash_until = 0.0
        self._edit_id = ""
        self._edit.clear()
        self._time_edit.clear()
        self._sync_mode_widgets()
        self._last_hover = time.monotonic()
        self._rebuild()
        # 行高固定，改文字不会改布局；但条目可能被改成已完成/分段变化，重新夹一下滚动
        self._ensure_visible(iid)
        self._notify_changed()
        self._edit.setFocus(Qt.OtherFocusReason)
        self.update()
        return True

    def _cancel_edit(self) -> None:
        """Esc：只退出编辑态，不动数据、不关面板。"""
        self._exit_edit()
        self._last_hover = time.monotonic()

    def _exit_edit(self) -> None:
        """退出编辑态（幂等）：清空输入区与错误态，回到"新增"语义。

        关面板 / 切日期 / 切数据 / 删掉或顺延正在编辑的那条都走这里。
        """
        was = bool(self._edit_id)
        self._edit_id = ""
        self._err_text = ""
        self._err_until = 0.0
        self._flash_until = 0.0
        if was:
            try:
                self._edit.clear()
                self._time_edit.clear()
            except Exception:
                pass
        self._sync_mode_widgets()
        if was:
            self.update()

    def _set_error(self, msg: str) -> None:
        """底部提示行闪一条错误（2 秒），同时让输入框边框闪红。"""
        now = time.monotonic()
        self._err_text = msg
        self._err_until = now + 2.0
        self._flash_until = now + 0.45
        self.update()

    def _ensure_visible(self, iid: str) -> None:
        """把某一行滚进视口（已经在里面就一个像素都不动）。"""
        for row in self._rows:
            if row.get("kind") != "row" or row["item"].get("id") != iid:
                continue
            top = float(row["y"])
            bottom = top + ROW_H
            if top < self._scroll:
                self._scroll = top - 4.0
            elif bottom > self._scroll + self._view_h:
                self._scroll = bottom - self._view_h + 4.0
            self._scroll = max(0.0, min(self._scroll, self._scroll_max))
            return

    def _select_day(self, day: str) -> None:
        if not day or day == self._day:
            return
        self._day = day
        self._scroll = 0.0
        self._note_text = ""           # 切到别的日期，旧的"已复制某周"反馈跟着作废
        self._note_until = 0.0
        self._exit_edit()              # 切日期：正在编辑的那条留在原来那天
        self._rebuild_token += 1
        self._check_anim.clear()
        self._check_target.clear()
        self._sync_mode_widgets()      # 今天/历史日的 placeholder 不一样（只改占位，不清已输入文本）
        self._rebuild()
        self.update()

    def _toggle_item(self, iid: str) -> None:
        day = self._day
        old = next((it for it in todo.items(day) if it["id"] == iid), None)
        if old is None:
            return
        was_done = bool(old.get("done"))
        upd = todo.toggle(day, iid)
        if upd is None:
            return
        # 勾的动画：先原地从旧样式滑到新样式（170ms），沉入已完成区放到动画后 ——
        # 一打勾就跳走的话，勾线根本没机会"画完"。连点时从当前进度接着走，不回跳。
        start = self._check_anim.get(iid)
        if start is None:
            start = 1.0 if was_done else 0.0
        self._check_anim[iid] = start
        self._check_target[iid] = not was_done
        # 布局快照里的 done 立刻跟上：原地这 170ms 文本颜色/删除线就切到新状态，
        # 勾线自己按 _check_anim 渐显；重排只负责"沉到已完成区"这一步。
        for row in self._rows:
            if row.get("kind") == "row" and row["item"].get("id") == iid:
                row["item"]["done"] = not was_done
        self._anim.start()
        self._last_hover = time.monotonic()
        self._notify_changed()
        self._rebuild_token += 1
        token = self._rebuild_token
        QTimer.singleShot(170, lambda t=token: self._after_check(t))

    def _after_check(self, token: int) -> None:
        """勾线播完再重排（沉入已完成区）。切日/重开/关闭会让 token 失效，不留残留。"""
        if token != self._rebuild_token or self._closing:
            return
        self._rebuild()
        # 正在编辑的那条可能沉到了已完成区（甚至滚出视口）：按 id 跟过去
        if self._edit_id:
            self._ensure_visible(self._edit_id)
            self.update()

    def _delete_item(self, iid: str) -> None:
        if not todo.delete(self._day, iid):
            return
        self._check_anim.pop(iid, None)
        self._check_target.pop(iid, None)
        self._last_hover = time.monotonic()
        if iid == self._edit_id:
            self._exit_edit()          # 删掉的正是正在编辑的那条：退出编辑态
        self._rebuild()
        self._notify_changed()

    def _copy_week(self) -> None:
        """把选中日所在周（周一→周日）的记录复制成一段可直接粘贴给 AI 的 Markdown。

        空周只提示「这一周还没有记录」，绝不动剪贴板（免得把用户原来复制的
        东西冲掉）；非空则复制并给 2.5 秒的底部反馈。
        """
        md = todo.week_markdown(self._day)
        now = time.monotonic()
        self._last_hover = now
        self._err_text = ""
        self._flash_until = 0.0
        if md:
            try:
                QGuiApplication.clipboard().setText(md)
                # 按被复制的那一周记：复制历史周不会把"本周已复制"的周五提醒关掉
                todo.mark_week_copied(self._day)
            except Exception:
                pass
            total, _done = todo.week_stats(self._day)
            label = todo.week_range_label(self._day)
            msg = f"已复制 {label} 的记录 · {total} 条 · 粘贴给 AI 即可"
            # 跨年周区间带年份会变长：按实际像素宽逐级收短，绝不顶到右侧按钮上
            fm = QFontMetrics(self._font(8.5, QFont.Medium, spacing=0.15))
            limit = self._rect_copy_week().x() - PAD - 8
            if fm.horizontalAdvance(msg) > limit:
                msg = f"已复制 {label} · {total} 条 · 粘贴给 AI 即可"
            if fm.horizontalAdvance(msg) > limit:
                msg = f"已复制 {total} 条记录 · 粘贴给 AI 即可"
            self._note_text = msg
            self._note_color = QColor("#7DD3FC")
        else:
            self._note_text = "这一周还没有记录"
            self._note_color = QColor(255, 255, 255, 190)
        self._note_until = now + 2.5
        self.update()

    def _do_carry(self) -> None:
        before = self._scroll
        moved = todo.carry_over(self._yday, todo.today_str())
        self._scroll = before
        if moved:
            self._last_hover = time.monotonic()
            self._rebuild()
            self._notify_changed()
        self.update()

    def _submit(self) -> None:
        """回车 / 点 +（编辑态下是 ✓）：编辑态走保存，否则走新增。"""
        if self._edit_id:
            self._save_edit()
            return
        text = self._edit.text().strip()
        if not text:
            # 空内容不让存，但给个边框闪一下的反馈，比"点了没反应"清楚
            self._flash_until = time.monotonic() + 0.45
            self.update()
            return
        mode = self._mode
        tval = ""
        if mode == "event":
            raw = self._time_edit.text().strip()
            if raw:
                if not todo.valid_time(raw):
                    self._err_text = "时间格式应为 HH:MM（00:00–23:59）"
                    self._err_until = time.monotonic() + 2.0
                    self.update()
                    return
                tval = raw
        try:
            todo.add(self._day, text, kind=mode, time=tval)
        except ValueError as exc:
            self._err_text = str(exc)
            self._err_until = time.monotonic() + 2.0
            self.update()
            return

        self._err_text = ""
        self._edit.clear()
        if mode == "event":
            self._time_edit.clear()
        self._last_hover = time.monotonic()
        self._rebuild()
        # 新增后滚到底：新条目追加在未完成段末尾，滚到底部才看得见（没溢出时 = 0）
        self._scroll = self._scroll_max
        self._notify_changed()
        self._edit.setFocus()
        self.update()

    @staticmethod
    def _menu_icon(kind: str) -> QIcon:
        """右键菜单小图标（16px，按 2x 画 32px 再当 16 用，高分屏不糊）。

        紫铅笔 / 青勾（已完成再配空心紫环）/ 琥珀弧形箭头 / 玫瑰叉 ——
        和行上的徽章、徽条同一套色和形状，菜单里一看就知道哪条是哪条。
        """
        cached = _MENU_ICONS.get(kind)
        if cached is not None:
            return cached
        pm = QPixmap(32, 32)
        pm.fill(Qt.transparent)
        pm.setDevicePixelRatio(2.0)
        g = QPainter(pm)
        g.setRenderHint(QPainter.Antialiasing, True)
        cx, cy = 8.0, 8.0
        if kind == "edit":
            TodoPanel._pencil(g, cx, cy, QColor("#C4B5FD"))
        elif kind == "done":
            TodoPanel._badge_done(g, cx, cy, 7.0, 1.0, glow=False)
        elif kind == "undone":
            TodoPanel._badge_open(g, cx, cy, 7.0, False)
        elif kind == "move":
            TodoPanel._carry_icon(g, cx, cy, 15.0, QColor("#FBBF24"))
        elif kind == "delete":
            g.setBrush(Qt.NoBrush)
            g.setPen(QPen(QColor("#FB7185"), 1.9, Qt.SolidLine, Qt.RoundCap))
            g.drawLine(QPointF(cx - 4.2, cy - 4.2), QPointF(cx + 4.2, cy + 4.2))
            g.drawLine(QPointF(cx + 4.2, cy - 4.2), QPointF(cx - 4.2, cy + 4.2))
        g.end()
        ic = QIcon(pm)
        _MENU_ICONS[kind] = ic
        return ic

    def _build_menu(self, item: dict) -> tuple[QMenu, dict]:
        """搭好右键菜单（不 exec）。抽出来是为了能离屏 grab 截图验图标排版。"""
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags() | Qt.FramelessWindowHint)
        menu.setAttribute(Qt.WA_TranslucentBackground, True)
        menu.setStyleSheet(MENU_QSS)
        done = bool(item.get("done"))
        acts = {
            "edit": menu.addAction(self._menu_icon("edit"), "编辑"),
            "toggle": menu.addAction(
                self._menu_icon("undone" if done else "done"),
                "取消完成" if done else "标记完成",
            ),
            "move": menu.addAction(self._menu_icon("move"), "顺延到明天"),
        }
        menu.addSeparator()
        acts["delete"] = menu.addAction(self._menu_icon("delete"), "删除")
        return menu, acts

    def _open_menu(self, iid: str, gpos) -> None:
        item = next((it for it in todo.items(self._day) if it["id"] == iid), None)
        if item is None:
            return
        menu, acts = self._build_menu(item)
        self._menu_open = True
        chosen = menu.exec(gpos)
        menu.deleteLater()
        self._menu_open = False
        self._last_hover = time.monotonic()
        if chosen is acts["edit"]:
            self.begin_edit(iid)
        elif chosen is acts["toggle"]:
            self._toggle_item(iid)
        elif chosen is acts["move"]:
            if todo.move(self._day, iid, todo.shift_day(self._day, 1)):
                if iid == self._edit_id:
                    self._exit_edit()      # 顺延走了：编辑态跟着作废，别改到空气上
                self._rebuild()
                self._notify_changed()
        elif chosen is acts["delete"]:
            self._delete_item(iid)

    # ================================================================ 布局计算

    def _rebuild(self) -> None:
        """按当前数据排一遍行位置，再算出面板高度 / 滚动范围。"""
        its = todo.items(self._day)
        undone = [it for it in its if not it.get("done")]
        done = [it for it in its if it.get("done")]

        rows: list[dict] = []
        y = 4.0
        for it in undone:
            rows.append({"kind": "row", "item": it, "y": y, "done": False})
            y += ROW_H
        if undone and done:
            rows.append({"kind": "sec", "y": y, "count": len(done)})
            y += SEC_H
        for it in done:
            rows.append({"kind": "row", "item": it, "y": y, "done": True})
            y += ROW_H
        self._rows = rows
        self._list_nat = float(EMPTY_H if not its else y + 8.0)

        today = todo.today_str()
        self._yday = todo.shift_day(today, -1)
        self._banner_count = 0
        if self._day == today and not todo.is_carry_dismissed(today):
            self._banner_count = len(todo.pending(self._yday))
        self._relayout()

    def _max_h(self) -> int:
        """面板固定高度（设计 PANEL_H=496）：矮屏按可用高度收缩，绝不顶出屏幕。"""
        try:
            scr = QGuiApplication.primaryScreen().availableGeometry()
            return max(360, min(PANEL_H, int(scr.height()) - 48))
        except Exception:
            return PANEL_H

    def _relayout(self) -> None:
        self._list_top = float(
            BANNER_TOP + BANNER_H + BANNER_GAP if self._banner_count > 0
            else WEEK_BOTTOM + 8
        )
        # 固定高度：不再随条目数 / 空状态 / 横幅有无变高变矮。
        # 横幅出现时只是把列表视口压矮 36px（186 - 150），卡片总高不变。
        new_h = self._max_h()
        resized = new_h != self._h
        if resized:
            self._h = new_h
            self.resize(PANEL_W, new_h)
        self._view_h = float(max(80, self._h - self._list_top - COMPOSER_H))
        self._scroll_max = float(max(0.0, self._list_nat - self._view_h))
        self._scroll = max(0.0, min(self._scroll, self._scroll_max))

        # 子控件摆位：输入框嵌在自绘外框里，时间框只在"提醒"模式出现
        comp_top = self._h - COMPOSER_H
        input_top = comp_top + 8
        frame_w = PANEL_W - 2 * PAD - 40
        self._edit.setGeometry(PAD + 12, input_top + 7, frame_w - 24, 22)
        self._time_edit.setGeometry(124, comp_top + 48, 58, 20)
        if self.isVisible() and resized:
            self._place()
        self.update()

    def _place(self) -> None:
        scr = QGuiApplication.primaryScreen().availableGeometry()
        a = self._anchor
        if a.width() <= 0 or a.height() <= 0:
            x = scr.right() - PANEL_W - 40
            y = int(scr.center().y() - self._h / 2)
        else:
            if self._side == "left":
                x = int(a.x()) - PANEL_W - 12
            else:
                x = int(a.x() + a.width()) + 12
            if x < scr.left() + 8:
                x = int(a.x() + a.width()) + 12
                self._side = "right"
            elif x + PANEL_W > scr.right() - 8:
                x = int(a.x()) - PANEL_W - 12
                self._side = "left"
            y = int(a.y() + (a.height() - self._h) / 2)
        x = max(scr.left() + 8, min(x, scr.right() - PANEL_W - 8))
        y = max(scr.top() + 8, min(y, scr.bottom() - self._h - 8))
        self.move(x, y)

    # ================================================================ 绘制辅助

    @staticmethod
    def _rel_label(day: str, today: str) -> str:
        try:
            d = todo.shift_day(day, 0)
            t = todo.shift_day(today, 0)
            delta = (
                time.mktime(time.strptime(d, "%Y-%m-%d"))
                - time.mktime(time.strptime(t, "%Y-%m-%d"))
            ) / 86400.0
            delta = int(round(delta))
        except Exception:
            delta = 0
        if delta == 0:
            return "今天"
        if delta == -1:
            return "昨天"
        if delta == 1:
            return "明天"
        return f"{-delta} 天前" if delta < 0 else f"{delta} 天后"

    @staticmethod
    def _font(size: float, weight=QFont.Normal, num: bool = False, spacing: float = 0.0) -> QFont:
        f = QFont(FONT_NUM if num else FONT_UI)
        f.setPixelSize(max(8, int(round(size))))
        f.setWeight(weight)
        if spacing:
            f.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
        return f

    def _text_w(self, text: str, size: float, weight=QFont.Normal,
                num: bool = False, spacing: float = 0.0) -> int:
        return QFontMetrics(self._font(size, weight, num, spacing)).horizontalAdvance(text)

    def _txt(
        self,
        p: QPainter,
        x: float,
        y: float,
        text: str,
        size: float,
        color,
        weight=QFont.Normal,
        spacing: float = 0.0,
        width: float = 0.0,
        align=Qt.AlignLeft,
        num: bool = False,
        height: float = 0.0,
    ) -> None:
        p.setFont(self._font(size, weight, num, spacing))
        p.setPen(color)
        if width:
            p.drawText(
                QRectF(x, y, width, height or size * 1.6),
                int(align) | int(Qt.AlignVCenter),
                text,
            )
        else:
            p.drawText(QPointF(x, y), text)

    # ================================================================ 绘制

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        rect = QRectF(0, 0, PANEL_W, self._h)

        # 1) 外阴影：14 层往外渐淡（和端口看板同一套参数，摆在一起像一家人）
        p.setPen(Qt.NoPen)
        for i in range(14, 0, -1):
            a = int(26 * (1 - i / 14) ** 1.8)
            if a <= 0:
                continue
            p.setBrush(QColor(0, 0, 0, a))
            p.drawPath(_rounded(rect.adjusted(-i, -i + 3, i, i + 3), 20 + i * 0.5))

        # 2) 卡底：竖渐变 + 顶部暖光 + 右下角淡紫光
        path = _rounded(rect, 20)
        p.setBrush(QColor(15, 18, 24))
        p.drawPath(path)
        p.save()
        p.setClipPath(path)
        bg = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        bg.setColorAt(0.0, QColor("#1E2730"))
        bg.setColorAt(0.52, QColor("#13181E"))
        bg.setColorAt(1.0, QColor("#0B0E13"))
        p.fillRect(rect, bg)
        warm = QRadialGradient(QPointF(rect.center().x(), 18), 215)
        warm.setColorAt(0.0, QColor(251, 191, 36, 26))
        warm.setColorAt(1.0, QColor(251, 191, 36, 0))
        p.fillRect(rect, warm)
        violet = QRadialGradient(QPointF(PANEL_W - 24, self._h - 12), 180)
        violet.setColorAt(0.0, QColor(192, 132, 252, 20))
        violet.setColorAt(1.0, QColor(192, 132, 252, 0))
        p.fillRect(rect, violet)
        p.restore()

        # 3) 边框 + 顶部内侧高光（让卡面像一块玻璃而不是一块纯色）
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawPath(_rounded(rect.adjusted(0.5, 0.5, -0.5, -0.5), 20))
        p.setPen(QPen(QColor(255, 255, 255, 10), 1))
        p.drawLine(QPointF(24, 1.4), QPointF(PANEL_W - 24, 1.4))

        # 4) 头部 + 周历 + 列表 + 底部输入区
        self._paint_header(p)
        self._paint_week(p)
        p.setPen(QPen(QColor(255, 255, 255, 16), 1))
        p.drawLine(QPointF(PAD, WEEK_BOTTOM), QPointF(PANEL_W - PAD, WEEK_BOTTOM))

        if self._banner_count > 0:
            self._paint_banner(p)
        self._paint_list(p)
        self._paint_composer(p)
        p.end()

    # ---------------------------------------------------------------- 头部

    def _paint_header(self, p: QPainter) -> None:
        today = todo.today_str()
        day = self._day

        # 字标：小方框勾 + 渐变字 "每日待办"
        ix, iy = float(PAD), float(HEADER_TOP)
        grad = QLinearGradient(ix, iy, ix + 110, iy)
        grad.setColorAt(0.0, QColor("#7DD3FC"))
        grad.setColorAt(1.0, QColor("#C4B5FD"))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QBrush(grad), 1.3))
        p.drawRoundedRect(QRectF(ix, iy + 2, 12, 12), 3.2, 3.2)
        chk = QPainterPath()
        chk.moveTo(ix + 3.1, iy + 8.2)
        chk.lineTo(ix + 5.3, iy + 10.4)
        chk.lineTo(ix + 8.9, iy + 6.1)
        p.setPen(QPen(QBrush(grad), 1.3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(chk)
        p.setFont(self._font(11, QFont.DemiBold, spacing=0.6))
        p.setPen(QPen(QBrush(grad), 1))
        p.drawText(QPointF(ix + 18, iy + 12.2), "每日待办")

        # 关闭 ×（hover 变玫瑰色）
        hot_close = self._hit_kind == "close"
        cr = self._rect_close()
        cx, cy = cr.center().x(), cr.center().y()
        if hot_close:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(251, 113, 133, 34))
            p.drawEllipse(QPointF(cx, cy), 11, 11)
        p.setPen(
            QPen(
                QColor(251, 113, 133, 255) if hot_close else QColor(255, 255, 255, 150),
                1.4, Qt.SolidLine, Qt.RoundCap,
            )
        )
        p.drawLine(QPointF(cx - 3.4, cy - 3.4), QPointF(cx + 3.4, cy + 3.4))
        p.drawLine(QPointF(cx + 3.4, cy - 3.4), QPointF(cx - 3.4, cy + 3.4))

        # 大日期：日数字 + 月/周 + 相对标签（年份只在周历标题里出现一次）
        parts = day.split("-")
        m_num = int(parts[1]) if len(parts) == 3 else 0
        d_num = int(parts[2]) if len(parts) == 3 else 0
        num_text = f"{d_num}"
        f_big = self._font(31, QFont.DemiBold, num=True)
        fm = QFontMetrics(f_big)
        day_w = fm.horizontalAdvance(num_text)
        p.setFont(f_big)
        p.setPen(QColor(244, 247, 251))
        p.drawText(
            QRectF(PAD, 31, day_w + 6, 36),
            int(Qt.AlignLeft) | int(Qt.AlignVCenter),
            num_text,
        )
        tx = PAD + day_w + 8
        wd = WEEK_CHARS[todo.weekday(day)] if len(parts) == 3 else ""
        label = f"{m_num}月 · 周{wd}"
        self._txt(p, tx, 40, label, 11, TEXT_MID, QFont.Medium, 0.2,
                  width=140, height=16)

        # 相对标签（今天 = 琥珀药丸，其它 = 灰）
        rel = self._rel_label(day, today)
        w_rel = self._text_w(rel, 8, QFont.DemiBold) + 14
        label_w = self._text_w(label, 11, QFont.Medium, spacing=0.2)
        rx = tx + label_w + 8
        ry = 40.0
        if rel == "今天":
            p.setPen(QPen(QColor(251, 191, 36, 64), 1))
            p.setBrush(QColor(251, 191, 36, 36))
            fg = QColor("#FDE68A")
        else:
            p.setPen(QPen(QColor(255, 255, 255, 32), 1))
            p.setBrush(QColor(255, 255, 255, 14))
            fg = QColor(255, 255, 255, 150)
        p.drawRoundedRect(QRectF(rx, ry, w_rel, 16), 8, 8)
        self._txt(p, rx, ry, rel, 8, fg, QFont.DemiBold, 0.2,
                  width=w_rel, align=Qt.AlignHCenter, height=16)

        # 「回到今天」药丸：只在看历史日期时出现（中性玻璃，不和琥珀"今天"抢色）
        if day != today:
            tr = self._rect_today()
            hot_today = self._hit_kind == "today"
            p.setPen(QPen(QColor(255, 255, 255, 84 if hot_today else 44), 1))
            p.setBrush(QColor(255, 255, 255, 38 if hot_today else 24))
            p.drawRoundedRect(tr, 9, 9)
            self._txt(p, tr.x(), tr.y(), "回到今天", 9.5, TEXT_HI,
                      QFont.Medium, 0.2, width=tr.width(),
                      align=Qt.AlignHCenter, height=tr.height())

        # 完成度圆环（青→天蓝；无条目时只留底轨）
        done, total = todo.progress(day)
        ring_rect = QRectF(
            RING_CX - RING_R, RING_CY - RING_R, 2 * RING_R, 2 * RING_R
        )
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 24), RING_THICK, Qt.SolidLine, Qt.RoundCap))
        p.drawEllipse(ring_rect)
        if total > 0 and done > 0:
            rgrad = QLinearGradient(ring_rect.topLeft(), ring_rect.bottomRight())
            rgrad.setColorAt(0.0, QColor("#5EEAD4"))
            rgrad.setColorAt(1.0, QColor("#38BDF8"))
            p.setPen(QPen(QBrush(rgrad), RING_THICK, Qt.SolidLine, Qt.RoundCap))
            span = 360.0 * (done / total)
            p.drawArc(ring_rect, 90 * 16, int(-span * 16))
        center_txt = f"{done}/{total}" if total else "–"
        self._txt(
            p, ring_rect.x(), ring_rect.y(), center_txt, 9,
            TEXT_HI if total else TEXT_DIM, QFont.DemiBold, 0.0,
            width=ring_rect.width(), align=Qt.AlignHCenter, num=True,
            height=ring_rect.height(),
        )

    # ---------------------------------------------------------------- 周历条

    def _paint_week(self, p: QPainter) -> None:
        today = todo.today_str()
        week = self._week_days()

        # 导航行：‹  2026年12月  ›
        hot_prev = self._hit_kind == "prev"
        hot_next = self._hit_kind == "next"
        for rect, hot, flip in ((self._rect_prev(), hot_prev, False),
                                (self._rect_next(), hot_next, True)):
            if hot:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 22))
                p.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 7, 7)
            cx, cy = rect.center().x(), rect.center().y()
            col = QColor(255, 255, 255, 205) if hot else QColor(255, 255, 255, 115)
            p.setPen(QPen(col, 1.5, Qt.SolidLine, Qt.RoundCap))
            s = 1.0 if not flip else -1.0
            p.drawLine(QPointF(cx + 2.6 * s, cy - 4.2), QPointF(cx - 2.4 * s, cy))
            p.drawLine(QPointF(cx - 2.4 * s, cy), QPointF(cx + 2.6 * s, cy + 4.2))

        try:
            y, m, _ = self._day.split("-")
            month_label = f"{int(y)}年{int(m)}月"
        except (ValueError, AttributeError):
            month_label = ""
        self._txt(p, 0, WEEK_NAV_CY - 8, month_label, 9.5, SMALL, QFont.Medium,
                  0.4, width=PANEL_W, align=Qt.AlignHCenter, height=16)

        # 星期字：一 二 三 四 五 六 日
        for i in range(7):
            x = PAD + i * COL_W
            is_sel_col = week[i] == self._day
            self._txt(
                p, x, WEEK_LABEL_TOP, WEEK_CHARS[i], 8.5,
                TEXT_MID if is_sel_col else WEEKDAY, QFont.Medium, 0.2,
                width=COL_W, align=Qt.AlignHCenter, height=12,
            )

        # 日期格
        for i, d in enumerate(week):
            col_x = PAD + i * COL_W
            pill = self._rect_cell(i)
            selected = d == self._day
            is_today = d == today
            is_hover = self._hit_kind == "cell" and self._hit_data == d
            cx = col_x + COL_W / 2

            if selected:
                # 轻微外发光 + 竖向暖色药丸
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(251, 191, 36, 30))
                p.drawRoundedRect(pill.adjusted(-4, -3, 4, 3), 15, 15)
                grad = QLinearGradient(pill.topLeft(), pill.bottomLeft())
                grad.setColorAt(0.0, QColor(251, 191, 36, 92))
                grad.setColorAt(1.0, QColor(245, 158, 11, 48))
                p.setBrush(QBrush(grad))
                p.setPen(QPen(QColor(251, 191, 36, 185), 1))
                p.drawRoundedRect(pill, 12, 12)
            elif is_hover:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 12))
                p.drawRoundedRect(pill, 12, 12)

            num = int(d[-2:])
            if selected:
                ncolor = QColor(255, 255, 255)
                nweight = QFont.DemiBold
            elif is_today:
                # 今天但没选中：不再套描边/填充容器，只靠琥珀 DemiBold 数字 + 短横辨认
                ncolor = AMBER
                nweight = QFont.DemiBold
            else:
                ncolor = TEXT_MID
                nweight = QFont.Normal
            self._txt(p, pill.x(), pill.y() + 8, str(num), 11.5, ncolor, nweight,
                      0.2, width=pill.width(), align=Qt.AlignHCenter, num=True,
                      height=16)
            if is_today and not selected:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(251, 191, 36, 220))
                p.drawRoundedRect(QRectF(cx - 2, pill.y() + 26, 4, 1.5), 0.75, 0.75)

            # 小圆点：有未完成 = 琥珀，全部完成 = 青，空 = 不画
            done, total = todo.progress(d)
            if total > 0:
                dot_c = QColor("#FBBF24") if done < total else QColor("#5EEAD4")
                p.setPen(Qt.NoPen)
                p.setBrush(dot_c)
                p.drawEllipse(QPointF(cx, pill.y() + 31), 1.7, 1.7)

    # ---------------------------------------------------------------- 昨天横幅

    def _paint_banner(self, p: QPainter) -> None:
        r = QRectF(PAD, BANNER_TOP, PANEL_W - 2 * PAD, BANNER_H)
        p.setPen(QPen(QColor(251, 191, 36, 52), 1))
        p.setBrush(QColor(251, 191, 36, 14))
        p.drawRoundedRect(r, 10, 10)

        p.setPen(Qt.NoPen)
        p.setBrush(QColor(251, 191, 36, 230))
        p.drawEllipse(QPointF(r.left() + 14, r.center().y()), 2.5, 2.5)
        self._txt(
            p, r.left() + 23, r.top(), f"昨天还有 {self._banner_count} 件没完成",
            9.5, QColor("#FCD34D"), QFont.Medium, 0.2,
            width=r.width() - 23 - 88, height=BANNER_H,
        )

        br = self._rect_carry()
        hot = self._hit_kind == "carry"
        p.setPen(QPen(QColor(251, 191, 36, 200 if hot else 90), 1))
        p.setBrush(QColor(251, 191, 36, 84 if hot else 46))
        p.drawRoundedRect(br, 11, 11)
        # 「顺延到今天」：文字左侧一枚同款弧形箭头，颜色跟着按钮文字走
        ink = QColor(255, 247, 230) if hot else QColor(255, 255, 255, 232)
        tw = self._text_w("顺延到今天", 9, QFont.Medium, spacing=0.1)
        icon_w = 9.5
        gap = 3.0
        total = icon_w + gap + tw
        ix = br.center().x() - total / 2.0
        self._carry_icon(p, ix + icon_w / 2.0, br.center().y(), 9.0, ink)
        self._txt(p, ix + icon_w + gap, br.y(), "顺延到今天", 9, ink,
                  QFont.Medium, 0.1, width=tw + 3, height=br.height())

        xr = self._rect_carry_x()
        hotx = self._hit_kind == "carry_x"
        cx, cy = xr.center().x(), xr.center().y()
        if hotx:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 22))
            p.drawEllipse(QPointF(cx, cy), 9, 9)
        p.setPen(QPen(QColor(255, 255, 255, 215 if hotx else 120), 1.2,
                      Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(cx - 2.6, cy - 2.6), QPointF(cx + 2.6, cy + 2.6))
        p.drawLine(QPointF(cx + 2.6, cy - 2.6), QPointF(cx - 2.6, cy + 2.6))

    # ---------------------------------------------------------------- 列表区

    def _paint_list(self, p: QPainter) -> None:
        vr = QRectF(0, self._list_top, PANEL_W, self._view_h)
        p.save()
        p.setClipRect(vr)
        p.translate(0, self._list_top - self._scroll)

        if not self._rows:
            self._paint_empty(p)
        else:
            for row in self._rows:
                ry = row["y"]
                if ry + ROW_H < self._scroll - 8:
                    continue
                if ry > self._scroll + self._view_h + 8:
                    continue
                if row["kind"] == "sec":
                    self._paint_section(p, row)
                else:
                    self._paint_row(p, row)
        p.restore()

        # 下方还有内容时压一条渐隐，让切口看起来是"还有更多"而不是被裁坏
        if self._scroll_max > 0 and self._scroll < self._scroll_max - 0.5:
            fade = QLinearGradient(0, vr.bottom() - 18, 0, vr.bottom())
            fade.setColorAt(0.0, QColor(17, 21, 27, 0))
            fade.setColorAt(1.0, QColor(17, 21, 27, 240))
            p.fillRect(QRectF(0, vr.bottom() - 18, PANEL_W, 18), fade)

        self._paint_scrollbar(p, vr)

    def _scrollbar_geom(self) -> tuple[QRectF, QRectF] | None:
        """(轨道矩形, 滑块矩形)。无溢出（_scroll_max <= 0）返回 None（不画也不响应）。"""
        if self._scroll_max <= 0:
            return None
        vr = QRectF(0, self._list_top, PANEL_W, self._view_h)
        track = QRectF(PANEL_W - 8, vr.top() + 6, 4, max(24.0, vr.height() - 12))
        ratio = vr.height() / (vr.height() + self._scroll_max)
        bar_h = max(28.0, min(track.height(), track.height() * ratio))
        t = self._scroll / self._scroll_max if self._scroll_max else 0.0
        bar_y = track.top() + (track.height() - bar_h) * max(0.0, min(1.0, t))
        thumb = QRectF(track.x(), bar_y, track.width(), bar_h)
        return track, thumb

    def _begin_scroll_drag(self, pos: QPointF) -> None:
        geo = self._scrollbar_geom()
        if geo is None:
            return
        track, thumb = geo
        self._last_hover = time.monotonic()
        self._hover_id = ""
        self._hover_part = ""
        self._scroll_drag = True
        if thumb.contains(pos):
            # 抓住滑块：记住抓点相对滑块顶端的偏移，拖的时候不跳
            self._scroll_grab = pos.y() - thumb.y()
        else:
            # 点轨道空白：滑块中心先跳到点击处，再接着拖
            self._scroll_grab = thumb.height() / 2.0
            self._drag_scroll_to(pos.y())
        self._hit_kind = "scrollbar"
        self._hit_data = ""
        self.setCursor(Qt.ClosedHandCursor)
        self.update()

    def _drag_scroll_to(self, y: float) -> None:
        geo = self._scrollbar_geom()
        if geo is None:
            return
        track, thumb = geo
        span = track.height() - thumb.height()
        if span <= 0.01:
            return
        ratio = (y - self._scroll_grab - track.top()) / span
        ratio = max(0.0, min(1.0, ratio))
        self._scroll = ratio * self._scroll_max
        self.update()

    def _paint_scrollbar(self, p: QPainter, vr: QRectF) -> None:
        """列表右侧 4px 滚动条：轨道白 a22，滑块紫 a190（hover / 拖动时提亮）。"""
        geo = self._scrollbar_geom()
        if geo is None:
            return
        track, thumb = geo
        hot = self._hit_kind == "scrollbar" or self._scroll_drag
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 22))
        p.drawRoundedRect(track, 2, 2)
        p.setBrush(QColor(196, 181, 253, 235) if hot else QColor(167, 139, 250, 190))
        p.drawRoundedRect(thumb, 2, 2)

    def _paint_empty(self, p: QPainter) -> None:
        cx = PANEL_W / 2.0
        cy = self._view_h / 2.0 - 14.0
        r = 24.0
        grad = QRadialGradient(QPointF(cx - 8, cy - 8), r * 2.2)
        grad.setColorAt(0.0, QColor(167, 139, 250, 58))
        grad.setColorAt(0.55, QColor(251, 191, 36, 22))
        grad.setColorAt(1.0, QColor(167, 139, 250, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(grad))
        p.drawEllipse(QPointF(cx, cy), r, r)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(196, 181, 253, 150), 1.0))
        p.drawEllipse(QPointF(cx, cy), r, r)

        # 中间一个加号：今天还空着，等第一笔
        p.setPen(QPen(QColor(221, 214, 254, 225), 2.0, Qt.SolidLine,
                      Qt.RoundCap, Qt.RoundJoin))
        p.drawLine(QPointF(cx - 7.5, cy), QPointF(cx + 7.5, cy))
        p.drawLine(QPointF(cx, cy - 7.5), QPointF(cx, cy + 7.5))

        self._txt(p, 0, cy + 38, "这一天还没有安排", 10.5, TEXT_MID, QFont.Medium,
                  0.3, width=PANEL_W, align=Qt.AlignHCenter, height=14)
        self._txt(p, 0, cy + 55, "在下方写一条，回车添加", 8.5,
                  QColor(255, 255, 255, 140), QFont.Normal, 0.15,
                  width=PANEL_W, align=Qt.AlignHCenter, height=12)

    def _paint_section(self, p: QPainter, row: dict) -> None:
        y = row["y"]
        text = f"已完成 · {row.get('count', 0)}"
        line_y = y + SEC_H / 2.0
        w = self._text_w(text, 9, QFont.DemiBold, spacing=0.5)
        # 文字前面挂一枚同款小青勾徽章（12px，距文字 6px），整体居中 ——
        # 用户说"你只是相当于分组区分了一下"，所以这个分隔线也得带状态语言。
        br = 6.0
        gap = 6.0
        total = br * 2 + gap + w
        left = PANEL_W / 2.0 - total / 2.0
        p.setPen(QPen(QColor(255, 255, 255, 26), 1))
        p.drawLine(QPointF(PAD, line_y), QPointF(left - 8, line_y))
        p.drawLine(QPointF(left + total + 8, line_y), QPointF(PANEL_W - PAD, line_y))
        self._badge_done(p, left + br, line_y, br, 1.0, glow=False)
        self._txt(p, left + br * 2 + gap, y, text, 9, SMALL, QFont.DemiBold, 0.5,
                  width=w + 2, height=SEC_H)

    def _event_pill_w(self, item: dict) -> float:
        label = (item.get("time") or "").strip() or "全天"
        return 8.0 + self._text_w(label, 9, QFont.DemiBold, num=True) + 8.0

    def _carried_pill_w(self, item: dict) -> float:
        """「↷ 顺延」小胶囊的宽度（图标 + 文字 + 内边距）。"""
        tw = self._text_w("顺延", 9, QFont.DemiBold, spacing=0.1)
        return CARRIED_PAD + CARRIED_ICON_W + CARRIED_GAP + tw + CARRIED_PAD

    # ---- 状态徽章：未完成（紫环）/ 已完成（青实心 + 白勾）----
    #
    # 原来行首是个 18x18 圆角方框 + 勾，和主面板的"环"不是一套语言，
    # 用户也说"未完成 / 已完成这些状态不太好看"。现在统一成圆形徽章：
    # 未完成 = 薰衣草紫渐变圆环（空心，hover 时环提亮 + 浮出淡 ✓ 预览），
    # 已完成 = 青→天蓝实心圆 + 白勾 + 淡外晕（沿用 170ms 勾线动画）。
    # 尺寸固定 20，不碰行高（ROW_H 36 里上下各留 8）。

    @staticmethod
    def _badge_open(p: QPainter, cx: float, cy: float, r: float,
                    hot: bool) -> None:
        """未完成徽章：空心圆环。`hot` = 光标在这行上（徽章或文字都算）。"""
        # 内底：一层很淡的白，让环"浮"在玻璃背景上
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 26 if hot else 15))
        p.drawEllipse(QPointF(cx, cy), r, r)
        if hot:
            # hover：环内一点紫光 —— 暗示"点一下就能完成"
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(167, 139, 250, 40))
            p.drawEllipse(QPointF(cx, cy), r - 1.4, r - 1.4)

        # 环：薰衣草紫对角渐变（#C4B5FD → #A78BFA），hover 再亮一档
        grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
        if hot:
            grad.setColorAt(0.0, QColor(237, 233, 254))
            grad.setColorAt(0.5, QColor("#C4B5FD"))
            grad.setColorAt(1.0, QColor(196, 181, 253))
        else:
            grad.setColorAt(0.0, QColor(196, 181, 253, 235))
            grad.setColorAt(0.5, QColor(190, 172, 253, 220))
            grad.setColorAt(1.0, QColor(167, 139, 250, 210))
        p.setPen(QPen(QBrush(grad), 1.8 if hot else 1.6))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(cx, cy), r - 0.9, r - 0.9)

        if hot:
            # 环内淡 ✓ 预览（点一下就能完成）
            p.setPen(QPen(QColor(237, 233, 254, 185), 1.6, Qt.SolidLine,
                          Qt.RoundCap, Qt.RoundJoin))
            p.drawLine(QPointF(cx - 3.1, cy + 0.2), QPointF(cx - 0.9, cy + 2.4))
            p.drawLine(QPointF(cx - 0.9, cy + 2.4), QPointF(cx + 3.3, cy - 2.5))

    @staticmethod
    def _badge_done(p: QPainter, cx: float, cy: float, r: float,
                    prog: float = 1.0, glow: bool = True) -> None:
        """已完成徽章：青→天蓝实心圆 + 白勾（按 prog 逐段画出来）。"""
        k = r / BADGE_R
        if glow:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(94, 234, 212, 34))
            p.drawEllipse(QPointF(cx, cy), r + 2.0, r + 2.0)
        cgrad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
        cgrad.setColorAt(0.0, QColor("#5EEAD4"))
        cgrad.setColorAt(1.0, QColor("#38BDF8"))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(cgrad))
        p.drawEllipse(QPointF(cx, cy), r, r)
        # 勾：从 A 走到 B 再走到 C，按 prog 逐段画
        ax, ay = cx - 3.8 * k, cy + 0.1 * k
        bx, by = cx - 1.1 * k, cy + 2.8 * k
        cx2, cy2 = cx + 4.0 * k, cy - 3.0 * k
        p.setPen(QPen(QColor(255, 255, 255, 246), max(1.4, 1.95 * k),
                      Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if prog < 0.42:
            t = max(0.0, prog) / 0.42
            p.drawLine(QPointF(ax, ay),
                       QPointF(ax + (bx - ax) * t, ay + (by - ay) * t))
        else:
            p.drawLine(QPointF(ax, ay), QPointF(bx, by))
            t = (prog - 0.42) / 0.58
            p.drawLine(QPointF(bx, by),
                       QPointF(bx + (cx2 - bx) * t, by + (cy2 - by) * t))

    @staticmethod
    def _carry_icon(p: QPainter, cx: float, cy: float, size: float,
                    color: QColor) -> None:
        """「顺延」用的弧形箭头（size≈9.5）：上半弧 + 右端朝下的箭头。

        画得小（9px 左右），所以只保留"绕了一下、往下掉"这个最关键的形状。
        """
        r = size * 0.40
        acx = cx - size * 0.10
        acy = cy - size * 0.06
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(color, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawArc(QRectF(acx - r, acy - r, 2 * r, 2 * r), 180 * 16, -180 * 16)
        # 箭头：贴在弧的右端、尖端朝下
        hw = r * 0.56
        hh = r * 0.92
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        path = QPainterPath()
        path.moveTo(QPointF(acx + r, acy + hh))
        path.lineTo(QPointF(acx + r - hw, acy))
        path.lineTo(QPointF(acx + r + hw, acy))
        path.closeSubpath()
        p.drawPath(path)

    def _paint_row(self, p: QPainter, row: dict) -> None:
        item = row["item"]
        iid = item["id"]
        y = row["y"]
        done = bool(item.get("done"))
        hovered = self._hover_id == iid
        part = self._hover_part if hovered else ""
        editing = iid == self._edit_id

        # 行悬停底（编辑中的行另有一套更"实"的底，悬停底会被它盖住）
        if hovered and not editing:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 18))
            p.drawRoundedRect(QRectF(PAD - 4, y + 2, PANEL_W - 2 * PAD + 8, ROW_H - 4), 10, 10)
        if editing:
            # 「编辑中」标记：浅紫底 + 1px 紫描边（不花哨但一眼看得出来）
            p.setPen(QPen(QColor(167, 139, 250, 120), 1))
            p.setBrush(QColor(167, 139, 250, 34))
            p.drawRoundedRect(QRectF(PAD - 4, y + 2, PANEL_W - 2 * PAD + 8, ROW_H - 4), 10, 10)

        is_event = item.get("kind") == "event"
        if editing or is_event:
            # 行最左一根 2px 竖条：
            #   · 事件提醒 = 琥珀（扫一眼就知道"这条带时间"）
            #   · 正在编辑 = 紫（有序替换掉琥珀，两种颜色不叠在一起糊成脏色；
            #     这条本来带不带时间，看右侧药丸仍然一眼可见）
            p.setPen(Qt.NoPen)
            if editing:
                p.setBrush(QColor(196, 181, 253, 235))
            else:
                p.setBrush(QColor(251, 191, 36, 190 if not done else 90))
            p.drawRoundedRect(QRectF(PAD - 3, y + 10, 2, ROW_H - 20), 1, 1)

        # ---- 状态徽章（圆形，兼打勾）----
        bcy = y + ROW_H / 2.0
        bcx = PAD + 15.0
        prog = self._check_anim.get(iid, 1.0 if done else 0.0)
        prog = max(0.0, min(1.0, prog))
        if prog < 0.999:
            # 未完成：紫环（hover 整行 = 提亮 + 环内浮出 ✓ 预览）
            p.save()
            p.setOpacity(1.0 - prog)
            self._badge_open(p, bcx, bcy, BADGE_R, hovered)
            p.restore()
        if prog > 0.001:
            # 已完成：青实心 + 白勾，prog 就是那 170ms 的勾线进度
            p.save()
            p.setOpacity(prog)
            self._badge_done(p, bcx, bcy, BADGE_R, prog)
            p.restore()

        # ---- 文本 / 右侧小胶囊 / 行尾按钮 ----
        # 右边界给"铅笔 + ×"两个热区让位（编辑中的行同样留出来，换成「编辑中」胶囊）
        tx = PAD + 34
        right_edge = PANEL_W - PAD - ROW_BTN_RESERVE
        pill = None
        cpill = None
        cur = right_edge
        if is_event:
            pw = self._event_pill_w(item)
            pill = QRectF(cur - pw, y + (ROW_H - 17) / 2.0, pw, 17)
            cur = pill.x() - PILL_GAP
        if str(item.get("carried_from") or ""):
            cw = self._carried_pill_w(item)
            cpill = QRectF(cur - cw, y + (ROW_H - CARRIED_PILL_H) / 2.0,
                           cw, CARRIED_PILL_H)
            cur = cpill.x()
        text_right = (cur - 8) if (pill is not None or cpill is not None) else right_edge
        tw = max(20.0, text_right - tx)

        f_text = self._font(11)
        fm = QFontMetrics(f_text)
        shown = fm.elidedText(str(item.get("text", "")), Qt.ElideRight, int(tw))
        p.setFont(f_text)
        p.setPen(DONE_INK if done else TEXT_HI)
        p.drawText(
            QRectF(tx, y, tw, ROW_H),
            int(Qt.AlignLeft) | int(Qt.AlignVCenter),
            shown,
        )
        if done:
            # 删除线按实测宽度画，不贯穿到空白处；线比字更淡，别把字切糊
            w_txt = fm.horizontalAdvance(shown)
            p.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
            p.drawLine(
                QPointF(tx, y + ROW_H / 2.0 + 0.6),
                QPointF(tx + w_txt, y + ROW_H / 2.0 + 0.6),
            )

        if pill is not None:
            # 纯文字胶囊：小钟表图标删掉了 —— 9px 的药丸里塞图标会挤成一团，
            # "14:30 / 全天"本身就说明了这是带时间的提醒。
            label = (item.get("time") or "").strip() or "全天"
            p.setPen(QPen(QColor(251, 191, 36, 70), 1))
            p.setBrush(QColor(251, 191, 36, 24))
            p.drawRoundedRect(pill, 8.5, 8.5)
            self._txt(p, pill.x(), pill.y(), label, 9, QColor("#FCD34D"),
                      QFont.DemiBold, 0.1, width=pill.width(),
                      align=Qt.AlignHCenter, height=17, num=True)

        if cpill is not None:
            # 「↷ 顺延」：这条是从别的日期推过来的。图标 + 文字都在，不能只写两个字。
            # 已完成的行降透明度（状态已经不重要了，别抢眼）。
            ink = QColor(252, 211, 77, 235 if not done else 140)
            p.setPen(QPen(QColor(251, 191, 36, 110 if not done else 62), 1))
            p.setBrush(QColor(251, 191, 36, 12 if not done else 5))
            p.drawRoundedRect(cpill, 8.5, 8.5)
            self._carry_icon(
                p, cpill.x() + CARRIED_PAD + CARRIED_ICON_W / 2.0,
                cpill.center().y(), 9.5, ink,
            )
            self._txt(
                p, cpill.x() + CARRIED_PAD + CARRIED_ICON_W + CARRIED_GAP,
                cpill.y(), "顺延", 9, ink, QFont.DemiBold, 0.1,
                width=cpill.width() - CARRIED_PAD * 2 - CARRIED_ICON_W - CARRIED_GAP,
                height=CARRIED_PILL_H,
            )

        if editing:
            # 行尾「编辑中」胶囊：顶掉 hover 才出现的铅笔 / ×（三个东西挤在 52px 里
            # 会糊成一团）。要删正在编辑的这条：右键菜单，或先 Esc 再点 ×。
            chip_w = 42.0
            chip = QRectF(
                PANEL_W - PAD - ROW_BTN_RESERVE + (ROW_BTN_RESERVE - chip_w) / 2.0,
                y + (ROW_H - 16) / 2.0, chip_w, 16,
            )
            p.setPen(QPen(QColor(196, 181, 253, 150), 1))
            p.setBrush(QColor(167, 139, 250, 62))
            p.drawRoundedRect(chip, 8, 8)
            self._txt(p, chip.x(), chip.y(), "编辑中", 8, QColor("#EDE9FE"),
                      QFont.DemiBold, 0.2, width=chip.width(),
                      align=Qt.AlignHCenter, height=chip.height())
        elif hovered:
            cy = y + ROW_H / 2.0
            # ---- 铅笔（编辑）：紫色系 ----
            ecx = PANEL_W - PAD - ROW_BTN_W - ROW_BTN_W / 2.0
            hot_edit = part == "edit"
            if hot_edit:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(167, 139, 250, 46))
                p.drawEllipse(QPointF(ecx, cy), 9, 9)
            self._pencil(
                p, ecx, cy,
                QColor(221, 214, 254, 255) if hot_edit else QColor(255, 255, 255, 104),
            )
            # ---- ×（删除）：玫瑰色 ----
            cx = PANEL_W - PAD - ROW_BTN_W / 2.0
            hot_del = part == "del"
            if hot_del:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(251, 113, 133, 40))
                p.drawEllipse(QPointF(cx, cy), 9, 9)
            p.setPen(
                QPen(
                    QColor(251, 113, 133, 255) if hot_del else QColor(255, 255, 255, 96),
                    1.4, Qt.SolidLine, Qt.RoundCap,
                )
            )
            p.drawLine(QPointF(cx - 3.4, cy - 3.4), QPointF(cx + 3.4, cy + 3.4))
            p.drawLine(QPointF(cx + 3.4, cy - 3.4), QPointF(cx - 3.4, cy + 3.4))

    @staticmethod
    def _pencil(p: QPainter, cx: float, cy: float, color: QColor) -> None:
        """一支斜着的铅笔（1.4px 圆头线段）：笔身 + 笔尖 + 橡皮那道箍。

        局部坐标 (u 沿笔身, v 垂直笔身)，笔身 45° 斜放，整体约 12x11。
        """
        k = 0.70710678
        s = 4.6            # 半长
        t = 2.0            # 半宽

        def pt(u: float, v: float) -> QPointF:
            return QPointF(cx + (u + v) * k, cy + (v - u) * k)

        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(color, 1.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        path = QPainterPath()
        path.moveTo(pt(s, -t))
        path.lineTo(pt(-s + 2.4, -t))
        path.lineTo(pt(-s, 0.0))
        path.lineTo(pt(-s + 2.4, t))
        path.lineTo(pt(s, t))
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(pt(s - 1.9, -t), pt(s - 1.9, t))

    # ---------------------------------------------------------------- 底部输入区

    def _paint_composer(self, p: QPainter) -> None:
        comp_top = self._composer_top()
        # 顶部 hairline：把可滚动的列表和固定输入区分开
        p.setPen(QPen(QColor(255, 255, 255, 16), 1))
        p.drawLine(QPointF(PAD, comp_top), QPointF(PANEL_W - PAD, comp_top))

        input_top = comp_top + 8
        frame_w = PANEL_W - 2 * PAD - 40
        fr = QRectF(PAD, input_top, frame_w, INPUT_H)

        now = time.monotonic()
        # 编辑态下输入框必须看起来是"活的"：就算窗口没激活/离屏渲染，也按聚焦样式画
        focused = self._edit.hasFocus() or bool(self._edit_id)
        flashing = now < self._flash_until
        if flashing:
            border = QColor(251, 113, 133, 220)
            bg = QColor(251, 113, 133, 18)
        elif focused:
            # 聚焦：紫色柔光 + 亮边框
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(167, 139, 250, 22))
            p.drawRoundedRect(fr.adjusted(-3, -3, 3, 3), 14, 14)
            border = QColor(167, 139, 250, 190)
            bg = QColor(255, 255, 255, 22)
        else:
            border = QColor(255, 255, 255, 34)
            bg = QColor(255, 255, 255, 18)
        p.setPen(QPen(border, 1.2 if (focused or flashing) else 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(fr, 11, 11)

        # 右下圆按钮：新增时是紫色 +（紫→粉），编辑态换成青色 ✓（青→天蓝，和完成态一套）
        ab = self._rect_add()
        hot_add = self._hit_kind == "add"
        editing = bool(self._edit_id)
        if hot_add:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(94, 234, 212, 44) if editing
                      else QColor(167, 139, 250, 44))
            p.drawEllipse(ab.center(), 19, 19)
        agrad = QLinearGradient(ab.topLeft(), ab.bottomRight())
        if editing:
            agrad.setColorAt(0.0, QColor("#7FF0DF") if hot_add else QColor("#5EEAD4"))
            agrad.setColorAt(1.0, QColor("#7DD3FC") if hot_add else QColor("#38BDF8"))
        elif hot_add:
            agrad.setColorAt(0.0, QColor("#C4B5FD"))
            agrad.setColorAt(1.0, QColor("#F9A8D4"))
        else:
            agrad.setColorAt(0.0, QColor("#A78BFA"))
            agrad.setColorAt(1.0, QColor("#F472B6"))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(agrad))
        p.drawEllipse(ab.center(), 16, 16)
        p.setPen(QPen(QColor(255, 255, 255, 245), 1.9 if editing else 1.8,
                      Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        acx, acy = ab.center().x(), ab.center().y()
        if editing:
            # ✓ 保存
            p.drawLine(QPointF(acx - 5.2, acy + 0.2), QPointF(acx - 1.6, acy + 4.0))
            p.drawLine(QPointF(acx - 1.6, acy + 4.0), QPointF(acx + 5.4, acy - 4.2))
        else:
            p.drawLine(QPointF(acx - 5, acy), QPointF(acx + 5, acy))
            p.drawLine(QPointF(acx, acy - 5), QPointF(acx, acy + 5))

        # 模式切换：待办 / 提醒
        mode_top = comp_top + 48
        for i, (key, label) in enumerate((("todo", "待办"), ("event", "提醒"))):
            r = self._rect_mode(i)
            selected = self._mode == key
            hovered = self._hit_kind == "mode" and self._hit_data == key
            accent = PURPLE if key == "todo" else AMBER
            if selected:
                p.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(),
                                     200 if hovered else 160), 1))
                p.setBrush(QColor(accent.red(), accent.green(), accent.blue(),
                                 78 if hovered else 60))
                fg = QColor("#DDD6FE") if key == "todo" else QColor("#FDE68A")
            else:
                p.setPen(QPen(QColor(255, 255, 255, 64 if hovered else 44), 1))
                p.setBrush(QColor(255, 255, 255, 26 if hovered else 14))
                fg = QColor(255, 255, 255, 176 if hovered else 150)
            p.drawRoundedRect(r, 10, 10)
            self._txt(p, r.x(), r.y(), label, 9, fg,
                      QFont.DemiBold if selected else QFont.Normal, 0.2,
                      width=r.width(), align=Qt.AlignHCenter, height=r.height())

        if self._mode == "event":
            self._txt(p, 190, mode_top, "留空 = 当天提醒", 8.5,
                      QColor(255, 255, 255, 140), QFont.Normal, 0.2,
                      width=140, height=20)

        # 最底一行：左侧提示（错误 > 复制反馈 > 编辑提示 > 默认），右侧「复制本周 / 复制该周」药丸
        hint_top = self._hint_top()
        cr = self._rect_copy_week()
        hint_w = max(80.0, cr.x() - PAD - 8)
        if self._err_text:
            self._txt(p, PAD, hint_top, self._err_text, 8.5, ROSE, QFont.Medium,
                      0.2, width=hint_w, height=12)
        elif self._note_text:
            self._txt(p, PAD, hint_top, self._note_text, 8.5, self._note_color,
                      QFont.Medium, 0.15, width=hint_w, height=12)
        elif self._edit_id:
            # 编辑态提示：按可用宽度逐级收短，绝不顶到右侧「复制本周/复制该周」上
            msg = "正在编辑 · 回车保存 · Esc 取消"
            if self._text_w(msg, 8.5, spacing=0.15) > hint_w:
                msg = "正在编辑 · 回车保存"
            if self._text_w(msg, 8.5, spacing=0.15) > hint_w:
                msg = "正在编辑"
            self._txt(p, PAD, hint_top, msg, 8.5, QColor(196, 181, 253, 215),
                      QFont.Medium, 0.15, width=hint_w, height=12)
        else:
            self._txt(p, PAD, hint_top, "回车添加 · 点文字打勾 · 右键更多", 8.5,
                      HINT, QFont.Normal, 0.15, width=hint_w, height=12)

        hot_copy = self._hit_kind == "copy_week"
        p.setPen(QPen(QColor(255, 255, 255, 90 if hot_copy else 44), 1))
        p.setBrush(QColor(255, 255, 255, 28 if hot_copy else 14))
        p.drawRoundedRect(cr, 9, 9)
        mon, sun = todo.week_bounds(self._day)
        in_this_week = mon <= todo.today_str() <= sun
        self._txt(
            p, cr.x(), cr.y(), "复制本周" if in_this_week else "复制该周", 8.5,
            QColor(255, 255, 255, 210 if hot_copy else 150), QFont.DemiBold,
            0.15, width=cr.width(), align=Qt.AlignHCenter, height=cr.height(),
        )
