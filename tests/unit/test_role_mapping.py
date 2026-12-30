"""角色映射：未知角色必须被拒绝，不能落到任何有权限的库内角色。"""

from __future__ import annotations

import pytest

from shangmao.db.session import DB_ROLE_SALES, DB_ROLE_STAFF, STAFF_ROLES, db_role_for


@pytest.mark.unit
@pytest.mark.parametrize("role", STAFF_ROLES)
def test_staff_roles_map_to_staff_db_role(role: str) -> None:
    assert db_role_for(role) == DB_ROLE_STAFF


@pytest.mark.unit
def test_sales_maps_to_restricted_db_role() -> None:
    assert db_role_for("sales") == DB_ROLE_SALES


@pytest.mark.unit
@pytest.mark.parametrize(
    "role", ["", "Boss", "SALES", "root", "superuser", "smb_staff", "owner", "销售"]
)
def test_unknown_roles_are_rejected(role: str) -> None:
    with pytest.raises(ValueError, match="未知业务角色"):
        db_role_for(role)
