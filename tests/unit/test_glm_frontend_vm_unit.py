"""5 个薄测前端 JS 模块的 Node VM 单元测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]

_JS_FILES: dict[str, str] = {
    "wc": "src/shangmao/api/static/cockpit/working_capital.js",
    "visit": "src/shangmao/api/static/cockpit/mobile/mobile_visit_cards.js",
    "updates": "src/shangmao/api/static/cockpit/updates_center.js",
    "kb": "src/shangmao/api/static/v2/v2_judgment_kb.js",
    "onto": "src/shangmao/api/static/v2/v2_ontology_cards.js",
}

_DOM_PRELUDE = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const input = JSON.parse(process.argv[2]);
const created = [];
function clsOf(n) { return String(n.className || "").split(/\s+/).filter(Boolean); }
function makeEl(tag) {
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    _text: "",
    children: [],
    listeners: {},
    style: {},
    dataset: {},
    attributes: {},
    value: "",
    colSpan: 1,
    get textContent() {
      return this._text + this.children.map((c) => c.textContent).join("");
    },
    get childNodes() {
      return this.children;
    },
    get firstChild() {
      return this.children[0] || null;
    },
    set textContent(v) {
      this._text = String(v);
      this.children = [];
    },
  };
  node.classList = {
    add(...cs) {
      cs.forEach((c) => {
        if (!clsOf(node).includes(c)) node.className = `${node.className} ${c}`.trim();
      });
    },
    remove(...cs) { node.className = clsOf(node).filter((c) => !cs.includes(c)).join(" "); },
    toggle(c, f) {
      const has = clsOf(node).includes(c);
      const on = f === undefined ? !has : !!f;
      if (on) node.classList.add(c); else node.classList.remove(c);
      return on;
    },
    contains(c) { return clsOf(node).includes(c); },
  };
  node.setAttribute = (k, v) => { node.attributes[k] = String(v); };
  node.getAttribute = (k) => (k in node.attributes ? node.attributes[k] : null);
  node.addEventListener = (ev, fn) => { (node.listeners[ev] = node.listeners[ev] || []).push(fn); };
  node.removeChild = (ch) => { node.children = node.children.filter((c) => c !== ch); };
  node.appendChild = (ch) => { ch._parent = node; node.children.push(ch); return ch; };
  node.insertBefore = (ch, ref) => {
    const i = node.children.indexOf(ref);
    if (i < 0) node.children.push(ch); else node.children.splice(i, 0, ch);
    ch._parent = node;
    return ch;
  };
  node.replaceChildren = (...args) => {
    node._text = "";
    node.children = args.flat();
    node.children.forEach((c) => { c._parent = node; });
  };
  node.prepend = (ch) => { ch._parent = node; node.children.unshift(ch); };
  Object.defineProperty(node, "nextElementSibling", {
    get() {
      const p = node._parent;
      if (!p) return null;
      return p.children[p.children.indexOf(node) + 1] || null;
    },
  });
  node.remove = () => {
    const p = node._parent;
    if (p) p.children = p.children.filter((c) => c !== node);
    node._parent = null;
  };
  node.insertAdjacentElement = (_pos, ch) => {
    const p = node._parent;
    if (!p) return null;
    p.children.splice(p.children.indexOf(node) + 1, 0, ch);
    ch._parent = p;
    return ch;
  };
  node.closest = () => null;
  node.focus = () => {};
  node.querySelectorAll = () => [];
  node.getElementsByTagName = () => [];
  created.push(node);
  return node;
}
function findAll(node, pred) {
  const out = [];
  (function walk(n) {
    if (!n || typeof n !== "object") return;
    if (pred(n)) out.push(n);
    (n.children || []).forEach(walk);
  })(node);
  return out;
}
function findByText(node, txt) {
  return findAll(node, (n) => (n.textContent || "").includes(txt));
}
function click(node) {
  const ev = { preventDefault() {}, currentTarget: node, target: node };
  (node.listeners.click || []).forEach((fn) => fn(ev));
}
const document = {
  createElement: makeEl,
  createDocumentFragment: () => makeEl("#frag"),
  createElementNS: (ns, tag) => makeEl(tag),
  createTextNode: (t) => { const n = makeEl("#text"); n.textContent = t; return n; },
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  body: makeEl("body"),
};
process.on("exit", () => {
  console.log(JSON.stringify(typeof out === "undefined" ? null : out));
});
"""


def _run_vm(key: str, payload: Any, script: str) -> Any:
    res = subprocess.run(
        [
            "node",
            "-e",
            _DOM_PRELUDE + script,
            str(REPO_ROOT / _JS_FILES[key]),
            json.dumps(payload, ensure_ascii=False),
        ],
        capture_output=True,
        encoding="utf-8",
    )
    assert res.returncode == 0, f"node 执行失败 {key}: {res.stderr}"
    return json.loads(res.stdout.strip().splitlines()[-1])


_WC_BOOT = "\nconst window = {};\nvm.runInNewContext(src, { window, document });\n"
_WC_OUT = "out = { text: container.textContent, tags: created.map((n) => n.tagName) };"


def _mount_wc(payload: dict) -> Any:
    return _run_vm(
        "wc",
        payload,
        _WC_BOOT + "\nconst container = makeEl('div');\n"
        "window.SMBWorkingCapital.mount(container, input, null);\n" + _WC_OUT,
    )


