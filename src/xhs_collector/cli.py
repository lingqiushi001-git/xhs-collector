import argparse
import json
import os
import re
import sys
import traceback
from contextlib import ExitStack, contextmanager

from . import __version__
from .config import load_config, write_initial_config
from .contract import Code, CollectorError, envelope
from .core.dispatch_service import DispatchService
from .core.output_service import OutputService
from .core.quality_gate import NOTE_ID
from .core.repair_service import RepairService
from .core.report_service import summarize
from .core.sync_service import SyncService
from .platform.browser import detect_browser
from .platform.cdp import validate_uid
from .platform.favorites import browser_session
from .platform.lock import hold_lock, lock_key, profile_lock
from .platform.paths import valid_profile
from .platform.secrets import redact
from .providers.dd import DianDianProvider
from .store import ownership
from .store.db import account, bind_account, database


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CollectorError(Code.CONFIG_INVALID, "INVALID_ARGUMENTS")


def _parser():
    common = Parser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true")
    common.add_argument("--version", action="store_true")
    common.add_argument("--debug", action="store_true")
    common.add_argument("--config")
    common.add_argument("--profile")
    common.add_argument("--output-dir")
    common.add_argument("--timezone")
    common.add_argument("--layout", choices=("standard", "custom"))
    for key in ("video-dir", "image-dir", "ledger-md", "ledger-xlsx"):
        common.add_argument(f"--{key}")
    common.add_argument("--browser-channel", choices=("auto", "edge", "chrome", "chromium"))
    common.add_argument("--browser-executable")
    common.add_argument("--headless", action=argparse.BooleanOptionalAction)

    parser = Parser(prog="xhs-collector", parents=[common])
    verbs = parser.add_subparsers(dest="verb", required=True)
    commands = {}
    for verb in ("doctor", "init", "auth", "sync", "dispatch", "run", "report", "repair"):
        command = verbs.add_parser(verb, parents=[common])
        commands[(verb,)] = command
        if verb == "auth":
            auth = command.add_subparsers(dest="action", required=True)
            commands[(verb, "login")] = auth.add_parser("login", parents=[common])
            status = auth.add_parser("status", parents=[common])
            status.add_argument("--verify", action="store_true")
            commands[(verb, "status")] = status
        elif verb == "sync":
            command.add_argument("--mode", choices=("incremental", "full"))
            command.add_argument("--safety-min-ratio", type=float)
            command.add_argument("--max-pages", type=int)
        elif verb == "report":
            command.add_argument("--run-id", type=_run_id)
        elif verb == "dispatch":
            _dispatch_limits(command)
        elif verb == "run":
            command.add_argument("action", choices=("daily",))
            _dispatch_limits(command)
        elif verb == "repair":
            command.add_argument("--what", choices=("reconcile", "normalize", "summary", "transcript", "meta"),
                                 default="reconcile")
            command.add_argument("--note-id", type=_note_id)
            writing = command.add_mutually_exclusive_group()
            writing.add_argument("--dry-run", dest="apply", action="store_false")
            writing.add_argument("--apply", action="store_true")
            command.set_defaults(apply=False)
    return parser, commands


def _help_target(argv, parser, commands):
    value_options = {
        "--config", "--profile", "--output-dir", "--timezone", "--layout", "--video-dir", "--image-dir",
        "--ledger-md", "--ledger-xlsx", "--browser-channel", "--browser-executable", "--mode",
        "--safety-min-ratio", "--max-pages", "--run-id", "--max-notes", "--max-calls", "--what", "--note-id",
    }
    tokens = []
    args = iter(argv)
    for arg in args:
        if arg in value_options:
            next(args, None)
        elif not arg.startswith("-"):
            tokens.append(arg)
    return commands.get(tuple(tokens[:2])) or commands.get(tuple(tokens[:1])) or parser


def _run_id(value):
    if not re.fullmatch(r"[a-f0-9]{32}", value):
        raise argparse.ArgumentTypeError("invalid run ID")
    return value


def _note_id(value):
    if not NOTE_ID.fullmatch(value):
        raise argparse.ArgumentTypeError("invalid note ID")
    return value


def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def _dispatch_limits(command):
    command.add_argument("--max-notes", type=_positive)
    command.add_argument("--max-calls", type=_positive)


