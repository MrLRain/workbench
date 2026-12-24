/* 只展示现有的运行记录，文件预览始终用所选运行的空间。 */
const activityTabs = [
  ['browser','浏览器','M2 10a8 8 0 1 0 16 0 8 8 0 1 0-16 0M2 10h16M10 2c-5 4-5 12 0 16 5-4 5-12 0-16'],
  ['terminal','终端','M3 3h14q1 0 1 1v12q0 1-1 1H3q-1 0-1-1V4q0-1 1-1M5 7l3 3-3 3m5 0h4'],
  ['context','上下文','M10 2l8 4-8 4-8-4zM2 10l8 4 8-4M2 14l8 4 8-4'],
  ['steps','步骤','M8 5h10M8 10h10M8 15h10M2 5l1 1 2-2M2 10l1 1 2-2M2 15l1 1 2-2'],
  ['files','工作区文件','M2 5q0-1 1-1h5l2 2h7q1 0 1 1v8q0 1-1 1H3q-1 0-1-1zM2 8h16']
];
function activityArgs(s){
  if(s.kind!=='tool')return {};
  try{return JSON.parse(s.detail)||{}}catch{return {}}
}
function activityGroups(steps){
  const g={steps:[],browser:[],terminal:[],context:[]};
  for(const s of steps){
    if(s.kind==='think')continue;
    g.steps.push(s);
    const tool=s.tool||'';
    if(s.browser||/^web_(fetch|search)$|^mcp__.*(?:browser|chrome|playwright|puppeteer)/i.test(tool)
      ||(tool==='computer'&&/(?:Chrome|Safari|浏览器|网页访问|必应搜索)/i.test((s.title||'')+' '+(s.detail||''))))g.browser.push(s);
    if(/^(?:project_terminal|code_run|bash|shell|terminal)$/.test(tool)
      ||(s.phase==='verify'&&!tool&&/ · (?:passed|failed|blocked|skipped|error|timeout)$/.test(s.title)))g.terminal.push(s);
    if(s.phase==='context'||/^(?:code_(?:search|read|grep|glob|outline)|doc_|memory_|rag_)/.test(tool))g.context.push(s);
  }
  return g;
}
function activityRow(s,tab){
  const args=activityArgs(s);
  let title=s.title||s.tool,detail=s.detail||'';
  if(tab==='terminal'&&s.kind==='tool'){
    const cmd=Array.isArray(args.argv)?args.argv.map(v=>/\s/.test(v)?JSON.stringify(v):v).join(' '):args.command;
    if(cmd){title='$ '+cmd;detail='工作目录  '+(args.cwd||'.')+(args.timeout?'\n超时  '+args.timeout+' 秒':'')}
  }
  if(tab==='browser'&&s.kind==='tool'){
    if(args.url||args.query)title=args.url||('搜索  '+args.query);
    else if(s.tool==='computer'&&args.app)title=args.app+' · '+(args.op||'操作');
  }
  const failed=s.kind==='err'||s.kind==='warn'||s.ok===false||s.ok===0;
  const mark=failed?'!':s.kind==='ok'?'✓':s.kind==='tool'?'→':'·';
  const diff=s.kind==='diff'&&/^diff:(\d+)$/.exec(detail);
  const text=diff?`<button type="button" class="btn sm" onclick="openWriteDiff(${Number(diff[1])})">查看改动</button>`:
    `<pre>${esc(detail)}</pre>`;
  return `<details class="act-event ${failed?'bad':s.kind==='ok'?'ok':''}" data-seq="${Number(s.seq)}">
    <summary><span class="act-sign">${mark}</span><span class="act-title">${esc(title)}</span>
    <span class="act-time">${s.ms?Number(s.ms)+' ms · ':''}${esc((s.ts||'').slice(11,19))||'#'+Number(s.seq)}</span></summary>
    ${detail?text:'<small>没有额外详情</small>'}</details>`;
}