def test_all_js_pass_node_syntax() -> None:
    for rel in _JS_FILES.values():
        res = subprocess.run(
            ["node", "--check", str(REPO_ROOT / rel)],
            capture_output=True,
            encoding="utf-8",
        )
        assert res.returncode == 0, f"node --check 失败 {rel}: {res.stderr}"


def test_all_js_have_zero_innerhtml_and_eval() -> None:
    for rel in _JS_FILES.values():
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert ".innerHTML" not in txt, f"{rel} 严禁使用 .innerHTML"
        assert "eval(" not in txt, f"{rel} 严禁使用 eval("


def test_working_capital_vm_renders_normal_data() -> None:
    res = _mount_wc(
        {
            "top_alerts": [
                {
                    "title": "A公司逾期",
                    "severity": "critical",
                    "amount_cents": 123456,
                    "action_hint": "催收",
                }
            ],
            "ar_aging": {
                "snapshot_date": "2026-12-01",
                "snapshot_scope": "full",
                "row_count": 3,
                "natural_aging": {"bucket_0_30_cents": 10000, "bucket_91_plus_cents": 500},
                "ar_net_balance_cents": 10500,
            },
            "ap_maturity": {
                "balance_status": "ready",
                "snapshot_date": "2026-12-01",
                "payable_total_cents": 200,
            },
            "working_capital": {"status": "ready", "working_capital_cents": 999},
        }
    )
    assert "A公司逾期" in res["text"]
    assert "1234.56 元" in res["text"]
    assert "100.00 元" in res["text"]
    assert "9.99 元" in res["text"]
    assert "锚定快照日：2026-12-01" in res["text"]
    assert "完整四项已核" in res["text"]
    assert "TABLE" in res["tags"]


def test_working_capital_vm_null_state_shows_pending_not_zero() -> None:
    res = _mount_wc({})
    assert "待核" in res["text"]
    assert "0.00 元" not in res["text"]
    assert "暂无记录" in res["text"]
    assert "尚未导入客户应收快照" in res["text"]


def test_working_capital_vm_xss_is_plain_text() -> None:
    evil = "<img src=x onerror=alert(1)>"
    res = _mount_wc({"top_alerts": [{"title": evil, "severity": "high", "amount_cents": 1}]})
    assert evil in res["text"]
    assert "IMG" not in res["tags"]


def test_working_capital_vm_empty_container_is_noop() -> None:
    res = _run_vm(
        "wc",
        None,
        _WC_BOOT + "\nconst container = makeEl('div');\n"
        "window.SMBWorkingCapital.mount(container, null, null);\nout = container.textContent;",
    )
    assert res == ""


def _run_visit(
    payload: Any,
    boot: dict | None = None,
    get_error: str | None = None,
    click_code: str | None = None,
) -> Any:
    return _run_vm(
        "visit",
        {"payload": payload, "boot": boot or {}, "getError": get_error, "clickCode": click_code},
        r"""
const toasts = [];
const posts = [];
const ui = {
  el(tag, cls, text) {
    const n = makeEl(tag);
    n.className = cls || "";
    if (text != null) n.textContent = String(text);
    return n;
  },
  makeCard(title, opts) {
    const n = makeEl("div");
    n.appendChild(opts.bodyNode);
    return { card: n };
  },
  makeSecTitle(t, s) { return ui.el("h2", "m-sec-title", `${t} ${s}`); },
  makeVerdict(t, s) { return ui.el("div", "m-verdict", `${t} ${s}`); },
  makePill(t, cls) { return ui.el("span", `m-pill ${cls}`, t); },
  showToast(msg) { toasts.push(String(msg)); },
};
const window = {
  SMBMobileUI: ui,
  SMBAPI: {
    get() {
      if (input.getError) return Promise.reject(new Error(input.getError));
      return Promise.resolve(input.payload);
    },
    post(path, body) { posts.push(body); return Promise.resolve({ ok: true }); },
  },
};
vm.runInNewContext(src, { window, document, Date });
const main = makeEl("main");
const mod = window.SMBMobileVisitCards;
(async () => {
  await mod.renderView(main, { activeView: "visit-cards", boot: input.boot });
  if (input.clickCode) {
    const want = (n) => n.tagName === "BUTTON" && n.dataset.feedbackCode === input.clickCode;
    click(findAll(main, want)[0]);
    await new Promise((r) => setTimeout(r, 0));
  }
  out = {
    text: main.textContent,
    tags: created.map((n) => n.tagName),
    buttons: findAll(main, (n) => n.tagName === "BUTTON").map((b) => ({
      text: b.textContent, disabled: !!b.disabled, code: b.dataset.feedbackCode,
    })),
    toasts,
    posts,
  };
})();
""",
    )


_VISIT_CARD = {
    "customer_id": "C1",
    "customer_name": "一号店",
    "cards": [
        {
            "_ui": {
                "card_kind": "store_churn",
                "title": "老客快流失",
                "kind_label": "流失预警",
                "basis_text": "28 天没拿货",
                "opening_pitch": "先问最近从哪进货",
                "customer_id": "C1",
                "product_id": "P1",
                "implicit_verified_28d": True,
            }
        }
    ],
}


