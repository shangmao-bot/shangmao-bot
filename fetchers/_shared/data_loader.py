"""新经销生意参谋 — 统一数据加载接口"""

import csv
import json
import os
import sys
from datetime import datetime
from typing import Any

# 将 shared 目录加入路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from constants import (
    CONFIG_FILE,
    DATA_DIR,
    INVENTORY_CSV,
    RAW_DIR,
    REPORTS_DIR,
    SALES_CSV,
    STORES_CSV,
)
from fetch_kit import clean_erp_number


def ensure_dirs() -> None:
    """确保数据目录存在"""
    for d in [DATA_DIR, RAW_DIR, REPORTS_DIR]:
        os.makedirs(d, exist_ok=True)


def load_csv(filepath: str) -> list[dict[str, str]]:
    """加载 CSV 文件，返回字典列表"""
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return list(reader)


def save_csv(
    filepath: str, rows: list[dict[str, Any]], fieldnames: list[str] | None = None
) -> None:
    """保存字典列表为 CSV"""
    if not rows:
        return
    if fieldnames is None:
        fieldnames = list(rows[0].keys())
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def load_sales() -> list[dict[str, str]]:
    """加载标准化后的销售数据"""
    return load_csv(SALES_CSV)


def load_inventory() -> list[dict[str, str]]:
    """加载标准化后的库存数据"""
    return load_csv(INVENTORY_CSV)


def load_stores() -> list[dict[str, str]]:
    """加载标准化后的门店数据"""
    return load_csv(STORES_CSV)


def load_config() -> dict[str, Any]:
    """加载用户配置"""
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError(
                    f"配置文件格式异常，期望 JSON 对象，实际为 {type(loaded).__name__}"
                )
            return dict(loaded)
    return {"industry": "副食", "created_at": datetime.now().isoformat()}


def save_config(config: dict[str, Any]) -> None:
    """保存用户配置"""
    ensure_dirs()
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def safe_float(val: Any, default: float = 0.0) -> float:
    """安全转换为浮点数"""
    out = clean_erp_number(val, default=default)
    return default if out is None else out


def safe_int(val: Any, default: int = 0) -> int:
    """安全转换为整数"""
    return int(safe_float(val, default))


def safe_date(val: Any, formats: list[str] | None = None) -> datetime | None:
    """安全解析日期字符串"""
    if val is None or val == "":
        return None
    if formats is None:
        formats = ["%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"]
    val = str(val).strip()
    for fmt in formats:
        try:
            return datetime.strptime(val, fmt)
        except ValueError:
            continue
    return None


def is_promo_order(row: dict[str, Any]) -> bool:
    """判断一行销售是不是促销销售。

    优先级：
    1) business_attr == "CX"（舟谱内部代码：CX=促销/SX=常规）
    2) business_attr_name 包含"促销"
    3) 兼容旧数据：promotion_cost > 0
    """
    attr = (row.get("business_attr") or "").strip().upper()
    if attr == "CX":
        return True
    name = row.get("business_attr_name") or ""
    if "促销" in name:
        return True
    return safe_float(row.get("promotion_cost")) > 0


def data_exists() -> bool:
    """检查是否已导入数据"""
    return os.path.exists(SALES_CSV) and os.path.getsize(SALES_CSV) > 0


def get_date_range(sales_data: list[dict[str, Any]]) -> tuple[datetime | None, datetime | None]:
    """从销售数据中获取日期范围"""
    dates = []
    for row in sales_data:
        d = safe_date(row.get("order_date", ""))
        if d:
            dates.append(d)
    if not dates:
        return None, None
    return min(dates), max(dates)


def save_report(filename: str, content: str) -> str:
    """保存分析报告到 reports 目录"""
    ensure_dirs()
    filepath = os.path.join(REPORTS_DIR, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)
    return filepath
