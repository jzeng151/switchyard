// Hermes Desktop loads this file as-is. The gateway, not the pane, owns redaction and job access.
import { Button, RowButton, StatusDot, host, useQuery, useValue } from '@hermes/plugin-sdk'
import { createElement as h, useLayoutEffect, useRef, useState } from 'react'

// A standalone Portal pane has no tab strip below the window controls.
// Keep that space outside the scroller, even when the pane is short.
const frame = {
  height: '100%', minHeight: 0, minWidth: 0, boxSizing: 'border-box',
  paddingTop: 'max(12px, var(--portal-chat-bar-height, 12px))',
}
const pane = {
  display: 'flex', flexDirection: 'column', height: '100%', minWidth: 0, boxSizing: 'border-box',
  overflow: 'auto', padding: '0 12px 12px', overflowWrap: 'anywhere',
  color: 'var(--ui-text-primary)', fontSize: '0.8125rem', lineHeight: 1.5,
  fontVariantNumeric: 'tabular-nums',
}
const row = { display: 'flex', alignItems: 'center', gap: 8, justifyContent: 'space-between', flexWrap: 'wrap' }
const muted = { color: 'var(--ui-text-secondary)', fontSize: '0.75rem' }
const rule = '1px solid var(--ui-stroke-secondary)'
const warning = { color: 'var(--ui-status-warning)' }
const note = text => h('p', { role: 'status', style: { ...muted, paddingBlock: 10 } }, text)
const button = (label, onClick, variant = 'outline', disabled = false) =>
  h(Button, { type: 'button', size: 'sm', variant, disabled, onClick }, label)

// The focused profile may differ from the socket's home on a multiplexed gateway.
// Electron reserves "local" for this device. Local routes target the same profile.
const identifier = value => typeof value === 'string' && value.length > 0 && value.trim() === value
function focusProblem(sessionId, owner, profile, connection, gateway, gatewayProfile) {
  if (!identifier(sessionId)) return 'Open a chat to see its jobs.'
  if (gateway !== 'open') return 'Gateway offline. Jobs will refresh when it reconnects.'
  if (!owner || !identifier(profile) || owner.profile !== profile)
    return 'Waiting for Desktop to identify this chat’s profile.'
  if (connection !== 'local' || owner.connectionId !== 'local' || (owner.mode != null && owner.mode !== 'local'))
    return 'Switchyard requires a local chat and gateway.'
  if (!host.requestProfile && gatewayProfile !== profile)
    return 'Open this profile on its own local gateway to see jobs.'
}

function FocusedPane() {
  const state = host.state
  const sessionId = useValue(state.focusedSessionId)
  const owner = useValue(state.focusedSessionOwner)
  const profile = useValue(state.focusedSessionProfile)
  const connection = useValue(state.connectionId)
  const gateway = useValue(state.gateway)
  const gatewayProfile = useValue(state.gatewayProfile ?? state.focusedSessionProfile)
  const problem = focusProblem(sessionId, owner, profile, connection, gateway, gatewayProfile)
  if (problem) return note(problem)
  const route = { connectionId: connection, profile, mode: 'local', targetProfile: profile }
  const key = ['switchyard', route, sessionId]
  return h(Views, { key: JSON.stringify(key), scope: { key, route, sessionId } })
}

function Views({ scope }) {
  const [selected, select] = useState('This chat')
  // In short splits, let the pane scroll the selector away before the region collapses.
  return h('div', { style: { display: 'flex', flexDirection: 'column', minHeight: '6rem', height: '100%' } },
    h('div', { role: 'group', 'aria-label': 'Switchyard view', style: {
      display: 'flex', padding: 3, gap: 3, marginBottom: 12, borderRadius: 8,
      border: rule, background: 'var(--ui-bg-tertiary)',
    } }, ['This chat', 'Shared queue'].map(label => h(Button, {
      key: label, type: 'button', size: 'sm', variant: 'ghost', 'aria-pressed': selected === label,
      onClick: () => select(label), style: {
        flex: 1, minWidth: 0, whiteSpace: 'normal', height: 'auto', padding: '5px 4px',
        color: selected === label ? 'var(--ui-text-primary)' : 'var(--ui-text-secondary)',
        background: selected === label ? 'var(--ui-bg-quaternary)' : undefined,
        boxShadow: selected === label ? 'inset 0 -2px var(--ui-accent)' : undefined,
      },
    }, label))),
    // Unmount the other view: no hidden polling, logs or armed confirmations.
    h('div', { key: selected, role: 'region', 'aria-label': selected, tabIndex: 0,
      style: { overflow: 'auto', minHeight: 0, padding: 2, flex: 1 } },
      h(selected === 'This chat' ? Jobs : SharedQueue, { scope })))
}

