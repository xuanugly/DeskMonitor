# -*- coding: utf-8 -*-
"""本机地址：别人连你后端时要的那个 IP。

为什么单独一个模块：portpanel 只关心「谁在听哪个端口」，IP 是另一件事 ——
它挂在网卡上、会随 DHCP 租约和网络切换而变，而且至少要分两层：

  · 局域网地址（192.168.x.x / 10.x / 172.16-31.x）—— 同一个 WiFi 下的人直连用；
  · 公网地址 —— 外网的人要用它，但它每天甚至每次拨号都会变，只能问外面的服务。

公网地址需要联网请求第三方，属于"可以被拒绝"的行为：请求失败就返回空，
界面上那行自然消失，不弹窗、不重试轰炸。缓存 15 分钟，别为了一个每天只变
一两次的数字每分钟去问一遍。
"""

from __future__ import annotations

import re
import socket
import threading
import time
import urllib.request

import psutil

# 网卡名里出现这些词，基本可以判定不是"给别人连"的那个口。
# Hyper-V / WSL 的 vEthernet 常年 up 且排在前面，不排掉就会选中 172.x 的虚拟网段，
# 把地址给出去对方根本连不上 —— 这是这类小工具最容易犯、也最难自己发现的错。
VIRTUAL_HINTS = (
    "vmware", "virtualbox", "vbox", "hyper-v", "vethernet", "wsl", "docker",
    "loopback", "tap", "tun", "tailscale", "zerotier", "clash", "vpn",
    "bluetooth", "npcap", "radmin", "hamachi", "utun", "mihomo", "sing-box",
)

PUB_TTL = 900.0          # 公网地址缓存 15 分钟
_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")

_LOCK = threading.Lock()
_PUB = {"ip": "", "ts": 0.0, "trying": False}


def _is_virtual(iface: str) -> bool:
    low = (iface or "").lower()
    return any(h in low for h in VIRTUAL_HINTS)


def _is_private(ip: str) -> bool:
    if ip.startswith("10.") or ip.startswith("192.168."):
        return True
    if ip.startswith("172."):
        try:
            return 16 <= int(ip.split(".")[1]) <= 31
        except (IndexError, ValueError):
            return False
    return False


def local_ips() -> list[dict]:
    """所有可能用来连本机的 IPv4，按「最该给别人的」排在最前。

    过滤掉回环和 169.254（APIPA，网线没插好时的自分配地址），
    它们出现在这份名单里只会让人复制错。
    """
    out: list[dict] = []
    try:
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
    except Exception:
        return out
    for iface, lst in addrs.items():
        st = stats.get(iface)
        up = bool(st.isup) if st is not None else True
        virt = _is_virtual(iface)
        for a in lst:
            if a.family != socket.AF_INET:
                continue
            ip = (a.address or "").strip()
            if not ip or ip.startswith("127.") or ip.startswith("169.254."):
                continue
            if not _IPV4.match(ip):
                continue
            out.append({"ip": ip, "iface": iface, "virtual": virt, "up": up})
    out.sort(key=lambda x: (not x["up"], x["virtual"], not _is_private(x["ip"])))
    return out


def primary_ip(ips: list[dict] | None = None) -> str:
    """挑一个"最可能连得通"的地址：优先在用、非虚拟、私有网段。"""
    for item in ips if ips is not None else local_ips():
        if item["up"] and not item["virtual"]:
            return item["ip"]
    for item in ips if ips is not None else local_ips():
        if item["up"]:
            return item["ip"]
    return ""


# ---------------------------------------------------------------- 公网地址


def _from_ipify(timeout: float) -> str:
    with urllib.request.urlopen("https://api.ipify.org", timeout=timeout) as r:
        return r.read(64).decode("ascii", "ignore").strip()


def _from_ipip(timeout: float) -> str:
    req = urllib.request.Request(
        "https://myip.ipip.net", headers={"User-Agent": "curl/8"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read(256).decode("utf-8", "ignore")
    m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", text)
    return m.group(1) if m else ""


def _from_ipapi(timeout: float) -> str:
    with urllib.request.urlopen("http://ip-api.com/line/?fields=query", timeout=timeout) as r:
        return r.read(64).decode("ascii", "ignore").strip()


_SOURCES = (_from_ipify, _from_ipip, _from_ipapi)


def fetch_public(timeout: float = 3.5) -> str:
    """挨个源问一遍，谁先给出合法 IPv4 就用谁。

    不并发：三个源串行最坏 10 秒，但那是断网的情况；正常一个就回，
    为了快几毫秒开三个线程去暴露三次，不值。
    """
    for fn in _SOURCES:
        try:
            ip = fn(timeout)
        except Exception:
            continue
        if _IPV4.match(ip):
            with _LOCK:
                _PUB["ip"] = ip
                _PUB["ts"] = time.monotonic()
            return ip
    return ""


def public_cached() -> str:
    return _PUB["ip"]


def public_fresh() -> bool:
    with _LOCK:
        return bool(_PUB["ip"]) and time.monotonic() - _PUB["ts"] < PUB_TTL


def public_due() -> bool:
    """是否该去问了：没拿到，或者缓存过期。"""
    with _LOCK:
        if _PUB["trying"]:
            return False
        return not _PUB["ip"] or time.monotonic() - _PUB["ts"] >= PUB_TTL


def mark_trying(flag: bool) -> None:
    with _LOCK:
        _PUB["trying"] = flag


def reset_public() -> None:
    """手动重新检测：把缓存清掉，下一次 fetch_public 一定真的去问。"""
    with _LOCK:
        _PUB["ip"] = ""
        _PUB["ts"] = 0.0
