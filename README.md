# pi-watch

A zero-dependency, read-only live terminal viewer for Pi coding-agent session `.jsonl` files.

![pi-watch demo](https://raw.githubusercontent.com/chiemekae/pi-watch/main/assets/demo.gif)

`pi-watch` follows a session file, a sessions directory (automatically switching when a newer `.jsonl` file appears), or lines piped on `stdin`, and renders the conversation live in a clean terminal layout:

- **Prompts** as shaded blocks starting with `❯`
- **Assistant text** with light Markdown (bold, inline code, headings)
- **Tool calls & results** paired cleanly (including parallel tool calls held until their results arrive)
- **Fullscreen mode** (default on an interactive TTY) with an independent scroll buffer, mouse-wheel scrolling, live appends while scrolled up, a clickable **`↓ Jump to bottom`** bar, a 1-line **pinned latest prompt** bar at the top, and clean re-wrapping on terminal resize
- **Plain append-only mode** (`--plain`, or automatically when output is piped)
- **Hostile-input sanitization:** every string from a session file is stripped of terminal escape sequences (7-bit and 8-bit CSI, OSC, DCS, APC, PM, SOS), control characters (except `\n` and `\t`), DEL, C1 controls, and Unicode format characters before any styling is added

## Install

```bash
# Run directly without installing
uvx pi-watch

# Or install as a CLI tool
uv tool install pi-watch
# pipx install pi-watch
# pip install pi-watch
```

## Usage

```bash
# Follow the newest session across ~/.pi/agent/sessions/*/*.jsonl (or $PI_SESSIONS_DIR)
pi-watch

# Follow a single session file live
pi-watch /path/to/session.jsonl

# Follow the newest *.jsonl in a sessions directory (switches to newer files automatically)
pi-watch /path/to/sessions-dir/

# Replay all older session files in a directory before tailing the newest
pi-watch --all /path/to/sessions-dir/

# Read from stdin
cat session.jsonl | pi-watch -

# Plain append-only mode (for pipes or terminal scrollback)
pi-watch --plain --from-start /path/to/session.jsonl
```

### Options

| Flag | Description |
| --- | --- |
| `--thinking` | Include model thinking blocks (also toggleable live with `t` in fullscreen) |
| `--from-start` | In `--plain` mode, replay all items instead of the last 20 (fullscreen always loads the full buffer) |
| `--all` | When watching a directory, replay older `*.jsonl` files oldest-first before tailing the newest |
| `--no-follow` | Stop polling once the end of the file is reached |
| `--plain` | Append-only stdout mode (automatic when stdout is not a TTY) |
| `--fullscreen` | Fullscreen TUI mode (default when stdin and stdout are TTYs) |
| `--no-pinned-prompt` | Hide the 1-line pinned latest prompt bar at the top in fullscreen mode |
| `--header-file PATH` | Optional text file to display before the session |
| `--poll SECONDS` | Polling interval in seconds (default: `0.5`) |

### Fullscreen controls

| Input | Action |
| --- | --- |
| Mouse wheel / `↑` `↓` / `j` `k` | Scroll up or down (scrolling up pauses live follow) |
| `PgUp` `PgDn` / `Ctrl-U` `Ctrl-D` / `Space` `b` | Page up or down |
| `g` / `Home` | Jump to top |
| `G` / `End` / click bottom bar | Jump to bottom and resume live follow |
| Click top pinned prompt bar | Jump to the latest prompt |
| `t` | Toggle model thinking blocks live |
| `p` | Toggle the pinned latest prompt bar |
| `q` / `Ctrl-C` | Quit |

## Requirements

Python 3.10+ (standard library only; no third-party runtime dependencies).

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```