function assertFocused({ route, sessionId }) {
  const s = host.state
  const current = s.focusedSessionId.get()
  const profile = s.focusedSessionProfile.get()
  if (current !== sessionId || profile !== route.profile ||
      focusProblem(current, s.focusedSessionOwner.get(), profile, s.connectionId.get(), s.gateway.get(), s.gatewayProfile?.get())) {
    throw new Error('Chat changed')
  }
}

async function request(scope, action, jobId) {
  // Read live atoms again at dispatch, including for a confirmation already on screen.
  assertFocused(scope)
  const { route, sessionId } = scope
  const params = { session_id: sessionId }
  if (jobId) params.job_id = jobId
  const method = `plugin.switchyard.${action}`
  const data = host.requestProfile
    ? await host.requestProfile(route, method, params)
    : await host.request(method, params)
  if (!data || typeof data !== 'object' || 'error' in data) throw new Error('Switchyard unavailable')
  return data
}

const cancellable = job => job?.state === 'starting' || job?.state === 'running'
const active = job => cancellable(job) || job.state === 'stopping'
const validId = id => typeof id === 'string' && /^[a-f0-9]{32}$/.test(id)
const jobLabel = job => identifier(job.project) ? `${job.project} / ${job.recipe}` : job.recipe
const validJob = job => validId(job?.job_id) && typeof job.recipe === 'string' && typeof job.state === 'string'
const duplicates = job => Array.isArray(job.possible_duplicates) ? job.possible_duplicates.filter(validId) : []
const short = id => id.slice(0, 8)
const measured = n => Number.isFinite(n) && n >= 0
const seconds = n => measured(n) ? (n > 0 && n < 0.01 ? '<0.01 s' : `${+n.toFixed(2)} s`) : '—'
const clock = n => measured(n) ? new Date(n * 1000).toLocaleString(undefined, {
  month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit',
}) : '—'

function memory(bytes) {
  if (!measured(bytes)) return '—'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let i = 0
  while (bytes >= 1024 && i < units.length - 1) { bytes /= 1024; i++ }
  return `${+bytes.toFixed(1)} ${units[i]}`
}

// Don't treat a malformed reply (especially a missing list) as an empty queue.
function validQueue({ health, rows, busy, waiting, slot_ceiling, sampled_at_unix_s: sample }) {
  if (!['ok', 'partial', 'unknown'].includes(health) || slot_ceiling !== 4 ||
      !measured(sample) || sample === 0 || !Number.isFinite(new Date(sample * 1000).getTime()) ||
      !Array.isArray(rows) || rows.length > 128) return false
  const ids = new Set()
  let running = 0
  for (const item of rows) {
    if (typeof item?.id !== 'string' || !/^w-[a-f0-9]{20}$/.test(item.id) || ids.has(item.id) ||
        !['running', 'waiting'].includes(item.state) ||
        !Number.isSafeInteger(item.elapsed_seconds) || item.elapsed_seconds < 0 ||
        !(item.project === null || (typeof item.project === 'string' && /^[a-z][a-z0-9_-]{0,47}$/.test(item.project))))
      return false
    ids.add(item.id)
    if (item.state === 'running') running++
  }
  if (health === 'unknown') return !rows.length
  return health === 'partial' || (busy === running && waiting === rows.length - running)
}

