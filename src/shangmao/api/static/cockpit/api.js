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
      onShowModal(
        `原单明细 · ${payload.doc || ""}`,
        `<p class="pill p-b">${escHtml(payload.source || "")}</p><pre style="margin-top:10px">${escHtml(JSON.stringify(payload.detail, null, 2))}</pre>`
      );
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
