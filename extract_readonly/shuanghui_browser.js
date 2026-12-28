/* 双汇云商。只操作已授权页面内的报表筛选、查询和翻页。
 * 由 ERP 自己发起请求。仅在同源报表的 ajaxComplete 中摘取白名单字段。
 * 不读取凭据，不调用保存、导出任务、结转、记账等业务动作。
 */
async function shuanghuiRead(a) {
  const fail = (reason) => { throw new Error("SHYS " + reason); };
  const routes = {
    brand: ['毛利查询', '/sales/grossProfitSearch/list.html', 'grossProfitTable', '/sales/grossprofit/selectPro', 'PP'],
    product: ['毛利查询', '/sales/grossProfitSearch/list.html', 'grossProfitTable', '/sales/grossprofit/selectPro', 'shangpin'],
    clearing: ['销售单清欠明细查询','/sales/backMoneyDetailSearch/list.html','backMoneyDetailTable','/sales/backMoneyDetailSearch/list'],
    purchases: ['采购明细查询','/purchase/detailQuery/list.html','detailQuerydataGrid','/purchase/detailQuery/list'],
    collections: ['收款单汇总查询','/fund/receiptOrderGather/list.html','receiptOrderGatherTable','/fund/receiptOrderGather/list'],
    fees: ['费用汇总查询', '/fund/costSumSeach/list.html', 'costSumTable', '/fund/costSum/list'],
    applications: ['促销费用申请查询','/promotions/costApplySearch/list.html','costApplySearchTable','/company/firmCostApply/promotionExpensesList'],
    pool: ['ERP销售折扣对账','/purchase/fundPool/list.html','fundPoolTable','/fund/fundPool/query'],
    movements: ['ERP销售折扣对账','/purchase/fundPool/list.html','fundPoolTable','/fund/fundPool/query'],
    support: ['厂商费用明细查询', '/rpt/firmCost/list.html', 'salesAgreementTable', '/company/firmCost/list'],
    stock: ['盈亏明细查询', '/wms/profitLossDetail/list.html', 'profitLossDetailTable', '/wms/profitLossDetail/list'],
    summary: ['销售汇总查询', '/sales/salesGather/list.html', 'BrandTypeTable', '/sales/salesGather/list'],
    sales: ['销售明细查询', '/sales/salesSearch/list.html', 'salesDetailTable', '/sales/salesSearch/list'],
  };
  const hosts = ['cloud','ltcloud','dxcloud','ydcloud'].map(x => 'http://' + x + '.shuanghui.net:8888')
    .concat(['https://www.shuanghuicloud.com','https://cloud.shuanghuicloud.com']);
  if (!Object.hasOwn(routes, a.report)) fail('未知报表');
  const [title, path, table, endpoint, mode] = routes[a.report];
  const check = () => {
    if (!hosts.includes(location.origin) || location.pathname !== '/index.html') fail('非双汇登录后的主页面');
    if (!a.company?.trim() || document.querySelector('#enterpriseName0')?.innerText.trim() !== a.company.trim()) fail('账套名称不符');
  };
  const valid = s => typeof s === 'string' && /^\d{4}-\d\d-\d\d$/.test(s) &&
     Number.isFinite(Date.parse(s)) && new Date(s).toISOString().slice(0,10) === s;
  if (!valid(a.start) || !valid(a.end) || a.end < a.start || a.start.slice(0,7)!==a.end.slice(0,7)) fail('仅可在单月内取数');
  const dt = new Date(a.end);
  dt.setUTCDate(dt.getUTCDate()+1);
  if ((a.report!=='sales') && (!a.start.endsWith('-01') || dt.getUTCDate()!==1)) fail('核算月必须完整');
  if (a.report==='sales' && Date.parse(a.end)-Date.parse(a.start)>6*86400000) fail('单次明细最多七天');
  const period = a.start.slice(0,7).replace('-','');
  check();
  if (a.dryRun) return {version:1, report:a.report, period, title, dryRun:true};
  const delay = n=>new Promise(r=>setTimeout(r,n));
  const until = async (fn,why) => {
    for(let i=0;i<160;i++){const e=fn();if(e)return e;await delay(100);}
    fail(why);
  };
  const frame = () => [...document.querySelectorAll('iframe')].find(f=>
    f.src && new URL(f.src).origin === location.origin && new URL(f.src).pathname===path);
  if (!frame()?.offsetWidth) {
    const links = [...document.querySelectorAll('a')].filter(e=>e.textContent.trim()===title);
    const tab = links.find(e=>e.offsetWidth && e.getAttribute('href')==='javascript:;');
    const menu = links.find(e=>e.href===location.origin+path);
    if (!tab && !menu) fail('没有报表菜单权限');
    (tab || menu).click();
  }
  if(a.report==='summary') {
    const select=await until(()=>{
      const el=frame()?.contentDocument?.getElementById('GatherType');
      return frame()?.offsetWidth && el?.offsetWidth && !el.disabled && el;
    },'缺少品牌汇总');
    if(!select.offsetWidth || select.disabled) fail('品牌汇总不可用');
    if(select.value!=='BrandType'){
      select.value='BrandType';select.dispatchEvent(new (frame().contentWindow.Event)('change',{bubbles:true}));
      await until(()=>frame()?.contentDocument?.getElementById(table)?.offsetWidth,'未切换到品牌汇总');
    }
  }
  const f=await until(()=>{const el=frame();return el?.offsetWidth&&el.contentDocument?.getElementById(table)&&el.contentWindow.jQuery?.('#'+table)?.data('bootstrap.table')&&el;},'请在账套中打开'+title);
  const w=f.contentWindow, d=f.contentDocument, $=w.jQuery, grid=$('#'+table);
  const guard=()=>{
    check();
    if(frame()!==f || !f.offsetWidth || f.contentDocument!==d || w.location.pathname!==path) fail('请勿切换报表窗口或账套');
  };
  const q=s=>d.querySelector(s);
  const set=(sel,val)=>{
    const el=q(sel);
    if(!el || el.disabled || !el.offsetWidth) fail('筛选控件不可用 '+sel);
    if(el.value!==val){
      el.value=val;
      el.dispatchEvent(new w.Event('input',{bubbles:true}));
      el.dispatchEvent(new w.Event('change',{bubbles:true}));
    }
    if(el.value!==val) fail('筛选不匹配 '+sel);
  };
  const model=x=>'[ng-model="'+x+'"]';
  const expected={};
  const isPool=['pool','movements'].includes(a.report);
  const noTotal=isPool || ['applications','support'].includes(a.report);
  let expectedAccounts;
  const role=company=>company===a.company.trim()?'primary':
    (a.affiliate?.trim() && company===a.affiliate.trim()?'linked':fail('未授权的独立户头，停止本批'));
  if (mode) {
    await until(()=>q(model('grossProfitSearch.startPeriod'))?.options?.length, '核算期未加载');
    set('#grossProfitSelect',mode);
    await until(()=>!$.active && q(model('grossProfitSearch.endPeriod'))?.options?.length,'核算期未就绪');
    for(const k of ['start','end']){
      set(model('grossProfitSearch.'+k+'Year'),'string:'+period.slice(0,4));
      await until(()=>!$.active&&[...q(model('grossProfitSearch.'+k+'Period')).options].some(o=>o.value==='string:'+period),'账套没有该核算期');
      set(model('grossProfitSearch.'+k+'Period'),'string:'+period);
    }
    const red=q(model('grossProfitSearch.isContainRed'));
    if(!red)fail('缺少红冲选项');
    if(!red.checked) red.click();
    if(!red.checked)fail('红冲未纳入');
    Object.assign(expected,{queryType:mode,startPeriod:period,endPeriod:period,isContainRed:null});
  } else if(isPool){
    const month=a.start.slice(0,7);
    await until(()=>!$.active && q('#customerMultiSelect')?.selectedOptions?.length,'尚未选择对应户头');
    const accounts=[...q('#customerMultiSelect').selectedOptions].filter(x=>x.value);
    const roles=accounts.map(x=>role(x.textContent.trim().split(' - ').slice(1).join(' - ')));
    if(!roles.includes('primary')||new Set(roles).size!==roles.length)fail('缺少主户或户头重复');
    expectedAccounts=accounts.map(x=>x.value);
    set(model('fundPoolData.startDate'),month);set(model('fundPoolData.endDate'),month);
    Object.assign(expected,{startDate:month,endDate:month});
  } else if(a.report==='applications'){
    await until(()=>!$.active && q(model('showData.exeStartDate'))?.value,'申请报表未就绪');
    set(model('showData.exeStartDate'),a.start);
    set(model('showData.exeEndDate'),a.end);
    Object.assign(expected,{exeStartDate:a.start,exeEndDate:a.end});
  } else if(a.report==='support'){
    set(model('firmCostData.exeStartDate'),a.start);
    set(model('firmCostData.exeEndDate'),a.end);
    Object.assign(expected,{exeStartDate:a.start,exeEndDate:a.end,voucherNumSymbol:'>'});
  } else if(a.report==='clearing'){
    set(model('showData.startBillDate'),a.start);
    set(model('showData.endBillDate'),a.end);
    const red=q('#isRedCheckbox');
    if(!red)fail('缺少清欠红冲选项');
    if(!red.offsetWidth){
      const more=[...d.querySelectorAll('a.searchflip')].filter(e=>e.offsetWidth&&e.innerText.trim()==='更多选项');
      if(more.length!==1)fail('未找到清欠筛选条件');
      more[0].click();
      await until(()=>red.offsetWidth,'清欠红冲选项未展开');
    }
    set(model('showData.clearSourceType'),'REC');
    if(!red.checked)red.click();
    if(!red.checked)fail('未包含清欠红冲');
    Object.assign(expected,{startBillDate:a.start,endBillDate:a.end,clearSourceType:'REC',isRedFlush:'Y'});
  } else if(a.report==='purchases'){
    set(model('detailQueryData.datetimeStart'),a.start);
    set(model('detailQueryData.datetimeEnd'),a.end);
    const red=q('input[type="checkbox"]#isRed');
    if(!red)fail('采购缺少红冲选项');
    if(!red.offsetWidth){
      const more=[...d.querySelectorAll('a.searchflip')].filter(e=>e.offsetWidth&&e.innerText.trim()==='更多选项');
      if(more.length!==1)fail('未找到采购筛选条件');
      more[0].click();
      await until(()=>red.offsetWidth,'采购红冲选项未展开');
    }
    if(!red.checked)red.click();
    if(!red.checked)fail('未包含采购红冲');
    Object.assign(expected,{datetimeStart:a.start,datetimeEnd:a.end,isRed:'Y'});
  } else if(a.report==='collections'){
    if(q('#grossProfitSelect')?.value!=='kehu')fail('请切换到客户汇总');
    set(model('receiptOrderGather.recType'),'');
    set(model('receiptOrderGather.billStatus'),'B');
    set('#startDate',a.start);set('#endDate',a.end);
    Object.assign(expected,{queryType:'kehu',billStatus:'B',dateTimeStart:a.start,dateTimeEnd:a.end,isContainRed:'Y'});
  } else if(a.report==='stock'){
    set(model('searchData.dateTimeStart'),a.start);
    set(model('searchData.dateTimeEnd'),a.end);
    Object.assign(expected,{dateTimeStart:a.start,dateTimeEnd:a.end});
  } else if(['sales','summary'].includes(a.report)){
    set(model('showData.startBillDate'),a.start);
    set(model('showData.endBillDate'),a.end);
    Object.assign(expected,{startBillDate:a.start,endBillDate:a.end,isRedFlush:'Y',isNew:'N'});
    if(a.report==='summary')Object.assign(expected,{gatherType:'BrandType',isCustomerAll:'N'});
    else Object.assign(expected,{isShowStandardPrice:'N',isShowMinUnit:'N'});
  } else {
    set(model('data.billStatus'),'B');
    set('#summaryMode','day');
    set('#startDate',a.start);set('#endDate',a.end);
    Object.assign(expected,{startDate:a.start,endDate:a.end,billStatus:'B',summaryMode:'day'});
  }
  const gross='goodsBrandID goodsBrandName itemSaleAmt itemGoodsAmt itemSaleCost itemSaleProfitAmt disAmt profitsAmt groupItemBrandAmt groupItemTypeAmt shareAmt groupForOtherPayAmt groupItemBrandForOtherPayAmt groupItemTypeForOtherPayAmt fullAmt lossAmt itemSaleQty itemSaleWeight';
  const sales='billTypeName billTypeCode billNo billDate customerCode warehouseID itemCode itemID itemName itemSpec itemTypeName unitName itemQty maxUnitName maxUnitqty minUnitName minUnitqty itemCovRatio priceTypeName itemPrice itemSalPrice disCountAmt costPrice costAmt itemTotalAmt itemTaxAmt itemGoodsAmt isGifts billStatus isRedFlush grossAmt isRed seqNo';
  const clearing='billNo billDate customerCode sourceBillNo sourceBillDate billOccurAmt realClearAmt clearAmt clearSourceType isRed isRedFlush realRecAmt recAccountAmt discountAmt preRecAmt feeTotalAmt billStatus billTypeCode';
  const purchases='billNo billDate billType itemCode itemID itemName itemSpec unitName basicUnitName itemQty basicUnitQty itemPrice itemGoodsAmt itemTaxAmt itemTotalAmt isGifts isRed isRedFlush';
  const collections='customerCode realRecAmt recAccountAmt discountAmt preRecAmt feeTotalAmt';
  const fee='feeItemsCode feeItemsCodeName feeAmt feeTypeCode feeTypeName';
  const applications='billID applyBillNo applyStatusName zbCheckStatus isClose sourceLabelName applyBillDate exeStartDate exeEndDate applySupportAmt checkNoExeAmt checkTotalAmt applySupportLastAmt zgCheckDateTime jlCheckDateTime zbCheckDateTime isUpLoadErp upLoadDateTime checkOverDateTime isCheckOver isChange';
  const pool='periodNumber accountType accountTypeName periodStartAmt periodInAmt periodOutAmt periodEndAmt confirmStatus';
  const stock='billTypeName sourceBillTypeName sourceBillNo billDate warehouseID itemID itemCode itemName itemSpec itemQty itemUnitName covRatio itemAmt itemCostAmt recordedDateTime billNo';
  const support='applyBillNo billId rowNo storeCode applyItemID applyItemCode itemCode billTmpName sourceLabelName voucherNum unVoucherNum supportAmt payAmt subtractAmt totalAmt implSubtractAmt applyBillDate exeStartDate exeEndDate applyStatus jxcCheckStatus billNo seqTepNo';
  const summary='brandName brandCode tolItemAmt tolCostAmt tolGrossRateAmt tolItemTaxAmt tolItemGoodsAmt';
  const fields = mode ? gross + (a.report==='product'?' itemCode itemID itemName itemSpec itemTypeCode itemTypeName salQty returnQty':'') : {fees:fee,clearing,purchases,collections,sales,stock,support,summary,applications,pool,movements:pool}[a.report];
  const pick=(r,keys)=>Object.fromEntries(keys.split(' ').filter(k=>Object.hasOwn(r,k)).map(k=>{
    const v=r[k];
    if(v!=null&&!['boolean','string','number'].includes(typeof v))fail('非标量字段 '+k);
    if(typeof v==='number'&&Number.isInteger(v)&&!Number.isSafeInteger(v))fail('数字精度不足 '+k);
    return [k,v];
  }));
  const project=r=>{
    const row=pick(r,fields);
    if(isPool) {
      row.account=role(r.customerName);
      if(String(row.periodNumber)!==period)fail('资金池月份不符');
    }
    if(a.report==='applications')row.account=role(r.erpCurrentUnitName);
    if(a.report==='fees' && Array.isArray(r.dayFee)) row.dayFee=r.dayFee.map(e=>pick(e,'billDate feeDayAmt'));
    return row;
  };
  const waitData = action=> new Promise((resolve,reject)=>{
    const done=()=>{$(d).off('ajaxComplete',observe);clearTimeout(timer);};
    const timer=setTimeout(()=>{done();reject(new Error('SHYS 报表查询超时，未写本批'));},60000);
    function observe(_ev,x,options){
      try {
        const url=new URL(options.url,d.baseURI);
        if(url.origin!==location.origin||url.pathname!=='/shys-cloud'+endpoint)return;
        done(); guard();
        if(x.status!==200)fail('HTTP '+x.status);
        const method=options.type.toUpperCase();
        if(method!==(isPool||['fees','support','stock','collections','purchases','clearing'].includes(a.report)?'GET':'POST'))fail('报表请求方式变动');
        const params=method==='GET'?Object.fromEntries(url.searchParams):JSON.parse(options.data);
        for(const k of Object.keys(expected)){
          if(!Object.hasOwn(params,k)||params[k]!==expected[k])fail('实际查询条件不符 '+k);
        }
        if(isPool && params.customerNumbers!==expectedAccounts.join(','))fail('资金池户头不符');
        for(const [k,v] of Object.entries(params)){
          if(isPool && k==='customerNumbers')continue;
          if(a.report==='applications' && k==='odsEnterpriseID' && typeof v==='string')continue;
          if(v==null||v===''||Object.hasOwn(expected,k)||['pageNumber','pageSize','sortOrder','_'].includes(k)) continue;
          fail('有额外筛选，请重置报表 '+k);
        }
        const json=JSON.parse(x.responseText);
        if(json.code!==0 || !json.data)fail('会话失效或无报表权限');
        const batch=mode ? json.data.data : json.data;
        const sum=mode ? json.data.headSum : batch.totalMap;
        const total=Number(batch.total),size=Number(params.pageSize),num=Number(params.pageNumber);
        if(!Array.isArray(batch.rows)||!Number.isSafeInteger(total)||total<0||!Number.isSafeInteger(size)||size<1||size>500||!Number.isSafeInteger(num)||num<1)fail('分页结构变化');
        if(batch.rows.length!==Math.min(size,Math.max(total-(num-1)*size,0)))fail('行数与分页不一致');
        if(total>0 && !sum && !noTotal)fail('无独立总计');
        // 此表响应的页长固定显示 10，即使请求 500 且返回 220。按真实请求、行数、前缀及唯一行键校验。
        if(a.report==='support' && batch.rows.some(r=>!r.billId || r.rowNo==null || !r.applyBillNo))fail('厂商费用缺少单行标识');
        const head=pick(sum||{},mode?gross:a.report==='clearing'?'sumPreRecAmt sumRealRecAmt sumClearAmt sumaRealClearAmt sumFeeTotalAmt sumBillOccurAmt sumDiscountAmt sumRecAccountAmt':a.report==='purchases'?'itemQtyTotal BasicUnitQtyTotal itemTaxAmtTotal itemTotalAmtTotal itemGoodsAmtTotal':a.report==='collections'?'RealRecAmt RecAccountAmt DiscountAmt PreRecAmt FeeTotalAmt':a.report==='sales'?'sumGrossAmt sumItemGoodsAmt sumItemTotalAmt sumCostAmt sumItemTaxAmt sumDisCountAmt sumItemQty':a.report==='stock'?'ItemQty ItemCostAmt ItemAmt':a.report==='summary'?'sumTolItemAmt sumTolCostAmt sumTolGrossRateAmt sumItemAmt sumTaxAmt':'feeTotal');
        if(noTotal)head.detailRowsOnly=total;
        resolve({total,size,num,head,rows:batch.rows.map(project)});
      }catch(error){done();reject(new Error(String(error.message).startsWith('SHYS ')?error.message:'SHYS 响应结构不符'));}
    }
    $(d).on('ajaxComplete',observe);
    try{guard();action();}catch(e){done();reject(e);}
  });
  const buttons=[...d.querySelectorAll('button')].filter(e=>e.offsetWidth&&e.innerText.trim()==='查询'&&e.getAttribute('ng-click')===(a.report==='purchases'?'main.load()':'methods.load()'));
  if(buttons.length!==1)fail('无法唯一定位报表查询');
  let first=await waitData(()=>buttons[0].click());
  if(first.num!==1)fail('起始页不符');
  let requests=1;
  if(first.total>first.size&&first.size<500){
    const opt=[...grid[0].closest('.bootstrap-table').querySelectorAll('.page-list a')].find(e=>e.textContent.trim()==='500');
    if(!opt)fail('没有500行分页选项');
    const bigger=await waitData(()=>opt.click());requests++;
    if(first.total!==bigger.total||bigger.size!==500||bigger.num!==1||JSON.stringify(first.head)!==JSON.stringify(bigger.head))fail('切换页长时总计漂移');
    if(a.report==='support'&&JSON.stringify(bigger.rows.slice(0,first.rows.length))!==JSON.stringify(first.rows))fail('厂商费用起始页明细漂移');
    first=bigger;
  }
  const pages=Math.max(1,Math.ceil(first.total/first.size)), rows=first.rows.slice();
  if(pages>100)fail('单窗口超过100页，请缩小日期范围');
  for(let n=2;n<=pages;n++){
    await delay(320);
    const next=await waitData(()=>grid.bootstrapTable('selectPage',n));requests++;
    if(next.num!==n||next.total!==first.total||first.size!==next.size||JSON.stringify(first.head)!==JSON.stringify(next.head))fail('翻页期间总计漂移或页码重复');
    rows.push(...next.rows);
  }
  guard();
  if(rows.length!==first.total)fail('总行数不符');
  if(a.report==='support'&&new Set(rows.map(r=>JSON.stringify([r.billId,r.rowNo]))).size!==rows.length)fail('厂商费用重复行，不能汇总');
  if(a.report==='applications' && (rows.some(r=>!r.applyBillNo) || new Set(rows.map(r=>r.applyBillNo)).size!==rows.length))fail('申请单不唯一');
  let otherIncome;
  if(a.report==='collections'){
    const empty=rows.filter(r=>r.customerCode==null);
    if(empty.length){
      if(empty.length!==1 || !Object.hasOwn(empty[0],'customerCode'))fail('无客户收款行需要复核');
      // 单独点选系统“其他收入”核对唯一的无客户行。副查询只作证明，不再累加。
      set(model('receiptOrderGather.recType'),'OTH');
      expected.recType='OTH';
      try{
        const other=await waitData(()=>buttons[0].click());requests++;
        if(other.num!==1 || other.total!==1 || JSON.stringify(other.rows[0])!==JSON.stringify(empty[0]))fail('其他收入与无客户行不符');
        otherIncome={filters:{...expected},total:other.total,control:other.head,row:other.rows[0]};
      }finally{
        delete expected.recType;
        if(frame()===f && f.offsetWidth)set(model('receiptOrderGather.recType'),'');
      }
    }
  }
  if(isPool){
    const rendered=[...grid[0].querySelectorAll('tbody tr')].filter(r=>r.cells.length>5);
    if(rendered.length!==rows.length)fail('资金池渲染行数异常');
    rows.forEach((r,i)=>{
      const tr=rendered[i];
      if(role(tr.cells[3].textContent.trim())!==r.account || tr.cells[4].textContent.trim()!==period)fail('户头对应错误');
      r.displayName=tr.cells[5].textContent.trim();
    });
    if(a.report==='movements'){
      if(document.querySelector('iframe[src*="/purchase/fundPool/detail.html"]'))fail('请先关闭已打开的资金池变动明细');
      const targets=rows.map((r,i)=>[r,i]).filter(([r])=>r.account==='primary'&&r.displayName==='区域立体价差');
      if(targets.length!==1)fail('该月未找到本店营销支持户，不能推定为零');
      const link=rendered[targets[0][1]].querySelector('td:nth-child(6) .blueWord');
      if(!link?.offsetWidth)fail('缺少明细入口');
      guard();link.click();
      const out=await until(()=>{
        check();
        const el=[...document.querySelectorAll('iframe')].find(e=>e.offsetWidth && e.src && new URL(e.src).origin===location.origin && new URL(e.src).pathname==='/purchase/fundPool/detail.html');
        if(!el?.contentDocument?.querySelector('#fundPoolDetailTable tbody tr:nth-child(1) td:nth-child(5)')||el.contentWindow.jQuery?.active)return false;
        return collectSupportLedger(a);
      },'资金池未返回明细');
      for(const k of Object.keys(out.control)){
        if(Number(out.control[k])!==targets[0][0][k])fail('资金池明细与汇总金额不符');
      }
      out.requests+=requests;
      const tabs=[...document.querySelectorAll('.menuTab.active')].filter(e=>e.innerText.trim()==='资金池变动明细');if(tabs.length!==1 || ![...document.querySelectorAll('iframe')].some(f=>f.offsetWidth&&new URL(f.src).pathname==='/purchase/fundPool/detail.html'))throw Error('没有打开对应明细');const close=tabs[0].querySelector('i.fa-remove');if(!close)throw Error('没有关闭控件');close.click();
      return out;
    }
  }
  function collectSupportLedger(a){
 const read=()=>[...document.querySelectorAll('iframe')].find(e=>e.offsetWidth&&new URL(e.src).origin===location.origin&&new URL(e.src).pathname==='/purchase/fundPool/detail.html');
 const el=read(),d=el?.contentDocument,w=el?.contentWindow;
 const value=k=>d?.querySelector('[ng-model="detailInfo.'+k+'"]')?.value;
 if(!a.company || document.querySelector('#enterpriseName0')?.innerText.trim()!==a.company.trim() || !value('customerText')?.endsWith(a.company.trim()) || value('periodDisplay')!==a.start.slice(0,7) || value('accountTypeName')!=='区域立体价差')throw Error('SHYS 未定位本店对应月份的明细');
 const table=w.jQuery('#fundPoolDetailTable').data('bootstrap.table');
 const map=table?.options?.data;
 if(!Array.isArray(map)||table?.options?.pagination || !map.length || map[0].summary!=='期初余额' || d.querySelectorAll('#fundPoolDetailTable tbody tr').length!==map.length)throw Error('SHYS 资金池明细未完整加载');
 const rows=map.map(r=>({date:r.date,billTypeName:r.billTypeName,billno:r.billno,category:/^[A-Z]-[\u4e00-\u9fa5]+/.exec(r.summary||'')?.[0] || (r.summary==='期初余额'?'期初余额':''),inAmt:r.inAmt,outAmt:r.outAmt,endAmt:r.endAmt}));
 const control=Object.fromEntries(['periodStartAmt','periodInAmt','periodOutAmt','periodEndAmt'].map(k=>[k,value(k+'Text')?.replaceAll(',','')]));
 if(!Object.values(control).every(v=>typeof v==='string'&&/^-?\d+\.\d{2}$/.test(v)))throw Error('SHYS 缺少资金池合计');
 if(rows.slice(1).some(row=>!row.date || row.date<a.start || row.date>a.end))throw Error('SHYS 资金池期间异常');
 return {schema:'shys-projection-v1',report:'movements',start:a.start,end:a.end,at:new Date().toISOString(),filters:{account:'primary',month:a.start.slice(0,7),ledger:'区域立体价差'},requests:1,pages:1,pageSize:rows.length,total:rows.length,control,rows};
}
  return {schema:'shys-projection-v1',report:a.report,start:a.start,end:a.end,at:new Date().toISOString(),filters:expected,requests,pages,pageSize:first.size,total:first.total,control:first.head,rows,...(otherIncome?{otherIncome}:{})};
}