def test_mobile_visit_cards_vm_renders_normal_data() -> None:
    res = _run_visit(
        {
            "stores": [_VISIT_CARD, {"customer_id": "C2", "customer_name": "二号店", "cards": []}],
            "card_count": 3,
        }
    )
    assert "顺路三卡" in res["text"]
    assert "2 家店 · 3 张卡" in res["text"]
    assert "老客快流失" in res["text"]
    assert "28 天没拿货" in res["text"]
    assert "28 天内有实单" in res["text"]
    assert "二号店" in res["text"]
    feedback = [b for b in res["buttons"] if b["code"]]
    assert len(feedback) == 5
    assert all(not b["disabled"] for b in feedback)
    assert res["posts"] == []


def test_mobile_visit_cards_vm_null_state_uses_fallback_not_placeholder() -> None:
    res = _run_visit(
        {
            "stores": [{"customer_id": "C1", "customer_name": None, "cards": [None, {}]}],
            "card_count": None,
        }
    )
    assert "未命名门店" in res["text"]
    assert "跟进卡" in res["text"]
    assert "系统按同商圈门店" in res["text"]
    assert "null" not in res["text"]
    assert "undefined" not in res["text"]
    assert "NaN" not in res["text"]

    empty = _run_visit({"stores": [], "card_count": 0})
    assert "今天顺路没有需要特别跟进的门店" in empty["text"]
    assert "undefined" not in empty["text"]


def test_mobile_visit_cards_vm_xss_is_plain_text() -> None:
    evil = "<img src=x onerror=alert(1)>"
    payload = {"stores": [dict(_VISIT_CARD, customer_name=evil)], "card_count": 1}
    payload["stores"][0]["cards"] = [{"_ui": dict(_VISIT_CARD["cards"][0]["_ui"], title=evil)}]
    res = _run_visit(payload)
    assert evil in res["text"]
    assert "IMG" not in res["tags"]

    bad = _run_visit({}, get_error="<script>alert(1)</script>")
    assert "操作未完成，请稍后重试" in bad["text"]
    assert "<script>" not in bad["text"]
    for placeholder in ("null", "undefined", "[object Object]"):
        res = _run_visit({}, get_error=placeholder)
        assert "操作未完成，请稍后重试" in res["text"]
        assert placeholder not in res["text"]


def test_mobile_visit_cards_vm_readonly_token_disables_feedback() -> None:
    payload = {"stores": [_VISIT_CARD], "card_count": 1, "can_submit_feedback": False}
    res = _run_visit(payload)
    feedback = [b for b in res["buttons"] if b["code"]]
    assert feedback
    assert all(b["disabled"] for b in feedback)
    assert "只读访问令牌不可提交" in res["text"]
    assert res["posts"] == []


def test_mobile_visit_cards_vm_feedback_click_submits_once() -> None:
    res = _run_visit({"stores": [_VISIT_CARD], "card_count": 1}, click_code="restock_now")
    assert res["posts"] == [
        {
            "customer_id": "C1",
            "product_id": "P1",
            "card_kind": "store_churn",
            "feedback_code": "restock_now",
            "note": "",
        }
    ]
    assert "已记录：当场要补" in res["toasts"]
    demo = _run_visit(
        {"stores": [_VISIT_CARD], "card_count": 1}, boot={"is_demo": True}, click_code="restock_now"
    )
    assert demo["posts"] == []
    assert "演示模式只读" in demo["text"]


_UPDATES_SCRIPT = r"""
const calls = [];
const drawers = [];
const escHtml = (s) =>
  String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
const tick = () => new Promise((r) => setTimeout(r, 0));
const openDrawer = (title, html) => drawers.push({ title, html });
const window = {
  SMBAPI: {
    escHtml,
    get(path) {
      calls.push(["GET", path, null]);
      if (input.getErrors && input.getErrors[path]) {
        return Promise.reject(new Error(input.getErrors[path]));
      }
      return Promise.resolve(input.gets[path]);
    },
    post(path, body) {
      calls.push(["POST", path, body]);
      return Promise.resolve(input.posts[path] || {});
    },
    put(path, body) { calls.push(["PUT", path, body]); return Promise.resolve({}); },
  },
};
vm.runInNewContext(src, { window, document, encodeURIComponent });
const byId = {};
const tabs = ["market", "installed", "core"].map((name) => {
  const b = makeEl("button");
  b.setAttribute("data-upd-tab", name);
  return b;
});
const installs = [];
const root = makeEl("div");
root.querySelectorAll = (sel) =>
  sel === "[data-upd-tab]" ? tabs : sel.indexOf("[data-upd-install]") === 0 ? installs : [];
byId["upd-drawer-root"] = root;
byId["upd-btn-check"] = makeEl("button");
byId["upd-btn-check-core"] = makeEl("button");
document.getElementById = (id) => byId[id] || null;
document.querySelector = () => null;
const headerBtn = makeEl("button");
byId["btn-updates-center"] = headerBtn;
(async () => {
  await window.SMBUpdatesCenter.initHeader(openDrawer, null);
  const open = async () => { click(headerBtn); await tick(); };
  const clickTab = async (name) => {
    click(tabs.find((b) => b.attributes["data-upd-tab"] === name));
    await tick();
  };
  for (const step of input.steps || []) {
    if (step === "open") await open();
    else if (step === "installed") await clickTab("installed");
    else if (step === "core") await clickTab("core");
    else if (step === "check") { click(byId["upd-btn-check"]); await tick(); }
  }
  out = {
    html: drawers.map((d) => d.html),
    titles: drawers.map((d) => d.title),
    calls,
    tags: created.map((n) => n.tagName),
  };
})();
"""

