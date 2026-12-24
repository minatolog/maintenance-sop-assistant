const $ = id => document.getElementById(id)
const esc = value => String(value ?? '—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;')
const metrics = [
  ['behavior_pass_rate','行为达标率'], ['correctness_5','综合正确性',' / 5'],
  ['doc_hit','文档命中率'], ['evidence_recall','证据覆盖率'], ['faithfulness','忠实度'],
  ['key_point_recall','要点覆盖率'], ['refusal_acc_state','拒答率 · 状态'],
  ['refusal_acc_judge','拒答正确率 · 裁判'], ['p95_latency_ms','P95 延迟',' ms'],
  ['total_answer_tokens','生成 Token','']
]
const fmt = (n,unit) => !Number.isFinite(n) ? '—' : unit === undefined ?
  n.toLocaleString('zh-CN',{style:'percent',minimumFractionDigits:1,maximumFractionDigits:2}) : n.toLocaleString('zh-CN',{maximumFractionDigits:2})+unit
function bar(n,unit){
  if(!Number.isFinite(n) || (unit !== undefined && unit !== ' / 5')) return ''
  return '<div class="track"><div style="width:'+Math.min(100,Math.max(0,n*(unit?20:100)))+'%"></div></div>'
}
let data, tab='by_category', sortKey='', direction=1, revision=0, skipped=0
async function api(path,options){
  const res=await fetch('/api/'+path,{cache:'no-store',...options})
  const obj=await res.json()
  if(!res.ok) throw Error(obj.detail || '请求失败')
  return obj
}
function error(e){ $('error').textContent=e.message }
async function refresh(prefer){
  const rev=++revision
  const list=await api('runs')
  if(rev!==revision) return
  skipped=list.skipped
  for(const id of ['current','base']){
    const el=$(id), old=id==='current' ? prefer || el.value : el.value
    el.replaceChildren()
    if(id==='base') el.add(new Option('不对比',''))
    for(const item of list.items) el.add(new Option(item.id+' · '+(item.count??'—')+' 题',item.id))
    if(list.items.some(i=>i.id===old)) el.value=old
  }
  await load()
}
async function load(){
  const rev=++revision
  $('report').hidden=true
  $('error').textContent=''
  if(!$('current').value) throw Error('暂无有效汇总，请启动评测或刷新。')
  const base=$('base').value
  const [current,other]=await Promise.all([
    api('runs/'+encodeURIComponent($('current').value)),
    base && api('runs/'+encodeURIComponent(base)+'?cases=false')
  ])
  if(rev!==revision) return
  data=current
  const s=data.summary, notes=[...data.warnings]
  if(skipped) notes.push('跳过 '+skipped+' 个未完成或无效的目录')
  if(other){
    if(other.warnings.length || data.warnings.length || JSON.stringify(data.ids)!==JSON.stringify(other.ids))
      notes.push('两组题目不同或不完整，差值仅供参考')
    if(['live','dense','selected','judge_model'].some(k=>s[k]!==other.summary[k]))
      notes.push('实验配置不同，请结合生成、检索和裁判模式解读')
  }
  $('warning').textContent=notes.join(' · ')
  $('meta').textContent=[s.overall.count+' 题',s.live?'在线生成':'本地回答',s.dense?'启用向量':'BM25','裁判 '+(s.judge_model??'—'),s.selected].filter(Boolean).join('　')
  $('cards').innerHTML=metrics.map(([key,label,unit])=>{
    const n=s.overall[key]
    let diff=''
    if(other){
      const b=other.summary.overall[key]
      const d=Number.isFinite(n)&&Number.isFinite(b)? +(n-b).toFixed(6):null
      const delta=d===null?'—':(d>0?'+':'')+(unit===undefined?fmt(d*100,' 个百分点'):fmt(d,unit===' / 5'?' 分':unit))
      diff='<small>基线 '+fmt(b,unit)+'<br>'+delta+'</small>'
    }
    return '<div><small>'+label+'</small><strong>'+fmt(n,unit)+'</strong>'+bar(n,unit)+diff+'</div>'
  }).join('')
  render()
  $('report').hidden=false
}
function verdict(r){
  const pass=r.judge?.behavior_pass
  return pass===true?'达标':pass===false?'未达标':'未判定'
}
function render(){
  const single=tab==='cases'
  document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('active',b.dataset.tab===tab))
  $('filter').hidden=!single
  $('search').placeholder=single?'搜索问题、编号、题型':'筛选分组'
  const cols=single?[['label','编号 / 问题'],['category','题型'],['pass','行为'],['state','状态'],['score','正确性',' / 5'],metrics[3],['latency_ms','耗时',' ms']]:
    [['label',tab==='by_doc'?'设备文档':'题型'],['count','题数',''],...metrics]
  let rows=single?data.rows.map(r=>({...r,label:r.id+' · '+r.query,pass:verdict(r),score:r.judge?.correctness_score,evidence_recall:r.retrieval?.evidence_recall})):
    Object.entries(data.summary[tab]||{}).map(([label,m])=>({label,...m}))
  const q=$('search').value.trim().toLowerCase()
  rows=rows.filter(r=>(r.label+' '+(r.category||'')).toLowerCase().includes(q) &&
    (!single || !$('filter').selectedIndex || r.pass===$('filter').value))
  if(sortKey) rows.sort((a,b)=>{
    const x=a[sortKey],y=b[sortKey]
    if(x==null || y==null) return Number(x==null)-Number(y==null)
    return direction*(typeof x==='number'?x-y:String(x).localeCompare(String(y),'zh'))
  })
  $('head').innerHTML='<tr>'+cols.map(([k,l])=>'<th><button data-key="'+k+'">'+l+(sortKey===k?(direction>0?' ↑':' ↓'):' ↕')+'</button></th>').join('')+'</tr>'
  $('body').innerHTML=rows.map((r,i)=>'<tr>'+cols.map(([k,,unit])=>{
    const v=r[k]
    if(single && k==='label') return '<td><button data-row="'+i+'">'+esc(v)+'</button></td>'
    if(k==='pass') return '<td class="'+(v==='未达标'?'bad':v==='达标'?'good':'')+'">'+v+'</td>'
    return '<td>'+(typeof v==='number'?fmt(v,unit)+bar(v,unit):esc(v))+'</td>'
  }).join('')+'</tr>').join('')
  $('body').onclick=e=>{if(e.target.dataset.row) showCase(rows[e.target.dataset.row])}
  $('count').textContent=rows.length? '共 '+rows.length+(single?' 题 · 点击问题查看回答与证据':' 组 · 点击列名排序，横向滚动查看更多指标'):tab==='by_doc' && !data.summary.by_doc?'该历史实验未保存 by_doc，无法展示设备分组。':'暂无匹配数据'
}
function showCase(r){
  const j=r.judge||{}, t=r.retrieval||{}
  const fields=[
    ['实际回答',r.answer],['参考答案',r.reference_answer],
    ['综合评语',j.summary_reason],['行为判定依据',j.behavior_reason],['忠实度依据',j.faithfulness_reason],
    ['生成错误',r.generation_error],['要点明细',j.key_points_eval && JSON.stringify(j.key_points_eval,null,2)]
  ]
  document.querySelector('article').innerHTML='<small>'+esc(r.id)+' · '+esc(r.category)+' · '+esc(r.doc_coverage)+'</small><h2>'+esc(r.query)+'</h2>'+
    verdict(r)+'　正确性 '+fmt(r.score,' / 5')+'　忠实度 '+fmt(j.faithfulness_score)+'　要点覆盖 '+fmt(j.key_point_recall)+
    '　文档命中 '+fmt(t.doc_hit)+'　证据覆盖 '+fmt(t.evidence_recall)+'　'+fmt(r.answer_tokens,' tokens')+
    fields.filter(([,v],i)=>i<3||v).map(([l,v])=>'<h3>'+l+'</h3><p>'+esc(v||'—')+'</p>').join('')+
    '<h3>检索证据</h3>'+((r.hits||[]).map((h,i)=>'<details><summary>'+(i+1)+' · '+esc(h.file_name)+'　'+esc(h.loc)+'</summary>'+esc(h.text)+'</details>').join('')||'—')
  $('question').showModal()
  $('question').scrollTop=0
}
$('refresh').onclick=()=>refresh().catch(error)
$('current').onchange=$('base').onchange=()=>load().catch(error)
$('search').oninput=$('filter').onchange=render
document.querySelector('nav').onclick=e=>{
  if(!e.target.dataset.tab) return
  tab=e.target.dataset.tab
  sortKey=$('search').value=''
  $('filter').selectedIndex=0
  document.querySelector('.scroll').scrollTo(0,0)
  render()
}
$('head').onclick=e=>{
  const k=e.target.dataset.key
  if(!k) return
  direction=k===sortKey?-direction:k==='label'?1:-1
  sortKey=k
  render()
}
let catalog=[]
$('dataset').onchange=()=>{
  const item=catalog[$('dataset').selectedIndex]
  $('scope').replaceChildren(new Option('首题试跑','one'),new Option('全部样本 · '+item.count+' 题','all'))
  for(const [name,count] of Object.entries(item.documents)){
    $('scope').add(new Option(name+' · '+count+' 题','doc:'+name))
  }
}
$('launch').onclick=async()=>{
  try{
    catalog=await api('datasets')
    if(!catalog.length) throw Error('未发现可用题集，请检查 data/ 或 evaluation/ 下的 JSON 或 JSONL 题集及题号。')
    const previous=$('dataset').value
    $('dataset').replaceChildren(...catalog.map(d=>new Option(d.name,d.name)))
    if(catalog.some(d=>d.name===previous)) $('dataset').value=previous
    $('dataset').onchange()
    $('mode').value='local'
    $('setup').showModal()
  }catch(e){error(e)}
}
let watching=''
async function poll(){
  const j=await api('jobs')
  const running=j.status==='running'
  $('launch').disabled=running
  $('job').hidden=!running && j.status!=='failed' && !watching
  if(running){
    watching=j.id
    $('job').textContent=j.id+'　推理 '+j.predictions+' / '+(j.total??'…')+'　算分 '+j.scored+' / '+(j.total??'…')
    const p=document.createElement('progress')
    if(j.total){p.max=2*j.total;p.value=j.predictions+j.scored}
    $('job').append(p)
  }else if(j.status==='failed'){
    $('job').textContent='评测失败，请查看 evaluation/runs/'+j.id+'/engine.log'
    watching=''
  }else if(j.status==='done' && watching===j.id){
    $('job').textContent='评测完成 · '+j.id
    watching=''
    $('filter').selectedIndex=0
    $('search').value=''
    await refresh(j.id)
  }
}
$('start').onclick=async()=>{
  if($('mode').value==='live'&&!confirm('确认发送资料并调用可能收费的在线模型？')) return
  $('start').disabled=true
  try{
    const value=$('scope').value
    const selection=value.startsWith('doc:')?{scope:'document',document:value.slice(4)}:{scope:value}
    const j=await api('jobs',{method:'POST',headers:{'Content-Type':'application/json','X-Eval':'start'},
      body:JSON.stringify({...selection,dataset:$('dataset').value,mode:$('mode').value})})
    watching=j.id
    await poll()
  }catch(e){error(e)}
  finally{$('setup').close();$('start').disabled=false}
}
refresh().catch(error)
async function monitor(){
  try{await poll()}catch(e){error(e)}
  setTimeout(monitor,watching?900:5000)
}
monitor()
