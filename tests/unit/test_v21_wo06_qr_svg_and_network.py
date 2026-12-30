"""V21-WO-06 单元测试：离线标准 SVG 二维码生成、外网 HTTPS 校验、防 SSRF 自检与穿透文档。"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from shangmao.auth.network_info import (
    build_lan_allowed_hosts,
    check_remote_https_connectivity,
    load_remote_access_config,
    save_remote_access_config,
    validate_public_base_url,
)
from shangmao.auth.qr_svg import encode_qr_matrix, render_qr_svg

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _assert_valid_qr_structure(matrix: list[list[bool]]) -> None:
    size = len(matrix)
    assert size >= 21
    assert (size - 17) % 4 == 0
    assert all(len(row) == size for row in matrix)

    # 校验三个角的 7x7 定位图形核心特征（外框全黑、内 3x3 中心全黑）
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for i in range(7):
            assert matrix[top][left + i] is True
            assert matrix[top + 6][left + i] is True
            assert matrix[top + i][left] is True
            assert matrix[top + i][left + 6] is True
        for dr in range(2, 5):
            for dc in range(2, 5):
                assert matrix[top + dr][left + dc] is True

    # 校验固定黑点 (size - 8, 8) 与定时线
    assert matrix[size - 8][8] is True
    for i in range(8, size - 8):
        assert matrix[6][i] is (i % 2 == 0)
        assert matrix[i][6] is (i % 2 == 0)

    # 校验左上与左下+右上两份 15-bit 格式信息位完全一致（ISO/IEC 18004 Figure 25）
    tl_bits = [
        *[matrix[8][i] for i in range(6)],
        matrix[8][7],
        matrix[8][8],
        matrix[7][8],
        *[matrix[5 - i][8] for i in range(6)],
    ]
    split_bits = [
        *[matrix[size - 1 - i][8] for i in range(7)],
        *[matrix[8][size - 8 + i] for i in range(8)],
    ]
    assert tl_bits == split_bits


def test_offline_qr_svg_across_versions_and_zero_external_links() -> None:
    urls = [
        "http://192.168.1.25:8000/m",  # V2/V3
        "https://bot.company-demo.example/login?next=/m",  # V4
        "https://bot.company-demo.example/qr-login?t=smb_qr_" + ("A" * 48),  # V5+
        # V7+ 触发版本信息位编码
        "https://long-subdomain.company-demo.example/qr-login?t=smb_qr_" + ("B" * 120),
    ]
    for u in urls:
        mat = encode_qr_matrix(u)
        _assert_valid_qr_structure(mat)
        svg = render_qr_svg(u)
        assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg"')
        assert svg.endswith("</svg>")
        assert "<path d=" in svg
        svg_without_ns = svg.replace('xmlns="http://www.w3.org/2000/svg"', "")
        assert "http://" not in svg_without_ns
        assert "https://" not in svg_without_ns

    with pytest.raises(ValueError, match="不能为空"):
        encode_qr_matrix("")
    with pytest.raises(ValueError, match="内容过长"):
        encode_qr_matrix("x" * 400)


def test_public_base_url_validation_and_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_PUBLIC_BASE_URL", raising=False)

    assert validate_public_base_url("") == ""
    assert validate_public_base_url("https://Bot.Example.COM/") == "https://bot.example.com"
    assert validate_public_base_url("https://bot.example.com:8443/") == "https://bot.example.com:8443"

    for bad, msg in (
        ("http://bot.example.com", "必须使用 https://"),
        ("https://localhost:8000", "本机回环或 .local"),
        ("https://127.0.0.1:8000", "本机回环或 .local"),
        ("https://192.168.1.20", "内网、CGNAT 或保留 IP"),
        ("https://10.0.0.5", "内网、CGNAT 或保留 IP"),
        ("https://bot.example.com/subpath", "不要带子路径"),
        ("https://bot.example.com?x=1", "不要包含查询参数"),
        ("https://user:pass@bot.example.com", "格式不合法"),
    ):
        with pytest.raises(ValueError, match=msg):
            validate_public_base_url(bad)

    cfg0 = load_remote_access_config(tmp_path)
    assert cfg0.public_base_url == ""
    assert cfg0.source == "unset"

    cfg1 = save_remote_access_config("https://shop.example.org/", config_dir=tmp_path)
    assert cfg1.public_base_url == "https://shop.example.org"
    assert cfg1.source == "saved"

    hosts = build_lan_allowed_hosts(config_dir=tmp_path)
    assert "127.0.0.1" in hosts
    assert "shop.example.org" in hosts

    cfg2 = save_remote_access_config("", config_dir=tmp_path)
    assert cfg2.public_base_url == ""
    assert cfg2.source == "unset"


def test_remote_connectivity_check_blocks_ssrf_to_private_or_metadata_ips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_getaddrinfo_metadata(host: str, port: int, type: int = 0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo_metadata)
    res = check_remote_https_connectivity("https://evil-ssrf.example.com")
    assert res["ok"] is False
    assert "SSRF" in res["message"] or "非公网" in res["message"]

    def _fake_getaddrinfo_loopback(host: str, port: int, type: int = 0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo_loopback)
    res2 = check_remote_https_connectivity("https://rebind.example.com")
    assert res2["ok"] is False
    assert "SSRF" in res2["message"] or "非公网" in res2["message"]


def test_remote_access_guide_doc_complete() -> None:
    doc = REPO_ROOT / "docs" / "remote-access-guide.md"
    assert doc.is_file()
    txt = doc.read_text(encoding="utf-8")
    assert "Cloudflare Tunnel" in txt
    assert "Tailscale" in txt
    assert "smb serve --lan" in txt
    assert "HTTPS" in txt
