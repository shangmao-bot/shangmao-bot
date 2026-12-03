"""新经销生意参谋 — 统一数据加载接口"""

import csv
import os
import sys
import json
from datetime import datetime

# 将 shared 目录加入路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from constants import (
    DATA_DIR, RAW_DIR, REPORTS_DIR, CONFIG_FILE,
    SALES_CSV, INVENTORY_CSV, STORES_CSV,
    SALES_COLUMNS, INVENTORY_COLUMNS, STORES_COLUMNS
)


def ensure_dirs():
    """确保数据目录存在"""
    for d in [DATA_DIR, RAW_DIR, REPORTS_DIR]:
        os.makedirs(d, exist_ok=True)


def load_csv(filepath):
    """加载 CSV 文件，返回字典列表"""
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return list(reader)


def save_csv(filepath, rows, fieldnames=None):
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


def load_sales():
    """加载标准化后的销售数据"""
    return load_csv(SALES_CSV)


def load_inventory():
    """加载标准化后的库存数据"""
    return load_csv(INVENTORY_CSV)


def load_stores():
    """加载标准化后的门店数据"""
    return load_csv(STORES_CSV)


def load_config():
    """加载用户配置"""
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"industry": "副食", "created_at": datetime.now().isoformat()}


def save_config(config):
    """保存用户配置"""
    ensure_dirs()
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def safe_float(val, default=0.0):
    """安全转换为浮点数"""
    if val is None or val == "":
        return default
    try:
        return float(str(val).replace(",", "").replace("¥", "").replace("￥", "").strip())
    except (ValueError, TypeError):
        return default


def safe_int(val, default=0):
    """安全转换为整数"""
    return int(safe_float(val, default))


def safe_date(val, formats=None):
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


def is_promo_order(row):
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
    if safe_float(row.get("promotion_cost")) > 0:
        return True
    return False


def data_exists():
    """检查是否已导入数据"""
    return os.path.exists(SALES_CSV) and os.path.getsize(SALES_CSV) > 0


def get_date_range(sales_data):
    """从销售数据中获取日期范围"""
    dates = []
    for row in sales_data:
        d = safe_date(row.get("order_date", ""))
        if d:
            dates.append(d)
    if not dates:
        return None, None
    return min(dates), max(dates)


def save_report(filename, content):
    """保存分析报告到 reports 目录"""
    ensure_dirs()
    filepath = os.path.join(REPORTS_DIR, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)
    return filepath
