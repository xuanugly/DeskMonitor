# -*- coding: utf-8 -*-
"""端口与服务采集层。

只回答三个问题：
  1. 我关心的那批端口，现在有没有服务在听？
  2. 听着的话，是谁（进程名 + PID），而且是不是只绑了 127.0.0.1（同事连不上）
  3. 还有哪些端口在听（自己都可能忘了的那些）

不做全量枚举：Windows 系统进程（svchost / lsass / RPC 之类）会稳定占掉十几个
端口，对开发毫无意义，只统计个数，不进列表。
"""

from __future__ import annotations

import os
import sys
import time

import psutil

# 关注端口：按开发时最常确认的顺序排，label 是给人看的、不是给引擎看的
# 这份是出厂值，用户在右键菜单里改过之后会用 config.json 里的 focus_ports 覆盖
DEFAULT_FOCUS: list[tuple[int, str]] = [
    (8080, "后端服务"),
    (5173, "Vite"),
    (3306, "MySQL"),
    (6379, "Redis"),
    (8848, "Nacos"),
    (3000, "前端"),
    (9000, "MinIO"),
    (27017, "MongoDB"),
]

FOCUS: list[tuple[int, str]] = list(DEFAULT_FOCUS)
FOCUS_LABEL: dict[int, str] = dict(FOCUS)

MAX_FOCUS = 16          # 再多就看板本身要先滚一轮，不如留点余地


def set_focus(pairs) -> None:
    """改写关注端口（列表顺序就是看板上的显示顺序）。

    调用前 UI 不需要知道细节，脏数据在这里统一挡掉：端口范围、重复、空名。
    """
    global FOCUS, FOCUS_LABEL
    clean: list[tuple[int, str]] = []
    seen: set[int] = set()
    for item in pairs or []:
        try:
            port = int(item[0])
            label = str(item[1]) if len(item) > 1 else ""
        except (TypeError, ValueError, IndexError):
            continue
        if not 1 <= port <= 65535 or port in seen:
            continue
        seen.add(port)
        clean.append((port, label.strip()[:12]))
        if len(clean) >= MAX_FOCUS:
            break
    FOCUS = clean
    FOCUS_LABEL = dict(clean)

# 系统进程：它们的监听端口不计入「其它监听」
SYSTEM_NAMES = {
    "system",
    "system idle process",
    "registry",
    "memory compression",
    "secure system",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "winlogon.exe",
    "services.exe",
    "lsass.exe",
    "svchost.exe",
    "spoolsv.exe",
    "dwm.exe",
    "fontdrvhost.exe",
    "audiodg.exe",
    "sihost.exe",
    "taskhostw.exe",
    "ctfmon.exe",
    "runtimebroker.exe",
    "searchindexer.exe",
    "searchprotocolhost.exe",
    "searchfilterhost.exe",
    "msmpeng.exe",
    "nissrv.exe",
    "securityhealthservice.exe",
    "explorer.exe",
    "dllhost.exe",
    "wmiprvse.exe",
    "aggregatorhost.exe",
}

# 「其它监听」里优先展示开发相关进程，把搜狗 / WPS 这类后台常驻的监听挤到后面去
DEV_HINTS = (
    "java", "javaw", "node", "python", "pythonw", "docker", "com.docker",
    "nginx", "httpd", "go.exe", "deno", "bun", "dotnet", "php", "ruby",
    "uv", "uvicorn", "gunicorn", "cargo", "mysqld", "sqlservr", "redis",
    "postgres", "mongod", "nacos", "elasticsearch", "kafka", "zookeeper",
    "tomcat", "mosquitto", "idea64", "webstorm", "pycharm", "code.exe",
    "emqx", "rabbitmq", "consul", "etcd",
)


def is_dev(name: str) -> bool:
    low = (name or "").lower()
    return any(low.startswith(h) for h in DEV_HINTS)


# ---------------------------------------------------------------- 分组
#
# 「其它监听」动辄四五十行，混着 IDE 的临时端口（52936 navicat、51856 idea64）、
# 系统服务和用户自己的 3306/6379/8080 —— 平铺在一起等于没分类。
# 分桶只看**进程名**，不猜端口号：开发机上 80 端口很可能就是用户自己的 nginx，
# 拿"1024 以下算系统"来判会在每台开发机上错得离谱。
GROUP_MINE, GROUP_DEV, GROUP_SYS = "mine", "dev", "sys"
GROUP_ORDER = (GROUP_MINE, GROUP_DEV, GROUP_SYS)
GROUP_NAMES = {
    GROUP_MINE: "我的项目",
    GROUP_DEV: "开发工具",
    GROUP_SYS: "系统与其它",
}