function SharedQueue({ scope }) {
  const query = useQuery({
    queryKey: [...scope.key, 'workloads'],
    queryFn: async ({ signal }) => {
      const data = await request(scope, 'workloads')
      signal.throwIfAborted()
      assertFocused(scope)
      if (!validQueue(data)) throw new Error('Invalid queue sample')
      return data
    },
    refetchInterval: 5000, retry: false, gcTime: 0, networkMode: 'always', refetchOnMount: 'always',
  })
  const data = query.isFetchedAfterMount && !query.isError ? query.data : null
  return h('section', null,
    h('header', { style: { ...row, marginBottom: 10 } },
      h('div', null,
        h('h2', { style: { fontSize: '1rem', fontWeight: 600, margin: 0 } }, 'Windows heavy queue'),
        data && h('div', { style: muted }, `As of ${clock(data.sampled_at_unix_s)}`)),
      h(Button, {
        type: 'button', size: 'sm', variant: 'outline', 'aria-disabled': query.isFetching,
        onClick: () => { if (!query.isFetching) query.refetch({ cancelRefetch: false }) },
      }, 'Refresh')),
    query.isError ? note('Queue unavailable. Check that Switchyard is enabled in this profile, then refresh.')
      : !data ? note('Reading the shared queue…') : h(QueueSnapshot, { data }))
}

function Occupancy({ data }) {
  if (data.health !== 'ok') return h('div', { role: 'status', style: { marginBottom: 10 } },
    h('strong', { style: { color: 'var(--ui-text-primary)' } },
      data.health === 'partial' ? 'Partial view · Totals unknown' : 'Occupancy unknown'),
    h('div', { style: muted }, data.health === 'partial'
      ? 'Only readable tickets are shown. Wait reasons are unknown.'
      : 'The queue could not be read. Refresh to try again.'))
  return h('div', null,
    h('div', { style: row },
      h('strong', { style: { fontSize: '1rem' } }, data.busy > 4
        ? `${data.busy} running · 4-slot ceiling` : `${data.busy} of 4 slots busy`),
      h('strong', null, `${data.waiting} waiting`)),
    h('div', { 'aria-hidden': true, style: { display: 'flex', gap: 4, marginBlock: '8px 12px' } },
      [0, 1, 2, 3].map(i => h('span', { key: i, style: {
        flex: 1, height: 8, borderRadius: 3,
        background: i < data.busy ? 'var(--ui-accent)' : 'var(--ui-stroke-secondary)',
      } }))))
}

function QueueSnapshot({ data }) {
  const available = n => Number.isSafeInteger(n) && n >= 0 ? memory(n) : 'Unknown'
  const cpu = data.cpu_percent
  const resources = [
    ['CPU', measured(cpu) && cpu <= 100 ? `${+cpu.toFixed(1)}%` : 'Unknown'],
    ['RAM available', available(data.available_ram_bytes)], ['Commit left', available(data.available_commit_bytes)],
  ]
  return h('div', null,
    h('div', { style: { border: rule, borderRadius: 8, padding: 12 } },
      h(Occupancy, { data }),
      h('dl', { style: { ...row, margin: 0, alignItems: 'start' } },
        resources.map(([label, value]) => h('div', { key: label },
          h('dt', { style: muted }, label), h('dd', { style: { margin: 0, fontWeight: 600 } }, value))))),
    h('p', { style: { ...muted, marginBlock: 8 } }, 'Advisory only · Separate from this chat’s Switchyard jobs.'),
    data.health === 'ok' && !data.rows.length && note('The shared queue is empty.'),
    h(QueueGroup, { label: 'Running', rows: data.rows.filter(r => r.state === 'running') }),
    h(QueueGroup, { label: 'Waiting', rows: data.rows.filter(r => r.state === 'waiting'),
      explain: data.health === 'ok' }))
}

const reasons = new Map([
  ['slot_ceiling', 'All four slots look busy.'],
  ['exclusive', 'A check may need the machine to itself.'],
  ['repo_conflict', 'Another check is using the same repository.'],
  ['older_exclusive', 'An earlier request may need exclusive use.'],
  ['older_conflict', 'An earlier request needs the same repository.'],
  ['older_eligible', 'An earlier request may be ready to run.'],
  ['settling', 'A check just started. The queue may be letting load settle.'],
  ['resource_sample_unknown', 'The scheduler’s resource reading is unknown.'],
])

