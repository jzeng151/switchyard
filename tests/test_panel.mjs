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
const { QueryClient, QueryClientProvider, useQuery, onlineManager } = desktop('@tanstack/react-query')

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
function contributions() {
  const entries = []
  plugin.register({ register: entry => entries.push(entry) })
  return entries
}
const pane = contributions().find(entry => entry.area === 'panes')
assert.equal(pane.data.placement, 'right')

test('Open Switchyard reveals the existing pane only on palette invocation', t => {
  const revealed = []
  host.openWorkspace = () => assert.fail('Must reuse the registered pane')
  t.after(() => { delete host.revealPane; delete host.openWorkspace })
  // Older Desktop: keep the right pane without offering a broken command.
  assert.deepEqual(contributions().map(entry => entry.area), ['panes'])
  host.revealPane = id => revealed.push(id)
  const entries = contributions()
  assert.deepEqual(entries.filter(e => e.area === 'panes').map(e => e.id), ['jobs'])
  const commands = entries.filter(e => e.area === 'palette')
  assert.equal(commands.length, 1)
  const command = commands[0].data
  assert.ok(command.id)
  assert.equal(command.label, 'Open Switchyard')
  assert.ok(command.keywords.includes('queue'))
  assert.deepEqual(revealed, [])
  command.run()
  command.run()
  assert.deepEqual(revealed, ['switchyard:jobs', 'switchyard:jobs'])
})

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

const shared = 'plugin.switchyard.workloads'
const queue = {
  sampled_at_unix_s: 1700000000, health: 'ok', slot_ceiling: 4, busy: 1, waiting: 1, free: 3,
  cpu_percent: 36.5, available_ram_bytes: 2 ** 33, available_commit_bytes: 2 ** 34,
  rows: [
    { id: 'w-' + 'a'.repeat(20), project: 'api', state: 'running', elapsed_seconds: 3720 },
    { id: 'w-' + 'b'.repeat(20), project: null, state: 'waiting', elapsed_seconds: 95, inferred_blocker: 'repo_conflict' },
  ],
}
const openQueue = ui => fireEvent.click(ui.getByRole('button', { name: 'Shared queue' }))
const openJobs = ui => fireEvent.click(ui.getByRole('button', { name: 'This chat' }))

test('shared queue selector reserves Portal caption space outside the pane scroll area', async t => {
  const ui = mount(t, method => method === shared ? queue : { jobs: [] })
  await ui.findByText(/no jobs/i)
  // JSDOM has no layout: check the inset and scroll boundaries, not pixel positions.
  const frame = ui.container.firstElementChild
  assert.equal(frame.style.paddingTop, 'max(12px, var(--portal-chat-bar-height, 12px))')
  assert.equal(frame.style.boxSizing, 'border-box')
  assert.equal(frame.style.height, '100%')
  assert.doesNotMatch(frame.style.overflow, /auto|scroll/)
  const selector = ui.getByRole('group', { name: 'Switchyard view' })
  assert.ok(frame.contains(selector))
  const views = selector.parentElement
  assert.equal(views.parentElement.style.overflow, 'auto')
  // In a 100px split, scroll the selector away instead of shrinking the region to its padding.
  assert.equal(views.style.minHeight, '6rem')
  for (const name of ['This chat', 'Shared queue']) {
    if (name === 'Shared queue') openQueue(ui)
    const region = ui.getByRole('region', { name })
    assert.equal(region.contains(selector), false)
    assert.equal(region.style.overflow, 'auto')
    assert.equal(region.tabIndex, 0)
  }
  await ui.findByText('Anonymous')
})

test('shared queue is opt-in, read-only and disarms a pending chat cancellation', async t => {
  const pending = Promise.withResolvers()
  let checking = false
  const ui = mount(t, method => {
    if (method === shared) return queue
    if (method === 'plugin.switchyard.logs') return logs
    return checking ? pending.promise : { jobs: [active] }
  })
  await ui.findByText(logs.stdout)
  assert.ok(ui.getByRole('button', { name: 'This chat', pressed: true }))
  assert.equal(ui.calls.some(c => c.method === shared), false)
  fireEvent.click(ui.getByText('Cancel job'))
  checking = true
  fireEvent.click(ui.getByText('Confirm cancel'))
  await ui.findByText(/checking job status/i)
  openQueue(ui)
  checking = false
  pending.resolve({ jobs: [active] })
  await ui.findByText('Anonymous')
  assert.ok(ui.getByRole('button', { name: 'Shared queue', pressed: true }))
  assert.deepEqual(ui.calls.at(-1), {
    route: { connectionId: 'local', profile: 'work', mode: 'local', targetProfile: 'work' },
    method: shared, params: { session_id: 'runtime' },
  })
  assert.deepEqual(ui.getAllByRole('button').map(b => b.textContent), ['This chat', 'Shared queue', 'Refresh'])
  for (const text of [/Windows/, /As of/, /1 of 4/, /1 waiting/i, /36.5%/, /8 GiB/, /16 GiB/,
    /api/, /w-aaaaaaaa/, /1h 2m/, /1m 35s/, /inferred/i, /same repository/i, /advisory/i]) {
    assert.match(ui.container.textContent, text)
  }
  assert.ok(ui.getByRole('heading', { name: 'Running' }))
  assert.ok(ui.getByRole('heading', { name: 'Waiting' }))
  assert.doesNotMatch(ui.container.textContent, /repo_conflict|vitest|img onerror|cancel|w-a{20}/i)
  openJobs(ui)
  await ui.findByText(logs.stdout)
  assert.ok(ui.getByText('Cancel job'))
  assert.equal(ui.queryByText('Confirm cancel'), null)
  assert.equal(ui.calls.some(c => c.method.endsWith('.cancel')), false)
})

