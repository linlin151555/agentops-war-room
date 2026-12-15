import { useEffect, useRef, useState } from 'react'
import { errorMessage, queryKnowledge } from './api'
import type { KnowledgeAnswer, SearchResult } from './api'
import './KnowledgePanel.css'

const labels = {
  answered: 'AI 排查建议',
  no_hits: '未命中手册',
  insufficient_knowledge: '手册依据不足',
  fallback: '生成降级 · 仅展示原文',
}

const examples = [
  '订单超时但支付稍后成功，应该核对哪两条日志？',
  '缺少 Trace 时如何关联跨服务请求？',
  '恢复支付配置后，如何确认交易恢复正常？',
]

type Mode = 'search' | 'ask'
type Result = SearchResult | KnowledgeAnswer

function Results({ result }: { result: Result }) {
  const entries = useRef(new Map<string, HTMLDetailsElement>())
  const { hits } = result
  const answer = 'answers' in result ? result : null

  function locate(id: string) {
    const entry = entries.current.get(id)
    if (!entry) return
    entry.open = true
    entry.querySelector('summary')?.focus({ preventScroll: true })
    entry.scrollIntoView({ block: 'nearest' })
  }

  return <section className="kb-result">
    <small>本次问题 · {result.query}</small>
    {answer && <h3>{labels[answer.status]}</h3>}
    {result.message && <p className="kb-message">{result.message}</p>}
    {answer?.status === 'answered' && <ol>
      {answer.answers.map((item, i) => <li key={i}>
        {item.text}
        {item.chunk_ids.map(id => {
          const position = hits.findIndex(hit => hit.chunk.chunk_id === id)
          if (position < 0) return <span key={id}>（引用缺失）</span>
          const section = hits[position].chunk.section
          return <button key={id} className="kb-cite" title={section}
            aria-label={`查看引用 ${position + 1}，${section}`}
            onClick={() => locate(id)}>[{position + 1}]</button>
        })}
      </li>)}
    </ol>}
    {hits.length > 0 && <>
      <div className="row kb-heading">
        <h3>检索命中 · {hits.length}</h3>
        <small>按余弦相似度排序</small>
      </div>
      {hits.map(({ chunk, score }, i) => (
        <details key={chunk.chunk_id} ref={node => {
          if (node) entries.current.set(chunk.chunk_id, node)
          else entries.current.delete(chunk.chunk_id)
        }}>
          <summary>
            <span className="kb-rank">[{i + 1}]</span>
            <span><strong>{chunk.section}</strong><small>{chunk.title} · v{chunk.version}</small></span>
            <span className="kb-score">{score.toFixed(4)}</span>
          </summary>
          <div className="kb-source">
            <p>{chunk.text}</p>
            <code>{chunk.source_path}</code>
            <code>{chunk.chunk_id}</code>
            <small>编写依据 · {chunk.references}</small>
            <code>SHA-256 · {chunk.content_hash}</code>
          </div>
        </details>
      ))}
    </>}
  </section>
}

function KnowledgeForm({ symptom = '' }: { symptom?: string }) {
  const [query, setQuery] = useState(symptom)
  const [topK, setTopK] = useState(3)
  const [mode, setMode] = useState<Mode>()
  const [result, setResult] = useState<Result>()
  const [error, setError] = useState('')
  const pending = useRef<AbortController | null>(null)
  const valid = !!query.trim() && query.length <= 500
  useEffect(() => () => pending.current?.abort(), [])

  function cancel() {
    pending.current?.abort()
    pending.current = null
    setMode(undefined)
  }

  async function submit(action: Mode) {
    if (!valid || pending.current) return
    const controller = new AbortController()
    pending.current = controller
    setError('')
    setMode(action)
    try {
      const data = await queryKnowledge(action, query.trim(), topK, controller.signal)
      if (!controller.signal.aborted) setResult(data)
    } catch (err) {
      if (!controller.signal.aborted) setError(errorMessage(err))
    } finally {
      if (pending.current === controller) {
        pending.current = null
        setMode(undefined)
      }
    }
  }

  return <div className="knowledge">
    <div className="row">
      <h3>查询运维手册</h3>
      {symptom && <button className="link" disabled={!!mode} onClick={() => setQuery(symptom)}>填入事件症状</button>}
    </div>
    <p className="muted">手册提供排查方法，当前故障仍需结合调查证据判断。</p>
    <textarea aria-label="知识库问题" rows={3} value={query} disabled={!!mode}
      placeholder="输入排查问题，例如支付超时后如何核对日志？"
      onChange={e => setQuery(e.target.value)} />
    <div className="row">
      <small className={query.length > 500 ? 'kb-over' : ''}>
        {query.length > 500 && '请精简问题，最多 500 个字符。'}{query.length} / 500
      </small>
      <button className="link" disabled={!query || !!mode} onClick={() => setQuery('')}>清空问题</button>
    </div>
    <div className="row kb-actions">
      <label>最多返回
        <select value={topK} disabled={!!mode} onChange={e => setTopK(Number(e.target.value))}>
          {Array.from({ length: 10 }, (_, i) => <option key={i + 1} value={i + 1}>{i + 1} 条</option>)}
        </select>
      </label>
      <div className="actions">
        <button disabled={!valid || !!mode} onClick={() => submit('search')}>检索手册</button>
        <button className="primary" disabled={!valid || !!mode} onClick={() => submit('ask')}>AI 增强回答</button>
      </div>
    </div>
    <small>检索使用本地向量模型。AI 回答会将问题和命中的手册片段发送给 GLM，请勿输入密钥或敏感日志。</small>
    {mode && <p role="status" className="kb-message">
      {mode === 'ask' ? '正在检索并生成回答…' : '正在检索手册…'}
      <button className="link" onClick={cancel}>停止等待</button>
    </p>}
    {error && <p role="alert">{error} {result && '下方保留上次结果。'}可重新点击上方按钮重试。</p>}
    {result ? <Results key={JSON.stringify([result.query, 'answers' in result])} result={result} />
      : !mode && !error && <div className="kb-examples">
        <small>试试这些问题</small>
        {examples.map(text => <button key={text} onClick={() => setQuery(text)}>{text}</button>)}
      </div>}
  </div>
}

export default function KnowledgePanel({ symptom, onClose }: { symptom?: string; onClose?: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const element = dialog.current
    if (!element) return
    element.showModal()
    return () => element.close()
  }, [])

  if (!onClose) return <KnowledgeForm symptom={symptom} />
  return <dialog className="kb-dialog" aria-label="运维知识库" ref={dialog} onCancel={onClose}>
    <div className="row"><h2>运维知识库</h2><button onClick={onClose}>关闭</button></div>
    <KnowledgeForm />
  </dialog>
}
