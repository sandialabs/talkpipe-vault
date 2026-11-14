"""
CLI entry point for running the web interface.
"""

import argparse
import sys
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from talkpipe.util.config import configure_logger

from talkpipe_vault import memtune
from talkpipe_vault.apps import access_control, user_settings
from talkpipe_vault.apps.folders import is_documents_folder, startup_folders
from talkpipe_vault.apps.query import _port_in_use, _running_instance_url, run_app
from talkpipe_vault.pipelines import folder_index
from talkpipe_vault.pipelines.config import ensure_supported_vault_layout

configure_logger("root:ERROR")

DEFAULT_PORT = 8002
PORT_SEARCH_RANGE = 20
"""How many ports above the default to try when the default is taken."""


def _choose_port(host: str, requested: int | None) -> int:
    """The port to bind: the requested one, or the default with fallback.

    An explicit ``--port`` is honoured or fails loudly. With no explicit
    port, the default is used when free; when another program holds it,
    the next free port in a small range above it is used and announced, so
    a launch from a desktop entry still comes up instead of dying with a bind
    error.
    """
    if requested is not None:
        if _port_in_use(host, requested):
            print(
                f"Error: cannot bind to {host}:{requested} — the address is "
                "already in use.\nStop the other process using the port, "
                "or start with --port <other-port>.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        return requested
    if not _port_in_use(host, DEFAULT_PORT):
        return DEFAULT_PORT
    for candidate in range(DEFAULT_PORT + 1, DEFAULT_PORT + 1 + PORT_SEARCH_RANGE):
        if not _port_in_use(host, candidate):
            print(
                f"Port {DEFAULT_PORT} is in use by another program; "
                f"using port {candidate} instead."
            )
            return candidate
    print(
        f"Error: ports {DEFAULT_PORT}-{DEFAULT_PORT + PORT_SEARCH_RANGE} are all "
        f"in use on {host}. Start with --port <other-port>.",
        file=sys.stderr,
    )
    raise SystemExit(1)


def _add_folder_to_running(url: str, folder: str) -> str:
    """Ask the instance at *url* to search *folder*; return what it said.

    Posts the same form the Vaults & Documents page posts and reads the
    message the page would show from the redirect it answers with.
    """
    data = urllib.parse.urlencode({"folder_path": folder}).encode()
    try:
        with urllib.request.urlopen(  # nosec B310 - http URL to a local port
            urllib.request.Request(url + "folders/add", data=data, method="POST"),
            timeout=60,
        ) as response:
            final_url = response.geturl()
    except (OSError, ValueError) as exc:
        return (
            f"Could not add {folder} to the running instance ({exc}); add it on "
            "its Vaults & Documents page."
        )
    query = urllib.parse.parse_qs(urllib.parse.urlparse(final_url).query)
    said = (query.get("error") or query.get("message") or [""])[0]
    return said or f"Added {folder}."


def _most_recent_usable_vault() -> str:
    """Return the most recently opened vault that is still usable.

    Walks the recent-vault list recorded by the web interface, skipping entries
    that no longer exist, fall outside the configured vault root, or have an
    unsupported layout. Returns "" when none qualify.
    """
    for candidate in user_settings.get_recent_vaults():
        path = Path(candidate).expanduser()
        if not path.is_dir():
            continue
        if not access_control.vault_path_allowed(str(path)):
            continue
        try:
            ensure_supported_vault_layout(str(path))
        except ValueError:
            continue
        return str(path)
    return ""


def main() -> None:
    """CLI entry point for running the web interface only."""
    parser = argparse.ArgumentParser(
        prog="vault-server",
        description="Run the TalkPipe Vault web interface for searching and chat",
    )
    parser.add_argument(
        "vault_path",
        nargs="?",
        default="",
        help=(
            "A folder of documents to search (indexed in the background, its "
            "index kept in a .tpvault subfolder), or a vault: a LanceDB "
            "directory (same semantics as makevectordatabase --path). When "
            "omitted, choose folders or a vault in the web interface."
        ),
    )
    parser.add_argument(
        "--dir",
        action="append",
        default=[],
        metavar="FOLDER",
        help=(
            "A folder of documents to search; repeat to search several. Each "
            "is indexed in the background and kept up to date."
        ),
    )
    parser.add_argument(
        "--as-vault",
        action="store_true",
        help=(
            "Open vault_path as a vault even when it is a folder of documents "
            "(the behavior before folder mode)."
        ),
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host to bind web interface to (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            f"Port to listen on (default: {DEFAULT_PORT}). Without this option, "
            "the next free port above the default is used when another "
            "program holds it."
        ),
    )
    parser.add_argument(
        "--show-source-paths",
        action="store_true",
        help=(
            "Show source file paths in search results and enable HTTP links to "
            "those files. Hidden by default."
        ),
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the app in a web browser on startup.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help=(
            "Reopen what the web interface last had open: its folders, or "
            "the most recently used vault. Falls back to vault_path — or the "
            "Vaults & Documents page — when nothing is usable. Without a "
            "path, the last session's folders reopen even without --resume."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help=(
            "Show indexing progress on the console: -v prints a dot per "
            "chunk read, -vv also prints each file's path. Nothing is "
            "printed by default."
        ),
    )

    args = parser.parse_args()
    folder_index.console_verbosity = args.verbose

    # A second launch (a launcher clicked again, say) should not
    # fail: if this application already serves the port, just open it.
    running = _running_instance_url(
        args.host, args.port if args.port is not None else DEFAULT_PORT
    )
    if running:
        print(f"TalkPipe Vault is already running at {running}")
        # Folders given on this command line are handed to that instance;
        # a named vault is not, since the two modes do not open together.
        folders = [str(Path(p).expanduser()) for p in args.dir]
        if (
            args.vault_path
            and not args.as_vault
            and is_documents_folder(args.vault_path)
        ):
            folders.insert(0, str(Path(args.vault_path).expanduser()))
        elif args.vault_path:
            print(
                f"{args.vault_path} was not opened: open the vault on its "
                "Vaults & Documents page."
            )
        for folder in folders:
            print(_add_folder_to_running(running, folder))
        if not args.no_browser:
            print("Opening it in your web browser...")
            webbrowser.open(running)
        return
    port = _choose_port(args.host, args.port)

    # A path fence naming a missing folder fails here, before the banner
    # promises a running server (run_app checks again for other callers).
    problems = access_control.startup_errors()
    if problems:
        print(f"Error: {' '.join(problems)}", file=sys.stderr)
        sys.exit(1)

    # Before any worker threads exist: keep LanceDB ingestion memory flat
    # (see talkpipe_vault.memtune).
    memtune.limit_malloc_arenas()

    vault_path = ""
    args.vault_path, folders, resumed, error = startup_folders(
        args.vault_path, args.dir, resume=args.resume, as_vault=args.as_vault
    )
    if error:
        parser.error(error)
    if not folders and args.resume:
        # --resume also falls back to the most recently used vault.
        vault_path = _most_recent_usable_vault()
        resumed = bool(vault_path)
    new_vault = False
    if not vault_path and not folders and args.vault_path:
        vault_path = str(Path(args.vault_path).expanduser())
        new_vault = not Path(vault_path).exists()
        try:
            Path(vault_path).mkdir(parents=True, exist_ok=True)
            ensure_supported_vault_layout(vault_path)
        except (OSError, ValueError) as exc:
            print(f"Error opening vault at {vault_path}: {exc}", file=sys.stderr)
            sys.exit(1)

    # A folder that cannot be searched is reported here, before the banner
    # promises a running server, and left out of what the app opens.
    usable = []
    for folder in folders:
        if Path(folder).is_dir():
            usable.append(folder)
        else:
            what = "is not a folder" if Path(folder).exists() else "does not exist"
            print(f"Warning: {folder} {what}.", file=sys.stderr)
    folders = usable
    if not folders and not vault_path:
        resumed = False

    print("=" * 60)
    print("Starting TalkPipe Vault")
    print("=" * 60)
    if folders:
        suffix = " (last session)" if resumed else ""
        print(f"Folders: {', '.join(folders)}{suffix}")
        print("Indexed in the background; ask questions right away.")
    elif resumed:
        print(f"Vault storage: {vault_path} (most recently used)")
    elif new_vault:
        print(f"Vault storage: {vault_path} (a new, empty named vault:")
        print("that folder did not exist). To search a folder of documents")
        print("instead, check the path.")
    elif vault_path:
        print(f"Vault storage: {vault_path}")
    else:
        print("Folders: none yet — add the folders to search in the web")
        print("interface after it starts (or open a named vault there).")
    print(f"Web interface: http://{args.host}:{port}")
    if not args.no_browser:
        print(
            "Opening in your web browser (if nothing opens, visit the address above)..."
        )
    print()

    # Start the web application (this will block). Flush so the banner shows
    # at once when stdout is a file or a service log, not a terminal.
    print("Starting web interface...", flush=True)
    try:
        run_app(
            vault_path=vault_path,
            host=args.host,
            port=port,
            show_source_paths=args.show_source_paths,
            open_browser=not args.no_browser,
            folders=folders,
        )
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as e:
        print(f"Error starting web interface: {e}", file=sys.stderr)
        sys.exit(1)