test('shared queue distinguishes unknown and partial readings from an idle queue and retries safely', async t => {
  const idle = { ...queue, rows: [], busy: 0, waiting: 0, free: 4, cpu_percent: 0 }
  let result = {
    ...idle, health: 'unknown', busy: null, waiting: null, free: null, cpu_percent: null,
    available_ram_bytes: null, available_commit_bytes: null,
  }
  const ui = mount(t, method => method === shared ? result : { jobs: [] })
  const refresh = next => {
    result = next
    fireEvent.click(ui.getByText('Refresh'))
  }
  openQueue(ui)
  assert.equal((await ui.findByText(/occupancy unknown/i)).style.color, 'var(--ui-text-primary)')
  assert.equal(ui.getAllByText('Unknown').length, 3)
  assert.doesNotMatch(ui.container.textContent, /empty|idle|0 of 4|0 waiting|null|0%/i)
  refresh({ ...result, health: 'partial', rows: [{ ...queue.rows[1], inferred_blocker: 'unknown' }] })
  assert.equal((await ui.findByText(/partial view/i)).style.color, 'var(--ui-text-primary)')
  assert.ok(ui.getByText('Anonymous'))
  assert.match(ui.container.textContent, /reason unknown/i)
  assert.doesNotMatch(ui.container.textContent, /inferred|empty|idle|of 4|\d waiting/i)
  refresh(idle)
  await ui.findByText(/queue is empty/i)
  assert.ok(ui.getByText('0%'))
  assert.doesNotMatch(ui.container.textContent, /partial|unknown|Anonymous/i)
  refresh({ error: 'PRIVATE Windows error' })
  await ui.findByText(/queue unavailable/i)
  assert.doesNotMatch(ui.container.textContent, /empty|PRIVATE|As of|0%/i)
  refresh(queue)
  await ui.findByText('api')
  assert.ok(ui.getByText('Reasons are inferred'))
  assert.doesNotMatch(ui.container.textContent, /unavailable/i)
})

test('shared queue rejects malformed snapshots and shows every row of the next safe sample', async t => {
  const [run, wait] = queue.rows
  const rows = Array.from({ length: 128 }, (_, i) => ({
    ...wait, id: `w-${i.toString(16).padStart(8, '0')}${'e'.repeat(12)}`,
    project: i === 127 ? 'x'.repeat(48) : null, elapsed_seconds: i,
    inferred_blocker: i ? 'older_eligible' : 'PRIVATE reason', command: 'PRIVATE command',
  }))
  const full = { ...queue, busy: 0, free: 4, waiting: 128, rows, advisory: 'PRIVATE advisory', cpu_percent: 101 }
  let result = queue
  const ui = mount(t, method => method === shared ? result : { jobs: [] })
  openQueue(ui)
  for (const invalid of [
    { rows: [{ ...run, project: 'C:/PRIVATE' }, wait] }, { rows: [null] }, { rows: {} },
    { rows: [{ ...run, id: 'PRIVATE id' }, wait] }, { rows: [run, { ...wait, id: run.id }] },
    { rows: [{ ...run, elapsed_seconds: {} }, wait] }, { rows: [run, { ...wait, state: 'stopping' }] },
    { health: 'PRIVATE' }, { busy: null }, { waiting: 0 }, { sampled_at_unix_s: 1e30 },
    { ...full, waiting: 129, rows: [...rows, { ...wait }] },
  ]) {
    await ui.findByText('api')
    result = { ...queue, ...invalid }
    fireEvent.click(ui.getByText('Refresh'))
    await ui.findByText(/queue unavailable/i)
    assert.doesNotMatch(ui.container.textContent, /PRIVATE|api|Anonymous|As of/)
    result = queue
    fireEvent.click(ui.getByText('Refresh'))
  }
  await ui.findByText('api')
  result = full
  fireEvent.click(ui.getByText('Refresh'))
  await ui.findByText('x'.repeat(48))
  assert.equal(ui.getAllByRole('listitem').length, 128)
  assert.equal(ui.getByRole('region', { name: 'Shared queue' }).tabIndex, 0)
  assert.ok(ui.getByText('w-0000007f'))
  assert.ok(ui.getByText('Unknown'))
  assert.ok(ui.getByText(/reason unknown/i))
  assert.doesNotMatch(ui.container.textContent, /PRIVATE|101%|older_eligible/)
})

