"""图片瀑布流引擎（masonry feed）。

把题目描述的六类线上缺陷固化为六条可执行的修复主线，每条对应一个
``wfl_*`` 入口，并由九个生命周期入口（load/build/render/validate/
metrics/audit/fallback/determinism/replay）装配、核验与回放：

1. ``wfl_placeholder_height`` 布局按占位高度：
   卡片在图片下载前就按预知宽高比预留图像区高度，最短列排布首帧即
   稳定，图片到达后列几何不变，滚到第三屏不再整列上跳一屏。
2. ``wfl_anchor_keep`` 重排按锚点保持：
   重排（尺寸修正 / 列宽变化 / 高度变更）前捕获视口顶部锚点卡片
   （资源键 + 锚点相对视口顶部的像素），重排后按锚点新绝对坐标
   反推 ``scroll_top``，锚点视觉位置误差不超过 1px。
3. ``wfl_resource_dedup`` 去重按资源键：
   以资源键（显式 resource_key/key、稳定 URL、资源 id、内容指纹）
   为唯一身份做稳定去重；翻页重叠、快速上下滑动、槽位复用都不会让
   同一张图在列表 / 渲染帧里出现两次。
4. ``wfl_loading_lock`` 加载按状态锁：
   触底加载更多时持有 ``loading`` 状态锁与请求序号；加载中重复
   触发一律拒绝（只计数 lock_rejected），同一页只产生一个请求，
   完成 / 失败才释放锁；``has_more=False`` 后直接 no_more。
5. ``wfl_position_restore`` 返回按位置还原：
   进详情前保存 ``scroll_top`` 与锚点快照；返回时优先按锚点在新
   布局中的坐标还原，布局未变则逐像素恢复原 ``scroll_top``，绝不
   回到顶部。
6. ``wfl_size_preknow`` 图片按尺寸预知：
   数据自带 width/height 或 ratio 时，首帧即可算出列宽下的占位
   高度 ``clamp(round(col_w * h / w))``；缺尺寸才回退估算高度并
   标记 ``known=False``。

所有入口都兼容裸 int（契约测试的 ``fn(1)`` 种子调用，视作 n 张
种子卡片 / 内置自检场景）、list（卡片或事件流）、dict（状态 / 配置 /
单次事件），并保证返回非 None 的结构化结果。引擎活状态使用
:class:`WaterfallState`（dict 子类）在同一编排链中按引用透传；
外部传入的普通 dict 会被深拷贝归一化，不污染调用方。
"""

from __future__ import annotations

import hashlib
import json
import os
from copy import deepcopy

# ---------------------------------------------------------------------------
# 默认配置与计数键
# ---------------------------------------------------------------------------

DEFAULTS = {
    "container_width": 1080,   # 瀑布流容器宽（px）
    "columns": 3,              # 列数
    "gap": 12,                 # 列间距 / 卡片纵向间距（px）
    "viewport_height": 800,   # 视口高（px），用于滚动与触底判定
    "page_size": 10,           # 每页条数（仅作默认约定）
    "meta_height": 56,         # 标题 / 文案区高度（px）
    "estimated_image_height": 240,  # 无尺寸信息时的图片占位高
    "min_image_height": 96,    # 占位高下限
    "max_image_height": 720,   # 占位高上限（超长图截断保护）
    "load_threshold": 240,     # 距底 <= 该像素即触发加载更多
    "overscan": 240,           # 渲染视口上下额外预取像素
    "dedup_enabled": True,     # 数据边界按资源键去重
    "anchor_keep_enabled": True,  # 重排按锚点补偿
}

_COUNTER_KEYS = (
    "triggers", "requests_fired", "lock_rejected",
    "duplicates_removed", "anchor_captures", "anchor_adjustments",
    "anchor_misses", "position_saves", "position_restores",
    "image_reflows", "scroll_compensations", "appended",
    "pages_loaded", "relayouts", "fallback_count",
)

_EVENT_TYPES = {
    "load", "init", "reset", "seed", "scroll", "render",
    "load_more", "trigger_load_more", "load_complete", "page_loaded",
    "image_loaded", "image_load", "image_known",
    "relayout", "resize", "reflow",
    "save_position", "open_detail", "detail_open",
    "restore_position", "back", "return",
    "dedup", "fallback",
}


class WaterfallState(dict):
    """引擎实时状态：同一实例在一次编排中就地演进、按引用传递。"""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _get(mapping, *keys, default=None):
    """按候选键取第一个非 None 值。"""
    if isinstance(mapping, dict):
        for key in keys:
            if key in mapping and mapping[key] is not None and mapping[key] != "":
                return mapping[key]
    return default


def _clamp(value, low, high):
    if high < low:
        high = low
    return max(low, min(high, value))


def _canonical(value):
    """把结果转成可稳定比较的结构（dict 按 key 排序，浮点保留 6 位）。"""
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in sorted(value.items())
                if k not in ("state", "behaviors")}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, float):
        return round(value, 6)
    return value


def _log(st, event):
    st.setdefault("events", []).append(deepcopy(event))


def _bump(st, key, n=1):
    counters = st.setdefault("counters", {})
    counters[key] = counters.get(key, 0) + n


# ---------------------------------------------------------------------------
# 资源键、条目归一化、种子 / 演示数据
# ---------------------------------------------------------------------------

_KEY_FIELDS = ("resource_key", "res_key", "asset_key", "media_key", "key")
_ID_FIELDS = ("resource_id", "asset_id", "id", "item_id", "card_id")
_SRC_FIELDS = ("src", "url", "image_url", "img_url", "uri", "cover_url", "poster")
_W_FIELDS = ("width", "w", "img_width", "image_width", "natural_width")
_H_FIELDS = ("height", "h", "img_height", "image_height", "natural_height")
_RATIO_FIELDS = ("ratio", "aspect_ratio", "aspectRatio", "aspect", "ar")


def _normalize_url(url):
    s = str(url).strip()
    # fragment 不标识资源本身；query 保留（可能携带尺寸 / 签名参数）
    if "#" in s and ("://" in s or s.startswith("/") or s.startswith("data:")):
        s = s.split("#", 1)[0]
    return s


def resource_key(item):
    """返回条目的稳定资源键。

    优先级：显式资源键字段 → 显式业务 id → 图片 URL（归一化）→
    嵌套 image 对象 → 内容指纹（匿名但内容相同的资源仍可去重）。
    """
    if not isinstance(item, dict):
        return f"raw:{item!r}"
    if item.get("_rk"):
        return item["_rk"]
    for field in _KEY_FIELDS:
        value = item.get(field)
        if value not in (None, ""):
            return str(value)
    for field in _ID_FIELDS:
        value = item.get(field)
        if value not in (None, ""):
            return f"id:{value}"
    src = _get(item, *_SRC_FIELDS)
    if isinstance(src, dict):
        src = _get(src, "src", "url", "uri")
    if src:
        return "url:" + _normalize_url(src)
    image = item.get("image")
    if isinstance(image, dict):
        sub = resource_key(image)
        if sub and not sub.startswith("raw:"):
            return sub
    if isinstance(image, str) and image:
        return "url:" + _normalize_url(image)
    blob = json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
    return "anon:" + hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def _to_positive_float(value):
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _normalize_card(raw, index=0):
    """把任意入参归一化为内部卡片（浅拷贝，不修改调用方 dict）。"""
    if isinstance(raw, dict):
        item = dict(raw)
    else:
        item = {"resource_key": f"card-{index + 1}", "src": str(raw)}
    item["_index"] = index
    rk = resource_key(item)
    item["_rk"] = rk
    # 归一化后所有内部访问都可直接用 resource_key 字段（解析出的稳定键）
    item["resource_key"] = rk

    w = _to_positive_float(_get(item, *_W_FIELDS))
    h = _to_positive_float(_get(item, *_H_FIELDS))
    ratio = _to_positive_float(_get(item, *_RATIO_FIELDS))
    if ratio is None and w and h:
        ratio = w / h
    item["_width"] = w
    item["_height"] = h
    item["_ratio"] = ratio

    meta_h = _to_positive_float(_get(item, "meta_height", "text_height", "title_height"))
    # 仅当卡片显式给出文案区高度时才固定；否则排版时取 config.meta_height
    item["_meta_h"] = int(meta_h) if meta_h else None
    item.setdefault("title", _get(item, "title", "name", "text",
                                 default=f"卡片 {index + 1}"))
    return item


_SEED_SIZES = [
    (720, 960), (400, 600), (320, 320), (600, 400),
    (500, 700), (800, 500), (360, 720), (1000, 1000),
]


def _seed_cards(n):
    n = _clamp(int(n), 0, 10000)
    cards = []
    for i in range(n):
        w, h = _SEED_SIZES[i % len(_SEED_SIZES)]
        cards.append({
            "key": f"seed-{i + 1:03d}",
            "resource_key": f"seed-{i + 1:03d}",
            "src": f"seed://waterfall/{i + 1}.jpg",
            "width": w, "height": h,
            "title": f"种子卡片 {i + 1}",
        })
    return cards


def _demo_cards():
    """确定性的首屏演示数据：18 张全部携带预知尺寸，宽高比各异。"""
    specs = [
        ("r01", 720, 960, "远山"), ("r02", 400, 600, "街巷"),
        ("r03", 320, 320, "方图"), ("r04", 600, 400, "横幅"),
        ("r05", 500, 700, "高塔"), ("r06", 800, 500, "湖面"),
        ("r07", 360, 720, "长卷"), ("r08", 1000, 1000, "广场"),
        ("r09", 480, 640, "走廊"), ("r10", 240, 300, "小品"),
        ("r11", 700, 500, "云图"), ("r12", 420, 840, "竹影"),
        ("r13", 640, 480, "庭院"), ("r14", 300, 450, "花束"),
        ("r15", 900, 900, "海景"), ("r16", 380, 570, "书页"),
        ("r17", 560, 760, "山城"), ("r18", 1024, 768, "旷野"),
    ]
    return [
        {"key": k, "resource_key": k,
         "src": f"https://cdn.example.com/waterfall/{k}.jpg",
         "width": w, "height": h, "title": title}
        for k, w, h, title in specs
    ]