_UPDATES_SUMMARY = {
    "current_app_version": "3.2.0",
    "source": {"manifest_url": "https://example.com/packs.json"},
    "installed_packs": [
        {
            "pack_id": "pack-a",
            "title": "资金看板",
            "status": "installed",
            "current_version": "1.2.0",
            "summary": "看资金",
            "signer_key_id": "k1",
            "installed_module_ids": ["m1", "m2"],
            "revisions": [
                {"revision_id": 2, "action": "install"},
                {"revision_id": 1, "action": "install"},
            ],
        }
    ],
}

_UPDATES_ME = {"can_manage_users": True}


def _run_updates(
    summary: Any,
    steps: list[str],
    me: Any = _UPDATES_ME,
    posts: dict[str, Any] | None = None,
    get_errors: dict[str, str] | None = None,
) -> Any:
    return _run_vm(
        "updates",
        {
            "gets": {"/api/admin/updates/summary": summary, "/api/auth/me": me},
            "posts": posts or {},
            "getErrors": get_errors or {},
            "steps": steps,
        },
        _UPDATES_SCRIPT,
    )


def test_updates_center_vm_renders_normal_data() -> None:
    res = _run_updates(_UPDATES_SUMMARY, ["open", "installed", "core"])
    market, installed, core = res["html"][:3]
    assert res["titles"][:3] == ["看板市场与热更新中心"] * 3
    assert "官方看板市场（0）" in market
    assert "已装看板与回滚（1）" in market
    assert 'value="https://example.com/packs.json"' in core
    assert "本机核心引擎版本：<strong>v3.2.0</strong>" in core
    assert "资金看板" in installed
    assert "运行中 v1.2.0" in installed
    assert 'data-upd-rollback="pack-a"' in installed
    assert "包含 2 个看板模块" in installed


def test_updates_center_vm_check_button_calls_api_and_flashes() -> None:
    res = _run_updates(
        _UPDATES_SUMMARY,
        ["open", "check"],
        posts={
            "/api/admin/updates/check": {
                "available_packs": [
                    {
                        "pack_id": "p1",
                        "title": "新包",
                        "status": "update_available",
                        "available_version": "2.0.0",
                        "installed_version": "1.0.0",
                        "roles_preview": ["sales", "boss"],
                    },
                    {
                        "pack_id": "p2",
                        "title": "另一包",
                        "status": "new",
                        "available_version": "0.1.0",
                    },
                ]
            }
        },
    )
    assert [
        "POST",
        "/api/admin/updates/check",
        {"source_id": "official", "check_app": True, "check_packs": True},
    ] in res["calls"]
    flash = res["html"][-1]
    assert "检查完成：发现 2 个官方看板包" in flash
    assert "官方看板市场（2）" in flash
    assert "热更新 v1.0.0 → v2.0.0" in flash
    assert "含业务员视角" in flash
    assert "仅管理岗可见" in flash


def test_updates_center_vm_null_state_has_no_placeholder() -> None:
    res = _run_updates({}, ["open", "installed", "core"])
    for html in res["html"]:
        assert "undefined" not in html
        assert "null" not in html
        assert "NaN" not in html
    assert "当前尚未安装任何官方或企业签名看板包" in res["html"][1]
    assert 'value=""' in res["html"][2]


def test_updates_center_vm_xss_is_escaped() -> None:
    evil = '"><script>alert(1)</script><img src=x onerror=alert(2)>'
    summary = {
        "current_app_version": evil,
        "source": {"manifest_url": evil, "mirror_url": evil},
        "installed_packs": [
            {
                "pack_id": evil,
                "title": evil,
                "status": "installed",
                "current_version": evil,
                "summary": evil,
                "signer_key_id": evil,
                "revisions": [
                    {
                        "revision_id": evil,
                        "action": evil,
                        "pack_version": evil,
                        "change_note": evil,
                        "actor_user_id": evil,
                    }
                ],
            }
        ],
    }
    res = _run_updates(summary, ["open", "check", "installed", "core"])
    for html in res["html"]:
        assert "<script>" not in html
        assert "<img" not in html
    assert "&lt;script&gt;" in res["html"][-1]
    assert "SCRIPT" not in res["tags"]
    assert "IMG" not in res["tags"]

    bad = _run_updates({}, ["open"], get_errors={"/api/admin/updates/summary": "<b>boom</b>"})
    assert "<b>boom</b>" not in bad["html"][0]
    assert "&lt;b&gt;boom&lt;/b&gt;" in bad["html"][0]


def test_updates_center_vm_hidden_without_permission() -> None:
    res = _run_updates(_UPDATES_SUMMARY, ["open"], me={"can_manage_users": False})
    assert res["html"] == []
    assert header_hidden(res)
    denied = _run_updates(_UPDATES_SUMMARY, ["open"], get_errors={"/api/auth/me": "401"})
    assert denied["html"] == []
    assert header_hidden(denied)


def header_hidden(res: Any) -> bool:
    return all(path != "/api/admin/updates/summary" for _, path, _ in res["calls"])


