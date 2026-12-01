import React, { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'
import './history.css'
import AnnotatedView, {type Annotation, type PageInfo} from './AnnotatedView'

type Region = {page:number,box:number[]}
type EvidenceSource = {page:number,box:number[],quote:string,locator?:'ocr'|'model'}
type Entry = {id:string,parent_id?:string,entry_type:string,label?:string,status:string,regions:Region[],attributes:Record<string,Record<string,string>[]>,reasons:string[],review_status:string,signals?:{ocr_score_p10:number|null,ocr_agreement:number|null,ocr_word_count:number,paddle_word_count:number,deletion_strokes:unknown[]},field_evidence?:Record<string,{basis:string,sources?:EvidenceSource[],rule_source?:string}>,extraction_error?:string}
type Folio = {source_id:string,source_filename:string,folio_name?:string,revision:number,metadata:Record<string,string>,metadata_reviewed:boolean,pages:PageInfo[],annotations?:Annotation[],entries:Entry[],issues:{code:string,message:string,page?:number,boxes?:number[][]}[],issues_acknowledged?:{note:string}}
type Batch = {id:string,created:string,updated:string,status:string,source_ids:string[],sources?:Record<string,{filename:string}>,completed:string[],errors:Record<string,string>,progress:Record<string,string>,downloads_ready:boolean}
type Source = {id:string,filename:string,folio_name?:string,kind?:string,page_count:number,uploaded_at?:string|null}
type Summary = {source_id:string,source_filename:string,metadata:Record<string,string>,entries:number,reviewed:number,issues:number}
type HistoryEvent = {id:string,time:string,type:string,actor:string,batch_id?:string|null,revision?:number,details:Record<string,any>}
type SourceHistory = {source:Source,events:HistoryEvent[]}
type Schema = {tables:Record<string,Record<string,{rule:string,source:string}>>,groups:Record<string,string[]>,types:string[],warnings:string[]}

async function api<T>(path:string, options:RequestInit = {}):Promise<T> {
  const response = await fetch(`/api${path}`, {credentials:'same-origin',...options,headers:{...(options.body instanceof FormData ? {} : {'Content-Type':'application/json'}),...options.headers}})
  if (!response.ok) { const body = await response.json().catch(()=>({detail:response.statusText})); throw new Error(typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)) }
  return response.json()
}
const post = <T,>(path:string,body:unknown={}) => api<T>(path,{method:'POST',body:JSON.stringify(body)})
const label = (text:string) => text.replaceAll('_',' ').replaceAll('FT ','').replaceAll('LHOLD','Leasehold')
const percent = (value:number|null|undefined) => value == null ? 'Unavailable' : `${Math.round(value*100)}%`
const uploadTime = new Intl.DateTimeFormat('en-IN', {timeZone:'Asia/Kolkata',day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:true})
const statusNames:Record<string,string> = {'':'Active',Y:'Struck through',C:'Cancelled',U:'Uncertain',B:'Blank page',F:'Cover sheet'}
// crypto.randomUUID needs a secure context (HTTPS or localhost); a plain-HTTP IP origin lacks it.
const uuid = ():string => { const b = new Uint8Array(16)
  if (crypto.getRandomValues) crypto.getRandomValues(b); else for (let i=0;i<16;i++) b[i] = Math.random()*256
  b[6] = b[6] & 15 | 64; b[8] = b[8] & 63 | 128
  return [...b].map((x,i)=>(i===4||i===6||i===8||i===10?'-':'')+x.toString(16).padStart(2,'0')).join('') }
// Intelligent QA is a separate static workspace. Point the sidebar link at its
// deployment with VITE_QA_URL (a base URL or path); defaults to /qa/ beside this app.
const QA_ALLOCATION_URL = `${(import.meta.env.VITE_QA_URL || '/qa/').replace(/\/+$/,'')}/LPS_QA_Allocation.html`