def _doctor_metrics(
    *, valid=False, file_present=False, output_configured=False,
    browser_available=None, private_reachable=False, lock_reachable=False,
    output_exists=False, output_writable=False, conflict=False,
    credential_present=None, video_transcript=None, image_extract=None,
    summary=None, base_url_configured=None, model_configured=None,
):
    return {
        "config": {
            "valid": valid,
            "file_present": file_present,
            "output_configured": output_configured,
        },
        "local": {
            "browser_available": browser_available,
            "private_directory_reachable": private_reachable,
            "lock_driver": "msvcrt" if sys.platform == "win32" else "fcntl",
            "lock_directory_reachable": lock_reachable,
            "output_directory_exists": output_exists,
            "output_directory_writable": output_writable,
            "output_owner_conflict": conflict,
            "credential_variable_present": credential_present,
        },
        "capabilities": {
            "video_transcript": video_transcript,
            "image_extract": image_extract,
            "summary": summary,
        },
        "llm": {
            "base_url_configured": base_url_configured,
            "model_configured": model_configured,
        },
        "remote": "unverified",
    }


def _doctor(config, result):
    values, paths = config.values, config.paths
    parent = next((path for path in (paths.home, *paths.home.parents) if path.exists()), None)
    conflict = config.output_configured and parent is not None and ownership.conflicts(paths, config.layout.root)
    browser = detect_browser(values["browser"])
    private_reachable = parent is not None and parent.is_dir() and os.access(parent, os.R_OK | os.W_OK)
    lock_reachable = (
        os.access(paths.locks, os.R_OK | os.W_OK) and paths.locks.is_dir()
        if parent is not None and paths.locks.exists() else private_reachable
    )
    output_exists = config.output_configured and config.layout.root.is_dir()
    output_writable = output_exists and os.access(config.layout.root, os.W_OK)
    result["metrics"] = _doctor_metrics(
        valid=parent is not None and config.output_configured and not conflict,
        file_present=config.source_exists,
        output_configured=config.output_configured,
        browser_available=browser is not None,
        private_reachable=private_reachable,
        lock_reachable=lock_reachable,
        output_exists=output_exists,
        output_writable=output_writable,
        conflict=conflict,
        credential_present=values["llm"]["api_key_env"] in os.environ,
        video_transcript=values["capabilities"]["video_transcript"],
        image_extract=values["capabilities"]["image_extract"],
        summary=values["capabilities"]["summary"],
        base_url_configured=bool(values["llm"]["base_url"]),
        model_configured=bool(values["llm"]["model"]),
    )
    if parent is None:
        raise CollectorError(Code.CONFIG_INVALID, "PRIVATE_DIRECTORY_UNAVAILABLE")
    if conflict:
        raise ownership.conflict_error()
    if not config.output_configured:
        raise CollectorError(Code.CONFIG_INVALID, "OUTPUT_DIRECTORY_REQUIRED")


def _init(config, result):
    paths = config.paths
    with _owned_database(config):
        for directory in (paths.browser, paths.snapshots, paths.root / "logs"):
            directory.mkdir(parents=True, exist_ok=True)
        created = write_initial_config(config)
    result["metrics"] = {
        "initialized": True,
        "config_created": created,
        "output_configured": config.output_configured,
        "usable": config.output_configured,
    }


def _auth(args, config, result, fetcher_factory):
    paths = config.paths
    verify = args.action == "login" or getattr(args, "verify", False)
    if verify:
        with profile_lock(paths):
            with database(paths.db, readonly=True) as conn:
                current = account(conn, paths.profile)
            if args.action != "login" and not current:
                raise CollectorError(Code.AUTH_REQUIRED, "PROFILE_NOT_BOUND")
            if args.action == "login":
                print("请在专属浏览器窗口内扫码。", file=sys.stderr)
            with fetcher_factory(config.values["browser"], paths.browser, visible=args.action == "login") as fetcher:
                observed = fetcher.identify(timeout=180 if args.action == "login" else 20)
            if current:
                validate_uid(current["uid"], observed)
            with database(paths.db) as conn:
                bind_account(conn, paths.profile, observed)
                current = account(conn, paths.profile)
    else:
        with database(paths.db, readonly=True) as conn:
            current = account(conn, paths.profile)
    result["metrics"] = {
        "bound": bool(current), "last_verified_at": current["verified_at"] if current else None,
        "remote": "verified" if verify else "unverified",
    }
    if not current:
        raise CollectorError(Code.AUTH_REQUIRED, "PROFILE_NOT_BOUND")