_KB_SCRIPT = r"""
const calls = [];
const ontMounts = [];
const window = {
  SMBAPI: {
    get(path, params) {
      calls.push(["GET", path, params || null]);
      if (input.getError) return Promise.reject(new Error(input.getError));
      if (path.indexOf("/revisions") >= 0) {
        return Promise.resolve(input.revisions || { revisions: [] });
      }
      return Promise.resolve(input.gets[path]);
    },
    post(path, body) { calls.push(["POST", path, body]); return Promise.resolve({ ok: true }); },
  },
  SMBOntologyCards: {
    mount(ontHost, opts) { ontMounts.push(opts); ontHost.appendChild(makeEl("div")); },
  },
};
vm.runInNewContext(src, { window, document, encodeURIComponent });
const host = makeEl("div");
document.getElementById = (id) => (id === "jkb-body" ? host : null);
const tick = () => new Promise((r) => setTimeout(r, 0));
(async () => {
  await window.SMBJudgmentKB.load();
  for (const step of input.steps || []) {
    if (step === "history") {
      click(findAll(host, (n) => n.textContent === "查看历史版本与回滚")[0]);
    } else if (step === "rollback") {
      const isRollback = (n) => n.tagName === "BUTTON" && n.textContent.indexOf("回滚到 v") === 0;
      click(findAll(host, isRollback)[0]);
    } else if (step === "archive") {
      click(findAll(host, (n) => n.textContent === "下架归档")[0]);
    } else if (step === "submit") {
      const form = findAll(host, (n) => n.tagName === "FORM")[0];
      const inputs = findAll(form, (n) => n.tagName === "INPUT" || n.tagName === "TEXTAREA");
      const byPlaceholder = (p) => inputs.find((n) => n.placeholder === p);
      byPlaceholder("如 MARGIN-FLOOR-01").value = input.form.code;
      byPlaceholder("一句大白话标题").value = input.form.title;
      byPlaceholder("可选，如 15.0").value = "15";
      byPlaceholder("可选，如 8.0").value = "";
      byPlaceholder("例外情况（如总部月结、特批清仓）").value = "";
      byPlaceholder("本次新增或修改的原因").value = input.form.reason;
      findAll(form, (n) => n.tagName === "TEXTAREA")[0].value = input.form.statement;
      findAll(form, (n) => n.tagName === "SELECT").forEach((s) => {
        if (!s.value && s.children[0]) s.value = s.children[0].value;
      });
      form.listeners.submit[0]({ preventDefault() {} });
    }
    await tick();
  }
  out = {
    text: host.textContent,
    tags: created.map((n) => n.tagName),
    calls,
    ontMounts,
    buttons: findAll(host, (n) => n.tagName === "BUTTON").map((b) => b.textContent),
    status: created.filter((n) => clsOf(n).includes("v2-msg")).map((n) => n.textContent),
  };
})();
"""

_KB_ROLE = {
    "role_id": "boss",
    "title": "老板",
    "tier": "primary",
    "sensitivity_clearance": "fin_cost",
    "stance": "看全局",
    "mandate": {
        "owns_decisions": ["定规矩"],
        "forbidden_actions": ["改历史"],
        "escalation_triggers": [],
    },
    "diagnosis_skills": ["skill-a"],
    "memory_sources": ["mem-1"],
}

_KB_RULE = {
    "rule_code": "MARGIN-FLOOR-01",
    "title": "毛利率底线",
    "rule_version": 2,
    "signed_off_by": "boss-u",
    "valid_from": "2026-01-01",
    "valid_to": None,
    "authority_label": "老板签认",
    "domain_label": "价格",
    "status": "active",
    "visibility_label": "仅老板",
    "visibility_tier": "fin_cost",
    "rule_statement": "毛利率低于 15% 不放行",
    "counter_example": None,
    "params": {"floor_margin_pct": 15},
}


def _run_kb(
    viewer_role: str = "boss",
    can_write: bool = True,
    rules: list[Any] | None = None,
    steps: list[str] | None = None,
    get_error: str | None = None,
    revisions: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
) -> Any:
    return _run_vm(
        "kb",
        {
            "gets": {
                "/api/v2/roles/ontologies": {
                    "viewer_role": viewer_role,
                    "roles": [_KB_ROLE],
                    "is_demo": False,
                },
                "/api/v2/judgment-kb/rules": {
                    "rules": [_KB_RULE] if rules is None else rules,
                    "can_write": can_write,
                    "domains": {"pricing": "价格"},
                },
            },
            "steps": steps or [],
            "getError": get_error,
            "revisions": revisions,
            "form": form or {},
        },
        _KB_SCRIPT,
    )


def test_judgment_kb_vm_renders_normal_data() -> None:
    res = _run_kb()
    assert "当前身份：boss ｜ 已加载角色本体 1 个 ｜ 可见公司价值判断规矩 1 条" in res["text"]
    assert "核心角色本体" in res["text"]
    assert "财务毛利与账期全口径" in res["text"]
    assert "严禁越权红线（1 条）" in res["text"]
    assert "毛利率底线（MARGIN-FLOOR-01）" in res["text"]
    assert "版本 v2 · 签认人：boss-u · 生效起：2026-01-01（长期有效）" in res["text"]
    assert "生效中" in res["text"]
    assert "硬核验参数：floor_margin_pct=15" in res["text"]
    assert "查看历史版本与回滚" in res["buttons"]
    assert "下架归档" in res["buttons"]
    assert res["ontMounts"] == [{"viewerRole": "boss", "isDemo": False}]


