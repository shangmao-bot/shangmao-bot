// 只读白名单网页表头与行数探针（物理隔离于 extract_readonly/，仅提取白名单字段名与计数，不保存原始业务行文本）。
// 使用时由上层 verify_authorized_views.py 注入参数常量（EGO_RECEIPT、LIST_SPACES、TARGET_SPACE_ID、TARGET_VENDOR、TARGET_TAB、EXPECTED_ACCOUNT、SKIP_VENDORS）。
const VENDOR_RULES = [
  {
    vendor: "舟谱",
    aliases: ["zhoupu", "舟谱"],
    hosts: ["portal.zhoupudata.com"],
    fields: "商品 品牌 类别 条码 条形码 客户 片区 渠道 业务员 仓库 结算数量 结算价 结算金额 订单编号 结算单号 订单时间 结算时间 整单备注 明细备注 商品名称 规格 实物库存 实物成本金额 可售库存 占用库存 单据编号 状态 订单金额 签收金额 入库金额 已结款 未结款 审核时间 备注 打印数".split(" "),
    views: [
      ["品牌销售明细", ["商品", "结算数量", "结算金额"]],
      ["库存查询", ["商品名称", "实物库存", "可售库存"]],
      ["访销退单", ["单据编号", "订单金额", "签收金额"]],
    ],
  },
  {
    vendor: "勤策",
    aliases: ["qince", "勤策"],
    hosts: ["cloud.region2.qince.com"],
    frames: true,
    fields: "部门 业务员 商品编码 商品名称 销售主品数量 销售金额 销售赠品数量 销售赠品金额 发货单号 订单号 客户 收货方 发货单状态 发货日期 发货时间 物流部门 签收时间 签收方式 发货仓库 发货金额 签收单号 订单状态 下单时间 期望交货日期 销售部门 已开票金额 未开票金额 应支付金额".split(" "),
    views: [
      ["员工商品销售报表", ["商品名称", "销售主品数量", "销售金额"]],
      ["发货单明细", ["发货单号", "发货单状态"]],
      ["直营订单明细", ["订单号", "订单状态"]],
    ],
  },
  {
    vendor: "拉卡拉",
    aliases: ["lakala", "拉卡拉"],
    hosts: ["yxd.lakala.com", "xls.lakala.com"],
    frames: false,
    fields: "商品名 商品名称 条码 商品条码 商品类型 单位 库存单位 总库存 仓库库存 货架库存 上架状态 商品标签 创建时间 更新时间 出库单号 出库类型 供应商 仓库 销售价（元） 入库批次 订单号 订单编号 订单状态 下单时间 销售金额 实付金额 退款金额 接收门店 出库数量/重量".split(" "),
    views: [
      ["云收银商品列表", ["商品名", "总库存"]],
      ["仓储出库明细", ["出库单号", "出库类型"]],
      ["B2B订单列表", ["订单编号", "订单状态"]],
      ["订单列表", ["订单号", "订单状态"]],
    ],
  },
];

