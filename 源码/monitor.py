# -*- coding: utf-8 -*-
"""桌面侧边小组件：CPU / 内存 / 磁盘 / 网络监控 + 智能加速 + 护眼。

交互：
  · 贴在屏幕侧边，平时只露出一条细指示条，鼠标悬停展开为完整面板
  · 右键菜单可切换贴边方向、不透明度、刷新率、智能加速、开机自启
  · 底部两个按钮：一键加速（手动）、护眼（色温滤镜开关）
"""
from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from collections import deque

import eyecare
import memtrend
import ports
import todo
from eventtoast import EventToastStack
from eyecare import (
    REMIND_H,
    EyeCareOverlay,
    EyeCarePanel,
    RestReminder,
    circadian_kelvin,
    restore_gamma,
    white_at,
)

from PySide6.QtCore import (
    QPoint,
    QPointF,
    QRectF,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from booster import Booster
from portpanel import PANEL_W as PORT_W
from portpanel import PortPanel
from ports import warmup as ports_warmup
from ports import summary as ports_summary
from porteve import PortWatcher
from proctop import ProcTopPanel
from sensors import Sampler, human_bytes, human_speed, human_uptime
from todopanel import TodoPanel
from toast import TOAST_H, BoostToast, human_amount

# ---------------------------------------------------------------- 路径与配置

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
    _portable = True
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    _portable = True


def _config_path() -> str:
    primary = os.path.join(APP_DIR, "config.json")
    if os.path.exists(primary):
        return primary
    # 探测目录是否可写，但不残留空文件
    try:
        probe = os.path.join(APP_DIR, ".wb_write_test")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("")
        os.remove(probe)
        return primary
    except OSError:
        base = os.path.join(
            os.environ.get("APPDATA", os.path.expanduser("~")), "DeskMonitor"
        )
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, "config.json")


CONFIG_PATH = _config_path()
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_KEY = "DeskMonitorWidget"

# ---------------------------------------------------------------- 版式

CARD_W = 320
SIDE = 18
RADIUS = 22
PAD = 20

STRIP_W = 16
STRIP_H = 132

HEADER_Y = 16
# 圆环整体比之前高了 5px。环外侧多了一圈「30 秒前」的细弧，外径 55.5，
# 而环心到说明文字顶部只有 52 —— 不下移就会把细弧的底边切进"12 线程"那行字里。
RING_CY = 93
RING_R = 46
RING_THICK = 8
CAPTION_TOP = 150
# 曲线顶边离趋势文字只有 3px 时，网速一顶到满量程，线的抗锯齿边就贴到"120 秒"的
# 字脚上（实测满量程时曲线墨迹到 175、趋势文字墨迹到 173）。所以曲线整体下移 3px。
CHART_TOP = 179
CHART_H = 44
# 磁盘行由曲线底边反推，不写字面量：这两个常量以前各写一份数，改 CHART_TOP 就得
# 记着手动同步 DISK_TOP，漏一次整块下半版就会跟曲线叠上。10 是曲线底到磁盘行的留白。
DISK_TOP = CHART_TOP + CHART_H + 10
DISK_BLOCK_H = 28                 # 磁盘压成一行：所有分区横向平分，不再一盘一行
DISK_GAP = 24                     # 磁盘组间距（放不下会压缩，下限 8）
SVC_H = 34                      # 端口与服务入口行
TODO_H = 34                     # 每日待办入口行
GPU_H = 36                      # 显卡行：型号 / 温度 · 利用率 / 显存条
ACTION_H = 34
FOOTER_H = 14                     # 单行：运行时长 + 电量（网速已挪到曲线右端）
BOTTOM_PAD = 12

CPU_C1 = QColor("#38BDF8")
CPU_C2 = QColor("#6366F1")
MEM_C1 = QColor("#C084FC")
MEM_C2 = QColor("#F472B6")
DISK_C1 = QColor("#2DD4BF")
DISK_C2 = QColor("#38BDF8")
GPU_C1 = QColor("#FBBF24")          # 显存条：琥珀 → 橙，和磁盘的青蓝、内存的紫粉分开
GPU_C2 = QColor("#FB923C")
WARM = QColor("#FBBF24")

TEXT_HI = QColor(255, 255, 255, 240)
TEXT_MID = QColor(255, 255, 255, 176)
TEXT_LOW = QColor(255, 255, 255, 132)
TEXT_DIM = QColor(255, 255, 255, 96)

# ---------------------------------------------------------------- 时间窗
#
# 曲线和环趋势都以「秒」为准，不再按帧数写死。采样间隔是可调的（0.5 / 1 / 2 秒），
# 按帧数算窗口会随间隔一起缩水 —— 0.5 秒采样时"30 秒"其实只有 15.5 秒，
# 标签上的秒数直接变成假话。这里把秒数定死，帧数一律由间隔换算。
TREND_SECONDS = 120.0             # 环趋势回看窗口：两分钟，才看得出"在慢慢爬"
CHART_SECONDS = 60.0              # 曲线时间跨度
CHART_MAX_POINTS = 90             # 曲线最多画几个点，再多就等间隔抽样
TREND_MIN_CPU = 0.5               # CPU 变化小于 0.5 个百分点算"稳定"
TREND_MIN_MEM = 0.05 * 1024 ** 3  # 内存变化小于 50MB 算"稳定"


def _hist_maxlen(interval: float) -> int:
    """覆盖最长那条时间窗需要多少个采样点。

    多留 2 个点：趋势要取"窗口边界"那个点，边界按秒换算出来的下标可能正好
    等于长度，不 reserve 就会退化成"拿最新值跟自己比"，那一行永远显示稳定。
    """
    span = max(TREND_SECONDS, CHART_SECONDS)
    return max(8, int(round(span / max(interval, 0.2))) + 2)


def _lookback(seen: int, interval: float) -> int:
    """趋势窗口对应的负索引。

    `seen` 是**已经采到的真实样本数**，不是队列长度：三个队列都用 0.0 垫底，
    长度从一开始就是满的，直接拿长度算窗口会去跟垫底的 0 比 —— 结果就是
    开机后头整整两分钟趋势行一片空白，这次实测里那"1 次空白"就是它。
    窗口最多退到见过的最老那个样本，标签上的秒数因此始终是真实跨度。
    """
    back = int(round(TREND_SECONDS / max(interval, 0.2)))
    return max(2, min(max(seen, 2), back))

# 自动加速的内存触发线。以前是 config 里的 boost_threshold，但界面上从来没有
# 入口（要调只能手改 JSON），实测也没人调过 —— 死配置比写在代码里更糟，写死。
AUTO_BOOST_MEM = 85

DEFAULT_CONFIG = {
    "x": None,
    "y": None,
    "opacity": 1.0,
    "interval": 1.0,
    "collapse_delay": 0.4,
    "always_on_top": True,
    "docked": True,
    "side": "right",
    "dock_cy": None,
    "autostart": False,
    "auto_boost": True,
    "eye_on": False,
    "eye_kelvin": 3400,
    "eye_strength": 1.0,
    "eye_tint": [249, 240, 224],
    "eye_dim": 0.0,
    "eye_preset": 1,
    "eye_smart": True,
    "eye_night": False,
    "rest_on": True,
    "rest_minutes": 45,
    # [[端口, 名称], ...]，顺序就是看板「常用服务」的显示顺序；None = 用出厂 8 个
    "focus_ports": None,
    # 托盘气泡提醒：磁盘将满、关注端口掉线
    "alert_disk": True,
    "alert_port": True,
    # 右下角事件卡：端口启动 / 外部电脑连入（掉线用上面的 alert_port）
    "notify_up": True,
    "notify_ext": True,
}


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def human_traffic(num: float) -> str:
    """累计流量用紧凑写法：1.2G / 8.4G / 138.7G。

    `human_bytes` 给的是 "12.4 GB"，带空格、单位全拼 —— 曲线右端那条读数带
    只有 74px 宽，还要把上行下行两个数并排写进去，全拼形态直接溢出。
    """
    for unit, scale in (("T", 1024 ** 4), ("G", 1024 ** 3), ("M", 1024 ** 2), ("K", 1024)):
        if abs(num) >= scale:
            return f"{num / scale:.1f}{unit}"
    return f"{num:.0f}"


# ---------------------------------------------------------------- 用眼计时
#
# 两个阈值决定了「30 分钟提醒」实际多久来一次：
#   REST_IDLE_MAX：停手超过这么久就算「此刻没在看」，这一段时间不计入
#                   —— 当初定 4 秒，读文档/看视频时手不动，大量时间被白白跳过
#   REST_AWAY    ：离开超过这么久视为已经休息过，连续用眼时长清零重算
REST_IDLE_MAX = 20.0
REST_AWAY = 120.0


def _pick_font(candidates: list[str], fallback: str = "Segoe UI") -> str:
    families = set(QFontDatabase.families())
    for name in candidates:
        if name in families:
            return name
    return fallback


def _rounded(rect: QRectF, radii: tuple[float, float, float, float]) -> QPainterPath:
    """支持四角不同半径的圆角矩形。radii = (左上, 右上, 右下, 左下)"""
    tl, tr, br, bl = (max(0.0, r) for r in radii)
    path = QPainterPath()
    path.moveTo(rect.left() + tl, rect.top())
    path.lineTo(rect.right() - tr, rect.top())
    if tr:
        path.arcTo(QRectF(rect.right() - 2 * tr, rect.top(), 2 * tr, 2 * tr), 90, -90)
    else:
        path.lineTo(rect.right(), rect.top())
    path.lineTo(rect.right(), rect.bottom() - br)
    if br:
        path.arcTo(
            QRectF(rect.right() - 2 * br, rect.bottom() - 2 * br, 2 * br, 2 * br), 0, -90
        )
    else:
        path.lineTo(rect.right(), rect.bottom())
    path.lineTo(rect.left() + bl, rect.bottom())
    if bl:
        path.arcTo(QRectF(rect.left(), rect.bottom() - 2 * bl, 2 * bl, 2 * bl), 270, -90)
    else:
        path.lineTo(rect.left(), rect.bottom())
    path.lineTo(rect.left(), rect.top() + tl)
    if tl:
        path.arcTo(QRectF(rect.left(), rect.top(), 2 * tl, 2 * tl), 180, -90)
    else:
        path.lineTo(rect.left(), rect.top())
    path.closeSubpath()
    return path


# ---------------------------------------------------------------- 采样线程

PORT_SUMMARY_EVERY = 4.0    # 主面板那行服务状态多久刷一次（秒）
# 端口掉线要等多久才提醒（避开热重载）现在归 porteve.GRACE_DOWN 管
DISK_WARN = 85.0            # 磁盘占用到这里变橙
DISK_DANGER = 92.0          # 到这里变红 + 提醒一次
MEM_LOW = 8.0               # 可用内存低于这个比例提醒一次
MEM_LOW_RESET = 12.0        # 回到这个比例以上才允许再提醒（防止在阈值上反复弹）


class Poller(QThread):
    sampled = Signal(object)

    def __init__(self, interval: float = 1.0) -> None:
        super().__init__()
        self.interval = interval
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # noqa: D401
        sampler = Sampler()
        warmed = False
        last_port = 0.0
        while not self._stop.is_set():
            started = time.perf_counter()
            try:
                snap = sampler.sample()
                if not warmed:
                    # 首次枚举端口要加载 iphlpapi（实测 700ms）。放在这个线程里
                    # 摸一次，下一次采样就带上结果，主面板不会卡第一帧。
                    ports_warmup()
                    warmed = True
                    last_port = time.monotonic()
                elif time.monotonic() - last_port >= PORT_SUMMARY_EVERY:
                    last_port = time.monotonic()
                    snap["port_sum"] = ports_summary()
                self.sampled.emit(snap)
            except Exception as exc:
                self.sampled.emit({"error": str(exc)})
            elapsed = time.perf_counter() - started
            self._stop.wait(max(self.interval - elapsed, 0.05))


# ---------------------------------------------------------------- 缓动

def _bezier(x1: float, y1: float, x2: float, y2: float):
    """CSS 风格 cubic-bezier 缓动函数。"""

    def solve(t: float) -> float:
        # 牛顿迭代求 x(u) = t 的 u，再取 y(u)
        u = t
        for _ in range(6):
            x = _bx(u, x1, x2)
            dx = _bdx(u, x1, x2)
            if abs(dx) < 1e-6:
                break
            u -= (x - t) / dx
            u = max(0.0, min(1.0, u))
        return _by(u, y1, y2)

    return solve


def _bx(u: float, x1: float, x2: float) -> float:
    return 3 * (1 - u) ** 2 * u * x1 + 3 * (1 - u) * u * u * x2 + u**3


def _bdx(u: float, x1: float, x2: float) -> float:
    return (
        3 * (1 - u) ** 2 * x1
        + 6 * (1 - u) * u * (x2 - x1)
        + 3 * u * u * (1 - x2)
    )


def _by(u: float, y1: float, y2: float) -> float:
    return 3 * (1 - u) ** 2 * u * y1 + 3 * (1 - u) * u * u * y2 + u**3


EASE_REVEAL = _bezier(0.30, 0.22, 0.14, 1.0)    # 展开：起步就有速度，尾部长时间缓停
EASE_TUCK = _bezier(0.30, 0.12, 0.32, 1.0)      # 收起：立刻就走，不拖泥带水
REVEAL_MS = 0.36
TUCK_MS = 0.25


