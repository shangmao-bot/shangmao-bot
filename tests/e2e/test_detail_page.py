import re
from html import unescape

from fastapi.testclient import TestClient

from shangmao.api.app import create_app
from shangmao.demo import seed_demo
from shangmao.security.signed_link import sign_detail_link


def test_signed_demo_link_requires_matching_identity(admin_engine, seed, monkeypatch):
    monkeypatch.setenv("SMB_LINK_SECRET", "only-synthetic-signing-synthetic-32b")
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "local-test")
    with seed.session() as session, session.begin():
        seed_demo(session)
    client = TestClient(create_app(local_identity=(seed.tenant_id, "reader", "boss")))
    assert client.get("/d").status_code == 403
    assert client.get("/").status_code == 200
    page = client.get("/?demo=1").text
    assert "演示数据" in page
    url = unescape(re.search(r"href='(/d\?[^']+)'", page)[1])
    assert client.get(url, auth=("reader", "local-test")).status_code == 404
    result = client.get(url)
    assert result.status_code == 200
    assert result.json()["source"] == "演示数据"
    assert client.get(url).status_code == 410
    monkeypatch.delenv("SMB_DEMO_MODE")
    assert client.get(sign_detail_link("/d", "sales_order:DEMO-001") + "&demo=1").status_code == 403
