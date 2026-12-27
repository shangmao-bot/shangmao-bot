"""在 Node 中运行驾驶舱订单面板，使用合成批次和内存 API，禁止发起网络请求。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_order_panel_consent_scope_and_review() -> None:
    node = shutil.which("node")
    assert node, "驾驶舱测试需要 Node"
    app = Path(__file__).resolve().parents[2] / "src/shangmao/api/static/cockpit/app.js"
    script = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const script = fs.readFileSync(process.argv[1], "utf8").replace(
  "})(window);", "global.test = { state, renderDataOntology, mountDataOntology }; })(window);"
);
const els = {};
const el = id => els["oa-" + id];
function parse(html) {
  for (const item of html.matchAll(/<[^>]* id="(oa-[^"]+)"[^>]*>/g)) {
    els[item[1]] = {
      disabled: item[0].includes("disabled"), checked: false, value: "", isConnected: true,
      querySelector: selector => els[selector.slice(1)],
      addEventListener(name, fn) { this[name] = fn; },
      remove() { this.isConnected = false; },
      set textContent(value) { this.text = value; this.html = ""; },
      get textContent() { return this.text; },
      set innerHTML(value) { this.html = value; parse(value); },
      get innerHTML() { return this.html; },
    };
  }
}
const options = {
  batches: [{batch_id:21, orders:2, lines:27, cutoff:"2026-12-01"}],
  cloud_error: "",
};
let calls = [], error = false;
const prefix = "/api/workbench/order-analysis/";
const api = {
  get: async url => { assert.equal(url, prefix+"batches"); calls.push("list"); return options; },
  post: async (url, body) => {
    calls.push({...body});
    if (url === prefix+"preview") {
      return {...body, orders:2, lines:27, items:27, confirmation:"single-use",
        disclosure:"匿名字段", requests:3, estimated_cny:"0.08", price_note:"估算"};
    }
    assert.equal(url, prefix+"run");
    if (error) throw new Error("请求超时，请重试");
    return {
      ...body, orders:2, lines:27, items:27, analyzed:26, review:1, usage:{requests:3},
      results:Array.from({length:27}, (_,i) => ({
        doc_no:i===26?"<img>": "SO1", line:i+1, kind:"销售", flag:i===26?"冲突":"正常",
        review:i===26, reasons:i===26?["<test>"]:[],
      })),
    };
  },
};
const sandbox = {
  window:{SMBAPI:api}, document:{
    addEventListener(){}, getElementById:id=>els[id] || null,
  },
};
vm.runInNewContext(script, sandbox);
const {state, renderDataOntology, mountDataOntology} = sandbox.window.test;
const render = boot => {
  state.boot = boot;
  return renderDataOntology({availability:{status:"ready"}, data:{}});
};
(async () => {
  for (const boot of [{role:"sales"},{role:"finance"},{role:"boss",is_demo:true},
                      {role:"boss",read_only_token:true}]) {
    assert.ok(!render(boot).includes("oa-panel"));
  }
  assert.ok(render({role:"admin"}).includes("oa-panel"));
  const panel = render({role:"boss"});
  assert.doesNotMatch(panel, /local-3b|本机 3B/);
  assert.match(panel, /deepseek-flash/);
  assert.match(panel, /deepseek-v4-pro/);
  parse(panel);
  await mountDataOntology();
  assert.deepEqual(calls, []);
  await el("open").click();
  assert.equal(el("model").value, "");
  el("batch").value = "21";
  el("batch").change();
  assert.ok(el("preview").disabled);
  assert.match(el("status").textContent, /选择模型/);
  assert.deepEqual(calls, ["list"]);
  const select = model => { el("model").value = model; el("model").change(); };
  select("deepseek-flash");
  await el("preview").click();
  assert.match(el("detail").innerHTML, /匿名字段/);
  assert.match(el("detail").innerHTML, /0\.08/);
  assert.ok(el("run").disabled);
  await el("run").click();
  assert.equal(calls.length, 2);
  const stale = el("run");
  const agree = () => { el("consent").checked = true; el("consent").change(); };
  agree();
  select("deepseek-v4-pro");
  assert.equal(el("detail").innerHTML, "");
  await stale.click();
  assert.equal(calls.length, 2);
  await el("preview").click();
  assert.ok(el("run").disabled);
  el("cancel").click();
  assert.equal(el("detail").innerHTML, "");
  await el("preview").click();
  agree();
  await Promise.all([el("run").click(),el("run").click()]);
  assert.equal(calls.length, 5);
  assert.deepEqual(calls[4], {batch_id:21,model:"deepseek-v4-pro",
                              confirmation:"single-use",confirm_payment:true});
  assert.match(el("detail").innerHTML, /用量不完整/);
  assert.match(el("page").textContent, /27 项/);
  el("next").click();
  assert.match(el("rows").innerHTML, /&lt;img&gt;/);
  el("review").checked = true;
  el("review").change();
  assert.match(el("page").textContent, /1 项/);
  assert.match(el("rows").innerHTML, /&lt;test&gt;/);
  el("filter").value = "SO1";
  el("filter").input();
  assert.match(el("page").textContent, /0 项/);
  error = true;
  await el("preview").click();
  agree();
  await el("run").click();
  assert.equal(calls.length,7);
  assert.match(el("status").textContent, /核实 DeepSeek 账单/);
  assert.doesNotMatch(el("status").textContent, /重试/);
  options.cloud_error = "禁止外发";
  select("deepseek-flash");
  assert.ok(el("preview").disabled);
  await el("preview").click();
  assert.equal(calls.length,7);
  assert.match(el("status").textContent, /禁止外发/);
  options.cloud_error = "";
  select("local-3b");
  assert.ok(el("preview").disabled);
  await el("preview").click();
  assert.equal(calls.length,7);
  select("deepseek-flash");
  await el("preview").click();
  assert.ok(el("run").disabled);
  agree();
  await el("run").click();
  assert.equal(calls.length,9);
  assert.equal(calls[8].model,"deepseek-flash");
  assert.equal(calls[8].confirm_payment,true);
  assert.match(el("status").textContent,/核实 DeepSeek 账单/);
})().catch(error => {console.error(error); process.exitCode=1;});
"""
    run = subprocess.run(
        [node, "-e", script, str(app)], capture_output=True, text=True, timeout=15, check=False
    )
    assert run.returncode == 0, run.stderr