function extractViewSummary(arg) {
  const { rule, expectedAccount } = arg || {};
  const seen = (e) => {
    const win = e.ownerDocument.defaultView;
    if (!win || !e.getClientRects().length) return false;
    const st = win.getComputedStyle(e);
    const box = e.getBoundingClientRect();
    if (st.display === "none" || st.visibility !== "visible" || Number(st.opacity) === 0 ||
        box.width <= 0 || box.height <= 0 || box.bottom <= 0 || box.top >= win.innerHeight ||
        box.right <= 0 || box.left >= win.innerWidth) return false;
    return true;
  };
  const laidOut = (e) => {
    const box = e.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && e.ownerDocument.defaultView.getComputedStyle(e).visibility === "visible";
  };
  const empty = (status, diagnosticStatus, extra = {}) => ({
    status,
    diagnosticStatus,
    page: null,
    headerFields: [],
    visibleBusinessRows: null,
    renderedPageRows: null,
    pageReportedTotal: null,
    accountVerified: expectedAccount ? false : null,
    accountMatchedSource: "none",
    ...extra,
  });
  if (!rule || location.protocol !== "https:" || !rule.hosts.includes(location.hostname)) {
    return empty("来源域名不符", "unauthorized");
  }
  const docs = [document];
  if (rule.frames) {
    for (const fr of document.querySelectorAll("iframe")) {
      if (!seen(fr)) continue;
      const inner = fr.contentDocument;
      if (inner && inner.defaultView && inner.defaultView.location.origin === location.origin) {
        docs.push(inner);
      }
    }
  }
  const candidates = [];
  let pageTotal = null;
  let accountVerified = expectedAccount ? false : null;
  let accountMatchedSource = "none";
  const accountSelectors = [
    "header",
    "nav",
    '[class*="header"]',
    '[class*="navbar"]',
    '[class*="topbar"]',
    '[class*="account"]',
    '[class*="tenant"]',
    '[class*="company"]',
    '[class*="merchant"]',
    '[class*="shop"]',
    '[class*="user"]',
  ].join(",");
  for (const doc of docs) {
    if ([...doc.querySelectorAll('input[type="password"],[autocomplete="one-time-code"],[role="dialog"] [class*="captcha"]')].some(seen)) {
      return empty("等待人工登录或验证", "unauthorized");
    }
    const bodyText = (doc.body && doc.body.innerText) ? doc.body.innerText : "";
    if (expectedAccount) {
      const headerEls = [...doc.querySelectorAll(accountSelectors)].filter(seen);
      const headerTexts = headerEls.map((el) => (el.innerText || "").trim()).filter(Boolean);
      if (headerTexts.some((txt) => txt.includes(expectedAccount))) {
        accountVerified = true;
        accountMatchedSource = "header_nav";
      }
    }
    if (/无权限|暂无权限|权限不足|没有权限访问/.test(bodyText) && !doc.querySelector("table,[role=grid]")) {
      return empty("当前账号无此报表或模块权限", "no_permission");
    }
    const mTotal = bodyText.match(/共\s*([0-9,]+)\s*条/);
    if (mTotal) {
      pageTotal = Number(mTotal[1].replace(/,/g, ""));
    }
    const wrappers = ".el-table,.ant-table,.ivu-table,.vxe-table,.layui-table-view,.datagrid-view,.k-grid,.p-datatable,[role=grid]";
    const blocks = new Set([...doc.querySelectorAll("table,[role=grid]")].filter(seen).map((t) => t.closest(wrappers) || t));
    for (const block of blocks) {
      const headerFields = new Set();
      for (const th of block.querySelectorAll("thead th,[role=columnheader],.datagrid-header td[field]")) {
        if (!laidOut(th)) continue;
        const h = (th.innerText || "").trim().replace(/\s+/g, "");
        if (rule.fields.includes(h)) headerFields.add(h);
      }
      const view = rule.views.find(([, req]) => req.every((n) => headerFields.has(n)));
      if (!view) continue;
      let maxVis = 0;
      let maxPage = 0;
      for (const grp of block.querySelectorAll("tbody,[role=rowgroup]")) {
        const rows = [...grp.querySelectorAll(":scope > tr,:scope > [role=row]")].filter((tr) => {
          if (!laidOut(tr) || tr.matches(".ant-table-placeholder,.el-table__empty-row,.vxe-body--expanded-row,.el-table__expanded-row,[aria-hidden=true]") ||
              tr.querySelector('[role=columnheader],th,td[colspan]:not([colspan="1"]),.ant-empty,.el-empty')) return false;
          return tr.querySelectorAll(":scope > td,:scope > [role=gridcell],:scope > [role=cell]").length >= 2;
        });
        maxPage = Math.max(maxPage, rows.length);
        maxVis = Math.max(maxVis, rows.filter(seen).length);
      }
      candidates.push({
        page: view[0],
        headerFields: [...headerFields],
        visibleBusinessRows: maxVis,
        renderedPageRows: maxPage,
        pageReportedTotal: pageTotal,
        accountVerified,
        accountMatchedSource,
      });
    }
  }
  if (!candidates.length) return empty("未能识别业务表头或页面尚未就绪", "missing_table", { accountVerified, accountMatchedSource });
  if (new Set(candidates.map((x) => x.page)).size !== 1) return empty("同时显示多张业务表，未能唯一归属", "missing_table", { accountVerified, accountMatchedSource });
  candidates.sort((a, b) => b.renderedPageRows - a.renderedPageRows || b.headerFields.length - a.headerFields.length);
  const best = candidates[0];
  if (expectedAccount && best.accountVerified !== true) {
    return {
      ...best,
      diagnosticStatus: "account_unverified",
      status: `已识别表头但未能在页眉/导航区核实到预期账套「${expectedAccount}」，结果待核`,
    };
  }
  return {
    ...best,
    diagnosticStatus: best.renderedPageRows > 0 ? "ok" : "zero_rows_filtered",
    status: best.renderedPageRows > 0 ? "已核准表头并读取本页行数" : "仅见业务表头，当前筛选为 0 行",
  };
}

