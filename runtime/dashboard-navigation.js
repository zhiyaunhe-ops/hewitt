/* Pure directory helpers shared by the live dashboard and offline verification. */
(function(root){
  const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function category(task){
    if(task.project_tag)return {key:'project:'+task.project_tag,label:task.project_tag,kind:'project'};
    return task.for_fun?{key:'fun',label:'做着好玩',kind:'fun'}:{key:'unassigned',label:'未分项目',kind:'unassigned'};
  }
  function groupTasks(tasks,query='',filter=''){
    const search=query.trim().toLocaleLowerCase(),active=new Map(),verified=new Map();
    for(const task of tasks){
      const group=category(task);
      if(filter&&group.key!==filter)continue;
      if(search&&!([task.title,group.label,...(task.tags||[])].join(' ').toLocaleLowerCase().includes(search)))continue;
      const target=task.state==='completed'?verified:active;
      if(!target.has(group.key))target.set(group.key,{...group,tasks:[]});
      target.get(group.key).tasks.push(task);
    }
    return {active:[...active.values()],verified:[...verified.values()]};
  }
  function labelHTML(task){
    const label=category(task);
    return `<span class="project-tag tag-${label.kind}">${esc(label.label)}</span>`;
  }
  function taskStatus(task,names={}){
    const p=task.presentation,code=p?.disposition||task.state;
    const labels={executable:'可自动推进',need_help:'待 Agent 处理',need_human_action:'需要你处理',running:'执行中',completed:'已完成',superseded:'已替换'};
    const label=p?(code==='running'&&p.code!=='running'?'执行待确认':labels[code]||'状态待刷新'):names[code]||'状态待刷新';
    return {code,label,reason:p?.reason||''};
  }
  function duration(seconds){
    if(seconds==null||!Number.isFinite(Number(seconds)))return '未知';
    const n=Math.max(0,Math.floor(Number(seconds))),d=Math.floor(n/86400),h=Math.floor(n%86400/3600),m=Math.floor(n%3600/60),s=n%60;
    return d?`${d}天 ${h}小时`:h?`${h}小时 ${m}分`:m?`${m}分 ${s}秒`:`${s}秒`;
  }
  function clock(row,activity){return `<span data-claim-clock data-seconds="${esc(row.elapsed_seconds??'')}" data-observed="${esc(activity.observed_at)}" data-live="${row.claim_live?'1':'0'}" data-lease="${esc(row.lease_until??'')}">${duration(row.elapsed_seconds)}</span>`}
  function activityHTML(activity){
    const rows=activity?.items||[],live=rows.filter(row=>row.claim_live),past=rows.filter(row=>!row.claim_live);
    const stamp=at=>at?new Date(at*1000).toLocaleString('zh-CN',{timeZone:'Asia/Hong_Kong',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'})+' HKT':'未知';
    const contact={recent:'最近有响应',unconfirmed:'运行状态未确认',expired:'接单已超时',inactive:'本次接单已结束'};
    const outputs=row=>(row.deliveries||[]).map(entry=>entry.path||entry.url||entry.title).filter(Boolean);
    const deliveryList=row=>outputs(row).map(value=>`<p class="delivery-path">交付 · ${esc(value)}</p>`).join('');
    const card=row=>`<article class="agent-card"><div class="agent-heading"><strong>${esc(row.worker||'接单 Agent 未记录')}</strong><span class="agent-contact ${esc(row.contact_state)}">${esc(contact[row.contact_state]||'未知')}</span></div><p class="agent-work">${esc(row.title)}</p><div class="agent-facts"><span>${row.claim_live?'本次接单已过':'本次接单用时'} ${clock(row,activity)}</span><span>累计接单 ${duration(row.total_seconds)}</span><span>开始 ${esc(stamp(row.started_at))}</span></div><p class="agent-progress">${esc(row.message||'尚未记录新的进展说明。')}</p><div class="agent-facts"><span>最近进展 ${esc(stamp(row.last_progress_at))}</span><span>最近响应 ${esc(stamp(row.last_contact_at))}</span>${row.provider?`<span>执行端 ${esc(row.provider)}</span>`:''}<span${row.session_id?` title="${esc(row.session_id)}"`:''}>${row.session_id?'已关联执行会话':'执行会话未关联'}</span></div>${deliveryList(row)}</article>`;
    return `<div class="agent-section"><div class="section-header"><h3>执行情况</h3><span class="muted">${activity?.claimed_count||0} 项已接单 · ${activity?.responding_count||0} 项最近有响应</span></div>${live.length?live.map(card).join(''):'<p class="empty-copy">目前没有有效接单，最近的接单记录保留在下方。</p>'}${past.length?`<details class="agent-history" data-preserve="agent-history"><summary>历史接单记录 · ${past.length} 项</summary>${past.map(card).join('')}</details>`:''}<p class="agent-explanation">时长按接单到结束计算，等待期间不累计；响应表示执行端有联系，具体成果以进展和交付为准。</p></div>`;
  }
  function agentCaption(task){const activity=task.activity,row=activity?.items?.find(row=>row.claim_live);return row?`<span class="nav-agent">${esc(row.worker||'Agent')} · ${clock(row,activity)}</span>`:''}
  function outputCaption(task){const history=task.output_history;return history?.needs_attention?`<span class="nav-output-warning">${history.directories?.length?'部分产出目录待核对':'产出目录待补'}</span>`:''}
  function outputHistoryHTML(task){
    const history=task.output_history,folder=task.output_folder,primary=(history?.directories||[]).find(d=>d.path===folder),others=(history?.directories||[]).filter(d=>d.path!==folder);
    const directory=(path,label,available=true,primary=false)=>`<div class="output-folder"><div><strong>${esc(label)}</strong><span class="delivery-path">${esc(path)}</span></div><button type="button" class="secondary small"${primary?' id="open-output-folder"':''} data-output-path="${esc(path)}"${available?'':' disabled'}>${available?'打开产出文件夹':'目录当前不可用'}</button></div>`;
    const labels={linked:'已关联历史产出目录',partial:'部分已关联，仍有目录待核对',missing:'产出目录待补'};
    return (folder?directory(folder,'产出文件夹',primary?.available!==false,true):history?'':'<p class="empty-copy">产出目录尚未指定；开始接单前会自动固定并保存。</p>')+(history?`<div class="output-history"><p class="${history.needs_attention?'output-warning':'muted'}">${esc(labels[history.status]||'历史目录已核对')}</p>${history.note?`<p class="muted">${esc(history.note)}</p>`:''}${others.map(d=>directory(d.path,d.role==='evidence'?'历史记录目录':'历史产出目录',d.available)).join('')}${(history.directories||[]).some(d=>!d.available)?'<p class="output-warning">部分历史目录当前已不可访问，原关联和依据仍保留。</p>':''}${(history.unresolved||[]).length?`<ul class="output-unresolved">${history.unresolved.map(item=>`<li>${esc(item.reason)}${item.recorded_path?`<span class="delivery-path">${esc(item.recorded_path)}</span>`:''}</li>`).join('')}</ul>`:''}</div>`:'');
  }
  function renderDirectory(tasks,{selected=null,query='',filter='',groups={},verifiedOpen=false,names={}}={}){
    const model=groupTasks(tasks,query,filter);
    const cards=group=>group.tasks.map(task=>{const status=taskStatus(task,names);return `<button type="button" class="task nav-task${task.id===selected?' active':''}" data-id="${esc(task.id)}" title="${esc(task.title)}"${task.id===selected?' aria-current="page"':''}><b>${esc(task.title)}</b>${agentCaption(task)}${outputCaption(task)}${task.project?`<span class="nav-stage">${esc(task.stage||task.project.current?.name||task.project.states?.find(state=>state.key===task.project.current_key)?.name||'阶段待定')}</span>`:''}<div class="meta"><span class="task-status" title="${esc(status.reason)}"><i class="state-dot ${esc(status.code)}"></i>${esc(status.label)}</span><span>${task.project?'阶段 ':''}${task.done} / ${task.total}</span></div></button>`}).join('');
    const folders=(list,prefix)=>list.map(group=>{const key=prefix+group.key;return `<details class="nav-group" data-project-group="${esc(key)}"${groups[key]!==false?' open':''}><summary><span>${esc(group.label)}</span><small>${group.tasks.length}</small></summary>${cards(group)}</details>`}).join('');
    const count=list=>list.reduce((n,g)=>n+g.tasks.length,0),done=count(model.verified),open=count(model.active);
    return `<div class="directory-label">进行中 <span>${open}</span></div>${open?folders(model.active,'active:'):'<p class="nav-empty">没有符合条件的进行中任务</p>'}<details id="verified-tasks" class="verified-tasks"${verifiedOpen?' open':''}><summary>已完成 <span>${done}</span></summary>${done?folders(model.verified,'verified:'):'<p class="nav-empty">没有符合条件的已完成任务</p>'}</details>`;
  }
  root.WorkbenchNavigation={category,groupTasks,labelHTML,taskStatus,renderDirectory,duration,activityHTML,agentCaption,outputCaption,outputHistoryHTML};
})(globalThis);
