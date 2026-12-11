import argparse
import json
import logging
import os
import signal
import sys
import termios
import time
import tty
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event

from common import Busy, ConfigError, Failure, Interrupted, video_id
from config import Config, local_data, private
from delivery import sync_dir
from runtime import BudgetSpent, Runtime
from service import cycle, discover, terminal, worker_lock
from source import snapshot_rows
from state import State

LOG = logging.getLogger(__name__)


def cli(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Watch YouTube Music and hand off authorized audio.")
    commands = parser.add_subparsers(dest="command")
    for name, help_text in {
        "run": "poll until stopped (default)", "sync": "run one poll and delivery cycle",
        "init": "initialize new playlists without downloading", "auth": "configure browser authentication",
        "test-auth": "check local dependencies and read one private Liked Music row",
        "status": "show read-only state", "dry-run": "discover without persisting or acquiring",
        "backfill-liked": "queue up to 100 recent Liked Music baseline entries",
    }.items():
        command = commands.add_parser(name, help=help_text)
        if name == "init":
            command.add_argument(
                "--allow-short-liked-baseline", action="store_true",
                help="explicitly accept a Liked Music count shortfall after all cursor pages are read",
            )
            command.add_argument("--backfill", action="store_true", help="queue new playlists even with SKIP_BACKFILL=true")
    approve = commands.add_parser("approve-video", help="queue specific blocked videos for original audio")
    approve.add_argument("video_ids", metavar="VIDEO_ID", nargs="+")
    skip = commands.add_parser("skip-video", help="skip specific catalog blocks while retaining their history")
    skip.add_argument("video_ids", metavar="VIDEO_ID", nargs="+")
    reconcile = commands.add_parser("reconcile", help="resolve a retrying or blocked entry")
    reconcile.add_argument("delivery_id")
    action = reconcile.add_mutually_exclusive_group(required=True)
    action.add_argument("--mark-delivered", action="store_true")
    action.add_argument("--retry", action="store_true")
    arguments = parser.parse_args(argv)
    if arguments.command in {"approve-video", "skip-video"} and not all(map(video_id, arguments.video_ids)):
        parser.error("invalid video ID")
    if arguments.command == "reconcile" and not video_id(arguments.delivery_id):
        parser.error("invalid delivery ID")
    return arguments


def read_browser_paste(fd: int) -> tuple[str, bool]:
    start, end = b"\x1b[200~", b"\x1b[201~"
    data = bytearray()
    bracketed = False
    while True:
        character = os.read(fd, 1)
        if character in (b"", b"\x04"):
            raise Interrupted
        data.extend(character)
        if not bracketed and data == start:
            data.clear()
            bracketed = True
        elif bracketed and data.endswith(end):
            return data[:-len(end)].decode().strip(), True
        elif not bracketed and data.endswith(b"\n\n"):
            return data.decode().strip(), False
        if len(data) > 64 * 1024:
            raise Failure("browser_header_paste_too_large")


def setup_auth(config: Config) -> None:
    import ytmusicapi

    if not sys.stdin.isatty():
        raise ConfigError("auth requires an interactive terminal")
    if config.auth_file.exists():
        private(config.auth_file)
    if not config.auth_file.parent.is_dir():
        raise ConfigError("provision the credential parent directory")
    fd = sys.stdin.fileno()
    attrs = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd, termios.TCSAFLUSH)
        print("\x1b[?2004h", end="")
        print(
            "Copy Request Headers from a signed-in YouTube Music request.\n"
            "1. Open music.youtube.com, then open DevTools > Network and filter for browse.\n"
            "2. Click Library or reload. Select a 200 POST to music.youtube.com named browse.\n"
            "3. Firefox: right-click the request and choose Copy > Copy Request Headers.\n"
            "   Chrome/Edge: open Headers > Request Headers > view source and copy that block.\n"
            "4. Paste here. The terminal hides the values and reports which required headers it finds.\n"
            "   If the receipt does not appear, press Enter on a blank line. Ctrl+C cancels.",
            flush=True,
        )
        raw_headers, confirm = read_browser_paste(fd)
        fields = {name.lower().strip() for line in raw_headers.splitlines()
                  if (name := line.partition(":")[0]) and ":" in line}
        required = ("authorization", "cookie", "x-goog-authuser")
        missing = [name for name in required if name not in fields]
        if not fields.intersection({"origin", "x-origin"}):
            missing.append("origin or x-origin")
        if missing:
            print(f"Paste received. Missing required headers: {', '.join(missing)}.")
            raise Failure("browser_headers_incomplete")
        headers = json.loads(ytmusicapi.setup(headers_raw=raw_headers))
        normalized = {key.lower(): value for key, value in headers.items()}
        if (not normalized.get("authorization", "").startswith("SAPISIDHASH ")
                or "__Secure-3PAPISID=" not in normalized.get("cookie", "")):
            print("Paste received. The authorization or cookie value does not match a signed-in request.")
            raise Failure("browser_headers_incomplete")
        print("Paste received. Found authorization, cookie, x-goog-authuser, and origin.", flush=True)
        if confirm:
            print("Press Enter to save, or Ctrl+C to cancel.", flush=True)
            while (character := os.read(fd, 1)) != b"\n":
                if character in (b"", b"\x04"):
                    raise Interrupted
    except (Failure, Interrupted):
        raise
    except Exception:
        raise Failure("browser_header_setup_failed") from None
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, attrs)
        print("\x1b[?2004l", end="", flush=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=config.auth_file.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(headers, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, config.auth_file)
            sync_dir(config.auth_file.parent)
        finally:
            temporary.unlink(missing_ok=True)
    print("Browser credential file saved.")


def sync(config: Config, runtime: Runtime, stop: Event) -> int:
    with worker_lock(config):
        started = time.monotonic()
        try:
            state = State(config.data, config.include_video_types)
        except (OSError, ConfigError, Failure) as error:
            sent = terminal(config, runtime, False, "state_unavailable", started, started + config.budget)
            LOG.error("cycle=DOWN push=%s reason=%s", sent,
                      error.code if isinstance(error, Failure) else "state_unavailable")
            return 1
        return cycle(config, state, runtime, stop)


def dispatch(args: argparse.Namespace, config: Config, runtime: Runtime, stop: Event) -> int:
    action = args.command or "run"
    deadline = time.monotonic() + config.budget
    if action == "test-auth":
        runtime.preflight(deadline)
        snapshot_rows(runtime.snapshot("LM", 1, deadline), 1)
        print("Local dependencies and private playlist access passed. Media auth was not tested.")
        return 0
    if action in {"status", "dry-run"}:
        state = State(config.data, config.include_video_types)
        if action == "status":
            print(json.dumps(state.summary(config.playlists), indent=2))
            return 0
        success, _ = discover(config, state, runtime, deadline, stop, dry=True)
        return 0 if success else 1
    if action == "run":
        while not stop.is_set():
            try:
                sync(config, runtime, stop)
            except Busy:
                LOG.info("worker_busy")
            except OSError:
                LOG.error("state_or_lock_unavailable")
            stop.wait(config.poll)
        return 0
    if action == "sync":
        return sync(config, runtime, stop)
    with worker_lock(config):
        if action == "auth":
            setup_auth(config)
            return 0
        state = State(config.data, config.include_video_types)
        if action == "init":
            success, _ = discover(config, state, runtime, deadline, stop, initialize=True,
                                  allow_short_liked=args.allow_short_liked_baseline, initialize_backfill=args.backfill)
            return 0 if success else 1
        if action == "backfill-liked":
            if "LM" not in config.playlists or not state.initialized("LM"):
                raise Failure("liked_baseline_required")
            # Read beyond the first window so repeats and newly liked IDs
            # don't displace baseline entries from the requested batch.
            rows, _ = snapshot_rows(runtime.snapshot("LM", 200, deadline), 200)
            selected, queued = state.backfill_liked(rows, 100)
            print(json.dumps({"selected": selected, "queued": queued, "already_tracked": selected - queued}))
            return 0
        if action == "approve-video":
            print(json.dumps({"approved_and_queued": state.review(args.video_ids, approve=True)}))
            return 0
        if action == "skip-video":
            print(json.dumps({"skipped": state.review(args.video_ids, approve=False)}))
            return 0
        if action == "reconcile":
            state.reconcile(args.delivery_id, mark=args.mark_delivered)
            LOG.info("delivery=%s operator_action=%s", args.delivery_id,
                     "mark_delivered" if args.mark_delivered else "retry")
            return 0
    raise Failure("unknown_command")


def main(argv: list[str] | None = None) -> int:
    args = cli(argv)
    os.umask(0o077)
    try:
        config = Config.load()
        logging.basicConfig(level=config.log_level, format="%(asctime)s %(levelname)s %(message)s")
        logging.Formatter.converter = time.gmtime
        if os.geteuid() == 0 or os.getegid() == 0:
            raise ConfigError("run the service with a non-root UID and GID")
        private(config.data, directory=True)
        local_data(config.data)
        stop = Event()

        def request_stop(*_: object) -> None:
            stop.set()

        if args.command == "auth":
            signal.signal(signal.SIGTERM, signal.default_int_handler)
        else:
            signal.signal(signal.SIGTERM, request_stop)
            signal.signal(signal.SIGINT, request_stop)
        media_limit = config.budget if config.transcode_codec != "none" else 105
        return dispatch(args, config, Runtime(stop, media_limit=media_limit), stop)
    except ConfigError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    except Busy:
        LOG.error("worker_busy")
        return 3
    except Failure as error:
        LOG.error("reason=%s", error.code)
    except (BudgetSpent, Interrupted, KeyboardInterrupt):
        LOG.error("interrupted_or_cycle_budget")
    except OSError:
        LOG.error("state_or_local_io_error")
    return 1


if __name__ == "__main__":
    sys.exit(main())