# IDE / 工具自己的进程：它们的监听端口基本都是随机临时端口，收起来最省事
_DEV_PROCS = frozenset((
    "idea64", "idea", "pycharm64", "pycharm", "webstorm", "goland", "clion",
    "studio64", "code", "code-insiders", "cursor", "sublimetext", "navicat",
    "dbeaver", "sqlyog", "postman", "insomnia", "workbuddy", "codebuddy",
    "cef_server", "chrome", "msedge", "firefox", "docker", "com.docker.backend",
    "vmmem", "wsl", "windowsterminal", "explorer",
    # WorkBuddy 自己的子进程（编辑器内核、沙箱壳），和 workbuddy 同类
    "editor_sdk", "sandbox-cli",
    # javaw 几乎总是 IDE / 构建工具拉起来的（Maven、Gradle 的守护进程也在里面）；
    # 真正跑业务的是 java，那个归"我的项目"
    "javaw",
))

# 用户自己跑的服务。名单决定"我的项目"默认展开时看到什么，宁缺毋滥。
_MINE_PROCS = frozenset((
    "java", "node", "python", "pythonw", "python3", "mysqld", "mariadbd",
    "redis-server", "mongod", "nginx", "httpd", "apache2", "mosquitto",
    "dotnet", "php-cgi", "ruby", "uwsgi", "gunicorn", "tomcat", "emqx",
    "rabbitmq",
    # minio 是用户自己跑的对象存储，和 nginx / mongod 同级，不是系统组件
    "minio",
))


def group_of(row) -> str:
    """这一行该归哪一组。只看进程名，不看端口号。

    进程名取不到（空字符串、"系统"占位之类）一律归「系统与其它」：
    宁可不展示，也别猜错成用户的服务 —— "我的项目"这一组的全部价值就在于
    "这里每一条都是我自己起的"，混进一条系统进程就废了。
    """
    name = (getattr(row, "proc", "") or "").strip().lower()
    if name.endswith(".exe"):
        name = name[:-4]
    if not name:
        return GROUP_SYS
    # 自带后缀和空格的产品名很常见（-app / CN / -insiders），全名匹配会把用户
    # 自己正在用的工具判成系统进程：实测这台机器上 "WorkBuddy-app.exe" 8 个端口、
    # "CodeBuddy CN.exe" 2 个端口，全都掉进了"系统与其它"，得展开两次才看得见。
    # 所以全名比不中时，再拿空格或连字符前面那半截试一次。
    # 删掉这三行 = 这几类进程会重新被判成系统进程，别只看代码"更简单"就删。
    names = [name]
    for sep in (" ", "-"):
        if sep in name:
            names.append(name.split(sep, 1)[0])
    for cand in names:
        if cand in _DEV_PROCS:
            return GROUP_DEV
    for cand in names:
        if cand in _MINE_PROCS:
            return GROUP_MINE
    return GROUP_SYS

_NAME_TTL = 6.0
_name_cache: dict[int, str] = {}
_name_stamp = 0.0


class PortRow:
    """一行端口。

    running=False 表示关注端口当前没人听；running=True 只说明「有人挂了个号」。
    真正「正在被访问」看 conn：此刻已建立的连接数，其中 ext 是来自其它机器的。
    """

    __slots__ = (
        "port", "label", "pid", "proc", "local_only", "running",
        "conn", "ext", "hot", "age", "ext_age", "peer",
    )

    def __init__(self, port: int, label: str = "") -> None:
        self.port = port
        self.label = label
        self.pid = 0
        self.proc = ""
        self.local_only = False
        self.running = False
        self.conn = 0          # ESTABLISHED 条数（本机 + 外部）
        self.ext = 0           # 其中 raddr 不是回环的条数 —— 也就是别的机器连进来的
        self.hot = False       # 最近 CONN_TTL 秒内有过连接（哪怕这一刻已经断了）
        self.age = None        # 距最后一次连接多少秒；None = 这次开机还没见过
        self.ext_age = None    # 距最后一次**外部**连接多少秒
        self.peer = ""         # 最后一次外部连接的对端地址


