"""销售一日闭环：防退化品类加权 + 双层早会 + 留言回执 + 晚间小结。"""

from shangmao.sales.briefing import build_evening_summary, build_morning_briefing
from shangmao.sales.category_scoring import ScoringResult, score_lead

__all__ = ["ScoringResult", "build_evening_summary", "build_morning_briefing", "score_lead"]
