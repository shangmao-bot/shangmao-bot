async function collectPage(page, args){
  const id='__shysReadonly_' + (await import('node:crypto')).randomUUID().replace(/-/g,'');
  await page.evaluate(({args,id})=>{
    /*__REPORT_CODE__*/

    const state={done:false};
    if(Object.hasOwn(window,id))throw Error('SHYS busy');
    Object.defineProperty(window,id,{value:state,configurable:true});
    shuanghuiRead(args).then(data=>{state.data=data;},e=>{
      state.error=String(e?.message).startsWith('SHYS ')?e.message:'SHYS 页面结构异常，请重新核对';
    }).finally(()=>{state.done=true;setTimeout(()=>{delete window[id];},60000);});
  }, {args,id});
  try{
    await page.waitForFunction(id=>!window[id]||window[id].done,id,{timeout:300000});
    const outcome=await page.evaluate(id=>{
      const value=window[id];delete window[id];return value;
    },id);
    if(!outcome||!outcome.done||outcome.error)throw Error(outcome?.error||'SHYS 窗口已变动');
    return outcome.data;
  }finally{
    await page.evaluate(id=>{delete window[id];},id).catch(()=>{});
  }
}

const fs=await import('node:fs/promises');
const path=await import('node:path');
const crypto=await import('node:crypto');
const config=/*__CONFIG__*/null;
const task=await useTaskSpace(config.space);
const page=task.page(config.tab);
const scope=crypto.createHash("sha256").update(
  JSON.stringify([config.company,config.affiliate])).digest('hex');
const dir=config.directory;
const origin=new URL(await page.url()).origin;
if(!config.existingHttp && !origin.startsWith('https://'))throw Error('SHYS 需用户确认当前已登录的 HTTP 页面');
for(const [report,start,end] of config.plan){
  if(new URL(await page.url()).origin!==origin)throw Error('SHYS 网址变动，停止本批');
  const target=path.join(dir,report+'_'+start+'_'+end+'.json');
  const args={report,start,end,company:config.company,affiliate:config.affiliate};
  const projection=await collectPage(page,args);
  const data=JSON.stringify({...projection,scope});
  const file=await fs.open(target,'wx',0o600);
  try{await file.writeFile(data);await file.sync();}finally{await file.close();}
  console.log('EGO_SHYS_RECEIPT:'+JSON.stringify({report,start,end,rows:projection.total,
    sha256:crypto.createHash('sha256').update(data).digest('hex')}));
}
