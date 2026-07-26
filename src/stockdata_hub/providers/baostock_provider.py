#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Baostock 行情 Provider（A股，免 token、无 hourly/日级限频，长历史强兜底源）。

底层用 baostock 的 ``query_history_k_data_plus``，支持：
- 日线（frequency='d'）
- 分钟线（frequency='5'/'15'/'30'/'60'，**baostock 无 1 分钟**，故 supports_periods 不含 1m）

对比其它源的优势：
- 免 token、无 Tushare 那种 5次/天 / 50次/分 限频，适合批量回补长历史（多年日线）；
- 数据完整（含 peTTM/pbMRQ，但本 Provider 只取 ohlcv 以贴合统一行情契约）。

依赖（可选）：``baostock``。未安装时 ``BAOSTOCK_AVAILABLE=False``，``can_handle`` 返回
``False``，由管理器自动跳过——「多源兜底、缺依赖降级」设计。

成交量单位：baostock 的 ``volume`` 即「手」，符合统一契约，无需换算。

登录：baostock 需 login 后才能查询；本源在进程内缓存登录态（首次 fetch 登录，不主动
logout，进程退出自然释放），避免每只股票重连。``logout()`` 可在进程退出前显式调用。
"""
from __future__ import annotations

import logging
from typing import Optional, Tuple

import pandas as pd

from ..code_utils import StockCodeNormalizer
from ..core import DataProvider

logger = logging.getLogger(__name__)

try:
    import baostock as bs

    BAOSTOCK_AVAILABLE = True
except ImportError:  # pragma: no cover - 依赖可选
    BAOSTOCK_AVAILABLE = False
    bs = None  # type: ignore[assignment]
    logger.debug("baostock 未安装，BaostockProvider 不可用。安装: pip install baostock")

# stockdata-hub period -> baostock frequency（baostock 无 1 分钟）
_FREQ = {"1d": "d", "5m": "5", "15m": "15", "30m": "30", "60m": "60"}
# 每交易日约根数（分钟用，估算回溯窗口）
_PER_DAY_BARS = {"5m": 48, "15m": 16, "30m": 8, "60m": 4}

# baostock 登录态（进程内复用，避免每只股票重连）
_logged_in = False


def _ensure_login() -> bool:
    """首次 fetch 时登录 baostock，缓存登录态；失败返回 False。"""
    global _logged_in
    if not BAOSTOCK_AVAILABLE:
        return False
    if _logged_in:
        return True
    try:
        lg = bs.login()
        if lg.error_code == "0":
            _logged_in = True
            return True
        logger.warning("[Baostock] 登录失败: %s", lg.error_msg)
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning("[Baostock] 登录异常: %s", e)
        return False


def logout() -> None:
    """主动登出 baostock（进程退出前可选调用）。"""
    global _logged_in
    if _logged_in and BAOSTOCK_AVAILABLE:
        try:
            bs.logout()
        except Exception:  # noqa: BLE001
            pass
        _logged_in = False


class BaostockProvider(DataProvider):
    """Baostock 行情 Provider（A股日线/分钟，免 token，长历史强兜底）。

    优先级默认 ``8``：位于 Tushare(5) 之后、通用兜底(10) 之前。语义是「Tushare 质量高但
    限频严（免费档 5次/天），一旦限频失败本源无缝兜底长历史」，而非与实时源抢优先级。
    """

    supports_periods = {"1d", "5m", "15m", "30m", "60m"}

    def __init__(self, adjustflag: str = "2", priority: int = 8) -> None:
        self.name = "Baostock"
        self.priority = priority
        # adjustflag: '1'后复权 '2'前复权 '3'不复权（默认前复权）
        self._adjustflag = adjustflag

    @staticmethod
    def _to_bs_code(symbol: str) -> Optional[str]:
        """6 位代码转 baostock 的 ``sh.600519`` / ``sz.000001`` 格式。

        规则与 TushareProvider 对齐：6/5/9 开头→沪（含上交所 ETF/可转债），其余→深。
        """
        if not (symbol.isdigit() and len(symbol) == 6):
            return None
        prefix = "sh" if symbol.startswith(("6", "5", "9")) else "sz"
        return f"{prefix}.{symbol}"

    def can_handle(self, symbol: str) -> bool:
        # 轻量判断：仅检查依赖与代码形态，不触发网络登录（登录在 fetch_data 进行）
        if not BAOSTOCK_AVAILABLE:
            return False
        if not (symbol.isdigit() and len(symbol) == 6):
            return False
        return StockCodeNormalizer.get_market_type(symbol) in ("A", "ETF")

    def fetch_data(
        self, symbol: str, days: int = 30, period: str = "1d"
    ) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
        if not BAOSTOCK_AVAILABLE:
            return None, "baostock 未安装（pip install baostock）"
        if period not in self.supports_periods:
            return None, f"不支持的 period: {period}（baostock 无 1 分钟）"
        bs_code = self._to_bs_code(symbol)
        if bs_code is None:
            return None, f"无法识别的 baostock 代码: {symbol}"
        if not _ensure_login():
            return None, "baostock 登录失败"

        frequency = _FREQ[period]
        is_minute = period != "1d"
        end_dt = pd.Timestamp.now()
        # 日线多留 400 天缓冲（避免边界丢数据）；分钟按每交易日根数留少量余量
        if is_minute:
            per_day = _PER_DAY_BARS[period]
            start_dt = end_dt - pd.Timedelta(days=days + 5)
        else:
            start_dt = end_dt - pd.Timedelta(days=days + 400)
        start_s = start_dt.strftime("%Y-%m-%d")
        end_s = end_dt.strftime("%Y-%m-%d")

        fields = (
            "date,time,open,high,low,close,volume"
            if is_minute
            else "date,open,high,low,close,volume"
        )
        try:
            rs = bs.query_history_k_data_plus(
                bs_code,
                fields,
                start_date=start_s,
                end_date=end_s,
                frequency=frequency,
                adjustflag=self._adjustflag,
            )
            if rs.error_code != "0":
                return None, f"baostock 查询错误: {rs.error_msg}"
            rows: list[list[str]] = []
            while rs.next():
                rows.append(rs.get_row_data())
            if not rows:
                return None, "baostock 返回空数据"
            cols = fields.split(",")
            df = pd.DataFrame(rows, columns=cols)
            # 数值化
            for c in ("open", "high", "low", "close", "volume"):
                df[c] = pd.to_numeric(df[c], errors="coerce")
            # 日期/时间列：分钟 rename time->datetime（统一分钟契约）
            if is_minute:
                df = df.rename(columns={"time": "datetime"})
                df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
                df = df.dropna(subset=["datetime"])
            else:
                df["date"] = pd.to_datetime(df["date"], errors="coerce")
                df = df.dropna(subset=["date"])
            df = df.dropna(subset=["close"])
            if df.empty:
                return None, "baostock 解析后无有效数据"
            logger.info(f"baostock 获取成功: {symbol} {period} {len(df)} 条")
            return df, None
        except Exception as e:  # noqa: BLE001
            logger.warning(f"baostock 获取失败: {symbol} - {e}")
            return None, f"baostock 获取失败: {str(e)}"

    def get_provider_info(self) -> dict:  # type: ignore[override]
        info = super().get_provider_info()
        info.update(
            {
                "available": BAOSTOCK_AVAILABLE,
                "supports_periods": sorted(self.supports_periods),
                "adjustflag": self._adjustflag,
                "logged_in": _logged_in,
            }
        )
        return info
