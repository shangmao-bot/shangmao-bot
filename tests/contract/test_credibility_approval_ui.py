"""签认卡完整渲染，包括暂停区和角色。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from shangmao.diagnosis.flywheel_store import build_boss_evolution_card_db
from tests.contract.test_credibility_learning import (
    _cycle,
    _feedback_history,
    _post,
    _thresh,
    _world,
)

pytestmark = pytest.mark.contract

SCRIPT = r"""
const fs=require("node:fs"), vm=require("node:vm");
const root=node("root"), card=JSON.parse(fs.readFileSync(0,"utf8"));
function node(tag){
 return {tag,textContent:"",className:"",children:[],attrs:{},style:{},addEventListener(){},
 setAttribute(k,v){this.attrs[k]=v},replaceChildren(...kids){this.textContent="";this.children=kids},
 appendChild(e){this.children.push(e);return e;}};
}
const document={createElement:node,createElementNS:(ns,s)=>node(s),
 getElementById:k=>k==="evo-body"?root:null};
const window={SMBAPI:{get:async(k)=>{
 if(k!=="/api/v2/diagnosis/evolution-card")throw Error(k);
 return card;
}}};
function all(e){return [e,...e.children.flatMap(all)];}
function view(e){return all(e).map(el=>el.textContent).join(" ");}
vm.runInNewContext(fs.readFileSync(process.argv[1],"utf-8"),{window,document});
window.SMBEvolution.load().then(()=>{
 const articles=all(root).filter(x=>x.tag==="article");
 console.log(JSON.stringify({text:view(root),cards:Object.fromEntries(articles.map(x=>[x.attrs["data-proposal-id"],view(x)]))}));
});
"""


def test_card_dom(seed, as_role):
    t = seed.tenant_id
    w = _world(seed)
    _feedback_history(seed)
    with as_role(t, "ops", "ops") as s:
        initial = _cycle(s, t, "ops")
        pid = _thresh(initial["new_proposals"])[0]["proposal_id"]
        case = next(
            p for p in initial["new_proposals"] if p["proposal_kind"] == "candidate_case_pack"
        )["proposal_id"]

        incubation = next(
            p for p in initial["new_proposals"] if p["proposal_kind"] == "new_tool_incubation"
        )["proposal_id"]

    def render(role, replaced=False):
        with as_role(t, role, role) as s:
            card = build_boss_evolution_card_db(s, t, role=role)
        node = shutil.which("node")
        assert node
        path = Path(__file__).resolve().parents[2] / "src/shangmao/api/static/v2/v2_evolution.js"
        out = subprocess.run(
            [node, "-e", SCRIPT, str(path)],
            check=True,
            capture_output=True,
            text=True,
            input=json.dumps(card),
        )
        ui = json.loads(out.stdout)
        assert "读取受限" not in ui["text"]
        assert "经营改善未验证" in ui["text"]
        assert "未运行自动化回归" in ui["text"]
        assert "全面不退化" not in ui["text"]
        if replaced:
            assert (
                "已被替代" in ui["text"]
            )
            assert (
                "上一版 " + initial["backtest_runs"][0]["run_id"] in ui["text"]
            )
        return ui["cards"]

    approve = "同意升级并生效"
    for role in ["ops", "finance", "boss", "admin"]:
        items = render(role)
        assert initial["backtest_runs"][0]["run_id"] in items[pid]
        assert "参数范围和召回率检查通过" in items[pid]
        assert "经营改善未验证" in items[pid]
        assert "经营改善未验证" in items[case]
        assert "未运行自动化回归套件" in items[pid]
        assert "未运行自动化回归套件" in items[case]
        assert (approve in items[pid]) == (role in ("boss", "admin"))
        assert "签认不会启用工具" in items[incubation]
        assert approve not in items[incubation]
    _post(seed, w)
    with as_role(t, "boss", "boss") as s:
        rerun = _cycle(s, t)
        assert rerun["backtest_runs"][0]["gate_status"] == "failed"
    after = render("boss", replaced=True)

    assert "暂停签认" in after[pid]
    assert approve not in after[pid]
    assert "暂停签认" in after[case]
    assert approve not in after[case]
