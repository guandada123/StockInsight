"""批量扫描服务层 — SSE 进度跟踪 + 批量分析

职责:
    - 后台执行批量扫描（带进度推送）
    - 扫描逻辑与路由解耦
"""

import asyncio
import logging
from datetime import date, timedelta
from typing import Any

import pandas as pd

from backend.scan_progress import tracker

logger = logging.getLogger(__name__)

# 陈旧容差：允许最新一根 K 线比「最近应已收盘的交易日」再早 1 个交易日。
# 理由：盘中运行时当日 K 线尚未收完，最后一根完整 K 线是上一交易日；
# 若不留这 1 天，每个交易日盘中都会把正常数据误判成陈旧。
_STALE_TOLERANCE_DAYS = 1


def _last_bar_date(kline) -> date | None:
    """取 K 线最后一根的日期。兼容 cached_kline 的「日期」列与 DatetimeIndex 两种形态。

    取不到（无日期列 / NaT / 类型异常）返回 None —— 由调用方决定如何处置，
    本函数不猜。
    """
    if not isinstance(kline, pd.DataFrame) or kline.empty:
        return None
    try:
        if "日期" in kline.columns:
            raw = kline["日期"].iloc[-1]
        else:
            raw = kline.index[-1]
        ts = pd.Timestamp(raw)
        if pd.isna(ts):
            return None
        # 不用 ts.date()：pandas 存根把它标成 Any，mypy no-any-return 会红；
        # 显式构造既满足类型，也把「只取年月日」的意图写死。
        return date(ts.year, ts.month, ts.day)
    except (ValueError, TypeError, IndexError):
        return None


def _latest_trading_day(day: date) -> date:
    """从 day 往前找最近一个交易日（含 day 本身）。30 天窗口兜底。"""
    from stock_analyzer.trade_day import is_trading_day

    cur = day
    for _ in range(30):
        if is_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return day


def _prev_trading_day(day: date) -> date:
    """day 之前的上一个交易日。30 天窗口兜底。"""
    from stock_analyzer.trade_day import is_trading_day

    cur = day - timedelta(days=1)
    for _ in range(30):
        if is_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return cur


def _expected_last_bar_date(today: date | None = None) -> date:
    """按交易日历推算「此刻最后一根 K 线最晚应到哪天」。"""
    day = today or date.today()
    latest = _latest_trading_day(day)
    expected = latest
    for _ in range(_STALE_TOLERANCE_DAYS):
        expected = _prev_trading_day(expected)
    return expected


def _kline_state(kline, today: date | None = None) -> str:
    """K 线可用性三态：ok / stale / insufficient。

    与旧 `_is_kline_valid` 的区别：**陈旧**不再算 ok。
    批量扫描经 cached_kline 取数，历史库缓存陈旧时旧实现仍会算指标，
    用户会把陈旧指标读成当日信号（disc-20261203-01 提案的缺口）。
    """
    if not isinstance(kline, pd.DataFrame) or kline.empty or len(kline) < 20:
        return "insufficient"
    last = _last_bar_date(kline)
    if last is None:
        # 取不到日期就无法证明新鲜 → 按不足处理，不拿可能陈旧的指标充当结论
        return "insufficient"
    if last < _expected_last_bar_date(today):
        return "stale"
    return "ok"


def _is_kline_valid(kline, today: date | None = None) -> bool:
    """判断 K 线数据是否有效（长度够 **且** 不过期）。"""
    return _kline_state(kline, today) == "ok"