def _refresh_names() -> dict[int, str]:
    """pid -> 进程名。一次遍历全部进程比逐个 Process(pid).name() 快一个量级。"""
    global _name_stamp
    now = time.monotonic()
    if _name_cache and now - _name_stamp < _NAME_TTL:
        return _name_cache
    names: dict[int, str] = {}
    try:
        for p in psutil.process_iter(["pid", "name"]):
            try:
                names[p.info["pid"]] = p.info["name"] or ""
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        pass
    if names:
        _name_cache.clear()
        _name_cache.update(names)
        _name_stamp = now
    return _name_cache


def is_system(name: str) -> bool:
    return (name or "").lower() in SYSTEM_NAMES


def _loopback(ip: str) -> bool:
    """这个对端地址是不是「本机自己」。"""
    return (
        ip.startswith("127.")
        or ip.startswith("::ffff:127.")
        or ip in ("::1", "0.0.0.0", "::", "")
    )


_addr_cache: set[str] = set()
_addr_ts = 0.0


def _local_addrs() -> set[str]:
    """本机所有网卡地址，60 秒缓存。

    判断「外部连接」不能只看 127.：IDEA、浏览器这类程序连自己的服务时，
    localhost 有时被解析成本机局域网 IP（172.x / 192.168.x），只按回环判断
    会把这类本机连接误报成「别的机器连进来了」。真正的外部对端不在这个集合里。
    """
    global _addr_ts
    now = time.monotonic()
    if _addr_cache and now - _addr_ts < 60.0:
        return _addr_cache
    ips = {"127.0.0.1", "::1"}
    try:
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family.name in ("AF_INET", "AF_INET6") and a.address:
                    ips.add(a.address.split("%")[0])
    except Exception:
        pass
    _addr_cache.clear()
    _addr_cache.update(ips)
    _addr_ts = now
    return _addr_cache


# 连接是瞬时的：HTTP 接口一次调用，TCP 只活几十毫秒，1.6 秒一帧几乎抓不住，
# 抓到了下一帧也早断了。所以不能只记"此刻有没有连接"，要记"最近有没有人来过"。
#
# CONN_TTL 就是这个记忆窗口。它同时决定三件事：
#   · 面板上环亮多久 —— 12 秒太短，别人点一下页面，你还没抬头就回绿点了
#   · 提醒判不判"还在工作" —— 窗口内连续调用算同一段活，不每调一次弹一次
#   · 外部访问的余温 —— 请求结束、连接断开，但"刚才有人来过"保留一分钟
CONN_TTL = 60.0
_seen: dict[int, float] = {}                 # port -> 最后一次有连接的时刻
_ext_seen: dict[int, tuple[float, str]] = {}  # port -> (最后一次外部连接, 对端)


# 连接关掉之后，TCP 还会在 TIME_WAIT 上躺一两分钟（Windows 默认 120 秒），
# 这条记录仍然出现在 net_connections 里，服务端口写得清清楚楚。
#
# 这是"别人调过一次接口"唯一可靠的线索：一次 HTTP 请求的 ESTABLISHED 只活
# 一两毫秒，0.25 秒轮询 136 帧一次都碰不上（实测），但它留下的 TIME_WAIT
# 会安静地待两分钟，随便哪一帧都能看到。
LINGER_STATES = frozenset(
    s for s in (
        getattr(psutil, "CONN_TIME_WAIT", None),
        getattr(psutil, "CONN_CLOSE_WAIT", None),
        getattr(psutil, "CONN_FIN_WAIT1", None),
        getattr(psutil, "CONN_FIN_WAIT2", None),
        getattr(psutil, "CONN_LAST_ACK", None),
        getattr(psutil, "CONN_CLOSING", None),
    ) if s
)


def _note_conn(port: int, now: float, ext: bool = False, peer: str = "") -> None:
    _seen[port] = now
    if ext:
        _ext_seen[port] = (now, peer)


