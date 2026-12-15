import { request } from './api'

export const stages = {
  queued: '排队中', running: '评估中', waiting_approval: '等待人工审批', resuming: '恢复处理中',
  completed: '恢复完成', rejected: '已拒绝', policy_rejected: '策略未通过',
  verification_failed: '独立验证失败', needs_review: '需要人工复核',
}

export interface Task {
  incident_id: string
  remediation_id: string
  status: keyof typeof stages
  stop_reason: string | null
  updated_at: string
}

export interface Binding {
  action_id: string
  verification_id: string
  plan_digest: string
}

export type Decision = 'approve' | 'reject'
export type Vote = Binding & { decision: Decision }
type Settings = { delay_seconds: number; decline_payments: boolean; db_hold_seconds: number }

export interface Recovery extends Task {
  investigation_id: string | null
  evidence_ids: string[]
  plan: {
    action_id: string
    remediation_id: string
    investigation_id: string
    action: string
    target: string
    target_environment: string
    baseline_id: string
    expected_before: Settings
    desired_after: Settings
    reason: string
    evidence_ids: string[]
    plan_digest: string
  } | null
  verification: (Binding & {
    remediation_id: string
    verification_environment: string
    passed: boolean
    reason: string | null
    result: unknown
  }) | null
  pending_approval: (Binding & {
    remediation_id: string
    investigation_id: string
    verification_passed: boolean
    verification_environment: string
    target_environment: string
    post_check_criteria: {
      order_count: number
      concurrency: number
      required_paid_count: number
      allowed_5xx: number
      max_duration_ms: number
    }
  }) | null
  approval: (Vote & { approval_id: string; approved_by: string; created_at: string }) | null
  execution: { status: string; reason: string | null; post_check: unknown } | null
  execution_events: { event: string; detail: unknown; created_at: string }[]
  post_check_passed: boolean | null
}

export function recoveryApi(token: string) {
  function call<T>(path: string, signal: AbortSignal, body?: unknown) {
    return request<T>(path, {
      signal, cache: 'no-store', redirect: 'error',
      headers: { 'X-War-Room-Token': token, 'Content-Type': 'application/json' },
      method: body ? 'POST' : 'GET',
      body: body ? JSON.stringify(body) : undefined,
    })
  }

  return {
    status: (signal: AbortSignal) => call<{ mode: string }>('/recovery/status', signal),
    list: (id: string, signal: AbortSignal) =>
      call<{ items: Task[] }>(`/incidents/${id}/remediations`, signal),
    start: (id: string, key: string, signal: AbortSignal) =>
      call<Task>(`/incidents/${id}/remediations`, signal, { request_key: key }),
    detail: (id: string, signal: AbortSignal) => call<Recovery>(`/remediations/${id}`, signal),
    decide: (id: string, vote: Vote, signal: AbortSignal) =>
      call<Vote>(`/remediations/${id}/approval`, signal, vote),
  }
}

export type RecoveryApi = ReturnType<typeof recoveryApi>
