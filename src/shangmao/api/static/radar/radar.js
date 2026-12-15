/* 售点雷达与五大清单前端脚本（零外链、严格 CSP、零 innerHTML 防 XSS、业务员端零按钮） */
(function () {
  "use strict";

  const MODE_LABELS = {
    full_cloud: "满血版 · 云端智脑 + 高德先验",
    erp_cloud: "纯 ERP 智脑版 · 未接高德",
    local_fallback: "纯本地离线基础模式",
  };

  let state = {
    summary: null,
    activeList: "churn_alert",
    loadedListType: null,
    items: [],
  };
  let listReqSeq = 0;
  let serverDemoMode = null;

  const TIER_LABELS = {
    strong_evidence: "强证据",
    normal_review: "常规核查",
    sales_safe: "片区可见",
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function formatDetail(detail, fallback) {
    if (detail == null || detail === "") return String(fallback || "请求失败");
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      const msgs = detail
        .map((x) => {
          if (x && typeof x === "object") {
            const loc = Array.isArray(x.loc) ? x.loc[x.loc.length - 1] : "";
            const raw = String(x.msg || "");
            if (raw.includes("at most")) return `${loc ? loc + " " : ""}输入长度超出允许上限`;
            if (raw.includes("at least")) return `${loc ? loc + " " : ""}输入长度不足`;
            if (raw) return loc ? `${loc}: ${raw}` : raw;
          }
          return typeof x === "string" ? x : "输入格式不符合要求";
        })
        .filter(Boolean);
      return msgs.length ? msgs.join("；") : String(fallback || "请求参数校验失败");
    }
    if (typeof detail === "object" && detail.message) return String(detail.message);
    return String(fallback || "请求处理失败");
  }

  function isDemoActive() {
    if (typeof serverDemoMode === "boolean") return serverDemoMode;
    const q = new URLSearchParams(window.location.search);
    return q.get("demo") === "1";
  }

  function withDemo(url) {
    if (!isDemoActive()) return url;
    if (/(?:^|[?&])demo=1(?:&|$)/.test(url)) return url;
    return `${url}${url.includes("?") ? "&" : "?"}demo=1`;
  }

  async function apiJson(url, opts) {
    const resp = await fetch(withDemo(url), {
      credentials: "same-origin",
      ...opts,
      headers: {
        "Content-Type": "application/json",
        "X-SMB-CSRF": "1",
        ...((opts && opts.headers) || {}),
      },
    });
    const isDemo = isDemoActive();
    const data = await resp.json().catch(() => ({}));
    const detailMsg = formatDetail(data.detail || data.error_code, "");
    if (
      !isDemo &&
      (resp.status === 401 ||
        (resp.status === 403 && /需要已认证|尚未登录|会话/.test(detailMsg)))
    ) {
      let redirected = false;
      try {
        const stResp = await fetch("/api/auth/status", { credentials: "same-origin" });
        if (stResp.ok) {
          const st = await stResp.json();
          if (st && st.needs_setup) {
            redirected = true;
            window.location.replace("/setup");
          }
        }
      } catch (_stErr) {
        /* ignore and redirect to login */
      }
      if (!redirected) {
        const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
        window.location.replace(`/login?next=${nextUrl}`);
      }
      throw new Error("登录态已失效，请重新登录");
    }
    if (!resp.ok) {
      throw new Error(detailMsg || `请求失败 (${resp.status})`);
    }
    return data;
  }

  function openModal(title, contentNode) {
    const modal = document.getElementById("radar-modal");
    const titleEl = document.getElementById("radar-modal-title");
    const bodyEl = document.getElementById("radar-modal-body");
    titleEl.textContent = title;
    bodyEl.replaceChildren(contentNode);
    modal.classList.remove("hidden");
  }

  function closeModal() {
    document.getElementById("radar-modal").classList.add("hidden");
  }

  async function loadSummary() {
    const data = await apiJson("/api/workbench/radar/summary");
    if (data && typeof data.is_demo === "boolean") serverDemoMode = data.is_demo;
    state.summary = data;

    document.getElementById("radar-mode-pill").textContent =
      MODE_LABELS[data.run_mode] || data.run_mode;
    const parts = [];
    parts.push(data.amap_configured ? "高德企业版已配置" : "未接高德（纯ERP模式）");
    if (data.zero_egress_locked) parts.push("零外传总闸已锁死");
    if (data.as_of_date) parts.push(`清单截止 ${data.as_of_date}`);
    document.getElementById("radar-disclosure-text").textContent = parts.join(" · ");

    const funnel = data.funnel || {};
    const lc = data.list_counts || {};
    document.getElementById("kpi-funnel").textContent =
      `${funnel.existing_stores || 0} / ${funnel.blank_prospects || 0}`;
    document.getElementById("kpi-gap").textContent = String(lc.gap_sell || 0);
    document.getElementById("kpi-restock").textContent = String(lc.restock_due || 0);
    document.getElementById("kpi-churn").textContent = String(lc.churn_alert || 0);

    const caps = data.capabilities || {};
    document.getElementById("btn-radar-refresh").classList.toggle("hidden", !caps.can_refresh);
    document.getElementById("btn-radar-bleed").classList.toggle("hidden", !caps.can_diagnose_bleed_stop);
    document.getElementById("btn-radar-activate").classList.toggle("hidden", !caps.can_activate_cloud);
  }

  async function loadList(listType) {
    state.activeList = listType;
    const mySeq = ++listReqSeq;
    document.querySelectorAll(".r-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-list") === listType);
    });
    const host = document.getElementById("radar-list-host");
    host.textContent = "加载中…";
    try {
      const data = await apiJson(`/api/workbench/radar/lists/${encodeURIComponent(listType)}`);
      if (mySeq !== listReqSeq || state.activeList !== listType) return;
      const respListType = data && data.list_type ? String(data.list_type) : listType;
      if (respListType !== listType) return;
      state.loadedListType = respListType;
      state.items = data.items || [];
      renderList();
    } catch (err) {
      if (mySeq !== listReqSeq || state.activeList !== listType) return;
      state.loadedListType = null;
      state.items = [];
      const errBox = el("div", "r-box");
      errBox.appendChild(el("div", "r-row-sub", err && err.message ? err.message : "清单加载失败"));
      const retryBtn = el("button", "r-btn ghost", "点击重试");
      retryBtn.type = "button";
      retryBtn.addEventListener("click", () => loadList(listType));
      errBox.appendChild(retryBtn);
      host.replaceChildren(errBox);
    }
  }

  function renderDiagnosisModal(title, diag, adoptKind, customerId) {
    const wrap = el("div", "");
    wrap.appendChild(el("div", "r-box", diag.summary_text || "暂无摘要"));

    if (diag.counter_examples && diag.counter_examples.length) {
      const ceBox = el("div", "r-box");
      ceBox.appendChild(el("strong", "", "必须先排查的反例："));
      diag.counter_examples.forEach((ce) => {
        ceBox.appendChild(el("div", "", `• ${ce.text}`));
      });
      wrap.appendChild(ceBox);
    }

    if (diag.local_signed_links && diag.local_signed_links.length) {
      const lkBox = el("div", "r-box");
      lkBox.appendChild(el("strong", "", "本地原单核对（单次签名）："));
      diag.local_signed_links.forEach((lk) => {
        const a = el("a", "", lk.label);
        a.href = lk.url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.style.display = "block";
        lkBox.appendChild(a);
      });
      wrap.appendChild(lkBox);
    }

    const caps = (state.summary && state.summary.capabilities) || {};
    if (diag.boss_options && diag.boss_options.length) {
      const optBox = el("div", "r-box");
      optBox.appendChild(el("strong", "", "老板决策选项（带权衡）："));
      diag.boss_options.forEach((opt) => {
        const row = el("div", "");
        row.style.marginTop = "8px";
        row.appendChild(el("div", "", `▸ ${opt.action_text}`));
        row.appendChild(el("div", "r-row-sub", opt.tradeoff_text));
        const canAdoptThis =
          Boolean(caps.can_adopt_to_v2) ||
          (adoptKind === "gap_sell" && Boolean(caps.can_adopt_gap_sell_to_v2));
        if (canAdoptThis) {
          const adoptBtn = el("button", "r-btn primary", "采纳并转入 /v2 闭环");
          adoptBtn.type = "button";
          adoptBtn.style.marginTop = "4px";
          adoptBtn.addEventListener("click", async () => {
            adoptBtn.disabled = true;
            try {
              const res = await apiJson("/api/workbench/radar/adopt-to-v2", {
                method: "POST",
                body: JSON.stringify({
                  kind: adoptKind,
                  title: `${title}：${diag.diagnosis_label || "专项跟进"}`.slice(0, 110),
                  detail: opt.action_text.slice(0, 380),
                  customer_id: customerId || null,
                }),
              });
              adoptBtn.textContent = res.reused
                ? `已关联已有行动 #${res.action_id}`
                : `已转入行动 #${res.action_id}`;
            } catch (err) {
              adoptBtn.disabled = false;
              alert(err.message);
            }
          });
          row.appendChild(adoptBtn);
        }
        optBox.appendChild(row);
      });
      wrap.appendChild(optBox);
    }
    openModal(title, wrap);
  }

  function getFilteredItems() {
    const searchEl = document.getElementById("radar-search");
    const keyword = (searchEl && searchEl.value ? searchEl.value : "").trim().toLowerCase();
    return state.items.filter((it) => {
      if (!keyword) return true;
      const p = it.payload || {};
      const hay = `${p.store_name || ""} ${p.prospect_name || ""} ${p.product_name || ""} ${it.region_label || ""}`.toLowerCase();
      return hay.includes(keyword);
    });
  }

  function renderList() {
    const host = document.getElementById("radar-list-host");
    const caps = (state.summary && state.summary.capabilities) || {};
    const filtered = getFilteredItems();
    if (!filtered.length) {
      const searchEl = document.getElementById("radar-search");
      const hasKw = Boolean(searchEl && searchEl.value && searchEl.value.trim());
      let emptyMsg = "";
      if (hasKw && state.items.length) {
        emptyMsg = "未匹配到符合搜索词的条目，请清空关键词或切换其他清单。";
      } else if (caps.can_refresh) {
        emptyMsg = "当前清单暂无待处理条目。可先点右上角「刷新清单」或切换其他清单查看。";
      } else {
        emptyMsg = "当前清单暂无待处理条目（只读/演示模式），请切换其他清单查看。";
      }
      host.replaceChildren(el("div", "r-row-sub", emptyMsg));
      return;
    }

    const tierLabels = TIER_LABELS;
    const frag = document.createDocumentFragment();
    filtered.forEach((it) => {
      const p = it.payload || {};
      const row = el("div", "r-row");
      const main = el("div", "r-row-main");

      const titleText =
        p.store_name && p.product_name
          ? `${p.store_name} · ${p.product_name}`
          : p.store_name || p.prospect_name || it.entity_key;
      const titleDiv = el("div", "r-row-title", titleText);
      const badgeCls = it.action_tier === "strong_evidence" ? "r-badge strong" : "r-badge";
      titleDiv.appendChild(el("span", badgeCls, tierLabels[it.action_tier] || it.action_tier));
      main.appendChild(titleDiv);
      main.appendChild(el("div", "r-row-sub", p.reason_text || "确定性本地核算条目"));
      row.appendChild(main);

      // 业务员端零按钮、零弹窗；仅管理层展示老板决策按钮
      if (caps.can_manage_radar) {
        const ops = el("div", "r-row-ops");
        if (state.activeList === "churn_alert" && it.customer_id && caps.can_diagnose_churn) {
          const diagBtn = el("button", "r-btn primary", "🔍 四账归因深查");
          diagBtn.type = "button";
          diagBtn.addEventListener("click", async () => {
            diagBtn.disabled = true;
            try {
              const diag = await apiJson("/api/workbench/radar/diagnose/churn", {
                method: "POST",
                body: JSON.stringify({ customer_id: it.customer_id }),
              });
              renderDiagnosisModal(`断单四账归因 · ${p.store_name || ""}`, diag, "churn", it.customer_id);
            } catch (err) {
              alert(err.message);
            } finally {
              diagBtn.disabled = false;
            }
          });
          ops.appendChild(diagBtn);
        }
        if (caps.can_dismiss) {
          const disBtn = el("button", "r-btn ghost", "以后不看");
          disBtn.type = "button";
          disBtn.addEventListener("click", async () => {
            try {
              const verifiedListType =
                state.loadedListType && state.loadedListType === state.activeList
                  ? state.loadedListType
                  : null;
              if (!verifiedListType) return;
              await apiJson("/api/workbench/radar/dismiss", {
                method: "POST",
                body: JSON.stringify({
                  list_type: verifiedListType,
                  entity_key: it.entity_key,
                  reason_code: "not_target",
                }),
              });
              await loadSummary();
              await loadList(verifiedListType);
            } catch (err) {
              alert(err.message);
            }
          });
          ops.appendChild(disBtn);
        }
        row.appendChild(ops);
      }

      frag.appendChild(row);
    });
    host.replaceChildren(frag);
  }

  function csvSafeCell(val) {
    let s = String(val === undefined || val === null ? "" : val);
    // 防 CSV 公式注入（Excel/WPS 将 =/+/-/@/制表/回车 开头解析为公式）
    if (/^[=+\-@\t\r]/.test(s)) {
      s = "'" + s;
    }
    return `"${s.replace(/"/g, '""')}"`;
  }

  function exportCsv() {
    const lines = ["序号,实体键,门店/候选,商品,档位,说明"];
    const rowsToExport = getFilteredItems();
    if (!rowsToExport.length) {
      openModal("导出提示", el("div", "r-box", "当前筛选条件下无可导出记录。"));
      return;
    }
    rowsToExport.forEach((it, idx) => {
      const p = it.payload || {};
      const cols = [
        idx + 1,
        it.entity_key,
        p.store_name || p.prospect_name || "",
        p.product_name || "",
        TIER_LABELS[it.action_tier] || it.action_tier || "",
        p.reason_text || "",
      ];
      lines.push(cols.map(csvSafeCell).join(","));
    });
    const exportListType =
      state.loadedListType && state.loadedListType === state.activeList
        ? state.loadedListType
        : null;
    if (!exportListType) {
      openModal("导出提示", el("div", "r-box", "清单尚未加载完成或已切换，请等待当前清单加载完成后再导出。"));
      return;
    }
    const blob = new Blob(["\ufeff" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `shangmao_radar_${exportListType}.csv`;
    if (a.style) a.style.display = "none";
    if (document.body && typeof document.body.appendChild === "function") {
      document.body.appendChild(a);
    }
    a.click();
    if (a.parentNode && typeof a.parentNode.removeChild === "function") {
      a.parentNode.removeChild(a);
    }
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function openActivateModal() {
    const box = el("div", "");
    const f1 = el("div", "r-form-row");
    f1.appendChild(el("label", "", "云端智脑服务地址（HTTPS）"));
    const urlInput = el("input", "r-input");
    urlInput.placeholder = "https://brain.example.com";
    f1.appendChild(urlInput);

    const f2 = el("div", "r-form-row");
    f2.appendChild(el("label", "", "社区免费激活码"));
    const codeInput = el("input", "r-input");
    codeInput.placeholder = "SMB-ACT-...";
    f2.appendChild(codeInput);

    const submit = el("button", "r-btn primary", "立即激活并生成本机 Ed25519 密钥");
    submit.type = "button";
    submit.addEventListener("click", async () => {
      submit.disabled = true;
      try {
        await apiJson("/api/workbench/radar/activate", {
          method: "POST",
          body: JSON.stringify({
            cloud_base_url: urlInput.value.trim(),
            activation_code: codeInput.value.trim(),
          }),
        });
        closeModal();
        await loadSummary();
      } catch (err) {
        submit.disabled = false;
        alert(err.message);
      }
    });

    box.appendChild(f1);
    box.appendChild(f2);
    box.appendChild(submit);
    openModal("激活商贸大脑云端引擎", box);
  }

  document.addEventListener("DOMContentLoaded", async () => {
    document.getElementById("btn-modal-close").addEventListener("click", closeModal);
    document.getElementById("radar-search").addEventListener("input", renderList);
    document.getElementById("btn-radar-export").addEventListener("click", exportCsv);
    document.getElementById("btn-radar-activate").addEventListener("click", openActivateModal);
    document.getElementById("btn-radar-refresh").addEventListener("click", async () => {
      try {
        await apiJson("/api/workbench/radar/refresh", { method: "POST", body: "{}" });
        await loadSummary();
        await loadList(state.activeList);
      } catch (err) {
        alert(err.message);
      }
    });
    document.getElementById("btn-radar-bleed").addEventListener("click", async () => {
      try {
        const diag = await apiJson("/api/workbench/radar/diagnose/bleed-stop", {
          method: "POST",
          body: "{}",
        });
        renderDiagnosisModal("负毛利与资金止血诊断", diag, "bleed_stop", null);
      } catch (err) {
        alert(err.message);
      }
    });
    document.querySelectorAll(".r-tab").forEach((btn) => {
      btn.addEventListener("click", () => loadList(btn.getAttribute("data-list")));
    });

    try {
      await loadSummary();
      await loadList(state.activeList);
    } catch (err) {
      document.getElementById("radar-list-host").textContent = err.message;
    }
  });
})();
