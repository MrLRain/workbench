/* 自动化管理。前端只负责展示和编辑，定时执行由服务端负责。 */
const AU_TEMPLATES = [
  ['每日简报','汇总工作区最近的变化和待跟进的事，列出今天先做什么。','weekdays','09:00','今天计划；列出待办；汇总最近 1 天','offline','sun'],
  ['每周回顾','回顾本周完成的事，列出没收尾的事和下周先做什么。','weekly','5 16:00','汇总最近 7 天；本周计划；下周计划','offline','calendar'],
  ['Issue 扫描','把新开的 Issue 分成缺陷、需求、提问，标出重复项。','weekdays','10:00','只读检查当前项目可访问的 Issue，按缺陷、需求和提问归类，标出重复项和需要回复的条目。无法访问时说明原因，不做修改。','auto','circle'],
  ['插件兼容检查','检查已安装的插件和项目依赖，列出潜在的兼容问题。','daily','10:00','只读分析当前工作区的插件和依赖版本，检查兼容性，列出证据和建议，不安装或修改文件。','auto','plugin'],
  ['主题和论文追踪','搜索关注主题的新消息和 arXiv 新论文，各列几条要点。','daily','09:00','追踪过去一天 AI Agent 的新闻与 arXiv 论文，附可核验的原始链接、日期和中文要点。无法联网时请明确说明。','auto','news'],
  ['分支和 worktree 清理','列出已合并或已关闭的本地分支和 worktree，供你确认。','weekly','5 17:00','只读查看当前仓库的本地分支和 worktree，列出可清理建议和依据，标注未提交改动。不要删除或修改任何内容。','auto','branch'],
  ['天气和出行','查看今天和接下来三天的天气，提醒带伞或加衣。','daily','07:30','查询上海今天及未来三天的天气，附数据来源和更新时间，给出出行、带伞和穿衣建议。无法获取实时数据时请说明。','auto','cloud'],
  ['一周运动计划','按照目标和每周能练的日子排好下周的运动计划。','weekly','7 20:00','以日常活动为目标，按周一、周三、周六各 30 分钟安排下周低强度运动和休息，输出一份简洁的计划。','auto','fitness']
];
const AU_STATES={active:'已开启',paused:'已暂停',ended:'已结束',all:'全部'};
const AU_ICONS={
  sun:'M2 17h20M5 21h14M6 17a6 6 0 0 1 12 0M12 3v4M3 8l3 3M21 8l-3 3',
  calendar:'M5 4h14a2 2 0 0 1 2 2v13a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2M7 2v4M17 2v4M3 9h18M9 14l2 2 4-4',
  circle:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M13 12a1 1 0 1 1-2 0 1 1 0 1 1 2 0',
  plugin:'M10 6a3 3 0 1 1 6 0h4v5a3 3 0 0 0 0 6v3H4V6zM8 13l2 2 5-5',
  news:'M4 4h16v16H4zM8 8h3v4H8zM14 8h3M14 12h3M8 16h9',
  branch:'M6 8v8m0-8a3 3 0 1 0 0-6 3 3 0 1 0 0 6m0 14a3 3 0 1 0 0-6 3 3 0 1 0 0 6m12-12a3 3 0 1 0 0-6 3 3 0 1 0 0 6m0 0c0 6-9 3-9 9',
  cloud:'M12 9a5 5 0 1 0-6 6M8 2v1M2 5l1 1M15 5l-1 1M1 11h2M8 20a4 4 0 1 1 2-7 5 5 0 0 1 9 1 3 3 0 1 1 0 6z',
  fitness:'M1 12h2M3 8h4v8H3zM7 5h3v14H7zM10 12h4M14 5h3v14h-3zM17 8h4v8h-4zM21 12h2',
  clock:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 6v6l4 2',
  search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6',
  down:'M6 9l6 6 6-6', plus:'M5 12h14M12 5v14'
};
function auIcon(name,size=17){
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${AU_ICONS[name]}"/></svg>`;
}
function auSchedule(kind,value){
  if(kind==='weekly') return '周'+'日一二三四五六日'[Number(value[0])]+' '+value.slice(2);
  return (kind==='weekdays'?'工作日 ':'每天 ')+value;
}
function auTemplates(){
  return AU_TEMPLATES.map(([title,desc,kind,value,,,icon],i)=>`<button class="au-template" onclick="auOpenNew(${i})">
    <span class="au-symbol">${auIcon(icon,18)}</span><span><b>${esc(title)}</b>
    <span class="au-desc">${esc(desc)}</span><small>${auIcon('clock',14)}${auSchedule(kind,value)}</small></span></button>`).join('');
}
function auStopPoll(){clearInterval(S.au.timer);S.au.timer=null}
async function renderAutomations(V){
  auStopPoll();
  const d=await api('/api/automations');
  if(S.view!=='automations')return;
  S.au.tab ||= 'active';
  V.innerHTML=`<section class="au">
    <div class="au-head"><h2>自动化任务</h2>
      <div class="au-create"><button onclick="auOpenNew()">${auIcon('plus',15)}新建</button>
      <button aria-label="新建选项" onclick="$('auChoices').hidden=!$('auChoices').hidden">${auIcon('down',14)}</button>
      <div id="auChoices" hidden><button onclick="auOpenNew(-1,'once')">单次任务</button><button onclick="auOpenNew(-1,'interval')">按间隔执行</button><button onclick="auOpenNew(-1,'cron')">自定义 Cron</button></div></div>
    </div>
    <div class="au-tabs" aria-label="按状态筛选">${Object.entries(AU_STATES).map(([k,v])=>`<button data-state="${k}" onclick="auFilter('${k}')">${v}</button>`).join('')}</div>
    <label class="au-search">${auIcon('search',16)}<input type="search" id="auSearch" placeholder="搜索自动化任务" aria-label="搜索自动化任务" oninput="auFilter()"></label>
    <div id="auAlert" role="status"></div>
    <div id="auList"></div>
    <section id="auHistoryCard" hidden><div class="au-head"><h3 id="auHistoryTitle"></h3><button class="btn sm" onclick="auCloseHistory()">收起</button></div><div id="auHistoryBody"></div></section>
    <section id="auRec"><h3>推荐</h3><div class="au-grid">${auTemplates()}</div></section>
    <details id="auSystem"><summary>系统内置任务 <span id="auSysCount"></span></summary><div id="auSysList"></div></details>
    <div id="auInfo"></div>
  </section>`;
  auSync(d);
  S.au.timer=setInterval(()=>{if(!document.hidden&&S.view==='automations')auRefresh()},15000);
}
function auSync(d){
  S.au.items=d.items;
  S.au.now=d.now;
  $('cntAuto').textContent=d.items.filter(a=>a.kind!=='system'&&a.enabled).length;
  $('auInfo').textContent=d.scheduler_enabled?'按本机时间执行 · 需保持工作台服务运行 · 离线错过的任务会在下次启动时补跑一次。':'调度服务已关闭，当前只能手动执行。';
  $('auInfo').classList.toggle('disabled',!d.scheduler_enabled);
  auFilter();
  if(S.au.sel)auLoadHistory(S.au.sel,false);
}
async function auRefresh(){
  const target=$('auList');
  if(!target)return;
  const rev=S.au.rev=(S.au.rev||0)+1;
  try{
    const d=await api('/api/automations');
    if(S.view==='automations'&&target===$('auList')&&rev===S.au.rev)auSync(d);
  }catch(e){auMessage(e.message)}
}
function auMessage(msg){
  if(!$('auAlert'))return;
  $('auAlert').textContent=msg;
  clearTimeout(S.au.notice);
  S.au.notice=setTimeout(()=>{if($('auAlert'))$('auAlert').textContent=''},5000);
}
function auFilter(tab){
  if(tab){S.au.tab=tab;auCloseHistory()}
  const q=$('auSearch').value.trim().toLowerCase();
  document.querySelectorAll('.au-tabs button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.state===S.au.tab)));
  const matches=a=>(a.name+' '+a.prompt+' '+a.sched_text).toLowerCase().includes(q);
  const rows=S.au.items.filter(a=>a.kind!=='system'&&matches(a)&&(S.au.tab==='all'||a.state===S.au.tab)).reverse();
  const system=S.au.items.filter(a=>a.kind==='system'&&matches(a));
  $('auList').innerHTML=rows.length?rows.map(auItemHtml).join(''):`<div class="au-empty">
    <svg viewBox="0 0 124 108" width="116" height="102" aria-hidden="true">
    <path fill="currentColor" opacity=".17" d="M17 69C-1 38 24 12 59 23c17 6 42-1 54 22 10 18-4 46-27 46S31 95 17 69Z"/>
    <ellipse cx="60" cy="101" rx="32" ry="2.4" fill="currentColor" opacity=".32"/>
    <g fill="currentColor"><rect x="29" y="19" width="55" height="67" rx="6" transform="rotate(-7 56 53)"/>
    <rect x="36" y="13" width="58" height="67" rx="6" fill="var(--wb-paper)"/>
    <path d="M47 32h6v5h-6zm0 13h6v5h-6zm0 13h6v5h-6zm11-25h25v4H58zm0 13h25v4H58zm0 13h14v4H58z"/></g>
    <g stroke="currentColor" fill="var(--wb-paper)" stroke-width="3.5"><circle cx="92" cy="69" r="16"/><path d="M92 60v10l7 4"/></g>
    <path d="M14 81h6m-3-3v6M94 5h5m-2-2v5m9 15h6m-3-3v6" stroke="currentColor"/></svg>
    <p>${q?'没有匹配的自动化任务':S.au.tab==='all'?'还没有自动化任务':'没有'+AU_STATES[S.au.tab]+'的自动化任务'}</p>
    ${q?'<button class="btn" onclick="auClear()">清除搜索</button>':'<button class="btn" onclick="auOpenNew()">新建自动化任务</button>'}</div>`;
  $('auRec').hidden=!!q;
  $('auSystem').hidden=!system.length;
  $('auSysCount').textContent=system.length;
  $('auSysList').innerHTML=system.map(auItemHtml).join('');
  if(q&&system.length)$('auSystem').open=true;
  if(S.au.sel&&![...system,...rows].some(a=>a.id===S.au.sel))auCloseHistory();
}
function auClear(){$('auSearch').value='';auFilter()}
function auStatusPill(st){
  return `<span class="pill ${({ok:'s-done',failed:'p-urgent',skipped:'s-todo'})[st]||'p-high'}">${({ok:'完成',failed:'失败',skipped:'跳过'})[st]||'运行中'}</span>`;
}
function auItemHtml(a){
  const sys=a.kind==='system', ended=a.state==='ended', id=Number(a.id);
  return `<article class="au-item">
    <div class="au-symbol">${auIcon('clock',19)}</div>
    <div class="au-copy"><button class="au-title" onclick="auLoadHistory(${id},true)">${esc(a.name)}</button>
    ${a.running?auStatusPill('running'):'<span class="au-state '+esc(a.state)+'">'+(AU_STATES[a.state]||esc(a.state))+'</span>'}
    ${sys?'':`<div class="au-desc">${esc(a.prompt)}</div>`}
    <small>${esc(a.sched_text)} · ${esc(a.mode_text)}${a.next_run_at?' · 下次 '+esc(a.next_run_at):''}</small>
    ${a.last_status?`<small>上次 ${esc(a.last_run_at)} ${auStatusPill(a.last_status)} · 共 ${a.run_count} 次</small>`:''}
    ${a.last_error?`<div class="au-err">${esc(a.last_error.slice(0,160))}</div>`:''}</div>
    <div class="au-ops"><button class="btn sm" onclick="openRunModal('automation',${id})" ${a.running?'disabled':''}>立即执行</button>
    ${ended?'':`<button class="btn sm" onclick="auChange(${id},{enabled:${!a.enabled}})">${a.enabled?'暂停':'恢复'}</button>`}
    <button class="btn sm" onclick="auOpenEdit(${id})">${sys?'间隔':ended?'重新安排':'编辑'}</button>
    <button class="btn sm" onclick="auLoadHistory(${id},true)">历史</button>
    ${a.last_run_id?`<button class="btn sm" onclick="auOpenRun(${Number(a.last_run_id)})">执行台</button>`:''}
    ${!sys&&!ended?`<button class="btn sm" onclick="auEnd(${id})">结束</button>`:''}
    ${sys?'':`<button class="btn sm danger" onclick="auRemove(${id})">删除</button>`}</div></article>`;
}
function auOpenRun(id){S.runSel=id;S.pendingTask=0;activate('runs')}
async function auChange(id,patch){
  try{
    const d=await post('/api/automations/'+id,patch,'PATCH');
    if(d.automation.kind!=='system'&&S.au.tab!=='all')S.au.tab=d.automation.state;
    await auRefresh();
  }catch(e){auMessage(e.message)}
}
function auEnd(id){if(confirm('结束后不再定时执行，已有历史会保留。确定结束？'))auChange(id,{ended:true})}
async function auRemove(id){
  if(!confirm('确定删除这条自动化任务？'))return;
  try{await post('/api/automations/'+id,null,'DELETE');await auRefresh()}catch(e){auMessage(e.message)}
}
async function auLoadHistory(id,scroll){
  const card=$('auHistoryCard'), item=S.au.items.find(a=>a.id===id);
  if(!card||!item)return;
  S.au.sel=id;
  card.hidden=false;
  $('auHistoryTitle').textContent='运行历史 · '+item.name;
  if(scroll){$('auHistoryBody').textContent='加载中…';card.scrollIntoView({behavior:'smooth',block:'nearest'})}
  try{
    const d=await api('/api/automations/'+id+'/runs?limit=30');
    if(card!==$('auHistoryCard')||S.au.sel!==id)return;
    const body=$('auHistoryBody');
    const key=id+':'+(d.runs[0]?.id||0);
    if(!scroll&&body.dataset.key===key)return;
    body.dataset.key=key;
    body.innerHTML=d.runs.map((r,i)=>`<details ${i?'':'open'}><summary>${auStatusPill(r.status)} ${esc(new Date(r.created_at).toLocaleString('zh-CN',{hour12:false}))} · ${r.trigger_kind==='manual'?'手动':'定时'} · ${r.duration_ms} ms</summary>
    <pre>${esc(r.detail)}</pre>${r.run_id?`<button class="btn sm" onclick="auOpenRun(${Number(r.run_id)})">查看执行台</button>`:''}</details>`).join('')||'暂无运行记录';
  }catch(e){if(card===$('auHistoryCard'))$('auHistoryBody').textContent=e.message}
}
function auCloseHistory(){S.au.sel=0;$('auHistoryCard').hidden=true}
document.addEventListener('click',e=>{if($('auChoices')&&!e.target.closest('.au-create'))$('auChoices').hidden=true});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('auChoices'))$('auChoices').hidden=true});
const AU_DEFAULTS={daily:'09:00',weekdays:'09:00',weekly:'1 09:00',interval:'30',cron:'0 9 * * 1-5'};
function auScheduleValue(){
  const k=$('auKind').value,v=$('auValue').value.trim();
  return k==='weekly'?$('auDay').value+' '+v:v.replace('T',' ');
}
function auKindChanged(value){
  const kind=$('auKind').value, field=$('auValue');
  const once=kind==='once', weekly=kind==='weekly';
  $('auDay').hidden=!weekly;
  $('auValueLabel').textContent=({once:'日期与时间',weekly:'星期与时间',interval:'间隔分钟',cron:'Cron 表达式'})[kind]||'时间';
  field.type=({once:'datetime-local',interval:'number',cron:'text'})[kind]||'time';
  field.placeholder=kind==='cron'?'分 时 日 月 周':'';
  const v=value||AU_DEFAULTS[kind]||'';
  if(weekly)$('auDay').value=v.split(' ')[0];
  field.value=weekly?v.split(' ')[1]:once?v.replace(' ','T'):v;
  if(kind==='interval'){field.min=1;field.max=10080}
  else{field.removeAttribute('min');field.removeAttribute('max')}
  auQueuePreview();
}
function auModeInfo(){
  $('auCost').textContent=S.au.editSys?'系统任务只允许修改间隔和启用状态。':$('auMode').value==='auto'?
    '会使用模型并创建执行台任务，可能产生费用。高风险操作仍需审批。':'使用本地规则解析工作台指令，例如「列出待办」或「汇总最近 7 天」。';
}
function auOpenNew(i=-1,kind='daily'){
  const t=AU_TEMPLATES[i];
  auForm(t?{name:t[0],sched_kind:t[2],sched_value:t[3],prompt:t[4],exec_mode:t[5]}:{sched_kind:kind});
}
function auOpenEdit(id){const a=S.au.items.find(x=>x.id===id);if(a)auForm(a)}
function auForm(a){
  if($('auChoices'))$('auChoices').hidden=true;
  const sys=a.kind==='system';
  S.au.editing=a.id||0;S.au.editSys=sys;
  $('auFormTitle').textContent=sys?'调整系统任务':a.id?'编辑自动化任务':'新建自动化任务';
  $('auName').value=a.name||'';$('auPrompt').value=sys?'由工作台维护':a.prompt||'';
  $('auMode').value=sys?'builtin':a.exec_mode||'offline';
  $('auKind').value=a.sched_kind;
  $('auEnabled').checked=a.state!=='paused';
  for(const id of ['auName','auPrompt','auKind','auMode'])$(id).disabled=sys;
  $('auMsg').textContent='';
  $('autoMask').classList.add('show');
  auModeInfo();auKindChanged(a.sched_value);autoGrow($('auPrompt'));
  $(sys?'auValue':'auName').focus();
}
function auCloseModal(){
  S.au.editing=0;
  clearTimeout(S.au.delay);
  $('autoMask').classList.remove('show');
}
function auQueuePreview(){
  clearTimeout(S.au.delay);
  $('auPreview').textContent='正在计算下次运行时间…';
  S.au.delay=setTimeout(auPreviewTimes,250);
}
async function auPreviewTimes(){
  const body={sched_kind:$('auKind').value,sched_value:auScheduleValue()};
  const same=()=>body.sched_kind===$('auKind').value&&body.sched_value===auScheduleValue();
  try{
    const d=await post('/api/automations/preview',body);
    if(same())$('auPreview').textContent='预计运行时间（本机）\n'+d.times.join('  ·  ');
  }catch(e){if(same())$('auPreview').textContent=e.message}
}
async function auSubmit(){
  if($('auSave').disabled)return;
  const common={sched_value:auScheduleValue(),enabled:$('auEnabled').checked};
  const body=S.au.editSys?common:{...common,name:$('auName').value.trim(),prompt:$('auPrompt').value.trim(),
    sched_kind:$('auKind').value,exec_mode:$('auMode').value};
  const id=S.au.editing;
  $('auSave').disabled=true;
  try{
    const d=await post('/api/automations'+(id?'/'+id:''),body,id?'PATCH':'POST');
    auCloseModal();
    if($('auList')){
      if(d.automation.kind!=='system'){S.au.tab=d.automation.state;$('auSearch').value=''}
      await auRefresh();
    }
  }catch(e){$('auMsg').textContent=e.message}
  finally{$('auSave').disabled=false}
}