function duration(n) {
  if (n < 60) return `${n}s`
  const mins = Math.floor(n / 60)
  return mins < 60 ? `${mins}m ${n % 60}s` : `${Math.floor(mins / 60)}h ${mins % 60}m`
}

function QueueGroup({ label, rows, explain }) {
  if (!rows.length) return null
  const waiting = label === 'Waiting'
  return h('section', { style: { marginTop: 16 } },
    h('div', { style: { ...row, marginBottom: 4 } },
      h('h3', { style: { fontSize: '0.875rem', fontWeight: 600, margin: 0 } }, label),
      waiting && explain && h('span', { style: muted }, 'Reasons are inferred')),
    h('ul', { style: { listStyle: 'none', margin: 0, padding: 0 } }, rows.map(item =>
      h('li', { key: item.id, style: { borderTop: rule, paddingBlock: 9 } },
        h('div', { style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: 8 } },
          h('strong', null, item.project ?? 'Anonymous'),
          h('span', null, duration(item.elapsed_seconds))),
        h('code', { style: { ...muted, userSelect: 'text' } }, item.id.slice(0, 10)),
        waiting && h('div', { style: { ...muted, marginTop: 3 } },
          (explain && reasons.get(item.inferred_blocker)) || 'Reason unknown.')))))
}

function useSnapshot(scope, job) {
  // A terminal transition must fetch final tails, not retain an in-flight live sample.
  const live = !job || active(job) || job.state === 'cleanup_unverified'
  return useQuery({
    queryKey: [...scope.key, ...(job ? ['logs', job.job_id, job.state] : ['list'])],
    queryFn: async ({ signal }) => {
      const data = await request(scope, job ? 'logs' : 'list', job?.job_id)
      signal.throwIfAborted()
      return data
    },
    refetchInterval: live ? 3000 : false, retry: false, gcTime: 0,
    refetchOnMount: 'always', networkMode: 'always',
  })
}

function Jobs({ scope }) {
  const list = useSnapshot(scope)
  const jobs = list.data?.jobs
  return h('section', null,
    h('header', { style: { ...row, borderBottom: rule, paddingBottom: 10 } },
      h('div', null, h('strong', null, 'Jobs in this chat'), h('div', { style: muted }, scope.route.profile)),
      button('Refresh', () => list.refetch(), 'outline', list.isFetching)),
    list.isError ? note('Jobs unavailable. Check that Switchyard is enabled in this profile, then refresh.')
      : !list.isFetchedAfterMount ? note('Loading jobs…')
      : !Array.isArray(jobs) || !jobs.every(validJob) ? note('Invalid job list. Refresh to retry.')
      : !jobs.length && list.data.limited ? note('List limited. No readable jobs. Refresh to retry.')
      : !jobs.length ? note('No jobs in this chat yet. Approved Switchyard runs will appear here.')
      : h(Browser, { scope, list, jobs }))
}

function Browser({ scope, list, jobs }) {
  const [selected, select] = useState(jobs[0].job_id)
  const job = jobs.find(item => item.job_id === selected)
  return h('div', null,
    h('div', { style: { ...row, ...muted, paddingBlock: 8 } },
      `${jobs.filter(active).length} active · ${jobs.length} shown · ` +
      (list.isFetching ? 'Updating…' : `As of ${new Date(list.dataUpdatedAt).toLocaleTimeString()}`)),
    list.data.limited === true && note('List limited. Some jobs may be omitted.'),
    h('div', { role: 'group', 'aria-label': 'Jobs', style: { maxHeight: '12rem', overflow: 'auto' } },
      jobs.map(item => h(JobRow, {
        key: item.job_id, job: item, selected: item === job, onClick: () => select(item.job_id),
      }))),
    job ? h(Inspect, { key: selected, job, scope, list }) : note('This job is no longer listed. Select another job.'))
}

