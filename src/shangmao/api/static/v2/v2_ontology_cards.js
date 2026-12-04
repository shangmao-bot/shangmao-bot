/* 三本体 L1 首日三张确认卡（内嵌于 /v2「角色与判断库」页签；100% 纯 DOM API 构建节点，禁用原始 HTML 拼接与 Emoji，严禁员工排行） */
(function (global) {
  "use strict";

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function fmtYuan(cents) {
    const val = Number(cents || 0) / 100;
    return `${val.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} 元`;
  }

  function createOntologyCardsModule() {
    function getApi() {
      return global.SMBAPI || null;
    }

    async function mount(host, opts) {
      if (!host) return;
      const role = String((opts && opts.viewerRole) || "").toLowerCase();
      // 严守反监控与一线隔离红线：业务员视图绝不请求、绝不渲染管理侧三本体确认卡
      if (role === "sales") {
        host.replaceChildren();
        return;
      }
      const api = getApi();
      if (!api) return;

      host.replaceChildren(el("div", "loading-box", "正在加载数据、组织与流程首日确认卡…"));
      let data;
      try {
        data = await api.get("/api/v2/ontology/l1-cards");
      } catch (err) {
        host.replaceChildren(
          el(
            "div",
            "miss-box",
            `三本体首日确认卡暂不可用：${err && err.message ? err.message : String(err)}`,
          ),
        );
        return;
      }

      host.replaceChildren();
      const statusBox = el("div");
      host.appendChild(statusBox);

      function showFeedback(msg, isErr) {
        statusBox.replaceChildren(el("div", isErr ? "v2-msg err" : "v2-msg ok", msg));
      }

      // 统一干跑影响面二次确认框（先禁用触发按钮防连点 -> 调只读 preview 拿防篡改令牌 -> 确认落账）
      async function runWithImpactPreview(triggerBtn, anchorEl, actionType, payload, execFn) {
        if (triggerBtn) triggerBtn.disabled = true;
        const prevBox = anchorEl.nextElementSibling;
        if (prevBox && prevBox.classList && prevBox.classList.contains("v2-close-box")) {
          prevBox.remove();
        }
        let preview;
        try {
          preview = await api.post("/api/v2/ontology/actions/preview", {
            action_type: actionType,
            payload,
          });
        } catch (e) {
          if (triggerBtn) triggerBtn.disabled = false;
          showFeedback(`影响面预演失败：${e && e.message ? e.message : String(e)}`, true);
          return;
        }
        const box = el("div", "v2-close-box");
        box.appendChild(
          el("strong", "", `影响面预演（风险等级：${preview.risk_level || "low"}，只读试算未落库）：`),
        );
        (preview.summary_lines || []).forEach((line) => {
          box.appendChild(el("p", "v2-note", line));
        });
        (preview.warnings || []).forEach((w) => {
          box.appendChild(el("p", "v2-msg err", `提醒：${w}`));
        });
        const bar = el("div", "v2-actions");
        const okBtn = el("button", "btn-primary", "确认执行并落账");
        okBtn.type = "button";
        okBtn.addEventListener("click", async () => {
          okBtn.disabled = true;
          try {
            await execFn(preview);
          } finally {
            box.remove();
            if (triggerBtn) triggerBtn.disabled = false;
          }
        });
        const cancelBtn = el("button", "btn-secondary", "取消");
        cancelBtn.type = "button";
        cancelBtn.addEventListener("click", () => {
          box.remove();
          if (triggerBtn) triggerBtn.disabled = false;
        });
        bar.appendChild(okBtn);
        bar.appendChild(cancelBtn);
        box.appendChild(bar);
        anchorEl.insertAdjacentElement("afterend", box);
      }

      const canExc = Boolean(data.can_write_exceptions);
      const canOrg = Boolean(data.can_write_org);

      // ── 卡 1：数据与员工地基净身 ──
      const c1 = data.card_1_hygiene || {};
      const card1 = el("div", "card v2-sub");
      const hd1 = el("div", "card-hd");
      hd1.appendChild(el("h3", "", "卡 1：数据与员工地基净身"));
      hd1.appendChild(
        el(
          "small",
          "",
          `疑似同名异码客户 ${c1.duplicate_customers_total || 0} 组 ｜ 缺码客户 ${c1.name_fallback_customers_count || 0} 家 ｜ 待归一员工 ${(c1.unmapped_reps || []).length} 个 ｜ 内勤集中录单 ${(c1.centralized_clerks || []).length} 个`,
        ),
      );
      card1.appendChild(hd1);

      const dupList = Array.isArray(c1.duplicate_customers_top5) ? c1.duplicate_customers_top5 : [];
      if (dupList.length) {
        card1.appendChild(el("p", "v2-note", "同名异码疑似重复客户（Top 5，已保留独立编码未私自合并）："));
        const ul = document.createElement("ul");
        dupList.forEach((grp) => {
          const codes = (grp.members || []).map((m) => m.external_code).join(" / ");
          ul.appendChild(el("li", "", `${grp.display_name}（${grp.member_count} 个编码：${codes}）`));
        });
        card1.appendChild(ul);
      }

      const clerks = Array.isArray(c1.centralized_clerks) ? c1.centralized_clerks : [];
      if (clerks.length) {
        card1.appendChild(
          el(
            "p",
            "v2-note",
            `已自动标定内勤集中录单账号（已自动豁免归属偏差提醒）：${clerks.map((c) => `${c.actor_ref}（占单 ${c.order_share_pct}%，跨 ${c.distinct_routes} 线）`).join("；")}`,
          ),
        );
      }

      const unmapped = Array.isArray(c1.unmapped_reps) ? c1.unmapped_reps : [];
      if (unmapped.length) {
        card1.appendChild(el("p", "v2-note", "待归一员工编码/简称（归一后才参与归属对齐）："));
        unmapped.slice(0, 6).forEach((u) => {
          const row = el("div", "v2-actions");
          row.appendChild(el("span", "", `开单标识「${u.raw_ref}」（${u.order_count} 单）`));
          if (canOrg) {
            const inp = document.createElement("input");
            inp.type = "text";
            inp.placeholder = "对应规范业务员姓名/ID";
            const btn = el("button", "btn-secondary", "确认归一");
            btn.type = "button";
            btn.addEventListener("click", async () => {
              const target = inp.value.trim();
              if (!target) {
                showFeedback("请先填写对应的规范业务员姓名或 ID。", true);
                return;
              }
              const aliasPayload = {
                raw_ref: u.raw_ref,
                canonical_rep_user_id: target,
              };
              await runWithImpactPreview(btn, row, "UPSERT_REP_ALIAS", aliasPayload, async (pv) => {
                try {
                  await api.post("/api/v2/ontology/rep-aliases", {
                    ...aliasPayload,
                    preview_token: pv && pv.preview_token ? pv.preview_token : undefined,
                  });
                  showFeedback(`已将「${u.raw_ref}」归一至「${target}」。`, false);
                  mount(host, opts);
                } catch (e) {
                  showFeedback(`归一失败：${e && e.message ? e.message : String(e)}`, true);
                }
              });
            });
            row.appendChild(inp);
            row.appendChild(btn);
          }
          card1.appendChild(row);
        });
      }
      if (c1.data_sufficiency === "insufficient_data" && c1.insufficient_reason) {
        card1.appendChild(el("p", "miss-box", `数据待核：${c1.insufficient_reason}`));
      } else if (!dupList.length && !clerks.length && !unmapped.length) {
        card1.appendChild(el("p", "v2-note", "当前门店编码与开单员工标识干净，无待净身冲突项。"));
      }
      host.appendChild(card1);

      // ── 卡 2：历史特例白名单确认（纯事实排序，零统计比价） ──
      const c2 = data.card_2_exemptions || {};
      const card2 = el("div", "card v2-sub");
      const hd2 = el("div", "card-hd");
      hd2.appendChild(el("h3", "", "卡 2：历史特例白名单确认（防系统首日误伤老板）"));
      hd2.appendChild(
        el(
          "small",
          "",
          `当前生效流程白名单 ${(data.active_process_exceptions || []).length} 条 ｜ 100% 纯事实排序，零价格推断`,
        ),
      );
      card2.appendChild(hd2);

      function renderFactGroup(label, items, descFn) {
        if (!items || !items.length) return;
        card2.appendChild(el("p", "v2-note", label));
        items.forEach((it) => {
          const row = el("div", "v2-actions");
          row.appendChild(el("span", "", `${it.customer_name}：${descFn(it)}`));
          if (it.already_whitelisted) {
            row.appendChild(el("span", "pill p-g", "已在白名单"));
          } else if (canExc) {
            const btn = el("button", "btn-secondary", "加入合法特例白名单");
            btn.type = "button";
            btn.addEventListener("click", async () => {
              const excPayload = {
                process_code: it.suggested_process_code,
                scope_type: "customer",
                scope_value: String(it.canonical_key || it.customer_id),
                reason: `老板首日确认：${it.customer_name} 属历史合法特例`,
              };
              await runWithImpactPreview(
                btn,
                row,
                "UPSERT_PROCESS_EXCEPTION",
                excPayload,
                async (pv) => {
                  try {
                    await api.post("/api/v2/ontology/exceptions", {
                      ...excPayload,
                      preview_token: pv && pv.preview_token ? pv.preview_token : undefined,
                    });
                    showFeedback(
                      `已将「${it.customer_name}」加入合法特例白名单（默认 90 天复核）。`,
                      false,
                    );
                    mount(host, opts);
                  } catch (e) {
                    showFeedback(`加入白名单失败：${e && e.message ? e.message : String(e)}`, true);
                  }
                },
              );
            });
            row.appendChild(btn);
          }
          card2.appendChild(row);
        });
      }

      renderFactGroup(
        "赠品投入 Top 5 客户：",
        c2.top_gift_customers || [],
        (it) => `赠品单 ${it.gift_order_count} 笔，赠品量 ${it.gift_base_qty}`,
      );
      renderFactGroup(
        "单笔大额成交 Top 5 客户：",
        c2.top_single_order_customers || [],
        (it) => `最高单笔 ${fmtYuan(it.max_order_cents)}（共 ${it.order_count} 单）`,
      );
      renderFactGroup(
        "系统已标记连锁总部 / 二批商客户：",
        c2.special_role_customers || [],
        (it) => `客户类型 ${it.customer_role}，累计成交 ${fmtYuan(it.total_sales_cents)}`,
      );
      if (
        !(c2.top_gift_customers || []).length &&
        !(c2.top_single_order_customers || []).length &&
        !(c2.special_role_customers || []).length
      ) {
        card2.appendChild(el("p", "v2-note", "当前暂无待确认的历史特例候选客户。"));
      }
      host.appendChild(card2);

      // ── 卡 3：门店归属待对齐 Top 20（中性措辞，零员工排行） ──
      const c3 = data.card_3_ownership_alignment || {};
      const card3 = el("div", "card v2-sub");
      const hd3 = el("div", "card-hd");
      hd3.appendChild(el("h3", "", "卡 3：门店归属待对齐 Top 20（名义主档与实际开单核对）"));
      hd3.appendChild(
        el(
          "small",
          "",
          `观察窗 ${c3.window_start || ""} 至 ${c3.window_end || ""} ｜ 待对齐 ${c3.total_detected || 0} 家 ｜ 已确认临时帮忙 ${c3.dismissed_count || 0} 家`,
        ),
      );
      card3.appendChild(hd3);

      if (c3.name_fallback_notice) {
        card3.appendChild(el("p", "v2-note", c3.name_fallback_notice));
      }

      const driftItems = Array.isArray(c3.items) ? c3.items : [];
      if (c3.data_sufficiency === "insufficient_data" && c3.insufficient_reason) {
        card3.appendChild(el("p", "miss-box", `数据不足（待核）：${c3.insufficient_reason}`));
      } else if (!driftItems.length) {
        card3.appendChild(el("p", "v2-note", "当前名义归属与实际开单一致，暂无待对齐门店。"));
      } else {
        driftItems.forEach((item) => {
          const row = el("div", "v2-actions");
          row.appendChild(
            el(
              "span",
              "",
              `${item.customer_name}：主档归属 ${(item.nominal_reps || []).join("/")}，近窗实际由 ${item.actual_rep} 开单 ${item.drift_order_count} 笔（涉及 ${fmtYuan(item.affected_sales_cents)}）`,
            ),
          );
          if (canOrg) {
            const btnGrant = el("button", "btn-primary", "确认划转授权");
            btnGrant.type = "button";
            btnGrant.addEventListener("click", async () => {
              const grantPayload = {
                customer_id: item.customer_id,
                rep_user_id: item.actual_rep,
              };
              await runWithImpactPreview(
                btnGrant,
                row,
                "GRANT_REP_SCOPE",
                grantPayload,
                async (pv) => {
                  try {
                    await api.post("/api/v2/ontology/rep-scope/grant", {
                      ...grantPayload,
                      preview_token: pv && pv.preview_token ? pv.preview_token : undefined,
                    });
                    showFeedback(
                      `已为「${item.customer_name}」签认归属划转至 ${item.actual_rep}。`,
                      false,
                    );
                    mount(host, opts);
                  } catch (e) {
                    showFeedback(`划转失败：${e && e.message ? e.message : String(e)}`, true);
                  }
                },
              );
            });
            row.appendChild(btnGrant);
            if (canExc) {
              const btnRej = el("button", "btn-secondary", "属临时帮忙（不再提示）");
              btnRej.type = "button";
              btnRej.addEventListener("click", async () => {
                btnRej.disabled = true;
                try {
                  await api.post("/api/v2/ontology/candidates/reject", {
                    fingerprint: item.rejection_fingerprint,
                    link_type: "OWNERSHIP_DRIFT",
                    from_natural_key: item.customer_natural_key,
                    to_natural_key: `rep:${item.actual_rep}`,
                    reason: "属临时帮忙代开单",
                  });
                  showFeedback(`已记录「${item.customer_name}」为临时帮忙，后续不再重复提示。`, false);
                  mount(host, opts);
                } catch (e) {
                  btnRej.disabled = false;
                  showFeedback(`记录失败：${e && e.message ? e.message : String(e)}`, true);
                }
              });
              row.appendChild(btnRej);
            }
          }
          card3.appendChild(row);
        });
      }
      host.appendChild(card3);

      // ── 默认折叠：补充客观底盘（帕累托 A/B/C 与可选应收事实，绝不虚构 DSO） ──
      const base = data.folded_baseline_facts || {};
      const det = document.createElement("details");
      det.className = "v2-disc";
      det.appendChild(el("summary", "", "展开补充客观底盘（门店帕累托分层与应收客观事实，按默认口径处理）"));
      const tiers = base.pareto_store_tiers || {};
      const life = base.store_lifecycle || {};
      det.appendChild(
        el(
          "p",
          "v2-note",
          `门店帕累托分层（截至 ${base.as_of_date || ""}）：A类 ${tiers.A || 0} 家 / B类 ${tiers.B || 0} 家 / C类 ${tiers.C || 0} 家 ｜ 活跃30天内 ${life.active_30d || 0} 家 / 降温31-60天 ${life.cooling_31_60d || 0} 家 / 沉睡超60天 ${life.dormant_over_60d || 0} 家`,
        ),
      );
      if ((base.ar_top_customers || []).length) {
        const ulAr = document.createElement("ul");
        base.ar_top_customers.forEach((ar) => {
          ulAr.appendChild(
            el(
              "li",
              "",
              `应收 Top：${ar.customer_name}，应收余额 ${fmtYuan(ar.ar_balance_cents)}${ar.last_order_date ? `（最近下单 ${ar.last_order_date}）` : ""}`,
            ),
          );
        });
        det.appendChild(ulAr);
      }
      host.appendChild(det);
    }

    return { mount };
  }

  global.SMBOntologyCards = createOntologyCardsModule();
})(window);
