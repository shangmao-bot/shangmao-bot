"""IM 网关：消息幂等 + 1 行留言回执（WO-07）。"""

from __future__ import annotations

import pytest

from shangmao.im.gateway import build_note_receipt, dedup_check

pytestmark = pytest.mark.contract


class TestDedup:
    def test_replay_dropped(self, as_role, seed):
        with as_role(seed.tenant_id, "boss-1", "boss") as s:
            assert dedup_check(s, seed.tenant_id, "wecom_app", "msg-001") is True
        with as_role(seed.tenant_id, "boss-1", "boss") as s:
            assert dedup_check(s, seed.tenant_id, "wecom_app", "msg-001") is False
        with as_role(seed.tenant_id, "boss-1", "boss") as s:
            assert dedup_check(s, seed.tenant_id, "wecom_app", "msg-002") is True

    def test_same_msgid_different_channel_independent(self, as_role, seed):
        with as_role(seed.tenant_id, "boss-1", "boss") as s:
            assert dedup_check(s, seed.tenant_id, "wecom_app", "m-1") is True
            assert dedup_check(s, seed.tenant_id, "wecom_bot", "m-1") is True


class TestNoteReceipt:
    def test_receipt_is_one_line_with_corrections(self):
        r = build_note_receipt(1, "桥西店")
        assert "桥西店" in r.text
        assert "改XX店" in r.text
        assert "撤回" in r.text
        assert "\n" not in r.text  # 1 行回执

    def test_receipt_without_store_marks_unassigned(self):
        r = build_note_receipt(2, None)
        assert "待指认门店" in r.text
