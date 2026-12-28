"""The ``dcache-sync`` command.

    dcache-sync init   ~/dCache /pnfs/example.org/data/users/homer/sync --tokenclient surf
    dcache-sync status ~/dCache       # what would happen (dry run)
    dcache-sync sync   ~/dCache       # one sync round
    dcache-sync watch  ~/dCache       # keep syncing
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

from dcache_sync import setup
from dcache_sync.config import Config
from dcache_sync.errors import Kind, classify
from dcache_sync.lock import AlreadyRunning, FolderLock
from dcache_sync.planner import Plan
from dcache_sync.progress import format_size
from dcache_sync.version import ShowVersion, details

logger = logging.getLogger("dcache_sync")


SAVED = "What was finished is saved; run it again to continue."


def find_root(start: str) -> Path:
    """The dcache-sync folder containing ``start`` (so it also works from a subfolder)."""
    p = Path(start).expanduser().resolve()
    for candidate in (p, *p.parents):
        if Config.path_for(candidate).is_file():
            return candidate
    raise SystemExit(
        f"'{start}' is not inside a dcache-sync folder. Set one up with:\n"
        "    dcache-sync init <local folder> <dCache folder>"
    )


def connect(config: Config):
    from ada import AdaClient
    from ada.auth import TokenFileAuth, TokenOidcAgentAuth
    from ada.exceptions import AdaTokenExpiredError

    from dcache_sync.agent import AgentToken, find_agent
    from dcache_sync.limiter import Limits
    from dcache_sync.macaroon import TokenFile
    from dcache_sync.remote import AdaRemote

    find_agent()
    if config.tokenclient:
        AgentToken(config.tokenclient)       # renews the token if needed; clearer messages
    try:
        client = AdaClient(**config.ada_kwargs())
    except AdaTokenExpiredError:
        if config.tokenfile:
            TokenFile(config.tokenfile).validate()       # has a clearer message
        raise
    if isinstance(client.auth, TokenFileAuth):
        client.auth = client._api.auth = TokenFile(client.auth.tokenfile)
    elif isinstance(client.auth, TokenOidcAgentAuth):
        client.auth = client._api.auth = AgentToken(client.auth.client)
    return AdaRemote(client, config.remote_root, door=config.webdav_door,
                     trash=config.trash_folder, concurrency=config.api_concurrency,
                     stall_timeout=config.stall_timeout,
                     limits=Limits(config.upload_limit, config.download_limit))


def make_syncer(root: Path):
    from dcache_sync.sync import Syncer

    config = Config.load(root)
    return Syncer(root, config, connect(config))


# ---- commands ----

def cmd_init(args) -> int:
    root = Path(args.local).expanduser().resolve()
    if Config.path_for(root).exists() and not args.force:
        raise SystemExit(
            f"'{root}' is already a dcache-sync folder. Use --force to set it up again.")
    remote_root = "/" + args.remote.strip("/")
    config = Config(
        remote_root=remote_root, api=args.api, tokenfile=args.tokenfile,
        tokenclient=args.tokenclient, netrc=args.netrc,
        webdav_door=args.door, use_events=not args.no_events,
    )
    try:
        username, exists = setup.check_connection(config, connect, args.create)
    except setup.SetupError as exc:
        raise SystemExit(str(exc)) from None
    if not exists:
        raise SystemExit(
            f"dCache folder '{remote_root}' does not exist. Add --create to create it.")
    setup.save(root, config)
    print(f"dcache-sync folder set up: {root}  <->  dCache {remote_root}"
          + (f"  (as {username})" if username else ""))
    print("Next: 'dcache-sync status' to see what the first sync will do, then 'dcache-sync sync'.")
    return 0


def print_skipped(plan: Plan) -> None:
    for skip in plan.skipped:
        print(f"  {'skipped':24} {skip.path}  ({skip.reason})")


def print_recent(plan: Plan) -> None:
    if plan.recent:
        print(f"{len(plan.recent)} file(s) changed just now, maybe they are still being "
              "written. Run it again to sync them.")


def print_plan(plan: Plan, verbose: bool) -> None:
    work = plan.work
    if not work and not plan.skipped and not plan.recent:
        print("Everything is in sync.")
        return
    for action in work:
        print("  " + action.describe())
    print_skipped(plan)
    counts = Counter(a.kind for a in work)
    print(", ".join(f"{n} {k.replace('_', ' ')}" for k, n in counts.items()) or "no changes",
          f"; {len(plan.skipped)} skipped" if plan.skipped else "")
    print_recent(plan)


def print_space(remote) -> None:
    names = {"user": "your quota", "group": "group quota"}
    try:
        space = remote.space()
    except Exception as exc:                 # not what this command is about
        logger.debug("Can't ask how much space there is: %s", exc)
        return
    if space is not None:
        limit = space.tightest
        size = f"about {format_size(limit.available)}" if limit.available else "no space"
        print(f"In dCache: {size} available "
              f"({names.get(limit.kind, limit.kind)}).")


def cmd_status(args) -> int:
    syncer = make_syncer(find_root(args.folder))
    try:
        result = syncer.round(dry_run=True)
        print_plan(result.plan, args.verbose)
        try:
            syncer.check_limits(result.plan)
        except Exception as exc:
            print(f"\nNote: {exc}")
        print_space(syncer.remote)
    finally:
        syncer.close()
    return 0


def cmd_sync(args) -> int:
    from dcache_sync.errors import StorageFull
    from dcache_sync.outage import Outage
    from dcache_sync.sync import MassDeleteError

    root = find_root(args.folder)
    with FolderLock(root):
        syncer = make_syncer(root)
        try:
            outage = Outage(syncer.remote.is_online, max_time=syncer.config.max_outage)
            result = syncer.run_until_done(outage, allow_mass_delete=args.allow_mass_delete)
        except StorageFull as exc:
            print(f"{exc}\n{SAVED}", file=sys.stderr)
            return 2
        except (MassDeleteError, RuntimeError) as exc:
            print(exc, file=sys.stderr)
            return 2
        finally:
            syncer.close()
    rep = result.report
    if args.verbose:
        print_skipped(result.plan)
    print(f"{syncer.changes} change(s) synced"
          + (f", {len(rep.retry)} postponed to the next round" if rep.retry else "")
          + (f", {len(result.plan.skipped)} skipped" if result.plan.skipped else "")
          + (f", {len(rep.errors)} FAILED" if rep.errors else "") + ".")
    print_recent(result.plan)
    for action, msg in rep.errors:
        print(f"  failed: {action.path}: {msg}", file=sys.stderr)
    return 1 if rep.errors else 0


def cmd_trash(args) -> int:
    from dcache_sync import trash

    root = find_root(args.folder)
    config = Config.load(root)
    remote = connect(config)
    try:
        in_dcache, on_computer = trash.look_in_dcache(remote), trash.look_on_computer(root)
        items = in_dcache.items + on_computer.items
        if args.restore:
            chosen = list(dict.fromkeys(
                item for path in args.restore for item in trash.newest(items, path)))
            if not chosen:
                print("Not in the trash. To see what is: dcache-sync trash --list")
                return 1
            results = [trash.restore_on_computer(root, [i for i in chosen if not i.in_dcache]),
                       trash.restore_in_dcache(remote, [i for i in chosen if i.in_dcache])]
            return _print_trash_result("restored", results)
        if args.list:
            for item in sorted(items, key=lambda item: (item.name, item.day)):
                print(f"{item.day}  {format_size(item.size):>10}  "
                      f"{'in dCache' if item.in_dcache else 'locally  '}  {item.name}")
        for name, found in (("In dCache", in_dcache), ("On this computer", on_computer)):
            print(f"{name}: {len(found.items)} file(s), {format_size(found.size)}")
        if config.remote_trash:
            print(f"Your own trash folder '{config.remote_trash}' in dCache is not included.")
        if not args.empty:
            return 0
        return _print_trash_result("deleted", [
            trash.empty_on_computer(root, on_computer), trash.empty_in_dcache(remote, in_dcache)])
    finally:
        remote.close()


def _print_trash_result(what: str, results: list) -> int:
    failed = [r for r in results if r.failed]
    print(f"{sum(r.done for r in results)} file(s) {what}"
          + (f", {sum(r.failed for r in failed)} FAILED: {failed[0].message}" if failed else "."))
    return 1 if failed else 0


def cmd_watch(args) -> int:
    from dcache_sync.watch import Watcher

    root = find_root(args.folder)
    with FolderLock(root):
        syncer = make_syncer(root)
        try:
            Watcher(syncer).run()
        finally:
            syncer.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dcache-sync", description="Two-way sync between a local folder and dCache.")
    parser.add_argument("--version", action=ShowVersion)
    parser.add_argument("-v", "--verbose", action="store_true", help="show each step")
    parser.add_argument("--debug", action="store_true", help="also show HTTP requests")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="connect a local folder to a dCache folder")
    p.add_argument("local", help="local folder (created if missing)")
    p.add_argument("remote", help="dCache folder, e.g. /pnfs/example.org/data/homer/dcache-sync")
    p.add_argument("--api", help="dCache REST API URL (default: from ada.conf)")
    auth = p.add_mutually_exclusive_group()
    auth.add_argument("--tokenfile", help="file with a macaroon or OIDC token")
    auth.add_argument("--tokenclient", help="oidc-agent account (tokens are renewed automatically)")
    auth.add_argument("--netrc", nargs="?", const="", help="netrc file (default ~/.netrc)")
    p.add_argument("--door", help="WebDAV door URL (default: found automatically)")
    p.add_argument("--create", action="store_true", help="create the dCache folder if needed")
    p.add_argument("--no-events", action="store_true", help="poll instead of using dCache events")
    p.add_argument("--force", action="store_true", help="overwrite an existing setup")
    p.set_defaults(func=cmd_init)

    for name, func, text in (
        ("status", cmd_status, "show what a sync would do, without changing anything"),
        ("sync", cmd_sync, "sync once"),
        ("watch", cmd_watch, "keep syncing as files change"),
        ("trash", cmd_trash, "show what is in the trash, restore files, or empty it"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("folder", nargs="?", default=".", help="dcache-sync folder (default: here)")
        if name == "sync":
            p.add_argument("--allow-mass-delete", action="store_true",
                           help="allow this round to delete more files than the safety limit")
        if name == "trash":
            how = p.add_mutually_exclusive_group()
            how.add_argument("--list", action="store_true", help="show the files")
            how.add_argument("--restore", metavar="PATH", action="append",
                             help="put a file back, or all files of a folder: the last version. "
                             "PATH is as in --list. Can be used more than once")
            how.add_argument("--empty", action="store_true",
                             help="delete it permanently, in dCache and on this computer")
        p.set_defaults(func=func)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    level = logging.DEBUG if args.debug else logging.INFO if args.verbose else logging.WARNING
    if args.command == "watch":
        level = min(level, logging.INFO)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("dcache_sync.progress").setLevel(logging.INFO)  # also without -v
    if not args.debug:
        logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.command in ("sync", "watch"):
        logger.info("Started '%s' with %s.", args.command, details())
    try:
        return args.func(args)
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(f"Interrupted. {SAVED}", file=sys.stderr)
        return 130
    except AlreadyRunning as exc:
        print(exc, file=sys.stderr)
        return 2
    except Exception as exc:
        from dcache_sync.macaroon import LoginProblem

        if classify(exc) is Kind.OFFLINE and not args.debug:
            print(f"dCache is not available: {exc}", file=sys.stderr)
            if args.command == "sync":
                print(SAVED, file=sys.stderr)
            return 2
        if isinstance(exc, LoginProblem):
            print(exc, file=sys.stderr)
            return 2
        if type(exc).__module__.startswith("ada"):
            print(f"dCache/ADA error: {exc}", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())