def _require_output(config):
    if not config.output_configured:
        raise CollectorError(Code.CONFIG_INVALID, "OUTPUT_DIRECTORY_REQUIRED")


@contextmanager
def _owned_database(config, *, lock_output=False):
    paths = config.paths
    with profile_lock(paths), ExitStack() as stack:
        if config.output_configured:
            with ownership.register(paths, config.layout.root) as changing:
                if lock_output:
                    output_lock = paths.locks / lock_key("output", config.layout.root)
                    stack.enter_context(hold_lock(output_lock))
                conn = stack.enter_context(database(paths.db))
                if changing:
                    OutputService(config, conn).binding()
        else:
            conn = stack.enter_context(database(paths.db))
        yield conn


def _output_database(config):
    _require_output(config)
    return _owned_database(config, lock_output=True)


def _sync(config, result, fetcher_factory, *, max_pages=None):
    paths = config.paths
    with _output_database(config) as conn:
        service = SyncService(config, conn)
        if service.resume():
            result["metrics"]["resumed_publication"] = True
            return
        if not account(conn, paths.profile):
            raise CollectorError(Code.AUTH_REQUIRED, "PROFILE_NOT_BOUND")
        with fetcher_factory(config.values["browser"], paths.browser) as fetcher:
            service.sync(fetcher, result["run_id"], result["metrics"], max_pages=max_pages)


def _extractor(config, conn, stack, fetcher_factory, dian_factory, *, session=None):
    current = account(conn, config.paths.profile)
    if not current:
        raise CollectorError(Code.AUTH_REQUIRED, "PROFILE_NOT_BOUND")
    if session is None:
        session = stack.enter_context(fetcher_factory(config.values["browser"], config.paths.browser))
        validate_uid(current["uid"], session.identify())
    return dian_factory(config.values, session.client, session.origin)


def _dispatch(args, config, result, fetcher_factory, dian_factory, summary_provider):
    with _output_database(config) as conn, ExitStack() as stack:
        service = DispatchService(
            config, conn, summary_provider=summary_provider,
            extraction_factory=lambda: _extractor(config, conn, stack, fetcher_factory, dian_factory),
        )
        service.run(result["run_id"], result["metrics"], max_notes=args.max_notes, max_calls=args.max_calls)


def _daily(args, config, result, fetcher_factory, dian_factory, summary_provider):
    metrics, stages = result["metrics"], result["stages"]
    stage = "sync"
    try:
        with _output_database(config) as conn, ExitStack() as stack:
            sync = SyncService(config, conn)
            metrics["sync"] = {}
            if sync.resume():
                metrics["sync"]["resumed_publication"] = True
            if not account(conn, config.paths.profile):
                raise CollectorError(Code.AUTH_REQUIRED, "PROFILE_NOT_BOUND")
            session = stack.enter_context(fetcher_factory(config.values["browser"], config.paths.browser))
            sync.sync(session, result["run_id"], metrics["sync"])
            stages["sync"] = "OK"
            stage = "dispatch"
            metrics["dispatch"] = {}
            dispatch = DispatchService(
                config, conn, summary_provider=summary_provider,
                extraction_factory=lambda: _extractor(
                    config, conn, stack, fetcher_factory, dian_factory, session=session,
                ),
            )
            dispatch.run(result["run_id"], metrics["dispatch"], max_notes=args.max_notes, max_calls=args.max_calls)
            stages["dispatch"] = "OK"
    except CollectorError as error:
        stages[stage] = error.code.name
        raise
    except KeyboardInterrupt:
        stages[stage] = Code.PARTIAL_SUCCESS.name
        raise
    except OSError:
        stages[stage] = Code.PERSIST_FAILED.name
        raise
    except Exception:
        stages[stage] = Code.PROVIDER_ERROR.name
        raise


def _repair(args, config, result, fetcher_factory, dian_factory, summary_provider):
    _require_output(config)
    if not args.apply:
        if ownership.conflicts(config.paths, config.layout.root):
            raise ownership.conflict_error()
        with database(config.paths.db, readonly=True) as conn:
            RepairService(config, conn).run(args.what, result["run_id"], result["metrics"], note_id=args.note_id)
        return
    with _output_database(config) as conn, ExitStack() as stack:
        repair = RepairService(
            config, conn, summary_provider=summary_provider,
            extraction_factory=lambda: _extractor(config, conn, stack, fetcher_factory, dian_factory),
        )
        repair.run(args.what, result["run_id"], result["metrics"], apply=True, note_id=args.note_id)


