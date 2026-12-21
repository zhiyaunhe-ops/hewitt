/* Manual evaluation view. Polling reads job state only; it never starts a run. */
(function(root){
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const number=v=>v==null?'未知':Number(v).toLocaleString('zh-CN');
  const pct=v=>v==null?'无样本':(100*v).toFixed(1)+'%';
  const latency=v=>v==null?'无样本':v>=1000?(v/1000).toFixed(1)+'秒':Math.round(v)+'毫秒';
  const receiptLabels={
    confirmed_ack:'已确认回执',wait_timeout:'等待超时',aborted_before_dispatch:'发送前中止',
    unknown:'未知',transport_failure:'发送失败'
  };
  function receiptEvidence(e){
    if(!e.coordination_receipt)return '';
    const locator=e.receipt_line==null?'缺少回执行':`回执见第 ${number(e.receipt_line)} 行`;
    return `<br>协作回执 · ${esc(receiptLabels[e.coordination_receipt]||e.coordination_receipt)} · ${locator}`;
  }
  function table(rows){
    if(!rows.length)return '<p class="muted">没有符合条件的样本。</p>';
    return '<div class="table-scroll"><table><thead><tr><th>名称与证据</th><th>采用会话 / 占比</th><th>调用</th><th>失败 / 未知</th><th>失败率</th><th>耗时 p50 / p95</th><th>重复调用</th></tr></thead><tbody>'+rows.map(r=>`<tr><td><strong>${esc(r.name)}</strong>${r.repository?`<small>${esc(r.repository)}</small>`:''}<details><summary>查看调用证据</summary>${(r.evidence||[]).map(e=>`<div class="evidence"><b>${esc(e.status)}</b> · ${esc(e.error_type||'未记录错误类型')}<br>${esc(e.file)}:${esc(e.line)}<br><code>call_id=${esc(e.call_id)}</code>${receiptEvidence(e)}</div>`).join('')||'<p class="muted">没有可展示的调用样本。</p>'}</details>${r.failures?`<button class="secondary small" data-triage="${esc(r.name)}">登记排查事项</button>`:''}</td><td>${number(r.invoked_sessions)} / ${pct(r.usage_share)}</td><td>${number(r.calls)}</td><td>${number(r.failures)} / ${number(r.unknown)}</td><td>${pct(r.tool_failure_rate)}</td><td>${latency(r.p50_call_to_output_ms)} / ${latency(r.p95_call_to_output_ms)}<small>${number(r.duration_samples)} 个耗时样本</small></td><td>${number(r.exact_repeat_calls)}<small>${number(r.recovered_exact_call_groups)} 组后来出现成功结果</small></td></tr>`).join('')+'</tbody></table></div>';
  }
  function coverage(model){return '<div class="table-scroll"><table class="coverage"><thead><tr><th>日志来源</th><th>角色</th><th>目录状态</th><th>窗口内文件</th><th>最近写入</th><th>目录</th></tr></thead><tbody>'+(model?.sources||[]).map(s=>`<tr><td>${esc(s.label||s.id)}</td><td>${s.role==='primary'?'主来源':'补充来源'}</td><td>${s.exists?'存在':'缺失'}</td><td>${number(s.files_scanned)}</td><td>${esc(s.latest_write||'未知')}</td><td>${esc(s.path)}</td></tr>`).join('')+'</tbody></table></div>'}
  function coordinationReceipts(model){
    const heading='<h2>协作调用回执</h2>';
    if(!model?.available)return heading+'<p class="muted">所选日期尚无工具调用报告。</p>';
    if(model.coordination_receipt_version!==1)return heading+'<p class="muted">此报告尚无协作回执统计。更新此日统计后可查看。</p>';
    const rows=(model.harnesses||[]).filter(row=>row.coordination_receipts);
    if(!rows.length)return heading+'<p class="muted">本日未观测到运行端活跃会话。</p>';
    const columns=[['calls','协作调用'],...Object.entries(receiptLabels)];
    const header='<tr><th>运行端</th>'+columns.map(([,label])=>`<th>${label}</th>`).join('')+'</tr>';
    const body=rows.map(row=>'<tr><td>'+esc(row.id)+'</td>'+columns.map(([key])=>`<td>${number(row.coordination_receipts[key])}</td>`).join('')+'</tr>').join('');
    return heading+'<div class="table-scroll"><table><thead>'+header+'</thead><tbody>'+body+'</tbody></table></div>';
  }
  function unattributedReasons(model){
    const labels={
      unbound_session:'未关联领取',outside_claim_interval:'用量时间跨越或落在领取区间外',ambiguous_claim:'多项领取重叠',
      conflicting_receipt:'领取归属冲突',ambiguous_session:'同名会话跨客户端',unknown_identity:'缺少用量或会话标识',unknown_interval:'用量时间不完整'
    };
    const entries=Object.entries(model?.reason_counts||{}).filter(([,count])=>Number.isInteger(count)&&count>0);
    if(!entries.length)return '';
    const coverage=model.claim_receipts_available===false?'<p class="table-note">这份缓存还没有原生领取回执，更新此日统计可补查。</p>':'';
    return '<h3>未归属用量记录</h3>'+coverage+'<ul>'+entries.map(([reason,count])=>`<li>${esc(labels[reason]||reason)} · ${number(count)} 条</li>`).join('')+'</ul>';
  }
  const duration=v=>{
    if(v==null||!Number.isFinite(Number(v)))return '未知';
    let seconds=Math.max(0,Math.round(Number(v)));
    if(seconds===0)return Number(v)>0?'不足1秒':'0秒';
    const days=Math.floor(seconds/86400);seconds%=86400;
    const hours=Math.floor(seconds/3600);seconds%=3600;
    const minutes=Math.floor(seconds/60);seconds%=60;
    return [[days,'天'],[hours,'小时'],[minutes,'分'],[seconds,'秒']].filter(([n])=>n).slice(0,2).map(([n,unit])=>n+unit).join('');
  };
  const clockTime=v=>{
    if(!v)return '未知';
    const date=new Date(v);
    return Number.isNaN(date.getTime())?String(v):new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Hong_Kong',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(date)+' HKT';
  };
  const coverageLabel=v=>({full:'完整',complete:'完整',available:'完整',partial:'部分',unknown:'未知',unavailable:'无可用记录',none:'无可用记录'}[v]||'未知');
  const kindLabel=v=>({analysis:'分析',implementation:'实施',configuration:'配置',verification:'验证',documentation:'文档',development:'开发',investigation:'排查',remediation:'修复',delivery:'交付',review:'审阅',other:'其他'}[v]||v||'未分类');
  const projectLabel=v=>v||'未归属项目';
  const sampleTime=v=>v?.samples===0?'无样本':duration(v?.p50);
  const metric=(label,value,note)=>`<div class="metric">${esc(label)}<b>${esc(value)}</b><small>${esc(note)}</small></div>`;
  function efficiencySummary(summary={}){
    const time=summary.time||{},tokens=summary.tokens||{};
    return '<div class="metrics">'+[
      metric('已验收工作项',number(summary.accepted_items),`本日完成 ${number(summary.completed_items)} 项 · 待验收 ${number(summary.needs_verification_items)} 项`),
      metric('首次领取后验收比率',pct(summary.first_claim_acceptance_rate),`已验收项中首次领取 ${number(summary.first_claim_accepted_items)} / ${number(summary.accepted_items)} 项`),
      metric('整体历时中位数',sampleTime(time.lifetime_seconds),`${number(time.lifetime_seconds?.samples)} 个已验收工作项有历时记录`),
      metric('完整用量样本：每项 Token',tokens.covered_items===0?'无完整样本':number(tokens.tokens_per_accepted_item),`${number(tokens.covered_items)} 个完整样本 · 部分 ${number(tokens.partial_items)} · 未知 ${number(tokens.unknown_items)}`)
    ].join('')+'</div><div class="efficiency-time">'+[
      ['整体历时合计',time.lifetime_seconds],['领取执行时间合计',time.claimed_seconds],['等待时间合计',time.waiting_seconds]
    ].map(([label,value])=>`<p>${esc(label)}<b>${esc(value?.samples===0?'无样本':duration(value?.total))}</b><small>中位数 ${esc(sampleTime(value))} · ${number(value?.samples)} 个样本</small></p>`).join('')+`</div><p class="table-note">Token 覆盖：完整 ${number(tokens.covered_items)} 项，部分 ${number(tokens.partial_items)} 项，未知 ${number(tokens.unknown_items)} 项。全体已验收项总量：输入 ${number(tokens.input_tokens)}，输出 ${number(tokens.output_tokens)}。</p><p class="table-note">已记录小计：输入 ${number(tokens.observed_input_tokens)}，输出 ${number(tokens.observed_output_tokens)}，其中缓存输入 ${number(tokens.observed_cached_input_tokens)}。</p>`;
  }
  function efficiencyGroups(rows=[]){
    if(!rows.length)return '<p class="muted efficiency-empty">所选范围没有已验收工作项。</p>';
    return '<div class="table-scroll"><table><thead><tr><th>项目 / 工作类型</th><th>已验收项</th><th>首次领取后验收</th><th>整体历时中位数</th><th>领取执行合计</th><th>完整样本每项 Token / 覆盖</th></tr></thead><tbody>'+rows.map(g=>`<tr><td><strong>${esc(projectLabel(g.project_tag))}</strong><small>${esc(kindLabel(g.kind))}</small></td><td>${number(g.accepted_items)}</td><td>${pct(g.first_claim_acceptance_rate)}<small>${number(g.first_claim_accepted_items)} / ${number(g.accepted_items)} 项</small></td><td>${esc(sampleTime(g.time?.lifetime_seconds))}<small>${number(g.time?.lifetime_seconds?.samples)} 个样本</small></td><td>${esc(g.time?.claimed_seconds?.samples===0?'无样本':duration(g.time?.claimed_seconds?.total))}</td><td>${g.tokens?.covered_items===0?'无完整样本':number(g.tokens?.tokens_per_accepted_item)}<small>完整 ${number(g.tokens?.covered_items)} / ${number(g.accepted_items)} 项</small><small>已记录输入 ${number(g.tokens?.observed_input_tokens)} / 输出 ${number(g.tokens?.observed_output_tokens)}</small></td></tr>`).join('')+'</tbody></table></div>';
  }
  function efficiencyItems(rows=[]){
    if(!rows.length)return '<p class="muted efficiency-empty">所选范围没有工作项记录。</p>';
    const stateLabel=v=>({completed:'已完成',accepted:'已验收',claimed:'执行中',running:'执行中',ready:'待领取',pending:'待处理',blocked:'待解决',cancelled:'已取消',failed:'执行未完成',needs_verification:'待验收'}[v]||v||'未知');
    const sourceLabel=v=>({independent_validator:'独立文件核验',recorder_run:'已核验浏览器结果',verification:'独立验证',verified:'独立验证',runtime_verification:'运行时验证',imported_run:'导入执行证据',import_run:'导入执行证据',assertion:'自行声明',caller_assertion:'自行声明'}[v]||v||'未记录');
    const tokenSourceLabel=v=>({native_attempts:'执行记录',observed_records:'部分已观测记录'}[v]||v||'未记录');
    return '<div class="table-scroll"><table><thead><tr><th>工作项 / 所属任务</th><th>验收与汇总范围</th><th>整体历时</th><th>领取执行 / 等待</th><th>Token 与覆盖</th><th>记录详情</th></tr></thead><tbody>'+rows.map(item=>{
      const t=item.time||{},u=item.tokens||{},inSummary=item.in_completion_cohort===true&&item.accepted===true;
      const details=[['工作项编号',item.item_id],['完成时间',clockTime(item.completed_at)],['验收依据',sourceLabel(item.acceptance_source)],['领取次数',number(item.claim_count)],['服务尝试次数',number(item.provider_attempt_count)],['时间覆盖',coverageLabel(t.coverage)],['未分类时间',duration(t.unclassified_seconds)],['完整输入 Token',number(u.input_tokens)],['完整输出 Token',number(u.output_tokens)],['缓存输入 Token',number(u.cached_input_tokens)],['已记录缓存输入',number(u.observed_cached_input_tokens)],['用量来源',tokenSourceLabel(u.source)],['缺少用量的领取',Array.isArray(u.missing_claims)?(u.missing_claims.length?u.missing_claims.join('、'):'无'):number(u.missing_claims)]];
      return `<tr><td><strong>${esc(item.title||item.item_id||'未命名工作项')}</strong><small><a href="/?id=${encodeURIComponent(item.task_id||'')}">${esc(item.task_title||item.task_id||'所属任务')}</a></small><small>${esc(projectLabel(item.project_tag))} · ${esc(kindLabel(item.kind))}</small></td><td><span class="pill ${item.accepted?'': 'pending'}">${item.accepted?'已独立验收':item.in_completion_cohort?'完成待验收':esc(stateLabel(item.state))}</span><small>${inSummary?'计入本日效率汇总':'未计入本日效率汇总'}</small></td><td>${esc(duration(t.lifetime_seconds))}</td><td>${esc(duration(t.claimed_seconds))}<small>等待 ${esc(duration(t.waiting_seconds))}</small></td><td>${esc(coverageLabel(u.coverage))}<small>完整输入 ${number(u.input_tokens)} / 输出 ${number(u.output_tokens)}</small><small>已记录输入 ${number(u.observed_input_tokens)} / 输出 ${number(u.observed_output_tokens)}</small></td><td><details><summary>查看来源与明细</summary><dl>${details.map(([label,value])=>`<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`).join('')}</dl>${(item.evidence||[]).map(e=>`<div class="evidence">${esc(e.source||'工作项记录')} · 序号 ${esc(e.seq??'未知')}<br>${esc(clockTime(e.at))}</div>`).join('')||'<p class="muted">没有附加来源记录。</p>'}</details></td></tr>`;
    }).join('')+'</tbody></table></div>';
  }
  function efficiency(model,filters={}){
    if(!model)return '<h2>工作项效率</h2><p class="muted">暂未返回工作项效率记录。</p>';
    if(model.available===false)return '<h2>工作项效率</h2><p class="muted">'+esc(model.message||'暂时无法读取工作项效率记录。')+'</p>';
    const allItems=model.items||[],allGroups=model.groups||[];
    const projects=[...new Set([...allGroups,...allItems].map(v=>v.project_tag||''))].sort(),kinds=[...new Set([...allGroups,...allItems].map(v=>v.kind||''))].sort();
    const selectedProject=filters.project??'*',selectedKind=filters.kind??'*';
    const matches=row=>(selectedProject==='*'||(row.project_tag||'')===selectedProject)&&(selectedKind==='*'||(row.kind||'')===selectedKind);
    const groups=allGroups.filter(matches),items=allItems.filter(matches),options=(values,selected,labeler)=>'<option value="*"'+(selected==='*'?' selected':'')+'>全部</option>'+values.map(v=>`<option value="${esc(v)}"${v===selected?' selected':''}>${esc(labeler(v))}</option>`).join('');
    return `<div class="efficiency-heading"><h2>工作项效率</h2><a href="/api/evaluation/efficiency?date=${encodeURIComponent(model.date||'')}">下载工作项证据</a></div><p class="table-note">${model.window?.completeness==='partial'?'当日未结束 · ':''}截至 ${esc(clockTime(model.as_of))}</p>${efficiencySummary(model.summary)}${unattributedReasons(model.unattributed_usage)}<details class="work-items"><summary>项目分组与工作项明细 · ${number(items.length)} 项</summary><div class="controls"><label>项目<select id="efficiency-project">${options(projects,selectedProject,projectLabel)}</select></label><label>工作类型<select id="efficiency-kind">${options(kinds,selectedKind,kindLabel)}</select></label></div><div class="efficiency-table"><h3>项目与工作类型 · ${number(groups.length)} 组</h3>${efficiencyGroups(groups)}<h3>工作项明细 · ${number(items.length)} 项</h3>${efficiencyItems(items)}</div></details>`;
  }
  function tokenUsage(model){
    const heading='<h2>每日 Token 用量</h2>';
    if(!model)return heading+'<p class="muted">这份报告尚无每日 Token 记录。更新此日统计后可查看；原有工具调用数据仍保留。</p>';
    const rows=Array.isArray(model.by_harness)?model.by_harness:[];
    const cells=fields=>`<td>${number(fields?.input_tokens)}</td><td>${number(fields?.output_tokens)}</td><td>${number(fields?.cached_input_tokens)}</td>`;
    return heading+''+(rows.length?'<div class="table-scroll"><table class="token-table"><thead><tr><th>运行端 / 会话覆盖</th><th>记录范围</th><th>输入 Token</th><th>输出 Token</th><th>其中缓存输入</th></tr></thead><tbody>'+rows.map(row=>`<tr><td rowspan="2"><strong>${esc(row.harness)}</strong><small>${row.role==='primary'?'主来源':'补充来源'} · ${esc(coverageLabel(row.coverage_status))}</small><small>有用量记录 ${number(row.observed_sessions)} / ${number(row.session_count)} 个会话</small><small>缺少记录 ${number(row.missing_sessions)} 个会话</small></td><td>完整落在本日</td>${cells(row.totals||row)}</tr><tr><td>当日结束的记录小计</td>${cells(row.observed_totals)}</tr>`).join('')+'</tbody></table></div>':'<p class="muted">没有本日运行端用量样本。</p>');
  }
  function dailyMetrics(report, harness) {
    const m = harness?.metrics;
    const s = report.efficiency?.summary;
    const tools = m ? [
      metric('工具调用', number(m.calls), harness.id + ' · ' + number(harness.active_sessions) + ' 个活跃会话'),
      metric('确认失败', number(m.failures), '占全部调用 ' + pct(m.tool_failure_rate)),
      metric('结果未知', number(m.unknown), '占全部调用 ' + pct(m.unknown_rate)),
      metric('精确重复调用', number(m.exact_repeat_calls), '调用耗时 P95 · ' + latency(m.p95_call_to_output_ms))
    ] : [];
    const work = s ? [
      metric('独立验收', number(s.accepted_items), '当日完成 ' + number(s.completed_items) + ' 项'),
      metric('待验收', number(s.needs_verification_items), '首次领取后验收比率 · ' + pct(s.first_claim_acceptance_rate)),
      metric('整体历时中位数', sampleTime(s.time?.lifetime_seconds), '已验收工作项'),
      metric('每项 Token', s.tokens?.covered_items ? number(s.tokens.tokens_per_accepted_item) : '无完整样本',
        number(s.tokens?.covered_items) + ' 个完整样本')
    ] : [];
    const labels = {ui:'模板显隐与必填', script:'前端脚本同步', workflow:'审批步骤英文名',
      kit:'Ego Kit', handbook:'Handbook', knowledge:'已有路径与知识查询', native:'原生产品工具'};
    const routes = Object.entries(report.route_metrics || {}).map(([key, r]) => {
      const n = r.used + r.missed;
      return `<div class="route-line"><span>${esc(labels[key] || key)}</span>
        <progress value="${r.used}" max="${n || 1}"></progress>
        <b>${n ? r.used + ' / ' + n : '无样本'}</b>
        <small>拦截 ${number(r.blocked)} · 未知 ${number(r.unknown)}</small></div>`;
    });
    return `<div class="eval-grid">${tools.join('')}${work.join('')}</div>` +
      (!m ? '<p class="muted">该日期或运行端没有工具调用统计。</p>' : '') +
      (routes.length ? '<h3>YonCode 执行策略</h3><p class="muted">已调用 / 适用派工</p><div class="route-list">' + routes.join('') + '</div>' : '');
  }

  function showDaily(report, id, refresh=false) {
    const list = report.harnesses || [];
    const harness = list.find(h => h.id === id) || list.find(h => h.role === 'primary' && h.active_sessions) || list[0];
    const panel = document.getElementById('eval-overview');
    panel.innerHTML = `<div class="eval-head"><h2>每日评估</h2><span>${esc(report.date)} HKT${report.window?.completeness === 'partial' ? ' · 当日未结束' : ''}</span>
      ${list.length > 1 ? '<select aria-label="评估运行端">' + list.map(h =>
        `<option value="${esc(h.id)}"${h === harness ? ' selected' : ''}>${esc(h.id)}</option>`).join('') + '</select>' : ''}
      <a href="#eval-report">查看报告 ↓</a></div>` + dailyMetrics(report, harness);
    panel.dispatchEvent(new CustomEvent('evaluated', {detail:{date:report.date, id:harness?.id, refresh}}));
    const picker = panel.querySelector('select');
    if (picker) picker.onchange = () => {
      const target = document.getElementById('eval-harness');
      target.value = picker.value;
      target.dispatchEvent(new Event('change'));
    };
  }

  root.EfficiencyUI={render:efficiency,summary:efficiencySummary,groups:efficiencyGroups,items:efficiencyItems,tokenUsage,duration,coverageLabel};
  root.EvaluationUI={table,coverage,pct,latency,efficiency,tokenUsage,duration,coordinationReceipts};
  if(typeof document==='undefined'||!document.querySelector('#eval-report'))return;
  const $=s=>document.querySelector(s);let model=null,initialDate=null,poll=null,busy=false,efficiencyFilters={project:'*',kind:'*'};
  async function request(path,options){const response=await fetch(path,options),body=await response.json();if(!response.ok||!body.ok)throw Error(typeof body.error==='string'?body.error:'评估请求未完成。');return body.data}
  const action=(action,args)=>request('/api/evaluation',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action,arguments:args})});
  function failure(error){$('#report-details').open=true;$('#eval-overview').textContent='评估读取或更新失败，请查看报告提示。';$('#message').textContent=String(error.message||'暂时无法读取报告。').slice(0,400);$('#message').className='error'}
  function renderEfficiency(){
    const panel=$('#efficiency-view');
    const open = panel.querySelector('.work-items')?.open;
    panel.innerHTML=efficiency(model?.efficiency,efficiencyFilters);
    if (open && panel.querySelector('.work-items')) panel.querySelector('.work-items').open = true;
    const project=$('#efficiency-project'),kind=$('#efficiency-kind');
    if(project)project.onchange=()=>{efficiencyFilters.project=project.value;renderEfficiency()};
    if(kind)kind.onchange=()=>{efficiencyFilters.kind=kind.value;renderEfficiency()};
    $('#daily-tokens').innerHTML=tokenUsage(model?.token_usage);
  }
  function renderRows(){if(!model)return;const harness=(model.harnesses||[]).find(h=>h.id===$('#eval-harness').value),kind=$('#eval-kind').value,search=$('#eval-search').value.trim().toLowerCase(),rows=harness?.[kind]||[];$('#eval-table').innerHTML=table(rows.filter(r=>r.name.toLowerCase().includes(search)));$('#table-context').textContent=harness?`${harness.id} · ${harness.role==='primary'?'主来源':'补充来源'} · ${harness.active_sessions} 个活跃会话`:'此运行端没有本日可统计样本。';$('#eval-table').querySelectorAll('[data-triage]').forEach(button=>button.onclick=async()=>{button.disabled=true;try{const result=await action('triage',{date:model.date,harness:harness.id,kind,name:button.dataset.triage,fingerprint:model.fingerprint});button.textContent='已登记';const a=document.createElement('a');a.href='/?id='+encodeURIComponent(result.task_id);a.textContent=' 查看排查任务';button.after(a)}catch(error){failure(error);button.disabled=false}})}
  function render(next){
    if(model?.date!==next.date)efficiencyFilters={project:'*',kind:'*'};
    initialDate ??= next.date;
    model=next;
    $('#eval-date').value=next.date;
    const url = new URL(location.href);
    if (url.searchParams.has('date') || model.date !== initialDate || url.hash === '#eval-overview') {
      url.searchParams.set('date', next.date);
      history.replaceState(null, '', url);
    }
    document.getElementById('activity-map')?.dispatchEvent(new CustomEvent('select-day', {detail: next.date}));
    $('#message').textContent=next.available ? '' : next.message;
    $('#message').className='muted';
    $('#job').textContent=next.job?.message||'';
    $('#run-evaluation').disabled=next.job?.state==='running';
    $('#warnings').innerHTML=(next.warnings||[]).map(w=>`<p class="warning">${esc(w)}</p>`).join('');
    const old=$('#eval-harness').value,harnesses=next.harnesses||[],sources=new Set([...(next.coverage?.sources||[]).map(s=>s.id.replace(/-archived$/,'')),...harnesses.map(h=>h.id)]);
    $('#eval-harness').innerHTML=[...sources].map(id=>`<option value="${esc(id)}">${esc(id)}</option>`).join('');
    $('#eval-harness').value=sources.has(old)?old:(harnesses.find(h=>h.role==='primary'&&h.active_sessions)?.id||[...harnesses].sort((a,b)=>b.active_sessions-a.active_sessions)[0]?.id||[...sources][0]||'');
    $('#coverage-summary').innerHTML=next.available?`<p class="muted"><span class="pill">${esc(next.date)} HKT</span><span class="pill">${next.window?.completeness==='partial'?'当日未结束':'完整日期窗口'}</span>生成于 ${esc(next.generated_at_hkt)} · 主来源 ${esc(next.coverage?.primary_source||'未配置')} · 主来源活跃会话 ${number(next.coverage?.active_sessions)}</p>`:'';
    $('#report-links').innerHTML=next.available?`<a class="button secondary" href="/api/evaluation/report?date=${encodeURIComponent(next.date)}&format=md">下载摘要</a><a class="button secondary" href="/api/evaluation/report?date=${encodeURIComponent(next.date)}&format=json">下载完整证据</a>`:'';
    showDaily(next, $('#eval-harness').value, true);
    $('#eval-body').hidden = next.scope === 'overview';
    if (!$('#eval-body').hidden) {
      $('#eval-coverage').innerHTML=coverage(next.coverage);
      $('#coordination-receipts').innerHTML=coordinationReceipts(next);
      renderEfficiency();
      renderRows();
    }
    if(next.job?.state==='running'&&!poll)poll=setTimeout(async()=>{poll=null;await load($('#eval-date').value)},1500);
    else if(next.job?.state!=='running'&&poll){clearTimeout(poll);poll=null}
  }
  let queuedDate;
  $('#eval-overview').addEventListener('choose-date', event => load(event.detail));
  async function load(date) {
    if (busy) { if (date) queuedDate = date; return; }
    busy = true;
    const params = new URLSearchParams();
    if (date) params.set('date', date);
    const compact = !$('#report-details').open;
    if (compact) params.set('scope', 'overview');
    if (!compact && model?.scope === 'overview') $('#message').textContent = '正在加载报告…';
    let loaded = false;
    try {
      render(await request('/api/evaluation?' + params));
      loaded = true;
    } catch (error) {
      failure(error);
    } finally {
      busy = false;
    }
    if (queuedDate) {
      const pending = queuedDate;
      queuedDate = null;
      if (pending !== model?.date) return load(pending);
    }
    if (loaded && compact && $('#report-details').open) await load(model.date);
  }
  $('#report-details').addEventListener('toggle', () => {
    if ($('#report-details').open && model?.scope === 'overview') load(model.date);
  });
  function openReport() {
    if (location.hash === '#eval-report') $('#report-details').open = true;
  }
  openReport();
  window.addEventListener('hashchange', openReport);
  $('#eval-overview').addEventListener('click', event => {
    if (event.target.closest('a[href="#eval-report"]')) $('#report-details').open = true;
  });
  $('#refresh-btn').addEventListener('click', () => {
    if (!$('#analysis').hidden && !$('#eval-report').closest('[data-report]').hidden) load(new URLSearchParams(location.search).get('date'));
  });
  $('#load-report').onclick=()=>load($('#eval-date').value);$('#run-evaluation').onclick=async()=>{const button=$('#run-evaluation');button.disabled=true;try{if(!$('#eval-date').value)throw Error('请先选择统计日期。');await action('refresh',{date:$('#eval-date').value});await load($('#eval-date').value)}catch(error){failure(error);button.disabled=false}};
  $('#eval-harness').onchange=()=>{renderRows();showDaily(model,$('#eval-harness').value)};$('#eval-kind').onchange=renderRows;$('#eval-search').oninput=renderRows;
  const today=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Hong_Kong',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());$('#eval-date').max=today;load(new URLSearchParams(location.search).get('date'));
})(globalThis);
