/* 老板每周进化签认卡与一键回滚面板（100% 纯 DOM API，零 innerHTML / 零内联脚本 / 零 Emoji） */
(function (global) {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";

  const SKILL_LABELS = {
    apparent_churn_hidden_blocker: "老店假流失排查",
    sales_org_incentive_supply_diag: "业务员供给与交接排查",
    sellable_not_sold_whitespace: "可卖未卖组合空白",
    credit_fueled_growth_or_stuffing: "赊销放账与压货排查",
    stocked_not_selling: "有货未动销排查",
  };

  const KIND_LABELS = {
    threshold_tuning: "阈值校准",
    candidate_case_pack: "错题经验包",
    new_tool_incubation: "新盲区工具提案",
  };

  const STATUS_META = {
    pending_human_promotion: { text: "待老板拍板", cls: "evo-badge-warn" },
    blocked_insufficient_data: { text: "暂停签认", cls: "evo-badge-neutral" },
    promoted_with_rollback_anchor: { text: "已签认生效", cls: "evo-badge-good" },
    rejected: { text: "已驳回", cls: "evo-badge-neutral" },
    rolled_back: { text: "已回滚", cls: "evo-badge-bad" },
  };

  const GATE_META = {
    passed: { text: "预测回测通过", cls: "evo-badge-good" },
    failed: { text: "未跑赢基线", cls: "evo-badge-neutral" },
    insufficient_data: { text: "证据不足", cls: "evo-badge-warn" },
  };

  const PARAM_LABELS = {
    overdue_gap_multiplier: "假流失超期倍数",
    order_drop_ratio: "订单骤降判定比例",
    ar_pressure_credit_ratio: "应收占授信高压比例",
    preferred_hypothesis_tags: "重点对照假说",
  };

  const TRIGGER_LABELS = {
    scheduler: "每周定时",
    manual: "手动触发",
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function makeSvgIcon(kind) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "evo-ico");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.8");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");

    const addPath = (d) => {
      const p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.appendChild(p);
    };

    if (kind === "shield") {
      addPath("M12 3l7 3v5c0 5-3 8.5-7 10-4-1.5-7-5-7-10V6l7-3z");
      addPath("M9.5 12.2l1.8 1.8 3.6-3.8");
    } else if (kind === "play") {
      addPath("M6 4l13 8-13 8V4z");
    } else if (kind === "refresh") {
      addPath("M20 11a8 8 0 1 0 2 5.3");
      addPath("M20 4v7h-7");
    } else if (kind === "rotate") {
      addPath("M4 12a8 8 0 1 0 2.3-5.6");
      addPath("M4 4v5h5");
    } else if (kind === "download") {
      addPath("M12 4v11");
      addPath("M7.5 10.5L12 15l4.5-4.5");
      addPath("M5 19h14");
    } else if (kind === "lock") {
      addPath("M7 11V8a5 5 0 0 1 10 0v3");
      addPath("M5 11h14v9H5z");
    } else if (kind === "check") {
      addPath("M5 12.5l4.2 4.2L19 7");
    } else {
      addPath("M12 8v5");
      addPath("M12 16.5h.01");
      addPath("M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z");
    }
    return svg;
  }

  function skillLabel(skillId) {
    const raw = String(skillId || "");
    if (SKILL_LABELS[raw]) return SKILL_LABELS[raw];
    if (raw.startsWith("inc_")) return "新发现盲区工具";
    return raw || "诊断能力";
  }

  function fmtDateTime(iso) {
    if (!iso) return "—";
    const s = String(iso);
    const m = s.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/);
    if (m) return `${m[1]} ${m[2]}`;
    return s.slice(0, 10);
  }

  function formatParamsPlain(params) {
    if (!params || typeof params !== "object") return "默认基线参数";
    const entries = Object.entries(params);
    if (!entries.length) return "默认基线参数";
    return entries
      .map(([k, v]) => {
        const lbl = PARAM_LABELS[k] || k;
        const val = Array.isArray(v) ? v.join("、") : String(v);
        return `${lbl}：${val}`;
      })
      .join(" ｜ ");
  }

  function humanizeText(raw) {
    let out = String(raw == null ? "" : raw);
    Object.entries(SKILL_LABELS).forEach(([k, v]) => {
      out = out.split(k).join(v);
    });
    const dict = [
      ["hypothesis_only", "仅作排查线索"],
      ["pending_human_promotion", "待老板拍板"],
      ["blocked_insufficient_data", "证据不足或已失效"],
      ["promoted_with_rollback_anchor", "已签认生效"],
      ["回测状态=passed", "回测状态：通过"],
      ["回测状态=failed", "回测状态：未跑赢基线"],
      ["回测状态=insufficient_data", "回测证据不足"],
      ["当前状态=", "当前状态："],
    ];
    dict.forEach(([k, v]) => {
      out = out.split(k).join(v);
    });
    return out;
  }

  function errText(err) {
    return err && err.message ? String(err.message) : String(err);
  }

  function buildGateItems(prop) {
    const gr = prop.gate_results && typeof prop.gate_results === "object" ? prop.gate_results : {};
    const payload = prop.payload && typeof prop.payload === "object" ? prop.payload : {};
    const items = [];

    if (prop.proposal_kind === "threshold_tuning") {
      const bt = payload.backtest_summary || gr;
      const winner = bt.winner_score || {};
      const base = bt.baseline_score || {};
      if (bt.evaluated_stores != null) {
        const excluded = bt.excluded_stores != null ? `，排除 ${bt.excluded_stores} 家` : "";
        items.push(`历史回测纳入 ${bt.evaluated_stores} 家老店${excluded}。`);
      }
      const bounds = gr.gate_2_param_bounds_and_recall_guard ?? gr.gate_2_regression_zero_break;
      items.push("参数范围和召回率检查" + (bounds === true ? "通过。" : "未获通过证明。"));
      if (base.multiplier && winner.multiplier) {
        items.push(
          `参数赛马结果：假流失超期倍数由 ${base.multiplier} 调至 ${winner.multiplier}，F1 由 ${base.f1} 变为 ${winner.f1}，误报率由 ${base.false_positive_rate} 变为 ${winner.false_positive_rate}。`,
        );
      }
      if (payload.params) {
        items.push(`升级后生效参数：${formatParamsPlain(payload.params)}。`);
      }
    } else if (prop.proposal_kind === "new_tool_incubation") {
      items.push(
        gr.hygiene_ok
          ? "隐私与空话卫检：已通过脱敏校验，零客户真名与金额。"
          : "隐私与空话卫检：存在待修正提示，签认前请复核。",
      );
      items.push("跨端同步保护：签认后仅标记就绪，须另经知识库母库回测门禁才会正式上架。");
    } else if (prop.proposal_kind === "candidate_case_pack") {
      if (Array.isArray(gr.reasons)) items.push(...gr.reasons);
      if (gr.reason) items.push(`回测门禁说明：${gr.reason}`);
      if (gr.backtest_gate_status) {
        const gm = GATE_META[gr.backtest_gate_status] || { text: gr.backtest_gate_status };
        items.push(`时间切分回测结论：${gm.text}。`);
      }
      if (Array.isArray(gr.blocking_reasons) && gr.blocking_reasons.length) {
        items.push(`拦截原因：${gr.blocking_reasons.join("；")}`);
      }
    }

    if (prop.backtest_run_id) items.push("关联回测 " + prop.backtest_run_id);
    items.push(
      `提案编号 ${prop.proposal_id}，来源版本 v${prop.source_version}。系统不会自动启用提案。`,
    );
    return items;
  }

  function createEvolutionController() {
    let busy = false;
    let lastCard = null;
    let bannerEl = null;
    let kbPanelEl = null;

    function getApi() {
      return global.SMBAPI || null;
    }

    function isDemo() {
      const api = getApi();
      if (!api) return false;
      if (typeof api.isDemoActive === "function") return Boolean(api.isDemoActive());
      return Boolean(api.isDemoQuery);
    }

    function showBanner(msg, kind) {
      if (!bannerEl) return;
      bannerEl.textContent = String(msg || "");
      bannerEl.className = `evo-banner ${kind === "err" ? "evo-banner-err" : "evo-banner-ok"}`;
    }

    function clearBanner() {
      if (!bannerEl) return;
      bannerEl.textContent = "";
      bannerEl.className = "evo-banner hidden";
    }

    async function handleRunCycle() {
      if (busy || isDemo()) return;
      const api = getApi();
      if (!api) return;
      busy = true;
      const runBtn = document.getElementById("btn-evo-run-cycle");
      if (runBtn) {
        runBtn.disabled = true;
        runBtn.textContent = "正在运行历史回测…";
      }
      clearBanner();
      try {
        const res = await api.post("/api/v2/diagnosis/flywheel/run-cycle", {});
        const bf = res && res.backfill ? res.backfill : {};
        const bfCount = Number(bf.updated_count || 0);
        const btCount = Number((res && res.backtest_runs_count) || 0);
        const propCount = Number((res && res.new_proposals_count) || 0);
        const pendingCount = Number((res && res.new_pending_count) || 0);
        await load();
        showBanner(
          `本轮回测赛马已完成：回填实绩 ${bfCount} 条，运行历史回测 ${btCount} 轮，新增提案 ${propCount} 项，其中待签认 ${pendingCount} 项。`,
          "ok",
        );
      } catch (err) {
        if (runBtn) {
          runBtn.disabled = false;
          runBtn.replaceChildren(makeSvgIcon("play"), el("span", "", "运行一轮回测赛马"));
        }
        showBanner(`运行回测失败：${errText(err)}`, "err");
      } finally {
        busy = false;
      }
    }

    async function handleApprove(proposalId, note) {
      if (busy || isDemo()) return;
      const api = getApi();
      if (!api) return;
      busy = true;
      clearBanner();
      try {
        const res = await api.post(
          `/api/v2/diagnosis/proposals/${encodeURIComponent(proposalId)}/approve`,
          { decision_note: note || "" },
        );
        await load();
        showBanner(
          res.proposal_kind === "new_tool_incubation"
            ? "已确认孵化材料，尚未启用新工具或策略。"
            : `已签认升级「${skillLabel(res.skill_id)}」至 v${res.active_version}，可回滚至 v${res.rollback_to_version}。`,
          "ok",
        );
      } catch (err) {
        showBanner(`签认升级失败：${errText(err)}`, "err");
      } finally {
        busy = false;
      }
    }

    async function handleReject(proposalId, note) {
      if (busy || isDemo()) return;
      const api = getApi();
      if (!api) return;
      busy = true;
      clearBanner();
      try {
        await api.post(
          `/api/v2/diagnosis/proposals/${encodeURIComponent(proposalId)}/reject`,
          { decision_note: note || "" },
        );
        await load();
        showBanner("已驳回该进化提案，当前生效诊断规则保持不变。", "ok");
      } catch (err) {
        showBanner(`驳回提案失败：${errText(err)}`, "err");
      } finally {
        busy = false;
      }
    }

    async function handleRollback(skillId, reason) {
      if (busy || isDemo()) return;
      const api = getApi();
      if (!api) return;
      busy = true;
      clearBanner();
      try {
        const res = await api.post(
          `/api/v2/diagnosis/policies/${encodeURIComponent(skillId)}/rollback`,
          { reason: reason || "" },
        );
        await load();
        showBanner(
          `已将「${skillLabel(res.skill_id)}」从 v${res.rolled_back_from} 一键回滚至 v${res.restored_version} 并立即生效。`,
          "ok",
        );
      } catch (err) {
        showBanner(`策略回滚失败：${errText(err)}`, "err");
      } finally {
        busy = false;
      }
    }

    async function handleOpenKbPack() {
      if (!kbPanelEl) return;
      const api = getApi();
      if (!api) return;
      clearBanner();
      kbPanelEl.replaceChildren();
      kbPanelEl.classList.remove("hidden");
      kbPanelEl.appendChild(el("div", "evo-subline", "正在生成脱敏知识库回流同步包…"));
      try {
        const pack = await api.get("/api/v2/diagnosis/kb-sync-pack");
        kbPanelEl.replaceChildren();

        const hd = el("div", "evo-kb-hd");
        const incCnt = Array.isArray(pack.incubation_proposals) ? pack.incubation_proposals.length : 0;
        const lesCnt = Array.isArray(pack.generic_mechanism_lessons)
          ? pack.generic_mechanism_lessons.length
          : 0;
        hd.appendChild(
          el(
            "strong",
            "evo-sec-title",
            `脱敏知识库回流包（新工具提案 ${incCnt} 条 · 通用机制经验 ${lesCnt} 条）`,
          ),
        );
        const ops = el("div", "evo-inline-confirm");
        const prettyJson = JSON.stringify(pack, null, 2);

        const copyBtn = el("button", "evo-btn evo-btn-ghost evo-btn-sm", "复制脱敏 JSON");
        copyBtn.type = "button";
        copyBtn.addEventListener("click", async () => {
          try {
            if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
              await navigator.clipboard.writeText(prettyJson);
              copyBtn.textContent = "已复制";
              setTimeout(() => {
                copyBtn.textContent = "复制脱敏 JSON";
              }, 1600);
            } else {
              showBanner("当前浏览器环境不支持一键复制，请手动选中下方文本复制。", "err");
            }
          } catch (_e) {
            showBanner("复制未获授权，请手动选中下方文本复制。", "err");
          }
        });

        const hideBtn = el("button", "evo-btn evo-btn-ghost evo-btn-sm", "收起");
        hideBtn.type = "button";
        hideBtn.addEventListener("click", () => {
          kbPanelEl.classList.add("hidden");
        });

        ops.appendChild(copyBtn);
        ops.appendChild(hideBtn);
        hd.appendChild(ops);
        kbPanelEl.appendChild(hd);

        kbPanelEl.appendChild(
          el("div", "evo-kb-guard", pack.privacy_guarantee || "零客户真名、零门店真名、零金额，仅含脱敏机制方法论。"),
        );
        kbPanelEl.appendChild(el("pre", "evo-kb-pre", prettyJson));
      } catch (err) {
        kbPanelEl.classList.add("hidden");
        showBanner(`导出脱敏回流包失败：${errText(err)}`, "err");
      }
    }

    function buildProposalCard(prop, canApprove, demo) {
      const isReady = prop.status === "pending_human_promotion" && !prop.approval_issue;
      const card = el("article", `evo-prop-card ${isReady ? "is-ready" : "is-blocked"}`);
      card.setAttribute("data-proposal-id", prop.proposal_id || "");

      const top = el("div", "evo-prop-top");
      top.appendChild(
        el("span", "evo-badge evo-badge-brand", KIND_LABELS[prop.proposal_kind] || "进化提案"),
      );
      const stInfo = STATUS_META[prop.status] || { text: prop.status || "待核", cls: "evo-badge-neutral" };
      top.appendChild(el("span", `evo-badge ${stInfo.cls}`, stInfo.text));
      top.appendChild(el("span", "evo-prop-skill", skillLabel(prop.skill_id)));
      top.appendChild(
        el("span", "evo-ver-chip", `v${prop.source_version} → v${prop.target_version}`),
      );
      top.appendChild(el("span", "evo-prop-time", fmtDateTime(prop.created_at)));
      card.appendChild(top);

      card.appendChild(el("h4", "evo-prop-title", humanizeText(prop.title || "诊断策略优化提案")));
      card.appendChild(el("p", "evo-prop-summary", humanizeText(prop.plain_summary || "")));

      if (prop.approval_issue) {
        card.appendChild(el("p", "evo-prop-summary", prop.approval_issue));
      }
      const incubation = prop.proposal_kind === "new_tool_incubation";
      if (incubation) {
        card.appendChild(el("p", "evo-prop-summary", "本次只确认孵化材料。尚未运行自动化回归，签认不会启用工具。"));
      } else {
        const legacy = prop.gate_results?.regression_status === "legacy_unverified";
        const note = legacy ? "历史记录缺少独立回归证明，暂停签认。" :
          "本次未运行自动化回归套件，无独立回归通过证据。";
        card.appendChild(el("p", "evo-prop-summary", note + "经营改善未验证。"));
      }
      const details = el("details", "evo-details");
      details.appendChild(el("summary", "", "查看回测依据与签认条件"));
      const ul = el("ul", "evo-gate-list");
      buildGateItems(prop).forEach((line) => {
        const li = el("li", "evo-gate-item");
        // 这里也包含缺证据和未执行的检查，逐条按原意展示。
        li.appendChild(el("span", "", line));
        ul.appendChild(li);
      });
      details.appendChild(ul);
      card.appendChild(details);

      if (isReady) {
        const foot = el("div", "evo-prop-foot");
        if (demo) {
          const ro = el("span", "evo-ro-note");
          ro.appendChild(makeSvgIcon("lock"));
          ro.appendChild(el("span", "", "演示模式只读，正式账本登录后可签认升级或驳回。"));
          foot.appendChild(ro);
        } else if (!canApprove) {
          const ro = el("span", "evo-ro-note");
          ro.appendChild(makeSvgIcon("lock"));
          ro.appendChild(el("span", "", "仅老板或系统管理员有权签认升级与驳回。"));
          foot.appendChild(ro);
        } else {
          const noteInp = document.createElement("input");
          noteInp.type = "text";
          noteInp.className = "evo-input";
          noteInp.maxLength = 200;
          noteInp.placeholder = "签认备注（可选，如：复核无误同意升级）";
          foot.appendChild(noteInp);

          const approveBtn = el("button", "evo-btn evo-btn-primary evo-btn-sm",
            incubation ? "确认孵化材料" : "同意升级并生效");
          approveBtn.type = "button";
          approveBtn.addEventListener("click", () => {
            handleApprove(prop.proposal_id, noteInp.value.trim());
          });
          foot.appendChild(approveBtn);

          const rejectWrap = el("div", "evo-inline-confirm");
          const renderRejectIdle = () => {
            rejectWrap.replaceChildren();
            const rejBtn = el("button", "evo-btn evo-btn-ghost evo-btn-sm", "驳回");
            rejBtn.type = "button";
            rejBtn.addEventListener("click", renderRejectConfirm);
            rejectWrap.appendChild(rejBtn);
          };
          const renderRejectConfirm = () => {
            rejectWrap.replaceChildren();
            const confirmBtn = el("button", "evo-btn evo-btn-danger evo-btn-sm", "确认驳回");
            confirmBtn.type = "button";
            confirmBtn.addEventListener("click", () => {
              handleReject(prop.proposal_id, noteInp.value.trim());
            });
            const cancelBtn = el("button", "evo-btn evo-btn-ghost evo-btn-sm", "取消");
            cancelBtn.type = "button";
            cancelBtn.addEventListener("click", renderRejectIdle);
            rejectWrap.appendChild(confirmBtn);
            rejectWrap.appendChild(cancelBtn);
          };
          renderRejectIdle();
          foot.appendChild(rejectWrap);
        }
        card.appendChild(foot);
      }

      return card;
    }

    function buildActivePoliciesSection(policies, canApprove, demo) {
      const sec = el("section", "evo-section");
      const hd = el("div", "evo-sec-hd");
      hd.appendChild(el("h3", "evo-sec-title", "当前生效策略版本与一键回滚"));
      hd.appendChild(
        el("span", "evo-sec-sub", "每次签认升级均留存上一稳定版本锚点，随时可无损切回"),
      );
      sec.appendChild(hd);

      if (!policies.length) {
        sec.appendChild(
          el(
            "div",
            "evo-empty",
            "全部诊断能力当前均运行出厂基线版本（v1.0.0），尚未进行个性化校准升级。",
          ),
        );
        return sec;
      }

      const wrap = el("div", "evo-table-wrap");
      const tbl = el("table", "evo-table");
      const thead = document.createElement("thead");
      const hr = document.createElement("tr");
      ["诊断能力", "生效版本", "当前核心参数", "签认留痕", "回滚锚点", "操作"].forEach((col) => {
        hr.appendChild(el("th", "", col));
      });
      thead.appendChild(hr);
      tbl.appendChild(thead);

      const tbody = document.createElement("tbody");
      policies.forEach((pol) => {
        const tr = document.createElement("tr");
        const tdSkill = el("td");
        tdSkill.appendChild(el("div", "evo-cell-main", skillLabel(pol.skill_id)));
        tr.appendChild(tdSkill);

        const tdVer = el("td");
        tdVer.appendChild(el("span", "evo-badge evo-badge-good", `v${pol.version}`));
        tr.appendChild(tdVer);

        tr.appendChild(el("td", "", formatParamsPlain(pol.params)));

        const tdApp = el("td");
        tdApp.appendChild(el("div", "evo-cell-main", pol.approved_by || "系统基线"));
        if (pol.backtest_run_id) tdApp.appendChild(el("div", "evo-cell-sub", "依据 " + pol.backtest_run_id));
        if (pol.review_note) tdApp.appendChild(el("div", "evo-cell-sub", pol.review_note));
        tdApp.appendChild(el("div", "evo-cell-sub", fmtDateTime(pol.approved_at)));
        tr.appendChild(tdApp);

        tr.appendChild(
          el("td", "", pol.rollback_to_version ? `v${pol.rollback_to_version}` : "基线无回滚"),
        );

        const tdOp = el("td");
        if (canApprove && !demo && pol.rollback_to_version) {
          const opWrap = el("div", "evo-inline-confirm");
          const renderIdle = () => {
            opWrap.replaceChildren();
            const rbBtn = el("button", "evo-btn evo-btn-danger evo-btn-sm");
            rbBtn.type = "button";
            rbBtn.appendChild(makeSvgIcon("rotate"));
            rbBtn.appendChild(el("span", "", `一键回滚至 v${pol.rollback_to_version}`));
            rbBtn.addEventListener("click", renderConfirm);
            opWrap.appendChild(rbBtn);
          };
          const renderConfirm = () => {
            opWrap.replaceChildren();
            const rsnInp = document.createElement("input");
            rsnInp.type = "text";
            rsnInp.className = "evo-input";
            rsnInp.maxLength = 160;
            rsnInp.placeholder = "回滚原因（可选）";
            const okBtn = el("button", "evo-btn evo-btn-danger evo-btn-sm", "确认回滚");
            okBtn.type = "button";
            okBtn.addEventListener("click", () => {
              handleRollback(pol.skill_id, rsnInp.value.trim());
            });
            const cancelBtn = el("button", "evo-btn evo-btn-ghost evo-btn-sm", "取消");
            cancelBtn.type = "button";
            cancelBtn.addEventListener("click", renderIdle);
            opWrap.appendChild(rsnInp);
            opWrap.appendChild(okBtn);
            opWrap.appendChild(cancelBtn);
          };
          renderIdle();
          tdOp.appendChild(opWrap);
        } else {
          tdOp.appendChild(
            el(
              "span",
              "evo-cell-sub",
              !pol.rollback_to_version ? "已是基线版本" : demo ? "演示只读" : "仅老板可回滚",
            ),
          );
        }
        tr.appendChild(tdOp);
        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      wrap.appendChild(tbl);
      sec.appendChild(wrap);
      return sec;
    }

    function buildBacktestRunsSection(runs) {
      const sec = el("section", "evo-section");
      const hd = el("div", "evo-sec-hd");
      hd.appendChild(el("h3", "evo-sec-title", "最近时间切分回测赛马成绩单"));
      hd.appendChild(
        el("span", "evo-sec-sub", "每周一 07:30 自动回测，也可在上方随时手动触发"),
      );
      sec.appendChild(hd);

      if (!runs.length) {
        sec.appendChild(
          el(
            "div",
            "evo-empty",
            "暂无历史回测记录。积累诊断快照或点击右上角「运行一轮回测赛马」即可自动在历史账本上盲测评估。",
          ),
        );
        return sec;
      }

      const wrap = el("div", "evo-table-wrap");
      const tbl = el("table", "evo-table");
      const thead = document.createElement("thead");
      const hr = document.createElement("tr");
      ["切分基准日", "诊断能力", "版本赛马", "评估样本", "触发方式", "门禁结论", "评估说明"].forEach(
        (col) => hr.appendChild(el("th", "", col)),
      );
      thead.appendChild(hr);
      tbl.appendChild(thead);

      const tbody = document.createElement("tbody");
      runs.forEach((run) => {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", "", run.cutoff_date || "—"));
        tr.appendChild(el("td", "evo-cell-main", skillLabel(run.skill_id)));
        tr.appendChild(el("td", "", `v${run.baseline_version} vs v${run.candidate_version}`));
        tr.appendChild(el("td", "", `${Number(run.evaluated_count || 0)} 条`));
        tr.appendChild(el("td", "", TRIGGER_LABELS[run.triggered_by] || "手动触发"));

        const tdGate = el("td");
        const gm = GATE_META[run.gate_status] || { text: run.gate_status || "—", cls: "evo-badge-neutral" };
        if (run.is_latest_version === true) {
          tdGate.appendChild(el("span", `evo-badge ${gm.cls}`, gm.text));
        } else {
          const label = run.is_latest_version === false ? "已被替代" : "历史版本待核";
          tdGate.appendChild(el("span", "evo-badge evo-badge-neutral", label + "（原结论为" + gm.text + "）"));
        }
        const trace = el("details", "evo-details");
        trace.appendChild(el("summary", "", "核对回测编号"));
        trace.appendChild(el("div", "", run.run_id || "历史编号不详"));
        if (run.supersedes_run_id) trace.appendChild(el("div", "", "上一版 " + run.supersedes_run_id));
        tdGate.appendChild(trace);
        tr.appendChild(tdGate);

        tr.appendChild(el("td", "", humanizeText(run.summary || "—")));
        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      wrap.appendChild(tbl);
      sec.appendChild(wrap);
      return sec;
    }

    function renderCard(host, card) {
      host.replaceChildren();
      host.className = "";
      const root = el("div", "evo-root");
      const demo = isDemo();
      const canApprove = Boolean(card && card.can_approve);
      const stats = (card && card.feedback_stats) || {};
      const proposals = Array.isArray(card && card.pending_proposals) ? card.pending_proposals : [];
      const activePols = Array.isArray(card && card.active_policies) ? card.active_policies : [];
      const runs = Array.isArray(card && card.recent_backtest_runs) ? card.recent_backtest_runs : [];

      const readyCount = proposals.filter((p) => p.status === "pending_human_promotion").length;
      const paused = Array.isArray(card?.blocked_proposals) ? card.blocked_proposals : [];
      const blockedCount = Number(card?.blocked_count ?? paused.length);

      bannerEl = el("div", "evo-banner hidden");
      bannerEl.setAttribute("role", "status");
      root.appendChild(bannerEl);

      // 1. 顶部结论卡（单主 CTA）
      const hero = el("div", "evo-hero");
      const heroMain = el("div", "evo-hero-main");
      const eyeRow = el("div", "evo-eyebrow-row");
      const eye = el("span", "evo-eyebrow");
      eye.appendChild(makeSvgIcon("shield"));
      eye.appendChild(el("span", "", "每周自学习签认 · 绝不自动改生产"));
      eyeRow.appendChild(eye);
      if (demo) {
        const dp = el("span", "evo-demo-pill");
        dp.appendChild(makeSvgIcon("lock"));
        dp.appendChild(el("span", "", "演示模式只读"));
        eyeRow.appendChild(dp);
      }
      heroMain.appendChild(eyeRow);
      heroMain.appendChild(
        el("h2", "evo-headline", (card && card.headline) || "当前暂无待签认进化提案。"),
      );
      heroMain.appendChild(
        el(
          "p",
          "evo-subline",
          "只比较预测表现，经营改善未验证。" +
            (card?.regression_disclosure || "无独立自动化回归证据。") +
            "规则调整须人工签认。",
        ),
      );
      hero.appendChild(heroMain);

      const heroOps = el("div", "evo-hero-ops");
      const runBtn = el("button", "evo-btn evo-btn-primary");
      runBtn.id = "btn-evo-run-cycle";
      runBtn.type = "button";
      runBtn.disabled = demo;
      runBtn.appendChild(makeSvgIcon("play"));
      runBtn.appendChild(el("span", "", "运行一轮回测赛马"));
      runBtn.addEventListener("click", handleRunCycle);
      heroOps.appendChild(runBtn);

      if (canApprove) {
        const kbBtn = el("button", "evo-btn evo-btn-ghost");
        kbBtn.id = "btn-evo-kb-pack";
        kbBtn.type = "button";
        kbBtn.appendChild(makeSvgIcon("download"));
        kbBtn.appendChild(el("span", "", "脱敏知识库包"));
        kbBtn.addEventListener("click", handleOpenKbPack);
        heroOps.appendChild(kbBtn);
      }

      const refBtn = el("button", "evo-btn evo-btn-ghost");
      refBtn.id = "btn-evo-refresh";
      refBtn.type = "button";
      refBtn.appendChild(makeSvgIcon("refresh"));
      refBtn.appendChild(el("span", "", "刷新"));
      refBtn.addEventListener("click", () => load());
      heroOps.appendChild(refBtn);

      hero.appendChild(heroOps);
      root.appendChild(hero);

      // 脱敏知识库回流包容器（按需展开）
      kbPanelEl = el("div", "evo-kb-panel hidden");
      root.appendChild(kbPanelEl);

      // 2. 四项核心指标（等宽数字对齐）
      const verifiedOutcomes =
        Number(stats.improved || 0) +
        Number(stats.no_change || 0) +
        Number(stats.false_positive || 0);
      const kpis = el("div", "evo-kpis");
      const kpiItems = [
        {
          lbl: "已留痕诊断快照",
          val: String(Number(stats.snapshots || 0)),
          sub: "不可变历史账本锚点",
          accent: false,
        },
        {
          lbl: "一线核实反馈",
          val: String(Number(stats.total_feedbacks || 0)),
          sub: `采纳 ${Number(stats.adopted || 0)} · 改判 ${Number(stats.reclassified || 0)} · 忽略 ${Number(stats.dismissed || 0)}`,
          accent: false,
        },
        {
          lbl: "实绩自动回填",
          val: String(verifiedOutcomes),
          sub: `改善 ${Number(stats.improved || 0)} · 误报 ${Number(stats.false_positive || 0)} · 待回填 ${Number(stats.pending || 0)}`,
          accent: false,
        },
        {
          lbl: "待老板拍板提案",
          val: String(readyCount),
          sub: blockedCount > 0 ? `另有 ${blockedCount} 项暂停签认` : "全部须人工签认后生效",
          accent: readyCount > 0,
        },
      ];
      kpiItems.forEach((it) => {
        const box = el("div", "evo-kpi");
        box.appendChild(el("div", "evo-kpi-lbl", it.lbl));
        box.appendChild(el("div", `evo-kpi-val${it.accent ? " is-accent" : ""}`, it.val));
        box.appendChild(el("div", "evo-kpi-sub", it.sub));
        kpis.appendChild(box);
      });
      root.appendChild(kpis);

      // 3. 待老板拍板的进化提案
      const propSec = el("section", "evo-section");
      const propHd = el("div", "evo-sec-hd");
      propHd.appendChild(el("h3", "evo-sec-title", "待老板拍板的进化提案"));
      propHd.appendChild(
        el(
          "span",
          "evo-sec-sub",
          "展示每项校准的回测对比、拦截门禁与回滚锚点",
        ),
      );
      propSec.appendChild(propHd);

      if (!proposals.length) {
        propSec.appendChild(
          el(
            "div",
            "evo-empty",
            "当前暂无待签认提案。日常在「啄客AI 参谋」完成增长排查并点击一线三态反馈，或点击右上角「运行一轮回测赛马」，系统将在跑赢旧基线时自动生成签认提案。",
          ),
        );
      } else {
        const list = el("div", "evo-prop-list");
        proposals.forEach((p) => list.appendChild(buildProposalCard(p, canApprove, demo)));
        propSec.appendChild(list);
      }
      if (paused.length) {
        const archived = el("details", "evo-details");
        archived.appendChild(el("summary", "", `暂停签认 ${blockedCount} 项，显示最近 ${paused.length} 项`));
        paused.forEach((p) => archived.appendChild(buildProposalCard(p, false, demo)));
        propSec.appendChild(archived);
      }
      root.appendChild(propSec);

      // 4. 当前生效策略版本与一键回滚
      root.appendChild(buildActivePoliciesSection(activePols, canApprove, demo));

      // 5. 最近时间切分回测赛马成绩单
      root.appendChild(buildBacktestRunsSection(runs));

      host.appendChild(root);
    }

    async function load() {
      const host = document.getElementById("evo-body");
      if (!host) return;
      const api = getApi();
      if (!api) return;
      if (!lastCard) {
        host.className = "loading-box";
        host.textContent = "正在加载老板自学习进化签认卡…";
      }
      try {
        const card = await api.get("/api/v2/diagnosis/evolution-card");
        lastCard = card;
        renderCard(host, card);
      } catch (err) {
        host.replaceChildren();
        host.className = "";
        const box = el("div", "miss-box");
        box.appendChild(el("h4", "", "自学习进化签认卡读取受限"));
        box.appendChild(el("p", "", errText(err)));
        host.appendChild(box);
      }
    }

    return { load };
  }

  global.SMBEvolution = createEvolutionController();
})(window);