def _emit(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")))
    else:
        print(f"{result['code']} ({result['exit_code']})")
        if result["stop_reason"]:
            print(result["stop_reason"])
        if result["metrics"]:
            print(json.dumps(result["metrics"], ensure_ascii=True, indent=2))


def main(argv=None, *, fetcher_factory=browser_session, dian_factory=DianDianProvider, summary_provider=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    as_json = any(arg == "--json" or arg.startswith("--json=") for arg in argv)
    debug = ("--debug" in argv) or (os.environ.get("XHS_DEBUG", "").strip().lower() in ("1", "true", "yes", "on"))
    result = envelope()
    verb = None
    config = None
    try:
        parser, commands = _parser()
        if any(arg.startswith("--json=") for arg in argv):
            parser.error("--json does not take a value")
        if "--version" in argv:
            if as_json:
                result["metrics"]["version"] = __version__
                _emit(result, True)
            else:
                print(f"xhs-collector {__version__}")
            return 0
        if as_json and any(arg in ("-h", "--help") for arg in argv):
            result["metrics"]["help"] = _help_target(argv, parser, commands).format_help()
            _emit(result, True)
            return 0
        args = parser.parse_args(argv)
        verb = args.verb
        selection = getattr(args, "profile", None) or os.environ.get("XHS_PROFILE")
        if valid_profile(selection):
            result["profile"] = redact(selection)
        config = load_config(args)
        result["profile"] = redact(config.paths.profile)
        if verb == "doctor":
            _doctor(config, result)
        elif verb == "init":
            _init(config, result)
        elif verb == "auth":
            _auth(args, config, result, fetcher_factory)
        elif verb == "sync":
            _sync(config, result, fetcher_factory, max_pages=args.max_pages)
        elif verb == "dispatch":
            _dispatch(args, config, result, fetcher_factory, dian_factory, summary_provider)
        elif verb == "run":
            _daily(args, config, result, fetcher_factory, dian_factory, summary_provider)
        elif verb == "repair":
            _repair(args, config, result, fetcher_factory, dian_factory, summary_provider)
        elif verb == "report":
            with database(config.paths.db, readonly=True) as conn:
                result["metrics"] = summarize(
                    conn, config.paths.profile, args.run_id,
                    timezone_name=config.values["runtime"]["timezone"],
                    daily_cap=config.values["dispatch"]["daily_call_cap"],
                )
    except CollectorError as error:
        result.update(exit_code=int(error.code), code=error.code.name, stop_reason=error.reason, retry_at=error.retry_at)
        if verb == "doctor" and not result["metrics"]:
            result["metrics"] = _doctor_metrics()
    except OSError:
        result.update(exit_code=int(Code.PERSIST_FAILED), code=Code.PERSIST_FAILED.name,
                      stop_reason="FILESYSTEM_OPERATION_FAILED")
    except KeyboardInterrupt:
        result.update(exit_code=int(Code.PARTIAL_SUCCESS), code=Code.PARTIAL_SUCCESS.name,
                      stop_reason="INTERRUPTED")
    except Exception:
        result.update(exit_code=int(Code.PROVIDER_ERROR), code=Code.PROVIDER_ERROR.name,
                      stop_reason="UNEXPECTED_OPERATION_FAILURE")
        if debug:
            detail = traceback.format_exc()
            credential_var = (
                config.values["llm"]["api_key_env"] if config is not None
                else os.environ.get("XHS_LLM_API_KEY_ENV", "XHS_LLM_API_KEY")
            )
            private_values = (
                os.environ.get(credential_var), os.environ.get("XHS_HOME"),
                str(config.paths.home) if config is not None else None,
            )
            for value in private_values:
                if value:
                    detail = detail.replace(value, "[已隐去]")
            print(redact(detail).rstrip(), file=sys.stderr)
    if verb == "sync":
        result["stages"]["sync"] = result["code"]
    if verb == "dispatch":
        result["stages"]["dispatch"] = result["code"]
    _emit(result, as_json)
    return result["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