def test_judgment_kb_vm_history_rollback_and_archive() -> None:
    revs = {
        "revisions": [
            {"rule_version": 1, "action": "create", "actor_user_id": "u1", "actor_role": "boss"}
        ]
    }
    hist = _run_kb(steps=["history"], revisions=revs)
    assert ["GET", "/api/v2/judgment-kb/rules/MARGIN-FLOOR-01/revisions", None] in hist["calls"]
    assert "v1 · 动作：create · 操作人：u1（boss） · 说明：—" in hist["text"]
    assert "回滚到 v1" in hist["buttons"]

    res = _run_kb(steps=["history", "rollback"], revisions=revs)
    posts = [c for c in res["calls"] if c[0] == "POST"]
    assert [
        "POST",
        "/api/v2/judgment-kb/rules/MARGIN-FLOOR-01/rollback",
        {"target_version": 1, "reason": "工作台一键回滚至 v1"},
    ] in posts
    assert "规则 MARGIN-FLOOR-01 已回滚至历史版本 v1" in "".join(res["status"])
    assert "正在加载" not in res["text"]
    assert "毛利率底线" in res["text"]

    arch = _run_kb(steps=["archive"])
    assert [
        "POST",
        "/api/v2/judgment-kb/rules/MARGIN-FLOOR-01/archive",
        {"reason": "工作台下架归档"},
    ] in arch["calls"]
    assert "规则 MARGIN-FLOOR-01 已下架归档" in "".join(arch["status"])
    assert "毛利率底线" in arch["text"]


def test_judgment_kb_vm_submit_form_builds_payload() -> None:
    res = _run_kb(
        steps=["submit"],
        form={
            "code": " return-cap-07 ",
            "title": " 退货上限 ",
            "reason": "",
            "statement": " 退货超 8% 拦截 ",
        },
    )
    assert [
        "POST",
        "/api/v2/judgment-kb/rules",
        {
            "rule_code": "RETURN-CAP-07",
            "domain": "pricing",
            "title": "退货上限",
            "rule_statement": "退货超 8% 拦截",
            "visibility_tier": "fin_cost",
            "counter_example": "",
            "params": {"floor_margin_pct": 15},
            "reason": "工作台老板签认",
        },
    ] in res["calls"]
    assert "已签认保存公司规矩 RETURN-CAP-07" in "".join(res["status"])
    assert "签认并保存规矩" in res["buttons"]


def test_judgment_kb_vm_null_state_and_permissions() -> None:
    res = _run_kb(rules=[])
    assert "可见公司价值判断规矩 0 条" in res["text"]
    assert "暂无已生效的公司价值判断规矩" in res["text"]
    assert "undefined" not in res["text"]
    assert "null" not in res["text"]

    sales = _run_kb(viewer_role="sales", can_write=False)
    assert "查看历史版本与回滚" not in sales["buttons"]
    assert "下架归档" not in sales["buttons"]
    assert "当前为只读/非老板视角" in sales["text"]
    assert sales["ontMounts"] == []

    empty_hist = _run_kb(steps=["history"])
    assert "暂无历史修订记录" in empty_hist["text"]

    bad = _run_kb(get_error="<b>boom</b>")
    assert "角色本体与公司判断库加载失败：<b>boom</b>" in bad["text"]
    assert "B" not in bad["tags"]


def test_judgment_kb_vm_xss_is_plain_text() -> None:
    evil = "<img src=x onerror=alert(1)>"
    res = _run_kb(rules=[dict(_KB_RULE, title=evil, rule_statement=evil, counter_example=evil)])
    assert evil in res["text"]
    assert "IMG" not in res["tags"]
    hist = _run_kb(
        steps=["history"],
        revisions={
            "revisions": [
                {"rule_version": 1, "action": evil, "actor_user_id": evil, "reason": evil}
            ]
        },
    )
    assert evil in hist["text"]
    assert "IMG" not in hist["tags"]


_ONTO_SCRIPT = r"""
const calls = [];
const window = {
  SMBAPI: {
    get(path) {
      calls.push(["GET", path, null]);
      if (input.getError) return Promise.reject(new Error(input.getError));
      return Promise.resolve(input.data);
    },
    post(path, body) {
      calls.push(["POST", path, body]);
      return Promise.resolve((input.posts || {})[path] || { ok: true });
    },
  },
};
vm.runInNewContext(src, { window, document, encodeURIComponent });
const host = makeEl("div");
const tick = () => new Promise((r) => setTimeout(r, 0));
const btn = (label) => findAll(host, (n) => n.tagName === "BUTTON" && n.textContent === label)[0];
(async () => {
  await window.SMBOntologyCards.mount(host, input.opts);
  for (const step of input.steps || []) {
    const [action, label] = step.split("|");
    const target = btn(label);
    if (action === "fill") {
      findAll(target._parent, (n) => n.tagName === "INPUT")[0].value = "张三";
    } else if (action === "click") {
      click(target);
    }
    await tick();
  }
  out = {
    text: host.textContent,
    tags: created.map((n) => n.tagName),
    calls,
    buttons: findAll(host, (n) => n.tagName === "BUTTON").map((b) => ({
      text: b.textContent,
      disabled: !!b.disabled,
    })),
    status: created.filter((n) => clsOf(n).includes("v2-msg")).map((n) => n.textContent),
  };
})();
"""

