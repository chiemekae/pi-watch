"""Command-line interface for pi-watch."""
from __future__ import annotations

import argparse
import os
import pathlib
import queue
import signal
import sys
import threading

from .follow import (
    BaseFollower,
    CaughtUpEvent,
    DEFAULT_POLL,
    DirFollower,
    EofEvent,
    ErrorLineEvent,
    FileEvent,
    FileFollower,
    HeaderLineEvent,
    LINE_CAP,
    LineEvent,
    SkipEvent,
    StdinFollower,
    by_age,
    describe_open_error,
)
from ._tail import open_regular
from .plain import PlainView
from .render import BannerItem, PlainLineItem, Transcript
from .sanitize import DIM, RED
from .screen import FullscreenView


def _make_follower(
    target: str | None,
    *,
    poll: float,
    all_files: bool,
    follow: bool,
    recursive: bool = False,
    header_file: str | None = None,
) -> tuple[BaseFollower, str]:
    if target is None or target == "-":
        return StdinFollower(), "stdin"
    path = pathlib.Path(target)
    if path.is_dir():
        return (
            DirFollower(
                path,
                poll=poll,
                line_cap=LINE_CAP,
                all_files=all_files,
                follow=follow,
                recursive=recursive,
                header_file=header_file,
            ),
            path.name or str(path),
        )
    return (
        FileFollower(
            path,
            poll=poll,
            line_cap=LINE_CAP,
            follow=follow,
            header_file=header_file,
        ),
        path.name,
    )


def _pump_events(
    follower: BaseFollower,
    view: PlainView | FullscreenView,
    *,
    thinking: bool,
    stop: threading.Event,
    is_fullscreen: bool,
    label: str,
) -> int:
    # In fullscreen mode, keep thinking items in the model so 't' toggles them live.
    transcript = Transcript(thinking=True if is_fullscreen else thinking)
    view.reset_backlog()
    caught_up = False
    current_file = ""
    exit_code = 0

    try:
        while not stop.is_set():
            try:
                event = follower.events.get(timeout=0.2)
            except queue.Empty:
                continue

            if isinstance(event, FileEvent):
                held = transcript.flush_items()
                if held:
                    view.emit_items(held)
                if current_file and event.name != current_file:
                    view.emit_item(BannerItem(f"── session {event.name} ──", DIM))
                elif not current_file and caught_up:
                    view.emit_item(BannerItem(f"── session {event.name} ──", DIM))
                current_file = event.name
                view.set_status(event.name, ended=False)
            elif isinstance(event, HeaderLineEvent):
                view.emit_direct(PlainLineItem(event.text))
            elif isinstance(event, LineEvent):
                items = transcript.feed_items(event.raw)
                if items:
                    view.emit_items(items)
            elif isinstance(event, SkipEvent):
                view.emit_item(BannerItem(f"(skipped {event.size}-byte line)", DIM))
            elif isinstance(event, CaughtUpEvent):
                caught_up = True
                view.flush_backlog()
            elif isinstance(event, ErrorLineEvent):
                msg = event.raw.decode("utf-8", "replace").strip()
                if msg:
                    view.emit_direct(BannerItem(msg, RED))
            elif isinstance(event, EofEvent):
                held = transcript.flush_items()
                if held:
                    view.emit_items(held)
                view.flush_backlog()
                exit_code = event.returncode
                view.set_status(current_file or label, ended=True)
                break
    finally:
        follower.stop()
    return exit_code


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pi-watch",
        description="Read-only live terminal viewer for Pi coding-agent session .jsonl files.",
    )
    parser.add_argument(
        "path",
        nargs="?",
        help="Path to a .jsonl session file, a sessions directory, or '-' for stdin.",
    )
    parser.add_argument(
        "--thinking",
        action="store_true",
        help="Show model thinking blocks (also toggleable live with 't' in fullscreen).",
    )
    parser.add_argument(
        "--from-start",
        action="store_true",
        help="In plain mode, replay all items instead of only the last 20.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="When watching a directory, replay older *.jsonl files before tailing the newest.",
    )
    parser.add_argument(
        "--no-follow",
        action="store_true",
        help="Stop polling once caught up to the end of the file.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--plain",
        action="store_true",
        help="Append-only stdout mode (default when stdout is not a TTY).",
    )
    mode.add_argument(
        "--fullscreen",
        action="store_true",
        help="Fullscreen interactive TUI mode (default when stdin and stdout are TTYs).",
    )
    parser.add_argument(
        "--no-pinned-prompt",
        action="store_true",
        help="Disable the 1-line pinned latest prompt bar at the top in fullscreen mode.",
    )
    parser.add_argument(
        "--header-file",
        default=None,
        help="Optional text file to display before the session.",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=DEFAULT_POLL,
        help=f"Polling interval in seconds (default: {DEFAULT_POLL}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    target = args.path
    recursive = False
    if target is None:
        if not sys.stdin.isatty():
            target = "-"
        else:
            default_dir = pathlib.Path(
                os.environ.get("PI_SESSIONS_DIR") or (pathlib.Path.home() / ".pi" / "agent" / "sessions")
            )
            if not default_dir.is_dir() or not by_age(str(default_dir), recursive=True):
                print(
                    f"pi-watch: no *.jsonl session files found under {default_dir} "
                    "(pass a file, directory, or '-' for stdin)",
                    file=sys.stderr,
                )
                return 2
            target = str(default_dir)
            recursive = True

    if args.poll <= 0:
        parser.error("--poll must be positive")

    # Fail fast on refused file targets (symlinks, FIFOs, unreadable paths) before entering fullscreen.
    if target != "-" and os.path.lexists(target) and (os.path.islink(target) or not os.path.isdir(target)):
        try:
            fd = open_regular(target)
            os.close(fd)
        except OSError as err:
            print(f"pi-watch: {describe_open_error(target, err)}", file=sys.stderr)
            return 1

    stdout_tty = sys.stdout.isatty()
    stdin_tty = sys.stdin.isatty()
    if args.plain:
        use_fullscreen = False
    elif args.fullscreen:
        has_input_tty = stdin_tty or os.access("/dev/tty", os.R_OK)
        use_fullscreen = stdout_tty and has_input_tty
    else:
        use_fullscreen = stdout_tty and stdin_tty and target != "-"

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    follower, label = _make_follower(
        target,
        poll=args.poll,
        all_files=args.all,
        follow=not args.no_follow,
        recursive=recursive,
        header_file=args.header_file,
    )
    follower.start()
    stop = threading.Event()

    if use_fullscreen:
        view = FullscreenView(
            show_thinking=args.thinking,
            pinned_prompt=not args.no_pinned_prompt,
            status_text=label,
        )
        worker = threading.Thread(
            target=_pump_events,
            args=(follower, view),
            kwargs={
                "thinking": args.thinking,
                "stop": stop,
                "is_fullscreen": True,
                "label": label,
            },
            daemon=True,
        )
        worker.start()
        try:
            code = view.run(stop=stop)
        finally:
            stop.set()
            follower.stop()
            worker.join(timeout=2.0)
        return code

    # Plain append-only mode
    signal.signal(signal.SIGINT, signal.default_int_handler)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))

    plain_view = PlainView(
        lambda text: print(text, flush=True),
        from_start=args.from_start,
    )
    try:
        return _pump_events(
            follower,
            plain_view,
            thinking=args.thinking,
            stop=stop,
            is_fullscreen=False,
            label=label,
        )
    except KeyboardInterrupt:
        stop.set()
        follower.stop()
        return 130
    except BrokenPipeError:
        stop.set()
        follower.stop()
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


if __name__ == "__main__":
    sys.exit(main())
