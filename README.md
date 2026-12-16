# pi-watch

`pi-watch` is a read-only live terminal viewer for [Pi](https://pi.dev) session files.

When Pi runs without an attached terminal, such as in a background script or on a remote server, it writes progress to a `.jsonl` session file. Pi's own interface does not follow new lines appended by another process, and it opens an interactive prompt instead of a read-only view. Running `tail -f` prints raw JSON and leaves tool calls separated from their results.

`pi-watch` reads a Pi `.jsonl` file, a sessions directory, or `stdin`, and renders a live transcript in your terminal. You can scroll back through earlier turns while new output arrives, and you can toggle thinking blocks without restarting. It works locally and over `ssh -t`.

```bash
uvx pi-watch ./sessions/
```

![pi-watch demo](https://raw.githubusercontent.com/chiemekae/pi-watch/main/assets/demo.gif)

## Install

```bash
# Run without installing
uvx pi-watch

# Or install as a command-line tool
uv tool install pi-watch
# pipx install pi-watch
# pip install pi-watch
```

`pi-watch` requires Python 3.10 or newer and uses only the standard library.

## Usage

```bash
# Follow the newest session under ~/.pi/agent/sessions/*/*.jsonl or $PI_SESSIONS_DIR
pi-watch

# Run Pi in print mode and watch the session live
pi -p "Fix the flaky retry test and run pytest" &
pi-watch

# Watch one session file live
pi-watch /path/to/session.jsonl

# Replay every session in a directory oldest first, then follow the newest
pi-watch --all /path/to/sessions-dir/

# Watch a remote session over SSH
ssh -t user@host 'pi-watch /path/to/sessions-dir/'

# Read from stdin or write plain append-only output for pipes and logs
cat session.jsonl | pi-watch -
pi-watch --plain --from-start /path/to/session.jsonl
```

When given a directory, `pi-watch` follows the newest `*.jsonl` file and switches whenever a newer session file appears.

## Features

- **Scroll while output arrives.** Scroll up with the mouse wheel or keyboard to pause live follow. A clickable `↓ Jump to bottom` bar counts new unread lines until you return to the end.
- **Pin the latest prompt.** When a long turn pushes the latest prompt above the top row, a shaded bar holds it at row 1. Click the bar to jump back to that prompt, or press `p` to hide it.
- **Pair tool calls and results.** Shaded `❯` blocks mark user prompts, and assistant replies render bold text, inline code, and headings. Each tool call pairs with its `⎿` result even when parallel calls finish out of order.
- **Toggle thinking blocks live.** `pi-watch` hides model thinking by default. Press `t` to show or hide it in place, or pass `--thinking` at startup.
- **Reflow on resize and support pipes.** Fullscreen mode wraps the transcript to the current width on `SIGWINCH`. When stdout is not a TTY, or when you pass `--plain`, `pi-watch` writes append-only lines to stdout.
- **Sanitize untrusted output.** Before adding any color or styling, `pi-watch` strips 7-bit and 8-bit CSI, OSC, DCS, APC, PM, and SOS escape sequences, control characters other than newline and tab, and Unicode format characters. Session output cannot move the cursor or rewrite the window title.

## Keybindings

| Input | Action |
| --- | --- |
| Mouse wheel, Up, Down, `j`, `k` | Scroll up or down and pause live follow |
| `PgUp`, `PgDn`, `Ctrl-U`, `Ctrl-D`, `Space`, `b` | Page up or down |
| `g`, `Home` | Jump to top |
| `G`, `End`, click bottom bar | Jump to bottom and resume live follow |
| Click top pinned prompt bar | Jump to the latest prompt |
| `t` | Toggle model thinking blocks |
| `p` | Toggle the pinned latest prompt bar |
| `q`, `Ctrl-C` | Quit |

## Options

| Flag | Description |
| --- | --- |
| `--thinking` | Show model thinking blocks at startup; press `t` in fullscreen to toggle |
| `--from-start` | In `--plain` mode, print every item instead of the last 20; fullscreen always loads the full buffer |
| `--all` | When watching a directory, replay older `*.jsonl` files oldest first before following the newest |
| `--no-follow` | Stop at the end of the file; `--plain` exits, fullscreen stays open until `q` |
| `--plain` | Write append-only output to stdout; enabled by default when stdout is not a TTY |
| `--fullscreen` | Open the fullscreen interface; enabled by default when stdin and stdout are TTYs |
| `--no-pinned-prompt` | Hide the 1-line pinned latest prompt bar in fullscreen mode |
| `--header-file PATH` | Display a text file above the session transcript |
| `--poll SECONDS` | Set the polling interval in seconds; default is `0.5` |

## Safety and design

`pi-watch` never writes to session files or sends input to Pi.

- **Read-only file tailing.** `pi-watch` opens session files with `O_NOFOLLOW`, verifies that each target is a regular file, and reads with `os.pread`. It waits for incomplete JSONL lines and skips lines larger than 4 MiB.
- **Escape sequence stripping.** `pi-watch` passes all session text, filenames, and status strings through its sanitizer before adding ANSI styling.
- **Bounded buffer.** Fullscreen mode keeps at most 5,000 logical items in memory and drops older batches with a marker line.

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

## License

MIT
