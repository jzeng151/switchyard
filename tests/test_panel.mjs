// Node 24; set HERMES_DESKTOP_DIR for a nonstandard Hermes apps/desktop checkout.
// Use its React, React Query and DOM test dependencies, not a real user profile.
import assert from 'node:assert/strict'
import { createRequire, registerHooks } from 'node:module'
import { resolve } from 'node:path'
import { test } from 'node:test'
import { pathToFileURL } from 'node:url'

const desktopDir = process.env.HERMES_DESKTOP_DIR ??
  resolve(process.env.LOCALAPPDATA, 'hermes/hermes-agent/apps/desktop')
const desktop = createRequire(resolve(desktopDir, 'package.json'))
const { JSDOM } = desktop('jsdom')
const { window } = new JSDOM('<!doctype html>')
Object.assign(globalThis, { window, document: window.document })
const { createElement: h } = desktop('react')
const { render, fireEvent, waitFor } = desktop('@testing-library/react')
const { QueryClient, QueryClientProvider, useQuery } = desktop('@tanstack/react-query')

// Mirror Desktop's runtime shim; only the host boundary and chrome are substitutes.
const host = {}
globalThis.sdk = {
  host, useQuery, useValue: atom => atom.get(), RowButton: 'button',
  Button: ({ size, variant, ...props }) => h('button', props), StatusDot: () => null,
}
const reactUrl = pathToFileURL(desktop.resolve('react')).href
const hooks = registerHooks({
  resolve(name, context, next) {
    if (name === 'react') return next(reactUrl, context)
    if (name === '@hermes/plugin-sdk') {
      const source = `export const { ${Object.keys(sdk)} } = globalThis.sdk`
      return { url: `data:text/javascript,${encodeURIComponent(source)}`, shortCircuit: true }
    }
    return next(name, context)
  },
})
const { default: plugin } = await import('../switchyard/desktop/plugin.js')
hooks.deregister()
assert.equal(plugin.id, 'switchyard')
let pane
plugin.register({ register: entry => { if (entry.area === 'panes') pane = entry } })
assert.equal(pane.data.placement, 'right')

function mount(t, respond, overrides = {}) {
  const values = {
    focusedSessionId: 'runtime', focusedSessionProfile: 'work',
    focusedSessionOwner: { connectionId: 'local', profile: 'work' },
    gateway: 'open', gatewayProfile: 'default', connectionId: 'local', ...overrides,
  }
  host.state = Object.fromEntries(Object.keys(values).map(k => [k, { get: () => values[k] }]))
  const calls = []
  host.requestProfile = async (route, method, params) => {
    calls.push({ route, method, params })
    return respond(method, params, route)
  }
  const client = new QueryClient()
  const view = () => h(QueryClientProvider, { client }, pane.render())
  const ui = render(view())
  t.after(() => { ui.unmount(); client.clear() })
  return { ...ui, calls, values, update: () => ui.rerender(view()) }
}

test('only an open, known local owner gets the focused runtime query', async t => {
  const ui = mount(t, () => ({ jobs: [], limited: false }), { focusedSessionOwner: null })
  for (const owner of [null, { connectionId: 'remote', profile: 'work' }, { connectionId: 'local', profile: 'other' }]) {
    ui.values.focusedSessionOwner = owner
    ui.update()
    assert.ok(ui.container.textContent)
  }
  ui.values.focusedSessionOwner = { connectionId: 'local', profile: 'work' }
  ui.values.gateway = 'closed'
  ui.update()
  assert.match(ui.container.textContent, /offline/i)
  assert.deepEqual(ui.calls, [])
  ui.values.gateway = 'open'
  ui.update()
  await ui.findByText(/no jobs/i)
  assert.deepEqual(ui.calls, [{
    route: { connectionId: 'local', profile: 'work', mode: 'local', targetProfile: 'work' },
    method: 'plugin.switchyard.list', params: { session_id: 'runtime' },
  }])
})

const active = {
  job_id: 'a'.repeat(32), recipe: 'vitest', state: 'running', exit_code: null, tree_empty: null,
  metrics: { elapsed_seconds: 4.25, cpu_seconds: 6.5, peak_commit_bytes: 1572864, total_processes: 3 },
  submitted_at_unix_s: 1700000000, possible_duplicates: ['b'.repeat(32)],
}
const done = {
  ...active, job_id: 'b'.repeat(32), recipe: 'npm-test', state: 'failed', exit_code: 7,
  tree_empty: true, metrics: { elapsed_seconds: 0 }, possible_duplicates: [],
}
const logs = {
  stdout: '<img onerror=alert()>', stderr: 'failure',
  stdout_truncated: true, stderr_truncated: false, output_complete: false,
}

