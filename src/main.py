import argparse
import json
import logging
import os
import signal
import sqlite3
import sys
import termios
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event

from common import Busy, ConfigError, Failure, Interrupted, video_id
from config import Config, local_data, private
from delivery import Delivery, sync_dir, validate_output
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
        "init": "baseline new playlists", "auth": "configure browser authentication",
        "test-auth": "check local dependencies and read one private Liked Music row",
        "status": "show read-only state", "dry-run": "discover without persisting or acquiring",
    }.items():
        commands.add_parser(name, help=help_text)
    reconcile = commands.add_parser("reconcile", help="explicitly resolve a blocked or uncertain delivery")
    reconcile.add_argument("delivery_id")
    action = reconcile.add_mutually_exclusive_group(required=True)
    action.add_argument("--mark-delivered", action="store_true")
    action.add_argument("--retry", action="store_true")
    arguments = parser.parse_args(argv)
    if arguments.command == "reconcile" and not video_id(arguments.delivery_id):
        parser.error("invalid delivery ID")
    return arguments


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
    silent = termios.tcgetattr(fd)
    silent[3] &= ~termios.ECHO
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, silent)
        headers = json.loads(ytmusicapi.setup())
    except Exception:
        raise Failure("browser_header_setup_failed") from None
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    normalized = {key.lower(): value for key, value in headers.items()}
    if (not normalized.get("authorization", "").startswith("SAPISIDHASH ")
            or "__Secure-3PAPISID=" not in normalized.get("cookie", "")):
        raise Failure("browser_headers_incomplete")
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
            state = State(config.database)
        except (OSError, sqlite3.Error, Failure):
            sent = terminal(config, runtime, False, "state_unavailable", started, started + config.budget)
            LOG.error("cycle=DOWN push=%s reason=state_unavailable", sent)
            return 1
        with state:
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
        with State(config.database, readonly=True) as state:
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
            except (OSError, sqlite3.Error):
                LOG.error("state_or_lock_unavailable")
            stop.wait(config.poll)
        return 0
    if action == "sync":
        return sync(config, runtime, stop)
    with worker_lock(config):
        if action == "auth":
            setup_auth(config)
            return 0
        with State(config.database) as state:
            if action == "init":
                success, _ = discover(config, state, runtime, deadline, stop, initialize=True)
                return 0 if success else 1
            if action == "reconcile":
                if args.retry:
                    validate_output(config)
                Delivery(config, state).reconcile(args.delivery_id, mark=args.mark_delivered)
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
        return dispatch(args, config, Runtime(stop), stop)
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
    except (OSError, sqlite3.Error):
        LOG.error("state_or_local_io_error")
    return 1


if __name__ == "__main__":
    sys.exit(main())
