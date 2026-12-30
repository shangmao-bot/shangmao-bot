/* 商贸Bot 驾驶舱「权限与账号管理」及个人改密/登出控制器（V21-WO-05，零内联脚本） */
(function (global) {
  "use strict";

  const API = global.SMBAPI;

  const ROLE_DESCS = {
    boss: "老板：全公司经营看板 + 毛利/费用财务 + 员工账号与权限管理",
    admin: "管理员：全公司数据 + 员工账号、安全日志与系统设置",
    finance: "财务：全公司经营 + 毛利/应收/费用/返利 + 规则与账目确认",
    ops: "运营：全公司销售/商品/门店/人效分析（不可见成本与财务账）",
    scm: "供应链：库存/采购/仓配/盘点分析（不可见毛利与财务账）",
    sales: "业务员：仅能查看本人管辖门店的销售与动销，数据库层硬屏蔽进价与成本",
  };

  const EVENT_LABELS = {
    setup_admin: "首次初始化管理员",
    login_success: "登录成功",
    login_failed: "登录失败（密码或状态异常）",
    login_failed_unlocked: "已解锁的登录失败计数",
    login_locked: "触发防爆破锁定（429）",
    login_unlocked: "管理员解除防爆破锁定",
    logout: "主动退出登录",
    password_changed: "自助修改密码",
    user_created: "新建员工账号",
    user_updated: "修改岗位/片区/启停",
    password_reset: "管理员重置密码",
    sessions_revoked: "强制下线全部会话",
    api_token_created: "签发只读 API 令牌",
    api_token_revoked: "吊销只读 API 令牌",
    qr_issued: "签发手机扫码授权码",
    qr_redeemed: "手机扫码核销登录",
    qr_revoked: "撤销手机扫码授权码",
    remote_access_updated: "更新外网 HTTPS 域名配置",
  };

  const esc = (v) => (API && API.escHtml ? API.escHtml(v) : String(v == null ? "" : v));

  function genStrongPassword() {
    const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789";
    const arr = new Uint8Array(14);
    if (global.crypto && global.crypto.getRandomValues) {
      global.crypto.getRandomValues(arr);
    } else {
      for (let i = 0; i < arr.length; i += 1) arr[i] = Math.floor(Math.random() * 256);
    }
    let out = "Sm9";
    for (let i = 0; i < arr.length; i += 1) out += chars[arr[i] % chars.length];
    return out;
  }

  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v == null || v === false) return;
      if (k === "class") el.className = String(v);
      else if (k === "text") el.textContent = String(v);
      else el.setAttribute(k, v === true ? "" : String(v));
    });
    children.flat(2).forEach((c) => {
      if (c == null || c === false) return;
      el.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return el;
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString("zh-CN", { hour12: false });
    } catch (_e) {
      return String(iso);
    }
  }

  function createController() {
    let me = null;
    let openDrawerFn = null;
    let activeSubTab = "users";
    let usersCache = [];
    let rolesCache = [];
    let repsCache = [];
    let logsCache = [];
    let remoteCache = null;
    let remoteCheckResult = null;
    let webhooksCache = null;
    let flashMsg = null;

    function setWideDrawer(isWide) {
      const panel = document.querySelector("#ck-drawer .drawer-panel");
      if (panel) panel.classList.toggle("wide", Boolean(isWide));
    }

    function showFlash(kind, text) {
      flashMsg = { kind, text };
    }

    async function loadAdminData() {
      const [uData, lData, rData, wData] = await Promise.all([
        API.get("/api/admin/users"),
        API.get("/api/admin/audit-logs", { limit: 50 }),
        API.get("/api/admin/remote-access"),
        API.get("/api/admin/webhooks").catch(() => null),
      ]);
      usersCache = uData.users || [];
      rolesCache = uData.roles || [];
      repsCache = uData.sales_rep_candidates || [];
      logsCache = lData.logs || [];
      remoteCache = rData || null;
      webhooksCache = wData || null;
    }

    function renderDrawer() {
      if (!openDrawerFn) return;
      setWideDrawer(true);

      const banner = flashMsg
        ? `<div class="mb-banner ${flashMsg.kind === "err" ? "mb-err" : "mb-ok"}">${esc(flashMsg.text)}</div>`
        : "";

      const whCount = (webhooksCache && webhooksCache.subscriptions ? webhooksCache.subscriptions.length : 0);
      const tabsHtml = `
        <div class="mb-tabs" role="tablist">
          <button type="button" class="mb-tab ${activeSubTab === "users" ? "on" : ""}" data-adm-tab="users">员工账号（${usersCache.length}）</button>
          <button type="button" class="mb-tab ${activeSubTab === "create" ? "on" : ""}" data-adm-tab="create">+ 新建员工</button>
          <button type="button" class="mb-tab ${activeSubTab === "webhooks" ? "on" : ""}" data-adm-tab="webhooks">📢 群早晚报（${whCount}）</button>
          <button type="button" class="mb-tab ${activeSubTab === "remote" ? "on" : ""}" data-adm-tab="remote">外网与扫码设置</button>
          <button type="button" class="mb-tab ${activeSubTab === "logs" ? "on" : ""}" data-adm-tab="logs">安全审计日志</button>
        </div>
      `;

      let bodyHtml = "";
      if (activeSubTab === "users") {
        const rows = usersCache
          .map((u) => {
            const roleDesc = ROLE_DESCS[u.role] || u.role_label || u.role;
            const statusBadge = u.is_active
              ? '<span class="adm-badge ok">启用</span>'
              : '<span class="adm-badge off">已停用</span>';
            const repTag = u.sales_rep_id
              ? `<span class="mb-section-tag">绑定业务员：${esc(u.sales_rep_id)}</span>`
              : "";
            return `
              <div class="mb-manage-row adm-user-row" data-user-pk="${esc(u.user_pk)}">
                <div class="adm-user-main">
                  <div class="adm-user-title">
                    <strong>${esc(u.display_name)}</strong>
                    <span class="adm-username">@${esc(u.username)}</span>
                    ${statusBadge}
                    ${repTag}
                  </div>
                  <div class="mb-hint">${esc(roleDesc)}</div>
                  <div class="mb-hint">最近登录：${esc(fmtTime(u.last_login_at))} · 创建人：${esc(u.created_by)}</div>
                </div>
                <div class="mb-row-ctrl adm-user-ops">
                  <button type="button" class="btn-mini" data-adm-edit="${esc(u.user_pk)}">改岗位/片区</button>
                  <button type="button" class="btn-mini" data-adm-reset="${esc(u.user_pk)}">重置密码</button>
                  <button type="button" class="btn-mini" data-adm-kick="${esc(u.user_pk)}">强制下线</button>
                  <button type="button" class="btn-mini" data-adm-token="${esc(u.user_pk)}">只读令牌</button>
                  <button type="button" class="btn-mini ${u.is_active ? "adm-danger" : ""}" data-adm-toggle="${esc(u.user_pk)}" data-next-active="${u.is_active ? "0" : "1"}">${u.is_active ? "停用" : "重新启用"}</button>
                </div>
              </div>
            `;
          })
          .join("");
        bodyHtml = `
          <div class="mb-banner mb-info">
            每个岗位对应严格的数据库层权限隔离：业务员仅看自己管辖门店且彻底不可见进价与毛利；停用离职员工或改岗位后，其所有手机与电脑会话将秒级踢下线。
          </div>
          <div id="adm-action-box"></div>
          <div class="mb-manage-list">${rows || '<p class="mb-hint">暂无员工账号</p>'}</div>
        `;
      } else if (activeSubTab === "create") {
        const roleOpts = (rolesCache.length
          ? rolesCache
          : Object.keys(ROLE_DESCS).map((id) => ({ id, label: ROLE_DESCS[id] })))
          .map((r) => `<option value="${esc(r.id)}">${esc(r.label)}</option>`)
          .join("");
        const repDataList = repsCache
          .map((rep) => `<option value="${esc(rep)}"></option>`)
          .join("");
        bodyHtml = `
          <form id="adm-create-form" class="mb-card">
            <h4 class="mb-sec-hd">新建员工账号</h4>
            <div class="mb-form-grid">
              <label class="mb-field">登录账号（英文/数字，如 fin_chen）
                <input id="adm-c-user" type="text" required placeholder="2～64 位小写字母/数字">
              </label>
              <label class="mb-field">员工姓名
                <input id="adm-c-name" type="text" required placeholder="例如 陈会计">
              </label>
              <label class="mb-field mb-span-2">分配岗位
                <select id="adm-c-role">${roleOpts}</select>
              </label>
              <div id="adm-c-role-desc" class="mb-banner mb-info mb-span-2">${esc(ROLE_DESCS.boss)}</div>
              <label class="mb-field mb-span-2">绑定 ERP 业务员姓名（仅业务员岗位需要，对应门店归属表）
                <input id="adm-c-rep" type="text" list="adm-rep-datalist" placeholder="例如 张三（非业务员可留空）">
                <datalist id="adm-rep-datalist">${repDataList}</datalist>
              </label>
              <label class="mb-field mb-span-2">初始密码（≥10 位且包含字母与数字）
                <div class="adm-pw-row">
                  <input id="adm-c-pw" type="text" required placeholder="可点击右侧随机生成强密码">
                  <button id="adm-c-genpw" type="button" class="btn-mini">随机生成</button>
                </div>
              </label>
            </div>
            <div class="mb-actions">
              <button type="submit" class="btn-primary">确认创建员工账号</button>
            </div>
          </form>
        `;
      } else if (activeSubTab === "remote") {
        const rc = remoteCache || { public_base_url: "", source: "unset", lan_urls: [], security_tips: [] };
        const lanHtml = (rc.lan_urls || []).length
          ? (rc.lan_urls || []).map((u) => `<code>${esc(u)}</code>`).join(" · ")
          : "未检测到本机局域网地址";
        const tipsHtml = (rc.security_tips || [])
          .map((t) => `<li>${esc(t)}</li>`)
          .join("");
        const checkHtml = remoteCheckResult
          ? `<div class="mb-banner ${remoteCheckResult.ok ? "mb-ok" : "mb-err"}">${esc(remoteCheckResult.message)}${
              (remoteCheckResult.warnings || []).length
                ? `<div class="mb-hint" style="margin-top:4px">${esc(remoteCheckResult.warnings.join("；"))}</div>`
                : ""
            }</div>`
          : "";
        bodyHtml = `
          <form id="adm-remote-form" class="mb-card">
            <h4 class="mb-sec-hd">出门在外手机看看板（外网加密网址设置）</h4>
            <p class="mb-hint" style="margin-bottom:8px;">不会配外网通道没关系：在右上角「手机扫码」→「出门在外手机看」点一下复制按钮发给你的 AI 助手，它会自动帮你开通免费安全通道并给你一个以 <code>https://</code> 开头的专属网址，把网址贴进下面保存即可。</p>
            <label class="mb-field">外网专属安全网址（必须以 https:// 开头；留空并保存可关闭外网入口）
              <input id="adm-remote-url" type="url" value="${esc(rc.public_base_url || "")}" placeholder="例如 https://你的专属外网地址">
            </label>
            <div class="mb-hint">当前生效状态：${rc.source === "env" ? "已通过系统环境变量配置" : rc.source === "saved" ? "已保存生效" : "尚未开通"}</div>
            <div class="mb-hint">公司 Wi-Fi 扫码状态：${rc.lan_enabled === false ? "仅限本台电脑（未开启局域网模式）" : "已开启局域网模式"} · 内网地址：${lanHtml}</div>
            ${checkHtml}
            <div class="mb-actions">
              <button type="submit" class="btn-primary">保存外网网址</button>
              <button type="button" class="btn-mini" id="adm-remote-check">测试手机能否连上</button>
            </div>
          </form>
          <div class="mb-card">
            <h4 class="mb-sec-hd">安全放心说明</h4>
            <ul class="wb-steps">${tipsHtml}</ul>
          </div>
        `;
      } else if (activeSubTab === "logs") {
        const logRows = logsCache
          .map((lg) => {
            const evLabel = EVENT_LABELS[lg.event_type] || lg.event_type;
            const badge = lg.success
              ? '<span class="adm-badge ok">成功</span>'
              : '<span class="adm-badge off">拦截/失败</span>';
            return `
              <div class="mb-rev-row">
                <div>
                  ${badge}
                  <strong>${esc(evLabel)}</strong>
                  <span>账号：${esc(lg.username || "—")}</span>
                  <span class="mb-hint">来源 IP：${esc(lg.client_ip || "—")}</span>
                </div>
                <span class="mb-hint">${esc(fmtTime(lg.created_at))}</span>
              </div>
            `;
          })
          .join("");
        bodyHtml = `
          <div class="mb-card">
            <div class="mb-card-hd">
              <h4 class="mb-sec-hd">最近 50 条登录与安全审计日志</h4>
              <button id="adm-refresh-logs" type="button" class="btn-mini">刷新</button>
            </div>
            <div>${logRows || '<p class="mb-hint">暂无审计日志</p>'}</div>
          </div>
        `;
      } else if (activeSubTab === "webhooks") {
        const subs = (webhooksCache && webhooksCache.subscriptions) || [];
        const wLogs = (webhooksCache && webhooksCache.logs) || [];
        const defBase = (webhooksCache && webhooksCache.default_cockpit_base_url) || "http://127.0.0.1:8000";
        const subRows = subs
          .map((s) => {
            const stBadge = s.is_enabled
              ? '<span class="adm-badge ok">启用</span>'
              : '<span class="adm-badge off">已暂停</span>';
            const audBadge =
              s.audience_level === "executive"
                ? '<span class="mb-section-tag">高管群（含毛利安全带）</span>'
                : '<span class="mb-section-tag">业务群（零成本毛利）</span>';
            return `
              <div class="mb-manage-row">
                <div class="adm-user-main">
                  <div class="adm-user-title">
                    <strong>${esc(s.name)}</strong>
                    <span class="adm-username">${esc(s.channel_label)}</span>
                    ${stBadge}
                    ${audBadge}
                  </div>
                  <div class="mb-hint">地址：${esc(s.webhook_url_masked)} ${s.has_sign_secret ? "· 已配加签密钥" : ""}</div>
                  <div class="mb-hint">推送节奏：${esc(s.schedule_kind)}（早 ${esc(s.morning_time)} / 晚 ${esc(s.evening_time)}）</div>
                </div>
                <div class="mb-row-ctrl">
                  <button type="button" class="btn-mini" data-wh-test="${esc(s.subscription_id)}">发送一条测试日报</button>
                  <button type="button" class="btn-mini" data-wh-toggle="${esc(s.subscription_id)}" data-next-en="${s.is_enabled ? "0" : "1"}">${s.is_enabled ? "暂停" : "启用"}</button>
                  <button type="button" class="btn-mini adm-danger" data-wh-del="${esc(s.subscription_id)}">删除</button>
                </div>
              </div>
            `;
          })
          .join("");
        const logList = wLogs
          .slice(0, 15)
          .map((l) => {
            const stCls = l.status === "sent" ? "ok" : "off";
            return `
              <div class="adm-log-row">
                <span class="adm-badge ${stCls}">${esc(l.status)}</span>
                <strong>${esc(l.subscription_name || "#" + l.subscription_id)}</strong>
                <span class="mb-hint">${esc(l.report_kind)} · 尝试 ${esc(l.attempts)} 次 · ${esc(fmtTime(l.created_at))} ${l.error_message ? "· " + esc(l.error_message) : ""}</span>
              </div>
            `;
          })
          .join("");
        bodyHtml = `
          <div class="mb-banner mb-info">
            零公网门槛：在企微/飞书/钉钉群里新建自定义机器人并粘贴 HTTPS Webhook 即可定时收早晚报。
            安全红线：仅放行三平台官方 HTTPS 域名；「业务团队群」发前自动二次扫雷，确保 0 成本毛利泄露。
          </div>
          <form id="adm-wh-form" class="mb-card" style="margin-bottom:12px;">
            <div class="mb-card-hd"><h4 class="mb-sec-hd">新增群机器人早晚报订阅</h4></div>
            <label class="mb-field">群名称
              <input id="wh-name" type="text" placeholder="如：老板经营早晚报群" maxlength="80" required>
            </label>
            <label class="mb-field">平台渠道
              <select id="wh-channel">
                <option value="wecom_webhook">企业微信群机器人（qyapi.weixin.qq.com）</option>
                <option value="feishu_webhook">飞书群机器人（open.feishu.cn / open.larksuite.com）</option>
                <option value="dingtalk_webhook">钉钉群机器人（oapi.dingtalk.com）</option>
              </select>
            </label>
            <label class="mb-field">群机器人 Webhook 地址（必须为官方 HTTPS）
              <input id="wh-url" type="url" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..." required>
            </label>
            <label class="mb-field">可选加签密钥（飞书/钉钉开启签名校验时填写，企微留空）
              <input id="wh-secret" type="password" placeholder="选填，保存后隐藏明文">
            </label>
            <label class="mb-field">推送分组权限
              <select id="wh-audience">
                <option value="executive">老板与高管群（含毛利与资金安全带）</option>
                <option value="sales_team">业务团队群（严禁任何成本与毛利）</option>
              </select>
            </label>
            <label class="mb-field">推送节奏
              <select id="wh-schedule">
                <option value="both" selected>早晚报都推</option>
                <option value="morning">仅推早报</option>
                <option value="evening">仅推晚报</option>
                <option value="manual">仅手动测试</option>
              </select>
            </label>
            <label class="mb-field">卡片跳转看板地址（可填外网 HTTPS 或局域网地址）
              <input id="wh-base-url" type="url" value="${esc(defBase)}">
            </label>
            <div class="mb-actions">
              <button type="submit" class="btn-primary">保存群机器人</button>
            </div>
          </form>
          <div class="mb-card" style="margin-bottom:12px;">
            <div class="mb-card-hd"><h4 class="mb-sec-hd">已配置的群机器人（${subs.length}）</h4></div>
            <div class="mb-manage-list">${subRows || '<p class="mb-hint">暂未配置群机器人</p>'}</div>
          </div>
          <div class="mb-card">
            <div class="mb-card-hd"><h4 class="mb-sec-hd">最近推送与拦截记录</h4></div>
            <div>${logList || '<p class="mb-hint">暂无推送记录</p>'}</div>
          </div>
        `;
      }

      openDrawerFn(
        "权限与员工账号管理",
        `<div class="mb-root" id="adm-panel-root">${banner}${tabsHtml}${bodyHtml}</div>`,
      );
      bindDrawerEvents();
    }

    function openInlineActionBox(node, onBind) {
      const box = document.getElementById("adm-action-box");
      if (!box) return;
      box.replaceChildren(node);
      if (typeof onBind === "function") onBind(box);
    }

    function bindDrawerEvents() {
      const root = document.getElementById("adm-panel-root");
      if (!root) return;

      root.querySelectorAll("[data-adm-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
          activeSubTab = btn.getAttribute("data-adm-tab") || "users";
          flashMsg = null;
          renderDrawer();
        });
      });

      const refreshBtn = document.getElementById("adm-refresh-logs");
      if (refreshBtn) {
        refreshBtn.addEventListener("click", async () => {
          await loadAdminData();
          renderDrawer();
        });
      }

      const whForm = document.getElementById("adm-wh-form");
      if (whForm) {
        whForm.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          try {
            await API.post("/api/admin/webhooks", {
              name: (document.getElementById("wh-name").value || "").trim(),
              channel: document.getElementById("wh-channel").value,
              webhook_url: (document.getElementById("wh-url").value || "").trim(),
              sign_secret: (document.getElementById("wh-secret").value || "").trim(),
              audience_level: document.getElementById("wh-audience").value,
              schedule_kind: document.getElementById("wh-schedule").value,
              cockpit_base_url: (document.getElementById("wh-base-url").value || "").trim(),
            });
            showFlash("ok", "群机器人订阅已保存，可点击「发送一条测试日报」立即验通。");
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      }

      root.querySelectorAll("[data-wh-test]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const sid = btn.getAttribute("data-wh-test");
          if (!sid) return;
          btn.disabled = true;
          btn.textContent = "发送中…";
          try {
            const res = await API.post(`/api/admin/webhooks/${encodeURIComponent(sid)}/test`, {});
            const out = res.outcome || {};
            if (res.ok) {
              showFlash("ok", `测试日报已送达（尝试 ${out.attempts || 1} 次）。`);
            } else {
              showFlash("err", `测试日报未送达（${out.status || "failed"}）：${out.error_message || ""}`);
            }
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      });

      root.querySelectorAll("[data-wh-toggle]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const sid = btn.getAttribute("data-wh-toggle");
          const nextEn = btn.getAttribute("data-next-en") === "1";
          if (!sid) return;
          try {
            await API.patch(`/api/admin/webhooks/${encodeURIComponent(sid)}`, { is_enabled: nextEn });
            showFlash("ok", nextEn ? "已重新启用该群推送。" : "已暂停该群定时推送。");
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      });

      root.querySelectorAll("[data-wh-del]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const sid = btn.getAttribute("data-wh-del");
          if (!sid) return;
          try {
            await API.del(`/api/admin/webhooks/${encodeURIComponent(sid)}`);
            showFlash("ok", "已删除该群机器人订阅。");
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      });

      const remoteForm = document.getElementById("adm-remote-form");
      if (remoteForm) {
        remoteForm.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          const urlVal = (document.getElementById("adm-remote-url").value || "").trim();
          try {
            await API.put("/api/admin/remote-access", { public_base_url: urlVal });
            remoteCheckResult = null;
            showFlash("ok", urlVal ? `已保存外网 HTTPS 入口：${urlVal}` : "已清空外网 HTTPS 入口配置。");
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      }

      const remoteCheckBtn = document.getElementById("adm-remote-check");
      if (remoteCheckBtn) {
        remoteCheckBtn.addEventListener("click", async () => {
          const urlVal = (document.getElementById("adm-remote-url").value || "").trim();
          remoteCheckBtn.disabled = true;
          remoteCheckBtn.textContent = "检测中…";
          try {
            remoteCheckResult = await API.post("/api/admin/remote-access/check", {
              public_base_url: urlVal,
            });
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      }

      const roleSelect = document.getElementById("adm-c-role");
      const roleDescEl = document.getElementById("adm-c-role-desc");
      if (roleSelect && roleDescEl) {
        roleSelect.addEventListener("change", () => {
          roleDescEl.textContent = ROLE_DESCS[roleSelect.value] || "";
        });
      }

      const genBtn = document.getElementById("adm-c-genpw");
      if (genBtn) {
        genBtn.addEventListener("click", () => {
          const inp = document.getElementById("adm-c-pw");
          if (inp) inp.value = genStrongPassword();
        });
      }

      const createForm = document.getElementById("adm-create-form");
      if (createForm) {
        createForm.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          const username = (document.getElementById("adm-c-user").value || "").trim();
          const display_name = (document.getElementById("adm-c-name").value || "").trim();
          const role = document.getElementById("adm-c-role").value;
          const sales_rep_id = (document.getElementById("adm-c-rep").value || "").trim() || null;
          const password = document.getElementById("adm-c-pw").value || "";
          try {
            await API.post("/api/admin/users", {
              username,
              display_name,
              role,
              sales_rep_id,
              password,
            });
            showFlash("ok", `已创建账号 @${username}（${display_name}），请把初始密码安全告知该员工。`);
            activeSubTab = "users";
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      }

      root.querySelectorAll("[data-adm-edit]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const pk = Number(btn.getAttribute("data-adm-edit"));
          const user = usersCache.find((u) => Number(u.user_pk) === pk);
          if (!user) return;
          const opts = Object.keys(ROLE_DESCS).map((r) =>
            h("option", { value: r, selected: r === user.role }, ROLE_DESCS[r]),
          );
          const repList = repsCache.map((rep) => h("option", { value: rep }));
          openInlineActionBox(
            h(
              "form",
              { id: "adm-edit-form", class: "mb-card" },
              h(
                "div",
                { class: "mb-card-hd" },
                h("h4", { class: "mb-sec-hd", text: `修改账号 @${user.username}` }),
                h("button", { type: "button", class: "btn-mini", id: "adm-box-cancel" }, "取消"),
              ),
              h(
                "div",
                { class: "mb-form-grid" },
                h(
                  "label",
                  { class: "mb-field" },
                  "员工姓名",
                  h("input", { id: "adm-e-name", type: "text", value: user.display_name, required: true }),
                ),
                h(
                  "label",
                  { class: "mb-field" },
                  "绑定业务员（业务员岗位填写，留空清除）",
                  h("input", { id: "adm-e-rep", type: "text", list: "adm-e-reps", value: user.sales_rep_id || "" }),
                  h("datalist", { id: "adm-e-reps" }, repList),
                ),
                h("label", { class: "mb-field mb-span-2" }, "岗位权限", h("select", { id: "adm-e-role" }, opts)),
              ),
              h("div", { class: "mb-actions" }, h("button", { type: "submit", class: "btn-primary" }, "保存修改（岗位变动将自动重登）")),
            ),
            (box) => {
              const cancel = box.querySelector("#adm-box-cancel");
              if (cancel) cancel.addEventListener("click", () => { box.replaceChildren(); });
              const form = box.querySelector("#adm-edit-form");
              if (form) {
                form.addEventListener("submit", async (ev) => {
                  ev.preventDefault();
                  try {
                    await API.patch(`/api/admin/users/${pk}`, {
                      display_name: (box.querySelector("#adm-e-name").value || "").trim(),
                      role: box.querySelector("#adm-e-role").value,
                      sales_rep_id: (box.querySelector("#adm-e-rep").value || "").trim() || null,
                    });
                    showFlash("ok", `已更新账号 @${user.username} 的岗位与绑定片区。`);
                    await loadAdminData();
                    renderDrawer();
                  } catch (err) {
                    showFlash("err", err && err.message ? err.message : String(err));
                    renderDrawer();
                  }
                });
              }
            },
          );
        });
      });

      root.querySelectorAll("[data-adm-reset]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const pk = Number(btn.getAttribute("data-adm-reset"));
          const user = usersCache.find((u) => Number(u.user_pk) === pk);
          if (!user) return;
          openInlineActionBox(
            h(
              "form",
              { id: "adm-reset-form", class: "mb-card" },
              h(
                "div",
                { class: "mb-card-hd" },
                h("h4", { class: "mb-sec-hd", text: `重置 @${user.username} 密码（旧会话将立即失效）` }),
                h("button", { type: "button", class: "btn-mini", id: "adm-box-cancel" }, "取消"),
              ),
              h(
                "div",
                { class: "adm-pw-row" },
                h("input", { id: "adm-r-pw", type: "text", required: true, value: genStrongPassword() }),
                h("button", { type: "button", class: "btn-mini", id: "adm-r-gen" }, "换一个"),
                h("button", { type: "submit", class: "btn-primary" }, "确认重置"),
              ),
            ),
            (box) => {
              const cancel = box.querySelector("#adm-box-cancel");
              if (cancel) cancel.addEventListener("click", () => { box.replaceChildren(); });
              const gen = box.querySelector("#adm-r-gen");
              if (gen) gen.addEventListener("click", () => { box.querySelector("#adm-r-pw").value = genStrongPassword(); });
              const form = box.querySelector("#adm-reset-form");
              if (form) {
                form.addEventListener("submit", async (ev) => {
                  ev.preventDefault();
                  const pw = box.querySelector("#adm-r-pw").value || "";
                  try {
                    const res = await API.post(`/api/admin/users/${pk}/reset-password`, { new_password: pw });
                    showFlash("ok", `已重置 @${user.username} 的密码，并强制下线 ${res.revoked_sessions} 个旧会话。`);
                    await loadAdminData();
                    renderDrawer();
                  } catch (err) {
                    showFlash("err", err && err.message ? err.message : String(err));
                    renderDrawer();
                  }
                });
              }
            },
          );
        });
      });

      root.querySelectorAll("[data-adm-kick]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const pk = Number(btn.getAttribute("data-adm-kick"));
          const user = usersCache.find((u) => Number(u.user_pk) === pk);
          if (!user) return;
          try {
            const res = await API.post(`/api/admin/users/${pk}/revoke-sessions`, {});
            showFlash("ok", `已强制下线 @${user.username} 的 ${res.revoked_sessions} 个活跃会话/令牌。`);
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      });

      root.querySelectorAll("[data-adm-token]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const pk = Number(btn.getAttribute("data-adm-token"));
          const user = usersCache.find((u) => Number(u.user_pk) === pk);
          if (!user) return;
          try {
            const res = await API.post(`/api/admin/users/${pk}/api-tokens`, {
              label: "workbuddy_mcp",
              ttl_days: 90,
            });
            openInlineActionBox(
              h(
                "div",
                { class: "mb-card" },
                h(
                  "div",
                  { class: "mb-card-hd" },
                  h("h4", { class: "mb-sec-hd", text: `已为 @${user.username} 签发只读 API 令牌（仅展示这一次）` }),
                  h("button", { type: "button", class: "btn-mini", id: "adm-box-cancel" }, "关闭"),
                ),
                h("p", { class: "mb-hint", text: "该令牌严格按该账号岗位权限只读查数，禁止写操作，可用于 WorkBuddy MCP 接入：" }),
                h("pre", { text: res.token }),
              ),
              (box) => {
                const cancel = box.querySelector("#adm-box-cancel");
                if (cancel) cancel.addEventListener("click", () => { box.replaceChildren(); });
              },
            );
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      });

      root.querySelectorAll("[data-adm-toggle]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const pk = Number(btn.getAttribute("data-adm-toggle"));
          const nextActive = btn.getAttribute("data-next-active") === "1";
          const user = usersCache.find((u) => Number(u.user_pk) === pk);
          if (!user) return;
          try {
            await API.patch(`/api/admin/users/${pk}`, { is_active: nextActive });
            showFlash(
              "ok",
              nextActive
                ? `已重新启用账号 @${user.username}。`
                : `已停用账号 @${user.username}，其所有在线会话已立即失效。`,
            );
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
            renderDrawer();
          }
        });
      });
    }

    function openChangePasswordDrawer(isForced) {
      if (!openDrawerFn) return;
      setWideDrawer(false);
      const forcedBanner =
        isForced === true
          ? "出于安全要求，管理员为您设置了初始密码或重置密码，请先修改为本人专属新密码后再日常使用。"
          : "修改密码后，您在其他手机或电脑上的旧登录会话将自动作废。";
      openDrawerFn(
        isForced === true ? "首次登录安全改密" : "修改我的登录密码",
        `
        <div class="mb-root">
          <div id="self-pw-msg" class="mb-banner ${isForced === true ? "mb-warn" : "mb-info"}">${forcedBanner}</div>
          <form id="self-pw-form" class="mb-card">
            <label class="mb-field">当前密码
              <input id="self-cur-pw" type="password" autocomplete="current-password" required>
            </label>
            <label class="mb-field">新密码（≥10 位且包含字母和数字）
              <input id="self-new-pw" type="password" autocomplete="new-password" required>
            </label>
            <label class="mb-field">确认新密码
              <input id="self-new-pw2" type="password" autocomplete="new-password" required>
            </label>
            <div class="mb-actions">
              <button type="submit" class="btn-primary">确认修改密码</button>
            </div>
          </form>
        </div>
        `,
      );
      const form = document.getElementById("self-pw-form");
      const msgEl = document.getElementById("self-pw-msg");
      if (form) {
        form.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          const cur = document.getElementById("self-cur-pw").value || "";
          const nw = document.getElementById("self-new-pw").value || "";
          const nw2 = document.getElementById("self-new-pw2").value || "";
          if (nw !== nw2) {
            msgEl.className = "mb-banner mb-err";
            msgEl.textContent = "两次输入的新密码不一致。";
            return;
          }
          try {
            await API.post("/api/auth/change-password", {
              current_password: cur,
              new_password: nw,
              keep_current_session: true,
            });
            if (me) me.must_change_password = false;
            const pwBanner = document.getElementById("smb-must-change-pw-banner");
            if (pwBanner && pwBanner.parentNode) pwBanner.parentNode.removeChild(pwBanner);
            msgEl.className = "mb-banner mb-ok";
            msgEl.textContent = "密码已更新，其他设备的旧会话已全部失效。";
            form.reset();
          } catch (err) {
            msgEl.className = "mb-banner mb-err";
            msgEl.textContent = err && err.message ? err.message : String(err);
          }
        });
      }
    }

    async function initHeader(openDrawer) {
      openDrawerFn = openDrawer;
      try {
        me = await API.get("/api/auth/me");
      } catch (_err) {
        return;
      }
      const adminBtn = document.getElementById("btn-admin-users");
      const pwBtn = document.getElementById("btn-auth-passwd");
      const logoutBtn = document.getElementById("btn-auth-logout");

      if (adminBtn && me.can_manage_users) {
        adminBtn.classList.remove("hidden");
        adminBtn.addEventListener("click", async () => {
          activeSubTab = "users";
          flashMsg = null;
          try {
            await loadAdminData();
            renderDrawer();
          } catch (err) {
            openDrawerFn("权限与员工账号管理", `<div class="mb-banner mb-err">${esc(err.message)}</div>`);
          }
        });
      }

      if (me.auth_method === "session") {
        if (pwBtn) {
          pwBtn.classList.remove("hidden");
          pwBtn.addEventListener("click", () => openChangePasswordDrawer(false));
        }
        if (logoutBtn) {
          logoutBtn.classList.remove("hidden");
          logoutBtn.addEventListener("click", async () => {
            if (window.SMBAIAdvisor) {
              if (typeof window.SMBAIAdvisor.beginLogout === "function") {
                window.SMBAIAdvisor.beginLogout();
              }
              if (typeof window.SMBAIAdvisor.reset === "function") {
                window.SMBAIAdvisor.reset();
              }
            }
            try {
              await API.post("/api/auth/logout", {});
            } finally {
              window.location.assign("/login");
            }
          });
        }
        if (!me.is_demo && me.must_change_password === true) {
          openChangePasswordDrawer(true);
        }
      }
    }

    async function openRemoteSettings() {
      if (!me || !me.can_manage_users || !openDrawerFn) return;
      activeSubTab = "remote";
      flashMsg = null;
      remoteCheckResult = null;
      try {
        await loadAdminData();
        renderDrawer();
      } catch (err) {
        openDrawerFn("外网与扫码设置", `<div class="mb-banner mb-err">${esc(err.message)}</div>`);
      }
    }

    return { initHeader, openRemoteSettings };
  }

  global.SMBAdminUsers = createController();
})(window);
