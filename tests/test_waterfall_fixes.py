"""瀑布流六项修复的行为测试。

与 tests/test_waterfall.py 的契约烟雾测试互补：这里对题目描述的
六类缺陷逐条做数值级断言，并覆盖端到端剧本、事件回放、确定性与降级。
"""

import json

import pytest

import web.waterfall as mod


SIX_ENTRIES = [
    "wfl_placeholder_height",
    "wfl_anchor_keep",
    "wfl_resource_dedup",
    "wfl_loading_lock",
    "wfl_position_restore",
    "wfl_size_preknow",
]

ALL_ENTRIES = SIX_ENTRIES + [
    "load_waterfall", "build_waterfall", "render_waterfall",
    "validate_waterfall", "metrics_waterfall", "audit_waterfall",
    "fallback_waterfall", "determinism_waterfall", "replay_waterfall",
]


# ---------------------------------------------------------------------------
# 契约与总审计
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ALL_ENTRIES)
def test_contract_calls_with_seed_one_return_non_none(name):
    assert getattr(mod, name)(1) is not None


def test_audit_reports_all_six_fixes_passing():
    report = mod.audit_waterfall(1)
    assert report["ok"] is True
    assert set(report["checks"]) == set(SIX_ENTRIES)
    for name, check in report["checks"].items():
        assert check["ok"] is True, (name, check.get("detail"))


def test_canonical_replay_full_story_matches():
    report = mod.replay_waterfall(1)
    assert report["match"] is True
    assert report["ok"] is True
    assert len(report["steps"]) == 10
    assert all(step["ok"] for step in report["steps"])
    assert report["validation"]["ok"] is True


# ---------------------------------------------------------------------------
# 6. 图片按尺寸预知
# ---------------------------------------------------------------------------

def test_size_preknow_formula_ratio_and_fallback():
    cards = [
        {"key": "a", "width": 400, "height": 600},   # 352 * 600/400 = 528
        {"key": "b", "ratio": 2.0},                  # 352 / 2 = 176
        {"key": "c", "src": "https://x/c.jpg"},      # 无尺寸 -> 估算 240
    ]
    res = mod.wfl_size_preknow(cards, columns=3, container_width=1080, gap=12)
    assert res["col_width"] == 352
    by_key = {p["key"]: p for p in res["predictions"]}
    assert by_key["a"]["known"] is True
    assert by_key["a"]["placeholder_height"] == 528
    assert by_key["b"]["placeholder_height"] == 176
    assert by_key["c"]["known"] is False
    assert by_key["c"]["placeholder_height"] == mod.DEFAULTS["estimated_image_height"]
    assert res["known_count"] == 2
    assert res["unknown_count"] == 1
    assert res["all_known"] is False


def test_size_preknow_demo_dataset_all_known():
    st = mod.load_waterfall(mod._demo_cards())
    res = mod.wfl_size_preknow(st)
    assert res["count"] == 18
    assert res["all_known"] is True
    assert res["known_count"] == 18


# ---------------------------------------------------------------------------
# 1. 布局按占位高度：首帧稳定，加载后几何不变；无占位对照会大跳
# ---------------------------------------------------------------------------

def test_placeholder_layout_is_stable_across_matching_loads():
    cards = mod._demo_cards()
    st = mod.load_waterfall(cards, viewport_height=800)
    before = mod.wfl_placeholder_height(st)
    assert before["all_cards_have_placeholder"] is True
    assert before["content_height"] > 0
    geo_before = {c["key"]: (c["x"], c["y"], c["w"], c["h"]) for c in before["cards"]}

    # 图片按元数据尺寸加载完成（实际 == 预知占位）
    for card in cards:
        mod.apply_image_loaded(st, card["key"])

    after = mod.wfl_placeholder_height(st)
    geo_after = {c["key"]: (c["x"], c["y"], c["w"], c["h"]) for c in after["cards"]}
    assert geo_after == geo_before


def test_without_placeholder_the_third_screen_anchor_jumps_a_screen():
    naive = mod._naive_jump_demo(mod._demo_cards(), scroll_probe=1500)
    # 零占位布局到真实占位布局的锚点位移是屏幕级（>= 240px）
    assert naive["jump_px"] >= 240


def test_placeholder_reserves_height_before_any_image_load():
    cards = [{"key": "p1", "width": 100, "height": 1000}]  # 超长图
    res = mod.wfl_placeholder_height(cards, columns=1, container_width=400, gap=0)
    card = res["cards"][0]
    # 列宽 400，比例 0.1 -> 4000，被 max_image_height=720 截断保护
    assert card["image_h"] == mod.DEFAULTS["max_image_height"]
    assert card["h"] == card["image_h"] + mod.DEFAULTS["meta_height"]


