# -*- coding: utf-8 -*-
"""端口与服务面板。

一块常驻屏幕侧边的玻璃卡，回答开发时最常问的三个问题：
  · 我关心的端口，现在有服务在听吗
  · 听着的话是谁（进程 + PID），是不是只绑了 127.0.0.1
  · 8080 被别的软件占了？那一行就在「常用服务」里直接显示罪魁祸首

设计约束：
  · 扫描全程在工作线程里 —— 首次 net_connections 要 700ms，绝不能卡 UI
  · 面板关掉就停定时器，关掉期间零开销
  · 结束进程要两步确认，且动手前重新校验 pid 归属
"""

from __future__ import annotations

import threading
import time
import unicodedata

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QThread, QTimer, Signal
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
from PySide6.QtWidgets import QMenu, QWidget

import psutil
import netinfo
import ports
from eyecare import (
    FONT_NUM,
    FONT_UI,
    TEXT_DIM,
    TEXT_HI,
    TEXT_LOW,
    TEXT_MID,
    _rounded,
    ensure_fonts,
)

# ---------------------------------------------------------------- 版式

PANEL_W = 344
PAD = 16
ROW_H = 30
# 组头（"我的项目 · 3"）比数据行矮一截：它是标题，不是数据。
# 跟 ROW_H 一样高的话，折叠起来的组看起来和展开的空行没区别。
GROUP_H = 22
# 「未启动 N 个 · 8080 5173 …」那行也是 22px：它是一条摘要，不是一行端口
IDLE_H = 22
HEAD_DIV = 150         # 头部高度：标题 + 副标题 + 地址卡 + 两行状态图例，图例固定不滚
LEGEND_CY = 124        # 图例中线（在头部里，跟着头部一起固定）
NET_Y = 48             # 地址卡顶端
NET_H = 52             # 地址卡高度（两行：局域网 / 公网）
FOOTER_H = 30          # 底部提示条高度：它固定不滚，列表在它上面滚
SCROLL_STEP = 90       # 一格滚轮滚 3 行，且滚完吸附到整行

# 列位置（都在 PANEL_W = 344 的坐标系里）
# 这一组数字两个分区共用：服务名列即使没有名字也照样留白，列的横坐标绝不随内容变化，
# 否则上下两个列表的进程名会错开 60px，看着就不是同一张表了。
COL_DOT = PAD + 5
COL_PORT = PAD + 16
W_PORT = 44
COL_LABEL = PAD + 62
W_LABEL = 52
COL_PROC = PAD + 120
W_PROC = 100             # 够放 com.docker.backend（95px + 省略判定余量）
COL_PID = PAD + 230      # 右对齐到 278，右边 282 起才轮到药丸/「仅本机」
W_PID = 32
COL_BADGE = PANEL_W - PAD          # 右对齐基准

TEAL = QColor("#5EEAD4")
GREEN = QColor("#34D399")
# 冷灰蓝：表示「没在跑」。刻意不用红/橙——没启动是常态，不是故障，红会让你误以为出事了
IDLE_INK = QColor(148, 163, 184)
ORANGE = QColor("#FBBF24")
RED = QColor("#FB7185")