def _smoothstep(t: float) -> float:
    t = _clamp(t, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


# ---------------------------------------------------------------- 主界面


class MonitorWidget(QWidget):
    def __init__(self, sampler_enabled: bool = True) -> None:
        super().__init__()
        self.cfg = self._load_config()
        # 预载待办缓存：之后 paintEvent 里的 todo.summary() 只读内存，不把
        # 磁盘 IO 带进 16ms 一次的绘制循环（读失败/无文件都会当空数据）
        try:
            todo.load()
        except Exception:
            pass
        self.font_ui = _pick_font(["Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI"])
        self.font_num = _pick_font(["Segoe UI Variable Display", "Segoe UI", "Microsoft YaHei UI"])

        self._disk_n = 3
        self.card_h = self._metrics(3)["card_h"]

        self.setWindowTitle("系统监控")
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setWindowIcon(self._make_icon())

        self.target: dict = {
            "cpu": 0.0,
            "mem_percent": 0.0,
            "disks": [],
            "gpu": None,
            "net_up": 0.0,
            "net_down": 0.0,
            # 开机以来的累计收发字节。老版本快照里没有这两个字段，先垫 0，
            # 免得曲线那边要到处写 getattr / try。
            "net_total_up": 0.0,
            "net_total_down": 0.0,
            "disk_read_bps": 0.0,
            "disk_write_bps": 0.0,
            "freq_mhz": 0.0,
            "threads": 0,
            "mem_used": 0,
            "mem_total": 1,
            "uptime": 0.0,
        }
        self.shown = {"cpu": 0.0, "mem": 0.0, "disk": [], "up": 0.0, "down": 0.0}
        # 长度按「秒」换算，不按帧数写死：0.5 秒采样要 240 个点才够两分钟，
        # 写死 62 个点的话窗口只有 31 秒，趋势那行也就没了意义。
        n_hist = _hist_maxlen(float(self.cfg.get("interval", 1.0)))
        self.history: deque[float] = deque([0.0] * n_hist, maxlen=n_hist)
        # 三个序列各存一种语义，不能合并：history 必须是纯 CPU 百分比
        # （自动加速靠它判断"CPU 是否持续顶满"），环的趋势要两分钟前的内存占用，
        # 曲线要的是网络上下行。混在一起就得靠下标猜，早晚错一次。
        self.mem_hist: deque[float] = deque([0.0] * n_hist, maxlen=n_hist)
        self.net_hist: deque[tuple[float, float]] = deque(
            [(0.0, 0.0)] * n_hist, maxlen=n_hist
        )
        self._samples = 0              # 已采到的真实样本数（垫底的 0 不算）
        # 本次运行以来的峰值，只活在内存里：进程重启就重来。
        # 落盘没有意义 —— 跨越一次重启的"历史最高"和现在的机器状态没关系了。
        self._peak_cpu = 0.0
        self._peak_mem = 0.0
        self._net_scale = 0.0          # 网络曲线的纵轴量程（字节/秒），带缓降
        self.phase = 0.0
        self._clock = 0.0
        self._drag_offset: QPoint | None = None
        self._dragging = False          # 正在拖动中（含贴边时）
        self._press_gpos: QPoint | None = None
        self._drag_moved = False        # 位移超过阈值才算拖动，避免手抖误拖
        self._hover = False
        self._hover_btn: str | None = None
        self._menu_open = False
        self._intro = False       # 首次启动的"自我介绍"期间不自动收起

        self._booster: Booster | None = None
        self._boost_running = False
        self._boost_ratio = 0.0
        self._boost_label = ""
        self._last_boost_ts = time.monotonic()  # 启动后 5 分钟内不自动加速，避开开机高峰
        self._boost_started = 0.0
        self._boost_auto = False
        self._boost_trigger = (0.0, 0.0)
        self._toast: dict | None = None

        self.eye = EyeCareOverlay()
        self.eye_panel: EyeCarePanel | None = None
        self.reminder: RestReminder | None = None
        self.boost_toast: BoostToast | None = None
        self.port_panel: PortPanel | None = None
        self.todo_panel: TodoPanel | None = None
        self.proc_panel: ProcTopPanel | None = None
        self.port_sum: dict | None = None      # {"running", "total", "focus_up"}，驱动服务行
        # 端口事件：后台线程算差集，右下角弹卡（启动 / 断开 / 外部连入）
        self.port_watcher: PortWatcher | None = None
        self.event_toasts: EventToastStack | None = None
        # 提醒用：已经报过的磁盘
        self._disk_alerted: set[str] = set()
        self._mem_alerted = False          # 内存过低只报一次，回落才复位
        self._tray_tip = ""
        self._rest_seconds = 0.0
        self._rest_last = time.monotonic()
        self._rest_snooze_until = 0.0
        self._idle_cache = (0.0, 0.0)
        self._eye_saved_kelvin: int | None = None

        # 展开/收起：自己驱动，逐帧插值，避免尺寸动画的突跳
        self._spread = 0.0          # 0 = 收起，1 = 展开
        self._spread_from = 0.0
        self._spread_to = 0.0
        self._spread_t0 = 0.0
        self._spread_dur = 0.42
        self._spread_ease = EASE_REVEAL
        self._full_h = self.card_h + 2 * SIDE
        self._bg_cache: QPixmap | None = None
        self._bg_key = None
        self._collapse_timer = QTimer(self)
        self._collapse_timer.setSingleShot(True)
        self._collapse_timer.timeout.connect(self._collapse_now)
        self._expand_timer = QTimer(self)
        self._expand_timer.setSingleShot(True)
        self._expand_timer.timeout.connect(self._expand_now)
        # 兜底：每 130ms 校一次光标归属，防止漏事件导致卡在展开态
        self._watch_timer = QTimer(self)
        self._watch_timer.setInterval(130)
        self._watch_timer.timeout.connect(self._watch_hover)
        self._watch_timer.start()

        self._build_menu()
        self.setWindowOpacity(self.cfg.get("opacity", 1.0))
        self._apply_mode(initial=True)
        if self.cfg.get("eye_on"):
            self._apply_eye()

        # 护眼看门狗。显卡色温表是全局状态，谁都能改：切用户、锁屏恢复、
        # 显卡驱动重置、某些全屏切换、以及系统自己的显示设置，都可能把它
        # 刷回线性。这时屏幕突然变回原色，而开关还亮着 —— 用户看到的就是
        # "护眼自己关了"。每 2 秒核一次，被刷掉就补写回去。
        self._eye_watch = QTimer(self)
        self._eye_watch.setInterval(2000)
        self._eye_watch.timeout.connect(self._watch_eye_ramp)
        self._eye_watch.start()

        self.tray = QSystemTrayIcon(self._make_icon(), self)
        self.tray.setToolTip("系统监控")
        self.tray.setContextMenu(self._tray_menu)
        self.tray.activated.connect(self._on_tray)
        self.tray.show()

        self.poller: Poller | None = None
        # 每日待办：20 秒巡一次「昨天没做完」与「今天到点的事件」。
        # 只挂在一个定时器上，别在 paint 里做 —— 提醒是副作用，绘制必须纯。
        self._todo_timer = QTimer(self)
        self._todo_timer.setInterval(20000)
        self._todo_timer.timeout.connect(self._check_todos)
        if sampler_enabled:
            self._start_polling()
            self._start_port_watch()
            self._todo_timer.start()
            # 等 UI 起来再巡第一遍：启动同时弹卡会和首次展开动画打架
            QTimer.singleShot(2000, self._check_todos)

        self.anim = QTimer(self)
        self.anim.timeout.connect(self._tick)
        self.anim.start(16)
        self._last_tick = time.perf_counter()

    # ------------------------------------------------------------ 配置

    @staticmethod
    def _load_config() -> dict:
        cfg = dict(DEFAULT_CONFIG)
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
                cfg.update(json.load(fh))
        except (OSError, ValueError):
            pass
        # 关注端口是全局的，跟着配置一起恢复；没存过就用出厂那 8 个
        ports.set_focus(cfg.get("focus_ports") or ports.DEFAULT_FOCUS)
        # 老配置里可能还留着 boost_threshold（阈值已收进代码常量），
        # 不丢掉的话下次保存又会原样写回去，配置只会越来越脏
        cfg.pop("boost_threshold", None)
        return cfg

    def _save_config(self) -> None:
        try:
            # 只在关注列表真的被改过时才写回。以前是无条件拿内存里的 ports.FOCUS
            # 覆盖，于是「关掉护眼」「点一下自启」这种跟端口无关的保存，也会把
            # 磁盘上刚被手改过的 focus_ports 冲回去 —— 实测吃掉了 8848（Nacos），
            # 而且事后找不到是谁删的。
            cur = [list(p) for p in ports.FOCUS]
            if cur != self.cfg.get("focus_ports"):
                self.cfg["focus_ports"] = cur
            with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
                json.dump(self.cfg, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass

    # ------------------------------------------------------------ 版式

    DISK_COLS_MAX = 6

    def _rows_cap(self) -> int:
        """一行最多放几个分区。

        以前按屏幕高度反算能放几行；磁盘压成一行之后高度不再是约束，
        约束换成了宽度：280px 的可画区里每格要塞下 "C:" 和 "92%"，
        6 格正好 46px 一格，7 格就开始互相啃字。
        """
        return self.DISK_COLS_MAX

    def _gpu(self) -> dict:
        """当前显卡数据。没有独显、探针没起来、或只拿到空结构，都返回空 dict。

        返回空时整行不画、也不占位 —— 核显机器不会平白多出一块空白。
        """
        target = getattr(self, "target", None) or {}
        gpu = target.get("gpu") or {}
        return gpu if gpu.get("name") else {}

    def _metrics(self, n_disks: int) -> dict:
        n = max(1, min(self._rows_cap(), n_disks))
        # 磁盘只有一行，高度和分区数无关 —— 4 个盘和 6 个盘一样高，
        # 卡片不会因为插了块新硬盘就突然长高一截。
        disks_bottom = DISK_TOP + DISK_BLOCK_H
        # 显卡行插在磁盘和「端口与服务」之间。没有显卡时 svc_top 仍落在 disks_bottom+10，
        # 和加这行之前一模一样 —— 布局不能因为一个可选行就整体漂移。
        gpu_on = bool(self._gpu())
        gpu_top = disks_bottom + 8
        gpu_h = GPU_H if gpu_on else 0
        svc_top = gpu_top + gpu_h + (10 if gpu_on else 2)
        todo_top = svc_top + SVC_H + 8
        actions_top = todo_top + TODO_H + 10
        footer_top = actions_top + ACTION_H + 10
        return {
            "n": n,
            "disks_bottom": disks_bottom,
            "gpu_top": gpu_top,
            "gpu_h": gpu_h,
            "svc_top": svc_top,
            "todo_top": todo_top,
            "actions_top": actions_top,
            "footer_top": footer_top,
            "card_h": footer_top + FOOTER_H + BOTTOM_PAD,
        }

    def _card_radii(self) -> tuple[float, float, float, float]:
        if not self.cfg.get("docked"):
            return (RADIUS, RADIUS, RADIUS, RADIUS)
        if self.cfg.get("side") == "left":
            return (0.0, RADIUS, RADIUS, 0.0)
        return (RADIUS, 0.0, 0.0, RADIUS)

    def _is_docked(self) -> bool:
        """当前是否按贴边形态绘制。拖动中一律按自由形态：两侧都有阴影、卡片居中，
        拖到屏幕中间时不会出现"一边有阴影一边没有"的怪样子。"""
        return bool(self.cfg.get("docked")) and not self._dragging

    def _card_rect(self) -> QRectF:
        return QRectF(0, 0, CARD_W, self.card_h)

    def _card_origin(self) -> QPointF:
        """卡片左上角在窗口内的位置。

        贴边时窗口 = 「卡片可见部分 + 侧边阴影留白」，卡片靠屏幕那一侧对齐：
        右侧贴边窗口左边缘是阴影，卡片固定在 x=SIDE；左侧贴边反过来。
        """
        w, h = self.width(), self.height()
        if self._is_docked() and self.cfg.get("side") == "left":
            x = float(w - SIDE - CARD_W)
        else:
            x = float(SIDE)
        return QPointF(x, (h - self.card_h) / 2.0)

    def _screen_geo(self):
        screen = QGuiApplication.screenAt(self.geometry().center())
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        return screen.availableGeometry()

    def _apply_mode(self, initial: bool = False) -> None:
        flags = Qt.FramelessWindowHint | Qt.Tool | Qt.NoDropShadowWindowHint
        if self.cfg.get("always_on_top"):
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self._full_h = self.card_h + 2 * SIDE
        if self.cfg.get("docked"):
            self._spread = 1.0
            self._spread_to = 1.0
            self._anim_geo()
            self.show()
            if initial:
                self._intro = True
                QTimer.singleShot(4200, self._intro_end)
            else:
                self._collapse_timer.start(1600)
        else:
            self._spread = 1.0
            self._spread_to = 1.0
            self._anim_geo()
            self.show()

    # ------------------------------------------------------------ 展开 / 收起

    def _start_spread(self, to: float, dur: float, ease) -> None:
        self._spread_from = self._spread
        self._spread_to = to
        self._spread_t0 = time.perf_counter()
        self._spread_dur = max(dur, 0.06)
        self._spread_ease = ease
        # 高度立即就位：细条与卡片都是垂直居中，视觉上看不出跳变
        self._full_h = self.card_h + 2 * SIDE
        self._anim_geo()

    def _anim_geo(self) -> None:
        """按当前 _spread 计算窗口矩形（宽度揭示 + 高度一次到位）。"""
        if self._dragging:
            return  # 拖动中位置由鼠标决定，任何自动排版都会"抢方向"
        if not self.cfg.get("docked"):
            x = self.cfg.get("x")
            y = self.cfg.get("y")
            geo = self._screen_geo()
            if not isinstance(x, int) or not isinstance(y, int):
                x = geo.x() + geo.width() - CARD_W - SIDE - 12
                y = geo.y() + max(40, int(geo.height() * 0.16))
            # 至少保证卡片本体留在屏幕内（拖动甩太远也不会找不回来）
            x = max(geo.x() - SIDE, min(x, geo.right() + 1 - CARD_W - SIDE))
            y = max(geo.y() - SIDE, min(y, geo.bottom() + 1 - self.card_h - SIDE))
            self.setGeometry(x, y, CARD_W + 2 * SIDE, self._full_h)
            return

        geo = self._screen_geo()
        s = _clamp(self._spread, 0.0, 1.0)
        if s <= 0.0016:
            w, h = STRIP_W, STRIP_H
        else:
            # 卡片整体从侧边滑出：露在屏幕上的宽度 = 卡片宽 × 进度。
            # 窗口只比露出部分多一条阴影留白，卡片始终贴住屏幕那一侧，
            # 内容是跟着卡片一起移动的，而不是被窗口边缘"切开"。
            w = SIDE + int(round(CARD_W * s))
            h = self._full_h
        # 垂直位置：拖动过的记住卡片中心，没拖过就居中。细条与卡片共用同一中心，
        # 这样展开/收起只做宽度变化，不会上下跳。
        cy = self.cfg.get("dock_cy")
        if isinstance(cy, int):
            y = int(round(cy - h / 2.0))
            y = max(geo.y() + 6, min(y, geo.y() + geo.height() - h - 6))
        else:
            y = geo.y() + (geo.height() - h) // 2
        x = geo.x() if self.cfg.get("side") == "left" else geo.x() + geo.width() - w
        self.setGeometry(x, y, w, h)

    def _expand_now(self) -> None:
        if not self.cfg.get("docked") or self._spread_to == 1.0:
            return
        if self._drag_offset is not None:
            return
        if not self._hover and not self._under_cursor():
            return
        self._collapse_timer.stop()
        self._start_spread(1.0, REVEAL_MS, EASE_REVEAL)

    def _expand(self) -> None:
        if not self.cfg.get("docked") or self._spread_to == 1.0:
            return
        # 悬停意图判定：停留 70ms 才展开，路过不误触
        self._expand_timer.start(70)

    def _collapse_delay_ms(self) -> int:
        """「离开后多久收起」，右键 → 外观 → 离开后收起 里可改，0 = 立即。"""
        try:
            sec = float(self.cfg.get("collapse_delay", 0.4))
        except (TypeError, ValueError):
            sec = 0.4
        return max(0, int(round(sec * 1000)))

    def _collapse_after(self, ms: int | None = None) -> None:
        """按用户设定的延迟收起；ms 给定时用它（内部重试用）。"""
        if not self.cfg.get("docked") or self._spread_to == 0.0:
            return
        delay = self._collapse_delay_ms() if ms is None else ms
        self._collapse_timer.stop()
        if delay <= 0:
            self._collapse_now()
        else:
            self._collapse_timer.start(delay)

    def _collapse_later(self) -> None:
        self._collapse_after()

    def _under_cursor(self) -> bool:
        """光标是否停留在组件上。

        注意：本窗口是逐像素半透明的 layered window，WindowFromPoint 遇到全透明
        像素会直接跳过、把命中让给下层窗口，用它判断会时灵时不灵。这里只用几何
        判定——窗口几何就是当前可见范围（收起时只有细条那么宽），足够准确。
        """
        return self.frameGeometry().contains(QCursor.pos())

    def _over_popup(self) -> bool:
        """光标是否停在主卡片或它弹出的浮窗上。

        看板、护眼面板都是从卡片里打开的，和卡片是"一套"。光标移到浮窗上时
        不能把卡片收走，否则窗口一缩，用户正在看的东西就跟着消失了。
        """
        if self._under_cursor():
            return True
        for panel in (self.port_panel, self.eye_panel, self.proc_panel, self.todo_panel):
            if panel is not None and panel.isVisible():
                try:
                    if panel.hovered():
                        return True
                except Exception:
                    pass
        return False

    def _intro_end(self) -> None:
        self._intro = False
        self._collapse_now()

    def _collapse_now(self) -> None:
        if not self.cfg.get("docked") or self._spread_to == 0.0:
            return
        if self._drag_offset is not None:
            return
        if self._intro:
            return
        if self._menu_open or self._hover_btn or self._boost_running:
            # 暂时不能收起（菜单/按钮交互中），过一会儿再试，别让状态卡死
            self._collapse_timer.start(420)
            return
        if self.eye_panel is not None and self.eye_panel.isVisible():
            return
        # 尺寸动画会让系统误发 leave 事件，这里复核光标是否真的离开了（卡片或浮窗）
        if self._over_popup():
            self._hover = True
            return
        self._hover = False
        # 卡片要收了，看板跟着一起收：只留看板孤零零贴在屏幕中间更怪
        if self.port_panel is not None and self.port_panel.isVisible():
            self.port_panel.dismiss()
        if self.proc_panel is not None and self.proc_panel.isVisible():
            self.proc_panel.dismiss()
        if self.todo_panel is not None and self.todo_panel.isVisible():
            self.todo_panel.dismiss()
        self._start_spread(0.0, TUCK_MS, EASE_TUCK)

    def _watch_hover(self) -> None:
        """兜底轮询：偶尔收不到 enter/leave（如被别的窗口挡住、程序化移动光标、
        或动画中途丢事件）时，靠这里纠正状态，保证展开/收起始终跟手。"""
        if not self.cfg.get("docked") or self._menu_open or self._boost_running:
            return
        if self._intro or self._drag_offset is not None:
            return
        if self.eye_panel is not None and self.eye_panel.isVisible():
            return
        if self._over_popup():
            self._hover = True
            self._collapse_timer.stop()
            # 只有光标真的落在卡片上才主动展开；停在看板上不该把卡片拉出来
            if (
                self._under_cursor()
                and self._spread_to == 0.0
                and not self._expand_timer.isActive()
            ):
                self._expand_timer.start(70)
            return
        self._hover = False
        if self._hover_btn is not None:
            self._hover_btn = None
            self.setCursor(Qt.ArrowCursor)
            self.update()
        if self._spread_to == 1.0 and not self._collapse_timer.isActive():
            self._collapse_after()

    # ------------------------------------------------------------ 图标

    def _make_icon(self) -> QIcon:
        pm = QPixmap(256, 256)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        bg = QLinearGradient(0, 0, 0, 256)
        bg.setColorAt(0, QColor(38, 44, 58))
        bg.setColorAt(1, QColor(14, 17, 23))
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(8, 8, 240, 240), 60, 60)
        rect = QRectF(56, 56, 144, 144)
        p.setPen(QPen(QColor(255, 255, 255, 34), 18, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(rect, 0, 360 * 16)
        grad = QLinearGradient(56, 56, 200, 200)
        grad.setColorAt(0, CPU_C1)
        grad.setColorAt(1, CPU_C2)
        p.setPen(QPen(grad, 18, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(rect, 90 * 16, -int(360 * 16 * 0.72))
        p.end()
        return QIcon(pm)

    # ------------------------------------------------------------ 菜单

    def _qss(self) -> str:
        return """
        QMenu {
            background-color: #1b1f27;
            color: #e7edf6;
            border: 1px solid rgba(255,255,255,0.10);
            border-radius: 10px;
            padding: 6px;
            font-size: 12px;
        }
        QMenu::item { padding: 6px 26px 6px 12px; border-radius: 6px; }
        QMenu::item:selected { background: rgba(56,189,248,0.22); }
        QMenu::item:disabled { color: rgba(255,255,255,0.35); }
        QMenu::separator { height: 1px; background: rgba(255,255,255,0.08); margin: 5px 8px; }
        """

    def _build_menu(self) -> None:
        qss = self._qss()
        self.menu = QMenu(self)
        self.menu.setWindowFlags(self.menu.windowFlags() | Qt.FramelessWindowHint)
        self.menu.setAttribute(Qt.WA_TranslucentBackground, True)
        self.menu.setStyleSheet(qss)
        self.menu.aboutToShow.connect(self._sync_menu)

        title = self.menu.addAction("系统监控 · 实时")
        title.setEnabled(False)
        self.menu.addSeparator()

        # ---- 护眼 ----
        eye_menu = self.menu.addMenu("护眼")
        eye_menu.setStyleSheet(qss)
        self.act_eye = QAction("护眼模式", self, checkable=True)
        self.act_eye.triggered.connect(self._on_eye_toggle)
        eye_menu.addAction(self.act_eye)
        act_panel = QAction("护眼设置…", self)
        act_panel.triggered.connect(self._toggle_eye_panel)
        eye_menu.addAction(act_panel)
        eye_menu.addSeparator()

        color_menu = eye_menu.addMenu("护眼配色")
        color_menu.setStyleSheet(qss)
        self._eye_acts = []
        for idx, preset in enumerate(eyecare.PRESETS):
            act = QAction(preset["name"], self, checkable=True)
            act.triggered.connect(lambda _=False, i=idx: self._set_eye_preset(i))
            color_menu.addAction(act)
            self._eye_acts.append((act, idx))

        self.act_smart = QAction("智能护眼（按昼夜节律）", self, checkable=True)
        self.act_smart.triggered.connect(self._on_smart_eye)
        eye_menu.addAction(self.act_smart)

        self.act_night = QAction("夜间助眠", self, checkable=True)
        self.act_night.triggered.connect(self._on_night_eye)
        eye_menu.addAction(self.act_night)

        rest_menu = eye_menu.addMenu("休息提醒")
        rest_menu.setStyleSheet(qss)
        self._rest_acts = []
        # 一行只读状态，让人看得见计时到底在不在走
        self.act_rest_info = QAction("已连续用眼 0 分钟", self)
        self.act_rest_info.setEnabled(False)
        rest_menu.addAction(self.act_rest_info)
        rest_menu.addSeparator()
        act_off = QAction("关闭", self, checkable=True)
        act_off.triggered.connect(lambda: self._set_rest(0))
        rest_menu.addAction(act_off)
        self._rest_acts.append((act_off, 0))
        for minutes in (30, 45, 60, 90):
            act = QAction(f"每 {minutes} 分钟", self, checkable=True)
            act.triggered.connect(lambda _=False, m=minutes: self._set_rest(m))
            rest_menu.addAction(act)
            self._rest_acts.append((act, minutes))
        rest_menu.addSeparator()
        act_demo = QAction("预览提醒样式", self)
        act_demo.triggered.connect(self._show_reminder)
        rest_menu.addAction(act_demo)

        # ---- 加速 ----
        boost_menu = self.menu.addMenu("加速")
        boost_menu.setStyleSheet(qss)
        self.act_boost = QAction("立即加速", self)
        self.act_boost.triggered.connect(lambda: self._start_boost())
        boost_menu.addAction(self.act_boost)
        self.act_auto = QAction("智能加速（吃紧时自动清理）", self, checkable=True)
        self.act_auto.triggered.connect(self._on_auto_boost)
        boost_menu.addAction(self.act_auto)
        boost_menu.addSeparator()
        act_demo_boost = QAction("预览加速提示", self)
        act_demo_boost.triggered.connect(self._preview_boost_toast)
        boost_menu.addAction(act_demo_boost)

        # ---- 端口与服务 ----
        self.act_ports = QAction("端口与服务…", self)
        self.act_ports.triggered.connect(self._toggle_port_panel)
        self.menu.addAction(self.act_ports)

        # ---- 每日待办 ----
        self.act_todo = QAction("每日待办…", self)
        self.act_todo.triggered.connect(lambda: self._toggle_todo_panel())
        self.menu.addAction(self.act_todo)
        self.act_copy_week = QAction("复制本周待办（给 AI）", self)
        self.act_copy_week.triggered.connect(lambda: self._copy_week_todos())
        self.menu.addAction(self.act_copy_week)

        # ---- 外观 ----
        look_menu = self.menu.addMenu("外观")
        look_menu.setStyleSheet(qss)
        self.act_docked = QAction("贴边自动收起", self, checkable=True)
        self.act_docked.triggered.connect(self._on_docked)
        look_menu.addAction(self.act_docked)

        delay_menu = look_menu.addMenu("离开后收起")
        delay_menu.setStyleSheet(qss)
        self._delay_acts = []
        for val, label in (
            (0.0, "立即"),
            (0.4, "0.4 秒"),
            (1.0, "1 秒"),
            (2.0, "2 秒"),
            (5.0, "5 秒"),
        ):
            act = QAction(label, self, checkable=True)
            act.triggered.connect(lambda _=False, v=val: self._set_collapse_delay(v))
            delay_menu.addAction(act)
            self._delay_acts.append((act, val))

        side_menu = look_menu.addMenu("贴边位置")
        side_menu.setStyleSheet(qss)
        self.act_side_r = QAction("屏幕右侧", self, checkable=True)
        self.act_side_r.triggered.connect(lambda: self._set_side("right"))
        self.act_side_l = QAction("屏幕左侧", self, checkable=True)
        self.act_side_l.triggered.connect(lambda: self._set_side("left"))
        side_menu.addAction(self.act_side_r)
        side_menu.addAction(self.act_side_l)

        opacity_menu = look_menu.addMenu("不透明度")
        opacity_menu.setStyleSheet(qss)
        self._opacity_acts = []
        for val in (1.0, 0.92, 0.82, 0.7, 0.55):
            act = QAction(f"{int(val * 100)}%", self, checkable=True)
            act.triggered.connect(lambda _=False, v=val: self._set_opacity(v))
            opacity_menu.addAction(act)
            self._opacity_acts.append((act, val))

        rate_menu = look_menu.addMenu("刷新频率")
        rate_menu.setStyleSheet(qss)
        self._rate_acts = []
        for val, label in ((0.5, "0.5 秒"), (1.0, "1 秒"), (2.0, "2 秒"), (5.0, "5 秒")):
            act = QAction(label, self, checkable=True)
            act.triggered.connect(lambda _=False, v=val: self._set_interval(v))
            rate_menu.addAction(act)
            self._rate_acts.append((act, val))

        self.act_top = QAction("始终置顶", self, checkable=True)
        self.act_top.triggered.connect(self._on_top)
        look_menu.addAction(self.act_top)

        alert_menu = self.menu.addMenu("提醒")
        alert_menu.setStyleSheet(qss)
        self.act_alert_disk = QAction("磁盘将满时提醒", self, checkable=True)
        self.act_alert_disk.triggered.connect(
            lambda checked: self._set_alert("alert_disk", checked)
        )
        alert_menu.addAction(self.act_alert_disk)

        self.act_alert_mem = QAction("内存快用完时提醒", self, checkable=True)
        self.act_alert_mem.triggered.connect(
            lambda checked: self._set_alert("alert_mem", checked)
        )
        alert_menu.addAction(self.act_alert_mem)
        self.act_alert_port = QAction("服务停止工作时提醒", self, checkable=True)
        self.act_alert_port.triggered.connect(
            lambda checked: self._set_alert("alert_port", checked)
        )
        alert_menu.addAction(self.act_alert_port)
        self.act_notify_up = QAction("服务开始工作时提醒", self, checkable=True)
        self.act_notify_up.triggered.connect(
            lambda checked: self._set_alert("notify_up", checked)
        )
        alert_menu.addAction(self.act_notify_up)
        self.act_notify_ext = QAction("外部电脑连入时提醒", self, checkable=True)
        self.act_notify_ext.triggered.connect(
            lambda checked: self._set_alert("notify_ext", checked)
        )
        alert_menu.addAction(self.act_notify_ext)
        alert_menu.addSeparator()
        act_preview_ev = QAction("预览端口提醒样式", self)
        act_preview_ev.triggered.connect(self._preview_port_toasts)
        alert_menu.addAction(act_preview_ev)

        self.menu.addSeparator()

        self.act_autostart = QAction("开机自动启动", self, checkable=True)
        self.act_autostart.triggered.connect(self._on_autostart)
        self.menu.addAction(self.act_autostart)

        act_reset = self.menu.addAction("重置位置")
        act_reset.triggered.connect(self._reset_position)
        self.menu.addSeparator()
        act_quit = self.menu.addAction("退出")
        act_quit.triggered.connect(self._quit)

        self._tray_menu = QMenu()
        self._tray_menu.setStyleSheet(qss)
        a_show = QAction("显示 / 隐藏", self)
        a_show.triggered.connect(self._toggle_visible)
        self._tray_menu.addAction(a_show)
        a_eye = QAction("护眼模式", self, checkable=True)
        a_eye.triggered.connect(self._on_eye_toggle)
        self._tray_eye = a_eye
        self._tray_menu.addAction(a_eye)
        a_panel = QAction("护眼设置…", self)
        a_panel.triggered.connect(self._toggle_eye_panel)
        self._tray_menu.addAction(a_panel)
        a_boost = QAction("立即加速", self)
        a_boost.triggered.connect(lambda: self._start_boost())
        self._tray_menu.addAction(a_boost)
        a_ports = QAction("端口与服务…", self)
        a_ports.triggered.connect(self._toggle_port_panel)
        self._tray_menu.addAction(a_ports)
        a_todo = QAction("每日待办…", self)
        # 用 lambda 接：triggered 会带一个 checked=False，直接接 _toggle_todo_panel
        # 会被当成 day 参数传进去
        a_todo.triggered.connect(lambda: self._toggle_todo_panel())
        self._tray_menu.addAction(a_todo)
        a_copy_week = QAction("复制本周待办（给 AI）", self)
        a_copy_week.triggered.connect(lambda: self._copy_week_todos())
        self._tray_menu.addAction(a_copy_week)
        self._tray_menu.addSeparator()
        a_quit2 = QAction("退出", self)
        a_quit2.triggered.connect(self._quit)
        self._tray_menu.addAction(a_quit2)

    def _sync_menu(self) -> None:
        self.act_docked.setChecked(bool(self.cfg.get("docked")))
        self.act_top.setChecked(bool(self.cfg.get("always_on_top")))
        self.act_alert_disk.setChecked(bool(self.cfg.get("alert_disk", True)))
        self.act_alert_mem.setChecked(bool(self.cfg.get("alert_mem", True)))
        self.act_alert_port.setChecked(bool(self.cfg.get("alert_port", True)))
        self.act_notify_up.setChecked(bool(self.cfg.get("notify_up", True)))
        self.act_notify_ext.setChecked(bool(self.cfg.get("notify_ext", True)))
        self.act_side_r.setChecked(self.cfg.get("side") == "right")
        self.act_side_l.setChecked(self.cfg.get("side") == "left")
        self.act_auto.setChecked(bool(self.cfg.get("auto_boost")))
        self.act_eye.setChecked(bool(self.cfg.get("eye_on")))
        self._tray_eye.setChecked(bool(self.cfg.get("eye_on")))
        self.act_autostart.setChecked(self._is_autostart())
        for act, val in self._opacity_acts:
            act.setChecked(abs(self.cfg.get("opacity", 1.0) - val) < 0.01)
        for act, val in self._rate_acts:
            act.setChecked(abs(self.cfg.get("interval", 1.0) - val) < 0.01)
        for act, val in self._delay_acts:
            act.setChecked(abs(float(self.cfg.get("collapse_delay", 0.4)) - val) < 0.01)
        cur = self.cfg.get("eye_preset")
        for act, val in self._eye_acts:
            act.setChecked(cur == val)
        self.act_smart.setChecked(bool(self.cfg.get("eye_smart")))
        self.act_night.setChecked(bool(self.cfg.get("eye_night")))
        rest_min = int(self.cfg.get("rest_minutes", 45)) if self.cfg.get("rest_on", True) else 0
        for act, val in self._rest_acts:
            act.setChecked(val == rest_min)

        info = getattr(self, "act_rest_info", None)
        if info is not None:
            info.setText(self._rest_status_text())

        act_ports = getattr(self, "act_ports", None)
        if act_ports is not None:
            data = self.port_panel.data if self.port_panel is not None else None
            if data and not data.get("error") and "focus" in data:
                act_ports.setText(
                    f"端口与服务 · {len(data['focus'])}/{len(ports.FOCUS)} 在跑"
                )
            else:
                act_ports.setText("端口与服务…")

    def contextMenuEvent(self, event) -> None:
        self._menu_open = True
        pos = event.globalPos()
        hint = self.menu.sizeHint()
        screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        x = min(pos.x(), geo.right() - hint.width() - 8)
        y = pos.y()
        if y + hint.height() > geo.bottom() - 8:
            y = max(geo.top() + 8, geo.bottom() - hint.height() - 8)
        x = max(geo.left() + 8, x)
        self.menu.exec(QPoint(x, y))
        self._menu_open = False
        self._collapse_later()

    # --- 菜单动作 ---

    def _on_docked(self, checked: bool) -> None:
        self.cfg["docked"] = checked
        self._save_config()
        self._apply_mode()

    def _on_top(self, checked: bool) -> None:
        self.cfg["always_on_top"] = checked
        self._save_config()
        self._apply_mode()

    def _set_alert(self, key: str, checked: bool) -> None:
        self.cfg[key] = bool(checked)
        self._save_config()
        if key == "alert_disk" and not checked:
            self._disk_alerted.clear()

    def _set_side(self, side: str) -> None:
        self.cfg["side"] = side
        self._save_config()
        self._apply_mode()

    def _set_opacity(self, val: float) -> None:
        self.cfg["opacity"] = val
        self.setWindowOpacity(val)
        self._save_config()

    def _set_interval(self, val: float) -> None:
        self.cfg["interval"] = val
        if self.poller:
            self.poller.interval = val
        # 采样间隔一变，时间窗对应的点数也跟着变：不重建队列的话，切到更慢的间隔
        # 会装不下 120 秒（窗口原地缩水，问题和改造前一模一样），切到更快则白占内存。
        # 重建时保留尾部数据，切换那一刻正在看的趋势不会断。
        n = _hist_maxlen(val)
        self.history = deque(list(self.history)[-n:], maxlen=n)
        self.mem_hist = deque(list(self.mem_hist)[-n:], maxlen=n)
        self.net_hist = deque(list(self.net_hist)[-n:], maxlen=n)
        self._samples = min(self._samples, n)   # 队列短了，能回看的真实样本也跟着少
        self._save_config()

    def _set_collapse_delay(self, sec: float) -> None:
        self.cfg["collapse_delay"] = float(sec)
        self._save_config()

    def _on_auto_boost(self, checked: bool) -> None:
        self.cfg["auto_boost"] = checked
        self._save_config()

    def _reset_position(self) -> None:
        self.cfg["x"] = None
        self.cfg["y"] = None
        self._save_config()
        self._apply_mode()

    def _toggle_visible(self) -> None:
        self.setVisible(not self.isVisible())

    def _on_tray(self, reason) -> None:
        if reason == QSystemTrayIcon.Trigger:
            self._toggle_visible()

    def _quit(self) -> None:
        if self.poller:
            self.poller.stop()
            self.poller.wait(600)
        memtrend.stop()
        if self.port_watcher is not None:
            self.port_watcher.stop()
            self.port_watcher.wait(900)
        if self._booster and self._booster.isRunning():
            self._booster.cancel()
            self._booster.wait(800)
        self.eye.close()
        if self.eye_panel is not None:
            self.eye_panel.close()
        if self.reminder is not None:
            self.reminder.close()
        if self.boost_toast is not None:
            self.boost_toast.close()
        if self.port_panel is not None:
            self.port_panel.shutdown()
        if self.todo_panel is not None:
            self.todo_panel.shutdown()
        if self.proc_panel is not None:
            self.proc_panel.shutdown()
        self._todo_timer.stop()
        self.tray.hide()
        QApplication.quit()

    # ------------------------------------------------------------ 开机自启

    @staticmethod
    def _autostart_command() -> str:
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}"'
        exe = sys.executable
        alt = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(alt):
            exe = alt
        return f'"{exe}" "{os.path.join(APP_DIR, "monitor.py")}"'

    def _is_autostart(self) -> bool:
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                winreg.QueryValueEx(key, APP_KEY)
                return True
        except (ImportError, OSError):
            return False

    def _on_autostart(self, checked: bool) -> None:
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                if checked:
                    winreg.SetValueEx(key, APP_KEY, 0, winreg.REG_SZ, self._autostart_command())
                else:
                    try:
                        winreg.DeleteValue(key, APP_KEY)
                    except OSError:
                        pass
            self.cfg["autostart"] = checked
            self._save_config()
        except (ImportError, OSError):
            pass

    # ------------------------------------------------------------ 护眼

    def _on_eye_toggle(self, checked: bool) -> None:
        self.cfg["eye_on"] = checked
        if checked and self.cfg.get("eye_smart"):
            kelvin = circadian_kelvin()
            self.cfg["eye_kelvin"] = kelvin
            self.cfg["eye_tint"] = list(white_at(kelvin))
            self.cfg["eye_strength"] = 1.0
        self._save_config()
        self._apply_eye()
        self._sync_menu()
        if self.eye_panel is not None and self.eye_panel.isVisible():
            self.eye_panel.set_state(self.cfg)

    def _apply_eye(self) -> None:
        if not self.cfg.get("eye_on"):
            self.eye.apply((255, 255, 255), 0.0, 0.0)
            return
        tint = self.cfg.get("eye_tint") or [249, 240, 224]
        tint = tuple(int(v) for v in tint)
        self.eye.apply(
            tint,
            float(self.cfg.get("eye_strength", 0.36)),
            float(self.cfg.get("eye_dim", 0.0)),
        )
        # 滤镜是全屏置顶窗，自己这几个窗口必须浮在它上面，否则会被染色发闷
        self.raise_()
        if self.eye_panel is not None and self.eye_panel.isVisible():
            self.eye_panel.raise_()
        if self.reminder is not None and self.reminder.isVisible():
            self.reminder.raise_()

    def _watch_eye_ramp(self) -> None:
        """护眼看门狗：确认屏幕此刻还在我们的色温下。

        显卡 LUT 是全局的，系统随时可能把它刷回线性（切用户、锁屏恢复、
        驱动重置、部分全屏切换）。刷回去之后屏幕变回原色，可开关还亮着 ——
        用户看到的就是"护眼自己关了"，再打开一次看着又好了，反反复复。

        两种情况，处理方式相反：
          reset  —— 系统刷的，没人接管：补写回去，用户感觉不到
          stolen —— 别的护眼软件写了自己的曲线：让路，不能把人家覆盖掉
        """
        if not self.cfg.get("eye_on"):
            return
        try:
            state = self.eye.verify()
        except Exception:
            return
        if state == "reset":
            self._apply_eye()
        elif state == "stolen":
            self.eye.abandon()
            self.cfg["eye_on"] = False
            self._save_config()
            self._sync_menu()
            self.update()

    def _on_eye_state(self, state: dict) -> None:
        for key, value in state.items():
            if key not in DEFAULT_CONFIG:
                continue
            if isinstance(value, tuple):
                value = list(value)
            self.cfg[key] = value
        self._save_config()
        self._apply_eye()
        self._sync_menu()
        self.update()

    def _toggle_eye_panel(self) -> None:
        if self.eye_panel is not None and self.eye_panel.isVisible():
            self.eye_panel.fade_out()
            return
        if self.eye_panel is None:
            self.eye_panel = EyeCarePanel(self.cfg)
            self.eye_panel.changed.connect(self._on_eye_state)
            self.eye_panel.closed.connect(self._on_eye_panel_closed)
        self.eye_panel.set_state(self.cfg)
        self.eye_panel.popup(self.frameGeometry(), "left" if self.cfg.get("side") != "left" else "right")
        self._collapse_timer.stop()
        self._away_since = time.perf_counter()

    def _on_eye_panel_closed(self) -> None:
        # 面板关掉后如果光标也不在面板上，主面板该收回去了
        if not self._under_cursor():
            self._collapse_later()

    # ------------------------------------------------------------ 端口看板

    def _toggle_port_panel(self) -> None:
        if self.port_panel is not None and self.port_panel.isVisible():
            self.port_panel.dismiss()
            return
        if self.port_panel is None:
            self.port_panel = PortPanel()
            self.port_panel.closed.connect(self._on_port_panel_closed)
            # 光标在卡片上也给看板续命：从看板移回卡片不该被当成"离开"
            self.port_panel.set_keep_alive(self._under_cursor)
            # 看板里改过常用端口后，立刻落盘并刷新主面板那行 n/N
            self.port_panel.set_focus_changed(self._on_focus_changed)
        side = "left" if self.cfg.get("side") != "left" else "right"
        self.port_panel.open_at(self.frameGeometry(), side)
        self._collapse_timer.stop()
        self._away_since = time.perf_counter()
        # 面板打开时会自己扫一次；这里跟着同步一次，让主面板那行数字马上对齐，
        # 不用等到下一个 4 秒周期（端口表已预热，这次调用约 2ms）
        QTimer.singleShot(1200, self._sync_port_sum)

    def _toggle_todo_panel(self, day: str | None = None) -> None:
        if self.todo_panel is not None and self.todo_panel.isVisible():
            if day is None or day == self.todo_panel.selected_day():
                self.todo_panel.dismiss()
                return
            # 面板已经开着，但提醒卡指定了别的日期：直接翻到那一天
            self.todo_panel.set_day(day)
            self.todo_panel.raise_()
            return
        if self.todo_panel is None:
            self.todo_panel = TodoPanel()
            self.todo_panel.closed.connect(self._on_todo_panel_closed)
            self.todo_panel.set_keep_alive(self._under_cursor)
            self.todo_panel.set_changed(self._on_todo_changed)
        side = "left" if self.cfg.get("side") != "left" else "right"
        self.todo_panel.open_at(self.frameGeometry(), side, day=day)
        self._collapse_timer.stop()
        self._away_since = time.perf_counter()

    def _on_todo_panel_closed(self) -> None:
        if not self._under_cursor():
            self._collapse_later()

    def _on_todo_changed(self) -> None:
        """待办面板改了数据：主面板入口行的状态文字跟着刷新。"""
        self.update()

    def _open_todo_from_toast(self, day: str | None = None) -> None:
        """提醒卡被点了：打开待办面板并定位到那天。"""
        if self.todo_panel is not None and self.todo_panel.isVisible():
            if day:
                self.todo_panel.set_day(day)
            self.todo_panel.raise_()
            return
        self._toggle_todo_panel(day)

    def _copy_week_todos(self) -> None:
        """托盘 / 右键菜单：把本周（今天所在周，周一→周日）的记录复制成 Markdown。

        和面板底部「复制本周」用同一个 todo.week_markdown()：同一段文本，不管
        从哪触发粘贴出去都一样；空周不动剪贴板，只弹托盘气泡告知。
        """
        try:
            md = todo.week_markdown()
        except Exception:
            md = ""
        if md:
            try:
                QGuiApplication.clipboard().setText(md)
                todo.mark_week_copied()         # 只标记今天所在周；标记后本周五不再提醒
            except Exception:
                pass
            self._notify("已复制本周待办", "直接粘贴给 AI 即可")
        else:
            self._notify("每日待办", "这一周还没有记录")

    def _check_todos(self) -> None:
        """20 秒巡一次：昨天没完成提醒（每天一次）+ 今天到点的事件提醒（每项一次）。"""
        now = time.time()
        today = todo.today_str(now)
        try:
            res = todo.take_yesterday_reminder(now)
            if res:
                yday, items = res
                texts = " · ".join(str(it.get("text", "")) for it in items[:3])
                if len(items) > 3:
                    texts += f" 等共 {len(items)} 件"
                self._show_event_toast(
                    {
                        "kind": "todo_yesterday",
                        "title": f"昨天还有 {len(items)} 件没完成",
                        "sub": texts,
                        "ts": now,
                        "day": today,
                        "on_click": lambda d=today: self._open_todo_from_toast(d),
                    }
                )
            events = todo.due_events(now)
            for ev in events[:3]:
                text = str(ev.get("text", ""))
                tval = str(ev.get("time", "") or "")
                day = str(ev.get("day") or today)
                self._show_event_toast(
                    {
                        "kind": "todo_event",
                        "title": f"提醒 · {text}",
                        "sub": f"{tval} · 今日提醒" if tval else "今日提醒",
                        "ts": now,
                        "day": day,
                        "on_click": lambda d=day: self._open_todo_from_toast(d),
                    }
                )
            # 周五 17:00 之后：本周有记录且还没提醒/复制过 → 天蓝卡，点一下直接复制给 AI
            weekly = todo.take_weekly_reminder(now)
            if weekly:
                self._show_event_toast(
                    {
                        "kind": "todo_weekly",
                        "title": f"周五了 · 本周有 {weekly['total']} 条记录",
                        "sub": (
                            f"已完成 {weekly['done']} · 未完成 {weekly['pending']}"
                            " · 点一下复制发给 AI"
                        ),
                        "ts": now,
                        "on_click": self._copy_week_todos,
                    }
                )
        except Exception:
            # 提醒通道绝不能让主程序崩：坏数据/磁盘错都静默跳过
            pass
        self.update()

    def _sync_port_sum(self) -> None:
        try:
            sum_ = ports_summary()
        except Exception:
            return
        self._apply_port_sum(sum_)

    def _apply_port_sum(self, sum_: dict) -> None:
        """端口摘要统一入口：只刷新行尾数字。

        掉线提醒不在这里做了 —— 它现在归 `porteve.PortWatcher` 管，
        那边看到的是「每个端口」，能说清是谁、也能区分"热重载闪断"和"真断了"。
        两个地方各判一次，同一个掉线就会弹两张卡。
        """
        if sum_ != self.port_sum:
            self.port_sum = sum_
            self.update()

    # ------------------------------------------------------------ 端口事件卡

    def _start_port_watch(self) -> None:
        if self.port_watcher is not None:
            return
        self.port_watcher = PortWatcher(1.6)
        self.port_watcher.events.connect(self._on_port_events)
        self.port_watcher.start()

    def _on_port_events(self, events) -> None:
        for ev in events:
            kind = ev.get("kind")
            if kind == "up" and not self.cfg.get("notify_up", True):
                continue
            if kind == "down" and not self.cfg.get("alert_port", True):
                continue
            if kind == "ext" and not self.cfg.get("notify_ext", True):
                continue
            self._show_event_toast(ev)

    def _toast_avoid(self) -> int:
        """右下角已经被用眼提醒 / 加速提示占了多高，事件卡往上让。"""
        h = 0
        if self.reminder is not None and self.reminder.isVisible():
            h += REMIND_H + 12
        if self.boost_toast is not None and self.boost_toast.isVisible():
            h += TOAST_H + 12
        return h

    def _show_event_toast(self, ev: dict) -> None:
        if self.event_toasts is None:
            self.event_toasts = EventToastStack(
                on_click=self._open_ports_from_toast, avoid=self._toast_avoid
            )
        self.event_toasts.push(ev)

    def _open_ports_from_toast(self) -> None:
        if self.port_panel is not None and self.port_panel.isVisible():
            self.port_panel.raise_()
            return
        self._toggle_port_panel()

    def _preview_port_toasts(self) -> None:
        """菜单里的「预览端口提醒」：把三种卡一次演一遍。"""
        now = time.time()
        self._show_event_toast(
            {"kind": "up", "port": 8080, "label": "后端服务", "proc": "java", "pid": 17652, "ts": now}
        )
        self._show_event_toast(
            {"kind": "ext", "port": 48080, "label": "Java 接口", "proc": "java", "pid": 17652,
             "ips": ["192.168.1.23"], "total": 1, "ts": now}
        )
        self._show_event_toast(
            {"kind": "down", "port": 3306, "label": "MySQL", "proc": "mysqld", "pid": 5624, "ts": now}
        )

    def _toggle_proc_panel(self, view: str = "cpu") -> None:
        if self.proc_panel is not None and self.proc_panel.isVisible():
            if self.proc_panel._view == view and not self.proc_panel._closing:
                self.proc_panel.dismiss()
            else:
                self.proc_panel.set_view(view)
            return
        if self.proc_panel is None:
            self.proc_panel = ProcTopPanel()
            self.proc_panel.closed.connect(self._on_proc_panel_closed)
        self.proc_panel.open_at(self.frameGeometry(), view)
        self._collapse_timer.stop()
        self._away_since = time.perf_counter()

    def _on_proc_panel_closed(self) -> None:
        if not self._under_cursor():
            self._collapse_later()

    def _notify(self, title: str, body: str, warn: bool = False) -> None:
        """托盘气泡。卡片收起时也在，是唯一能主动找到你的通道。"""
        try:
            icon = (
                QSystemTrayIcon.Warning if warn else QSystemTrayIcon.Information
            )
            self.tray.showMessage(title, body, icon, 6000)
        except Exception:
            pass

    def _on_focus_changed(self, _pairs) -> None:
        """看板里增删/排序了常用端口：落盘，并让卡片那行 n/N 立刻跟上。"""
        self._save_config()
        self._sync_port_sum()

    def _on_port_panel_closed(self) -> None:
        if not self._under_cursor():
            self._collapse_later()

    def _set_eye_preset(self, idx: int) -> None:
        preset = eyecare.PRESETS[idx]
        self.cfg.update(
            eye_preset=idx,
            eye_kelvin=preset["kelvin"],
            eye_tint=list(preset["white"]),
            eye_strength=1.0,
            eye_on=True,
            eye_smart=False,
            eye_night=False,
        )
        self._eye_saved_kelvin = None
        self._save_config()
        self._apply_eye()
        self._sync_menu()
        if self.eye_panel is not None and self.eye_panel.isVisible():
            self.eye_panel.set_state(self.cfg)

    def _on_smart_eye(self, checked: bool) -> None:
        self.cfg["eye_smart"] = checked
        if checked:
            self.cfg["eye_on"] = True
            kelvin = circadian_kelvin()
            self.cfg["eye_kelvin"] = kelvin
            self.cfg["eye_tint"] = list(white_at(kelvin))
            self.cfg["eye_strength"] = 1.0
            self.cfg["eye_preset"] = None
            self._apply_eye()
        self._save_config()
        self._sync_menu()
        if self.eye_panel is not None and self.eye_panel.isVisible():
            self.eye_panel.set_state(self.cfg)

    def _on_night_eye(self, checked: bool) -> None:
        self.cfg["eye_night"] = checked
        if checked:
            self.cfg["eye_on"] = True
            self._apply_eye()
        self._save_config()
        self._sync_menu()
        if self.eye_panel is not None and self.eye_panel.isVisible():
            self.eye_panel.set_state(self.cfg)

    def _set_rest(self, minutes: int) -> None:
        if minutes <= 0:
            self.cfg["rest_on"] = False
        else:
            self.cfg["rest_on"] = True
            self.cfg["rest_minutes"] = minutes
        self._rest_seconds = 0.0
        self._save_config()
        self._sync_menu()
        if self.eye_panel is not None and self.eye_panel.isVisible():
            self.eye_panel.set_state(self.cfg)

    # ------------------------------------------------------------ 加速

    def _start_boost(self, auto: bool = False) -> None:
        if self._booster is not None and self._booster.isRunning():
            return
        self._boost_running = True
        self._boost_auto = auto
        self._boost_ratio = 0.0
        self._boost_label = "准备中"
        self._boost_started = time.monotonic()
        # 记住触发瞬间的负载，完成提示里要说明"为什么突然加速了"
        snap = self.target or {}
        self._boost_trigger = (
            float(snap.get("mem_percent", 0.0) or 0.0),
            float(snap.get("cpu", 0.0) or 0.0),
        )
        self._booster = Booster()
        self._booster.progress.connect(self._on_boost_progress)
        self._booster.done.connect(self._on_boost_done)
        self._booster.start()
        if auto:
            self._toast = {
                "text": "智能加速已启动",
                "color": WARM,
                "until": time.monotonic() + 3,
            }

    def _on_boost_progress(self, ratio: float, label: str) -> None:
        self._boost_ratio = ratio
        self._boost_label = label

    def _on_boost_done(self, result: dict) -> None:
        if not self._boost_running:
            return
        self._boost_running = False
        self._last_boost_ts = time.monotonic()
        auto = self._boost_auto
        self._boost_auto = False
        try:
            freed = float(result.get("freed", 0)) / 1024 / 1024
            temp_mb = float(result.get("temp_bytes", 0)) / 1024 / 1024
            if freed < 1 and temp_mb < 1:
                msg = "内存已是最优状态"
            else:
                msg = f"释放 {freed:.0f} MB 内存"
                if result.get("temp_files"):
                    msg += f" · 清理 {temp_mb:.0f} MB 临时文件"
            self._toast = {
                "text": "✓ " + msg,
                "color": QColor("#34D399"),
                "until": time.monotonic() + 6,
            }
        except Exception:
            pass
        if auto:
            # 自动加速是用户没主动点的动作，必须给一个看得见的交代
            self._show_boost_toast(result)

    def _show_boost_toast(self, result: dict) -> None:
        freed = float(result.get("freed", 0.0) or 0.0)
        temp_bytes = float(result.get("temp_bytes", 0.0) or 0.0)
        files = int(result.get("temp_files", 0) or 0)
        seconds = float(result.get("seconds", 0.0) or 0.0)
        mem_at_trigger, cpu_at_trigger = self._boost_trigger

        parts = []
        if freed >= 1024 * 1024:
            parts.append(f"释放 {human_amount(freed)} 内存")
        if temp_bytes >= 1024 * 1024 and files:
            parts.append(f"清理 {human_amount(temp_bytes)} 临时文件")
        sub = " · ".join(parts) if parts else "系统本来就很干净，没有需要回收的内存"

        if mem_at_trigger >= 85:
            why = f"内存占用 {mem_at_trigger:.0f}% 触发"
        elif cpu_at_trigger >= 90:
            why = f"CPU 持续满载 · 内存 {mem_at_trigger:.0f}%"
        else:
            why = f"内存 {mem_at_trigger:.0f}%"
        note = f"{why} · 用时 {max(0.1, seconds):.1f} 秒"

        if self.boost_toast is None:
            self.boost_toast = BoostToast()
        # 用眼提醒正好在右下角时往上让一格，别叠在一起
        lift = 0
        if self.reminder is not None and self.reminder.isVisible():
            lift = TOAST_H + 12
        self.boost_toast.popup("智能加速完成", sub, note, "#34D399", 6.0, lift)

    def _preview_boost_toast(self) -> None:
        """菜单里的「预览加速提示」：拿示例数据弹一次，方便看样式。"""
        self._boost_trigger = (92.0, 37.0)
        self._show_boost_toast({
            "freed": int(1.34 * 1024 ** 3),
            "temp_bytes": int(38 * 1024 ** 2),
            "temp_files": 146,
            "seconds": 1.8,
        })

    # ------------------------------------------------------------ 轮询

    def _start_polling(self) -> None:
        self.poller = Poller(self.cfg.get("interval", 1.0))
        self.poller.sampled.connect(self._on_sample)
        self.poller.start()
        # 内存趋势单独起一条线程：界面刷新是 0.5~1 秒一次，而趋势看的是半小时，
        # 两者节奏差三个数量级，塞进同一条线程只会让采样次数白白多几十倍。
        memtrend.start()

    def _on_sample(self, snap: dict) -> None:
        if not snap or snap.get("error"):
            return
        self.target = snap
        self.history.append(float(snap.get("cpu", 0.0)))
        self.mem_hist.append(float(snap.get("mem_percent", 0.0)))
        self.net_hist.append(
            (float(snap.get("net_up", 0.0)), float(snap.get("net_down", 0.0)))
        )
        self._samples += 1
        self._peak_cpu = max(self._peak_cpu, float(snap.get("cpu", 0.0)))
        self._peak_mem = max(self._peak_mem, float(snap.get("mem_percent", 0.0)))
        self.phase = 0.0
        disks = snap.get("disks") or []
        if len(disks) != self._disk_n:
            self._disk_n = len(disks)
        # 显卡是可选的：探针第一次读出型号时卡片会变高，核显机器则始终没有这段。
        # 所以高度每帧都重算一次（纯算术，几十微秒），不能只在磁盘数变化时才算 ——
        # 否则启动后第一秒卡片会被裁掉一截，底下几行露不出来。
        new_h = self._metrics(self._disk_n)["card_h"]
        if new_h != self.card_h:
            self.card_h = new_h
            self._full_h = new_h + 2 * SIDE
            if self._spread > 0.001:
                self._anim_geo()

        if self.cfg.get("auto_boost") and not self._boost_running:
            threshold = AUTO_BOOST_MEM
            mem = float(snap.get("mem_percent", 0.0))
            cpu = float(snap.get("cpu", 0.0))
            hot_mem = mem >= threshold
            # "卡"的另一种典型组合：CPU 连续顶满、内存也不宽松
            recent = list(self.history)[-8:]
            hot_cpu = len(recent) >= 6 and sum(1 for v in recent if v >= 90) >= 6 and mem >= 70
            if (hot_mem or hot_cpu) and time.monotonic() - self._last_boost_ts > 300:
                self._start_boost(auto=True)

        if snap.get("port_sum") is not None:
            self._apply_port_sum(snap["port_sum"])

        self._check_disks(snap.get("disks") or [])
        self._check_memory(snap)
        self._update_tray_tip(snap)

    def _check_disks(self, disks: list[dict]) -> None:
        """磁盘将满提醒。越线只报一次，回落到 88% 以下才允许再报。

        dev 机器是被 node_modules / docker 镜像悄悄塞满的，等编译报
        「No space left on device」时已经浪费半天了。
        """
        for d in disks:
            label = str(d.get("label") or "?")
            pct = float(d.get("percent") or 0.0)
            if pct < DISK_DANGER:
                self._disk_alerted.discard(label)   # 回落即复位，下次越线还会报
                continue
            if label in self._disk_alerted:
                continue
            self._disk_alerted.add(label)
            if not self.cfg.get("alert_disk", True):
                continue
            free = float(d.get("total", 0)) - float(d.get("used", 0))
            self._notify(
                "磁盘快满了",
                f"{label} 已用 {pct:.0f}%，只剩 {human_bytes(free)}",
                warn=True,
            )

    def _check_memory(self, snap: dict) -> None:
        """可用内存见底时提醒一次，并顺手指认"谁这半小时胖得最多"。

        为什么阈值卡在 8%：Windows 的"可用"里还含着 standby 缓存，
        看着还有 8% 其实已经开始频繁换页了，再往下机器就是一顿一顿的。
        为什么只报一次：内存这种东西会来回抖，每帧都判断就会变成连弹。
        回落到 12% 以上才复位，中间这段留作缓冲。
        """
        total = float(snap.get("mem_total") or 0.0)
        used = float(snap.get("mem_used") or 0.0)
        if total <= 0:
            return
        avail_pct = (total - used) / total * 100.0
        if avail_pct > MEM_LOW_RESET:
            self._mem_alerted = False
            return
        if avail_pct > MEM_LOW or self._mem_alerted:
            return
        self._mem_alerted = True
        if not self.cfg.get("alert_mem", True):
            return

        body = f"只剩 {human_bytes(total - used)}，共 {human_bytes(total)}"
        # 顺带点名：光说"内存不够"用户还是不知道该关谁。
        # memtrend 是纯内存查询，不会阻塞（采样在它自己的线程里）。
        try:
            trend = memtrend.deltas()
            if trend:
                pid, item = max(trend.items(), key=lambda kv: kv[1]["delta"])
                body += f" · {item['name']} 半小时涨了 {human_bytes(item['delta'])}"
        except Exception:
            pass
        self._notify("内存快用完了", body, warn=True)

    def _update_tray_tip(self, snap: dict) -> None:
        """托盘提示：不展开卡片也能扫一眼。"""
        try:
            cpu = float(snap.get("cpu") or 0.0)
            mem = float(snap.get("mem_percent") or 0.0)
            bits = [f"CPU {cpu:.0f}%", f"内存 {mem:.0f}%"]
            stat = self.port_sum or {}
            if stat.get("total"):
                bits.append(f"{int(stat.get('running') or 0)}/{int(stat['total'])} 在跑")
            bat = snap.get("battery")
            if bat:
                pct = float(bat.get("percent") or 0.0)
                bits.append(f"电池 {pct:.0f}%" if not bat.get("plugged") else f"充电 {pct:.0f}%")
            up = snap.get("uptime")
            if up:
                bits.append("已运行 " + human_uptime(up))
            tip = " · ".join(bits)
            if tip != self._tray_tip:
                self._tray_tip = tip
                host = os.environ.get("COMPUTERNAME", "PC").upper()
                self.tray.setToolTip(f"系统监控 · {host}\n" + tip)
        except Exception:
            pass

    def _tick(self) -> None:
        now = time.perf_counter()
        dt = _clamp(now - self._last_tick, 0.001, 0.2)
        self._last_tick = now

        # 展开 / 收起插值
        if abs(self._spread - self._spread_to) > 1e-4:
            p = _clamp((now - self._spread_t0) / self._spread_dur, 0.0, 1.0)
            e = self._spread_ease(p)
            self._spread = self._spread_from + (self._spread_to - self._spread_from) * e
            if p >= 1.0:
                self._spread = self._spread_to
            self._anim_geo()

        k = 1.0 - math.exp(-dt / 0.22)
        t = self.target
        self.shown["cpu"] += (float(t.get("cpu", 0.0)) - self.shown["cpu"]) * k
        self.shown["mem"] += (float(t.get("mem_percent", 0.0)) - self.shown["mem"]) * k
        self.shown["up"] += (float(t.get("net_up", 0.0)) - self.shown["up"]) * k
        self.shown["down"] += (float(t.get("net_down", 0.0)) - self.shown["down"]) * k
        disks = t.get("disks") or []
        shown = self.shown.setdefault("disk", [])
        while len(shown) < len(disks):
            shown.append(0.0)
        del shown[len(disks):]
        for i, d in enumerate(disks):
            shown[i] += (float(d.get("percent", 0.0)) - shown[i]) * k
        interval = max(self.cfg.get("interval", 1.0), 0.2)
        self.phase = min(self.phase + dt / interval, 1.0)
        self._clock = (self._clock + dt) % 1000.0
        if self._toast and time.monotonic() > self._toast["until"]:
            self._toast = None
        # 兜底：加速线程异常卡死时也要让按钮恢复
        if self._boost_running and time.monotonic() - self._boost_started > 30:
            self._boost_running = False
            self._last_boost_ts = time.monotonic()
            self._toast = {
                "text": "加速已结束",
                "color": TEXT_MID,
                "until": time.monotonic() + 4,
            }
        self._track_rest(dt)
        self._tick_eye(now)
        self._watch_eye_panel(now)

        # 收起态只是呼吸点动画，30fps 足够，省一半 CPU
        if self._spread < 0.01 and now - getattr(self, "_paint_at", 0.0) < 0.033:
            return
        self._paint_at = now
        self.update()

    def _watch_eye_panel(self, now: float) -> None:
        """鼠标离开面板与主控件后，护眼面板自动淡出。"""
        if self.eye_panel is None or not self.eye_panel.isVisible():
            return
        if now - getattr(self, "_panel_check", 0.0) < 0.15:
            return
        self._panel_check = now
        if self._under_cursor() or self.eye_panel.hovered():
            self._away_since = now
            return
        if now - getattr(self, "_away_since", now) > 0.40:
            self.eye_panel.fade_out()

    # ------------------------------------------------------------ 用眼计时

    def _idle_seconds(self) -> float:
        """系统空闲时长（秒），1 秒缓存一次。"""
        mono = time.monotonic()
        if mono - self._idle_cache[0] < 1.0:
            return self._idle_cache[1]
        idle = 0.0
        try:
            import ctypes
            from ctypes import wintypes

            class _LII(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("dwTime", wintypes.DWORD)]

            info = _LII()
            info.cbSize = ctypes.sizeof(_LII)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                idle = max(0.0, (ctypes.windll.kernel32.GetTickCount() - info.dwTime) / 1000.0)
        except Exception:
            idle = 0.0
        self._idle_cache = (mono, idle)
        return idle

    def _track_rest(self, dt: float) -> None:
        """累计「连续用眼」时长。

        用墙钟差值结算，而不是把每帧的 dt 加起来 —— 帧率抖动、系统卡顿、
        定时器被降频都不会让计时变慢（实测 20 秒墙钟累计 19.98 秒）。
        """
        now = time.monotonic()
        span = _clamp(now - self._rest_last, 0.0, 1.0)
        self._rest_last = now

        if not self.cfg.get("rest_on", True):
            self._rest_seconds = 0.0
            return
        if now < self._rest_snooze_until:
            return
        idle = self._idle_seconds()
        if idle > REST_AWAY:        # 离开够久，算已经休息过了，重新计时
            self._rest_seconds = 0.0
            return
        if idle > REST_IDLE_MAX:    # 手停了一会儿（看文档、看视频），不算离开
            return
        self._rest_seconds += span
        limit = float(self.cfg.get("rest_minutes", 45)) * 60.0
        if self._rest_seconds >= limit:
            self._rest_seconds = 0.0
            self._show_reminder()

    def _rest_status_text(self) -> str:
        """菜单里那一行只读状态：把计时的真实情况摆出来。"""
        if not self.cfg.get("rest_on", True):
            return "休息提醒已关闭"
        total = float(self.cfg.get("rest_minutes", 45))
        used = int(self._rest_seconds)
        left = max(0, int(total * 60) - used)
        used_txt = f"{used // 60} 分 {used % 60} 秒" if used >= 60 else f"{used} 秒"
        left_txt = f"{left // 60} 分钟" if left >= 60 else f"{left} 秒"

        now = time.monotonic()
        if now < self._rest_snooze_until:
            mins = max(1, int(round((self._rest_snooze_until - now) / 60)))
            return f"已用眼 {used_txt} · 点了稍后，{mins} 分钟后再说"
        idle = self._idle_seconds()
        if idle > REST_AWAY:
            return f"已用眼 {used_txt} · 刚才休息过，已重新计时"
        if idle > REST_IDLE_MAX:
            return f"已用眼 {used_txt} · 手停着，暂不计时"
        return f"已用眼 {used_txt} · 还有 {left_txt}提醒"

    def _show_reminder(self) -> None:
        if self.reminder is None:
            self.reminder = RestReminder()
            self.reminder.snoozed.connect(self._on_rest_snooze)
        self.reminder.popup(int(self.cfg.get("rest_minutes", 45)), 20)

    def _on_rest_snooze(self, minutes: int) -> None:
        self._rest_snooze_until = time.monotonic() + minutes * 60

    # ------------------------------------------------------------ 智能护眼

    def _tick_eye(self, now: float) -> None:
        if not self.cfg.get("eye_on"):
            return
        if now - getattr(self, "_eye_last", 0.0) < 2.0:
            return
        self._eye_last = now

        smart = bool(self.cfg.get("eye_smart"))
        night = bool(self.cfg.get("eye_night"))
        if not (smart or night):
            return

        st = time.localtime()
        is_night = st.tm_hour >= 21 or st.tm_hour < 7
        cur = int(self.cfg.get("eye_kelvin", 3400))

        if smart:
            kelvin = circadian_kelvin(st)
            if night and is_night:
                kelvin = min(kelvin, 2300)
        elif night:
            # 手动模式下的"夜间助眠"：只在夜间压低色温，白天还原用户自己的设置
            if is_night:
                if cur <= 2400:
                    return
                if self._eye_saved_kelvin is None:
                    self._eye_saved_kelvin = cur
                kelvin = 2400
            else:
                if self._eye_saved_kelvin is None:
                    return
                kelvin = self._eye_saved_kelvin
                self._eye_saved_kelvin = None
        else:
            return

        if abs(kelvin - cur) < 40:
            return
        self.cfg["eye_kelvin"] = kelvin
        self.cfg["eye_tint"] = list(white_at(kelvin))
        self.cfg["eye_strength"] = 1.0
        if smart:
            self.cfg["eye_preset"] = None
        self._apply_eye()
        if self.eye_panel is not None and self.eye_panel.isVisible():
            self.eye_panel.set_state(self.cfg)

    # ------------------------------------------------------------ 鼠标

    def _btn_rects(self) -> dict[str, QRectF]:
        m = self._metrics(self._disk_n)
        origin = self._card_origin()
        top = origin.y() + m["actions_top"]
        x = origin.x() + PAD
        gap = 10
        w = (CARD_W - 2 * PAD - gap) / 2
        return {
            "boost": QRectF(x, top, w, ACTION_H),
            "eye": QRectF(x + w + gap, top, w, ACTION_H),
            # 服务行不是按钮，但一样要能命中、一样要跟随卡片平移
            "svc": QRectF(
                origin.x() + PAD, origin.y() + m["svc_top"],
                CARD_W - 2 * PAD, SVC_H,
            ),
            "todo": QRectF(
                origin.x() + PAD, origin.y() + m["todo_top"],
                CARD_W - 2 * PAD, TODO_H,
            ),
            # CPU / 内存两个环：点开进程占用。环心 = PAD + RING_R + 12（左）
            "ring_cpu": QRectF(
                origin.x() + PAD + 12, origin.y() + RING_CY - RING_R,
                2 * RING_R, 2 * RING_R,
            ),
            "ring_mem": QRectF(
                origin.x() + CARD_W - PAD - 2 * RING_R - 12, origin.y() + RING_CY - RING_R,
                2 * RING_R, 2 * RING_R,
            ),
        }

    def _hit_button(self, pos: QPoint) -> str | None:
        if self._spread < 0.85:
            return None
        hit = None
        for name, rect in self._btn_rects().items():
            if rect.contains(pos):
                hit = name
                # 护眼按钮右侧 26px 是"设置"热区，点开护眼面板
                if name == "eye" and pos.x() > rect.right() - 26:
                    return "eye_panel"
                break
        return hit

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            return
        hit = self._hit_button(event.position())
        if hit == "boost":
            self._start_boost()
            return
        if hit == "eye":
            if self.eye_panel is not None and self.eye_panel.isVisible():
                self.eye_panel.fade_out()
            self._on_eye_toggle(not self.cfg.get("eye_on"))
            return
        if hit == "eye_panel":
            self._toggle_eye_panel()
            return
        if hit == "svc":
            self._toggle_port_panel()
            return
        if hit == "todo":
            self._toggle_todo_panel()
            return
        if hit in ("ring_cpu", "ring_mem"):
            self._toggle_proc_panel("cpu" if hit == "ring_cpu" else "mem")
            return
        # 贴边时也允许按住拖动，松手再决定吸附到哪一边
        self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        self._press_gpos = event.globalPosition().toPoint()
        self._drag_moved = False

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            gpos = event.globalPosition().toPoint()
            if not self._drag_moved:
                if self._press_gpos is not None and (gpos - self._press_gpos).manhattanLength() < 4:
                    return  # 手抖容差：没真的移动就不进拖动态
                self._drag_moved = True
                self._on_drag_start()
            self.move(gpos - self._drag_offset)
            return
        hit = self._hit_button(event.position())
        if hit != self._hover_btn:
            self._hover_btn = hit
            if hit:
                self.setCursor(Qt.PointingHandCursor)
            elif self.cfg.get("docked"):
                self.setCursor(Qt.OpenHandCursor)  # 提示"这里可以拖"
            else:
                self.setCursor(Qt.ArrowCursor)
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if self._drag_offset is None:
            return
        self._drag_offset = None
        moved = self._drag_moved
        self._drag_moved = False
        if moved:
            self._finish_drag()
        elif self.cfg.get("docked"):
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.setCursor(Qt.ArrowCursor)

    # --- 拖动 ---

    SNAP_PX = 26   # 卡片边缘离屏幕边缘多近算"要吸附"

    def _on_drag_start(self) -> None:
        """按下并产生位移后进入拖动态：贴边形态先展开成完整卡片，再跟着鼠标走。"""
        self._expand_timer.stop()
        self._collapse_timer.stop()
        self._hover = True
        # 卡片一挪，钉在原位置的看板就成了"孤儿"，直接收掉
        if self.port_panel is not None and self.port_panel.isVisible():
            self.port_panel.dismiss()
        if self.cfg.get("docked"):
            side = self.cfg.get("side")
            geo = self._screen_geo()
            g = self.frameGeometry()
            self._spread = 1.0
            self._spread_from = 1.0
            self._spread_to = 1.0
            card_left = g.x() if side == "left" else g.right() + 1 - CARD_W
            cy = self.cfg.get("dock_cy")
            if not isinstance(cy, int):
                cy = geo.y() + geo.height() // 2
            card_top = cy - self.card_h // 2
            self._dragging = True
            self.setGeometry(
                card_left - SIDE, card_top - SIDE,
                CARD_W + 2 * SIDE, self.card_h + 2 * SIDE,
            )
            if self._press_gpos is not None:
                self._drag_offset = self._press_gpos - self.frameGeometry().topLeft()
            self._bg_cache = None
        else:
            self._dragging = True
        self.setCursor(Qt.ClosedHandCursor)
        self.update()

    def _finish_drag(self) -> None:
        """松手：靠近屏幕左右边缘就吸附，否则变成自由摆放并记住坐标。"""
        self._dragging = False
        card = self.frameGeometry().adjusted(SIDE, SIDE, -SIDE, -SIDE)
        screen = QGuiApplication.screenAt(card.center()) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        side = None
        if card.left() - geo.x() <= self.SNAP_PX:
            side = "left"
        elif geo.right() + 1 - (card.left() + card.width()) <= self.SNAP_PX:
            side = "right"

        self._full_h = self.card_h + 2 * SIDE
        if side:
            self.cfg["docked"] = True
            self.cfg["side"] = side
            # 垂直中心按 _anim_geo 的同一套边界收拢，避免存下一个会被再次裁剪的值
            half = self._full_h // 2
            lo = geo.y() + 6 + half
            hi = geo.y() + geo.height() - 6 - (self._full_h - half)
            self.cfg["dock_cy"] = int(max(lo, min(card.center().y(), hi)))
        else:
            self.cfg["docked"] = False
            self.cfg["x"] = int(card.left() - SIDE)
            self.cfg["y"] = int(card.top() - SIDE)
        self._save_config()
        self._sync_menu()
        self._spread = 1.0
        self._spread_to = 1.0
        self._bg_cache = None
        self._anim_geo()
        self.setCursor(Qt.OpenHandCursor if side else Qt.ArrowCursor)
        self.update()
        self._collapse_later()

    def enterEvent(self, event) -> None:
        self._hover = True
        self._expand()
        self._collapse_timer.stop()

    def leaveEvent(self, event) -> None:
        # 展开动画改变窗口尺寸时系统会误报离开，光标仍在面板内就忽略
        if self._under_cursor():
            return
        self._hover = False
        self._hover_btn = None
        self.setCursor(Qt.ArrowCursor)
        self._collapse_later()

    # ------------------------------------------------------------ 绘制

    def _bg_layer(self) -> QPixmap:
        """阴影 + 玻璃底 + 光晕是静态的，缓存成整幅位图，逐帧只贴图。"""
        full_w = CARD_W + (SIDE if self._is_docked() else 2 * SIDE)
        # 高度必须由 card_h 现算，不能用 _full_h：_full_h 是窗口尺寸用的派生值，
        # 任何"改了 card_h 但没同步它"的路径（离屏预览脚本就是）都会让这张底图比
        # 卡片矮一截，卡片底部被裁掉 —— 看起来像"最底下一行字飘在卡片外面"。
        full_h = self.card_h + 2 * SIDE
        key = (full_w, full_h, self.cfg.get("side"), self._is_docked(),
               self.card_h, self._hover)
        if self._bg_cache is not None and self._bg_key == key:
            return self._bg_cache

        pm = QPixmap(full_w, full_h)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        if not self._is_docked():
            x0 = SIDE
        else:
            x0 = 0.0 if self.cfg.get("side") == "left" else full_w - CARD_W
        card = QRectF(x0, SIDE, CARD_W, self.card_h)
        radii = self._card_radii()
        self._paint_shadow(p, card, radii)
        p.translate(card.x(), card.y())
        self._paint_card(p, QRectF(0, 0, CARD_W, self.card_h), radii)
        p.end()
        self._bg_cache = pm
        self._bg_key = key
        return pm

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        docked = self._is_docked()
        s = _clamp(self._spread, 0.0, 1.0) if docked else 1.0
        if docked and s <= 0.002:
            self._paint_strip(p)
            p.end()
            return
        if not docked and self.width() <= STRIP_W + 2:
            self._paint_strip(p)
            p.end()
            return

        # 细条先画、卡片盖在上面：卡片探出来的时候细条就"藏"进它后面，
        # 淡出窗口压得很紧（约 13ms），否则会看到两根小竖条浮在新卡片里
        if docked:
            fade = 1.0 - _clamp(s / 0.035, 0.0, 1.0)
            if fade > 0.02:
                p.setOpacity(fade)
                self._paint_strip(p)

        # 滑动最开头的一小段（约 25ms）稍微淡一点，避免只有一条 12px 的硬边
        # 突然弹出来。之后保持不透明——抽屉是实心的，边滑边变透明反而假。
        alpha = 1.0 if not docked else 0.70 + 0.30 * _smoothstep(s / 0.07)
        origin = self._card_origin()
        x0 = 0.0 if (docked and self.cfg.get("side") == "left") else SIDE

        p.setOpacity(alpha)
        p.drawPixmap(int(round(origin.x() - x0)), 0, self._bg_layer())
        # 内容与外框刚性绑定：一起平移，不再额外做侧向位移
        p.save()
        p.translate(origin.x(), origin.y())
        self._paint_header(p)
        self._paint_rings(p)
        self._paint_chart(p)
        self._paint_disks(p)
        self._paint_gpu(p)
        self._paint_service(p)
        self._paint_todo(p)
        self._paint_actions(p)
        self._paint_footer(p)
        p.restore()
        p.setOpacity(1.0)
        p.end()

    def _paint_strip(self, p: QPainter) -> None:
        w, h = self.width(), self.height()
        right_side = self.cfg.get("side") != "left"
        radii = (8.0, 0.0, 0.0, 8.0) if right_side else (0.0, 8.0, 8.0, 0.0)
        x = w - STRIP_W if right_side else 0.0
        rect = QRectF(x, (h - STRIP_H) / 2, STRIP_W, STRIP_H)

        p.setPen(Qt.NoPen)
        glow = QRadialGradient(rect.center(), STRIP_H * 0.75)
        hot = _clamp(self.shown["cpu"] / 100.0, 0.0, 1.0)
        glow_color = QColor(CPU_C1) if hot < 0.7 else QColor("#FB923C")
        glow_color.setAlpha(int(28 + 40 * hot))
        glow.setColorAt(0.0, glow_color)
        glow.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(glow)
        p.drawRoundedRect(rect.adjusted(-6, -8, 6, 8), 14, 14)

        path = _rounded(rect, radii)
        bg = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        bg.setColorAt(0.0, QColor(30, 34, 45, 245))
        bg.setColorAt(1.0, QColor(12, 14, 20, 245))
        p.setBrush(bg)
        p.drawPath(path)
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)

        # 呼吸点
        pulse = 0.5 + 0.5 * math.sin(self._clock * 2.2)
        dot = QColor(CPU_C1)
        dot.setAlpha(int(120 + 120 * pulse))
        p.setPen(Qt.NoPen)
        p.setBrush(dot)
        p.drawEllipse(QPointF(rect.center().x(), rect.top() + 16), 2.4, 2.4)

        # 竖向双指示条：上=CPU，下=内存。单条容易被当成"装饰"，两条才像仪表
        bw, bgap = 3.2, 3.4
        bar_top = rect.top() + 27
        bar_h = STRIP_H - 47
        x0 = rect.center().x() - (bw * 2 + bgap) / 2
        for i, (val, c1, c2) in enumerate(
            ((self.shown["cpu"], CPU_C1, CPU_C2), (self.shown["mem"], MEM_C1, MEM_C2))
        ):
            bx = x0 + i * (bw + bgap)
            track = QRectF(bx, bar_top, bw, bar_h)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 26))
            p.drawRoundedRect(track, bw / 2, bw / 2)
            ratio = _clamp(val / 100.0, 0.03, 1.0)
            fh = bar_h * ratio
            grad = QLinearGradient(0, bar_top + bar_h, 0, bar_top)
            grad.setColorAt(0.0, c1)
            grad.setColorAt(1.0, c2)
            p.setBrush(grad)
            p.drawRoundedRect(QRectF(bx, bar_top + bar_h - fh, bw, fh), bw / 2, bw / 2)

    def _paint_shadow(self, p: QPainter, card: QRectF, radii) -> None:
        p.setPen(Qt.NoPen)
        for i in range(SIDE, 0, -1):
            t = i / SIDE
            alpha = int(30 * (1 - t) ** 1.7)
            if alpha <= 0:
                continue
            r = card.adjusted(-i, -i + 2, i, i + 2)
            rr = tuple(max(0.0, v + i * 0.6) if v > 0 else 0.0 for v in radii)
            p.setBrush(QColor(0, 0, 0, alpha))
            p.drawPath(_rounded(r, rr))

    def _paint_card(self, p: QPainter, rect: QRectF, radii) -> None:
        path = _rounded(rect, radii)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(14, 16, 22))
        p.drawPath(path)

        p.save()
        p.setClipPath(path)
        bg = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        bg.setColorAt(0.0, QColor(30, 34, 45))
        bg.setColorAt(0.35, QColor(21, 24, 32))
        bg.setColorAt(1.0, QColor(11, 13, 18))
        p.fillRect(rect, bg)

        glow = QRadialGradient(QPointF(rect.left() + 18, rect.top() - 30), 330)
        glow.setColorAt(0.0, QColor(56, 189, 248, 34))
        glow.setColorAt(0.6, QColor(56, 189, 248, 8))
        glow.setColorAt(1.0, QColor(56, 189, 248, 0))
        p.fillRect(rect, glow)

        glow2 = QRadialGradient(
            QPointF(rect.left() + CARD_W - 10, rect.bottom() + 40), 280
        )
        glow2.setColorAt(0.0, QColor(168, 85, 247, 30))
        glow2.setColorAt(1.0, QColor(168, 85, 247, 0))
        p.fillRect(rect, glow2)
        p.restore()

        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 34 if self._hover else 22), 1))
        p.drawPath(_rounded(rect.adjusted(0.5, 0.5, -0.5, -0.5), radii))

    def _text(
        self,
        p: QPainter,
        x: float,
        y: float,
        text: str,
        size: int,
        color: QColor,
        weight: QFont.Weight = QFont.Normal,
        letterspacing: float = 0.0,
        align=Qt.AlignLeft,
        width: float = 0.0,
        num: bool = False,
        height: float = 0.0,
    ) -> None:
        font = QFont(self.font_num if num else self.font_ui)
        font.setPixelSize(size)
        font.setWeight(weight)
        if letterspacing:
            font.setLetterSpacing(QFont.AbsoluteSpacing, letterspacing)
        p.setFont(font)
        p.setPen(color)
        if width:
            p.drawText(
                QRectF(x, y, width, height or size * 1.6),
                int(align) | int(Qt.AlignVCenter), text,
            )
        else:
            p.drawText(QPointF(x, y), text)

    def _paint_header(self, p: QPainter) -> None:
        pulse = 0.5 + 0.5 * math.sin(self._clock * 2.0)
        dot = QPointF(PAD + 4, HEADER_Y + 7)
        # 呼吸点改成三层：外晕散开、细环脉动、内芯常亮，比一个实心点更像「在跑」
        halo = QColor(CPU_C1)
        halo.setAlpha(int(16 + 24 * pulse))
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(dot, 6.4, 6.4)
        ring = QColor(CPU_C1)
        ring.setAlpha(int(55 + 55 * pulse))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(ring, 1.0))
        p.drawEllipse(dot, 4.3, 4.3)
        p.setPen(Qt.NoPen)
        live = QColor(CPU_C1)
        live.setAlpha(232)
        p.setBrush(live)
        p.drawEllipse(dot, 2.3, 2.3)

        # 左上角原来是主机名（DESKTOP-XXXX），对着一台机器看一天没有信息量。
        # 换成字标：渐变字 + 一道极细竖线 + 全大写小字，主机名挪到托盘提示里。
        title = "系统监控"
        f_title = QFont(self.font_ui)
        f_title.setPixelSize(11)
        f_title.setWeight(QFont.DemiBold)
        f_title.setLetterSpacing(QFont.AbsoluteSpacing, 0.6)
        w_title = QFontMetrics(f_title).horizontalAdvance(title)
        tgrad = QLinearGradient(PAD + 16, 0, PAD + 16 + w_title, 0)
        tgrad.setColorAt(0.0, QColor("#7DD3FC"))
        tgrad.setColorAt(0.55, QColor("#A5B4FC"))
        tgrad.setColorAt(1.0, QColor("#C4B5FD"))
        p.setFont(f_title)
        p.setPen(QPen(tgrad, 1))
        p.drawText(QPointF(PAD + 16, HEADER_Y + 11), title)

        rule_x = PAD + 16 + w_title + 8
        p.setPen(QPen(QColor(255, 255, 255, 34), 1))
        p.drawLine(QPointF(rule_x, HEADER_Y + 1), QPointF(rule_x, HEADER_Y + 13))
        self._text(
            p, rule_x + 8, HEADER_Y + 10, "SYSTEM MONITOR", 6.5,
            QColor(255, 255, 255, 104), QFont.Medium, 1.5,
        )

        if self.cfg.get("auto_boost"):
            badge_w = 38
            badge = QRectF(CARD_W - PAD - 44 - badge_w, HEADER_Y + 2, badge_w, 14)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(251, 191, 36, 30))
            p.drawRoundedRect(badge, 7, 7)
            self._text(
                p, badge.x(), badge.y() - 1, "智能加速", 8.5, QColor(251, 191, 36, 225),
                QFont.DemiBold, 0.4, Qt.AlignHCenter, width=badge_w,
            )

        clock = time.strftime("%H:%M")
        self._text(
            p, CARD_W - PAD - 60, HEADER_Y + 10, clock, 10, TEXT_MID, QFont.Normal,
            0.6, Qt.AlignRight, width=60, num=True,
        )

    def _trend_caption(
        self, now: float, prev: float | None, seconds: float, *, as_bytes: bool
    ) -> tuple[str, QColor]:
        """环下那行趋势：和窗口起点比是涨了还是跌了。

        窗口长度由 `seconds` 传进来而不是写死：采样间隔可调，秒数必须跟着算，
        不然标签说"30 秒"、实际看的是 120 秒，比不显示更容易误导人。
        阈值也放低了（0.5% / 50MB）：两分钟的窗口里，真有用的变化往往就这点幅度，
        卡在 1% / 300MB 会让我们实测 2 分钟里有 3 次都只能显示"稳定"。
        """
        if prev is None:
            return "", TEXT_DIM
        delta = now - prev
        limit = TREND_MIN_MEM if as_bytes else TREND_MIN_CPU
        if abs(delta) < limit:
            return "稳定", TEXT_DIM
        amount = human_bytes(abs(delta)) if as_bytes else f"{abs(delta):.1f}%"
        window = f"{int(round(seconds))} 秒"
        if delta > 0:
            return f"↑ {amount} · {window}", WARM
        return f"↓ {amount} · {window}", TEXT_MID

    def _paint_rings(self, p: QPainter) -> None:
        left_cx = PAD + RING_R + 12
        right_cx = CARD_W - PAD - RING_R - 12
        t = self.target
        # 内存环按「还剩多少」变色，而不是按「用了多少」。
        # 占用率是相对的：24G 用到 80% 还很宽裕，8G 机器用到 80% 已经开始卡了。
        # 只有"可用见底"才是真信号，所以阈值落在可用比例上。
        total = float(t.get("mem_total") or 0.0)
        used = float(t.get("mem_used") or 0.0)
        avail_pct = ((total - used) / total * 100.0) if total > 0 else 100.0
        if avail_pct <= MEM_LOW:
            mem_c1, mem_c2 = QColor("#FB7185"), QColor("#F43F5E")
        elif avail_pct <= MEM_LOW_RESET:
            mem_c1, mem_c2 = QColor("#FBBF24"), QColor("#FB923C")
        else:
            mem_c1, mem_c2 = MEM_C1, MEM_C2

        # 窗口起点（最多两分钟前）的占用画成外侧细弧，方便一眼看出"在爬"还是"在退"。
        # 那个位置还是垫底的 0（真样本不够）时传 None：
        # 拿 0 当历史会算出"↑ 38%"，比什么都不显示更像是坏的。
        hist = list(self.history)
        mem_hist = list(self.mem_hist)
        interval = max(self.cfg.get("interval", 1.0), 0.2)
        back = _lookback(self._samples, interval)
        prev_cpu = hist[-back] if hist[-back] > 0 else None
        prev_mem = mem_hist[-back] if mem_hist[-back] > 0 else None
        # 标签上的秒数按实际回看的点数换算，和上面那个索引永远一致
        window_sec = back * interval

        self._draw_ring(
            p, left_cx, self.shown["cpu"], CPU_C1, CPU_C2, "CPU", prev_cpu,
            self._peak_cpu,
        )
        self._draw_ring(
            p, right_cx, self.shown["mem"], mem_c1, mem_c2, "内存", prev_mem,
            self._peak_mem,
        )

        threads = int(t.get("threads") or 0)
        cap_w = 2 * (RING_R + 12)
        left_cap = f"{threads} 线程" if threads else "--"
        self._text(
            p, PAD, CAPTION_TOP, left_cap, 9.5, TEXT_MID, QFont.Normal, 0.3,
            Qt.AlignHCenter, width=cap_w, height=12,
        )
        mem_cap = f"{human_bytes(t.get('mem_used', 0))} / {human_bytes(t.get('mem_total', 0))}"
        self._text(
            p, CARD_W - PAD - cap_w, CAPTION_TOP, mem_cap, 9.5, TEXT_MID, QFont.Normal,
            0.3, Qt.AlignHCenter, width=cap_w, height=12,
        )

        # 趋势那行比上面窄、比上面淡一档：它是第二信息，读者先看线程数和总量。
        # 直接量字宽截断，否则"↑ 12.3 GB · 120 秒"会横着啃到隔壁的环。
        f_trend = QFont(self.font_ui)
        f_trend.setPixelSize(9)
        f_trend.setLetterSpacing(QFont.AbsoluteSpacing, 0.2)
        fm_trend = QFontMetrics(f_trend)
        prev_mem_used = (
            prev_mem / 100.0 * total
            if (prev_mem is not None and prev_mem > 0 and total > 0)
            else None
        )
        for cap_x, (txt, color) in (
            (
                PAD,
                self._trend_caption(
                    self.shown["cpu"], prev_cpu, window_sec, as_bytes=False
                ),
            ),
            (
                CARD_W - PAD - cap_w,
                self._trend_caption(used, prev_mem_used, window_sec, as_bytes=True),
            ),
        ):
            if not txt:
                continue
            self._text(
                p, cap_x, CAPTION_TOP + 13,
                fm_trend.elidedText(txt, Qt.ElideRight, int(cap_w)),
                9, color, QFont.Medium, 0.2, Qt.AlignHCenter, width=cap_w, height=10,
            )

    def _draw_ring(
        self,
        p: QPainter,
        cx: float,
        pct: float,
        c1: QColor,
        c2: QColor,
        label: str,
        prev_pct: float | None = None,
        peak: float | None = None,
    ) -> None:
        pct = _clamp(pct, 0.0, 100.0)
        cy, r = RING_CY, RING_R
        rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)
        p.setBrush(Qt.NoBrush)

        # 外侧细弧：30 秒前的值，整圈完整可见（半径 55 在主弧最外层 53.5 之外，
        # 几何上没有遮挡）。所以它读作"30 秒前的进度条到过哪里"：比主弧短的那截，
        # 差值就是这段时间掉了多少；比主弧长就说明在涨。
        # 白 120 / 2.5px 是实测出来的下限：白 70 配 2px 在深色卡片上和轨道（白 28）
        # 只差 42 的 alpha，1:1 尺寸下根本认不出是第二圈，等于白画。
        if prev_pct is not None and prev_pct > 0.4:
            old_pct = _clamp(prev_pct, 0.0, 100.0)
            r_old = r + RING_THICK / 2 + 5
            arc_old = QRectF(cx - r_old, cy - r_old, 2 * r_old, 2 * r_old)
            # 和主弧同一套起止角度：90° 起、顺时针 span 个百分点。
            # 两边各写一份迟早会一边顺一边逆，所以这里只留一个 span 变量。
            span_old = -int(old_pct / 100.0 * 360 * 16)
            ghost = QColor(255, 255, 255, 120)
            p.setPen(QPen(ghost, 2.5, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(arc_old, 90 * 16, span_old)
            # 末端补个实心小点：光秃秃一段弧在没有起点的环上会被读成"描边"，
            # 有个端点立刻变成"进度到过这里的记号"，这是它能不能被看懂的关键。
            ang_old = math.radians(90 - old_pct * 3.6)
            p.setPen(Qt.NoPen)
            p.setBrush(ghost)
            p.drawEllipse(
                QPointF(cx + r_old * math.cos(ang_old), cy - r_old * math.sin(ang_old)),
                2.5, 2.5,
            )
            p.setBrush(Qt.NoBrush)   # drawArc 会用当前画刷填弦，不还原会填出一块扇形

        # 轨道要能看清：过暗会让低负载时整个环"消失"，只剩一个数字
        p.setPen(QPen(QColor(255, 255, 255, 28), RING_THICK, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(rect, 90 * 16, -360 * 16)

        # 本次运行以来的峰值：横跨整条轨道带的一道径向刻度（42.5~49.5）。
        # 68% 这个数字本身不说明好坏，轨道上有个"到过 91%"的杠才知道现在算宽裕还是偏高。
        #
        # 之前画在轨道外的缝隙里，和"30 秒前"那道细弧的末端圆点长得一模一样 ——
        # 两个淡灰小点同尺寸同颜色，含义却完全不同（一个是两分钟前的位置，一个是峰值），
        # 用户只会以为画面脏了。挪进轨道带以后两者形态彻底分开：
        # 一个是"环上横的一道杠"，一个是"外圈一条线"，也不再有任何粘连可能。
        #
        # 画在轨道之后、主弧之前：主弧会把它盖住，所以它天然只出现在
        # "主弧还没走到"的那段轨道上 —— 正是我们想标示的"还差这么远才到峰值"。
        if peak is not None and peak > pct + 2.0:
            ang_pk = math.radians(90 - _clamp(peak, 0.0, 100.0) * 3.6)
            r_in = r - RING_THICK / 2 + 0.5
            r_out = r + RING_THICK / 2 - 0.5
            p.setPen(QPen(QColor(255, 255, 255, 175), 2.5, Qt.SolidLine, Qt.FlatCap))
            p.drawLine(
                QPointF(cx + r_in * math.cos(ang_pk), cy - r_in * math.sin(ang_pk)),
                QPointF(cx + r_out * math.cos(ang_pk), cy - r_out * math.sin(ang_pk)),
            )

        if pct > 0.4:
            span = -int(pct / 100.0 * 360 * 16)
            grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
            grad.setColorAt(0.0, c1)
            grad.setColorAt(1.0, c2)
            glow = QColor(c2)
            glow.setAlpha(26)
            p.setPen(QPen(glow, RING_THICK + 7, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(rect, 90 * 16, span)
            glow.setAlpha(58)
            p.setPen(QPen(glow, RING_THICK + 3, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(rect, 90 * 16, span)
            p.setPen(QPen(grad, RING_THICK, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(rect, 90 * 16, span)

            # 端点高光：用弧尾自身颜色，不用纯白（纯白在缺口处像压在环上的脏点）
            ang = math.radians(90 - pct * 3.6)
            tip = QPointF(cx + r * math.cos(ang), cy - r * math.sin(ang))
            p.setPen(Qt.NoPen)
            halo = QColor(c2)
            halo.setAlpha(55)
            p.setBrush(halo)
            p.drawEllipse(tip, 4.4, 4.4)
            p.setBrush(QColor(255, 255, 255, 190))
            p.drawEllipse(tip, 1.7, 1.7)

        num = f"{pct:.0f}"
        f_big = QFont(self.font_num)
        f_big.setPixelSize(22)
        f_big.setWeight(QFont.DemiBold)
        f_pct = QFont(self.font_num)
        f_pct.setPixelSize(10)
        f_pct.setWeight(QFont.Medium)
        w_big = QFontMetrics(f_big).horizontalAdvance(num)
        w_pct = QFontMetrics(f_pct).horizontalAdvance("%")
        x = cx - (w_big + 1 + w_pct) / 2
        fm = QFontMetrics(f_big)
        base = cy + 4 + (fm.ascent() - fm.descent()) / 2 - 2
        p.setFont(f_big)
        p.setPen(TEXT_HI)
        p.drawText(QPointF(x, base), num)
        p.setFont(f_pct)
        p.setPen(TEXT_MID)
        p.drawText(QPointF(x + w_big + 1, base), "%")

        self._text(
            p, cx - r, cy + 22, label, 9, TEXT_MID, QFont.DemiBold, 0.8,
            Qt.AlignHCenter, width=2 * r,
        )

    def _paint_chart(self, p: QPainter) -> None:
        """网络上下行双线。

        这条曲线原来画的是 CPU —— 可 CPU 已经有左右两个环在说同一件事，
        曲线再说一遍等于浪费半张卡片；而网速全卡没别的地方能看（原来挤在 footer
        两格小字里，宽度不够还得省略）。挪到这里，既有走势又有读数。
        下行=蓝、上行=青，和环/磁盘那套配色保持一套语言。
        """
        left, right = PAD, CARD_W - PAD
        # 右端留 66px 只放读数，曲线画到 plot_right 就收。
        # 试过把读数直接压在线的末端上：网速一起伏，线就从字中间穿过去，
        # "8.4" 会被切成两半 —— 一行 9px 的小字经不起任何一条线穿过。
        plot_right = right - 66.0
        w = plot_right - left
        top, h = CHART_TOP, CHART_H
        bottom = top + h

        # 参考线先画：没有数据时它也给出"刻度感"，不至于是一片空白
        p.setPen(QPen(QColor(255, 255, 255, 13), 1))
        for frac in (0.33, 0.66):
            y = bottom - h * frac
            p.drawLine(QPointF(left, y), QPointF(plot_right, y))
        p.setPen(QPen(QColor(255, 255, 255, 22), 1))
        p.drawLine(QPointF(left, bottom), QPointF(plot_right, bottom))

        # 只画最近 CHART_SECONDS 秒：队列长度是按"最长的时间窗"（趋势的 120 秒）配的，
        # 全画出来会让横轴变成两分钟，一秒内的抖动全被压到 1px 里看不见。
        data = list(self.net_hist)
        interval = max(self.cfg.get("interval", 1.0), 0.2)
        span = max(2, int(round(CHART_SECONDS / interval)))
        data = data[-span:]
        # 点数还超上限就等间隔抽样。必须钉住最后一个点：线尾光点和右侧读数都取它，
        # 抽样时把它采掉，读数和曲线末端就会对不上。
        if len(data) > CHART_MAX_POINTS:
            stride = (len(data) - 1) / (CHART_MAX_POINTS - 1)
            picked = [data[int(round(i * stride))] for i in range(CHART_MAX_POINTS)]
            picked[-1] = data[-1]
            data = picked
        if len(data) < 2:
            return

        # 纵轴自适应：峰值往上必须立刻跟上（迟一帧尖峰就顶出框外）；
        # 往下要慢慢收 —— 否则网速一停，曲线立刻从满格塌成一条底边，看着像掉线。
        peak = 1.0
        for up, down in data:
            peak = max(peak, up, down)
        if self._net_scale < peak:
            self._net_scale = peak
        else:
            self._net_scale = peak + (self._net_scale - peak) * 0.92
        scale = max(self._net_scale, 1.0)

        step = w / (len(data) - 1)
        ups: list[QPointF] = []
        downs: list[QPointF] = []
        for i, (up, down) in enumerate(data):
            x = left + (i - self.phase) * step
            ups.append(QPointF(x, bottom - h * _clamp(up / scale, 0.0, 1.0)))
            downs.append(QPointF(x, bottom - h * _clamp(down / scale, 0.0, 1.0)))
        ups.append(QPointF(plot_right, ups[-1].y()))
        downs.append(QPointF(plot_right, downs[-1].y()))

        def curve(pts: list[QPointF]) -> QPainterPath:
            """中点二次平滑：每个点当控制点、相邻中点当端点。

            比直接折线柔和，又不会像样条那样把尖峰削平 —— 网速的尖峰正是要看的东西。
            """
            path = QPainterPath()
            path.moveTo(pts[0])
            for i in range(1, len(pts) - 1):
                mid = QPointF(
                    (pts[i].x() + pts[i + 1].x()) / 2, (pts[i].y() + pts[i + 1].y()) / 2
                )
                path.quadTo(pts[i], mid)
            path.lineTo(pts[-1])
            return path

        line_up = curve(ups)
        line_down = curve(downs)

        # 只给下行铺渐变。两条都填满会糊成一片，青色那条也就看不出形状了。
        area = QPainterPath(line_down)
        area.lineTo(plot_right, bottom)
        area.lineTo(downs[0].x(), bottom)
        area.closeSubpath()

        p.save()
        clip = QPainterPath()
        clip.addRect(QRectF(left, top - 4, w, h + 4))
        p.setClipPath(clip)
        fill = QLinearGradient(0, top, 0, bottom)
        fill.setColorAt(0.0, QColor(56, 189, 248, 96))
        fill.setColorAt(0.55, QColor(99, 102, 241, 34))
        fill.setColorAt(1.0, QColor(99, 102, 241, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(fill)
        p.drawPath(area)
        p.restore()

        stroke_down = QLinearGradient(left, 0, plot_right, 0)
        stroke_down.setColorAt(0.0, QColor(56, 189, 248, 90))
        stroke_down.setColorAt(0.55, CPU_C1)
        stroke_down.setColorAt(1.0, CPU_C2)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(stroke_down, 1.6, Qt.SolidLine, Qt.RoundCap))
        p.drawPath(line_down)

        stroke_up = QLinearGradient(left, 0, plot_right, 0)
        faint_up = QColor(DISK_C1)
        faint_up.setAlpha(80)
        stroke_up.setColorAt(0.0, faint_up)
        stroke_up.setColorAt(0.55, DISK_C1)
        stroke_up.setColorAt(1.0, QColor("#5EEAD4"))
        p.setPen(QPen(stroke_up, 1.4, Qt.SolidLine, Qt.RoundCap))
        p.drawPath(line_up)

        # 端点光点：外晕用各自的线色，内芯白 —— 两条线的末端才不会黏在一起
        p.setPen(Qt.NoPen)
        for tip, color in ((downs[-1], CPU_C1), (ups[-1], DISK_C1)):
            halo = QColor(color)
            halo.setAlpha(55)
            p.setBrush(halo)
            p.drawEllipse(QPointF(plot_right - 1, tip.y()), 4.4, 4.4)
            p.setBrush(QColor(255, 255, 255, 235))
            p.drawEllipse(QPointF(plot_right - 1, tip.y()), 1.7, 1.7)

        # 读数标在线尾右侧的留白里，竖直方向对齐各自线尾 ——
        # 眼睛扫一眼线尾就能顺着同一水平线读到数字，不用在两条线之间找对应。
        # 用 net_hist 的最新值而不是 shown（那一份是缓动值），否则会跟线尾差一截。
        up_now, down_now = data[-1]
        y_up, y_down = ups[-1].y(), downs[-1].y()
        tb_h = 11.0
        gap = 3.0                        # 两三块读数之间至少留 3px，贴着读像一行字
        band_bottom = CHART_TOP + CHART_H + 4.0
        # 下界不能再顶着 CHART_TOP-4：上面的趋势文字墨迹占 163~173，而默认态下行
        # 就是峰值、读数恒定停在 172，两边在水平上正好重叠。往下让到 CHART_TOP+2。
        lo = CHART_TOP + 2.0
        # 第三行（累计流量）钉死在读数带底部：它是"总账"，不跟任何一条曲线走，
        # 位置固定才不会随两条速度读数上下跳。上面两行只能用到这里为止。
        sig_box = band_bottom - tb_h
        hi = sig_box - tb_h - gap
        up_box = _clamp(y_up - tb_h / 2.0, lo, hi)     # 竖直居中对齐上行线尾
        down_box = _clamp(y_down - tb_h / 2.0, lo, hi)

        def spread(top: float, bot: float) -> tuple[float, float]:
            """两块读数叠上了就对称推开，撞到上下边界就让另一边吃下全部余量。

            必须先看"谁在上"再决定推谁，不能按语义硬排（上行读数一定在上、
            下行读数一定在下）：真实网速几乎总是下行远大于上行，于是下行线在上、
            上行线在下 —— 这时候下行读数本来就该显示在上面。
            """
            need = tb_h + gap - (bot - top)
            if need <= 0:
                return top, bot
            top = max(lo, top - need / 2.0)
            bot = min(hi, bot + need / 2.0)
            if bot - top < tb_h + gap:
                if top <= lo + 0.01:
                    bot = min(hi, top + tb_h + gap)
                else:
                    top = max(lo, bot - tb_h - gap)
            return top, bot

        if up_box <= down_box:
            up_box, down_box = spread(up_box, down_box)
        else:
            down_box, up_box = spread(down_box, up_box)

        lab_x, lab_w = plot_right + 2.0, right - plot_right - 2.0
        self._text(
            p, lab_x, up_box, f"↑ {human_speed(up_now)}", 9, DISK_C1, QFont.DemiBold,
            0.2, Qt.AlignRight, width=lab_w, num=True, height=tb_h,
        )
        self._text(
            p, lab_x, down_box, f"↓ {human_speed(down_now)}", 9, CPU_C1, QFont.DemiBold,
            0.2, Qt.AlignRight, width=lab_w, num=True, height=tb_h,
        )
        # 第三行：开机以来的累计收发。只有瞬时速度的话，"这台机器这次跑了多少"
        # 得去任务管理器看；一行 Σ 就够了，字号与颜色都压低一档，别和瞬时值抢。
        total_up = float(self.target.get("net_total_up") or 0.0)
        total_down = float(self.target.get("net_total_down") or 0.0)
        self._text(
            p, lab_x, sig_box,
            f"Σ {human_traffic(total_up)} / {human_traffic(total_down)}",
            8.5, TEXT_DIM, QFont.Medium, 0.2, Qt.AlignRight, width=lab_w,
            num=True, height=tb_h,
        )

    def _paint_disks(self, p: QPainter) -> None:
        """磁盘压成一行：按自然宽度从左往右排，组间距自适应。

        以前一盘一行、行里还带 5px 进度条和 "used / total" 明细 —— 4 个分区就是
        136px 高，可 320 宽的卡片里那一行只用到左边一半。明细（171.5 GB / 200.3 GB）
        实测没人读：真正要回答的问题只有"哪个盘快满了"，所以只留标签和数字。

        排列不按等分槽：4 个盘时每槽 70px，"C: 80%"和"D: 48%"之间会空出一大片，
        看着像两件事。改成每组只占"标签 + 6px + 百分比"的自然宽度，组间距统一
        24px 起步；放不下才压缩间距（下限 8px），再放不下才省略分区名。
        """
        disks = self.target.get("disks") or []
        shown = self.shown.get("disk") or []
        n = min(len(disks), self._rows_cap())
        if n <= 0:
            return

        # 度量必须和 _text 里用的字体一模一样（族/字号/字重/字距），否则量出来的
        # 宽度和实际画出来的对不上，右边那组就会压到左边那组的数字上。
        f_label = QFont(self.font_ui)
        f_label.setPixelSize(9.5)
        f_label.setWeight(QFont.DemiBold)
        f_label.setLetterSpacing(QFont.AbsoluteSpacing, 0.3)
        f_pct = QFont(self.font_num)
        f_pct.setPixelSize(9.5)
        f_pct.setWeight(QFont.DemiBold)
        f_pct.setLetterSpacing(QFont.AbsoluteSpacing, 0.2)
        fm_label = QFontMetrics(f_label)
        fm_pct = QFontMetrics(f_pct)

        inner = 6.0                       # 组内：标签和百分比之间
        avail = CARD_W - 2 * PAD
        items: list[dict] = []
        for i in range(n):
            disk = disks[i]
            pct = shown[i] if i < len(shown) else float(disk.get("percent", 0))
            # 和磁盘提醒共用同一套阈值（85 橙 / 92 红），界面和气泡说的才是同一件事
            if pct >= DISK_DANGER:
                color = QColor("#FB7185")
            elif pct >= DISK_WARN:
                color = QColor("#FBBF24")
            else:
                color = DISK_C2
            pct_txt = f"{pct:.0f}%"
            label = str(disk.get("label") or "?")
            items.append({
                "label": label,
                "pct": pct_txt,
                "w_label": float(fm_label.horizontalAdvance(label)),
                "w_pct": float(fm_pct.horizontalAdvance(pct_txt)),
                "color": color,
            })

        def groups_width() -> float:
            return sum(it["w_label"] + inner + it["w_pct"] for it in items)

        gap = DISK_GAP
        if n > 1:
            if groups_width() + gap * (n - 1) > avail:
                gap = max(8.0, (avail - groups_width()) / (n - 1))
            if groups_width() + gap * (n - 1) > avail:
                # 到这一步只可能是分区名特别长（"系统盘"之类）：按超出的均值
                # 把每个名字截短一点，百分比永远保留完整 —— 数字才是要读的。
                excess = (groups_width() + gap * (n - 1) - avail) / n
                for it in items:
                    room = max(10.0, it["w_label"] - excess)
                    it["label"] = fm_label.elidedText(
                        it["label"], Qt.ElideRight, int(room)
                    )
                    it["w_label"] = float(fm_label.horizontalAdvance(it["label"]))
                gap = max(8.0, (avail - groups_width()) / (n - 1))

        x = float(PAD)
        for it in items:
            self._text(
                p, x, DISK_TOP + 2, it["label"], 9.5, TEXT_HI, QFont.DemiBold, 0.3,
                Qt.AlignLeft, width=it["w_label"], height=12,
            )
            self._text(
                p, x + it["w_label"] + inner, DISK_TOP + 2, it["pct"], 9.5,
                it["color"], QFont.DemiBold, 0.2, Qt.AlignRight, width=it["w_pct"],
                height=12, num=True,
            )
            x += it["w_label"] + inner + it["w_pct"] + gap

        # 右端挂磁盘读写速率：编译卡住时，这一格能立刻分出"在算"还是"在读盘"。
        # 只占"剩下的空间"：分区组是主信息，塞不下就把读写整块拿掉（不截成 "R 1…"，
        # 半个数字比没有更误导）。6 个分区时基本都会被拿掉，这是接受的代价。
        f_rw = QFont(self.font_ui)
        f_rw.setPixelSize(9)
        f_rw.setWeight(QFont.Medium)
        f_rw.setLetterSpacing(QFont.AbsoluteSpacing, 0.2)
        fm_rw = QFontMetrics(f_rw)
        rw_txt = (
            f"R {human_traffic(float(self.target.get('disk_read_bps') or 0.0))}"
            f" W {human_traffic(float(self.target.get('disk_write_bps') or 0.0))}"
        )
        rw_w = fm_rw.horizontalAdvance(rw_txt)
        slack = avail - (groups_width() + gap * (n - 1))
        if slack >= rw_w + 8.0:
            self._text(
                p, CARD_W - PAD - rw_w, DISK_TOP + 2, rw_txt, 9, TEXT_DIM,
                QFont.Medium, 0.2, Qt.AlignRight, width=rw_w, height=12,
            )

        p.setPen(QPen(QColor(255, 255, 255, 13), 2))
        p.drawLine(QPointF(PAD, DISK_TOP + 18), QPointF(CARD_W - PAD, DISK_TOP + 18))

    def _paint_gpu(self, p: QPainter) -> None:
        """显卡一行：型号 / 温度 · 利用率 / 显存条。

        这路数据其实一直在采（`sensors.GpuProbe` 走 NVML，失败回退 nvidia-smi），
        但从来没画出来过 —— 改版时原来的"CPU 频率 / 显卡温度"两块芯片被端口入口
        替掉，显卡就跟着一起消失了，探针却还在每次 tick 里默默读一次。
        对跑仿真、三维建模的人（OVITO / Materials Studio / Origin）来说，
        **显存是不是快满了**比 CPU 频率有用得多：4G 显存跑大网格是真的会炸，
        而且炸之前机器只是变慢，看起来像"软件卡住"。
        """
        gpu = self._gpu()
        if not gpu:
            return
        m = self._metrics(self._disk_n)
        top = m["gpu_top"]
        x, w = PAD, CARD_W - 2 * PAD

        temp = float(gpu.get("temp") or 0.0)
        load = float(gpu.get("load") or 0.0)
        used = float(gpu.get("mem_used") or 0.0)
        total = float(gpu.get("mem_total") or 0.0)
        pct = (used / total * 100.0) if total > 0 else 0.0

        # 温度阈值和磁盘"将满"是同一套思路：正常不抢眼，越线才变色。
        # 笔记本 1650 满载 75~80°C 是常态，所以 82 才开始报警，免得天天红着。
        if temp >= 82:
            tcolor = QColor("#FB7185")
        elif temp >= 70:
            tcolor = QColor("#FBBF24")
        else:
            tcolor = TEXT_MID

        self._text(
            p, x, top, "GPU", 11, TEXT_HI, QFont.DemiBold, 0.4,
            Qt.AlignLeft, width=34,
        )
        self._text(
            p, x, top + 1, f"{temp:.0f}°C · {load:.0f}%", 10, tcolor,
            QFont.DemiBold, 0.2, Qt.AlignRight, width=w, num=True,
        )

        detail = f"{human_bytes(used)} / {human_bytes(total)}" if total else "显存未知"
        self._text(
            p, x, top + 16, gpu.get("name") or "显卡", 9.5, TEXT_MID, QFont.Normal,
            0.2, Qt.AlignLeft, width=w - 92,
        )
        self._text(
            p, x, top + 16, detail, 9.5, TEXT_MID, QFont.Normal, 0.2,
            Qt.AlignRight, width=w, num=True,
        )

        bar = QRectF(x, top + 31, w, 4)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 20))
        p.drawRoundedRect(bar, 2, 2)
        fill_w = bar.width() * _clamp(pct, 0.0, 100.0) / 100.0
        if fill_w > 1:
            grad = QLinearGradient(bar.left(), 0, bar.right(), 0)
            grad.setColorAt(0.0, GPU_C1)
            grad.setColorAt(1.0, GPU_C2)
            p.setBrush(grad)
            p.drawRoundedRect(
                QRectF(bar.left(), bar.top(), fill_w, bar.height()), 2, 2
            )

    def _paint_service(self, p: QPainter) -> None:
        """「端口与服务」入口行。

        原来这里是两块芯片（CPU 频率 / 显卡温度）。对写代码的人来说是纯噪声：
        频率常年 3.2GHz 不动，显卡温度跟负载没关系。换成一个能点进去的入口，
        行尾直接给结论「3/8 在跑」——不打开面板也知道服务起没起。
        """
        m = self._metrics(self._disk_n)
        top = m["svc_top"]
        x, w = PAD, CARD_W - 2 * PAD
        hovered = self._hover_btn == "svc"
        stat = self.port_sum or {}
        running = int(stat.get("running") or 0)
        total = int(stat.get("total") or 0)
        alive = running > 0

        p.setPen(QPen(QColor(255, 255, 255, 26 if hovered else 18), 1))
        p.setBrush(QColor(255, 255, 255, 18 if hovered else 10))
        p.drawRoundedRect(QRectF(x, top, w, SVC_H), 10, 10)

        if alive:
            icon_color = QColor(DISK_C1).lighter(112) if hovered else QColor(DISK_C1)
        else:
            icon_color = QColor(255, 255, 255, 190 if hovered else 132)
        self._draw_rack(p, x + 13, top + SVC_H / 2, icon_color)

        self._text(
            p, x + 33, top, "端口与服务", 10.5, TEXT_HI if hovered else TEXT_MID,
            QFont.DemiBold, 0.2, Qt.AlignLeft, width=92, height=SVC_H,
        )

        if not stat:
            right, rcolor = "扫描中", TEXT_DIM
        elif stat.get("error"):
            right, rcolor = "读取失败", QColor(251, 146, 60, 220)
        elif running == 0:
            right, rcolor = "都没启动", TEXT_LOW
        elif total:
            right, rcolor = f"{running}/{total} 在跑", QColor(DISK_C1)
        else:
            right, rcolor = f"{running} 个在跑", QColor(DISK_C1)

        # 右侧留 24px：状态文字右对齐到箭头左边 24px，和箭头留 ≥6px 空气
        self._text(
            p, x + w - 24 - 92, top, right, 9.5, rcolor, QFont.Medium, 0.2,
            Qt.AlignRight, width=92, height=SVC_H,
        )

        chev = QColor(255, 255, 255, 190) if hovered else QColor(255, 255, 255, 110)
        p.setPen(QPen(chev, 1.4, Qt.SolidLine, Qt.RoundCap))
        cx, cy = x + w - 12, top + SVC_H / 2
        p.drawLine(QPointF(cx - 2.2, cy - 3.8), QPointF(cx + 1.8, cy))
        p.drawLine(QPointF(cx + 1.8, cy), QPointF(cx - 2.2, cy + 3.8))

    def _draw_rack(self, p: QPainter, cx: float, cy: float, color: QColor) -> None:
        """13px 的「小机架」图标：一个圆角框 + 两条槽 + 两颗灯。"""
        r = QRectF(cx, cy - 6.5, 13, 13)
        p.setPen(QPen(color, 1.25))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, 3, 3)
        p.drawLine(QPointF(r.left() + 2.0, cy), QPointF(r.right() - 2.0, cy))
        p.setPen(QPen(color, 1.1, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(r.left() + 6.0, cy - 3.2), QPointF(r.right() - 3.2, cy - 3.2))
        p.drawLine(QPointF(r.left() + 6.0, cy + 3.2), QPointF(r.right() - 3.2, cy + 3.2))
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(QPointF(r.left() + 3.4, cy - 3.2), 1.1, 1.1)
        p.drawEllipse(QPointF(r.left() + 3.4, cy + 3.2), 1.1, 1.1)

    def _paint_todo(self, p: QPainter) -> None:
        """「每日待办」入口行。

        行尾只说一句结论：昨天没做完 > 今天还没记 > 今天全做完 > 完成进度。
        昨天缺口的优先级最高 —— 那是唯一需要"今天马上处理"的状态。
        数据走 todo.summary()（纯内存缓存），绘制路径不读盘。
        """
        m = self._metrics(self._disk_n)
        top = m["todo_top"]
        x, w = PAD, CARD_W - 2 * PAD
        hovered = self._hover_btn == "todo"
        try:
            summ = todo.summary()
        except Exception:
            summ = {
                "today_done": 0, "today_total": 0,
                "yday_pending": 0, "yday_dismissed": False,
            }
        done = int(summ.get("today_done") or 0)
        total = int(summ.get("today_total") or 0)
        yday = int(summ.get("yday_pending") or 0)
        dismissed = bool(summ.get("yday_dismissed"))
        has_items = total > 0

        p.setPen(QPen(QColor(255, 255, 255, 26 if hovered else 18), 1))
        p.setBrush(QColor(255, 255, 255, 18 if hovered else 10))
        p.drawRoundedRect(QRectF(x, top, w, TODO_H), 10, 10)

        # 图标：圆角方框 + 勾。今天有记录 = 紫（待办主色），空 = 暗白
        if has_items:
            icon_color = QColor(167, 139, 250).lighter(112) if hovered else QColor(167, 139, 250)
        else:
            icon_color = QColor(255, 255, 255, 190 if hovered else 150)
        self._draw_todo_icon(p, x + 13, top + TODO_H / 2, icon_color)

        self._text(
            p, x + 33, top, "每日待办", 10.5, TEXT_HI if hovered else TEXT_MID,
            QFont.DemiBold, 0.2, Qt.AlignLeft, width=92, height=TODO_H,
        )

        if yday > 0 and not dismissed:
            right, rcolor = f"昨天 {yday} 件未完成", QColor("#FBBF24")
        elif total == 0:
            right, rcolor = "还没记录", TEXT_LOW
        elif done >= total:
            right, rcolor = "全部完成", QColor("#34D399")
        else:
            right, rcolor = f"{done}/{total}", QColor("#C4B5FD")

        self._text(
            p, x + w - 24 - 100, top, right, 9.5, rcolor, QFont.Medium, 0.2,
            Qt.AlignRight, width=100, height=TODO_H,
        )

        chev = QColor(255, 255, 255, 190) if hovered else QColor(255, 255, 255, 110)
        p.setPen(QPen(chev, 1.4, Qt.SolidLine, Qt.RoundCap))
        cx, cy = x + w - 12, top + TODO_H / 2
        p.drawLine(QPointF(cx - 2.2, cy - 3.8), QPointF(cx + 1.8, cy))
        p.drawLine(QPointF(cx + 1.8, cy), QPointF(cx - 2.2, cy + 3.8))

    def _draw_todo_icon(self, p: QPainter, cx: float, cy: float, color: QColor) -> None:
        """13px 的待办图标：一个圆角方框 + 里面一个勾。"""
        r = QRectF(cx - 6.5, cy - 6.5, 13, 13)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(color, 1.25))
        p.drawRoundedRect(r, 3.4, 3.4)
        p.setPen(QPen(color, 1.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawLine(QPointF(cx - 3.2, cy + 0.2), QPointF(cx - 0.8, cy + 2.6))
        p.drawLine(QPointF(cx - 0.8, cy + 2.6), QPointF(cx + 3.6, cy - 2.6))

    def _paint_actions(self, p: QPainter) -> None:
        rects = self._btn_rects()
        origin = self._card_origin()
        local = {k: v.translated(-origin.x(), -origin.y()) for k, v in rects.items()}

        # ---- 加速按钮 ----
        r = local["boost"]
        hovered = self._hover_btn == "boost"
        p.setPen(QPen(QColor(255, 255, 255, 28 if hovered else 18), 1))
        p.setBrush(QColor(255, 255, 255, 16 if hovered else 10))
        p.drawRoundedRect(r, 10, 10)

        if self._boost_running:
            fill_w = r.width() * _clamp(self._boost_ratio, 0, 1)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(56, 189, 248, 40))
            p.drawRoundedRect(QRectF(r.left(), r.top(), max(fill_w, 8), r.height()), 10, 10)
            label = f"加速中 {int(self._boost_ratio * 100)}%"
            color = QColor(200, 230, 255)
        else:
            label = "一键加速"
            color = TEXT_HI

        self._draw_bolt(p, r.left() + 14, r.center().y(), QColor("#FBBF24") if not self._boost_running else QColor(255, 255, 255, 140))
        self._text(p, r.left() + 26, r.top(), label, 10.5, color, QFont.DemiBold, 0.3,
                   Qt.AlignLeft, width=r.width() - 32)
        # 自动加速的状态由顶栏徽章表达，按钮上不再重复画小圆点（容易被当成未读提示）

        # ---- 护眼按钮 ----
        r2 = local["eye"]
        on = bool(self.cfg.get("eye_on"))
        hovered2 = self._hover_btn in ("eye", "eye_panel")
        if on:
            p.setPen(QPen(QColor(251, 191, 36, 96), 1))
            p.setBrush(QColor(251, 191, 36, 28))
        else:
            p.setPen(QPen(QColor(255, 255, 255, 30 if hovered2 else 20), 1))
            p.setBrush(QColor(255, 255, 255, 18 if hovered2 else 12))
        p.drawRoundedRect(r2, 10, 10)
        self._draw_sun(
            p, r2.left() + 15, r2.center().y(), QColor("#FBBF24") if on else QColor(255, 255, 255, 150)
        )
        if self.cfg.get("eye_smart") and on:
            label2 = "智能护眼"
        elif on:
            label2 = f"护眼 {int(self.cfg.get('eye_kelvin', 3400))}K"
        else:
            label2 = "护眼"
        self._text(p, r2.left() + 27, r2.top(), label2, 10.5, TEXT_HI if on else TEXT_MID,
                   QFont.DemiBold, 0.2, Qt.AlignLeft, width=r2.width() - 54)

        # 右侧"设置"箭头，点击打开护眼面板（分隔线要看得见，否则用户不知道能点）
        sep_x = r2.right() - 24
        p.setPen(QPen(QColor(255, 255, 255, 52), 1))
        p.drawLine(QPointF(sep_x, r2.top() + 8), QPointF(sep_x, r2.bottom() - 8))
        arrow_color = QColor(251, 191, 36) if self._hover_btn == "eye_panel" else (
            QColor(255, 255, 255, 190) if on else QColor(255, 255, 255, 140)
        )
        p.setPen(QPen(arrow_color, 1.4, Qt.SolidLine, Qt.RoundCap))
        ax = r2.right() - 15
        ay = r2.center().y()
        p.drawLine(QPointF(ax - 1.6, ay - 3.6), QPointF(ax + 2.0, ay))
        p.drawLine(QPointF(ax + 2.0, ay), QPointF(ax - 1.6, ay + 3.6))

    def _draw_bolt(self, p: QPainter, cx: float, cy: float, color: QColor) -> None:
        path = QPainterPath()
        path.moveTo(cx + 1.5, cy - 7)
        path.lineTo(cx - 4.5, cy + 1)
        path.lineTo(cx - 0.5, cy + 1)
        path.lineTo(cx - 1.5, cy + 7)
        path.lineTo(cx + 4.5, cy - 1)
        path.lineTo(cx + 0.5, cy - 1)
        path.closeSubpath()
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPath(path)

    def _draw_sun(self, p: QPainter, cx: float, cy: float, color: QColor) -> None:
        p.setPen(QPen(color, 1.4, Qt.SolidLine, Qt.RoundCap))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(cx, cy), 3.2, 3.2)
        for i in range(8):
            ang = math.radians(i * 45)
            p.drawLine(
                QPointF(cx + math.cos(ang) * 5.4, cy + math.sin(ang) * 5.4),
                QPointF(cx + math.cos(ang) * 7.2, cy + math.sin(ang) * 7.2),
            )

    def _paint_footer(self, p: QPainter) -> None:
        m = self._metrics(self._disk_n)
        top = m["footer_top"]
        if self._toast:
            self._text(
                p, PAD, top, self._toast["text"], 9.5, self._toast["color"],
                QFont.Medium, 0.2, Qt.AlignLeft, width=CARD_W - 2 * PAD,
            )
            return
        # 网速已经标在曲线的线尾上了，footer 再写一遍就是同一份数据说两次 ——
        # 这一行只留"机器跑了多久 / 还有多少电"，也顺带把卡片压矮 10px。
        # 运行时长用 TEXT_LOW 而不是 TEXT_DIM：DIM（白 96）在真机深色壁纸上基本看不见，
        # 这一行虽然是次要信息，但"看不见"和"不抢眼"是两件事。
        self._text(
            p, PAD, top, human_uptime(self.target.get("uptime", 0)), 9, TEXT_LOW,
            QFont.Normal, 0.2, Qt.AlignLeft, width=150, height=14,
        )

        bat = self.target.get("battery")
        if bat:
            pct = float(bat.get("percent") or 0.0)
            plugged = bool(bat.get("plugged"))
            if plugged:
                bcolor = QColor("#34D399")
            elif pct <= 20:
                bcolor = QColor("#FB7185")
            else:
                bcolor = TEXT_MID
            right = CARD_W - PAD
            if plugged:
                # 小绿点 = 插着电；没点 = 在用电池
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(52, 211, 153, 210))
                p.drawEllipse(QPointF(right - 43, top + 7), 2.2, 2.2)
            self._text(
                p, right - 37, top, f"{pct:.0f}%", 9.5, bcolor, QFont.Medium, 0.2,
                Qt.AlignRight, width=37, num=True, height=14,
            )


# ---------------------------------------------------------------- 预览 / 入口


def _mock_widget() -> MonitorWidget:
    w = MonitorWidget(sampler_enabled=False)
    mock = {
        "cpu": 38.0,
        "mem_percent": 63.4,
        "mem_used": 21.2 * 1024**3,
        "mem_total": 33.4 * 1024**3,
        "freq_mhz": 3204.0,
        "threads": 16,
        "disks": [
            {"label": "C:", "used": 171.5 * 1024**3, "total": 200.3 * 1024**3, "percent": 85.6},
            {"label": "D:", "used": 55.8 * 1024**3, "total": 129.3 * 1024**3, "percent": 43.2},
            {"label": "E:", "used": 79.4 * 1024**3, "total": 97.7 * 1024**3, "percent": 81.3},
        ],
        "net_up": 1.2 * 1024**2,
        "net_down": 8.4 * 1024**2,
        # 累计流量给一组"看起来像真跑过"的值：Σ 1.2G / 8.4G
        "net_total_up": 1.2 * 1024**3,
        "net_total_down": 8.4 * 1024**3,
        # 磁盘读写给一组中等负载，预览图上才看得到右端那格
        "disk_read_bps": 12.4 * 1024**2,
        "disk_write_bps": 3.2 * 1024**2,
        # 显存给个有视觉意义的占用（1.7 / 4 GB），否则预览图上那条始终是空的，
        # 看不出"满了会变成什么样"。真实机器上 1650 空闲时只有一百多兆。
        "gpu": {
            "temp": 58.0, "load": 12.0,
            "mem_used": int(1.7 * 1024**3), "mem_total": 4 * 1024**3,
            "name": "NVIDIA GeForce GTX 1650",
        },
        "uptime": 3 * 86400 + 5 * 3600,
    }
    w.target = mock
    w.shown = {
        "cpu": 38.0, "mem": 63.4, "disk": [85.6, 43.2, 81.3],
        "up": 1.2 * 1024**2, "down": 8.4 * 1024**2,
    }
    # 峰值刻痕：CPU 到过 68%、内存到过 74%。不设这两项，预览图上看不到那道径向短线。
    w._peak_cpu = 68.0
    w._peak_mem = 74.0
    # 预览数据按 0.5 秒采样的长度造（两分钟 = 242 个点）：这是最常见的间隔，
    # 也是最费点数的那个，用它出图能同时验到"窗口够长"和"曲线抽样"两条路径。
    n_hist = _hist_maxlen(0.5)
    # CPU：平时 28% 上下起伏，中间有一段爬到 45%（让趋势那行真的有点变化看），
    # 末尾落回 38 —— 和环上的 38% 对得上，预览图才自洽。
    cpu_wave = [
        28.0 + 3.0 * math.sin(i * 0.15)
        + 15.0 * math.exp(-(((i - n_hist * 0.55) / (n_hist * 0.12)) ** 2))
        for i in range(n_hist)
    ]
    cpu_wave[-1] = 38.0
    w.history = deque(cpu_wave, maxlen=n_hist)
    # 内存从 58.0% 一路爬到 63.4%：环外那圈细弧和"↑ 1.8 GB"才有内容可看。
    # 全填同一个值的话，预览图上永远不会出现趋势文字，等于没测。
    mem_wave = [58.0 + 5.4 * i / (n_hist - 1) for i in range(n_hist)]
    mem_wave[-1] = 63.4
    w.mem_hist = deque(mem_wave, maxlen=n_hist)
    # 网络：下行 6~9 MB/s 起伏、上行 0.6~1.8 MB/s，线尾对齐 target 里的 8.4 / 1.2
    net_wave = [
        (
            (0.6 + 1.2 * (0.5 + 0.5 * math.sin(i * 0.55 + 1.2))) * 1024 ** 2,
            (6.0 + 3.2 * (0.5 + 0.5 * math.sin(i * 0.42))) * 1024 ** 2,
        )
        for i in range(n_hist)
    ]
    net_wave[-1] = (1.2 * 1024 ** 2, 8.4 * 1024 ** 2)
    w.net_hist = deque(net_wave, maxlen=n_hist)
    w._samples = n_hist        # 这段假数据要当成"已经采满一窗"，否则趋势行不显示
    w._disk_n = 3
    w.card_h = w._metrics(3)["card_h"]
    w._full_h = w.card_h + 2 * SIDE     # 和 card_h 一起改，否则离屏渲染会裁掉卡片底部
    w.port_sum = {"running": 3, "total": 8}
    return w


def _mock_ports(mode: str = "ports") -> dict:
    from ports import PortRow

    def row(port: int, label: str, proc: str, pid: int, local_only: bool = False,
            conn: int = 0, ext: int = 0, hot: bool = False):
        r = PortRow(port, label)
        r.proc, r.pid, r.local_only, r.running = proc, pid, local_only, True
        r.conn, r.ext, r.hot = conn, ext, hot
        return r

    data = {
        "focus": [
            row(8080, "后端服务", "java.exe", 12844, conn=3, ext=2),
            row(5173, "Vite", "node.exe", 9320, True, conn=1),
            row(3306, "MySQL", "mysqld.exe", 5212),
        ],
        "idle": [6379, 8848, 3000, 9000, 27017],
        "others": [
            row(3308, "", "mysqld.exe", 7860),
            row(9411, "", "java.exe", 7712, True, conn=2),
            row(9200, "", "elasticsearch.exe", 6252, True),
            row(15672, "", "rabbitmq-server.exe", 4120, conn=1, ext=1, hot=True),
            row(2222, "", "com.docker.backend.exe", 6644, True),
            row(5283, "", "SogouCloud.exe", 9604, True),
            row(1099, "", "java.exe", 7712, True),
            row(2181, "", "java.exe", 8076, True),
            row(5005, "", "java.exe", 12844, True),
            row(5601, "", "elasticsearch.exe", 6252, True),
            row(8081, "", "node.exe", 9320, True),
            row(8086, "", "influxd.exe", 11840, True),
            row(8888, "", "python.exe", 6632, True),
            row(9090, "", "prometheus.exe", 15012, True),
            row(9092, "", "java.exe", 4416),
            row(11211, "", "memcached.exe", 13108, True),
            row(18081, "", "python.exe", 20440, True),
            row(27018, "", "mongod.exe", 9932, True),
            row(50051, "", "python.exe", 20440, True),
            row(61616, "", "java.exe", 4416),
            row(4709, "", "wpscloudsvr.exe", 23664, True),
            row(5289, "", "SogouCloud.exe", 9604, True),
            row(5938, "", "TeamViewer.exe", 14700),
            row(25565, "", "java.exe", 7712),
        ],
        "others_more": 0,
        "others_total": 24,
        "system_count": 12,
        "total": 44,
        "busy": 5,
        "conn_total": 7,
        "ext_total": 3,
        "elapsed": 0.002,
    }
    if mode == "ports-idle":
        data["focus"] = []
        data["idle"] = [8080, 5173, 3306, 6379, 8848, 3000, 9000, 27017]
        data["others"] = [row(5283, "", "SogouCloud.exe", 9604, True),
                          row(4709, "", "wpscloudsvr.exe", 23664, True)]
        data["others_more"] = 0
        data["others_total"] = 2
        data["total"] = 14
    elif mode == "ports-empty":
        data["focus"] = []
        data["idle"] = [8080, 5173, 3306, 6379, 8848, 3000, 9000, 27017]
        data["others"] = []
        data["others_more"] = 0
        data["others_total"] = 0
        data["total"] = 0
    return data


def _mock_procs() -> dict:
    """进程面板的假数据：cpu 用整机占比（12 核口径），mem 是占总内存。"""
    def row(pid: int, name: str, cpu: float, mem: float, rss: int) -> dict:
        return {
            "pid": pid, "name": name, "cpu": cpu, "cpu_core": cpu * 12,
            "mem_pct": mem, "rss": rss * 1024**2,
        }

    cpu_rows = [
        row(12844, "java", 6.6, 15.3, 1230),
        row(9320, "node", 4.7, 2.6, 209),
        row(5212, "mysqld", 3.1, 1.7, 134),
        row(4120, "python", 2.2, 2.2, 175),
        row(7860, "Code", 1.4, 1.6, 132),
        row(15672, "Weixin", 0.9, 1.3, 107),
        row(6644, "explorer", 0.4, 0.6, 48),
    ]
    mem_rows = [
        row(12844, "java", 6.6, 15.3, 1230),
        row(9320, "node", 4.7, 2.6, 209),
        row(4120, "python", 2.2, 2.2, 175),
        row(5212, "mysqld", 3.1, 1.7, 134),
        row(7860, "Code", 1.4, 1.6, 132),
        row(15672, "Weixin", 0.9, 1.3, 107),
        row(6644, "explorer", 0.4, 0.6, 48),
    ]
    return {"cpu": cpu_rows, "mem": mem_rows, "ncpu": 12, "ts": time.time()}


def _shoot_ports(path: str, mode: str = "ports", scroll: float = 0.0) -> None:
    import ports as ports_mod

    panel = PortPanel()
    if mode == "ports-live":
        # 走真实扫描：既能离屏看效果，也是打包后验证 psutil 是否可用的手段
        panel.data = ports_mod.scan()
    else:
        panel.data = _mock_ports(mode)
    panel._scanning = False
    panel._rebuild()
    if scroll:
        # 用来验证滚动：--scroll 9999 应该直接截到列表最底部
        panel._scroll = panel._snap_scroll(float(scroll))
    size = panel.size()
    pm = QPixmap(size)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    wall = QLinearGradient(0, 0, size.width(), size.height())
    wall.setColorAt(0.0, QColor("#3a4a63"))
    wall.setColorAt(0.5, QColor("#26313f"))
    wall.setColorAt(1.0, QColor("#171e28"))
    painter.fillRect(pm.rect(), wall)
    painter.end()
    panel.render(pm)
    pm.save(path)
    panel.shutdown()


def _mock_todo(state: str) -> tuple[dict, dict, str, str]:
    """给 --shot 用的待办 mock：(days, meta, 选中日期, 输入模式)。

    日期全部相对"真实今天"现算，截图才永远落在今天/昨天/3 天前，
    不会因为过几天再跑就变成"很久以前"。
    """
    today = todo.today_str()
    yday = todo.shift_day(today, -1)
    hist = todo.shift_day(today, -3)
    base = time.time()

    def it(idx: int, text: str, kind: str = "todo", time_s: str = "",
           done: bool = False, carried_from: str = "") -> dict:
        return {
            "id": f"m{idx}",
            "text": text,
            "done": done,
            "kind": kind,
            "time": time_s,
            "created": base + idx,
            "done_at": base + idx if done else 0.0,
            "notified": False,
            "carried_from": carried_from,
        }

    meta = {"yesterday_reminded": today, "carry_dismissed": ""}
    if state == "todo-history":
        days = {
            hist: [
                it(1, "把旧照片归档到移动硬盘"),
                it(2, "交水电费", done=True),
            ]
        }
        return days, meta, hist, "todo"
    if state == "todo-empty":
        return {}, meta, today, "todo"
    if state in ("todo-five", "todo-six", "todo-seven"):
        # 高度边界用：N 条全未完成、没有昨天横幅 → 验证"几条开始滚"
        texts = [
            "整理本周会议纪要并发送给团队",
            "提交订单接口联调代码评审",
            "补充本周测试用例并回归",
            "更新数据中台接口文档",
            "排查线上慢查询并给出优化方案",
            "把本周截图归档到素材库",
            "回复客户关于排期的邮件",
        ]
        n = {"todo-five": 5, "todo-six": 6, "todo-seven": 7}[state]
        return {today: [it(i + 1, texts[i]) for i in range(n)]}, meta, today, "todo"
    if state == "todo-remind":
        days = {
            today: [
                it(1, "写周报：本周进度与下周计划"),
                it(2, "交房租", "event", "20:00"),
            ],
            yday: [it(3, "补昨天的接口文档")],
        }
        return days, meta, today, "event"
    if state == "todo-many":
        # 14 条（10 未完成，含 2 条 event；4 已完成）→ 验证固定 496 高 + 列表内滚动 + 滚动条
        days = {
            today: [
                it(1, "整理本周会议纪要并发送给团队", carried_from=yday),
                it(2, "和设计对齐待办面板固定高度方案", "event", "14:30"),
                it(3, "提交订单接口联调代码评审"),
                it(4, "补充本周测试用例并回归"),
                it(5, "下午三点产品评审会", "event", ""),
                it(6, "更新数据中台接口文档"),
                it(7, "排查线上慢查询并给出优化方案"),
                it(8, "把本周截图归档到素材库"),
                it(9, "回复客户关于排期的邮件"),
                it(10, "整理下周迭代的待办清单"),
                it(11, "修复端口面板滚动条", done=True),
                it(12, "写周报草稿", done=True),
                it(13, "预约体检", done=True),
                it(14, "整理桌面文件夹", done=True),
            ],
        }
        return days, meta, today, "todo"
    # 默认 "todo"：今天 5 条（3 未完成，含 1 个 14:30 提醒 + 1 个全天提醒；2 已完成）
    # 昨天 2 条未完成 → 横幅、进度环 2/5、已完成分区一张图全看到
    # 第 1 条带 carried_from=昨天 → 行上能看到琥珀「↷ 顺延」徽章
    days = {
        today: [
            it(1, "写周报：本周进度与下周计划", carried_from=yday),
            it(2, "和产品对一下待办面板的提醒文案", "event", "14:30"),
            it(3, "整理桌面截图文件夹", "event", ""),
            it(4, "修复端口面板滚动条", done=True),
            it(5, "回复客户邮件", done=True),
        ],
        yday: [
            it(6, "补昨天的接口文档"),
            it(7, "预约体检"),
        ],
    }
    return days, meta, today, "todo"


def _shoot_todo(path: str, state: str) -> None:
    """离屏渲染待办面板：只用 mock 数据，绝不碰真实 todo.json。"""
    import tempfile

    scale = 1
    name = state
    if name.endswith("-2x"):
        scale = 2
        name = name[:-3]

    # 数据路径切到临时文件：就算后续误触发 save 也写不到真实数据上
    todo.set_data_path(os.path.join(tempfile.gettempdir(), "deskmonitor_todo_shot.json"))
    days, meta, day, mode = _mock_todo(name)

    panel = TodoPanel()
    panel.set_data(days, meta, day=day, mode=mode)
    if name == "todo-edit":
        # 编辑态：进到"编辑第 2 条（14:30 那条提醒）"，看输入框 / 模式 / 时间框 /
        # ✓ 按钮 / 行标记是不是都对。走的是生产代码里的公开入口。
        panel.begin_edit("m2")
    elif name == "todo-hover":
        # 静态模拟"光标停在第 1 条未完成行上"：徽章提亮 + 环内淡 ✓ 预览 + 行尾铅笔/×
        panel._hover_id = "m1"
        panel._hover_part = "row"
    elif name == "todo-hover-done":
        # 已完成行 hover
        panel._hover_id = "m4"
        panel._hover_part = "row"
    size = panel.size()
    pm = QPixmap(size)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    wall = QLinearGradient(0, 0, size.width(), size.height())
    wall.setColorAt(0.0, QColor("#3a4a63"))
    wall.setColorAt(0.5, QColor("#26313f"))
    wall.setColorAt(1.0, QColor("#171e28"))
    painter.fillRect(QRectF(0, 0, size.width(), size.height()), wall)
    painter.end()
    panel.render(pm)
    if scale > 1:
        big = pm.scaled(
            size.width() * scale, size.height() * scale,
            Qt.KeepAspectRatio, Qt.SmoothTransformation,
        )
        big.save(path)
    else:
        pm.save(path)
    panel.shutdown()


def _shoot_proc(path: str, mode: str = "proc") -> None:
    """离屏渲染进程面板：mock 用来看版式，-live 连真实数据一起验采集。"""
    if mode.startswith("procs-live"):
        import sensors as sensors_mod

        data = sensors_mod.top_processes()
    else:
        data = _mock_procs()
    panel = ProcTopPanel()
    panel._on_data(data)
    if mode.endswith("-mem"):
        panel.set_view("mem")
    panel.setWindowOpacity(1.0)
    size = panel.size()
    pm = QPixmap(size)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    wall = QLinearGradient(0, 0, size.width(), size.height())
    wall.setColorAt(0.0, QColor("#3a4a63"))
    wall.setColorAt(0.5, QColor("#26313f"))
    wall.setColorAt(1.0, QColor("#171e28"))
    painter.fillRect(pm.rect(), wall)
    painter.end()
    panel.render(pm)
    pm.save(path)
    panel.shutdown()


def _shoot(path: str, state: str, scroll: float = 0.0) -> None:
    if state.startswith("ports"):
        _shoot_ports(path, state, scroll)
        return
    if state.startswith("proc"):
        _shoot_proc(path, state)
        return
    if state.startswith("todo"):
        _shoot_todo(path, state)
        return
    w = _mock_widget()
    w.phase = 0.35
    w._clock = 3.2
    if state == "collapsed":
        w.setGeometry(0, 0, STRIP_W, STRIP_H)
    elif state == "boost":
        w._boost_running = True
        w._boost_ratio = 0.62
    elif state == "eye":
        w.cfg["eye_on"] = True
        w.cfg["auto_boost"] = True
    else:
        w.setGeometry(0, 0, CARD_W + SIDE, w.card_h + 2 * SIDE)
    if state != "collapsed":
        w.setGeometry(0, 0, CARD_W + SIDE, w.card_h + 2 * SIDE)

    size = w.size()
    pm = QPixmap(size)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    wall = QLinearGradient(0, 0, size.width(), size.height())
    wall.setColorAt(0.0, QColor("#3a4a63"))
    wall.setColorAt(0.5, QColor("#26313f"))
    wall.setColorAt(1.0, QColor("#171e28"))
    painter.fillRect(pm.rect(), wall)
    painter.end()
    w.render(pm)
    pm.save(path)


def _single_instance() -> object:
    """同名互斥体，避免重复启动出现多个面板。"""
    try:
        import ctypes

        handle = ctypes.windll.kernel32.CreateMutexW(None, False, "DeskMonitorWidget_Mutex")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return handle
    except Exception:
        return True


def main() -> int:
    args = sys.argv[1:]

    # 提权子进程：不建 QApplication、不抢单实例互斥体、不露窗口。
    # 上面那个 --kill-port 由 elevate_kill() 用 runas 拉起，只干一件事然后就退。
    if "--kill-port" in args:
        try:
            port = int(args[args.index("--kill-port") + 1])
        except (ValueError, IndexError):
            return 2
        ok, _msg, _need = ports.stop(port)
        return 0 if ok else 1

    # 同上，进程看板释放的是「某个 PID」而不是「某个端口」
    if "--kill-pid" in args:
        try:
            pid = int(args[args.index("--kill-pid") + 1])
        except (ValueError, IndexError):
            return 2
        ok, _msg, _need = ports.stop_pid(pid)
        return 0 if ok else 1

    app = QApplication(args)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("系统监控")

    if "--shot" in args:
        path = args[args.index("--shot") + 1]
        state = "expanded"
        if "--state" in args:
            state = args[args.index("--state") + 1]
        scroll = 0.0
        if "--scroll" in args:
            try:
                scroll = float(args[args.index("--scroll") + 1])
            except (ValueError, IndexError):
                scroll = 0.0
        # 自检渲染要跟实际运行同一个关注列表，否则「常用服务」区永远是出厂那 8 个，
        # 截出来的图跟你屏幕上看到的不一致，验了个寂寞
        try:
            cfg = MonitorWidget._load_config()
            ports.set_focus(cfg.get("focus_ports") or ports.DEFAULT_FOCUS)
        except Exception:
            pass
        _shoot(path, state, scroll)
        return 0

    guard = _single_instance()
    if guard is None:
        return 0

    # 护眼滤镜改的是显卡 LUT，进程退出前一定要还原，否则屏幕会一直偏黄
    app.aboutToQuit.connect(restore_gamma)

    w = MonitorWidget()
    w.show()
    _ = guard  # 保持互斥体句柄存活
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