def _host_side(addr, listening: dict, mine: set[str]) -> int:
    """这条连接里，`addr` 这一头是不是"我本机在监听的那个端口"。

    只认 IP 属于本机的这一头，光端口号对上不算 —— 这是 2026-11-25 补的洞：

    微信、浏览器、系统更新随时都在访问外网的 **80 端口**。一条出站连接是
    `本机:57481 -> 112.53.55.70:80`，`raddr.port` 恰好也是 80；它断开后留下的
    TIME_WAIT 更糟，对方的 `112.53.55.70:80` 会整个挪到 `laddr` 上。两种朝向
    只要按端口号匹配，都会撞进"本机 80 有人在用"，于是右下角隔一会儿弹一次
    「80 node 开始工作」、一分钟后再弹「停止工作」，而 nginx 一条访问日志都没有。

    判据：带服务端口的那一头，IP 必须是本机（含 0.0.0.0 / :: 通配）。
    """
    if addr is None:
        return 0
    port = int(addr.port or 0)
    if port not in listening:
        return 0
    ip = addr.ip or ""
    # Windows 上 IPv6 双栈有时报 ::ffff:192.168.1.5 这种映射地址，
    # 去掉前缀再比，否则本机地址会被当成"不是本机"而漏掉一条真连接。
    if ip.lower().startswith("::ffff:"):
        ip = ip[7:]
    if ip in ("0.0.0.0", "::") or ip in mine:
        return port
    return 0


def _peer_of(c, port: int):
    """从一个连接记录里取出"对端"。

    ESTABLISHED 的服务端口在 laddr；TIME_WAIT 不一定 —— 谁主动关闭，
    谁就把服务端口挪到 raddr 去。两边都试，认得出就是好记录。
    """
    if c.laddr and int(c.laddr.port) == port:
        return c.raddr
    if c.raddr and int(c.raddr.port) == port:
        return c.laddr
    return None


def recent_of(port: int, now: float) -> dict | None:
    """这个端口最近有没有人来过。给事件线程和 UI 共用一份记忆。"""
    ts = _seen.get(port)
    if ts is None or now - ts > CONN_TTL:
        return None
    e = _ext_seen.get(port)
    return {
        "age": now - ts,
        "ext_age": (now - e[0]) if e else None,
        "peer": e[1] if e else "",
    }


def warmup() -> None:
    """首次 net_connections 要加载 iphlpapi，实测 700ms。在后台线程里先摸一次，
    之后每次扫描就只要 1~2ms。"""
    try:
        psutil.net_connections(kind="inet")
    except Exception:
        pass


