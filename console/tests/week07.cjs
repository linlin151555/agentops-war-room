// 只加载本地构建产物。所有请求都由 Playwright 拦截，不连接真实恢复服务。
const assert = require('node:assert/strict')
const path = require('node:path')
const os = require('node:os')
// 优先使用测试目录里安装的 Playwright，也可复用本机 Codex 自带的版本。
const runtime = path.join(os.homedir(), '.cache/codex-runtimes/codex-primary-runtime/dependencies/node')
const { chromium } = require(require.resolve('playwright', { paths: [__dirname, runtime] }))

const dist = path.resolve(__dirname, '../dist')
const now = '2026-12-15T10:00:00Z'
const job = id => ({
  investigation_id: id, incident_id: 'inc_a', workflow: 'single', updated_at: now,
  status: 'running', report_available: false, model_calls: 1, tool_attempts: 1,
})
const incident = {
  incident_id: 'inc_a', service_name: 'order', created_at: now, start: now, end: now,
  symptom: '下单超时', investigations: [job('inv_a'), job('inv_b')],
}
const binding = {
  remediation_id: 'rem_1', investigation_id: 'inv_b', action_id: 'act_1',
  plan_digest: 'a'.repeat(64), verification_id: 'ver_1',
  target_environment: 'lab-primary', verification_environment: 'lab-test',
}
const task = {
  ...binding, incident_id: 'inc_a', status: 'waiting_approval', updated_at: now,
  plan: { ...binding, expected_before: {}, desired_after: {}, evidence_ids: [] },
  verification: { ...binding, passed: true, result: {} },
  pending_approval: { ...binding, verification_passed: true, post_check_criteria: {} },
  execution_events: [],
}
const chunk = {
  chunk_id: 'pay-1', doc_id: 'pay', section: '排查', title: '支付', version: '1',
  text: '按请求编号关联日志。', source_path: 'pay.md', references: '实验', content_hash: 'b'.repeat(64),
}

async function run(page) {
  const errors = []
  const votes = []
  const reads = { inv_a: 0, inv_b: 0 }
  let phase = 'error'
  page.setDefaultTimeout(6500)
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request()
    const url = new URL(request.url()).pathname
    const reply = (json, status = 200) => route.fulfill({ json, status })
    if (url === '/') return route.fulfill({ path: path.join(dist, 'index.html') })
    if (url.startsWith('/assets/')) {
      return route.fulfill({ path: path.join(dist, 'assets', path.basename(url)) })
    }
    if (url === '/favicon.ico') return route.fulfill({ status: 204 })
    if (url === '/api/incidents') {
      if (phase === 'error') return reply({ detail: 'offline' }, 503)
      return reply({ items: phase === 'empty' ? [] : [incident] })
    }
    if (url.startsWith('/api/investigations/')) {
      const [, , , id, field] = url.split('/')
      if (field === 'events') return reply([])
      if (field === 'evidence') return reply({})
      if (!field && Object.hasOwn(reads, id)) {
        const data = job(id)
        reads[id]++
        if (id === 'inv_b' && reads[id] >= 2) data.status = 'completed'
        return reply(data)
      }
    }
    if (url === '/api/knowledge/ask') {
      return reply({ query: request.postDataJSON().query, status: 'answered',
        answers: [{ text: '检查日志', chunk_ids: [chunk.chunk_id] }], hits: [{ score: 0.9, chunk }] })
    }
    if (url === '/api/recovery/status') return reply({ mode: 'lab-primary' })
    if (url === '/api/incidents/inc_a/remediations') return reply({ items: [task] })
    if (url === '/api/remediations/rem_1') return reply(task)
    if (url === '/api/remediations/rem_1/approval' && request.method() === 'POST') {
      votes.push(request.postDataJSON())
      return reply({ detail: 'APPROVAL_CONFLICT' }, 409)
    }
    errors.push(request.method() + ' ' + url)
    return route.abort()
  })

  const find = selector => page.locator(selector)
  await page.goto('http://127.0.0.1:5173/')
  await page.getByText(/列表同步失败/).waitFor()
  phase = 'empty'
  await find('.toolbar button').first().click()
  await page.getByText(/暂无事件/).waitFor()
  phase = 'ready'
  await find('.toolbar button').first().click()
  await find('.job-info code').filter({ hasText: 'inv_a' }).waitFor()
  console.log('OK 列表失败后重试、空列表及恢复')

  await page.getByLabel('选择历史调查').selectOption('inv_b')
  await find('.job-info .completed').waitFor()
  assert.equal(await find('.job-info code').first().textContent(), 'inv_b')
  // 跨过一次完整的 2 秒轮询间隔，两个任务都不应再发请求。
  await page.waitForTimeout(2300)
  assert.deepEqual(reads, { inv_a: 1, inv_b: 2 })
  console.log('OK 切换调查、运行中轮询、终态停止')

  await page.getByRole('button', { name: '运维知识库' }).last().click()
  await page.getByLabel('知识库问题').fill('如何查超时？')
  await page.getByRole('button', { name: 'AI 增强回答' }).click()
  await find('.kb-cite').click()
  assert.equal(await find('details[open] .kb-source p').textContent(), chunk.text)
  console.log('OK 中文回答引用展开到对应原文')

  await page.getByRole('button', { name: '验证与审批' }).click()
  await find('.recover-login input').fill('test-only')
  await find('.recover-login button').click()
  await find('.decision .primary').click()
  await find('.review-modal .commit').evaluate(button => { button.click(); button.click() })
  await page.getByText(/审批冲突/).waitFor()
  await find('.decision .primary').waitFor()
  assert.deepEqual(votes, [{ decision: 'approve', action_id: binding.action_id,
    verification_id: binding.verification_id, plan_digest: binding.plan_digest }])
  assert.equal(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]).includes('test-only')), false)
  assert.deepEqual(errors, [])
  console.log('OK 连点确认只提交一次、409 冲突回查、令牌未存入浏览器存储')
}

async function main() {
  const browser = await chromium.launch({ channel: 'chrome' })
  try {
    await run(await browser.newPage({ serviceWorkers: 'block' }))
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