# ---------------------------------------------------------------------------
# 2. 重排按锚点保持：精确像素补偿
# ---------------------------------------------------------------------------

def test_anchor_keep_compensates_exact_column_shift():
    # 9 张等比方图：3 列各 3 张，行步进 = 293(图) + 40(文案) + 10(间隙) = 343
    items = [{"key": f"c{i}", "width": 100, "height": 100} for i in range(9)]
    st = mod.load_waterfall(
        items, columns=3, container_width=900, gap=10,
        viewport_height=600, meta_height=40)
    mod.wfl_placeholder_height(st)

    c3 = next(c for c in st["layout"]["cards"] if c["key"] == "c3")
    assert (c3["col"], c3["y"]) == (0, 343)

    # 滚到 c3 顶部恰好贴视口顶
    st["scroll_top"] = c3["y"]
    mod.clamp_scroll(st)
    anchor = mod.capture_anchor(st)
    assert anchor["key"] == "c3"
    assert anchor["viewport_top"] == 0

    # 同列上方的 c0 图片增高 160 -> c3 新 y = 503
    res = mod.wfl_anchor_keep(st, {
        "type": "relayout",
        "changes": {"c0": {"image_height": 293 + 160}},
    })
    c3_after = next(c for c in st["layout"]["cards"] if c["key"] == "c3")
    assert (c3_after["col"], c3_after["y"]) == (0, 503)  # 列轨道稳定
    assert res["preserved"] is True
    assert res["error_px"] == 0
    assert res["scroll_top_before"] == 343
    assert res["scroll_top_after"] == 503
    assert res["scroll_delta"] == 160


def test_anchor_keep_on_demo_reflow_keeps_viewport_position():
    st = mod.load_waterfall(mod._demo_cards(), viewport_height=800)
    mod.wfl_placeholder_height(st)
    st["scroll_top"] = 1500
    mod.clamp_scroll(st)
    anchor = mod.capture_anchor(st)
    change_key = mod._pick_above_key(st, anchor)
    old_h = next(c["image_h"] for c in st["layout"]["cards"] if c["key"] == change_key)

    res = mod.wfl_anchor_keep(st, {
        "type": "relayout",
        "changes": {change_key: {"image_height": old_h + 160}},
    })
    assert res["preserved"] is True
    assert res["error_px"] <= 1
    assert res["anchor_key"] == anchor["key"]


def test_anchor_resolve_missing_key_counts_miss_without_raising():
    st = mod._blank_state()
    st["items"] = [mod._normalize_card({"key": "a", "width": 10, "height": 10}, 0)]
    mod.layout_waterfall_state(st)
    res = mod.wfl_anchor_keep(st, {"anchor": {"key": "ghost"}})
    assert res["preserved"] is False
    assert res["reason"] == "anchor_unresolved"
    assert st["counters"]["anchor_misses"] == 1


# ---------------------------------------------------------------------------
# 3. 去重按资源键
# ---------------------------------------------------------------------------

def test_resource_dedup_by_key_removes_cross_page_overlaps():
    stream = mod._demo_cards() + mod._demo_page2()  # 25 条，3 个重复键
    res = mod.wfl_resource_dedup(stream)
    assert res["input_count"] == 25
    assert res["unique_count"] == 22
    assert res["removed_count"] == 3
    assert len(set(res["keys"])) == 22
    assert {d["key"] for d in res["duplicates"]} == {"r02", "r05", "r07"}

    built = mod.build_waterfall(res["state"])
    layout_keys = [c["key"] for c in built["cards"]]
    assert len(layout_keys) == 22
    assert len(set(layout_keys)) == 22


def test_dedup_is_idempotent():
    first = mod.wfl_resource_dedup(mod._demo_cards() + mod._demo_page2())
    second = mod.wfl_resource_dedup(first["items"])
    assert second["removed_count"] == 0
    assert second["unique_count"] == 22
    assert second["keys"] == first["keys"]


def test_rapid_scroll_render_frames_never_contain_duplicate_keys():
    res = mod.wfl_resource_dedup(mod._demo_cards() + mod._demo_page2())
    st = res["state"]
    for pos in (0, 300, 900, 1500, 600, 1700, 200):
        rendered = mod.render_waterfall(st, scroll_top=pos)
        keys = rendered["visible_keys"]
        assert len(keys) == len(set(keys)), (pos, keys)


def test_duplicate_urls_without_explicit_key_also_dedup():
    items = [
        {"src": "https://img.example.com/a.jpg", "width": 100, "height": 100},
        {"src": "https://img.example.com/a.jpg#frag", "width": 100, "height": 100},
    ]
    res = mod.wfl_resource_dedup(items)
    assert res["unique_count"] == 1
    assert res["removed_count"] == 1