test('project labels distinguish the same recipe in history, inspection, and cancellation', async t => {
  const jobs = [
    { ...active, project: 'api' },
    { ...done, recipe: 'vitest', project: 'web' },
    { ...done, job_id: 'c'.repeat(32) },
  ]
  const ui = mount(t, method => method === 'plugin.switchyard.list' ? { jobs, limited: false } : logs)
  await ui.findByText(logs.stdout)
  assert.equal(ui.getAllByText('api / vitest').length, 2)
  fireEvent.click(ui.getByText('Cancel job'))
  assert.match(ui.container.textContent, /Stop api \/ vitest/)
  fireEvent.click(ui.getByRole('button', { name: /web \/ vitest/ }))
  assert.equal(ui.getAllByText('web / vitest').length, 2)
  assert.equal(ui.queryByText('Confirm cancel'), null)
  fireEvent.click(ui.getByRole('button', { name: /npm-test/ }))
  assert.equal(ui.getAllByText('npm-test').length, 2)
})

test('inspect a run without confusing tree metrics, duplicate hints, or output from another job', async t => {
  const ui = mount(t, (method, params) => method === 'plugin.switchyard.list'
    ? { jobs: [active, done], limited: true }
    : params.job_id === active.job_id ? logs : { ...logs, stdout: 'finished tail' })
  await ui.findByText(logs.stdout)
  assert.equal(ui.container.querySelector('img'), null)
  for (const label of [/4.25 s/, /6.5 s/, /1.5 MiB/, /processes/i, /possible duplicate/i, /partial/i, /truncated/i]) {
    assert.match(ui.container.textContent, label)
  }
  assert.equal(ui.getByText('failure').closest('pre').getAttribute('aria-label'), 'stderr')
  fireEvent.click(ui.getByRole('button', { name: /npm-test/ }))
  assert.equal(ui.queryByText(logs.stdout), null)
  await ui.findByText('finished tail')
  assert.match(ui.container.textContent, /root exit.*7/i)
  assert.match(ui.container.textContent, /tree empty/i)
  assert.match(ui.container.textContent, /0 s/)
  assert.equal(ui.queryByRole('button', { name: /cancel/i }), null)
  assert.deepEqual(ui.calls.slice(1).map(c => c.params), [active, done].map(job => ({ session_id: 'runtime', job_id: job.job_id })))
})

test('confirmation belongs to one selected, still-active job in the same chat', async t => {
  let jobs = [active, { ...done, state: 'running', tree_empty: null }]
  const cancels = []
  const ui = mount(t, (method, params) => {
    if (method === 'plugin.switchyard.list') return { jobs, limited: false }
    if (method === 'plugin.switchyard.logs') return logs
    assert.equal(method, 'plugin.switchyard.cancel')
    cancels.push(params)
    jobs = jobs.map(job => job.job_id === params.job_id ? { ...job, state: 'stopping' } : job)
    return { state: 'stopping' }
  })
  const click = async name => fireEvent.click(await ui.findByRole('button', { name }))
  await click('Cancel job')
  await click('Keep running')
  await click('Cancel job')
  await click(/npm-test/)
  assert.equal(ui.queryByRole('button', { name: 'Confirm cancel' }), null)
  await click('Cancel job')
  jobs = [active, done]
  await click('Confirm cancel')
  await ui.findByText(/tree empty/)
  assert.deepEqual(cancels, [])
  await click(/vitest/)
  await click('Cancel job')
  await click('Confirm cancel')
  await waitFor(() => assert.match(ui.container.textContent, /stopping/i))
  assert.deepEqual(cancels, [{ session_id: 'runtime', job_id: active.job_id }])
  assert.equal(ui.queryByRole('button', { name: 'Cancel job' }), null)
})

test('limited results are not a definitive empty chat, and a failed refresh hides previous output', async t => {
  let result = { jobs: [], limited: true }
  const ui = mount(t, method => method === 'plugin.switchyard.list' ? result : logs)
  await ui.findByText(/limited/i)
  assert.doesNotMatch(ui.container.textContent, /no jobs in this chat/i)
  result = { jobs: [active], limited: false }
  fireEvent.click(ui.getByText('Refresh'))
  await ui.findByText(logs.stdout)
  result = { error: 'raw backend error' }
  fireEvent.click(ui.getByText('Refresh'))
  await ui.findByText(/jobs unavailable/i)
  assert.doesNotMatch(ui.container.textContent, /raw backend error|Cancel job|img onerror/)
})