type HistoryPageProps = {sources:Source[],selectedId:string,onSelect:(id:string)=>void,query:string,onQuery:(value:string)=>void,data:SourceHistory|null,loading:boolean,onRetry:()=>void,useModel:boolean,onUseModelChange:(value:boolean)=>void}
function HistoryPage({sources,selectedId,onSelect,query,onQuery,data,loading,onRetry,useModel,onUseModelChange}:HistoryPageProps) {
  const filtered=sources.filter(source=>`${source.filename} ${source.folio_name||''} ${source.id}`.toLowerCase().includes(query.toLowerCase()))
  const date=(value:string)=>value?uploadTime.format(new Date(value)):'Time unavailable'
  const value=(item:unknown)=>item==null?'—':typeof item==='string'?item:JSON.stringify(item)
  // Both Gemini (extraction) and the Modal DocumentOCR service emit model_call_* events; name which one ran.
  const modelName=(details:Record<string,any>)=>{const name=String(details?.model||'');return name?name.startsWith('modal')?'Modal DocumentOCR':'Gemini':details?.phase||details?.operation||'processing'}
  const title=(event:HistoryEvent)=>{
    const details=event.details||{}
    if(event.type==='source_uploaded')return 'Source uploaded'
    if(event.type==='batch_queued')return 'Batch queued'
    if(event.type==='batch_resumed')return `Batch resumed · attempt ${details.attempt||''}`
    if(event.type==='batch_status')return `Batch ${String(details.status||'updated').replaceAll('_',' ')}`
    if(event.type==='processing_stage')return details.stage||'Processing stage'
    if(event.type==='folio_extraction_started')return `Extraction started · attempt ${details.attempt||''}`
    if(event.type==='folio_extraction_completed')return `Extraction saved · ${details.entry_count??0} entries`
    if(event.type==='folio_extraction_failed')return `Extraction failed · ${details.error_type||'worker error'}`
    if(event.type==='model_call_started')return `Model request started · ${modelName(details)} · ${details.phase||details.operation||'processing'}`
    if(event.type==='model_call_completed')return `Model request completed · ${modelName(details)} · ${details.duration_ms??0} ms`
    if(event.type==='model_call_failed')return `Model request failed · ${modelName(details)} · ${details.error_type||'request error'}${details.error_status?` · ${details.error_status}`:''}${details.error_code?` · ${details.error_code}`:''}`
    if(event.type==='model_call_skipped')return `Model request skipped · ${modelName(details)} · ${details.phase||details.operation||'processing'}${details.reason?` · ${details.reason}`:''}`
    if(event.type==='entry_reextract_started')return 'Entry re-extraction started'
    if(event.type==='entry_reextract_completed')return details.extraction_error?`Entry re-extraction failed · ${details.extraction_error}`:'Entry re-extraction completed'
    if(event.type==='entry_reextract_abandoned')return 'Entry re-extraction stopped · revision changed'
    if(event.type==='batch_deleted')return 'Batch deleted'
    if(event.type==='review_action')return details.summary||'Review change saved'
    return event.type.replaceAll('_',' ')
  }
  // One source can be extracted more than once; group its events by run (batch) so the newest run
  // is read first while each run keeps its own chronological log.
  const runs=(events:HistoryEvent[])=>{
    const map=new Map<string,{key:string,batchId:string|null,events:HistoryEvent[]}>()
    for(const event of events){
      const key=event.batch_id||'document'
      const group=map.get(key)||{key,batchId:event.batch_id||null,events:[]}
      group.events.push(event);map.set(key,group)
    }
    const stamp=(group:{events:HistoryEvent[]})=>Math.max(...group.events.map(event=>Date.parse(event.time)||0))
    return [...map.values()].sort((a,b)=>stamp(a)-stamp(b)).map((group,index)=>({...group,run:index+1})).reverse()
  }
  return <div className="workspace history-page">
    <div className="page-heading"><div><div className="eyebrow">SOURCE TRACEABILITY</div><h1>Document history</h1><p>Follow each PDF or image folio from upload through extraction, retries, and review changes.</p></div><span className="outline-tag">Append-only events</span></div>
    <div className="history-settings"><label className="use-model-toggle" title="When off, the GPU OCR model (Modal DocumentOCR) is skipped and local Tesseract text is used instead. The Gemini extraction call is unaffected."><input type="checkbox" checked={useModel} onChange={e=>onUseModelChange(e.target.checked)}/><span className="use-model-switch" aria-hidden="true"/><span className="use-model-label">Use model <strong>{useModel?'Yes':'No'}</strong></span></label></div>
    <div className="history-layout">
      <section className="history-index">
        <div className="history-index-head"><div className="eyebrow">SOURCE REGISTER</div><strong>{sources.length} documents</strong><input aria-label="Search source documents" placeholder="Search filename or source ID" value={query} onChange={event=>onQuery(event.target.value)}/></div>
        <div className="history-source-list">{filtered.map(source=><button key={source.id} className={`history-source${selectedId===source.id?' active':''}`} onClick={()=>onSelect(source.id)}><span className="history-source-kind">{source.kind==='image_folio'?'JPG':'PDF'}</span><span className="history-source-copy"><strong>{source.folio_name||source.filename}</strong><small>{source.filename} · {source.page_count} pages</small></span><span className="history-chevron">›</span></button>)}{!filtered.length&&<div className="empty">No source documents match that search.</div>}</div>
      </section>
      <section className="history-detail">
        {!selectedId?<div className="history-empty"><span className="history-empty-mark">01</span><h2>Select a source document</h2><p>Its upload record and processing history will appear here.</p></div>:loading&&data?.source.id!==selectedId?<div className="history-empty"><span className="history-spinner"/><p>Loading source history…</p></div>:!data||data.source.id!==selectedId?<div className="history-empty"><h2>History unavailable</h2><p>Could not load this document’s events.</p><button className="button secondary" onClick={onRetry}>Try again</button></div>:<>
          <div className="history-detail-head"><div><div className="eyebrow">{data.source.kind==='image_folio'?'IMAGE FOLIO':'PDF SOURCE'} · {data.source.page_count} PAGES</div><h2>{data.source.folio_name||data.source.filename}</h2><p>{data.source.filename}<span className="history-source-id">{data.source.id}</span></p></div><span className="history-count">{data.events.length}<small>events</small></span></div>
          {data.events.length?<div className="history-runs">{runs(data.events).map((group,index)=><details className="history-run" key={group.key} open={index===0}>
            <summary className="history-run-head"><span className="history-run-index">{group.batchId?`Run ${group.run}`:'Document'}</span><span className="history-run-title">{group.batchId?`Batch ${group.batchId.slice(0,8).toUpperCase()}`:'Upload and document record'}</span><span className="history-run-count">{group.events.length} {group.events.length===1?'event':'events'}</span><time dateTime={group.events[group.events.length-1].time}>{date(group.events[group.events.length-1].time)}</time>{index===0&&<span className="history-run-latest">Latest</span>}</summary>
            <div className="history-timeline">{group.events.map(event=><article className={`history-event history-${event.type}`} key={event.id}>
            <div className="history-event-rail"><span/></div><div className="history-event-body">
              <div className="history-event-meta"><span className="history-event-type">{event.type.replaceAll('_',' ')}</span><time dateTime={event.time}>{date(event.time)}</time></div>
              <h3>{title(event)}</h3>
              <div className="history-event-context"><span>{event.actor||'system'}</span>{event.batch_id&&<span>Batch {event.batch_id.slice(0,8).toUpperCase()}</span>}{event.revision!=null&&<span>Revision {event.revision}</span>}</div>
              {Array.isArray(event.details?.changes)&&event.details.changes.length>0&&<div className="history-changes">{event.details.changes.map((change:{field:string,before:unknown,after:unknown},index:number)=><div className="history-change" key={`${change.field}-${index}`}><strong>{change.field}</strong><span>{value(change.before)}</span><b>→</b><span>{value(change.after)}</span></div>)}</div>}
              {Object.entries(event.details||{}).filter(([key,item])=>!['changes','summary','note','legacy','stage','started_at','ended_at'].includes(key)&&item!==''&&item!=null).length>0&&<div className="history-event-facts">{Object.entries(event.details||{}).filter(([key,item])=>!['changes','summary','note','legacy','stage','started_at','ended_at'].includes(key)&&item!==''&&item!=null).map(([key,item])=><span key={key}><strong>{key.replaceAll('_',' ')}</strong><code>{value(item)}</code></span>)}</div>}
              {event.details?.note&&<p className="history-note">“{event.details.note}”</p>}
              {event.details?.legacy&&<p className="history-legacy">Recovered from existing source records; detailed stage tracking was not yet enabled.</p>}
            </div>
          </article>)}</div></details>)}</div>:<div className="history-empty"><h2>No process events yet</h2><p>The source is uploaded, but it has not been added to an extraction batch.</p></div>}
        </>}
      </section>
    </div>
  </div>
}