# ---------------------------------------------------------------------------
# 4. 加载按状态锁
# ---------------------------------------------------------------------------

def test_triple_concurrent_triggers_fire_one_request():
    st = mod.load_waterfall(mod._demo_cards(), viewport_height=800)
    st["scroll_top"] = mod._max_scroll(st)
    mod.clamp_scroll(st)

    r1 = mod.wfl_loading_lock(st, {"type": "load_more"})
    r2 = mod.wfl_loading_lock(st, {"type": "load_more"})
    r3 = mod.wfl_loading_lock(st, {"type": "load_more"})

    assert r1["fired"] is True
    assert r2["fired"] is False and r2["reason"] == "loading_in_flight"
    assert r3["fired"] is False and r3["reason"] == "loading_in_flight"
    assert st["counters"]["requests_fired"] == 1
    assert st["counters"]["lock_rejected"] == 2
    assert st["loading"] is True
    assert st["inflight"]["token"] == 1


def test_lock_released_after_complete_and_no_more_gate():
    st = mod.load_waterfall(mod._demo_cards(), viewport_height=800)
    st["scroll_top"] = mod._max_scroll(st)
    mod.clamp_scroll(st)
    mod.wfl_loading_lock(st, {"type": "load_more"})

    comp = mod.complete_load(st, mod._demo_page2(), has_more=True)
    assert comp["added"] == 4
    assert comp["duplicate_count"] == 3
    assert st["loading"] is False and st["inflight"] is None

    # 再次触底 → 第二个请求放行
    st["scroll_top"] = mod._max_scroll(st)
    mod.clamp_scroll(st)
    r4 = mod.wfl_loading_lock(st, {"type": "load_more"})
    assert r4["fired"] is True
    assert st["counters"]["requests_fired"] == 2

    # 最后一页完成且 has_more=False → 后续触发 no_more
    mod.complete_load(st, [], has_more=False)
    st["scroll_top"] = mod._max_scroll(st)
    mod.clamp_scroll(st)
    r5 = mod.wfl_loading_lock(st, {"type": "load_more"})
    assert r5["fired"] is False
    assert r5["reason"] == "no_more"
    assert st["counters"]["requests_fired"] == 2


def test_trigger_far_from_bottom_does_not_request():
    st = mod.load_waterfall(mod._demo_cards(), viewport_height=800)
    st["scroll_top"] = 0
    mod.clamp_scroll(st)
    r = mod.wfl_loading_lock(st, {"type": "load_more"})
    assert r["fired"] is False
    assert r["reason"] == "not_at_bottom"
    assert st["counters"]["requests_fired"] == 0


def test_loader_callback_completes_and_releases_lock():
    st = mod.load_waterfall([{"key": "a", "width": 10, "height": 10}],
                            viewport_height=100)

    def loader(page, state):
        return [{"key": "new1", "width": 10, "height": 10}]

    r = mod.wfl_loading_lock(st, {"type": "load_more", "at_bottom": True},
                            loader=loader)
    assert r["fired"] is True
    assert r["completion"]["completed"] is True
    assert r["completion"]["added"] == 1
    assert st["loading"] is False
    assert len(st["items"]) == 2


# ---------------------------------------------------------------------------
# 5. 返回按位置还原
# ---------------------------------------------------------------------------

def test_return_from_detail_restores_exact_scroll_position():
    st = mod.load_waterfall(mod._demo_cards(), viewport_height=800)
    mod.wfl_placeholder_height(st)
    target = 1320
    st["scroll_top"] = target
    mod.clamp_scroll(st)
    assert st["scroll_top"] == target

    saved = mod.wfl_position_restore(st, {"action": "save", "detail_id": "r09"})
    assert saved["saved"] is True
    saved_scroll = saved["snapshot"]["scroll_top"]
    assert saved_scroll == target

    back = mod.wfl_position_restore(st, {"action": "restore"})
    assert back["restored"] is True
    assert back["scroll_top"] == saved_scroll == target
    assert back["scroll_top"] != 0
    assert back["exact"] is True
    assert back["anchor_preserved"] is True


def test_restore_without_snapshot_reports_missing():
    st = mod._blank_state()
    r = mod.wfl_position_restore(st, {"action": "restore"})
    assert r["restored"] is False
    assert r["reason"] == "no_snapshot"


def test_restore_after_reflow_keeps_snapshot_anchor():
    st = mod.load_waterfall(mod._demo_cards(), viewport_height=800)
    st["scroll_top"] = 1320
    mod.clamp_scroll(st)
    mod.wfl_position_restore(st, {"action": "save", "detail_id": "r09"})

    anchor = mod.capture_anchor(st)
    change_key = mod._pick_above_key(st, anchor)
    old_h = next(c["image_h"] for c in st["layout"]["cards"] if c["key"] == change_key)
    mod.wfl_anchor_keep(st, {
        "type": "relayout",
        "changes": {change_key: {"image_height": max(1, old_h - 90)}},
    })

    back = mod.wfl_position_restore(st, {"action": "restore"})
    assert back["restored"] is True
    assert back["anchor_preserved"] is True


