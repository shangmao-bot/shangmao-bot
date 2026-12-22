/* 商贸Bot 移动端经营视角渲染器（WO-48A 核心三视角 + WO-48B 更多七视角，纯 DOM 零 innerHTML） */
(function (global) {
  "use strict";

  const UI = () => global.SMBMobileUI;
  const MC = () => global.SMBMobileCharts;

  function pendingProfitHint(k) {
    if (k.cost_coverage_status === "unverified_returns") return "请核对退货金额及覆盖范围";
    return k.missing_cost_rows > 0 ? "交易成本待核，请核对原单" : "暂无已确认销售明细";
  }

  function buildOverviewHealthList(d, ctx) {
    const k = d.kpi || {};
    const lc = d.lifecycle_summary || {};
    const ds = d.distribution_summary || {};
    const st = d.stock_summary || null;
    const role = (ctx.boot && ctx.boot.role) || "";
    const isStaff = role !== "sales";

    const cards = [];
    const activeNew = Number(lc.active || 0) + Number(lc.new || 0);
    const totalTerm =
      activeNew + Number(lc.silent || 0) + Number(lc.churn_risk || 0) + Number(lc.never_ordered || 0);
    const activeRate = totalTerm > 0 ? (activeNew / totalTerm) * 100 : null;
    cards.push({
      tab: "operations",
      name: "终端活跃经营",
      badge:
        totalTerm === 0
          ? { text: "待核", cls: "p-n" }
          : Number(lc.silent || 0) + Number(lc.churn_risk || 0) > 0
            ? { text: `预警 ${Number(lc.silent || 0) + Number(lc.churn_risk || 0)} 家`, cls: "p-o" }
            : { text: "稳定", cls: "p-g" },
      valueText: activeRate != null ? `${activeRate.toFixed(1)}%` : "待核",
      pct: activeRate != null ? activeRate : 0,
      color: activeRate != null ? UI().scoreColor(activeRate) : "#94a3b8",
      rule:
        totalTerm > 0
          ? `新开 ${lc.new || 0} + 活跃 ${lc.active || 0} / 总客户 ${totalTerm} 家`
          : "暂无可统计的客户活跃基数",
    });

    const distRate = ds && ds.distribution_rate != null ? Number(ds.distribution_rate) * 100 : null;
    cards.push({
      tab: "products",
      name: "商品铺货动销",
      badge: { text: `${k.active_sku_count || 0} 品动销`, cls: "p-b" },
      valueText: distRate != null ? `${distRate.toFixed(1)}%` : "待核",
      pct: distRate != null ? distRate : 0,
      color: distRate != null ? UI().scoreColor(distRate) : "#94a3b8",
      rule: `终端铺货率 · 覆盖基数 ${ds.terminal_base_count || k.active_store_count || 0} 家门店`,
    });

    if (isStaff) {
      const stockTotal = st
        ? Number(st.healthy || 0) +
          Number(st.stockout_risk || 0) +
          Number(st.overstock_risk || 0) +
          Number(st.near_expiry || 0)
        : 0;
      const stockHealthyPct = stockTotal > 0 ? (Number(st.healthy || 0) / stockTotal) * 100 : null;
      cards.push({
        tab: "procurement",
        name: "库存健康周转",
        badge:
          stockTotal > 0
            ? {
                text: `缺货 ${st.stockout_risk || 0} · 积压 ${st.overstock_risk || 0}`,
                cls: (st.stockout_risk || 0) > 0 ? "p-o" : "p-g",
              }
            : { text: "待接入", cls: "p-n" },
        valueText: stockHealthyPct != null ? `${stockHealthyPct.toFixed(1)}%` : "待接入",
        pct: stockHealthyPct != null ? stockHealthyPct : 0,
        color: stockHealthyPct != null ? UI().scoreColor(stockHealthyPct) : "#94a3b8",
        rule:
          stockTotal > 0
            ? `健康项 ${st.healthy || 0} / 监控仓品 ${stockTotal} 项`
            : "导入实时库存表后解锁周转诊断",
      });
    }

    if (isStaff && k.gross_profit_one_cents !== undefined) {
      const totCost = Number(k.total_cost_rows || 0);
      const covCost = Number(k.covered_cost_rows || 0);
      const covPct = totCost > 0 ? (covCost / totCost) * 100 : null;
      const gpReady = k.gross_profit_one_cents != null && k.gross_margin_one_pct != null;
      const gpMargin = gpReady ? Number(k.gross_margin_one_pct) : null;
      cards.push({
        tab: "finance",
        name: "毛利与成本核对",
        badge: gpReady
          ? {
              text:
                gpMargin >= 20
                  ? "毛利良好"
                  : gpMargin >= 12
                    ? "毛利稳健"
                    : gpMargin >= 0
                      ? "毛利偏薄"
                      : "毛利倒挂",
              cls: gpMargin >= 20 ? "p-g" : gpMargin >= 12 ? "p-b" : gpMargin >= 0 ? "p-o" : "p-r",
            }
          : { text: totCost > 0 ? "毛利待核" : "暂无销售行", cls: "p-y" },
        valueText: gpReady ? `${gpMargin.toFixed(1)}%` : covPct != null ? `${covPct.toFixed(1)}%` : "待核",
        pct: gpReady
          ? Math.min(100, Math.max(6, (Math.max(0, gpMargin) / 40) * 100))
          : covPct != null
            ? covPct
            : 0,
        color: gpReady
          ? UI().marginColor(gpMargin)
          : covPct != null && covPct > 0
            ? UI().scoreColor(covPct)
            : "#94a3b8",
        rule: gpReady
          ? `已核毛利率（快消参考 0~40%）· 核对 ${covCost}/${totCost} 行`
          : totCost > 0
            ? `成本已核对 ${covCost}/${totCost} 行 · ${k.gross_profit_one_cents == null ? pendingProfitHint(k) : "毛利率待核"}`
            : "暂无已确认销售明细，成本与毛利待核",
      });
    }

    const list = UI().el("div", "m-health-list");
    cards.forEach((c) => {
      const btn = UI().el("button", "m-health-item");
      btn.type = "button";
      const top = UI().el("div", "m-health-top");
      top.appendChild(UI().el("span", "m-health-name", c.name));
      top.appendChild(UI().makePill(c.badge.text, c.badge.cls));
      btn.appendChild(top);

      const mid = UI().el("div", "m-health-mid");
      const val = UI().el("span", "m-health-val", c.valueText);
      val.style.color = c.color;
      mid.appendChild(val);
      mid.appendChild(UI().el("span", "m-sec-meta", "查看详情 ›"));
      btn.appendChild(mid);

      const track = UI().el("div", "m-bar-track");
      const fill = UI().el("div", "m-bar-fill");
      fill.style.width = `${Math.max(4, Math.min(100, c.pct)).toFixed(1)}%`;
      fill.style.background = c.color;
      track.appendChild(fill);
      btn.appendChild(track);
      btn.appendChild(UI().el("div", "m-health-rule", c.rule));

      btn.addEventListener("click", () => ctx.goTab(c.tab));
      list.appendChild(btn);
    });
    return list;
  }

  function buildAlertAccordion(alerts, ctx) {
    if (!alerts || !alerts.length) {
      const okBox = UI().el("div", "m-status-box ok");
      okBox.appendChild(UI().makeIcon("check", 15));
      okBox.appendChild(UI().el("span", "", "当前统计范围内暂无规则触发的异常预警。"));
      return UI().makeCard("重点预警", {
        bodyNode: okBox,
      }).card;
    }
    const tabMap = {};
    const lockedSet = new Set();
    ((ctx.boot && ctx.boot.tabs) || []).forEach((t) => {
      tabMap[t.id] = UI().bizTabTitle(t);
      if (t.status === "locked") lockedSet.add(t.id);
    });

    const wrap = UI().el("div", "m-alert-list");
    alerts.forEach((a, idx) => {
      const lv = a.level === "danger" ? "danger" : a.level === "warn" ? "warn" : "info";
      const lvTxt = lv === "danger" ? "危" : lv === "warn" ? "警" : "注";
      const targetName = tabMap[a.tab] || UI().bizTabTitle(a.tab) || "关联视角";
      const isLocked = lockedSet.has(a.tab);

      const box = UI().el("div", `m-alert lv-${lv}`);
      const hd = UI().el("button", "m-alert-hd");
      hd.type = "button";
      hd.appendChild(UI().el("span", `m-alert-lv lv-${lv}`, lvTxt));
      hd.appendChild(UI().el("span", "m-alert-tt", UI().bizSanitizeText(a.title)));
      const arrow = UI().el("span", "m-alert-ar", idx < 2 ? "▾" : "▸");
      hd.appendChild(arrow);
      box.appendChild(hd);

      const bd = UI().el("div", `m-alert-bd${idx < 2 ? "" : " collapsed"}`);
      bd.appendChild(UI().el("div", "", `情况：${UI().bizSanitizeText(a.detail)}`));
      bd.appendChild(
        UI().el(
          "div",
          "",
          isLocked
            ? `排查：该视角尚未导入完整报表，可查看「${targetName}」WorkBuddy 开通指引。`
            : `排查：进入「${targetName}」查看明细并点击单号核查原单。`,
        ),
      );
      const goBtn = UI().el(
        "button",
        "m-btn m-btn-ghost m-btn-sm",
        isLocked ? `查看「${targetName}」开通指引` : `前往「${targetName}」→`,
      );
      goBtn.type = "button";
      goBtn.addEventListener("click", () => {
        if (isLocked) UI().openLockedTabGuide(a.tab);
        else ctx.goTab(a.tab);
      });
      bd.appendChild(goBtn);
      box.appendChild(bd);

      hd.addEventListener("click", () => {
        const closed = bd.classList.toggle("collapsed");
        arrow.textContent = closed ? "▸" : "▾";
      });
      wrap.appendChild(box);
    });
    return wrap;
  }

  function buildRevenueFlowStages(d) {
    const k = d.kpi || {};
    const ovRetMiss = k.return_coverage_status && k.return_coverage_status !== "complete";
    const gross = k.gross_sales_cents != null ? Number(k.gross_sales_cents) : null;
    const net = k.net_sales_cents != null ? Number(k.net_sales_cents) : null;
    const ret = k.returns_cents != null ? Number(k.returns_cents) : null;
    if (ovRetMiss || gross == null || net == null || ret == null) {
      return {
        stages: [],
        emptyText: ovRetMiss ? "缺售后资料覆盖，营收流向待核" : "暂无可核实营收流向数据",
      };
    }
    if (gross <= 0 || net <= 0 || ret < 0 || Math.abs(net + ret - gross) > 1) {
      return {
        stages: [],
        emptyText: "当前期间净销 ≤ 0 或含特殊退货口径，请前往「毛利与应收」查看损益瀑布桥",
      };
    }

    const gp1 = k.gross_profit_one_cents;
    const covSales = Number(k.covered_sales_cents || 0);
    const confCost = Number(k.confirmed_cost_cents || 0);
    const missRev = Number(k.missing_cost_revenue_cents || 0);
    const useCostFlow = gp1 != null && Number(k.covered_cost_rows || 0) > 0 && covSales > 0;
    if (useCostFlow) {
      const gp1Num = Number(gp1);
      const costConserves =
        gp1Num >= 0 &&
        confCost >= 0 &&
        Math.abs(gp1Num + confCost + missRev - net) <= 1;
      if (!costConserves) {
        return {
          stages: [],
          emptyText: "含负毛利或跨口径尾差，请前往「毛利与应收」查看精确损益瀑布桥",
        };
      }
      const segs = [];
      if (confCost > 0) segs.push({ label: "已核销售成本", value: confCost, color: "#3b82f6" });
      if (gp1Num > 0) segs.push({ label: "已核毛利一", value: gp1Num, color: "#1f9d55" });
      if (missRev > 0) segs.push({ label: "缺成本待核销售", value: missRev, color: "#94a3b8" });
      return {
        stages: [
          {
            title: missRev < 0
              ? `已核范围净销 → 成本与毛利（成本待核净额 ${UI().fmtYuan(missRev)}）`
              : `净销售 → 成本与毛利拆解${ret > 0 ? "（已扣销退 " + UI().fmtYuan(ret) + "）" : ""}`,
            totalText: UI().fmtYuan(missRev < 0 ? covSales : net),
            totalValue: missRev < 0 ? covSales : net,
            segments: segs,
          },
        ],
      };
    }

    const restLabel =
      d.distribution_mode === "dimension" || d.distribution_mode === "order_route"
        ? "其余区域 / 线路"
        : "其余门店长尾";
    const allDist = d.route_distribution || [];
    const hasNegRow = allDist.some((r) => Number(r.net_sales_cents || 0) < 0);
    const allDistSum = allDist.reduce((acc, r) => acc + Number(r.net_sales_cents || 0), 0);
    const top4 = allDist.filter((r) => Number(r.net_sales_cents || 0) > 0).slice(0, 4);
    const topSum = top4.reduce((acc, r) => acc + Number(r.net_sales_cents || 0), 0);
    const rest = net - topSum;
    if (hasNegRow || allDistSum > net + 1 || topSum > net + 1 || rest < -1) {
      return {
        stages: [],
        emptyText: "当前维度存在共管重叠或负值项，请结合上方排行与财务瀑布桥查看",
      };
    }

    const stage1Segs = [{ label: "期间净销售", value: net, color: "#1e3a8a" }];
    if (ret > 0) stage1Segs.push({ label: "销退冲减", value: ret, color: "#d9363e" });
    const stage2Segs = top4.map((r, i) => ({
      label: String(r.name || `节点${i + 1}`),
      value: Number(r.net_sales_cents || 0),
    }));
    if (rest > 0) stage2Segs.push({ label: restLabel, value: rest, color: "#94a3b8" });

    return {
      stages: [
        {
          title: "1. 退前毛销售 → 净销售与销退",
          totalText: UI().fmtYuan(gross),
          totalValue: gross,
          segments: stage1Segs,
        },
        {
          title: "2. 期间净销售 → 头部贡献与长尾",
          totalText: UI().fmtYuan(net),
          totalValue: net,
          segments: stage2Segs,
        },
      ],
    };
  }

  // ── 视角 1：经营总览 ──
  function renderOverview(container, env, ctx) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("经营总览", env.availability));
      return;
    }
    const d = env.data || {};
    const k = d.kpi || {};
    const frag = document.createDocumentFragment();

    if (k.return_coverage_status === "no_data") {
      container.replaceChildren(UI().makeVerdict("本期销售待核", d.verdict, "org"));
      return;
    }

    // 最小单表起步模式
    if (d.mode === "partial_scope") {
      frag.appendChild(UI().makeMissBox("最小单表起步模式（仅开放已有报表范围）", env.availability));
      frag.appendChild(UI().makeVerdict("一句话经营摘要", d.verdict, "org"));
      const snapDates = (k.stock_snapshot_dates || []).join("、") || "最新快照";
      frag.appendChild(
        UI().makeKpiGrid([
          { label: "期间净销售额", value: "待核", sub: "未导出销售明细与退货凭据", valCls: "warn", stripe: "o" },
          { label: "库存快照条数", value: `${k.stock_row_count || 0} 条`, sub: `时点快照（${snapDates}）`, stripe: "b" },
          {
            label: "发货单头 / 月报",
            value: `${k.delivery_header_count || 0} / ${k.monthly_report_count || 0}`,
            sub: "已按期间过滤 · 保留原始粒度",
            stripe: "b",
          },
          {
            label: "云收银库存/出库/汇总",
            value: `${k.pos_stock_count || 0}/${k.pos_outbound_count || 0}/${k.sales_summary_count || 0}`,
            sub: "出库与汇总按所选期间过滤",
            stripe: "b",
          },
        ]),
      );
      const capNotes = d.capability_notes || [];
      if (capNotes.length) {
        const list = UI().el("div", "m-kv-list");
        capNotes.forEach((n, i) => {
          const r = UI().el("div", "m-kv-row");
          r.appendChild(UI().el("span", "m-kv-k", `${i + 1}.`));
          r.appendChild(UI().el("span", "m-kv-v", String(n)));
          list.appendChild(r);
        });
        frag.appendChild(UI().makeCard("当前能力与口径边界", { bodyNode: list }).card);
      }
      if ((d.stock_items || []).length) {
        frag.appendChild(
          UI().makeCard("库存查询快照", {
            sub: `时点快照日：${snapDates}`,
            bodyNode: UI().makeExpandableList(
              d.stock_items,
              (x) => {
                const pd = UI().productDisplay(x.sku, x.product_name);
                return UI().makeBizCard({
                  title: pd.title,
                  sub: [x.warehouse_name, pd.sub, x.snapshot_date].filter(Boolean).join(" · "),
                  metrics: [
                    { k: "实物库存", v: x.on_hand != null ? String(x.on_hand) : "待核" },
                    { k: "占用库存", v: x.allocated != null ? String(x.allocated) : "待核" },
                    { k: "可售库存", v: x.available != null ? String(x.available) : "待核" },
                  ],
                });
              },
              { defaultRows: 6 },
            ),
          }).card,
        );
      }
      if ((d.delivery_headers || []).length) {
        frag.appendChild(
          UI().makeCard("发货单单头", {
            sub: "缺 SKU 不拆商品行",
            bodyNode: UI().makeExpandableList(
              d.delivery_headers,
              (x) =>
                UI().makeBizCard({
                  title: String(x["客户"] || x["发货单号"] || x.doc_no || "-"),
                  sub: `发货单：${x["发货单号"] || x.doc_no || "-"} · ${x["发货日期"] || x["发货时间"] || "-"}`,
                  badge: { text: String(x["发货单状态"] || "已录"), cls: "p-b" },
                  metrics: [
                    { k: "订单号", v: String(x["订单号"] || "-") },
                    { k: "发货金额(元)", v: x["发货金额"] != null ? String(x["发货金额"]) : "待核" },
                  ],
                }),
              { defaultRows: 6 },
            ),
          }).card,
        );
      }
      if ((d.sales_summaries || []).length) {
        frag.appendChild(
          UI().makeCard("官方销售汇总", {
            sub: "同期对账基准",
            bodyNode: UI().makeExpandableList(
              d.sales_summaries,
              (x) =>
                UI().makeBizCard({
                  title: String(x["日期"] || x["业务日期"] || "-"),
                  metrics: [
                    { k: "订单数", v: x["订单数"] != null ? String(x["订单数"]) : "-" },
                    { k: "销售额", v: String(x["销售额"] != null ? x["销售额"] : (x["销售金额"] != null ? x["销售金额"] : "-")) },
                    { k: "净销售额", v: String(x["净销售额"] != null ? x["净销售额"] : (x["实收金额"] != null ? x["实收金额"] : "-")) },
                  ],
                }),
              { defaultRows: 6 },
            ),
          }).card,
        );
      }
      container.replaceChildren(frag);
      return;
    }

    // 单头订货模式
    if (d.mode === "header_only") {
      frag.appendChild(UI().makeMissBox("单头订货与执行口径（缺商品明细行）", env.availability));
      frag.appendChild(UI().makeVerdict("一句话经营摘要", d.verdict, "org"));
      frag.appendChild(
        UI().makeKpiGrid([
          { label: "期间净销售额", value: "待核", sub: "缺销售商品明细行与退货凭据", valCls: "warn", stripe: "o" },
          {
            label: "直营订单单头数",
            value: `${k.header_order_count || 0} 单`,
            sub: `覆盖客户 ${k.active_store_count || 0} 家`,
            stripe: "b",
          },
          {
            label: "单头订货总额",
            value: k.header_order_amount_cents != null ? UI().fmtYuan(k.header_order_amount_cents) : "金额待核",
            sub:
              [
                k.missing_header_amount_count ? `另有 ${k.missing_header_amount_count} 单金额待核` : "",
                k.pending_header_order_count ? `已排除 ${k.pending_header_order_count} 单待审批` : "",
              ]
                .filter(Boolean)
                .join(" · ") || "按已确认直营订单汇总（非净销售）",
            stripe: "g",
          },
          { label: "毛利一", value: "待核", sub: "缺销售明细与交易成本", stripe: "n" },
        ]),
      );
      frag.appendChild(
        UI().makeCard("直营订单单头明细", {
          sub: "点击单号安全查看原单",
          bodyNode: UI().makeExpandableList(
            d.header_orders || [],
            (o) =>
              UI().makeBizCard({
                title: o.customer_name || "-",
                sub: `${o.business_date || "-"} · ${o.header_amount_source || "订单单头"}`,
                badge: { text: String(o.order_status || ""), cls: "p-b" },
                metrics: [
                  {
                    k: "订货金额",
                    v: o.header_order_amount_cents != null ? UI().fmtYuan(o.header_order_amount_cents) : "金额待核",
                  },
                ],
                footLeft: UI().makeDocLinkButton(o.doc_no, o.detail_url, "sales_order"),
              }),
            { defaultRows: 8, emptyText: "暂无单头订单" },
          ),
        }).card,
      );
      container.replaceChildren(frag);
      return;
    }

    // 标准完整总览
    const alerts = d.alerts || [];
    const hasDanger = alerts.some((a) => a.level === "danger");
    const hasWarn = alerts.some((a) => a.level === "warn");
    const verdictTone = hasDanger ? "red" : hasWarn ? "org" : "grn";

    const attrBtn = UI().makeIconBtn("m-btn m-btn-hero m-btn-sm", "pulse", "波动归因", 13);
    attrBtn.id = "m-btn-ov-attr";
    attrBtn.addEventListener("click", () => UI().openAttributionSheet(ctx.filters, ""));
    frag.appendChild(UI().makeVerdict("AI 经营晨报 · 一句话摘要", d.verdict, verdictTone, attrBtn));

    const retTitle =
      k.gross_sales_cents == null
        ? "尚无已确认销售行 · 净销与毛销待核"
        : k.return_coverage_status && k.return_coverage_status !== "complete"
          ? "缺售后覆盖 · 净销待核"
          : `退前毛销 ${UI().fmtYuan(k.gross_sales_cents)}`;
    const distRatePct =
      d.distribution_summary && d.distribution_summary.distribution_rate != null
        ? Number(d.distribution_summary.distribution_rate) * 100
        : null;

    const kpiItems = [
      {
        label: "期间净销售额",
        value: UI().fmtYuan(k.net_sales_cents),
        sub: retTitle,
        valCls: k.net_sales_cents == null ? "warn" : "",
        stripe: k.net_sales_cents == null ? "o" : "b",
      },
      {
        label: "销退金额 / 退货率",
        value: UI().fmtYuan(k.returns_cents),
        sub: k.return_rate_pct != null ? `退货率 ${UI().fmtPct(k.return_rate_pct)}` : k.return_coverage_note || "售后资料待核",
        valCls: k.return_rate_pct == null ? "warn" : (Number(k.return_rate_pct) > 5 ? "warn" : ""),
        stripe: k.return_rate_pct == null ? "o" : (Number(k.return_rate_pct) > 5 ? "r" : "g"),
      },
      {
        label: "有效订单 / 活跃终端",
        value: `${k.valid_order_count || 0} 单`,
        sub: `活跃终端 ${k.active_store_count || 0} 家 · 动销 ${k.active_sku_count || 0} 品`,
        stripe: "b",
      },
      {
        label: "终端铺货率",
        value: distRatePct != null ? `${distRatePct.toFixed(1)}%` : "待核",
        sub: `基数 ${(d.distribution_summary && d.distribution_summary.terminal_base_count) || 0} 家终端`,
        valCls: distRatePct != null && distRatePct >= 80 ? "pos" : "",
        stripe: distRatePct != null && distRatePct >= 80 ? "g" : "y",
      },
    ];
    if (k.gross_profit_one_cents !== undefined) {
      if (k.gross_profit_one_cents == null) {
        kpiItems.push({
          label: "毛利一",
          value: "待核",
          sub: pendingProfitHint(k),
          stripe: "n",
        });
      } else {
        kpiItems.push({
          label: k.cost_coverage_status === "partial" ? "已核毛利一(部分)" : "已核毛利一",
          value: UI().fmtYuan(k.gross_profit_one_cents),
          sub:
            k.cost_coverage_status === "partial"
              ? `毛利率 ${UI().fmtPct(k.gross_margin_one_pct)} · 缺成本 ${k.missing_cost_rows || 0} 行`
              : `毛利率 ${UI().fmtPct(k.gross_margin_one_pct)} · 成本齐全`,
          valCls: k.gross_profit_one_cents < 0 ? "neg" : "pos",
          stripe: k.gross_profit_one_cents < 0 ? "r" : "g",
        });
      }
    }
    if (k.gross_profit_two_cents !== undefined) {
      kpiItems.push({
        label: "扣费后毛利二",
        value: UI().fmtYuan(k.gross_profit_two_cents),
        sub: `已冲减成本披露 ${UI().fmtYuan(k.cost_offset_cents)}`,
        valCls: k.gross_profit_two_cents < 0 ? "neg" : "pos",
        stripe: k.gross_profit_two_cents < 0 ? "r" : "g",
      });
    }
    if (k.ar_balance_cents !== undefined) {
      kpiItems.push({
        label: "最新应收余额",
        value: k.ar_balance_cents == null ? "待核" : UI().fmtYuan(k.ar_balance_cents),
        sub: k.ar_scope_note || `快照日 ${k.ar_snapshot_date || "—"}`,
        stripe: "o",
      });
    }
    frag.appendChild(UI().makeKpiGrid(kpiItems));

    // 板块体检
    frag.appendChild(UI().makeSecTitle("经营板块体检", "轻点直达对应视角"));
    frag.appendChild(
      UI().makeCard("", {
        bodyNode: buildOverviewHealthList(d, ctx),
      }).card,
    );

    // 客户生命周期分布（上环下 2 列）
    const lc = d.lifecycle_summary || {};
    const lifeHost = UI().el("div", "");
    frag.appendChild(
      UI().makeCard("客户生命周期分布", {
        sub: "新开 / 活跃 / 沉默 / 流失结构",
        bodyNode: lifeHost,
      }).card,
    );

    // TOP 区域/门店排行（两行式满宽排行条）
    const isRouteDist = d.distribution_mode === "dimension" || d.distribution_mode === "order_route";
    const routeTitle = isRouteDist ? "区域 / 线路净销售排行" : "TOP 终端门店净销售排行";
    const topList = d.route_distribution || [];
    const netTotal = Number(k.net_sales_cents || 0);
    let routeFoot = "";
    if (topList.length && netTotal > 0) {
      const top10 = topList.slice(0, 10);
      const allNonNeg = top10.every((r) => Number(r.net_sales_cents || 0) >= 0);
      const t3Sum = topList.slice(0, 3).reduce((acc, r) => acc + Number(r.net_sales_cents || 0), 0);
      const t10Sum = top10.reduce((acc, r) => acc + Number(r.net_sales_cents || 0), 0);
      if (allNonNeg && t10Sum <= netTotal) {
        routeFoot = `头部集中度：前 3 名合计贡献 ${UI().fmtWan(t3Sum)}（占期间净销 ${((t3Sum / netTotal) * 100).toFixed(1)}%），前 ${top10.length} 名合计占 ${((t10Sum / netTotal) * 100).toFixed(1)}%。`;
      }
    }
    const routeHost = UI().el("div", "");
    frag.appendChild(
      UI().makeCard(routeTitle, {
        sub:
          d.distribution_mode === "order_route"
            ? "来自销售单区域"
            : d.distribution_mode === "dimension"
              ? UI().BIZ_DIM_LABELS[d.effective_dim_key] || d.effective_dim_key || "区域维度"
              : "按期间净销售排序",
        bodyNode: routeHost,
        footText: routeFoot,
      }).card,
    );

    // 纵向营收流向拆解（替代手机拥挤桑基图）
    const flowHost = UI().el("div", "");
    frag.appendChild(
      UI().makeCard("期间营收与结构流向", {
        sub: "严格守恒校验（误差 ≤ ¥0.01）",
        bodyNode: flowHost,
      }).card,
    );

    // 统一经营预警雷达（与 PC 首页同源，绝不拆分两套预警）
    frag.appendChild(UI().makeSecTitle("经营预警雷达", "数据自动推导 · 按风险金额排序"));
    const radarSlot = UI().el("div", "");
    radarSlot.appendChild(buildAlertAccordion(alerts, ctx));
    frag.appendChild(radarSlot);

    container.replaceChildren(frag);

    // 异步拉取与 PC 同源的 /api/workbench/alerts 替换静态预警，统一成单一真实预警列表
    const apiMod = global.SMBAPI || global.SmbCockpitApi;
    if (apiMod && typeof apiMod.get === "function") {
      apiMod
        .get("/api/workbench/alerts", (ctx && ctx.filters) || {})
        .then((radarData) => {
          const active = (radarData && radarData.active_alerts) || [];
          const sum = (radarData && radarData.summary) || {};
          if (!active.length && !sum.coverage_note) return;
          const mapped = active.slice(0, 6).map((a) => ({
            level: a.severity === "critical" ? "danger" : a.severity === "high" ? "warn" : "info",
            title: `${a.category_label ? `【${a.category_label}】` : ""}${a.title}`,
            detail: [a.derivation_note, a.suggested_action].filter(Boolean).join(" "),
            tab: a.target_tab || "operations",
          }));
          const box = UI().el("div", "");
          const sub = UI().el(
            "div", "m-disc-line", `待处置 ${sum.active_count || active.length} 项 · 高危 ${sum.critical_count || 0} 项`,
          );
          sub.style.marginBottom = "8px";
          box.appendChild(sub);
          if (sum.coverage_note) box.appendChild(UI().el("div", "m-disc-line", sum.coverage_note));
          if (mapped.length) box.appendChild(buildAlertAccordion(mapped, ctx));
          radarSlot.replaceChildren(box);
        })
        .catch(() => {});
    }

    // DOM 挂载后渲染图表，保证容器尺寸准确
    MC().donut(lifeHost, {
      rows: [
        { label: "新开店", value: lc.new || 0, color: "#0ea5e9" },
        { label: "活跃店", value: lc.active || 0, color: "#1f9d55" },
        { label: "沉默预警", value: lc.silent || 0, color: "#e8780c" },
        { label: "流失预警", value: lc.churn_risk || 0, color: "#d9363e" },
        { label: "从未下单", value: lc.never_ordered || 0, color: "#94a3b8" },
      ],
      centerTitle: "监控终端",
      emptyText: "暂无终端生命周期数据",
    });

    const ovRetMiss = k.return_coverage_status && k.return_coverage_status !== "complete";
    MC().hbar(routeHost, {
      rows: topList.slice(0, 15).map((r) => ({ label: r.name, value: r.net_sales_cents })),
      maxRows: 8,
      emptyText: ovRetMiss ? "缺售后资料覆盖，净销售排行待核" : "暂无维度或门店销售记录",
    });

    const flowInfo = buildRevenueFlowStages(d);
    MC().flowBar(flowHost, flowInfo);
  }

  // ── 视角 2：门店与区域（存量绩效产出账，纯 DOM 零 innerHTML）──
  function renderOperations(container, env, ctx) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("门店与区域", env.availability));
      return;
    }
    const d = env.data || {};
    const k = d.kpi || {};
    const hasFin = k.terminal_gp1_cents !== undefined;
    const frag = document.createDocumentFragment();

    if (k.return_coverage_status && k.return_coverage_status !== "complete") {
      frag.appendChild(
        UI().makeVerdict(
          "口径披露",
          k.return_coverage_note || "部分日期缺售后资料，缺售后日的日净销售、销退率与门店产出标待核",
          "org",
        ),
      );
    } else {
      const summaryLine = `建档 ${k.total_terminals || 0} 家终端中本期有单 ${k.ordered_terminal_count || 0} 家（开单率 ${UI().fmtPct(k.terminal_order_rate_pct)}），终端期间净销 ${UI().fmtWan(k.terminal_net_sales_cents)}，店均产出 ${UI().fmtYuan(k.avg_store_output_cents)}。`;
      frag.appendChild(UI().makeVerdict("绩效产出摘要", summaryLine, "grn"));
    }

    const kpiItems = hasFin
      ? [
          {
            label: "终端期间净销售",
            value: UI().fmtWan(k.terminal_net_sales_cents),
            sub: `销退率 ${UI().fmtPct(k.terminal_return_rate_pct)}`,
            stripe: "b",
          },
          {
            label: "终端已核毛利一",
            value: UI().fmtWan(k.terminal_gp1_cents),
            sub: `毛利率 ${UI().fmtPct(k.terminal_gm1_pct)}${Number(k.terminal_missing_cost_rows || 0) > 0 ? ` · ${k.terminal_missing_cost_rows}行待核` : ""}`,
            valCls: k.terminal_gp1_cents != null && k.terminal_gp1_cents < 0 ? "neg" : "",
            stripe: k.terminal_gp1_cents != null && k.terminal_gp1_cents < 0 ? "r" : "g",
          },
          {
            label: "店均产出",
            value: UI().fmtYuan(k.avg_store_output_cents),
            sub: `客单价 ${UI().fmtYuan(k.avg_order_value_cents)}`,
            stripe: "b",
          },
          {
            label: "客户开单率",
            value: UI().fmtPct(k.terminal_order_rate_pct),
            sub: `有单 ${k.ordered_terminal_count || 0} / 建档 ${k.total_terminals || 0} 家`,
            stripe: "g",
          },
        ]
      : [
          {
            label: "终端期间净销售",
            value: UI().fmtWan(k.terminal_net_sales_cents),
            sub: `销退率 ${UI().fmtPct(k.terminal_return_rate_pct)}`,
            stripe: "b",
          },
          {
            label: "店均产出",
            value: UI().fmtYuan(k.avg_store_output_cents),
            sub: `有单 ${k.ordered_terminal_count || 0} 家终端`,
            stripe: "b",
          },
          {
            label: "单均订单金额",
            value: UI().fmtYuan(k.avg_order_value_cents),
            sub: `共 ${k.terminal_order_count || 0} 笔订单`,
            stripe: "b",
          },
          {
            label: "客户开单率",
            value: UI().fmtPct(k.terminal_order_rate_pct),
            sub: `有单 ${k.ordered_terminal_count || 0} / 建档 ${k.total_terminals || 0} 家`,
            stripe: "g",
          },
        ];
    frag.appendChild(UI().makeKpiGrid(kpiItems));

    // 进店卖进与停购排噪引导卡（纯 DOM 按钮跳转顺路三卡）
    const guideBody = UI().el("div", "");
    guideBody.appendChild(
      UI().el(
        "p",
        "m-card-sub",
        "本页聚焦已发生的区域与单店绩效产出；老店停购排噪与同商圈补货扩品已统一收口至「顺路三卡」。",
      ),
    );
    const vcBtn = UI().el("button", "m-btn-primary", "打开「顺路三卡」看今日进店话术 ›");
    vcBtn.type = "button";
    vcBtn.style.marginTop = "8px";
    vcBtn.style.width = "100%";
    vcBtn.addEventListener("click", () => {
      if (ctx && typeof ctx.goTab === "function") ctx.goTab("visit-cards");
    });
    guideBody.appendChild(vcBtn);
    frag.appendChild(
      UI().makeCard("进店卖进与停购排噪", {
        sub: "先排节假日与大雨假异常，再看可卖进机会",
        bodyNode: guideBody,
      }).card,
    );

    const dailyHost = UI().el("div", "m-chart-box");
    frag.appendChild(
      UI().makeCard("每日下单节奏", {
        sub: "蓝柱=日净销售 · 橙线=下单门店数",
        bodyNode: dailyHost,
      }).card,
    );

    const sq = d.store_quadrant || {};
    const medPop = sq.median_population_count || sq.total_ordered_stores || (sq.items || []).length;
    const omitCnt = Number(sq.omitted_count || 0);
    const quadHost = UI().el("div", "");
    frag.appendChild(
      UI().makeCard("门店价值四象限", {
        sub: `按全部 ${medPop} 家有单客户计算中位线`,
        bodyNode: quadHost,
        footText:
          omitCnt > 0
            ? `榜单涵盖净销前 ${sq.display_count || (sq.items || []).length} 家（合计 ${UI().fmtWan(sq.display_net_cents)}）；其余 ${omitCnt} 家合计 ${UI().fmtWan(sq.omitted_net_cents)} 未逐点绘制。`
            : "点击顶部象限胶囊直接筛出对应门店，或右上角切回散点图。",
      }).card,
    );

    // 区域 / 线路产出排行
    const rp = d.region_performance || {};
    const regRows = Array.isArray(rp.rows) ? rp.rows : [];
    if (regRows.length > 0) {
      frag.appendChild(UI().makeSecTitle("区域产出", rp.mode === "dimension" ? "按区域档案" : "按销售单线路"));
      frag.appendChild(
        UI().makeCard("区域 / 线路产出排行", {
          sub: `共 ${regRows.length} 个区域`,
          bodyNode: UI().makeExpandableList(
            regRows,
            (r) => {
              const metrics = [
                { k: "期间净销", v: UI().fmtWan(r.net_sales_cents) },
                { k: "销售占比", v: r.share_pct != null ? UI().fmtPct(r.share_pct) : "待核" },
                {
                  k: "开单情况",
                  v: r.total_terminals != null
                    ? `${r.ordered_terminals}/${r.total_terminals} (${UI().fmtPct(r.order_rate_pct)})`
                    : `${r.ordered_terminals} 家`,
                },
                { k: "店均产出", v: UI().fmtYuan(r.avg_store_output_cents) },
              ];
              if (hasFin) {
                metrics.push({
                  k: "已核毛利一",
                  v: r.gross_profit_one_cents != null
                    ? UI().fmtWan(r.gross_profit_one_cents)
                    : "待核",
                });
                metrics.push({
                  k: "毛利率",
                  v: r.gross_margin_one_pct != null
                    ? UI().fmtPct(r.gross_margin_one_pct)
                    : "待核",
                });
              }
              return UI().makeBizCard({
                title: r.region_name || "-",
                sub: `${r.order_count || 0} 笔订单 · ${r.active_skus || 0} 个动销品`,
                metrics,
              });
            },
            { defaultRows: 6, emptyText: "暂无区域产出数据" },
          ),
        }).card,
      );
    }

    // 门店绩效产出榜
    const sp = d.store_performance || {};
    const spItems = Array.isArray(sp.items) ? sp.items : [];
    frag.appendChild(UI().makeSecTitle("门店产出排行", "点击单号查原单"));
    frag.appendChild(
      UI().makeCard("门店绩效产出榜", {
        sub: sp.truncated
          ? `展示前 ${spItems.length} 家（共 ${sp.total_count} 家）`
          : `共 ${sp.total_count || spItems.length} 家有单终端`,
        bodyNode: UI().makeExpandableList(
          spItems,
          (s) => {
            const metrics = [
              { k: "期间净销", v: UI().fmtYuan(s.net_sales_cents) },
              { k: "订单 / 客单价", v: `${s.order_count || 0}笔 · ${UI().fmtYuan(s.avg_order_value_cents)}` },
              { k: "销退率", v: s.return_rate_pct != null ? UI().fmtPct(s.return_rate_pct) : "待核" },
            ];
            if (hasFin) {
              metrics.push({
                k: "已核毛利一",
                v: s.gross_profit_one_cents != null
                  ? UI().fmtYuan(s.gross_profit_one_cents)
                  : "待核",
              });
              metrics.push({
                k: "毛利率",
                v: s.gross_margin_one_pct != null
                  ? UI().fmtPct(s.gross_margin_one_pct)
                  : "待核",
              });
            }
            const subParts = [`区域：${s.region_name || "—"}`];
            if (hasFin && s.has_overdue_ar === true) subParts.push("有逾期欠款");
            const badgeCls =
              hasFin && s.has_overdue_ar === true
                ? "p-r"
                : s.quadrant === "核心高频店"
                  ? "p-g"
                  : s.quadrant === "高潜培育店"
                    ? "p-b"
                    : s.quadrant === "低频大单店"
                      ? "p-o"
                      : "p-n";
            const badgeText =
              hasFin && s.has_overdue_ar === true
                ? "有逾期欠款"
                : s.quadrant || "待核";
            return UI().makeBizCard({
              title: s.store_name || "-",
              sub: subParts.join(" · "),
              badge: { text: badgeText, cls: badgeCls },
              metrics,
              footLeft: UI().makeDocLinkButton(s.last_doc_no, s.detail_url, "sales_order"),
              footRight: s.last_doc_no ? "点击查末次原单 ›" : "",
            });
          },
          { defaultRows: 8, emptyText: "当前期间暂无有单终端门店" },
        ),
      }).card,
    );

    const heatHost = UI().el("div", "");
    frag.appendChild(
      UI().makeCard("近 14 日日销热力", {
        sub: d.daily_heatmap && d.daily_heatmap.mode === "dimension" ? "按归属线路" : "按头部门店",
        bodyNode: heatHost,
      }).card,
    );

    container.replaceChildren(frag);

    MC().barLine(dailyHost, {
      rows: (d.daily_series || []).map((r) => ({
        label: String(r.date || ""),
        fullLabel: String(r.date || ""),
        barValue: r.net_sales_cents,
        lineValue: r.store_count,
      })),
      barName: "日净销售",
      lineName: "下单门店数",
      lineColor: "#e8780c",
    });

    MC().quadrantSection(quadHost, {
      rows: (sq.items || [])
        .filter((x) => x.net_sales_cents != null)
        .map((x) => ({
          label: x.store_name,
          fullLabel: x.store_name,
          x: x.net_sales_cents,
          y: x.order_count,
          size: x.active_skus,
          quadrant: x.quadrant,
        })),
      xMedian: sq.x_median,
      yMedian: sq.y_median,
      xLabel: "期间净销售额",
      yLabel: "有效下单次数",
      quadLabels: ["核心高频店", "高潜培育店", "低频大单店", "待激活店"],
      formatX: UI().fmtYuan,
      formatY: (v) => `${v} 次`,
      defaultRows: 6,
    });

    const dh = d.daily_heatmap || {};
    MC().heatmapCard(heatHost, {
      cols: dh.cols || [],
      rows: dh.rows || [],
      emptyText: "暂无近 14 日门店热力数据",
    });
  }

  // ── 视角 3：商品动销 ──
  function renderProducts(container, env, ctx) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("商品动销", env.availability));
      return;
    }
    const d = env.data || {};
    const k = d.kpi || {};
    const items = d.sku_items || [];
    const hasGp = items.some((x) => x.gross_profit_one_cents !== undefined);
    const hasPos = items.some((x) => x.net_sales_cents != null && Number(x.net_sales_cents) > 0);
    const zeroCount = items.filter((x) => x.net_sales_cents != null && Number(x.net_sales_cents) === 0).length;
    const frag = document.createDocumentFragment();

    if (k.return_coverage_status && k.return_coverage_status !== "complete") {
      frag.appendChild(
        UI().makeVerdict(
          "口径披露",
          k.return_coverage_note || "售后资料未覆盖全期，商品净销、占比与 ABC 分级标待核",
          "org",
        ),
      );
    } else {
      const sumTxt = `本期动销 ${k.active_sku_count || 0} 品（主力 A 类 ${k.a_count || 0} 品、腰部 B 类 ${k.b_count || 0} 品），整体终端铺货率 ${UI().fmtPct(k.overall_distribution_pct)}，尚有 ${k.opportunity_store_count || 0} 家未铺货机会门店。`;
      frag.appendChild(UI().makeVerdict("商品动销摘要", sumTxt, "grn"));
    }

    frag.appendChild(
      UI().makeKpiGrid([
        {
          label: "动销商品数",
          value: `${k.active_sku_count || 0} 品`,
          sub: k.pending_abc_count
            ? `分级待核 ${k.pending_abc_count} 品`
            : `主力A ${k.a_count || 0} · 腰部B ${k.b_count || 0} · 长尾C ${k.c_count || 0}`,
          stripe: "b",
        },
        {
          label: "前 3 热销品占比",
          value: k.top3_concentration_pct != null ? UI().fmtPct(k.top3_concentration_pct) : "待核",
          sub: k.top3_concentration_pct != null ? "头部商品集中度" : "缺售后或无单品归属",
          stripe: "b",
        },
        {
          label: "整体终端铺货率",
          value: UI().fmtPct(k.overall_distribution_pct),
          sub: `未铺货机会门店 ${k.opportunity_store_count || 0} 家`,
          stripe: "g",
        },
        k.missing_cost_sku_count !== undefined
          ? {
              label: "缺进价成本商品",
              value: `${k.missing_cost_sku_count} 个`,
              sub: "缺成本处绝不按 0 估算",
              stripe: k.missing_cost_sku_count > 0 ? "y" : "g",
            }
          : {
              label: "权限范围",
              value: "不含进价成本",
              sub: "当前岗位不展示进价与毛利",
              stripe: "n",
            },
      ]),
    );

    const paretoHost = UI().el("div", "m-chart-box");
    frag.appendChild(
      UI().makeCard("热销商品贡献榜（TOP 10）", {
        sub: "蓝柱=净销售 · 折线=累计占比%",
        bodyNode: paretoHost,
      }).card,
    );

    const pq = d.product_quadrant || {};
    const quadHost = UI().el("div", "");
    frag.appendChild(
      UI().makeCard("商品贡献与铺货四象限", {
        sub: `中位线按全部 ${pq.median_population_count || (pq.items || []).length} 个商品计算`,
        bodyNode: quadHost,
      }).card,
    );

    // 商品动销卡片流（默认折叠 0 动销，品名优先绝不把条码当主标题）
    const skuListHost = UI().el("div", "");
    const toggleBtn =
      zeroCount > 0 && hasPos
        ? UI().el(
            "button",
            "m-btn m-btn-ghost m-btn-sm",
            ctx.showZeroSkus ? `隐藏 ${zeroCount} 个 0 动销品` : `显示 0 动销品 (${zeroCount})`,
          )
        : null;
    if (toggleBtn) toggleBtn.type = "button";

    frag.appendChild(UI().makeSecTitle("商品动销卡片流", "品名优先 · 支持波动归因"));
    frag.appendChild(
      UI().makeCard("商品动销明细", {
        sub: zeroCount > 0 && hasPos && !ctx.showZeroSkus ? `已自动折叠 ${zeroCount} 个 0 动销品` : `共 ${items.length} 品`,
        rightNode: toggleBtn,
        bodyNode: skuListHost,
      }).card,
    );

    // 未铺货机会门店
    frag.appendChild(
      UI().makeCard("未铺货机会门店", {
        sub: `共 ${(d.opportunity_stores || []).length} 家`,
        bodyNode: UI().makeExpandableList(
          d.opportunity_stores || [],
          (o) =>
            UI().makeBizCard({
              title: o.customer_name || "-",
              sub: `区域/线路：${o.dim_node_name || "-"}`,
              badge: { text: "未铺货", cls: "p-o" },
            }),
          { defaultRows: 6, emptyText: "全部监控门店均已铺货" },
        ),
      }).card,
    );

    // 商品热力
    const useTrendHeat =
      d.heatmap_mode !== "dimension" &&
      d.sku_trend_heatmap &&
      Array.isArray(d.sku_trend_heatmap.rows) &&
      d.sku_trend_heatmap.rows.length > 0;
    const prHeatTitle =
      d.heatmap_mode === "dimension"
        ? "区域 × 热销商品动销热力"
        : useTrendHeat
          ? "热销商品 × 近期日动销热力"
          : "品类 × 热销商品动销热力";
    const heatHost = UI().el("div", "");
    frag.appendChild(UI().makeCard(prHeatTitle, { bodyNode: heatHost }).card);

    container.replaceChildren(frag);

    function paintProductDynamic() {
      const filteredItems =
        !ctx.showZeroSkus && hasPos
          ? items.filter((x) => x.net_sales_cents == null || Number(x.net_sales_cents) !== 0)
          : items;
      skuListHost.replaceChildren(
        UI().makeExpandableList(
          filteredItems,
          (x) => {
            const pd = UI().productDisplay(x.sku, x.product_name);
            const subParts = [x.base_category, pd.sub].filter(Boolean);
            const metrics = [
              { k: "净销售额", v: x.net_sales_cents != null ? UI().fmtYuan(x.net_sales_cents) : "待核" },
              { k: "销售占比", v: x.share_pct != null ? UI().fmtPct(x.share_pct) : "待核" },
              { k: "铺货率", v: `${UI().fmtPct(x.distribution_pct)} (${x.ordered_terminals || 0}店)` },
            ];
            if (hasGp) {
              metrics.push({
                k: "毛利一 / 毛利率",
                v:
                  x.gross_profit_one_cents != null
                    ? `${UI().fmtWan(x.gross_profit_one_cents)} (${UI().fmtPct(x.gross_margin_one_pct)})`
                    : "毛利待核",
              });
            }
            const attrBtn = UI().makeIconBtn("m-btn m-btn-ghost m-btn-sm", "pulse", "波动归因", 13);
            attrBtn.addEventListener("click", () =>
              UI().openAttributionSheet(ctx.filters, x.sku, x.product_name || x.sku),
            );
            const trendText =
              x.recent_7d_daily_cents != null && x.period_daily_cents != null
                ? `近7日日均 ${UI().fmtWan(x.recent_7d_daily_cents)} / 期间 ${UI().fmtWan(x.period_daily_cents)}`
                : "日均趋势待核";
            return UI().makeBizCard({
              title: pd.title,
              sub: subParts.join(" · "),
              badge: {
                text: `${x.abc_class || "待核"} 类`,
                cls: x.abc_class === "A" ? "p-g" : x.abc_class === "B" ? "p-b" : x.abc_class === "待核" ? "p-o" : "p-n",
              },
              metrics,
              footLeft: trendText,
              footRight: attrBtn,
            });
          },
          { defaultRows: 8, emptyText: "暂无动销商品" },
        ),
      );

      const qItems = pq.items || [];
      const filteredQ =
        !ctx.showZeroSkus && hasPos
          ? qItems.filter((x) => x.net_sales_cents == null || Number(x.net_sales_cents) !== 0)
          : qItems;
      MC().quadrantSection(quadHost, {
        rows: filteredQ
          .filter((x) => x.share_pct != null && x.distribution_pct != null)
          .map((x) => {
            const pd = UI().productDisplay(x.sku, x.product_name);
            return {
              label: pd.title,
              fullLabel: pd.title,
              subtitle: pd.sub,
              x: x.share_pct,
              y: x.distribution_pct,
              size: x.ordered_terminals,
              quadrant: x.quadrant,
            };
          }),
        xMedian: pq.x_median,
        yMedian: pq.y_median,
        xLabel: "销售占比",
        yLabel: "终端铺货率",
        quadLabels: ["核心主力品", "高铺低占品", "集中高单品", "长尾待核品"],
        formatX: (v) => `${Number(v).toFixed(1)}%`,
        formatY: (v) => `${Number(v).toFixed(1)}%`,
        defaultRows: 6,
      });
    }

    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        ctx.showZeroSkus = !ctx.showZeroSkus;
        toggleBtn.textContent = ctx.showZeroSkus
          ? `隐藏 ${zeroCount} 个 0 动销品`
          : `显示 0 动销品 (${zeroCount})`;
        paintProductDynamic();
      });
    }

    MC().pareto(paretoHost, { rows: d.pareto || [] });
    paintProductDynamic();

    if (useTrendHeat) {
      MC().heatmapCard(heatHost, {
        cols: d.sku_trend_heatmap.cols || [],
        rows: d.sku_trend_heatmap.rows || [],
      });
    } else {
      const heatCols =
        d.heatmap_col_labels && d.heatmap_col_labels.length ? d.heatmap_col_labels : d.heatmap_cols || [];
      MC().heatmapCard(heatHost, {
        cols: heatCols,
        rows: d.heatmap_rows || d.category_sku_heatmap || [],
      });
    }
  }

  // ── 视角 4：更多九宫格中心（动态按当前岗位 boot.tabs 展示，未开通走 WorkBuddy 2步指引）──
  function renderMoreHub(container, ctx) {
    const boot = ctx.boot || {};
    const tabs = boot.tabs || [];
    const moreOrder = ["target-profit", "weekly", "efficiency", "finance", "procurement", "fulfillment", "expenses-roi", "data-ontology"];
    const tabMap = new Map(tabs.map((t) => [t.id, t]));
    const visibleMore = moreOrder.filter((id) => tabMap.has(id)).map((id) => tabMap.get(id));

    const frag = document.createDocumentFragment();
    frag.appendChild(UI().makeSecTitle("全部经营视角", "仅展示当前岗位有权查看的模块"));

    const grid = UI().el("div", "m-more-grid");
    visibleMore.forEach((t) => {
      const isLocked = t.status === "locked";
      const tile = UI().el("button", `m-more-tile${isLocked ? " locked" : ""}`);
      tile.type = "button";
      tile.dataset.moreTab = t.id;

      const top = UI().el("div", "m-more-tile-top");
      const icoSpan = UI().el("span", "m-more-ico");
      icoSpan.appendChild(UI().makeIcon(UI().TAB_ICONS[t.id] || t.id || "chart", 18));
      top.appendChild(icoSpan);
      if (isLocked) {
        top.appendChild(UI().makePill("待开通", "p-n"));
      } else if (t.badge_count > 0) {
        top.appendChild(
          UI().makePill(
            String(t.badge_count),
            t.badge_level === "danger" ? "p-r" : t.badge_level === "warn" ? "p-o" : "p-b",
          ),
        );
      } else if (t.status === "partial") {
        top.appendChild(UI().makePill("部分可用", "p-o"));
      } else {
        top.appendChild(UI().makePill("已开通", "p-g"));
      }
      tile.appendChild(top);
      tile.appendChild(UI().el("div", "m-more-name", UI().bizTabTitle(t)));
      tile.appendChild(UI().el("div", "m-more-desc", UI().BIZ_TAB_DESCS[t.id] || "查看经营分析"));

      tile.addEventListener("click", () => {
        if (isLocked) {
          UI().openLockedTabGuide(t);
        } else {
          ctx.goTab(t.id);
        }
      });
      grid.appendChild(tile);
    });
    frag.appendChild(grid);

    // 账号信息与切回电脑版入口
    const roleLabel = UI().ROLE_LABELS[boot.role] || boot.role || "";
    const infoKv = UI().el("div", "m-kv-list");
    [
      ["数据来源", boot.tenant_source || "-"],
      ["当前账号", `${boot.user_id || "-"}（${roleLabel}）`],
      ["演示只读态", boot.is_demo ? "是（演示模式只读）" : "否（企业正式身份）"],
    ].forEach(([k, v]) => {
      const r = UI().el("div", "m-kv-row");
      r.appendChild(UI().el("span", "m-kv-k", k));
      r.appendChild(UI().el("span", "m-kv-v", v));
      infoKv.appendChild(r);
    });

    const pcBtn = UI().el("a", "m-btn m-btn-ghost m-btn-full");
    pcBtn.appendChild(UI().makeIcon("monitor", 15));
    pcBtn.appendChild(UI().el("span", "", "切回电脑版完整驾驶舱"));
    pcBtn.id = "m-switch-desktop";
    const pcHref =
      global.SMBAPI && typeof global.SMBAPI.buildSwitchUrl === "function"
        ? global.SMBAPI.buildSwitchUrl("/cockpit?desktop=1")
        : global.SMBAPI
          ? global.SMBAPI.withDemo("/cockpit?desktop=1")
          : "/cockpit?desktop=1";
    pcBtn.setAttribute("href", pcHref);
    pcBtn.style.textDecoration = "none";
    pcBtn.style.marginTop = "10px";
    pcBtn.addEventListener("click", () => {
      try {
        global.sessionStorage.setItem("smb_mobile_banner_dismissed", "1");
      } catch (_e) {
        /* ignore */
      }
    });

    const acctCard = UI().makeCard("当前身份与双端切换", { bodyNode: infoKv });
    acctCard.body.appendChild(pcBtn);
    frag.appendChild(acctCard.card);

    container.replaceChildren(frag);
  }

  // ── 视角 5：周度看板（WO-48B）──
  function renderWeekly(container, env) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("周度看板", env.availability));
      return;
    }
    const d = env.data || {};
    const lk = d.latest_week_kpi || {};
    const weeks = d.weeks || [];
    const hasGp = weeks.some((w) => w.gross_profit_one_cents !== undefined);
    const frag = document.createDocumentFragment();

    const qoqTxt =
      lk.qoq_daily_avg_pct != null
        ? `周环比 ${lk.qoq_daily_avg_pct > 0 ? "+" : ""}${lk.qoq_daily_avg_pct}%`
        : "首周无环比或待核";
    frag.appendChild(
      UI().makeVerdict(
        `最近自然周：${lk.week_label || "—"}`,
        `最新周净销售 ${UI().fmtYuan(lk.net_sales_cents)}（日均 ${UI().fmtYuan(lk.daily_avg_net_sales_cents)}，${qoqTxt}）；不足 7 天的残周自动折算日均对比，各周合计与期间总额分毫不差。`,
        lk.qoq_daily_avg_pct != null && lk.qoq_daily_avg_pct < 0 ? "org" : "grn",
      ),
    );

    frag.appendChild(
      UI().makeKpiGrid([
        {
          label: "最新周净销售",
          value: UI().fmtYuan(lk.net_sales_cents),
          sub: `${lk.week_label || "—"}（${lk.days_in_week || 0}天）`,
          stripe: "b",
        },
        {
          label: "最新周日均净销",
          value: UI().fmtYuan(lk.daily_avg_net_sales_cents),
          sub: qoqTxt,
          valCls: lk.qoq_daily_avg_pct == null ? "" : lk.qoq_daily_avg_pct < 0 ? "neg" : "pos",
          stripe: lk.qoq_daily_avg_pct == null ? "b" : lk.qoq_daily_avg_pct < 0 ? "r" : "g",
        },
        {
          label: "期间净销售总计",
          value: UI().fmtYuan(d.period_net_sales_cents),
          sub: d.period_net_sales_cents != null ? "各周汇总与期间总额一致" : "售后覆盖不全，期间净销待核",
          stripe: "g",
        },
        {
          label: "最新周有单门店",
          value: `${lk.store_count || 0} 家`,
          sub: `有效订单 ${lk.order_count || 0} 单`,
          stripe: "b",
        },
      ]),
    );

    const chartHost = UI().el("div", "m-chart-box");
    frag.appendChild(
      UI().makeCard("周节奏趋势（日均净销 vs 门店数）", {
        sub: "残周已按实际天数折算日均",
        bodyNode: chartHost,
      }).card,
    );

    frag.appendChild(UI().makeSecTitle("自然周经营明细", `共 ${weeks.length} 周`));
    frag.appendChild(
      UI().makeCard("分周经营卡片", {
        bodyNode: UI().makeExpandableList(
          weeks.slice().reverse(),
          (w) => {
            const metrics = [
              { k: "净销售额", v: UI().fmtYuan(w.net_sales_cents) },
              { k: "日均净销", v: UI().fmtYuan(w.daily_avg_net_sales_cents) },
              { k: "退货率", v: UI().fmtPct(w.return_rate_pct) },
              { k: "单数 / 门店", v: `${w.order_count || 0}单 / ${w.store_count || 0}店` },
            ];
            if (hasGp) {
              metrics.push({
                k: "已核毛利一",
                v: w.gross_profit_one_cents != null ? UI().fmtYuan(w.gross_profit_one_cents) : "毛利待核",
              });
              metrics.push({ k: "毛利率", v: UI().fmtPct(w.gross_margin_one_pct) });
            }
            return UI().makeBizCard({
              title: `${w.week_label || "-"}`,
              sub: `${w.week_start || ""} ~ ${w.week_end || ""}（${w.days_in_week || 0}天）`,
              badge: w.is_partial_week ? { text: "残周折算", cls: "p-o" } : { text: "完整周", cls: "p-g" },
              metrics,
            });
          },
          { defaultRows: 6, emptyText: "暂无自然周明细" },
        ),
      }).card,
    );

    const isRouteMat = d.matrix_mode === "dimension" || d.matrix_mode === "order_route";
    const dimHeatHost = UI().el("div", "");
    frag.appendChild(
      UI().makeCard(isRouteMat ? "区域 / 线路 × 自然周热力" : "头部门店 × 自然周热力", {
        sub: d.matrix_mode === "order_route" ? "来自销售单区域" : "连续下滑自动置顶预警",
        bodyNode: dimHeatHost,
      }).card,
    );

    const skuHeatHost = UI().el("div", "");
    frag.appendChild(
      UI().makeCard("热销商品 × 自然周动销热力", {
        sub: "TOP 15 热销品",
        bodyNode: skuHeatHost,
      }).card,
    );

    container.replaceChildren(frag);

    const wLabels = weeks.map((w) => w.week_label);
    MC().barLine(chartHost, {
      rows: weeks.map((w) => ({
        label: w.week_label,
        fullLabel: w.week_label,
        subtitle: w.is_partial ? "残周按有交易日折算日均" : "",
        barValue: w.daily_avg_net_sales_cents,
        lineValue: w.store_count,
      })),
      barName: "日均净销售",
      lineName: "有单门店数",
      lineColor: "#e8780c",
    });
    MC().heatmapCard(dimHeatHost, { cols: wLabels, rows: d.dimension_week_matrix || [] });
    MC().heatmapCard(skuHeatHost, { cols: wLabels, rows: d.sku_week_matrix || [] });
  }

  // ── 视角 6：人效排行（WO-48B：兼容开单人只读派生 / 业务员本人 / 正式片区团队三态）──
  function renderEfficiency(container, env) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("人效排行", env.availability));
      return;
    }
    const d = env.data || {};
    const frag = document.createDocumentFragment();

    // 1. 开单人只读派生视图
    if (d.scope === "order_taker_derived") {
      const tk = d.team_kpi || {};
      const reps = d.rep_rows || [];
      const hasGp = reps.some((r) => r.gross_profit_one_cents !== undefined);
      frag.appendChild(
        UI().makeVerdict(
          "开单人业绩只读视图",
          "当前按销售单上的开单人统计产出，不等同于正式片区管辖考核；让 WorkBuddy 导入「业务员片区管辖表」后自动升级为完整片区人效。",
          "org",
          UI().makePill("只读派生", "p-o"),
        ),
      );
      frag.appendChild(
        UI().makeKpiGrid([
          { label: "参与开单人数", value: `${tk.active_rep_count || 0} 人`, sub: "按期间开单人去重", stripe: "b" },
          {
            label: "期间团队净销售",
            value: UI().fmtYuan(tk.team_net_sales_cents),
            sub: tk.team_gross_sales_cents != null ? `退前开单 ${UI().fmtYuan(tk.team_gross_sales_cents)}` : "待核",
            stripe: "b",
          },
          { label: "有效开单笔数", value: `${tk.valid_order_count || 0} 单`, sub: "已确认销售订单", stripe: "g" },
          { label: "覆盖有单门店", value: `${tk.active_store_count || 0} 家`, sub: "期间产生开单门店", stripe: "g" },
        ]),
      );

      const rankHost = UI().el("div", "");
      frag.appendChild(UI().makeCard("开单人销售额排行", { sub: "退前开单销售额", bodyNode: rankHost }).card);

      const quadHost = UI().el("div", "");
      frag.appendChild(UI().makeCard("开单人产出四象限", { sub: "覆盖门店 × 开单金额", bodyNode: quadHost }).card);

      frag.appendChild(
        UI().makeCard("开单人产出卡片流", {
          sub: `共 ${reps.length} 人 · 只读统计未改权限表`,
          bodyNode: UI().makeExpandableList(
            reps,
            (r) => {
              const metrics = [
                { k: "开单销售额", v: UI().fmtYuan(r.gross_sales_cents) },
                { k: "订单 / 门店", v: `${r.order_count || 0}单 / ${r.ordered_terminals || 0}店` },
                { k: "店均产出", v: r.avg_store_output_cents != null ? UI().fmtYuan(r.avg_store_output_cents) : "-" },
              ];
              if (hasGp) {
                metrics.push({
                  k: "毛利一 / 率",
                  v:
                    r.gross_profit_one_cents != null
                      ? `${UI().fmtWan(r.gross_profit_one_cents)} (${UI().fmtPct(r.gross_margin_one_pct)})`
                      : "毛利待核",
                });
              }
              return UI().makeBizCard({
                title: String(r.rep_name || r.rep_user_id || "-"),
                sub: `动销 ${r.active_skus || 0} 品 · 单均 ${r.avg_order_cents != null ? UI().fmtYuan(r.avg_order_cents) : "-"}`,
                metrics,
              });
            },
            { defaultRows: 8, emptyText: "暂无开单记录" },
          ),
        }).card,
      );

      container.replaceChildren(frag);
      MC().hbar(rankHost, {
        rows: reps.slice(0, 15).map((r) => ({ label: r.rep_name || r.rep_user_id, value: r.gross_sales_cents })),
        maxRows: 8,
      });
      const q = d.quadrant || {};
      MC().quadrantSection(quadHost, {
        rows: (q.items || []).map((r) => ({
          label: r.rep_name || r.rep_user_id,
          fullLabel: r.rep_name || r.rep_user_id,
          x: r.ordered_terminals,
          y: r.gross_sales_cents,
          size: r.active_skus,
          quadrant: r.quadrant,
        })),
        xMedian: q.x_median,
        yMedian: q.y_median,
        xLabel: "覆盖有单门店",
        yLabel: "期间开单额",
        quadLabels: ["高产稳健开单人", "大单集中开单人", "广覆待提开单人", "起步跟进开单人"],
        formatX: (v) => `${v} 家`,
        formatY: UI().fmtYuan,
        defaultRows: 6,
      });
      return;
    }

    // 2. 业务员本人视角
    if (d.scope === "self") {
      const s = d.self_kpi || {};
      frag.appendChild(
        UI().makeVerdict(
          "我的负责门店业绩",
          "仅展示您本人负责管辖门店的经营产出与自然周趋势。",
          "grn",
          UI().makePill("本人视角", "p-b"),
        ),
      );
      frag.appendChild(
        UI().makeKpiGrid([
          { label: "本人净销售额", value: UI().fmtYuan(s.net_sales_cents), sub: `有效订单 ${s.order_count || 0} 单`, stripe: "b" },
          {
            label: "终端开单率",
            value: UI().fmtPct(s.terminal_open_rate_pct),
            sub: `有单 ${s.ordered_terminals || 0} / 管辖 ${s.managed_terminals || 0} 家`,
            stripe: "g",
          },
          {
            label: "单店平均产值",
            value: s.avg_store_output_cents != null ? UI().fmtYuan(s.avg_store_output_cents) : "待核",
            sub: `动销 ${s.active_skus || 0} 品 · 退货率 ${UI().fmtPct(s.return_rate_pct)}`,
            stripe: "b",
          },
          {
            label: "门店结构",
            value: `新${s.new_stores || 0} 活${s.active_stores || 0} 沉${s.silent_stores || 0}`,
            sub: `已核现场记录 ${s.verified_fact_count || 0} 条`,
            stripe: "y",
          },
        ]),
      );
      const heatHost = UI().el("div", "");
      frag.appendChild(UI().makeCard("本人自然周产出趋势", { bodyNode: heatHost }).card);
      container.replaceChildren(frag);
      MC().heatmapCard(heatHost, { cols: d.week_labels || [], rows: d.weekly_matrix || [] });
      return;
    }

    // 3. 正式团队人效视图
    const tk = d.team_kpi || {};
    const reps = d.rep_rows || [];
    const hasGp = reps.some((r) => r.gross_profit_one_cents !== undefined);
    frag.appendChild(
      UI().makeVerdict(
        "团队人效摘要",
        `在岗业务员 ${tk.active_rep_count || 0} 人，团队去重净销 ${UI().fmtYuan(tk.team_net_sales_cents)}，团队终端开单率 ${UI().fmtPct(tk.team_terminal_open_rate_pct)}（共管门店独立核算、团队总额严格去重）。`,
        "grn",
      ),
    );
    frag.appendChild(
      UI().makeKpiGrid([
        {
          label: "在岗人数 / 团队净销",
          value: `${tk.active_rep_count || 0} 人`,
          sub: `去重总额 ${UI().fmtYuan(tk.team_net_sales_cents)}`,
          stripe: "b",
        },
        {
          label: "人均净销售额",
          value: UI().fmtYuan(tk.avg_net_sales_per_rep_cents),
          sub: `人均 ${tk.avg_orders_per_rep || 0} 单 · 管店 ${tk.avg_terminals_per_rep || 0} 家`,
          stripe: "b",
        },
        {
          label: "团队终端开单率",
          value: UI().fmtPct(tk.team_terminal_open_rate_pct),
          sub: `单店产出 ${tk.avg_store_output_cents != null ? UI().fmtYuan(tk.avg_store_output_cents) : "待核"}`,
          stripe: "g",
        },
        tk.team_gross_profit_one_cents !== undefined
          ? {
              label: "人均已核毛利一",
              value:
                tk.avg_gross_profit_one_per_rep_cents != null
                  ? UI().fmtYuan(tk.avg_gross_profit_one_per_rep_cents)
                  : "毛利待核",
              sub:
                tk.team_gross_profit_one_cents != null
                  ? `团队毛利一 ${UI().fmtWan(tk.team_gross_profit_one_cents)}`
                  : `全部 ${tk.missing_cost_rows || 0} 行缺成本`,
              stripe: "y",
            }
          : {
              label: "人均新开店",
              value: `${tk.avg_new_stores_per_rep || 0} 家`,
              sub: "当前岗位不展示进价与毛利",
              stripe: "n",
            },
      ]),
    );

    const rankHost = UI().el("div", "");
    frag.appendChild(UI().makeCard("业务员净销售排行", { bodyNode: rankHost }).card);

    const quadHost = UI().el("div", "");
    frag.appendChild(UI().makeCard("业务员人效四象限", { sub: "管辖门店 × 净销售额", bodyNode: quadHost }).card);

    const heatHost = UI().el("div", "");
    frag.appendChild(UI().makeCard("业务员 × 自然周产出矩阵", { bodyNode: heatHost }).card);

    frag.appendChild(
      UI().makeCard("业务员人效卡片流", {
        sub: `共 ${reps.length} 人`,
        bodyNode: UI().makeExpandableList(
          reps,
          (r) => {
            const metrics = [
              { k: "净销售额", v: UI().fmtYuan(r.net_sales_cents) },
              { k: "开单率", v: `${UI().fmtPct(r.terminal_open_rate_pct)} (${r.ordered_terminals}/${r.managed_terminals})` },
              { k: "单店产值", v: r.avg_store_output_cents != null ? UI().fmtYuan(r.avg_store_output_cents) : "-" },
            ];
            if (hasGp) {
              metrics.push({
                k: "毛利一 / 率",
                v:
                  r.gross_profit_one_cents != null
                    ? `${UI().fmtWan(r.gross_profit_one_cents)} (${UI().fmtPct(r.gross_margin_one_pct)})`
                    : "毛利待核",
              });
            }
            return UI().makeBizCard({
              title: String(r.rep_name || r.rep_user_id || "-"),
              sub: `新${r.new_stores}/活${r.active_stores}/沉${r.silent_stores}/流${r.churn_risk_stores} · 动销 ${r.active_skus || 0} 品 · 退货率 ${UI().fmtPct(r.return_rate_pct)}`,
              metrics,
            });
          },
          { defaultRows: 8 },
        ),
      }).card,
    );

    container.replaceChildren(frag);

    const repNameById = new Map(
      reps.map((r) => [String(r.rep_user_id || ""), String(r.rep_name || r.rep_user_id || "-")]),
    );
    const rankRows =
      Array.isArray(d.ranking) && d.ranking.length
        ? d.ranking.map((r) => ({
            label: repNameById.get(String(r.rep_user_id || "")) || r.rep_name || r.rep_user_id || "-",
            value: r.net_sales_cents,
            pending: r.net_sales_cents == null,
          }))
        : reps.map((r) => ({
            label: r.rep_name || r.rep_user_id || "-",
            value: r.net_sales_cents,
            pending: r.net_sales_cents == null,
          }));
    MC().hbar(rankHost, {
      rows: rankRows,
      maxRows: 8,
    });
    const q = d.quadrant || {};
    MC().quadrantSection(quadHost, {
      rows: (q.items || []).map((r) => ({
        label: r.rep_name || r.rep_user_id,
        fullLabel: r.rep_name || r.rep_user_id,
        x: r.managed_terminals,
        y: r.net_sales_cents,
        size: r.active_skus,
        quadrant: r.quadrant,
      })),
      xMedian: q.x_median,
      yMedian: q.y_median,
      xLabel: "管辖门店数",
      yLabel: "期间净销售额",
      quadLabels: ["高产标杆", "深耕挖潜", "广覆低产", "待辅导"],
      formatX: (v) => `${v} 家`,
      formatY: UI().fmtYuan,
      defaultRows: 6,
    });
    MC().heatmapCard(heatHost, { cols: d.week_labels || [], rows: d.weekly_matrix || [] });
  }

  // ── 视角 7：毛利与应收（WO-48B，仅 boss/finance/admin 可见）──
  function renderFinance(container, env) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("毛利与应收", env.availability));
      return;
    }
    const d = env.data || {};
    const k = d.kpi || {};
    const b = d.blocks || {};
    const frag = document.createDocumentFragment();

    if (env.availability.status === "partial") {
      frag.appendChild(UI().makeMissBox("部分财务报表尚未接入", env.availability));
    }

    const gp1Item =
      k.gross_profit_one_cents == null
        ? {
            label: "毛利一",
            value: "毛利待核",
            sub: pendingProfitHint(k),
            stripe: "y",
          }
        : {
            label: k.cost_coverage_status === "partial" ? "已核毛利一(部分)" : "已核毛利一",
            value: UI().fmtYuan(k.gross_profit_one_cents),
            sub:
              k.cost_coverage_status === "partial"
                ? `毛利率 ${UI().fmtPct(k.gross_margin_one_pct)} · 缺成本 ${k.missing_cost_rows || 0} 行`
                : `毛利率 ${UI().fmtPct(k.gross_margin_one_pct)} · 成本齐全`,
            valCls: k.gross_profit_one_cents < 0 ? "neg" : "pos",
            stripe: k.gross_profit_one_cents < 0 ? "r" : "g",
          };

    const gp2Item =
      k.gross_profit_one_cents == null && b.fee_ledger_ready
        ? { label: "扣费后毛利二", value: "毛利待核", sub: pendingProfitHint(k), stripe: "y" }
        : b.fee_ledger_ready && k.gp2_applicable !== false
          ? {
              label: "扣费后毛利二",
              value: UI().fmtYuan(k.gross_profit_two_cents),
              sub: `补偿 ${UI().fmtWan(k.confirmed_comp_cents)} · 垫付 ${UI().fmtWan(k.advanced_cents)}`,
              valCls: k.gross_profit_two_cents < 0 ? "neg" : "pos",
              stripe: k.gross_profit_two_cents < 0 ? "r" : "g",
            }
          : {
              label: "扣费后毛利二",
              value: b.fee_ledger_ready ? "不适用当前筛选" : "待开通",
              sub: b.fee_ledger_ready ? "仅适用于无局部筛选的整月" : "补齐费用与返利台账后开通",
              stripe: "n",
            };

    frag.appendChild(
      UI().makeKpiGrid([
        {
          label: "期间净销售额",
          value: UI().fmtYuan(k.net_sales_cents),
          sub: `毛销 ${UI().fmtWan(k.gross_sales_cents)} · 退货 ${UI().fmtWan(k.returns_cents)}`,
          stripe: "b",
        },
        gp1Item,
        gp2Item,
        b.ar_ready
          ? {
              label: "最新应收余额",
              value: k.ar_balance_cents == null ? "待核" : UI().fmtYuan(k.ar_balance_cents),
              sub: `${k.ar_scope_note || k.ar_snapshot_date || "—"}${b.payments_ready ? ` · 收款 ${UI().fmtWan(k.payment_total_cents)}` : ""}`,
              stripe: "o",
            }
          : { label: "应收余额", value: "待开通", sub: "导入客户应收账款表后开通", stripe: "n" },
        k.working_capital_cents != null
          ? {
              label: "经营资金占用",
              value: UI().fmtYuan(k.working_capital_cents),
              sub: `91天+应收 ${k.ar_91_plus_cents != null ? UI().fmtWan(k.ar_91_plus_cents) : "待核"} · 0-7天应付 ${k.ap_due_7d_cents != null ? UI().fmtWan(k.ap_due_7d_cents) : "待核"}`,
              stripe: (k.ap_overdue_cents || 0) > 0 ? "r" : "b",
            }
          : {
              label: "经营资金占用",
              value: "待核",
              sub: k.known_inv_plus_ar_subtotal_cents != null
                ? `库存已核+应收 ${UI().fmtWan(k.known_inv_plus_ar_subtotal_cents)}（缺应付或未核库存）`
                : "补齐应付/账龄/库存成本后核算",
              stripe: "y",
            },
      ]),
    );

    const wfHost = UI().el("div", "m-chart-box");
    frag.appendChild(
      UI().makeCard("损益瀑布桥（毛销售 → 毛利一 → 毛利二）", {
        sub: "缺成本处严格标待核",
        bodyNode: wfHost,
      }).card,
    );

    const feeMixHost = (d.fee_mix || []).length ? UI().el("div", "") : null;
    if (feeMixHost) {
      frag.appendChild(UI().makeCard("期间费用构成", { bodyNode: feeMixHost }).card);
    } else if (d.fee_mix_scope_note) {
      frag.appendChild(
        UI().makeCard("期间费用构成", {
          sub: "整月全盘口径",
          bodyNode: UI().el("div", "m-empty", String(d.fee_mix_scope_note)),
        }).card,
      );
    }

    const dimTitle = d.dimension_margin_mode === "order_route" ? "区域 / 线路经营毛利" : "维度 / 线路已核毛利";
    frag.appendChild(
      UI().makeCard(dimTitle, {
        bodyNode: UI().makeExpandableList(
          d.dimension_margins || [],
          (r) =>
            UI().makeBizCard({
              title: r.node_name || "-",
              sub: r.missing_cost_rows > 0 ? `缺成本 ${r.missing_cost_rows} 行（涉及 ${UI().fmtYuan(r.missing_cost_revenue_cents)}）` : "成本齐全",
              metrics: [
                { k: "净销售额", v: UI().fmtYuan(r.net_sales_cents) },
                { k: "已核毛利一", v: r.gross_profit_one_cents != null ? UI().fmtYuan(r.gross_profit_one_cents) : "毛利待核" },
                { k: "毛利率", v: UI().fmtPct(r.gross_margin_one_pct) },
              ],
            }),
          { defaultRows: 8, emptyText: "导入含区域字段的销售单或配置线路维度后展示" },
        ),
      }).card,
    );

    if (b.ar_ready) {
      frag.appendChild(
        UI().makeCard("客户应收余额排行", {
          bodyNode: UI().makeExpandableList(
            d.ar_customers || [],
            (a) =>
              UI().makeBizCard({
                title: a.customer_name || "-",
                sub: `快照日：${a.snapshot_date || "-"}`,
                metrics: [{ k: "应收余额", v: UI().fmtYuan(a.balance_cents), cls: "warn" }],
              }),
            { defaultRows: 8, emptyText: "暂无客户应收明细" },
          ),
        }).card,
      );
    } else {
      frag.appendChild(
        UI().makeMissBox("客户应收账款", {
          missing_tables: ["std_ar_snapshots"],
          missing_dimensions: [],
          unlock_hint: "导入客户应收余额表后展示客户欠款排行",
        }),
      );
    }

    if ((d.recalc_diffs || []).length) {
      frag.appendChild(
        UI().makeCard("跨月反过账差异", {
          bodyNode: UI().makeExpandableList(
            d.recalc_diffs,
            (r) => {
              const lkWrap = UI().el("div", "m-chip-wrap");
              (r.changed_docs || []).forEach((it) => {
                lkWrap.appendChild(UI().makeDocLinkButton(it.doc_no || it.ref, it.detail_url, "evidence"));
              });
              return UI().makeBizCard({
                title: `${r.metric_name || "-"}（${r.period || "-"}）`,
                metrics: [
                  { k: "原冻结", v: UI().fmtYuan(r.old_value_cents) },
                  { k: "重算值", v: UI().fmtYuan(r.new_value_cents) },
                  { k: "差异", v: UI().fmtYuan(r.delta_cents), cls: r.delta_cents < 0 ? "neg" : "pos" },
                ],
                footLeft: lkWrap.childNodes.length ? lkWrap : "无关联变动单",
              });
            },
            { defaultRows: 6 },
          ),
        }).card,
      );
    }

    container.replaceChildren(frag);

    const wfRows = (d.waterfall || []).map((s) =>
      Object.assign({}, s, { displayLabel: UI().BIZ_WF_LABELS[s.label] || s.label }),
    );
    MC().waterfall(wfHost, { rows: wfRows });
    if (feeMixHost) {
      MC().donut(feeMixHost, { rows: d.fee_mix || [], formatValue: UI().fmtYuan, centerTitle: "费用合计" });
    }
  }

  // ── 视角 8：库存与采购（WO-48B：严格遵守 k.cost_visible，ops 绝不泄露成本估值）──
  function renderProcurement(container, env, ctx) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("库存与采购", env.availability));
      return;
    }
    const d = env.data || {};
    const k = d.kpi || {};
    const b = d.blocks || {};
    const costVisible = Boolean(k.cost_visible);
    const hasScope = Boolean(ctx.filters.warehouse || ctx.filters.sku);
    const frag = document.createDocumentFragment();

    frag.appendChild(
      UI().makeVerdict(
        "库存与采购摘要",
        b.stock_ready
          ? `当前缺货风险 ${k.stockout_risk || 0} 项、积压风险 ${k.overstock_risk || 0} 项、临期预警 ${k.near_expiry || 0} 项${hasScope ? "（已按所选仓库/商品同步重算）" : ""}。`
          : "尚未导入仓库库存快照，补表后自动诊断缺货、积压与临期风险。",
        (k.stockout_risk || 0) > 0 ? "red" : "grn",
      ),
    );

    frag.appendChild(
      UI().makeKpiGrid([
        b.stock_ready && k.stockout_risk != null
          ? {
              label: "缺货 / 积压 / 临期",
              value: `${k.stockout_risk}/${k.overstock_risk}/${k.near_expiry}`,
              sub: `健康 ${k.healthy || 0} 项${k.pending_available > 0 ? ` · 待核 ${k.pending_available}` : ""}`,
              stripe: k.stockout_risk > 0 ? "r" : "g",
            }
          : { label: "库存预警", value: "待开通", sub: "导入仓库库存快照后开通", stripe: "n" },
        costVisible
          ? {
              label: "最新库存估值",
              value: k.inventory_value_cents != null ? UI().fmtYuan(k.inventory_value_cents) : "未接入",
              sub: k.inventory_value_cents != null ? (k.missing_cost_skus ? `另有 ${k.missing_cost_skus} 品缺进价` : "成本齐全") : "待补商品进价",
              stripe: k.inventory_value_cents != null ? "b" : "n",
            }
          : { label: "库存估值", value: "已脱敏", sub: "当前岗位不展示进价", stripe: "n" },
        {
          label: "采购订单 / 供应商",
          value: `${k.po_count || 0} 单`,
          sub: `供应商 ${k.supplier_count || 0} 家`,
          stripe: "b",
        },
        costVisible && b.po_ready
          ? { label: "期间采购金额", value: UI().fmtYuan(k.total_po_amount_cents), sub: "按采购订单汇总", stripe: "b" }
          : {
              label: "采购金额",
              value: b.po_ready ? "已脱敏" : "未接入",
              sub: b.po_ready ? "当前岗位不展示进价" : "待补采购订单",
              stripe: "n",
            },
      ]),
    );

    const whDistRows = d.warehouse_distribution || [];
    const skuChartRows = d.sku_chart || [];
    const whHost = whDistRows.length ? UI().el("div", "") : null;
    if (whHost) {
      frag.appendChild(UI().makeCard("仓库可用库存分布", { bodyNode: whHost }).card);
    }

    const dosHost = skuChartRows.length ? UI().el("div", "m-chart-box") : null;
    const useQtyChart = Boolean(k.stock_chart_uses_qty || !costVisible || k.inventory_value_cents == null);
    if (dosHost) {
      frag.appendChild(
        UI().makeCard("重点商品库存与可售天数", {
          sub: useQtyChart ? "柱=可售数量 · 线=可售天数" : "柱=库存估值 · 线=可售天数",
          bodyNode: dosHost,
        }).card,
      );
    }
    if (!whHost && !dosHost) {
      frag.appendChild(
        UI().makeCard("仓库分布与周转走势", {
          bodyNode: UI().el("div", "m-empty", "当前条件下暂无可绘制的仓库分布或商品周转数据，请查看下方清单明细。"),
        }).card,
      );
    }

    const stockItems = d.stock_items || [];
    const stockTotalCnt = Number(d.stock_items_total_count || stockItems.length);
    if (b.stock_ready) {
      frag.appendChild(
        UI().makeCard("仓 × 品库存周转与效期", {
          sub: stockTotalCnt > stockItems.length ? `展示前 ${stockItems.length} 项 / 共 ${stockTotalCnt} 项` : `共 ${stockTotalCnt} 项`,
          bodyNode: UI().makeExpandableList(
            stockItems,
            (it) => {
              const pd = UI().productDisplay(it.sku, it.product_name);
              const stLabel = UI().STOCK_STATUS_LABELS[it.stock_status] || String(it.stock_status || "待核");
              return UI().makeBizCard({
                title: pd.title,
                sub: [it.warehouse_name, pd.sub].filter(Boolean).join(" · "),
                badge: {
                  text: stLabel,
                  cls: it.stock_status === "stockout_risk" ? "p-r" : it.stock_status === "overstock_risk" ? "p-o" : "p-g",
                },
                metrics: [
                  { k: "可售量", v: it.available != null ? String(it.available) : "待核" },
                  { k: "日均销", v: it.daily_avg_base_qty != null ? String(it.daily_avg_base_qty) : "-" },
                  { k: "可售天数", v: it.days_of_supply != null ? `${it.days_of_supply} 天` : "缺依据" },
                ],
                footLeft: `效期判断：${it.expiry_status || "-"}`,
              });
            },
            { defaultRows: 8, emptyText: "暂无库存快照" },
          ),
        }).card,
      );
    } else {
      frag.appendChild(
        UI().makeMissBox("仓库库存快照", {
          missing_tables: ["std_inventory_snapshots"],
          missing_dimensions: [],
          unlock_hint: "导入库存查询表解锁周转分析",
        }),
      );
    }

    if (b.po_ready) {
      frag.appendChild(
        UI().makeCard("采购订单与供应商明细", {
          bodyNode: UI().makeExpandableList(
            d.purchase_orders || [],
            (p) => {
              const metrics = [
                { k: "明细行数", v: `${p.line_count || 0} 行` },
                { k: "基础数量", v: String(p.total_base_qty || 0) },
              ];
              if (costVisible) {
                metrics.push({ k: "订单金额", v: UI().fmtYuan(p.amount_cents) });
                metrics.push({
                  k: "进价区间",
                  v: `${UI().fmtYuan(p.min_unit_price_cents)}~${UI().fmtYuan(p.max_unit_price_cents)}`,
                });
              }
              return UI().makeBizCard({
                title: p.supplier_name || "-",
                sub: `采购日期：${p.business_date || "-"}`,
                metrics,
                footLeft: UI().makeDocLinkButton(p.doc_no, p.detail_url, "evidence"),
                footRight: "点击查原单 ›",
              });
            },
            { defaultRows: 8, emptyText: "期间暂无采购单" },
          ),
        }).card,
      );
    } else {
      frag.appendChild(
        UI().makeMissBox("采购订单明细", {
          missing_tables: ["std_purchase_orders"],
          missing_dimensions: [],
          unlock_hint: "导入采购订单解锁进价追踪",
        }),
      );
    }

    container.replaceChildren(frag);

    if (whHost) MC().donut(whHost, { rows: whDistRows, centerTitle: "总可用量" });
    if (dosHost) {
      MC().barLine(dosHost, {
        rows: skuChartRows.slice(0, 10).map((r) => {
          const disp = String(r.display_label || r.label || "").trim();
          return {
            label: disp,
            fullLabel: disp,
            subtitle: r.display_label && r.display_label !== r.label ? `条码：${r.label}` : "",
            barValue: r.barValue,
            lineValue: r.lineValue,
          };
        }),
        barName: useQtyChart ? "可售数量" : "库存估值",
        lineName: "可售天数",
        lineUnit: "天",
        formatBar: useQtyChart ? (v) => String(v) : UI().fmtYuan,
        barShort: useQtyChart ? (v) => String(Math.round(Number(v))) : (v) => UI().fmtShortYuan(v),
      });
    }
  }

  // ── 视角 9：仓配与盘点（WO-48B）──
  function renderFulfillment(container, env) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("仓配与盘点", env.availability));
      return;
    }
    const d = env.data || {};
    const k = d.kpi || {};
    const b = d.blocks || {};
    const frag = document.createDocumentFragment();

    if (env.availability.status === "partial") {
      frag.appendChild(UI().makeMissBox("部分仓配报表尚未接入", env.availability));
    }

    const shippedItem =
      k.shipped_base_qty != null
        ? { label: "实发基础量", value: String(k.shipped_base_qty), sub: `订发达成 ${UI().fmtPct(k.fulfill_rate_pct)}`, stripe: "b" }
        : k.evidenced_shipped_base_qty != null
          ? {
              label: "全量实发",
              value: "待核",
              sub: `已证实发 ${k.evidenced_shipped_base_qty} · 缺 ${k.uncovered_order_count || 0} 单交接`,
              valCls: "warn",
              stripe: "o",
            }
          : { label: "实发基础量", value: "待核", sub: "缺出库凭据", stripe: "n" };

    frag.appendChild(
      UI().makeKpiGrid([
        {
          label: "订货基础量",
          value: k.ordered_base_qty != null ? String(k.ordered_base_qty) : "待核",
          sub: k.total_order_lines ? `已证交接 ${k.covered_order_lines || 0}/${k.total_order_lines} 行` : "缺期间订单行",
          stripe: "b",
        },
        shippedItem,
        {
          label: "签收基础量",
          value: k.signed_base_qty != null ? String(k.signed_base_qty) : "待核",
          sub: k.shortage_base_qty != null ? `发后短缺 ${k.shortage_base_qty}` : "任一缺签收即标待核",
          stripe: "g",
        },
        {
          label: "盘点差异 / 冲突",
          value: `${k.count_diff_items || 0} / ${k.carrier_conflict_count || 0}`,
          sub: `净发货 ${k.net_shipped_base_qty != null ? k.net_shipped_base_qty : "待核"}`,
          stripe: (k.carrier_conflict_count || 0) > 0 ? "r" : "y",
        },
      ]),
    );

    const funnelHost = UI().el("div", "");
    frag.appendChild(UI().makeCard("订 / 发 / 签 / 净发四段对照", { bodyNode: funnelHost }).card);

    if ((d.uncovered_orders || []).length) {
      frag.appendChild(
        UI().makeCard("缺出库交接凭据的订单", {
          bodyNode: UI().makeExpandableList(
            d.uncovered_orders,
            (u) =>
              UI().makeBizCard({
                title: u.customer_name || "-",
                sub: `业务日期：${u.business_date || "-"}`,
                badge: { text: "缺出库交接", cls: "p-o" },
                metrics: [{ k: "订货基础量", v: String(u.ordered_base_qty || 0) }],
                footLeft: UI().makeDocLinkButton(u.doc_no, u.detail_url, "sales_order"),
              }),
            { defaultRows: 6 },
          ),
        }).card,
      );
    }

    frag.appendChild(
      UI().makeCard("原单商品行履约对照", {
        bodyNode: UI().makeExpandableList(
          d.order_line_fulfillment || [],
          (ol) => {
            const pd = UI().productDisplay(ol.sku, ol.product_name);
            return UI().makeBizCard({
              title: pd.title,
              sub: [ol.business_date, pd.sub].filter(Boolean).join(" · "),
              badge: { text: ol.delivery_covered ? "已覆盖" : "缺交接", cls: ol.delivery_covered ? "p-g" : "p-o" },
              metrics: [
                { k: "订货 / 已发", v: `${ol.ordered_base_qty} / ${ol.evidenced_shipped_base_qty}` },
                { k: "签收量", v: ol.signed_base_qty != null ? String(ol.signed_base_qty) : "待核" },
                { k: "发后短缺", v: ol.shortage_base_qty != null ? String(ol.shortage_base_qty) : "待核" },
              ],
              footLeft: UI().makeDocLinkButton(ol.doc_no, ol.detail_url, "sales_order"),
            });
          },
          { defaultRows: 8, emptyText: "暂无期间订单行" },
        ),
      }).card,
    );

    const retRankHost = UI().el("div", "");
    frag.appendChild(UI().makeCard("退货率排行", { sub: "按销退 ÷ 毛销售额计算", bodyNode: retRankHost }).card);

    if (b.counts_ready) {
      frag.appendChild(
        UI().makeCard("单仓盘点与应存差异", {
          bodyNode: UI().makeExpandableList(
            d.count_differences || [],
            (c) =>
              UI().makeBizCard({
                title: `${c.warehouse_name || "-"} · ${c.sku || "-"}`,
                sub: `盘点日期：${c.business_date || "-"}`,
                metrics: [
                  { k: "应存", v: c.expected != null ? String(c.expected) : "待核" },
                  { k: "实盘", v: String(c.counted_qty) },
                  {
                    k: "盈亏差异",
                    v: c.difference != null ? String(c.difference) : "待核",
                    cls: c.difference < 0 ? "neg" : c.difference > 0 ? "pos" : "",
                  },
                ],
                footLeft: UI().makeDocLinkButton(c.doc_no, c.detail_url, "evidence"),
              }),
            { defaultRows: 6, emptyText: "暂无盘点差异单" },
          ),
        }).card,
      );
    } else {
      frag.appendChild(
        UI().makeMissBox("仓库盘点单", {
          missing_tables: ["std_stock_counts"],
          missing_dimensions: [],
          unlock_hint: "导入盘点单解锁应存差异核对",
        }),
      );
    }

    container.replaceChildren(frag);
    MC().funnelCompare(funnelHost, { rows: d.funnel || [] });
    MC().hbar(retRankHost, {
      rows: (d.return_rate_ranking || []).map((r) => ({ label: r.name, value: r.return_rate_pct })),
      formatValue: (v, r) => (r.pending || v == null ? "待核" : `${Number(v).toFixed(2)}%`),
      emptyText: "暂无销售退货排行记录",
    });
  }

  // ── 视角 10：费用与返利（WO-48B，仅 boss/finance/admin 可见）──
  function renderExpensesRoi(container, env) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("费用与返利", env.availability));
      return;
    }
    const d = env.data || {};
    const k = d.kpi || {};
    const b = d.blocks || {};
    const frag = document.createDocumentFragment();

    if (env.availability.status === "partial") {
      frag.appendChild(UI().makeMissBox("部分费用与结算报表尚未接入", env.availability));
    }

    frag.appendChild(
      UI().makeKpiGrid([
        {
          label: k.fee_rate_applicable === false ? "已确认费用(全司)" : "已确认费用总额",
          value: b.fees_ready ? UI().fmtYuan(k.total_fee_cents) : "待开通",
          sub: !b.fees_ready
            ? "导入费用明细单后开通"
            : k.fee_rate_applicable === false
              ? "局部筛选下不计全盘费销比"
              : `费用率 ${UI().fmtPct(k.fee_rate_pct)}`,
          stripe: "o",
        },
        {
          label: "未分配公司级费用",
          value: b.fees_ready ? UI().fmtYuan(k.unallocated_fee_cents) : "待开通",
          sub: b.fees_ready ? "绝不强行均摊到单品" : "导入费用明细单后开通",
          stripe: "y",
        },
        {
          label: "厂家确认补偿",
          value: b.ledger_ready ? UI().fmtYuan(k.confirmed_comp_cents) : "待开通",
          sub: b.ledger_ready ? `垫付 ${UI().fmtWan(k.advanced_cents)} · 实收 ${UI().fmtWan(k.received_cents)}` : "导入返利台账后开通",
          stripe: "g",
        },
        {
          label: "已冲减成本返利",
          value: b.ledger_ready ? UI().fmtYuan(k.cost_offset_cents) : "待开通",
          sub: b.ledger_ready ? "不重复计入毛利二" : "导入返利台账后开通",
          stripe: "b",
        },
      ]),
    );

    const mixHost = UI().el("div", "");
    frag.appendChild(UI().makeCard("费用结构构成", { bodyNode: mixHost }).card);

    const dailyHost = UI().el("div", "");
    frag.appendChild(UI().makeCard("期间费用发生日序", { bodyNode: dailyHost }).card);

    frag.appendChild(
      UI().makeCard("分商品费用投产", {
        sub: d.sku_roi_scope_note || "",
        bodyNode: UI().makeExpandableList(
          d.sku_roi || [],
          (r) => {
            const pd = UI().productDisplay(r.sku, r.product_name);
            return UI().makeBizCard({
              title: pd.title,
              sub: [pd.sub, `费用 ${r.line_count || 0} 行`].filter(Boolean).join(" · "),
              metrics: [
                { k: "归属费用", v: UI().fmtYuan(r.fee_cents) },
                { k: "净销售额", v: r.net_sales_cents != null ? UI().fmtYuan(r.net_sales_cents) : "不适用" },
                { k: "费销比", v: UI().fmtPct(r.fee_rate_pct) },
              ],
            });
          },
          { defaultRows: 8, emptyText: "暂无归属到商品的费用" },
        ),
      }).card,
    );

    frag.appendChild(
      UI().makeCard("厂家返利与净额费用台账", {
        bodyNode: UI().makeExpandableList(
          d.ledger_entries || [],
          (l) =>
            UI().makeBizCard({
              title: `${l.counterparty || "-"} · ${l.item_name || "-"}`,
              sub: `期间：${l.period || "-"}`,
              badge: {
                text: UI().BIZ_EVIDENCE_LABELS[l.evidence_status] || String(l.evidence_status || "待核"),
                cls: l.evidence_status === "complete" ? "p-g" : "p-o",
              },
              metrics: [
                { k: "应收 / 实收", v: `${UI().fmtWan(l.receivable_cents)} / ${UI().fmtWan(l.received_cents)}` },
                { k: "确认补偿", v: UI().fmtYuan(l.confirmed_comp_cents) },
                { k: "实际垫付", v: UI().fmtYuan(l.advanced_cents) },
              ],
            }),
          { defaultRows: 6, emptyText: "暂无台账记录" },
        ),
      }).card,
    );

    if ((d.settlements || []).length) {
      frag.appendChild(
        UI().makeCard("结算 — 扣费 — 回单三单追踪", {
          bodyNode: UI().makeExpandableList(
            d.settlements,
            (s) =>
              UI().makeBizCard({
                title: s.counterparty || "-",
                metrics: [
                  { k: "结算额", v: UI().fmtYuan(s.settled_cents) },
                  { k: "费用额", v: UI().fmtYuan(s.fees_cents) },
                  { k: "到账额", v: s.bank_cents != null ? UI().fmtYuan(s.bank_cents) : "到账待核", cls: s.bank_cents == null ? "warn" : "pos" },
                ],
                footLeft: UI().makeDocLinkButton(s.doc_no, s.detail_url, "evidence"),
                footRight: "点击查结算原单 ›",
              }),
            { defaultRows: 6 },
          ),
        }).card,
      );
    }

    container.replaceChildren(frag);
    MC().donut(mixHost, { rows: d.fee_mix || [], formatValue: UI().fmtYuan, centerTitle: "费用合计" });
    MC().hbar(dailyHost, {
      rows: (d.daily_fee_series || []).map((x) => ({ label: x.date, value: x.amount_cents })),
      emptyText: "暂无费用日发生流水",
    });
  }

  // ── 视角 11：数据健康（WO-48B：业务进度 + WorkBuddy 一键复制补表，绝无网页上传）──
  function renderDataOntology(container, env, ctx) {
    if (env.availability.status === "locked") {
      container.replaceChildren(UI().makeMissBox("数据健康", env.availability));
      return;
    }
    const d = env.data || {};
    const k = d.kpi || {};
    const tabs = (ctx.boot && ctx.boot.tabs) || [];
    const activeTabCnt = tabs.filter((t) => t.status !== "locked").length;
    const contracts = d.table_contracts || [];
    const frag = document.createDocumentFragment();

    frag.appendChild(
      UI().makeKpiGrid([
        {
          label: "数据覆盖天数",
          value: `${k.history_days || 0} 天`,
          sub: `${(k.date_range && k.date_range[0]) || "—"} 至 ${(k.date_range && k.date_range[1]) || "—"}`,
          stripe: "b",
        },
        {
          label: "待核对异常单据",
          value: `${k.quarantine_pending_rows || 0} 行`,
          sub: k.quarantine_pending_amount_cents != null ? `涉及 ${UI().fmtYuan(k.quarantine_pending_amount_cents)}` : "暂无异常金额",
          valCls: (k.quarantine_pending_rows || 0) > 0 ? "warn" : "pos",
          stripe: (k.quarantine_pending_rows || 0) > 0 ? "r" : "g",
        },
        {
          label: "缺进价成本商品",
          value: `${k.missing_cost_skus || 0} 品`,
          sub: `缺效期 ${k.missing_expiry_snapshots || 0} 条 · 绝不按 0 估算`,
          stripe: (k.missing_cost_skus || 0) > 0 ? "y" : "g",
        },
        {
          label: "已开通经营视角",
          value: `${activeTabCnt} / ${tabs.length}`,
          sub: d.lint && d.lint.ok ? "账目核对校验正常" : `发现 ${k.lint_errors_count || 0} 项提醒`,
          valCls: d.lint && d.lint.ok ? "pos" : "warn",
          stripe: d.lint && d.lint.ok ? "g" : "o",
        },
      ]),
    );

    // 缺失报表 + WorkBuddy 一键复制补表指引
    const pendingTableKeys = [];
    const pendingItems = [];
    contracts.forEach((c) => {
      if (c.status !== "已接入" && UI().BIZ_TABLE_SOURCE_HINT[c.table_name]) {
        if (!pendingTableKeys.includes(c.table_name)) {
          pendingTableKeys.push(c.table_name);
          pendingItems.push({ name: UI().bizTableName(c.table_name), hint: UI().BIZ_TABLE_SOURCE_HINT[c.table_name] });
        }
      }
    });

    if (pendingTableKeys.length) {
      const guideBody = UI().el("div", "m-kv-list");
      pendingItems.slice(0, 6).forEach((it) => {
        const r = UI().el("div", "m-kv-row");
        r.appendChild(UI().el("span", "m-kv-k", it.name));
        r.appendChild(UI().el("span", "m-kv-v", it.hint));
        guideBody.appendChild(r);
      });
      const wbBtn = UI().makeIconBtn("m-btn m-btn-primary m-btn-full", "copy", "一键复制给 WorkBuddy 补表指令", 15);
      wbBtn.type = "button";
      wbBtn.style.marginTop = "10px";
      wbBtn.addEventListener("click", () => {
        UI().openWorkBuddySheet(
          "剩余待开通经营报表",
          "把同事导出的 ERP 报表交给你们自己的 WorkBuddy，按《docs/WorkBuddy进场自动校正执行手册.md》预检入库后刷新本页即可点亮。",
          pendingTableKeys.slice(0, 6),
        );
      });
      const wbCard = UI().makeCard("继续补齐待开通报表（走 WorkBuddy）", {
        sub: "本系统不走网页上传，安全预检核对后再入库",
        bodyNode: guideBody,
      });
      wbCard.body.appendChild(wbBtn);
      frag.appendChild(wbCard.card);
    }

    // 业务报表接入清单卡片流
    const bizReports = contracts.filter(
      (c) =>
        !String(c.table_name || "").startsWith("ont_") &&
        !String(c.table_name || "").startsWith("kb_") &&
        c.table_name !== "std_policies",
    );
    frag.appendChild(
      UI().makeCard("ERP 业务报表接入进度", {
        sub: `共 ${bizReports.length} 类报表`,
        bodyNode: UI().makeExpandableList(
          bizReports,
          (c) =>
            UI().makeBizCard({
              title: UI().bizTableName(c.table_name),
              sub: `影响视角：${UI().bizSanitizeText((c.affected_tabs || []).join("、") || "基础底座")}`,
              badge: { text: String(c.status || "待接入"), cls: c.status === "已接入" ? "p-g" : "p-n" },
              metrics: [
                { k: "阶段", v: UI().BIZ_STAGE_LABELS[c.stage] || String(c.stage || "-") },
                { k: "已入库行数", v: `${c.row_count || 0} 行` },
              ],
            }),
          { defaultRows: 8 },
        ),
      }).card,
    );

    if ((d.quarantine_samples || []).length) {
      frag.appendChild(
        UI().makeCard("待核对挂起样本（只读摘要）", {
          sub: "解挂回放与跨源规则写入请在电脑版操作",
          bodyNode: UI().makeExpandableList(
            d.quarantine_samples,
            (q) =>
              UI().makeBizCard({
                title: `${UI().bizTableName(q.table_name)} · ${q.doc_no || q.natural_doc_key || "-"}`,
                sub: q.source_sku ? `来源货号：${q.source_sku}` : "",
                badge: { text: String(q.reason_code || "待核"), cls: "p-r" },
                metrics: [
                  { k: "涉及金额", v: q.affected_amount_cents != null ? UI().fmtYuan(q.affected_amount_cents) : "-" },
                ],
              }),
            { defaultRows: 5 },
          ),
        }).card,
      );
    }

    container.replaceChildren(frag);
  }

  global.SMBMobileViews = {
    renderOverview,
    renderOperations,
    renderProducts,
    renderMoreHub,
    renderWeekly,
    renderEfficiency,
    renderFinance,
    renderProcurement,
    renderFulfillment,
    renderExpensesRoi,
    renderDataOntology,
  };
})(window);
