import { useState } from 'react'
import type { FormEvent, RefObject } from 'react'
import { ApiError, createIncident, errorMessage } from './api'
import type { Incident, ServiceName } from './api'

function localTime(date: Date) {
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

function recentWindow() {
  const end = new Date()
  return { start: localTime(new Date(end.getTime() - 300000)), end: localTime(end) }
}

interface Props {
  dialog: RefObject<HTMLDialogElement | null>
  onCreated: (incident: Incident) => void
}

export default function IncidentForm({ dialog, onCreated }: Props) {
  const [range, setRange] = useState(recentWindow)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (saving) return
    const form = event.currentTarget
    const data = new FormData(form)
    const symptom = String(data.get('symptom')).trim()
    const start = new Date(range.start)
    const end = new Date(range.end)
    const duration = end.getTime() - start.getTime()
    if (!symptom) return setError('请填写事件症状。')
    if (!(duration > 0 && duration <= 3600000)) {
      return setError('结束时间须晚于开始时间，时间跨度最多 1 小时。')
    }

    setSaving(true)
    setError('')
    try {
      const incident = await createIncident({
        service_name: data.get('service') as ServiceName,
        symptom,
        start: start.toISOString(),
        end: end.toISOString(),
      })
      onCreated(incident)
      form.reset()
      dialog.current?.close()
    } catch (err) {
      const uncertain = !(err instanceof ApiError) || err.status >= 500
      setError(errorMessage(err) + (uncertain ? ' 创建结果未知，请先关闭并刷新列表核对，避免重复创建。' : ''))
    } finally {
      setSaving(false)
    }
  }

  return (
    <dialog ref={dialog} aria-labelledby="form-title"
      onCancel={event => { if (saving) event.preventDefault() }}
      onToggle={event => { if (event.newState === 'open') setRange(recentWindow()) }}
      onClose={() => setError('')}>
      <form onSubmit={submit}>
        <h2 id="form-title">创建事件</h2>
        <fieldset disabled={saving}>
          <label>目标服务
            <select name="service">
              <option value="order">order</option>
              <option value="payment">payment</option>
            </select>
          </label>
          <label>事件症状
            <textarea name="symptom" required maxLength={1000} rows={4}
              placeholder="描述观察到的异常，例如订单提交时支付超时" />
          </label>
          <div className="row">
            <span>时间窗口 · 本地时间</span>
            <button type="button" className="link" onClick={() => setRange(recentWindow())}>最近 5 分钟</button>
          </div>
          <div className="dates">
            <label>开始时间<input type="datetime-local" required value={range.start}
              onChange={e => setRange({ ...range, start: e.target.value })} /></label>
            <label>结束时间<input type="datetime-local" required value={range.end}
              onChange={e => setRange({ ...range, end: e.target.value })} /></label>
          </div>
          {error && <p role="alert">{error}</p>}
          <div className="actions">
            <button type="button" onClick={() => dialog.current?.close()}>取消</button>
            <button className="primary" type="submit">{saving ? '创建中…' : '创建事件'}</button>
          </div>
        </fieldset>
      </form>
    </dialog>
  )
}
