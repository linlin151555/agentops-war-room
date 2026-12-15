export type ServiceName = 'order' | 'payment'

export type Workflow = 'single' | 'multi'

export type InvestigationStatus =
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'timed_out'

export interface InvestigationSummary {
  investigation_id: string
  status: InvestigationStatus
  workflow: Workflow
  updated_at: string
}

export interface IncidentCreate {
  service_name: ServiceName
  start: string
  end: string
  symptom: string
}

export interface Incident extends IncidentCreate {
  incident_id: string
  created_at: string
}

export interface Investigation extends InvestigationSummary {
  transport: 'direct' | 'mcp' | null
  report_available: boolean
  incident_id: string
  request_key: string
  model_calls: number | null
  tool_attempts: number
  stop_reason: string | null
  error: string | null
}

export interface IncidentListItem extends Incident {
  investigations: InvestigationSummary[]
}

interface IncidentListResponse {
  items: IncidentListItem[]
}

const messages: Record<string, string> = {
  INCIDENT_NOT_FOUND: '事件不存在，请刷新列表。',
  INVESTIGATION_NOT_FOUND: '调查不存在，请刷新列表。',
  REQUEST_KEY_CONFLICT: '请求编号已用于其他事件，请重新启动调查。',
  INVESTIGATION_BUSY: '已有调查正在执行，请稍后再试。',
  KNOWLEDGE_INDEX_UNAVAILABLE: '知识索引缺失或已过期，请检查手册并重新运行 index_runbooks。',
  EMBEDDING_UNAVAILABLE: '向量服务不可用，请检查 Ollama 是否运行并已安装 BGE-M3。',
}

export class ApiError extends Error {
  status: number

  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export function errorMessage(error: unknown) {
  return error instanceof ApiError ? error.message : '连接失败或请求超时，请检查 API 服务。'
}

export async function request<T>(
  path: string,
  options?: RequestInit,
  timeoutMs = 15000,
): Promise<T> {
  const timeout = AbortSignal.timeout(timeoutMs)
  const signal = options?.signal ? AbortSignal.any([options.signal, timeout]) : timeout
  const response = await fetch(`/api${path}`, { ...options, signal })

  if (!response.ok) {
    const body = await response.json().catch(() => null)
    const detail = body?.detail
    const message = typeof detail === 'string'
      ? messages[detail] ?? detail
      : response.status === 422 ? '提交的参数无效，请检查输入。' : `请求失败，HTTP ${response.status}`
    throw new ApiError(response.status, message)
  }

  return response.json()
}

export interface SearchResult {
  query: string
  hits: {
    score: number
    chunk: {
      chunk_id: string
      title: string
      section: string
      version: string
      source_path: string
      references: string
      text: string
      content_hash: string
    }
  }[]
  message: string | null
}

export interface KnowledgeAnswer extends SearchResult {
  status: 'answered' | 'no_hits' | 'insufficient_knowledge' | 'fallback'
  answers: { text: string; chunk_ids: string[] }[]
}

export function queryKnowledge(mode: 'search' | 'ask', query: string, topK: number, signal: AbortSignal) {
  return request<SearchResult | KnowledgeAnswer>(`/knowledge/${mode}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
    body: JSON.stringify({ query, top_k: topK }),
    signal,
  }, mode === 'ask' ? 210000 : 135000)
}

export async function listIncidents(
  signal?: AbortSignal,
): Promise<IncidentListItem[]> {
  const result = await request<IncidentListResponse>(
    '/incidents',
    { signal },
  )

  return result.items
}

function post<T>(path: string, data: unknown) {
  return request<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  })
}

export function createIncident(data: IncidentCreate) {
  return post<Incident>('/incidents', data)
}

export function startInvestigation(id: string, key: string) {
  return post<Investigation>(`/incidents/${id}/investigations`, { request_key: key })
}

export function getInvestigation(id: string, signal: AbortSignal) {
  return request<Investigation>(`/investigations/${id}`, { signal })
}

export interface TraceEvent {
  timestamp: string
  event: string
  attempt_id?: string
  status?: string
  role?: string
  expert?: string
  node?: string
  model_name?: string
  tool_name?: string
  elapsed_ms?: number
  input_tokens?: number | null
  output_tokens?: number | null
  error_code?: string
  stop_reason?: string
  evidence_id?: string
  evidence_ids?: string[]
  task_id?: string
  task_ids?: string[]
  tool_budget?: number
  reason?: string
  next_node?: string
  missing_evidence?: string[]
}

export interface Report {
  report_status: 'validated' | 'fallback'
  validation_error: string | null
  conclusion: 'likely_cause' | 'insufficient_evidence' | 'no_anomaly_observed'
  summary: string
  findings: { statement: string; evidence_ids: string[] }[]
  hypotheses: { explanation: string; confidence: 'low' | 'medium' | 'high'; evidence_ids: string[] }[]
  missing_evidence: string[]
  recommendations: string[]
}

export interface Evidence {
  evidence_id: string
  source: string
  kind: string
  service_names: string[]
  quality: 'observed' | 'empty'
  summary: string
  start: string
  end: string
  retrieved_at: string
  query: Record<string, unknown>
  observations: Record<string, unknown>
  raw_ref: string
  raw_sha256: string
  truncated: boolean
}

export function getEvents(id: string, signal: AbortSignal) {
  return request<TraceEvent[]>(`/investigations/${id}/events`, { signal })
}

export function getEvidence(id: string, signal: AbortSignal) {
  return request<Record<string, Evidence>>(`/investigations/${id}/evidence`, { signal })
}

export function getReport(id: string, signal: AbortSignal) {
  return request<Report>(`/investigations/${id}/report`, { signal })
}
