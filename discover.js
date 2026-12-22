function showReport(report){
 const {runtime:r,tools,skipped}=report
 const source={PATH:'系统路径',common:'常用目录',SYNAPSE_AGENT_DIRS:'指定目录'}
 const labels={found:'发现候选',missing:'未发现',unknown:'无法完整检查'}
 const row=t=>{
   const exists=s.agents?.some(a=>a.name.toLowerCase()===t.name.toLowerCase())
   const action=t.status==='found'&&t.agent&&s.root?(exists?'<small>已登记</small>':btn('选择添加','choose',t.name,'link')):''
   return '<div class="person"><div><b>'+esc(t.name)+'</b><small>'+esc(t.file?t.file+' · '+source[t.source]:'')+'</small></div><em class="'+(t.status==='found'?'active':t.status==='unknown'?'paused':'pending')+'">'+labels[t.status]+'</em>'+action+'</div>'
 }
 show('环境与 Agent 发现','<p>仅检查本地文件元数据，不启动客户端。候选不代表已登录或可用。</p>'+
 '<p class="tag">'+esc(r.system==='win32'?'Windows':r.system)+' · '+r.bits+' 位　Python '+esc(r.python)+'　SQLite '+esc(r.sqlite)+'</p>'+
 (r.system!=='win32'?'<p>当前版本仅支持 Windows 客户端发现。</p>':'')+
 (skipped?'<p>部分目录已跳过，未命中项无法完整检查。</p>':'')+
 '<div class="row">'+btn('重新检测','scan')+(s.root?'':'<small>打开工作站后可选择添加成员。</small>')+'</div>'+tools.map(row).join(''))
}