def scan(focus_limit: int | None = None) -> dict:
    """扫一次端口。返回的结构直接可以被 UI 消费，不做二次加工。"""
    t0 = time.perf_counter()
    limit = len(FOCUS) if focus_limit is None else focus_limit
    listening: dict[int, PortRow] = {}
    try:
        conns = psutil.net_connections(kind="inet")
    except Exception:
        conns = []

    for c in conns:
        if c.status != psutil.CONN_LISTEN:
            continue
        addr = c.laddr
        if not addr:
            continue
        port = int(addr.port)
        row = listening.get(port)
        if row is None:
            row = PortRow(port)
            row.local_only = True          # 先假定只绑回环，见到通配再翻案
            listening[port] = row
        # 同一个端口可能同时有 0.0.0.0 和 :: 两条记录，任一为通配就算可外部访问
        if addr.ip in ("0.0.0.0", "::"):
            row.local_only = False
        if c.pid:
            row.pid = int(c.pid)

    # 第二遍数连接。必须等 listening 全部建好再数：连接记录可能排在它对应的
    # LISTEN 记录前面，一边建表一边数会把它们漏掉。
    now = time.monotonic()
    mine = _local_addrs()
    for c in conns:
        live = c.status == psutil.CONN_ESTABLISHED
        if not live and c.status not in LINGER_STATES:
            continue
        if not c.laddr and not c.raddr:
            continue
        # 服务端口先按 laddr 找；找不到再把 raddr 当服务端口试一次 ——
        # TIME_WAIT 会跟着"主动关闭的那一头"走，两种朝向都得认。
        # 但两头都得验 IP 归属：出站连接的对端端口号同样是 80（微信、浏览器
        # 天天在连），光比端口号会把它们算成"本机 80 有人用"。
        port = _host_side(c.laddr, listening, mine)
        row = listening.get(port) if port else None
        if row is None:
            port = _host_side(c.raddr, listening, mine)
            row = listening.get(port) if port else None
            if row is None:
                continue
        peer = _peer_of(c, port)
        peer_ip = peer.ip if peer else ""
        is_ext = bool(peer_ip) and not _loopback(peer_ip) and peer_ip not in mine
        if live:
            row.conn += 1
            if is_ext:
                row.ext += 1
        # TIME_WAIT 只记账、不计数：它是"刚有人来过"的证据，不是"此刻还连着"
        _note_conn(port, now, ext=is_ext, peer=pretty_peer(peer_ip) if is_ext else "")

    names = _refresh_names()
    for port, row in listening.items():
        row.proc = names.get(row.pid, "") or ("系统" if row.pid in (0, 4) else "")
        row.running = True
        row.age = None
        row.ext_age = None
        row.peer = ""
        row.hot = False
        ts = _seen.get(port)
        if ts is not None and now - ts <= CONN_TTL:
            row.hot = True
            row.age = now - ts
        e = _ext_seen.get(port)
        if e is not None and now - e[0] <= CONN_TTL:
            row.ext_age = now - e[0]
            row.peer = e[1]
    # 端口会换，字典别无限长
    for bucket in (_seen, _ext_seen):
        if len(bucket) > 96:
            for p, v in list(bucket.items()):
                stamp = v if isinstance(v, float) else v[0]
                if now - stamp > CONN_TTL * 3:
                    bucket.pop(p, None)

    focused: list[PortRow] = []
    idle: list[int] = []
    # 用 limit 而不是默认参数值：默认参数在函数定义时就绑定了，改过 FOCUS 也不会更新
    for port, label in FOCUS[:limit]:
        row = listening.get(port)
        if row is not None:
            row.label = label
            focused.append(row)
        else:
            idle.append(port)

    others: list[PortRow] = []
    system_count = 0
    for port, row in sorted(listening.items()):
        if port in FOCUS_LABEL:
            continue
        if is_system(row.proc) or not row.proc:
            system_count += 1
            continue
        row.label = ""
        others.append(row)

    # 排序：正在被连接的排最前（那是此刻唯一会变的东西），再按开发进程，最后按端口号
    others.sort(key=lambda r: (0 if (r.conn or r.hot) else 1, 0 if is_dev(r.proc) else 1, r.port))

    # 「在干活」不再只算这一刻连着的：HTTP 请求几十毫秒就断，只数 conn 的话
    # 主卡上的"N 个在干活"会跟着别人点页面的节奏闪，等于没有。
    busy = [r for r in listening.values() if r.conn or r.hot]
    return {
        "focus": focused,
        "idle": idle,
        # 全量返回：截断由 UI 决定（看板靠滚动看全部）。采集层不做「只给 6 个」
        # 这种决定，否则界面上就只能是一句「还有 N 个未显示」的死文字。
        "others": others,
        "others_more": 0,
        "others_total": len(others),
        "system_count": system_count,
        "total": len(listening),
        "busy": len(busy),
        "conn_total": sum(r.conn for r in busy),
        "ext_total": sum(r.ext for r in busy),
        "elapsed": time.perf_counter() - t0,
    }


def pretty_peer(ip: str) -> str:
    """对端地址转成人看的样子：IPv4-mapped IPv6 去掉前缀，本机网段原样。"""
    if not ip:
        return ""
    if ip.startswith("::ffff:"):
        return ip[7:]
    if ip.startswith("fe80::"):        # 链路本地，带上更长的尾巴没意义
        return "fe80::…"
    return ip