test('focus changing during confirmation prevents dispatch and the same id on another route never inherits output', async t => {
  const check = Promise.withResolvers()
  const result = { jobs: [active], limited: false }
  let checking = false
  const ui = mount(t, (method, params, route) => {
    if (method === 'plugin.switchyard.logs') return { ...logs, stdout: `${route.profile}:${params.session_id}` }
    return checking ? check.promise : result
  })
  await ui.findByText('work:runtime')
  fireEvent.click(ui.getByText('Cancel job'))
  checking = true
  fireEvent.click(ui.getByText('Confirm cancel'))
  await ui.findByText(/checking job status/i)
  // Atom has changed but React hasn't redrawn yet.
  ui.values.focusedSessionId = 'second'
  check.resolve(result)
  await ui.findByText(/could not confirm/i)
  assert.equal(ui.calls.some(call => call.method === 'plugin.switchyard.cancel'), false)
  ui.update()
  assert.equal(ui.queryByText('work:runtime'), null)
  await ui.findByText('work:second')
  ui.values.focusedSessionProfile = 'other'
  ui.values.focusedSessionOwner = { connectionId: 'local', profile: 'other' }
  ui.update()
  assert.equal(ui.queryByText('work:second'), null)
  await ui.findByText('other:second')
})

test('inconsistent owner mode and unnormalized profiles fail closed', async t => {
  const ui = mount(t, () => ({ jobs: [], limited: false }), {
    focusedSessionOwner: { connectionId: 'local', profile: 'work', mode: 'remote' },
  })
  ui.values.focusedSessionOwner = { connectionId: 'local', profile: 'work ' }
  ui.values.focusedSessionProfile = 'work '
  ui.update()
  assert.deepEqual(ui.calls, [])
})

test('without routed RPC, the gateway must own this profile', async t => {
  const ui = mount(t, () => ({ jobs: [], limited: false }), { focusedSessionId: null })
  const routed = host.requestProfile
  host.request = (method, params) => routed(null, method, params)
  delete host.requestProfile
  t.after(() => { delete host.request })
  ui.values.focusedSessionId = 'runtime'
  ui.update()
  assert.deepEqual(ui.calls, [])
  ui.values.gatewayProfile = 'work'
  ui.update()
  await ui.findByText(/no jobs/i)
  assert.deepEqual(ui.calls, [{ route: null, method: 'plugin.switchyard.list', params: { session_id: 'runtime' } }])
})

test('the next poll disarms an open confirmation and fetches the final tails', async t => {
  let job = active
  const ui = mount(t, method => method === 'plugin.switchyard.list'
    ? { jobs: [job], limited: false }
    : job === active ? logs : { ...logs, stdout: 'last lines', output_complete: true })
  await ui.findByText(logs.stdout)
  fireEvent.click(ui.getByText('Cancel job'))
  job = { ...active, state: 'succeeded', exit_code: 0, tree_empty: true }
  await ui.findByText('last lines', {}, { timeout: 5500 })
  assert.equal(ui.queryByText('Confirm cancel'), null)
  assert.match(ui.container.textContent, /root exit: 0/i)
  assert.match(ui.container.textContent, /capture complete/i)
  assert.match(ui.container.textContent, /truncated/i)
  assert.equal(ui.calls.some(call => call.method === 'plugin.switchyard.cancel'), false)
})
test('startup failure shows the diagnostic without implying the workload ran', async t => {
  const job = { job_id: 'd'.repeat(32), recipe: 'vitest', state: 'startup_failed', tree_empty: true, inputs: 'unknown' }
  const stderr = 'Could not load the Windows runner. Check the Switchyard installation.'
  const ui = mount(t, method => method === 'plugin.switchyard.list'
    ? { jobs: [job] } : { stdout: '', stderr, output_complete: false })
  await ui.findByText(stderr)
  assert.match(ui.container.textContent, /check did not start/i)
  assert.doesNotMatch(ui.container.textContent, /partial output|root exit|cancel job|start → finish|capture complete/i)
})

test('summary and run times remain separated when Desktop lays out a narrow panel', async t => {
  const ui = mount(t, method => method === 'plugin.switchyard.list' ? { jobs: [active] } : logs)
  await ui.findByText(logs.stdout)
  const row = ui.getByRole('button', { name: /vitest/ })
  assert.match(row.textContent, / · 4\.25 s/)
  assert.match(ui.container.textContent, /1 active · 1 shown · As of /)
})

test('distinguish prelaunch edits, execution edits and leftover cleanup without guessing about older runs', async t => {
  const first = { ...done, state: 'succeeded', exit_code: 0, inputs_before_launch: 'changed', inputs: 'unchanged', leftovers_ended: true }
  const legacy = { ...done, recipe: 'unittest', job_id: 'c'.repeat(32), inputs: 'changed' }
  const ui = mount(t, method => method === 'plugin.switchyard.list' ? { jobs: [first, legacy] } : logs)
  await ui.findByText(logs.stdout)
  assert.match(ui.container.textContent, /Approval → start: changed/)
  assert.match(ui.container.textContent, /Start → finish: unchanged/)
  assert.match(ui.container.textContent, /stopped remaining workers/i)
  fireEvent.click(ui.getByRole('button', { name: /unittest/ }))
  await ui.findByText(/Start → finish: changed/)
  assert.doesNotMatch(ui.container.textContent, /Approval → start|stopped remaining workers/i)
})