function App() {
  const [sources,setSources] = useState<Source[]>([]), [batches,setBatches] = useState<Batch[]>([]), [schema,setSchema] = useState<Schema|null>(null)
  const [selected,setSelected] = useState<Set<string>>(new Set()), [batch,setBatch] = useState<Batch|null>(null), [summaries,setSummaries] = useState<Summary[]>([])
  const [folio,setFolio] = useState<Folio|null>(null), [entryId,setEntryId] = useState(''), [draft,setDraft] = useState<Entry|null>(null), [metadata,setMetadata] = useState<Record<string,string>>({})
  const [historyMode,setHistoryMode] = useState(false), [historySourceId,setHistorySourceId] = useState(''), [historyData,setHistoryData] = useState<SourceHistory|null>(null), [historyLoading,setHistoryLoading] = useState(false), [historyQuery,setHistoryQuery] = useState(''), [historyReload,setHistoryReload] = useState(0)
  const [page,setPage] = useState(1), [zoom,setZoom] = useState(100), [busy,setBusy] = useState(false), [error,setError] = useState(''), [notice,setNotice] = useState(''), [mergeIds,setMergeIds] = useState<Set<string>>(new Set())
  const [note,setNote] = useState(''), [showGaps,setShowGaps] = useState(false), [drawing,setDrawing] = useState(false), [drawStart,setDrawStart] = useState<number[]|null>(null), [drawBox,setDrawBox] = useState<number[]|null>(null)
  const [dirty,setDirty] = useState(false), [extracting,setExtracting] = useState(false)
  const [selectedField,setSelectedField] = useState<{table:string,index:number,name:string}|null>(null)
  const [view,setView] = useState<'review'|'annotated'>('review'), [folders,setFolders] = useState<{path:string,name:string,files:File[]}[]>([]), [now,setNow] = useState(Date.now())
  const [useModel,setUseModel] = useState<boolean>(()=>localStorage.getItem('lps:useModel')!=='false')
  function toggleUseModel(value:boolean){setUseModel(value);localStorage.setItem('lps:useModel',String(value))}
  const active = batches.some(b=>['queued','running'].includes(b.status))
  useEffect(()=>{ const t=setInterval(()=>setNow(Date.now()),1000); return ()=>clearInterval(t) },[])

  async function refresh() { const [s,b,sc] = await Promise.all([api<Source[]>('/sources'),api<Batch[]>('/batches'),api<Schema>('/schema')]); setSources(s);setBatches(b);setSchema(sc); return b }
  useEffect(()=>{ refresh().then(b=>{ const id=new URLSearchParams(location.search).get('batch');if(id) loadBatch(id);else if(b.length) loadBatch(b[0].id) }).catch(e=>setError(e.message)) },[])
  useEffect(()=>{ if(!batch || !['queued','running'].includes(batch.status))return;let polling=false;const timer=setInterval(async()=>{if(polling)return;polling=true;try{await loadBatch(batch.id,false)}catch(e){setError((e as Error).message)}finally{polling=false}},2000);return()=>clearInterval(timer) },[batch?.id,batch?.status])
  useEffect(()=>{if(!extracting||!folio||!batch)return;const timer=setInterval(async()=>{try{const f=await api<Folio>(`/batches/${batch.id}/folios/${folio.source_id}`);if(f.revision!==folio.revision){setFolio(f);setExtracting(false);const e=f.entries.find(e=>e.id===entryId);if(e)setDraft(structuredClone(e));setNotice('New extraction is ready for review.')}}catch(e){setError((e as Error).message)}},2000);return()=>clearInterval(timer)},[extracting,folio?.revision])
  useEffect(()=>{if(!historyMode||!historySourceId){setHistoryData(null);return}let cancelled=false;setHistoryData(null);setHistoryLoading(true);api<SourceHistory>(`/sources/${historySourceId}/history`).then(data=>{if(!cancelled)setHistoryData(data)}).catch(e=>{if(!cancelled)setError((e as Error).message)}).finally(()=>{if(!cancelled)setHistoryLoading(false)});return()=>{cancelled=true}},[historyMode,historySourceId,historyReload])

  async function loadBatch(id:string,reset=true) { const b=await api<Batch>(`/batches/${id}`);setBatch(b);setSummaries(await api<Summary[]>(`/batches/${id}/folios`));if(reset){setFolio(null);history.replaceState(null,'',`?batch=${id}`)}setBatches(old=>[b,...old.filter(x=>x.id!==id)]) }
  async function task(fn:()=>Promise<unknown>) {setBusy(true);setError('');setNotice('');try{await fn()}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  function showHistory(sourceId='') {if(dirty&&!confirm('Discard unsaved changes?'))return;setFolio(null);setDirty(false);setHistoryMode(true);if(sourceId)setHistorySourceId(sourceId);else if(!historySourceId)setHistorySourceId(sources[0]?.id||'')}
  function showWorkspace() {if(dirty&&!confirm('Discard unsaved changes?'))return;setFolio(null);setDirty(false);setHistoryMode(false)}
  async function removeBatch() {if(!batch)return;if(!confirm(`Delete batch ${batch.id.slice(0,8)}? This removes its results and QA delivery, but preserves its source files and audit history.`))return;const result=await api<{warnings?:string[]}>(`/batches/${batch.id}`,{method:'DELETE'});setFolio(null);setSummaries([]);const remaining=await refresh();if(remaining.length)await loadBatch(remaining[0].id);else{setBatch(null);setBatches([]);history.replaceState(null,'',location.pathname)}setNotice(result.warnings?.length?`Batch deleted. ${result.warnings.join(' ')}`:'Batch and QA delivery deleted.')}
  async function removeSource(source:Source) {if(!confirm(`Permanently delete ${source.folio_name||source.filename}? This removes the uploaded file and pages, all extracted and reviewed entries, dependent batch results and QA copies, plus this source's audit history. Other folios in shared batches will be kept. This cannot be undone.`))return;const result=await api<{deleted_batches:number,updated_batches:number,warnings:string[]}>(`/sources/${encodeURIComponent(source.id)}`,{method:'DELETE'});setSelected(old=>{const next=new Set(old);next.delete(source.id);return next});const remaining=await refresh();if(batch&&remaining.some(item=>item.id===batch.id))await loadBatch(batch.id);else if(remaining.length)await loadBatch(remaining[0].id);else{setBatch(null);setFolio(null);setSummaries([]);history.replaceState(null,'',location.pathname)}setNotice(result.warnings?.length?`Source deleted. ${result.warnings.join(' ')}`:'Source, dependent entries, files, and QA copies deleted.')}
  const sourceBusy = (sourceId:string) => batches.some(item=>item.source_ids.includes(sourceId)&&['queued','running'].includes(item.status))
  async function openFolio(id:string) {if(!batch)return;if(dirty&&!confirm('Discard unsaved changes?'))return;const f=await api<Folio>(`/batches/${batch.id}/folios/${id}`);setFolio(f);setMetadata({...f.metadata});setNote('');setMergeIds(new Set());chooseEntry(f.entries[0],false);setShowGaps(false);setView('review')}
  function chooseEntry(entry:Entry,confirmDirty=true) {if(confirmDirty&&dirty&&!confirm('Discard unsaved changes?'))return;setEntryId(entry.id);setDraft(structuredClone(entry));setPage(entry.regions[0]?.page||1);setDirty(false);setNote(entry.review_status==='reviewed'?'Previously reviewed':'');setDrawing(false);setSelectedField(null)}
  async function review(action:Record<string,unknown>) {if(!folio||!batch)return;const f=await post<Folio>(`/batches/${batch.id}/folios/${folio.source_id}/review`,{revision:folio.revision,action_id:uuid(),action});setFolio(f);setMetadata({...f.metadata});const e=f.entries.find(e=>e.id===entryId)||f.entries[0];if(e)chooseEntry(e,false);setSummaries(await api<Summary[]>(`/batches/${batch.id}/folios`));setNotice('Saved. Current CSV reflects this revision.');}
  async function saveDraft() {if(!draft)return;await review({kind:'edit',entry_id:draft.id,status:draft.status,entry_type:draft.entry_type,regions:draft.regions,attributes:draft.attributes,note});}
  function field(table:string,index:number,name:string,value:string) {if(!draft)return;const updated=structuredClone(draft);updated.attributes[table][index][name]=value;setDraft(updated);setDirty(true)}
  function regionValue(index:number,axis:number,value:number) {if(!draft)return;const updated=structuredClone(draft);updated.regions[index].box[axis]=value*10;setDraft(updated);setDirty(true)}
  function selectFolder(files:File[]) {
    setError('');setFolders([]);const groups=new Map<string,File[]>()
    for(const file of files) {
      const parts=file.webkitRelativePath.split('/')
      if(parts.some(p=>p.startsWith('.'))||! /\.(jpe?g)$/i.test(file.name))continue
      if(parts.length<2){setError('Folder paths are unavailable in this browser. Use the folio-root CLI command.');return}
      const path=parts.slice(0,-1).join('/');groups.set(path,[...(groups.get(path)||[]),file])
    }
    setFolders([...groups].sort(([a],[b])=>a.localeCompare(b)).map(([path,pages])=>({path,name:path.split('/').at(-1)!,files:pages})))
    if(!groups.size)setError('No JPEG folios found in the selected folder.')
  }
  async function importFolders() {
    const imported:string[]=[]
    try {
      for(const folder of folders) {
        const form=new FormData();form.append('folio_name',folder.name);folder.files.forEach(file=>form.append('files',file,file.name))
        const result=await api<Source>('/sources/folio',{method:'POST',body:form});imported.push(result.id)
      }
      setFolders([]);setNotice(`${imported.length} image folios imported. Select Start extraction to run inference.`)
    } finally {await refresh();setSelected(new Set(imported))}
  }
  const pageNo = (index:number) => folio?.pages[index-1]?.source_page_number??index
  const rootDownload = batch ? `/api/batches/${batch.id}/download` : ''
  const currentFolioDownload = batch&&folio ? `/api/batches/${batch.id}/folios/${folio.source_id}/csv` : ''
  const currentFolioCoordinates = batch&&folio ? `/api/batches/${batch.id}/folios/${folio.source_id}/coordinates` : ''
  const evidenceKey = selectedField ? `${selectedField.table}[${selectedField.index}].${selectedField.name}` : ''
  const rawEvidenceSources = evidenceKey ? draft?.field_evidence?.[evidenceKey]?.sources||[] : []
  const locatedAnnotation = draft&&evidenceKey ? folio?.annotations?.find(a=>a.id===`${draft.id}:${evidenceKey}`) : undefined
  const locatedSources = locatedAnnotation?.sources.filter(s=>s.locator==='ocr')||[]
  const fieldEvidenceSources = locatedSources.length ? locatedSources : rawEvidenceSources
  return <div className="app-shell">
    <aside className="sidebar"><a className="brand" href="/"><span className="brand-mark">f.</span><span>folio<span className="brand-caption">LAND RECORD CAPTURE</span></span></a>
      <div className="nav-label">WORKSPACE</div><button className={!folio&&!historyMode?'nav-item selected':'nav-item'} onClick={showWorkspace}><span>▦</span> Batch workspace</button><button className={historyMode?'nav-item selected':'nav-item'} onClick={()=>showHistory()}><span>◷</span> Audit history</button><a className="nav-item" href={QA_ALLOCATION_URL} target="_blank" rel="noreferrer"><span>◈</span> Intelligent QA</a>
<div className="nav-label">RECENT BATCHES</div>{batches.slice(0,8).map(b=>{const date=new Date(b.created).toLocaleDateString(undefined,{month:'short',day:'numeric'});const stems=b.source_ids.map(id=>sources.find(s=>s.id===id)?.filename?.replace(/\.[^.]+$/,'')).filter(Boolean) as string[];const label=stems.length===1?`${date} · folios (${stems[0]})`:`${date} · ${b.source_ids.length} folios`;const same=batches.filter(x=>{const d=new Date(x.created).toLocaleDateString(undefined,{month:'short',day:'numeric'});const s=x.source_ids.map(id=>sources.find(s=>s.id===id)?.filename?.replace(/\.[^.]+$/,'')).filter(Boolean);return (s.length===1?`${d} · folios (${s[0]})`:`${d} · ${s.length} folios`)===label;});const display=same.length>1?`${label}_${same.filter(x=>new Date(x.created)<new Date(b.created)).length+1}`:label;return <button key={b.id} className={`batch-nav ${batch?.id===b.id?'selected':''}`} onClick={()=>task(async()=>{setHistoryMode(false);await loadBatch(b.id)})}><span>{display}</span><small>{b.status.replaceAll('_',' ')}</small></button>})}
      <div className="sidebar-foot"><span className="live-dot"/>Protected workspace<small>Human review · source evidence</small></div>
    </aside>
    <main><header className="topbar"><span>Northern Ireland / Land Registry</span><span className="user-pill">Shared reviewer</span></header>
      {error&&<div className="alert error" role="alert">{error}<button aria-label="Dismiss error" onClick={()=>setError('')}>×</button></div>}
      {notice&&<div className="alert success" role="status">{notice}<button aria-label="Dismiss notice" onClick={()=>setNotice('')}>×</button></div>}
      {!folio?(historyMode?<HistoryPage sources={sources} selectedId={historySourceId} onSelect={setHistorySourceId} query={historyQuery} onQuery={setHistoryQuery} data={historyData} loading={historyLoading} onRetry={()=>setHistoryReload(value=>value+1)} useModel={useModel} onUseModelChange={toggleUseModel}/>:<div className="workspace">
        <div className="page-heading"><div><div className="eyebrow">DOCUMENT AUTOMATION</div><h1>From records to structured data.</h1><p>Extract a batch, download the results, then review the entries that need attention.</p></div><span className="outline-tag">Schema v7.11</span></div>
        <section className="card source-card"><div className="section-heading"><div><h2>Source folios</h2><p>{sources.length} documents available · original scans preserved</p></div><div className="row-actions"><label className="button secondary upload">＋ Select folio folder<input aria-label="Select folio folder" type="file" multiple {...{webkitdirectory:''}} disabled={busy} onChange={event=>{selectFolder(Array.from(event.target.files||[]));event.target.value=''}}/></label><label className="button secondary upload">{busy?'Working…':'＋ Upload PDFs'}<input type="file" multiple accept="application/pdf,.pdf" disabled={busy} onChange={event=>{const files=event.target.files;if(!files)return;task(async()=>{const form=new FormData();Array.from(files).forEach(file=>form.append('files',file));await api('/sources',{method:'POST',body:form});await refresh();setNotice('PDFs uploaded. Select them to start extraction.');});event.target.value=''}}/></label></div></div>
          {folders.length>0&&<div className="folder-preview"><strong>{folders.length} folios · {folders.reduce((n,f)=>n+f.files.length,0)} JPEG pages</strong>{folders.map(f=><p key={f.path}><span>{f.path}</span><span>{f.files.length} pages · {(f.files.reduce((n,p)=>n+p.size,0)/1024/1024).toFixed(1)} MB</span></p>)}<div className="row-actions"><button className="button primary" disabled={busy} onClick={()=>task(importFolders)}>Import image folios</button><button className="text-button" disabled={busy} onClick={()=>setFolders([])}>Cancel</button></div></div>}
          <div className="table-scroll"><table><thead><tr><th><input aria-label="Select all folios" type="checkbox" checked={sources.length>0&&selected.size===sources.length} onChange={e=>setSelected(e.target.checked?new Set(sources.map(s=>s.id)):new Set())}/></th><th>Source file</th><th>Pages</th><th>Source ID</th><th>Uploaded (IST)</th><th>Actions</th></tr></thead><tbody>{sources.map(s=><tr key={s.id}><td><input aria-label={`Select ${s.filename}`} type="checkbox" checked={selected.has(s.id)} onChange={e=>setSelected(old=>{const next=new Set(old);e.target.checked?next.add(s.id):next.delete(s.id);return next})}/></td><td><span className="file-icon">{s.kind==='image_folio'?'JPG':'PDF'}</span>{s.folio_name||s.filename}</td><td>{s.page_count}</td><td className="muted mono">{s.id}</td><td style={{whiteSpace:'nowrap'}}>{s.uploaded_at?<time dateTime={s.uploaded_at}>{uploadTime.format(new Date(s.uploaded_at))}</time>:<span className="muted">Not recorded</span>}</td><td><button className="text-button danger" aria-label={`Delete ${s.filename}`} title={sourceBusy(s.id)?'Interrupt the active batch before deleting this source':'Delete source and all dependent data'} disabled={busy||sourceBusy(s.id)} onClick={()=>task(()=>removeSource(s))}>Delete</button></td></tr>)}</tbody></table>{!sources.length&&<div className="empty">Upload PDFs or select a JPEG folio folder to prepare your first batch.</div>}</div>
          <div className="card-footer"><span>{selected.size} folios selected</span><button className="button primary" disabled={busy||active||!selected.size} onClick={()=>task(async()=>{const b=await post<Batch>('/batches',{source_ids:[...selected],use_model:useModel});await loadBatch(b.id);setSelected(new Set())})}>{active?'Batch in progress':'Start extraction →'}</button></div>
        </section>
        {batch&&<section className="card results-card"><div className="section-heading"><div><div className="eyebrow">BATCH {batch.id.slice(0,8).toUpperCase()}</div><h2>{batch.downloads_ready?'Extraction complete. Your workbook is ready.':batch.status==='interrupted'?'Batch interrupted':'Processing your folios'}</h2><p>{batch.completed.length} of {batch.source_ids.length} complete · {Object.keys(batch.errors).length} failures</p></div><span className={`status-pill ${batch.downloads_ready?'ready':''}`}>{batch.status.replaceAll('_',' ')}</span></div>
          {!batch.downloads_ready&&(() => {
            const pct = Math.round(batch.completed.length / batch.source_ids.length * 100)
            const updatedAt = new Date(batch.updated).getTime()
            const secondsAgo = Math.max(0, Math.floor((now - updatedAt) / 1000))
            const stale = ['queued','running'].includes(batch.status) && secondsAgo > 90
            const elapsed = Math.floor((now - new Date(batch.created).getTime()) / 1000)
            const fmtTime = (s:number) => s>=3600 ? `${Math.floor(s/3600)}h ${Math.floor(s%3600/60)}m` : s>=60 ? `${Math.floor(s/60)}m ${s%60}s` : `${s}s`
            const stageEntries = Object.entries(batch.progress).filter(([id])=>!batch.completed.includes(id))
            const stageLines = stageEntries.map(([id,stage])=>{
              const filename = batch.sources?.[id]?.filename || sources.find(s=>s.id===id)?.filename || id
              return {filename,stage}
            })
            const headline = stageLines[0]?.stage || 'Waiting to start'
            return (<>
              <div className="progress"><div style={{width:`${pct}%`}}/></div>
              <div className="progress-status">
                <span className="progress-headline" title={headline}>{headline}</span>
                <span className={`progress-heartbeat ${stale?'stale':'ok'}`}>
                  {stale ? `⚠ No progress for ${fmtTime(secondsAgo)} — worker may have stopped` : `Updated ${secondsAgo}s ago`}
                </span>
                <span className="progress-elapsed">Elapsed {fmtTime(elapsed)} · {batch.completed.length}/{batch.source_ids.length} folios</span>
              </div>
              {stale && <div className="alert warn">Extraction hasn't reported progress in over 90s. The worker may have been interrupted (e.g. by a service restart). <button className="text-button" onClick={()=>task(async()=>{await post(`/batches/${batch.id}/interrupt`);await post(`/batches/${batch.id}/resume`);await loadBatch(batch.id)})}>Recover & resume</button></div>}
              {stageLines.length>0 && <div className="progress-items">{stageLines.map(({filename,stage})=><p key={filename}><strong title={filename}>{filename.replace(/\.[^.]+$/,'')}</strong><span>{stage}</span></p>)}</div>}
            </>)
          })()}
          {batch.downloads_ready&&<div className="download-banner"><div className="download-symbol">↓</div><div><strong>Download before review</strong><p>The extracted snapshot includes provisional values and review flags.</p></div><a className="button primary" href={`${rootDownload}?version=current&format=manual`}>Export Folio Data ↓</a><a className="button secondary" href={`${rootDownload}?version=extracted`}>Original CSVs</a><a className="button secondary" href={`${rootDownload}?version=current`}>Current CSVs</a><button className="button secondary" disabled={busy} onClick={()=>task(async()=>{const r=await post<{batch:string,folder:string,folios:number}>(`/batches/${batch.id}/push-to-qa`);setNotice(`${r.batch} pushed to QA · ${r.folios} folios → ${r.folder}`)})}>Push to QA →</button>{summaries.length===batch.source_ids.length&&summaries.every(f=>f.reviewed===f.entries)&&<a className="button secondary" href={`${rootDownload}?version=reviewed`}>Reviewed CSVs</a>}</div>}
          {Object.keys(batch.errors).length>0&&<div className="error-list">{Object.entries(batch.errors).map(([id,msg])=><p key={id}><strong>{id}</strong> — {msg}</p>)}</div>}
          {summaries.length>0&&<div className="table-scroll"><table><thead><tr><th>Folio / source</th><th>Entries</th><th>Review</th><th>Actions</th></tr></thead><tbody>{summaries.map(f=><tr key={f.source_id}><td><strong>{f.metadata.folio_number||'Identity to confirm'}</strong><small>{f.metadata.county||'County unknown'} · {f.source_filename}</small></td><td>{f.entries}</td><td><span className="status-pill">{f.reviewed}/{f.entries} reviewed</span>{f.issues>0&&<small>{f.issues} structural checks</small>}</td><td><div className="row-actions">{batch.downloads_ready&&<a href={`/api/batches/${batch.id}/folios/${f.source_id}/csv?version=extracted`}>CSV ↓</a>}<button className="text-button" disabled={!batch.downloads_ready||busy} onClick={()=>task(()=>openFolio(f.source_id))}>Review →</button></div></td></tr>)}</tbody></table></div>}
          <div className="card-footer"><span>Extracted and reviewed versions remain separate.</span><div className="row-actions">{['complete_with_errors','interrupted'].includes(batch.status)&&<button className="button secondary" disabled={busy} onClick={()=>task(async()=>{await post(`/batches/${batch.id}/resume`);await loadBatch(batch.id)})}>Resume unfinished folios</button>}{['queued','running'].includes(batch.status)&&<button className="text-button" disabled={busy} onClick={()=>task(async()=>{await post(`/batches/${batch.id}/interrupt`);await loadBatch(batch.id)})}>Interrupt batch</button>}<button className="text-button danger" disabled={busy||['queued','running'].includes(batch.status)} onClick={()=>task(removeBatch)}>Delete batch</button></div></div>
        </section>}
      </div>):<div className="review-workspace">
        <div className="review-heading"><div><button className="text-button" onClick={()=>{if(!dirty||confirm('Discard unsaved changes?')){setFolio(null);setDirty(false);setHistoryMode(false)}}}>← Batch results</button><h1>Folio {folio.metadata.folio_number||'identity unresolved'} <span>{folio.metadata.county}</span></h1><p>{folio.source_filename} · {folio.entries.length} entries · revision {folio.revision}</p></div><div className="row-actions"><button className="button secondary" onClick={()=>showHistory(folio.source_id)}>Audit history</button><a className="button secondary" href={`${currentFolioDownload}?version=extracted`}>Extracted CSV ↓</a><a className="button secondary" href={`${currentFolioCoordinates}?version=current`}>Coordinates ↓</a><a className="button primary" href={`${currentFolioDownload}?version=current`}>Current CSV ↓</a></div></div>
        <div className="view-tabs" role="tablist" aria-label="Folio view"><button role="tab" aria-selected={view==='review'} onClick={()=>setView('review')}>Review</button><button role="tab" aria-selected={view==='annotated'} disabled={dirty} title={dirty?'Save changes before opening the annotated view':undefined} onClick={()=>setView('annotated')}>Annotated view</button></div>
        {view==='annotated'?<AnnotatedView folio={folio} batchId={batch!.id}/>:<>
        <details className="identity-panel"><summary>Folio identity {folio.metadata_reviewed?'· confirmed':'· confirm before approval'}</summary><div className="metadata-grid">{Object.entries(metadata).map(([key,value])=><label key={key}>{label(key)}<input value={value} onChange={e=>setMetadata({...metadata,[key]:e.target.value})}/></label>)}</div><button className="button secondary" disabled={busy} onClick={()=>task(()=>review({kind:'metadata',values:metadata}))}>Save & confirm identity</button></details>
        <div className="review-grid"><div className="entry-list"><div className="list-heading">ENTRIES <span>{folio.entries.length}</span></div>{folio.entries.map((e,index)=><div key={e.id} className={`entry-list-item ${entryId===e.id?'active':''}`}><input aria-label={`Select entry ${index+1} for merge`} type="checkbox" checked={mergeIds.has(e.id)} onChange={event=>setMergeIds(old=>{const s=new Set(old);event.target.checked?s.add(e.id):s.delete(e.id);return s})}/><button onClick={()=>chooseEntry(e)}><span className="entry-number">{String(index+1).padStart(2,'0')}</span><strong>{e.entry_type}</strong><small>Page {e.regions.map(r=>pageNo(r.page)).filter((p,i,a)=>a.indexOf(p)===i).join(', ')} · {statusNames[e.status]}</small><span className={`mini-status ${e.review_status==='reviewed'?'reviewed':''}`}>{e.review_status==='reviewed'?'Reviewed':'Needs review'}</span></button></div>)}<button className="button secondary full" disabled={mergeIds.size<2||busy} onClick={()=>task(()=>review({kind:'merge',entry_id:[...mergeIds][0],entry_ids:[...mergeIds]}))}>Merge {mergeIds.size} selected</button></div>
          <section className="document-panel"><div className="document-toolbar"><div><button aria-label="Previous page" disabled={page===1} onClick={()=>setPage(page-1)}>‹</button><span>Source page {pageNo(page)} · {page}/{folio.pages.length}</span><button aria-label="Next page" disabled={page===folio.pages.length} onClick={()=>setPage(page+1)}>›</button></div><label>Zoom <select value={zoom} onChange={e=>setZoom(+e.target.value)}>{[75,100,125,150,200].map(v=><option key={v} value={v}>{v}%</option>)}</select></label><button className={`text-button ${drawing?'drawing':''}`} onClick={()=>setDrawing(!drawing)}>{drawing?'Draw a region…':'Draw region'}</button></div>
            <div className="document-scroll"><div className="page-canvas" style={{width:`${zoom}%`}}><img alt={`Original scanned folio page ${pageNo(page)}`} src={`/api/batches/${batch!.id}/folios/${folio.source_id}/pages/${page}`}/><svg viewBox="0 0 1000 1000" preserveAspectRatio="none" className={drawing?'drawing-canvas':''}
              onPointerDown={e=>{if(!drawing)return;const b=e.currentTarget.getBoundingClientRect();setDrawStart([(e.clientX-b.left)/b.width*1000,(e.clientY-b.top)/b.height*1000]);e.currentTarget.setPointerCapture(e.pointerId)}}
              onPointerMove={e=>{if(!drawStart)return;const b=e.currentTarget.getBoundingClientRect();const x=Math.max(0,Math.min(1000,(e.clientX-b.left)/b.width*1000)),y=Math.max(0,Math.min(1000,(e.clientY-b.top)/b.height*1000));setDrawBox([Math.min(drawStart[0],x),Math.min(drawStart[1],y),Math.max(drawStart[0],x),Math.max(drawStart[1],y)])}}
              onPointerUp={()=>{if(drawBox&&draft&&drawBox[2]-drawBox[0]>3&&drawBox[3]-drawBox[1]>3){setDraft({...draft,regions:[...draft.regions,{page,box:drawBox}]});setDirty(true)}setDrawStart(null);setDrawBox(null);setDrawing(false)}}>
              {folio.entries.flatMap(e=>e.regions.filter(r=>r.page===page).map((r,n)=><rect key={`${e.id}-${n}`} className={e.id===entryId?'selected-region':'other-region'} x={r.box[0]} y={r.box[1]} width={r.box[2]-r.box[0]} height={r.box[3]-r.box[1]} onClick={()=>{if(!drawing)chooseEntry(e)}}/>))}
              {draft?.regions.filter(r=>r.page===page).map((r,n)=><rect key={`draft-${n}`} className="draft-region" x={r.box[0]} y={r.box[1]} width={r.box[2]-r.box[0]} height={r.box[3]-r.box[1]}/>)}
              {showGaps&&folio.issues.filter(i=>i.page===page).flatMap(i=>(i.boxes||[]).map((b,n)=><rect key={`${i.code}-${n}`} className="gap-region" x={b[0]} y={b[1]} width={b[2]-b[0]} height={b[3]-b[1]}/>))}
              {drawBox&&<rect className="draft-region" x={drawBox[0]} y={drawBox[1]} width={drawBox[2]-drawBox[0]} height={drawBox[3]-drawBox[1]}/>}
              {selectedField&&fieldEvidenceSources.filter(s=>s.page===page).map((s,n)=><rect key={`field-evt-${n}`} className="field-evidence-region" x={s.box[0]} y={s.box[1]} width={s.box[2]-s.box[0]} height={s.box[3]-s.box[1]}/>)}
            </svg></div></div><div className="document-caption"><span className="legend-key"/>Selected entry · source remains unchanged</div>
          </section>
          {draft&&schema&&<section className="field-panel"><div className="section-heading"><div><div className="eyebrow">ENTRY {folio.entries.findIndex(e=>e.id===entryId)+1}</div><h2>{draft.entry_type}</h2></div><span className="status-pill">{draft.review_status==='reviewed'?'Reviewed':'Needs review'}</span></div>
            <div className="field-panel-scroll">
              <details className="reason-panel"><summary>{draft.reasons.length} review signals</summary>{draft.reasons.map(reason=><span className="reason-tag" key={reason}>{label(reason)}</span>)}</details>
              <div className="field-row"><label>Entry type<select value={draft.entry_type} onChange={e=>{setDraft({...draft,entry_type:e.target.value});setDirty(true)}}>{[...new Set([...schema.types,'Ownership','Charge','Notes','Appurtenances','Unknown','Blank','Cover',draft.entry_type])].map(t=><option key={t}>{t}</option>)}</select></label><label>Entry status<select value={draft.status} onChange={e=>{setDraft({...draft,status:e.target.value});setDirty(true)}}>{Object.entries(statusNames).map(([code,name])=><option key={code} value={code}>{name}</option>)}</select></label></div>
              <details className="regions-panel"><summary>Source boundaries · {draft.regions.length} region(s)</summary>{draft.regions.map((r,index)=><div className="region-editor" key={index}><strong>Page {pageNo(r.page)}</strong><div className="coordinates">{['Left','Top','Right','Bottom'].map((name,axis)=><label key={name}>{name} %<input type="number" min="0" max="100" step="0.1" value={+(r.box[axis]/10).toFixed(1)} onChange={e=>regionValue(index,axis,+e.target.value)}/></label>)}</div><button className="text-button" disabled={draft.regions.length===1} onClick={()=>{setDraft({...draft,regions:draft.regions.filter((_,i)=>i!==index)});setDirty(true)}}>Remove region</button></div>)}<div className="row-actions"><button className="text-button" onClick={()=>{const r=draft.regions[0],middle=(r.box[1]+r.box[3])/2;setDraft({...draft,regions:[{...r,box:[r.box[0],r.box[1],r.box[2],middle]},{...r,box:[r.box[0],middle,r.box[2],r.box[3]]}]});setDirty(true)}}>Prepare two-part split</button><button className="text-button" disabled={draft.regions.length<2||busy} onClick={()=>task(()=>review({kind:'split',entry_id:draft.id,regions:draft.regions}))}>Save as separate entries</button></div><button className="text-button" disabled={busy} onClick={()=>task(()=>review({kind:'add',regions:[{page,box:draft.regions[draft.regions.length-1].box}],entry_type:'Unknown'}))}>Add missed entry from last region</button></details>
              {draft.status?<div className="suppression-note"><strong>Capture rule: fields suppressed</strong><p>Margin and body attributes stay blank for this status. Resolve the status, save, then extract fields if this entry is active.</p></div>:<>
                {Object.entries(draft.attributes).map(([table,records])=><details className="attribute-group" key={table}><summary>{label(table)} <span>{records.length}</span></summary>{records.map((record,index)=><div className="record-editor" key={index}><div className="record-label">Record {index+1}{record._parent_id&&<small> · parent {record._parent_id}</small>}<button aria-label={`Remove ${table} record ${index+1}`} className="text-button" onClick={()=>{const d=structuredClone(draft);d.attributes[table].splice(index,1);setDraft(d);setDirty(true)}}>Remove</button></div>{Object.keys(schema.tables[table]||{}).map(name=>{const evidence=draft.field_evidence?.[`${table}[${index}].${name}`];const isActive=selectedField?.table===table&&selectedField.index===index&&selectedField.name===name;return <label key={name} className={`attribute-field${isActive?' active':''}`}><span title={schema.tables[table][name].rule}>{label(name)}</span><input value={record[name]||''} onChange={e=>field(table,index,name,e.target.value)} onFocus={()=>{setSelectedField({table,index,name});if(evidence?.sources?.length)setPage(evidence.sources[0].page)}}/>{evidence&&<small className="evidence-note">{evidence.basis}{evidence.sources?.length?` · page ${pageNo(evidence.sources[0].page)}: &ldquo;${evidence.sources[0].quote.slice(0,160)}&rdquo;`:''}{evidence.rule_source&&` · ${evidence.rule_source}`}</small>}</label>})}</div>)}<button className="text-button" onClick={()=>{const d=structuredClone(draft);d.attributes[table].push({});setDraft(d);setDirty(true)}}>＋ Add record</button></details>)}
                <label>Add attribute group<select value="" onChange={e=>{if(e.target.value){setDraft({...draft,attributes:{...draft.attributes,[e.target.value]:[{}]}});setDirty(true)}}}><option value="">Select a workbook table…</option>{(schema.groups[draft.entry_type]||['FT_FOLIO_TEXT','FT_MARGINAL_NOTE_DOC']).filter(t=>!draft.attributes[t]?.length).map(t=><option key={t} value={t}>{label(t)}</option>)}</select></label>
              </>}
              <label className="review-note">Reviewer note<textarea value={note} onChange={e=>setNote(e.target.value)} rows={3} placeholder="Record a correction or accepted limitation"/></label>
              <div className="row-actions"><a href={`/api/batches/${batch!.id}/folios/${folio.source_id}/evidence`}>Evidence JSON ↓</a><button className="text-button" disabled={busy||dirty||extracting} onClick={()=>task(async()=>{await post(`/batches/${batch!.id}/folios/${folio.source_id}/entries/${draft.id}/reextract`);setExtracting(true);setNotice('Extracting this region. Your saved revision is protected.')})}>{extracting?'Extracting…':'Re-extract fields'}</button><button className="text-button" onClick={()=>task(async()=>{await openFolio(folio.source_id);setExtracting(false)})}>Refresh</button></div>
            </div><div className="review-footer"><span>{dirty?'Unsaved changes':`Revision ${folio.revision}`}</span><button className="button secondary" disabled={busy||!dirty} onClick={()=>task(saveDraft)}>Save changes</button><button className="button primary" disabled={busy||dirty||extracting} onClick={()=>task(()=>review({kind:'approve',entry_id:draft.id,note}))}>Approve entry ✓</button></div>
          </section>}
        </div>
        </>}
      </div>}
    </main>
  </div>
}

createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>)
