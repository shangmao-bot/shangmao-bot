/* 商贸Bot（啄客AI）目标与毛利协同模块（TP-WO-04）
 * 严格约束：100% 纯 DOM API（零 innerHTML / 零 eval / 零内联事件 / 零外链），
 * 全部规则说明收纳至可点击 ? 气泡（不点击不占位），遵循大白话表达与四级角色隔离。
 */
(function (global) {
  "use strict";

  const HELP_COPY = {
    module: {
      title: "目标与毛利怎么看？",
      body: "把厂家任务（净销或进货分开算）、每个品牌的前台毛利达标情况、厂家返利/陈列费兑现底线，以及业务员个人进度放在同一张表里。所有数字由 ERP 单据与台账确定性核算。",
    },
    net_sales_kpi: {
      title: "净销任务进度",
      body: "仅汇总考核口径为「按净销」的重点品牌：已确认销售净额 ÷ 重点品牌净销目标合计，不与进货口径混加。",
    },
    purchase_kpi: {
      title: "厂家进货进度",
      body: "仅汇总考核口径为「按厂家确认进货」的重点品牌：已确认采购进货额 ÷ 进货目标合计，严格分账展示。",
    },
    margin_gap_kpi: {
      title: "差标准毛利",
      body: "各已设毛利标准的品牌，按「达标应赚毛利一 − 实际前台毛利一」计算缺口（超出标准不扣减其它品牌缺口）。未设标准或缺少进价的品牌不计入缺口，不乱亮红灯。",
    },
    rebate_hold_kpi: {
      title: "靠厂投兜底",
      body: "前台毛利低于标准线，但厂家可兑现净返利/陈列费足以补平缺口的品牌。重点盯紧未到账金额与核销凭据。",
    },
    front_gm: {
      title: "前台毛利（与 /v2 瀑布同源）",
      body: "采用与 /v2 毛利瀑布完全一致的逐行算法：已确认销售净额减进货成本，并扣减赠品成本与退货原行成本。若品牌存在 0 价/赠品缺进价或跨期红冲，会锁定暂不误算。",
    },
    std_gm: {
      title: "标准毛利线 & 近3月参考",
      body: "标准线仅来自老板确认或合同写明；未设标准的品牌若近 3 个完整自然月有效数据 ≥ 2 个月，显示灰色「近3月参考」中位数，绝不亮红灯。",
    },
    break_even: {
      title: "保本厂投底线",
      body: "测算厂家返利/陈列费至少兑现百分之多少，才能补平前台毛利缺口并覆盖经销商垫付。已冲减进价的随货折让不重复加回厂投池，但其垫付款仍照常扣除。",
    },
    short_window: {
      title: "为什么近 3 天 / 1 天不判毛利达标？",
      body: "超短周期受大单、集中促销或单笔退货抖动极大，用它判月度毛利会误伤团队。这里只展示开单店数、确认退货、新铺货店等真实动作，切回「本月至今」看毛利与厂投。",
    },
  };

  const DECISION_LABELS = {
    push: { text: "主推", cls: "is-ok" },
    hold: { text: "稳盘盯兑现", cls: "is-warn" },
    drop: { text: "收缩淘汰", cls: "is-danger" },
  };

  const uiState = {
    windowMode: "",
    previewRepId: "",
    categoryFilter: "",
    statusFilter: "all",
    searchText: "",
    sortKey: "margin_gap",
    sortDir: "desc",
    activePopoverEl: null,
    activeHelpBtn: null,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function fmtWan(cents) {
    if (cents == null || Number.isNaN(Number(cents))) return "—";
    const v = Number(cents) / 100;
    const abs = Math.abs(v);
    if (abs >= 10000) {
      return `¥${(v / 10000).toFixed(2)}万`;
    }
    return `¥${v.toLocaleString("zh-CN", { minimumFractionDigits: 0, maximumFractionDigits: 0 })}`;
  }

  function fmtYuan(cents) {
    if (cents == null || Number.isNaN(Number(cents))) return "—";
    const v = Number(cents) / 100;
    return `¥${v.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function fmtBps(bps) {
    if (bps == null || Number.isNaN(Number(bps))) return "—";
    return `${(Number(bps) / 100).toFixed(2)}%`;
  }

  function closeHelpPopover() {
    if (uiState.activePopoverEl && uiState.activePopoverEl.parentNode) {
      uiState.activePopoverEl.parentNode.removeChild(uiState.activePopoverEl);
    }
    if (uiState.activeHelpBtn) {
      uiState.activeHelpBtn.setAttribute("aria-expanded", "false");
    }
    uiState.activePopoverEl = null;
    uiState.activeHelpBtn = null;
  }

  function bindGlobalPopoverDismiss() {
    if (global.__smbTpDocBound || typeof document === "undefined") return;
    global.__smbTpDocBound = true;
    document.addEventListener("click", (evt) => {
      if (!uiState.activePopoverEl) return;
      const target = evt.target;
      if (
        uiState.activePopoverEl.contains(target) ||
        (uiState.activeHelpBtn && uiState.activeHelpBtn.contains(target))
      ) {
        return;
      }
      closeHelpPopover();
    });
    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape" && uiState.activePopoverEl) {
        closeHelpPopover();
      }
    });
  }

  function openHelpPopover(btn, helpKey) {
    bindGlobalPopoverDismiss();
    const sameBtn = uiState.activeHelpBtn === btn;
    closeHelpPopover();
    if (sameBtn) return;

    const spec = HELP_COPY[helpKey];
    if (!spec) return;

    const pop = el("div", "tp-help-pop");
    pop.setAttribute("role", "dialog");
    pop.setAttribute("aria-label", spec.title);

    const hd = el("div", "tp-help-pop-hd");
    hd.appendChild(el("span", "tp-help-pop-title", spec.title));
    const closeBtn = el("button", "tp-help-pop-x", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "关闭说明");
    closeBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      closeHelpPopover();
    });
    hd.appendChild(closeBtn);
    pop.appendChild(hd);
    pop.appendChild(el("div", "tp-help-pop-body", spec.body));

    document.body.appendChild(pop);
    btn.setAttribute("aria-expanded", "true");

    if (typeof btn.getBoundingClientRect === "function") {
      const rect = btn.getBoundingClientRect();
      const vw = global.innerWidth || 1280;
      const vh = global.innerHeight || 800;
      const popW = Math.min(320, vw - 24);
      const left = Math.max(12, Math.min(rect.left, vw - popW - 12));
      const top = rect.bottom + 8 + 160 > vh ? Math.max(12, rect.top - 150) : rect.bottom + 8;
      pop.style.left = `${left}px`;
      pop.style.top = `${top}px`;
    }

    uiState.activePopoverEl = pop;
    uiState.activeHelpBtn = btn;
  }

  function makeHelpBtn(helpKey) {
    const btn = el("button", "tp-help-btn", "?");
    btn.type = "button";
    btn.setAttribute("aria-expanded", "false");
    btn.setAttribute("aria-label", (HELP_COPY[helpKey] && HELP_COPY[helpKey].title) || "口径说明");
    btn.dataset.helpKey = helpKey;
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      openHelpPopover(btn, helpKey);
    });
    return btn;
  }

  function openNativeDialog(dlg) {
    document.body.appendChild(dlg);
    dlg.setAttribute("closedby", "any");
    dlg.addEventListener("click", (e) => {
      if (e.target === dlg) {
        if (typeof dlg.close === "function") dlg.close();
        else if (dlg.parentNode) dlg.parentNode.removeChild(dlg);
      }
    });
    dlg.addEventListener("close", () => {
      if (dlg.parentNode) dlg.parentNode.removeChild(dlg);
    });
    if (typeof dlg.showModal === "function") {
      dlg.showModal();
    } else {
      dlg.setAttribute("open", "open");
    }
  }

  function closeNativeDialog(dlg) {
    if (typeof dlg.close === "function") {
      dlg.close();
    } else if (dlg.parentNode) {
      dlg.parentNode.removeChild(dlg);
    }
  }

  function breakEvenLabel(row) {
    const st = row.break_even_status;
    if (st === "front_sufficient") return { text: "前台已达标准", cls: "is-ok" };
    if (st === "rebate_dependent") {
      return { text: `需兑现 ≥${row.break_even_fulfillment_pct}%`, cls: "is-purple" };
    }
    if (st === "rebate_dependent_partial_month_provisional") {
      return { text: `暂估 ≥${row.break_even_fulfillment_pct}%`, cls: "is-warn" };
    }
    if (st === "deficit_even_full") {
      return { text: `全给仍缺 ${fmtWan(row.break_even_deficit_cents)}`, cls: "is-danger" };
    }
    if (st === "advance_exceeds_receivable") {
      return { text: `垫付倒挂 ${fmtWan(row.break_even_deficit_cents)}`, cls: "is-danger" };
    }
    if (st === "no_rebate") return { text: "无厂投兜底", cls: "is-warn" };
    if (st === "offset_target_unverified") return { text: "冲抵去向待核", cls: "is-warn" };
    if (st === "unallocated_counterparty") return { text: "共享厂家待绑品牌", cls: "is-warn" };
    if (st === "cross_month_unsupported") return { text: "跨月暂不判", cls: "" };
    if (row.std_front_gm_bps == null) return { text: "未定标准", cls: "" };
    return { text: "待核", cls: "" };
  }

  function riskBadge(code, label) {
    const clsMap = {
      advance_overhang: "is-danger",
      deficit_even_full: "is-danger",
      cross_rev_lock: "is-danger",
      gift_cost_lock: "is-warn",
      rebate_hold: "is-purple",
      front_margin_gap: "is-danger",
      offset_unverified: "is-warn",
      unalloc_cp: "is-warn",
      need_speedup: "is-warn",
      missed: "is-danger",
      high_inventory: "is-warn",
      missing_cost: "",
      no_standard: "",
      no_target: "",
      clean: "is-ok",
      normal: "is-ok",
    };
    return el("span", `tp-chip ${clsMap[code] || ""}`, label || "—");
  }

  function progressText(pct, achieved, target) {
    if (pct != null) return pct >= 100 && achieved !== true ? "待核" : `${pct}%`;
    if (target == null) return "未设目标";
    return target <= 0 ? "目标无效" : "实绩待核";
  }

  function makeProgressNode(row) {
    const { completion_pct: pct, pace_hint: paceHint, achieved } = row;
    const target = row.net_sales_target_cents ?? row.target_amount_cents ?? row.net_sales_target_amount_cents;
    const box = el("span");
    if (pct == null || (pct >= 100 && achieved !== true)) {
      box.appendChild(el("span", "tp-muted", progressText(pct, achieved, target)));
      return box;
    }
    const bar = el("span", "tp-prog-bar");
    const fillCls =
      achieved === true
        ? "is-ok"
        : paceHint === "need_speedup" || paceHint === "missed"
          ? "is-danger"
          : pct >= 70
            ? ""
            : "is-warn";
    const fill = el("span", `tp-prog-fill ${fillCls}`);
    fill.style.width = `${Math.max(0, Math.min(100, Number(pct)))}%`;
    bar.appendChild(fill);
    box.appendChild(bar);
    box.appendChild(el("strong", "", `${pct}%`));
    return box;
  }

  function makeKpiCard(label, valText, subText, valCls, helpKey) {
    const card = el("div", "tp-kpi-card");
    const hd = el("div", "tp-kpi-hd");
    hd.appendChild(el("span", "", label));
    if (helpKey) hd.appendChild(makeHelpBtn(helpKey));
    card.appendChild(hd);
    card.appendChild(el("div", `tp-kpi-val ${valCls || ""}`, valText));
    if (subText) card.appendChild(el("div", "tp-kpi-sub", subText));
    return card;
  }

  function buildShortWindowPanel(beh) {
    const wrap = el("div", "tp-card");
    const hd = el("div", "tp-card-hd");
    const ttl = el("div", "tp-card-title", "超短窗口动作监控（不判月度平均毛利）");
    ttl.appendChild(makeHelpBtn("short_window"));
    hd.appendChild(ttl);
    wrap.appendChild(hd);

    const body = el("div", "tp-dlg-body");
    const grid = el("div", `tp-kpi-grid ${beh.negative_margin_line_count == null ? "is-3" : ""}`);
    grid.appendChild(makeKpiCard("开单门店数", `${beh.ordered_store_count} 家`, "确认销售去重门店"));
    grid.appendChild(
      makeKpiCard(
        "确认销退",
        `${beh.confirmed_return_count} 笔`,
        `金额 ${fmtWan(beh.confirmed_return_cents)}`,
        beh.confirmed_return_count > 0 ? "is-warn" : "",
      ),
    );
    grid.appendChild(makeKpiCard("新增铺货点", `${beh.new_dist_store_count} 项`, "近90天首次进该品"));
    if (beh.negative_margin_line_count != null) {
      grid.appendChild(
        makeKpiCard(
          "单笔负毛利行",
          `${beh.negative_margin_line_count} 行`,
          "可信正成本下低于进价",
          beh.negative_margin_line_count > 0 ? "is-danger" : "is-ok",
        ),
      );
    }
    body.appendChild(grid);
    wrap.appendChild(body);
    return wrap;
  }

  // ── 弹窗：5 分钟登记重点品牌目标与标准 ──
  function openPlanModal(data, ctx) {
    const dlg = el("dialog", "tp-dialog");
    const shell = el("div", "tp-dlg-shell");
    const hd = el("div", "tp-dlg-hd");
    hd.appendChild(el("h3", "tp-dlg-title", "登记重点品牌目标与毛利标准"));
    const xBtn = el("button", "tp-help-pop-x", "×");
    xBtn.type = "button";
    xBtn.addEventListener("click", () => closeNativeDialog(dlg));
    hd.appendChild(xBtn);
    shell.appendChild(hd);

    const body = el("div", "tp-dlg-body");
    const form = el("form", "tp-form-grid");
    const brandOpts = (data.brands || []).map((b) => ({
      key: b.brand_key,
      label: b.brand_display,
      ver: b.plan_version_no || 0,
      basis: b.target_basis || "net_sales",
      amt: b.target_amount_cents,
      gm: b.std_front_gm_bps,
      stdSource: b.std_source || "boss_confirmed",
      owner: b.owner_name || "",
      cp: b.fee_counterparty || "",
      note: b.note || "",
    }));

    const fBrand = el("label", "tp-field is-full", "选择品牌");
    const selBrand = document.createElement("select");
    brandOpts.forEach((opt) => {
      const o = document.createElement("option");
      o.value = opt.key;
      o.textContent = `${opt.label}（${opt.key}）`;
      selBrand.appendChild(o);
    });
    fBrand.appendChild(selBrand);
    form.appendChild(fBrand);

    const fBasis = el("label", "tp-field", "任务考核口径");
    const selBasis = document.createElement("select");
    [
      ["net_sales", "按净销（出货净额）"],
      ["confirmed_purchase", "按厂家确认进货"],
    ].forEach(([v, txt]) => {
      const o = document.createElement("option");
      o.value = v;
      o.textContent = txt;
      selBasis.appendChild(o);
    });
    fBasis.appendChild(selBasis);
    form.appendChild(fBasis);

    const fAmt = el("label", "tp-field", "月度目标金额（万元，可留空）");
    const inpAmt = document.createElement("input");
    inpAmt.type = "number";
    inpAmt.step = "0.01";
    inpAmt.min = "0";
    inpAmt.placeholder = "例如 120";
    fAmt.appendChild(inpAmt);
    form.appendChild(fAmt);

    const fGm = el("label", "tp-field", "前台标准毛利率（%，可留空）");
    const inpGm = document.createElement("input");
    inpGm.type = "number";
    inpGm.step = "0.1";
    inpGm.placeholder = "例如 15.0";
    fGm.appendChild(inpGm);
    form.appendChild(fGm);

    const fSrc = el("label", "tp-field", "标准来源");
    const selSrc = document.createElement("select");
    [
      ["boss_confirmed", "老板拍板确认"],
      ["written_contract", "厂家合同写明"],
    ].forEach(([v, txt]) => {
      const o = document.createElement("option");
      o.value = v;
      o.textContent = txt;
      selSrc.appendChild(o);
    });
    fSrc.appendChild(selSrc);
    form.appendChild(fSrc);

    const fOwner = el("label", "tp-field", "负责人 / 业务组");
    const inpOwner = document.createElement("input");
    inpOwner.type = "text";
    inpOwner.placeholder = "例如 饮品组";
    fOwner.appendChild(inpOwner);
    form.appendChild(fOwner);

    const fCp = el("label", "tp-field", "关联厂家台账往来名（可选）");
    const inpCp = document.createElement("input");
    inpCp.type = "text";
    inpCp.placeholder = "用于自动关联费用台账";
    fCp.appendChild(inpCp);
    form.appendChild(fCp);

    const fNote = el("label", "tp-field is-full", "口径说明与备注（可选）");
    const inpNote = document.createElement("input");
    inpNote.type = "text";
    inpNote.maxLength = 500;
    inpNote.placeholder = "例如：含季度返利兜底说明";
    fNote.appendChild(inpNote);
    form.appendChild(fNote);

    const errBox = el("div", "tp-num-neg");
    errBox.style.gridColumn = "1 / -1";
    form.appendChild(errBox);

    function syncSelected() {
      const hit = brandOpts.find((x) => x.key === selBrand.value);
      if (!hit) return;
      selBasis.value = hit.basis || "net_sales";
      inpAmt.value = hit.amt != null ? (Number(hit.amt) / 1000000).toFixed(2) : "";
      inpGm.value = hit.gm != null ? (Number(hit.gm) / 100).toFixed(2) : "";
      selSrc.value = hit.stdSource || "boss_confirmed";
      inpOwner.value = hit.owner === "未指定" ? "" : hit.owner;
      inpCp.value = hit.cp || "";
      inpNote.value = hit.note || "";
    }
    selBrand.addEventListener("change", syncSelected);
    syncSelected();

    body.appendChild(form);
    shell.appendChild(body);

    const ft = el("div", "tp-dlg-ft");
    const cancelBtn = el("button", "tp-btn", "取消");
    cancelBtn.type = "button";
    cancelBtn.addEventListener("click", () => closeNativeDialog(dlg));
    const saveBtn = el("button", "tp-btn tp-btn-primary", "保存新版本");
    saveBtn.type = "button";
    saveBtn.addEventListener("click", async () => {
      errBox.textContent = "";
      const hit = brandOpts.find((x) => x.key === selBrand.value);
      if (!hit) {
        errBox.textContent = "请先选择品牌";
        return;
      }
      const amtVal = inpAmt.value.trim() ? Math.round(Number(inpAmt.value) * 1000000) : null;
      const gmVal = inpGm.value.trim() ? Math.round(Number(inpGm.value) * 100) : null;
      if (amtVal == null && gmVal == null) {
        errBox.textContent = "目标金额与毛利标准至少填写一项";
        return;
      }
      saveBtn.disabled = true;
      try {
        await global.SMBAPI.post("/api/workbench/target-profit/plans", {
          period: data.anchor_period,
          brand_key: hit.key,
          brand_display: hit.label,
          expected_version_no: hit.ver,
          target_basis: amtVal != null ? selBasis.value : null,
          target_amount_cents: amtVal,
          std_front_gm_bps: gmVal,
          std_source: selSrc.value,
          owner_name: inpOwner.value.trim(),
          fee_counterparty: inpCp.value.trim() || null,
          note: inpNote.value.trim(),
        });
        closeNativeDialog(dlg);
        if (ctx && typeof ctx.reload === "function") ctx.reload();
      } catch (e) {
        errBox.textContent = e && e.message ? e.message : "保存失败，请刷新重试";
      } finally {
        saveBtn.disabled = false;
      }
    });
    ft.appendChild(cancelBtn);
    ft.appendChild(saveBtn);
    shell.appendChild(ft);
    dlg.appendChild(shell);
    openNativeDialog(dlg);
  }

  // ── 弹窗：运营/老板设置个人净销与铺货目标 ──
  function openRepGoalModal(data, ctx) {
    const dlg = el("dialog", "tp-dialog");
    const shell = el("div", "tp-dlg-shell");
    const hd = el("div", "tp-dlg-hd");
    hd.appendChild(el("h3", "tp-dlg-title", "登记业务员个人目标"));
    const xBtn = el("button", "tp-help-pop-x", "×");
    xBtn.type = "button";
    xBtn.addEventListener("click", () => closeNativeDialog(dlg));
    hd.appendChild(xBtn);
    shell.appendChild(hd);

    const body = el("div", "tp-dlg-body");
    const form = el("div", "tp-form-grid");

    const fRep = el("label", "tp-field is-full", "业务员（按在效管辖门店校验）");
    const inpRep = document.createElement("input");
    inpRep.type = "text";
    const reps = data.preview_rep_options || (data.team_goals || []).map((t) => t.rep_user_id);
    if (reps.length) inpRep.value = reps[0];
    fRep.appendChild(inpRep);
    form.appendChild(fRep);

    const fBk = el("label", "tp-field", "品牌范围");
    const selBk = document.createElement("select");
    const allOpt = document.createElement("option");
    allOpt.value = "__ALL__";
    allOpt.textContent = "全品牌汇总";
    selBk.appendChild(allOpt);
    (data.brands || []).forEach((b) => {
      const o = document.createElement("option");
      o.value = b.brand_key;
      o.textContent = b.brand_display;
      selBk.appendChild(o);
    });
    fBk.appendChild(selBk);
    form.appendChild(fBk);

    const fAmt = el("label", "tp-field", "个人净销目标（万元）");
    const inpAmt = document.createElement("input");
    inpAmt.type = "number";
    inpAmt.step = "0.01";
    inpAmt.min = "0";
    fAmt.appendChild(inpAmt);
    form.appendChild(fAmt);

    const fDist = el("label", "tp-field", "铺货开单店数目标（家）");
    const inpDist = document.createElement("input");
    inpDist.type = "number";
    inpDist.step = "1";
    inpDist.min = "1";
    fDist.appendChild(inpDist);
    form.appendChild(fDist);

    const errBox = el("div", "tp-num-neg");
    errBox.style.gridColumn = "1 / -1";
    form.appendChild(errBox);

    body.appendChild(form);
    shell.appendChild(body);

    const ft = el("div", "tp-dlg-ft");
    const cancelBtn = el("button", "tp-btn", "取消");
    cancelBtn.type = "button";
    cancelBtn.addEventListener("click", () => closeNativeDialog(dlg));
    const saveBtn = el("button", "tp-btn tp-btn-primary", "保存个人目标");
    saveBtn.type = "button";
    saveBtn.addEventListener("click", async () => {
      errBox.textContent = "";
      const repId = inpRep.value.trim();
      const bk = selBk.value;
      const curGoal = (data.team_goals || []).find(
        (g) => g.rep_user_id === repId && g.brand_key === bk,
      );
      const amtVal = inpAmt.value.trim() ? Math.round(Number(inpAmt.value) * 1000000) : null;
      const distVal = inpDist.value.trim() ? parseInt(inpDist.value, 10) : null;
      if (!repId || (amtVal == null && distVal == null)) {
        errBox.textContent = "请填写业务员，并至少填写净销目标或铺货家数";
        return;
      }
      saveBtn.disabled = true;
      try {
        await global.SMBAPI.post("/api/workbench/target-profit/rep-goals", {
          period: data.anchor_period,
          rep_user_id: repId,
          brand_key: bk,
          expected_version_no: curGoal ? curGoal.version_no : 0,
          net_sales_target_cents: amtVal,
          target_dist_stores: distVal,
        });
        closeNativeDialog(dlg);
        if (ctx && typeof ctx.reload === "function") ctx.reload();
      } catch (e) {
        errBox.textContent = e && e.message ? e.message : "保存失败";
      } finally {
        saveBtn.disabled = false;
      }
    });
    ft.appendChild(cancelBtn);
    ft.appendChild(saveBtn);
    shell.appendChild(ft);
    dlg.appendChild(shell);
    openNativeDialog(dlg);
  }

  // ── 品牌详情抽屉（<dialog class="tp-dialog is-drawer">） ──
  async function openBrandDrawer(brandKey, ctx) {
    const dlg = el("dialog", "tp-dialog is-drawer");
    const shell = el("div", "tp-dlg-shell");
    const hd = el("div", "tp-dlg-hd");
    const ttl = el("h3", "tp-dlg-title", "正在加载品牌详情…");
    hd.appendChild(ttl);
    const xBtn = el("button", "tp-help-pop-x", "×");
    xBtn.type = "button";
    xBtn.addEventListener("click", () => closeNativeDialog(dlg));
    hd.appendChild(xBtn);
    shell.appendChild(hd);

    const body = el("div", "tp-dlg-body");
    body.appendChild(el("div", "tp-empty", "正在读取当期确定性明细与台账…"));
    shell.appendChild(body);
    dlg.appendChild(shell);
    openNativeDialog(dlg);

    try {
      const q = Object.assign({}, (ctx && ctx.queryParams) || {});
      if (uiState.windowMode) q.window_mode = uiState.windowMode;
      const detail = await global.SMBAPI.get(
        `/api/workbench/target-profit/brands/${encodeURIComponent(brandKey)}`,
        q,
      );
      body.replaceChildren();
      const br = detail.brand || {};
      ttl.textContent = `${br.brand_display || brandKey}（${detail.anchor_period}）`;

      // 1. 协同深链条
      const linkBox = el("div", "tp-link-bar");
      const v2Link = el("a", "tp-btn", "去 /v2 看毛利瀑布 →");
      v2Link.href = global.SMBAPI.buildSwitchUrl ? global.SMBAPI.buildSwitchUrl("/v2") : "/v2";
      linkBox.appendChild(v2Link);

      if (detail.view_mode === "finance" && ctx && typeof ctx.goTab === "function") {
        const feeBtn = el("button", "tp-btn", "去费用与返利查回单 →");
        feeBtn.type = "button";
        feeBtn.addEventListener("click", () => {
          closeNativeDialog(dlg);
          ctx.goTab("expenses-roi");
        });
        linkBox.appendChild(feeBtn);
      }
      if (ctx && typeof ctx.goTab === "function") {
        const prodBtn = el("button", "tp-btn", "去商品动销查缺口店 →");
        prodBtn.type = "button";
        prodBtn.addEventListener("click", () => {
          closeNativeDialog(dlg);
          ctx.goTab("products");
        });
        linkBox.appendChild(prodBtn);
      }
      body.appendChild(linkBox);

      // 2. 财务完整视角：厂投四态 + 兑现打折测算滑块 + 老板拍板
      if (detail.view_mode === "finance") {
        const rebSec = el("div", "tp-sec-box");
        const rebHd = el("div", "tp-sec-hd");
        rebHd.appendChild(el("span", "", "厂投四态与保本测算"));
        rebHd.appendChild(makeHelpBtn("break_even"));
        rebSec.appendChild(rebHd);

        const kv = el("div", "tp-kv-grid");
        [
          ["前台毛利一", fmtYuan(br.front_gp1_cents)],
          ["差标准毛利", fmtYuan(br.margin_gap_cents)],
          ["应计可兜厂投", fmtYuan(br.accrued_cents)],
          ["已申报厂投", fmtYuan(br.claimed_cents)],
          ["已确认补偿", fmtYuan(br.confirmed_comp_cents)],
          ["已到账实收", fmtYuan(br.received_cents)],
          ["经销商总垫付", fmtYuan(br.total_advanced_cents)],
          ["净可用厂投池", fmtYuan(br.net_policy_rebate_cents)],
        ].forEach(([k, v]) => {
          const item = el("div", "tp-kv-item");
          item.appendChild(el("span", "tp-kv-k", k));
          item.appendChild(el("span", "tp-kv-v", v));
          kv.appendChild(item);
        });
        rebSec.appendChild(kv);

        if (br.excluded_book_cost_subsidy_cents > 0 || br.excluded_rows_advanced_cents > 0) {
          rebSec.appendChild(
            el(
              "div",
              "tp-brand-sub",
              `防双计披露：随货折让已冲进价 ${fmtYuan(br.excluded_book_cost_subsidy_cents)} 不重复加回厂投池；该类行上垫付 ${fmtYuan(br.excluded_rows_advanced_cents)} 已照常扣减。`,
            ),
          );
        }

        // 厂投兑现打折压力测试（纯前端试算，显式标明测算）
        if (br.accrued_cents > 0 && br.margin_gap_cents != null) {
          const simRow = el("div", "tp-slider-row");
          simRow.appendChild(el("span", "", "若厂投按"));
          const slider = document.createElement("input");
          slider.type = "range";
          slider.min = "0";
          slider.max = "100";
          slider.step = "1";
          slider.value = "100";
          const pctLbl = el("strong", "", "100%");
          const simRes = el("span", "tp-chip");
          function updateSim() {
            const p = Number(slider.value);
            pctLbl.textContent = `${p}%`;
            const effReb = Math.round((Number(br.accrued_cents) * p) / 100);
            const diff = effReb - Number(br.margin_gap_cents) + Number(br.front_surplus_cents || 0) - Number(br.total_advanced_cents || 0);
            if (diff >= 0) {
              simRes.className = "tp-chip is-ok";
              simRes.textContent = `试算盈余 ${fmtWan(diff)}`;
            } else {
              simRes.className = "tp-chip is-danger";
              simRes.textContent = `试算缺口 ${fmtWan(-diff)}`;
            }
          }
          slider.addEventListener("input", updateSim);
          updateSim();
          simRow.appendChild(slider);
          simRow.appendChild(pctLbl);
          simRow.appendChild(el("span", "", "兑现："));
          simRow.appendChild(simRes);
          rebSec.appendChild(simRow);
        }
        body.appendChild(rebSec);

        // 老板拍板区（仅 boss/admin 且非 demo 可写）
        const decSec = el("div", "tp-sec-box");
        decSec.appendChild(el("div", "tp-sec-hd", "老板去留拍板"));
        const canDecide = !ctx.isDemo && (ctx.role === "boss" || ctx.role === "admin");
        if (canDecide) {
          let picked = "hold";
          const btnRow = el("div", "tp-dec-btns");
          const decButtons = [];
          [
            ["push", "主推加资源"],
            ["hold", "稳盘盯兑现"],
            ["drop", "收缩谈条件"],
          ].forEach(([k, lbl]) => {
            const b = el("button", `tp-dec-btn ${k === picked ? "is-active" : ""}`, lbl);
            b.type = "button";
            b.addEventListener("click", () => {
              picked = k;
              decButtons.forEach((x) => x.btn.classList.toggle("is-active", x.key === picked));
            });
            decButtons.push({ key: k, btn: b });
            btnRow.appendChild(b);
          });
          decSec.appendChild(btnRow);

          const rsnInp = document.createElement("input");
          rsnInp.className = "tp-input";
          rsnInp.type = "text";
          rsnInp.placeholder = "一句话备注拍板理由（可选）";
          decSec.appendChild(rsnInp);

          const decErr = el("div", "tp-num-neg");
          decSec.appendChild(decErr);

          const submitDec = el("button", "tp-btn tp-btn-primary", "确认落盘拍板");
          submitDec.type = "button";
          submitDec.addEventListener("click", async () => {
            decErr.textContent = "";
            submitDec.disabled = true;
            try {
              await global.SMBAPI.post("/api/workbench/target-profit/decisions", {
                period: detail.anchor_period,
                brand_key: br.brand_key,
                decision: picked,
                reason: rsnInp.value.trim(),
              });
              closeNativeDialog(dlg);
              if (ctx && typeof ctx.reload === "function") ctx.reload();
            } catch (e) {
              decErr.textContent = e && e.message ? e.message : "拍板提交失败";
            } finally {
              submitDec.disabled = false;
            }
          });
          decSec.appendChild(submitDec);
        } else if (ctx.isDemo) {
          decSec.appendChild(el("div", "tp-brand-sub", "演示模式只读，正式环境老板账号可在此一键拍板。"));
        }

        const decHist = detail.decisions || [];
        if (decHist.length) {
          decHist.slice(0, 5).forEach((d) => {
            const dm = DECISION_LABELS[d.decision] || { text: d.decision, cls: "" };
            const row = el("div", "tp-kv-item");
            row.appendChild(el("span", `tp-chip ${dm.cls}`, dm.text));
            row.appendChild(
              el(
                "span",
                "tp-brand-sub",
                `${d.decided_by} · ${String(d.decided_at || "").slice(0, 10)}${d.reason ? ` · ${d.reason}` : ""}`,
              ),
            );
            decSec.appendChild(row);
          });
        }
        body.appendChild(decSec);
      } else {
        // ops / scm 非财务抽屉：仅看进度与脱敏三字段拍板
        const nfSec = el("div", "tp-sec-box");
        nfSec.appendChild(el("div", "tp-sec-hd", "任务进度与库存状态"));
        const kv = el("div", "tp-kv-grid");
        [
          ["考核口径", br.target_basis === "confirmed_purchase" ? "厂家进货" : br.target_basis === "net_sales" ? "净销出货" : "未设目标"],
          ["完成率", progressText(br.completion_pct, br.achieved, br.target_amount_cents ?? br.net_sales_target_amount_cents)],
          ["库存可销", br.inventory_days != null ? `${br.inventory_days} 天` : "待核"],
          ["状态", br.non_finance_risk_label || "—"],
        ].forEach(([k, v]) => {
          const item = el("div", "tp-kv-item");
          item.appendChild(el("span", "tp-kv-k", k));
          item.appendChild(el("span", "tp-kv-v", v));
          kv.appendChild(item);
        });
        nfSec.appendChild(kv);
        body.appendChild(nfSec);

        const decs = detail.decisions || [];
        if (decs.length) {
          const dSec = el("div", "tp-sec-box");
          dSec.appendChild(el("div", "tp-sec-hd", "老板定调"));
          decs.slice(0, 3).forEach((d) => {
            const dm = DECISION_LABELS[d.decision] || { text: d.decision, cls: "" };
            const r = el("div", "tp-kv-item");
            r.appendChild(el("span", `tp-chip ${dm.cls}`, dm.text));
            r.appendChild(el("span", "tp-brand-sub", `${d.decided_by} · ${String(d.decided_at || "").slice(0, 10)}`));
            dSec.appendChild(r);
          });
          body.appendChild(dSec);
        }
      }

      // 3. 团队个人拆解（通用）
      const team = detail.team_breakdown || [];
      if (team.length) {
        const tSec = el("div", "tp-sec-box");
        tSec.appendChild(el("div", "tp-sec-hd", "业务员进度拆解"));
        team.forEach((tg) => {
          const row = el("div", "tp-kv-item");
          row.appendChild(el("span", "tp-kv-k", `${tg.rep_user_id}（${tg.brand_key === "__ALL__" ? "全品牌" : "本品牌"}）`));
          row.appendChild(
            el(
              "span",
              "tp-kv-v",
              `${fmtYuan(tg.actual_net_sales_cents)} / ${fmtYuan(tg.net_sales_target_cents)} (${progressText(tg.completion_pct, tg.achieved, tg.net_sales_target_cents)})`,
            ),
          );
          tSec.appendChild(row);
        });
        body.appendChild(tSec);
      }
    } catch (e) {
      body.replaceChildren(el("div", "tp-empty", `读取详情失败：${(e && e.message) || "未知错误"}`));
    }
  }

  // ── 业务员本人 / 管理岗预览视图 ──
  function buildSalesView(data, ctx) {
    const frag = document.createDocumentFragment();
    if (data.view_mode === "sales_preview") {
      const bar = el("div", "tp-notice");
      bar.appendChild(el("span", "", `正在预览业务员「${data.rep_user_id}」的本人视角（与该业务员实际登录看到的数据完全一致）`));
      const backBtn = el("button", "tp-btn", "返回管理全盘");
      backBtn.type = "button";
      backBtn.addEventListener("click", () => {
        uiState.previewRepId = "";
        if (ctx && typeof ctx.reload === "function") ctx.reload();
      });
      bar.appendChild(backBtn);
      frag.appendChild(bar);
    }

    const goalGrid = el("div", "tp-sales-grid");
    (data.goals || []).forEach((g) => {
      const card = el("div", "tp-goal-card");
      const hd = el("div", "tp-sec-hd");
      hd.appendChild(el("span", "", g.brand_display || g.brand_key));
      if (g.achieved === true) {
        hd.appendChild(el("span", "tp-chip is-ok", "已达标"));
      } else if (g.pace_hint === "missed") {
        hd.appendChild(el("span", "tp-chip is-danger", "未达标"));
      } else if (g.pace_hint === "need_speedup") {
        hd.appendChild(el("span", "tp-chip is-danger", "需提速"));
      }
      card.appendChild(hd);

      card.appendChild(makeProgressNode(g));

      const kv = el("div", "tp-kv-grid");
      [
        ["已完成净销", fmtYuan(g.actual_net_sales_cents)],
        ["当月目标", fmtYuan(g.net_sales_target_cents)],
        ["还差多少", fmtYuan(g.remaining_cents)],
        ["余期日均需做", g.required_daily_cents != null ? fmtYuan(g.required_daily_cents) : "—"],
        [
          "开单铺货门店",
          g.target_dist_stores != null
            ? `${g.actual_dist_stores} / ${g.target_dist_stores} 家`
            : `${g.actual_dist_stores} 家`,
        ],
      ].forEach(([k, v]) => {
        const item = el("div", "tp-kv-item");
        item.appendChild(el("span", "tp-kv-k", k));
        item.appendChild(el("span", "tp-kv-v", v));
        kv.appendChild(item);
      });
      card.appendChild(kv);
      goalGrid.appendChild(card);
    });
    frag.appendChild(goalGrid);

    const gapCard = el("div", "tp-card");
    const gHd = el("div", "tp-card-hd");
    gHd.appendChild(el("div", "tp-card-title", `优先补铺货门店（${(data.gap_stores || []).length} 家）`));
    gapCard.appendChild(gHd);

    const gaps = data.gap_stores || [];
    if (!gaps.length) {
      gapCard.appendChild(el("div", "tp-empty", "当前在管门店的核心畅销品已全部铺齐"));
    } else {
      const tw = el("div", "tp-table-wrap");
      const tbl = el("table", "tp-table");
      const thead = document.createElement("thead");
      const tr = document.createElement("tr");
      ["门店名称", "当期拿货", "缺畅销品数", "优先推荐补货品"].forEach((h, i) => {
        const th = el("th", i === 1 || i === 2 ? "is-num" : "", h);
        tr.appendChild(th);
      });
      thead.appendChild(tr);
      tbl.appendChild(thead);
      const tbody = document.createElement("tbody");
      gaps.forEach((st) => {
        const r = document.createElement("tr");
        r.appendChild(el("td", "", st.customer_name));
        r.appendChild(el("td", "is-num", fmtWan(st.period_sales_cents)));
        r.appendChild(el("td", "is-num tp-num-neg", `${st.missing_a_count} 品`));
        r.appendChild(el("td", "", (st.missing_a_names || []).join("、") || "—"));
        tbody.appendChild(r);
      });
      tbl.appendChild(tbody);
      tw.appendChild(tbl);
      gapCard.appendChild(tw);
    }
    frag.appendChild(gapCard);
    return frag;
  }

  function prettyBrandScope(brandKey, brandNameMap) {
    if (brandKey === "__ALL__") return "全品牌汇总";
    if (brandNameMap && brandNameMap[brandKey]) return brandNameMap[brandKey];
    return String(brandKey || "").replace(/^(ont|tag|cat):/, "") || "—";
  }

  // ── 团队进度汇总表（管理岗共用） ──
  function buildTeamSection(data) {
    const team = data.team_goals || [];
    const unalloc = (data.unallocated_by_brand || []).filter((u) => Number(u.unallocated_cents) !== 0);
    if (!team.length && !unalloc.length) return null;
    const brandNameMap = {};
    (data.brands || []).forEach((b) => {
      if (b && b.brand_key && b.brand_display) brandNameMap[b.brand_key] = b.brand_display;
    });

    const card = el("div", "tp-card");
    const hd = el("div", "tp-card-hd");
    hd.appendChild(el("div", "tp-card-title", `团队个人目标跟进（${team.length} 项）`));
    if (unalloc.length) {
      const gapWrap = el("div", "tp-filter-row");
      unalloc.slice(0, 4).forEach((u) => {
        const lbl =
          u.unallocated_cents > 0
            ? `${u.brand_display} 待拆 ${fmtWan(u.unallocated_cents)}`
            : `${u.brand_display} 超拆 ${fmtWan(-u.unallocated_cents)}`;
        gapWrap.appendChild(el("span", "tp-chip is-warn", lbl));
      });
      hd.appendChild(gapWrap);
    }
    card.appendChild(hd);

    if (team.length) {
      const tw = el("div", "tp-table-wrap");
      const tbl = el("table", "tp-table");
      const thead = document.createElement("thead");
      const tr = document.createElement("tr");
      ["业务员", "考核范围", "完成进度", "实际净销", "目标净销", "铺货门店", "余期日均需做"].forEach((h, idx) => {
        tr.appendChild(el("th", idx >= 3 ? "is-num" : "", h));
      });
      thead.appendChild(tr);
      tbl.appendChild(thead);
      const tbody = document.createElement("tbody");
      team.forEach((tg) => {
        const r = document.createElement("tr");
        r.appendChild(el("td", "", tg.rep_user_id));
        r.appendChild(el("td", "", prettyBrandScope(tg.brand_key, brandNameMap)));
        const progTd = document.createElement("td");
        progTd.appendChild(makeProgressNode(tg));
        r.appendChild(progTd);
        r.appendChild(el("td", "is-num", fmtYuan(tg.actual_net_sales_cents)));
        r.appendChild(el("td", "is-num", fmtYuan(tg.net_sales_target_cents)));
        r.appendChild(
          el(
            "td",
            "is-num",
            tg.target_dist_stores != null
              ? `${tg.actual_dist_stores}/${tg.target_dist_stores}`
              : String(tg.actual_dist_stores),
          ),
        );
        r.appendChild(el("td", "is-num", tg.required_daily_cents != null ? fmtYuan(tg.required_daily_cents) : "—"));
        tbody.appendChild(r);
      });
      tbl.appendChild(tbody);
      tw.appendChild(tbl);
      card.appendChild(tw);
    }
    return card;
  }

  // ── 主渲染入口 ──
  function render(container, env, ctx) {
    closeHelpPopover();
    const wrap = el("div", "tp-wrap");
    if (!env || !env.availability) {
      wrap.appendChild(el("div", "tp-empty", "暂无目标与毛利数据"));
      container.replaceChildren(wrap);
      return;
    }
    if (env.availability.status === "locked") {
      const card = el("div", "tp-card");
      card.appendChild(el("div", "tp-empty", env.availability.unlock_hint || "请先导入销售明细与商品主档"));
      wrap.appendChild(card);
      container.replaceChildren(wrap);
      return;
    }

    const d = env.data || {};
    const vm = d.view_mode || "finance";
    const isFin = vm === "finance";
    const isSales = vm === "sales_self" || vm === "sales_preview";

    // 1. 顶部工具栏（极简单行 + ? 气泡）
    const toolbar = el("div", "tp-toolbar");
    const tLeft = el("div", "tp-title-row");
    tLeft.appendChild(el("h2", "tp-title", "目标与毛利"));
    tLeft.appendChild(makeHelpBtn("module"));
    if (d.anchor_period) tLeft.appendChild(el("span", "tp-chip is-brand", `${d.anchor_period} 账期`));
    if (d.remaining_days > 0) tLeft.appendChild(el("span", "tp-chip", `本月剩 ${d.remaining_days} 天`));
    toolbar.appendChild(tLeft);

    const tRight = el("div", "tp-toolbar-right");
    // 窗口切换胶囊
    const seg = el("div", "tp-seg");
    [
      ["", "整月"],
      ["mtd", "本月至今"],
      ["7d", "近7天"],
      ["3d", "近3天"],
      ["1d", "近1天"],
    ].forEach(([mode, lbl]) => {
      const b = el("button", `tp-seg-btn ${uiState.windowMode === mode ? "is-active" : ""}`, lbl);
      b.type = "button";
      b.addEventListener("click", () => {
        uiState.windowMode = mode;
        if (ctx && typeof ctx.reload === "function") ctx.reload();
      });
      seg.appendChild(b);
    });
    tRight.appendChild(seg);

    // 财务岗：预览业务员视角选择器 + 登记重点品牌按钮
    if (isFin && Array.isArray(d.preview_rep_options) && d.preview_rep_options.length) {
      const prevSel = el("select", "tp-select");
      prevSel.setAttribute("aria-label", "切换业务员只读预览");
      const optAll = document.createElement("option");
      optAll.value = "";
      optAll.textContent = "管理全盘视角";
      prevSel.appendChild(optAll);
      d.preview_rep_options.forEach((rep) => {
        const o = document.createElement("option");
        o.value = rep;
        o.textContent = `预览：${rep}`;
        if (uiState.previewRepId === rep) o.selected = true;
        prevSel.appendChild(o);
      });
      prevSel.addEventListener("change", () => {
        uiState.previewRepId = prevSel.value;
        if (ctx && typeof ctx.reload === "function") ctx.reload();
      });
      tRight.appendChild(prevSel);
    }

    if (isFin) {
      const addPlanBtn = el("button", "tp-btn tp-btn-primary", "+ 登记品牌目标");
      addPlanBtn.type = "button";
      if (ctx && ctx.isDemo) {
        addPlanBtn.disabled = true;
        addPlanBtn.title = "演示模式只读，正式环境可版本化登记重点品牌目标与标准";
      } else {
        addPlanBtn.addEventListener("click", () => openPlanModal(d, ctx));
      }
      tRight.appendChild(addPlanBtn);
    }
    if ((isFin || vm === "ops") && (ctx && (ctx.role === "boss" || ctx.role === "admin" || ctx.role === "ops"))) {
      const addRepBtn = el("button", "tp-btn", "+ 设个人目标");
      addRepBtn.type = "button";
      if (ctx && ctx.isDemo) {
        addRepBtn.disabled = true;
        addRepBtn.title = "演示模式只读";
      } else {
        addRepBtn.addEventListener("click", () => openRepGoalModal(d, ctx));
      }
      tRight.appendChild(addRepBtn);
    }

    toolbar.appendChild(tRight);
    wrap.appendChild(toolbar);
    if (isFin && Array.isArray(d.bestseller_risks) && d.bestseller_risks.length) {
      const panel = el("details", "tp-notice");
      panel.appendChild(el("summary", "", "必铺参照含负毛利或待核畅销品，请确认是否为引流品"));
      d.bestseller_risks.forEach((msg) => panel.appendChild(el("div", "", msg)));
      wrap.appendChild(panel);
    }

    if (uiState.windowMode === "7d") {
      const recent = d.kpi && d.kpi.recent_7d_sales_cents;
      wrap.appendChild(el("div", "tp-notice", "月任务按月初至截止日累计，近7天用于判断速度。" +
        (recent != null ? ` 近7天净销 ${fmtWan(recent)}。` : "")));
    }

    // 2. 业务员分支
    if (isSales) {
      wrap.appendChild(buildSalesView(d, ctx));
      container.replaceChildren(wrap);
      return;
    }

    // 3. 跨月/异常轻量提示
    if (d.window_type === "cross_month") {
      wrap.appendChild(
        el(
          "div",
          "tp-notice is-warn",
          "当前为跨月日期区间，仅展示区间净销与区间实际毛利一；切回单自然月即可核对月度任务与厂投底线。",
        ),
      );
    }
    if (d.unattributed_return_count > 0) {
      const net = d.kpi && d.kpi.total_net_sales_cents;
      wrap.appendChild(el("div", "tp-notice is-warn",
        `${d.unattributed_return_count} 笔已确认退货未拆商品行（${fmtYuan(d.unattributed_return_cents)}），品牌净销和毛利待核。` +
        (net != null ? ` 全盘净销 ${fmtYuan(net)}。` : "")));
    }
    if (d.unattributed_header_only_cents > 0) {
      wrap.appendChild(
        el(
          "div",
          "tp-notice is-warn",
          `提示：区间内另有 ${fmtWan(d.unattributed_header_only_cents)} 仅单头订单未拆商品行，未计入各品牌分项。`,
        ),
      );
    }

    // 4. 短窗行为模式（3d / 1d）
    if (d.short_window_behavior_only && d.short_window_behavior) {
      wrap.appendChild(buildShortWindowPanel(d.short_window_behavior));
    }

    // 5. KPI 卡片
    if (isFin) {
      const k = d.kpi || {};
      const kGrid = el("div", "tp-kpi-grid");
      kGrid.appendChild(
        makeKpiCard(
          "净销任务进度",
          progressText(k.net_sales_completion_pct, k.net_sales_achieved, k.net_sales_target_cents),
          k.net_sales_target_cents != null
            ? `${fmtYuan(k.net_sales_actual_cents)} / ${fmtYuan(k.net_sales_target_cents)}`
            : "点击右上角登记净销目标",
          k.net_sales_achieved === true ? "is-ok" : "",
          "net_sales_kpi",
        ),
      );
      kGrid.appendChild(
        makeKpiCard(
          "厂家进货进度",
          progressText(k.purchase_completion_pct, k.purchase_achieved, k.purchase_target_cents),
          k.purchase_target_cents != null
            ? `${fmtYuan(k.purchase_actual_cents)} / ${fmtYuan(k.purchase_target_cents)}`
            : "仅汇总进货考核品牌",
          k.purchase_achieved === true ? "is-ok" : "",
          "purchase_kpi",
        ),
      );
      kGrid.appendChild(
        makeKpiCard(
          "差标准毛利",
          k.total_margin_gap_cents != null ? fmtWan(k.total_margin_gap_cents) : "—",
          `已定标准 ${k.confirmed_std_brand_count || 0} 个 · 待补 ${k.incomplete_brand_count || 0} 个` +
            (k.missing_cost_sales_cents ? ` · 缺进价销售额 ${fmtYuan(k.missing_cost_sales_cents)}` : ""),
          k.total_margin_gap_cents == null ? "" : k.total_margin_gap_cents > 0 ? "is-danger" : k.incomplete_brand_count ? "is-warn" : "is-ok",
          "margin_gap_kpi",
        ),
      );
      kGrid.appendChild(
        makeKpiCard(
          "靠厂投兜底",
          `${k.rebate_hold_brand_count || 0} 个品牌`,
          `待收厂投 ${fmtWan(k.rebate_hold_pending_cents)}`,
          k.rebate_hold_brand_count > 0 ? "is-purple" : "",
          "rebate_hold_kpi",
        ),
      );
      wrap.appendChild(kGrid);

      // 品类热力筛选卡
      const cats = d.category_cards || [];
      if (cats.length) {
        const strip = el("div", "tp-cat-strip");
        cats.forEach((c) => {
          const pill = el(
            "button",
            `tp-cat-pill ${uiState.categoryFilter === c.category ? "is-active" : ""}`,
          );
          pill.type = "button";
          pill.appendChild(el("span", "tp-cat-name", c.category));
          pill.appendChild(el("span", "tp-cat-meta", `${c.missed}/${c.total} 未达标`));
          if (c.gap_cents > 0) pill.appendChild(el("span", "tp-cat-gap", `缺 ${fmtWan(c.gap_cents)}`));
          pill.addEventListener("click", () => {
            uiState.categoryFilter = uiState.categoryFilter === c.category ? "" : c.category;
            render(container, env, ctx);
          });
          strip.appendChild(pill);
        });
        wrap.appendChild(strip);
      }
    } else {
      const brs = d.brands || [];
      const needSpeed = brs.filter((b) => b.pace_hint === "need_speedup").length;
      const hiInv = brs.filter((b) => b.inventory_days != null && b.inventory_days >= 35).length;
      const pendingInv = brs.filter((b) => b.inventory_days == null).length;
      const kGrid = el("div", "tp-kpi-grid is-3");
      kGrid.appendChild(makeKpiCard("跟进品牌数", `${brs.length} 个`, vm === "ops" ? "运营净销与铺货视角" : "供应链进货与库存视角"));
      kGrid.appendChild(makeKpiCard("进度需提速", `${needSpeed} 个`, "日均需做 ≥ 近7天 1.25 倍", needSpeed > 0 ? "is-warn" : "is-ok"));
      kGrid.appendChild(makeKpiCard("高库存品牌", `${hiInv} 个`, "可销天数 ≥ 35 天" + (pendingInv ? ` · ${pendingInv} 个待核` : ""), hiInv > 0 ? "is-danger" : pendingInv ? "is-warn" : "is-ok"));
      wrap.appendChild(kGrid);
    }

    // 6. 主品牌表
    const tblCard = el("div", "tp-card");
    const tblHd = el("div", "tp-card-hd");
    tblHd.appendChild(el("div", "tp-card-title", isFin ? "品牌目标、毛利与厂投总表" : "品牌任务与库存进度表"));

    const fltRow = el("div", "tp-filter-row");
    if (isFin) {
      [
        ["all", "全部"],
        ["gap", "未达标"],
        ["rebate", "靠厂投兜底"],
        ["danger", "倒挂/全给也亏"],
        ["nostd", "未定标准"],
      ].forEach(([fk, flbl]) => {
        const b = el("button", `tp-pill-flt ${uiState.statusFilter === fk ? "is-active" : ""}`, flbl);
        b.type = "button";
        b.addEventListener("click", () => {
          uiState.statusFilter = fk;
          render(container, env, ctx);
        });
        fltRow.appendChild(b);
      });
    }
    const searchInp = el("input", "tp-input");
    searchInp.type = "search";
    searchInp.placeholder = "搜品牌 / 负责人";
    searchInp.value = uiState.searchText;
    let isSearchComposing = false;
    searchInp.addEventListener("compositionstart", () => {
      isSearchComposing = true;
    });
    searchInp.addEventListener("compositionend", () => {
      isSearchComposing = false;
      uiState.searchText = searchInp.value.trim();
      renderBrandTableArea();
    });
    searchInp.addEventListener("input", (ev) => {
      if (isSearchComposing || (ev && ev.isComposing)) return;
      uiState.searchText = searchInp.value.trim();
      renderBrandTableArea();
    });
    fltRow.appendChild(searchInp);
    tblHd.appendChild(fltRow);
    tblCard.appendChild(tblHd);

    const tableHost = el("div", "tp-brand-table-host");
    tblCard.appendChild(tableHost);

    function renderBrandTableArea() {
      let rows = (d.brands || []).slice();
      if (uiState.categoryFilter) {
        rows = rows.filter((r) => {
          const ckey = r.margin_gap_cents == null && isFin ? "待补标准/进价" : r.category_label;
          return ckey === uiState.categoryFilter;
        });
      }
      if (uiState.searchText) {
        const q = uiState.searchText.toLowerCase();
        rows = rows.filter(
          (r) =>
            String(r.brand_display || "").toLowerCase().includes(q) ||
            String(r.owner_name || "").toLowerCase().includes(q),
        );
      }
      if (isFin) {
        if (uiState.statusFilter === "gap") {
          rows = rows.filter((r) => r.margin_gap_cents != null && r.margin_gap_cents > 0);
        } else if (uiState.statusFilter === "rebate") {
          rows = rows.filter(
            (r) =>
              r.break_even_status === "rebate_dependent" ||
              r.break_even_status === "rebate_dependent_partial_month_provisional",
          );
        } else if (uiState.statusFilter === "danger") {
          rows = rows.filter(
            (r) =>
              r.break_even_status === "deficit_even_full" ||
              r.break_even_status === "advance_exceeds_receivable",
          );
        } else if (uiState.statusFilter === "nostd") {
          rows = rows.filter((r) => r.std_front_gm_bps == null);
        }
      }

      // 排序
      rows.sort((a, b) => {
        const dir = uiState.sortDir === "asc" ? 1 : -1;
        const k = uiState.sortKey;
        const av =
          k === "sales"
            ? Number(a.net_sales_cents ?? a.net_sales_actual_cents ?? -1)
            : k === "pct"
              ? Number(a.completion_pct ?? -1)
              : Number(a.margin_gap_cents ?? -1);
        const bv =
          k === "sales"
            ? Number(b.net_sales_cents ?? b.net_sales_actual_cents ?? -1)
            : k === "pct"
              ? Number(b.completion_pct ?? -1)
              : Number(b.margin_gap_cents ?? -1);
        return (av - bv) * dir;
      });

      if (!rows.length) {
        tableHost.replaceChildren(el("div", "tp-empty", "当前筛选条件下没有品牌记录"));
        return;
      }

      const tw = el("div", "tp-table-wrap");
      const tbl = el("table", "tp-table");
      const thead = document.createElement("thead");
      const htr = document.createElement("tr");

      function addTh(label, opts) {
        const o = opts || {};
        const th = el("th", o.num ? "is-num" : "");
        if (o.sortKey) {
          th.setAttribute(
            "aria-sort",
            uiState.sortKey === o.sortKey
              ? uiState.sortDir === "asc"
                ? "ascending"
                : "descending"
              : "none",
          );
          const sBtn = el("button", "tp-th-btn", label);
          sBtn.type = "button";
          sBtn.addEventListener("click", () => {
            if (uiState.sortKey === o.sortKey) {
              uiState.sortDir = uiState.sortDir === "desc" ? "asc" : "desc";
            } else {
              uiState.sortKey = o.sortKey;
              uiState.sortDir = "desc";
            }
            renderBrandTableArea();
          });
          th.appendChild(sBtn);
        } else {
          th.appendChild(el("span", "", label));
        }
        if (o.helpKey) th.appendChild(makeHelpBtn(o.helpKey));
        htr.appendChild(th);
      }

      if (isFin) {
        addTh("品牌 / 口径");
        addTh("任务进度", { sortKey: "pct" });
        addTh("净销额", { num: true, sortKey: "sales" });
        addTh("前台毛利", { num: true, helpKey: "front_gm" });
        addTh("标准线", { num: true, helpKey: "std_gm" });
        addTh("差标准毛利", { num: true, sortKey: "margin_gap", helpKey: "margin_gap_kpi" });
        addTh("保本厂投底线", { helpKey: "break_even" });
        addTh("状态 / 拍板");
      } else if (vm === "ops") {
        addTh("品牌 / 口径");
        addTh("任务完成率", { sortKey: "pct" });
        addTh("净销额", { num: true, sortKey: "sales" });
        addTh("库存可销", { num: true });
        addTh("状态 / 拍板");
      } else {
        addTh("品牌 / 口径");
        addTh("任务进度", { sortKey: "pct" });
        addTh("当期达成 / 目标", { num: true });
        addTh("净销额", { num: true, sortKey: "sales" });
        addTh("库存可销", { num: true });
        addTh("状态 / 拍板");
      }

      thead.appendChild(htr);
      tbl.appendChild(thead);

      const tbody = document.createElement("tbody");
      rows.forEach((r) => {
        const tr = el("tr", "tp-row-click");
        tr.addEventListener("click", () => openBrandDrawer(r.brand_key, ctx));

        const bTd = document.createElement("td");
        const bWrap = el("div", "tp-brand-cell");
        const bNm = el("div", "tp-brand-name", r.brand_display);
        if (r.target_basis === "confirmed_purchase") {
          bNm.appendChild(el("span", "tp-chip", "进货"));
        } else if (r.target_basis === "net_sales") {
          bNm.appendChild(el("span", "tp-chip is-brand", "净销"));
        }
        bWrap.appendChild(bNm);
        bWrap.appendChild(el("div", "tp-brand-sub", `${r.category_label} · ${r.owner_name}`));
        bTd.appendChild(bWrap);
        tr.appendChild(bTd);

        const pTd = document.createElement("td");
        pTd.appendChild(makeProgressNode(r));
        tr.appendChild(pTd);

        if (isFin) {
          tr.appendChild(el("td", "is-num", fmtWan(r.net_sales_cents)));
          const gmTd = el("td", "is-num");
          if (r.front_gm_bps != null) {
            gmTd.appendChild(el("div", "", fmtBps(r.front_gm_bps)));
            gmTd.appendChild(el("div", "tp-brand-sub", fmtWan(r.front_gp1_cents)));
            if (r.cost_coverage_status === "partial") {
              gmTd.appendChild(el("div", "tp-brand-sub", `仅覆盖 ${fmtYuan(r.covered_net_sales_cents)} · 缺进价 ${fmtYuan(r.missing_cost_sales_cents)}`));
            }
          } else {
            gmTd.appendChild(el("span", "tp-muted", r.cost_coverage_status === "locked" ? "暂锁定" : "待补进价"));
          }
          tr.appendChild(gmTd);

          const stdTd = el("td", "is-num");
          if (r.std_front_gm_bps != null) {
            stdTd.textContent = fmtBps(r.std_front_gm_bps);
          } else if (r.ref_90d_gm_bps != null) {
            stdTd.appendChild(el("span", "tp-muted", `参考 ${fmtBps(r.ref_90d_gm_bps)}`));
          } else {
            stdTd.appendChild(el("span", "tp-muted", "未定"));
          }
          tr.appendChild(stdTd);

          const gapTd = el("td", "is-num");
          if (r.margin_gap_cents != null && r.margin_gap_cents > 0) {
            gapTd.classList.add("tp-num-neg");
            gapTd.textContent = fmtWan(r.margin_gap_cents);
          } else if (r.margin_gap_cents === 0) {
            gapTd.classList.add("tp-num-pos");
            gapTd.textContent = "毛利达标";
          } else {
            gapTd.appendChild(el("span", "tp-muted", "—"));
          }
          tr.appendChild(gapTd);

          const be = breakEvenLabel(r);
          const beTd = document.createElement("td");
          beTd.appendChild(el("span", `tp-chip ${be.cls}`, be.text));
          tr.appendChild(beTd);

          const stTd = document.createElement("td");
          stTd.appendChild(riskBadge(r.risk_code, r.risk_label));
          if (r.latest_decision && DECISION_LABELS[r.latest_decision.decision]) {
            const dm = DECISION_LABELS[r.latest_decision.decision];
            const tag = el("span", `tp-chip ${dm.cls}`, dm.text);
            tag.style.marginLeft = "4px";
            stTd.appendChild(tag);
          }
          tr.appendChild(stTd);
        } else if (vm === "ops") {
          tr.appendChild(
            el(
              "td",
              "is-num",
              r.net_sales_actual_cents != null ? fmtWan(r.net_sales_actual_cents) : r.target_basis === "confirmed_purchase" ? "进货保密" : "待核",
            ),
          );
          tr.appendChild(el("td", "is-num", r.inventory_days != null ? `${r.inventory_days} 天` : "待核"));
          const stTd = document.createElement("td");
          stTd.appendChild(riskBadge(r.non_finance_risk_code, r.non_finance_risk_label));
          if (r.latest_decision && DECISION_LABELS[r.latest_decision.decision]) {
            const dm = DECISION_LABELS[r.latest_decision.decision];
            const tag = el("span", `tp-chip ${dm.cls}`, dm.text);
            tag.style.marginLeft = "4px";
            stTd.appendChild(tag);
          }
          tr.appendChild(stTd);
        } else {
          tr.appendChild(
            el(
              "td",
              "is-num",
              r.target_amount_cents != null
                ? `${fmtWan(r.actual_basis_cents)} / ${fmtWan(r.target_amount_cents)}`
                : "—",
            ),
          );
          tr.appendChild(el("td", "is-num", fmtWan(r.net_sales_cents)));
          tr.appendChild(el("td", "is-num", r.inventory_days != null ? `${r.inventory_days} 天` : "待核"));
          const stTd = document.createElement("td");
          stTd.appendChild(riskBadge(r.non_finance_risk_code, r.non_finance_risk_label));
          if (r.latest_decision && DECISION_LABELS[r.latest_decision.decision]) {
            const dm = DECISION_LABELS[r.latest_decision.decision];
            const tag = el("span", `tp-chip ${dm.cls}`, dm.text);
            tag.style.marginLeft = "4px";
            stTd.appendChild(tag);
          }
          tr.appendChild(stTd);
        }

        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      tw.appendChild(tbl);
      tableHost.replaceChildren(tw);
    }

    renderBrandTableArea();
    wrap.appendChild(tblCard);

    // 7. 团队个人进度卡片
    const teamCard = buildTeamSection(d);
    if (teamCard) wrap.appendChild(teamCard);

    // 8. 三表孤儿品牌键提示（有才显示，平时零噪音）
    const orphans = d.orphaned_brand_keys || [];
    if (orphans.length) {
      wrap.appendChild(
        el(
          "div",
          "tp-notice is-warn",
          `发现 ${orphans.length} 条历史目标/台账的品牌键未命中当前商品主档：${orphans
            .slice(0, 3)
            .map((o) => o.brand_key)
            .join("、")}`,
        ),
      );
    }

    container.replaceChildren(wrap);
  }

  function buildRequestParams(baseFilters, extra) {
    const out = Object.assign({}, baseFilters || {}, extra || {});
    if (uiState.windowMode) out.window_mode = uiState.windowMode;
    if (uiState.previewRepId) out.preview_rep_id = uiState.previewRepId;
    return out;
  }

  function resetTransientState() {
    uiState.previewRepId = "";
    uiState.categoryFilter = "";
    closeHelpPopover();
  }

  global.SMBTargetProfit = {
    render,
    buildRequestParams,
    resetTransientState,
    HELP_COPY,
    _fmtWan: fmtWan,
    _fmtBps: fmtBps,
    _breakEvenLabel: breakEvenLabel,
  };
})(window);
