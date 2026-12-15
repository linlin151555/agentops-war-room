import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, errorMessage, listIncidents, startInvestigation } from './api'
import type { Incident, IncidentListItem, Investigation, InvestigationSummary } from './api'
import IncidentForm from './IncidentForm'
import './App.css'
import InvestigationDetail from './InvestigationDetail'
import RecoveryPanel from './RecoveryPanel'
import KnowledgePanel from './KnowledgePanel'

const labels = {
  queued: '排队中', running: '调查中', completed: '已完成', failed: '调查失败', timed_out: '调查超时',
}

function active(job: InvestigationSummary) {
  return job.status === 'queued' || job.status === 'running'
}

function time(value: string) {
  return new Date(value).toLocaleString('zh-CN', { hour12: false })
}

function Status({ job }: { job?: InvestigationSummary }) {
  return job
    ? <span className={`status ${job.status}`}>{labels[job.status]}</span>
    : <span className="muted">暂无调查</span>
}

export default function App() {
  const dialog = useRef<HTMLDialogElement>(null)
  const [items, setItems] = useState<IncidentListItem[]>([])
  const [incidentId, setIncidentId] = useState(() => sessionStorage.getItem('war.incident'))
  const [jobId, setJobId] = useState(() => sessionStorage.getItem('war.job'))
  const [updated, setUpdated] = useState<Date>()
  const [loading, setLoading] = useState(true)
  const [starting, setStarting] = useState(false)
  const [listError, setListError] = useState('')
  const [startError, setStartError] = useState('')
  const [revision, setRevision] = useState(0)
  const [view, setView] = useState<'investigation' | 'recovery' | 'knowledge'>('investigation')
  const [libraryOpen, setLibraryOpen] = useState(false)
  const [token, setToken] = useState('')

  const incident = items.find(item => item.incident_id === incidentId) ?? items[0]
  const selected = incident?.investigations.find(job => job.investigation_id === jobId)
    ?? incident?.investigations[0]
  const selectedId = selected?.investigation_id
  const runningIncident = items.find(item => item.investigations.some(active))
  const runningId = runningIncident?.investigations.find(active)?.investigation_id
  const pendingKey = 'war.start.' + incident?.incident_id
  const retry = !!sessionStorage.getItem(pendingKey)

  function select(id: string, investigationId = '') {
    setIncidentId(id)
    setJobId(investigationId)
    sessionStorage.setItem('war.incident', id)
    sessionStorage.setItem('war.job', investigationId)
    setStartError('')
  }

  function refresh() {
    setLoading(true)
    setRevision(value => value + 1)
  }

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    listIncidents(signal).then(data => {
      if (signal.aborted) return
      setItems(data)
      setUpdated(new Date())
      setListError('')
    }).catch(err => {
      if (!signal.aborted) setListError(errorMessage(err))
    }).finally(() => {
      if (!signal.aborted) setLoading(false)
    })
    return () => controller.abort()
  }, [revision])

  const updateJob = useCallback((job: Investigation) => {
    setItems(previous => previous.map(item => item.incident_id !== job.incident_id ? item : {
      ...item,
      investigations: item.investigations.map(old => old.investigation_id === job.investigation_id ? job : old),
    }))
  }, [])

  function created(item: Incident) {
    setView('investigation')
    setItems(old => [{ ...item, investigations: [] }, ...old.filter(i => i.incident_id !== item.incident_id)])
    select(item.incident_id)
    refresh()
  }

  async function start() {
    if (!incident || starting) return
    const id = incident.incident_id
    const key = sessionStorage.getItem(pendingKey) ?? crypto.randomUUID()
    sessionStorage.setItem(pendingKey, key)
    setStarting(true)
    setStartError('')
    try {
      const job = await startInvestigation(id, key)
      sessionStorage.removeItem(pendingKey)
      setItems(old => old.map(item => item.incident_id !== id ? item : {
        ...item,
        investigations: [job, ...item.investigations.filter(j => j.investigation_id !== job.investigation_id)],
      }))
      select(id, job.investigation_id)
      refresh()
    } catch (err) {
      const rejected = err instanceof ApiError && [404, 409, 422].includes(err.status)
      if (rejected) sessionStorage.removeItem(pendingKey)
      setStartError(errorMessage(err) + (rejected ? '' : ' 重试将复用原请求编号。'))
      refresh()
    } finally {
      setStarting(false)
    }
  }

  return (
    <>
      <header>
        <div className="container row">
          <h1><svg width="32" height="32" viewBox="0 0 32 32" aria-hidden="true">
            <rect width="32" height="32" rx="8" fill="#2563eb"/>
            <path d="M5 17h6l3-9 4 16 3-9 2 2h4" fill="none" stroke="white" strokeWidth="2" strokeLinejoin="round"/>
          </svg>AgentOps <span>War Room</span></h1>
          <div className="actions">
            <span className="connection">{listError ? '同步异常' : selected && active(selected) ? '调查进行中' : '调查控制台'}</span>
            <button className="library-entry" onClick={() => setLibraryOpen(true)}>运维知识库</button>
          </div>
        </div>
      </header>

      <main className="container">
        <div className="row toolbar">
          <div>
            <h2>事件列表 <span className="count">{items.length}</span></h2>
            <small>{updated ? '列表更新于 ' + updated.toLocaleTimeString('zh-CN') : '事件与历史调查'}</small>
          </div>
          <div className="actions">
            <button disabled={loading || starting} onClick={refresh}>
              {loading ? '加载中…' : listError ? '重试' : '刷新列表'}
            </button>
            <button className="primary" disabled={starting} onClick={() => dialog.current?.showModal()}>＋ 创建事件</button>
          </div>
        </div>

        {listError && <p role="alert">列表同步失败：{listError}{updated && ' 已保留上次结果。'}</p>}
        {!items.length && !listError && <p className="panel empty">{loading ? '正在加载事件…' : '暂无事件，请先创建事件。'}</p>}

        {incident && <div className="workspace">
          <nav className="panel queue" aria-label="事件列表">
            {items.map(item => (
              <button key={item.incident_id} disabled={starting}
                aria-current={item === incident} onClick={() => select(item.incident_id)}>
                <span className="row">
                  <strong>{item.service_name}</strong>
                  <Status job={item.investigations[0]} />
                </span>
                <span className="preview">{item.symptom}</span>
                <span className="row"><small>{time(item.created_at)}</small><small>{item.investigations.length} 次调查</small></span>
              </button>
            ))}
          </nav>

          <section className="panel inspector">
            <div className="row">
              <h2>{incident.service_name}</h2>
              {view === 'investigation' && <button className="primary" disabled={loading || starting || (!!runningId && !retry)}
                onClick={start}>
                {starting ? '正在提交…' : retry ? '重试启动' : runningId ? '已有调查运行中' : '启动调查'}
              </button>}
            </div>
            <code>{incident.incident_id}</code>
            {view === 'investigation' && runningIncident && runningId && runningId !== selectedId && <p className="muted">
              上次同步时有其他调查在运行。
              <button className="link" disabled={starting} onClick={() => select(runningIncident.incident_id, runningId)}>
                查看该调查
              </button>或刷新列表确认状态。
            </p>}
            <p className="symptom">{incident.symptom}</p>
            <small>时间窗口（本地）</small>
            <p>{time(incident.start)} — {time(incident.end)}</p>
            <div className="view-switch">
              <button aria-pressed={view === 'investigation'} onClick={() => { if (view !== 'investigation') refresh(); setView('investigation') }}>调查详情</button>
              <button disabled={starting} aria-pressed={view === 'recovery'} onClick={() => setView('recovery')}>验证与审批</button>
              <button disabled={starting} aria-pressed={view === 'knowledge'} onClick={() => setView('knowledge')}>运维知识库</button>
            </div>
            {view === 'knowledge' && <KnowledgePanel key={incident.incident_id} symptom={incident.symptom} />}
            {view === 'recovery' && <RecoveryPanel incident={incident.incident_id} token={token} setToken={setToken} updated={updated} />}
            {view === 'investigation' && <>
            {startError && <p role="alert">{startError}</p>}
            <h3>历史调查</h3>
            {selected ? <>
              <select aria-label="选择历史调查" value={selectedId} disabled={starting}
                onChange={e => select(incident.incident_id, e.target.value)}>
                {incident.investigations.map(job => (
                  <option key={job.investigation_id} value={job.investigation_id}>
                    {time(job.updated_at)} · {job.workflow} · {labels[job.status]} · {job.investigation_id.slice(0, 12)}
                  </option>
                ))}
              </select>
              <InvestigationDetail key={selected.investigation_id} selected={selected}
                onJob={updateJob} updated={updated} />
            </> : <p className="empty">该事件尚未发起调查</p>}
            </>}
          </section>
        </div>}
      </main>
      <IncidentForm dialog={dialog} onCreated={created} />
      {libraryOpen && <KnowledgePanel onClose={() => setLibraryOpen(false)} />}
    </>
  )
}

