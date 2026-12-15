import { useEffect, useEffectEvent, useState } from 'react'
import { ApiError, errorMessage, getEvents, getEvidence, getInvestigation, getReport } from './api'
import type { Evidence, Investigation, InvestigationSummary, Report, TraceEvent } from './api'
import './InvestigationDetail.css'

const tabs = ['调查报告', '执行轨迹', '证据列表'] as const
type Tab = typeof tabs[number]
type Cite = (id: string) => void
const outcomes = {
  likely_cause: '发现可能原因', insufficient_evidence: '证据不足', no_anomaly_observed: '未观测到异常',
}
const statuses: Record<string, string> = {
  queued: '排队中', running: '调查中', completed: '已完成', failed: '调查失败', timed_out: '调查超时',
  ok: '成功', empty: '空数据', error: '错误', interrupted: '中断', cancelled: '已取消', observed: '有观测值',
}
const eventNames: Record<string, string> = {
  investigation_started: '调查开始', investigation_finished: '调查结束',
  model_started: '调用模型', model_result: '模型返回', tool_started: '调用工具', tool_result: '工具返回',
  route: '任务分配', aggregate: '证据聚合',
}

function time(value: string) {
  return new Date(value).toLocaleString('zh-CN', { hour12: false })
}

function References({ ids, cite }: { ids: string[]; cite: Cite }) {
  return <div className="citations">{ids.map(id =>
    <button key={id} onClick={() => cite(id)} title={id}>↗ {id}</button>
  )}</div>
}

function Notes({ title, notes }: { title: string; notes: string[] }) {
  return <section>
    <h4>{title}</h4>
    {notes.length ? <ul>{notes.map((note, i) => <li key={i}>{note}</li>)}</ul> : <small>无</small>}
  </section>
}

function ReportView({ report, id, cite }: { report: Report; id: string; cite: Cite }) {
  return <div className="report">
    <div className="row">
      <strong className="verdict">{outcomes[report.conclusion]}</strong>
      <span className="muted">{report.report_status === 'validated' ? '校验通过' : '降级报告'}</span>
      <a href={`/api/investigations/${id}/report?format=markdown`} target="_blank" rel="noopener noreferrer">查看 Markdown ↗</a>
    </div>
    {report.validation_error && <p role="alert">{report.validation_error}</p>}
    <p>{report.summary}</p>
    <h4>观测事实</h4>
    {!report.findings.length && <small>暂无可引用的观测事实</small>}
    {report.findings.map((finding, i) => <article key={i}>
      {finding.statement}
      <References ids={finding.evidence_ids} cite={cite} />
    </article>)}
    <h4>候选原因</h4>
    {!report.hypotheses.length && <small>未提出候选原因</small>}
    {report.hypotheses.map((hypothesis, i) => <article key={i}>
      <strong>置信度 · {{ low: '低', medium: '中', high: '高' }[hypothesis.confidence]}</strong>
      <p>{hypothesis.explanation}</p>
      <References ids={hypothesis.evidence_ids} cite={cite} />
    </article>)}
    <Notes title="缺失证据" notes={report.missing_evidence} />
    <Notes title="建议" notes={report.recommendations} />
  </div>
}

