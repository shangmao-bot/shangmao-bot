/* 商贸Bot 驾驶舱 API 客户端与 /d 短链鉴权下钻封装 */
(function (global) {
  "use strict";

  const params = new URLSearchParams(window.location.search);
  const isDemoQuery = params.get("demo") === "1";
  let serverDemoMode = null;

  function setServerDemoMode(value) {
    serverDemoMode = typeof value === "boolean" ? value : null;
  }

  function isDemoActive() {
    if (typeof serverDemoMode === "boolean") return serverDemoMode;
    return isDemoQuery;
  }

  function readCockpitBuildMeta() {
    try {
      if (typeof document !== "undefined" && document.querySelector) {
        const meta = document.querySelector('meta[name="smb-cockpit-build"]');
        if (meta && meta.getAttribute) {
          return String(meta.getAttribute("content") || "").trim();
        }
      }
    } catch (_e) {
      /* ignore */
    }
    return "";
  }

  const COCKPIT_BUILD = readCockpitBuildMeta();
  let staleReloadTriggered = false;

  function cleanReloadQueryParams() {
    if (global.__SMB_OFFLINE_STANDALONE__ || !COCKPIT_BUILD) return;
    try {
      const u = new URL(window.location.href);
      const b = u.searchParams.get("_b");
      const r = u.searchParams.get("_r");
      if ((b !== null || r !== null) && (!b || b === COCKPIT_BUILD)) {
        u.searchParams.delete("_b");
        u.searchParams.delete("_r");
        if (window.history && typeof window.history.replaceState === "function") {
          window.history.replaceState(null, "", u.pathname + u.search + u.hash);
        }
      }
    } catch (_e) {
      /* ignore */
    }
  }
  cleanReloadQueryParams();

  function hasUnsavedComposerInput() {
    try {
      const inp = document.getElementById("zk-advisor-input");
      return Boolean(inp && typeof inp.value === "string" && inp.value.trim().length > 0);
    } catch (_e) {
      return false;
    }
  }

  function buildStaleReloadUrl(expectedBuild) {
    const u = new URL(window.location.href);
    const curRetries = parseInt(u.searchParams.get("_r") || "0", 10) || 0;
    const nextRetries = curRetries + 1;
    u.searchParams.set("_b", String(expectedBuild || Date.now()));
    u.searchParams.set("_r", String(nextRetries));
    return { url: u.toString(), curRetries, nextRetries };
  }

  function showManualStaleBanner(message, expectedBuild, allowActionBtn) {
    if (typeof document === "undefined" || !document.body) return;
    const existing = document.getElementById("smb-stale-assets-banner");
    if (existing && existing.parentNode) existing.parentNode.removeChild(existing);
    const bar = document.createElement("div");
    bar.id = "smb-stale-assets-banner";
    bar.setAttribute("role", "alert");
    bar.style.cssText =
      "position:fixed;top:0;left:0;right:0;z-index:99999;display:flex;align-items:center;" +
      "justify-content:center;gap:10px;padding:10px 14px;background:#b45309;color:#fff;" +
      "font-size:13px;line-height:1.4;box-shadow:0 2px 10px rgba(0,0,0,0.2);";
    const span = document.createElement("span");
    span.textContent = message;
    bar.appendChild(span);
    if (allowActionBtn) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = "立即刷新加载新版";
      btn.style.cssText =
        "padding:4px 10px;border-radius:6px;border:1px solid rgba(255,255,255,0.7);" +
        "background:#fff;color:#92400e;font-weight:600;cursor:pointer;";
      btn.addEventListener("click", () => {
        try {
          const next = buildStaleReloadUrl(expectedBuild);
          window.location.replace(next.url);
        } catch (_e) {
          window.location.reload();
        }
      });
      bar.appendChild(btn);
    }
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.textContent = "×";
    closeBtn.setAttribute("aria-label", "关闭提示");
    closeBtn.style.cssText =
      "padding:2px 6px;border:none;background:transparent;color:#fff;font-size:16px;cursor:pointer;";
    closeBtn.addEventListener("click", () => {
      if (bar.parentNode) bar.parentNode.removeChild(bar);
    });
    bar.appendChild(closeBtn);
    document.body.appendChild(bar);
  }

  function handleStaleAssets(expectedBuild, userInitiated) {
    if (global.__SMB_OFFLINE_STANDALONE__) return false;
    try {
      const next = buildStaleReloadUrl(expectedBuild);
      if (!userInitiated && next.curRetries >= 2) {
        showManualStaleBanner(
          "检测到浏览器强缓存了旧版页面（已自动刷新 2 次仍未更新），请点右上角菜单选择「在默认浏览器中打开」或手动清空缓存刷新。",
          expectedBuild,
          false
        );
        return false;
      }
      if (!userInitiated && hasUnsavedComposerInput()) {
        showManualStaleBanner(
          "检测到系统已更新到新版界面（您输入框有未发送内容，已暂停自动刷新以防丢失）。",
          expectedBuild,
          true
        );
        return false;
      }
      if (!userInitiated && staleReloadTriggered) return false;
      staleReloadTriggered = true;
      window.location.replace(next.url);
      return true;
    } catch (_e) {
      showManualStaleBanner(
        "检测到系统已更新到新版界面，请手动刷新当前页面。",
        expectedBuild,
        false
      );
      return false;
    }
  }

  function escHtml(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function withDemo(url) {
    if (!isDemoActive()) return url;
    if (/(?:^|[?&])demo=1(?:&|$)/.test(url)) return url;
    return url + (url.includes("?") ? "&" : "?") + "demo=1";
  }

  function buildSwitchUrl(targetPath) {
    const raw = String(targetPath || "");
    const qIdx = raw.indexOf("?");
    const basePath = qIdx >= 0 ? raw.slice(0, qIdx) : raw;
    const baseQuery = qIdx >= 0 ? raw.slice(qIdx + 1) : "";
    if (
      typeof URLSearchParams !== "function" ||
      !global.location ||
      typeof global.location.search !== "string"
    ) {
      return withDemo(raw);
    }
    const curQ = new URLSearchParams(global.location.search);
    const keepQ = new URLSearchParams(baseQuery);
    if (isDemoActive() && (curQ.get("demo") === "1" || serverDemoMode === true)) {
      keepQ.set("demo", "1");
    }
    if (curQ.get("local") === "1") keepQ.set("local", "1");
    const qs = keepQ.toString();
    return qs ? `${basePath}?${qs}` : basePath;
  }

  function formatDetail(detail, fallback) {
    if (detail == null || detail === "") return String(fallback || "");
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      return detail
        .map((x) => (x && typeof x === "object" && x.msg ? String(x.msg) : JSON.stringify(x)))
        .join("; ");
    }
    if (typeof detail === "object" && detail.message) {
      return String(detail.message);
    }
    try {
      return JSON.stringify(detail);
    } catch (_e) {
      return String(detail);
    }
  }

  function resolveTimeoutMs(path, opts) {
    if (opts && typeof opts.timeoutMs === "number" && opts.timeoutMs > 0) {
      return opts.timeoutMs;
    }
    const p = String(path || "");
    if (/\/api\/admin\/updates\/|\/sync|\/import|\/export|\/download|\/backup|\/restore|\/modules\/compose|\/radar\/refresh/.test(p)) {
      return 180000;
    }
    return 60000;
  }

  async function req(method, path, body, extraHeaders, opts) {
    const headers = Object.assign({ "X-SMB-CSRF": "1" }, extraHeaders || {});
    if (!global.__SMB_OFFLINE_STANDALONE__ && COCKPIT_BUILD && !headers["X-Cockpit-Build"]) {
      headers["X-Cockpit-Build"] = COCKPIT_BUILD;
    }
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const hasAbort = typeof AbortController === "function";
    const ctrl = hasAbort ? new AbortController() : null;
    const timeoutMs = resolveTimeoutMs(path, opts);
    const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
    let resp;
    try {
      const fetchOpts = {
        method,
        headers,
        credentials: "same-origin",
        body: body !== undefined ? JSON.stringify(body) : undefined,
      };
      if (ctrl) fetchOpts.signal = ctrl.signal;
      resp = await fetch(withDemo(path), fetchOpts);
    } catch (fetchErr) {
      if (fetchErr && fetchErr.name === "AbortError") {
        throw new Error("请求超时，请检查本机服务状态后重试");
      }
      throw fetchErr;
    } finally {
      if (timer !== null) clearTimeout(timer);
    }
    const staleHdr =
      resp && resp.headers && typeof resp.headers.get === "function"
        ? resp.headers.get("X-Cockpit-Assets-Stale")
        : null;
    const expectedHdr =
      resp && resp.headers && typeof resp.headers.get === "function"
        ? resp.headers.get("X-Cockpit-Build-Expected")
        : null;
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      let detailCode = "";
      let detailExpected = expectedHdr || "";
      try {
        const j = await resp.json();
        if (j && j.detail) {
          if (typeof j.detail === "object") {
            detailCode = String(j.detail.code || "");
            if (j.detail.expected_build) detailExpected = String(j.detail.expected_build);
          }
          msg = formatDetail(j.detail, msg);
        }
      } catch (_e) {
        /* ignore */
      }
      if (resp.status === 409 && detailCode === "client_assets_stale") {
        handleStaleAssets(detailExpected, false);
      }
      const err = new Error(msg);
      err.status = resp.status;
      if (detailCode) err.code = detailCode;
      throw err;
    }
    if (staleHdr === "1" && !global.__SMB_OFFLINE_STANDALONE__) {
      handleStaleAssets(expectedHdr || "", false);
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
      .map(([k, v]) => {
        const monoCls = k === "单据编号" || k === "业务日期" ? " rc-mono" : "";
        return `<div class="rc-kv-row"><span class="rc-kv-k">${escHtml(k)}</span><span class="rc-kv-v${monoCls}">${escHtml(v)}</span></div>`;
      })
      .join("");

    const lines = Array.isArray(d.lines) ? d.lines : [];
    let linesHtml = "";
    if (lines.length) {
      const trs = lines
        .map((ln) => {
          const giftTag = ln.is_free_gift ? ' <span class="pill p-b" style="margin-left:4px">赠品</span>' : "";
          const skuSub =
            ln.sku && ln.product_name && ln.sku !== ln.product_name
              ? `<div class="rc-sku-sub">条码：${escHtml(ln.sku)}</div>`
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
      linesHtml = `<div class="rc-note-box">本单据当前仅有单头记录，暂未关联逐行商品明细。</div>`;
    }

    const noteHtml = d.net_sales_status
      ? `<div class="rc-note-box"><b>核算口径：</b>${escHtml(d.net_sales_status)}</div>`
      : "";

    const amtDisplayHtml =
      primaryAmtVal.startsWith("¥")
        ? `<span class="rc-cur">¥</span>${escHtml(primaryAmtVal.slice(1))}`
        : escHtml(primaryAmtVal);

    const amtBlock =
      isSales || isReturn || d.amount_cents != null
        ? `
          <div class="rc-amt-box">
            <div>
              <div class="rc-amt-lbl">${escHtml(primaryAmtLabel)}</div>
              <div class="rc-amt-val">${amtDisplayHtml}</div>
            </div>
            ${
              hasReturns
                ? `<div style="text-align:right;font-size:12.5px;line-height:1.7">
                     <div>关联销退：<b style="color:var(--red)">-${escHtml(fmtYuanCents(d.returns_cents))}</b></div>
                     ${hasNet ? `<div>退后净额：<b style="color:var(--grn)">${escHtml(fmtYuanCents(d.net_amount_cents))}</b></div>` : ""}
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
            `<div class="rc-kv-row"><span class="rc-kv-k">${escHtml(k)}</span><span class="rc-kv-v">${escHtml(v)}</span></div>`,
        )
        .join("");
      if (pairs) fallbackBlock = `<div class="rc-kv-box">${pairs}</div>`;
    }

    return `
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <span class="pill p-n">${escHtml(docKindLabel)}</span>
        ${srcPill}
        ${statusPill}
      </div>
      ${amtBlock}
      ${kvHtml ? `<div class="rc-kv-box">${kvHtml}</div>` : fallbackBlock}
      ${noteHtml}
      ${linesHtml}
      <details class="rc-raw-fold">
        <summary>查看技术原始字段（供实施与财务对账核查）</summary>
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

  function redirectToLogin(nextPath) {
    const raw =
      typeof nextPath === "string" && nextPath.startsWith("/") && !nextPath.startsWith("//")
        ? nextPath
        : typeof window !== "undefined" && window.location
          ? window.location.pathname + window.location.search
          : "/cockpit";
    if (
      typeof window !== "undefined" &&
      window.location &&
      typeof window.location.replace === "function"
    ) {
      window.location.replace(`/login?next=${encodeURIComponent(raw)}`);
      return true;
    }
    return false;
  }

  function redirectToSetup() {
    if (
      typeof window !== "undefined" &&
      window.location &&
      typeof window.location.replace === "function"
    ) {
      window.location.replace("/setup");
      return true;
    }
    return false;
  }

  const addDays = (iso, delta) => {
    const d = new Date(`${iso}T00:00:00Z`);
    if (Number.isNaN(d.getTime())) return iso;
    d.setUTCDate(d.getUTCDate() + delta);
    return d.toISOString().slice(0, 10);
  };
  global.SMBAPI = {
    addDays,
    escHtml,
    isDemoQuery,
    isDemoActive,
    setServerDemoMode,
    withDemo,
    buildSwitchUrl,
    redirectToLogin,
    redirectToSetup,
    get: (path, filterState, opts) => req("GET", `${path}${queryString(filterState)}`, undefined, undefined, opts),
    post: (path, body, extraHeaders, opts) => req("POST", path, body, extraHeaders, opts),
    put: (path, body, extraHeaders, opts) => req("PUT", path, body, extraHeaders, opts),
    patch: (path, body, extraHeaders, opts) => req("PATCH", path, body, extraHeaders, opts),
    del: (path, extraHeaders, opts) => req("DELETE", path, undefined, extraHeaders, opts),
    openDetailLink,
    cockpitBuild: COCKPIT_BUILD,
    handleStaleAssets,
  };
})(window);
