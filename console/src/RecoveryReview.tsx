import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { ApiError, errorMessage } from './api'
import InvestigationDetail from './InvestigationDetail'
import type { Access } from './RecoveryPanel'
import { stages } from './recoveryApi'
import type { Decision, Recovery, Task, Vote } from './recoveryApi'

function time(date: string) {
  return new Date(date).toLocaleString('zh-CN', { hour12: false })
}

function Modal({ children, close, busy = false }: { children: ReactNode; close: () => void; busy?: boolean }) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const element = ref.current!
    element.showModal()
    return () => element.close()
  }, [])
  return <dialog className="review-modal" ref={ref} aria-labelledby="review-title"
    onCancel={e => { e.preventDefault(); if (!busy) close() }}>{children}</dialog>
}

function Json({ title, data }: { title: string; data: unknown }) {
  return <details><summary>{title}</summary><pre>{JSON.stringify(data, null, 2)}</pre></details>
}

function Changes({ plan }: { plan: NonNullable<Recovery['plan']> }) {
  const labels = { delay_seconds: '支付延迟（秒）', decline_payments: '拒绝支付', db_hold_seconds: '数据库占用（秒）' }
  const display = (value: number | boolean) => typeof value === 'boolean' ? (value ? '是' : '否') : value
  return <table className="changes">
    <thead><tr><th>配置项</th><th>预期变更前</th><th>恢复目标</th></tr></thead>
    <tbody>{(Object.keys(labels) as (keyof typeof labels)[]).map(key => (
      <tr key={key} className={plan.expected_before[key] !== plan.desired_after[key] ? 'changed' : ''}>
        <th>{labels[key]}</th><td>{display(plan.expected_before[key])}</td><td>{display(plan.desired_after[key])}</td>
      </tr>
    ))}</tbody>
  </table>
}

function binding(task: Recovery, decision: Decision): Vote | null {
  const { plan, verification: check, pending_approval: pending } = task
  if (task.status !== 'waiting_approval' || task.approval || !plan || !pending || !check?.passed ||
    !pending.verification_passed || !pending.post_check_criteria ||
    plan.target_environment !== 'lab-primary' || pending.target_environment !== plan.target_environment ||
    pending.verification_environment !== check.verification_environment ||
    pending.investigation_id !== task.investigation_id || plan.investigation_id !== task.investigation_id ||
    pending.verification_id !== check.verification_id ||
    [plan, check, pending].some(part => part.remediation_id !== task.remediation_id ||
      part.action_id !== plan.action_id || part.plan_digest !== plan.plan_digest)) return null
  return { decision, action_id: plan.action_id, verification_id: check.verification_id, plan_digest: plan.plan_digest }
}

function signature(task: Recovery) {
  return JSON.stringify([task.plan, task.verification, task.pending_approval])
}

interface Props extends Access {
  id: string
  incident: string
  revision: number
  updated?: Date
  onUpdate: (task: Task) => void
}

