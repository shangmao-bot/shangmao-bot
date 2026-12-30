"""Phase 6 单元测试：CLI 入口/端口/数据库友错处理、JS 防对象字符串与文档一致性回归。"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from shangmao.cli_cmds.runtime_ops import _check_port_available

REPO_ROOT = Path(__file__).resolve().parents[2]
INTERNAL_TREE = (REPO_ROOT / "scripts/build_public_tree.py").is_file()
pytestmark = pytest.mark.unit


def _free_ephemeral_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_p6_e2e13_fetch_bare_invocation_no_attribute_error() -> None:
    """E2E-13：smb fetch 不带子命令及 --json 均正常输出列表，不抛 AttributeError。"""
    for extra in ([], ["--json"]):
        proc = subprocess.run(
            [sys.executable, "-m", "shangmao.cli", "fetch", *extra],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "AttributeError" not in proc.stderr


def test_p6_e2e14_port_conflict_and_db_unavailable_cli_ux() -> None:
    """E2E-14：端口被占提前报中文指引；断库执行 CLI 命令给出中文修复提示且不刷 Traceback。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = int(occupied.getsockname()[1])
        msg = _check_port_available("127.0.0.1", busy_port)
        assert msg is not None
        assert str(busy_port) in msg
        assert "占用" in msg

    env = dict(os.environ)
    env["SMB_PG_PORT"] = "59999"
    # 某些 Windows 网络栈对已拒绝端口不回 RST，psycopg 非阻塞连接会无限挂起；限住连接等待
    env["PGCONNECT_TIMEOUT"] = "3"
    env.pop("SMB_DATABASE_URL", None)
    env.pop("SMB_MIGRATION_DATABASE_URL", None)
    proc = subprocess.run(
        [sys.executable, "-m", "shangmao.cli", "users", "list"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 2
    assert "Traceback (most recent call last)" not in proc.stderr
    assert "smb db start" in proc.stderr

    # 仅带 --json 或缺参调用 users unlock 应报简洁中文错误（无 Traceback）
    proc_bad = subprocess.run(
        [sys.executable, "-m", "shangmao.cli", "users", "unlock"],
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc_bad.returncode == 2
    assert "Traceback" not in proc_bad.stderr
    assert "--username" in proc_bad.stderr


def test_p6_e2e20_open_cockpit_probes_readyz_before_opening() -> None:
    """E2E-20：open-cockpit 先探测 /readyz，未启动服务时拒绝签发死链接。"""
    dead_port = _free_ephemeral_port()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "open-cockpit",
            "--port",
            str(dead_port),
            "--no-open",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 2
    assert "smb serve" in proc.stderr


def test_p6_js_syntax_static_guards_and_format_detail() -> None:
    """E2E-02/06/08/11/15/17/18/19：全部修改 JS 语法正确、零 XSS/禁用 API 且无 [object Object]。"""
    js_paths = [
        REPO_ROOT / "src/shangmao/api/static/auth/setup.js",
        REPO_ROOT / "src/shangmao/api/static/auth/login.js",
        REPO_ROOT / "src/shangmao/api/static/auth/qr_login.js",
        REPO_ROOT / "src/shangmao/api/static/auth/local_enter.js",
        REPO_ROOT / "src/shangmao/api/static/cockpit/api.js",
        REPO_ROOT / "src/shangmao/api/static/cockpit/mobile/mobile_app.js",
        REPO_ROOT / "src/shangmao/api/static/cockpit/mobile_qr.js",
        REPO_ROOT / "src/shangmao/api/static/cockpit/admin_users.js",
        REPO_ROOT / "src/shangmao/api/static/cockpit/unified_nav.js",
        REPO_ROOT / "src/shangmao/api/static/v2/v2_app.js",
        REPO_ROOT / "src/shangmao/api/static/radar/radar.js",
    ]
    node = shutil.which("node")
    if node:
        for jp in js_paths:
            chk = subprocess.run([node, "--check", str(jp)], capture_output=True, text=True)
            assert chk.returncode == 0, f"{jp}: {chk.stderr}"

    nav_src = (REPO_ROOT / "src/shangmao/api/static/cockpit/unified_nav.js").read_text(
        encoding="utf-8"
    )
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert bad not in nav_src
    assert "sales_rep_id" in nav_src
    assert "must_change_password" in nav_src
    assert "/cockpit?desktop=1" in nav_src
    # 禁止 unified_nav 与手机端脚本中出现不带 desktop=1 的电脑端驾驶舱切换链接
    assert '"/cockpit#' not in nav_src
    assert "`/cockpit#" not in nav_src
    from shangmao.auth.passwords import MIN_PASSWORD_LENGTH

    assert f"至少 {MIN_PASSWORD_LENGTH} 位且同时包含字母和数字" in nav_src
    if node:
        nav_vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf-8");
const mustChange = process.argv[2] === "true";
const minLen = Number(process.argv[3]);
const elements = {};
function makeNode(tag) {
  const listeners = {};
  const node = {
    tagName: tag.toUpperCase(),
    id: "",
    className: "",
    textContent: "",
    href: "",
    type: "",
    required: false,
    autocomplete: "",
    disabled: false,
    dataset: {},
    style: {},
    children: [],
    firstChild: null,
    parentNode: null,
    insertBefore(child) {
      node.children.unshift(child);
      return child;
    },
    classList: {
      add(c) { node.className = (node.className + " " + c).trim(); },
      remove(c) { node.className = node.className.split(/\s+/).filter((x) => x !== c).join(" "); },
      contains(c) { return node.className.split(/\s+/).includes(c); },
    },
    setAttribute() {},
    getAttribute() { return ""; },
    appendChild(child) {
      node.children.push(child);
      return child;
    },
    replaceChildren(...items) {
      node.children = items;
    },
    addEventListener(ev, fn) {
      (listeners[ev] = listeners[ev] || []).push(fn);
    },
    click() {
      for (const fn of (listeners.click || [])) fn({ preventDefault() {}, target: node });
    },
  };
  return node;
}
["m-role-pill", "m-sheet", "m-sheet-title", "m-sheet-body", "m-sheet-foot"].forEach((id) => {
  const n = makeNode("div");
  n.id = id;
  elements[id] = n;
});
let readyCb = null;
const doc = {
  getElementById: (id) => elements[id] || null,
  querySelector: () => makeNode("main"),
  createElement: (tag) => makeNode(tag),
  addEventListener: (ev, fn) => { if (ev === "DOMContentLoaded") readyCb = fn; },
};
const sandbox = {
  window: { location: { search: "", pathname: "/m", hash: "", assign() {} }, history: {} },
  document: doc,
  fetch: async () => ({
    ok: true,
    json: async () => ({
      username: "boss1",
      display_name: "老板",
      role: "boss",
      auth_method: "session",
      is_demo: false,
      must_change_password: mustChange,
    }),
  }),
  URLSearchParams,
  setInterval,
  clearInterval,
  console,
};
sandbox.window.document = doc;
sandbox.global = sandbox.window;
vm.runInNewContext(src, sandbox);
Promise.resolve(readyCb()).then(() => {
  const title = elements["m-sheet-title"];
  const body = elements["m-sheet-body"];
  function collectText(n) {
    return [n.textContent || "", ...(n.children || []).map(collectText)].join(" ");
  }
  function findBtn(n, label) {
    if (n.tagName === "BUTTON" && String(n.textContent || "").includes(label)) return n;
    for (const ch of (n.children || [])) {
      const hit = findBtn(ch, label);
      if (hit) return hit;
    }
    return null;
  }
  if (!mustChange) {
    elements["m-role-pill"].click();
    const pwBtn = findBtn(body, "修改我的登录密码");
    if (!pwBtn) throw new Error("missing voluntary change-password button");
    pwBtn.click();
    const txt = collectText(body);
    if (title.textContent !== "修改我的登录密码") {
      throw new Error("unexpected voluntary title: " + title.textContent);
    }
    if (!txt.includes(`至少 ${minLen} 位`) || txt.includes("初始或重置密码")) {
      throw new Error("unexpected voluntary copy: " + txt);
    }
  } else {
    const txt = collectText(body);
    if (title.textContent !== "首次登录安全改密" || !txt.includes("初始或重置密码")) {
      throw new Error("unexpected forced sheet: " + title.textContent + " / " + txt);
    }
  }
  process.exit(0);
}).catch((e) => { console.error(e); process.exit(1); });
"""
        for mode in ("false", "true"):
            nav_chk = subprocess.run(
                [
                    node,
                    "-e",
                    nav_vm_script,
                    str(REPO_ROOT / "src/shangmao/api/static/cockpit/unified_nav.js"),
                    mode,
                    str(MIN_PASSWORD_LENGTH),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert nav_chk.returncode == 0, f"mode={mode}: {nav_chk.stderr or nav_chk.stdout}"

    api_src = (REPO_ROOT / "src/shangmao/api/static/cockpit/api.js").read_text(encoding="utf-8")
    assert "new URLSearchParams(baseQuery)" in api_src

    mob_src = (REPO_ROOT / "src/shangmao/api/static/cockpit/mobile/mobile_app.js").read_text(
        encoding="utf-8"
    )
    for bad in (".innerHTML", "eval(", "location.assign(", "location.replace("):
        assert bad not in mob_src
    assert "redirectToSetup" in mob_src
    for mob_rel in (
        "src/shangmao/api/static/cockpit/mobile/mobile_app.js",
        "src/shangmao/api/static/cockpit/mobile/mobile_views.js",
        "src/shangmao/api/static/cockpit/mobile/mobile_modules.js",
    ):
        txt = (REPO_ROOT / mob_rel).read_text(encoding="utf-8")
        bare_ck = re.findall(r"""['"]/cockpit(?:[?#][^'"]*)?['"]""", txt)
        for hit in bare_ck:
            if "/cockpit/m" not in hit:
                assert "desktop=1" in hit, f"{mob_rel}: {hit}"

    qr_src = (REPO_ROOT / "src/shangmao/api/static/cockpit/mobile_qr.js").read_text(
        encoding="utf-8"
    )
    lan_off_block = qr_src.split("if (!lanEnabled)")[1].split("} else {")[0]
    assert "qr-svg-wrap" not in lan_off_block

    radar_src = (REPO_ROOT / "src/shangmao/api/static/radar/radar.js").read_text(encoding="utf-8")
    assert "formatDetail" in radar_src
    assert "rowsToExport.length" in radar_src
    assert "document.body.appendChild(a)" in radar_src
    # 验证未初始化时 radar.js 只跳 /setup 不被 catch 内 /login 覆盖
    if node:
        radar_vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf-8");
const redirects = [];
let readyCb = null;
const makeEl = () => ({
  classList: { add() {}, remove() {}, toggle() {} },
  addEventListener() {},
  appendChild() {},
  replaceChildren() {},
  setAttribute() {},
  style: {},
  textContent: "",
  children: [],
});
const sandbox = {
  window: {
    location: { search: "", pathname: "/radar", replace(u) { redirects.push(u); } },
  },
  document: {
    getElementById: () => makeEl(),
    querySelectorAll: () => [],
    createElement: () => makeEl(),
    addEventListener: (ev, fn) => { if (ev === "DOMContentLoaded") readyCb = fn; },
    body: { appendChild() {}, removeChild() {} },
  },
  fetch: async (url) => {
    if (String(url).includes("/api/auth/status")) {
      return { ok: true, status: 200, json: async () => ({ needs_setup: true }) };
    }
    return { ok: false, status: 403, json: async () => ({ detail: "需要已认证的身份" }) };
  },
  URLSearchParams,
  encodeURIComponent,
  console,
  setTimeout,
  alert() {},
};
vm.runInNewContext(src, sandbox);
Promise.resolve(readyCb()).then(() => {
  if (redirects[0] !== "/setup" || redirects.length !== 1) {
    throw new Error("Expected single redirect to /setup, got: " + JSON.stringify(redirects));
  }
  process.exit(0);
}).catch((e) => { console.error(e); process.exit(1); });
"""
        vm_chk = subprocess.run(
            [
                node,
                "-e",
                radar_vm_script,
                str(REPO_ROOT / "src/shangmao/api/static/radar/radar.js"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert vm_chk.returncode == 0, vm_chk.stderr or vm_chk.stdout

    entry = "AI_HANDOVER.md" if INTERNAL_TREE else "START_HERE.md"
    handover = (REPO_ROOT / entry).read_text(encoding="utf-8")
    expected = "PC 12 大视角驾驶舱" if INTERNAL_TREE else "PC 11 大视角经营驾驶舱"
    assert expected in handover
    assert "PC 十视角" not in handover

    for auth_js in (
        "src/shangmao/api/static/auth/setup.js",
        "src/shangmao/api/static/auth/login.js",
        "src/shangmao/api/static/auth/qr_login.js",
        "src/shangmao/api/static/auth/local_enter.js",
    ):
        txt = (REPO_ROOT / auth_js).read_text(encoding="utf-8")
        assert "formatDetail(" in txt, auth_js


def test_p6_e2e10_living_docs_consistency() -> None:
    """E2E-10：装机文档统一使用 SMB_PG_PORT、零明文命令行密码并同步最新视角数与版本号。"""
    import shangmao

    start_here = (REPO_ROOT / "START_HERE.md").read_text(encoding="utf-8")
    assert "SMB_DB_PORT=" not in start_here
    assert "SMB_PG_PORT=" in start_here
    assert "SMB_ERP_PASSWORD=" not in start_here
    assert "11 大视角" in start_here

    guide = (REPO_ROOT / "啄客AI_项目说明与AI自动部署指南.md").read_text(encoding="utf-8")
    assert f"v{shangmao.__version__}" in guide
    assert "v1.6.5" not in guide
    assert "11 大视角" in guide

    remote_guide = (REPO_ROOT / "docs/remote-access-guide.md").read_text(encoding="utf-8")
    assert "uv run smb setup-security" in remote_guide

    readme = "docs/public-readme.md" if INTERNAL_TREE else "README.md"
    pub_readme = (REPO_ROOT / readme).read_text(encoding="utf-8")
    assert "11 大驾驶舱视角" in pub_readme
    assert "11 大经营驾驶舱视角" in pub_readme

    fetch_playbook = (REPO_ROOT / "docs/erp-fetch-playbook.md").read_text(encoding="utf-8")
    assert "11 大经营驾驶舱" in fetch_playbook
    assert "10 大经营驾驶舱" not in fetch_playbook

    export_script = (REPO_ROOT / "scripts/export_standalone_demo_html.py").read_text(
        encoding="utf-8"
    )
    assert "12 大经营驾驶舱视角" in export_script
    assert "11 大经营驾驶舱视角" not in export_script
    assert "distill_insights.css" in export_script
    assert "distill_insights.js" in export_script
    assert "/api/workbench/distill-insights" in export_script
    assert "/api/workbench/distill-visit-cards" in export_script
    assert "WorkBuddy / Qoder" in export_script
    assert "https://xinjingxiao.com/zhuoke/" in export_script
    assert "https://github.com/shangmao-bot/shangmao-bot" in export_script
    assert "管家婆" not in export_script

    demo_src = (REPO_ROOT / "src/shangmao/demo.py").read_text(encoding="utf-8")
    assert "11 个驾驶舱视角" in demo_src
    assert "10 个驾驶舱视角" not in demo_src
