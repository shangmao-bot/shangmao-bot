/* 商贸Bot 通用声明式结构组件库（WO-46：KPI 条 / 可穿透表格 / 锁定卡 / 显式单位格式化） */
(function (global) {
  "use strict";

  const esc = (v) => (global.SMBAPI ? global.SMBAPI.escHtml(v) : String(v == null ? "" : v));

  function formatByUnit(val, unit, pending) {
    if (pending || val == null || val === "") return "待核";
    const num = Number(val);
    if (unit === "text") return String(val);
    if (Number.isNaN(num)) return String(val);
    if (unit === "cents") {
      return global.SMBCharts && global.SMBCharts.fmtYuan
        ? global.SMBCharts.fmtYuan(num)
        : `¥${(num / 100).toFixed(2)}`;
    }
    if (unit === "pct") return `${num.toFixed(1)}%`;
    if (unit === "days") return `${Math.round(num * 10) / 10} 天`;
    if (unit === "qty") {
      return Number.isInteger(num) ? String(num) : num.toFixed(1);
    }
    return Number.isInteger(num) ? num.toLocaleString("zh-CN") : num.toFixed(1);
  }

  function axisFormatterForUnit(unit) {
    if (unit === "cents") {
      return (v) =>
        global.SMBCharts && global.SMBCharts.fmtWan
          ? global.SMBCharts.fmtWan(Number(v))
          : `¥${(Number(v) / 100).toFixed(0)}`;
    }
    if (unit === "pct") return (v) => `${Number(v).toFixed(1)}%`;
    if (unit === "days") return (v) => `${Math.round(Number(v))}天`;
    if (unit === "qty") return (v) => String(Math.round(Number(v) * 10) / 10);
    return (v) => String(Math.round(Number(v)));
  }

  function kpiGridClass(count) {
    if (count === 5) return "g5";
    if (count === 3 || count === 6) return "g3";
    if (count === 2) return "g2";
    return "g4";
  }

  function renderKpiStrip(container, payload) {
    const items = (payload && payload.items) || [];
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "ch-empty";
      empty.textContent = "暂无指标数据";
      container.replaceChildren(empty);
      return;
    }
    const grid = document.createElement("div");
    grid.className = `grid ${kpiGridClass(items.length)}`;
    items.forEach((it) => {
      const tone = it.tone || "neutral";
      const stripe = tone === "neg" ? "r" : tone === "pos" ? "g" : tone === "warn" ? "o" : "b";
      const valCls = tone === "neutral" ? "" : tone;
      const box = document.createElement("div");
      box.className = `kpi ${stripe}`;
      const top = document.createElement("div");
      top.className = "kpi-top";
      const lbl = document.createElement("div");
      lbl.className = "lbl";
      const dot = document.createElement("span");
      dot.className = "kpi-dot";
      lbl.appendChild(dot);
      lbl.appendChild(document.createTextNode(String(it.label || "")));
      top.appendChild(lbl);
      box.appendChild(top);
      const val = document.createElement("div");
      val.className = `val ${valCls}`;
      const unit = it.unit || "count";
      if (unit === "cents" && !it.pending && it.value != null && !Number.isNaN(Number(it.value)) && global.SMBCharts && typeof global.SMBCharts.fmtCompactMoney === "function") {
        const cm = global.SMBCharts.fmtCompactMoney(Number(it.value));
        val.appendChild(document.createTextNode(cm.main));
        if (cm.unit) {
          const uSpan = document.createElement("span");
          uSpan.className = "unit";
          uSpan.textContent = cm.unit;
          val.appendChild(uSpan);
        }
        val.title = `精确原值：${cm.exact}`;
      } else {
        val.textContent = formatByUnit(it.value, unit, Boolean(it.pending));
      }
      box.appendChild(val);
      if (it.sub) {
        const sub = document.createElement("div");
        sub.className = "sub";
        sub.textContent = String(it.sub);
        sub.title = String(it.sub);
        box.appendChild(sub);
      }
      grid.appendChild(box);
    });
    container.replaceChildren(grid);
  }

  function renderDataTable(container, payload) {
    const cols = (payload && payload.columns) || [];
    const rows = (payload && payload.rows) || [];
    if (!cols.length || !rows.length) {
      const empty = document.createElement("div");
      empty.className = "ch-empty";
      empty.textContent = String((payload && payload.empty_text) || "当前筛选下暂无明细数据");
      container.replaceChildren(empty);
      return;
    }
    const wrap = document.createElement("div");
    wrap.className = "tbl-wrap";
    const table = document.createElement("table");
    table.className = "tbl";

    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    cols.forEach((col) => {
      const th = document.createElement("th");
      th.textContent = String(col.label || col.key || "");
      if (col.align === "right") th.className = "num";
      hr.appendChild(th);
    });
    thead.appendChild(hr);
    table.appendChild(thead);

    const tbody = document.createElement("tbody");
    rows.forEach((row) => {
      const tr = document.createElement("tr");
      cols.forEach((col) => {
        const td = document.createElement("td");
        const rawVal = row ? row[col.key] : null;
        if (col.align === "right") td.className = "num";
        else if (col.align === "center") td.className = "cell-center";
        else td.className = "cell-clip";

        if (col.is_drill_ref && rawVal && row && row.detail_url) {
          const a = document.createElement("a");
          a.className = "doc-link";
          a.setAttribute("href", String(row.detail_url));
          a.dataset.docRef = `sales_order:${String(rawVal)}`;
          a.textContent = String(rawVal);
          td.appendChild(a);
        } else {
          const formatted =
            rawVal == null || rawVal === ""
              ? col.unit === "text"
                ? "-"
                : "待核"
              : formatByUnit(rawVal, col.unit || "text", false);
          td.textContent = formatted;
          td.title = formatted;
        }
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    container.replaceChildren(wrap);

    if (payload.total_count && payload.total_count > rows.length) {
      const foot = document.createElement("div");
      foot.className = "card-foot";
      foot.textContent = `当前展示前 ${rows.length} 条（共 ${payload.total_count} 条）`;
      container.appendChild(foot);
    }
  }

  function renderLockedCard(container, payload) {
    const box = document.createElement("div");
    box.className = "miss-box";
    const h4 = document.createElement("h4");
    h4.textContent = String((payload && payload.reason) || "该指标卡片已锁定");
    const p = document.createElement("p");
    p.textContent = String((payload && payload.unlock_hint) || "当前岗位权限或数据就绪度不足");
    box.appendChild(h4);
    box.appendChild(p);
    container.replaceChildren(box);
  }

  global.SMBWidgets = {
    esc,
    formatByUnit,
    axisFormatterForUnit,
    renderKpiStrip,
    renderDataTable,
    renderLockedCard,
  };
})(window);
