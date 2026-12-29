import { expect, test } from 'claude-code/testing'

const PANE = {
  plugin: 'xhigh-guard',
  component: 'Pane',
  requestId: 'usage-panel',
  props: {
    title: 'Session usage',
    isFocused: false,
    bodyColumns: 50,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 },
    view: {},
  },
} as const

const tokens = { input: 1000, output: 2000, cache_read: 90_000, cache_write: 7000 }
const DATA = {
  turns: [{ ...tokens, effort: 'xhigh', active: 1, seconds: 90 }],
  models: [{ ...tokens, model: 'claude-opus-5-6', requests: 3 }],
  context: [10_000, 40_000, 80_000],
  guard: { minutes: 29, max_minutes: 30, tokens: 0, max_tokens: null, daily: null, kill_switch: false },
}

test('the panel draws the session, then keeps it when a read fails', async ($, on) => {
  let ran = { exitCode: 0, stdout: JSON.stringify(DATA), stderr: '', isStdoutTruncated: false, isStderrTruncated: false }
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.id', () => ({ value: 's' }))
  on('session.usage', () => ({
    value: {
      startedAt: 0,
      context: { window: 200_000, tokens: 80_000, percent: 40 },
      rateLimits: [{ kind: 'five_hour', percentUsed: 12 }],
      cost: { usd: 1.5 },
    },
  }))
  let isOpen = false
  on('ui.panes', () => ({ value: isOpen ? [{ id: 'usage-panel' }] : [] }) as never)
  on('classic.Stop', () => ({}))
  let runs = 0
  on('process.run', () => {
    runs++
    return { value: ran }
  })
  const open = () => $.command.run({ command: 'usage-panel', args: '' } as never)
  await open()

  for (const surface of ['terminal', 'desktop', 'vscode', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    for (const text of [/^100\.0k tokens · 3 requests · 1 prompt$/, /^12%/, /^! 29\/30m/, /^#1 xhigh \*/, /^▂▅█$/, /\$1\.50/])
      expect((await ui.find({ type: 'Text', text })) !== undefined, `${surface} ${text}`).toBe(true)
    await ui.unmount()
  }

  // A finished turn refreshes the panel while it is open, and runs nothing while it is closed.
  const before = runs
  await $.classic.Stop({ stop_hook_active: false } as never)
  expect(runs).toBe(before)
  isOpen = true
  await $.classic.Stop({ stop_hook_active: false } as never)
  expect(runs).toBe(before + 1)

  ran = { ...ran, exitCode: 1, stdout: '', stderr: 'boom' }
  await open()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /boom/ })) !== undefined).toBe(true)
  expect((await ui.find({ type: 'Text', text: /^100\.0k tokens/ })) !== undefined).toBe(true)
  await ui.unmount()
})
