import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { ApiError, errorMessage } from './api'
import { recoveryApi, stages } from './recoveryApi'
import type { RecoveryApi, Task } from './recoveryApi'
import RecoveryReview from './RecoveryReview'
import './Recovery.css'

interface Props {
  incident: string
  updated?: Date
  token: string
  setToken: (value: string) => void
}

function authMessage(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 401) return 'Token 无效，请重新输入。'
    if (error.status === 503) return '恢复服务未启用或身份未配置，请检查 API 启动环境。'
  }
  return errorMessage(error)
}

export default function RecoveryPanel({ incident, updated, token, setToken }: Props) {
  const [error, setError] = useState('')
  const [checking, setChecking] = useState(false)
  const controller = useRef<AbortController | null>(null)
  const api = useMemo(() => recoveryApi(token), [token])
  useEffect(() => () => controller.current?.abort(), [])

  const authFailed = useCallback((err: unknown) => {
    if (!(err instanceof ApiError) || ![401, 503].includes(err.status)) return false
    setToken('')
    setError(authMessage(err))
    return true
  }, [setToken])

  async function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (checking) return
    const field = event.currentTarget.elements.namedItem('token') as HTMLInputElement
    const value = field.value.trim()
    if (!value) return
    field.value = ''
    setChecking(true)
    setError('')
    const request = new AbortController()
    controller.current = request
    try {
      const result = await recoveryApi(value).status(request.signal)
      if (request.signal.aborted) return
      if (result.mode !== 'lab-primary') return setError('目标环境不匹配，无法操作。')
      setToken(value)
    } catch (err) {
      if (!request.signal.aborted) setError(authMessage(err))
    } finally {
      if (!request.signal.aborted) setChecking(false)
    }
  }

  return <div className="recovery">
    {!token ? <form className="recover-login" onSubmit={connect} autoComplete="off">
      <h3>连接恢复服务</h3>
      <label>恢复 Token
        <input name="token" type="password" autoComplete="off" required disabled={checking}
          placeholder="输入 X-War-Room-Token" />
      </label>
      <small>仅在本页内存中保留凭据，刷新后需重新连接。普通调查无需登录。</small>
      {error && <p role="alert">{error}</p>}
      <button className="primary" disabled={checking}>{checking ? '正在验证…' : '验证并连接'}</button>
    </form> : <>
      <div className="row">
        <span className="status completed">已连接 · lab-primary</span>
        <button className="link" onClick={() => setToken('')}>断开连接</button>
      </div>
      <Tasks key={incident} incident={incident} updated={updated} api={api} authFailed={authFailed} />
    </>}
  </div>
}

export interface Access {
  api: RecoveryApi
  authFailed: (error: unknown) => boolean
}

function Tasks({ incident, updated, api, authFailed }: Access & Pick<Props, 'incident' | 'updated'>) {
  const storageKey = 'war.recovery.' + incident
  const [selected, setSelected] = useState(() => sessionStorage.getItem(storageKey))
  const [items, setItems] = useState<Task[]>([])
  const [loading, setLoading] = useState(true)
  const [revision, setRevision] = useState(0)
  const [error, setError] = useState('')
  const [starting, setStarting] = useState(false)
  const startRequest = useRef<AbortController | null>(null)
  const [pendingKey, setPendingKey] = useState(() => sessionStorage.getItem(storageKey + '.request'))
  const current = items.find(item => item.remediation_id === selected) ?? items[0]
  const active = items.find(item => ['queued', 'running', 'waiting_approval', 'resuming'].includes(item.status))

  function choose(id: string) {
    sessionStorage.setItem(storageKey, id)
    setSelected(id)
  }

  useEffect(() => () => startRequest.current?.abort(), [])
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    api.list(incident, signal).then(result => {
      if (signal.aborted) return
      setItems(result.items)
      setError('')
    }).catch(err => {
      if (!signal.aborted && !authFailed(err)) setError(errorMessage(err))
    }).finally(() => {
      if (!signal.aborted) setLoading(false)
    })
    return () => controller.abort()
  }, [api, authFailed, incident, revision, updated])

  const update = useCallback((value: Task) => {
    setItems(previous => previous.map(item => item.remediation_id === value.remediation_id
      ? { ...item, status: value.status, updated_at: value.updated_at, stop_reason: value.stop_reason }
      : item))
  }, [])

  async function start() {
    if (starting || loading) return
    const key = pendingKey ?? crypto.randomUUID()
    const controller = new AbortController()
    startRequest.current = controller
    sessionStorage.setItem(storageKey + '.request', key)
    setPendingKey(key)
    setStarting(true)
    setError('')
    try {
      const task = await api.start(incident, key, controller.signal)
      if (controller.signal.aborted) return
      setItems(old => [task, ...old.filter(t => t.remediation_id !== task.remediation_id)])
      choose(task.remediation_id)
      sessionStorage.removeItem(storageKey + '.request')
      setPendingKey(null)
    } catch (err) {
      if (controller.signal.aborted || authFailed(err)) return
      if (err instanceof ApiError && [404, 409, 422].includes(err.status)) {
        sessionStorage.removeItem(storageKey + '.request')
        setPendingKey(null)
      }
      setError(errorMessage(err))
    } finally {
      if (!controller.signal.aborted) setStarting(false)
    }
  }

  return <>
    <div className="row recover-tools">
      <h3>恢复任务 · {items.length}</h3>
      <button disabled={loading || starting} onClick={() => { setLoading(true); setRevision(n => n + 1) }}>刷新任务</button>
      <button className="primary" disabled={loading || starting || !!error || (!!active && !pendingKey)} onClick={start}>
        {starting ? '启动中…' : pendingKey ? '重试原评估' : '启动恢复评估'}
      </button>
    </div>
    <small>评估会发起独立调查并调用模型。批准后才会修改主实验栈。</small>
    {error && <p role="alert">{error} 请先刷新任务核对结果。</p>}
    {pendingKey && !starting && <p>上次启动结果未确认。重试会沿用原请求编号。</p>}
    {active && active !== current && <button className="link" onClick={() => choose(active.remediation_id)}>查看进行中的任务</button>}
    {current ? <>
      <select aria-label="选择恢复任务" value={current.remediation_id} disabled={starting}
        onChange={e => choose(e.target.value)}>
        {items.map(item => <option key={item.remediation_id} value={item.remediation_id}>
          {new Date(item.updated_at).toLocaleString('zh-CN')} · {stages[item.status] ?? item.status} · {item.remediation_id.slice(0, 12)}
        </option>)}
      </select>
      <RecoveryReview key={current.remediation_id} id={current.remediation_id} incident={incident}
        api={api} authFailed={authFailed} onUpdate={update} revision={revision} updated={updated} />
    </> : !error && <p className="empty">{loading ? '正在找回恢复任务…' : '当前事件暂无恢复任务'}</p>}
  </>
}