function status(job) {
  const tone = job.state === 'succeeded' ? 'good' : ['failed', 'startup_failed'].includes(job.state) ? 'bad'
    : ['cleanup_unverified', 'timed_out', 'stopping'].includes(job.state) ? 'warn' : 'muted'
  return h('span', { style: { display: 'inline-flex', alignItems: 'center', gap: 5 } },
    h(StatusDot, { tone }), job.state.replaceAll('_', ' '))
}

function JobRow({ job, selected, onClick }) {
  return h(RowButton, {
    onClick, 'aria-pressed': selected,
    className: 'hover:bg-(--chrome-action-hover)',
    style: {
      cursor: 'pointer', textAlign: 'left', width: '100%', display: 'block', padding: '7px 9px',
      borderLeft: `2px solid ${selected ? 'var(--ui-accent)' : 'transparent'}`,
      backgroundColor: selected ? 'var(--ui-bg-quaternary)' : undefined,
    },
  },
  h('span', { style: row }, h('strong', null, jobLabel(job)), status(job)),
  h('span', { style: { ...row, ...muted } }, h('code', null, short(job.job_id)),
    `${clock(job.submitted_at_unix_s)} · ${seconds(job.metrics?.elapsed_seconds)}`),
  duplicates(job).length > 0 && h('span', { style: { ...muted, ...warning } }, 'Possible duplicate'))
}

function Inspect({ job, scope, list }) {
  const matches = duplicates(job)
  const cleanup = job.tree_empty === true ? 'tree empty' : job.tree_empty === false ? 'tree not empty'
    : active(job) ? 'pending' : 'unverified'
  return h('section', { style: { borderTop: rule, marginTop: 10, paddingTop: 10 } },
    h('div', { style: row }, h('strong', null, jobLabel(job)), status(job)),
    h('code', { style: { ...muted, userSelect: 'text' } }, job.job_id),
    matches.length > 0 && h('div', { style: { ...muted, marginTop: 8 } },
      h('strong', { style: warning }, 'Possible duplicate: '), matches.map(short).join(', '),
      '. Each job runs separately.'),
    job.state === 'startup_failed'
      ? h('p', { style: warning }, 'The check did not start. See the diagnostic below.')
      : h(RunDetails, { job, cleanup }),
    cancellable(job) && h(Cancel, { job, scope, list }),
    h(Logs, { job, scope }))
}

function RunDetails({ job, cleanup }) {
  return h('div', null,
    h(Metrics, { metrics: job.metrics }),
    h('div', { style: { ...row, ...muted } },
      `Root exit: ${Number.isInteger(job.exit_code) ? job.exit_code : '—'}`,
      h('span', { style: !active(job) && !job.tree_empty ? warning : undefined }, `Cleanup: ${cleanup}`)),
    job.leftovers_ended === true && h('div', { style: warning }, 'Switchyard stopped remaining workers.'),
    typeof job.inputs === 'string' && h('div', { style: { ...muted, marginTop: 6 } },
      h('strong', null, 'Sampled inputs'),
      typeof job.inputs_before_launch === 'string' && h('div', {
        style: job.inputs_before_launch === 'changed' ? warning : undefined,
      }, `Approval → start: ${job.inputs_before_launch}`),
      h('div', { style: job.inputs === 'changed' ? warning : undefined }, `Start → finish: ${job.inputs}`)))
}

function Cancel({ job, scope, list }) {
  const [step, setStep] = useState('idle')
  // Inspect is keyed by job inside a keyed chat. Leaving either disarms a pending check.
  const mounted = useRef(false)
  useLayoutEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  async function confirm() {
    setStep('checking')
    try {
      const fresh = await list.refetch({ throwOnError: true })
      const target = fresh.data.jobs.find(item => item.job_id === job.job_id)
      if (!mounted.current || !cancellable(target)) return
      setStep('sending')
      const result = await request(scope, 'cancel', job.job_id)
      setStep(typeof result.state === 'string' ? 'requested' : 'error')
      if (mounted.current) await list.refetch()
    } catch {
      setStep('error')
    }
  }

  if (step === 'checking') return note('Checking job status…')
  if (step === 'sending') return note('Requesting cancellation…')
  if (step === 'requested') return note('Cancellation requested. Waiting for the job to stop.')
  return h('div', { style: { marginTop: 10 } },
    step === 'error' && note('Could not confirm cancellation. Check the job status before retrying.'),
    step === 'confirm' ? h('div', { role: 'group', 'aria-label': 'Confirm cancellation' },
      h('p', { style: { marginBottom: 8 } }, `Stop ${jobLabel(job)} (${short(job.job_id)}) and its child processes? Unsaved work may be lost.`),
      h('div', { style: row }, button('Keep running', () => setStep('idle')),
        button('Confirm cancel', confirm, 'destructive')))
      : button('Cancel job', () => setStep('confirm'), 'destructiveOutline'))
}