class ActivityPanel {
  constructor(root, picker=false){
    this.root=root;
    this.tab='';
    this.limit=60;
    this.request=0;
    this.steps=[];
    this.run={};
    root.className='activity noprint';
    root.innerHTML=`<div class="act-bar"><div class="act-tabs" role="group" aria-label="查看任务活动">
      ${activityTabs.map(([key,label,path])=>`<button type="button" data-tab="${key}" aria-expanded="false" aria-controls="${root.id}Body">
      <svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.55" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true"><path d="${path}"/></svg>${label}<b></b></button>`).join('')}
      </div>${picker?'<select class="act-source" aria-label="选择要查看的运行"><option value="">当前工作区</option></select>':''}</div>
      <div id="${root.id}Body" class="act-body" hidden><div class="act-head"><strong></strong><span></span>
      <button class="act-close" type="button" aria-label="收起活动面板">×</button></div>
      <div class="act-content"></div></div>`;
    this.body=root.querySelector('.act-body');
    this.content=root.querySelector('.act-content');
    this.source=root.querySelector('select');
    this.buttons=root.querySelectorAll('[data-tab]');
    for(const b of this.buttons)b.onclick=()=>this.open(this.tab===b.dataset.tab?'':b.dataset.tab);
    root.querySelector('.act-close').onclick=()=>this.open('');
    root.addEventListener('keydown',e=>{
      if(e.key==='Escape'&&this.tab){
        root.querySelector('[aria-expanded=true]').focus();
        this.open('');
        e.stopPropagation();
      }
    });
    this.update({},[]);
  }
  open(tab){
    this.tab=tab;
    this.limit=60;
    this.request++;
    this.body.hidden=!tab;
    this.content.replaceChildren();
    for(const b of this.buttons)b.setAttribute('aria-expanded',String(b.dataset.tab===tab));
    if(tab==='files')this.files();
    if(tab)this.draw();
  }
  update(run,steps){
    const ws=Number(run.ws_id||curWsId());
    const key=(run.id||run.source||'workspace')+'-'+ws;
    const changed=this.key!==key;
    const writes=[...new Set((run.checklist||[]).flatMap(it=>it.writes||[]).filter(Boolean))];
    const refresh=changed||this.steps.length!==steps.length||this.run.status!==run.status||
      this.run.progress!==run.progress||this.run.token_usage!==run.token_usage||
      this.run.usage_total?.turns!==run.usage_total?.turns||this.run.model!==run.model;
    this.ws=ws;
    this.run=run;
    this.key=key;
    this.steps=steps;
    this.writes=writes;
    if(!refresh&&this.groups)return;
    this.groups=activityGroups(steps);
    for(const b of this.buttons){
      const k=b.dataset.tab;
      const count=k==='files'?writes.length:this.groups[k].length;
      b.querySelector('b').textContent=count?(k==='files'?'改动 '+count:String(count)):'';
    }
    if(changed)this.open(this.tab);
    else if(this.tab)this.draw();
  }
  draw(){
    const {tab,run,groups}=this;
    const space=(S.spaces||[]).find(x=>Number(x.id)===this.ws);
    const name=space?.name||(this.ws?'空间 #'+this.ws:'未选择工作区');
    this.body.querySelector('strong').textContent=tab==='files'?name:
      (run.id?'#'+run.id+' · '+run.title:run.title||name);
    this.body.querySelector('.act-head span').textContent=tab==='files'?(space?.root||''):
      (run.status_label||'')+(run.phase_label?' · '+run.phase_label:'');
    if(tab==='files'){
      const links=this.content.querySelector('.act-writes');
      links.hidden=!this.writes.length;
      links.innerHTML='本次改动　'+this.writes.map(p=>_fileAnchor(p,this.ws)).join('　');
      return;
    }
    const list=groups[tab];
    const empty={
      browser:'暂无网页访问或搜索记录。任务调用浏览器或网页工具后，操作和结果会显示在这里。',
      terminal:'暂无命令记录。任务运行终端命令或验证项目后，可在这里查看输出。',
      steps:'暂无执行步骤。可以选择最近的运行，或在输入框发起任务。',
      context:'暂无检索或文件读取记录。'
    };
    let header='';
    if(tab==='context'){
      const usage=ctxCapOn()?usageBrief(run):'';
      header=`<div class="act-meta"><span>工作区　${esc(name)}</span>${run.model?`<span>模型　${esc(run.model)}</span>`:''}${usage}</div>`;
    }else if(tab==='steps'&&run.checklist?.length){
      const items=run.checklist;
      header=`<div class="act-meta"><span>任务清单　${items.filter(x=>x.status==='done').length} / ${items.length} 完成</span>
      ${items.some(i=>i.text)?`<ol>${items.map(i=>`<li>${i.status==='done'?'✓ ':''}${esc(i.text)}</li>`).join('')}</ol>`:''}</div>`;
    }
    const scroll=this.content.scrollTop;
    const opened=Array.from(this.content.querySelectorAll('details[open]'),d=>d.dataset.seq);
    const first=!this.content.children.length;
    this.content.dataset.tab=tab;
    this.content.innerHTML=header+(list.length?list.slice(-this.limit).reverse().map(s=>activityRow(s,tab)).join(''):
      `<div class="act-empty">${empty[tab]}</div>`);
    for(const row of this.content.querySelectorAll('details'))row.open=opened.includes(row.dataset.seq);
    if(first&&['terminal','browser'].includes(tab)&&list.length)this.content.querySelector('details').open=true;
    if(list.length>this.limit){
      const more=document.createElement('button');
      more.className='btn sm';more.textContent='查看更早的记录';
      more.onclick=()=>{this.limit+=60;this.draw()};
      this.content.append(more);
    }
    this.content.scrollTop=scroll;
  }
  files(){
    this.content.dataset.tab='files';
    this.content.innerHTML=`<div class="act-search"><input type="search" aria-label="搜索工作区文件" placeholder="按文件名或路径搜索"><button class="btn sm" type="button">刷新</button></div>
      <div class="act-writes" hidden></div><div class="act-list" aria-live="polite"></div>`;
    const input=this.content.querySelector('input'),list=this.content.querySelector('.act-list');
    let timer;
    const load=async()=>{
      if(!input.isConnected)return;
      if(!this.ws){list.textContent='请先选择工作区。';return}
      const req=++this.request;
      const ws=this.ws;
      list.textContent='正在读取文件…';
      try{
        const res=await api('/api/project/files?limit=80&ws='+ws+'&q='+encodeURIComponent(input.value.trim()));
        if(req!==this.request||Number(res.ws_id)!==ws)return;
        list.innerHTML=res.files.map(f=>`<div>${_fileAnchor(f.path,ws)}<small>${Number(f.size)<1024?Number(f.size)+' B':(f.size/1024).toFixed(1)+' KB'}</small></div>`).join('')
          ||'<div class="act-empty">没有匹配的项目文件</div>';
        if(res.files.length===80)list.insertAdjacentHTML('beforeend','<small>显示前 80 项，可输入关键词缩小范围。</small>');
      }catch(e){if(req===this.request)list.textContent=e.message}
    };
    input.oninput=()=>{this.request++;clearTimeout(timer);timer=setTimeout(load,280)};
    this.content.querySelector('button').onclick=()=>{clearTimeout(timer);load()};
    load();
  }
}