def watch_snapshot() -> dict:
    """给「开工 / 收工 / 外部连入」提醒用的一次轻量快照。

    比 `scan()` 少两件事：不建 PortRow、不做分组排序。只回答：
      · 哪些端口在听（带 pid / 进程名，通知里要说清"是谁"）
      · 每个在听的端口此刻有几条已建立的连接（本机连的也算 —— 这就是"有没有活干"）
      · 其中哪些是**非本机**对端连进来的

    `conn` 不区分本机 / 外部：判断"开工"必须把本机 Navicat 连 3306 也算上，
    否则用户会看到"我明明连上了却没反应"。`peers` 才只留外部地址。

    所有对端都收，不受"是不是关注端口"限制 —— 别人连你的 8080 和连你的
    54361，对你来说都是"有台机器进来了"，只是后者更值得惊讶。
    """
    try:
        conns = psutil.net_connections(kind="inet")
    except Exception:
        return {"listen": {}, "peers": {}, "conn": {}, "recent": {}, "ok": False}
    now = time.monotonic()

    names = _refresh_names()
    listen: dict[int, tuple[int, str]] = {}
    for c in conns:
        if c.status != psutil.CONN_LISTEN or not c.laddr:
            continue
        port = int(c.laddr.port)
        pid = int(c.pid or 0)
        old = listen.get(port)
        # 同一端口可能有 0.0.0.0 和 :: 两条，优先留带 pid 的那条
        if old is None or (pid and not old[0]):
            listen[port] = (pid, names.get(pid, "") or ("系统" if pid in (0, 4) else ""))

    mine = _local_addrs()
    peers: dict[int, set[str]] = {}
    conn_n: dict[int, int] = {}
    for c in conns:
        live = c.status == psutil.CONN_ESTABLISHED
        if not live and c.status not in LINGER_STATES:
            continue
        if not c.laddr and not c.raddr:
            continue
        # 同样要验 IP 归属，不能只比端口号 —— 见 _host_side() 的注释
        port = _host_side(c.laddr, listen, mine)
        info = listen.get(port) if port else None
        if info is None:
            port = _host_side(c.raddr, listen, mine)
            info = listen.get(port) if port else None
            if info is None:
                continue
        peer = _peer_of(c, port)
        ip = peer.ip if peer else ""
        ext = bool(ip) and not (_loopback(ip) or ip in mine)
        # 连接数必须在过滤之前数：本机连的也要算进「有没有活干」，
        # 只是它不会被记进 peers（peers 专管"外面有人连"）。
        if live:
            conn_n[port] = conn_n.get(port, 0) + 1
        # TIME_WAIT 也记：它是短连接唯一留得住的痕迹，用来判断"这段活还在继续"
        _note_conn(port, now, ext=ext, peer=pretty_peer(ip) if ext else "")
        if not ext:
            continue
        pid, proc = info
        # 系统端口（445 / 135 那些）天天有人连，报出来只是噪音，而且用户也做不了什么。
        # 只报"你自己的服务"被外面连了 —— 判据是进程，不是端口号。
        #
        # 以前这里还叠了一条 `port < 1024` 一刀切，本意也是压噪音，但它把用户自己的
        # 低端口服务一起误伤了：常用列表里就有「80 → node」，别人连 80 时永远不提醒，
        # 而 445 / 135 / 139 这些其实已经被 SYSTEM_NAMES 挡掉（System、svchost 等）。
        # 所以低端口不再单独判，只看进程是不是系统的、是不是没名字。
        if not proc or is_system(proc):
            continue
        peers.setdefault(port, set()).add(pretty_peer(ip))

    # 带上"最近来过"的记忆：事件线程靠它判断这段活是不是还在继续，
    # 而不是靠"这一帧恰好有没有连接" —— 后者对 HTTP 接口等于随机。
    recent: dict[int, dict] = {}
    for port in set(listen) | set(_seen):
        r = recent_of(port, now)
        if r is not None:
            recent[port] = r

    return {"listen": listen, "peers": peers, "conn": conn_n, "recent": recent, "ok": True}


def summary() -> dict:
    """轻量摘要：只回答「关注端口有几个在听」。

    给主面板那一行用，每几秒问一次，所以不建 PortRow、不刷进程名，
    比 scan() 少一次全进程遍历。
    """
    try:
        conns = psutil.net_connections(kind="inet")
    except Exception as exc:
        return {"error": str(exc)}
    listening = {
        int(c.laddr.port)
        for c in conns
        if c.status == psutil.CONN_LISTEN and c.laddr
    }
    up = [p for p in FOCUS_LABEL if p in listening]
    return {
        "running": len(up),
        "total": len(FOCUS_LABEL),
        # 具体是哪些在听：掉线提醒靠它做差集，只有计数是不够的
        "focus_up": up,
    }


