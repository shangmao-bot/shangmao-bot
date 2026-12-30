"""用整数分控制额驱动实际 PC、移动端和 V2 返利组件。"""

import json
import shutil
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from shangmao.targets.calc import compute_pace_metrics

pytestmark = pytest.mark.unit
TARGET = 10_000_000
EXAMPLES = [
    (9949900, 50100, False, 99),
    (9950000, 50000, False, 99),
    (9999999, 1, False, 99),
    (10000000, 0, True, 100),
    (10000001, 0, True, 100),
    (0, TARGET, False, 0),
    (None, None, False, None),
]


@pytest.mark.parametrize(("actual", "gap", "achieved", "pct"), EXAMPLES)
@pytest.mark.parametrize(
    ("days", "average"), [(0, None), (0, 100), (-1, None), (10, None), (10, 100)]
)
def test_pace_boundary(actual, gap, achieved, pct, days, average):
    progress = compute_pace_metrics(
        actual_cents=actual, target_cents=TARGET, remaining_days=days, recent_7d_daily_cents=average
    )
    assert progress.achieved is achieved
    assert (progress.remaining_cents, progress.completion_pct) == (gap, pct)
    if actual is None:
        assert progress.pace_hint == "unavailable"
    elif days <= 0:
        assert progress.pace_hint == ("normal" if achieved else "missed")
        assert progress.required_daily_cents is None
    else:
        assert progress.required_daily_cents == (gap + days - 1) // days
        speed = average and progress.required_daily_cents >= 125
        assert progress.pace_hint == ("need_speedup" if speed else "normal")


@pytest.mark.parametrize("target", [0, -1, None])
def test_unavailable_target(target):
    result = compute_pace_metrics(
        actual_cents=100, target_cents=target, remaining_days=2, recent_7d_daily_cents=100
    )
    assert (
        not result.achieved
    )
    assert (
        result.completion_pct is None
    )
    assert (
        result.pace_hint == "unavailable"
    )


_COMPONENTS = r"""
const fs = require('fs'),vm=require('vm'),path=require('path');
const read = file => fs.readFileSync(path.join(process.argv[1],file),'utf8');
const section = (src,a,b) => {
  const first=src.indexOf('function '+a+'('),last=src.indexOf('function '+b+'(',first);
  if (first<0 || last<=first) throw new Error(a);
  return src.slice(first,last);
};
function node(tag,cls='',text='') {
  return {tag,className:cls,textContent:text,style:{},children:[],
    appendChild(c){this.children.push(c)},replaceChildren(...children){this.children=children}};
}
const document={createElement:node,createDocumentFragment:()=>node('fragment')};
const view=n=>[String(n.textContent||''),...n.children.flatMap(view)];
const style=n=>[n.className,...n.children.flatMap(style)];
const tp=read('cockpit/target_profit.js'), m=read('cockpit/mobile/mobile_app.js');
const finance=read('v2/v2_app.js');
const api={document,escHtml:String,PILL_CLS_ALLOW:new Set(['p-o','p-b'])};
vm.createContext(api);
vm.runInContext(section(tp,'el','fmtBps')+section(tp,'progressText','makeKpiCard')
 +section(tp,'buildSalesView','prettyBrandScope')
 +section(m,'renderMobileTargetProfitFallback','applyTheme')
 +section(finance,'clearEl','applyServerDemoMode')
 +section(finance,'fmtCents','disclosuresHtml')+section(finance,'renderRebateTiers','drawRebateChart'),api);
api.UI=()=>({el:node,fmtYuan:api.fmtYuan});
const controls=JSON.parse(fs.readFileSync(0,'utf8')).map(g=>{
  const data={goals:[g],view_mode:'sales_self'};
  const pc=api.buildSalesView(data,{}),mobile=node('main'),mgmt=node('main');
  api.renderMobileTargetProfitFallback(mobile,{availability:{status:'ready'},data});
  api.renderMobileTargetProfitFallback(mgmt,{availability:{status:'ready'},data:{brands:[g]}});
  return [pc,mobile,mgmt].map(n=>({text:view(n).join(" "),classes:style(n)}));
});
const rebateNode=api.renderRebateTiers({ranked_results:[{
  brand:"饮品",protocol_basis:'erp_net_sales',
  reference_only:true,status:'pending_verification',known_sales_cents:10000,
  sales_range_cents:[6000,10000],rebate_range_cents:[0,500],recommendation:"待核"}]});
const rebate=typeof rebateNode==='string'?rebateNode:view(rebateNode).join(" ");
console.log(JSON.stringify({controls,rebate}));
"""


def test_recorded_components():
    root = Path(__file__).resolve().parents[2] / "src/shangmao/api/static"
    node = shutil.which("node")
    assert node, "组件实测需要 Node"
    rows = []
    for actual, target in [(a, TARGET) for a, *_ in EXAMPLES] + [(100, 0), (100, None)]:
        progress = compute_pace_metrics(
            actual_cents=actual, target_cents=target, remaining_days=0, recent_7d_daily_cents=None
        )
        rows.append(
            {
                **asdict(progress),
                "actual_net_sales_cents": actual,
                "net_sales_target_cents": target,
                "brand_display": "饮品",
                "actual_dist_stores": 1,
            }
        )
    data = json.loads(
        subprocess.run(
            [node, "-e", _COMPONENTS, str(root)],
            input=json.dumps(rows),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    for i, views in enumerate(data["controls"]):
        for j, view in enumerate(views):
            rendered = view["text"]
            assert ("已达标" in rendered) == (i in (3, 4))
            assert any(("is-ok" if j == 0 else "p-g") in x for x in view["classes"]) == (
                i in (3, 4)
            )
            if i in (0, 1, 2, 5):
                assert "未达标" in rendered
                assert "100%" not in rendered
                assert ("501.00", "500.00", "0.01", "", "", "100,000.00")[i] in rendered
            if i >= 6:
                assert ["实绩待核", "目标无效", "未设目标"][i - 6] in rendered
    assert len(data["controls"]) == len(rows)
    html = data["rebate"]
    assert all(
        s in html for s in ("待核", "净销仅参考", "60.00 元 至 100.00 元", "0.00 元 至 5.00 元")
    )
    assert "已达标" not in html
