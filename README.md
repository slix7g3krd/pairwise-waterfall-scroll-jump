# pairwise-waterfall-scroll-jump

## 领域

应用开发

## 主题

瀑布流滚动与加载

## 说明

布局按占位、重排按锚点、加载按状态锁。

## 目录

- `web/__init__.py`
- `web/waterfall.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_waterfall.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
