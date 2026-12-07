import { test, expect, type Page } from '@playwright/test'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

// BUG-1133: Support reports a recurrence on a bug, then adds the new customer's
// screenshot from the Attachments tab. Uploading used to 403 ("Support can't edit
// items"); now any role can attach to an item it can see, while deleting a file
// stays an edit — Support sees no Delete control, the admin does.
// Seed: backend/scripts/seed_e2e.py (support template on E2E Product). The S3
// upload itself isn't made — presign + confirm are the calls that were refused.

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const auth = (role: string) => path.join(__dirname, '..', '.auth', `${role}.json`)

async function api(page: Page, method: string, url: string, body?: unknown) {
  return page.evaluate(async ({ method, url, body }) => {
    const res = await fetch(`/api/v1${url}`, {
      method,
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${localStorage.getItem('rw:token')}`,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    if (!res.ok) throw new Error(`${method} ${url} → ${res.status} ${await res.text()}`)
    return res.status === 204 ? null : res.json()
  }, { method, url, body })
}

test('Support attaches a file after reporting a recurrence; only tech roles can delete it', async ({ browser }) => {
  const adminCtx = await browser.newContext({ storageState: auth('admin') })
  const supportCtx = await browser.newContext({ storageState: auth('support') })
  const admin = await adminCtx.newPage()
  const support = await supportCtx.newPage()

  await support.goto('/support/reports')
  const projects = await api(support, 'GET', '/support/projects')
  const project = projects.find((p: { name: string }) => /E2E Product/.test(p.name))
  const template = (await api(support, 'GET', `/support/projects/${project.id}/templates`))[0]
  const values: Record<string, string> = {}
  for (const f of template.fields) {
    if (f.is_required) values[String(f.id)] = new Date().toISOString().slice(0, 19)
  }
  const bug = await api(support, 'POST', '/support/reports', {
    template_id: template.id, title: `Whiteboard freezes ${Date.now()}`, values,
  })
  await api(support, 'POST', `/issues/${bug.id}/recurrences`, { comment: 'Another school hit it.' })

  const fileName = `customer-${Date.now()}.jpg`
  const signed = await api(support, 'POST', `/issues/${bug.id}/attachments/presign`, {
    filename: fileName, mime_type: 'image/jpeg', attachment_type: 'screenshot', max_size_mb: 1,
  })
  await api(support, 'POST', `/issues/${bug.id}/attachments/confirm`, {
    filename: fileName, s3_key: signed.s3_key, mime_type: 'image/jpeg',
    file_size_bytes: 1024, attachment_type: 'screenshot',
  })

  await support.goto(`/issue/bug-${bug.issue_number}?tab=attachments`)
  const supportCard = support.getByRole('link', { name: `Open ${fileName}` })
  await expect(supportCard).toBeVisible()
  await supportCard.hover()
  await expect(support.getByRole('button', { name: `Delete ${fileName}` })).toHaveCount(0)

  await admin.goto(`/issue/bug-${bug.issue_number}?tab=attachments`)
  const adminCard = admin.getByRole('link', { name: `Open ${fileName}` })
  await expect(adminCard).toBeVisible()
  await adminCard.hover()
  await expect(admin.getByRole('button', { name: `Delete ${fileName}` })).toHaveCount(1)
})

test('Report recurrence takes several files and links each one at the end of the comment', async ({ browser }) => {
  const supportCtx = await browser.newContext({ storageState: auth('support') })
  const support = await supportCtx.newPage()
  // The E2E stack has no S3: answer the direct browser → S3 upload ourselves.
  const appOrigin = new URL(test.info().project.use.baseURL ?? 'http://localhost:5173').origin
  await support.route((url) => url.origin !== appOrigin, (route) =>
    route.request().method() === 'POST' ? route.fulfill({ status: 204 }) : route.continue())

  await support.goto('/support/reports')
  const projects = await api(support, 'GET', '/support/projects')
  const project = projects.find((p: { name: string }) => /E2E Product/.test(p.name))
  const template = (await api(support, 'GET', `/support/projects/${project.id}/templates`))[0]
  const values: Record<string, string> = {}
  for (const f of template.fields) {
    if (f.is_required) values[String(f.id)] = new Date().toISOString().slice(0, 19)
  }
  const bug = await api(support, 'POST', '/support/reports', {
    template_id: template.id, title: `Quiz timer skips ${Date.now()}`, values,
  })

  await support.goto(`/issue/bug-${bug.issue_number}`)
  await support.getByRole('button', { name: 'Report recurrence' }).first().click()
  const dialog = support.getByRole('heading', { name: 'Report recurrence' })
    .locator('xpath=ancestor::div[contains(@class,"dialog-enter")]')
  await expect(dialog).toBeVisible()
  await dialog.getByRole('textbox').first().fill('It happened again for customer 5002')
  await dialog.locator('input[type="file"]').first().setInputFiles([
    { name: 'first-screen.png', mimeType: 'image/png', buffer: Buffer.from('png-1') },
    { name: 'second-screen.png', mimeType: 'image/png', buffer: Buffer.from('png-2') },
  ])
  const submit = dialog.getByRole('button', { name: 'Report recurrence' })
  await expect(submit).toBeEnabled() // both uploads finished
  await submit.click()
  await expect(support.getByText('Recurrence recorded')).toBeVisible()

  const timeline = (await api(support, 'GET', `/issues/${bug.id}/timeline?size=200`)).items
  const event = timeline.find((e: { event_type: string }) => e.event_type === 'recurrence')
  expect(event.body).toMatch(
    /^It happened again for customer 5002\n\n\[first-screen\.png\]\(\S+\?attachment=\d+\)\n\[second-screen\.png\]\(\S+\?attachment=\d+\)$/,
  )
  await expect(support.getByRole('link', { name: 'first-screen.png' })).toBeVisible()
  await expect(support.getByRole('link', { name: 'second-screen.png' })).toBeVisible()
})
