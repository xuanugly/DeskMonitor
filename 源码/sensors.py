# -*- coding: utf-8 -*-
"""数据采集层：CPU / 内存 / 磁盘 / 网络 / 电池 / 显卡。

显卡优先走 NVML (nvml.dll) 的内存 API，失败才退回 nvidia-smi 子进程。

CPU 温度**不采**：主面板从头到尾没有显示它的地方，而 ACPI 温区在这类机器上
给的是恒定假值，每个 tick 一次 PDH 查询（Collect + 两次 GetFormattedCounterArray）
是纯开销。真要核心温度得上内核驱动，本程序刻意不装。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import time

import psutil

# ---------------------------------------------------------------- 常量

NVML_SUCCESS = 0
NVML_TEMPERATURE_GPU = 0


class GpuProbe:
    """优先 NVML，失败时回退 nvidia-smi。"""

    def __init__(self) -> None:
        self.available = False
        self.name = ""
        self._lib = None
        self._handle = ctypes.c_void_p()
        self._use_smi = False
        self._cache_time = 0.0
        self._cache: dict | None = None

        for cand in ("nvml.dll", r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll"):
            try:
                self._lib = ctypes.WinDLL(cand)
                break
            except OSError:
                self._lib = None

        if self._lib is not None and self._init_nvml():
            self.available = True
            return

        # 回退：nvidia-smi
        if self._probe_smi():
            self._use_smi = True
            self.available = True

    def _init_nvml(self) -> bool:
        lib = self._lib
        try:
            lib.nvmlInit_v2.restype = ctypes.c_int
            lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [
                ctypes.c_uint,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
            lib.nvmlDeviceGetTemperature.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_uint),
            ]
            lib.nvmlDeviceGetTemperature.restype = ctypes.c_int
            if lib.nvmlInit_v2() != NVML_SUCCESS:
                return False
            count = ctypes.c_uint()
            if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != NVML_SUCCESS or not count.value:
                return False
            if (
                lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self._handle))
                != NVML_SUCCESS
            ):
                return False
            buf = ctypes.create_string_buffer(96)
            if lib.nvmlDeviceGetName(self._handle, buf, 96) == NVML_SUCCESS:
                self.name = buf.value.decode("utf-8", "ignore")
            return True
        except Exception:
            return False

    def _probe_smi(self) -> bool:
        out = self._run_smi("name")
        if out:
            self.name = out.splitlines()[0].strip()
            return True
        return False

    @staticmethod
    def _run_smi(fields: str) -> str:
        try:
            flags = 0x08000000  # CREATE_NO_WINDOW
            proc = subprocess.run(
                ["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=2.5,
                creationflags=flags,
            )
            if proc.returncode == 0:
                return proc.stdout.strip()
        except Exception:
            pass
        return ""

    def read(self, min_interval: float = 2.0) -> dict | None:
        now = time.monotonic()
        if now - self._cache_time < min_interval and self._cache is not None:
            return self._cache
        self._cache_time = now
        data = None
        if self._use_smi:
            raw = self._run_smi("temperature.gpu,utilization.gpu,memory.used,memory.total")
            if raw:
                parts = [p.strip() for p in raw.splitlines()[0].split(",")]
                try:
                    data = {
                        "temp": float(parts[0]),
                        "load": float(parts[1]),
                        "mem_used": float(parts[2]) * 1024 * 1024,
                        "mem_total": float(parts[3]) * 1024 * 1024,
                        "name": self.name,
                    }
                except (ValueError, IndexError):
                    data = None
        else:
            data = self._read_nvml()
        self._cache = data
        return data

    def _read_nvml(self) -> dict | None:
        try:
            temp = ctypes.c_uint()
            if (
                self._lib.nvmlDeviceGetTemperature(
                    self._handle, NVML_TEMPERATURE_GPU, ctypes.byref(temp)
                )
                != NVML_SUCCESS
            ):
                return None

            class Util(ctypes.Structure):
                _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

            class Mem(ctypes.Structure):
                _fields_ = [
                    ("total", ctypes.c_ulonglong),
                    ("free", ctypes.c_ulonglong),
                    ("used", ctypes.c_ulonglong),
                ]

            util = Util()
            mem = Mem()
            load = 0.0
            if self._lib.nvmlDeviceGetUtilizationRates(
                self._handle, ctypes.byref(util)
            ) == NVML_SUCCESS:
                load = float(util.gpu)
            mem_used = mem_total = 0.0
            try:
                if (
                    self._lib.nvmlDeviceGetMemoryInfo(self._handle, ctypes.byref(mem))
                    == NVML_SUCCESS
                ):
                    mem_used, mem_total = float(mem.used), float(mem.total)
            except Exception:
                pass
            return {
                "temp": float(temp.value),
                "load": load,
                "mem_used": mem_used,
                "mem_total": mem_total,
                "name": self.name,
            }
        except Exception:
            return None


# ---------------------------------------------------------------- 工具函数


def human_bytes(num: float) -> str:
    if num is None:
        return "--"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{num:.0f} {unit}"
            return f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} TB"


def human_speed(num: float) -> str:
    if num < 1024:
        return f"{num:.0f} B/s"
    if num < 1024 * 1024:
        return f"{num / 1024:.0f} KB/s"
    return f"{num / 1024 / 1024:.1f} MB/s"


def human_uptime(seconds: float) -> str:
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}天 {hours}小时"
    if hours:
        return f"{hours}小时 {minutes}分"
    return f"{minutes}分钟"


# ---------------------------------------------------------------- 进程 Top

# 内核进程与系统外壳：它们常年在榜、占比还虚高（System Idle Process 能到 1000%），
# 对「谁在吃我的机器」这个问题是纯噪声
_SKIP_PROCS = {
    "system idle process", "system", "registry", "memcompression", "memory compression",
    "secure system", "smss", "csrss", "wininit", "winlogon", "services", "lsass",
    "audiodg", "fontdrvhost", "sihost", "taskhostw", "ctfmon", "runtimebroker",
    "searchindexer", "searchprotocolhost", "searchfilterhost", "msmpeng", "nissrv",
    "securityhealthservice", "wmiprvse", "dwm",
}


def top_processes(limit: int = 7) -> dict:
    """占用最高的前 N 个进程，按 CPU、内存各排一份。

    `cpu_percent` 第一次调用返回的是「基线」（恒为 0），必须隔一小段时间再问
    才有真实差值 —— 所以先空跑一遍建基线，等一下再采。这个函数跑在工作线程里，
    0.4 秒的等待不会卡界面，但能让面板第一帧就显示出真实的 CPU 数字。

    **CPU 百分比要除以逻辑核心数**：psutil 给的是「核·百分比」，单线程跑满
    就是 100%，12 核机器上满载能到 1200%，跟任务管理器（整机 100% 封顶）
    完全不是一个量纲。不归一化的话，面板会出现「CPU 79%、内存 1%」这种
    看似离谱的组合 —— 其实只是两个数字的分母不同。
    """
    try:
        for _ in psutil.process_iter(["cpu_percent"]):
            pass
    except Exception:
        pass
    time.sleep(0.4)

    ncpu = psutil.cpu_count(logical=True) or 1
    procs: list[dict] = []
    try:
        for p in psutil.process_iter(
            ["pid", "name", "cpu_percent", "memory_percent", "memory_info"]
        ):
            try:
                info = p.info
                name = (info.get("name") or "").strip()
                if not name:
                    continue
                stem = name[:-4] if name.lower().endswith(".exe") else name
                if stem.lower() in _SKIP_PROCS:
                    continue
                mem_info = info.get("memory_info")
                core_pct = float(info.get("cpu_percent") or 0.0)
                procs.append(
                    {
                        "pid": int(info["pid"]),
                        "name": stem,
                        "cpu": core_pct / ncpu,      # 整机占比，和任务管理器同口径
                        "cpu_core": core_pct,        # 单核口径，留着备查
                        "mem_pct": float(info.get("memory_percent") or 0.0),
                        "rss": int(mem_info.rss) if mem_info else 0,
                    }
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, ValueError):
                continue
    except Exception as exc:
        return {"error": str(exc)}

    by_cpu = sorted(procs, key=lambda x: x["cpu"], reverse=True)[:limit]
    by_mem = sorted(procs, key=lambda x: x["mem_pct"], reverse=True)[:limit]
    return {"cpu": by_cpu, "mem": by_mem, "ncpu": ncpu, "ts": time.time()}


# ---------------------------------------------------------------- 采样器


class Sampler:
    """有状态的采样器：缓存静态信息，计算速率。"""

    def __init__(self) -> None:
        self.gpu = GpuProbe()
        self._last_net = None
        self._last_net_ts = None
        self._last_disk_io = None
        self._last_disk_io_ts = None
        self._partitions: list[str] = []
        self._disk_cache: list[dict] = []
        self._disk_ts = 0.0
        self._disk_scan_ts = 0.0
        # 电池查询走 WMI，比读内存计数器慢；10 秒一次足够，笔记本上也不心疼
        self._bat_cache: dict | None = None
        self._bat_ts = 0.0
        psutil.cpu_percent(None)  # 预热，避免首帧 0%
        self._scan_partitions()

    def _scan_partitions(self) -> None:
        self._disk_scan_ts = time.monotonic()
        sysdrive = os.environ.get("SystemDrive", "C:").upper()
        found: list[str] = []
        try:
            for part in psutil.disk_partitions(all=False):
                opts = part.opts.lower()
                if "cdrom" in opts or not part.fstype:
                    continue
                try:
                    if psutil.disk_usage(part.mountpoint).total < 2 * 1024**3:
                        continue
                except (PermissionError, OSError):
                    continue
                found.append(part.mountpoint)
        except Exception:
            pass
        found.sort(key=lambda m: (0 if m.upper().rstrip("\\").startswith(sysdrive) else 1, m))
        self._partitions = found[:5]  # 到底能画几行由界面按屏幕高度决定

    def _disks(self, force: bool = False) -> list[dict]:
        now = time.monotonic()
        if not force and now - self._disk_ts < 4.0 and self._disk_cache:
            return self._disk_cache
        if now - self._disk_scan_ts > 30.0:
            self._scan_partitions()
        rows = []
        for mount in self._partitions:
            try:
                usage = psutil.disk_usage(mount)
            except (PermissionError, OSError):
                continue
            rows.append(
                {
                    "label": mount.rstrip("\\"),
                    "total": usage.total,
                    "used": usage.used,
                    "percent": usage.percent,
                }
            )
        self._disk_ts = now
        self._disk_cache = rows
        return rows

    def sample(self) -> dict:
        now = time.monotonic()
        cpu = psutil.cpu_percent(None)
        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()

        freq_mhz = 0.0
        try:
            freq = psutil.cpu_freq()
            if freq and freq.current:
                freq_mhz = float(freq.current)
        except Exception:
            pass

        up = down = 0.0
        total_up = total_down = 0
        try:
            # 一次调用拿全量：带 pernic=False 是汇总口径，别去循环网卡 ——
            # 每帧走一遍 psutil 的网卡枚举，比多拿几个计数字段贵得多。
            counters = psutil.net_io_counters()
            total_up = int(counters.bytes_sent)
            total_down = int(counters.bytes_recv)
            if self._last_net is not None and self._last_net_ts:
                dt = max(now - self._last_net_ts, 0.001)
                up = max(counters.bytes_sent - self._last_net.bytes_sent, 0) / dt
                down = max(counters.bytes_recv - self._last_net.bytes_recv, 0) / dt
            self._last_net = counters
            self._last_net_ts = now
        except Exception:
            pass

        # 磁盘读写速率。编译卡住时最想分清的就是"CPU 在算"还是"磁盘在满速跑"，
        # 而这两件事在界面上长得一模一样（都是机器变慢）。
        # 不带 perdisk 是全盘汇总，一次调用就够；差分必须用 monotonic，
        # 用 wall clock 会被系统对时/夏令时跳变打成负数。
        read_bps = write_bps = 0.0
        try:
            dio = psutil.disk_io_counters()
            if dio is not None:
                if self._last_disk_io is not None and self._last_disk_io_ts:
                    dt = max(now - self._last_disk_io_ts, 0.001)
                    read_bps = max(dio.read_bytes - self._last_disk_io.read_bytes, 0) / dt
                    write_bps = max(dio.write_bytes - self._last_disk_io.write_bytes, 0) / dt
                self._last_disk_io = dio
                self._last_disk_io_ts = now
        except Exception:
            pass

        try:
            uptime = time.time() - psutil.boot_time()
        except Exception:
            uptime = 0.0

        return {
            "ts": time.time(),
            "cpu": cpu,
            "cores": psutil.cpu_count(logical=False) or 0,
            "threads": psutil.cpu_count(logical=True) or 0,
            "freq_mhz": freq_mhz,
            "mem_percent": mem.percent,
            "mem_used": mem.used,
            "mem_total": mem.total,
            "swap_percent": swap.percent,
            "disks": self._disks(),
            "net_up": up,
            "net_down": down,
            # 累计值取的是"整机开机以来"的网卡计数，和任务管理器同口径
            "net_total_up": total_up,
            "net_total_down": total_down,
            "disk_read_bps": read_bps,
            "disk_write_bps": write_bps,
            "gpu": self.gpu.read() if self.gpu.available else None,
            "battery": self._battery(now),
            "uptime": uptime,
        }

    def _battery(self, now: float) -> dict | None:
        """电量与是否插电。台式机返回 None，界面据此隐藏。"""
        if now - self._bat_ts < 10.0:
            return self._bat_cache
        self._bat_ts = now
        try:
            bat = psutil.sensors_battery()
        except Exception:
            bat = None
        if bat is None:
            self._bat_cache = None
            return None
        self._bat_cache = {
            "percent": float(bat.percent),
            "plugged": bool(bat.power_plugged),
        }
        return self._bat_cache


if __name__ == "__main__":
    s = Sampler()
    print("gpu available:", s.gpu.available, s.gpu.name)
    for _ in range(3):
        snap = s.sample()
        print(
            f"CPU {snap['cpu']:.1f}%  MEM {snap['mem_percent']:.1f}%  "
            f"GPU {snap['gpu']}  "
            f"UP {human_speed(snap['net_up'])}  DOWN {human_speed(snap['net_down'])}"
        )
        for d in snap["disks"]:
            print(f"   {d['label']} {d['percent']}% {human_bytes(d['used'])}/{human_bytes(d['total'])}")
        time.sleep(1.2)
