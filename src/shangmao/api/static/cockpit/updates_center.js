/* 商贸Bot 驾驶舱「📦 看板市场与热更新中心」前端控制器（V21-WO-08，零内联脚本） */
(function (global) {
  "use strict";

  const API = global.SMBAPI;
  const esc = (v) => (API && API.escHtml ? API.escHtml(v) : String(v == null ? "" : v));

  const STATUS_LABELS = {
    new: { txt: "官方上新", cls: "ok" },
    update_available: { txt: "有新版本", cls: "warn" },
    up_to_date: { txt: "已是最新", cls: "muted" },
    incompatible_app_version: { txt: "需先升级引擎", cls: "off" },
  };

  function roleLabels(roles) {
    const map = {
      boss: "老板",
      admin: "管理员",
      finance: "财务",
      ops: "运营",
      scm: "供应链",
      sales: "业务员",
    };
    return (roles || []).map((r) => map[r] || r).join(" / ") || "按组件自动推导";
  }

  function createUpdatesController() {
    let openDrawerFn = null;
    let onModulesChangedFn = null;
    let summary = null;
    let availablePacks = [];
    let packsError = null;
    let appUpdate = null;
    let appError = null;
    let activeTab = "market";
    let flash = null;
    let checking = false;

    function setWideDrawer(isWide) {
      const panel = document.querySelector("#ck-drawer .drawer-panel");
      if (panel) panel.classList.toggle("wide", Boolean(isWide));
    }

    function updateRedDot() {
      const dot = document.getElementById("updates-dot");
      if (!dot) return;
      const hasPackUp = availablePacks.some((p) => p.status === "update_available");
      const hasAppUp = Boolean(appUpdate && appUpdate.update_available);
      dot.classList.toggle("hidden", !(hasPackUp || hasAppUp));
    }

    async function loadSummary() {
      summary = await API.get("/api/admin/updates/summary");
      if (summary && summary.app_update) appUpdate = summary.app_update;
      updateRedDot();
    }

    async function triggerCheck() {
      checking = true;
      renderDrawer();
      try {
        const res = await API.post("/api/admin/updates/check", {
          source_id: "official",
          check_app: true,
          check_packs: true,
        });
        availablePacks = res.available_packs || [];
        packsError = res.packs_error || null;
        if (res.app_update) appUpdate = res.app_update;
        appError = res.app_error || null;
        await loadSummary();
        flash = {
          kind: packsError && appError ? "err" : "ok",
          text:
            packsError && appError
              ? `未能连上外网更新源（纯内网环境可直接在下方上传离线签名包）。`
              : `检查完成：发现 ${availablePacks.length} 个官方看板包。`,
        };
      } catch (err) {
        flash = { kind: "err", text: err && err.message ? err.message : String(err) };
      } finally {
        checking = false;
        updateRedDot();
        renderDrawer();
      }
    }

    function renderDrawer() {
      if (!openDrawerFn || !summary) return;
      setWideDrawer(true);

      const installedList = (summary.installed_packs || []).filter((p) => p.status === "installed");
      const flashHtml = flash
        ? `<div class="mb-banner ${flash.kind === "err" ? "mb-err" : "mb-ok"}">${esc(flash.text)}</div>`
        : "";

      const tabsHtml = `
        <div class="mb-tabs" role="tablist">
          <button type="button" class="mb-tab ${activeTab === "market" ? "on" : ""}" data-upd-tab="market">官方看板市场（${availablePacks.length}）</button>
          <button type="button" class="mb-tab ${activeTab === "installed" ? "on" : ""}" data-upd-tab="installed">已装看板与回滚（${installedList.length}）</button>
          <button type="button" class="mb-tab ${activeTab === "core" ? "on" : ""}" data-upd-tab="core">核心版本与更新源</button>
        </div>
      `;

      let bodyHtml = "";
      if (activeTab === "market") {
        const checkBtn = `<button type="button" class="btn-primary" id="upd-btn-check" ${checking ? "disabled" : ""}>${checking ? "正在联网检查…" : "🔍 检查官方看板更新"}</button>`;
        const errBox = packsError
          ? `<div class="mb-banner mb-err">在线源检测提示：${esc(packsError)}（内网环境可直接导入本地已签名 .smbpack.zip）</div>`
          : "";
        const cards = availablePacks
          .map((p) => {
            const st = STATUS_LABELS[p.status] || { txt: p.status, cls: "muted" };
            const salesNotice = (p.roles_preview || []).includes("sales")
              ? "含业务员视角（按管辖门店自动隔离）"
              : "仅管理岗可见（业务员数据库层不可见）";
            const actionBtn =
              p.status === "new"
                ? `<button type="button" class="btn-primary" data-upd-install="${esc(p.pack_id)}">免重启热安装 v${esc(p.available_version)}</button>`
                : p.status === "update_available"
                  ? `<button type="button" class="btn-primary" data-upd-install="${esc(p.pack_id)}">热更新 v${esc(p.installed_version)} → v${esc(p.available_version)}</button>`
                  : p.status === "incompatible_app_version"
                    ? `<span class="mb-hint">需核心版本 ≥ ${esc(p.min_app_version)}</span>`
                    : `<span class="adm-badge ok">已装最新 v${esc(p.available_version)}</span>`;
            return `
              <div class="mb-manage-row">
                <div class="adm-user-main">
                  <div class="adm-user-title">
                    <strong>${esc(p.title)}</strong>
                    <span class="adm-username">${esc(p.pack_id)} · v${esc(p.available_version)}</span>
                    <span class="adm-badge ${st.cls === "warn" ? "ok" : st.cls}">${esc(st.txt)}</span>
                  </div>
                  <div class="mb-hint">${esc(p.summary)}</div>
                  <div class="mb-hint">开放岗位：${esc(roleLabels(p.roles_preview))}（${esc(salesNotice)}）</div>
                  ${p.changelog ? `<div class="mb-hint">变更说明：${esc(p.changelog)}</div>` : ""}
                </div>
                <div class="mb-row-ctrl">${actionBtn}</div>
              </div>
            `;
          })
          .join("");
        bodyHtml = `
          <div class="mb-card">
            <div class="mb-card-hd">
              <div>
                <h4 class="mb-sec-hd">签名看板包免重启热更新</h4>
                <p class="mb-hint">每个官方看板包均需通过 Ed25519 数字签名 + SHA-256 + 6 道权限编译门禁，热安装后刷新即可使用，无需重启服务。</p>
              </div>
              ${checkBtn}
            </div>
          </div>
          ${errBox}
          <div class="mb-manage-list">${cards || '<p class="mb-hint">点击上方「检查官方看板更新」拉取最新签名看板包清单，或在下方导入离线签名包。</p>'}</div>
          <div class="mb-card">
            <h4 class="mb-sec-hd">纯内网离线热安装（导入已签名 .smbpack.zip）</h4>
            <div class="adm-pw-row">
              <input id="upd-local-file" type="file" accept=".zip,.smbpack.zip">
              <button type="button" class="btn-mini" id="upd-btn-upload">验签并热安装</button>
            </div>
          </div>
        `;
      } else if (activeTab === "installed") {
        const rows = (summary.installed_packs || [])
          .map((p) => {
            const active = p.status === "installed";
            const badge = active
              ? `<span class="adm-badge ok">运行中 v${esc(p.current_version)}</span>`
              : `<span class="adm-badge off">已下架</span>`;
            const canRollback = (p.revisions || []).filter((r) => r.action !== "uninstall").length >= 2;
            const revsHtml = (p.revisions || [])
              .slice(0, 5)
              .map(
                (rv) =>
                  `<div class="mb-rev-row"><span>#${esc(rv.revision_id)} · ${esc(rv.action)} · v${esc(rv.pack_version)} · ${esc(rv.change_note)}</span><span class="mb-hint">${esc(rv.actor_user_id)}</span></div>`,
              )
              .join("");
            return `
              <div class="mb-card">
                <div class="mb-card-hd">
                  <div>
                    <strong>${esc(p.title)}</strong>
                    <span class="adm-username">${esc(p.pack_id)}</span>
                    ${badge}
                  </div>
                  <div class="mb-row-ctrl">
                    ${active && canRollback ? `<button type="button" class="btn-mini" data-upd-rollback="${esc(p.pack_id)}">一键回滚上一版</button>` : ""}
                    ${active ? `<button type="button" class="btn-mini adm-danger" data-upd-uninstall="${esc(p.pack_id)}">下架看板包</button>` : ""}
                  </div>
                </div>
                <div class="mb-hint">${esc(p.summary)} · 签名公钥：<code>${esc(p.signer_key_id)}</code> · 包含 ${esc((p.installed_module_ids || []).length)} 个看板模块</div>
                <div>${revsHtml}</div>
              </div>
            `;
          })
          .join("");
        bodyHtml = rows || '<div class="mb-banner mb-info">当前尚未安装任何官方或企业签名看板包。</div>';
      } else {
        const src = summary.source || {};
        const appCard = appUpdate
          ? `
            <div class="mb-banner ${appUpdate.update_available ? "mb-info" : "mb-ok"}">
              ${
                appUpdate.update_available
                  ? `发现新核心版本 <strong>v${esc(appUpdate.latest_version)}</strong>（当前本机 v${esc(appUpdate.current_version)}）！变更：${esc(appUpdate.changelog || "详见发布说明")}<br>安全升级命令（升级前自动 pg_dump 备份数据库）：<code>uv run smb update apply</code>`
                  : `本机经销商AI参谋核心引擎 <strong>v${esc(appUpdate.current_version)}</strong> 已是最新签名版本（验签公钥：${esc(appUpdate.signer_key_id)}）。`
              }
            </div>
          `
          : `<div class="mb-banner mb-info">本机核心引擎版本：<strong>v${esc(summary.current_app_version)}</strong>。点击下方按钮检查签名发布版本。</div>`;
        const appErrBox = appError ? `<div class="mb-banner mb-err">核心版本检测提示：${esc(appError)}</div>` : "";
        bodyHtml = `
          <div class="mb-card">
            <div class="mb-card-hd">
              <h4 class="mb-sec-hd">经销商AI参谋核心引擎版本状态</h4>
              <button type="button" class="btn-mini" id="upd-btn-check-core" ${checking ? "disabled" : ""}>检测核心新版本</button>
            </div>
            ${appCard}
            ${appErrBox}
          </div>
          <form id="upd-source-form" class="mb-card">
            <h4 class="mb-sec-hd">官方/镜像看板更新源设置（仅允许 HTTPS）</h4>
            <label class="mb-field">主更新清单地址（默认 GitHub Releases）
              <input id="upd-src-url" type="url" value="${esc(src.manifest_url || "")}" required>
            </label>
            <label class="mb-field">可选国内加速镜像 / 对象存储桶地址（主源超时自动切换）
              <input id="upd-src-mirror" type="url" value="${esc(src.mirror_url || "")}" placeholder="例如 https://mirror.yourcompany.com/packs-manifest.json">
            </label>
            <label class="mb-field">可选企业私有签名源 Ed25519 公钥（key_id:base64，留空使用内置官方公钥）
              <input id="upd-src-pubkey" type="text" placeholder="留空则沿用官方公钥与 SMB_EXTRA_TRUSTED_PUBKEY">
            </label>
            <div class="mb-actions">
              <button type="submit" class="btn-primary">保存更新源配置</button>
            </div>
          </form>
        `;
      }

      openDrawerFn(
        "看板市场与热更新中心",
        `<div class="mb-root" id="upd-drawer-root">${flashHtml}${tabsHtml}${bodyHtml}</div>`,
      );
      bindEvents();
    }

    function bindEvents() {
      const root = document.getElementById("upd-drawer-root");
      if (!root) return;

      root.querySelectorAll("[data-upd-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
          activeTab = btn.getAttribute("data-upd-tab") || "market";
          flash = null;
          renderDrawer();
        });
      });

      const checkBtn = document.getElementById("upd-btn-check");
      if (checkBtn) checkBtn.addEventListener("click", triggerCheck);
      const coreBtn = document.getElementById("upd-btn-check-core");
      if (coreBtn) coreBtn.addEventListener("click", triggerCheck);

      root.querySelectorAll("[data-upd-install]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const pid = btn.getAttribute("data-upd-install");
          btn.disabled = true;
          btn.textContent = "验签并热生效中…";
          try {
            const res = await API.post("/api/admin/updates/packs/install", {
              pack_id: pid,
              source_id: "official",
            });
            flash = {
              kind: "ok",
              text: `已免重启完成 ${res.result.title} v${res.result.version}（新增/更新 ${res.result.module_slugs.length} 个看板，菜单已立即生效）！`,
            };
            await loadSummary();
            if (typeof onModulesChangedFn === "function") await onModulesChangedFn();
            activeTab = "installed";
            renderDrawer();
          } catch (err) {
            flash = { kind: "err", text: err && err.message ? err.message : String(err) };
            renderDrawer();
          }
        });
      });

      const uploadBtn = document.getElementById("upd-btn-upload");
      if (uploadBtn) {
        uploadBtn.addEventListener("click", async () => {
          const fileInput = document.getElementById("upd-local-file");
          const file = fileInput && fileInput.files && fileInput.files[0];
          if (!file) {
            flash = { kind: "err", text: "请先选择一个已签名的 .smbpack.zip 文件。" };
            renderDrawer();
            return;
          }
          uploadBtn.disabled = true;
          uploadBtn.textContent = "验签中…";
          try {
            const buf = await file.arrayBuffer();
            const bytes = new Uint8Array(buf);
            let bin = "";
            for (let i = 0; i < bytes.length; i += 1) bin += String.fromCharCode(bytes[i]);
            const b64 = btoa(bin);
            const res = await API.post("/api/admin/updates/packs/install-local", {
              pack_b64: b64,
              source_id: "offline_upload",
            });
            flash = {
              kind: "ok",
              text: `离线包 ${res.result.title} v${res.result.version} 已通过 Ed25519 验签并免重启生效！`,
            };
            await loadSummary();
            if (typeof onModulesChangedFn === "function") await onModulesChangedFn();
            activeTab = "installed";
            renderDrawer();
          } catch (err) {
            flash = { kind: "err", text: err && err.message ? err.message : String(err) };
            renderDrawer();
          }
        });
      }

      root.querySelectorAll("[data-upd-rollback]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const pid = btn.getAttribute("data-upd-rollback");
          try {
            const res = await API.post(`/api/admin/updates/packs/${encodeURIComponent(pid)}/rollback`, {});
            flash = { kind: "ok", text: `已将 ${pid} 原子回滚至 v${res.result.version}，无需重启立即生效。` };
            await loadSummary();
            if (typeof onModulesChangedFn === "function") await onModulesChangedFn();
            renderDrawer();
          } catch (err) {
            flash = { kind: "err", text: err && err.message ? err.message : String(err) };
            renderDrawer();
          }
        });
      });

      root.querySelectorAll("[data-upd-uninstall]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const pid = btn.getAttribute("data-upd-uninstall");
          try {
            await API.post(`/api/admin/updates/packs/${encodeURIComponent(pid)}/uninstall`, {});
            flash = { kind: "ok", text: `已下架看板包 ${pid}，其看板模块已从菜单归档。` };
            await loadSummary();
            if (typeof onModulesChangedFn === "function") await onModulesChangedFn();
            renderDrawer();
          } catch (err) {
            flash = { kind: "err", text: err && err.message ? err.message : String(err) };
            renderDrawer();
          }
        });
      });

      const srcForm = document.getElementById("upd-source-form");
      if (srcForm) {
        srcForm.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          const mUrl = (document.getElementById("upd-src-url").value || "").trim();
          const mirUrl = (document.getElementById("upd-src-mirror").value || "").trim();
          const pubVal = (document.getElementById("upd-src-pubkey").value || "").trim();
          try {
            await API.put("/api/admin/updates/source", {
              source_id: "official",
              name: "经销商AI参谋官方看板源",
              manifest_url: mUrl,
              mirror_url: mirUrl,
              public_key_b64: pubVal || null,
            });
            flash = { kind: "ok", text: "已保存看板更新源配置。" };
            await loadSummary();
            renderDrawer();
          } catch (err) {
            flash = { kind: "err", text: err && err.message ? err.message : String(err) };
            renderDrawer();
          }
        });
      }
    }

    async function initHeader(openDrawer, onModulesChanged) {
      openDrawerFn = openDrawer;
      onModulesChangedFn = onModulesChanged;
      const btn = document.getElementById("btn-updates-center");
      if (!btn) return;
      try {
        const me = await API.get("/api/auth/me");
        if (!me || !me.can_manage_users) return;
      } catch (_err) {
        return;
      }
      btn.classList.remove("hidden");
      btn.addEventListener("click", async () => {
        activeTab = "market";
        flash = null;
        try {
          await loadSummary();
          renderDrawer();
        } catch (err) {
          openDrawerFn("看板市场与热更新中心", `<div class="mb-banner mb-err">${esc(err.message)}</div>`);
        }
      });
    }

    return { initHeader };
  }

  global.SMBUpdatesCenter = createUpdatesController();
})(window);