// 输入栏可以回看最近的运行；执行台直接消费原有 SSE，不再为它启动轮询。
class ComposerActivity extends ActivityPanel {
  constructor(root){
    super(root,true);
    this.recent=[];
    this.history=new Map();
    this.watch=0;
    this.source.onchange=()=>{
      const key=this.source.value;
      if(Number(key))this.follow(this.recent.find(r=>r.id===Number(key))||{id:Number(key)});
      else this.local(key);
    };
    this.source.onfocus=()=>this.loadRecent();
    this.loadRecent();
  }
  async loadRecent(){
    try{
      const {runs}=await api('/api/runs?limit=30');
      this.recent=runs;
      this.options();
    }catch{ /* 运行列表暂不可用时仍可查看当前工作区 */ }
  }
  options(){
    const key=String(this.run.id||this.run.source||'');
    const rows=[['','当前工作区']];
    for(const [k,v] of this.history)rows.push([k,v.run.title]);
    const runs=this.run.id?[this.run,...this.recent.filter(r=>r.id!==this.run.id)]:this.recent;
    for(const r of runs)rows.push([String(r.id),'#'+r.id+' · '+(r.title||'任务')]);
    this.source.replaceChildren(...rows.map(([v,label])=>new Option(label,v)));
    this.source.value=key;
    this.source.title=this.source.selectedOptions[0]?.text||'选择运行';
  }
  workspace(){
    if(!this.run.id&&!this.run.source)this.update({},[]);
  }
  clearWatch(){
    this.watch++;
    clearTimeout(this.timer);
    $('codingProgress').hidden=true;
  }
  local(key){
    this.clearWatch();
    const entry=this.history.get(key);
    this.update(entry?.run||{},entry?.steps||[]);
    this.options();
  }
  record(key,steps,status){
    const run={source:key,ws_id:curWsId(),title:key==='computer'?'本次电脑操作':'本次对话',status_label:status,status};
    const rows=steps.map((s,i)=>({...s,seq:i+1}));
    this.history.set(key,{run,steps:rows});
    this.local(key);
    if(key==='computer'&&!this.tab)this.open(rows.some(s=>s.browser)?'browser':'steps');
  }
  follow(initial){
    this.clearWatch();
    const id=Number(initial.id),serial=this.watch;
    let steps=[],after=0,plan=[],version='';
    this.update(initial,[]);
    this.options();
    if(!this.tab)this.open('steps');
    const box=$('codingProgress');
    box.hidden=false;
    box.innerHTML='<div class="row"><strong></strong><button class="btn sm">查看进度与审批</button><button class="btn sm">停止</button><button class="btn sm">收起</button></div><div style="white-space:pre-wrap"></div>';
    const [open,stop,hide]=box.querySelectorAll('button');
    open.onclick=()=>runOpenFromTrace(id);
    stop.onclick=()=>runCancel(id);
    hide.onclick=()=>{this.local('');this.open('')};
    const tick=async()=>{
      if(serial!==this.watch)return;
      try{
        const d=await api('/api/runs/'+id+'?lite='+(after>0)+'&after='+after);
        if(serial!==this.watch)return;
        const run=d.run;
        if(!after||version!==run.ck_ver){
          const full=after?(await api('/api/runs/'+id+'/head')).run:run;
          if(serial!==this.watch)return;
          plan=full.checklist||[];
          version=full.ck_ver;
        }
        run.checklist=(run.checklist||[]).map((s,i)=>({...s,text:plan[i]?.text}));
        if(d.steps?.length){
          steps=steps.concat(d.steps);
          after=steps.at(-1).seq;
        }
        this.update(run,steps);
        const ended=!['running','queued'].includes(run.status);
        box.querySelector('strong').textContent='#'+id+' '+run.status_label+' · '+run.phase_label+' '+run.progress+'%';
        stop.hidden=ended;
        box.lastElementChild.textContent=ended?[run.error,run.summary].filter(Boolean).join('\n'):
          (d.approval?.pending?'等待审批，请打开运行详情':this.groups.steps.at(-1)?.title||'');
        if(ended)return;
      }catch(e){
        if(serial!==this.watch)return;
        box.lastElementChild.textContent=e.message;
        if(e.status===404)return;
      }
      this.timer=setTimeout(tick,1600);
    };
    tick();
  }
}
