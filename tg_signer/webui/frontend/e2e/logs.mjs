import { startServer } from './harness.mjs'

import { chromium } from 'playwright-core'

const LOG_DIR = '/srv/workdir/logs'
const TASK_LOG = `${LOG_DIR}/signer-demo/tg-signer.log`
const TASK_LINES = ['task line 1', 'task line 2', 'task line 3']

const LOG_FILES = [TASK_LOG, `${LOG_DIR}/error.log`, `${LOG_DIR}/tg-signer.log`]

const STUB_API = {
  '/api/auth/status': { required: false, locked_until: 0 },
  '/api/state': { workdir: '/srv/workdir', log_path: `${LOG_DIR}/tg-signer.log` },
}

const ROUTES = {
  '/api/logs/files': () => ({ files: LOG_FILES }),
  '/api/logs': (url) => {
    const requested = url.searchParams.get('path') || `${LOG_DIR}/tg-signer.log`
    return {
      path: requested,
      lines: requested === TASK_LOG ? TASK_LINES : [],
    }
  },
}

const { server, port } = await startServer({ stubs: STUB_API, routes: ROUTES })
const browser = await chromium.launch({ channel: 'chrome' })

try {
  const page = await browser.newPage()
  await page.goto(`http://127.0.0.1:${port}/#/logs`, { waitUntil: 'networkidle' })
  await page.waitForSelector('textarea')
  await page.waitForFunction(() => document.querySelector('textarea').value.length > 0, null, {
    timeout: 10000,
  })

  const selected = (await page.locator('.log-file-select').innerText()).trim()
  const value = await page.locator('textarea').inputValue()

  if (selected !== 'signer-demo/tg-signer.log') {
    throw new Error(`默认选中的应是非空任务日志 signer-demo/tg-signer.log，实际为: ${selected}`)
  }
  if (value !== TASK_LINES.join('\n')) {
    throw new Error(`日志内容未正确加载，实际为: ${JSON.stringify(value)}`)
  }

  await page.locator('.log-file-select').click()
  const options = (await page.locator('.el-select-dropdown__item').allInnerTexts()).map((t) => t.trim())
  const expected = ['signer-demo/tg-signer.log', 'error.log', 'tg-signer.log']
  if (JSON.stringify(options) !== JSON.stringify(expected)) {
    throw new Error(`下拉框选项不符，期望 ${JSON.stringify(expected)}，实际 ${JSON.stringify(options)}`)
  }
  if (options.some((o) => o.includes('/srv/workdir'))) {
    throw new Error(`下拉框选项不应展示绝对路径: ${JSON.stringify(options)}`)
  }

  console.log(`OK 默认选中 ${selected}，内容 ${value.split('\n').length} 行，子目录日志可见`)
} finally {
  await browser.close()
  server.close()
}
