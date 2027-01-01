# 选股结果路径测试写死年份导致跨年 CI 红灯

**日期**：2027-01-02
**等级**：★
**类型**：时间炸弹 / 测试夹具
**状态**：✅已修复

## 现象
2027-01-01 16:17Z 的 StockInsight Pro CI（run 53164539053）Backend Tests 失败 1 例：
`stock_analyzer/tests/test_screener.py::TestSaveScreenerResult::test_save_auto_path`
`AssertionError: assert 'screener_2026' in '/fake/reports/screener_20270101.json'`（1904 passed / 1 failed）。

## 根因
`save_screener_result(df)` 默认路径用 `datetime.now().strftime("%Y%m%d")` 生成 `screener_YYYYMMDD.json`，
而测试断言写死 `"screener_2026"`，只覆盖 2026 年；跨年后生产代码无变化但测试必红。
与 Claw 侧 `2027-01-01-approval-deadline-fixture-hardcoded-date-time-bomb.md` 属同族（硬编码日期喂给真实 `now()/today()`），此前已多次引爆。

## 修复
只改测试断言为 `assert f"screener_{datetime.now():%Y%m%d}" in saved`（与被测函数同源 `datetime.now`，同时规避跨午夜 `date.today` 与 `now()` 的边界差），新增 `from datetime import datetime` 导入。
零运行逻辑/门禁判据变更。验证：`pytest stock_analyzer/tests/test_screener.py` 37 passed；全量 `pytest stock_analyzer/tests/ backend/tests/` 1905 passed；`ruff check . --config ruff.toml` All checks passed、`ruff format --check . --config ruff.toml` 171 files already formatted。

## 防复发
任何测试若断言由 `datetime.now()/date.today()` 生成的路径、文件名、期限或时间戳，一律用同源动态表达式生成期望值，不得写死年份或具体日期；固定日期只允许出现在自给自足的输入夹具中（期望值同样来自该输入）。