function matchVendorRule(host) {
  return VENDOR_RULES.find((r) => r.hosts.includes(host));
}

function vendorMatchesFilter(rule, filterVal) {
  if (!filterVal) return true;
  const target = String(filterVal).trim().toLowerCase();
  return rule.aliases.some((a) => a.toLowerCase() === target);
}

async function inspectSpacesSummary() {
  const entries = typeof listTaskSpaces === "function" ? await listTaskSpaces() : [];
  const out = [];
  for (const s of entries) {
    const item = {
      spaceId: s.id,
      name: s.name || "",
      ownership: s.ownership,
      tabs: [],
    };
    if (s.ownership === "agent") {
      try {
        const t = await taskSpace(s.id);
        const tabs = await t.tabs();
        item.tabs = tabs.map((tb, idx) => ({
          index: idx,
          title: tb.title || "",
          host: tb.url && tb.url.startsWith("https://") ? (() => { try { return new URL(tb.url).hostname; } catch { return ""; } })() : "",
          active: Boolean(tb.active),
        }));
      } catch (err) {
        item.error = String(err);
      }
    }
    out.push(item);
  }
  return out;
}

async function runReadonlyProbe() {
  const fs = await import("node:fs/promises");
  const listOnly = typeof LIST_SPACES !== "undefined" && Boolean(LIST_SPACES);
  const spaces = typeof listTaskSpaces === "function" ? await listTaskSpaces() : [];

  if (listOnly) {
    const listed = await inspectSpacesSummary();
    const payload = {
      recordedAt: new Date().toISOString(),
      method: "本机只读浏览器空间列表查询（绝不抢占人工已接管或已结束空间）",
      rawRowsSaved: false,
      spaces: listed,
    };
    if (typeof EGO_RECEIPT === "string" && EGO_RECEIPT) {
      const tmp = EGO_RECEIPT + "." + process.pid + ".tmp";
      await fs.writeFile(tmp, JSON.stringify(payload, null, 2) + "\n", { flag: "wx", mode: 0o600 });
      await fs.rename(tmp, EGO_RECEIPT);
    }
    console.log("EGO_SPACES_JSON:" + JSON.stringify(payload));
    return "LISTED:" + listed.length;
  }

  let selectedSpaceId = null;
  let preDiag = null;
  if (typeof TARGET_SPACE_ID !== "undefined" && TARGET_SPACE_ID !== null) {
    selectedSpaceId = Number(TARGET_SPACE_ID);
    const entry = spaces.find((s) => Number(s.id) === selectedSpaceId);
    if (!entry) {
      preDiag = {
        diagnosticStatus: "wrong_space",
        status: `未找到浏览器空间 ${selectedSpaceId}，请先执行 --list-spaces 确认已授权空间编号`,
        availableSpaces: spaces.map((s) => ({ spaceId: s.id, name: s.name || "", ownership: s.ownership })),
      };
    } else if (entry.ownership !== "agent") {
      preDiag = {
        diagnosticStatus: "space_ended",
        status: `浏览器空间 ${selectedSpaceId} 当前归属为 ${entry.ownership}（已结束或人工控制中），探针不强行接管，请在已分配给 Agent 的授权空间重试`,
        availableSpaces: spaces.map((s) => ({ spaceId: s.id, name: s.name || "", ownership: s.ownership })),
      };
    }
  } else {
    const agentSpaces = spaces.filter((s) => s.ownership === "agent");
    if (!agentSpaces.length) {
      preDiag = {
        diagnosticStatus: spaces.length ? "space_ended" : "wrong_space",
        status: spaces.length
          ? "当前没有处于 agent 控制下的浏览器空间（已有空间已由人工接管或已结束），请传 --space <id> 或在可用空间打开报表后重试"
          : "未发现可用的浏览器空间，请先启动 ego-browser 并打开已授权页面",
        availableSpaces: spaces.map((s) => ({ spaceId: s.id, name: s.name || "", ownership: s.ownership })),
      };
    } else {
      selectedSpaceId = Number(agentSpaces[0].id);
    }
  }

  const observations = [];
  if (!preDiag && selectedSpaceId !== null) {
    const task = await taskSpace(selectedSpaceId);
    if (task.ownership !== "agent") {
      preDiag = {
        diagnosticStatus: "space_ended",
        status: `浏览器空间 ${selectedSpaceId} 已释放（${task.ownership}）`,
      };
    } else {
      const tabs = await task.tabs();
      const targetTab = typeof TARGET_TAB !== "undefined" ? TARGET_TAB : null;
      const targetVendor = typeof TARGET_VENDOR !== "undefined" ? TARGET_VENDOR : null;
      const expectedAccount = typeof EXPECTED_ACCOUNT !== "undefined" ? EXPECTED_ACCOUNT : null;

      for (let idx = 0; idx < tabs.length; idx++) {
        const t = tabs[idx];
        if (targetTab !== null && targetTab !== "") {
          if (/^\d+$/.test(String(targetTab))) {
            if (idx !== Number(targetTab)) continue;
          } else if (!String(t.url || "").includes(String(targetTab)) && !String(t.title || "").includes(String(targetTab))) {
            continue;
          }
        }
        if (!t.url || !t.url.startsWith("https://")) continue;
        let host;
        try { host = new URL(t.url).hostname; } catch { continue; }
        const rule = matchVendorRule(host);
        if (!rule) continue;
        if (!vendorMatchesFilter(rule, targetVendor)) continue;
        if (typeof SKIP_VENDORS !== "undefined" && SKIP_VENDORS.includes(rule.vendor)) continue;
        if (!t.label) {
          await task.adopt(t.page);
        }
        const obs = await t.page.evaluate(extractViewSummary, {
          rule,
          expectedAccount: expectedAccount || null,
        });
        observations.push({
          spaceId: selectedSpaceId,
          tabIndex: idx,
          vendor: rule.vendor,
          host,
          observedAt: new Date().toISOString(),
          rawRowsSaved: false,
          expectedAccount: expectedAccount || null,
          ...obs,
          scope: "仅提取白名单表头、本页行数、屏内行数与页面计数，不保存任何业务行文本或账号口令。",
        });
      }
      if (!observations.length) {
        observations.push({
          spaceId: selectedSpaceId,
          vendor: targetVendor || "unknown",
          observedAt: new Date().toISOString(),
          rawRowsSaved: false,
          diagnosticStatus: "wrong_space",
          status: `空间 ${selectedSpaceId} 内未匹配到目标厂商已授权 HTTPS 标签页，请核对 --space / --tab 或先打开对应报表页`,
          page: null,
          headerFields: [],
          visibleBusinessRows: null,
          renderedPageRows: null,
          pageReportedTotal: null,
        });
      }
    }
  } else if (preDiag) {
    observations.push({
      spaceId: selectedSpaceId,
      vendor: (typeof TARGET_VENDOR !== "undefined" && TARGET_VENDOR) ? TARGET_VENDOR : "unknown",
      observedAt: new Date().toISOString(),
      rawRowsSaved: false,
      page: null,
      headerFields: [],
      visibleBusinessRows: null,
      renderedPageRows: null,
      pageReportedTotal: null,
      ...preDiag,
    });
  }

  const report = {
    recordedAt: new Date().toISOString(),
    method: "本机只读网页表头探测（支持 --space/--tab/--account 选择，仅限已授权标签页）",
    spaceId: selectedSpaceId,
    rawRowsSaved: false,
    observations,
  };
  const tmp = EGO_RECEIPT + "." + process.pid + ".tmp";
  await fs.writeFile(tmp, JSON.stringify(report, null, 2) + "\n", { flag: "wx", mode: 0o600 });
  await fs.rename(tmp, EGO_RECEIPT);
  return "SAVED:" + observations.length;
}

try {
  console.log("EGO_PROBE_" + (await runReadonlyProbe()));
} catch (err) {
  console.log("EGO_PROBE_ERR:" + String(err));
}