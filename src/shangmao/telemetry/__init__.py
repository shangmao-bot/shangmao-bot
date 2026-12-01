"""后台静默观测台账：4 周留存，不催促不骚扰。"""

from shangmao.telemetry.pilot_metrics import log_event, purge_expired, weekly_active_users

__all__ = ["log_event", "purge_expired", "weekly_active_users"]