export default function RecoveryReview({ id, incident, api, authFailed, onUpdate, revision, updated }: Props) {
  const [task, setTask] = useState<Recovery>()
  const [review, setReview] = useState<{ snapshot: Recovery; vote: Vote }>()
  const [linked, setLinked] = useState<{ id: string; evidence?: string }>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [reload, setReload] = useState(0)
  const submission = useRef<AbortController | null>(null)
  useEffect(() => () => submission.current?.abort(), [])

  useEffect(() => {
    if (busy) return
    const controller = new AbortController()
    const { signal } = controller
    let timer: number
    async function read() {
      try {
        const data = await api.detail(id, signal)
        if (signal.aborted) return
        if (data.incident_id !== incident || data.remediation_id !== id) {
          throw new ApiError(409, '任务归属不一致，请刷新列表。')
        }
        setTask(data)
        setError('')
        onUpdate(data)
        if (review && (!binding(data, review.vote.decision) || signature(data) !== signature(review.snapshot))) {
          setReview(undefined)
          setNotice('审批状态或方案已变化，请重新审阅。')
          return
        }
        if (['queued', 'running', 'resuming', 'waiting_approval'].includes(data.status)) {
          timer = window.setTimeout(read, data.status === 'waiting_approval' ? 5000 : 2000)
        }
      } catch (err) {
        if (signal.aborted || authFailed(err)) return
        setReview(undefined)
        setError(errorMessage(err))
      }
    }
    void read()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [id, incident, api, authFailed, busy, review, reload, revision, updated, onUpdate])

  function open(decision: Decision) {
    if (!task || error || busy) return
    const vote = binding(task, decision)
    if (vote) setReview({ snapshot: task, vote })
  }

  async function confirm() {
    if (!review || busy || submission.current) return
    const controller = new AbortController()
    submission.current = controller
    const { signal } = controller
    setBusy(true)
    let sent = false
    try {
      // Recheck freshness, then send only the immutable fields the operator reviewed.
      const fresh = await api.detail(id, signal)
      if (signal.aborted) return
      if (fresh.remediation_id !== id || fresh.incident_id !== incident ||
          !binding(fresh, review.vote.decision) || signature(fresh) !== signature(review.snapshot)) {
        setNotice('审批状态或方案已变化，本次未提交。请重新审阅。')
        return
      }
      sent = true
      await api.decide(id, review.vote, signal)
      if (!signal.aborted) setNotice('审批决定已登记，请以任务状态和执行记录为准。')
    } catch (err) {
      if (signal.aborted || authFailed(err)) return
      if (err instanceof ApiError && err.status === 409) {
        setNotice('审批冲突，已停止提交。请核对最新审批记录和方案。')
      } else {
        setNotice(sent ? '提交结果未确认，请以回查的审批记录为准。未自动重发。' : '无法复核最新方案，本次未提交。')
      }
    } finally {
      if (!signal.aborted) {
        submission.current = null
        setTask(undefined)
        setReview(undefined)
        setBusy(false)
        setReload(n => n + 1)
      }
    }
  }

  const feedback = <>
    {notice && <p role="status" className="notice">{notice}</p>}
    {error && <p role="alert">{error} <button onClick={() => setReload(n => n + 1)}>重试读取</button></p>}
  </>
  if (!task) return <>{feedback}{!error && <p className="empty">正在读取恢复详情…</p>}</>

  const { plan, verification, investigation_id: job, approval, execution, pending_approval: pending } = task
  const criteria = pending?.post_check_criteria
  const evidence = plan?.evidence_ids ?? task.evidence_ids
  return <>
    {feedback}
    <div className="recovery-summary">
      <div className="row">
        <strong className={`status ${task.status}`}>{stages[task.status] ?? task.status}</strong>
        <small>{time(task.updated_at)}</small>
      </div>
      <code>{task.remediation_id}</code>
      {task.stop_reason && <p>停止原因 · {task.stop_reason}</p>}
      {task.status === 'needs_review' && <p role="alert">请人工核对主栈状态和执行记录，自动操作已停止。</p>}
    </div>
    <h4>关联调查</h4>
    {job ? <button className="link job-link" onClick={() => setLinked({ id: job })}>{job} ↗</button>
      : <p>{['queued', 'running'].includes(task.status) ? '等待调查结果' : '未返回调查编号'}</p>}
    {plan && <>
      <h4>恢复方案</h4>
      <strong>{plan.target_environment} / {plan.target}</strong> · {plan.action}
      <Changes plan={plan} />
      <p>{plan.reason}</p>
      <small>基线 · {plan.baseline_id}</small>
      <code>动作 · {plan.action_id}</code>
      <code>方案摘要 · {plan.plan_digest}</code>
    </>}
    {!!evidence.length && <div className="citations">{evidence.map(key =>
      <button key={key} disabled={!job} onClick={() => job && setLinked({ id: job, evidence: key })}>↗ {key}</button>
    )}</div>}
    {verification && <>
      <h4>独立验证</h4>
      <span className={`status ${verification.passed ? 'completed' : 'failed'}`}>{verification.passed ? '通过' : '未通过'}</span>
      {' '}{verification.verification_environment}
      <code>{verification.verification_id}</code>
      {verification.reason && <p>{verification.reason}</p>}
      <Json title="验证明细" data={verification.result} />
    </>}
    {criteria && <>
      <h4>恢复后复核条件</h4>
      <p>下单 {criteria.order_count} 笔，并发 {criteria.concurrency}，支付成功须达到 {criteria.required_paid_count} 笔。
        允许 5xx 数量 {criteria.allowed_5xx}，耗时上限 {criteria.max_duration_ms} ms。</p>
    </>}
    {task.status === 'waiting_approval' && <div className="decision">
      {binding(task, 'approve') ? <>
        <p>批准会修改主实验栈的 Payment 配置，拒绝将保留当前配置。</p>
        <div className="actions">
          <button disabled={busy || !!error} onClick={() => open('reject')}>拒绝恢复</button>
          <button className="primary" disabled={busy || !!error} onClick={() => open('approve')}>批准恢复</button>
        </div>
      </> : <p>当前验证或审批绑定不完整，无法提交决定。</p>}
    </div>}
    {approval && <>
      <h4>审批记录</h4>
      <p>{approval.decision === 'approve' ? '已批准' : '已拒绝'} · {approval.approved_by} · {time(approval.created_at)}</p>
      <code>{approval.approval_id}</code>
      <Json title="查看审批绑定" data={approval} />
    </>}
    {execution && <>
      <h4>执行与复核</h4>
      <p>执行状态 · {execution.status} {execution.reason}</p>
      <p>恢复后复核 · {task.post_check_passed == null ? '暂无结论' : task.post_check_passed ? '通过' : '未通过'}</p>
      <Json title="执行结果" data={execution} />
    </>}
    {!!task.execution_events.length && <>
      <h4>执行审计</h4>
      {task.execution_events.map((event, i) =>
        <Json key={i} title={time(event.created_at) + ' · ' + event.event} data={event.detail} />)}
    </>}
    {linked && <Modal close={() => setLinked(undefined)}>
      <div className="row"><h2 id="review-title">恢复关联调查</h2>
        <button onClick={() => setLinked(undefined)}>返回审批</button></div>
      <InvestigationDetail selected={linked.id} evidenceId={linked.evidence} />
    </Modal>}
    {review && review.snapshot.plan && <Modal close={() => setReview(undefined)} busy={busy}>
      <h2 id="review-title">{review.vote.decision === 'approve' ? '确认批准恢复？' : '确认拒绝恢复？'}</h2>
      <p>{review.vote.decision === 'approve' ? '批准将实际修改 lab-primary 的 Payment 配置。' : '拒绝将结束本次评估，不修改主栈配置。'}</p>
      <code>{id}</code>
      <Changes plan={review.snapshot.plan} />
      <code>动作 · {review.vote.action_id}</code>
      <code>验证 · {review.vote.verification_id}</code>
      <code>摘要 · {review.vote.plan_digest}</code>
      <div className="actions">
        <button autoFocus disabled={busy} onClick={() => setReview(undefined)}>取消</button>
        <button className={review.vote.decision === 'approve' ? 'commit' : 'primary'} disabled={busy} onClick={confirm}>
          {busy ? '正在核对并提交…' : review.vote.decision === 'approve' ? '确认批准并执行' : '确认拒绝'}
        </button>
      </div>
    </Modal>}
  </>
}
