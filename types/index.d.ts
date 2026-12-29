export type Tokens = { input: number; output: number; cache_read: number; cache_write: number }
export type Turn = Tokens & { effort: string; active: number; seconds: number }

/** What `xhigh_guard.py session` prints. */
export type SessionData = {
  turns: Turn[]
  models: (Tokens & { model: string; requests: number })[]
  context: number[]
  guard: {
    minutes: number
    max_minutes: number | null
    tokens: number
    max_tokens: number | null
    daily: { used: number; quota: number } | null
    kill_switch: boolean
  }
}

/** The part of `$.session.usage()` the panel draws. */
export type Usage = {
  context: { percent?: number }
  rateLimits: { kind: string; percentUsed: number; resetsAt?: string }[]
  cost?: { usd: number }
}

export type Snapshot = { data?: SessionData; usage?: Usage; error?: string }

declare module 'claude-code' {
  interface PluginState {
    'xhigh-guard': { snapshot: Shaped<Snapshot> }
  }
}