function Timeline({ events, cite }: { events: TraceEvent[]; cite: Cite }) {
  if (!events.length) return <p className="empty">暂无轨迹记录</p>
  // Parallel calls may interleave. Only matching attempt IDs share a number.
  const attempts = new Map<string, number>()
  for (const event of events) {
    if (event.attempt_id && !attempts.has(event.attempt_id)) {
      attempts.set(event.attempt_id, attempts.size + 1)
    }
  }
  return <ol className="timeline">
    {events.map((e, i) => <li key={i}>
      <time title={time(e.timestamp)}>{new Date(e.timestamp).toLocaleTimeString('zh-CN', { hour12: false })}</time>
      <div>
        <div className="event-title">
          {e.attempt_id && <span title={e.attempt_id}>#{attempts.get(e.attempt_id)}</span>}
          <strong>{eventNames[e.event] ?? e.event}</strong>
          {e.tool_name ?? e.model_name}
          {e.status && <span className={`status ${e.status}`}>{statuses[e.status] ?? e.status}</span>}
          {e.elapsed_ms != null && <small>{e.elapsed_ms} ms</small>}
        </div>
        <small>{[e.node, e.expert, e.role, e.task_id, e.task_ids?.join(' / ')].filter(Boolean).join(' · ')}</small>
        {e.event === 'model_result' && <p>Token 输入 {e.input_tokens ?? '—'} · 输出 {e.output_tokens ?? '—'}</p>}
        {e.reason && <p>{e.reason}</p>}
        {e.tool_budget != null && <p>工具预算 {e.tool_budget} 次</p>}
        {e.next_node && <p>下一节点 · {e.next_node}</p>}
        {e.missing_evidence?.map((note, j) => <p key={j}>{note}</p>)}
        {(e.error_code || e.stop_reason) && <code>{e.error_code || e.stop_reason}</code>}
        <References ids={e.evidence_ids ?? (e.evidence_id ? [e.evidence_id] : [])} cite={cite} />
      </div>
    </li>)}
  </ol>
}

function EvidenceList({ index, focus }: { index: Record<string, Evidence>; focus: string }) {
  const found = !!index[focus]
  useEffect(() => {
    if (!focus || !found) return
    const entry = document.getElementById(focus) as HTMLDetailsElement | null
    if (entry) {
      entry.open = true
      entry.querySelector('summary')?.focus({ preventScroll: true })
      entry.scrollIntoView({ block: 'start' })
    }
  }, [focus, found])

  return <div className="evidence">
    {focus && !index[focus] && <p role="alert">索引中未找到 {focus}</p>}
    {!Object.keys(index).length && <p className="empty">当前没有已归档的证据</p>}
    {Object.values(index).map(record => <details key={record.evidence_id} id={record.evidence_id}>
      <summary>
        <strong>{record.source} · {record.kind}</strong>　{record.service_names.join(' / ')}
        <span className={`status ${record.quality}`}>{statuses[record.quality] ?? record.quality}</span>
        <code>{record.evidence_id}</code>
      </summary>
      <p>{record.summary}</p>
      <small>时间窗口（本地）</small>
      <p>{time(record.start)} — {time(record.end)}</p>
      <small>采集于 {time(record.retrieved_at)}{record.truncated && ' · 内容有截断'}</small>
      <h4>查询参数</h4><pre>{JSON.stringify(record.query, null, 2)}</pre>
      <h4>观测结果</h4><pre>{JSON.stringify(record.observations, null, 2)}</pre>
      <h4>归档相对路径</h4><code>{record.raw_ref}</code>
      <small>SHA-256</small><code>{record.raw_sha256}</code>
    </details>)}
  </div>
}

interface Props {
  selected: InvestigationSummary | string
  evidenceId?: string
  updated?: Date
  onJob?: (job: Investigation) => void
}

export default function InvestigationDetail({ selected, updated, onJob, evidenceId }: Props) {
  const id = typeof selected === 'string' ? selected : selected.investigation_id
  const [job, setJob] = useState<Investigation>()
  const [events, setEvents] = useState<TraceEvent[]>()
  const [report, setReport] = useState<Report>()
  const [index, setIndex] = useState<Record<string, Evidence>>()
  const [tab, setTab] = useState<Tab>(evidenceId ? '证据列表' : '调查报告')
  const [focus, setFocus] = useState(evidenceId ?? '')
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [retry, setRetry] = useState(0)
  const [waiting, setWaiting] = useState(false)
  const showEvidence = tab === '证据列表'
  const current = job ?? (typeof selected === 'string' ? undefined : selected)
  const running = current?.status === 'queued' || current?.status === 'running'
  const evidenceVisible = useEffectEvent(() => showEvidence)

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let timer: number

    async function load<T>(name: string, request: Promise<T>, save: (data: T) => void) {
      try {
        const data = await request
        if (signal.aborted) return
        save(data)
        setErrors(old => ({ ...old, [name]: '' }))
        return data
      } catch (err) {
        if (signal.aborted) return
        const pending = name === '报告' && err instanceof ApiError && err.status === 409
        if (pending) setWaiting(true)
        setErrors(old => ({ ...old, [name]: pending ? '' : errorMessage(err) }))
      }
    }

    async function sync() {
      const latest = await load('状态', getInvestigation(id, signal), data => {
        setJob(data)
        onJob?.(data)
      })
      if (!latest || signal.aborted) return
      const active = latest.status === 'queued' || latest.status === 'running'
      await Promise.all([
        load('轨迹', getEvents(id, signal), setEvents),
        (!active || evidenceVisible()) && load('证据', getEvidence(id, signal), setIndex),
        latest.report_available && load('报告', getReport(id, signal), data => {
          setReport(data)
          setWaiting(false)
        }),
      ])
      if (!signal.aborted && active) timer = window.setTimeout(sync, 2000)
    }

    void sync()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [id, onJob, updated, retry])

  function cite(evidenceId: string) {
    setFocus(evidenceId)
    setTab('证据列表')
  }

  const failures = Object.entries(errors).filter(([, message]) => message)
  function count(kind: string, total?: number | null) {
    if (!running || !events) return total ?? '—'
    return events.filter(event => event.event === kind + '_started').length
  }

  return <div className="investigation">
    {current ? <div className="job-info">
      <div className="row">
        <span className={`status ${current.status}`}>{statuses[current.status]}</span>
        <small>{running ? (errors['状态'] ? '同步已暂停' : '约每 2 秒更新') : time(current.updated_at)}</small>
      </div>
      <code>{id}</code>
      <dl>
        <div><dt>工作流</dt><dd>{current.workflow}</dd></div>
        <div><dt>采证方式</dt><dd>{job?.transport ?? '—'}</dd></div>
        <div><dt>模型调用</dt><dd>{count('model', job?.model_calls)}</dd></div>
        <div><dt>工具尝试</dt><dd>{count('tool', job?.tool_attempts)}</dd></div>
      </dl>
      {(job?.error || job?.stop_reason) && <small>终止原因 · {job.error || job.stop_reason}</small>}
    </div> : !errors['状态'] && <p>正在读取关联调查…</p>}
    {failures.length > 0 && <div role="alert">
      {failures.map(([name, message]) => <p key={name}>{name}同步失败：{message}</p>)}
      <button onClick={() => setRetry(n => n + 1)}>重试读取</button>
    </div>}
    <div className="sections" aria-label="调查详情">
      {tabs.map(name => <button key={name} aria-pressed={name === tab}
        onClick={() => { setTab(name); setFocus('') }}>
        {name}{name === '执行轨迹' && events && <span>{events.length}</span>}
        {name === '证据列表' && index && <span>{Object.keys(index).length}</span>}
      </button>)}
    </div>
    {tab === '调查报告' && (report
      ? <ReportView report={report} id={id} cite={cite} />
      : !errors['报告'] && !errors['状态'] && <p className="empty">
        {waiting ? '报告尚未就绪' : running ? '调查进行中，可在执行轨迹中查看进度' :
          !job || job.report_available ? '正在读取报告…' : '本次调查未生成报告'}
        {waiting && <button className="link" onClick={() => setRetry(n => n + 1)}>重新读取</button>}
      </p>)}
    {tab === '执行轨迹' && (events ? <Timeline events={events} cite={cite} />
      : !errors['轨迹'] && !errors['状态'] && <p className="empty">正在读取轨迹…</p>)}
    {showEvidence && (index ? <EvidenceList index={index} focus={focus} />
      : !errors['证据'] && !errors['状态'] && <p className="empty">正在读取证据…</p>)}
  </div>
}