test('shared queue Refresh keeps focus during retry unless the user moves it', async t => {
  let result = { error: 'unavailable' }
  const ui = mount(t, method => method === shared ? result : { jobs: [] })
  openQueue(ui)
  await ui.findByText(/queue unavailable/i)
  const refresh = ui.getByRole('button', { name: 'Refresh' })
  refresh.focus()
  const retry = Promise.withResolvers()
  result = retry.promise
  fireEvent.click(refresh)
  await ui.findByText(/reading the shared queue/i)
  assert.equal(refresh.disabled, false)
  assert.equal(refresh.getAttribute('aria-disabled'), 'true')
  assert.equal(document.activeElement, refresh)
  fireEvent.click(refresh)
  assert.equal(ui.calls.filter(c => c.method === shared).length, 2)
  retry.resolve(queue)
  await ui.findByText('api')
  assert.equal(document.activeElement, refresh)

  const next = Promise.withResolvers()
  result = next.promise
  fireEvent.click(refresh)
  await waitFor(() => assert.equal(refresh.getAttribute('aria-disabled'), 'true'))
  const selector = ui.getByRole('button', { name: 'This chat' })
  selector.focus()
  next.resolve(queue)
  await waitFor(() => assert.equal(refresh.getAttribute('aria-disabled'), 'false'))
  assert.equal(document.activeElement, selector)
})

test('shared queue checks focus before dispatch and after a delayed reply, even before redraw', async t => {
  const late = Promise.withResolvers()
  const ui = mount(t, method => method === shared ? late.promise : { jobs: [] })
  const owner = ui.values.focusedSessionOwner
  ui.values.focusedSessionOwner = { ...owner, mode: 'remote' }
  openQueue(ui)
  await ui.findByText(/queue unavailable/i)
  assert.equal(ui.calls.some(c => c.method === shared), false)
  ui.values.focusedSessionOwner = owner
  fireEvent.click(ui.getByText('Refresh'))
  await waitFor(() => assert.equal(ui.getByText('Refresh').getAttribute('aria-disabled'), 'true'))
  assert.equal(ui.calls.at(-1).method, shared)
  ui.values.focusedSessionId = 'another-runtime'
  late.resolve(queue)
  await waitFor(() => assert.equal(ui.getByText('Refresh').getAttribute('aria-disabled'), 'false'))
  assert.doesNotMatch(ui.container.textContent, /api|Anonymous|As of/)
  ui.update()
  await ui.findByText(/no jobs/i)
  openQueue(ui)
  await ui.findByText('api')
  assert.deepEqual(ui.calls.at(-1).params, { session_id: 'another-runtime' })
  ui.values.gateway = 'closed'
  ui.update()
  assert.match(ui.container.textContent, /offline/i)
  assert.equal(ui.queryByText('api'), null)
})

test('shared queue never displays a late reply after another profile opens the same runtime ID', async t => {
  const first = Promise.withResolvers()
  const ui = mount(t, (method, params, route) => {
    if (method !== shared) return { jobs: [] }
    if (route.profile === 'work') return first.promise
    return { ...queue, rows: [{ ...queue.rows[0], project: 'other' }, queue.rows[1]] }
  })
  openQueue(ui)
  await ui.findByText(/reading the shared queue/i)
  assert.equal(ui.calls.at(-1).method, shared)
  ui.values.focusedSessionOwner = { connectionId: 'local', profile: 'second' }
  ui.values.focusedSessionProfile = 'second'
  ui.update()
  await ui.findByText(/no jobs/i)
  openQueue(ui)
  await ui.findByText('other')
  first.resolve(queue)
  await new Promise(resolve => setTimeout(resolve, 25))
  assert.equal(ui.queryByText('api'), null)
  assert.ok(ui.getByText('other'))
  assert.deepEqual(ui.calls.filter(c => c.method === shared).map(c => c.route.targetProfile), ['work', 'second'])
})

test('shared queue polls locally offline without overlapping reads, then stops on leaving', async t => {
  const pending = Promise.withResolvers()
  const calls = []
  onlineManager.setOnline(false)
  t.after(() => onlineManager.setOnline(true))
  const ui = mount(t, method => {
    if (method !== shared) return { jobs: [] }
    calls.push(performance.now())
    return calls.length === 1 ? queue : pending.promise
  })
  openQueue(ui)
  await ui.findByText('api')
  await waitFor(() => assert.equal(ui.getByText('Refresh').getAttribute('aria-disabled'), 'true'), { timeout: 7000 })
  assert.equal(calls.length, 2)
  assert.ok(calls[1] - calls[0] >= 4500)
  fireEvent.click(ui.getByText('Refresh'))
  await new Promise(resolve => setTimeout(resolve, 5200))
  assert.equal(calls.length, 2)
  assert.deepEqual(ui.calls.map(c => c.method), ['plugin.switchyard.list', shared, shared])
  pending.resolve({ ...queue, rows: [queue.rows[0], { ...queue.rows[1], inferred_blocker: 'settling' }] })
  await ui.findByText(/load settle/i)
  assert.doesNotMatch(ui.container.textContent, /same repository/i)
  openJobs(ui)
  await ui.findByText(/no jobs/i)
  await new Promise(resolve => setTimeout(resolve, 5200))
  assert.equal(calls.length, 2)
})
