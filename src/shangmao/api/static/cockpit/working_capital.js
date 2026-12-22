/* 啄客AI · 经营资金占用、应收账龄分档与应付到期节奏纯 DOM 组件（WO-55，纯节点构造） */
(function (global) {
  "use strict";

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function fmtMoney(cents, fmtYuan) {
    if (cents == null) return "待核";
    if (typeof fmtYuan === "function") return fmtYuan(cents);
    return `${(Number(cents) / 100).toFixed(2)} 元`;
  }

  function makePill(text, cls) {
    return el("span", `pill ${cls || "p-n"}`, text);
  }

  function makeTable(headers, rowsData) {
    const wrap = el("div", "tw");
    const tbl = document.createElement("table");
    tbl.className = "tbl-compact";
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    headers.forEach((h) => {
      const th = el("th", h.cls || "", h.label);
      hr.appendChild(th);
    });
    thead.appendChild(hr);
    tbl.appendChild(thead);

    const tbody = document.createElement("tbody");
    if (!rowsData.length) {
      const tr = document.createElement("tr");
      const td = el("td", "l", "暂无记录");
      td.colSpan = headers.length;
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      rowsData.forEach((cells) => {
        const tr = document.createElement("tr");
        cells.forEach((cell) => {
          const td = document.createElement("td");
          if (cell && typeof cell === "object" && cell.cls) td.className = cell.cls;
          if (cell && typeof cell === "object" && cell.node) {
            td.appendChild(cell.node);
          } else if (cell && typeof cell === "object" && cell.bold) {
            const b = el("b", "", cell.text);
            td.appendChild(b);
          } else {
            td.textContent = cell && typeof cell === "object" ? String(cell.text ?? "—") : String(cell ?? "—");
          }
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
      });
    }
    tbl.appendChild(tbody);
    wrap.appendChild(tbl);
    return wrap;
  }

  function makeCard(title, metaText, bodyNodes) {
    const card = el("div", "card");
    const hd = el("div", "card-hd");
    hd.appendChild(el("h3", "", title));
    if (metaText) hd.appendChild(el("span", "meta", metaText));
    card.appendChild(hd);
    (bodyNodes || []).forEach((n) => {
      if (n) card.appendChild(n);
    });
    return card;
  }

  function renderTopAlerts(alerts, fmtYuan) {
    if (!alerts || !alerts.length) return null;
    const box = el("div", "card");
    box.style.marginBottom = "14px";
    box.style.borderLeft = "3px solid #dc2626";
    const hd = el("div", "card-hd");
    hd.appendChild(el("h3", "", "重点资金提醒（Q1 高危账龄与近期应付）"));
    hd.appendChild(makePill(`${alerts.length} 项需关注`, "p-r"));
    box.appendChild(hd);

    const list = el("div", "");
    list.style.display = "flex";
    list.style.flexDirection = "column";
    list.style.gap = "8px";
    alerts.slice(0, 6).forEach((a) => {
      const row = el("div", "");
      row.style.display = "flex";
      row.style.flexWrap = "wrap";
      row.style.justifyContent = "space-between";
      row.style.alignItems = "center";
      row.style.gap = "8px";
      row.style.padding = "6px 8px";
      row.style.borderRadius = "6px";
      row.style.background = "var(--bg-soft, rgba(148,163,184,.08))";

      const left = el("div", "");
      const pillCls = a.severity === "critical" ? "p-r" : a.severity === "high" ? "p-o" : "p-n";
      const sevLbl = a.severity === "critical" ? "紧急" : a.severity === "high" ? "关注" : "核对";
      left.appendChild(makePill(sevLbl, pillCls));
      const ttl = el("b", "", ` ${a.title || ""}`);
      left.appendChild(ttl);
      if (a.action_hint) {
        const sub = el("span", "sub", ` · ${a.action_hint}`);
        left.appendChild(sub);
      }
      row.appendChild(left);
      row.appendChild(el("b", "", fmtMoney(a.amount_cents, fmtYuan)));
      list.appendChild(row);
    });
    box.appendChild(list);
    return box;
  }

  function renderArAgingCard(ar, fmtYuan) {
    const modeState = { mode: "natural" };
    const card = el("div", "card");
    const hd = el("div", "card-hd");
    hd.appendChild(el("h3", "", "应收账龄分档（自然账龄 / 合同逾期）"));

    const switchWrap = el("div", "");
    switchWrap.style.display = "flex";
    switchWrap.style.gap = "6px";
    const btnNat = el("button", "tb-pill on", "自然账龄");
    btnNat.type = "button";
    const btnOv = el("button", "tb-pill", "合同逾期");
    btnOv.type = "button";
    switchWrap.appendChild(btnNat);
    switchWrap.appendChild(btnOv);
    hd.appendChild(switchWrap);
    card.appendChild(hd);

    const bodyHost = el("div", "");
    card.appendChild(bodyHost);

    function draw() {
      bodyHost.replaceChildren();
      const metaLine = el(
        "div",
        "sub",
        ar.ar_scope_note || (ar.snapshot_date
          ? `锚定快照日：${ar.snapshot_date}（${ar.snapshot_scope === "full" ? "全量快照" : "局部快照"} · ${ar.row_count || 0} 户）`
          : "尚未导入客户应收快照"),
      );
      metaLine.style.marginBottom = "8px";
      bodyHost.appendChild(metaLine);

      if (modeState.mode === "natural") {
        const nat = ar.natural_aging;
        if (nat) {
          bodyHost.appendChild(
            makeTable(
              [
                { label: "自然账龄档位", cls: "l" },
                { label: "金额" },
                { label: "口径说明", cls: "l" },
              ],
              [
                [{ text: "0-30 天", cls: "l" }, { text: fmtMoney(nat.bucket_0_30_cents, fmtYuan), bold: true }, { text: "正常周转账期", cls: "l" }],
                [{ text: "31-60 天", cls: "l" }, { text: fmtMoney(nat.bucket_31_60_cents, fmtYuan), bold: true }, { text: "关注回款节奏", cls: "l" }],
                [{ text: "61-90 天", cls: "l" }, { text: fmtMoney(nat.bucket_61_90_cents, fmtYuan), bold: true }, { text: "重点催收区间", cls: "l" }],
                [{ text: "91 天及以上", cls: "l" }, { text: fmtMoney(nat.bucket_91_plus_cents, fmtYuan), bold: true }, { text: "高危坏账风险", cls: "l" }],
                [{ text: "缺日期/未知账龄", cls: "l" }, { text: fmtMoney(nat.bucket_unknown_cents, fmtYuan) }, { text: "单列不挤入任一档", cls: "l" }],
                [{ text: "减：预收/贷方冲抵", cls: "l" }, { text: fmtMoney(nat.credit_balance_cents, fmtYuan) }, { text: "四档+未知-贷方=应收净额", cls: "l" }],
                [{ text: "应收净余额（已勾平）", cls: "l" }, { text: fmtMoney(ar.ar_net_balance_cents, fmtYuan), bold: true }, { text: "与总账分毫不差", cls: "l" }],
              ],
            ),
          );
        } else {
          const note = el(
            "p",
            "sub",
            ar.balance_status === "missing"
              ? "未接入客户应收表，应收余额与账龄均为待核。"
              : ar.balance_status !== "ready" ? "全司应收和账龄待核，请补齐全量快照。"
              : `应收净余额已核（${fmtMoney(ar.ar_net_balance_cents, fmtYuan)}），自然账龄当前为「待核」（缺失 ${ar.pending_aging_row_count || 0} 户，冲突 ${ar.conflict_aging_row_count || 0} 户），严禁无核销强行倒推。`,
          );
          bodyHost.appendChild(note);
        }
      } else {
        const ov = ar.contract_overdue;
        if (ov) {
          bodyHost.appendChild(
            makeTable(
              [
                { label: "合同逾期档位", cls: "l" },
                { label: "金额" },
              ],
              [
                [{ text: "未到期（含到期当日）", cls: "l" }, { text: fmtMoney(ov.not_due_cents, fmtYuan) }],
                [{ text: "逾期 1-30 天", cls: "l" }, { text: fmtMoney(ov.overdue_1_30_cents, fmtYuan), bold: true }],
                [{ text: "逾期 31-60 天", cls: "l" }, { text: fmtMoney(ov.overdue_31_60_cents, fmtYuan), bold: true }],
                [{ text: "逾期 61 天及以上", cls: "l" }, { text: fmtMoney(ov.overdue_61_plus_cents, fmtYuan), bold: true }],
                [{ text: "缺合同账期待核", cls: "l" }, { text: fmtMoney(ov.overdue_unknown_cents, fmtYuan) }],
                [{ text: "已核逾期合计", cls: "l" }, { text: fmtMoney(ov.overdue_total_cents, fmtYuan), bold: true }],
              ],
            ),
          );
        } else {
          bodyHost.appendChild(
            el("p", "sub", "缺少 ERP 原生合同逾期分档或存在勾稽冲突，合同逾期口径保持待核。"),
          );
        }
      }
    }

    btnNat.addEventListener("click", () => {
      modeState.mode = "natural";
      btnNat.classList.add("on");
      btnOv.classList.remove("on");
      draw();
    });
    btnOv.addEventListener("click", () => {
      modeState.mode = "overdue";
      btnOv.classList.add("on");
      btnNat.classList.remove("on");
      draw();
    });

    draw();
    return card;
  }

  function renderApMaturityCard(ap, fmtYuan) {
    const nodes = [];
    const meta = ap.snapshot_date
      ? `锚定快照日：${ap.snapshot_date}（滚动天数口径 · ${ap.row_count || 0} 家供应商）`
      : "未接入供应商应付表";
    if (ap.balance_status === "missing") {
      nodes.push(el("p", "sub", "尚未导入供应商应付快照表（payables.csv 或 ERP 应付导出表），应付到期节奏与净资金占用保持待核。"));
      return makeCard("应付账款到期节奏与预付款", meta, nodes);
    }

    if (ap.ap_scope_note) nodes.push(el("p", "sub", ap.ap_scope_note));
    const summaryLine = el("div", "");
    summaryLine.style.display = "flex";
    summaryLine.style.flexWrap = "wrap";
    summaryLine.style.gap = "10px";
    summaryLine.style.marginBottom = "10px";
    summaryLine.appendChild(makePill(`应付毛额：${fmtMoney(ap.payable_total_cents, fmtYuan)}`, "p-o"));
    summaryLine.appendChild(makePill(`预付厂家款：${fmtMoney(ap.prepayment_total_cents, fmtYuan)}`, "p-b"));
    summaryLine.appendChild(makePill(`往来净额：${fmtMoney(ap.ap_net_balance_cents, fmtYuan)}`, "p-n"));
    nodes.push(summaryLine);

    if (ap.maturity) {
      const m = ap.maturity;
      nodes.push(
        makeTable(
          [
            { label: "滚动到期节奏（仅统计应付毛额）", cls: "l" },
            { label: "金额" },
            { label: "提示", cls: "l" },
          ],
          [
            [{ text: "已逾期应付（< 0 天）", cls: "l" }, { text: fmtMoney(m.overdue_cents, fmtYuan), bold: true }, { text: "防断供 / 扣返利", cls: "l" }],
            [{ text: "本周到期（0-7 天，含当日）", cls: "l" }, { text: fmtMoney(m.due_7d_cents, fmtYuan), bold: true }, { text: "核对本周备付现金", cls: "l" }],
            [{ text: "本月到期（8-30 天）", cls: "l" }, { text: fmtMoney(m.due_30d_cents, fmtYuan) }, { text: "统筹月内回款配对", cls: "l" }],
            [{ text: "其余到期（31 天以上）", cls: "l" }, { text: fmtMoney(m.due_later_cents, fmtYuan) }, { text: "中长期账期", cls: "l" }],
            [{ text: "缺到期日待核", cls: "l" }, { text: fmtMoney(m.due_unknown_cents, fmtYuan) }, { text: "单列不混入 31 天+", cls: "l" }],
            [{ text: "五档合计（等于应付毛额）", cls: "l" }, { text: fmtMoney(m.payable_reconciled_cents, fmtYuan), bold: true }, { text: "未抵扣预付不减付款压力", cls: "l" }],
          ],
        ),
      );
    } else {
      nodes.push(
        el(
          "p",
          "sub",
          ap.balance_status !== "ready" ? "全司应付和到期节奏待核，请补齐全量快照。" : `应付往来净额已核（${fmtMoney(ap.ap_net_balance_cents, fmtYuan)}），到期分档当前待核（缺失 ${ap.pending_maturity_row_count || 0} 家，冲突 ${ap.conflict_maturity_row_count || 0} 家）。`,
        ),
      );
    }
    return makeCard("应付账款到期节奏与预付款", meta, nodes);
  }

  function renderWorkingCapitalEquationCard(report, fmtYuan) {
    const wc = report.working_capital || {};
    const inv = report.inventory_capital || {};
    const cons = report.conservation_check || {};
    const nodes = [];

    const badgeRow = el("div", "");
    badgeRow.style.display = "flex";
    badgeRow.style.flexWrap = "wrap";
    badgeRow.style.gap = "8px";
    badgeRow.style.marginBottom = "10px";
    const stCls = wc.status === "ready" ? "p-g" : wc.status === "ready_net_ap_only" ? "p-o" : "p-r";
    const stTxt =
      wc.status === "ready"
        ? "完整四项已核"
        : wc.status === "ready_net_ap_only"
          ? "往来净额口径"
          : "存在缺口 · 待核";
    badgeRow.appendChild(makePill(stTxt, stCls));
    badgeRow.appendChild(
      makePill(cons.all_ok ? "四分量总分守恒 0 误差" : "总分守恒异常", cons.all_ok ? "p-g" : "p-r"),
    );
    if (wc.working_capital_cents == null && wc.known_inv_plus_ar_subtotal_cents != null) {
      badgeRow.appendChild(
        makePill(
          `库存已核+应收小计（未扣应付）：${fmtMoney(wc.known_inv_plus_ar_subtotal_cents, fmtYuan)}`,
          "p-b",
        ),
      );
    }
    nodes.push(badgeRow);

    nodes.push(
      makeTable(
        [
          { label: "资金占用构成项", cls: "l" },
          { label: "金额" },
          { label: "质量其中项 / 三态披露", cls: "l" },
        ],
        [
          [
            { text: "（+）库存账面价值", cls: "l" },
            { text: fmtMoney(wc.inventory_total_cents, fmtYuan), bold: true },
            {
              text:
                inv.verified_inventory_subtotal_cents != null
                  ? `已核小计 ${fmtMoney(inv.verified_inventory_subtotal_cents, fmtYuan)}（其中：正仓可售 ${fmtMoney(inv.sellable_main_value_cents, fmtYuan)} · 残次不可售 ${fmtMoney(inv.damaged_or_unsellable_value_cents, fmtYuan)} · 仓内已过期 ${fmtMoney(inv.expired_in_sellable_value_cents, fmtYuan)}）`
                  : "未接入或全量缺快照成本",
              cls: "l",
            },
          ],
          [
            { text: "（+）应收净额", cls: "l" },
            { text: fmtMoney(wc.ar_net_balance_cents, fmtYuan), bold: true },
            { text: `快照日 ${(report.ar_aging && report.ar_aging.snapshot_date) || "—"}`, cls: "l" },
          ],
          [
            { text: "（+）预付厂家款", cls: "l" },
            { text: fmtMoney(wc.prepayment_total_cents, fmtYuan), bold: true },
            { text: "先款后货独立披露，绝不与应付混冲", cls: "l" },
          ],
          [
            { text: "（−）应付账款（毛额）", cls: "l" },
            { text: fmtMoney(wc.payable_total_cents, fmtYuan), bold: true },
            { text: `快照日 ${(report.ap_maturity && report.ap_maturity.snapshot_date) || "—"}`, cls: "l" },
          ],
          [
            { text: "（=）经营资金占用", cls: "l" },
            { text: fmtMoney(wc.working_capital_cents, fmtYuan), bold: true },
            { text: wc.formula_label || "库存账面价值 + 应收净额 + 预付厂家款 - 应付账款", cls: "l" },
          ],
        ],
      ),
    );

    const discs = report.disclosures || [];
    if (discs.length) {
      const ul = el("ul", "sub");
      ul.style.marginTop = "8px";
      ul.style.paddingLeft = "18px";
      ul.style.lineHeight = "1.7";
      discs.forEach((d) => ul.appendChild(el("li", "", d)));
      nodes.push(ul);
    }

    return makeCard("经营资金占用拆解（库存 + 应收 + 预付 − 应付）", "严守三态与不重计死货", nodes);
  }

  function renderUnitBreakdownCard(report, fmtYuan) {
    const units = report.unit_breakdowns || {};
    const state = { dim: "store", showAll: false };
    const card = el("div", "card");
    card.style.marginTop = "14px";

    const hd = el("div", "card-hd");
    hd.appendChild(el("h3", "", "最小经营单元资金核算（只做真归属 · 其余入共享池）"));

    const tabsWrap = el("div", "");
    tabsWrap.style.display = "flex";
    tabsWrap.style.flexWrap = "wrap";
    tabsWrap.style.gap = "6px";

    const dims = [
      { key: "store", label: "按店（结算主体）" },
      { key: "rep", label: "按人（业务员）" },
      { key: "product", label: "按品（SKU与供应商）" },
      { key: "channel", label: "按渠道" },
      { key: "unit", label: "按经营单元" },
    ];
    const buttons = {};
    dims.forEach((d) => {
      const btn = el("button", d.key === state.dim ? "tb-pill on" : "tb-pill", d.label);
      btn.type = "button";
      btn.addEventListener("click", () => {
        state.dim = d.key;
        state.showAll = false;
        Object.keys(buttons).forEach((k) => buttons[k].classList.toggle("on", k === state.dim));
        draw();
      });
      buttons[d.key] = btn;
      tabsWrap.appendChild(btn);
    });
    hd.appendChild(tabsWrap);
    card.appendChild(hd);

    const body = el("div", "");
    card.appendChild(body);

    function drawArUnitList(list, dimTitle) {
      const normal = list.filter((x) => !x.is_shared_pool);
      const pools = list.filter((x) => x.is_shared_pool);
      const limit = state.showAll ? normal.length : 15;
      const shown = normal.slice(0, limit);
      const tail = normal.slice(limit);

      const tableRows = shown.map((r) => [
        { text: r.unit_name, cls: "l", bold: true },
        { text: `${r.customer_count} 户` },
        { text: fmtMoney(r.ar_net_balance_cents, fmtYuan), bold: true },
        { text: fmtMoney(r.bucket_0_30_cents, fmtYuan) },
        { text: fmtMoney(r.bucket_31_60_cents, fmtYuan) },
        { text: fmtMoney(r.bucket_61_90_cents, fmtYuan) },
        { text: fmtMoney(r.bucket_91_plus_cents, fmtYuan), bold: (r.bucket_91_plus_cents || 0) > 0 },
        { text: fmtMoney(r.overdue_total_cents, fmtYuan) },
        { text: r.owner_label || "—", cls: "l" },
      ]);

      if (tail.length) {
        const tailAr = tail.reduce((acc, x) => acc + (x.ar_net_balance_cents || 0), 0);
        const tailCust = tail.reduce((acc, x) => acc + (x.customer_count || 0), 0);
        const allTailAging = tail.every((x) => x.aging_complete);
        tableRows.push([
          { text: `其余长尾合并（${tail.length} 个单元）`, cls: "l" },
          { text: `${tailCust} 户` },
          { text: fmtMoney(tailAr, fmtYuan), bold: true },
          { text: allTailAging ? fmtMoney(tail.reduce((a, x) => a + (x.bucket_0_30_cents || 0), 0), fmtYuan) : "待核" },
          { text: allTailAging ? fmtMoney(tail.reduce((a, x) => a + (x.bucket_31_60_cents || 0), 0), fmtYuan) : "待核" },
          { text: allTailAging ? fmtMoney(tail.reduce((a, x) => a + (x.bucket_61_90_cents || 0), 0), fmtYuan) : "待核" },
          { text: allTailAging ? fmtMoney(tail.reduce((a, x) => a + (x.bucket_91_plus_cents || 0), 0), fmtYuan) : "待核" },
          { text: "—" },
          { text: "长尾汇总不占屏", cls: "l" },
        ]);
      }

      pools.forEach((p) => {
        tableRows.push([
          { text: `[共享/未归属池] ${p.unit_name}`, cls: "l" },
          { text: `${p.customer_count} 户` },
          { text: fmtMoney(p.ar_net_balance_cents, fmtYuan), bold: true },
          { text: fmtMoney(p.bucket_0_30_cents, fmtYuan) },
          { text: fmtMoney(p.bucket_31_60_cents, fmtYuan) },
          { text: fmtMoney(p.bucket_61_90_cents, fmtYuan) },
          { text: fmtMoney(p.bucket_91_plus_cents, fmtYuan) },
          { text: fmtMoney(p.overdue_total_cents, fmtYuan) },
          { text: "不强摊 · 守恒对齐", cls: "l" },
        ]);
      });

      body.appendChild(
        el("p", "sub", `${dimTitle}：共享库存与公共应付绝不按销量强摊，此处展示精确可归属应收与共享池守恒结果。`),
      );
      body.appendChild(
        makeTable(
          [
            { label: "核算单元", cls: "l" },
            { label: "覆盖" },
            { label: "应收净额" },
            { label: "0-30天" },
            { label: "31-60天" },
            { label: "61-90天" },
            { label: "91天+" },
            { label: "已核逾期" },
            { label: "责任人 / 口径", cls: "l" },
          ],
          tableRows,
        ),
      );
      if (tail.length) {
        const moreBtn = el("button", "btn-ghost btn-sm", `展开全部 ${normal.length} 个单元`);
        moreBtn.type = "button";
        moreBtn.style.marginTop = "8px";
        moreBtn.addEventListener("click", () => {
          state.showAll = true;
          draw();
        });
        body.appendChild(moreBtn);
      }
    }

    function draw() {
      body.replaceChildren();
      if (state.dim === "store") {
        drawArUnitList(units.store || [], "按店（结算主体归并）");
      } else if (state.dim === "rep") {
        drawArUnitList(units.rep || [], "按人（仅唯一在效业务员直归，多人共享门店入池防双计）");
      } else if (state.dim === "channel") {
        drawArUnitList(units.channel || [], "按渠道（唯一渠道绑定直归，未绑定按客户角色归池）");
      } else if (state.dim === "unit") {
        drawArUnitList(units.unit || [], "按经营单元（事业部/片区/线路唯一绑定直归，余入池）");
      } else {
        const supList = units.product_ap_suppliers || [];
        const invList = units.product_inventory || [];
        body.appendChild(el("p", "sub", "按品维度：供应商/品牌级应付预付精确直归，SKU/仓库级展示已核库存占资（无行级账款时不强摊客户应收）。"));

        const grid = el("div", "grid g2");
        const supCard = makeCard(
          "供应商 / 品牌应付到期与预付",
          `共 ${supList.length} 家`,
          [
            makeTable(
              [
                { label: "供应商 / 品牌", cls: "l" },
                { label: "应付毛额" },
                { label: "预付厂家" },
                { label: "已逾期" },
                { label: "0-7天" },
                { label: "8-30天" },
              ],
              supList.slice(0, 20).map((s) => [
                {
                  text: s.brand_code ? `${s.supplier_name}（${s.brand_code}）` : s.supplier_name,
                  cls: "l",
                  bold: true,
                },
                { text: fmtMoney(s.payable_cents, fmtYuan) },
                { text: fmtMoney(s.prepayment_cents, fmtYuan) },
                { text: fmtMoney(s.overdue_cents, fmtYuan), bold: (s.overdue_cents || 0) > 0 },
                { text: fmtMoney(s.due_7d_cents, fmtYuan) },
                { text: fmtMoney(s.due_30d_cents, fmtYuan) },
              ]),
            ),
          ],
        );

        const qLabel = {
          sellable_main: "正仓可售",
          damaged_or_unsellable: "残次/不可售",
          expired_in_sellable: "已过期批次",
        };
        const invShown = invList.slice(0, 15);
        const invTail = invList.slice(15);
        const invRows = invShown.map((x) => [
          { text: `${x.sku} · ${x.product_name}`, cls: "l", bold: true },
          { text: x.warehouse_name, cls: "l" },
          { text: fmtMoney(x.book_value_cents, fmtYuan), bold: true },
          { text: qLabel[x.quality] || x.quality, cls: "l" },
        ]);
        if (invTail.length) {
          invRows.push([
            { text: `其余 ${invTail.length} 个 SKU/仓合并`, cls: "l" },
            { text: "—", cls: "l" },
            { text: fmtMoney(invTail.reduce((a, x) => a + (x.book_value_cents || 0), 0), fmtYuan), bold: true },
            { text: "长尾汇总守恒", cls: "l" },
          ]);
        }
        const invCard = makeCard("SKU / 仓库已核库存占资", `共 ${invList.length} 行已核`, [
          makeTable(
            [
              { label: "SKU · 商品", cls: "l" },
              { label: "仓库", cls: "l" },
              { label: "账面占资" },
              { label: "库存质量", cls: "l" },
            ],
            invRows,
          ),
        ]);
        grid.appendChild(supCard);
        grid.appendChild(invCard);
        body.appendChild(grid);
      }
    }

    draw();
    return card;
  }

  function mount(containerEl, report, fmtYuan) {
    if (!containerEl) return;
    containerEl.replaceChildren();
    if (!report) return;

    const frag = document.createDocumentFragment();
    const alertBox = renderTopAlerts(report.top_alerts || [], fmtYuan);
    if (alertBox) frag.appendChild(alertBox);

    const dual = el("div", "grid g2");
    dual.style.marginBottom = "14px";
    dual.appendChild(renderArAgingCard(report.ar_aging || {}, fmtYuan));
    dual.appendChild(renderApMaturityCard(report.ap_maturity || {}, fmtYuan));
    frag.appendChild(dual);

    frag.appendChild(renderWorkingCapitalEquationCard(report, fmtYuan));
    frag.appendChild(renderUnitBreakdownCard(report, fmtYuan));

    containerEl.appendChild(frag);
  }

  global.SMBWorkingCapital = { mount: mount };
})(window);
