# pairwise-waterfall-scroll-jump

## 领域

应用开发

## 主题

瀑布流滚动与加载

## 说明

针对瀑布流的六类滚动 / 加载缺陷，按题目给出的六条主线实现：

| 缺陷现象 | 修复主线 | 入口 |
| --- | --- | --- |
| 滚到第三屏整列图片上跳一屏 | 布局按占位高度 | `wfl_placeholder_height` |
| 图片加载后列高变化、后续卡片被顶开 | 重排按锚点保持 | `wfl_anchor_keep` |
| 快速上下滑动同一张图出现两次 | 去重按资源键 | `wfl_resource_dedup` |
| 底部加载中重复触发三次请求 | 加载按状态锁 | `wfl_loading_lock` |
| 详情返回列表回到顶部 | 返回按位置还原 | `wfl_position_restore` |
| 图片尺寸未知导致首帧塌缩 | 图片按尺寸预知 | `wfl_size_preknow` |

核心实现位于 `web/waterfall.py`：

- 确定性最短列瀑布排版，列轨道按资源键稳定分配，重排只重算列内纵向堆叠；
- 占位高度由 `width/height/ratio` 与列宽预算
  `clamp(round(col_w * h / w), min, max)`，无尺寸才回退估算高度；
- 锚点 = 视口顶部越过的最靠上卡片（资源键 + 视口内偏移），
  重排后令 `scroll_top = 锚点新 y - 原视口偏移`，误差 ≤ 1px；
- 资源键支持显式 `resource_key/key`、归一化 URL、资源 id 与内容指纹，
  稳定去重保留首次出现；
- 加载网关按 `状态锁 → has_more → 触底阈值 → 获锁` 顺序裁决，
  加载中重复触发只计数 `lock_rejected`，同一页只发一个请求；
- 位置快照保存 `scroll_top` 与锚点，返回时锚点优先、绝对位置兜底；
- 另有 `load/build/render/validate/metrics/audit/fallback/
  determinism/replay` 九个生命周期入口，`audit_waterfall(1)`
  运行六专项审计，`replay_waterfall(1)` 运行十步端到端剧本。

所有入口都兼容裸 int（契约测试的 `fn(1)` 种子调用）、list（卡片 /
事件流）、dict（状态 / 配置 / 事件），并返回非 None 的结构化结果。

## 目录

- `web/__init__.py`：包标记
- `web/waterfall.py`：瀑布流引擎与 15 个契约入口
- `tests/test_waterfall.py`：15 个参数化契约用例（`fn(1)` 非 None）
- `tests/test_waterfall_fixes.py`：六类修复的数值级行为测试 + 端到端回放
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前结果：`60 passed`（15 个契约用例 + 45 个行为用例）。

也可以直接查看内置自检：

```bash
python - <<'PY'
import web.waterfall as w
print(w.audit_waterfall(1)["ok"])   # True：六项专项全部通过
print(w.replay_waterfall(1)["match"])  # True：十步剧本全部通过
PY
```