# ---------------------------------------------------------------------------
# 校验 / 指标 / 渲染 / 确定性 / 降级 / 回放
# ---------------------------------------------------------------------------

def test_validate_accepts_healthy_state_and_flags_duplicates():
    st = mod.load_waterfall(mod._demo_cards() + mod._demo_page2())
    # load 入口已去重
    assert mod.validate_waterfall(st)["ok"] is True

    dirty = mod._coerce_state({"items": [
        {"key": "x", "width": 10, "height": 10},
        {"key": "x", "width": 10, "height": 10},
    ]})
    report = mod.validate_waterfall(dirty)
    assert report["ok"] is False
    assert any(e["code"] == "WFL-E10" for e in report["errors"])


def test_metrics_reflect_layout_and_counters():
    st = mod.load_waterfall(mod._demo_cards(), viewport_height=800)
    m = mod.metrics_waterfall(st)
    assert m["card_count"] == 18
    assert m["unique_key_count"] == 18
    assert m["columns"] == 3
    assert m["col_width"] == 352
    assert m["content_height"] > m["viewport_height"]
    assert m["size_known_count"] == 18
    assert 0.0 <= m["size_known_ratio"] <= 1.0


def test_render_descriptors_have_absolute_rects_and_keys():
    st = mod.load_waterfall(mod._demo_cards(), viewport_height=800)
    rendered = mod.render_waterfall(st, scroll_top=1000)
    assert rendered["viewport"]["scroll_top"] == 1000
    assert rendered["visible_count"] >= 1
    for slot in rendered["slots"]:
        assert slot["width"] == rendered["col_width"]
        assert slot["height"] > slot["image_height"] >= 1
        assert slot["left"] == slot["col"] * (rendered["col_width"] + rendered["gap"])
    # 视口内槽位的 top 是相对内容的绝对坐标
    for key in rendered["visible_keys"]:
        slot = next(s for s in rendered["slots"] if s["key"] == key)
        assert slot["in_viewport"] is True


def test_determinism_same_input_same_layout():
    report = mod.determinism_waterfall(mod._demo_cards())
    assert report["deterministic"] is True
    assert report["build_equal"] is True
    assert report["render_equal"] is True


def test_fallback_is_degraded_but_usable():
    report = mod.fallback_waterfall(mod._demo_cards())
    assert report["ok"] is True
    assert report["degraded"] is True
    assert report["columns"] == 2
    assert len(report["cards"]) == 18
    assert all(c["h"] > 0 for c in report["cards"])


def test_generic_event_stream_replay():
    events = [
        {"type": "seed", "count": 5},
        {"type": "scroll", "scroll_top": 10},
        {"type": "load_more", "at_bottom": True},
        {"type": "page_loaded", "items": [
            {"key": "n1", "width": 10, "height": 10},
            {"key": "seed-001"},  # 与种子重复，应被去重
        ], "has_more": False},
        {"type": "save_position", "detail_id": "d1"},
        {"type": "back"},
    ]
    report = mod.replay_waterfall(None, events=events)
    assert report["match"] is True
    assert report["events_replayed"] == 6
    metrics = report["final_metrics"]
    assert metrics["card_count"] == 6          # 5 种子 + 1 新图
    assert metrics["unique_key_count"] == 6
    assert metrics["request_count"] == 1


def test_replay_accepts_event_list_as_first_arg():
    events = [{"type": "seed", "count": 3}, {"type": "scroll", "scroll_top": 0}]
    report = mod.replay_waterfall(events)
    assert report["match"] is True
    assert report["events_replayed"] == 2


def test_load_from_json_path(tmp_path):
    path = tmp_path / "feed.json"
    path.write_text(json.dumps([
        {"key": "j1", "width": 200, "height": 300},
        {"key": "j2", "width": 200, "height": 200},
    ]), encoding="utf-8")
    st = mod.load_waterfall(str(path))
    assert len(st["items"]) == 2
    res = mod.wfl_size_preknow(st)
    assert res["all_known"] is True


def test_build_attaches_six_behaviors():
    built = mod.build_waterfall(mod._demo_cards())
    assert built["ok"] is True
    assert built["item_count"] == 18
    assert set(built["behaviors"]) == {
        "size_preknow", "placeholder_height", "resource_dedup",
        "loading_lock", "anchor_keep", "position_restore",
    }
    assert callable(built["behaviors"]["loading_lock"])
