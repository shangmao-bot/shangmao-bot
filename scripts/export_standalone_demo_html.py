"""导出 100% 离线零依赖单文件全功能交互演示 HTML（啄客AI UI 2.0）。

原理：
1. 在内存中启动真实的 FastAPI 应用连接合成演示租户（smb-synthetic-demo）；
2. 完整抓取 12 大经营驾驶舱视角（含「目标与毛利」及其品牌下钻/短窗视图、
   「商圈与卖进」与「一店三卡」预览）、统一经营预警雷达、经营波动归因、可点击中文原单电子小票、
   多时间窗口（默认有数月 / 近30天 / 近90天 / 全部区间）、V2 业财闭环快照，
   按「岗位(boss/finance/ops/scm) × 时间区间」抓取的角色隔离接口快照，
   以及按「岗位(boss/finance/ops/scm) × 时间区间 × 16类意图」直接由服务端确定性 SQL 引擎
   预计算的「啄客AI 参谋」单源真相矩阵（彻底杜绝离线岗位越权泄露与口径不一致）；
3. 内联离线 ECharts、啄客AI 参谋鸟矢量 SVG、UI 2.0 深浅双主题样式与脚本
   （含商圈与卖进样式及纯 DOM 组件），加上纯内存 fetch 适配层，
   输出单个 HTML 文件：Windows / macOS 双击即开，零服务器、零本机 IP、
   零外网 CDN、零真实公司名。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from shangmao import __version__ as APP_VERSION
from shangmao.api.ai_advisor import reset_advisor_rate_limits
from shangmao.api.app import create_app
from shangmao.api.legal import render_agpl_footer_html
from shangmao.auth.viewer import contains_sensitive_keys, contains_sensitive_sales_keys
from shangmao.db.engine import owner_engine
from shangmao.demo import seed_demo
from shangmao.targets.models import shanghai_today

ROOT = Path(__file__).resolve().parents[1]
STATIC_COCKPIT = ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"
STATIC_BRAND = ROOT / "src" / "shangmao" / "api" / "static" / "brand"

_DETAIL_DOC_RE = re.compile(r"doc_ref=([^&\"']+)")

_DEMO_ADVISOR_ROLES: tuple[str, ...] = ("boss", "finance", "ops", "scm")
_DEMO_ADVISOR_INTENTS: tuple[tuple[str, str], ...] = (
    ("overview", "这段时间生意怎么样？销售额、订单和铺货情况如何？"),
    ("alerts", "现在最要紧的风险有哪些，哪几件要先处理？"),
    ("margin_waterfall", "这段时间赚了多少毛利、毛利率怎么样？对比上月差在哪？"),
    ("attribution", "这段时间生意相比上期为什么涨跌？一线核实到哪些原因？"),
    ("today_actions", "今天先办哪几件事最要紧？"),
    ("top_products_customers", "最近哪些商品最好卖，哪些重点老店停购了需要回访？"),
    ("inventory_expiry", "仓库里有哪些快过期卖不完的货和过期死货需要处理？"),
    ("expenses", "现在客户欠款、回款和费用花了多少？"),
    ("target_progress", "这个月销售目标完成了多少，离目标还差多少？"),
    ("working_capital", "现在经营资金占了多少钱，应收账龄和应付到期怎么分布？"),
    ("safety_floor", "帮我查一下资金风险和账本数据有没有错漏。"),
    ("efficiency", "业务员团队最近业绩和开单率排行怎么样？"),
    ("fulfillment", "仓配订单履约率、48小时发货率和盘点差异怎么样？"),
    ("weekly", "最近几周的销售走势和开单趋势怎么样？"),
    (
        "growth_meta_diagnosis",
        "帮我查查最近停购的老店，看看是压货没消化、账期卡住，还是业务员因为欠款高不敢供货？",
    ),
    ("help", "怎么接入我自己公司的 ERP，或者怎么连电脑 AI 助手提问？"),
)


def _esc_script_tag(text_src: str) -> str:
    return text_src.replace("</script>", r"<\/script>")


def _collect_doc_refs(obj: Any, out: set[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "detail_url" and isinstance(v, str) and "doc_ref=" in v:
                m = _DETAIL_DOC_RE.search(v)
                if m:
                    out.add(unquote(m.group(1)))
            elif k == "doc_ref" and isinstance(v, str) and ":" in v:
                out.add(v)
            else:
                _collect_doc_refs(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_doc_refs(item, out)


def _safe_json_for_script(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return raw.replace("</", r"<\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


_SHIM_TEMPLATE = """/* 啄客AI UI 2.0 离线演示适配层（零服务器、零外链、单源真相矩阵） */
(function (global) {
  "use strict";
  const OFFLINE_API = __SNAPSHOTS_JSON__;
  const OFFLINE_PERIODS = __PERIODS_JSON__;
  const OFFLINE_RECEIPTS = __RECEIPTS_JSON__;
  const OFFLINE_V2 = __V2_JSON__;
  const OFFLINE_ALERTS_BY_ROLE = __ALERTS_BY_ROLE_JSON__;
  const OFFLINE_V2_TODOS_BY_ROLE = __V2_TODOS_BY_ROLE_JSON__;
  const OFFLINE_ROLE_API = __ROLE_API_JSON__;
  const OFFLINE_DISTILL_VISIT_CARDS = __DISTILL_VISIT_CARDS_JSON__;
  const OFFLINE_TP_MODES = __TP_MODES_JSON__;
  const OFFLINE_TP_BRANDS = __TP_BRANDS_JSON__;
  const OFFLINE_ADVISOR = __ADVISOR_JSON__;
  const LOGO_URI = __LOGO_JSON__;
  const AVATAR_URI = __AVATAR_JSON__;
  const BRAND_URIS = __BRAND_URIS_JSON__;

  global.__SMB_OFFLINE_STANDALONE__ = true;
  global.__SMB_LOGO_DATA_URI__ = LOGO_URI;
  global.__SMB_LOGO_AVATAR_URI__ = AVATAR_URI;
  global.__SMB_BRAND_URIS__ = BRAND_URIS;

  function jsonResp(payload, status) {
    const code = status || 200;
    const text = JSON.stringify(payload);
    return Promise.resolve({
      ok: code >= 200 && code < 300,
      status: code,
      headers: {
        get: function (k) {
          return String(k || "").toLowerCase() === "content-type"
            ? "application/json"
            : null;
        },
      },
      json: function () { return Promise.resolve(JSON.parse(text)); },
      text: function () { return Promise.resolve(text); },
    });
  }

  function resolvePeriodBucket(qs) {
    const preset = qs.get("preset") || "";
    if (preset === "30d" && OFFLINE_PERIODS["30d"]) return "30d";
    const ps = qs.get("period_start") || "";
    const pe = qs.get("period_end") || "";
    if (ps && pe) {
      const meta = OFFLINE_PERIODS.__meta || {};
      if (
        meta.all_start &&
        ps === meta.all_start &&
        pe === meta.all_end &&
        OFFLINE_PERIODS.all
      ) {
        return "all";
      }
      if (
        meta.p90_start &&
        ps === meta.p90_start &&
        pe === meta.p90_end &&
        OFFLINE_PERIODS["90d"]
      ) {
        return "90d";
      }
    }
    return "default";
  }

  function applyAlertActionToPayload(al, key, action, assignee, note) {
    if (!al) return null;
    const active = al.active_alerts || [];
    const handled = al.handled_alerts || [];
    const findIn = function (arr) {
      return arr.findIndex(function (x) { return x.alert_key === key; });
    };
    if (action === "reopen") {
      const idx = findIn(handled);
      if (idx >= 0) {
        const item = handled.splice(idx, 1)[0];
        item.action_status = null;
        item.action_note = "";
        item.disposition = null;
        active.unshift(item);
      }
    } else if (action === "follow_up") {
      const idx = findIn(active);
      if (idx >= 0) {
        const noteTxt = note || "已指派负责人跟进核实（离线演示交互态）";
        active[idx].action_status = "follow_up";
        active[idx].action_note = noteTxt;
        active[idx].disposition = {
          action: "follow_up",
          assignee: assignee || active[idx].owner_hint || "责任主管",
          note: noteTxt,
          updated_by: "演示体验",
        };
      }
    } else {
      const idx = findIn(active);
      if (idx >= 0) {
        const item = active.splice(idx, 1)[0];
        const noteTxt = note || (action === "resolved" ? "已确认处理完毕" : "已忽略 30 天");
        item.action_status = action;
        item.action_note = noteTxt;
        item.disposition = {
          action: action,
          note: noteTxt,
          updated_by: "演示体验",
        };
        handled.unshift(item);
      }
    }
    const sum = al.summary || {};
    sum.active_count = active.length;
    sum.critical_count = active.filter(function (x) {
      return x.severity === "critical";
    }).length;
    sum.follow_up_count = active.filter(function (x) {
      return (
        x.action_status === "follow_up" ||
        (x.disposition && x.disposition.action === "follow_up")
      );
    }).length;
    sum.handled_count = handled.length;
    sum.total_impact_cents = active.reduce(function (acc, x) {
      return acc + Number(x.impact_cents || 0);
    }, 0);
    if (Array.isArray(al.categories)) {
      const catCounts = {};
      active.forEach(function (x) {
        const ck = String(x.category || "");
        catCounts[ck] = (catCounts[ck] || 0) + 1;
      });
      al.categories.forEach(function (c) {
        c.count = catCounts[String(c.key || "")] || 0;
      });
    }
    al.summary = sum;
    al.__mutated = true;
    return sum;
  }

  function getOfflineAlerts(role, bucket) {
    const r = Object.prototype.hasOwnProperty.call(OFFLINE_ALERTS_BY_ROLE, role)
      ? role
      : "boss";
    const byBk = OFFLINE_ALERTS_BY_ROLE[r] || OFFLINE_ALERTS_BY_ROLE.boss || {};
    return byBk[bucket] || byBk.default || OFFLINE_API["/api/workbench/alerts"];
  }

  function handleAlertAction(bodyObj) {
    const key = String(bodyObj.alert_key || "");
    const action = String(bodyObj.action || "");
    const assignee = String(bodyObj.assignee || "");
    const note = String(bodyObj.note || "");
    const baseAl = OFFLINE_API["/api/workbench/alerts"];
    applyAlertActionToPayload(baseAl, key, action, assignee, note);
    ["30d", "90d", "all"].forEach(function (bk) {
      const pAl = OFFLINE_PERIODS[bk] && OFFLINE_PERIODS[bk]["/api/workbench/alerts"];
      if (pAl) applyAlertActionToPayload(pAl, key, action, assignee, note);
    });
    Object.keys(OFFLINE_ALERTS_BY_ROLE).forEach(function (rk) {
      const byBk = OFFLINE_ALERTS_BY_ROLE[rk] || {};
      Object.keys(byBk).forEach(function (bk) {
        if (byBk[bk]) applyAlertActionToPayload(byBk[bk], key, action, assignee, note);
      });
    });
    const curAl = getOfflineAlerts(currentDemoRole(), "default");
    return jsonResp({
      ok: true,
      alert_key: key,
      action: action,
      summary: (curAl && curAl.summary) || {},
    });
  }

  function classifyOfflineIntent(msg, explicitIntent) {
    const valid = [
      "overview", "alerts", "margin_waterfall", "attribution", "today_actions",
      "top_products_customers", "inventory_expiry", "expenses", "target_progress",
      "working_capital", "safety_floor", "efficiency", "fulfillment", "weekly",
      "growth_meta_diagnosis", "help",
    ];
    if (explicitIntent && valid.indexOf(String(explicitIntent).toLowerCase()) >= 0) {
      return String(explicitIntent).toLowerCase();
    }
    const low = String(msg || "").trim().toLowerCase();
    const rules = [
      ["help", [
        ["怎么接", 5], ["接入", 4], ["workbuddy", 6], ["mcp", 6], ["cursor", 5],
        ["claude", 4], ["导入", 4], ["导表", 5], ["只读密钥", 6], ["你能做什么", 6],
        ["能干什么", 6], ["怎么用", 5], ["帮助", 4], ["使用指南", 6], ["erp", 4],
      ]],
      ["growth_meta_diagnosis", [
        ["老店停购", 10], ["不拿货", 10], ["不敢供货", 11], ["账期卡住", 10],
        ["假流失", 11], ["主动控供", 12], ["交接断档", 10], ["换人断档", 10],
        ["可卖未卖", 11], ["有货没卖动", 11], ["赊销虚假繁荣", 12], ["保现金还是放货", 11],
      ]],
      ["margin_waterfall", [
        ["毛利瀑布", 8], ["三因子", 8], ["毛利率", 6], ["毛利", 5], ["利润", 5],
        ["赚了多少", 6], ["赚钱", 4], ["价格倒挂", 6], ["倒挂", 5], ["亏钱", 5], ["亏损", 5],
      ]],
      ["alerts", [
        ["高危预警", 8], ["最要紧的风险", 9], ["经营预警", 8], ["预警雷达", 8],
        ["出血点", 7], ["掉单预警", 7], ["卖亏本", 6], ["预警", 6], ["警报", 6],
        ["报警", 5], ["高危", 5], ["异常", 4], ["风险", 4], ["隐患", 5], ["掉单", 4],
      ]],
      ["attribution", [
        ["波动归因", 8], ["营收归因", 8], ["为什么涨跌", 9], ["多卖还是少卖", 8],
        ["为什么涨", 7], ["为什么跌", 7], ["为什么降", 7], ["为什么升", 7],
        ["为什么少", 6], ["涨跌", 6], ["归因", 6], ["波动", 5], ["环比", 4],
        ["对比上月", 6], ["和上月比", 6],
      ]],
      ["today_actions", [
        ["今日要办", 8], ["今天要办", 8], ["先办哪几件", 9], ["先办什么", 8], ["要办", 7],
        ["今天干什么", 8], ["今天做什么", 8], ["今日待办", 8], ["今日决策", 7],
        ["待办", 6], ["早会", 5], ["先处理什么", 7], ["先干什么", 7], ["行动闭环", 6],
      ]],
      ["inventory_expiry", [
        ["临期清库", 8], ["快过期", 9], ["卖不完", 7], ["过期死货", 8], ["临期", 7],
        ["死货", 7], ["过期", 6], ["效期", 6], ["库存", 6], ["积压", 6],
        ["缺货", 6], ["断货", 6], ["清库", 6], ["采购", 5], ["补货", 5], ["仓库", 4],
      ]],
      ["target_progress", [
        ["销售目标", 11], ["目标达成", 11], ["达成率", 10], ["目标进度", 10],
        ["目标完成", 10], ["离目标", 10], ["完成率", 8], ["目标", 6],
      ]],
      ["working_capital", [
        ["经营资金占用", 12], ["资金占用", 11], ["占了多少钱", 10], ["占压", 9],
        ["应收账龄", 11], ["账龄", 9], ["应付账款", 10], ["应付到期", 11],
        ["应付", 8], ["预付厂家", 10], ["预付款", 9], ["90天以上", 10], ["91天", 10],
      ]],
      ["expenses", [
        ["应收账款", 8], ["客户欠款", 8], ["费用投产", 8], ["花了多少", 7], ["应收", 6],
        ["欠款", 6], ["回款", 6], ["收款", 5], ["账款", 6], ["费用", 6], ["返利", 6],
        ["roi", 6], ["投产", 5], ["结算单", 6], ["银行回单", 6],
      ]],
      ["safety_floor", [
        ["资金安全带", 9], ["主数据脏点", 9], ["数据健康", 7], ["数据体检", 7],
        ["安全带", 7], ["脏数据", 7], ["脏点", 7], ["体检", 5],
        ["对账", 5], ["挂起", 6], ["本体", 5], ["缺报表", 6],
      ]],
      ["fulfillment", [
        ["发货时效", 8], ["仓配履约", 8], ["盘点差异", 8], ["仓配", 6], ["履约", 6],
        ["发货", 6], ["签收", 6], ["时效", 6], ["盘点", 6], ["短缺", 6],
        ["缺发", 6], ["出库", 5], ["配送", 5],
      ]],
      ["efficiency", [
        ["业务员排行", 8], ["团队人效", 8], ["业务员", 7], ["人效", 7], ["销售员", 7],
        ["开单人", 7], ["团队", 5], ["员工业绩", 7], ["谁卖得最好", 7],
      ]],
      ["top_products_customers", [
        ["畅销品", 8], ["滞销品", 8], ["热销商品", 8], ["沉默门店", 8], ["流失门店", 8],
        ["机会门店", 8], ["铺货机会", 8], ["大客户", 6], ["畅销", 6], ["热销", 6],
        ["滞销", 6], ["爆品", 6], ["单品", 5], ["商品", 5], ["sku", 5],
        ["沉默", 6], ["流失", 5], ["铺货", 5], ["门店", 4], ["客户", 4],
        ["线路", 4], ["区域", 4],
      ]],
      ["weekly", [
        ["周度趋势", 8], ["周报", 7], ["每周", 6], ["近几周", 7],
        ["走势", 6], ["趋势", 5], ["本周", 5],
      ]],
      ["overview", [
        ["经营全貌", 8], ["经营总览", 8], ["生意怎么样", 7], ["卖了多少", 7],
        ["销售额", 6], ["净销售", 6], ["营收", 5], ["总览", 6],
        ["全貌", 6], ["晨报", 6], ["概况", 5], ["业绩", 5], ["总结", 4],
      ]],
    ];
    let best = "overview";
    let bestScore = 0;
    rules.forEach(function (pair) {
      let sc = 0;
      pair[1].forEach(function (kw) {
        if (low.indexOf(kw[0]) >= 0) sc += kw[1];
      });
      if (sc > bestScore) {
        bestScore = sc;
        best = pair[0];
      }
    });
    return best;
  }

  function currentDemoRole() {
    const sel = document.getElementById("sb-role-select");
    const raw = sel ? String(sel.value || "") : "";
    if (["boss", "finance", "ops", "scm"].indexOf(raw) >= 0) return raw;
    return "boss";
  }

  function syncAdvisorWithLiveAlerts(out, intent, role, bucket) {
    if (!out || out.engine_mode === "permission_denied") return out;
    const al = getOfflineAlerts(role, bucket);
    if (!al || !al.__mutated) return out;
    const sum = al.summary || {};
    const actCnt = Number(sum.active_count || 0);
    const critCnt = Number(sum.critical_count || 0);
    const fuCnt = Number(sum.follow_up_count || 0);
    const handledCnt = Number(sum.handled_count || 0);
    const impCents = sum.total_impact_cents;
    const activeList = Array.isArray(al.active_alerts) ? al.active_alerts : [];
    const canFin = role === "boss" || role === "finance";

    if (intent === "alerts") {
      out.metrics = [
        {
          label: "待处理风险",
          value: actCnt + " 项",
          sub: "其中高危 " + critCnt + " 项",
          tone: critCnt > 0 ? "bad" : (actCnt > 0 ? "warn" : "good"),
        },
        {
          label: canFin ? "涉及金额" : (impCents != null ? "涉及销售影响" : "处理优先级"),
          value: impCents != null ? fmtW(impCents) : "按单量排",
          sub: impCents != null ? fmtY(impCents) : "当前岗位按单量/件数排序",
          tone: Number(impCents || 0) > 0 ? "bad" : "neutral",
        },
        {
          label: "已派人跟进",
          value: fuCnt + " 项",
          sub: "已办完 " + handledCnt + " 项",
          tone: fuCnt > 0 ? "good" : "neutral",
        },
      ];
      if (actCnt === 0) {
        out.reply = "截至 " + (al.as_of_date || "最新截数日")
          + "，当前权限下的待处理风险都已办完（已办完 " + handledCnt + " 项）。";
        out.bullets = [];
        out.doc_refs = [];
      } else {
        const cats = (al.categories || [])
          .filter(function (c) { return Number(c.count || 0) > 0; })
          .map(function (c) { return c.label + " " + c.count + " 项"; });
        const impPart = impCents != null && Number(impCents) > 0
          ? " 合计涉及金额约 " + fmtY(impCents) + "。"
          : "";
        out.reply = "截至 " + (al.as_of_date || "最新截数日")
          + "，共查到 " + actCnt + " 项待处理风险（其中高危 " + critCnt + " 项"
          + (handledCnt > 0 ? "，已办完 " + handledCnt + " 项" : "")
          + "）。" + impPart + " 主要是：" + (cats.join("、") || "见下方明细") + "。";
        out.bullets = activeList.slice(0, 5).map(function (item) {
          const sevZh = item.severity === "critical" ? "高危" : "关注";
          const amtTxt = item.impact_cents != null
            ? "（涉及 " + fmtY(item.impact_cents) + "）"
            : "";
          return "[" + sevZh + "·" + (item.category_label || item.category || "风险") + "] "
            + (item.title || "") + amtTxt + " — 建议：" + (item.suggested_action || "");
        });
        const refs = [];
        const seen = {};
        activeList.forEach(function (item) {
          if (refs.length >= 4) return;
          const dUrl = String(item.detail_url || "");
          const m = /doc_ref=([^&]+)/.exec(dUrl);
          if (!m) return;
          const ref = decodeURIComponent(m[1]);
          if (seen[ref]) return;
          seen[ref] = true;
          refs.push({
            label: String(item.doc_no || ref.split(":").pop() || ref),
            doc_ref: ref,
            doc_type: ref.indexOf("return:") === 0 ? "return" : "sales_order",
          });
        });
        out.doc_refs = refs;
      }
    } else if (intent === "overview") {
      if (Array.isArray(out.metrics)) {
        out.metrics.forEach(function (m) {
          const lbl = m ? String(m.label || "") : "";
          if (lbl.indexOf("预警") >= 0 || lbl.indexOf("风险") >= 0) {
            m.value = actCnt + " 项";
            m.sub = "高危 " + critCnt + " 项";
            m.tone = critCnt > 0 ? "bad" : (actCnt > 0 ? "warn" : "good");
          }
        });
      }
      if (typeof out.reply === "string") {
        const repClause = actCnt > 0
          ? "另外查到 " + actCnt + " 项待处理风险"
            + "（其中高危 " + critCnt + " 项），建议先看。"
          : "当前权限下的待处理风险都已办完。";
        out.reply = out.reply.replace(
          /(?:同时预警雷达识别到|另外查到)\\s*\\d+\\s*项待处理(?:事项|风险)（其中高危\\s*\\d+\\s*项），建议(?:优先核查|先看)。/,
          repClause
        );
      }
    }
    return out;
  }

  function handleOfflineAdvisorChat(bodyObj, qs) {
    const msg = String((bodyObj && bodyObj.message) || "").trim();
    const rawRole = String((bodyObj && bodyObj.demo_role_focus) || currentDemoRole());
    const role = Object.prototype.hasOwnProperty.call(OFFLINE_ADVISOR, rawRole) ? rawRole : "boss";
    const bucket = resolvePeriodBucket(qs);
    const intent = classifyOfflineIntent(msg, bodyObj && bodyObj.intent);

    const roleMap = OFFLINE_ADVISOR[role] || OFFLINE_ADVISOR.boss || {};
    const bucketMap = roleMap[bucket] || roleMap.default || {};
    const entry = bucketMap[intent] || bucketMap.overview;
    if (entry) {
      const cloned = JSON.parse(JSON.stringify(entry));
      cloned.reply = "【离线样例】按预设范围回放，未按提问实时查账或检索原文。"
        + (cloned.reply || "");
      return jsonResp(syncAdvisorWithLiveAlerts(cloned, intent, role, bucket));
    }
    return jsonResp({ detail: "离线演示快照缺少对应视角数据" }, 404);
  }

  global.fetch = function (input, init) {
    const rawUrl = typeof input === "string"
      ? input
      : (input && input.url ? input.url : "");
    const method = String((init && init.method) || "GET").toUpperCase();
    let parsed;
    try {
      parsed = new URL(rawUrl, "http://offline.local");
    } catch (_e) {
      return jsonResp({ detail: "离线演示模式不支持该请求" }, 400);
    }
    const path = parsed.pathname;
    const qs = parsed.searchParams;

    if (method === "POST" && path === "/api/workbench/advisor/chat") {
      let bodyObj = {};
      try { bodyObj = JSON.parse((init && init.body) || "{}"); } catch (_e) {}
      return handleOfflineAdvisorChat(bodyObj, qs);
    }

    if (method === "POST" && path === "/api/workbench/alerts/action") {
      let bodyObj = {};
      try { bodyObj = JSON.parse((init && init.body) || "{}"); } catch (_e) {}
      return handleAlertAction(bodyObj);
    }

    if (
      method === "POST" &&
      (path === "/api/workbench/distill-context-config" ||
        path === "/api/workbench/distill-visit-cards/feedback" ||
        path === "/api/workbench/target-profit/plans" ||
        path === "/api/workbench/target-profit/rep-goals" ||
        path === "/api/workbench/target-profit/decisions")
    ) {
      return jsonResp({ detail: "离线演示模式仅支持只读体验，本机部署后可保存修改" }, 403);
    }

    if (path === "/api/workbench/alerts") {
      const reqRole = String(qs.get("demo_role_focus") || currentDemoRole());
      const bucket = resolvePeriodBucket(qs);
      return jsonResp(getOfflineAlerts(reqRole, bucket));
    }

    if (path === "/api/v2/today-actions") {
      const reqRole = String(qs.get("demo_role_focus") || currentDemoRole());
      const roleTodos = Object.prototype.hasOwnProperty.call(OFFLINE_V2_TODOS_BY_ROLE, reqRole)
        ? OFFLINE_V2_TODOS_BY_ROLE[reqRole]
        : (OFFLINE_V2.today_actions || { items: [] });
      return jsonResp(roleTodos);
    }

    if (path === "/api/workbench/distill-visit-cards") {
      const vc = OFFLINE_DISTILL_VISIT_CARDS || {};
      const meta = vc.meta || {
        as_of_date: vc.as_of_date || "",
        availability: { status: "ready", missing_tables: [], unlock_hint: "" },
        stores: [],
      };
      const byId = vc.stores_by_id || {};
      const cid = qs.get("customer_id");
      if (cid != null && cid !== "") {
        const one = Object.prototype.hasOwnProperty.call(byId, cid) ? byId[cid] : null;
        return jsonResp(Object.assign({}, meta, {
          customer_id: Number(cid) || null,
          stores: one ? [one] : [],
        }));
      }
      const order = Array.isArray(vc.store_order) ? vc.store_order : Object.keys(byId);
      const stores = order.map(function (k) { return byId[k]; }).filter(Boolean);
      return jsonResp(Object.assign({}, meta, { customer_id: null, stores: stores }));
    }

    if (path === "/api/workbench/detail-link") {
      const ref = qs.get("doc_ref") || "";
      return jsonResp({
        doc_ref: ref,
        detail_url: "/d?offline_ref=" + encodeURIComponent(ref),
      });
    }

    if (path === "/d") {
      const ref = qs.get("offline_ref") || "";
      if (OFFLINE_RECEIPTS[ref]) return jsonResp(OFFLINE_RECEIPTS[ref]);
      return jsonResp({
        doc: ref || "sales_order:DEMO-001",
        source: "脱敏可视化演示版",
        detail: {
          doc_no: ref.split(":").pop() || "DEMO-001",
          note: "脱敏演示样单（离线预览）",
        },
      });
    }

    const reqRole = String(qs.get("demo_role_focus") || currentDemoRole());
    if (
      (reqRole === "ops" || reqRole === "scm") &&
      (path === "/api/workbench/finance" || path === "/api/workbench/expenses-roi")
    ) {
      return jsonResp({ detail: "当前演示岗位无权查看该模块" }, 403);
    }
    if (reqRole === "sales" && path === "/api/workbench/distill-insights") {
      return jsonResp({ detail: "业务员角色禁止访问商圈与卖进" }, 403);
    }

    function materializeRolePayload(val, reqRole, getRef) {
      let obj = val;
      if (val && typeof val === "object" && typeof val.__ref__ === "string") {
        obj = getRef(val.__ref__);
      }
      if (!obj || typeof obj !== "object") return obj;
      const cloned = Object.assign({}, obj);
      if (obj.meta && typeof obj.meta === "object" && "role" in obj.meta) {
        cloned.meta = Object.assign({}, obj.meta, { role: reqRole });
      }
      if (obj.data && typeof obj.data === "object" && "role" in obj.data) {
        cloned.data = Object.assign({}, obj.data, { role: reqRole });
      }
      return cloned;
    }

    const bucket = resolvePeriodBucket(qs);
    const wm = String(qs.get("window_mode") || "");
    const brandPrefix = "/api/workbench/target-profit/brands/";
    if (path.indexOf(brandPrefix) === 0) {
      let brandKey = path.slice(brandPrefix.length);
      try { brandKey = decodeURIComponent(brandKey); } catch (_e) {}
      const pickBrand = function (roleKey, modeKey) {
        const rm = OFFLINE_TP_BRANDS[roleKey] || {};
        const mm = rm[modeKey] || {};
        return Object.prototype.hasOwnProperty.call(mm, brandKey) ? mm[brandKey] : null;
      };
      const rawBr =
        pickBrand(reqRole, wm) ||
        pickBrand(reqRole, "") ||
        (reqRole === "boss" ? pickBrand("boss", "") : null);
      if (rawBr) {
        const brPayload = materializeRolePayload(rawBr, reqRole, function (refRole) {
          return pickBrand(refRole, wm) || pickBrand(refRole, "");
        });
        if (brPayload) return jsonResp(brPayload);
      }
      return jsonResp({ detail: "离线演示快照缺少对应品牌明细" }, 404);
    }

    if (path === "/api/workbench/target-profit" && wm) {
      const rm = OFFLINE_TP_MODES[reqRole] || {};
      const bm = rm[bucket] || {};
      if (Object.prototype.hasOwnProperty.call(bm, wm)) {
        const tpModePayload = materializeRolePayload(bm[wm], reqRole, function (refRole) {
          const rrm = OFFLINE_TP_MODES[refRole] || {};
          const rbm = rrm[bucket] || {};
          return Object.prototype.hasOwnProperty.call(rbm, wm) ? rbm[wm] : null;
        });
        if (tpModePayload) return jsonResp(tpModePayload);
      }
    }

    const resolveEndpoint = function (roleKey) {
      const rMap = OFFLINE_ROLE_API[roleKey] || null;
      const rBucket = rMap && rMap[bucket] ? rMap[bucket] : null;
      if (rBucket && Object.prototype.hasOwnProperty.call(rBucket, path)) {
        return rBucket[path];
      }
      const pMap = bucket !== "default" ? OFFLINE_PERIODS[bucket] : null;
      if (pMap && Object.prototype.hasOwnProperty.call(pMap, path)) {
        return pMap[path];
      }
      const rDef = rMap && rMap.default ? rMap.default : null;
      if (rDef && Object.prototype.hasOwnProperty.call(rDef, path)) {
        return rDef[path];
      }
      if (Object.prototype.hasOwnProperty.call(OFFLINE_API, path)) {
        return OFFLINE_API[path];
      }
      return null;
    };

    const rawHit = resolveEndpoint(reqRole);
    if (rawHit !== null) {
      return jsonResp(materializeRolePayload(rawHit, reqRole, resolveEndpoint));
    }

    return jsonResp({ detail: "离线演示模式未启用后台接口：" + path }, 200);
  };

  function fmtY(cents) {
    if (cents == null || Number.isNaN(Number(cents))) return "待核";
    const num = Number(cents) / 100;
    const sign = num < 0 ? "-" : "";
    return sign + "¥" + Math.abs(num).toLocaleString("zh-CN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function fmtW(cents) {
    if (cents == null || Number.isNaN(Number(cents))) return "待核";
    const num = Number(cents) / 100;
    if (Math.abs(num) >= 10000) {
      const sign = num < 0 ? "-" : "";
      const absWan = Math.round((Math.abs(num) / 10000) * 100 + Number.EPSILON) / 100;
      return sign + absWan.toFixed(2) + "万";
    }
    return fmtY(cents);
  }

  function esc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function openOfflineDrawer(title, html) {
    const drawer = document.getElementById("ck-drawer");
    const tEl = document.getElementById("drawer-title");
    const bEl = document.getElementById("drawer-body");
    if (!drawer || !tEl || !bEl) return;
    tEl.textContent = title;
    bEl.innerHTML = html;
    drawer.classList.remove("hidden");
    drawer.setAttribute("aria-hidden", "false");
  }

  function renderV2SummaryHtml() {
    const role = currentDemoRole();
    const canFin = role === "boss" || role === "finance";
    const canScmCost = role === "boss" || role === "finance" || role === "scm";
    const ta = (Object.prototype.hasOwnProperty.call(OFFLINE_V2_TODOS_BY_ROLE, role)
      ? OFFLINE_V2_TODOS_BY_ROLE[role]
      : OFFLINE_V2.today_actions) || {};
    const wf = OFFLINE_V2.waterfall || {};
    const inv = OFFLINE_V2.inversion || {};
    const exp = OFFLINE_V2.expiry || {};
    const sf = OFFLINE_V2.safety_floor || {};
    const items = ta.items || [];
    const vLevelZh = {
      A_direct_erp_doc: "A级 · ERP原单直证",
      B_indirect_observation: "B级 · 经营间接佐证",
      C_owner_report: "C级 · 经办人回执核验",
    };
    const cardsHtml = items.map(function (it) {
      const vl = vLevelZh[it.verification_level] || "待核验";
      const ttl = esc(it.card_id || "") + " · " + esc(it.title || it.signal_title || "经营待办");
      const amtLine = canFin && it.amount_cents != null
        ? ' ｜ 核算影响：<b title="' + esc(fmtY(it.amount_cents)) + '">'
          + esc(fmtW(it.amount_cents)) + '</b>'
        : "";
      return '<div class="card" style="margin-bottom:10px;border-left:4px solid var(--red)">'
        + '<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap">'
        + '<b>' + ttl + '</b>'
        + '<span class="pill p-r">' + esc(vl) + '</span></div>'
        + '<p style="margin:6px 0;color:var(--sub);font-size:13px">'
        + esc(it.detail || it.signal_detail || "") + '</p>'
        + '<div class="sub">截止日期：' + esc(it.due_date || "—") + amtLine + '</div></div>';
    }).join("") || '<p class="sub">暂无待办</p>';

    function miniKpi(tone, titleTxt, valCents, valCls) {
      return '<div class="kpi ' + tone + '">'
        + '<div class="kpi-top"><div class="lbl"><span class="kpi-dot"></span>'
        + esc(titleTxt) + '</div></div>'
        + '<div class="val ' + (valCls || "") + '" title="' + esc(fmtY(valCents)) + '">'
        + esc(fmtW(valCents)) + '</div></div>';
    }

    const wfBase = String(wf.baseline_period || "2026-08");
    const wfCur = String(wf.current_period || "2026-09");
    const shortMonth = function (raw) {
      const m = /^(\\d{4})-(\\d{2})/.exec(String(raw || ""));
      return m ? Number(m[2]) + "月" : String(raw || "");
    };
    const wfBaseShort = shortMonth(wfBase);
    const wfCurMonth = shortMonth(wfCur);
    const wfRangeLabel = esc(wfBase) + ' → ' + esc(wfCur);
    const wfCurLabel = "本期毛利（" + wfCurMonth + "）";
    const finSection = canFin
      ? '<h4 style="margin:16px 0 8px">2. 三因子毛利瀑布（自然月 ' + wfRangeLabel + '）</h4>'
        + '<div class="grid g2" style="margin-bottom:10px">'
        + miniKpi("b", "基期毛利（" + wfBaseShort + "）", wf.baseline_gross_margin_cents, "")
        + miniKpi("b", wfCurLabel, wf.current_gross_margin_cents, "")
        + miniKpi("g", "销量规模因子", wf.scale_effect_cents, "pos")
        + miniKpi("b", "结构变动因子", wf.mix_effect_cents, "")
        + miniKpi("r", "毛利率变动因子", wf.margin_rate_effect_cents, "neg")
        + '</div>'
        + '<div class="card"><p style="line-height:1.85;font-size:13px;color:var(--ink)">'
        + '• <b>' + esc(wfCurMonth.replace("月", " 月")) + '价格倒挂扫描</b>：检出 <b>'
        + esc(inv.l1_inverted_count || 0)
        + '</b> 条成交价低于进价的订单行，累计直接倒挂亏损 <b class="neg">'
        + esc(fmtY(inv.l1_total_loss_cents)) + '</b>。<br>'
        + '• <b>短保临期库存</b>：在库临期批次 <b>'
        + esc((exp.sellable_near_expiry || []).length)
        + '</b> 批，涉及账面成本 <b>' + esc(fmtW(exp.total_known_book_cost_cents)) + '</b>。<br>'
        + '• <b>6 项资金安全带体检</b>：共触发 <b>' + esc(sf.total_alerts || 0)
        + '</b> 条风险检查记录（高危 ' + esc(sf.critical_count || 0) + ' 条）。'
        + '</p></div>'
      : '<div class="card" style="margin-top:12px"><p style="line-height:1.85;font-size:13px">'
        + '当前演示岗位视角已按权限隐藏毛利瀑布与倒挂亏损金额；'
        + (canScmCost
          ? '在库临期批次 <b>' + esc((exp.sellable_near_expiry || []).length)
            + '</b> 批，涉及账面成本 <b>' + esc(fmtW(exp.total_known_book_cost_cents)) + '</b>。'
          : '在库临期批次 <b>' + esc((exp.sellable_near_expiry || []).length) + '</b> 批。')
        + ' 如需查看完整毛利拆解，请切回「老板全局 / 财务主管」。</p></div>';

    return '<div class="verdict grn"><div class="verdict-body">'
      + '<div class="lb">V2 业财闭环离线预览</div>'
      + '<div class="tx">以下为同一套去公司名演示库实时核算出的'
      + '今日要办与风险体检快照（按当前演示岗位自动执行权限隔离）。</div></div></div>'
      + '<h4 style="margin:14px 0 8px">1. 今日要办清单（' + items.length + ' 项待决策）</h4>'
      + cardsHtml
      + finSection;
  }

  function renderInstallTipHtml() {
    return '<div class="verdict"><div class="verdict-body">'
      + '<div class="lb">离线零依赖独立演示版 · UI 2.0</div>'
      + '<div class="tx">当前打开的是纯离线单文件演示版（零公司名、零外网 CDN、无需服务器），'
      + '全部 12 个视角（含「目标与毛利」「商圈与卖进」与「一店三卡」）、多时间窗口、深浅主题、'
      + '预警处置、岗位视角隔离与中文电子小票均可自由体验。</div>'
      + '</div></div>'
      + '<div class="card" style="line-height:1.85;font-size:13px">'
      + '<h4 style="margin-bottom:8px;color:var(--brand2)">'
      + '如何用 WorkBuddy / Qoder 部署到自己电脑</h4>'
      + '<p>无需手动配置环境或提前找文件。打开 <b>WorkBuddy</b> 或 <b>Qoder</b>，'
      + '按下面 3 步就能启动并启用多员工分权与手机扫码：</p>'
      + '<ol style="padding-left:20px;margin-top:8px">'
      + '<li>把下面任一官方网址发给 AI（国内网络推荐高速入口）：<br>'
      + '• 国内高速入口：<a href="https://xinjingxiao.com/zhuoke/" target="_blank" '
      + 'rel="noopener noreferrer"><code>https://xinjingxiao.com/zhuoke/</code></a><br>'
      + '• GitHub 仓库：<a href="https://github.com/shangmao-bot/shangmao-bot" '
      + 'target="_blank" rel="noopener noreferrer">'
      + '<code>https://github.com/shangmao-bot/shangmao-bot</code></a><br>'
      + '• 自动部署说明：<a href="https://xinjingxiao.com/zhuoke/latest/guide-zh.md" '
      + 'target="_blank" rel="noopener noreferrer">'
      + '<code>https://xinjingxiao.com/zhuoke/latest/guide-zh.md</code></a>'
      + '</li>'
      + '<li>对 AI 说：「请打开这个网址，按说明把啄客AI 部署到我的电脑上并启动」；</li>'
      + '<li>部署完成后，直接告诉 AI 你公司正在用什么系统或要导入哪些表格，'
      + '让 AI 引导你按只读方式完成接入。</li>'
      + '</ol>'
      + '<div class="rc-note-box" style="margin-top:12px"><b>权限说明：</b>'
      + '离线演示左下角可切换「老板 / 运营 / 财务 / 仓配」岗位焦点体验；'
      + '正式部署后，员工分权与进价屏蔽由底层 PostgreSQL 行级安全（FORCE RLS）强制执行。'
      + '</div></div>';
  }

  document.addEventListener("DOMContentLoaded", function () {
    const syncStaticUi = function () {
      document.querySelectorAll('img[src^="/static/brand/"]').forEach(function (img) {
        const raw = img.getAttribute("src") || "";
        if (Object.prototype.hasOwnProperty.call(BRAND_URIS, raw)) {
          img.src = BRAND_URIS[raw];
        }
      });
    };
    syncStaticUi();
    const obs = new MutationObserver(syncStaticUi);
    obs.observe(document.body, { childList: true, subtree: true });

    const demoBtn = document.getElementById("btn-tb-demo");
    if (demoBtn) {
      demoBtn.classList.remove("hidden");
      demoBtn.addEventListener("click", function () {
        openOfflineDrawer("离线演示说明 · 用 WorkBuddy / Qoder 部署", renderInstallTipHtml());
      });
    }

    document.addEventListener("click", function (ev) {
      const sel = "a[href], button#btn-mobile-qr";
      const link = ev.target && ev.target.closest ? ev.target.closest(sel) : null;
      if (!link) return;
      if (link.id === "btn-mobile-qr") {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        openOfflineDrawer("部署与手机扫码说明", renderInstallTipHtml());
        return;
      }
      const href = link.getAttribute("href") || "";
      if (href.startsWith("http://") || href.startsWith("https://")) return;
      if (href.includes("/v2")) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        openOfflineDrawer("今日要办与业财核验（V2 离线演示）", renderV2SummaryHtml());
      } else if (
        href.includes("/m") ||
        href === "/" ||
        href.startsWith("/?") ||
        href.includes("/login") ||
        href.includes("/radar")
      ) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        openOfflineDrawer("离线演示说明 · 用 WorkBuddy / Qoder 部署", renderInstallTipHtml());
      } else if (href.includes("/cockpit")) {
        ev.preventDefault();
        const ovBtn = document.querySelector('#ck-nav button[data-tab="overview"]');
        if (ovBtn) ovBtn.click();
      }
    }, true);
  });
})(window);
"""


def _build_offline_shim_js(
    *,
    api_snapshots: dict[str, Any],
    period_snapshots: dict[str, Any],
    receipts: dict[str, Any],
    v2_bundle: dict[str, Any],
    alerts_by_role: dict[str, Any],
    v2_todos_by_role: dict[str, Any],
    role_api_snapshots: dict[str, Any],
    distill_visit_cards: dict[str, Any],
    tp_modes: dict[str, Any],
    tp_brands: dict[str, Any],
    advisor_matrix: dict[str, Any],
    logo_data_uri: str,
    avatar_data_uri: str,
    brand_uris: dict[str, str],
) -> str:
    return (
        _SHIM_TEMPLATE.replace("__SNAPSHOTS_JSON__", _safe_json_for_script(api_snapshots))
        .replace("__PERIODS_JSON__", _safe_json_for_script(period_snapshots))
        .replace("__RECEIPTS_JSON__", _safe_json_for_script(receipts))
        .replace("__V2_JSON__", _safe_json_for_script(v2_bundle))
        .replace("__ALERTS_BY_ROLE_JSON__", _safe_json_for_script(alerts_by_role))
        .replace("__V2_TODOS_BY_ROLE_JSON__", _safe_json_for_script(v2_todos_by_role))
        .replace("__ROLE_API_JSON__", _safe_json_for_script(role_api_snapshots))
        .replace("__DISTILL_VISIT_CARDS_JSON__", _safe_json_for_script(distill_visit_cards))
        .replace("__TP_MODES_JSON__", _safe_json_for_script(tp_modes))
        .replace("__TP_BRANDS_JSON__", _safe_json_for_script(tp_brands))
        .replace("__ADVISOR_JSON__", _safe_json_for_script(advisor_matrix))
        .replace("__LOGO_JSON__", json.dumps(logo_data_uri))
        .replace("__AVATAR_JSON__", json.dumps(avatar_data_uri))
        .replace("__BRAND_URIS_JSON__", _safe_json_for_script(brand_uris))
    )


def _enable_offline_alert_actions(payload: dict[str, Any]) -> None:
    if isinstance(payload, dict) and "active_alerts" in payload:
        payload["can_action"] = True


def _normalize_role_for_dedup(obj: Any) -> Any:
    """比较跨岗位载荷时仅归一化顶层 meta.role 与 data.role，避免无意义整表复制。"""
    if not isinstance(obj, dict):
        return obj
    out = dict(obj)
    meta = out.get("meta")
    if isinstance(meta, dict) and "role" in meta:
        m2 = dict(meta)
        m2["role"] = "__ROLE__"
        out["meta"] = m2
    data = out.get("data")
    if isinstance(data, dict) and "role" in data:
        d2 = dict(data)
        d2["role"] = "__ROLE__"
        out["data"] = d2
    return out


def export_standalone_demo_html(output_path: Path) -> dict[str, Any]:
    """从当前演示库抓取全量真实数据并生成单文件离线交互演示 HTML（UI 2.0）。"""
    os.environ["SMB_DEMO_MODE"] = "1"
    os.environ.setdefault("SMB_LINK_SECRET", "standalone-demo-export-secret-0123456789")

    with Session(owner_engine()) as session, session.begin():
        seed_demo(session)

    app = create_app()
    api_snapshots: dict[str, Any] = {}
    period_snapshots: dict[str, Any] = {}
    alerts_by_role: dict[str, dict[str, Any]] = {}
    v2_todos_by_role: dict[str, Any] = {}
    role_api_snapshots: dict[str, dict[str, dict[str, Any]]] = {}
    distill_visit_cards: dict[str, Any] = {}
    tp_modes: dict[str, dict[str, dict[str, Any]]] = {}
    tp_brands: dict[str, dict[str, dict[str, Any]]] = {}
    advisor_matrix: dict[str, dict[str, dict[str, Any]]] = {}
    doc_refs: set[str] = {"sales_order:DEMO-001"}

    cockpit_endpoints = [
        "/api/auth/me",
        "/api/workbench/bootstrap",
        "/api/workbench/overview",
        "/api/workbench/target-profit",
        "/api/workbench/alerts",
        "/api/workbench/weekly",
        "/api/workbench/operations",
        "/api/workbench/products",
        "/api/workbench/distill-insights",
        "/api/workbench/efficiency",
        "/api/workbench/finance",
        "/api/workbench/procurement",
        "/api/workbench/fulfillment",
        "/api/workbench/expenses-roi",
        "/api/workbench/data-ontology",
        "/api/workbench/ontology/discover",
        "/api/workbench/modules",
        "/api/workbench/attribution",
    ]

    period_aware_endpoints = [
        "/api/workbench/overview",
        "/api/workbench/target-profit",
        "/api/workbench/alerts",
        "/api/workbench/weekly",
        "/api/workbench/operations",
        "/api/workbench/products",
        "/api/workbench/distill-insights",
        "/api/workbench/efficiency",
        "/api/workbench/finance",
        "/api/workbench/procurement",
        "/api/workbench/fulfillment",
        "/api/workbench/expenses-roi",
        "/api/workbench/attribution",
    ]

    role_aware_endpoints = [
        "/api/workbench/overview",
        "/api/workbench/target-profit",
        "/api/workbench/weekly",
        "/api/workbench/operations",
        "/api/workbench/products",
        "/api/workbench/distill-insights",
        "/api/workbench/efficiency",
        "/api/workbench/data-ontology",
        "/api/workbench/procurement",
        "/api/workbench/fulfillment",
        "/api/workbench/attribution",
    ]

    tp_window_modes: tuple[str, ...] = ("mtd", "7d", "3d", "1d")

    receipts: dict[str, Any] = {}
    v2_bundle: dict[str, Any] = {}

    with TestClient(app, base_url="http://127.0.0.1") as client:
        for ep in cockpit_endpoints:
            resp = client.get(f"{ep}?demo=1")
            if resp.status_code != 200:
                raise RuntimeError(f"导出演示数据失败：{ep} 返回 {resp.status_code}")
            payload = resp.json()
            if ep == "/api/workbench/alerts":
                _enable_offline_alert_actions(payload)
            api_snapshots[ep] = payload
            _collect_doc_refs(payload, doc_refs)

        # 抓取近30天 / 近90天 / 全部区间三套真实 SQL 快照，支撑顶栏快捷时间胶囊真实切换
        boot_data = api_snapshots.get("/api/workbench/bootstrap") or {}
        boot_cov = boot_data.get("coverage_summary") or {}
        date_range = boot_cov.get("date_range") or []
        period_meta: dict[str, str] = {}
        period_queries: list[tuple[str, str]] = [("30d", "preset=30d&demo=1")]
        if isinstance(date_range, list) and len(date_range) == 2:
            d0 = date.fromisoformat(str(date_range[0]))
            d1 = date.fromisoformat(str(date_range[1]))
            end_excl = (d1 + timedelta(days=1)).isoformat()
            p90_start = (d1 - timedelta(days=89)).isoformat()
            period_meta = {
                "all_start": d0.isoformat(),
                "all_end": end_excl,
                "p90_start": p90_start,
                "p90_end": end_excl,
            }
            q90 = f"period_start={p90_start}&period_end={end_excl}&demo=1"
            qall = f"period_start={d0.isoformat()}&period_end={end_excl}&demo=1"
            period_queries.append(("90d", q90))
            period_queries.append(("all", qall))

        period_snapshots["__meta"] = period_meta
        for bucket_key, qstr in period_queries:
            bucket_map: dict[str, Any] = {}
            for ep in period_aware_endpoints:
                r = client.get(f"{ep}?{qstr}")
                if r.status_code == 200:
                    pl = r.json()
                    if ep == "/api/workbench/alerts":
                        _enable_offline_alert_actions(pl)
                    bucket_map[ep] = pl
                    _collect_doc_refs(pl, doc_refs)
            period_snapshots[bucket_key] = bucket_map

        # 单源真相：按「4岗位 × 4时间区间」抓取角色隔离视图、预警雷达、今日要办与 16 意图参谋矩阵
        all_advisor_buckets: list[tuple[str, str]] = [("default", "demo=1"), *period_queries]
        boss_tp_default = api_snapshots.get("/api/workbench/target-profit") or {}
        tp_brand_keys = [
            str(b["brand_key"])
            for b in ((boss_tp_default.get("data") or {}).get("brands") or [])
            if isinstance(b, dict) and b.get("brand_key")
        ]
        # 一店三卡与演示账期尾日对齐（不晚于上海业务今天），避免跨月展示陈旧停购天数
        vc_as_of = shanghai_today()
        if isinstance(date_range, list) and len(date_range) == 2:
            vc_as_of = min(date.fromisoformat(str(date_range[1])), vc_as_of)
        r_vc = client.get(
            f"/api/workbench/distill-visit-cards?demo=1&as_of_date={vc_as_of.isoformat()}"
        )
        if r_vc.status_code != 200:
            raise RuntimeError(f"导出一店三卡失败：HTTP {r_vc.status_code}")
        vc_raw = r_vc.json()
        vc_leaks = contains_sensitive_sales_keys(vc_raw)
        if vc_leaks:
            raise RuntimeError(f"离线一店三卡存在敏感键泄露：{vc_leaks[:5]}")
        stores_by_id: dict[str, dict[str, Any]] = {}
        store_order: list[str] = []
        for st in vc_raw.get("stores") or []:
            if isinstance(st, dict) and st.get("customer_id") is not None:
                cid_s = str(st["customer_id"])
                stores_by_id[cid_s] = st
                store_order.append(cid_s)
        vc_meta = {k: v for k, v in vc_raw.items() if k not in {"stores", "customer_id"}}
        distill_visit_cards = {
            "as_of_date": str(vc_raw.get("as_of_date") or vc_as_of.isoformat()),
            "meta": vc_meta,
            "store_order": store_order,
            "stores_by_id": stores_by_id,
        }

        role_norm_cache: dict[tuple[str, str], dict[str, Any]] = {}
        tp_mode_norm_cache: dict[tuple[str, str], dict[str, Any]] = {}
        tp_brand_norm_cache: dict[tuple[str, str], dict[str, Any]] = {}
        for role_key in _DEMO_ADVISOR_ROLES:
            role_alert_buckets: dict[str, Any] = {}
            role_buckets: dict[str, dict[str, Any]] = {}
            role_api_buckets: dict[str, dict[str, Any]] = {}
            role_tp_mode_buckets: dict[str, dict[str, Any]] = {}
            role_tp_brand_modes: dict[str, dict[str, Any]] = {}
            r_ta = client.get(f"/api/v2/today-actions?demo=1&demo_role_focus={role_key}")
            if r_ta.status_code == 200:
                v2_todos_by_role[role_key] = r_ta.json()
            for bucket_key, qstr in all_advisor_buckets:
                if role_key != "boss":
                    bucket_diffs: dict[str, Any] = {}
                    for ep in role_aware_endpoints:
                        if ep == "/api/workbench/data-ontology" and bucket_key != "default":
                            continue
                        boss_ref = (
                            api_snapshots.get(ep)
                            if bucket_key == "default"
                            else (period_snapshots.get(bucket_key) or {}).get(ep)
                        )
                        r_ep = client.get(f"{ep}?{qstr}&demo_role_focus={role_key}")
                        if r_ep.status_code != 200:
                            raise RuntimeError(
                                f"导出岗位隔离视图失败：role={role_key} bucket={bucket_key} "
                                f"ep={ep} -> HTTP {r_ep.status_code}"
                            )
                        ep_pl = r_ep.json()
                        ep_leaks = contains_sensitive_keys(ep_pl, role_key)
                        if ep_leaks:
                            raise RuntimeError(
                                f"离线岗位快照敏感键泄露：role={role_key} bucket={bucket_key} "
                                f"ep={ep} -> {ep_leaks[:5]}"
                            )
                        ep_norm = _normalize_role_for_dedup(ep_pl)
                        if ep_norm == _normalize_role_for_dedup(boss_ref):
                            bucket_diffs[ep] = {"__ref__": "boss"}
                        else:
                            seen_refs = role_norm_cache.setdefault((bucket_key, ep), {})
                            ep_sig = json.dumps(ep_norm, ensure_ascii=False, sort_keys=True)
                            if ep_sig in seen_refs:
                                bucket_diffs[ep] = {"__ref__": seen_refs[ep_sig]}
                            else:
                                seen_refs[ep_sig] = role_key
                                bucket_diffs[ep] = ep_pl
                                _collect_doc_refs(ep_pl, doc_refs)
                    if bucket_diffs:
                        role_api_buckets[bucket_key] = bucket_diffs

                base_tp_ref = (
                    api_snapshots.get("/api/workbench/target-profit")
                    if bucket_key == "default"
                    else (period_snapshots.get(bucket_key) or {}).get(
                        "/api/workbench/target-profit"
                    )
                )
                role_tp_entry = (role_api_buckets.get(bucket_key) or {}).get(
                    "/api/workbench/target-profit"
                )
                if isinstance(role_tp_entry, dict) and "__ref__" in role_tp_entry:
                    role_tp_ref = base_tp_ref if role_tp_entry["__ref__"] == "boss" else None
                else:
                    role_tp_ref = role_tp_entry or base_tp_ref
                role_tp_norm = _normalize_role_for_dedup(role_tp_ref)
                mode_map: dict[str, Any] = {}
                for wm in tp_window_modes:
                    r_tm = client.get(
                        f"/api/workbench/target-profit?{qstr}&demo_role_focus={role_key}"
                        f"&window_mode={wm}"
                    )
                    if r_tm.status_code != 200:
                        continue
                    tm_pl = r_tm.json()
                    tm_leaks = contains_sensitive_keys(tm_pl, role_key)
                    if tm_leaks:
                        raise RuntimeError(
                            f"离线目标短窗敏感键泄露：role={role_key} bucket={bucket_key} "
                            f"mode={wm} -> {tm_leaks[:5]}"
                        )
                    tm_norm = _normalize_role_for_dedup(tm_pl)
                    if role_tp_norm is None or tm_norm != role_tp_norm:
                        seen_tm = tp_mode_norm_cache.setdefault((bucket_key, wm), {})
                        tm_sig = json.dumps(tm_norm, ensure_ascii=False, sort_keys=True)
                        if tm_sig in seen_tm:
                            mode_map[wm] = {"__ref__": seen_tm[tm_sig]}
                        else:
                            seen_tm[tm_sig] = role_key
                            mode_map[wm] = tm_pl
                if mode_map:
                    role_tp_mode_buckets[bucket_key] = mode_map

                r_al = client.get(f"/api/workbench/alerts?{qstr}&demo_role_focus={role_key}")
                if r_al.status_code == 200:
                    al_pl = r_al.json()
                    _enable_offline_alert_actions(al_pl)
                    role_alert_buckets[bucket_key] = al_pl
                    _collect_doc_refs(al_pl, doc_refs)
                intent_map: dict[str, Any] = {}
                for intent_key, prompt_text in _DEMO_ADVISOR_INTENTS:
                    reset_advisor_rate_limits()
                    r = client.post(
                        f"/api/workbench/advisor/chat?{qstr}",
                        json={
                            "message": prompt_text,
                            "intent": intent_key,
                            "demo_role_focus": role_key,
                            "allow_llm_polish": False,
                        },
                        headers={"X-SMB-CSRF": "1"},
                    )
                    if r.status_code != 200:
                        raise RuntimeError(
                            f"导出参谋矩阵失败：role={role_key} bucket={bucket_key} "
                            f"intent={intent_key} -> HTTP {r.status_code}"
                        )
                    ans = r.json()
                    if ans.get("engine_mode") != "permission_denied":
                        ans["engine_mode"] = "offline_demo"
                    # 公开离线演示版严禁暴露内部方法论卡片与判断依据原文
                    ans["judgment_context"] = []
                    ans["role_stance"] = ""
                    intent_map[intent_key] = ans
                    _collect_doc_refs(ans, doc_refs)
                role_buckets[bucket_key] = intent_map

            for wm in ("", *tp_window_modes):
                wm_q = f"&window_mode={wm}" if wm else ""
                brand_map: dict[str, Any] = {}
                for bkey in tp_brand_keys:
                    r_br = client.get(
                        f"/api/workbench/target-profit/brands/{quote(bkey, safe='')}"
                        f"?demo=1&demo_role_focus={role_key}{wm_q}"
                    )
                    if r_br.status_code != 200:
                        continue
                    br_pl = r_br.json()
                    br_leaks = contains_sensitive_keys(br_pl, role_key)
                    if br_leaks:
                        raise RuntimeError(
                            f"离线品牌下钻敏感键泄露：role={role_key} brand={bkey} "
                            f"mode={wm} -> {br_leaks[:5]}"
                        )
                    br_norm = _normalize_role_for_dedup(br_pl)
                    role_base_br = (role_tp_brand_modes.get("") or {}).get(bkey)
                    if not wm or (
                        not (isinstance(role_base_br, dict) and "__ref__" in role_base_br)
                        and br_norm != _normalize_role_for_dedup(role_base_br)
                    ) or (isinstance(role_base_br, dict) and "__ref__" in role_base_br):
                        seen_br = tp_brand_norm_cache.setdefault((wm, bkey), {})
                        br_sig = json.dumps(br_norm, ensure_ascii=False, sort_keys=True)
                        if br_sig in seen_br:
                            brand_map[bkey] = {"__ref__": seen_br[br_sig]}
                        else:
                            seen_br[br_sig] = role_key
                            brand_map[bkey] = br_pl
                if brand_map:
                    role_tp_brand_modes[wm] = brand_map

            if role_api_buckets:
                role_api_snapshots[role_key] = role_api_buckets
            if role_tp_mode_buckets:
                tp_modes[role_key] = role_tp_mode_buckets
            if role_tp_brand_modes:
                tp_brands[role_key] = role_tp_brand_modes
            alerts_by_role[role_key] = role_alert_buckets
            advisor_matrix[role_key] = role_buckets

        def _ref_priority(ref: str) -> tuple[int, str]:
            if ref.startswith("sales_order:"):
                return (0, ref)
            if ref.startswith("return:"):
                return (1, ref)
            return (2, ref)

        for ref in sorted(doc_refs, key=_ref_priority)[:500]:
            issued = client.get(f"/api/workbench/detail-link?doc_ref={ref}&demo=1")
            if issued.status_code != 200:
                continue
            d_url = issued.json().get("detail_url")
            if not d_url:
                continue
            rec = client.post(d_url, headers={"X-SMB-CSRF": "1"})
            if rec.status_code == 200:
                receipts[ref] = rec.json()

        wf_base = "2026-08"
        wf_cur = "2026-09"
        if isinstance(date_range, list) and len(date_range) == 2:
            d_end = date.fromisoformat(str(date_range[1]))
            wf_cur = d_end.strftime("%Y-%m")
            prev_month_end = d_end.replace(day=1) - timedelta(days=1)
            wf_base = prev_month_end.strftime("%Y-%m")
        wf_ep = (
            "/api/v2/gross-margin-waterfall"
            f"?baseline_period={wf_base}&current_period={wf_cur}&demo=1"
        )
        v2_queries = {
            "today_actions": "/api/v2/today-actions?demo=1",
            "waterfall": wf_ep,
            "inversion": f"/api/v2/finance/inversion-wave2?period={wf_cur}&demo=1",
            "expiry": "/api/v2/health/expiry-clearance?demo=1",
            "safety_floor": "/api/v2/health/safety-floor?demo=1",
            "master_dirty": "/api/v2/health/master-dirty?demo=1",
        }
        for key, ep in v2_queries.items():
            r = client.get(ep)
            if r.status_code == 200:
                v2_bundle[key] = r.json()

    def _svg_data_uri(fname: str) -> str:
        raw = (STATIC_BRAND / fname).read_bytes()
        return "data:image/svg+xml;base64," + base64.b64encode(raw).decode("ascii")

    brand_uris = {
        f"/static/brand/{fname}": _svg_data_uri(fname)
        for fname in (
            "logo-mark.svg",
            "logo-mark-light.svg",
            "logo-mark-dark.svg",
            "logo-mark-micro-light.svg",
            "logo-mark-micro-dark.svg",
            "logo-avatar-light.svg",
            "logo-avatar-dark.svg",
        )
    }
    logo_data_uri = brand_uris["/static/brand/logo-mark-light.svg"]
    avatar_data_uri = brand_uris["/static/brand/logo-avatar-dark.svg"]
    favicon_data_uri = _svg_data_uri("logo-favicon.svg")

    css_cockpit = (STATIC_COCKPIT / "cockpit.css").read_text(encoding="utf-8")
    css_target_profit = (STATIC_COCKPIT / "target_profit.css").read_text(encoding="utf-8")
    css_distill = (STATIC_COCKPIT / "distill_insights.css").read_text(encoding="utf-8")
    css_advisor = (STATIC_COCKPIT / "ai_advisor.css").read_text(encoding="utf-8")
    css_nav = (STATIC_COCKPIT / "unified_nav.css").read_text(encoding="utf-8")
    js_echarts = _esc_script_tag((STATIC_COCKPIT / "echarts.min.js").read_text(encoding="utf-8"))
    js_files = [
        "charts.js",
        "api.js",
        "widgets.js",
        "module_renderer.js",
        "ai_advisor.js",
        "target_profit.js",
        "working_capital.js",
        "distill_insights.js",
        "app.js",
        "unified_nav.js",
    ]
    inlined_js_blocks = [
        "<script>\n"
        + _esc_script_tag((STATIC_COCKPIT / fname).read_text(encoding="utf-8"))
        + "\n</script>"
        for fname in js_files
    ]
    shim_js = _build_offline_shim_js(
        api_snapshots=api_snapshots,
        period_snapshots=period_snapshots,
        receipts=receipts,
        v2_bundle=v2_bundle,
        alerts_by_role=alerts_by_role,
        v2_todos_by_role=v2_todos_by_role,
        role_api_snapshots=role_api_snapshots,
        distill_visit_cards=distill_visit_cards,
        tp_modes=tp_modes,
        tp_brands=tp_brands,
        advisor_matrix=advisor_matrix,
        logo_data_uri=logo_data_uri,
        avatar_data_uri=avatar_data_uri,
        brand_uris=brand_uris,
    )

    index_html = (STATIC_COCKPIT / "index.html").read_text(encoding="utf-8")
    body_match = re.search(r"<body>(.*?)<script src=", index_html, re.S)
    if not body_match:
        raise RuntimeError("无法解析 cockpit/index.html 正文结构")
    body_html = body_match.group(1)
    body_html = body_html.replace("<!--SMB_AGPL_FOOTER-->", render_agpl_footer_html())
    for raw_path, data_uri in brand_uris.items():
        body_html = body_html.replace(raw_path, data_uri)

    inlined_js_str = "\n".join(inlined_js_blocks).replace(
        "数字直接查本机账本 · 缺数直说“待核”", "离线演示 · 回放预设样例，不查询本机账本"
    )
    all_css = "\n".join(
        (css_cockpit, css_target_profit, css_distill, css_advisor, css_nav)
    )
    final_html = (
        "<!doctype html>\n"
        '<html lang="zh-CN" data-theme="light">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width,initial-scale=1">\n'
        "  <title>啄客AI · 经营驾驶舱（离线全功能演示版）</title>\n"
        f'  <link rel="icon" type="image/svg+xml" href="{favicon_data_uri}">\n'
        f"  <style>\n{all_css}\n  </style>\n"
        "</head>\n"
        "<body>\n"
        f"{body_html}\n"
        f"  <script>\n{shim_js}\n  </script>\n"
        f"  <script>\n{js_echarts}\n  </script>\n"
        f"  {inlined_js_str}\n"
        "</body>\n"
        "</html>\n"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(final_html, encoding="utf-8")
    return {
        "output_path": str(output_path),
        "size_bytes": len(final_html.encode("utf-8")),
        "captured_endpoints": len(api_snapshots),
        "captured_periods": len([k for k in period_snapshots if k != "__meta"]),
        "captured_advisor_cells": sum(
            len(intents)
            for rb in advisor_matrix.values()
            for intents in rb.values()
        ),
        "captured_receipts": len(receipts),
        "captured_visit_stores": len(distill_visit_cards.get("stores_by_id") or {}),
        "captured_tp_brands": len(tp_brand_keys),
        "captured_role_overrides": sum(
            len(eps) for rb in role_api_snapshots.values() for eps in rb.values()
        ),
        "v2_today_actions": len((v2_bundle.get("today_actions") or {}).get("items", [])),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        default=Path(f"zhuoke-ai-v{APP_VERSION}-offline-demo.html"),
        help="输出的离线单文件演示 HTML 路径",
    )
    args = parser.parse_args()
    stats = export_standalone_demo_html(args.output)
    print(
        f"已导出离线单文件演示 HTML：{stats['output_path']} "
        f"({stats['size_bytes'] / 1024:.1f} KB, 接口 {stats['captured_endpoints']} 个, "
        f"快捷时间快照 {stats['captured_periods']} 套, "
        f"岗位隔离覆写 {stats['captured_role_overrides']} 项, "
        f"一店三卡 {stats['captured_visit_stores']} 家, "
        f"品牌下钻 {stats['captured_tp_brands']} 个, "
        f"参谋单源矩阵 {stats['captured_advisor_cells']} 格, "
        f"可点原单回单 {stats['captured_receipts']} 张, V2 今日要办 {stats['v2_today_actions']} 项)"
    )


if __name__ == "__main__":
    main()