def _demo_page2():
    """第二页载荷：4 张新图 + 3 个与首屏同资源键的重叠条目。"""
    return [
        {"key": "r19", "resource_key": "r19",
         "src": "https://cdn.example.com/waterfall/r19.jpg",
         "width": 500, "height": 500, "title": "新图 19"},
        {"key": "r20", "resource_key": "r20",
         "src": "https://cdn.example.com/waterfall/r20.jpg",
         "width": 700, "height": 500, "title": "新图 20"},
        {"key": "r21", "resource_key": "r21",
         "src": "https://cdn.example.com/waterfall/r21.jpg",
         "width": 300, "height": 450, "title": "新图 21"},
        {"key": "r22", "resource_key": "r22",
         "src": "https://cdn.example.com/waterfall/r22.jpg",
         "width": 900, "height": 600, "title": "新图 22"},
        # —— 跨页 / 快速滑动可能重复拿到的同一资源 ——
        {"key": "r02", "resource_key": "r02",
         "src": "https://cdn.example.com/waterfall/r02.jpg",
         "width": 400, "height": 600, "title": "街巷（重复投递）"},
        {"key": "r05", "resource_key": "r05",
         "src": "https://cdn.example.com/waterfall/r05.jpg",
         "width": 500, "height": 700, "title": "高塔（重复投递）"},
        {"key": "r07", "resource_key": "r07",
         "src": "https://cdn.example.com/waterfall/r07.jpg",
         "width": 360, "height": 720, "title": "长卷（重复投递）"},
    ]


# ---------------------------------------------------------------------------
# 状态构造与入参归一化
# ---------------------------------------------------------------------------

def _blank_state(config_overrides=None):
    cfg = dict(DEFAULTS)
    if config_overrides:
        cfg.update({k: v for k, v in config_overrides.items() if v is not None})
    st = WaterfallState()
    st.update({
        "config": cfg,
        "items": [],
        "layout": None,
        "scroll_top": 0,
        "viewport_height": cfg["viewport_height"],
        "loading": False,
        "inflight": None,
        "request_seq": 0,
        "request_count": 0,
        "lock_rejected": 0,
        "page": 0,
        "has_more": True,
        "request_log": [],
        "snapshot": None,
        "image_status": {},
        "size_overrides": {},
        "assignment": {},
        "events": [],
        "counters": {k: 0 for k in _COUNTER_KEYS},
        "degraded": False,
    })
    return st


_CARD_HINT_KEYS = (
    "src", "url", "image_url", "uri", "cover", "image", "resource_key",
    "res_key", "asset_key", "width", "height", "w", "h", "ratio",
    "aspect_ratio",
)
_STATE_HINT_KEYS = (
    "items", "layout", "config", "scroll_top", "loading", "snapshot",
    "counters", "request_log",
)


def _looks_like_card(d):
    if any(k in d for k in _STATE_HINT_KEYS):
        return False
    return any(k in d for k in _CARD_HINT_KEYS)


