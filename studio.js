const $=s=>document.querySelector(s), main=$('main'), modal=$('dialog'), token=location.hash.slice(1)
let s={}, page=0, timer, pollTimer, pollSeq=0, pollInFlight=false, openDetailId=null, showArchived=false, onlyAttention=false, busy=false, es=null, sseDebounce=null, sseRetryTimer=null, sseTargetVer=0, seenInit=false
let notifyOn=(()=>{try{return localStorage.getItem('synapse_notify')==='1'}catch(_){return false}})()
const notifiedKeys=new Set()
const needsAttention=t=>Boolean(t&&!t.archived&&(t.state==='awaiting_user'||t.plan_status==='converged'))
function maybeNotify(list){
 const items=(list||[]).filter(needsAttention)
 const currentKeys=new Set(items.map(t=>t.id+':'+t.state+':'+(t.plan_status||'')))
 for(const k of Array.from(notifiedKeys))if(!currentKeys.has(k))notifiedKeys.delete(k)
 if(!seenInit){currentKeys.forEach(k=>notifiedKeys.add(k));seenInit=true;return}
 if(!notifyOn||typeof Notification==='undefined'||Notification.permission!=='granted')return
 for(const t of items){
  const k=t.id+':'+t.state+':'+(t.plan_status||'')
  if(notifiedKeys.has(k))continue
  notifiedKeys.add(k)
  try{new Notification('Synapse Studio 待你拍板',{body:t.project+' · '+t.title})}catch(_){}
 }
}
function scheduleSseCatchup(){
 if(busy||pollInFlight||sseDebounce)return
 if(sseTargetVer&&sseTargetVer>s.version){
  sseDebounce=setTimeout(()=>{
   sseDebounce=null
   if(busy||pollInFlight||(sseTargetVer&&sseTargetVer<=s.version))return
   refreshState()
  },120)
 }
}
async function refreshState(){
 if(busy||pollInFlight)return
 pollInFlight=true
 const mySeq=pollSeq
 const ctl=new AbortController(), abortTimer=setTimeout(()=>ctl.abort(),15000)
 try{
  const res=await fetch('/api',{method:'POST',headers:{'X-Session':token},body:JSON.stringify({action:'view',version:s.version}),signal:ctl.signal})
  if(!res.ok||mySeq!==pollSeq)return
  const r=await res.json()
  if(mySeq!==pollSeq)return
  if(r.version>s.version){
   const keepId=modal.open&&!modal.querySelector('form')?openDetailId:null
   s=r
   maybeNotify(r.tasks)
   render()
   if(keepId&&s.tasks?.some(t=>t.id===keepId))detail(keepId)
  }else if(r.version===s.version&&!(r.async_tasks||[]).some(id=>r.tasks?.some(t=>t.id===id&&t.state==='running'))&&!(r.dag_active||[]).length&&pollTimer){
   clearInterval(pollTimer);pollTimer=null
  }
 }catch(_){}
 finally{clearTimeout(abortTimer);pollInFlight=false;scheduleSseCatchup()}
}
function disconnectEvents(){
 clearTimeout(sseDebounce);sseDebounce=null
 clearTimeout(sseRetryTimer);sseRetryTimer=null
 if(es){try{es.close()}catch(_){}es=null}
}
function connectEvents(){
 if(!s.root||typeof EventSource==='undefined'){disconnectEvents();return}
 if(es)return
 try{
  es=new EventSource('/api/events?session='+encodeURIComponent(token))
  const onEv=e=>{
   let d={};try{d=JSON.parse(e.data||'{}')}catch(_){}
   const v=Number(d.version||0)
   if(v&&v<=s.version)return
   if(v>sseTargetVer)sseTargetVer=v
   clearTimeout(sseDebounce);sseDebounce=null
   scheduleSseCatchup()
  }
  es.addEventListener('connected',onEv)
  es.addEventListener('state_changed',onEv)
  es.onerror=()=>{
   if(es&&es.readyState===EventSource.CLOSED){
    es=null
    if(!sseRetryTimer&&s.root)sseRetryTimer=setTimeout(()=>{sseRetryTimer=null;connectEvents()},5000)
   }
  }
 }catch(_){es=null}
}
window.addEventListener('beforeunload',disconnectEvents)
const names=['工作概览','任务中心','Agent 管理','协作记录','工作站管理','备份与迁移','讨论流']
const icons=['M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z','M5 3h14v18H5zM8 9h8M8 14h8','M16 21v-3a7 5 0 0 0-14 0v3M13 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M17 4q7 4 0 7M18 14q5 1 4 7','M3 11a9 9 0 1 1 2 7M3 4v7h6M12 7v6l4 2','M2 4h20v13H2zM12 17v4M7 21h10','M4 10v11h16V10M2 4h20v6H2zM9 14h6','M3 5h5v14H3zM10 5h5v14h-5zM17 5h4v14h-4z']
let streamTaskId='', streamData=null, streamSelEvId='', streamRightTab='trace'
const states={pending:'待处理',authorized:'已授权',running:'执行中',paused:'已暂停',awaiting_user:'待确认',merged:'已完成',active:'可用',disabled:'停用',unavailable:'不可用'}
const esc=v=>String(v??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;')
const btn=(label,op,value='',cls='')=>`<button type="button" class="${cls}" data-op="${op}" data-value="${esc(value)}">${esc(label)}</button>`
const primary=(label,op,value)=>btn(label,op,value,'primary')
const tag=x=>`<em class="${x}">${states[x]}</em>`
const field=(label,name,value='',extra='required')=>`<label>${label}<input name="${name}" value="${esc(value)}" ${extra}></label>`
const options=(list,val)=>list.map(x=>`<option value="${esc(x)}" ${val===x?'selected':''}>${esc(Object.hasOwn(states,x)?states[x]:x)}</option>`).join('')
const select=(label,name,list,val)=>`<label>${label}<select required name="${name}">${options(list,val)}</select></label>`
const active=()=>s.agents.filter(a=>a.state==='active').map(a=>a.name)
const card=body=>'<section class="card">'+body+'</section>'
const base=p=>p.split(/[\\/]/).pop()
function message(txt){clearTimeout(timer);$('#notice').textContent=txt;timer=setTimeout(()=>$('#notice').textContent='',4500)}
function show(title,html){
 openDetailId=null
 modal.innerHTML='<div class="row between"><h2>'+esc(title)+'</h2>'+btn('关闭','close','','link')+'</div><div class="error"></div>'+html
 if(!modal.open)modal.showModal()
 modal.scrollTop=0
}
function syncPoll(){
 const hasAsync=Boolean(s.root&&((s.async_tasks||[]).some(id=>s.tasks?.some(t=>t.id===id&&t.state==='running'))||(s.dag_active||[]).length>0))
 if(hasAsync&&!pollTimer){
  pollTimer=setInterval(()=>refreshState(),1000)
 }else if(!hasAsync&&pollTimer){
  clearInterval(pollTimer);pollTimer=null
 }
 connectEvents()
}
function form(title,action,body,label='保存',id=''){
 show(title,`<form data-action="${action}">${id?'<input type="hidden" name="id" value="'+esc(id)+'">':''}${body}<button class="primary">${label}</button></form>`)
}
async function api(action,data={}){
 if(busy)return
 busy=true
 pollSeq++
 try{
 const res=await fetch('/api',{method:'POST',headers:{'X-Session':token},body:JSON.stringify({...data,action,version:s.version})})
 if(!res.ok)throw Error('会话失效，请使用启动窗口中的地址重新打开')
 const r=await res.json()
 if(action==="scan" && r.report){showReport(r.report);return}
 if(action==='quit'&&!r.error){disconnectEvents();modal.close();document.body.innerHTML='<main><h1>协同工坊已退出</h1><p>可以关闭此标签页。</p></main>';return}
 pollSeq++
 s=r
 if(s.version>=sseTargetVer){clearTimeout(sseDebounce);sseDebounce=null}
 if(r.tasks)maybeNotify(r.tasks)
 if(r.warning)message(r.warning)
 if(r.error){render();if(action==='dispatch'&&s.tasks?.some(t=>t.id===data.id))detail(data.id);if(r.error.includes('刷新页面'))modal.close();throw Error(r.error)}
 modal.close()
 if(r.stream){streamData=r.stream;if(r.stream.events&&!r.stream.events.some(e=>e.id===streamSelEvId))streamSelEvId=r.stream.events[r.stream.events.length-1]?.id||''}
 if(['open','recent','create','restore','demo'].includes(action)){page=0;streamTaskId='';streamData=null}
 render()
 if(r.health){
  const h=r.health,b=h.backups||{},ls=h.ledger_stats||{}
  const body='<p><b>'+(h.ok?'✅ 工作站健康':'⚠️ 发现异常')+'</b></p>'
   +'<p>SQLite 完整性：<code>'+(h.sqlite_integrity?'ok':'FAIL')+'</code> · 身份绑定：<code>'+(h.identity_match?'ok':'FAIL')+'</code> · 路径安全：<code>'+(h.paths_safe?'ok':'FAIL')+'</code></p>'
   +'<p>账本统计：共 '+esc(ls.total_tasks)+' 个任务（活跃 '+esc(ls.active_tasks)+' / 已完成 '+esc(ls.merged_tasks)+' / 已归档 '+esc(ls.archived_tasks)+'），主库 '+esc(ls.db_bytes)+' B</p>'
   +'<p>备份自检：正常 '+esc(b.healthy)+' / 已检 '+esc(b.checked)+'（总计 '+esc(b.total)+'）</p>'
   +(h.issues&&h.issues.length?'<h3>异常明细</h3>'+h.issues.map(x=>'<p><code>'+esc(x)+'</code></p>').join(''):'<p>未发现损坏证据或异常备份。</p>')
  show('工作站健康与备份自检',body)
 }
 else if(r.compact){
  const c=r.compact
  show('账本压缩完成','<p><b>'+(c.integrity_ok?'✅ 压缩并校验通过':'⚠️ 校验异常')+'</b></p><p>任务保留：'+esc(c.task_count)+' 项（零删除）</p><p>主库体积：'+esc(c.before_bytes)+' B → '+esc(c.after_bytes)+' B（释放 '+esc(c.saved_bytes)+' B）</p>')
 }
 else if(r.output)show('操作完成','<p>已保存到</p><pre>'+esc(r.output)+'</pre>'+(r.audit_export?'<p><small>格式：'+esc(r.audit_export.format)+' · sha256:'+esc(r.audit_export.sha256.slice(0,16))+' · '+esc(r.audit_export.bytes)+' B</small></p>':''))
 else if(r.candidates)show('请选择原任务',r.candidates.map(t=>btn(t.project+' · '+t.title+' · '+t.id.slice(0,8),'detail',t.id)).join('')||'未找到原任务，未创建新单。')
 else if(r.selected)detail(r.selected,r.receipt)
 else if(['edit','remove','add'].includes(action))message('成员配置已保存')
 }catch(e){if(modal.open)modal.querySelector('.error').textContent=e.message;else message(e.message)}
 finally{busy=false;scheduleSseCatchup()}
}
function stations(recentOnly=false){
 return (recentOnly?'':'<div class="row space">'+primary('新建工作站','create')+btn('打开已有工作站','open')+btn('体验模式','demo')+'</div>')+card('<h2>最近使用</h2>'+ (s.recent.map(p=>'<div class="person"><div><b>'+esc(base(p))+'</b><small>'+esc(p)+'</small></div>'+(s.root&&p===s.root?'<em>当前</em>':btn('打开','recent',p))+'</div>').join('')||'<p>暂无记录。可新建工作站，或打开已有的独立站点目录。</p>'))
}
function person(a,edit){
 return '<div class="person"><span class="avatar">'+esc(Array.from(a.name)[0])+'</span><div><b>'+esc(a.name)+'</b><small>'+esc(a.roles.join(' · '))+' / '+esc(a.adapter)+'</small></div>'+tag(a.state)+(edit?btn('编辑','edit',a.name,'link'):'')+'</div>'
}
function tasks(list){
 return list.map(t=>`<button class="task" data-op="detail" data-value="${esc(t.id)}"><span>${esc(t.title)}<small>${esc(t.project)}　/　${esc(t.coordinator)}</small></span><span>${t.progress}%<progress value="${t.progress}" max="100"></progress></span>${tag(t.state)}</button>`).join('')||'<p class="space">暂无匹配任务</p>'
}
function render(){
 $('nav').innerHTML=s.root?names.map((n,i)=>`<button data-op="page" data-value="${i}" class="${page===i?'active':''}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="${icons[i]}"/></svg>${n}</button>`).join(''):''
 if(!s.root){main.innerHTML='<div class="intro"><section class="hero"><img src="/logo.svg" alt=""><h1>欢迎使用协同工坊</h1><p>创建独立的本地工作站，或用示例任务体验一次跨成员交接。</p><div class="row">'+primary('新建工作站','create')+btn('体验模式','demo')+'</div></section>'+card('<div class="row between"><b>本地环境已就绪</b><em>Python · SQLite</em>'+btn('环境检测','scan')+btn('打开已有工作站','open')+btn('恢复备份','restore')+'</div>')+'<div class="space">'+stations(true)+'</div></div>';return}
 const ts=s.tasks,as=s.agents,attCount=ts.filter(needsAttention).length,visibleTs=ts.filter(t=>(showArchived||!t.archived)&&(!onlyAttention||needsAttention(t))),archivedCount=ts.filter(t=>t.archived).length,count=x=>ts.filter(t=>t.state===x).length
 let html='<header><div><small>'+esc(base(s.root))+(s.demo?'　/　临时体验，退出后清空':'　/　本地工作站')+'</small><h1>'+names[page]+'</h1></div><div class="row">'+(attCount||onlyAttention?btn('待拍板 ('+attCount+')','toggle_attention','',onlyAttention?'attention-btn is-on':'attention-btn'):'')+btn('提醒:'+(notifyOn?'开':'关'),'toggle_notify','',notifyOn?'notify-btn is-on':'notify-btn')+btn('切换工作站','page','4')+(page<2?primary('＋ 新建任务','new'):page===2?btn('环境检测','scan')+primary('＋ 添加成员','add'):'')+'</div></header>'
 if(page===0){
 html+='<div class="stats">'+[['可用成员',active().length+' / '+as.length],['执行中',count('running')],['等待确认',count('awaiting_user')],['已完成',count('merged')]].map(([k,v])=>card('<small>'+k+'</small><b>'+v+'</b>')).join('')+'</div><div class="split">'+card('<div class="row between"><h2>最近创建</h2>'+btn('全部任务 →','page','1','link')+'</div>'+tasks(ts.filter(t=>!t.archived).slice(0,6)))+card('<h2>Agent 团队</h2>'+as.map(a=>person(a,false)).join(''))+'</div>'
 }
 if(page===1)html+=card('<div class="row space"><input id="search" placeholder="搜索任务、项目、协调者或编号"><select id="filter"><option value="">全部状态</option>'+options(Object.keys(states).slice(0,6))+'</select>'+(onlyAttention?btn('仅看待拍板 ×','toggle_attention','','link'):'')+(archivedCount?btn((showArchived?'隐藏':'显示')+'已归档 ('+archivedCount+')','toggle_archived','','link'):'')+'</div><div id="list">'+tasks(visibleTs)+'</div>')
 if(page===2)html+='<div class="grid">'+as.map(a=>card(person(a,true)+'<p>'+esc(a.capabilities.join(' · ')||'未设置能力')+'</p>')).join('')+'</div>'
 if(page===3)html+=card(ts.filter(t=>t.checkpoints.length+t.coordinator_history.length).map(t=>tasks([t])+historyOf(t)).join('')||'还没有交接或进度记录。')
 if(page===4)html+=card('<div class="row between"><div><h2>当前工作站</h2>'+esc(s.root)+'<small>'+s.identity+'</small></div>'+btn('健康自检','health')+'</div>')+stations()
 if(page===5)html+='<div class="grid">'+card('<h2>成员配置</h2><p>只导出成员、状态与能力，不含任务。新建工作站时可导入。</p>'+btn('导出配置','export'))+card('<h2>任务快照</h2><p>包含成员和任务账本，不含交付文件。仅恢复到新目录。</p><div class="row">'+primary('创建备份','backup')+btn('恢复备份','restore')+'</div>')+card('<h2>审计与账本维护</h2><p>导出完整审批时间线与产物 SHA-256 证据链，或执行只读健康自检与人工压缩。</p><div class="row">'+btn('导出审计报告 (MD)','audit_export_md')+btn('导出审计数据 (JSON)','audit_export_json')+btn('健康与备份自检','health')+btn('压缩账本','compact')+'</div>')+'</div>'+card('当前目录　'+esc(s.root)+(s.demo?'　体验数据及备份会在退出后删除。':''))
 if(page===6)html+=renderStreamPage(visibleTs)
 main.innerHTML=html
 syncPoll()
}
function renderStreamPage(ts){
 if(!streamTaskId&&ts.length)streamTaskId=ts[0].id
 const evs=(streamData&&streamData.task_id===streamTaskId&&Array.isArray(streamData.events))?streamData.events:[]
 const selEv=evs.find(e=>e.id===streamSelEvId)||evs[evs.length-1]||null
 const left='<section class="card stream-col"><h2>任务树 ('+ts.length+')</h2><div class="stream-list">'+(ts.map(t=>`<button type="button" class="stream-item ${t.id===streamTaskId?'on':''}" data-op="stream_select" data-value="${esc(t.id)}"><b>${esc(t.title)}</b><small>${esc(t.project)} · ${esc(t.coordinator)} · ${esc(states[t.state]||t.state)}</small></button>`).join('')||'<p>暂无任务</p>')+'</div></section>'
 const mid='<section class="card stream-col"><div class="row between"><h2>Coordinator 讨论流</h2><div class="row">'+btn('刷新流','stream_reload',streamTaskId)+primary('标记通过','stream_approve_ok',streamTaskId)+btn('标记驳回','stream_approve_no',streamTaskId)+'</div></div><div class="stream-feed">'+(evs.map(e=>`<article class="stream-ev ${selEv&&selEv.id===e.id?'on':''}" data-op="stream_ev" data-value="${esc(e.id)}"><div class="row between"><b>${esc(e.agent)} · ${esc(e.kind)}</b><small>${esc(e.gate_result||e.status)} · ${esc((e.ts||'').slice(0,19))}</small></div><div>${esc(e.title)}</div><pre class="stream-pre">${esc(e.summary||'')}</pre></article>`).join('')||'<p>点击左侧任务加载讨论流，或在下方发消息。</p>')+'</div><div class="row space"><input id="stream-input" placeholder="发送讨论消息或审批备注（严禁自动 merge/push/tag）">'+primary('发送','stream_send',streamTaskId)+'</div></section>'
 const rightBody=streamRightTab==='jsonl'?`<pre class="stream-code">${esc(streamData?.jsonl||'')}</pre>`:`<pre class="stream-code">${esc(selEv?JSON.stringify(selEv,null,2):'点击中间事件查看 Trace')}</pre>`
 const right='<section class="card stream-col"><div class="row space">'+btn('Trace','stream_rtab','trace',streamRightTab==='trace'?'primary':'')+btn('JSONL','stream_rtab','jsonl',streamRightTab==='jsonl'?'primary':'')+'</div>'+rightBody+'</section>'
 return '<div class="stream-3col">'+left+mid+right+'</div>'
}
function historyOf(t){
 return t.coordinator_history.map(h=>'<p>'+esc(h.from+' → '+h.to+' · '+h.reason)+'<small>'+esc(h.time)+'</small></p>').join('')+t.checkpoints.map(c=>'<p>'+esc(c.actor+' · '+c.progress+'% · '+c.done)+'</p>').join('')
}
function evidenceOf(t){
 const ev=t.evidence||{}, arts=ev.artifacts||[], tr=ev.test_receipt, ma=t.merge_audit
 if(!arts.length&&!tr&&!ma)return ''
 const evLabels={verified:'已校验',unverified:'未校验',missing:'缺失',mismatch:'已篡改',passed:'测试通过',failed:'测试失败',stale:'测试过期',tampered:'报告被篡改'}
 let h='<h3 class="space">产物与测试证据</h3>'
 if(arts.length){
  h+=arts.map(a=>'<p><em>'+esc(evLabels[a.status]||a.status)+'</em> <code>'+esc(a.path)+'</code>'+(a.sha256?' <small>sha256:'+esc(a.sha256.slice(0,12))+(a.size!=null?' · '+a.size+'B':'')+'</small>':'')+'</p>').join('')
 }
 if(tr){
  h+='<p><em>'+esc(evLabels[tr.status]||tr.status)+'</em> <code>'+esc(tr.command)+'</code> <small>exit='+esc(tr.exit_code)+' · '+esc(tr.passed)+' passed / '+esc(tr.failed)+' failed'+(tr.report_sha256?' · report:'+esc(tr.report_sha256.slice(0,12)):'')+'</small></p>'
 }
 if(ma){
  h+='<p><small>完成审计：'+(ma.has_verified_evidence?'已核验产物 '+esc(ma.verified_artifacts)+' 项'+(ma.test_status?' · 测试 '+esc(ma.test_status):''):'无结构化产物')+(ma.override_reason?' · 人工豁免：'+esc(ma.override_reason):'')+'</small></p>'
 }
 return h
}
function discussionOf(t){
 const list=t.discussion||[]
 if(!list.length)return ''
 const stanceLabels={propose:'提议',critique:'评审',revise:'修订',approve:'同意'}
 return '<h3 class="space">讨论记录</h3>'+list.map(d=>'<p><em>R'+esc(d.round)+' · '+esc(stanceLabels[d.stance]||d.stance)+'</em> <b>'+esc(d.actor)+'</b>：'+esc(d.content)+'</p>').join('')
}
function dagSvgOf(plan,children){
 const nodes=children.length?children.map(c=>({id:c.id,key:c.plan_key||c.id.slice(0,6),title:c.title||'',actor:c.coordinator||'',state:c.state||'pending',deps:c.depends_on||[]})):((plan&&Array.isArray(plan.subtasks))?plan.subtasks.map(st=>({id:'',key:st.key,title:st.title||'',actor:st.assignee||'',state:'pending',deps:st.depends_on||[]})):[])
 if(!nodes.length||nodes.length>30)return ''
 const byKey=new Map(),idToKey=new Map()
 nodes.forEach(n=>{byKey.set(n.key,n);if(n.id)idToKey.set(n.id,n.key)})
 if(byKey.size!==nodes.length)return ''
 const normDeps=new Map(),inDeg=new Map(),outs=new Map()
 for(const n of nodes){inDeg.set(n.key,0);outs.set(n.key,[])}
 for(const n of nodes){
  if(!Array.isArray(n.deps))return ''
  const ds=[]
  for(const d of n.deps){
   if(typeof d!=='string')return ''
   const dk=byKey.has(d)?d:(idToKey.get(d)||'')
   if(!dk||dk===n.key||!byKey.has(dk))return ''
   if(!ds.includes(dk)){ds.push(dk);outs.get(dk).push(n.key);inDeg.set(n.key,inDeg.get(n.key)+1)}
  }
  normDeps.set(n.key,ds)
 }
 const q=[],depth=new Map()
 for(const n of nodes)if(inDeg.get(n.key)===0){q.push(n.key);depth.set(n.key,0)}
 let seen=0
 while(q.length){
  const k=q.shift();seen++
  for(const nxt of outs.get(k)){
   depth.set(nxt,Math.max(depth.get(nxt)||0,(depth.get(k)||0)+1))
   inDeg.set(nxt,inDeg.get(nxt)-1)
   if(inDeg.get(nxt)===0)q.push(nxt)
  }
 }
 if(seen!==nodes.length)return ''
 const layers=[]
 for(const n of nodes){const d=depth.get(n.key)||0;if(!layers[d])layers[d]=[];layers[d].push(n)}
 const nw=156,nh=58,gx=52,gy=22,px=16,py=16
 const maxRows=Math.max(...layers.map(l=>l.length),1)
 const w=px*2+layers.length*nw+Math.max(0,layers.length-1)*gx
 const h=py*2+maxRows*nh+Math.max(0,maxRows-1)*gy
 const pos=new Map()
 layers.forEach((col,ci)=>{
  const colH=col.length*nh+Math.max(0,col.length-1)*gy
  const offY=Math.round((h-colH)/2)
  col.forEach((n,ri)=>pos.set(n.key,{x:px+ci*(nw+gx),y:offY+ri*(nh+gy)}))
 })
 const markerId='dag-arrow'
 let edgesSvg='',nodesSvg=''
 for(const n of nodes){
  const to=pos.get(n.key)
  for(const dk of normDeps.get(n.key)){
   const fr=pos.get(dk),x1=fr.x+nw,y1=fr.y+nh/2,x2=to.x,y2=to.y+nh/2,cx=Math.round((x1+x2)/2)
   edgesSvg+='<path class="dag-edge" data-from="'+esc(dk)+'" data-to="'+esc(n.key)+'" d="M'+x1+','+y1+' C'+cx+','+y1+' '+cx+','+y2+' '+x2+','+y2+'" marker-end="url(#'+markerId+')"/>'
  }
 }
 const clip=(str,n)=>{const a=Array.from(String(str||''));return a.length>n?a.slice(0,n-1).join('')+'…':a.join('')}
 for(const n of nodes){
  const p=pos.get(n.key),label=clip(n.title.replace(/^\[[^\]]+\]\s*/,''),12)
  nodesSvg+='<g class="dag-node dag-'+esc(n.state)+'" data-op="dag_focus" data-key="'+esc(n.key)+'" data-value="'+esc(n.id)+'" transform="translate('+p.x+','+p.y+')"><title>'+esc(n.key+' · '+n.title+' ('+n.actor+')')+'</title><rect width="'+nw+'" height="'+nh+'" rx="10"/><circle class="dag-dot" cx="14" cy="18" r="4"/><text class="dag-key" x="24" y="22">'+esc(clip(n.key,10))+'</text><text class="dag-actor" x="'+(nw-10)+'" y="22" text-anchor="end">'+esc(clip(n.actor,7))+'</text><text class="dag-title" x="10" y="42">'+esc(label)+'</text></g>'
 }
 return '<div class="dag-wrap"><svg class="dag-svg" viewBox="0 0 '+w+' '+h+'" width="'+w+'" height="'+h+'" role="img" aria-label="DAG 拓扑图"><defs><marker id="'+markerId+'" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#94a3b8"/></marker></defs>'+edgesSvg+nodesSvg+'</svg></div>'
}
function planOf(t){
 const ps=t.plan_status||'none', plan=t.plan, children=(s.tasks||[]).filter(x=>x.parent_id===t.id)
 if(ps==='none'&&!plan&&!children.length)return ''
 const psLabels={none:'无计划',draft:'草稿待批',converged:'讨论收敛待批',approved:'自动派工中',paused:'已暂停',completed:'全部完成',aborted:'已中止'}
 let h='<h3 class="space">拆单计划与子任务</h3><div class="row"><em>'+esc(psLabels[ps]||ps)+'</em>'+(t.plan_sha256?'<small>sha256:'+esc(t.plan_sha256.slice(0,12))+'</small>':'')+'</div>'
 h+=dagSvgOf(plan,children)
 if(plan&&Array.isArray(plan.subtasks)&&!children.length){
  h+=plan.subtasks.map(st=>'<p><code>'+esc(st.key)+'</code> '+esc(st.title)+' <small>→ '+esc(st.assignee)+(Array.isArray(st.depends_on)&&st.depends_on.length?' · 依赖 '+esc(st.depends_on.join(',')):'')+'</small></p>').join('')
 }
 if(children.length)h+=tasks(children)
 let btns=''
 if(['draft','converged','paused'].includes(ps)&&plan)btns+=primary('批准计划并自动派工','approve_plan',t.id)
 if(ps==='approved')btns+=btn('暂停计划','pause_plan',t.id)+btn('中止计划','abort_plan',t.id)
 else if(ps==='paused')btns+=btn('中止计划','abort_plan',t.id)
 if(btns)h+='<div class="row space">'+btns+'</div>'
 return h
}
function detail(id,receipt){
 const t=s.tasks.find(t=>t.id===id),st=t.state,valid=active().includes(t.coordinator),isAsync=st==='running'&&(s.async_tasks||[]).includes(id)
 let body='<small>'+esc(t.project+' / '+t.coordinator+' / '+t.id)+'</small><div class="row">'+tag(st)+'<b>'+t.progress+'%</b></div><p>'+esc(t.done)+'</p><p>'+esc(t.next_step)+'</p>'
 if(!receipt && st==='running' && s.agents.find(a=>a.name===t.coordinator)?.adapter==='manual')receipt={text:JSON.stringify(t,null,2)}
 if(receipt)body+='<pre>'+esc(receipt.text||(receipt.status==='dispatched_async'?'已提交后台 CLI（dispatch_id='+(receipt.dispatch_id||'')+'），完成后自动回收':(receipt.result_path?receipt.path+'\n结果回收路径：'+receipt.result_path:receipt.path)||(receipt.outcome?'已回收：'+receipt.outcome+' ('+receipt.progress+'%)':'模拟派发成功')))+'</pre>'
 if(isAsync&&(!receipt||receipt.status!=='dispatched_async'))body+='<pre>后台 CLI 执行中，完成后自动回收；暂停将放弃本次后台回执。</pre>'
 body+='<div class="row">'
 if(valid){
 if(t.progress===100&&['pending','paused','authorized'].includes(st))body+=primary('提交已有成果复核','review',id)
 else if(['pending','paused'].includes(st))body+=primary('授权此任务','authorize',id)
 if(st==='authorized'&&t.progress<100)body+=primary('开始派发','dispatch',id)
 if(st==='running')body+=isAsync?btn('暂停（放弃后台回执）','pause',id):btn('回收结果','collect',id)+btn('保存断点','pause',id)+primary('提交验收','deliver',id)
 if(st==='awaiting_user')body+=primary('人工确认完成','merge',id)+btn('严格核验完成','merge_strict',id)
 }
 if(st==='merged')body+=btn(t.archived?'取消归档':'归档任务',t.archived?'unarchive':'archive',id)
 if(st!=='merged'&&!t.parent_id&&['none','draft','converged'].includes(t.plan_status||'none')&&active().length&&Array.isArray(s.workflows)&&s.workflows.length)body+=btn('套用协同模板','apply_workflow',id)
 if(st!=='merged'&&(!valid||['pending','paused','authorized'].includes(st)))body+=btn(valid?'交接协调者':'恢复任务',valid?'handoff':'recover',id)
 body+=btn('导出审计','audit_export_task',id)
 show(t.title,body+'</div>'+evidenceOf(t)+discussionOf(t)+planOf(t)+'<h3 class="space">协作记录</h3>'+(historyOf(t)||'暂无记录'))
 openDetailId=id
}
document.addEventListener('input',e=>{
 if(['search','filter'].includes(e.target.id))$('#list').innerHTML=tasks(s.tasks.filter(t=>(showArchived||!t.archived)&&(!onlyAttention||needsAttention(t))&&(!$('#filter').value||t.state===$('#filter').value)&&[t.id,t.project,t.title,t.coordinator].join(' ').toLowerCase().includes($('#search').value.toLowerCase())))
})
document.addEventListener('click',e=>{
 const b=e.target.closest('[data-op]');if(!b)return
 const {op,value:v}=b.dataset
 if(op==='close')return modal.close()
 if(op==='page'){page=+v;render();return}
 if(op==='toggle_archived'){showArchived=!showArchived;render();return}
 if(op==='toggle_attention'){onlyAttention=!onlyAttention;if(onlyAttention)page=1;render();return}
 if(op==='toggle_notify'){
  notifyOn=!notifyOn
  try{localStorage.setItem('synapse_notify',notifyOn?'1':'0')}catch(_){}
  if(notifyOn){
   if(typeof Notification==='undefined'){message('当前浏览器不支持桌面通知，已保留顶栏角标提醒')}
   else if(Notification.permission==='default'){Notification.requestPermission().then(p=>{if(p!=='granted')message('未授予桌面通知权限，已保留顶栏角标提醒')}).catch(()=>{})}
   else if(Notification.permission!=='granted'){message('桌面通知权限已关闭，已保留顶栏角标提醒')}
  }
  render();return
 }
 if(op==='dag_focus'){
  const k=b.dataset.key,wrap=b.closest('.dag-wrap')
  if(wrap){
   wrap.querySelectorAll('.dag-node').forEach(n=>n.classList.toggle('is-active',n.dataset.key===k))
   wrap.querySelectorAll('.dag-edge').forEach(ed=>ed.classList.toggle('is-active',ed.dataset.from===k||ed.dataset.to===k))
  }
  const row=v&&modal.querySelector('button[data-op="detail"][data-value="'+CSS.escape(v)+'"]')
  if(row){row.scrollIntoView({block:'nearest',behavior:'smooth'});row.classList.add('dag-row-hit');setTimeout(()=>row.classList.remove('dag-row-hit'),900)}
  return
 }
 if(op==='detail')return detail(v)
 if(s.demo&&['quit','recent','demo','open','restore','create'].includes(op)&&!confirm('离开体验模式会清空临时数据，继续吗？'))return
 if(op==='recent')return api('recent',{path:v})
 if(['create','restore','open'].includes(op)){
 const label={create:'新建工作站',restore:'恢复备份',open:'打开已有工作站'}[op]
 return form(label,op,field(op==='open'?'已有站点目录':'新目录（须尚未存在）','path',op==='open'?'':s.home+(s.recent.length?'/工作站 '+(s.recent.length+1):'/我的工作站'))+(op==='create'?'<label>成员模板<select name="profile"><option value="minimal">双人协作</option><option value="personal">个人团队</option><option value="office">办公团队</option><option value="import">导入成员配置</option></select></label>'+field('仅导入时填写配置文件路径','source','',''):op==='restore'?field('可信快照目录','source'):''),label)
 }
 if(op==='new')return form('新建或接续任务','submit',field('项目','project')+field('任务标题，或输入「继续 任务编号」','title')+select('协调者','actor',active()),'提交')
 if(op==='choose'){
  form('确认添加成员','add',field('成员名称','name',v,'readonly')+select('接入方式','adapter',['manual'])+field('角色','roles','','')+field('能力','capabilities','','')+'<p>仅登记手动成员，不绑定或执行发现的程序。</p>','确认添加')
  return
 }
 if(op==='add'||op==='edit'){
 const a=s.agents.find(x=>x.name===v)||{}
 form(op==='add'?'添加成员':'编辑成员',op,field('成员名称','name',v,v?'readonly':'required')+select('适配器（CLI 未绑定执行器）','adapter',['mock','manual','file','cli'],a.adapter)+field('角色，用逗号分隔','roles',a.roles?.join(', '),'')+field('能力，用逗号分隔','capabilities',a.capabilities?.join(', '),'')+(v?select('状态','state',['active','paused','disabled','unavailable'],a.state):''))
 if(v)modal.insertAdjacentHTML('beforeend',btn('移除成员','remove',v,'link'));return
 }
 if(op==='handoff'||op==='recover'){
 const choices=active().filter(x=>x!==s.tasks.find(t=>t.id===v).coordinator)
 if(!choices.length){modal.querySelector('.error').textContent='请先在 Agent 管理中启用其他成员';return}
 return form('确认交接',op,select('接任成员','target',choices)+field('交接原因','reason')+'<p>请确认原执行已停止。接任后需重新授权。</p>','确认交接',v)
 }
 if(op==='collect'){
 const t=s.tasks.find(x=>x.id===v),ad=s.agents.find(a=>a.name===t.coordinator)?.adapter
 const hint=ad==='file'?'<p>留空将自动读取交付目录中的 <code>'+esc(t.active_dispatch||'')+'.result.json</code>，也可直接粘贴结果 JSON：</p>':'<p>粘贴标准结果 JSON（含 outcome、done，暂停时含 progress 和 next_step）：</p>'
 return form('回收执行结果','collect',hint+'<label>结果 JSON'+(ad==='file'?'（可选）':'')+'<textarea name="result" rows="6" '+(ad==='file'?'':'required')+' placeholder=\'{"outcome":"deliver","done":"已完成"}\'></textarea></label>','确认回收',v)
 }
 if(op==='merge_strict'){
 const t=s.tasks.find(x=>x.id===v),ev=t.evidence||{},hasEv=(ev.artifacts||[]).some(a=>a.status==='verified')||(ev.test_receipt?.status==='passed')
 const hint=hasEv?'<p>检测到已校验产物或测试通过回执，将现场复核文件 sha256 后确认完成。</p>':'<p>当前未检测到结构化产物或通过的测试回执；严格模式必须填写人工豁免理由（将记入账本审计）。</p>'
 return form('严格核验完成','merge',hint+'<input type="hidden" name="require_evidence" value="1">'+field('人工豁免理由'+(hasEv?'（可选）':'（必填）'),'override_reason','',hasEv?'':'required'),'确认完成',v)
 }
 if(op==='apply_workflow'){
 const t=s.tasks.find(x=>x.id===v),wfs=Array.isArray(s.workflows)?s.workflows:[],members=active()
 if(!wfs.length||!members.length){modal.querySelector('.error').textContent='暂无可用协同模板或活跃成员';return}
 const rolesHtml=id=>{
  const wf=wfs.find(w=>w.id===id)||wfs[0]
  return '<p><small>'+esc(wf.summary)+'</small></p>'+wf.roles.map((r,idx)=>select(esc(r.label)+'（'+esc(r.key)+'）','role_'+esc(r.key),members,members[idx%members.length])).join('')
 }
 const tplSel='<label>协同模板<select name="template">'+wfs.map(w=>'<option value="'+esc(w.id)+'">'+esc(w.title+' ('+w.id+')')+'</option>').join('')+'</select></label>'
 form('套用协同模板','apply_workflow',tplSel+'<div id="wf-roles">'+rolesHtml(wfs[0].id)+'</div>'+field('目标说明（留空沿用任务标题）','goal',t?.title||'','')+'<p>仅生成草案 DAG 计划，仍须人工点击「批准计划」才会派工。</p>','生成草案 DAG',v)
 const sel=modal.querySelector('select[name="template"]')
 if(sel)sel.addEventListener('change',()=>{const box=modal.querySelector('#wf-roles');if(box)box.innerHTML=rolesHtml(sel.value)})
 return
 }
 if(op==='pause'||op==='deliver'){const isAsync=op==='pause'&&(s.async_tasks||[]).includes(v);return form(b.textContent,op,(isAsync?'<p>暂停将放弃后台 CLI 的本次回执，外部进程可能继续运行至超时。</p>':'')+field('已完成工作','done')+(op==='pause'?field('当前进度（0–99）','progress',s.tasks.find(t=>t.id===v).progress,'type="number" min="0" max="99" required')+field('下一步','next_step'):''),'确认',v)}
 if(op==='approve_plan'){
 const t=s.tasks.find(x=>x.id===v)
 if(!confirm('确认批准此拆单计划并按依赖自动派工？'))return
 return api('approve_plan',{id:v,expected_sha256:t?.plan_sha256||undefined})
 }
 if(op==='pause_plan'||op==='abort_plan'){
 if(op==='abort_plan'&&!confirm('确认中止此拆单计划？运行中的子任务将被终止。'))return
 return api(op,{id:v})
 }
 if(op==='health')return api('health')
 if(op==='stream_select'||op==='stream_reload'){streamTaskId=v;if(streamTaskId)return api('stream_events',{id:streamTaskId});return}
 if(op==='stream_ev'){streamSelEvId=v;streamRightTab='trace';render();return}
 if(op==='stream_rtab'){streamRightTab=v||'trace';render();return}
 if(op==='stream_send'){const txt=($('#stream-input')?.value||'').trim();if(!txt||!streamTaskId)return;return api('stream_post',{id:streamTaskId,text:txt})}
 if(op==='stream_approve_ok'||op==='stream_approve_no'){if(!streamTaskId)return;const note=($('#stream-input')?.value||'').trim();return api('stream_approve',{id:streamTaskId,decision:op==='stream_approve_ok'?'approved':'rejected',note})}
 if(op==='audit_export_md')return api('audit_export',{format:'markdown'})
 if(op==='audit_export_json')return api('audit_export',{format:'json'})
 if(op==='audit_export_task')return api('audit_export',{format:'markdown',id:v})
 const prompts={review:'确认沿用已有成果并提交人工复核？不会重新派发。',remove:'确认移除此成员？该名称将保留为退役身份。',authorize:'确认授权当前协调者处理此任务？',dispatch:'确认派发？文件适配器将写入本地交付目录。',merge:'确认验收完成？仅更新本地账本，不执行 Git 合并。',compact:'确认压缩账本？将执行 SQLite checkpoint 与 VACUUM，保留全部任务与证据链。',quit:'确认关闭独立工坊服务？'}
 if(prompts[op]&&!confirm(prompts[op]))return
 api(op,op==='remove'?{name:v}:{id:v})
})
modal.addEventListener('submit',e=>{
 e.preventDefault()
 const op=e.target.dataset.action,d=Object.fromEntries(new FormData(e.target))
 for(const k of ['roles','capabilities'])if(k in d)d[k]=d[k].split(/[,，]/).map(x=>x.trim()).filter(Boolean)
 if(op==='collect'){if(d.result&&d.result.trim())d.result=d.result.trim();else delete d.result}
 if(op==='apply_workflow'){
  const rm={}
  for(const k of Object.keys(d))if(k.startsWith('role_')){rm[k.slice(5)]=d[k];delete d[k]}
  d.role_map=rm
 }
 if(op==='merge'&&d.require_evidence)d.require_evidence=true
 if(op==='pause'||op==='deliver')d.progress=Number(d.progress??100)
 api(op,d)
})
api('view')