function Metrics({ metrics: m }) {
  if (!m) return note('No resource sample available.')
  const fields = [
    ['Elapsed', seconds(m.elapsed_seconds)], ['Tree CPU', seconds(m.cpu_seconds)],
    ['Peak committed', memory(m.peak_commit_bytes)], ['Total processes', measured(m.total_processes) ? m.total_processes : '—'],
  ]
  return h('div', { style: { borderBlock: rule, marginBlock: 10, paddingBlock: 8 } },
    h('dl', { style: { display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: 8 } },
      fields.map(([label, value]) => h('div', { key: label },
        h('dt', { style: muted }, label), h('dd', { style: { fontSize: '1rem', fontWeight: 550 } }, value)))),
    !measured(m.finished_at_unix_s) && h('div', { style: muted }, 'Partial sample · no finish recorded'))
}

function Logs({ job, scope }) {
  const logs = useSnapshot(scope, job)
  const data = logs.data
  const startup = job.state === 'startup_failed'
  const streams = startup ? ['stderr'] : ['stdout', 'stderr']
  return h('section', { style: { borderTop: rule, marginTop: 10, paddingTop: 10 } },
    h('div', { style: row }, h('strong', null, 'Redacted output'),
      button('Refresh logs', () => logs.refetch(), 'ghost', logs.isFetching)),
    logs.isError ? note('Logs unavailable. Refresh logs to retry.')
      : !logs.isFetchedAfterMount ? note('Loading logs…')
      : !streams.every(name => typeof data[name] === 'string') ? note('Invalid log response.')
      : h('div', null,
        h('div', { style: muted }, startup ? 'Startup diagnostic' : data.output_complete === true ? 'Capture complete'
          : active(job) ? 'Partial output · job in progress' : 'Partial output · capture not verified'),
        streams.map(name => h('div', { key: name, style: { marginTop: 8 } },
          h('div', { style: { ...row, ...muted } }, h('code', null, name),
            data[`${name}_truncated`] && h('span', { style: warning }, 'Truncated · tail only')),
          h('pre', { 'aria-label': name, tabIndex: 0, style: {
            userSelect: 'text', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', fontFamily: 'var(--font-mono)',
            fontSize: '0.75rem', maxHeight: '14rem', overflow: 'auto', padding: 8, marginTop: 3,
            borderRadius: 4, background: 'var(--ui-bg-tertiary)',
          } }, data[name] || 'No output')))))
}

function Pane() {
  const s = host.state
  const ready = s.focusedSessionOwner && s.focusedSessionProfile && s.connectionId && s.focusedSessionId &&
    s.gateway && (host.requestProfile || (host.request && s.gatewayProfile))
  return h('div', { style: frame },
    h('div', { style: pane }, ready ? h(FocusedPane) : note('Update Desktop to identify local chat owners.')))
}

export default {
  id: 'switchyard',
  name: 'Switchyard',
  register(ctx) {
    ctx.register({
      id: 'jobs', area: 'panes', title: 'Switchyard',
      data: { placement: 'right', width: '370px' },
      render: () => h(Pane),
    })
    if (typeof host.revealPane === 'function') {
      ctx.register({
        id: 'open', area: 'palette',
        data: {
          id: 'switchyard:open', label: 'Open Switchyard', keywords: ['jobs', 'shared', 'queue'],
          run: () => host.revealPane('switchyard:jobs'),
        },
      })
    }
  },
}