def stop(port: int) -> tuple[bool, str, bool]:
    """结束监听该端口的进程。返回 (成功, 说明, 是否只差管理员权限)。

    动手之前再扫一次，确认这个 pid 此刻确实还听着这个端口 —— 不能拿几秒前的
    快照去杀进程，中间进程重启换了 pid 就会杀错人。

    第三个返回值是给 UI 的：True 表示失败的唯一原因是权限不够，可以用提权子进程
    重试一次；其它失败（进程已退出、端口没人听）重试也没有意义。
    """
    try:
        conns = psutil.net_connections(kind="inet")
    except Exception as exc:
        return False, f"无法读取端口：{exc}", False

    pid = 0
    for c in conns:
        if c.status == psutil.CONN_LISTEN and c.laddr and int(c.laddr.port) == port and c.pid:
            pid = int(c.pid)
            break
    if not pid:
        return False, f"{port} 已经没人监听了", False

    if pid == os.getpid():
        return False, "这是我自己", False

    try:
        proc = psutil.Process(pid)
        name = proc.name()
    except psutil.NoSuchProcess:
        return False, "进程已经退出了", False
    except psutil.AccessDenied:
        return False, "权限不足，试试以管理员身份运行", True

    return _terminate(proc, name)


def _terminate(proc, name: str) -> tuple[bool, str, bool]:
    """先礼后兵：terminate 等 2.5 秒，不走再 kill。"""
    try:
        proc.terminate()
        try:
            proc.wait(timeout=2.5)
        except psutil.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.5)
    except psutil.AccessDenied:
        return False, f"{name} 是系统服务，需要管理员权限", True
    except psutil.NoSuchProcess:
        return True, f"{name} 已退出", False
    except Exception as exc:
        return False, f"结束失败：{exc}", False
    return True, f"已结束 {name}", False


def stop_pid(pid: int) -> tuple[bool, str, bool]:
    """按 PID 结束进程（进程看板的「释放」用）。

    和 stop(port) 的区别：不校验端口归属，因为用户是看着这一行点下去的，
    目标就是那个进程本身。同样返回「是否只差管理员权限」给 UI 决定要不要提权。
    """
    if not pid:
        return False, "没有进程号", False
    if pid == os.getpid():
        return False, "这是我自己", False
    try:
        proc = psutil.Process(pid)
        name = proc.name()
    except psutil.NoSuchProcess:
        return False, "进程已经退出了", False
    except psutil.AccessDenied:
        return False, "权限不足", True
    return _terminate(proc, name)


def is_listening(port: int) -> bool:
    """这个端口此刻还有人监听吗（提权子进程干完活后靠它判断结果）。"""
    try:
        for c in psutil.net_connections(kind="inet"):
            if c.status == psutil.CONN_LISTEN and c.laddr and int(c.laddr.port) == port:
                return True
    except Exception:
        pass
    return False


def _self_command(flag: str, value: int) -> tuple[str, str]:
    """拼「用自己再跑一次」的命令行。

    frozen 下就是 exe 自己；源码运行时要把 monitor.py 也带上，否则
    python.exe 收到 --kill-port 只会当成脚本名去找。
    """
    exe = sys.executable
    if getattr(sys, "frozen", False):
        return exe, f"{flag} {value}"
    script = os.path.abspath(sys.argv[0] or "")
    if not script.lower().endswith(".py"):
        # 被 -c / -m 之类拉起时 argv[0] 不是脚本名，退回本文件旁边那个入口
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor.py")
    return exe, f'"{script}" {flag} {value}'


def elevate_kill(port: int) -> tuple[bool, str]:
    """弹一次 UAC，让提权后的自己（--kill-port）去结束这个端口。

    不做「整个程序常驻管理员」：那样开机自启每次都要过一次 UAC，而且提权窗口和
    普通窗口之间连拖放都不通。这里只在真正需要的那一下借一次权限。
    """
    import ctypes

    exe, params = _self_command("--kill-port", port)
    try:
        # SW_HIDE=0：子进程只干活，不露窗口
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 0)
    except Exception as exc:
        return False, f"提权失败：{exc}"
    # ShellExecute 的返回值 <=32 才是错误码（>32 是实例句柄）
    if rc > 32:
        return True, ""
    if rc in (5, 1223):
        return False, "已取消管理员权限请求"
    return False, f"提权失败（{rc}）"


def elevate_kill_pid(pid: int) -> tuple[bool, str]:
    """同 elevate_kill，只是按 PID —— 进程看板结束非监听端口的进程时用。"""
    import ctypes

    exe, params = _self_command("--kill-pid", pid)
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 0)
    except Exception as exc:
        return False, f"提权失败：{exc}"
    if rc > 32:
        return True, ""
    if rc in (5, 1223):
        return False, "已取消管理员权限请求"
    return False, f"提权失败（{rc}）"