_ONTO_DATA: dict[str, Any] = {
    "can_write_exceptions": True,
    "can_write_org": True,
    "active_process_exceptions": [{"process_code": "P1"}],
    "card_1_hygiene": {
        "duplicate_customers_total": 1,
        "name_fallback_customers_count": 0,
        "duplicate_customers_top5": [
            {
                "display_name": "王记超市",
                "member_count": 2,
                "members": [{"external_code": "C01"}, {"external_code": "C77"}],
            }
        ],
        "centralized_clerks": [
            {"actor_ref": "clerk-1", "order_share_pct": "62.5", "distinct_routes": 4}
        ],
        "unmapped_reps": [{"raw_ref": "小李", "order_count": 9}],
        "data_sufficiency": "ok",
    },
    "card_2_exemptions": {
        "top_gift_customers": [
            {
                "customer_id": "K1",
                "customer_name": "李记",
                "gift_order_count": 3,
                "gift_base_qty": 12,
                "suggested_process_code": "GIFT",
            }
        ],
        "top_single_order_customers": [
            {
                "customer_name": "赵店",
                "max_order_cents": 1234500,
                "order_count": 5,
                "already_whitelisted": True,
            }
        ],
        "special_role_customers": [],
    },
    "card_3_ownership_alignment": {
        "window_start": "2026-11-01",
        "window_end": "2026-11-30",
        "total_detected": 1,
        "dismissed_count": 0,
        "data_sufficiency": "ok",
        "items": [
            {
                "customer_id": "S1",
                "customer_name": "钱店",
                "nominal_reps": ["小王"],
                "actual_rep": "rep-2",
                "drift_order_count": 7,
                "affected_sales_cents": 500000,
                "rejection_fingerprint": "fp-1",
                "customer_natural_key": "nk-1",
            }
        ],
    },
    "folded_baseline_facts": {
        "as_of_date": "2026-11-30",
        "pareto_store_tiers": {"A": 10, "B": 20, "C": 30},
        "store_lifecycle": {"active_30d": 40, "cooling_31_60d": 12, "dormant_over_60d": 8},
        "ar_top_customers": [
            {"customer_name": "周仓", "ar_balance_cents": 99900, "last_order_date": None}
        ],
    },
}


def _run_onto(
    data: Any = _ONTO_DATA,
    opts: dict[str, Any] | None = None,
    steps: list[str] | None = None,
    get_error: str | None = None,
    posts: dict[str, Any] | None = None,
) -> Any:
    return _run_vm(
        "onto",
        {
            "data": data,
            "opts": opts or {"viewerRole": "boss", "isDemo": False},
            "steps": steps or [],
            "getError": get_error,
            "posts": posts,
        },
        _ONTO_SCRIPT,
    )


def test_ontology_cards_vm_renders_normal_data() -> None:
    res = _run_onto()
    assert res["calls"] == [["GET", "/api/v2/ontology/l1-cards", None]]
    assert "卡 1：数据与员工地基净身" in res["text"]
    assert (
        "疑似同名异码客户 1 组 ｜ 缺码客户 0 家 ｜ 待归一员工 1 个 ｜ 内勤集中录单 1 个"
        in res["text"]
    )
    assert "王记超市（2 个编码：C01 / C77）" in res["text"]
    assert "clerk-1（占单 62.5%，跨 4 线）" in res["text"]
    assert "开单标识「小李」（9 单）" in res["text"]
    assert "卡 2：历史特例白名单确认" in res["text"]
    assert "李记：赠品单 3 笔，赠品量 12" in res["text"]
    assert "赵店：最高单笔 12,345.00 元（共 5 单）" in res["text"]
    assert "已在白名单" in res["text"]
    assert "观察窗 2026-11-01 至 2026-11-30 ｜ 待对齐 1 家" in res["text"]
    assert "钱店：主档归属 小王，近窗实际由 rep-2 开单 7 笔（涉及 5,000.00 元）" in res["text"]
    assert "A类 10 家 / B类 20 家 / C类 30 家" in res["text"]
    assert "应收 Top：周仓，应收余额 999.00 元" in res["text"]
    labels = [b["text"] for b in res["buttons"]]
    for label in ("确认归一", "加入合法特例白名单", "确认划转授权", "属临时帮忙（不再提示）"):
        assert labels.count(label) == 1


def test_ontology_cards_vm_null_state_has_no_placeholder() -> None:
    res = _run_onto(data={})
    for placeholder in ("undefined", "null", "NaN"):
        assert placeholder not in res["text"]
    assert "当前门店编码与开单员工标识干净" in res["text"]
    assert "当前暂无待确认的历史特例候选客户" in res["text"]
    assert "当前名义归属与实际开单一致" in res["text"]
    assert res["buttons"] == []

    insuff = {
        "card_1_hygiene": {
            "data_sufficiency": "insufficient_data",
            "insufficient_reason": "快照不足",
        },
        "card_3_ownership_alignment": {
            "data_sufficiency": "insufficient_data",
            "insufficient_reason": "开单行太少",
        },
    }
    res = _run_onto(data=insuff)
    assert "数据待核：快照不足" in res["text"]
    assert "数据不足（待核）：开单行太少" in res["text"]


