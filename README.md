# XHigh Guard

A local usage tracker and effort guard for [Claude Code](https://docs.anthropic.com/en/docs/claude-code). Monitor token consumption, track usage across projects, and prevent `xhigh` (and optionally `max`) effort from consuming more of your allowance than intended.

XHigh Guard integrates with Claude Code hooks and its status line to provide usage tracking, configurable limits, and an interactive analytics dashboard.

![Token analytics dashboard (mock data)](docs/dashboard.svg)

*Dashboard screenshot with mock data.*

## Features

- **Effort Guard** — Automatically restrict `xhigh` and optionally `max` effort based on configurable limits.
- **Per-project Tracking** — Track usage, execution time, and token consumption across projects.
- **Token Analytics** — Record input, output, cache-read, and cache-creation tokens.
- **Allowance Monitoring** — Monitor Claude's five-hour usage window and account utilization when available.
- **Interactive Dashboard** — Explore usage statistics, token distribution, model consumption, and project breakdowns.
- **Session Panel** — Follow the current session's tokens, context and limits beside the chat in Claude Code.
- **Configurable Limits** — Set per-turn, five-hour time, token, and account-usage thresholds.
- **Kill Switch** — Temporarily disable new requests through the dashboard.
- **Local Storage** — Keep usage history in a local SQLite database.
- **CSV Export** — Export usage and quota history for external analysis.

## Requirements

- Python 3.9+
- Claude Code
- SQLite3 (included with standard Python installations)

Dashboard dependencies:

- [Textual](https://github.com/Textualize/textual)
- [Rich](https://github.com/Textualize/rich)

## Installation

### Plugin (recommended)

Inside Claude Code:

```text
/plugin marketplace add aryakvn/xhigh-guard
/plugin install xhigh-guard@xhigh-guard
```

Restart Claude Code, then run:

```text
/xhigh-guard:setup
```

The plugin registers the hooks. Plugins cannot set the main status line, so `setup` does that and copies the dashboard to `~/.claude/xhigh-guard/`. The status line supplies the account usage data that percentage limits and quotas need. Restart Claude Code once more afterwards.

The plugin runs `python3`, which must be on your `PATH`. If it is not (common on Windows), use the manual installation.

For the dashboard, also run `pip install textual rich`.

### Manual

Clone the repository:

```bash
git clone https://github.com/aryakvn/xhigh-guard.git
cd xhigh-guard
```

Install the dashboard dependencies:

```bash
pip install textual rich
```

Install XHigh Guard into your Claude Code configuration:

```bash
python xhigh_guard.py install
```

Restart Claude Code to activate the hooks.

The installer automatically:

- Registers the required Claude Code hooks.
- Configures the status line.
- Copies the guard and `dashboard.py` to `~/.claude/xhigh-guard/`.
- Creates a dedicated configuration directory.
- Initializes the local SQLite database.
- Backs up the existing Claude Code settings before modifying them.

## Usage

### Commands

Run the following commands from the repository directory:

| Command | Description |
|---|---|
| `install` | Install Claude Code hooks and status line |
| `uninstall` | Remove XHigh Guard integration |
| `statusline` | Install only the status line (used by the plugin) |
| `report` | Display usage statistics in the terminal |
| `export` | Export usage history as CSV |
| `quota` | Export quota observations as CSV |

Examples:

```bash
# Install
python xhigh_guard.py install

# Display usage report
python xhigh_guard.py report

# Export usage history
python xhigh_guard.py export > usage.csv

# Export quota history
python xhigh_guard.py quota > quota.csv

# Uninstall
python xhigh_guard.py uninstall
```

### Session Panel

With the plugin installed, open a panel beside the chat that follows the current session:

```text
/usage-panel
```

It shows the token mix, tokens per prompt, context size per request, models, estimated cost, and the 5h, 7d and guard limits. It updates after each batch of tool calls and at the end of each turn.

### Interactive Dashboard

Launch the analytics dashboard from any directory:

```bash
python ~/.claude/xhigh-guard/dashboard.py
```

The dashboard provides an overview of token consumption, including:

- Total token usage
- Cached and uncached input
- Output tokens
- Token distribution by model
- Top projects by consumption
- Usage trends over time
- Request size distribution
- Model and effort breakdowns
- Current 5h and 7d limit windows, with a forecast at reset
- API-equivalent cost by token type, context size, project and session
- Main agent and subagent share of cost
- Cache hit rate, and uncached input over time
- Turn durations and API error rate

The filter bar at the top narrows the dashboard to matching usage. Filters combine:

| Field | Matches |
|---|---|
| Path | A project folder and everything below it, e.g. `~/work` |
| Path contains | A keyword anywhere in the project path, ignoring case |
| Project, Model, Effort | One value from the list |

Press `Enter` or leave a text field to apply it. The 5h and 7d limits, the forecast and the daily quota always cover the whole account. The lists show what was recorded when the dashboard started.

Costs are estimates at Anthropic's API list prices, not what a subscription charges. The price table is `PRICES` in `dashboard.py`. Cache lifetimes are not recorded, so main-agent cache writes are priced at the 1-hour rate and subagent writes at the 5-minute rate.

#### Keyboard Shortcuts

| Key | Action |
|---|---|
| `R` | Refresh dashboard |
| `Q` | Quit |
| `K` | Toggle kill switch |
| `X` | End all Claude sessions (press twice to confirm) |
| `F` | Go to the filter bar |
| `Esc` | Leave the filter bar |
| `C` | Clear all filters |
| `P` / `Shift+P` | Change reporting period |
| `+` / `-` | Adjust chart buckets |
| `D` | Toggle even daily quota |
| `]` / `[` | Raise / lower a manual daily quota by 1% |
| `Shift+D` | Clear the manual daily quota |

## Configuration

XHigh Guard stores its configuration in:

```text
~/.claude/xhigh-guard/config.json
```

Example:

```json
{
  "max_turn_minutes": 10,
  "minutes_per_5h": 30,
  "tokens_per_5h": null,
  "stop_at_account_percent": null,
  "count_max": true,
  "kill_switch": true,
  "daily_quota": false,
  "daily_quota_percent": null
}
```

### Configuration Options

| Option | Description |
|---|---|
| `max_turn_minutes` | Maximum duration allowed for a single high-effort turn |
| `minutes_per_5h` | Maximum cumulative high-effort time within a five-hour window |
| `tokens_per_5h` | Maximum token consumption within a five-hour window |
| `stop_at_account_percent` | Stop high-effort requests when account usage reaches the specified percentage |
| `count_max` | Include `max` effort in usage tracking and restrictions |
| `kill_switch` | Disable new requests while enabled |
| `daily_quota` | Spread the remaining 7d limit evenly per day until reset (e.g. 90% left, 3 days → 30% today) and stop high-effort requests once today's share is used |
| `daily_quota_percent` | Manual daily quota in 7d %-points; overrides the even split when set |

Set a limit to `null` to disable that particular threshold.

## Data Storage

All usage data is stored locally:

```text
~/.claude/
└── xhigh-guard/
    ├── config.json
    ├── dashboard.py
    ├── usage.sqlite3
    ├── xhigh_guard.py
    └── settings-*.bak
```

The SQLite database contains session information, individual turns, model usage, token statistics, and quota observations.

No external database or dedicated server is required.

## Uninstallation

If you installed the plugin, restore the status line first, then remove the plugin:

```text
/xhigh-guard:uninstall
/plugin uninstall xhigh-guard@xhigh-guard
```

For a manual installation:

```bash
python xhigh_guard.py uninstall
```

This removes its registered hooks and restores the previous status-line configuration when applicable. Usage history and configuration files are retained.

## License

See [LICENSE](LICENSE) for licensing information.