def _batch_coverage_verdict(
    results: list[dict[str, Any]], total: int
) -> tuple[str, str, dict[str, Any]]:
    """批次级覆盖度闸门（2026-12-30，disc-20261225-01）。

    单行三态（ok/stale/insufficient）只能标记个别股票；当 stale/不足/异常过半时
    仍报 "completed" 会让用户把大面积过期行情当成完成扫描（外部事故：59% 标的
    停更 4 个交易日仍全绿）。total>=20 且 ok_ratio<0.5 → 整体标 failed 并写明原因。
    2026-12-30 拆出为独立函数：run_batch_scan 加入本闸门后 123 行，超 120 行上限门禁。
    """
    stale_count = sum(
        1 for r in results if r.get("kline_state") == "stale" or r.get("error") == "stale_kline"
    )
    ok_count = sum(
        1
        for r in results
        if r.get("kline_state") == "ok"
        or (
            r.get("kline_state") is None
            and r.get("error") is None
            and "数据不足" not in str(r.get("trend", ""))
        )
    )
    ok_ratio = (ok_count / total) if total > 0 else 1.0
    stale_ratio = (stale_count / total) if total > 0 else 0.0
    failure_reason = None
    if total >= 20 and ok_ratio < 0.5:
        status = "failed"
        failure_reason = (
            f"批次覆盖度不足：有效行情 {ok_count}/{total}（ok_ratio={ok_ratio:.2f} < 0.5，"
            f"stale_kline={stale_count}，stale_ratio={stale_ratio:.2f}）"
        )
        message = f"扫描失败：{failure_reason}"
    else:
        status = "completed"
        message = f"扫描完成：{total} 只股票"
    result = {
        "codes": [r["code"] for r in results],
        "results": results,
        "ok_ratio": round(ok_ratio, 4),
        "stale_ratio": round(stale_ratio, 4),
        "ok_count": ok_count,
        "total": total,
        "failure_reason": failure_reason,
    }
    return status, message, result


async def run_batch_scan(task_id: str, codes: list[str]):
    """后台执行批量扫描并推送进度"""
    # 提前导入（在 asyncio 上下文外加载模块，避免线程池上下文问题）
    from stock_analyzer.analysis import (
        calc_support_resistance,
        full_technical_analysis,
        get_technical_summary,
    )
    from stock_analyzer.cache import cached_fundamentals, cached_kline
    from stock_analyzer.fetcher import sina_real_time
    from stock_analyzer.quant import composite_quant_score

    total = len(codes)
    await tracker.update(
        task_id,
        progress=0,
        message=f"准备扫描 {total} 只股票...",
        status="running",
        completed_items=0,
    )

    results: list[dict[str, Any]] = []
    for i, code in enumerate(codes, 1):
        try:
            quote = await asyncio.to_thread(sina_real_time, code)
            name = quote.get("name", code) if isinstance(quote, dict) and quote else code

            kline = await asyncio.to_thread(cached_kline, code, 120)

            # 三态判定只做一次：ok 才继续算指标，stale 与 insufficient 都不产出指标。
            state = _kline_state(kline)
            row_error = None
            if state == "ok":
                kline = full_technical_analysis(kline)
                tech = get_technical_summary(kline)
                sr = calc_support_resistance(kline)
                support = str(sr.get("support", "—")) if sr else "—"
                resistance = str(sr.get("resistance", "—")) if sr else "—"
            elif state == "stale":
                # 陈旧数据算出的指标会被误读成当日信号，故不产出，并留下可计数的标记
                tech = {"整体趋势": "数据不足(陈旧K线)"}
                support = resistance = "—"
                row_error = "stale_kline"
            else:
                tech = {"整体趋势": "数据不足"}
                support = resistance = "—"

            funda = await asyncio.to_thread(cached_fundamentals, code)
            pe = funda.get("PE_TTM", "—") if isinstance(funda, dict) and funda else "—"

            qscore = await asyncio.to_thread(composite_quant_score, kline) if state == "ok" else {}
            score = qscore.get("总分", "—") if isinstance(qscore, dict) and qscore else "—"

            results.append(
                {
                    "code": code,
                    "name": name,
                    "pe": pe,
                    "trend": tech.get("整体趋势", "—"),
                    "support": support,
                    "resistance": resistance,
                    "score": score,
                    "error": row_error,
                    "kline_state": state,
                }
            )
        except Exception as e:
            logger.exception("batch_scan_failed: code=%s", code)
            results.append({"code": code, "name": code, "error": str(e), "kline_state": "error"})

        pct = round(i / total * 100, 1)
        await tracker.update(
            task_id,
            progress=pct,
            message=f"[{i}/{total}] {code} {'✅' if results[-1].get('error') is None else '⚠️'}",
            completed_items=i,
        )

    status, message, result = _batch_coverage_verdict(results, total)
    await tracker.update(
        task_id,
        progress=100,
        message=message,
        status=status,
        result=result,
    )
