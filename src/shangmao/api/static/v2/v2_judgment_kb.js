/* 角色本体（YAML 权责）与《这家公司的生意逻辑》公司价值判断知识库面板（100% 纯 DOM API，零 innerHTML / 零内联脚本 / 零 Emoji） */
(function (global) {
  "use strict";

  const TIER_LABELS = {
    public: "全岗位可见（不含财务与进价）",
    staff: "管理与运营可见（不含成本与毛利）",
    scm_cost: "供应链与管理可见",
    fin_cost: "仅老板与财务可见",
  };

  const SENSITIVITY_LABELS = {
    public: "公开经营口径",
    staff: "管理运营口径",
    scm_cost: "供应链成本口径",
    fin_cost: "财务毛利与账期全口径",
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function makePill(text, cls) {
    return el("span", `pill ${cls || "p-n"}`, text);
  }

  function clearAndMsg(host, text, isErr) {
    host.replaceChildren();
    const box = el("div", isErr ? "v2-msg err" : "v2-msg ok", text);
    host.appendChild(box);
  }

  function buildRoleCard(ont) {
    const card = el("div", "card");
    const hd = el("div", "card-hd");
    const titleWrap = el("div");
    const h3 = el("h3", "", `${ont.title || ont.role_id}`);
    titleWrap.appendChild(h3);
    titleWrap.appendChild(el("small", "", `YAML 权责来源：${ont.source_path || ""}`));
    hd.appendChild(titleWrap);

    const badges = el("div", "v2-actions");
    badges.appendChild(
      makePill(ont.tier === "primary" ? "核心角色本体" : "扩展角色本体", ont.tier === "primary" ? "p-b" : "p-n"),
    );
    badges.appendChild(
      makePill(
        SENSITIVITY_LABELS[ont.sensitivity_clearance] || ont.sensitivity_clearance || "",
        ont.sensitivity_clearance === "fin_cost" ? "p-o" : "p-g",
      ),
    );
    hd.appendChild(badges);
    card.appendChild(hd);

    card.appendChild(el("p", "", `岗位立场：${ont.stance || ""}`));

    const mandate = ont.mandate || {};
    const sections = [
      { label: "管哪些判断", items: mandate.owns_decisions || [] },
      { label: "严禁越权红线", items: mandate.forbidden_actions || [] },
      { label: "必须升级报老板", items: mandate.escalation_triggers || [] },
    ];
    sections.forEach((sec) => {
      if (!sec.items.length) return;
      const det = document.createElement("details");
      if (sec.label === "严禁越权红线") det.open = true;
      det.appendChild(el("summary", "", `${sec.label}（${sec.items.length} 条）`));
      const ul = document.createElement("ul");
      sec.items.forEach((line) => ul.appendChild(el("li", "", line)));
      det.appendChild(ul);
      card.appendChild(det);
    });

    const skills = Array.isArray(ont.diagnosis_skills) ? ont.diagnosis_skills : [];
    const mems = Array.isArray(ont.memory_sources) ? ont.memory_sources : [];
    const foot = el(
      "div",
      "v2-note",
      `绑定诊断技能：${skills.length ? skills.join(" / ") : "无"} ｜ 可读记忆源：${mems.join(" / ")}`,
    );
    card.appendChild(foot);
    return card;
  }

  function createJudgmentKBController() {
    let statusHost = null;

    function getApi() {
      return global.SMBAPI || null;
    }

    function showStatus(msg, isErr) {
      if (!statusHost) return;
      clearAndMsg(statusHost, msg, isErr);
    }

    async function loadRevisionsInto(ruleCode, container) {
      const api = getApi();
      container.replaceChildren(el("div", "v2-note", "正在读取版本历史…"));
      try {
        const res = await api.get(`/api/v2/judgment-kb/rules/${encodeURIComponent(ruleCode)}/revisions`);
        const revs = Array.isArray(res.revisions) ? res.revisions : [];
        container.replaceChildren();
        if (!revs.length) {
          container.appendChild(el("div", "v2-note", "暂无历史修订记录。"));
          return;
        }
        revs.forEach((rv) => {
          const row = el("div", "v2-close-box");
          row.appendChild(
            el(
              "div",
              "",
              `v${rv.rule_version} · 动作：${rv.action} · 操作人：${rv.actor_user_id}（${rv.actor_role}） · 说明：${rv.reason || "—"}`,
            ),
          );
          if (rv.rule_version >= 1) {
            const rbBtn = el("button", "btn-sm", `回滚到 v${rv.rule_version}`);
            rbBtn.type = "button";
            rbBtn.addEventListener("click", async () => {
              try {
                await api.post(
                  `/api/v2/judgment-kb/rules/${encodeURIComponent(ruleCode)}/rollback`,
                  { target_version: rv.rule_version, reason: `工作台一键回滚至 v${rv.rule_version}` },
                );
                showStatus(`规则 ${ruleCode} 已回滚至历史版本 v${rv.rule_version}`, false);
                await load();
              } catch (err) {
                showStatus(`回滚失败：${err && err.message ? err.message : String(err)}`, true);
              }
            });
            row.appendChild(rbBtn);
          }
          container.appendChild(row);
        });
      } catch (err) {
        container.replaceChildren(
          el("div", "v2-note", `历史记录读取受限：${err && err.message ? err.message : String(err)}`),
        );
      }
    }

    function buildRuleEditorForm(canWrite, domainsMap, onSaved) {
      const card = el("div", "card");
      const hd = el("div", "card-hd");
      hd.appendChild(el("h3", "", "新增或修订《这家公司的生意逻辑》规矩"));
      hd.appendChild(
        el(
          "small",
          "",
          canWrite
            ? "老板签认后立即生效并自动保留历史版本；对业务员公开的规矩自动拦截毛利与进价敏感词"
            : "当前为只读/非老板视角，仅老板或管理员可在正式企业模式下新增或修订公司规矩",
        ),
      );
      card.appendChild(hd);
      if (!canWrite) return card;

      const form = el("form", "v2-form");
      form.id = "jkb-upsert-form";

      function makeField(labelText, inputEl) {
        const lbl = el("label", "", labelText);
        lbl.appendChild(inputEl);
        form.appendChild(lbl);
        return inputEl;
      }

      const codeInp = document.createElement("input");
      codeInp.type = "text";
      codeInp.placeholder = "如 MARGIN-FLOOR-01";
      codeInp.required = true;
      makeField("规则编码（大写字母/数字/短横线）", codeInp);

      const domSel = document.createElement("select");
      Object.entries(domainsMap || {}).forEach(([k, v]) => {
        const opt = document.createElement("option");
        opt.value = k;
        opt.textContent = String(v);
        domSel.appendChild(opt);
      });
      makeField("判断域", domSel);

      const visSel = document.createElement("select");
      Object.entries(TIER_LABELS).forEach(([k, v]) => {
        const opt = document.createElement("option");
        opt.value = k;
        opt.textContent = v;
        visSel.appendChild(opt);
      });
      visSel.value = "fin_cost";
      makeField("可见权限档位", visSel);

      const titleInp = document.createElement("input");
      titleInp.type = "text";
      titleInp.placeholder = "一句大白话标题";
      titleInp.required = true;
      makeField("规则标题", titleInp);

      const marginInp = document.createElement("input");
      marginInp.type = "number";
      marginInp.step = "0.1";
      marginInp.min = "0";
      marginInp.max = "100";
      marginInp.placeholder = "可选，如 15.0";
      makeField("毛利率底线 %（仅财务档）", marginInp);

      const retInp = document.createElement("input");
      retInp.type = "number";
      retInp.step = "0.1";
      retInp.min = "0";
      retInp.max = "100";
      retInp.placeholder = "可选，如 8.0";
      makeField("退货率上限 %（可选）", retInp);

      const stmtArea = document.createElement("textarea");
      stmtArea.placeholder = "写清楚这家公司的实际规矩、什么情况放行、什么情况拦截…";
      stmtArea.required = true;
      makeField("规矩正文", stmtArea);

      const ceInp = document.createElement("input");
      ceInp.type = "text";
      ceInp.placeholder = "例外情况（如总部月结、特批清仓）";
      makeField("例外边界（可选）", ceInp);

      const reasonInp = document.createElement("input");
      reasonInp.type = "text";
      reasonInp.placeholder = "本次新增或修改的原因";
      makeField("变更说明", reasonInp);

      const submitBtn = el("button", "btn-primary", "签认并保存规矩");
      submitBtn.type = "submit";
      form.appendChild(submitBtn);

      form.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const api = getApi();
        const params = {};
        if (marginInp.value !== "") params.floor_margin_pct = Number(marginInp.value);
        if (retInp.value !== "") params.max_return_rate_pct = Number(retInp.value);
        const payload = {
          rule_code: codeInp.value.trim().toUpperCase(),
          domain: domSel.value,
          title: titleInp.value.trim(),
          rule_statement: stmtArea.value.trim(),
          visibility_tier: visSel.value,
          counter_example: ceInp.value.trim(),
          params,
          reason: reasonInp.value.trim() || "工作台老板签认",
        };
        submitBtn.disabled = true;
        try {
          await api.post("/api/v2/judgment-kb/rules", payload);
          showStatus(`已签认保存公司规矩 ${payload.rule_code}，参谋问答即刻按新规矩生效。`, false);
          if (typeof onSaved === "function") await onSaved();
        } catch (err) {
          showStatus(`保存失败：${err && err.message ? err.message : String(err)}`, true);
        } finally {
          submitBtn.disabled = false;
        }
      });

      card.appendChild(form);
      return card;
    }

    function buildRuleRow(rule, canWrite, viewerRole) {
      const card = el("div", "card todo-item");
      const hd = el("div", "card-hd");
      const left = el("div");
      left.appendChild(el("h3", "", `${rule.title}（${rule.rule_code}）`));
      left.appendChild(
        el(
          "small",
          "",
          `版本 v${rule.rule_version} · 签认人：${rule.signed_off_by} · 生效起：${rule.valid_from}${rule.valid_to ? ` 至 ${rule.valid_to}` : "（长期有效）"}`,
        ),
      );
      hd.appendChild(left);

      const badges = el("div", "v2-actions");
      badges.appendChild(makePill(rule.authority_label || rule.authority_level, "p-b"));
      badges.appendChild(makePill(rule.domain_label || rule.domain, "p-n"));
      badges.appendChild(
        makePill(
          rule.status === "active" ? "生效中" : rule.status === "archived" ? "已归档" : "草稿",
          rule.status === "active" ? "p-g" : "p-n",
        ),
      );
      badges.appendChild(makePill(rule.visibility_label || rule.visibility_tier, rule.visibility_tier === "fin_cost" ? "p-o" : "p-n"));
      hd.appendChild(badges);
      card.appendChild(hd);

      card.appendChild(el("p", "", rule.rule_statement || ""));
      if (rule.counter_example) {
        card.appendChild(el("div", "v2-note", `例外边界：${rule.counter_example}`));
      }
      const pKeys = Object.keys(rule.params || {});
      if (pKeys.length) {
        const paramTxt = pKeys.map((k) => `${k}=${JSON.stringify(rule.params[k])}`).join(" · ");
        card.appendChild(el("div", "v2-note", `硬核验参数：${paramTxt}`));
      }

      const ops = el("div", "v2-actions");
      const revBox = el("div", "v2-sub");
      if (viewerRole === "boss" || viewerRole === "admin" || viewerRole === "finance") {
        const histBtn = el("button", "btn-sm", "查看历史版本与回滚");
        histBtn.type = "button";
        histBtn.addEventListener("click", () => loadRevisionsInto(rule.rule_code, revBox));
        ops.appendChild(histBtn);
      }
      if (canWrite && rule.status !== "archived") {
        const archBtn = el("button", "btn-sm", "下架归档");
        archBtn.type = "button";
        archBtn.addEventListener("click", async () => {
          const api = getApi();
          try {
            await api.post(
              `/api/v2/judgment-kb/rules/${encodeURIComponent(rule.rule_code)}/archive`,
              { reason: "工作台下架归档" },
            );
            showStatus(`规则 ${rule.rule_code} 已下架归档（历史版本完整留痕，随时可回滚）。`, false);
            await load();
          } catch (err) {
            showStatus(`归档失败：${err && err.message ? err.message : String(err)}`, true);
          }
        });
        ops.appendChild(archBtn);
      }
      if (ops.children.length) card.appendChild(ops);
      card.appendChild(revBox);
      return card;
    }

    async function load() {
      const host = document.getElementById("jkb-body");
      if (!host) return;
      const api = getApi();
      host.className = "loading-box";
      host.textContent = "正在加载角色本体与公司价值判断知识库…";
      try {
        const [rolesRes, rulesRes] = await Promise.all([
          api.get("/api/v2/roles/ontologies"),
          api.get("/api/v2/judgment-kb/rules", { include_inactive: "true" }),
        ]);
        host.className = "";
        host.replaceChildren();

        statusHost = el("div");
        host.appendChild(statusHost);

        const summary = el(
          "div",
          "verdict",
          `当前身份：${rolesRes.viewer_role} ｜ 已加载角色本体 ${rolesRes.roles.length} 个 ｜ 可见公司价值判断规矩 ${rulesRes.rules.length} 条${rolesRes.is_demo ? "（演示模式只读，正式企业模式支持老板新增与一键回滚）" : ""}`,
        );
        host.appendChild(summary);

        const roleSecTitle = el("h3", "v2-sub", "一、角色本体权责契约（YAML 运行时强制生效）");
        host.appendChild(roleSecTitle);
        const roleGrid = el("div", "v2-chart-grid");
        (rolesRes.roles || []).forEach((ont) => {
          roleGrid.appendChild(buildRoleCard(ont));
        });
        host.appendChild(roleGrid);

        const kbSecTitle = el("h3", "v2-sub", "二、《这家公司的生意逻辑》公司价值判断知识库");
        host.appendChild(kbSecTitle);
        host.appendChild(
          buildRuleEditorForm(Boolean(rulesRes.can_write), rulesRes.domains || {}, load),
        );

        const rules = Array.isArray(rulesRes.rules) ? rulesRes.rules : [];
        if (!rules.length) {
          host.appendChild(
            el(
              "div",
              "miss-box",
              "当前岗位视角下暂无已生效的公司价值判断规矩；可由老板在上方表单录入首条公司生意逻辑。",
            ),
          );
        } else {
          rules.forEach((r) => {
            host.appendChild(buildRuleRow(r, Boolean(rulesRes.can_write), rolesRes.viewer_role));
          });
        }

        // 三本体 L1 首日确认卡轻集成（仅管理岗渲染；sales 视图绝不请求、绝不展示）
        if (rolesRes.viewer_role !== "sales" && global.SMBOntologyCards) {
          host.appendChild(
            el("h3", "v2-sub", "三、数据 × 组织 × 流程三本体首日确认卡（前三张决策卡）"),
          );
          const ontHost = el("div", "");
          host.appendChild(ontHost);
          global.SMBOntologyCards.mount(ontHost, {
            viewerRole: rolesRes.viewer_role,
            isDemo: Boolean(rolesRes.is_demo),
          });
        }
      } catch (err) {
        host.className = "";
        host.replaceChildren(
          el(
            "div",
            "miss-box",
            `角色本体与公司判断库加载失败：${err && err.message ? err.message : String(err)}`,
          ),
        );
      }
    }

    return { load };
  }

  global.SMBJudgmentKB = createJudgmentKBController();
})(window);