def test_ontology_cards_vm_xss_is_plain_text() -> None:
    evil = "<img src=x onerror=alert(1)>"
    data = json.loads(json.dumps(_ONTO_DATA))
    data["card_1_hygiene"]["duplicate_customers_top5"][0]["display_name"] = evil
    data["card_2_exemptions"]["top_gift_customers"][0]["customer_name"] = evil
    data["card_3_ownership_alignment"]["items"][0]["customer_name"] = evil
    data["folded_baseline_facts"]["ar_top_customers"][0]["customer_name"] = evil
    res = _run_onto(data=data)
    assert res["text"].count(evil) == 4
    assert "IMG" not in res["tags"]

    bad = _run_onto(get_error="<b>boom</b>")
    assert "三本体首日确认卡暂不可用：<b>boom</b>" in bad["text"]
    assert "B" not in bad["tags"]


def test_ontology_cards_vm_sales_never_requests_or_renders() -> None:
    res = _run_onto(opts={"viewerRole": "SALES"})
    assert res["calls"] == []
    assert res["text"] == ""
    read_only = _run_onto(data=dict(_ONTO_DATA, can_write_exceptions=False, can_write_org=False))
    assert read_only["buttons"] == []


def test_ontology_cards_vm_whitelist_requires_preview_confirm() -> None:
    preview = {
        "risk_level": "high",
        "summary_lines": ["影响 1 家客户"],
        "warnings": ["历史特例"],
        "preview_token": "tok-1",
    }
    res = _run_onto(
        steps=["click|加入合法特例白名单"], posts={"/api/v2/ontology/actions/preview": preview}
    )
    assert res["calls"][1] == [
        "POST",
        "/api/v2/ontology/actions/preview",
        {
            "action_type": "UPSERT_PROCESS_EXCEPTION",
            "payload": {
                "process_code": "GIFT",
                "scope_type": "customer",
                "scope_value": "K1",
                "reason": "老板首日确认：李记 属历史合法特例",
            },
        },
    ]
    assert "影响面预演（风险等级：high，只读试算未落库）：" in res["text"]
    assert "影响 1 家客户" in res["text"]
    assert "提醒：历史特例" in res["text"]
    assert next(b for b in res["buttons"] if b["text"] == "加入合法特例白名单")["disabled"] is True
    assert not any(c[0] == "POST" and c[1] == "/api/v2/ontology/exceptions" for c in res["calls"])

    confirmed = _run_onto(
        steps=["click|加入合法特例白名单", "click|确认执行并落账"],
        posts={"/api/v2/ontology/actions/preview": preview},
    )
    assert [
        "POST",
        "/api/v2/ontology/exceptions",
        {
            "process_code": "GIFT",
            "scope_type": "customer",
            "scope_value": "K1",
            "reason": "老板首日确认：李记 属历史合法特例",
            "preview_token": "tok-1",
        },
    ] in confirmed["calls"]
    assert "已将「李记」加入合法特例白名单" in "".join(confirmed["status"])
    assert confirmed["calls"][-1][0] == "GET"

    cancelled = _run_onto(
        steps=["click|加入合法特例白名单", "click|取消"],
        posts={"/api/v2/ontology/actions/preview": preview},
    )
    assert not any(c[1] == "/api/v2/ontology/exceptions" for c in cancelled["calls"])
    assert (
        next(b for b in cancelled["buttons"] if b["text"] == "加入合法特例白名单")["disabled"]
        is False
    )
    assert "影响面预演" not in cancelled["text"]


def test_ontology_cards_vm_alias_grant_and_reject_flows() -> None:
    empty = _run_onto(steps=["click|确认归一"])
    assert len(empty["calls"]) == 1
    assert "请先填写对应的规范业务员姓名或 ID。" in "".join(empty["status"])

    token = {"preview_token": "tok-2"}
    alias = _run_onto(
        steps=["fill|确认归一", "click|确认归一", "click|确认执行并落账"],
        posts={"/api/v2/ontology/actions/preview": token},
    )
    assert [
        "POST",
        "/api/v2/ontology/rep-aliases",
        {"raw_ref": "小李", "canonical_rep_user_id": "张三", "preview_token": "tok-2"},
    ] in alias["calls"]
    assert "已将「小李」归一至「张三」。" in "".join(alias["status"])

    grant = _run_onto(
        steps=["click|确认划转授权", "click|确认执行并落账"],
        posts={"/api/v2/ontology/actions/preview": token},
    )
    assert [
        "POST",
        "/api/v2/ontology/rep-scope/grant",
        {"customer_id": "S1", "rep_user_id": "rep-2", "preview_token": "tok-2"},
    ] in grant["calls"]
    assert "已为「钱店」签认归属划转至 rep-2。" in "".join(grant["status"])

    reject = _run_onto(steps=["click|属临时帮忙（不再提示）"])
    assert [
        "POST",
        "/api/v2/ontology/candidates/reject",
        {
            "fingerprint": "fp-1",
            "link_type": "OWNERSHIP_DRIFT",
            "from_natural_key": "nk-1",
            "to_natural_key": "rep:rep-2",
            "reason": "属临时帮忙代开单",
        },
    ] in reject["calls"]
    assert "已记录「钱店」为临时帮忙" in "".join(reject["status"])
