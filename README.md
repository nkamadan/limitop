# limitop

**Your Claude, ChatGPT and Gemini usage limits in one terminal view.**

`limitop` shows the 5-hour and weekly quota of each subscription, with reset countdowns, in a small
btop-style dashboard. That's all it does.

![limitop screenshot](docs/screenshot.svg)

- **One glance.** One bar per limit, coloured green / yellow / red as you use it up.
- **Pace marker.** The `│` on each bar shows how much of the window's time has passed. If the bar ends
  left of the marker, you're on pace to last until the reset; past it, you'll run out early.
- **No API keys, no tokens spent.** It asks the official CLIs you're already logged in to. It never
  reads or stores your credentials, and it sends nothing anywhere else.

## Install

Requires Python 3.9+ and Linux or macOS.

```sh
pipx install git+https://github.com/nkamadan/limitop
```

(`pip install --user git+https://github.com/nkamadan/limitop` works too.)

Then log in to the CLI of each service you want to see. `limitop` shows only the ones it finds:

| Service | CLI it uses | Log in with |
|---|---|---|
| Claude (Pro / Max) | [Claude Code](https://docs.claude.com/en/docs/claude-code) `claude` | `claude` then `/login` |
| ChatGPT (Plus / Pro / Business) | [Codex CLI](https://github.com/openai/codex) `codex` | `codex login` |
| Gemini (Google AI plans) | Antigravity CLI `agy` | `agy login` |

## Use

```sh
limitop                    # live dashboard (q quits, r refreshes now)
limitop --once             # print once and exit
limitop --only claude,chatgpt
limitop --interval 60      # refresh every 60 s (default 120, minimum 30)
limitop --json             # machine-readable, for scripts and status bars
```

`--json` prints, for each service, its plan plus `used_percent`, `window_seconds` and `resets_at` per limit. The
exit status is 1 if any service reported an error, so it can be used in scripts.

## How it works

| Service | Source | Format |
|---|---|---|
| Claude | `claude -p /usage` (a local command; no model call, no session saved) | text, parsed |
| ChatGPT | `codex app-server`, JSON-RPC method `account/rateLimits/read` | JSON |
| Gemini | `agy usage --json` | JSON |

The three are queried in parallel in the background; the countdowns tick every second in between.

## Troubleshooting

- **A panel shows ⚠ and a message.** That's the CLI's own error, e.g. you're not logged in. The last good
  numbers stay on screen. Press `r` to retry.
- **Claude: "could not read `claude /usage`".** Claude's limits come from human-readable text, so a Claude
  Code release that rewords `/usage` can break parsing. Update `limitop`, or open an issue with the output of
  `claude -p /usage`.
- **Claude Code on an API key** has no 5-hour or weekly limits, so there is nothing to show.
- **ChatGPT: "codex app-server exited".** Update the Codex CLI (`codex update`); the rate-limit call needs a recent
  version.
- **Gemini** is read through the Antigravity CLI. Antigravity also reports its own pool for Claude and GPT
  models; that pool is not your Claude or ChatGPT plan, so `limitop` leaves it out.

## Development

```sh
git clone https://github.com/nkamadan/limitop && cd limitop
pipx install -e .            # or: python3 -m venv .venv && .venv/bin/pip install -e .
python3 -m unittest -v       # offline tests, no CLIs needed
```

## License

MIT
