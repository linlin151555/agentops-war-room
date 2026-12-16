// Read only the local Vite proxy and compare against the copied archive.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const runtime = path.join(require('node:os').homedir(), '.cache/codex-runtimes/codex-primary-runtime/dependencies/node')
const { chromium } = require(require.resolve('playwright', { paths: [path.resolve(__dirname, '../console/tests'), runtime] }))
const folder = process.argv[2]
const read = name => JSON.parse(fs.readFileSync(path.join(folder, name), 'utf8'))
const id = read('investigation.json').investigation_id

async function check() {
  const browser = await chromium.launch({ channel: 'chrome' })
  try {
    const page = await browser.newPage()
    await page.goto('http://127.0.0.1:5173')
    const base = 'http://127.0.0.1:5173/api/investigations/' + id
    for (const name of ['report', 'evidence']) {
      const response = await page.request.get(base + '/' + name)
      assert.equal(response.status(), 200)
      assert.deepEqual(await response.json(), read(name + '.json'))
    }
    await page.locator('.report').waitFor()
    assert.equal(await page.locator('select[aria-label="选择历史调查"]').inputValue(), id)
    assert.equal(await page.locator('.report > p').first().textContent(), read('report.json').summary)
    await page.locator('.sections button').filter({ hasText: '证据列表' }).click()
    const evidence = Object.keys(read('evidence.json'))[0]
    await page.locator('details#' + evidence).waitFor()
    console.log('OK', id, evidence)
  } finally {
    await browser.close()
  }
}

check().catch(error => { console.error(error.message.slice(0, 300)); process.exitCode = 1 })