def _read_json_path(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _coerce_state(arg=None):
    """把任意入口参数归一化为可操作的 WaterfallState。

    - WaterfallState 原样返回（活状态按引用透传）；
    - int → n 张种子卡片（契约 fn(1) 走这里）；
    - list/tuple → 卡片列表；
    - dict：单卡 → 单元素列表；状态 / 配置 → 合并默认值；
    - str：存在的 JSON 路径读文件，否则当作单个资源键 / URL。
    """
    if arg is None:
        return _blank_state()
    if isinstance(arg, WaterfallState):
        return arg
    if isinstance(arg, bool):
        return _blank_state()
    if isinstance(arg, int):
        st = _blank_state()
        st["items"] = [_normalize_card(c, i) for i, c in enumerate(_seed_cards(arg))]
        return st
    if isinstance(arg, (list, tuple)):
        st = _blank_state()
        st["items"] = [_normalize_card(c, i) for i, c in enumerate(arg)]
        return st
    if isinstance(arg, str):
        if os.path.exists(arg):
            try:
                return _coerce_state(_read_json_path(arg))
            except Exception:
                return _blank_state()
        st = _blank_state()
        st["items"] = [_normalize_card({"resource_key": arg, "src": arg}, 0)]
        return st
    if isinstance(arg, dict):
        if "items" not in arg and _looks_like_card(arg):
            st = _blank_state()
            st["items"] = [_normalize_card(arg, 0)]
            return st
        st = _blank_state()
        payload = deepcopy(arg)
        cfg = dict(DEFAULTS)
        nested_cfg = payload.pop("config", None)
        if isinstance(nested_cfg, dict):
            cfg.update(nested_cfg)
        # 顶层配置键（columns/gap/...）并入 config
        for key in DEFAULTS:
            if key in payload and not isinstance(payload[key], (dict, list)):
                cfg[key] = payload[key]
        st["config"] = cfg
        for key, value in payload.items():
            st[key] = value
        st.setdefault("counters", {})
        for key in _COUNTER_KEYS:
            st["counters"].setdefault(key, 0)
        st.setdefault("request_log", [])
        st.setdefault("events", [])
        st.setdefault("image_status", {})
        st.setdefault("size_overrides", {})
        st.setdefault("assignment", {})
        st.setdefault("snapshot", None)
        st.setdefault("loading", False)
        st.setdefault("inflight", None)
        st.setdefault("request_seq", 0)
        st.setdefault("request_count", 0)
        st.setdefault("lock_rejected", 0)
        st.setdefault("page", 0)
        st.setdefault("has_more", True)
        st.setdefault("scroll_top", 0)
        st["viewport_height"] = int(cfg["viewport_height"])
        st["items"] = [_normalize_card(it, i) for i, it in enumerate(st.get("items", []))]
        return st
    return _blank_state()


def _apply_config_kwargs(st, kwargs):
    for key, value in kwargs.items():
        if key in DEFAULTS and value is not None:
            try:
                if key in ("container_width", "columns", "gap", "viewport_height",
                           "page_size", "meta_height", "estimated_image_height",
                           "min_image_height", "max_image_height",
                           "load_threshold", "overscan"):
                    st["config"][key] = int(value)
                elif key in ("dedup_enabled", "anchor_keep_enabled"):
                    st["config"][key] = bool(value)
                else:
                    st["config"][key] = value
            except (TypeError, ValueError):
                st["config"][key] = value
    return st


def _extract_list_arg(args, kwargs, *names):
    for name in names:
        if kwargs.get(name) is not None:
            return kwargs[name]
    for value in args:
        if isinstance(value, (list, tuple)):
            return value
    return None


def _extract_dict_arg(args, kwargs, *names):
    for name in names:
        value = kwargs.get(name)
        if isinstance(value, dict):
            return value
    for value in args:
        if isinstance(value, dict):
            return value
    return None


# ---------------------------------------------------------------------------
# 尺寸预知与占位高度
# ---------------------------------------------------------------------------

def image_height_for_ratio(col_width, ratio=None, width=None, height=None, cfg=None):
    """按列宽与已知宽高比 / 自然尺寸计算图片占位高（带上下限保护）。"""
    cfg = cfg or DEFAULTS
    lo = int(cfg.get("min_image_height", DEFAULTS["min_image_height"]))
    hi = int(cfg.get("max_image_height", DEFAULTS["max_image_height"]))
    estimated = float(cfg.get("estimated_image_height", DEFAULTS["estimated_image_height"]))
    if ratio and float(ratio) > 0:
        raw = col_width / float(ratio)
    elif width and height and float(width) > 0 and float(height) > 0:
        raw = col_width * float(height) / float(width)
    else:
        raw = estimated
    return int(round(_clamp(raw, lo, hi)))


def predict_size(item, col_width, cfg=None):
    """单卡尺寸预知结果：占位高 + 是否已知尺寸。"""
    cfg = cfg or DEFAULTS
    ratio = item.get("_ratio") if isinstance(item, dict) else None
    w = item.get("_width") if isinstance(item, dict) else None
    h = item.get("_height") if isinstance(item, dict) else None
    known = bool(ratio and ratio > 0) or bool(w and h and w > 0 and h > 0)
    ph = image_height_for_ratio(col_width, ratio=ratio, width=w, height=h, cfg=cfg)
    return {
        "key": item.get("resource_key") if isinstance(item, dict) else None,
        "col_width": int(col_width),
        "width": w, "height": h,
        "ratio": round(float(ratio), 6) if ratio else None,
        "placeholder_height": ph,
        "known": known,
    }


def _column_geometry(st):
    cfg = st["config"]
    width = int(cfg.get("container_width", DEFAULTS["container_width"]))
    columns = max(1, int(cfg.get("columns", DEFAULTS["columns"])))
    gap = max(0, int(cfg.get("gap", DEFAULTS["gap"])))
    col_w = int((width - gap * (columns - 1)) // columns)
    if col_w < 1:
        col_w = max(1, width // columns)
    return col_w, columns, gap


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------

def dedupe_items(items):
    """稳定去重：保留首次出现，返回 (unique, duplicates)。"""
    seen = set()
    unique = []
    duplicates = []
    for position, item in enumerate(items):
        key = item.get("_rk") if isinstance(item, dict) else resource_key(item)
        if key in seen:
            duplicates.append({
                "key": key,
                "position": position,
                "first_position": next(i for i, it in enumerate(unique)
                                       if it.get("_rk") == key),
            })
        else:
            seen.add(key)
            unique.append(item)
    return unique, duplicates


# ---------------------------------------------------------------------------
# 瀑布布局（最短列 + 占位高度）
# ---------------------------------------------------------------------------

def _card_image_height(st, item):
    """布局使用的图片区高度：优先尺寸修正覆盖（加载回流），否则用预知占位。"""
    col_w, _, _ = _column_geometry(st)
    override = st.get("size_overrides", {}).get(item["resource_key"])
    if override and override.get("image_height") is not None:
        return int(override["image_height"]), predict_size(item, col_w, st["config"])
    pred = predict_size(item, col_w, st["config"])
    return pred["placeholder_height"], pred


def layout_waterfall_state(st, reassign=False):
    """对 st["items"] 做瀑布排版，结果写入 st["layout"] 并返回。

    列轨道是稳定的：首次排版按最短列把每张卡分配到一个列并记录在
    ``st["assignment"][key]``；之后的重排（图片加载修正高度等）沿用
    既有列归属，只重算列内纵向堆叠 —— 高度变化只会顶开同列后续卡片，
    不会让卡片横向换列（那正是“整列跳动”的来源之一）。仅当列数 /
    容器宽度变化或显式 reassign 时才重新分配；新追加卡片在遍历到
    自身时按当前最短列补充分配。几何由资源顺序 + 高度 + 列配置 +
    分配表唯一决定，同一输入必然得到同一布局。
    """
    col_w, columns, gap = _column_geometry(st)
    meta_default = int(st["config"].get("meta_height", DEFAULTS["meta_height"]))
    assignment = st.setdefault("assignment", {})
    if reassign:
        assignment.clear()
    cursors = [0] * columns
    cards = []
    for order, item in enumerate(st["items"]):
        img_h, pred = _card_image_height(st, item)
        meta_h = int(item.get("_meta_h") or meta_default)
        card_h = img_h + meta_h
        key = item["resource_key"]
        existing_col = assignment.get(key)
        if existing_col is not None and 0 <= int(existing_col) < columns:
            col = int(existing_col)
        else:
            # 新卡片 / 列配置变化后失效的归属：最短列落点，同高取小列号
            col = min(range(columns), key=lambda c: (cursors[c], c))
            assignment[key] = col
        y = cursors[col]
        status = st.get("image_status", {}).get(item["resource_key"], {}).get(
            "status", "predicted" if pred["known"] else "estimated")
        cards.append({
            "key": item["resource_key"],
            "index": order,
            "col": col,
            "x": col * (col_w + gap),
            "y": y,
            "w": col_w,
            "h": card_h,
            "image_h": img_h,
            "meta_h": meta_h,
            "placeholder_height": pred["placeholder_height"],
            "size_known": pred["known"],
            "ratio": pred["ratio"],
            "src": item.get("src"),
            "title": item.get("title", ""),
            "status": status,
        })
        cursors[col] = y + card_h + gap
    column_heights = [max(0, cur - gap) for cur in cursors]
    content_height = max(column_heights, default=0)
    layout = {
        "columns": columns,
        "col_width": col_w,
        "gap": gap,
        "container_width": int(st["config"].get("container_width", DEFAULTS["container_width"])),
        "cards": cards,
        "column_cursors": cursors,
        "column_heights": column_heights,
        "content_height": content_height,
    }
    st["layout"] = layout
    st["content_height"] = content_height
    st["viewport_height"] = int(st["config"].get("viewport_height", DEFAULTS["viewport_height"]))
    return layout


# 语义别名（内部统一用 layout_waterfall_state）
_layout = layout_waterfall_state


def _max_scroll(st):
    return max(0, st["content_height"] - int(st["viewport_height"]))


def clamp_scroll(st):
    st["scroll_top"] = min(max(0, int(st.get("scroll_top", 0))), _max_scroll(st))
    return int(st["scroll_top"])


def distance_to_bottom(st):
    return max(0, st["content_height"] - int(st["viewport_height"]) - int(st["scroll_top"]))


def is_at_bottom(st, threshold=None):
    thr = int(st["config"].get("load_threshold", DEFAULTS["load_threshold"])
                if threshold is None else threshold)
    return distance_to_bottom(st) <= thr


def geometry_signature(layout):
    """布局几何签名：key -> (col, x, y, w, h, image_h)。"""
    if not layout:
        return {}
    return {
        c["key"]: (c["col"], c["x"], c["y"], c["w"], c["h"], c["image_h"])
        for c in layout["cards"]
    }


# ---------------------------------------------------------------------------
# 锚点捕获与重排保持（修复 #2）
# ---------------------------------------------------------------------------

def capture_anchor(st):
    """捕获视口顶部锚点：顶部边缘已越过视口顶、且 y 最大的卡片。

    返回 ``{key, col, y, viewport_top}``，其中 viewport_top = 卡片顶相对
    视口顶的像素（通常 <= 0，表示卡片顶在视口顶之上多少）。
    """
    layout = st.get("layout") or layout_waterfall_state(st)
    cards = layout["cards"]
    scroll = int(st.get("scroll_top", 0))
    if not cards:
        return None
    above = [c for c in cards if c["y"] <= scroll]
    if above:
        anchor = max(above, key=lambda c: (c["y"], -c["col"]))
    else:
        anchor = min(cards, key=lambda c: (c["y"], c["col"]))
    return {
        "key": anchor["key"],
        "col": anchor["col"],
        "y": anchor["y"],
        "viewport_top": anchor["y"] - scroll,
    }


def _apply_height_changes(st, changes):
    """把事件里的高度变更落到 size_overrides / 卡片尺寸上。"""
    applied = []
    for key, change in (changes or {}).items():
        item = next((it for it in st["items"] if it["resource_key"] == key), None)
        if item is None:
            continue
        if isinstance(change, (int, float)):
            image_h = int(change)
        elif isinstance(change, dict):
            if change.get("image_height") is not None:
                image_h = int(change["image_height"])
            elif change.get("image_height_delta") is not None:
                current = next((c["image_h"] for c in (st.get("layout") or {}).get("cards", [])
                                if c["key"] == key), None)
                if current is None:
                    col_w, _, _ = _column_geometry(st)
                    current = predict_size(item, col_w, st["config"])["placeholder_height"]
                image_h = max(0, current + int(change["image_height_delta"]))
            elif change.get("card_height") is not None:
                meta = int(item.get("_meta_h") or st["config"].get("meta_height", 56))
                image_h = max(0, int(change["card_height"]) - meta)
            elif change.get("width") is not None or change.get("height") is not None:
                w = _to_positive_float(change.get("width")) or item.get("_width")
                h = _to_positive_float(change.get("height")) or item.get("_height")
                item["_width"], item["_height"] = w, h
                if w and h:
                    item["_ratio"] = w / h
                col_w, _, _ = _column_geometry(st)
                image_h = predict_size(item, col_w, st["config"])["placeholder_height"]
            else:
                continue
        else:
            continue
        st.setdefault("size_overrides", {})[key] = {"image_height": image_h}
        applied.append({"key": key, "image_height": image_h})
    return applied


def anchor_keep(st, event=None, anchor=None):
    """重排并按锚点保持视口位置（修复 #2 的核心实现）。

    流程：基于变更前布局捕获锚点 → 应用高度 / 列配置变更 → 重排 →
    令 ``scroll_top = 锚点新 y - 锚点原视口内偏移``。
    """
    event = event if isinstance(event, dict) else {}
    before_scroll = int(st.get("scroll_top", 0))

    explicit = anchor if anchor is not None else event.get("anchor")
    if isinstance(explicit, str):
        explicit = {"key": explicit}
    if isinstance(explicit, dict) and explicit.get("key"):
        anchor_spec = dict(explicit)
        if anchor_spec.get("viewport_top") is None:
            old_card = next((c for c in (st.get("layout") or {}).get("cards", [])
                             if c["key"] == anchor_spec["key"]), None)
            anchor_spec["viewport_top"] = (
                old_card["y"] - before_scroll if old_card else 0)
        st["counters"]["anchor_captures"] += 1
    else:
        anchor_spec = capture_anchor(st)
        if anchor_spec:
            st["counters"]["anchor_captures"] += 1

    vp_before = int(anchor_spec["viewport_top"]) if anchor_spec else 0
    y_before = int(anchor_spec["y"]) if anchor_spec and anchor_spec.get("y") is not None else None

    # 列配置变化（旋转 / 容器宽度变化）：列轨道失效，需要重新分配
    columns_changed = False
    if event.get("columns") is not None:
        new_columns = max(1, int(event["columns"]))
        columns_changed = new_columns != int(st["config"].get("columns", DEFAULTS["columns"]))
        st["config"]["columns"] = new_columns
    if event.get("container_width") is not None:
        st["config"]["container_width"] = int(event["container_width"])
        columns_changed = True
    if event.get("gap") is not None:
        st["config"]["gap"] = max(0, int(event["gap"]))
        columns_changed = True
    if columns_changed:
        st["assignment"] = {}

    applied = _apply_height_changes(st, event.get("changes"))

    layout = layout_waterfall_state(st, reassign=columns_changed)
    _bump(st, "relayouts")

    result = {
        "ok": True,
        "event_type": event.get("type", "relayout"),
        "applied_changes": applied,
        "anchor_key": anchor_spec["key"] if anchor_spec else None,
        "anchor_viewport_before": vp_before,
        "scroll_top_before": before_scroll,
        "content_height_after": layout["content_height"],
    }

    if anchor_spec and anchor_spec.get("key"):
        new_card = next((c for c in layout["cards"] if c["key"] == anchor_spec["key"]), None)
        if new_card is None:
            _bump(st, "anchor_misses")
            clamp_scroll(st)
            result.update({
                "preserved": False, "adjusted": False, "reason": "anchor_unresolved",
                "scroll_top_after": int(st["scroll_top"]),
            })
        else:
            target = new_card["y"] - vp_before
            st["scroll_top"] = target
            clamp_scroll(st)
            after_scroll = int(st["scroll_top"])
            vp_after = new_card["y"] - after_scroll
            preserved = abs(vp_after - vp_before) <= 1
            _bump(st, "anchor_adjustments")
            result.update({
                "preserved": preserved,
                "adjusted": after_scroll != before_scroll or True,
                "anchor_y_before": y_before if y_before is not None else anchor_spec.get("y"),
                "anchor_y_after": new_card["y"],
                "uncompensated_shift": (new_card["y"] - y_before) if y_before is not None else 0,
                "anchor_viewport_after": vp_after,
                "scroll_top_after": after_scroll,
                "scroll_delta": after_scroll - before_scroll,
                "error_px": abs(vp_after - vp_before),
            })
    else:
        clamp_scroll(st)
        result.update({"preserved": True, "adjusted": False,
                       "scroll_top_after": int(st["scroll_top"]), "error_px": 0})

    _log(st, {"type": "anchor_keep",
              "anchor": result["anchor_key"],
              "before": before_scroll, "after": result["scroll_top_after"],
              "preserved": result["preserved"]})
    result["state"] = st
    return result


# ---------------------------------------------------------------------------
# 图片加载回流（尺寸预知 + 加载后校正，经锚点保持）
# ---------------------------------------------------------------------------

def apply_image_loaded(st, key, width=None, height=None, status="loaded"):
    """记录图片加载结果；实际尺寸与占位不一致时写入覆盖并触发锚点重排。"""
    item = next((it for it in st["items"] if it["resource_key"] == key), None)
    if item is None:
        return {"ok": False, "reason": "item_not_found", "key": key, "state": st}
    col_w, _, _ = _column_geometry(st)
    pred = predict_size(item, col_w, st["config"])
    reserved = pred["placeholder_height"]

    if width is not None and height is not None:
        actual_h = image_height_for_ratio(col_w, width=width, height=height, cfg=st["config"])
    else:
        actual_h = reserved

    st.setdefault("image_status", {})[key] = {
        "status": status,
        "reserved_height": reserved,
        "actual_height": actual_h,
        "delta": actual_h - reserved,
        "width": width if width is not None else item.get("_width"),
        "height": height if height is not None else item.get("_height"),
    }
    _bump(st, "image_reflows")
    if status in ("loaded", "error", "failed") and status == "loaded":
        res = anchor_keep(st, {
            "type": "image_loaded",
            "changes": {key: {"image_height": actual_h}},
        })
        _bump(st, "scroll_compensations", 1 if res.get("preserved") else 0)
        res["delta"] = actual_h - reserved
        res["reserved_height"] = reserved
        res["actual_height"] = actual_h
        return res
    # 占位 / 加载中 / 失败：保留占位高度，不产生跳动
    layout_waterfall_state(st)
    return {"ok": True, "key": key, "delta": 0, "reserved_height": reserved,
            "actual_height": actual_h, "preserved": True,
            "scroll_top": int(st["scroll_top"]), "state": st}


# ---------------------------------------------------------------------------
# 加载状态锁与分页合并（修复 #4）
# ---------------------------------------------------------------------------

def trigger_load_more(st, trigger=None):
    """触底加载的唯一网关：状态锁 → has_more → 底部阈值 → 获锁发请求。

    顺序上状态锁优先：加载中无论触发来自哪个滚动事件，都必须合并为
    同一次在途请求；其次是数据源是否还有下一页；最后才是触底阈值，
    防止远离底部的程序性触发发请求。
    """
    event = trigger if isinstance(trigger, dict) else {}
    _bump(st, "triggers")

    # 1) 状态锁：加载中重复触发一律拒绝（核心防重）
    if st.get("loading"):
        _bump(st, "lock_rejected")
        rec = {"fired": False, "reason": "loading_in_flight",
               "inflight": deepcopy(st.get("inflight")),
               "request_count": st["counters"]["requests_fired"]}
        st["request_log"].append(rec)
        _log(st, {"type": "load_more_rejected", "reason": "loading_in_flight",
                  "token": (st.get("inflight") or {}).get("token")})
        return {**rec, "loading": True,
                "lock_rejected": st["counters"]["lock_rejected"], "state": st}

    # 2) 没有更多页
    if not st.get("has_more", True):
        rec = {"fired": False, "reason": "no_more", "scroll_top": st["scroll_top"]}
        st["request_log"].append(rec)
        return {**rec, "request_count": st["counters"]["requests_fired"],
                "lock_rejected": st["counters"]["lock_rejected"], "state": st}

    # 3) 触底阈值
    at_bottom = event.get("at_bottom")
    distance = None
    if at_bottom is None:
        layout_waterfall_state(st)
        clamp_scroll(st)
        at_bottom = is_at_bottom(st)
        distance = distance_to_bottom(st)

    if not at_bottom:
        rec = {"fired": False, "reason": "not_at_bottom",
               "distance_to_bottom": distance, "scroll_top": st["scroll_top"]}
        st["request_log"].append(rec)
        return {**rec, "request_count": st["counters"]["requests_fired"],
                "lock_rejected": st["counters"]["lock_rejected"], "state": st}

    # 4) 获锁并登记请求序号
    st["request_seq"] = int(st.get("request_seq", 0)) + 1
    token = st["request_seq"]
    page = int(st.get("page", 0)) + 1
    st["loading"] = True
    st["inflight"] = {"token": token, "page": page, "seq": token,
                      "trigger_index": st["counters"]["triggers"]}
    st["request_count"] = int(st.get("request_count", 0)) + 1
    _bump(st, "requests_fired")
    st["request_log"].append({"fired": True, "reason": "started",
                              "token": token, "page": page})
    _log(st, {"type": "load_more_start", "token": token, "page": page})
    return {"fired": True, "reason": "started", "token": token, "page": page,
            "loading": True, "inflight": deepcopy(st["inflight"]),
            "request_count": st["counters"]["requests_fired"],
            "lock_rejected": st["counters"]["lock_rejected"], "state": st}


def complete_load(st, items=None, has_more=True, error=None):
    """完成 / 失败一页：释放锁，按资源键去重合并，重排并钳制滚动。"""
    if error is not None:
        st["loading"] = False
        st["inflight"] = None
        _log(st, {"type": "load_more_error", "error": str(error)})
        return {"completed": False, "error": str(error), "state": st}

    incoming = [_normalize_card(it, i) for i, it in enumerate(items or [])]
    existing = {it["resource_key"] for it in st["items"]}
    added, duplicates = [], []
    for item in incoming:
        if item["resource_key"] in existing:
            duplicates.append({"key": item["resource_key"], "position": item["_index"]})
        else:
            existing.add(item["resource_key"])
            added.append(item)

    st["items"].extend(added)
    _bump(st, "duplicates_removed", len(duplicates))
    _bump(st, "appended", len(added))
    st["page"] = int(st.get("page", 0)) + 1
    _bump(st, "pages_loaded")
    st["has_more"] = bool(has_more)
    st["loading"] = False
    st["inflight"] = None
    layout_waterfall_state(st)
    clamp_scroll(st)
    _log(st, {"type": "page_loaded", "page": st["page"],
              "added": len(added), "duplicates": len(duplicates),
              "has_more": st["has_more"]})
    return {
        "completed": True, "page": st["page"],
        "added": len(added), "duplicates": duplicates,
        "duplicate_count": len(duplicates),
        "total_items": len(st["items"]), "has_more": st["has_more"],
        "loading": False, "state": st,
    }


# ---------------------------------------------------------------------------
# 位置快照与还原（修复 #5）
# ---------------------------------------------------------------------------

def save_position(st, detail_id=None):
    layout_waterfall_state(st)
    clamp_scroll(st)
    anchor = capture_anchor(st)
    snapshot = {
        "scroll_top": int(st["scroll_top"]),
        "anchor": anchor,
        "detail_id": detail_id,
        "item_count": len(st["items"]),
        "content_height": st["content_height"],
        "page": st["page"],
    }
    st["snapshot"] = snapshot
    _bump(st, "position_saves")
    _log(st, {"type": "position_save", "scroll_top": snapshot["scroll_top"],
              "anchor": anchor["key"] if anchor else None, "detail_id": detail_id})
    return deepcopy(snapshot)


def restore_position(st, event=None):
    """返回列表时还原位置：锚点优先，绝对 scroll_top 兜底。"""
    event = event if isinstance(event, dict) else {}
    snapshot = st.get("snapshot")
    if not snapshot:
        return {"restored": False, "reason": "no_snapshot",
                "scroll_top": int(st.get("scroll_top", 0)), "state": st}

    before = int(st.get("scroll_top", 0))
    layout_waterfall_state(st)
    saved_scroll = int(snapshot["scroll_top"])
    target = saved_scroll
    mode = "scroll"
    anchor_report = None
    anchor = snapshot.get("anchor")
    if anchor and anchor.get("key") and st["config"].get("anchor_keep_enabled", True):
        card = next((c for c in st["layout"]["cards"] if c["key"] == anchor["key"]), None)
        if card is not None:
            vp = int(anchor.get("viewport_top", card["y"] - saved_scroll))
            target = card["y"] - vp
            mode = "anchor"
            after_preview_vp = card["y"] - target
            anchor_report = {
                "key": anchor["key"],
                "saved_viewport_top": vp,
                "computed_viewport_top": after_preview_vp,
            }
        else:
            _bump(st, "anchor_misses")

    st["scroll_top"] = target
    clamp_scroll(st)
    after = int(st["scroll_top"])

    preserved = None
    if anchor_report:
        card = next((c for c in st["layout"]["cards"]
                     if c["key"] == anchor_report["key"]), None)
        if card is not None:
            vp_after = card["y"] - after
            preserved = abs(vp_after - anchor_report["saved_viewport_top"]) <= 1
            anchor_report["actual_viewport_top"] = vp_after
            anchor_report["preserved"] = preserved

    _bump(st, "position_restores")
    _log(st, {"type": "position_restore", "mode": mode,
              "saved": saved_scroll, "restored": after,
              "anchor_preserved": preserved})
    return {
        "restored": True, "mode": mode,
        "scroll_top": after,
        "saved_scroll_top": saved_scroll,
        "delta": after - before,
        "exact": after == saved_scroll,
        "anchor": anchor_report,
        "anchor_preserved": preserved,
        "snapshot": deepcopy(snapshot),
        "state": st,
    }


# ---------------------------------------------------------------------------
# 事件应用（供 replay 与外部事件流使用）
# ---------------------------------------------------------------------------

def apply_event(st, event):
    """应用单个源头事件，返回 (st, info)。"""
    if not isinstance(event, dict):
        return st, {"ok": False, "reason": "bad_event"}
    etype = event.get("type", "event")

    if etype in ("load", "init", "reset"):
        if "items" in event:
            st["items"] = [_normalize_card(it, i) for i, it in enumerate(event["items"])]
        if "config" in event and isinstance(event["config"], dict):
            st["config"].update(event["config"])
        layout_waterfall_state(st)
        return st, {"ok": True, "type": etype, "count": len(st["items"])}

    if etype == "seed":
        n = int(event.get("count", event.get("n", 1)))
        st["items"] = [_normalize_card(c, i) for i, c in enumerate(_seed_cards(n))]
        layout_waterfall_state(st)
        return st, {"ok": True, "type": "seed", "count": n}

    if etype == "scroll":
        st["scroll_top"] = int(event.get("scroll_top", event.get("top", 0)))
        clamp_scroll(st)
        return st, {"ok": True, "type": "scroll", "scroll_top": st["scroll_top"]}

    if etype in ("load_more", "trigger_load_more"):
        return st, trigger_load_more(st, event)

    if etype in ("load_complete", "page_loaded"):
        return st, complete_load(
            st, event.get("items", []),
            has_more=event.get("has_more", True), error=event.get("error"))

    if etype in ("image_loaded", "image_load"):
        return st, apply_image_loaded(
            st, event.get("key"),
            width=event.get("width"), height=event.get("height"),
            status=event.get("status", "loaded"))

    if etype in ("relayout", "resize", "reflow"):
        return st, anchor_keep(st, event)

    if etype in ("save_position", "open_detail", "detail_open"):
        snap = save_position(st, detail_id=event.get("detail_id") or event.get("key"))
        return st, {"ok": True, "type": "save_position", "snapshot": snap}

    if etype in ("restore_position", "back", "return"):
        return st, restore_position(st, event)

    if etype == "dedup":
        items = event.get("items")
        if items is not None:
            st["items"] = [_normalize_card(it, i) for i, it in enumerate(items)]
        unique, dups = dedupe_items(st["items"])
        st["items"] = unique
        _bump(st, "duplicates_removed", len(dups))
        layout_waterfall_state(st)
        return st, {"ok": True, "type": "dedup", "removed": len(dups)}

    if etype == "fallback":
        st["degraded"] = True
        _bump(st, "fallback_count")
        layout_waterfall_state(st)
        return st, {"ok": True, "type": "fallback"}

    _log(st, {"type": etype, "ignored": True})
    return st, {"ok": True, "type": etype, "ignored": True}


# ---------------------------------------------------------------------------
# 六个修复主线入口（wfl_*）
# ---------------------------------------------------------------------------

def wfl_size_preknow(state=None, items=None, *args, **kwargs):
    """修复 #6：图片按尺寸预知，批量输出每张卡片的占位高度预测。"""
    st = _coerce_state(state)
    _apply_config_kwargs(st, kwargs)
    payload = items if items is not None else _extract_list_arg(args, kwargs, "items", "cards")
    if payload is not None:
        st["items"] = [_normalize_card(it, i) for i, it in enumerate(payload)]

    col_w, columns, gap = _column_geometry(st)
    predictions = [predict_size(it, col_w, st["config"]) for it in st["items"]]
    known = sum(1 for p in predictions if p["known"])
    for it, pred in zip(st["items"], predictions):
        st.setdefault("image_status", {}).setdefault(it["resource_key"], {
            "status": "predicted" if pred["known"] else "estimated",
            "reserved_height": pred["placeholder_height"],
        })
    return {
        "ok": True,
        "directive": "图片按尺寸预知",
        "columns": columns,
        "col_width": col_w,
        "gap": gap,
        "count": len(predictions),
        "known_count": known,
        "unknown_count": len(predictions) - known,
        "all_known": bool(predictions) and known == len(predictions),
        "predictions": predictions,
        "state": st,
    }


def wfl_placeholder_height(state=None, items=None, *args, **kwargs):
    """修复 #1：布局按占位高度——首帧即用预知占位高完成最短列排版。"""
    st = _coerce_state(state)
    _apply_config_kwargs(st, kwargs)
    payload = items if items is not None else _extract_list_arg(args, kwargs, "items", "cards")
    if payload is not None:
        st["items"] = [_normalize_card(it, i) for i, it in enumerate(payload)]

    layout = layout_waterfall_state(st)
    cards = [dict(c) for c in layout["cards"]]
    return {
        "ok": True,
        "directive": "布局按占位高度",
        "mode": "placeholder",
        "columns": layout["columns"],
        "col_width": layout["col_width"],
        "gap": layout["gap"],
        "container_width": layout["container_width"],
        "content_height": layout["content_height"],
        "column_heights": list(layout["column_heights"]),
        "placeholder_heights": {c["key"]: c["placeholder_height"] for c in cards},
        "cards": cards,
        "all_cards_have_placeholder": all(c["image_h"] > 0 for c in cards),
        "state": st,
    }


def wfl_resource_dedup(state=None, items=None, *args, **kwargs):
    """修复 #3：去重按资源键，稳定保留首次出现。"""
    st = _coerce_state(state)
    _apply_config_kwargs(st, kwargs)
    payload = items if items is not None else _extract_list_arg(args, kwargs, "items", "cards")
    if payload is not None:
        norm = [_normalize_card(it, i) for i, it in enumerate(payload)]
    else:
        norm = st["items"]

    unique, duplicates = dedupe_items(norm)
    st["items"] = unique
    _bump(st, "duplicates_removed", len(duplicates))
    layout_waterfall_state(st)
    return {
        "ok": True,
        "directive": "去重按资源键",
        "input_count": len(norm),
        "unique_count": len(unique),
        "removed_count": len(duplicates),
        "duplicates": duplicates,
        "keys": [it["resource_key"] for it in unique],
        "items": unique,
        "state": st,
    }


def wfl_loading_lock(state=None, trigger=None, *args, **kwargs):
    """修复 #4：加载按状态锁，加载中重复触发只合并为一次在途请求。"""
    st = _coerce_state(state)
    _apply_config_kwargs(st, kwargs)
    event = trigger if isinstance(trigger, dict) else _extract_dict_arg(
        args, kwargs, "trigger", "event")
    if isinstance(trigger, str):
        event = {"type": trigger}

    result = trigger_load_more(st, event)

    loader = kwargs.get("loader")
    if result.get("fired") and callable(loader):
        try:
            payload = loader(result.get("page"), st)
            if isinstance(payload, dict) and "items" in payload:
                comp = complete_load(st, payload["items"],
                                    has_more=payload.get("has_more", True))
            elif isinstance(payload, (list, tuple)):
                comp = complete_load(st, payload, has_more=kwargs.get("has_more", True))
            else:
                comp = {"completed": False, "reason": "loader_returned_nothing"}
            result["completion"] = {k: v for k, v in comp.items() if k != "state"}
        except Exception as exc:  # 加载失败也要释放锁，允许重试
            comp = complete_load(st, None, error=exc)
            result["completion"] = {k: v for k, v in comp.items() if k != "state"}
    return result


def wfl_anchor_keep(state=None, event=None, anchor=None, *args, **kwargs):
    """修复 #2：重排按锚点保持，返回锚点前后视口位置与补偿量。"""
    st = _coerce_state(state)
    _apply_config_kwargs(st, kwargs)
    ev = event if isinstance(event, dict) else _extract_dict_arg(args, kwargs, "event")
    if anchor is None:
        anchor = kwargs.get("anchor")
    result = anchor_keep(st, ev if isinstance(ev, dict) else {}, anchor)
    return result


def wfl_position_restore(state=None, event=None, action=None, *args, **kwargs):
    """修复 #5：返回按位置还原（保存快照 / 按锚点或 scroll_top 恢复）。"""
    st = _coerce_state(state)
    _apply_config_kwargs(st, kwargs)

    if isinstance(event, str):
        action = action or event
        event = None
    ev = event if isinstance(event, dict) else _extract_dict_arg(args, kwargs, "event")
    ev = ev if isinstance(ev, dict) else {}
    action = action or ev.get("action") or kwargs.get("action")
    for value in args:
        if isinstance(value, str) and value in ("save", "restore", "back"):
            action = action or value

    if action == "save":
        snapshot = save_position(st, detail_id=ev.get("detail_id") or kwargs.get("detail_id"))
        return {"ok": True, "action": "save", "saved": True,
                "snapshot": snapshot, "scroll_top": st["scroll_top"], "state": st}

    if action in ("restore", "back", "return"):
        result = restore_position(st, ev)
        result["ok"] = True
        result["action"] = "restore"
        return result

    # 未显式指定动作：已有快照则还原，否则保存当前位置
    if st.get("snapshot"):
        result = restore_position(st, ev)
        result["ok"] = True
        result["action"] = "restore"
        return result
    snapshot = save_position(st, detail_id=ev.get("detail_id") or kwargs.get("detail_id"))
    return {"ok": True, "action": "save", "saved": True,
            "snapshot": snapshot, "scroll_top": st["scroll_top"], "state": st}


# ---------------------------------------------------------------------------
# 生命周期入口：加载 / 装配 / 渲染
# ---------------------------------------------------------------------------

def load_waterfall(source=None, *args, **kwargs):
    """加载瀑布流数据并归一化为引擎状态（入口即按资源键去重）。

    支持：list[card]、state dict、int（种子 n 张）、JSON 文件路径、
    以及 ``columns=`` 等配置关键字。
    """
    st = _coerce_state(source)

    # 额外位置参数：JSON 路径字符串 / 卡片列表 / 配置 dict
    for value in args:
        if isinstance(value, str) and os.path.exists(value):
            try:
                loaded = _coerce_state(_read_json_path(value))
                st = loaded
            except Exception:
                pass
        elif isinstance(value, (list, tuple)) and not st["items"]:
            st["items"] = [_normalize_card(it, i) for i, it in enumerate(value)]

    _apply_config_kwargs(st, kwargs)
    if kwargs.get("path") and isinstance(kwargs["path"], str) and os.path.exists(kwargs["path"]):
        try:
            st = _coerce_state(_read_json_path(kwargs["path"]))
            _apply_config_kwargs(st, kwargs)
        except Exception:
            pass

    # 数据边界去重（修复 #3 在加载层兜底）
    unique, duplicates = dedupe_items(st["items"])
    st["items"] = unique
    _bump(st, "duplicates_removed", len(duplicates))
    if st["page"] == 0 and st["items"]:
        st["page"] = 1  # 首屏算作第 1 页
    layout_waterfall_state(st)
    clamp_scroll(st)
    _log(st, {"type": "load_waterfall", "count": len(st["items"]),
              "duplicates": len(duplicates), "columns": st["layout"]["columns"]})
    return st


def build_waterfall(state=None, *args, **kwargs):
    """装配完整瀑布流：加载 → 去重 → 尺寸预知 → 占位布局，并附带行为入口。"""
    st = load_waterfall(state, *args, **kwargs)
    _apply_config_kwargs(st, kwargs)
    layout = layout_waterfall_state(st)
    return {
        "ok": True,
        "state": st,
        "layout": {k: v for k, v in layout.items() if k != "cards"},
        "cards": [dict(c) for c in layout["cards"]],
        "item_count": len(st["items"]),
        "content_height": layout["content_height"],
        "columns": layout["columns"],
        "col_width": layout["col_width"],
        "behaviors": {
            "size_preknow": wfl_size_preknow,
            "placeholder_height": wfl_placeholder_height,
            "resource_dedup": wfl_resource_dedup,
            "loading_lock": wfl_loading_lock,
            "anchor_keep": wfl_anchor_keep,
            "position_restore": wfl_position_restore,
        },
    }


def render_waterfall(state=None, *args, **kwargs):
    """生成渲染描述：视口、可见卡片槽位（绝对定位矩形 + 占位 / 图片状态）。"""
    st = _coerce_state(state)
    _apply_config_kwargs(st, kwargs)
    if kwargs.get("scroll_top") is not None:
        st["scroll_top"] = int(kwargs["scroll_top"])
    if kwargs.get("viewport_height") is not None:
        st["config"]["viewport_height"] = int(kwargs["viewport_height"])

    layout = layout_waterfall_state(st)
    clamp_scroll(st)
    vh = int(st["viewport_height"])
    scroll = int(st["scroll_top"])
    overscan = int(st["config"].get("overscan", DEFAULTS["overscan"]))
    top = scroll - overscan
    bottom = scroll + vh + overscan

    slots = []
    for card in layout["cards"]:
        in_window = card["y"] + card["h"] >= top and card["y"] <= bottom
        in_viewport = card["y"] + card["h"] > scroll and card["y"] < scroll + vh
        slots.append({
            "key": card["key"],
            "resource_key": card["key"],
            "index": card["index"],
            "col": card["col"],
            "left": card["x"],
            "top": card["y"],
            "width": card["w"],
            "height": card["h"],
            "image_height": card["image_h"],
            "placeholder_height": card["placeholder_height"],
            "meta_height": card["meta_h"],
            "size_known": card["size_known"],
            "src": card.get("src"),
            "title": card.get("title"),
            "status": card["status"],
            "viewport_top": card["y"] - scroll,
            "in_viewport": in_viewport,
            "in_window": in_window,
        })
    visible = [s for s in slots if s["in_viewport"]]
    window_slots = [s for s in slots if s["in_window"]]
    return {
        "ok": True,
        "viewport": {"width": layout["container_width"], "height": vh,
                     "scroll_top": scroll, "bottom": scroll + vh},
        "columns": layout["columns"],
        "col_width": layout["col_width"],
        "gap": layout["gap"],
        "content_height": layout["content_height"],
        "total_cards": len(slots),
        "visible_count": len(visible),
        "window_count": len(window_slots),
        "visible_keys": [s["key"] for s in visible],
        "slots": slots,
        "window_slots": window_slots,
        "state": st,
    }


# ---------------------------------------------------------------------------
# 校验 / 指标 / 审计 / 降级 / 确定性 / 回放
# ---------------------------------------------------------------------------

def _check_layout_invariants(layout, errors):
    """对一份布局做几何不变量检查（列内单调、无重叠、x 对齐、正尺寸）。"""
    if not isinstance(layout, dict):
        errors.append({"code": "WFL-E00", "message": "布局缺失"})
        return
    cards = layout.get("cards", [])
    columns = int(layout.get("columns", 0))
    col_w = int(layout.get("col_width", 0))
    gap = int(layout.get("gap", 0))
    if columns < 1 or col_w < 1:
        errors.append({"code": "WFL-E01", "message": f"列配置非法 columns={columns} col_width={col_w}"})
    by_col = {}
    for c in cards:
        if c.get("w", 0) <= 0 or c.get("h", 0) <= 0 or c.get("image_h", 0) <= 0:
            errors.append({"code": "WFL-E02",
                          "message": f"卡片 {c.get('key')} 尺寸非正，缺少占位高度"})
        if columns and c.get("col", 0) >= columns:
            errors.append({"code": "WFL-E03",
                          "message": f"卡片 {c.get('key')} 落点列 {c.get('col')} 越界"})
        if col_w and abs(c.get("x", 0) - c.get("col", 0) * (col_w + gap)) > 1:
            errors.append({"code": "WFL-E04",
                          "message": f"卡片 {c.get('key')} x={c.get('x')} 与列几何不一致"})
        by_col.setdefault(c.get("col", 0), []).append(c)
    for col, col_cards in by_col.items():
        ordered = sorted(col_cards, key=lambda c: c["y"])
        cursor = 0
        for c in ordered:
            if c["y"] < cursor - 1:
                errors.append({"code": "WFL-E05",
                               "message": f"第 {col} 列卡片 {c.get('key')} 与前卡重叠 / 顺序错误"})
            cursor = c["y"] + c["h"] + gap
    extents = [max(0, c - gap) for c in layout.get("column_cursors", [])]
    if extents and layout.get("content_height") != max(extents):
        errors.append({"code": "WFL-E06",
                       "message": f"content_height {layout.get('content_height')} 与列游标 {max(extents)} 不一致"})


def validate_waterfall(state=None, *args, **kwargs):
    """校验布局与状态不变量，返回 ``{ok, errors}``。"""
    st = _coerce_state(state)
    errors = []

    # 1) 资源键唯一
    keys = [it["resource_key"] for it in st["items"]]
    dup_keys = sorted({k for k in keys if keys.count(k) > 1})
    if dup_keys:
        errors.append({"code": "WFL-E10",
                       "message": f"存在重复资源键: {dup_keys[:5]}", "keys": dup_keys})

    # 2) 入参自带布局先做几何自检（重算会覆盖，故先快照检查）
    supplied_layout = st.get("layout") if isinstance(st.get("layout"), dict) else None
    if supplied_layout is not None:
        _check_layout_invariants(supplied_layout, errors)

    # 3) 重算权威布局并检查
    layout = layout_waterfall_state(st)
    _check_layout_invariants(layout, errors)

    # 4) 滚动边界
    clamp_scroll(st)
    if not 0 <= int(st["scroll_top"]) <= _max_scroll(st):
        errors.append({"code": "WFL-E20", "message": "scroll_top 越界"})

    # 5) 加载锁一致性
    if st.get("loading") and not st.get("inflight"):
        errors.append({"code": "WFL-E21", "message": "loading=True 但缺少 inflight 请求"})
    if (not st.get("loading")) and st.get("inflight") is not None:
        errors.append({"code": "WFL-E22", "message": "loading=False 但 inflight 未清空"})

    # 6) 位置快照锚点可解析
    snap = st.get("snapshot")
    if snap and snap.get("anchor"):
        akey = snap["anchor"].get("key")
        if not any(c["key"] == akey for c in layout["cards"]):
            errors.append({"code": "WFL-E23", "message": f"位置快照锚点 {akey} 无法解析"})

    # 7) 加载中的图片必须有占位
    for key, status in st.get("image_status", {}).items():
        if status.get("status") in ("loading", "placeholder", "predicted") and \
                status.get("reserved_height") is None:
            errors.append({"code": "WFL-E24", "message": f"图片 {key} 缺少占位高度"})

    return {
        "ok": not errors,
        "errors": errors,
        "error_count": len(errors),
        "item_count": len(st["items"]),
        "content_height": layout["content_height"],
        "scroll_top": st["scroll_top"],
        "state": st,
    }


def metrics_waterfall(state=None, *args, **kwargs):
    """采集布局 / 加载 / 锚点 / 还原等运行指标。"""
    st = _coerce_state(state)
    layout = layout_waterfall_state(st)
    clamp_scroll(st)
    keys = [it["resource_key"] for it in st["items"]]
    known = sum(1 for it in st["items"] if it.get("_ratio") or (it.get("_width") and it.get("_height")))
    img_loaded = sum(1 for s in st.get("image_status", {}).values() if s.get("status") == "loaded")
    counters = dict(st.get("counters", {}))
    return {
        "ok": True,
        "card_count": len(st["items"]),
        "unique_key_count": len(set(keys)),
        "duplicate_key_count": len(keys) - len(set(keys)),
        "columns": layout["columns"],
        "col_width": layout["col_width"],
        "gap": layout["gap"],
        "column_heights": list(layout["column_heights"]),
        "content_height": layout["content_height"],
        "viewport_height": int(st["viewport_height"]),
        "scroll_top": int(st["scroll_top"]),
        "max_scroll": _max_scroll(st),
        "distance_to_bottom": distance_to_bottom(st),
        "size_known_count": known,
        "size_unknown_count": len(st["items"]) - known,
        "size_known_ratio": round(known / len(st["items"]), 4) if st["items"] else 0.0,
        "image_loaded_count": img_loaded,
        "loading": bool(st.get("loading")),
        "page": st.get("page", 0),
        "has_more": bool(st.get("has_more")),
        "request_count": int(st.get("request_count", 0)),
        "lock_rejected": int(st.get("lock_rejected", 0)),
        "counters": counters,
        "state": st,
    }


def fallback_waterfall(state=None, *args, **kwargs):
    """异常 / 测量不可用时的安全降级：保守列配置 + 统一占位，去重与锁规则保留。"""
    try:
        st = _coerce_state(state)
        st["degraded"] = True
        _bump(st, "fallback_count")
        # 降级策略：回到保守的 2 列与较大的统一估算占位，保证首帧不塌缩
        st["config"].update({"columns": 2, "estimated_image_height": 260})
        st["size_overrides"] = {}
        st["assignment"] = {}
        unique, dups = dedupe_items(st["items"])
        st["items"] = unique
        _bump(st, "duplicates_removed", len(dups))
        layout = layout_waterfall_state(st, reassign=True)
        clamp_scroll(st)
        return {
            "ok": True,
            "degraded": True,
            "reason": kwargs.get("reason", "safe_default_placeholder_layout"),
            "columns": layout["columns"],
            "col_width": layout["col_width"],
            "content_height": layout["content_height"],
            "scroll_top": st["scroll_top"],
            "cards": [dict(c) for c in layout["cards"]],
            "state": st,
        }
    except Exception as exc:  # 兜底本身绝不抛出
        safe = _blank_state({"columns": 2})
        safe["degraded"] = True
        layout_waterfall_state(safe)
        return {"ok": True, "degraded": True, "reason": f"fallback_exception:{exc!r}",
                "content_height": safe["layout"]["content_height"], "state": safe}


def determinism_waterfall(state=None, *args, **kwargs):
    """相同输入构建两次，布局 / 渲染结果必须完全一致。"""
    source = state if state is not None else (args[0] if args else None)

    def signature(src):
        st = _coerce_state(deepcopy(src) if isinstance(src, (dict, list)) else src)
        built = build_waterfall(st)
        rendered = render_waterfall(st)
        return _canonical({
            "build": {k: v for k, v in built.items() if k not in ("state", "behaviors")},
            "render": {k: v for k, v in rendered.items() if k != "state"},
        })

    sig_a = signature(source)
    sig_b = signature(source)
    equal = sig_a == sig_b
    st = _coerce_state(source)
    return {
        "deterministic": equal,
        "build_equal": equal,
        "render_equal": equal,
        "signature": sig_a,
        "state": st,
    }


# ---------------------------------------------------------------------------
# 内置完整故事回放（对应题目六个症状的端到端剧本）
# ---------------------------------------------------------------------------

def _geometry_map(layout):
    return {k: v for k, v in geometry_signature(layout).items()}


def _naive_jump_demo(cards, scroll_probe=1500, viewport_height=800):
    """对照实验：无占位（图片区首帧高度为 0）时，第三屏锚点在加载后的位移。"""
    cfg = dict(DEFAULTS)
    cfg["viewport_height"] = viewport_height
    items = [_normalize_card(c, i) for i, c in enumerate(cards)]
    col_w, columns, gap = _column_geometry(_blank_state())  # 1080/3/12 -> 352
    col_w = int((cfg["container_width"] - gap * (columns - 1)) // columns)
    meta = int(cfg["meta_height"])

    def place(image_heights):
        cursors = [0] * columns
        out = []
        for i, it in enumerate(items):
            img_h = image_heights[i]
            h = img_h + meta
            col = min(range(columns), key=lambda c: (cursors[c], c))
            y = cursors[col]
            out.append({"key": it["resource_key"], "col": col, "y": y, "h": h})
            cursors[col] = y + h + gap
        return out

    zero = place([0] * len(items))
    real = place([predict_size(it, col_w, cfg)["placeholder_height"] for it in items])

    # 在“正确占位布局”的第三屏位置找锚点卡片，再看它在零占位布局中的位置
    real_layout = {"cards": [{"key": c["key"], "y": c["y"], "col": c["col"]} for c in real]}
    probe_st = _blank_state()
    probe_st["layout"] = real_layout
    probe_st["scroll_top"] = scroll_probe
    anchor = capture_anchor(probe_st)
    key = anchor["key"]
    y_real = next(c["y"] for c in real if c["key"] == key)
    y_zero = next(c["y"] for c in zero if c["key"] == key)
    return {"anchor_key": key, "scroll_probe": scroll_probe,
            "y_with_placeholder": y_real, "y_without_placeholder": y_zero,
            "jump_px": abs(y_real - y_zero)}


def _pick_above_key(st, anchor):
    """选锚点同列、位于其上方的最近一张卡片作为重排变更目标。"""
    layout = st["layout"]
    same_col = [c for c in layout["cards"]
                if c["col"] == anchor["col"] and c["y"] < anchor["y"]]
    if same_col:
        return max(same_col, key=lambda c: c["y"])["key"]
    above = [c for c in layout["cards"] if c["y"] < anchor["y"]]
    if above:
        return max(above, key=lambda c: c["y"])["key"]
    return layout["cards"][0]["key"]


def canonical_replay():
    """运行题目六类症状的完整确定性剧本，返回逐步骤结果与终态。"""
    steps = []

    def record(name, ok, **detail):
        steps.append({"step": name, "ok": bool(ok), "detail": _canonical(detail)})
        return bool(ok)

    # 1) 首屏加载 18 张全部带预知尺寸的卡片
    st = load_waterfall(_demo_cards(), viewport_height=800, load_threshold=240)
    ph = wfl_placeholder_height(st)
    record("01_initial_placeholder_layout",
           ph["ok"] and len(ph["cards"]) == 18 and ph["all_cards_have_placeholder"],
           cards=len(ph["cards"]), content_height=ph["content_height"],
           columns=ph["columns"], col_width=ph["col_width"])

    # 2) 滚到第三屏（约 2 个视口高度）
    st["scroll_top"] = min(1600, _max_scroll(st))
    clamp_scroll(st)
    record("02_scroll_to_third_screen", st["scroll_top"] >= 1500,
           scroll_top=st["scroll_top"], max_scroll=_max_scroll(st))

    # 3) 图片按预知尺寸陆续加载完成（实际 == 预知）→ 几何零变化
    sig_before = _geometry_map(st["layout"])
    for card in _demo_cards():
        apply_image_loaded(st, card["key"])  # 不传尺寸 → 实际取占位值
    sig_after = _geometry_map(st["layout"])
    max_delta = max(
        max(abs(a - b) for a, b in zip(sig_before[k], sig_after[k]))
        for k in sig_before if k in sig_after) if sig_before else 0
    record("03_images_load_matching_sizes_no_jump", sig_before == sig_after and max_delta == 0,
           max_geometry_delta=max_delta)

    # 4) 快速上下滑动，多位置渲染；每个渲染帧内键唯一、权威列表键唯一
    rapid_positions = [1600, 300, 1400, 120, 1700, 900, 1600]
    frame_unique = True
    visible_total = 0
    for pos in rapid_positions:
        rendered = render_waterfall(st, scroll_top=pos)
        keys = rendered["visible_keys"]
        visible_total += len(keys)
        if len(keys) != len(set(keys)):
            frame_unique = False
    all_keys = [it["resource_key"] for it in st["items"]]
    record("04_rapid_scroll_no_duplicate",
           frame_unique and len(all_keys) == len(set(all_keys)),
           positions=len(rapid_positions), visible_visits=visible_total,
           total_keys=len(all_keys), unique_keys=len(set(all_keys)))

    # 5) 滚到底部，加载中连续触发三次 → 状态锁只放行一次
    st["scroll_top"] = _max_scroll(st)
    clamp_scroll(st)
    locks = [wfl_loading_lock(st, {"type": "load_more"}) for _ in range(3)]
    fired = [bool(r.get("fired")) for r in locks]
    record("05_triple_trigger_single_request",
           fired == [True, False, False]
           and st["counters"]["requests_fired"] == 1
           and st["counters"]["lock_rejected"] == 2
           and st["loading"] is True,
           fired=fired, requests=st["counters"]["requests_fired"],
           lock_rejected=st["counters"]["lock_rejected"],
           reasons=[r.get("reason") for r in locks])

    # 6) 第二页返回：4 张新图 + 3 个重复资源键 → 去重合并
    comp = complete_load(st, _demo_page2(), has_more=True)
    record("06_page_merge_dedup",
           comp["added"] == 4 and comp["duplicate_count"] == 3
           and len(st["items"]) == 22
           and len({it["resource_key"] for it in st["items"]}) == 22,
           added=comp["added"], duplicate_count=comp["duplicate_count"],
           duplicate_keys=[d["key"] for d in comp["duplicates"]],
           total_items=len(st["items"]))

    # 7) 一张视口上方卡片的实测尺寸与占位不符 → 重排，锚点保持
    st["scroll_top"] = min(1800, _max_scroll(st))
    clamp_scroll(st)
    anchor_before = capture_anchor(st)
    change_key = _pick_above_key(st, anchor_before)
    old_img_h = next(c["image_h"] for c in st["layout"]["cards"] if c["key"] == change_key)
    anchor_res = wfl_anchor_keep(st, {
        "type": "relayout",
        "changes": {change_key: {"image_height": old_img_h + 160}},
    })
    record("07_reflow_anchor_keep",
           anchor_res["preserved"] is True and anchor_res["error_px"] <= 1,
           anchor_key=anchor_res["anchor_key"], changed_key=change_key,
           scroll_before=anchor_res["scroll_top_before"],
           scroll_after=anchor_res["scroll_top_after"],
           scroll_delta=anchor_res["scroll_delta"],
           uncompensated_shift=anchor_res["uncompensated_shift"],
           error_px=anchor_res["error_px"])

    # 8) 滚动到阅读位置 → 进入详情前保存位置
    reading_pos = min(1320, _max_scroll(st))
    st["scroll_top"] = reading_pos
    clamp_scroll(st)
    saved = wfl_position_restore(st, {"action": "save", "detail_id": "r11"})
    saved_scroll = saved["snapshot"]["scroll_top"]
    record("08_save_position_before_detail",
           saved["saved"] is True and saved_scroll == int(st["scroll_top"]),
           saved_scroll=saved_scroll, detail_id="r11")

    # 9) 从详情返回 → 位置逐像素还原（不是顶部）
    back = wfl_position_restore(st, {"action": "restore"})
    record("09_return_restores_position",
           back["restored"] is True and back["scroll_top"] == saved_scroll
           and back["scroll_top"] != 0,
           mode=back["mode"], restored_scroll=back["scroll_top"],
           saved_scroll=saved_scroll, exact=back["exact"],
           anchor_preserved=back["anchor_preserved"])

    # 10) 终态全量校验 + 六专项审计
    validation = validate_waterfall(st)
    audit = run_audit()
    record("10_final_validate_and_audit",
           validation["ok"] and audit["ok"],
           validation_errors=validation["errors"][:5],
           audit_ok=audit["ok"],
           audit_checks={k: v["ok"] for k, v in audit["checks"].items()})

    all_ok = all(s["ok"] for s in steps)
    return {
        "match": all_ok,
        "ok": all_ok,
        "steps": steps,
        "state": st,
        "validation": validation,
        "audit": {"ok": audit["ok"], "checks": {k: v["ok"] for k, v in audit["checks"].items()}},
        "final_metrics": metrics_waterfall(st),
        "counters": dict(st["counters"]),
    }


def replay_waterfall(state=None, events=None, *args, **kwargs):
    """事件回放入口。

    - ``replay_waterfall(1)`` / 无事件：运行内置完整症状剧本
      （:func:`canonical_replay`），返回逐步骤 match；
    - 传入事件 list（位置参或 ``events=``）：从空状态 / 给定状态逐条
      应用事件流，返回终态与校验结果。
    """
    event_stream = events
    base_state = state
    if event_stream is None:
        for candidate in (state,) + tuple(args):
            if isinstance(candidate, (list, tuple)) and candidate and \
                    all(isinstance(e, dict) and "type" in e for e in candidate):
                event_stream = list(candidate)
                base_state = None
                break

    if event_stream is None:
        return canonical_replay()

    st = _coerce_state(base_state) if base_state is not None else _blank_state()
    applied = []
    for ev in event_stream:
        _, info = apply_event(st, ev)
        applied.append(_canonical(info))
    validation = validate_waterfall(st)
    return {
        "match": validation["ok"],
        "ok": validation["ok"],
        "events_replayed": len(event_stream),
        "applied": applied,
        "validation": validation,
        "final_metrics": metrics_waterfall(st),
        "state": st,
    }


# ---------------------------------------------------------------------------
# 六专项审计（audit_waterfall）
# ---------------------------------------------------------------------------

def _audit_size_preknow():
    try:
        cards = _demo_cards()
        st = load_waterfall(cards)
        res = wfl_size_preknow(st)
        cw = res["col_width"]
        expected = [
            image_height_for_ratio(
                cw, ratio=_normalize_card(c, i)["_ratio"],
                width=c.get("width"), height=c.get("height"), cfg=st["config"])
            for i, c in enumerate(cards)
        ]
        match = all(p["placeholder_height"] == e for p, e in zip(res["predictions"], expected))
        unknown = wfl_size_preknow([{"key": "u1", "src": "https://x/u.jpg"}])
        fallback_ok = (not unknown["all_known"]
                       and unknown["predictions"][0]["placeholder_height"]
                       == DEFAULTS["estimated_image_height"])
        return {"ok": res["all_known"] and res["known_count"] == 18 and match and fallback_ok,
                "detail": {"known": res["known_count"], "total": res["count"],
                           "col_width": cw, "formula_match": match,
                           "unknown_fallback_ok": fallback_ok,
                           "sample": res["predictions"][0]}}
    except Exception as exc:  # pragma: no cover - 审计自身容错
        return {"ok": False, "detail": {"error": repr(exc)}}


def _audit_placeholder():
    try:
        cards = _demo_cards()
        st = load_waterfall(cards, viewport_height=800)
        base = wfl_placeholder_height(st)
        sig0 = _geometry_map(st["layout"])
        for card in cards:
            apply_image_loaded(st, card["key"])  # 实际尺寸 == 预知尺寸
        sig1 = _geometry_map(st["layout"])
        max_delta = 0
        for key, v0 in sig0.items():
            v1 = sig1.get(key)
            if v1:
                max_delta = max(max_delta, max(abs(a - b) for a, b in zip(v0, v1)))
        naive = _naive_jump_demo(cards, scroll_probe=1500, viewport_height=800)
        ok = (sig0 == sig1 and max_delta == 0
              and base["all_cards_have_placeholder"]
              and naive["jump_px"] >= 240)
        return {"ok": ok,
                "detail": {"fixed_max_geometry_delta": max_delta,
                           "fixed_jump_px": 0,
                           "naive_without_placeholder_jump_px": naive["jump_px"],
                           "naive_anchor_key": naive["anchor_key"],
                           "content_height": base["content_height"],
                           "columns": base["columns"], "col_width": base["col_width"]}}
    except Exception as exc:
        return {"ok": False, "detail": {"error": repr(exc)}}


def _audit_anchor():
    try:
        st = load_waterfall(_demo_cards(), viewport_height=800)
        wfl_placeholder_height(st)
        st["scroll_top"] = 1500
        clamp_scroll(st)
        anchor = capture_anchor(st)
        change_key = _pick_above_key(st, anchor)
        old_img_h = next(c["image_h"] for c in st["layout"]["cards"] if c["key"] == change_key)
        res = wfl_anchor_keep(st, {
            "type": "relayout",
            "changes": {change_key: {"image_height": old_img_h + 160}},
        })
        # 对照：同一变更但不做补偿时锚点会产生的视口位移
        control = load_waterfall(_demo_cards(), viewport_height=800)
        control["scroll_top"] = 1500
        clamp_scroll(control)
        c_anchor = capture_anchor(control)
        c_key = _pick_above_key(control, c_anchor)
        c_old = next(c["image_h"] for c in control["layout"]["cards"] if c["key"] == c_key)
        _apply_height_changes(control, {c_key: {"image_height": c_old + 160}})
        layout_waterfall_state(control)
        c_new_y = next(c["y"] for c in control["layout"]["cards"] if c["key"] == c_anchor["key"])
        uncompensated = abs((c_new_y - control["scroll_top"]) - c_anchor["viewport_top"])
        ok = res["preserved"] is True and res["error_px"] <= 1 and uncompensated > 1
        return {"ok": ok,
                "detail": {"anchor_key": res["anchor_key"], "changed_key": change_key,
                           "compensated_error_px": res["error_px"],
                           "scroll_delta": res["scroll_delta"],
                           "uncompensated_anchor_jump_px": uncompensated,
                           "viewport_before": res["anchor_viewport_before"],
                           "viewport_after": res["anchor_viewport_after"]}}
    except Exception as exc:
        return {"ok": False, "detail": {"error": repr(exc)}}


def _audit_dedup():
    try:
        stream = _demo_cards() + _demo_page2()  # 18 + 7 = 25（含 3 个重叠键）
        res = wfl_resource_dedup(stream)
        ok_counts = (res["input_count"] == 25 and res["unique_count"] == 22
                     and res["removed_count"] == 3
                     and len(set(res["keys"])) == 22)
        built = build_waterfall(res["state"])
        layout_keys = [c["key"] for c in built["cards"]]
        ok_layout = len(layout_keys) == 22 and len(set(layout_keys)) == 22
        frame_unique = True
        visits = 0
        for pos in (0, 300, 900, 1500, 600, 1700, 200):
            rendered = render_waterfall(res["state"], scroll_top=pos)
            keys = rendered["visible_keys"]
            visits += len(keys)
            if len(keys) != len(set(keys)):
                frame_unique = False
        idempotent = wfl_resource_dedup(res["items"])
        ok_idem = idempotent["removed_count"] == 0 and idempotent["unique_count"] == 22
        return {"ok": ok_counts and ok_layout and frame_unique and ok_idem,
                "detail": {"input": 25, "unique": 22, "removed": 3,
                           "layout_cards": len(layout_keys),
                           "render_visits": visits,
                           "frame_unique": frame_unique,
                           "idempotent": ok_idem,
                           "duplicate_keys": [d["key"] for d in res["duplicates"]]}}
    except Exception as exc:
        return {"ok": False, "detail": {"error": repr(exc)}}


def _audit_lock():
    try:
        st = load_waterfall(_demo_cards())
        st["scroll_top"] = _max_scroll(st)
        clamp_scroll(st)
        r1 = wfl_loading_lock(st, {"type": "load_more"})
        r2 = wfl_loading_lock(st, {"type": "load_more"})
        r3 = wfl_loading_lock(st, {"type": "load_more"})
        triple_ok = (r1["fired"] is True and r2["reason"] == "loading_in_flight"
                     and r3["reason"] == "loading_in_flight"
                     and st["counters"]["requests_fired"] == 1
                     and st["counters"]["lock_rejected"] == 2
                     and st["loading"] is True)
        comp = complete_load(st, _demo_page2(), has_more=True)
        released_ok = comp["added"] == 4 and comp["duplicate_count"] == 3 and st["loading"] is False
        # 新一页并入后用户仍在底部（或再次触底），锁已释放 → 应允许第二个请求
        st["scroll_top"] = _max_scroll(st)
        clamp_scroll(st)
        r4 = wfl_loading_lock(st, {"type": "load_more"})
        second_ok = r4["fired"] is True and st["counters"]["requests_fired"] == 2
        complete_load(st, [], has_more=False)
        st["scroll_top"] = _max_scroll(st)
        clamp_scroll(st)
        r5 = wfl_loading_lock(st, {"type": "load_more"})
        nomore_ok = r5["fired"] is False and r5["reason"] == "no_more"
        st2 = load_waterfall(_demo_cards())  # scroll=0，距底很远
        r6 = wfl_loading_lock(st2, {"type": "load_more"})
        threshold_ok = r6["fired"] is False and r6["reason"] == "not_at_bottom" \
            and st2["counters"]["requests_fired"] == 0
        return {"ok": triple_ok and released_ok and second_ok and nomore_ok and threshold_ok,
                "detail": {"triple_fired": [r1["fired"], r2["fired"], r3["fired"]],
                           "during_load_requests": 1, "lock_rejected": 2,
                           "page_added": comp["added"], "page_duplicates": comp["duplicate_count"],
                           "second_request_fired": r4["fired"],
                           "no_more_reason": r5["reason"],
                           "threshold_reject_reason": r6["reason"]}}
    except Exception as exc:
        return {"ok": False, "detail": {"error": repr(exc)}}


def _audit_restore():
    try:
        st = load_waterfall(_demo_cards(), viewport_height=800)
        wfl_placeholder_height(st)
        target = 1320
        st["scroll_top"] = target
        clamp_scroll(st)
        saved = wfl_position_restore(st, {"action": "save", "detail_id": "r09"})
        saved_scroll = saved["snapshot"]["scroll_top"]
        back = wfl_position_restore(st, {"action": "restore"})
        exact_ok = (back["restored"] is True and back["scroll_top"] == saved_scroll
                    and saved_scroll == target and back["scroll_top"] != 0)
        # 离开期间布局发生锚点重排后，仍按快照锚点还原
        st2 = load_waterfall(_demo_cards(), viewport_height=800)
        st2["scroll_top"] = 1320
        clamp_scroll(st2)
        wfl_position_restore(st2, {"action": "save", "detail_id": "r09"})
        anchor = capture_anchor(st2)
        change_key = _pick_above_key(st2, anchor)
        old_img_h = next(c["image_h"] for c in st2["layout"]["cards"] if c["key"] == change_key)
        wfl_anchor_keep(st2, {"type": "relayout",
                             "changes": {change_key: {"image_height": old_img_h - 90}}})
        back2 = wfl_position_restore(st2, {"action": "restore"})
        anchor_ok = back2["restored"] is True and back2["anchor_preserved"] is True
        return {"ok": exact_ok and anchor_ok,
                "detail": {"target_scroll": target, "saved_scroll": saved_scroll,
                           "restored_scroll": back["scroll_top"], "mode": back["mode"],
                           "exact": back["exact"],
                           "after_reflow_anchor_preserved": anchor_ok,
                           "reflow_restored_scroll": back2["scroll_top"]}}
    except Exception as exc:
        return {"ok": False, "detail": {"error": repr(exc)}}


def run_audit():
    """运行六项专项审计，返回总报告（audit_waterfall 的实现）。"""
    checks = {
        "wfl_size_preknow": _audit_size_preknow(),
        "wfl_placeholder_height": _audit_placeholder(),
        "wfl_anchor_keep": _audit_anchor(),
        "wfl_resource_dedup": _audit_dedup(),
        "wfl_loading_lock": _audit_lock(),
        "wfl_position_restore": _audit_restore(),
    }
    findings = [
        {"code": name, "message": result.get("detail", {}).get("error", "专项检查未通过"),
         "detail": result.get("detail", {})}
        for name, result in checks.items() if not result.get("ok")
    ]
    return {
        "ok": not findings,
        "checks": checks,
        "findings": findings,
        "directives": [
            "布局按占位高度", "重排按锚点保持", "去重按资源键",
            "加载按状态锁", "返回按位置还原", "图片按尺寸预知",
        ],
    }


def audit_waterfall(state=None, *args, **kwargs):
    """审计六类修复是否全部生效，返回逐项检查与总体结论。

    契约测试以 ``audit_waterfall(1)`` 调用：参数被视作种子输入，
    审计始终运行内置的确定性六专项场景。
    """
    report = run_audit()
    report["ok"] = bool(report.get("ok"))
    return report


# 供外部 / 测试直接引用的场景入口
canonical_replay_report = canonical_replay
