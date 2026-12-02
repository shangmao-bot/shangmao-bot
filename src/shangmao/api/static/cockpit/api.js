/* 商贸Bot 驾驶舱 API 客户端与 /d 短链鉴权下钻封装 */
(function (global) {
  "use strict";

  const params = new URLSearchParams(window.location.search);
  const isDemoQuery = params.get("demo") === "1";

  function escHtml(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function withDemo(url) {
    if (!isDemoQuery) return url;
    if (/(?:^|[?&])demo=1(?:&|$)/.test(url)) return url;
    return url + (url.includes("?") ? "&" : "?") + "demo=1";
  }

  function buildSwitchUrl(targetPath) {
    if (
      typeof URLSearchParams !== "function" ||
      !global.location ||
      typeof global.location.search !== "string"
    ) {
      return withDemo(targetPath);
    }
    const curQ = new URLSearchParams(global.location.search);
    const keepQ = new URLSearchParams();
    if (curQ.get("demo") === "1") keepQ.set("demo", "1");
    if (curQ.get("local") === "1") keepQ.set("local", "1");
    const qs = keepQ.toString();
    return qs ? `${targetPath}?${qs}` : targetPath;
  }

  function formatDetail(detail, fallback) {
    if (detail == null || detail === "") return String(fallback || "");
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      return detail
        .map((x) => (x && typeof x === "object" && x.msg ? String(x.msg) : JSON.stringify(x)))
        .join("; ");
    }
    try {
      return JSON.stringify(detail);
    } catch (_e) {
      return String(detail);
    }
  }

  async function req(method, path, body, extraHeaders) {
    const headers = Object.assign({ "X-SMB-CSRF": "1" }, extraHeaders || {});
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const resp = await fetch(withDemo(path), {
      method,
      headers,
      credentials: "same-origin",
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try {
        const j = await resp.json();
        if (j && j.detail) msg = formatDetail(j.detail, msg);
      } catch (_e) {
        /* ignore */
      }
      const err = new Error(msg);
      err.status = resp.status;
      throw err;
    }
    return resp.json();
  }

  function queryString(filterState) {
    const q = new URLSearchParams();
    Object.entries(filterState || {}).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
    });
    const s = q.toString();
    return s ? `?${s}` : "";
  }

  function fmtYuanCents(cents) {
    if (cents == null || cents === "" || Number.isNaN(Number(cents))) return "待核";
    const y = Number(cents) / 100;
    return "¥" + y.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtQtyNum(v) {
    if (v == null || v === "" || Number.isNaN(Number(v))) return "-";
    const n = Number(v);
    return Number.isInteger(n) ? String(n) : String(Number(n.toFixed(3)));
  }

  function statusZh(st) {
    const map = {
      confirmed: "已确认入账",
      pending_confirmation: "待财务确认/未审批",
      cancelled: "已取消作废",
      canceled: "已取消作废",
      from_lines: "商品明细行核算",
      header_only: "单头汇总金额",
      pending: "金额待核",
      ambiguous_pending: "同品多行待核",
    };
    return map[String(st || "")] || String(st || "—");
  }

  function renderDetailReceiptHtml(payload) {
    const d = (payload && payload.detail) || {};
    const docRaw = String((payload && payload.doc) || "");
    const isReturn = docRaw.startsWith("return:") || d.return_status != null;
    const isSales = docRaw.startsWith("sales_order:") || d.order_status != null;
    const docKindLabel = isReturn ? "销退 / 售后单" : isSales ? "销售订单原单" : "原始业务凭据";
    const rawStatus = d.order_status || d.return_status || "";
    const statusCls =
      rawStatus === "confirmed" ? "p-g" : rawStatus === "pending_confirmation" ? "p-o" : "p-n";
    const srcPill = payload && payload.source ? `<span class="pill p-b">${escHtml(payload.source)}</span>` : "";
    const statusPill = rawStatus ? `<span class="pill ${statusCls}">${escHtml(statusZh(rawStatus))}</span>` : "";

    const primaryAmtLabel = d.amount_label || (isReturn ? "销退金额" : "单据金额");
    const primaryAmtVal = d.amount_cents != null ? fmtYuanCents(d.amount_cents) : "待核";
    const hasReturns = isSales && Number(d.returns_cents || 0) > 0;
    const hasNet = isSales && d.net_amount_cents != null && hasReturns;

    const metaRows = [];
    if (d.doc_no) metaRows.push(["单据编号", d.doc_no]);
    if (d.business_date) metaRows.push(["业务日期", d.business_date]);
    if (d.customer_name) metaRows.push(["往来客户", d.customer_name]);
    if (d.route_name) metaRows.push(["区域 / 线路", d.route_name]);
    if (d.supplier_name) metaRows.push(["供应商", d.supplier_name]);
    if (d.warehouse_name) metaRows.push(["仓库", d.warehouse_name]);
    if (d.line_count != null) metaRows.push(["商品明细", `${d.line_count} 行`]);
    if (d.amount_source) metaRows.push(["金额依据", d.amount_source]);

    const kvHtml = metaRows
      .map(
        ([k, v]) =>
          `<div style="display:flex;justify-content:space-between;gap:12px;padding:7px 0;border-bottom:1px dashed var(--line)"><span style="color:var(--muted);flex-shrink:0">${escHtml(k)}</span><span style="font-weight:600;text-align:right;word-break:break-all">${escHtml(v)}</span></div>`,
      )
      .join("");

    const lines = Array.isArray(d.lines) ? d.lines : [];
    let linesHtml = "";
    if (lines.length) {
      const trs = lines
        .map((ln) => {
          const giftTag = ln.is_free_gift ? ' <span class="pill p-b" style="margin-left:4px">赠品</span>' : "";
          const skuSub =
            ln.sku && ln.product_name && ln.sku !== ln.product_name
              ? `<div style="font-size:11px;color:var(--muted)">条码：${escHtml(ln.sku)}</div>`
              : "";
          return `<tr><td class="l"><div style="font-weight:600">${escHtml(ln.product_name || ln.sku || "-")}${giftTag}</div>${skuSub}</td><td>${escHtml(fmtQtyNum(ln.trade_qty))} ${escHtml(ln.trade_unit || "")}</td><td>${fmtYuanCents(ln.trade_unit_price_cents)}</td><td style="font-weight:600">${fmtYuanCents(ln.line_amount_cents)}</td></tr>`;
        })
        .join("");
      const truncHint = d.lines_truncated
        ? `<div style="font-size:11.5px;color:var(--muted);margin-top:6px">该单据明细行较多，当前仅展示前 ${lines.length} 行。</div>`
        : "";
      linesHtml = `
        <div class="card" style="margin-top:12px">
          <div class="card-hd"><h3>商品明细小票</h3><small>共 ${escHtml(d.line_count != null ? d.line_count : lines.length)} 行</small></div>
          <div class="tw" style="max-height:320px">
            <table>
              <thead><tr><th class="l">商品名称</th><th>数量</th><th>成交单价</th><th>小计金额</th></tr></thead>
              <tbody>${trs}</tbody>
            </table>
          </div>
          ${truncHint}
        </div>
      `;
    } else if (isSales || isReturn) {
      linesHtml = `<div style="margin-top:10px;padding:10px 12px;border-radius:8px;background:#f8fafc;color:var(--muted);font-size:12.5px">本单据当前仅有单头记录，暂未关联逐行商品明细。</div>`;
    }

    const noteHtml = d.net_sales_status
      ? `<div style="margin-top:10px;padding:9px 12px;border-radius:8px;background:#f8fafc;border:1px solid var(--line);font-size:12.5px;color:var(--sub)"><b>核算口径：</b>${escHtml(d.net_sales_status)}</div>`
      : "";

    const amtBlock =
      isSales || isReturn || d.amount_cents != null
        ? `
          <div style="margin-top:12px;padding:14px 16px;border-radius:10px;background:linear-gradient(135deg,#f8faff,#eef3ff);border:1px solid #dbe5ff;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px">
            <div>
              <div style="font-size:12px;color:var(--sub)">${escHtml(primaryAmtLabel)}</div>
              <div style="font-size:24px;font-weight:800;color:var(--brand);margin-top:2px">${escHtml(primaryAmtVal)}</div>
            </div>
            ${
              hasReturns
                ? `<div style="text-align:right;font-size:12.5px;line-height:1.7">
                     <div>关联销退：<b style="color:var(--red)">-${escHtml(fmtYuanCents(d.returns_cents))}</b></div>
                     ${hasNet ? `<div>退后净额：<b style="color:var(--green)">${escHtml(fmtYuanCents(d.net_amount_cents))}</b></div>` : ""}
                   </div>`
                : ""
            }
          </div>
        `
        : "";

    // 对于非标准订单/退单的通用原始凭据，把对象字段友好展示成键值对
    let fallbackBlock = "";
    if (!metaRows.length && d && typeof d === "object") {
      const pairs = Object.entries(d)
        .filter(([, v]) => v !== null && v !== undefined && typeof v !== "object")
        .slice(0, 20)
        .map(
          ([k, v]) =>
            `<div style="display:flex;justify-content:space-between;gap:12px;padding:6px 0;border-bottom:1px dashed var(--line)"><span style="color:var(--muted)">${escHtml(k)}</span><span style="font-weight:600;text-align:right">${escHtml(v)}</span></div>`,
        )
        .join("");
      if (pairs) fallbackBlock = `<div style="margin-top:10px">${pairs}</div>`;
    }

    return `
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <span class="pill p-n">${escHtml(docKindLabel)}</span>
        ${srcPill}
        ${statusPill}
      </div>
      ${amtBlock}
      ${kvHtml ? `<div style="margin-top:12px;padding:4px 12px;border-radius:10px;border:1px solid var(--line);background:#fff;font-size:13px">${kvHtml}</div>` : fallbackBlock}
      ${noteHtml}
      ${linesHtml}
      <details style="margin-top:14px;border:1px solid var(--line);border-radius:8px;padding:8px 12px;background:#fafbfe">
        <summary style="cursor:pointer;font-size:12px;color:var(--muted);user-select:none">查看技术原始字段（供实施与财务对账核查）</summary>
        <pre style="margin-top:8px;font-size:11.5px;max-height:240px;overflow:auto">${escHtml(JSON.stringify(d, null, 2))}</pre>
      </details>
    `;
  }

  async function openDetailLink(docRef, initialUrl, onShowModal) {
    try {
      let target = initialUrl;
      if (!target || target.startsWith("/api/workbench/detail-link")) {
        const issuer =
          target && target.startsWith("/api/workbench/detail-link")
            ? target
            : `/api/workbench/detail-link?doc_ref=${encodeURIComponent(docRef)}`;
        const issued = await req("GET", issuer);
        target = issued.detail_url;
      }
      let resp = await fetch(target, { credentials: "same-origin" });
      if (resp.status === 410 && docRef) {
        // 兼容直传一次性短链已消费时，在 rls_session 下按需重新签发新短链
        const renewed = await req(
          "GET",
          `/api/workbench/detail-link?doc_ref=${encodeURIComponent(docRef)}`
        );
        target = renewed.detail_url;
        resp = await fetch(target, { credentials: "same-origin" });
      }
      const payload = await resp.json().catch(() => ({ detail: `HTTP ${resp.status}` }));
      if (!resp.ok) {
        onShowModal(
          "原单明细读取受限",
          `<p class="neg">${escHtml(formatDetail(payload.detail, resp.status))}</p>`
        );
        return;
      }
      const d = payload.detail || {};
      const titleNo = d.doc_no || payload.doc || "";
      const isRet = String(payload.doc || "").startsWith("return:") || d.return_status != null;
      const drawerTitle = isRet ? `销退电子小票 · ${titleNo}` : `原单电子小票 · ${titleNo}`;
      onShowModal(drawerTitle, renderDetailReceiptHtml(payload));
    } catch (err) {
      onShowModal(
        "原单明细读取受限",
        `<p class="neg">${escHtml(err && err.message ? err.message : String(err))}</p>`
      );
    }
  }

  global.SMBAPI = {
    escHtml,
    isDemoQuery,
    withDemo,
    buildSwitchUrl,
    get: (path, filterState) => req("GET", `${path}${queryString(filterState)}`),
    post: (path, body, extraHeaders) => req("POST", path, body, extraHeaders),
    put: (path, body, extraHeaders) => req("PUT", path, body, extraHeaders),
    patch: (path, body, extraHeaders) => req("PATCH", path, body, extraHeaders),
    del: (path, extraHeaders) => req("DELETE", path, undefined, extraHeaders),
    openDetailLink,
  };
})(window);
