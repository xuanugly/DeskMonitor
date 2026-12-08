# -*- coding: utf-8 -*-
"""护眼模块：仿「护眼宝」的色温滤镜 + 控制面板 + 用眼提醒。

设计参照护眼宝（HuYanBao）：
  · 五种推荐色（浅黄 / 黄 / 绿 / 橙红 / 夜间），每个色带一句作用说明
  · 「颜色调节」渐变滑杆，冷 → 暖连续可调
  · 「智能护眼中」——按昼夜节律自动调节色温
  · 「夜间助眠」——夜间自动加深
  · 连续用眼到点后，屏幕右下角弹出休息提示
"""
from __future__ import annotations

import atexit
import math
import time

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

# ---------------------------------------------------------------- 基础工具


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def cursor_hwnd() -> int:
    """光标下最上层窗口句柄（Win32 物理坐标，避免 Qt 缓存失真）。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return int(user32.WindowFromPoint(pt) or 0)
    except Exception:
        return 0


def pick_font(candidates: list[str], fallback: str = "Segoe UI") -> str:
    families = set(QFontDatabase.families())
    for name in candidates:
        if name in families:
            return name
    return fallback


FONT_UI = "Microsoft YaHei UI"
FONT_NUM = "Segoe UI"
_fonts_ready = False


def ensure_fonts() -> None:
    """QFontDatabase 必须在 QGuiApplication 之后访问，这里做延迟初始化。"""
    global FONT_UI, FONT_NUM, _fonts_ready
    if _fonts_ready:
        return
    _fonts_ready = True
    FONT_UI = pick_font(["Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI Variable Text", "Segoe UI"])
    FONT_NUM = pick_font(["Segoe UI Variable Display", "Segoe UI", "Microsoft YaHei UI"])

# 与主面板统一的暗色玻璃质感
TEXT_HI = QColor(255, 255, 255, 242)
TEXT_MID = QColor(255, 255, 255, 176)
TEXT_LOW = QColor(255, 255, 255, 132)
TEXT_DIM = QColor(255, 255, 255, 92)

ACCENT = QColor("#FBBF24")       # 琥珀，与主面板"护眼"按钮一致
ACCENT_SOFT = QColor(251, 191, 36)
MINT = QColor("#5EEAD4")


def _ease_out(t: float) -> float:
    t = clamp(t, 0.0, 1.0)
    return 1.0 - (1.0 - t) ** 3


def _rounded(rect: QRectF, r: float) -> QPainterPath:
    path = QPainterPath()
    path.addRoundedRect(rect, r, r)
    return path


def kelvin_to_rgb(kelvin: float) -> tuple[int, int, int]:
    """色温 → 白点 RGB（Tanner Helland 近似）。"""
    t = clamp(kelvin, 1000, 12000) / 100.0
    if t <= 66:
        r = 255.0
    else:
        r = 329.698727446 * ((t - 60) ** -0.1332047592)
    if t <= 66:
        g = 99.4708025861 * math.log(t) - 161.1195681661
    else:
        g = 288.1221695283 * ((t - 60) ** -0.0755148492)
    if t >= 66:
        b = 255.0
    elif t <= 19:
        b = 0.0
    else:
        b = 138.5177312231 * math.log(t - 10) - 305.0447927307
    return (
        int(clamp(r, 0, 255)),
        int(clamp(g, 0, 255)),
        int(clamp(b, 0, 255)),
    )


# ------------------------------------------------------------------ 颜色模型
#
# 实测：护眼宝走的是显卡 gamma LUT（GetDeviceGammaRamp 读出来是一条线性
# 乘性曲线）。13:18、推荐色 + 智能护眼 + 夜间助眠 时它的白点是
#     (249, 240, 224)      → 通道增益 0.976 / 0.941 / 0.878
# 而纯黑仍然是 (0,0,0)——乘性缩放不抬黑场，所以暗色内容不会被蒙上一层灰。
#
# 早先我们的实现是"铺一层半透明色膜"：白底颜色勉强对得上，但黑场被抬高
# （0 → (83,77,67)），深色背景整体发灰发闷，看起来就和护眼宝不是一回事。
# 这里改成同一套乘性模型，白点按护眼宝实测值校准。
#
# WHITE_ANCHORS = (色温, 该档位下"纯白会变成的颜色")

WHITE_ANCHORS = [
    (6500, (253, 254, 250)),   # 冷端：基本不偏色
    (4600, (249, 240, 224)),   # 浅黄 = 护眼宝「推荐色」白天实测白点
    (3400, (251, 228, 188)),   # 黄
    (2400, (252, 212, 184)),   # 橙红
    (1900, (166, 167, 174)),   # 夜间：整体压暗，不偏色
]


def white_at(kelvin: float) -> tuple[int, int, int]:
    """色温 → 该档位下纯白变成的颜色（滤镜白点）。"""
    k = clamp(kelvin, WHITE_ANCHORS[-1][0], WHITE_ANCHORS[0][0])
    for (k1, c1), (k2, c2) in zip(WHITE_ANCHORS, WHITE_ANCHORS[1:]):
        if k2 <= k <= k1:
            t = (k1 - k) / max(k1 - k2, 1e-6)
            return _blend(c1, c2, t)
    return WHITE_ANCHORS[0][1]


def _mix(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _blend(c1, c2, t: float) -> tuple[int, int, int]:
    return (
        int(round(_mix(c1[0], c2[0], t))),
        int(round(_mix(c1[1], c2[1], t))),
        int(round(_mix(c1[2], c2[2], t))),
    )


def overlay_params(tint, strength: float) -> tuple[tuple[int, int, int], float]:
    """备用通道：把白点换算成"叠加色 + 不透明度"（显卡 LUT 不可用时兜底）。

    只用 source-over 叠一层纯色，白底结果 F = 255 + (tint-255)*strength，
    叠加色 C 与不透明度 a 满足 255*(1-a) + C*a = F，即 C = 255 - (255-F)/a。
    a 取能满足 C>=0 的最小值（= (255-min(F))/255），暗部抬升量就只有 a*C，
    比"大面积浅色蒙版"干净得多。
    """
    f = [255.0 + (c - 255.0) * clamp(strength, 0.0, 1.0) for c in tint]
    a = (255.0 - min(f)) / 255.0
    if a <= 0.004:
        return (255, 255, 255), 0.0
    c = [clamp(255.0 - (255.0 - v) / a, 0.0, 255.0) for v in f]
    return (int(round(c[0])), int(round(c[1])), int(round(c[2]))), a


# 滑块渐变用的展示色（只做 UI，不参与滤镜计算）
SLIDER_STOPS = [
    (0.00, (206, 238, 255)),
    (0.39, (255, 246, 206)),
    (0.63, (255, 226, 122)),
    (0.85, (255, 178, 118)),
    (1.00, (252, 132, 84)),
]


# 护眼宝的五个推荐色（作用说明按其原始文案风格着写）
# tint = 面板上的色卡展示色；white = 该档位下纯白实际变成的颜色（滤镜用）
PRESETS = [
    {
        "name": "浅黄",
        "kelvin": 4600,
        "tint": (255, 246, 196),
        "white": (249, 240, 224),
        "strength": 1.0,
        "desc": "柔和的暖黄，接近纸张的阅读感，日常办公最舒服。",
    },
    {
        "name": "黄",
        "kelvin": 3400,
        "tint": (255, 226, 122),
        "white": (251, 228, 188),
        "strength": 1.0,
        "desc": "模拟防蓝光眼镜的效果，适合对蓝光刺激敏感的眼睛。",
    },
    {
        "name": "绿",
        "kelvin": 6500,
        "tint": (108, 214, 148),
        "white": (223, 246, 231),
        "strength": 1.0,
        "desc": "降低红光刺激，长时间读文档、写代码时更耐看。",
    },
    {
        "name": "橙红",
        "kelvin": 2400,
        "tint": (252, 132, 84),
        "white": (252, 212, 184),
        "strength": 1.0,
        "desc": "强效滤蓝光，适合夜间或关灯后使用。",
    },
    {
        "name": "夜间",
        "kelvin": 1900,
        "tint": (86, 90, 104),
        "white": (166, 167, 174),
        "strength": 1.0,
        "desc": "整体压暗、几乎不偏色，全黑环境下不刺眼。",
    },
]

KELVIN_COLD = 6500
KELVIN_WARM = 2400   # 滑杆暖端止于"橙红"，"夜间"作为独立色卡单独选

DEFAULT_EYE = {
    "eye_on": False,
    "eye_kelvin": 3400,
    "eye_strength": 1.0,
    "eye_tint": (249, 240, 224),
    "eye_dim": 0.0,
    "eye_preset": 1,
    "eye_smart": True,
    "eye_night": False,
    "rest_on": True,
    "rest_minutes": 45,
}


def circadian_kelvin(when: time.struct_time | None = None) -> int:
    """智能护眼：按昼夜节律给出目标色温。

    仿护眼宝「推荐色」——白天不是把滤镜关掉，而是停在浅黄（4600K）：
    画面偏黄但通透；傍晚转"黄"，入夜转"橙红"。整条曲线只在
    浅黄 ↔ 橙红 之间走，不会滑向近白色，也不会滑到"夜间"那种压暗档。
    """
    st = when or time.localtime()
    hour = st.tm_hour + st.tm_min / 60.0
    points = [
        (0.0, 2400),    # 深夜：橙红，滤蓝光最强
        (5.0, 2450),
        (6.5, 3200),    # 天亮，逐步回浅
        (8.0, 4300),
        (9.5, 4600),
        (16.0, 4600),   # 白天：浅黄，全程开着
        (18.0, 4200),   # 日落
        (19.5, 3700),
        (21.0, 3100),
        (22.5, 2650),
        (24.0, 2400),
    ]
    for (h1, k1), (h2, k2) in zip(points, points[1:]):
        if h1 <= hour <= h2:
            ratio = (hour - h1) / max(h2 - h1, 1e-6)
            ratio = ratio * ratio * (3 - 2 * ratio)
            return int(round(k1 + (k2 - k1) * ratio))
    return 4600


def smart_color(when: time.struct_time | None = None) -> tuple[int, int, int]:
    """智能护眼此刻应使用的白点。"""
    return white_at(circadian_kelvin(when))


# ---------------------------------------------------------------- 全屏滤镜
#
# 和护眼宝一样走显卡 gamma LUT：逐通道乘性缩放，黑场保持纯黑、暗部不发灰。
# 驱动 / HDR 环境下拿不到 LUT 时，退回铺一层全屏半透明色膜。

_dcs: list[int] = []
_ramp_owned = False
_saved: dict[int, bytes] = {}
_applied: tuple[float, float, float] | None = None   # 我们最后写进去的那组增益


def _display_dcs() -> list[int]:
    """每台显示器一个 DC —— gamma 是逐屏的。

    主屏直接用 GetDC(None)（最稳）；其余屏幕用 CreateDC("DISPLAY", 设备名)，
    拿到的 DC 万一写不进 LUT 也不影响主屏。
    """
    global _dcs
    if _dcs:
        return _dcs
    found: list[int] = []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        user32.GetDC.restype = wintypes.HDC
        gdi32.CreateDCW.restype = wintypes.HDC

        dc = user32.GetDC(None)
        if dc:
            found.append(int(dc))

        class MONITORINFOEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

        proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
            ctypes.POINTER(wintypes.RECT), wintypes.LPARAM,
        )

        def _cb(hmon, hdc, lprc, data):
            mi = MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                if not (mi.dwFlags & 1):        # MONITORINFOF_PRIMARY
                    extra = gdi32.CreateDCW("DISPLAY", mi.szDevice, None, None)
                    if extra:
                        found.append(int(extra))
            return True

        user32.EnumDisplayMonitors(None, None, proc(_cb), 0)
    except Exception:
        pass
    _dcs = found
    return _dcs


def set_gamma(gains: tuple[float, float, float] | list[float]) -> bool:
    """把通道增益写进显卡 LUT。返回是否至少有一台显示器写成功。"""
    try:
        import ctypes
        from ctypes import wintypes

        gdi32 = ctypes.windll.gdi32
        gdi32.SetDeviceGammaRamp.argtypes = [wintypes.HDC, ctypes.c_void_p]
        gdi32.SetDeviceGammaRamp.restype = wintypes.BOOL
        ramp = (wintypes.WORD * 768)()
        for ch in range(3):
            g = max(0.0, min(1.6, float(gains[ch])))
            for i in range(256):
                ramp[ch * 256 + i] = max(0, min(65535, int(round(i * g * 257))))
        ok = False
        for dc in _display_dcs():
            if gdi32.SetDeviceGammaRamp(wintypes.HDC(dc), ctypes.byref(ramp)):
                ok = True
        return ok
    except Exception:
        return False


def _snapshot_ramp() -> None:
    """记住动 LUT 之前的原样（别的护眼软件可能已经设过色）。"""
    try:
        import ctypes
        from ctypes import wintypes

        gdi32 = ctypes.windll.gdi32
        gdi32.GetDeviceGammaRamp.argtypes = [wintypes.HDC, ctypes.c_void_p]
        gdi32.GetDeviceGammaRamp.restype = wintypes.BOOL
        _saved.clear()
        for dc in _display_dcs():
            ramp = (wintypes.WORD * 768)()
            if gdi32.GetDeviceGammaRamp(wintypes.HDC(dc), ctypes.byref(ramp)):
                _saved[dc] = ctypes.string_at(ctypes.byref(ramp), 768 * 2)
    except Exception:
        pass


def _read_ramp(dc: int) -> bytes | None:
    try:
        import ctypes
        from ctypes import wintypes

        gdi32 = ctypes.windll.gdi32
        gdi32.GetDeviceGammaRamp.argtypes = [wintypes.HDC, ctypes.c_void_p]
        gdi32.GetDeviceGammaRamp.restype = wintypes.BOOL
        ramp = (wintypes.WORD * 768)()
        if gdi32.GetDeviceGammaRamp(wintypes.HDC(dc), ctypes.byref(ramp)):
            return ctypes.string_at(ctypes.byref(ramp), 768 * 2)
    except Exception:
        pass
    return None


def _write_ramp(dc: int, ramp) -> bool:
    try:
        import ctypes
        from ctypes import wintypes

        gdi32 = ctypes.windll.gdi32
        gdi32.SetDeviceGammaRamp.argtypes = [wintypes.HDC, ctypes.c_void_p]
        gdi32.SetDeviceGammaRamp.restype = wintypes.BOOL
        return bool(gdi32.SetDeviceGammaRamp(wintypes.HDC(dc), ctypes.byref(ramp)))
    except Exception:
        return False


def _still_ours() -> bool:
    """当前 LUT 是否仍是我们写进去的那组值。

    护眼宝这类软件会按时间自己改 LUT。如果它在我们运行期间接管了，
    退出时再按旧快照写回去，就把别人的颜色抹掉了 —— 所以要靠这个判定让路。
    """
    if _applied is None:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        for dc in _display_dcs():
            data = _read_ramp(dc)
            if data is None:
                continue
            arr = (wintypes.WORD * 768).from_buffer_copy(data)
            for ch in range(3):
                want = int(round(255 * _applied[ch] * 257))
                if abs(int(arr[ch * 256 + 255]) - want) > 400:
                    return False
            return True
    except Exception:
        pass
    return False


def _ramp_linear(data: bytes) -> bool:
    """这组 LUT 是不是"没做过任何调整"的直线。

    系统在某些时刻（切用户、锁屏恢复、驱动重置、部分全屏切换）会把 LUT
    刷回线性；而护眼软件接管时写进来的是一条有弯的曲线。两者要分开对待：
    前者应该重写，后者应该让路。
    """
    try:
        import ctypes
        from ctypes import wintypes

        arr = (wintypes.WORD * 768).from_buffer_copy(data)
        for ch in range(3):
            for i in (0, 64, 128, 192, 255):
                if abs(int(arr[ch * 256 + i]) - i * 257) > 320:
                    return False
        return True
    except Exception:
        return False


def check_ramp(gains: tuple[float, float, float] | None) -> str:
    """看门狗：我们现在到底还算不算在管这块屏幕。

    "ok"      还是我们写的那组，正常
    "reset"   被系统刷成线性了 —— 屏幕变回原色，但用户以为护眼还开着
    "stolen"  被别的护眼软件改成了另一条曲线 —— 该让路，不能抢
    """
    if gains is None:
        return "ok"
    try:
        import ctypes
        from ctypes import wintypes

        saw = False
        for dc in _display_dcs():
            data = _read_ramp(dc)
            if data is None:
                continue
            saw = True
            arr = (wintypes.WORD * 768).from_buffer_copy(data)
            same = True
            for ch in range(3):
                want = int(round(255 * gains[ch] * 257))
                if abs(int(arr[ch * 256 + 255]) - want) > 400:
                    same = False
                    break
            if same:
                continue
            return "reset" if _ramp_linear(data) else "stolen"
        return "ok" if saw else "ok"
    except Exception:
        return "ok"


def restore_gamma(animate: bool = True) -> None:
    """退出 / 关闭护眼时还原屏幕颜色。

    两点比"一把写回"更妥当：
    1. 当前 LUT 已被别的护眼软件改写 → 直接让路，不碰。
    2. 用 ~200ms 渐变回到原样，避免屏幕突然变亮刺眼。
    """
    global _ramp_owned, _applied
    if not _ramp_owned:
        return
    try:
        import ctypes
        from ctypes import wintypes

        # 别人接管了 LUT：不要覆盖别人的颜色
        if _saved and not _still_ours():
            _ramp_owned = False
            _applied = None
            _saved.clear()
            return

        if _saved:
            targets = dict(_saved)
        else:
            lin = (wintypes.WORD * 768)()
            for ch in range(3):
                for i in range(256):
                    lin[ch * 256 + i] = i * 257
            targets = {dc: ctypes.string_at(ctypes.byref(lin), 768 * 2)
                       for dc in _display_dcs()}

        starts: dict[int, object] = {}
        dsts: dict[int, object] = {}
        for dc, data in targets.items():
            dsts[dc] = (wintypes.WORD * 768).from_buffer_copy(data)
            cur = _read_ramp(dc)
            starts[dc] = (wintypes.WORD * 768).from_buffer_copy(cur if cur else data)

        frames = 12 if animate else 1
        for i in range(1, frames + 1):
            t = i / frames
            t = t * t * (3.0 - 2.0 * t)      # smoothstep，收尾更柔和
            for dc in dsts:
                buf = (wintypes.WORD * 768)()
                s, d = starts[dc], dsts[dc]
                for k in range(768):
                    buf[k] = int(round(s[k] + (d[k] - s[k]) * t))
                _write_ramp(dc, buf)
            if frames > 1:
                time.sleep(0.017)

        _ramp_owned = False
        _applied = None
        _saved.clear()
    except Exception:
        pass


class EyeCareOverlay(QWidget):
    """全屏护眼滤镜：优先改显卡 LUT，失败则退回全屏半透明色膜。"""

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setWindowTitle("护眼滤镜")
        self._layers: list[tuple[QColor, int]] = []
        self._gains: tuple[float, float, float] | None = None
        self._mode = "idle"      # idle / gamma / overlay
        atexit.register(restore_gamma)

    def _relayout(self) -> None:
        rect = None
        for screen in QGuiApplication.screens():
            geo = screen.geometry()
            rect = geo if rect is None else rect.united(geo)
        if rect is not None and rect != self.geometry():
            self.setGeometry(rect)

    # -------- 对外接口：白点 + 强度 + 压暗
    def apply(self, tint, strength: float, dim: float) -> None:
        global _ramp_owned, _applied
        if isinstance(tint, QColor):
            white = (tint.red(), tint.green(), tint.blue())
        else:
            white = tuple(int(v) for v in tint)
        strength = clamp(strength, 0.0, 1.0)
        dim = clamp(dim, 0.0, 1.0)

        f = [255.0 + (c - 255.0) * strength for c in white]
        gains = [v / 255.0 for v in f]
        if dim > 0.0:
            gains = [g * (1.0 - 0.62 * dim) for g in gains]

        if all(abs(g - 1.0) < 0.002 for g in gains):
            self._off()
            return

        if not _ramp_owned:
            _snapshot_ramp()
        if set_gamma(gains):
            _ramp_owned = True
            _applied = tuple(gains)
            self._gains = tuple(gains)
            self._mode = "gamma"
            self._layers = []
            if self.isVisible():
                self.hide()
            return

        # ---- 兜底：全屏半透明色膜
        self._mode = "overlay"
        self._gains = None
        film, alpha = overlay_params(white, strength)
        base_alpha = int(round(alpha * 255))
        layers: list[tuple[QColor, int]] = []
        if base_alpha > 1:
            c = QColor(*film)
            c.setAlpha(base_alpha)
            layers.append((c, base_alpha))
        dim_alpha = int(96 * dim)
        if dim_alpha > 1:
            layers.append((QColor(0, 0, 0, dim_alpha), dim_alpha))
        self._layers = layers
        if not layers:
            self.hide()
            return
        self._relayout()
        self.show()
        self.raise_()
        self.update()

    def verify(self) -> str:
        """看门狗入口：现在我们还在不在管这块屏幕。

        只在 LUT 模式下有意义 —— 铺色膜是我们的窗口，系统刷不掉。
        """
        if self._mode != "gamma" or self._gains is None:
            return "ok"
        return check_ramp(self._gains)

    def abandon(self) -> None:
        """让路：别的护眼软件接管了 LUT。

        这时候既不能还原（会把人家的颜色抹掉），也不该继续声称"我在护眼"，
        所以只把内部状态清干净 —— 屏幕留给别人。
        """
        global _ramp_owned, _applied
        _ramp_owned = False
        _applied = None
        _saved.clear()
        self._mode = "idle"
        self._gains = None
        self._layers = []
        if self.isVisible():
            self.hide()

    def _off(self) -> None:
        restore_gamma()
        self._mode = "idle"
        self._gains = None
        self._layers = []
        if self.isVisible():
            self.hide()

    def paintEvent(self, event) -> None:  # noqa: N802
        if not self._layers:
            return
        p = QPainter(self)
        for color, _a in self._layers:
            p.fillRect(self.rect(), color)
        p.end()


# ---------------------------------------------------------------- 控制面板


PANEL_W = 300
PANEL_H = 468
PAD = 20

DIV1_Y = 148
SLIDER_TITLE_Y = 160
SLIDER_CY = 194
DOTS_CY = 226
DOT_R = 11
DOT_NAMES_Y = 241
DESC_Y = 272
DIV2_Y = 302
ROWS = [("night", 312), ("smart", 354), ("rest", 396)]
FOOTER_Y = 446


class EyeCarePanel(QWidget):
    """仿护眼宝的护眼设置面板。"""

    changed = Signal(dict)
    closed = Signal()

    def __init__(self, state: dict) -> None:
        super().__init__(
            None,
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setMouseTracking(True)
        self.setWindowTitle("护眼设置")
        ensure_fonts()
        self.state = dict(DEFAULT_EYE)
        self.state.update(state or {})

        self._drag_slider = False
        self._hover: str | None = None
        self._appear = 1.0
        self._side = "left"          # 面板贴在主控件的哪一侧
        self._anchor = QPoint(0, 0)

        self._anim = QTimer(self)
        self._anim.setInterval(16)
        self._anim.timeout.connect(self._tick)

        self.resize(PANEL_W, PANEL_H)

    # -------- 状态

    def set_state(self, state: dict) -> None:
        self.state.update(state)
        self.update()

    def _emit(self) -> None:
        self.changed.emit(dict(self.state))
        self.update()

    # -------- 出现 / 消失动画

    def popup(self, anchor: QRectF | object, side: str = "left") -> None:
        """anchor: 主面板的屏幕矩形；side: 面板出现在其左侧还是右侧。"""
        self._side = side
        ax = int(anchor.x()) if not isinstance(anchor, tuple) else 0
        try:
            ax = int(anchor.x())
            ay = int(anchor.y())
            aw = int(anchor.width())
            ah = int(anchor.height())
        except AttributeError:
            ax, ay, aw, ah = [int(v) for v in anchor]
        y = ay + max(0, (ah - PANEL_H) // 2)
        y = max(8, min(y, QGuiApplication.primaryScreen().availableGeometry().bottom() - PANEL_H - 8))
        if side == "left":
            x = ax - PANEL_W - 12
            if x < 8:
                x, self._side = ax + aw + 12, "right"
        else:
            x = ax + aw + 12
            if x + PANEL_W > QGuiApplication.primaryScreen().availableGeometry().right() - 8:
                x, self._side = ax - PANEL_W - 12, "left"
        self._anchor = QPoint(x, y)
        self._appear = 0.0
        self.setGeometry(x, y, PANEL_W, PANEL_H)
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._anim.start()

    def hovered(self) -> bool:
        return cursor_hwnd() == int(self.winId())

    def dismiss(self) -> None:
        self._anim.stop()
        self.hide()

    def fade_out(self) -> None:
        self._closing = True
        self._anim.start()

    def _tick(self) -> None:
        if getattr(self, "_closing", False):
            self._appear -= 0.12
            if self._appear <= 0:
                self._appear = 0.0
                self._closing = False
                self._anim.stop()
                self.hide()
                self.closed.emit()
                return
        else:
            if self._appear >= 1.0:
                self._anim.stop()
                return
            self._appear = min(1.0, self._appear + 0.11)
        e = _ease_out(self._appear)
        offset = int((1 - e) * 14)
        dx = offset if self._side == "left" else -offset
        self.move(self._anchor.x() + dx, self._anchor.y())
        self.setWindowOpacity(e)
        self.update()

    # -------- 交互

    def _dot_centers(self) -> list[QPointF]:
        n = len(PRESETS)
        left, right = PAD + 6, PANEL_W - PAD - 6
        step = (right - left) / (n - 1)
        return [QPointF(left + i * step, DOTS_CY) for i in range(n)]

    def _slider_rect(self) -> QRectF:
        return QRectF(PAD, SLIDER_CY - 14, PANEL_W - 2 * PAD, 28)

    def _knob_ratio(self) -> float:
        k = float(self.state.get("eye_kelvin", 3400))
        return clamp((KELVIN_COLD - k) / (KELVIN_COLD - KELVIN_WARM), 0.0, 1.0)

    def _power_rect(self) -> QRectF:
        return QRectF(PANEL_W - PAD - 82, 15, 54, 22)

    def _row_rect(self, key: str) -> QRectF:
        for k, y in ROWS:
            if k == key:
                return QRectF(PAD, y, PANEL_W - 2 * PAD, 34)
        return QRectF()

    def _toggle_rect(self, key: str) -> QRectF:
        r = self._row_rect(key)
        return QRectF(r.right() - 44, r.center().y() - 11, 44, 22)

    def _hit(self, pos: QPointF) -> str | None:
        if QRectF(PANEL_W - 42, 12, 30, 28).contains(pos):
            return "close"
        if self._power_rect().adjusted(-4, -4, 4, 4).contains(pos):
            return "power"
        if self._slider_rect().adjusted(0, -6, 0, 6).contains(pos):
            return "slider"
        for i, c in enumerate(self._dot_centers()):
            if (pos.x() - c.x()) ** 2 + (pos.y() - c.y()) ** 2 <= (DOT_R + 8) ** 2:
                return f"dot{i}"
        for key, _y in ROWS:
            if self._row_rect(key).contains(pos):
                return key
        return None

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        pos = event.position()
        hit = self._hit(pos)
        if hit == "close":
            self.fade_out()
            self.closed.emit()
            return
        if hit == "slider":
            self._drag_slider = True
            self._apply_slider(pos.x())
            return
        if hit == "power":
            self.state["eye_on"] = not bool(self.state.get("eye_on"))
            self._emit()
            return
        if hit and hit.startswith("dot"):
            idx = int(hit[3:])
            p = PRESETS[idx]
            self.state.update(
                eye_preset=idx,
                eye_kelvin=p["kelvin"],
                eye_tint=p["tint"],
                eye_strength=p["strength"],
                eye_on=True,
                eye_smart=False,
                eye_night=False,
            )
            self._emit()
            return
        if hit == "night":
            self.state["eye_night"] = not self.state.get("eye_night", False)
            self._emit()
            return
        if hit == "smart":
            self.state["eye_smart"] = not self.state.get("eye_smart", False)
            if self.state["eye_smart"]:
                self.state["eye_on"] = True
            self._emit()
            return
        if hit == "rest":
            opts = [30, 45, 60, 90]
            cur = int(self.state.get("rest_minutes", 45))
            nxt = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 45
            self.state["rest_minutes"] = nxt
            self.state["rest_on"] = True
            self._emit()
            return

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_slider:
            self._apply_slider(event.position().x())
            return
        hit = self._hit(event.position())
        if hit != self._hover:
            self._hover = hit
            self.setCursor(Qt.PointingHandCursor if hit else Qt.ArrowCursor)
            self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_slider = False

    def _apply_slider(self, x: float) -> None:
        left, right = PAD, PANEL_W - PAD
        ratio = clamp((x - left) / (right - left), 0.0, 1.0)
        kelvin = int(round(KELVIN_COLD - (KELVIN_COLD - KELVIN_WARM) * ratio))
        self.state.update(
            eye_kelvin=kelvin,
            eye_tint=white_at(kelvin),
            eye_strength=1.0,
            eye_preset=None,
            eye_on=True,
            eye_smart=False,   # 手动拖过滑杆就以手动色温为准，不再被节律覆盖
            eye_night=False,
        )
        self._emit()

    # -------- 绘制

    def _text(
        self, p: QPainter, x: float, y: float, text: str, size: float, color: QColor,
        weight=QFont.Normal, width: float = 0.0, align=Qt.AlignLeft, num: bool = False,
        spacing: float = 0.0,
    ) -> None:
        f = QFont(FONT_NUM if num else FONT_UI)
        f.setPixelSize(int(round(size)))
        f.setWeight(weight)
        if spacing:
            f.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
        p.setFont(f)
        p.setPen(color)
        if width:
            p.drawText(QRectF(x, y, width, size * 1.7), int(align) | int(Qt.AlignVCenter), text)
        else:
            p.drawText(QPointF(x, y), text)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        rect = QRectF(0, 0, PANEL_W, PANEL_H)

        # 阴影
        p.setPen(Qt.NoPen)
        for i in range(14, 0, -1):
            a = int(26 * (1 - i / 14) ** 1.8)
            if a <= 0:
                continue
            p.setBrush(QColor(0, 0, 0, a))
            p.drawPath(_rounded(rect.adjusted(-i, -i + 3, i, i + 3), 20 + i * 0.5))

        # 玻璃底
        path = _rounded(rect, 20)
        p.setBrush(QColor(15, 17, 23))
        p.drawPath(path)
        p.save()
        p.setClipPath(path)
        bg = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        bg.setColorAt(0.0, QColor(33, 37, 49))
        bg.setColorAt(0.42, QColor(21, 24, 32))
        bg.setColorAt(1.0, QColor(12, 14, 19))
        p.fillRect(rect, bg)
        glow = QRadialGradient(QPointF(rect.center().x(), 30), 240)
        glow.setColorAt(0.0, QColor(251, 191, 36, 26))
        glow.setColorAt(1.0, QColor(251, 191, 36, 0))
        p.fillRect(rect, glow)
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawPath(_rounded(rect.adjusted(0.5, 0.5, -0.5, -0.5), 20))

        on = bool(self.state.get("eye_on"))

        # 标题
        self._text(p, PAD, 21, "护眼", 13, TEXT_HI, QFont.DemiBold, spacing=0.6)

        # 开关药丸（点击可开关）
        pill = self._power_rect()
        hover_power = self._hover == "power"
        if on:
            p.setPen(QPen(QColor(94, 234, 212, 110), 1))
            p.setBrush(QColor(94, 234, 212, 34 if hover_power else 24))
        else:
            p.setPen(QPen(QColor(255, 255, 255, 40 if hover_power else 28), 1))
            p.setBrush(QColor(255, 255, 255, 16 if hover_power else 10))
        p.drawRoundedRect(pill, 11, 11)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(94, 234, 212) if on else QColor(255, 255, 255, 120))
        p.drawEllipse(QPointF(pill.left() + 11, pill.center().y()), 2.6, 2.6)
        self._text(
            p, pill.left() + 18, pill.top(), "已开启" if on else "已关闭", 9,
            QColor(94, 234, 212, 240) if on else TEXT_LOW,
            QFont.Medium, width=pill.width() - 20,
        )
        # 关闭按钮
        cx, cy = PANEL_W - 22, 26
        hover_close = self._hover == "close"
        if hover_close:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 22))
            p.drawEllipse(QPointF(cx, cy), 11, 11)
        p.setPen(QPen(TEXT_LOW if not hover_close else TEXT_HI, 1.4, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(cx - 3.6, cy - 3.6), QPointF(cx + 3.6, cy + 3.6))
        p.drawLine(QPointF(cx + 3.6, cy - 3.6), QPointF(cx - 3.6, cy + 3.6))

        self._paint_logo(p, on)
        self._paint_slider(p, on)
        self._paint_dots(p)
        self._paint_rows(p, on)

        # 分隔线
        p.setPen(QPen(QColor(255, 255, 255, 18), 1))
        p.drawLine(QPointF(PAD, DIV1_Y), QPointF(PANEL_W - PAD, DIV1_Y))
        p.drawLine(QPointF(PAD, DIV2_Y), QPointF(PANEL_W - PAD, DIV2_Y))

        # 底部提示
        self._text(
            p, PAD, FOOTER_Y, "20-20-20 法则：每用眼 20 分钟，远眺 6 米外 20 秒",
            9.5, QColor(255, 255, 255, 150), QFont.Normal, spacing=0.1,
        )
        p.end()

    def _paint_logo(self, p: QPainter, on: bool) -> None:
        cx, cy, r = PANEL_W / 2, 78, 30
        # 外圈光晕
        halo = QRadialGradient(QPointF(cx, cy), r + 26)
        c = QColor(ACCENT_SOFT)
        c.setAlpha(58 if on else 20)
        halo.setColorAt(0.0, c)
        halo.setColorAt(1.0, QColor(251, 191, 36, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(QPointF(cx, cy), r + 26, r + 26)

        # 同心弧线
        p.setBrush(Qt.NoBrush)
        for i, rr in enumerate((r + 6, r + 13, r + 20)):
            a = (70 - i * 16) if on else (34 - i * 8)
            p.setPen(QPen(QColor(251, 191, 36, a), 1.2, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(QRectF(cx - rr, cy - rr, 2 * rr, 2 * rr), 40 * 16, 110 * 16)
            p.drawArc(QRectF(cx - rr, cy - rr, 2 * rr, 2 * rr), 220 * 16, 110 * 16)

        # 圆底
        disc = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
        if on:
            disc.setColorAt(0.0, QColor(251, 191, 36, 46))
            disc.setColorAt(1.0, QColor(245, 158, 11, 30))
        else:
            disc.setColorAt(0.0, QColor(255, 255, 255, 20))
            disc.setColorAt(1.0, QColor(255, 255, 255, 12))
        p.setPen(QPen(QColor(251, 191, 36, 120 if on else 40), 1.2))
        p.setBrush(disc)
        p.drawEllipse(QPointF(cx, cy), r, r)

        # 眼睛图形
        eye_color = QColor(251, 191, 36) if on else QColor(255, 255, 255, 120)
        p.setPen(QPen(eye_color, 2.0, Qt.SolidLine, Qt.RoundCap))
        lens = QPainterPath()
        lens.moveTo(cx - 16, cy)
        lens.quadTo(cx, cy - 13, cx + 16, cy)
        lens.quadTo(cx, cy + 13, cx - 16, cy)
        p.setBrush(Qt.NoBrush)
        p.drawPath(lens)
        p.setPen(Qt.NoPen)
        p.setBrush(eye_color)
        p.drawEllipse(QPointF(cx, cy), 5.4, 5.4)
        p.setBrush(QColor(15, 17, 23, 235))
        p.drawEllipse(QPointF(cx + 1.8, cy - 1.6), 2.1, 2.1)

        # 状态文案
        smart = bool(self.state.get("eye_smart"))
        if not on:
            label, color = "护眼已关闭", TEXT_LOW
        elif smart:
            label, color = "智能护眼中", QColor(94, 234, 212, 235)
        else:
            label, color = f"护眼中 · {int(self.state.get('eye_kelvin', 3400))}K", QColor(251, 191, 36, 235)
        w = 180
        fm = QFontMetrics(QFont(FONT_UI))
        label_w = fm.horizontalAdvance(label)
        tx = cx - label_w / 2
        if on and smart:
            pulse = 0.5 + 0.5 * math.sin(time.monotonic() * 2.2)
            p.setPen(Qt.NoPen)
            dot = QColor(MINT)
            dot.setAlpha(int(120 + 110 * pulse))
            p.setBrush(dot)
            p.drawEllipse(QPointF(tx - 9, 125), 2.2, 2.2)
        self._text(p, cx - w / 2, 122, label, 10, color, QFont.DemiBold, width=w,
                   align=Qt.AlignHCenter, spacing=0.3)

    def _paint_slider(self, p: QPainter, on: bool) -> None:
        kelvin = int(self.state.get("eye_kelvin", 3400))
        self._text(p, PAD, SLIDER_TITLE_Y, "颜色调节", 10.5, TEXT_MID, QFont.Medium, spacing=0.4)
        # 上面状态行已经报过色温，这里只留数字，别再重复"暖/冷"的字眼
        self._text(
            p, PANEL_W - PAD - 110, SLIDER_TITLE_Y, f"{kelvin}K", 10,
            QColor(251, 191, 36, 235) if on else TEXT_LOW, QFont.Medium,
            width=110, align=Qt.AlignRight, num=True, spacing=0.2,
        )

        left, right = PAD, PANEL_W - PAD
        track = QRectF(left, SLIDER_CY - 3, right - left, 6)
        grad = QLinearGradient(left, 0, right, 0)
        for pos, c in SLIDER_STOPS:
            grad.setColorAt(pos, QColor(*c))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawRoundedRect(track, 3, 3)
        if not on:
            p.setBrush(QColor(10, 12, 17, 150))
            p.drawRoundedRect(track, 3, 3)

        ratio = self._knob_ratio()
        kx = left + (right - left) * ratio
        # 已选区间加深描边
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 150), 1.2))
        p.drawRoundedRect(track.adjusted(-0.5, -0.5, 0.5, 0.5), 3.5, 3.5)

        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 90))
        p.drawEllipse(QPointF(kx, SLIDER_CY + 1.2), 8.4, 8.4)
        p.setBrush(QColor(255, 255, 255))
        p.drawEllipse(QPointF(kx, SLIDER_CY), 7.6, 7.6)
        p.setBrush(QColor(251, 191, 36) if on else QColor(180, 185, 195))
        p.drawEllipse(QPointF(kx, SLIDER_CY), 4.2, 4.2)

    def _paint_dots(self, p: QPainter) -> None:
        cur = self.state.get("eye_preset")
        centers = self._dot_centers()
        # 智能护眼时色卡不"选中"，但要知道此刻用的是哪一档，用青色细环标出来
        smart = bool(self.state.get("eye_smart")) and bool(self.state.get("eye_on"))
        active = None
        if smart and cur is None:
            k = float(self.state.get("eye_kelvin", 4600))
            active = min((0, 1, 3), key=lambda i: abs(PRESETS[i]["kelvin"] - k))
        for i, (c, preset) in enumerate(zip(centers, PRESETS)):
            selected = cur == i
            color = QColor(*preset["tint"])
            # 夜间档的色本身很暗，直接画在深色面板上几乎看不见，色点单独提亮
            if color.lightness() < 70:
                color = color.lighter(240)
            if selected:
                ring = QColor(251, 191, 36)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(251, 191, 36, 40))
                p.drawEllipse(c, DOT_R + 6, DOT_R + 6)
                p.setPen(QPen(ring, 1.6))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(c, DOT_R + 3.4, DOT_R + 3.4)
            elif active == i:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(94, 234, 212, 30))
                p.drawEllipse(c, DOT_R + 5, DOT_R + 5)
                p.setPen(QPen(QColor(94, 234, 212, 210), 1.3))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(c, DOT_R + 2.8, DOT_R + 2.8)
            p.setPen(QPen(QColor(255, 255, 255, 34), 1))
            p.setBrush(color)
            p.drawEllipse(c, DOT_R, DOT_R)

            name_color = QColor(251, 191, 36) if selected else (
                QColor(94, 234, 212, 235) if active == i else TEXT_MID
            )
            self._text(
                p, c.x() - 26, DOT_NAMES_Y, preset["name"], 9.5, name_color,
                QFont.Medium if (selected or active == i) else QFont.Normal,
                width=52, align=Qt.AlignHCenter,
            )

        idx = cur if isinstance(cur, int) and 0 <= cur < len(PRESETS) else None
        if smart and active is not None:
            desc = f"智能护眼中：此刻用「{PRESETS[active]['name']}」，随时间自动加深。"
        elif idx is None:
            desc = "拖动滑杆自定义色温，右上角开关可随时关闭护眼。"
        else:
            desc = PRESETS[idx]["desc"]
        f = QFont(FONT_UI)
        f.setPixelSize(10)
        p.setFont(f)
        p.setPen(TEXT_LOW)
        fm = QFontMetrics(f)
        line, lines = "", []
        for ch in desc:
            if fm.horizontalAdvance(line + ch) > PANEL_W - 2 * PAD - 4:
                lines.append(line)
                line = ch
            else:
                line += ch
        lines.append(line)
        for i, ln in enumerate(lines[:2]):
            p.drawText(QPointF(PAD + 1, DESC_Y + i * 14), ln)

    def _paint_rows(self, p: QPainter, on: bool) -> None:
        night = bool(self.state.get("eye_night"))
        smart = bool(self.state.get("eye_smart"))
        rest_on = bool(self.state.get("rest_on", True))
        minutes = int(self.state.get("rest_minutes", 45))

        # 夜间助眠 / 智能护眼都依赖护眼总开关，关掉时整行变暗，避免"看着开着其实没生效"
        p.save()
        if not on:
            p.setOpacity(0.42)
        y = self._row_rect("night")
        self._text(p, PAD, y.center().y() - 7, "夜间助眠", 10.5, TEXT_HI, QFont.Medium, spacing=0.3)
        self._text(
            p, PAD, y.center().y() + 4, "日落后自动加深色温，帮助入眠", 9, TEXT_LOW,
        )
        self._paint_toggle(p, self._toggle_rect("night"), night)

        # 智能护眼
        y = self._row_rect("smart")
        self._text(p, PAD, y.center().y() - 7, "智能护眼", 10.5, TEXT_HI, QFont.Medium, spacing=0.3)
        self._text(
            p, PAD, y.center().y() + 4, "按昼夜节律自动调节，白天清透、夜里温暖", 9, TEXT_LOW,
        )
        self._paint_toggle(p, self._toggle_rect("smart"), smart)
        p.restore()

        # 休息提醒按时间走，与滤镜无关，不跟着变暗
        y = self._row_rect("rest")
        self._text(p, PAD, y.center().y() - 7, "休息提醒", 10.5, TEXT_HI, QFont.Medium, spacing=0.3)
        self._text(
            p, PAD, y.center().y() + 4, "连续用眼到点，右下角弹出提醒", 9, TEXT_LOW,
        )
        box = self._toggle_rect("rest")
        box = QRectF(box.left() - 26, box.top() - 2, 70, box.height() + 4)
        p.setPen(QPen(QColor(251, 191, 36, 70) if rest_on else QColor(255, 255, 255, 26), 1))
        p.setBrush(QColor(251, 191, 36, 30) if rest_on else QColor(255, 255, 255, 12))
        p.drawRoundedRect(box, 7, 7)
        self._text(
            p, box.left(), box.top() - 2, f"每 {minutes} 分钟", 9,
            QColor(251, 191, 36) if rest_on else TEXT_LOW, QFont.Medium,
            width=box.width(), align=Qt.AlignHCenter,
        )

    def _paint_toggle(self, p: QPainter, r: QRectF, on: bool) -> None:
        p.setPen(Qt.NoPen)
        if on:
            grad = QLinearGradient(r.topLeft(), r.bottomRight())
            grad.setColorAt(0.0, QColor("#FCD34D"))
            grad.setColorAt(1.0, QColor("#F59E0B"))
            p.setBrush(grad)
        else:
            p.setBrush(QColor(255, 255, 255, 34))
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        knob_r = r.height() / 2 - 2.5
        kx = r.right() - knob_r - 3 if on else r.left() + knob_r + 3
        p.setBrush(QColor(255, 255, 255, 248) if on else QColor(255, 255, 255, 150))
        p.drawEllipse(QPointF(kx, r.center().y()), knob_r, knob_r)


# ---------------------------------------------------------------- 用眼提醒


REMIND_W = 344
REMIND_H = 104


class RestReminder(QWidget):
    """右下角滑出的用眼提醒卡片（仿护眼宝的休息提示）。"""

    snoozed = Signal(int)
    closed = Signal()

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setWindowTitle("用眼提醒")
        ensure_fonts()
        self._total = 20.0
        self._left = 20.0
        self._t = 0.0
        self._phase = "idle"     # idle / in / show / out
        self._minutes = 45
        self._hover_btn = False
        self._hover_close = False
        self._btn_rect = QRectF(REMIND_W - 84, REMIND_H - 44, 68, 27)
        self._close_rect = QRectF(REMIND_W - 30, 2, 28, 26)

        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

    # -------- 控制

    def popup(self, minutes: int, rest_seconds: int = 20) -> None:
        self._minutes = minutes
        self._total = float(rest_seconds)
        self._left = float(rest_seconds)
        self._t = 0.0
        self._phase = "in"
        scr = QGuiApplication.primaryScreen().availableGeometry()
        self._base = QPoint(
            scr.right() - REMIND_W - 24,
            scr.bottom() - REMIND_H - 24,
        )
        self.setGeometry(self._base.x(), self._base.y() + 40, REMIND_W, REMIND_H)
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._timer.start()

    def _dismiss(self, notify: bool = True) -> None:
        self._phase = "out"
        self._notify = notify

    # -------- 动画与倒计时

    def _tick(self) -> None:
        dt = 0.04
        if self._phase == "in":
            self._t = min(1.0, self._t + dt / 0.34)
            e = 1 - (1 - self._t) ** 4
            self.move(self._base.x(), self._base.y() + int((1 - e) * 40))
            self.setWindowOpacity(e)
            if self._t >= 1.0:
                self._phase = "show"
        elif self._phase == "show":
            self._left -= dt
            if self._left <= 0:
                self._dismiss()
        elif self._phase == "out":
            self._t = max(0.0, self._t - dt / 0.26)
            e = self._t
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
        hover = self._btn_rect.contains(event.position())
        hover_close = self._close_rect.contains(event.position())
        if hover != self._hover_btn or hover_close != self._hover_close:
            self._hover_btn = hover
            self._hover_close = hover_close
            self.setCursor(Qt.PointingHandCursor if (hover or hover_close) else Qt.ArrowCursor)
            self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        if self._btn_rect.contains(event.position()):
            self.snoozed.emit(10)
        elif not self._close_rect.contains(event.position()):
            return
        self._dismiss()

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

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        rect = QRectF(0, 0, REMIND_W, REMIND_H)

        p.setPen(Qt.NoPen)
        for i in range(12, 0, -1):
            a = int(30 * (1 - i / 12) ** 1.8)
            if a <= 0:
                continue
            p.setBrush(QColor(0, 0, 0, a))
            p.drawPath(_rounded(rect.adjusted(-i, -i + 3, i, i + 3), 17 + i * 0.5))

        path = _rounded(rect, 17)
        p.setBrush(QColor(18, 20, 27))
        p.drawPath(path)
        p.save()
        p.setClipPath(path)
        bg = QLinearGradient(rect.topLeft(), rect.bottomRight())
        bg.setColorAt(0.0, QColor(44, 38, 26))
        bg.setColorAt(0.55, QColor(26, 26, 30))
        bg.setColorAt(1.0, QColor(16, 18, 24))
        p.fillRect(rect, bg)
        glow = QRadialGradient(QPointF(28, 20), 190)
        glow.setColorAt(0.0, QColor(251, 191, 36, 52))
        glow.setColorAt(1.0, QColor(251, 191, 36, 0))
        p.fillRect(rect, glow)
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(251, 191, 36, 66), 1))
        p.drawPath(_rounded(rect.adjusted(0.5, 0.5, -0.5, -0.5), 17))

        # 左侧倒计时环
        cx, cy, r = 44, REMIND_H / 2, 21
        p.setPen(QPen(QColor(255, 255, 255, 26), 3.6, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(QRectF(cx - r, cy - r, 2 * r, 2 * r), 90 * 16, -360 * 16)
        ratio = clamp(self._left / max(self._total, 1e-6), 0.0, 1.0)
        if ratio > 0.001:
            grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
            grad.setColorAt(0.0, QColor("#FCD34D"))
            grad.setColorAt(1.0, QColor("#F59E0B"))
            p.setPen(QPen(grad, 3.6, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(QRectF(cx - r, cy - r, 2 * r, 2 * r), 90 * 16, -int(ratio * 360 * 16))

        ec = QColor(251, 191, 36, 238)
        p.setPen(QPen(ec, 1.6, Qt.SolidLine, Qt.RoundCap))
        p.setBrush(Qt.NoBrush)
        lens = QPainterPath()
        lens.moveTo(cx - 8.5, cy)
        lens.quadTo(cx, cy - 7.2, cx + 8.5, cy)
        lens.quadTo(cx, cy + 7.2, cx - 8.5, cy)
        p.drawPath(lens)
        p.setPen(Qt.NoPen)
        p.setBrush(ec)
        p.drawEllipse(QPointF(cx, cy), 3.0, 3.0)

        # 文案
        self._text(p, 78, 34, f"已经用眼 {self._minutes} 分钟", 12.5, TEXT_HI, QFont.DemiBold)
        self._text(p, 78, 56, "看向 6 米外，让眼睛放松 20 秒", 10, TEXT_MID)
        self._text(
            p, 78, 78, f"还剩 {max(0, int(round(self._left)))} 秒", 9,
            QColor(251, 191, 36, 220), QFont.Medium, num=True,
        )

        # 稍后按钮
        b = self._btn_rect
        p.setPen(QPen(QColor(251, 191, 36, 150 if self._hover_btn else 90), 1))
        p.setBrush(QColor(251, 191, 36, 52 if self._hover_btn else 26))
        p.drawRoundedRect(b, 8, 8)
        self._text(
            p, b.left(), b.top() - 1, "稍后提醒", 9.5,
            QColor(255, 226, 160) if self._hover_btn else QColor(251, 211, 120),
            QFont.Medium, width=b.width(), align=Qt.AlignHCenter,
        )

        # 关闭：直接结束这次提醒，不让用户被"只能推迟"绑住
        x = REMIND_W - 17
        y = 15
        p.setPen(QPen(QColor(255, 255, 255, 150 if self._hover_close else 90), 1.3, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(x - 3.2, y - 3.2), QPointF(x + 3.2, y + 3.2))
        p.drawLine(QPointF(x + 3.2, y - 3.2), QPointF(x - 3.2, y + 3.2))
        p.end()
