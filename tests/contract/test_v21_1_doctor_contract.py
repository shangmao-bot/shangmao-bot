"""V2.1.1 真实数据库契约测试：`smb doctor` 在空库与真实企业账套（无演示种子）下均应返回 0。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.cli import doctor
from shangmao.demo import seed_demo


def test_doctor_passes_without_demo_seed_and_detects_real_tenant(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    """无 demo 种子时，空迁移库输出 INFO 且返回 0；接入真实账套后输出 PASS 业务数据且返回 0。"""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("SHANGMAO_HOME", str(cfg_dir))

    # 1) 清空 demo 与真实账套样本，验证空迁移库不因缺演示种子而 FAIL
    with admin_engine.begin() as conn:
        conn.execute(text("TRUNCATE sync_batches CASCADE"))

    rc_empty = doctor(config=cfg_dir)
    out_empty = capsys.readouterr().out
    assert rc_empty == 0, f"doctor should succeed on clean migrated DB:\n{out_empty}"
    assert "INFO  数据初始化" in out_empty
    assert "FAIL  演示种子" not in out_empty

    # 2) 仅写入演示租户 DEMO_TENANT 种子数据，验证 doctor 标为演示种子而非真实账套
    with Session(admin_engine) as s:
        seed_demo(s)
        s.commit()

    rc_demo = doctor(config=cfg_dir)
    out_demo = capsys.readouterr().out
    assert rc_demo == 0, f"doctor should succeed on seeded demo DB:\n{out_demo}"
    assert "PASS  演示种子" in out_demo
    assert "已接入真实账套" not in out_demo

    with admin_engine.begin() as conn:
        conn.execute(text("TRUNCATE sync_batches CASCADE"))

    # 3) 写入一条非 demo 真实租户 sync_batches，验证识别真实账套且返回 0
    with admin_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash) "
                "VALUES ('real-co-v211', now(), 'zhoupu-erp', 'sha256-test-v211')"
            )
        )

    try:
        rc_real = doctor(config=cfg_dir)
        out_real = capsys.readouterr().out
        assert rc_real == 0, f"doctor should succeed on real tenant DB:\n{out_real}"
        assert "PASS  业务数据（已接入真实账套）" in out_real
    finally:
        with admin_engine.begin() as conn:
            conn.execute(text("DELETE FROM sync_batches WHERE tenant_id = 'real-co-v211'"))
