# -*- coding: utf-8 -*-
"""每日待办 / 事件提醒的数据层。

数据文件 `todo.json` 和 `config.json` 同目录（frozen 时在 exe 旁边，源码运行时
在 `源码/` 下；目录不可写时退到 `%APPDATA%\\DeskMonitor\\`）。结构：

    {
      "version": 1,
      "days": {
        "2026-12-17": [
          {"id": "t-1765...", "text": "写周报", "done": false,
           "kind": "todo", "time": "", "created": 1765...,
           "done_at": 0, "notified": false, "carried_from": ""}
        ]
      },
      "meta": {"yesterday_reminded": "2026-12-17",
               "carry_dismissed": "2026-12-17"}
    }

- `kind`：`"todo"` 普通待办 / `"event"` 事件提醒（可带 `time: "HH:MM"`，
  空串表示"当天提醒 / 全天"）。
- `carried_from`：这条是从哪一天顺延过来的（`YYYY-MM-DD`，空串 = 原本就在这天）。
  只是"出身标记"，不参与任何提醒/统计逻辑，面板拿它画一枚「顺延」徽章。
  旧数据没有这个字段，读进来一律补 `""`。
- 日期键一律用本地日期 `YYYY-MM-DD`（用户说的"昨天/今天"是按本地时区算的）。

两条硬约束（面板每 16ms 就可能重绘一次）：
  1. 模块级内存缓存：`load()` 只读一次盘，之后所有读都走内存，paintEvent 里
     绝不碰文件系统；
  2. 所有写操作都是「写 `.tmp` 再 `os.replace`」的原子替换 —— 断电、强杀、
     同时开两个进程，磁盘上也只会是完整的旧文件或完整的新文件。
文件缺失或损坏一律当空数据，不把异常抛进绘制路径。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import random
import re
import sys
import time

TEXT_MAX = 120                 # 单条待办最长字数（超出的截断）
VERSION = 1

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

# add(day, text, kind, time) 的 `time` 参数会遮住模块名，这里留一个别名叫法
_time_now = time.time

# ---------------------------------------------------------------- 内存缓存

_PATH: str | None = None       # None = 还没解析过默认路径
_LOADED = False
_DATA: dict | None = None


# ---------------------------------------------------------------- 路径


def _dir_writable(path: str) -> bool:
    """探测目录是否可写，但不留残留文件。"""
    probe = os.path.join(path, ".wb_todo_test")
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("")
        os.remove(probe)
        return True
    except OSError:
        return False


def _default_path() -> str:
    """默认数据文件路径。判断逻辑与 monitor.py 的 config.json 保持一致：
    优先跟程序放在一起（绿色版），目录不可写才退到 %APPDATA%。"""
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(sys.executable)
    else:
        app_dir = os.path.dirname(os.path.abspath(__file__))
    primary = os.path.join(app_dir, "todo.json")
    if _dir_writable(app_dir):
        return primary
    base = os.path.join(
        os.environ.get("APPDATA", os.path.expanduser("~")), "DeskMonitor"
    )
    return os.path.join(base, "todo.json")


def data_path() -> str:
    """当前使用的 todo.json 路径（首次调用时解析并记住）。"""
    global _PATH
    if _PATH is None:
        _PATH = _default_path()
    return _PATH


def set_data_path(path: str | None) -> None:
    """切换数据文件并清空缓存。测试 / 离屏截图用，避免碰到真实 todo.json。"""
    global _PATH, _LOADED, _DATA
    _PATH = path
    _LOADED = False
    _DATA = None


def reload() -> dict:
    """丢弃内存缓存并重新读盘。"""
    global _LOADED, _DATA
    _LOADED = False
    _DATA = None
    return load()


# ---------------------------------------------------------------- 日期 / 时间工具


def _to_ts(now=None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, (int, float)):
        return float(now)
    if hasattr(now, "timestamp"):
        try:
            return float(now.timestamp())
        except Exception:
            return time.time()
    try:
        return time.mktime(now)
    except (TypeError, ValueError):
        return time.time()


def today_str(now=None) -> str:
    """本地日期 YYYY-MM-DD。`now` 可传秒级时间戳 / struct_time / None。"""
    return time.strftime("%Y-%m-%d", time.localtime(_to_ts(now)))


def _valid_day_key(day: str) -> bool:
    if not isinstance(day, str) or len(day) != 10:
        return False
    try:
        _dt.date.fromisoformat(day)
        return True
    except ValueError:
        return False


def _check_day(day: str) -> str:
    if not _valid_day_key(day):
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return day


def shift_day(day: str, delta: int) -> str:
    """日期加减天数（跨月跨年都按日历算）。"""
    d = _dt.date.fromisoformat(day)
    return (d + _dt.timedelta(days=int(delta))).isoformat()


def weekday(day: str) -> int:
    """周一 = 0 ... 周日 = 6（周历条从周一开始排）。"""
    return _dt.date.fromisoformat(day).weekday()


def valid_time(text: str) -> bool:
    """是否是非空的合法 HH:MM（00:00–23:59）。允许一位小时，如 9:30。"""
    return bool(_TIME_RE.match((text or "").strip()))


def normalize_time(text: str) -> str:
    """把时间规整为 HH:MM；空串返回空串；不合法抛 ValueError。"""
    s = (text or "").strip()
    if not s:
        return ""
    m = _TIME_RE.match(s)
    if not m:
        raise ValueError("时间格式应为 HH:MM")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _new_id() -> str:
    """给条目一个短 id：毫秒时间戳 + 随机段，足够在同一天里区分。"""
    return f"t-{int(time.time() * 1000)}-{random.randrange(0x10000, 0xFFFFF):05x}"


# ---------------------------------------------------------------- 读 / 写


def _as_float(v, default: float) -> float:
    try:
        out = float(v)
        if out != out:           # NaN
            return default
        return out
    except (TypeError, ValueError):
        return default


def _sanitize(raw) -> dict:
    """把任意读到的 JSON 规整成可信结构：字段缺了补默认，类型不对就丢。"""
    out = {"version": VERSION, "days": {}, "meta": {}}
    if not isinstance(raw, dict):
        return out
    days_in = raw.get("days")
    if isinstance(days_in, dict):
        for key, arr in days_in.items():
            if not _valid_day_key(key) or not isinstance(arr, list):
                continue
            items: list[dict] = []
            seen: set[str] = set()
            for it in arr:
                if not isinstance(it, dict):
                    continue
                text = it.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                kind = it.get("kind") if it.get("kind") in ("todo", "event") else "todo"
                tval = it.get("time") if isinstance(it.get("time"), str) else ""
                if kind != "event":
                    tval = ""
                elif tval.strip():
                    tval = normalize_time(tval) if valid_time(tval) else ""
                else:
                    tval = ""
                iid = it.get("id") if isinstance(it.get("id"), str) and it.get("id") else ""
                if not iid or iid in seen:
                    iid = _new_id()
                    while iid in seen:
                        iid = _new_id()
                seen.add(iid)
                # 顺延出身：只认合法日期，缺失/脏值一律当"不是顺延过来的"
                cf = it.get("carried_from")
                if not isinstance(cf, str) or not _valid_day_key(cf):
                    cf = ""
                items.append(
                    {
                        "id": iid,
                        "text": text.strip()[:TEXT_MAX],
                        "done": bool(it.get("done")),
                        "kind": kind,
                        "time": tval,
                        "created": _as_float(it.get("created"), time.time()),
                        "done_at": _as_float(it.get("done_at"), 0.0),
                        "notified": bool(it.get("notified")),
                        "carried_from": cf,
                    }
                )
            if items:
                out["days"][key] = items
    meta_in = raw.get("meta")
    if isinstance(meta_in, dict):
        for k in ("yesterday_reminded", "carry_dismissed",
                  "weekly_reminded", "weekly_copied"):
            v = meta_in.get(k)
            if isinstance(v, str) and _valid_day_key(v):
                out["meta"][k] = v
        # 复制过哪几周（历史周复制不能顶掉"本周已复制"的判定）
        weeks = meta_in.get("weekly_copied_weeks")
        if isinstance(weeks, list):
            clean: list[str] = []
            for w in weeks:
                if isinstance(w, str) and _valid_day_key(w) and w not in clean:
                    clean.append(w)
            if clean:
                out["meta"]["weekly_copied_weeks"] = clean[-8:]
    return out


def load() -> dict:
    """读入内存缓存。只读一次盘；之后都直接返回缓存对象。"""
    global _LOADED, _DATA
    if _LOADED and _DATA is not None:
        return _DATA
    raw = None
    try:
        with open(data_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError, TypeError):
        raw = None
    _DATA = _sanitize(raw)
    _LOADED = True
    return _DATA


def save() -> bool:
    """原子落盘：先写 todo.json.tmp，再 os.replace 替换。失败返回 False。"""
    data = load()
    path = data_path()
    try:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def set_data(days: dict | None = None, meta: dict | None = None) -> None:
    """测试 / 离屏渲染用：直接替换内存数据（不写盘）。"""
    global _LOADED, _DATA
    _DATA = _sanitize(
        {"version": VERSION, "days": days or {}, "meta": meta or {}}
    )
    _LOADED = True


# ---------------------------------------------------------------- 查询


def items(day: str) -> list[dict]:
    """某一天的全部条目（返回副本：外部改了不会污染缓存）。"""
    data = load()
    return [dict(it) for it in (data["days"].get(day) or [])]


def pending(day: str) -> list[dict]:
    """某一天还没完成的条目。"""
    data = load()
    return [dict(it) for it in (data["days"].get(day) or []) if not it.get("done")]


def progress(day: str) -> tuple[int, int]:
    """(已完成数, 总数)。"""
    arr = load()["days"].get(day) or []
    total = len(arr)
    done = sum(1 for it in arr if it.get("done"))
    return done, total


def _find(data: dict, day: str, item_id: str) -> tuple[list, int]:
    arr = data["days"].get(day)
    if not isinstance(arr, list):
        return [], -1
    for idx, it in enumerate(arr):
        if it.get("id") == item_id:
            return arr, idx
    return arr, -1


# ---------------------------------------------------------------- 修改


def add(day: str, text: str, kind: str = "todo", time: str = "") -> dict:
    """新增一条。文本空白 / 时间非法会抛 ValueError，绝不写脏数据。"""
    _check_day(day)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("内容不能为空")
    clean = text.strip()[:TEXT_MAX]
    if kind not in ("todo", "event"):
        raise ValueError("类型只能是待办或提醒")
    tval = ""
    if kind == "event":
        tval = normalize_time(time)
    data = load()
    item = {
        "id": _new_id(),
        "text": clean,
        "done": False,
        "kind": kind,
        "time": tval,
        "created": _time_now(),
        "done_at": 0.0,
        "notified": False,
        "carried_from": "",
    }
    arr = data["days"].setdefault(day, [])
    # 同毫秒并发添加也没事：id 冲突就重摇
    existing = {it.get("id") for it in arr}
    while item["id"] in existing:
        item["id"] = _new_id()
    arr.append(item)
    save()
    return dict(item)


def toggle(day: str, item_id: str) -> dict | None:
    """翻转完成状态，维护 done_at。找不到返回 None。"""
    data = load()
    arr, idx = _find(data, day, item_id)
    if idx < 0:
        return None
    it = arr[idx]
    it["done"] = not bool(it.get("done"))
    it["done_at"] = time.time() if it["done"] else 0.0
    save()
    return dict(it)


def delete(day: str, item_id: str) -> bool:
    """删除一条；某天删空后把日期键也摘掉，保持文件干净。"""
    data = load()
    arr, idx = _find(data, day, item_id)
    if idx < 0:
        return False
    arr.pop(idx)
    if not arr:
        data["days"].pop(day, None)
    save()
    return True


def _now_hm() -> str:
    """当前本地时间 HH:MM。

    单独抽出来是为了避开 `edit()` 形参 `time` 对模块名的遮蔽：模块级函数里
    的 `time` 仍然是 time 模块，而 `edit()` 内部不能直接写 `time.strftime`。
    """
    return time.strftime("%H:%M", time.localtime(_time_now()))


def edit(
    day: str,
    item_id: str,
    text: str | None = None,
    kind: str | None = None,
    time: str | None = None,
) -> dict | None:
    """改一条已有的内容 / 类型 / 时间。找不到条目返回 None。

    参数为 None 表示「这一项不动」。三条硬约束：

      1. **只改内容层**：`id` / `done` / `created` / `done_at` / `notified`
         不因为改文字而变 —— 编辑一条已完成的，它还是完成态；完成时间、创建
         时间也不动（否则排序和统计会莫名跳动）。
      2. **最终类型不是提醒就没有时间**：`kind == "todo"` 时 `time` 一律置空，
         不留下一个"看不见的 14:30"。
      3. **`notified` 只在"时间往后挪"时复位**：改完是提醒、有 HH:MM、并且
         那个时间点还没到（晚于此刻），且类型或时间确实变了 → 复位成 False，
         让它在新的时间点能再提醒一次。其余情况保留原值：
           · 只改文字不该重复弹窗；
           · 改到一个已经过去的时间点不该立刻补弹；
           · 待办 ↔ 提醒 但没给时间同理。
    没有实际变化（文本 / 类型 / 时间都没变）时不写盘，直接返回当前副本。

    校验失败抛 ValueError（和 add 一致）：空文本、非法类型、非法时间。
    """
    if not _valid_day_key(day):
        # 和 toggle / delete 一致：日期不合法当作"找不到"，返回 None 不抛异常
        return None
    data = load()
    arr, idx = _find(data, day, item_id)
    if idx < 0:
        return None
    it = arr[idx]

    old_text = it.get("text", "") or ""
    old_kind = it.get("kind") if it.get("kind") in ("todo", "event") else "todo"
    old_time = it.get("time", "") or ""
    if old_kind != "event":
        old_time = ""

    new_text = old_text
    if text is not None:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("内容不能为空")
        new_text = text.strip()[:TEXT_MAX]

    new_kind = old_kind
    if kind is not None:
        if kind not in ("todo", "event"):
            raise ValueError("类型只能是待办或提醒")
        new_kind = kind

    new_time = old_time
    if time is not None:
        new_time = normalize_time(time) if new_kind == "event" else ""
    if new_kind != "event":
        new_time = ""                      # 不是提醒就没有时间这一说

    kind_changed = new_kind != old_kind
    time_changed = new_time != old_time
    if new_text == old_text and not kind_changed and not time_changed:
        return dict(it)                    # 什么都没变：不写盘、不动 notified

    it["text"] = new_text
    it["kind"] = new_kind
    it["time"] = new_time
    if (
        new_kind == "event"
        and new_time
        and (kind_changed or time_changed)
        and new_time > _now_hm()
    ):
        it["notified"] = False             # 挪到未来 → 到那个点还能再提醒一次
    save()
    return dict(it)


def move(day: str, item_id: str, to_day: str = "") -> bool:
    """把一条顺延到另一天（默认次日），追加到目标日末尾。

    顺延过去的条目记下出身（`carried_from = day`），面板据它画「顺延」徽章。
    """
    _check_day(day)
    if not to_day:
        to_day = shift_day(day, 1)
    _check_day(to_day)
    if to_day == day:
        return False
    data = load()
    arr, idx = _find(data, day, item_id)
    if idx < 0:
        return False
    item = arr.pop(idx)
    if not arr:
        data["days"].pop(day, None)
    item["carried_from"] = day
    data["days"].setdefault(to_day, []).append(item)
    save()
    return True


def carry_over(from_day: str, to_day: str) -> int:
    """把 from_day 所有未完成项按原顺序追加到 to_day，已完成项留在原处。

    返回移动的条数。保留每条的 kind / time / created 原值（一条带时间的提醒
    顺延过来仍是提醒，只是日期变了）；另外给每条记上 `carried_from = from_day`，
    好让面板在行上标一枚「顺延」徽章（用户反馈："顺延"原来在行上完全看不见）。
    """
    _check_day(from_day)
    _check_day(to_day)
    if from_day == to_day:
        return 0
    data = load()
    src = data["days"].get(from_day)
    if not src:
        return 0
    moving = [it for it in src if not it.get("done")]
    if not moving:
        return 0
    staying = [it for it in src if it.get("done")]
    if staying:
        data["days"][from_day] = staying
    else:
        data["days"].pop(from_day, None)
    for it in moving:
        it["carried_from"] = from_day
    data["days"].setdefault(to_day, []).extend(moving)
    save()
    return len(moving)


# ---------------------------------------------------------------- 摘要 / 提醒


def summary(now=None) -> dict:
    """给主面板入口行 / 提醒用的纯内存摘要。"""
    today = today_str(now)
    yday = shift_day(today, -1)
    data = load()
    t_arr = data["days"].get(today) or []
    y_arr = data["days"].get(yday) or []
    done = sum(1 for it in t_arr if it.get("done"))
    return {
        "today": today,
        "today_done": done,
        "today_total": len(t_arr),
        "yday": yday,
        "yday_pending": sum(1 for it in y_arr if not it.get("done")),
        "yday_dismissed": data["meta"].get("carry_dismissed") == today,
    }


def take_yesterday_reminder(now=None) -> tuple[str, list[dict]] | None:
    """昨天有未完成项则返回 (昨天, 未完成项)；每天只触发一次（重启也不重复）。

    调用即把 `meta["yesterday_reminded"]` 记成今天（即使昨天没有未完成也记，
    免得每次轮询都重新扫描一遍）。
    """
    today = today_str(now)
    yday = shift_day(today, -1)
    data = load()
    if data["meta"].get("yesterday_reminded") == today:
        return None
    data["meta"]["yesterday_reminded"] = today
    save()
    pend = [dict(it) for it in (data["days"].get(yday) or []) if not it.get("done")]
    if pend:
        return yday, pend
    return None


def due_events(now=None) -> list[dict]:
    """今天到点（或全天）且还没提醒过的事件项。

    每项只提醒一次：标记 notified=True 后落盘保存。过去日期没提醒的事件
    不再补弹 —— 隔天弹一条"昨天 14:30 的提醒"只会让人困惑。
    返回的每项额外带 `day` 字段，方便调用方回跳到对应日期。
    """
    ts = _to_ts(now)
    today = today_str(ts)
    hm = time.strftime("%H:%M", time.localtime(ts))
    data = load()
    arr = data["days"].get(today) or []
    due: list[dict] = []
    for it in arr:
        if it.get("kind") != "event" or it.get("done") or it.get("notified"):
            continue
        tval = it.get("time") or ""
        if tval and hm < tval:
            continue
        due.append(it)
    if not due:
        return []
    for it in due:
        it["notified"] = True
    save()
    out: list[dict] = []
    for it in due:
        copy = dict(it)
        copy["day"] = today
        out.append(copy)
    return out


def set_carry_dismissed(now=None) -> None:
    """把「昨天未完成」横幅收起来：当天不再显示。"""
    today = today_str(now)
    data = load()
    data["meta"]["carry_dismissed"] = today
    save()


def is_carry_dismissed(now=None) -> bool:
    return load()["meta"].get("carry_dismissed") == today_str(now)


# ---------------------------------------------------------------- 周报（复制给 AI）
#
# 用户每周五下班前要把「本周工作计划」发给 AI 总结，所以这里把选中日所在周
# （周一→周日，和面板周历同一个起点）拼成一段可直接粘贴的 Markdown。
# 只读 `items()` / 模块缓存，不写盘、不碰剪贴板（剪贴板归面板/宿主）。

_WEEK_CN = ("一", "二", "三", "四", "五", "六", "日")


def week_bounds(day: str | None = None) -> tuple[str, str]:
    """返回 day（默认今天）所在周的 (周一, 周日)。周日属于当周。"""
    base = day if day else today_str()
    _check_day(base)
    mon = shift_day(base, -weekday(base))
    return mon, shift_day(mon, 6)


def _week_range_label(mon: str, sun: str) -> str:
    """周区间文案：同年 `M月D日–M月D日`，跨年 `YYYY年M月D日–YYYY年M月D日`。"""
    y1, m1, d1 = (int(x) for x in mon.split("-"))
    y2, m2, d2 = (int(x) for x in sun.split("-"))
    if y1 == y2:
        return f"{m1}月{d1}日–{m2}月{d2}日"
    return f"{y1}年{m1}月{d1}日–{y2}年{m2}月{d2}日"


def week_range_label(day: str | None = None, now=None) -> str:
    """选中日所在周的区间文案（给面板的复制反馈用）。"""
    base = day if day else today_str(now)
    mon, sun = week_bounds(base)
    return _week_range_label(mon, sun)


def week_stats(day: str | None = None, now=None) -> tuple[int, int]:
    """该周 (总条数, 已完成条数)。纯内存读缓存。"""
    base = day if day else today_str(now)
    mon, _sun = week_bounds(base)
    data = load()
    total = 0
    done = 0
    for offset in range(7):
        arr = data["days"].get(shift_day(mon, offset)) or []
        total += len(arr)
        done += sum(1 for it in arr if it.get("done"))
    return total, done


def _one_line(text: str) -> str:
    """压成一行：换行/制表/连续空格都并成一个空格，别让正文把 Markdown 列表拆断。"""
    return " ".join(str(text or "").split())


def week_markdown(day: str | None = None, now=None) -> str:
    """把选中日所在周（周一→周日）的记录拼成可直接粘贴给 AI 的 Markdown。

    - 空周返回 ""（调用方据此提示"这一周还没有记录"，不覆盖剪贴板）；
    - 条目顺序严格按 items(day) 的存储顺序，不重排；
    - 没有记录的日期整天不出现；event 带时间时写成 `- [ ] 14:30 事项`。
    """
    base = day if day else today_str(now)
    mon, sun = week_bounds(base)
    label = _week_range_label(mon, sun)

    out_days: list[list[str]] = []
    total = 0
    done = 0
    for offset in range(7):
        d = shift_day(mon, offset)
        arr = items(d)
        if not arr:
            continue
        try:
            _, m, dd = d.split("-")
            head = f"## {int(m)}月{int(dd)}日 周{_WEEK_CN[weekday(d)]}"
        except ValueError:
            continue
        lines = [head]
        for it in arr:
            text = _one_line(it.get("text", ""))
            if not text:
                continue
            prefix = ""
            if it.get("kind") == "event":
                tval = (it.get("time") or "").strip()
                if tval:
                    prefix = f"{tval} "
            mark = "x" if it.get("done") else " "
            lines.append(f"- [{mark}] {prefix}{text}")
            total += 1
            if it.get("done"):
                done += 1
        if len(lines) > 1:             # 只有真的写出条目才算这一天有记录
            out_days.append(lines)
    if not out_days:
        return ""

    body = "\n\n".join("\n".join(lines) for lines in out_days)
    intro = (
        f"以下是我本周（{label}）的工作记录，请帮我总结成一份简洁的周报"
        "（区分已完成与未完成，提炼重点，并指出需要跟进的事项）："
    )
    return (
        f"{intro}\n\n"
        f"# 本周工作记录 · {label}\n\n"
        f"共 {total} 条 · 已完成 {done} 条 · 未完成 {total - done} 条\n\n"
        f"{body}"
    )


# ---------------------------------------------------------------- 周五自动提醒
#
# 每周五 17:00 之后，如果这一周有记录、还没提醒过、也没被复制过，就弹一张
# 天蓝卡提醒用户"把本周汇总发给 AI"。每周最多一次（meta 落盘），重启不重复。


def week_key(day: str | None = None) -> str:
    """该日所在周的周一日期串，作为"这一周"的稳定标识。"""
    base = day if day else today_str()
    return week_bounds(base)[0]


def mark_week_copied(day: str | None = None) -> str:
    """记下"复制过的这一周"。返回被标记的 week_key。

    同时维护两个字段：
      · `weekly_copied`：最近一次复制的周（单值，兼容简单判定）；
      · `weekly_copied_weeks`：最近 8 个复制过的周（列表）—— 这样先复制本周、
        再回头看历史周复制一次，也不会把"本周已复制"冲掉。
    """
    base = day if day else today_str()
    wk = week_key(base)
    data = load()
    meta = data["meta"]
    meta["weekly_copied"] = wk
    weeks = meta.get("weekly_copied_weeks")
    if not isinstance(weeks, list):
        weeks = []
    if wk not in weeks:
        weeks.append(wk)
    meta["weekly_copied_weeks"] = weeks[-8:]
    save()
    return wk


def take_weekly_reminder(now=None) -> dict | None:
    """周五 17:00 之后提醒一次"复制本周给 AI"。

    触发条件（全部满足）：
      · 本地时间是周五且 (hour, minute) >= (17, 0)；
      · 本周（周一→周日）至少 1 条记录；
      · 本周还没提醒过（`meta["weekly_reminded"] != 本周 week_key`）；
      · 本周还没被复制过（`weekly_copied*` 里没有本周）。
    返回 {"week", "total", "done", "pending"}；其余情况一律 None。
    无论触发还是因"空周 / 已复制"跳过，都会把 weekly_reminded 记成本周并落盘，
    保证同一周不会反复判定、重启不重复。
    """
    ts = _to_ts(now)
    lt = time.localtime(ts)
    if lt.tm_wday != 4:                     # 周五（周一=0）
        return None
    if (lt.tm_hour, lt.tm_min) < (17, 0):
        return None
    today = today_str(ts)
    wk = week_key(today)
    data = load()
    meta = data["meta"]
    if meta.get("weekly_reminded") == wk:
        return None
    total, done = week_stats(today)
    if total == 0:
        meta["weekly_reminded"] = wk
        save()
        return None
    copied = meta.get("weekly_copied") == wk
    if not copied:
        weeks = meta.get("weekly_copied_weeks")
        if isinstance(weeks, list) and wk in weeks:
            copied = True
    if copied:
        meta["weekly_reminded"] = wk
        save()
        return None
    meta["weekly_reminded"] = wk
    save()
    return {
        "week": wk,
        "total": total,
        "done": done,
        "pending": total - done,
    }
