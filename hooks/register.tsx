import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { SessionData, Snapshot, Tokens } from '../types'

const PANE = 'usage-panel'
const TITLE = 'Session usage'
const EMPTY: Snapshot = {}
const snapshot = atom({ plugin: 'xhigh-guard', key: 'snapshot' } as const, EMPTY, { shape: 'snapshot-1' })

const PARTS: { key: keyof Tokens; label: string; color: string }[] = [
  { key: 'cache_read', label: 'Cache read', color: '#338ced' },
  { key: 'input', label: 'Uncached in', color: '#e76624' },
  { key: 'cache_write', label: 'Cache write', color: '#00a888' },
  { key: 'output', label: 'Output', color: '#d28e05' },
]
const NEW_PARTS = PARTS.slice(1)
const TICKS = '▁▂▃▄▅▆▇█'

const sum = (list: number[]) => list.reduce((a, b) => a + b, 0)
const fmt = (n: number) =>
  n >= 1e9 ? `${(n / 1e9).toFixed(2)}B` : n >= 1e6 ? `${(n / 1e6).toFixed(2)}M`
  : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : `${Math.round(n)}`
const duration = (s: number) =>
  s >= 3600 ? `${(s / 3600).toFixed(1)}h` : s >= 60 ? `${Math.round(s / 60)}m` : `${Math.round(s)}s`
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`
const percent = (n: number) => `${Math.round(Math.min(100, Math.max(0, n)))}%`

async function refresh($: EngineInterface) {
  let next: Snapshot
  try {
    const usage = await $.session.usage()
    const ran = await $.process.run(['python3', `${$.plugin.root}/xhigh_guard.py`, 'session'], {
      env: { CLAUDE_CODE_SESSION_ID: await $.session.id() },
      timeoutMs: 10_000,
    })
    next = ran.exitCode === 0
      ? { usage, data: JSON.parse(ran.stdout) as SessionData }
      : { usage, error: ran.stderr.trim().split('\n').pop() || `exit code ${ran.exitCode}` }
  } catch (error) {
    next = { error: String(error) }
  }
  // A failed read keeps the last good figures under its error line.
  await update($, snapshot, old => ({ ...old, error: undefined, ...next }))
}

async function refreshIfOpen($: EngineInterface) {
  // A panel failure must never disturb the turn or the guard's own hooks.
  try {
    if ((await $.ui.panes()).some(pane => pane.id === PANE)) await refresh($)
  } catch {}
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: PANE, description: 'Show token usage, charts and limits for this session' })
    return next(e)
  })

  on('command.run', { command: PANE }, async $ => {
    await refresh($)
    await $.ui.open({ id: PANE, title: TITLE, columns: 56, rows: 30 })
    return { text: 'Session usage panel opened.' }
  })

  // The guard's command hooks write the database beneath these, so read it after `next`.
  on('classic.PostToolBatch', async ($, e, next) => {
    const result = await next(e)
    await refreshIfOpen($)
    return result
  })
  on('classic.Stop', async ($, e, next) => {
    const result = await next(e)
    await refreshIfOpen($)
    return result
  })
  on('session.measure', async ($, e, next) => {
    const result = await next(e)
    await refreshIfOpen($)
    return result
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const { data, usage, error } = await read($, snapshot)
    const columns = e.props.bodyColumns
    const height = e.surface === 'terminal' ? 1 : 0.5

    const Heading = (text: string, note = '') => (
      <Text wrap="truncate-end"><Text bold>{text}</Text><Text dimColor>{note && ` ${note}`}</Text></Text>
    )
    const Bar = (label: string, parts: { value: number; color: string }[], max: number, value: string) => {
      const track = (
        <Box flexDirection="row" flexGrow={1} height={height} backgroundColor="userMessageBackground">
          {parts.filter(p => p.value > 0).map(p => (
            <Box width={percent((p.value / (max || 1)) * 100)} height={height} backgroundColor={p.color} />
          ))}
        </Box>
      )
      const name = <Text wrap="truncate-end">{label}</Text>
      const amount = <Text wrap="truncate-end">{value}</Text>
      return columns < 44 ? (
        <Box flexDirection="column">
          <Box flexDirection="row" justifyContent="space-between">{name}{amount}</Box>
          {track}
        </Box>
      ) : (
        <Box flexDirection="row" gap={1} alignItems="center">
          <Box width={12} flexShrink={0}>{name}</Box>
          {track}
          <Box width={13} flexShrink={0} justifyContent="flex-end">{amount}</Box>
        </Box>
      )
    }
    const Meter = (label: string, used: number, cap: number, value: string) => {
      const share = cap > 0 ? used / cap : 1
      const color = share >= 0.9 ? 'error' : share >= 0.7 ? 'warning' : 'success'
      return Bar(label, [{ value: Math.min(used, cap) || (cap > 0 ? 0 : 1), color }], cap || 1,
        share >= 0.9 ? `! ${value}` : value)
    }

    const turns = data?.turns ?? []
    const models = data?.models ?? []
    const guard = data?.guard
    const totals = PARTS.map(p => ({ ...p, value: sum(models.map(m => m[p.key])) }))
    const total = sum(totals.map(p => p.value))
    const fresh = (t: Tokens) => sum(NEW_PARTS.map(p => t[p.key]))
    const recent = turns.map((turn, i) => ({ turn, n: i + 1 })).slice(-10)
    const maxTurn = Math.max(0, ...recent.map(r => fresh(r.turn)))
    const maxModel = Math.max(0, ...models.map(fresh))
    const context = (data?.context ?? []).slice(-Math.max(10, columns))
    const maxContext = Math.max(1, ...context)
    const window = (kind: string) => usage?.rateLimits.find(r => r.kind === kind)
    const resets = (at?: string) => {
      const hours = at ? (Date.parse(at) - Date.now()) / 3_600_000 : 0
      return hours <= 0 ? '' : hours >= 48 ? ` ${Math.round(hours / 24)}d` : hours >= 1 ? ` ${Math.round(hours)}h` : ` ${Math.ceil(hours * 60)}m`
    }
    const limits = [
      usage?.context.percent !== undefined && Meter('Context', usage.context.percent, 100, `${usage.context.percent}%`),
      ...(['five_hour', 'seven_day'] as const).map(kind => {
        const limit = window(kind)
        return limit && Meter(kind === 'five_hour' ? '5h limit' : '7d limit', limit.percentUsed, 100,
          `${Math.round(limit.percentUsed)}%${resets(limit.resetsAt)}`)
      }),
      guard?.daily && Meter('Today', guard.daily.used, guard.daily.quota,
        `${guard.daily.used.toFixed(1)}/${guard.daily.quota.toFixed(1)}%`),
      guard && guard.max_minutes !== null && Meter('xhigh time', guard.minutes, guard.max_minutes,
        `${Math.round(guard.minutes)}/${guard.max_minutes}m`),
      guard && guard.max_tokens !== null && Meter('xhigh tokens', guard.tokens, guard.max_tokens,
        `${fmt(guard.tokens)}/${fmt(guard.max_tokens)}`),
    ].filter(Boolean)

    return (
      <Box flexDirection="column" gap={1}>
        {error && <Text color="error">Could not read usage: {error}</Text>}
        {guard?.kill_switch && <Text color="warning">! Kill switch is on: new requests are disabled.</Text>}
        <Box flexDirection="column">
          <Text><Text bold>{fmt(total)}</Text> tokens · {count(sum(models.map(m => m.requests)), 'request')} · {count(turns.length, 'prompt')}</Text>
          <Text dimColor>
            {duration(sum(turns.map(t => t.seconds)))} working
            {usage?.cost ? ` · ~$${usage.cost.usd.toFixed(2)} (estimate)` : ''}
          </Text>
        </Box>
        {limits.length > 0 && <Box flexDirection="column">{Heading('Limits', '(xhigh, Today: all sessions)')}{limits}</Box>}
        {total === 0 && <Text dimColor>No requests recorded for this session yet.</Text>}
        {total > 0 && (
          <Box flexDirection="column">
            {Heading('Token mix')}
            {totals.map(p => Bar(p.label, [p], total, `${fmt(p.value)} ${percent((p.value / total) * 100).padStart(4)}`))}
          </Box>
        )}
        {recent.length > 0 && total > 0 && (
          <Box flexDirection="column">
            {Heading('New tokens per prompt', turns.length > recent.length ? `(last ${recent.length})` : '')}
            {recent.map(({ turn, n }) => Bar(`#${n} ${turn.effort}${turn.active ? ' *' : ''}`,
              NEW_PARTS.map(p => ({ value: turn[p.key], color: p.color })), maxTurn,
              `${fmt(fresh(turn))} ${duration(turn.seconds).padStart(5)}`))}
            <Text dimColor>Colors as in Token mix. Cache reads excluded.{turns.some(t => t.active) ? ' * running' : ''}</Text>
          </Box>
        )}
        {context.length > 1 && (
          <Box flexDirection="column">
            {Heading('Context per request', `(peak ${fmt(maxContext)}, now ${fmt(context[context.length - 1] ?? 0)})`)}
            <Box mono>
              <Text color="#338ced" wrap="truncate-end">
                {context.map(n => TICKS[Math.min(7, Math.floor((n / maxContext) * 8))]).join('')}
              </Text>
            </Box>
          </Box>
        )}
        {models.length > 1 && (
          <Box flexDirection="column">
            {Heading('New tokens per model')}
            {models.map(m => Bar(m.model.replace('claude-', ''),
              NEW_PARTS.map(p => ({ value: m[p.key], color: p.color })), maxModel, fmt(fresh(m))))}
          </Box>
        )}
      </Box>
    )
  })
}