MENU_QSS = """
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

DLG_QSS = """
QInputDialog, QDialog { background-color: #1b1f27; }
QLabel { color: #e7edf6; font-size: 12px; }
QLineEdit, QSpinBox {
    background: rgba(255,255,255,0.07);
    border: 1px solid rgba(255,255,255,0.14);
    border-radius: 7px;
    padding: 5px 8px;
    color: #e7edf6;
    selection-background-color: rgba(56,189,248,0.35);
}
QPushButton {
    background: rgba(255,255,255,0.10);
    border: none;
    border-radius: 7px;
    padding: 5px 16px;
    color: #e7edf6;
    font-size: 12px;
}
QPushButton:hover { background: rgba(56,189,248,0.28); }
"""


# ---------------------------------------------------------------- 分享地址

# 「这个端口是不是 HTTP 服务」只决定分享时要不要补 http://。
# 宁可少补也别补错 —— 给 MySQL 地址前面加个 http:// 比只写 host:port
# 更误导，所以这里只收窄范围明确的几种，其余一律老实写 host:port。
WEB_PORTS = {
    80, 443, 3000, 4173, 5000, 5173, 7001, 8000, 8080, 8081,
    8443, 8888, 9000, 9090, 48080,
}
WEB_PROCS = (
    "java", "javaw", "node", "python", "pythonw", "dotnet", "nginx",
    "httpd", "caddy", "uvicorn", "gunicorn", "deno", "bun",
)


def _disp_width(text: str) -> int:
    """终端里一个汉字占两格。按显示宽度算，中文名那一列才不会歪。"""
    return sum(
        2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text
    )


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _disp_width(text))


# ---------------------------------------------------------------- 工作线程


class ScanWorker(QThread):
    """按需扫描。主线程只管 request()，结果走信号回来。"""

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
        ports.warmup()
        while not self._stop:
            self._wake.wait(0.4)
            if self._stop:
                break
            if not self._pending:
                continue
            self._pending = False
            self._wake.clear()
            try:
                data = ports.scan()
            except Exception as exc:  # 采集层已经兜过底，这里再兜一次
                data = {"error": str(exc)}
            self.done.emit(data)

    def stop(self) -> None:
        self._stop = True
        self._wake.set()


class _PubBridge(QObject):
    """普通线程 -> UI 线程的信号桥。

    公网查询用 QThread 也能做，但它是**可能卡 10 秒**的任务：断网时三个源各等
    3.5 秒。用 QThread 就得在退出时等它，等不到就是
    "QThread: Destroyed while thread is still running"，直接崩在退出路径上。
    换成 daemon 线程：进程退就退，不等它；信号照常排队回主线程。
    """

    done = Signal(str)


class KillWorker(QThread):
    """结束进程可能阻塞到 2.5 秒（等它自己退），不能放主线程。"""

    done = Signal(bool, str, bool)

    def __init__(self, port: int) -> None:
        super().__init__()
        self.port = port

    def run(self) -> None:  # noqa: D401
        try:
            ok, msg, need_admin = ports.stop(self.port)
        except Exception as exc:
            ok, msg, need_admin = False, f"结束失败：{exc}", False
        self.done.emit(ok, msg, need_admin)


class ElevateWorker(QThread):
    """借管理员权限把活干完：拉起 UAC -> 等端口释放 -> 报结果。

    UAC 是系统级弹窗，用户可能要过几秒才点，所以这里等到 20 秒；
    中途取消（返回码 5/1223）会立刻结束，不会一直挂着。
    """

    done = Signal(bool, str)

    def __init__(self, port: int) -> None:
        super().__init__()
        self.port = port

    def run(self) -> None:  # noqa: D401
        try:
            ok, msg = ports.elevate_kill(self.port)
        except Exception as exc:
            ok, msg = False, f"提权失败：{exc}"
        if not ok:
            self.done.emit(False, msg)
            return
        for _ in range(80):                     # 20 秒，250ms 一次
            time.sleep(0.25)
            if not ports.is_listening(self.port):
                self.done.emit(True, f"已结束 {self.port} 的进程")
                return
        self.done.emit(False, "没等到结果，可能取消了权限请求")


# ---------------------------------------------------------------- 面板


class PortPanel(QWidget):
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
        self.setWindowTitle("端口与服务")
        ensure_fonts()

        self.data: dict | None = None
        self._items: list[dict] = []
        self._h = 200
        self._hover = -1
        self._hot = ""                 # close / refresh
        self._armed_port = 0           # 已被点了第一次、等待确认的端口
        self._arm_until = 0.0
        self._kill_worker: KillWorker | None = None
        self._kill_port = 0            # 正在结束的端口，提权重试要用
        self._elev_worker: ElevateWorker | None = None
        self._note = ""
        self._note_hi = False
        self._note_until = 0.0
        self._side = "left"
        self._anchor = QRectF(0, 0, 0, 0)
        self._keep_alive = None        # 由主程序注入：光标在宿主卡片上也算"还在看"
        self._focus_changed = None     # 由主程序注入：常用端口被改后落盘
        self._last_hover = time.monotonic()
        self._scanning = False
        self._req_ts = 0.0             # 本轮扫描请求发出的时刻，用来发现线程卡死
        self._spin_until = 0.0
        self._appear = 0.0
        self._closing = False
        self._scroll = 0.0             # 列表垂直滚动偏移（像素）
        self._scroll_max = 0.0
        self._content_h = 0            # 全部条目的自然高度，用来算滚动范围
        self._menu_open = False        # 右键菜单弹出期间不许自动收起
        # 三组其它端口的展开状态，只活这个会话：折叠是"我现在想清静一下"，
        # 不是偏好设置，落进 config.json 只会让下次打开时莫名其妙少一半行。
        # 默认只展开"我的项目"——那才是用户自己起的服务，另外两组 99% 时间是噪音。
        self._collapsed = {
            ports.GROUP_MINE: False,
            ports.GROUP_DEV: True,
            ports.GROUP_SYS: True,
        }
        self._hover_group = -1         # 鼠标下的组头（items 下标），-1 = 没有
        # 未启动端口默认压成一行；展开后逐个显示占位行。只活会话，不进 config。
        self._show_idle = False
        self._hover_idle = False

        # 地址卡：局域网地址每 20 秒复核一次（DHCP 续租、换 WiFi 都会变），
        # 公网地址缓存 15 分钟，两者都不是"打开面板才算一次"的东西。
        self._ips: list[dict] = []
        self._ip = ""
        self._pub = ""
        self._net_hover = ""           # lan / pub：地址卡里正被悬停的那一行
        self._ip_ts = 0.0
        self._pub_ts = 0.0             # 上次问公网地址的时刻（失败也记，退避 60 秒）
        self._pub_tried = False        # 问过一次没有：用来区分"检测中"和"取不到"
        self._pub_busy = False
        self._pub_bridge = _PubBridge(self)
        self._pub_bridge.done.connect(self._on_public)

        self._worker = ScanWorker()
        self._worker.done.connect(self._on_data)
        self._worker.start()

        self._refresh = QTimer(self)
        # 1 秒一刷：一次全量扫描实测 2~8ms，翻倍到 1 秒不心疼；
        # 2 秒一刷时，别人调完接口再抬头，状态已经变回去了。
        self._refresh.setInterval(1000)
        self._refresh.timeout.connect(self.request)

        self._logic = QTimer(self)
        self._logic.setInterval(200)
        self._logic.timeout.connect(self._tick)

        self._anim = QTimer(self)
        self._anim.setInterval(16)
        self._anim.timeout.connect(self._fade)

        self.resize(PANEL_W, self._h)

        # 地址要在第一次绘制前就位：--shot 离屏截图不跑定时器，
        # 放 _tick 里的话截出来永远是「没有可用网卡」。
        self._refresh_ips(force=True)

    # ------------------------------------------------------------ 数据

    def _ensure_worker(self) -> None:
        """采集线程一旦意外退出，后面所有 request() 都会石沉大海。

        那样面板会**冻在最后一张快照上**：端口明明停了，绿点还在。
        线程不在就换一个新的，代价只有一次 net_connections 预热。
        """
        if self._worker.isRunning():
            return
        try:
            self._worker.done.disconnect(self._on_data)
        except (RuntimeError, TypeError):
            pass
        self._worker = ScanWorker()
        self._worker.done.connect(self._on_data)
        self._worker.start()

    def request(self) -> None:
        if self._scanning:
            return
        self._ensure_worker()
        self._scanning = True
        self._req_ts = time.monotonic()
        # 扫描本身 2ms 就回来，不加一个最短展示时间的话，点「刷新」像没反应
        self._spin_until = time.monotonic() + 0.45
        self._worker.request()
        self.update()

    def _spinning(self) -> bool:
        return self._scanning or time.monotonic() < self._spin_until

    def _on_data(self, data: dict) -> None:
        self._scanning = False
        self.data = data
        self._rebuild()
        self.update()

    # ------------------------------------------------------------ 本机地址

    def _refresh_ips(self, force: bool = False) -> None:
        """重算本机地址。20 秒一次：DHCP 续租、换 WiFi、插网线都会改它。"""
        now = time.monotonic()
        if not force and now - self._ip_ts < 20.0:
            return
        self._ip_ts = now
        try:
            ips = netinfo.local_ips()
        except Exception:
            ips = []
        new_ip = netinfo.primary_ip(ips) if ips else ""
        if ips != self._ips or new_ip != self._ip:
            self._ips = ips
            self._ip = new_ip
            self.update()

    def _ask_public(self) -> None:
        """公网地址：缓存新鲜就用缓存，否则问一次。

        失败退避 60 秒 —— 断网时 public_due() 永远为真，不退避的话每 200ms
        就会起一个线程去撞墙，日志和 CPU 都不好看。
        """
        if self._pub_busy:
            return
        now = time.monotonic()
        if now - self._pub_ts < 60.0:
            return
        if netinfo.public_fresh():
            cached = netinfo.public_cached()
            if cached and cached != self._pub:
                self._pub = cached
                self.update()
            return
        self._pub_ts = now
        self._pub_busy = True
        netinfo.mark_trying(True)
        threading.Thread(target=self._probe_public, daemon=True, name="pub-ip").start()

    def _probe_public(self) -> None:
        """后台线程：问完把结果丢回 UI 线程（只 emit，不碰界面）。"""
        ip = ""
        try:
            ip = netinfo.fetch_public()
        except Exception:
            pass
        netinfo.mark_trying(False)
        self._pub_busy = False
        try:
            self._pub_bridge.done.emit(ip)
        except RuntimeError:
            pass          # 面板已经销毁，这次结果没地方去，丢掉即可

    def _on_public(self, ip: str) -> None:
        self._pub_tried = True
        if ip and ip != self._pub:
            self._pub = ip
            self.update()
        elif not ip:
            self.update()      # 让「取不到」这句话生效

    # ------------------------------------------------------------ 显示 / 隐藏

    def open_at(self, anchor, side: str = "left") -> None:
        try:
            self._anchor = QRectF(
                float(anchor.x()), float(anchor.y()),
                float(anchor.width()), float(anchor.height()),
            )
        except (AttributeError, TypeError):
            self._anchor = QRectF(0, 0, 0, 0)
        self._side = side
        self._last_hover = time.monotonic()
        self._armed_port = 0
        self._note = ""
        self.data = None                    # 先清空：不要展示上次关闭时的旧快照
        self._scroll = 0.0
        self._scroll_max = 0.0
        self._refresh_ips(force=True)       # 地址要在第一帧就有，不能等 20 秒
        self._ask_public()
        self._rebuild()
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

    def dismiss(self) -> None:
        if not self.isVisible() or self._closing:
            return
        self._closing = True
        self._anim.start()

    def shutdown(self) -> None:
        """退出程序时调用：线程不停干净的话，进程会卡在 QThread 析构上。"""
        self._refresh.stop()
        self._logic.stop()
        self._anim.stop()
        try:
            self._worker.stop()
            self._worker.wait(1000)
        except Exception:
            pass
        if self._kill_worker is not None:
            try:
                self._kill_worker.wait(1500)
            except Exception:
                pass
            self._kill_worker = None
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

    # ------------------------------------------------------------ 版式计算

    def _apply_h(self, h: int) -> None:
        h = int(h)
        if h == self._h:
            return
        self._h = h
        self.resize(PANEL_W, h)
        if self.isVisible():
            self._place()

    def _max_h(self) -> int:
        """看板最高多高：留出上下边距，绝不顶到屏幕外。

        其它端口全量渲染后 30 行能到 1000px 以上，必须封顶再靠滚动看。
        """
        try:
            scr = QGuiApplication.primaryScreen().availableGeometry()
            return max(300, int(scr.height()) - 48)
        except Exception:
            return 720

    def _commit_layout(self, natural_h: int) -> None:
        """内容自然高度 -> 面板实际高度 + 滚动范围。

        视口高度取 ROW_H 的整数倍，配合滚动吸附，滚动时永远不会出现半行。
        """
        self._content_h = int(natural_h)
        avail = max(ROW_H, self._max_h() - HEAD_DIV - FOOTER_H)
        content_view = max(ROW_H, self._content_h - HEAD_DIV - FOOTER_H)
        if content_view <= avail:
            # 装得下：完整显示，一点不裁，也不该出现滚动条
            view_h = content_view
        else:
            # 装不下：封顶到整行数，剩下的交给滚轮
            view_h = (avail // ROW_H) * ROW_H
        self._scroll_max = float(max(0, content_view - view_h))
        self._clamp_scroll()
        self._apply_h(HEAD_DIV + FOOTER_H + view_h)

    def _view_rect(self) -> QRectF:
        return QRectF(0, HEAD_DIV + 1, PANEL_W, max(0, self._h - HEAD_DIV - FOOTER_H))

    def _clamp_scroll(self) -> None:
        self._scroll = max(0.0, min(self._scroll, self._scroll_max))

    def _row_starts(self) -> list[float]:
        """每个行/组头顶端对齐视口顶所需的 scroll 值。

        组头也算吸附点：几十行的长列表里，用户滚动时得知道自己停在哪一组，
        否则停在一堆端口号中间根本分不清上面那坨属于谁。
        """
        base = HEAD_DIV + 1
        out: list[float] = []
        for item in self._items:
            if item["kind"] not in ("row", "group", "idle"):
                continue
            s = float(item["y"] - base)
            if 0.0 <= s <= self._scroll_max:
                out.append(s)
        return out

    def _snap_scroll(self, value: float) -> float:
        """吸附到最近的行顶端。

        按像素滚会出现"上半行 + 下半行"的切口，按行吸附后顶部永远是完整的一行，
        滚动手感也更像列表翻页。
        """
        cands = [0.0] + self._row_starts()
        return min(cands, key=lambda c: abs(c - value))

    def _focus_rows(self, d: dict) -> list:
        """关注端口一律按配置顺序出行，没启动的也占一格（同样是绿点）。

        以前没启动的端口被压成一行「6 个未启动 8080 5173 …」，那看着像图例、
        不像状态：启动前后卡片上只有那一行的字数变了一下，位置还在飘。
        现在固定行位，没起来的行只剩"端口号 + 名字"、进程列空着 —— 能不能起来，
        看顶部副标题那句「常用 N/12 在跑」更准，记号只回答"有没有活干"。
        """
        live = {r.port: r for r in (d.get("focus") or [])}
        idle = set(d.get("idle") or [])
        out = []
        for port, label in ports.FOCUS:
            row = live.get(port)
            if row is not None:
                out.append(row)
            elif port in idle:
                row = ports.PortRow(port)
                row.label = label
                row.running = False
                out.append(row)
            # 两个名单都没有 = 被 focus_limit 截掉了，不占位
        return out

    @staticmethod
    def _idle_text(rows: list) -> str:
        """「未启动 9 个 · 6379 8848 27017 1883 48080 80 …」。

        最多列 6 个端口，多的用省略号：这行要说明的是"这些端口我记着、但没起来"，
        不是逐个点名。为了让 9 个端口一个不少而换行，就把这行省下来的高度又赔回去了。
        """
        listed = " ".join(str(r.port) for r in rows[:6])
        more = " …" if len(rows) > 6 else ""
        return f"未启动 {len(rows)} 个 · {listed}{more}"

    def _rebuild(self) -> None:
        items: list[dict] = []
        d = self.data
        if d is None:
            items.append({"kind": "hint", "text": "正在扫描端口…", "y": HEAD_DIV + 20})
            self._items = items
            self._commit_layout(HEAD_DIV + 58)
            return
        if "error" in d:
            items.append(
                {"kind": "hint", "text": "端口读取失败", "y": HEAD_DIV + 20, "color": RED}
            )
            self._items = items
            self._commit_layout(HEAD_DIV + 58)
            return

        y = HEAD_DIV + 10
        focus_rows = self._focus_rows(d)
        others = d.get("others") or []

        # 关注端口一律归「我的项目」，不管它是什么进程：那 12 个端口就是用户自己
        # 配进来的，让 group_of 去猜它们"算不算我的"反而会把同一个 mysqld 拆到
        # 常用区和 3308/33060 两个地方 —— 这正是这次合并要解决的问题。
        running_focus = [r for r in focus_rows if r.running]
        idle_rows = [r for r in focus_rows if not r.running]
        buckets: dict[str, list] = {k: [] for k in ports.GROUP_ORDER}
        for row in others:
            buckets[ports.group_of(row)].append(row)
        # 组内顺序：在跑的关注端口按 FOCUS 配置顺序（用户自己排的），
        # 其它非关注端口按端口升序 —— 位置稳定比"更合理"重要。
        groups = {
            ports.GROUP_MINE: running_focus + sorted(
                buckets[ports.GROUP_MINE], key=lambda r: r.port
            ),
            ports.GROUP_DEV: buckets[ports.GROUP_DEV],
            ports.GROUP_SYS: buckets[ports.GROUP_SYS],
        }

        if not any(groups.values()) and not idle_rows:
            items.append({"kind": "hint", "text": "没有需要关注的端口", "y": y + 2})
            y += 30
        else:
            for key in ports.GROUP_ORDER:
                rows = groups[key]
                mine = key == ports.GROUP_MINE
                has_idle = mine and bool(idle_rows)
                if not rows and not has_idle:
                    continue          # 空组连标题都不出，否则就是三行纯浪费
                collapsed = self._collapsed[key]
                # 折叠起来不代表"这组没事"：组头要能回答"刚才连进来的是哪一组"，
                # 否则用户得把三组挨个展开才能找到那个有活动的端口。
                busy_in_group = sum(1 for r in rows if r.conn or r.hot)
                total = len(rows) + (len(idle_rows) if mine else 0)
                items.append(
                    {
                        "kind": "group",
                        "key": key,
                        "text": ports.GROUP_NAMES[key],
                        # 我的项目混着"没启动"的占位，只说「N 个」看不出跑没跑，
                        # 所以报 running/total；另两组来自 LISTEN 表，必然全在跑。
                        "right": f"{len(rows)}/{total} 在跑" if mine else f"{len(rows)} 个",
                        "count": len(rows),
                        "busy": busy_in_group,
                        "collapsed": collapsed,
                        "y": y,
                    }
                )
                y += GROUP_H
                if collapsed:
                    continue          # 折叠：y 不涨，下面的组紧接着排
                for row in rows:
                    items.append({"kind": "row", "row": row, "y": y, "group": key})
                    y += ROW_H
                if has_idle:
                    # 没启动的端口默认压成一行：9 个空行要吃掉 270px，而它们
                    # 提供的信息只有"这些端口我记着，但没起来"。
                    #
                    # 展开后这一行**仍然保留**（只是不再列端口号），当成这一小段的
                    # 标签：否则一旦展开，那行就没了，用户再也没有东西可点来收起。
                    if self._show_idle:
                        items.append(
                            {
                                "kind": "idle",
                                "text": f"未启动 {len(idle_rows)} 个",
                                "rows": idle_rows,
                                "y": y,
                            }
                        )
                        y += IDLE_H
                        for row in idle_rows:
                            items.append(
                                {"kind": "row", "row": row, "y": y, "group": key}
                            )
                            y += ROW_H
                    else:
                        items.append(
                            {
                                "kind": "idle",
                                "text": self._idle_text(idle_rows),
                                "rows": idle_rows,
                                "y": y,
                            }
                        )
                        y += IDLE_H

        y += 10
        items.append({"kind": "sep", "y": y})
        y += 32
        self._items = items
        self._commit_layout(y)

    # ------------------------------------------------------------ 计时

    def _tick(self) -> None:
        now = time.monotonic()
        self._refresh_ips()      # 内部 20 秒闸门
        self._ask_public()       # 内部 60 秒退避 + 15 分钟缓存
        changed = False
        if self._armed_port and now > self._arm_until:
            self._armed_port = 0
            changed = True
        if self._note and now > self._note_until:
            self._note = ""
            changed = True
        if self._spin_until and now > self._spin_until and not self._scanning:
            self._spin_until = 0.0
            changed = True
        # 6 秒还没回来 = 采集线程卡住或已死。不救的话面板会一直显示上一张快照，
        # 那正是"端口都停了绿点还亮着"的模样
        if self._scanning and now - self._req_ts > 6.0:
            self._scanning = False
            self._spin_until = 0.0
            self._set_note("采集卡住，已重启扫描", bad=True)
            self._ensure_worker()
            changed = True
        if self._under_cursor() or self._keep_alive_hit() or self._menu_open:
            self._last_hover = now
        elif now - self._last_hover > 6.0 and not self._closing:
            # 光标离开 6 秒就收 —— 比护眼面板宽容得多，够读完一轮
            self.dismiss()
            return
        if changed:
            self.update()

    def set_focus_changed(self, fn) -> None:
        """常用端口被增删/排序后回调宿主，好把 focus_ports 写进 config。"""
        self._focus_changed = fn

    # ------------------------------------------------------------ 常用端口

    def _apply_focus(self, pairs) -> None:
        ports.set_focus(pairs)
        self._armed_port = 0
        self._rebuild()          # 先把分组按新顺序摆好，不等扫描回来
        self.request()           # 再让后台按新列表重扫一遍填数据
        if self._focus_changed is not None:
            try:
                self._focus_changed([list(p) for p in ports.FOCUS])
            except Exception:
                pass

    def _toggle_focus(self, row) -> None:
        pairs = list(ports.FOCUS)
        if row.port in ports.FOCUS_LABEL:
            self._apply_focus([(p, l) for p, l in pairs if p != row.port])
            self._set_note(f"{row.port} 已移出常用")
            return
        if len(pairs) >= ports.MAX_FOCUS:
            self._set_note(f"常用端口最多 {ports.MAX_FOCUS} 个", bad=True)
            return
        label = row.label or (row.proc or "").lower().removesuffix(".exe") or str(row.port)
        pairs.append((row.port, label))
        self._apply_focus(pairs)
        # 从「其它监听」里加进来的端口一定正在监听，所以「n/x 在跑」的分子必然 +1。
        # 不把这件事说出来，用户会以为是加入动作把一个服务启动了。
        if row.running:
            self._set_note(f"{row.port} 本来就在监听 · 已加入常用")
        else:
            self._set_note(f"{row.port} 已加入常用（还没启动）")

    def _move_focus(self, port: int, delta: int) -> None:
        pairs = list(ports.FOCUS)
        idx = next((i for i, (p, _) in enumerate(pairs) if p == port), -1)
        j = idx + delta
        if idx < 0 or not 0 <= j < len(pairs):
            return
        pairs[idx], pairs[j] = pairs[j], pairs[idx]
        self._apply_focus(pairs)
        self._set_note(f"{port} 已{'上' if delta < 0 else '下'}移")

    def _add_focus_port(self) -> None:
        """加一个当前没在监听的端口（比如还没启动的 8081）。"""
        from PySide6.QtWidgets import QInputDialog

        dlg = QInputDialog()
        dlg.setWindowTitle("添加关注端口")
        dlg.setLabelText("端口号（1–65535）")
        dlg.setInputMode(QInputDialog.IntInput)
        dlg.setIntRange(1, 65535)
        dlg.setIntValue(8081)
        dlg.setIntStep(1)
        dlg.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        dlg.setStyleSheet(DLG_QSS)
        ok = dlg.exec()
        port = dlg.intValue()
        dlg.deleteLater()
        if not ok:
            return
        if port in ports.FOCUS_LABEL:
            self._set_note(f"{port} 已经在常用里了")
            return
        if len(ports.FOCUS) >= ports.MAX_FOCUS:
            self._set_note(f"常用端口最多 {ports.MAX_FOCUS} 个", bad=True)
            return
        self._apply_focus(list(ports.FOCUS) + [(port, str(port))])
        self._set_note(f"{port} 已加入常用")

    def set_keep_alive(self, fn) -> None:
        """告诉面板：除了我自己这一块，光标停在这些地方也算"还在看"。

        没有它的话，从看板移回卡片、或反过来，两边各算各的离开时间，
        总会有一边以为你走了。
        """
        self._keep_alive = fn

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

    # ------------------------------------------------------------ 命中

    def _row_at(self, pos: QPointF) -> int:
        if not self._view_rect().contains(pos):
            return -1
        for idx, item in enumerate(self._items):
            if item["kind"] != "row":
                continue
            y = item["y"] - self._scroll
            if y <= pos.y() <= y + ROW_H:
                return idx
        return -1

    def _group_at(self, pos: QPointF) -> int:
        """命中分组标题。坐标口径和 `_row_at` 一致（都要减 scroll）。"""
        if not self._view_rect().contains(pos):
            return -1
        for idx, item in enumerate(self._items):
            if item["kind"] != "group":
                continue
            y = item["y"] - self._scroll
            if y <= pos.y() <= y + GROUP_H:
                return idx
        return -1

    def _idle_at(self, pos: QPointF) -> bool:
        """命中「未启动 N 个」那行。整行都是开关，不用只点文字。"""
        if not self._view_rect().contains(pos):
            return False
        for item in self._items:
            if item["kind"] != "idle":
                continue
            y = item["y"] - self._scroll
            if y <= pos.y() <= y + IDLE_H:
                return True
        return False

    def _in_badge(self, pos: QPointF) -> bool:
        return pos.x() >= COL_BADGE - 46

    def _netcard_rect(self) -> QRectF:
        return QRectF(PAD, NET_Y, PANEL_W - 2 * PAD, NET_H)

    def _net_row_at(self, pos: QPointF) -> str:
        """地址卡的上半行是局域网、下半行是公网。"""
        r = self._netcard_rect()
        if not r.contains(pos):
            return ""
        return "lan" if pos.y() < r.center().y() else "pub"

    def _net_addr(self, which: str) -> str:
        return self._ip if which == "lan" else self._pub

    def _btn_rects(self) -> dict[str, QRectF]:
        return {
            "refresh": QRectF(COL_BADGE - 58, 15, 36, 20),
            "close": QRectF(COL_BADGE - 16, 15, 22, 22),
        }

    # ------------------------------------------------------------ 交互

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        hot = ""
        for key, rect in self._btn_rects().items():
            if rect.contains(pos):
                hot = key
        idx = self._row_at(pos)
        net = self._net_row_at(pos)
        gidx = self._group_at(pos)
        idle = self._idle_at(pos)
        if (
            hot != self._hot or idx != self._hover
            or net != self._net_hover or gidx != self._hover_group
            or idle != self._hover_idle
        ):
            self._hot = hot
            self._hover = idx
            self._net_hover = net
            self._hover_group = gidx
            self._hover_idle = idle
            if hot in ("close", "refresh"):
                self.setCursor(Qt.PointingHandCursor)
            elif net and self._net_addr(net):
                self.setCursor(Qt.PointingHandCursor)
            elif gidx >= 0 or idle:
                self.setCursor(Qt.PointingHandCursor)
            elif idx >= 0 and self._is_clickable(idx):
                self.setCursor(Qt.PointingHandCursor)
            else:
                self.setCursor(Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover >= 0 or self._hot or self._net_hover or self._hover_group >= 0 \
                or self._hover_idle:
            self._hover = -1
            self._hot = ""
            self._net_hover = ""
            self._hover_group = -1
            self._hover_idle = False
            self.setCursor(Qt.ArrowCursor)
            self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        delta = event.angleDelta().y()
        if self._scroll_max <= 0 or not delta:
            event.ignore()
            return
        self._scroll = self._snap_scroll(self._scroll - delta / 120.0 * SCROLL_STEP)
        self._clamp_scroll()
        # 行往下走了，鼠标底下的行换了人：按新位置重算高亮，别留旧行的
        try:
            pos = QPointF(self.mapFromGlobal(QCursor.pos()))
            self._hover = self._row_at(pos)
            self._hover_group = self._group_at(pos)
            self._hover_idle = self._idle_at(pos)
        except Exception:
            self._hover = -1
            self._hover_group = -1
            self._hover_idle = False
        self.update()
        event.accept()

    def _is_clickable(self, idx: int) -> bool:
        item = self._items[idx]
        return bool(item["row"].running)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        for key, rect in self._btn_rects().items():
            if rect.contains(pos):
                if key == "close":
                    self.dismiss()
                else:
                    self.request()
                return

        net = self._net_row_at(pos)
        if net:
            if event.button() == Qt.RightButton:
                self._open_net_menu(event.globalPosition().toPoint())
            elif self._net_addr(net):
                self._copy_addr(net)
            return

        # 分组标题先于数据行判定：两者的矩形不重叠，但这是"点一下就变"的开关，
        # 放在前面语义更清楚（组头优先于它下面的行）。
        gidx = self._group_at(pos)
        if gidx >= 0 and event.button() == Qt.LeftButton:
            key = self._items[gidx]["key"]
            self._collapsed[key] = not self._collapsed[key]
            self._rebuild()
            self._clamp_scroll()
            # 展开/折叠会改变内容高度，鼠标底下可能已经不是刚才那个组头了
            self._hover_group = self._group_at(pos)
            self.update()
            return

        # 「未启动 N 个」那行同样是开关：点一下就摊开成逐个占位行
        if self._idle_at(pos):
            if event.button() == Qt.LeftButton:
                self._show_idle = not self._show_idle
                self._rebuild()
                self._clamp_scroll()
                self._hover_idle = self._idle_at(pos)
                self.update()
            return

        idx = self._row_at(pos)
        if idx < 0:
            return
        row = self._items[idx]["row"]

        if event.button() == Qt.RightButton:
            self._open_menu(row, event.globalPosition().toPoint())
            return

        if event.button() != Qt.LeftButton or not row.running:
            return

        # 点了「释放」：第一次是上膛，第二次才真的动手
        if self._in_badge(pos):
            if self._armed_port == row.port and time.monotonic() <= self._arm_until:
                self._kill(row)
            else:
                self._armed_port = row.port
                self._arm_until = time.monotonic() + 3.0
                self.update()
            return

        # 点行复制：给的是「别人能用」的那个地址，不是 localhost。
        # 复制 localhost 只对自己有意义，而这个面板的复制动作八成发生在
        # "把地址发给别人"的时候 —— 少一次回头补 IP 的来回。
        # 口径统一交给 _serve_addr：只绑 127.0.0.1 的端口就复制 127.0.0.1，
        # 复制一个对方明明连不上的局域网 IP，等于把问题推给下一个人。
        addr = self._serve_addr(row)
        QGuiApplication.clipboard().setText(addr)
        if row.local_only:
            self._set_note(f"已复制 {addr} · 此端口只绑本机", bad=True)
        elif not self._ip:
            self._set_note(f"没找到网卡地址，已复制 {addr}", bad=True)
        else:
            self._set_note(f"已复制 {addr}")

    def _set_note(self, text: str, bad: bool = False) -> None:
        self._note = text
        self._note_hi = bad
        self._note_until = time.monotonic() + 2.2
        self.update()

    def _kill(self, row) -> None:
        self._armed_port = 0
        self._kill_port = row.port          # 提权重试要沿用同一个端口，不能依赖线程对象
        self._set_note(f"正在结束 {row.proc or row.pid}…")
        worker = KillWorker(row.port)
        worker.done.connect(self._on_killed)
        worker.finished.connect(self._on_kill_thread_done)
        self._kill_worker = worker
        worker.start()

    def _on_killed(self, ok: bool, msg: str, need_admin: bool = False) -> None:
        if not ok and need_admin:
            # 系统服务跑在 SYSTEM 权限下，普通权限的进程连句柄都打不开。
            # 不逼用户去「以管理员身份重新运行整个程序」，就地借一次权限。
            self._set_note("需要管理员权限，正在请求…")
            worker = ElevateWorker(self._kill_port)
            worker.done.connect(self._on_elevated)
            worker.finished.connect(self._on_elevate_thread_done)
            self._elev_worker = worker
            worker.start()
            return
        self._set_note(msg, bad=not ok)
        self.request()

    def _on_elevated(self, ok: bool, msg: str) -> None:
        self._set_note(msg, bad=not ok)
        self.request()

    def _on_elevate_thread_done(self) -> None:
        if self._elev_worker is not None:
            self._elev_worker.deleteLater()
            self._elev_worker = None

    def _on_kill_thread_done(self) -> None:
        if self._kill_worker is not None:
            self._kill_worker.deleteLater()
            self._kill_worker = None

    def _proc_detail(self, pid: int) -> dict:
        """取一个进程的启动信息：命令行、工作目录、可执行文件。

        为什么需要它：同一台机器上跑三个后端，8080 只有一个，光看「java / PID 17652」
        根本分不清是哪个项目起的 —— 而"改错项目"是每天都会发生的事。
        工作目录基本就等于项目根，比进程名有用得多。

        取不到就留空：系统服务、别的账户的进程不允许读这些，这是常态不是异常。
        所以不抛错、不弹窗，菜单里老老实实写「取不到」。
        """
        info = {"cmd": "", "cwd": "", "exe": "", "parent": ""}
        if pid <= 0:
            return info
        try:
            proc = psutil.Process(pid)
            with proc.oneshot():
                try:
                    info["exe"] = proc.exe() or ""
                except Exception:
                    pass
                try:
                    info["cwd"] = proc.cwd() or ""
                except Exception:
                    pass
                try:
                    argv = proc.cmdline() or []
                    info["cmd"] = " ".join(argv)
                except Exception:
                    pass
            # 服务方式启动的进程（mysqld、nginx、sqlservr）受权限限制，
            # cwd / cmdline 一律读不到 —— 但父进程名通常还能读。
            # "由 services.exe 拉起"至少能说明它是个服务，
            # 而"由 idea64 拉起"就直接回答了"哪个 IDE 的项目"。
            try:
                parent = proc.parent()
                if parent is not None:
                    info["parent"] = parent.name() or ""
            except Exception:
                pass
        except Exception:
            pass
        return info

    # -------------------------------------------------------- 分享地址

    def _host(self) -> str:
        """分享用的主机名。没有网卡地址时退回 localhost，至少本机还能试。"""
        return self._ip or "localhost"

    def _serve_addr(self, row) -> str:
        """这一行「别人拿去就能用」的地址。

        只绑 127.0.0.1 的端口如果写成局域网 IP 就是在骗人 —— 对方一定连不上。
        这种端口老实写 127.0.0.1:port，让「仅本机」这件事跟着地址一起走。
        """
        if row.local_only:
            return f"127.0.0.1:{row.port}"
        host = self._host()
        if row.port in (443, 8443):
            return f"https://{host}:{row.port}"
        low = (row.proc or "").lower()
        if row.port in WEB_PORTS or any(w in low for w in WEB_PROCS):
            return f"http://{host}:{row.port}"
        return f"{host}:{row.port}"

    def _service_text(self) -> tuple[str, int]:
        """把此刻在跑的服务拼成一段能直接贴进微信的文本。

        只列在跑的：没起来的端口写进去，对方照着试只会白问一轮。
        名字左对齐、地址右对齐，贴出去像一张小表，而不是一坨冒号。
        """
        d = self.data or {}
        rows = [r for r in (d.get("focus") or []) if r.running]
        rows += list(d.get("others") or [])

        names = [
            r.label or (r.proc or "").removesuffix(".exe") or str(r.port) for r in rows
        ]
        # 两个 java 占着两个端口时，清单里会出现两行一模一样的「java」，
        # 对方按名字找服务就对不上号。重名的把端口缀在名字后面。
        dup = {n for n in names if names.count(n) > 1}

        entries: list[tuple[str, str, bool]] = []
        for r, name in zip(rows, names):
            if name in dup:
                name = f"{name} {r.port}"
            entries.append((name, self._serve_addr(r), r.local_only))
        if not entries:
            return "", 0

        width = max(_disp_width(e[0]) for e in entries) + 2
        lines = [f"本机服务 · {self._host()}"]
        for name, addr, local_only in entries:
            tail = "   ← 仅本机，别人连不上" if local_only else ""
            lines.append(f"{_pad(name, width)}{addr}{tail}")
        return "\n".join(lines), len(entries)

    def _copy_services(self) -> None:
        text, n = self._service_text()
        if not n:
            self._set_note("此刻没有服务在跑", bad=True)
            return
        QGuiApplication.clipboard().setText(text)
        self._set_note(f"已复制 {n} 个服务地址")

    def _rename_focus(self, row) -> None:
        """给常用端口换个名字。

        进程名是 mysqld、mosquitto，看板上要认出来得先在脑子里翻译一遍。
        名字存进 config.json 的 focus_ports，和顺序一起走。
        """
        from PySide6.QtWidgets import QInputDialog

        cur = row.label or row.proc or str(row.port)
        dlg = QInputDialog()
        dlg.setWindowTitle("重命名")
        dlg.setLabelText(f"{row.port} 在看板上叫什么")
        dlg.setInputMode(QInputDialog.TextInput)
        dlg.setTextValue(cur)
        dlg.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        dlg.setStyleSheet(DLG_QSS)
        ok = dlg.exec()
        name = dlg.textValue().strip()
        dlg.deleteLater()
        if not ok:
            return
        name = (name or (row.proc or str(row.port)))[:12]   # set_focus 也是截 12
        self._apply_focus([(p, name if p == row.port else l) for p, l in ports.FOCUS])
        self._set_note(f"{row.port} 改名为「{name}」")

    def _copy_addr(self, which: str) -> None:
        ip = self._net_addr(which)
        if not ip:
            return
        QGuiApplication.clipboard().setText(ip)
        self._set_note(f"已复制{'局域网' if which == 'lan' else '公网'}地址 {ip}")

    def _open_net_menu(self, gpos) -> None:
        """地址卡右键：列出所有网卡，给虚拟机/VPN 留一条手动选择的路。

        自动挑的那个通常是 Wi-Fi 或网线，但有人就是要把 Docker 或 VPN 的地址
        给出去（比如整套服务跑在 WSL 里）。自动选错的成本很高 ——
        对方连不上，你还得回来一个个试，所以这里把全部候选摊开。
        """
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags() | Qt.FramelessWindowHint)
        menu.setAttribute(Qt.WA_TranslucentBackground, True)
        menu.setStyleSheet(MENU_QSS)
        self._menu_open = True

        acts = []
        for item in self._ips[:8]:
            a = menu.addAction(f"{item['ip']}  ·  {item['iface']}")
            a.setCheckable(True)
            a.setChecked(item["ip"] == self._ip)
            acts.append((a, item["ip"]))
        if not self._ips:
            a = menu.addAction("没有可用的网卡地址")
            a.setEnabled(False)

        menu.addSeparator()
        act_all = menu.addAction("复制全部地址")
        act_all.setEnabled(bool(self._ips) or bool(self._pub))
        # 地址卡本来就管「给别人地址」，服务清单是这个动作的完成形态：
        # 光给 IP 对方还得回来问端口，一次给全就少一轮对话。
        act_svc = menu.addAction("复制全部服务清单")
        act_pub = menu.addAction("重新检测公网地址")

        chosen = menu.exec(gpos)
        menu.deleteLater()
        self._menu_open = False
        self._last_hover = time.monotonic()
        if chosen is None:
            return
        for a, ip in acts:
            if chosen is a:
                QGuiApplication.clipboard().setText(ip)
                self._set_note(f"已复制 {ip}")
                return
        if chosen is act_all:
            lines = [i["ip"] for i in self._ips]
            if self._pub:
                lines.append(self._pub)
            QGuiApplication.clipboard().setText("\n".join(lines))
            self._set_note(f"已复制 {len(lines)} 个地址")
        elif chosen is act_svc:
            self._copy_services()
        elif chosen is act_pub:
            netinfo.reset_public()
            self._pub_ts = 0.0
            self._ask_public()
            self._set_note("正在重新检测公网地址…")

    def _open_menu(self, row, gpos) -> None:
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags() | Qt.FramelessWindowHint)
        menu.setAttribute(Qt.WA_TranslucentBackground, True)
        menu.setStyleSheet(MENU_QSS)
        self._menu_open = True

        # 复制有四个口径，平铺会让菜单一半都是「复制」，所以收进子菜单。
        # 最常用的那个放第一项，同时点整行也是它，右键只是换口径。
        addr = self._serve_addr(row)
        plain = f"{self._host()}:{row.port}"
        d = self.data or {}
        n_serv = sum(1 for r in (d.get("focus") or []) if r.running)
        n_serv += len(d.get("others") or [])

        copy_menu = menu.addMenu("复制地址")
        act_copy = copy_menu.addAction(addr)
        act_copy_plain = None
        if not row.local_only and addr != plain:
            act_copy_plain = copy_menu.addAction(plain)
        act_copy_lo = copy_menu.addAction(f"localhost:{row.port}")
        act_copy_port = copy_menu.addAction(f"端口号 {row.port}")
        copy_menu.addSeparator()
        act_copy_all = copy_menu.addAction(f"全部服务清单 · {n_serv} 个")
        act_copy_all.setEnabled(n_serv > 0)

        act_open = menu.addAction("在浏览器打开")
        act_open.setEnabled(row.running)

        # 启动位置直接写在菜单项上：点右键就能看出这个 8080 是哪个项目起的，
        # 不用先点开、再回头找。路径太长只留尾部（尾部才是项目名）。
        info = self._proc_detail(row.pid) if row.running else {
            "cmd": "", "cwd": "", "exe": "", "parent": ""
        }
        where = info.get("cwd") or info.get("exe") or ""
        if where:
            short = where if len(where) <= 30 else "…" + where[-29:]
            # 读不到工作目录时只有 exe，那就老实写「程序位置」——别把安装路径
            # 说成"启动位置"，否则用户会以为程序是从 bin 目录跑的。
            head = "启动位置" if info.get("cwd") else "程序位置"
            act_info = menu.addAction(f"{head}  {short}")
        elif info.get("parent"):
            act_info = menu.addAction(f"启动位置读不到 · 由 {info['parent']} 拉起")
        else:
            act_info = menu.addAction("启动位置（取不到，可能要管理员权限）")
            act_info.setEnabled(False)
        menu.addSeparator()

        in_focus = row.port in ports.FOCUS_LABEL
        idx = next((i for i, (p, _) in enumerate(ports.FOCUS) if p == row.port), -1)
        act_focus = menu.addAction("移出常用" if in_focus else "加入常用")
        act_focus.setEnabled(in_focus or len(ports.FOCUS) < ports.MAX_FOCUS)
        act_rename = menu.addAction("重命名…")
        act_rename.setEnabled(in_focus)
        act_up = menu.addAction("在常用里上移")
        act_up.setEnabled(idx > 0)
        act_down = menu.addAction("在常用里下移")
        act_down.setEnabled(0 <= idx < len(ports.FOCUS) - 1)
        act_add = menu.addAction("添加关注端口…")
        act_reset = menu.addAction(f"恢复默认 {len(ports.DEFAULT_FOCUS)} 个")

        menu.addSeparator()
        act_kill = menu.addAction(f"结束进程  {row.proc or '未知进程'}")
        act_kill.setEnabled(row.running and row.pid > 0)
        menu.addSeparator()
        act_refresh = menu.addAction("刷新")

        chosen = menu.exec(gpos)
        menu.deleteLater()          # 每次右键都新建菜单，不删会一直挂在父对象上
        self._menu_open = False
        self._last_hover = time.monotonic()   # 选完还在看，别立刻倒计时收起
        if chosen is act_copy:
            QGuiApplication.clipboard().setText(addr)
            if row.local_only:
                # 地址本身已经写成 127.0.0.1 了，但嘴上还得说一句：
                # 否则对方拿到 127.0.0.1 以为是自己机器的问题，来回问三遍。
                self._set_note(f"已复制 {addr} · 此端口只绑本机", bad=True)
            else:
                self._set_note(f"已复制 {addr}")
        elif act_copy_plain is not None and chosen is act_copy_plain:
            QGuiApplication.clipboard().setText(plain)
            self._set_note(f"已复制 {plain}")
        elif chosen is act_copy_all:
            self._copy_services()
        elif chosen is act_copy_lo:
            QGuiApplication.clipboard().setText(f"localhost:{row.port}")
            self._set_note(f"已复制 localhost:{row.port}")
        elif chosen is act_copy_port:
            QGuiApplication.clipboard().setText(str(row.port))
            self._set_note(f"已复制端口号 {row.port}")
        elif chosen is act_open:
            self._open_browser(row.port)
        elif chosen is act_info:
            lines = [f"{row.port} · {row.proc or '未知进程'} · PID {row.pid}"]
            if info.get("cmd"):
                lines.append("命令: " + info["cmd"])
            if info.get("cwd"):
                lines.append("目录: " + info["cwd"])
            if info.get("exe"):
                lines.append("程序: " + info["exe"])
            if info.get("parent"):
                lines.append("父进程: " + info["parent"])
            QGuiApplication.clipboard().setText("\n".join(lines))
            self._set_note("已复制启动信息 · 粘到资源管理器可直达目录")
        elif chosen is act_rename:
            self._rename_focus(row)
        elif chosen is act_focus:
            self._toggle_focus(row)
        elif chosen is act_up:
            self._move_focus(row.port, -1)
        elif chosen is act_down:
            self._move_focus(row.port, +1)
        elif chosen is act_add:
            self._add_focus_port()
        elif chosen is act_reset:
            self._apply_focus(list(ports.DEFAULT_FOCUS))
            self._set_note("已恢复默认常用端口")
        elif chosen is act_kill:
            self._kill(row)
        elif chosen is act_refresh:
            self.request()

    def _open_browser(self, port: int) -> None:
        import webbrowser

        try:
            webbrowser.open(f"http://localhost:{port}")
            self._set_note(f"已打开 localhost:{port}")
        except Exception:
            self._set_note("打不开浏览器", bad=True)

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
        glow.setColorAt(0.0, QColor(94, 234, 212, 26))
        glow.setColorAt(1.0, QColor(94, 234, 212, 0))
        p.fillRect(rect, glow)
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawPath(_rounded(rect.adjusted(0.5, 0.5, -0.5, -0.5), 20))

        self._paint_header(p)
        p.setPen(QPen(QColor(255, 255, 255, 16), 1))
        p.drawLine(QPointF(PAD, HEAD_DIV), QPointF(PANEL_W - PAD, HEAD_DIV))

        # 列表区可滚动：头部与底部提示固定，中间整块上下平移
        vr = self._view_rect()
        p.save()
        p.setClipRect(vr)
        p.translate(0, -self._scroll)
        # 视口在内容坐标系里的上下界（items 的 y 是含表头的绝对坐标）
        top = HEAD_DIV + self._scroll - ROW_H
        bottom = HEAD_DIV + self._scroll + vr.height()
        for idx, item in enumerate(self._items):
            kind = item["kind"]
            if item["y"] < top or item["y"] > bottom:
                continue                     # 视口外的行不画：30 行也没必要全过一遍
            if kind == "row":
                self._paint_row(p, item, idx)
            elif kind == "label":
                self._paint_group(p, item)
            elif kind == "group":
                self._paint_group_header(p, item, idx)
            elif kind == "idle":
                self._paint_idle(p, item)
            elif kind == "hint":
                self._paint_hint(p, item)
            elif kind == "sep":
                p.setPen(QPen(QColor(255, 255, 255, 14), 1))
                p.drawLine(QPointF(PAD, item["y"]), QPointF(PANEL_W - PAD, item["y"]))
        p.restore()

        # 底部渐隐：滚动位置按行吸附，顶部永远是整行；底部偶尔会压到下一行的
        # 上沿，用一层压暗把切口变成"内容还在继续"，顺便提示下面还有
        if self._scroll < self._scroll_max:
            fade_bot = QLinearGradient(0, vr.bottom() - 18, 0, vr.bottom())
            fade_bot.setColorAt(0.0, QColor(17, 21, 27, 0))
            fade_bot.setColorAt(1.0, QColor(17, 21, 27, 248))
            p.fillRect(QRectF(0, vr.bottom() - 18, PANEL_W, 18), fade_bot)

        self._paint_scrollbar(p)
        self._paint_footer(p)
        p.end()

    def _paint_scrollbar(self, p: QPainter) -> None:
        """右侧一根 3px 滑块。没有它，用户不会知道下面还有 24 行。"""
        if self._scroll_max <= 0:
            return
        vr = self._view_rect()
        track = QRectF(PANEL_W - 7, vr.top() + 6, 3, max(24.0, vr.height() - 12))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 20))
        p.drawRoundedRect(track, 1.5, 1.5)
        ratio = vr.height() / (vr.height() + self._scroll_max)
        bar_h = max(30.0, track.height() * ratio)
        t = self._scroll / self._scroll_max if self._scroll_max else 0.0
        bar_y = track.top() + (track.height() - bar_h) * max(0.0, min(1.0, t))
        p.setBrush(QColor(94, 234, 212, 135))
        p.drawRoundedRect(QRectF(track.x(), bar_y, track.width(), bar_h), 1.5, 1.5)

    def _paint_header(self, p: QPainter) -> None:
        self._txt(p, PAD, 26, "端口与服务", 13, TEXT_HI, QFont.DemiBold, 0.6)

        d = self.data or {}
        if not d:
            sub = "正在扫描…"
        elif "error" in d:
            sub = "读取失败"
        else:
            up = sum(1 for r in (d.get("focus") or []) if r.running)
            total = d.get("total", 0)
            # 两个数分母不同，必须各自写清，否则容易被读成「5/49」。
            # 写"关注"不写"常用"：原来那个「常用服务」分区已经并进分组表，
            # 还叫"常用"会让人去找一个不存在的区。
            sub = f"关注 {up}/{len(ports.FOCUS)} 在跑 · 全机 {total} 个端口在听"
        self._txt(p, PAD, 42, sub, 9.5, TEXT_LOW, QFont.Normal, 0.1)

        br = self._btn_rects()["refresh"]
        hot = self._hot == "refresh"
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 22 if hot else 12))
        p.drawRoundedRect(br, 9, 9)
        self._txt(
            p, br.x(), br.y() - 1, "刷新中" if self._spinning() else "刷新", 9,
            TEXT_HI if hot else TEXT_LOW, QFont.Medium, 0.2,
            width=br.width(), align=Qt.AlignHCenter, height=br.height(),
        )

        cx, cy = COL_BADGE - 5, 26
        hot_c = self._hot == "close"
        if hot_c:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 22))
            p.drawEllipse(QPointF(cx, cy), 11, 11)
        p.setPen(
            QPen(TEXT_HI if hot_c else TEXT_LOW, 1.4, Qt.SolidLine, Qt.RoundCap)
        )
        p.drawLine(QPointF(cx - 3.6, cy - 3.6), QPointF(cx + 3.6, cy + 3.6))
        p.drawLine(QPointF(cx + 3.6, cy - 3.6), QPointF(cx - 3.6, cy + 3.6))

        # 地址卡：这张面板最常被"截屏发给别人"的部分，放在标题下面第一位。
        self._paint_netcard(p)

        # 图例放最上面，跟头部一起固定不动。
        # 以前放在底部：卡片一长（30 多个端口），图例就被顶到屏幕外面，
        # 想确认"这个点是什么意思"得先滚到底 —— 说明书离被解释的东西太远就没用了。
        self._paint_legend(p, LEGEND_CY)

    def _paint_group(self, p: QPainter, item: dict) -> None:
        y = item["y"]
        self._txt(p, PAD, y + 12, item["text"], 8.5, TEXT_DIM, QFont.DemiBold, 1.2)
        if item.get("right"):
            self._txt(
                p, 0, y + 12, item["right"], 8.5, TEXT_DIM, QFont.Normal, 0.4,
                PANEL_W - PAD, Qt.AlignRight,
            )

    def _paint_group_header(self, p: QPainter, item: dict, idx: int) -> None:
        """分组标题：「▾ 我的项目            3 个」。

        比数据行矮（GROUP_H），左侧多缩进 8px 体现层级，右边只报数量 ——
        组头不该抢数据的注意力，它的作用是"这下面还有一坨东西，要不要看"。
        """
        y = item["y"]
        # 可点的地方必须自己说出来：整行一层极淡的底，hover 时再亮一点。
        # 光靠一个三角，用户不知道那三角能点。
        hovered = idx == self._hover_group
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 12 if hovered else 6))
        p.drawRoundedRect(
            QRectF(PAD - 4, y + 1, PANEL_W - 2 * PAD + 8, GROUP_H - 2), 7, 7
        )

        base = PAD + 8                    # 整块比分区 label 缩进 8px
        cx, cy = base + 3.5, y + GROUP_H / 2
        # 三角用路径画，不用字体字符：▾/▸ 在很多字体里会落到 fallback 上，
        # 大小和对齐都不受控，实测会跟着字号偏移 1~2px。
        tri = QPainterPath()
        if item["collapsed"]:
            tri.moveTo(cx - 1.8, cy - 3.2)
            tri.lineTo(cx - 1.8, cy + 3.2)
            tri.lineTo(cx + 2.0, cy)
        else:
            tri.moveTo(cx - 3.2, cy - 1.8)
            tri.lineTo(cx + 3.2, cy - 1.8)
            tri.lineTo(cx, cy + 2.0)
        tri.closeSubpath()
        p.setBrush(TEXT_MID if hovered else TEXT_LOW)
        p.drawPath(tri)

        # 注意：_txt 只有给了 width 才会走"矩形 + 垂直居中"那条路；不给 width 时
        # 它把 y 当**基线**画（点绘），height 会被忽略 —— 标题就会浮到三角上面去。
        # 所以这里必须显式给宽度，让它和数据行一样按矩形居中。
        self._txt(
            p, base + 11, y + 2, item["text"], 8.5,
            TEXT_MID if (hovered or not item["collapsed"]) else TEXT_LOW,
            QFont.DemiBold, 1.0, PANEL_W - PAD - base - 11, height=GROUP_H - 4,
        )
        # 右侧：有活动才追加 " · M 在干活"（TEAL，和行里的活动色一致）。
        # 没有活动就只留数量 —— 组头本来就只有 344px 宽，每个组都挂一句
        # "此刻空闲"会把标题挤没，而"没写"本身就是"没事"的意思。
        size = 8.5
        right = PANEL_W - PAD
        busy = int(item.get("busy") or 0)
        if busy:
            suffix = f" · {busy} 在干活"
            # 量宽度用的字体必须和 _txt 里的一致：它会把 8.5 round 成 8px
            f_m = QFont(FONT_UI)
            f_m.setPixelSize(int(round(size)))
            f_m.setLetterSpacing(QFont.AbsoluteSpacing, 0.4)
            w_suffix = QFontMetrics(f_m).horizontalAdvance(suffix)
            self._txt(
                p, 0, y + 2, suffix, size, TEAL, QFont.Normal, 0.4, right,
                Qt.AlignRight, height=GROUP_H - 4,
            )
            right -= w_suffix
        self._txt(
            p, 0, y + 2, item["right"], size, TEXT_DIM, QFont.Normal, 0.4,
            right, Qt.AlignRight, height=GROUP_H - 4,
        )

    def _paint_idle(self, p: QPainter, item: dict) -> None:
        """「未启动 9 个 · 6379 8848 …」—— 一行摘要，代替 9 个占位行。

        左侧空心圈是刻意的：在跑的行都是实心绿点，空心的意思是"记着，但没起来"。
        整行可点，所以和组头一样常亮一层极淡的底、hover 再亮一档。
        """
        y = item["y"]
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 12 if self._hover_idle else 6))
        p.drawRoundedRect(
            QRectF(PAD - 4, y + 1, PANEL_W - 2 * PAD + 8, IDLE_H - 2), 7, 7
        )
        cy = y + IDLE_H / 2
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(IDLE_INK, 1.3))
        p.drawEllipse(QPointF(COL_DOT, cy), 3.4, 3.4)
        self._txt(
            p, COL_PORT, y + 2, item["text"], 9, IDLE_INK, QFont.Normal, 0.2,
            COL_BADGE - COL_PORT, height=IDLE_H - 4,
        )

    def _paint_hint(self, p: QPainter, item: dict) -> None:
        color = item.get("color") or (TEXT_DIM if item.get("dim") else TEXT_LOW)
        x = item.get("indent", PAD)
        self._txt(
            p, x, item["y"] + 12, item["text"], 9 if item.get("dim") else 9.5,
            color, QFont.Normal, 0.1, PANEL_W - PAD - x,
        )

    @staticmethod
    def _proc_redundant(label: str, proc: str) -> bool:
        """名字和进程名是同一个词时返回 True —— 那一列不用画了。

        判定只在「名字是进程名的前缀」时成立，反过来不行："node" 是名字、
        "nodejs" 是进程时，这两个词提供的是不同信息，吃掉就丢东西了。
        用前缀而不是相等，是因为配置里常把 mosquitto 手打成 "mosquitt"；
        比较前统一小写、去 .exe、去空格/连字符/下划线（"redis-server" vs "Redis"）。
        """
        def norm(s: str) -> str:
            s = (s or "").strip().lower()
            if s.endswith(".exe"):
                s = s[:-4]
            return "".join(ch for ch in s if ch not in " -_")

        a, b = norm(label), norm(proc)
        return bool(a) and bool(b) and b.startswith(a)

    def _paint_row(self, p: QPainter, item: dict, idx: int) -> None:
        row = item["row"]
        y = item["y"]
        cy = y + ROW_H / 2
        active = idx == self._hover
        armed = bool(self._armed_port) and row.port == self._armed_port

        if armed:
            p.setPen(QPen(QColor(251, 113, 133, 110), 1))
            p.setBrush(QColor(251, 113, 133, 28))
            p.drawRoundedRect(QRectF(PAD - 4, y + 1, PANEL_W - 2 * PAD + 8, ROW_H - 2), 7, 7)
        elif active:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 13))
            p.drawRoundedRect(QRectF(PAD - 4, y + 1, PANEL_W - 2 * PAD + 8, ROW_H - 2), 7, 7)

        # 状态点。常用区与「其它监听」用完全相同的一套记号。
        # 只有一个维度，一件事：这个端口此刻**有没有活干**。
        #   绿实心点 = 空闲（没人连；没启动也是这个样）
        #   细青环   = 有人在连，是本机自己在用
        #   粗青环 + 外光晕 = 别的机器连进来了
        # 以前「没启动」画短横线、画空心灰圈，都试过 —— 一个形状同时要表达
        # "没起来"和"没人连"，怎么画都会被读成另一回事。现在干脆不区分：
        # 用户关心的是"有没有活干"，没起来和空转在这一点上完全等价。
        #
        # HTTP 接口调一次，连接只活几十毫秒，只看 conn 的话环根本来不及亮。
        # 所以"刚走"也算数：一分钟内有过外部连接，环照旧是粗的，只是暗一档；
        # 本机刚连过同理。宁可多亮一分钟，也不要让人怀疑"刚才到底通没通"。
        recent_ext = (
            row.conn == 0
            and row.ext_age is not None
            and row.ext_age <= ports.CONN_TTL
        )
        halo = QColor(GREEN)
        halo.setAlpha(52)
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(QPointF(COL_DOT, cy), 6.0, 6.0)
        p.setBrush(QColor(GREEN))
        p.drawEllipse(QPointF(COL_DOT, cy), 3.0, 3.0)
        if row.conn or row.hot:
            p.setBrush(Qt.NoBrush)
            if row.ext or recent_ext:
                # 别的机器连进来：环加粗、提亮，外面再垫一层很淡的光晕。
                # 本机 IDE / 浏览器连一下是日常，外面来的才是"有人在敲我的门"，
                # 两者要能用余光分开 —— 所以不靠读数，靠环的粗细和亮度。
                fade = 1.0 if row.ext else 0.55
                glow = QColor(TEAL)
                glow.setAlpha(int(42 * fade))
                p.setPen(QPen(glow, 1.8))
                p.drawEllipse(QPointF(COL_DOT, cy), 9.2, 9.2)
                ring = QColor(TEAL)
                ring.setAlpha(int(240 * fade))
                p.setPen(QPen(ring, 2.4))
                p.drawEllipse(QPointF(COL_DOT, cy), 7.4, 7.4)
            else:
                # 只有本机在连：细环，安静但不缺席。
                # 连着的时候亮一点，刚断开一档 —— 但别调到看不出：窗口从 12 秒
                # 拉到 60 秒之后，"刚连过"是常态而不是例外，太淡就等于没有。
                ring = QColor(TEAL)
                ring.setAlpha(190 if row.conn else 132)
                p.setPen(QPen(ring, 1.0))
                p.drawEllipse(QPointF(COL_DOT, cy), 8.0, 8.0)

        # 端口
        self._txt(
            p, COL_PORT, y, str(row.port), 12,
            TEXT_HI if row.running else QColor(148, 163, 184, 152),
            QFont.DemiBold, 0.2, W_PORT, num=True, height=ROW_H,
        )
        # 服务名。其它监听没有预置名称，但这一列照留 —— 列宽一旦按内容伸缩，
        # 两个区的进程名就会错开（142px vs 78px），整块看板立刻变成"两张不同的表"。
        # 宁可留一列空白，也不能让上下两区的列不对齐。
        if row.label and not armed:
            self._txt(
                p, COL_LABEL, y, self._elide(row.label, 10.5, W_LABEL), 10.5,
                TEXT_MID if row.running else QColor(148, 163, 184, 140),
                QFont.Normal, 0.2, W_LABEL,
                height=ROW_H,
            )
        proc_x, proc_w = COL_PROC, W_PROC

        # 进程名 + PID（去掉 .exe：这 4 个字符在 344px 的卡片里很贵）
        if armed:
            # 上膛时把进程名换成红色警示 —— 尤其是 mysqld / redis 这种被杀会丢数据的
            name = row.proc or "未知进程"
            if name.lower().endswith(".exe"):
                name = name[:-4]
            self._txt(
                p, COL_LABEL, y, self._elide(f"再点一次结束 {name}", 9.5, 178), 9.5,
                RED, QFont.Medium, 0, 178, height=ROW_H,
            )
        elif row.running:
            proc = row.proc or "未知"
            if proc.lower().endswith(".exe"):
                proc = proc[:-4]
            # 名字和进程名是同一个词时不画进程列：合并成一张表之后，
            # "mysqld / mysqld"、"nginx / nginx" 这种同词连写只是噪声。
            if not self._proc_redundant(row.label, row.proc):
                self._txt(
                    p, proc_x, y, self._elide(proc, 9.5, proc_w), 9.5,
                    TEXT_LOW, QFont.Normal, 0, proc_w, height=ROW_H,
                )
            if row.pid:
                self._txt(
                    p, COL_PID, y, str(row.pid), 9.5, TEXT_DIM, QFont.Normal, 0,
                    W_PID, Qt.AlignRight, num=True, height=ROW_H,
                )

        # 右列：确认 > 释放 > 仅本机
        if armed:
            pill = QRectF(COL_BADGE - 44, cy - 9, 44, 18)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(251, 113, 133, 46))
            p.drawRoundedRect(pill, 9, 9)
            self._txt(
                p, pill.x(), pill.y(), "确认", 9, RED, QFont.Medium, 0.4,
                pill.width(), Qt.AlignHCenter, height=pill.height(),
            )
        elif active and row.running:
            pill = QRectF(COL_BADGE - 44, cy - 9, 44, 18)
            p.setPen(QPen(QColor(255, 255, 255, 42), 1))
            p.setBrush(QColor(255, 255, 255, 10))
            p.drawRoundedRect(pill, 9, 9)
            self._txt(
                p, pill.x(), pill.y(), "释放", 9, TEXT_MID, QFont.Medium, 0.4,
                pill.width(), Qt.AlignHCenter, height=pill.height(),
            )
        elif row.running and row.local_only:
            self._txt(
                p, 0, y, "仅本机", 8.5, QColor(251, 191, 36, 210), QFont.Medium, 0.2,
                COL_BADGE, Qt.AlignRight, height=ROW_H,
            )
        elif row.running and row.ext:
            # 别的机器正连着 —— 这是整块面板里唯一"正在发生"的事，给**实心**青色药丸：
            # 半透明描边那种太轻，小字挤在一堆 9px 灰字里根本抓不住眼睛；
            # 实心底 + 深色字是通知角标的写法，扫一眼就能看到"外面有人进来了"。
            txt = f"外部 {row.ext}" if row.ext < 100 else "外部 99+"
            pill = QRectF(COL_BADGE - 46, cy - 9, 46, 18)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(94, 234, 212, 228))
            p.drawRoundedRect(pill, 9, 9)
            self._txt(
                p, pill.x(), pill.y(), txt, 8.5, QColor(6, 42, 37), QFont.DemiBold, 0.3,
                pill.width(), Qt.AlignHCenter, height=pill.height(),
            )
        elif row.running and recent_ext:
            # 请求已经结束，但一分钟内确实有外面的人来过。环还是粗的，
            # 这里只补一句"是外部的"：不带数字，因为那一刻的连接已经不在了，
            # 写个 0 比不写更让人迷惑。
            pill = QRectF(COL_BADGE - 34, cy - 9, 34, 18)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(94, 234, 212, 118))
            p.drawRoundedRect(pill, 9, 9)
            self._txt(
                p, pill.x(), pill.y(), "外部", 8.5, QColor(6, 42, 37), QFont.DemiBold, 0.3,
                pill.width(), Qt.AlignHCenter, height=pill.height(),
            )
        elif row.running and (row.conn or row.hot):
            # 连接数用文字说清楚，形状上和橙字「仅本机」拉开：一个是数量，一个是属性。
            # 写「本地 N」而不是「N 连」：光说"3 连"看不出这 3 条是本机自己的 IDE/浏览器，
            # 还是外面来的；"本地 / 外部"是一对反义词，配合左边的细环 / 粗环一起读。
            if row.conn:
                txt = f"本地 {row.conn}" if row.conn < 100 else "本地 99+"
                color = TEAL
            else:
                txt = "刚连过"
                color = QColor(94, 234, 212, 150)
            self._txt(
                p, 0, y, txt, 8.5, color, QFont.Medium, 0.3,
                COL_BADGE, Qt.AlignRight, height=ROW_H,
            )

    def _paint_footer(self, p: QPainter) -> None:
        if self._note:
            self._txt(
                p, PAD, self._h - 18, self._note, 9,
                RED if self._note_hi else TEAL, QFont.Medium, 0.2, PANEL_W - 2 * PAD,
            )
            return
        # 图例已经搬到顶上了，底部只留怎么操作 —— 两处都说状态就成了重复噪音
        self._txt(
            p, PAD, self._h - 18, "点行复制 地址:端口 · 右键更多", 8.5,
            TEXT_DIM, QFont.Normal, 0.1, PANEL_W - 2 * PAD,
        )
        hint = "滚轮翻看全部" if self._scroll_max > 0 else ""
        if hint:
            self._txt(  # 右下是圆角，右对齐要往里收 12，否则会被弧线切掉
                p, 0, self._h - 18, hint, 8.5, TEXT_DIM, QFont.Normal, 0.1,
                PANEL_W - PAD - 12, Qt.AlignRight,
            )

    def _paint_copy_icon(self, p: QPainter, cx: float, cy: float, hot: bool) -> None:
        """两个叠起来的小方框 = 复制。比画一个剪贴板省空间，344px 里抢位置。"""
        col = TEAL if hot else QColor(148, 163, 184, 190)
        p.setPen(QPen(col, 1.3 if hot else 1.1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(cx - 6.0, cy - 6.0, 8.0, 10.0), 1.6, 1.6)
        p.drawRoundedRect(QRectF(cx - 2.0, cy - 2.5, 8.0, 10.0), 1.6, 1.6)

    def _paint_netcard(self, p: QPainter) -> None:
        """本机地址卡：局域网一行、公网一行，点哪行复制哪行。

        为什么值得占 48px 头部：这个面板对外的价值一半在"告诉别人怎么连我"，
        而以前只显示端口，用户每次都得自己开 ipconfig 查一遍再手打 ——
        IP 还会随 DHCP 变，抄一次只管一天。
        """
        r = self._netcard_rect()
        p.setPen(QPen(QColor(255, 255, 255, 20), 1))
        p.setBrush(QColor(255, 255, 255, 9))
        p.drawRoundedRect(r, 11, 11)

        half = r.height() / 2.0
        rows = (
            ("lan", "局域网", self._ip),
            ("pub", "公网", self._pub),
        )
        for i, (key, label, ip) in enumerate(rows):
            top = r.top() + i * half
            row = QRectF(r.left(), top, r.width(), half)
            hot = self._net_hover == key and bool(ip)
            if hot:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 17))
                p.drawRoundedRect(row.adjusted(3, 2.5, -3, -2.5), 8, 8)

            self._txt(
                p, r.left() + 10, top, label, 8.5, TEXT_DIM, QFont.DemiBold, 0.5,
                46, height=half,
            )
            if ip:
                self._txt(
                    p, r.left() + 52, top, ip, 12.5,
                    TEXT_HI if key == "lan" else QColor(226, 232, 240, 225),
                    QFont.DemiBold, 0.5, 200, num=True, height=half,
                )
                self._paint_copy_icon(p, r.right() - 20, top + half / 2, hot)
            else:
                if key == "pub":
                    placeholder = "取不到 · 右键重试" if self._pub_tried else "检测中…"
                else:
                    placeholder = "没有可用网卡"
                self._txt(
                    p, r.left() + 52, top, placeholder, 9,
                    QColor(148, 163, 184, 165), QFont.Normal, 0.2, 200, height=half,
                )

        p.setPen(QPen(QColor(255, 255, 255, 14), 1))
        p.drawLine(
            QPointF(r.left() + 10, r.center().y()),
            QPointF(r.right() - 34, r.center().y()),
        )

    def _paint_legend(self, p: QPainter, cy: float) -> None:
        """状态说明带：把记号本身画出来，而不是只用文字去解释记号。

        "绿点/青环" 这种说法在文字里怎么绕都绕不清 —— 直接画出来，看一眼就知道。
        只剩一个维度了（有没有活干），所以两行改成「两种状态 + 两种环」：
            绿点   空闲 · 没人连
            细环   本机在用      粗环   外部在用    · 仅本机(橙)
        第二行右边那对环就是行里真实的样子：细环 = 本机自己连，粗环带光晕 = 外面连进来。
        """
        band = QRectF(PAD, cy - 17.0, PANEL_W - 2 * PAD, 34.0)
        p.setPen(QPen(QColor(255, 255, 255, 14), 1))
        p.setBrush(QColor(255, 255, 255, 7))
        p.drawRoundedRect(band, 10, 10)

        f = QFont(FONT_UI)
        f.setPixelSize(8)
        fm = QFontMetrics(f)

        rows = [
            (cy - 8.0, [("live", "空闲 · 没人连")]),
            (
                cy + 8.0,
                [
                    ("conn", "本机在用"), ("ext", "外部在用"),
                    ("dot", ""), ("attr", "仅本机"),
                ],
            ),
        ]
        for y, items in rows:
            x = float(PAD) + 10.0
            for kind, text in items:
                x = self._legend_item(p, kind, text, x, y, fm)

    def _legend_item(
        self, p: QPainter, kind: str, text: str, x: float, cy: float, fm: QFontMetrics
    ) -> float:
        """画一个图例记号（和行里的画法保持一致），返回下一个记号的起点 x。"""
        if kind == "live":
            halo = QColor(GREEN)
            halo.setAlpha(46)
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(QPointF(x + 4, cy), 5.2, 5.2)
            p.setBrush(QColor(GREEN))
            p.drawEllipse(QPointF(x + 4, cy), 2.8, 2.8)
            x += 12.0
        elif kind == "dot":
            self._txt(p, x + 1.0, cy + 3.0, "·", 8.5, QColor(148, 163, 184, 120))
            return x + 8.0
        elif kind == "conn":
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(94, 234, 212, 190), 1.0))
            p.drawEllipse(QPointF(x + 4.6, cy), 4.4, 4.4)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(GREEN))
            p.drawEllipse(QPointF(x + 4.6, cy), 2.2, 2.2)
            x += 13.0
        elif kind == "ext":
            # 外部连接：粗环 + 淡淡的外光晕，跟行里的画法完全同构
            glow = QColor(TEAL)
            glow.setAlpha(52)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(glow, 1.4))
            p.drawEllipse(QPointF(x + 4.6, cy), 6.6, 6.6)
            p.setPen(QPen(QColor(TEAL), 2.2))
            p.drawEllipse(QPointF(x + 4.6, cy), 4.6, 4.6)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(GREEN))
            p.drawEllipse(QPointF(x + 4.6, cy), 2.2, 2.2)
            x += 15.0
        # attr 不画点：橙色本身就是记号，和行尾的「仅本机」同色
        color = QColor(251, 191, 36, 205) if kind == "attr" else TEXT_LOW
        self._txt(p, x, cy + 3.0, text, 8.0, color, QFont.Normal, 0.2)
        return x + fm.horizontalAdvance(text) + 11.0
