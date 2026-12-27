"""Command implementations for vimbrowser-cli."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from urllib.parse import urlsplit

from src import ipc

PROG = "vimbrowser-cli"
UPLOAD_PAYLOAD_VERSION = 1
MAX_UPLOAD_FILES = 32
MAX_UPLOAD_SELECTOR_BYTES = 4096
MAX_UPLOAD_PATH_BYTES = 4096
MAX_UPLOAD_PAYLOAD_BYTES = 256 * 1024
MAX_HANDLE_BYTES = 128
MAX_JS_BYTES = 1024 * 1024
MAX_NETWORK_EXECUTE_PAYLOAD_BYTES = 700 * 1024


def _timeout(value: str) -> float:
    seconds = float(value)
    if not ipc.valid_timeout(seconds):
        raise argparse.ArgumentTypeError("expected a positive number of seconds within the socket timeout range")
    return seconds


def _parent(default_timeout: float = 10.0) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--socket", default=None,
                   help="IPC socket path (overrides discovery and VIMBROWSER_IPC)")
    p.add_argument("--profile-dir", default=None,
                   help="Profile directory; uses DIR/ipc.sock")
    p.add_argument(
        "--timeout", type=_timeout, default=default_timeout,
        help=f"Total timeout per IPC request in seconds (default: {default_timeout:g})",
    )
    return p


def _send(args, command: str) -> str:
    try:
        return ipc.ensure_ok(ipc.send(
            command,
            socket_override=getattr(args, "socket", None),
            profile_dir=getattr(args, "profile_dir", None),
            timeout=getattr(args, "timeout", 10.0),
        ))
    except ipc.IpcError as exc:
        ipc.die(str(exc))


def _json_response(args, command: str, *, label: str | None = None) -> dict:
    return _decode_object(_send(args, command), label or command.split(" ", 1)[0])


def _decode_object(response: str, label: str, *, note: str = "") -> dict:
    # A partial response can contain page content, tab URLs or image data.
    try:
        value = json.loads(response)
    except (ValueError, RecursionError):
        ipc.die(f"invalid JSON response for {label!r} ({len(response)} characters){note}")
    if not isinstance(value, dict):
        ipc.die(f"unexpected non-object JSON response for {label!r}{note}")
    return value


def _print_json(value, *, pretty: bool = False) -> None:
    if pretty:
        print(json.dumps(value, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def _metadata_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Print JSON (default)")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON")


def _metadata(args, command: str, *, display: bool = True) -> dict:
    payload = _json_response(args, command)
    if payload.get("ok") is False:
        if display:
            _print_json(payload, pretty=args.pretty)
            raise SystemExit(1)
        ipc.die(f"browser reported an error during {command} lookup")
    return payload


def _tabs(args, *, display: bool = False) -> dict:
    payload = _metadata(args, "tabs", display=display)
    rows = payload.get("tabs")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        ipc.die("invalid tabs response: expected an array of tab objects")
    return payload


def _origin(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            return None
        host = parsed.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        port = parsed.port
        suffix = f":{port}" if port and port != {"http": 80, "https": 443}[parsed.scheme] else ""
        return f"{parsed.scheme}://{host}{suffix}"
    except ValueError:
        return None


def _auth_evidence(url: str, expected: str | None) -> dict:
    origin = _origin(url)
    expected_origin = _origin(expected or "")
    host = urlsplit(origin).hostname if origin else None
    known = host in {"login.microsoftonline.com", "login.live.com", "login.microsoft.com",
                     "weblogin.utoronto.ca", "idp.utoronto.ca", "login.utoronto.ca"}
    changed = origin != expected_origin if origin and expected_origin else None
    return {"state": ("authentication_redirect_evidence" if known and changed else
                      "authentication_endpoint_observed" if known else "unknown"),
            "current_origin": origin, "expected_origin": expected_origin,
            "origin_changed": changed, "basis": "URL host only; not session validity or timeout cause"}


def cmd_recover_session(argv: list[str]) -> None:
    from src.session import recover
    p = argparse.ArgumentParser(prog=f"{PROG} recover-session",
        description="Offline exact-ID/context session recovery; writes a NEW candidate file only. Never connects to or changes a live browser.")
    p.add_argument("--snapshot", required=True, help="Saved tabs --json snapshot")
    p.add_argument("--state-source", required=True, help="Existing state file to preserve folders/settings/history")
    p.add_argument("--output", required=True, help="New candidate file; must not exist and must not be the live state")
    p.add_argument("--active-tab-id", type=int)
    args = p.parse_args(argv)
    try:
        _print_json(recover(args.snapshot, args.state_source, args.output, args.active_tab_id))
    except (OSError, ValueError, TypeError) as exc:
        ipc.die(f"offline recovery refused: {exc}")


def cmd_diagnose(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} diagnose", parents=[_parent(2.0)],
        description="Read-only health and exact-tab metadata. Never wakes/focuses tabs or reads page/account content. Each probe has its own total deadline.")
    p.add_argument("tab", type=int, help="Exact stable numeric tab ID")
    p.add_argument("--expected-origin", help="Expected URL/origin for redirect evidence (no navigation)")
    p.add_argument("--pretty", action="store_true")
    args = p.parse_args(argv)
    if args.tab <= 0:
        p.error("tab ID must be positive")
    path = str(ipc.socket_path(socket_override=args.socket, profile_dir=args.profile_dir))
    result = {"schema": 1, "historical_timeout_cause": "unknown",
              "mutation_retry": "never infer cancellation from a client timeout",
              "renderer_readiness": "unknown_not_probed"}

    def probe(command, socket_path):
        began = time.monotonic()
        try:
            response = ipc.ensure_ok(ipc.send(command, socket_override=socket_path, timeout=args.timeout))
            value = json.loads(response)
            if not isinstance(value, dict):
                raise ValueError("non-object response")
            return {"responsive": True, "elapsed_ms": round((time.monotonic()-began)*1000), "data": value}
        except ipc.IpcError as exc:
            failed = {"responsive": False, "phase": exc.phase, "outcome": exc.outcome,
                      "received_bytes": exc.received_bytes}
            if command.startswith("diagnose-tab ") and str(exc).startswith("ERR "):
                failed["rejected"] = True
            return failed
        except (ValueError, RecursionError):
            return {"responsive": False, "phase": "protocol", "outcome": "unknown"}

    result["daemon_socket"] = probe("health", path + ".health")
    target = probe(f"diagnose-tab {args.tab}", path)
    # Old browsers explicitly rejecting the read-only command get a read-only
    # fallback. Never retry on timeout, and never fallback from a mutation.
    if target.pop("rejected", False):
        legacy = probe("tabs", path)
        if legacy["responsive"]:
            payload = legacy["data"]
            rows = payload.get("tabs")
            if (payload.get("ok") is not False and "error" not in payload
                    and isinstance(rows, list) and all(isinstance(row, dict) for row in rows)):
                tab = next((row for row in rows if row.get("id") == args.tab), None)
                target = {**legacy, "data": {"tab": tab, "legacy_metadata": True}}
    result["ui_queue"] = {k: v for k, v in target.items() if k != "data"}
    if target["responsive"]:
        data = target["data"]
        tab = data.get("tab") if isinstance(data.get("tab"), dict) else None
        missing = (data.get("exists") is False or
                   ("tab" in data and data["tab"] is None and "error" not in data
                    and (data.get("ok") is True or data.get("legacy_metadata") is True)))
        result["build"] = {k: data.get(k, "unknown") for k in ("shell_build", "control_backend_build")}
        result["target"] = ({k: tab.get(k) for k in
            ("id", "active", "loading", "activity_remaining_ms")} if tab else
            {"id": args.tab, "exists": False if missing else "unknown"})
        result["target"].update({k: data.get(k, "unknown") for k in ("browser_present", "main_frame_valid")})
        # A lazy-restored tab exists even when it has no browser/main frame yet.
        # Only native found-target metadata establishes existence here; legacy
        # partial metadata, error payloads and mismatched IDs remain unknown.
        if tab:
            explicit_absence = data.get("exists") is False or tab.get("exists") is False
            native_found = (
                tab.get("id") == args.tab
                and isinstance(tab.get("id"), int) and not isinstance(tab.get("id"), bool)
                and all(isinstance(data.get(k), bool) for k in ("browser_present", "main_frame_valid"))
                and data.get("ok") is not False and tab.get("ok") is not False
                and "error" not in data and "error" not in tab
                and not explicit_absence
            )
            result["target"]["exists"] = False if explicit_absence else True if native_found else "unknown"
        result["auth"] = _auth_evidence(tab.get("url", "") if tab else "", args.expected_origin)
    else:
        result["target"] = {"id": args.tab, "exists": "unknown"}
        result["auth"] = {"state": "unknown"}
    _print_json(result, pretty=args.pretty)


def _looks_like_tab_spec(value: str) -> bool:
    return value.isdigit() or value in {"@active", "@first", "@last"}


def _resolve_tab(args, spec: str | None) -> str:
    if not spec or spec == "@active":
        tabid = _metadata(args, "status", display=False).get("active_tabid")
        if not tabid:
            ipc.die("no active tab")
        return str(tabid)

    tabs = None
    if spec == "@first":
        tabs = _tabs(args).get("tabs", [])
        if not tabs:
            ipc.die("no tabs")
        return str(tabs[0].get("id"))
    if spec == "@last":
        tabs = _tabs(args).get("tabs", [])
        if not tabs:
            ipc.die("no tabs")
        return str(tabs[-1].get("id"))
    if spec.isdigit():
        return spec
    ipc.die(f"invalid tab spec {spec!r}; use a stable tab ID, @active, @first, or @last", code=2)


def _format_tab_line(tab: dict, active_tabid) -> str:
    prefix = "* " if tab.get("id") == active_tabid else "  "
    tab_no = tab.get("tab", "?")
    tabid = tab.get("id", "?")
    audible = " [audio]" if tab.get("audible") else ""
    loading = " loading" if tab.get("loading") else ""
    title = tab.get("title") or ""
    url = tab.get("url") or ""
    return f"{prefix}{tab_no:>3}  id={tabid:<5} {title}  {url}{audible}{loading}"


def _joined_tail(parts: list[str], what: str, parser: argparse.ArgumentParser) -> str:
    if not parts:
        parser.error(f"missing {what}")
    return " ".join(parts)


def _stdin_payload(parser: argparse.ArgumentParser, what: str,
                   *, one_line: bool = False, max_bytes: int | None = None) -> str:
    data = sys.stdin.buffer.read(-1 if max_bytes is None else max_bytes + 1)
    if max_bytes is not None and len(data) > max_bytes:
        parser.error(f"{what} on stdin exceeds the {max_bytes}-byte limit")
    if not data:
        parser.error(f"{what} is required on stdin")
    try:
        value = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        parser.error(f"{what} on stdin must be valid UTF-8")
    if one_line and ("\n" in value or "\r" in value or "\0" in value):
        parser.error(f"{what} on stdin must be exactly one command line without CR, LF, or NUL")
    return value


def _encoded_javascript(parser: argparse.ArgumentParser) -> str:
    source = _stdin_payload(parser, "JavaScript", max_bytes=MAX_JS_BYTES)
    return base64.b64encode(source.encode("utf-8")).decode("ascii")


def _reject_inline_payload(parser: argparse.ArgumentParser, extras: list[str],
                           what: str) -> None:
    if extras:
        parser.error(f"{what} must be provided via stdin; inline payload is not accepted")


def _upload_error(code: str, message: str, *, exit_code: int = 2,
                  **details) -> None:
    """Print a structured upload error without echoing any local path."""
    error = {"code": code, "message": message}
    error.update(details)
    _print_json({"ok": False, "error": error})
    raise SystemExit(exit_code)


def _parse_upload_target(value: str) -> dict:
    """Return the versioned IPC target object for a CLI target expression."""
    if value == "chooser":
        return {"kind": "chooser"}
    if value.startswith("handle:"):
        handle = value.removeprefix("handle:")
        if not handle.startswith("eh1_") or len(handle.encode("utf-8")) > MAX_HANDLE_BYTES:
            raise ValueError("inspected element handle is malformed")
        return {"kind": "handle", "value": handle}
    if value.startswith("activate:"):
        selector = value.removeprefix("activate:")
        if not selector:
            raise ValueError("activation CSS selector target must not be empty")
        if len(selector.encode("utf-8")) > MAX_UPLOAD_SELECTOR_BYTES:
            raise ValueError("activation CSS selector target is too long")
        return {"kind": "activate", "value": selector}
    if value.startswith("index:"):
        index_text = value.removeprefix("index:")
        if not index_text.isdecimal():
            raise ValueError("index target must be a non-negative decimal integer")
        index = int(index_text)
        if index > 10000:
            raise ValueError("index target exceeds the supported limit")
        return {"kind": "index", "value": index}

    selector = value.removeprefix("css:") if value.startswith("css:") else value
    if not selector:
        raise ValueError("CSS selector target must not be empty")
    if len(selector.encode("utf-8")) > MAX_UPLOAD_SELECTOR_BYTES:
        raise ValueError("CSS selector target is too long")
    return {"kind": "css", "value": selector}


def _validated_upload_paths(values: list[str]) -> list[str]:
    """Validate and canonicalize explicit local upload paths.

    The browser repeats these checks in its own process. Keeping the CLI check
    makes obvious caller mistakes fail before any IPC mutation is attempted.
    """
    if not values:
        raise ValueError("at least one file path is required")
    if len(values) > MAX_UPLOAD_FILES:
        raise ValueError(f"at most {MAX_UPLOAD_FILES} files may be assigned at once")

    paths: list[str] = []
    for index, value in enumerate(values):
        path = Path(value)
        if not path.is_absolute():
            raise ValueError(f"file path {index + 1} must be absolute")
        if len(os.fsencode(value)) > MAX_UPLOAD_PATH_BYTES:
            raise ValueError(f"file path {index + 1} is too long")
        try:
            info = path.stat()
            canonical = path.resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError(f"file path {index + 1} does not exist") from None
        except OSError as exc:
            raise ValueError(
                f"file path {index + 1} could not be inspected: {exc.strerror or 'OS error'}"
            ) from None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"file path {index + 1} is not a regular file")
        if not os.access(canonical, os.R_OK):
            raise ValueError(f"file path {index + 1} is not readable")
        canonical_text = str(canonical)
        if len(os.fsencode(canonical_text)) > MAX_UPLOAD_PATH_BYTES:
            raise ValueError(f"canonical file path {index + 1} is too long")
        paths.append(canonical_text)
    return paths


def _upload_ipc_command(tabid: str, target: dict, paths: list[str]) -> str:
    """Encode a whitespace-safe v1 payload for the stable raw IPC command."""
    payload = json.dumps(
        {"version": UPLOAD_PAYLOAD_VERSION, "target": target, "paths": paths},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    if len(payload) > MAX_UPLOAD_PAYLOAD_BYTES:
        raise ValueError("encoded upload request is too large")
    token = base64.b64encode(payload).decode("ascii")
    return f"upload-file {tabid} {token}"


# ─── State and tabs ─────────────────────────────────────────────


def cmd_protocol(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} protocol", parents=[_parent()],
                                description="Show IPC protocol metadata")
    _metadata_options(p)
    args = p.parse_args(argv)
    _print_json(_metadata(args, "protocol"), pretty=args.pretty)


def cmd_version(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} version", parents=[_parent()],
                                description="Alias for 'protocol'")
    _metadata_options(p)
    args = p.parse_args(argv)
    _print_json(_metadata(args, "version"), pretty=args.pretty)


def cmd_commands(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} commands", parents=[_parent()],
                                description="Show machine-readable IPC command metadata")
    _metadata_options(p)
    args = p.parse_args(argv)
    _print_json(_metadata(args, "commands"), pretty=args.pretty)


def cmd_browser_help(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} browser-help", parents=[_parent()],
                                description="Show vimbrowser's raw IPC help text")
    args = p.parse_args(argv)
    print(_send(args, "help"), end="")


def cmd_status(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} status", parents=[_parent()],
                                description="Show active browser/tab state")
    _metadata_options(p)
    args = p.parse_args(argv)
    _print_json(_metadata(args, "status"), pretty=args.pretty)


def cmd_tabs(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} tabs", parents=[_parent()],
                                description="List tabs in tab-stack order")
    p.add_argument("--json", action="store_true", help="Print raw JSON")
    p.add_argument("--pretty", action="store_true", help="Pretty-print JSON")
    args = p.parse_args(argv)
    payload = _tabs(args, display=args.json or args.pretty)
    if args.json or args.pretty:
        _print_json(payload, pretty=args.pretty)
        return
    rows = payload.get("tabs", [])
    if not rows:
        print("No tabs")
        return
    active = payload.get("active_tabid")
    for tab in rows:
        print(_format_tab_line(tab, active))


def cmd_current_tab(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} current-tab", parents=[_parent()],
                                description="Show the active tab")
    p.add_argument("--id-only", action="store_true", help="Print only the stable tab ID")
    p.add_argument("--json", action="store_true", help="Print active tab JSON")
    args = p.parse_args(argv)
    payload = _tabs(args)
    active = payload.get("active_tabid")
    if args.id_only:
        print(active or "")
        return
    tab = next((t for t in payload.get("tabs", []) if t.get("id") == active), None)
    if not tab:
        ipc.die("active tab not found")
    if args.json:
        _print_json(tab)
    else:
        print(_format_tab_line(tab, active))


def cmd_focus(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} focus", parents=[_parent()],
                                description="Focus a tab; not needed for AI use unless user explicitly asks")
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("--pretty", action="store_true", help="Pretty-print returned status JSON")
    args = p.parse_args(argv)
    response = _send(args, f"tab-focus {_resolve_tab(args, args.tab)}")
    if args.pretty:
        _print_json(json.loads(response), pretty=True)
    else:
        print(response, end="" if response.endswith("\n") else "\n")


def cmd_tab_order(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} tab-order", parents=[_parent()],
                                description="Move a tab to a zero-based tab-stack index")
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("index", help="Target zero-based index; browser clamps the value")
    args = p.parse_args(argv)
    print(_send(args, f"tab-order {_resolve_tab(args, args.tab)} {args.index}"), end="")


# ─── Tab navigation/control ─────────────────────────────────────


def _folder_id(value: str) -> str:
    if (not value.isascii() or not value.isdecimal() or
            len(value) > 20 or int(value) > 2**64 - 1):
        raise argparse.ArgumentTypeError(
            "folder must be an unsigned 64-bit decimal ID (0 means root)")
    return str(int(value))


def _open_folder_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--folder", type=_folder_id, metavar="ID",
        help="Create directly in this existing folder (0=root); put before "
             "positional arguments. Default: inherit browser placement.",
    )


def _open_response(args, command: str) -> None:
    response = _send(args, command)
    note = ". The tab may have opened. Check tabs and do not blindly retry."
    if not response.strip():
        ipc.die("empty response to open" + note)
    if args.brief or response.lstrip().startswith("{"):
        payload = _decode_object(response, "open", note=note)
        if payload.get("ok") is False:
            print(response, end="")
            raise SystemExit(1)
        if args.brief:
            tab = payload.get("tab")
            if (payload.get("ok") is not True or not isinstance(tab, dict)
                    or type(tab.get("id")) is not int or tab["id"] <= 0):
                ipc.die("missing created tab ID in brief response" + note)
    print(response, end="")


def cmd_open(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} open", parents=[_parent()],
                                description="Open a URL/search/local path in a new background tab",
                                epilog="Put options before the target. Only open-context supports --brief.")
    _open_folder_option(p)
    p.add_argument("--brief", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("target", nargs=argparse.REMAINDER,
                   help="URL, search query, or local path")
    args = p.parse_args(argv)
    if args.brief:
        p.error("omit --brief for ordinary tabs. Only open-context --brief CONTEXT URL "
                "supports a brief reply, using a separate named context")
    target = _joined_tail(args.target, "target", p)
    command = "open-background-tab"
    if args.folder is not None:
        command += f"-in-folder {args.folder}"
    _open_response(args, f"{command} {target}")


def cmd_open_context(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} open-context",
        parents=[_parent()],
        description=(
            "Open a URL/search/local path in a background tab using a named "
            "persistent browser context. "
            "Cookies and site storage are isolated from normal tabs and other contexts."
        ),
    )
    _open_folder_option(p)
    p.add_argument("--brief", action="store_true",
                   help="Return only the created tab (requires new browser; no mutation retry/fallback)")
    p.add_argument("context", help="Context name (lowercase letters, numbers, '_', and '-')")
    p.add_argument("target", nargs=argparse.REMAINDER,
                   help="URL, search query, or local path")
    args = p.parse_args(argv)
    target = _joined_tail(args.target, "target", p)
    if args.brief and args.folder is not None:
        p.error("--brief cannot be combined with --folder")
    command = "open-background-context-tab-brief" if args.brief else "open-background-context-tab"
    if args.folder is not None:
        command += f"-in-folder {args.folder}"
    _open_response(args, f"{command} {args.context} {target}")


def cmd_load(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} load", parents=[_parent()],
                                description="Load a URL/search/local path into an existing tab")
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("target", nargs=argparse.REMAINDER,
                   help="URL, search query, or local path")
    args = p.parse_args(argv)
    target = _joined_tail(args.target, "target", p)
    print(_send(args, f"open {_resolve_tab(args, args.tab)} {target}"), end="")


EXPLICIT_TAB_HELP = "Stable tab ID, or @active/@first/@last spelled out (required)"


def _require_tab(parser: argparse.ArgumentParser, tab: str | None) -> str:
    """Mutations and page access never default to whatever tab the user is viewing."""
    if not tab:
        parser.error("an explicit tab is required: a stable tab ID, or @active spelled out")
    return tab


def cmd_close_tab(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} close-tab", parents=[_parent()],
                                description="Close a tab by stable ID")
    p.add_argument("tab", nargs="?", default=None, help=EXPLICIT_TAB_HELP)
    args = p.parse_args(argv)
    tab = _require_tab(p, args.tab)
    print(_send(args, f"tab-close {_resolve_tab(args, tab)}"), end="")


def _optional_tab_command(argv: list[str], *, name: str, ipc_name: str,
                          description: str) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} {name}", parents=[_parent()],
                                description=description)
    p.add_argument("tab", nargs="?", default="@active",
                   help="Stable tab ID, @active, @first, or @last (default: active)")
    args = p.parse_args(argv)
    tab = _resolve_tab(args, args.tab)
    print(_send(args, f"{ipc_name} {tab}"), end="")


def cmd_reload(argv: list[str]) -> None:
    _optional_tab_command(argv, name="reload", ipc_name="reload",
                          description="Reload the active tab or a tab by stable ID")


def cmd_reload_ignore_cache(argv: list[str]) -> None:
    _optional_tab_command(argv, name="reload-ignore-cache", ipc_name="reload-ignore-cache",
                          description="Hard-reload the active tab or a tab by stable ID")


def cmd_back(argv: list[str]) -> None:
    _optional_tab_command(argv, name="back", ipc_name="back",
                          description="Navigate back in the active tab or a tab by stable ID")


def cmd_forward(argv: list[str]) -> None:
    _optional_tab_command(argv, name="forward", ipc_name="forward",
                          description="Navigate forward in the active tab or a tab by stable ID")


def cmd_stop(argv: list[str]) -> None:
    _optional_tab_command(argv, name="stop", ipc_name="stop",
                          description="Stop loading in the active tab or a tab by stable ID")


def cmd_zoom(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} zoom", parents=[_parent()],
                                description="Zoom a tab in/out/reset/to a CEF numeric level")
    p.add_argument("parts", nargs=argparse.REMAINDER,
                   help="[tabid|@active|@first|@last] <in|out|reset|level>")
    args = p.parse_args(argv)
    parts = list(args.parts)
    if not parts:
        p.error("missing zoom action/level")
    tab = "@active"
    if len(parts) >= 2 and _looks_like_tab_spec(parts[0]):
        tab = parts.pop(0)
    value = _joined_tail(parts, "zoom action/level", p)
    print(_send(args, f"zoom {_resolve_tab(args, tab)} {value}"), end="")


def cmd_scroll(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} scroll", parents=[_parent()],
                                description="Scroll the active page by pixels")
    p.add_argument("dy", help="Vertical delta in pixels")
    p.add_argument("count", nargs="?", help="Optional repeat count")
    args = p.parse_args(argv)
    command = f"scroll {args.dy}" + (f" {args.count}" if args.count else "")
    print(_send(args, command), end="")


def cmd_scroll_tab(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} scroll-tab", parents=[_parent()],
                                description="Scroll a tab by stable ID")
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("dy", help="Vertical delta in pixels")
    p.add_argument("count", nargs="?", help="Optional repeat count")
    args = p.parse_args(argv)
    command = f"scroll-tab {_resolve_tab(args, args.tab)} {args.dy}"
    if args.count:
        command += f" {args.count}"
    print(_send(args, command), end="")


def cmd_url(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} url", parents=[_parent()],
                                description="Print the active tab URL")
    args = p.parse_args(argv)
    print(_send(args, "url"), end="")


def cmd_fps(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} fps", parents=[_parent()],
                                description="Print active-tab FPS sample")
    args = p.parse_args(argv)
    print(_send(args, "fps"), end="")


def cmd_refresh(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} refresh", parents=[_parent()],
                                description="Print active-browser refresh rate")
    args = p.parse_args(argv)
    print(_send(args, "refresh"), end="")


# ─── Page/debug commands ────────────────────────────────────────


def _optional_tab_and_tail(args, parser, tail_name: str) -> tuple[str, str]:
    parts = list(args.parts)
    if not parts:
        parser.error(f"missing {tail_name}")
    tab_spec = "@active"
    if len(parts) >= 2 and _looks_like_tab_spec(parts[0]):
        tab_spec = parts.pop(0)
    return _resolve_tab(args, tab_spec), _joined_tail(parts, tail_name, parser)


def cmd_js(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} js", parents=[_parent()],
                                description="Evaluate exact JavaScript from stdin in a tab",
                                epilog="JavaScript is required on stdin; inline payload is not accepted.")
    p.add_argument("tab", nargs="?", default=None, help=EXPLICIT_TAB_HELP)
    args, extras = p.parse_known_args(argv)
    if args.tab is not None and not _looks_like_tab_spec(args.tab):
        extras.insert(0, args.tab)
        args.tab = None
    _reject_inline_payload(p, extras, "JavaScript")
    spec = _require_tab(p, args.tab)
    encoded = _encoded_javascript(p)
    print(_send(args, f"js-base64 {_resolve_tab(args, spec)} {encoded}"), end="")


def cmd_js_file(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} js-file", parents=[_parent()],
                                description="Evaluate JavaScript from a local file in a tab")
    p.add_argument("parts", nargs=argparse.REMAINDER,
                   help="[tabid|@active|@first|@last] path")
    args = p.parse_args(argv)
    tab, path = _optional_tab_and_tail(args, p, "path")
    print(_send(args, f"js-file {tab} {path}"), end="")


def _single_optional_tab_command(argv: list[str], *, name: str, ipc_name: str,
                                 description: str) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} {name}", parents=[_parent()],
                                description=description)
    p.add_argument("tab", nargs="?", default="@active",
                   help="Stable tab ID, @active, @first, or @last (default: active)")
    args = p.parse_args(argv)
    print(_send(args, f"{ipc_name} {_resolve_tab(args, args.tab)}"), end="")


def cmd_html(argv: list[str]) -> None:
    _single_optional_tab_command(argv, name="html", ipc_name="html",
                                 description="Dump current full document HTML for a tab")


def cmd_text(argv: list[str]) -> None:
    _single_optional_tab_command(argv, name="text", ipc_name="text",
                                 description="Dump current document text for a tab")


def cmd_activity(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} activity", parents=[_parent()],
                                description="Lease background page rendering without native focus")
    p.add_argument("tab", help="Stable tab ID or tab alias")
    p.add_argument("milliseconds", type=int,
                   help="0 releases; 1..300000 leases (page IPC automatically renews 60000ms)")
    args = p.parse_args(argv)
    if not 0 <= args.milliseconds <= 300000:
        p.error("milliseconds must be between 0 and 300000")
    print(_send(args, f"tab-activity {_resolve_tab(args, args.tab)} {args.milliseconds}"))


def cmd_screenshot(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} screenshot", parents=[_parent()],
                                description="Capture a tab screenshot as PNG")
    p.add_argument("tab", nargs="?", default="@active",
                   help="Stable tab ID, @active, @first, or @last (default: active)")
    p.add_argument("-o", "--output", help="Write PNG to this path")
    p.add_argument("--json", action="store_true",
                   help="Print raw screenshot JSON instead of decoding or writing --output")
    args = p.parse_args(argv)

    response = _send(args, f"screenshot {_resolve_tab(args, args.tab)}")
    payload = _decode_object(response, "screenshot")
    if args.json:
        print(response, end="" if response.endswith("\n") else "\n")
        if payload.get("ok") is False:
            raise SystemExit(1)
        return
    if payload.get("ok") is False:
        ipc.die("browser reported a screenshot error: " + json.dumps(payload.get("error")))

    try:
        image = base64.b64decode(payload["data"], validate=True)
    except (KeyError, TypeError, ValueError):
        ipc.die("invalid screenshot response: expected base64 image data")

    if args.output or sys.stdout.isatty():
        try:
            if args.output:
                out = Path(args.output).expanduser()
                out.parent.mkdir(parents=True, exist_ok=True)
            else:
                tabid = payload.get("tabid", "tab")
                out = Path(tempfile.gettempdir()) / f"vimbrowser-screenshot-{tabid}.png"
            out.write_bytes(image)
        except (OSError, RuntimeError) as exc:
            ipc.die(f"cannot save screenshot: {exc}")
        if not args.output:
            print(out)
            return
        meta = {key: value for key, value in payload.items() if key != "data"}
        meta["path"] = str(out)
        meta["bytes"] = len(image)
        _print_json(meta)
        return

    sys.stdout.buffer.write(image)


def cmd_frame_tree(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} frame-tree", parents=[_parent()],
        description="List the current exact main/child frame tree for a tab",
    )
    p.add_argument("tab", nargs="?", default="@active",
                   help="Stable tab ID, @active, @first, or @last")
    _metadata_options(p)
    args = p.parse_args(argv)
    payload = _metadata(args, f"frame-tree {_resolve_tab(args, args.tab)}")
    _print_json(payload, pretty=args.pretty)


def _parse_frame_target(p: argparse.ArgumentParser, argv: list[str], *, javascript=False):
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("frame", nargs="?", help="Opaque frame ID returned by frame-tree")
    p.add_argument("--frame", dest="named_frames", action="append", metavar="FRAME",
                   help="Specify the frame ID instead of the positional frame")
    if javascript:
        args, extras = p.parse_known_intermixed_args(argv)
        _reject_inline_payload(p, extras, "JavaScript")
    else:
        args = p.parse_intermixed_args(argv)
    if args.named_frames:
        if args.frame is not None or len(args.named_frames) != 1:
            p.error("specify exactly one frame, either FRAME or --frame FRAME")
        args.frame = args.named_frames[0]
    if not args.frame:
        p.error("a frame ID from frame-tree is required (FRAME or --frame FRAME)")
    return args


def _frame_document_command(argv: list[str], *, name: str, ipc_name: str,
                            description: str) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} {name}", parents=[_parent()],
                                description=description)
    args = _parse_frame_target(p, argv)
    print(_send(args, f"{ipc_name} {_resolve_tab(args, args.tab)} {args.frame}"), end="")


def cmd_frame_html(argv: list[str]) -> None:
    _frame_document_command(argv, name="frame-html", ipc_name="frame-html",
                            description="Dump HTML from one exact current frame")


def cmd_frame_text(argv: list[str]) -> None:
    _frame_document_command(argv, name="frame-text", ipc_name="frame-text",
                            description="Dump text from one exact current frame")


def cmd_frame_js(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} frame-js", parents=[_parent()],
        description="Evaluate exact JavaScript from stdin in one current frame",
        epilog="JavaScript is required on stdin; inline payload is not accepted.",
    )
    args = _parse_frame_target(p, argv, javascript=True)
    encoded = _encoded_javascript(p)
    print(_send(
        args,
        f"frame-js-base64 {_resolve_tab(args, args.tab)} {args.frame} {encoded}",
    ), end="")


def cmd_inspect_controls(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} inspect-controls", parents=[_parent()],
        description=(
            "Inspect clickable controls in one exact frame without activating them, "
            "and mint short-lived exact-node handles"
        ),
    )
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("--frame", required=True,
                   help="Opaque frame ID returned by frame-tree")
    p.add_argument("--role", default="", help="Exact computed accessibility role")
    p.add_argument("--name-exact", default="", help="Exact computed accessible name")
    p.add_argument("--context-contains", default="",
                   help="Required case-sensitive text in bounded surrounding context")
    p.add_argument("--limit", type=int, default=100,
                   help="Maximum controls to return (1-100; default 100)")
    p.add_argument("--require-one", action="store_true",
                   help="Fail unless inspection returns exactly one control")
    p.add_argument("--pretty", action="store_true", help="Pretty-print JSON")
    args = p.parse_args(argv)
    if not 1 <= args.limit <= 100:
        p.error("--limit must be between 1 and 100")
    for label, value, maximum in (
        ("role", args.role, 128),
        ("name", args.name_exact, 256),
        ("context", args.context_contains, 512),
        ("frame", args.frame, 256),
    ):
        if len(value.encode("utf-8")) > maximum:
            p.error(f"{label} is too long")
    query = {
        "version": 1,
        "frame_id": args.frame,
        "filter": {
            "role": args.role,
            "exact_name": args.name_exact,
            "context_contains": args.context_contains,
        },
        "limit": args.limit,
    }
    token = base64.b64encode(
        json.dumps(query, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    payload = _json_response(
        args,
        f"inspect-controls {_resolve_tab(args, args.tab)} {token}",
        label="inspect-controls",
    )
    if payload.get("ok") is not True:
        _print_json(payload, pretty=args.pretty)
        raise SystemExit(1)
    inspection = payload.get("inspection", {})
    count = inspection.get("match_count")
    truncated = inspection.get("truncated") is True
    if args.require_one and (count != 1 or truncated):
        payload["ok"] = False
        payload["error"] = {
            "code": (
                "target_not_found"
                if count == 0 and not truncated
                else "ambiguous_target"
            ),
            "message": (
                "inspection found no matching controls"
                if count == 0 and not truncated
                else "inspection found more than one matching control"
            ),
            "match_count": count,
            "truncated": truncated,
        }
        _print_json(payload, pretty=args.pretty)
        raise SystemExit(1)
    _print_json(payload, pretty=args.pretty)


def cmd_activate_control(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} activate-control", parents=[_parent()],
        description=(
            "Trusted-activate one exact short-lived control handle returned by "
            "inspect-controls"
        ),
        epilog=(
            "The browser consumes HANDLE once, revalidates its frame, document, "
            "node, visibility, enabled state, and compositor hit target, then grants "
            "transient user activation only for that native click."
        ),
    )
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("handle", help="Exact eh1_ handle returned by inspect-controls")
    p.add_argument("--pretty", action="store_true", help="Pretty-print response JSON")
    args = p.parse_args(argv)
    if (not args.handle.startswith("eh1_") or
            len(args.handle.encode("utf-8")) > MAX_HANDLE_BYTES or
            any(character.isspace() for character in args.handle)):
        p.error("handle is malformed")
    payload = _json_response(
        args,
        f"activate-control {_resolve_tab(args, args.tab)} {args.handle}",
        label="activate-control",
    )
    _print_json(payload, pretty=args.pretty)
    if payload.get("ok") is not True:
        raise SystemExit(1)


POINTER_MAX_STEPS = 256
POINTER_MAX_DELAY_MS = 5000
POINTER_MAX_TOTAL_MS = 15000
POINTER_FRAME_MS = 16
# Blink acknowledges a mouse move only with a rendered frame, and a browser
# window that is off-screen (a hidden dwm workspace) renders at 1 Hz. Browsers
# advertising this feature keep each move's own schedule; older ones wait for
# every ack, so drags there use few moves and the IPC wait covers ~1 s/event.
POINTER_SCHEDULED_FEATURE = "pointer-scheduled-moves"
POINTER_LEGACY_MOVES = 8
POINTER_EVENT_WORST_S = 1.25
KEY_NAMES = ("Enter", "Tab", "Backspace", "Delete", "Escape", "Space", "ArrowLeft",
             "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End")


def _point(value: str) -> tuple[float, float]:
    """Parse 'X,Y': CSS px in the tab's main viewport."""
    try:
        x_text, y_text = value.split(",")
        x, y = float(x_text), float(y_text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected X,Y, got {value!r}") from exc
    if not (0 <= x <= 100000 and 0 <= y <= 100000):
        raise argparse.ArgumentTypeError("points must be finite, non-negative viewport CSS px")
    return x, y


def _region_handle(p: argparse.ArgumentParser, handle: str) -> str:
    if (not handle.startswith("ph1_") or len(handle) != 36
            or any(character.isspace() for character in handle)):
        p.error("handle is malformed (expected a ph1_ handle from input-region)")
    return handle


def _step(kind: str, point: tuple[float, float], delay_ms: int = 0) -> dict:
    return {"type": kind, "x": round(point[0], 2), "y": round(point[1], 2),
            "delay_ms": int(delay_ms)}


def _click_steps(at: tuple[float, float], hold_ms: int) -> list[dict]:
    return [_step("move", at), _step("down", at, 20), _step("up", at, hold_ms)]


def _drag_steps(points: list[tuple[float, float]], duration_ms: int,
                moves: int | None = None) -> list[dict]:
    """Press at points[0], move through the polyline in `moves` evenly timed
    steps (default ~60 Hz) over duration_ms, release at points[-1]."""
    segments = list(zip(points, points[1:]))
    lengths = [((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 for a, b in segments]
    total = sum(lengths) or 1.0
    count = moves or max(2, min(POINTER_MAX_STEPS - 4, round(duration_ms / POINTER_FRAME_MS)))
    delay = max(1, round(duration_ms / count))
    steps = [_step("move", points[0]), _step("down", points[0], 30)]
    for i in range(1, count + 1):
        target, walked = total * i / count, 0.0
        for (a, b), length in zip(segments, lengths):
            if walked + length >= target - 1e-9 or (a, b) == segments[-1]:
                t = 0.0 if length == 0 else min(1.0, (target - walked) / length)
                steps.append(_step("move", (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), delay))
                break
            walked += length
    steps.append(_step("up", points[-1], 30))
    return steps


def _validate_steps(p: argparse.ArgumentParser, steps) -> None:
    if not isinstance(steps, list) or not 1 <= len(steps) <= POINTER_MAX_STEPS:
        p.error(f"steps must be a JSON list of 1 to {POINTER_MAX_STEPS} steps")
    total = 0
    for step in steps:
        if (not isinstance(step, dict) or step.get("type") not in {"move", "down", "up"}
                or not all(isinstance(step.get(k), (int, float)) for k in ("x", "y"))):
            p.error("each step needs type move|down|up and numeric x, y")
        delay = step.get("delay_ms", 0)
        if not isinstance(delay, int) or not 0 <= delay <= POINTER_MAX_DELAY_MS:
            p.error(f"delay_ms must be an integer from 0 to {POINTER_MAX_DELAY_MS}")
        total += delay
    if total > POINTER_MAX_TOTAL_MS:
        p.error(f"a gesture may last at most {POINTER_MAX_TOTAL_MS} ms")


def _pointer_moves_scheduled(args) -> bool:
    """True when the browser sends drag moves without waiting for each frame."""
    try:
        reply = json.loads(ipc.send("version", socket_override=args.socket,
                                    profile_dir=args.profile_dir,
                                    timeout=min(args.timeout, 5.0)))
    except (ipc.IpcError, ValueError):
        return False
    return isinstance(reply, dict) and POINTER_SCHEDULED_FEATURE in (reply.get("features") or [])


def _gesture_timeout(steps: list[dict], scheduled: bool) -> float:
    """Seconds the browser may legitimately take: the steps' delays plus up to
    ~1 s per acknowledged event in a window that renders once a second.
    Disconnecting earlier would not stop the gesture, only hide its result."""
    acked = sum(1 for step in steps if not scheduled or step["type"] != "move") + (2 if scheduled else 0)
    return sum(step.get("delay_ms", 0) for step in steps) / 1000 + POINTER_EVENT_WORST_S * acked + 5


def _pointer_hint(reply: dict, payload: dict) -> str | None:
    """Say exactly what to change after a region refusal."""
    code = (reply.get("error") or {}).get("code")
    sent = (reply.get("gesture") or {}).get("dispatched_steps", 0)
    steps = payload.get("steps") or []
    down = next((i for i, step in enumerate(steps) if step["type"] == "down"), len(steps))
    pressing = sent <= down
    element = payload.get("bound") != "frame"
    if code == "outside_region" and (pressing or element):
        if pressing:
            return ("the press point is not on the element this handle was minted on: mint the "
                    "handle with input-region --at the same X,Y as --from (or --at for click)")
        return ("the path left the element and this gesture was element-bound: drop "
                "--element-bound so the drag may move anywhere in the same frame")
    if code == "outside_region":
        return ("the path left the bound frame's visible box (frame edge or viewport): keep "
                "--to/--via inside that frame and on screen, scrolling first if needed")
    if code == "target_obscured" and not pressing and not element:
        return ("a point of the path is over a child frame, another frame, or something covering "
                "the page: route --to/--via around it inside the same frame")
    if code == "target_obscured" and pressing:
        return ("the press point does not hit the element this handle was minted on (minted "
                "elsewhere, or something now covers it): mint the handle with input-region "
                "--at the same X,Y as --from (or --at for click), right before the gesture")
    if code == "target_obscured":
        return ("something covers the element at a point (or it moved): take a fresh "
                "frame-tree/screenshot and mint a new handle on what is on top")
    if code in {"invalid_handle", "expired_handle", "target_moved", "stale_frame"}:
        return "handles are one-shot and live 15 s: mint a new one with input-region right before use"
    return None


def _send_input(args, command: str, payload: dict) -> None:
    token = base64.b64encode(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    reply = _json_response(args, f"{command} {_resolve_tab(args, args.tab)} {token}",
                           label=command)
    if command == "pointer-gesture" and reply.get("ok") is not True:
        hint = _pointer_hint(reply, payload)
        if hint:
            reply["hint"] = hint
    _print_json(reply, pretty=args.pretty)
    if reply.get("ok") is not True:
        raise SystemExit(1)


def cmd_input_region(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} input-region", parents=[_parent(20.0)],
        description=(
            "Mint a 15-second one-shot handle for trusted pointer/key input at one "
            "viewport point of one exact frame"
        ),
        epilog=(
            "The browser resolves what is under X,Y through its own DevTools session, "
            "requires it to belong to FRAME (from frame-tree), and binds the handle to "
            "that element's box and the frame's visible box. Inside a cross-process "
            "iframe it can only bind to the iframe as a whole."
        ),
    )
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("--frame", required=True, help="Opaque frame ID returned by frame-tree")
    p.add_argument("--at", type=_point, required=True,
                   help="X,Y in CSS px of the tab's main viewport")
    p.add_argument("--pretty", action="store_true", help="Pretty-print response JSON")
    args = p.parse_args(argv)
    if not args.frame or len(args.frame) > 256:
        p.error("frame is invalid")
    _send_input(args, "input-region", {"version": 1, "frame_id": args.frame,
                                       "x": args.at[0], "y": args.at[1]})


def cmd_pointer(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} pointer", parents=[_parent(20.0)],
        description=(
            "Trusted mouse click or drag at viewport points, bounded to the element "
            "(or frame) of one input-region handle"
        ),
        epilog=(
            "Points are CSS px of the tab's main viewport. Mint HANDLE with input-region "
            "at the press point (--from / --at). The browser consumes it once. Clicks and "
            "the press of a drag must hit that element. After the press a drag may move "
            "anywhere inside the same frame (e.g. a slider knob dragged along its track), "
            "but never into another frame, under a cover, or off screen; --element-bound "
            "keeps the whole path on the element. A refused gesture is never retried, a "
            "held button is released, and the reply carries a hint saying what to change."
        ),
    )
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("handle", help="ph1_ handle returned by input-region")
    p.add_argument("action", choices=["click", "drag", "steps"],
                   help="click, drag, or steps (raw JSON step list on stdin)")
    p.add_argument("--at", type=_point, help="click: X,Y (usually the input-region point)")
    p.add_argument("--hold", type=int, default=60, help="click: press duration in ms")
    p.add_argument("--from", dest="start", type=_point, help="drag: press point X,Y")
    p.add_argument("--to", type=_point, help="drag: release point X,Y")
    p.add_argument("--via", type=_point, action="append", default=[],
                   help="drag: intermediate X,Y waypoint (repeatable)")
    p.add_argument("--duration", type=int, default=600,
                   help="drag: total movement time in ms (default 600)")
    p.add_argument("--moves", type=int,
                   help="drag: number of interpolated moves (default ~60 Hz over --duration, "
                        f"at most {POINTER_LEGACY_MOVES} on browsers whose moves wait for a frame)")
    bound = p.add_mutually_exclusive_group()
    bound.add_argument("--frame-bound", action="store_true",
                       help="after the press, allow the path anywhere in the handle's frame "
                            "(default for drag and for steps with a press)")
    bound.add_argument("--element-bound", action="store_true",
                       help="keep every point of a drag/steps on the handle's element")
    p.add_argument("--pretty", action="store_true", help="Pretty-print response JSON")
    args, extras = p.parse_known_args(argv)
    handle = _region_handle(p, args.handle)
    scheduled = False
    if args.action == "steps":
        _reject_inline_payload(p, extras, "pointer steps JSON")
        try:
            steps = json.loads(_stdin_payload(p, "pointer steps JSON"))
        except json.JSONDecodeError as exc:
            p.error(f"steps JSON is invalid: {exc}")
    else:
        if extras:
            p.error(f"unrecognized arguments: {' '.join(extras)}")
        if args.action == "click":
            if args.at is None:
                p.error("click needs --at X,Y")
            if not 0 <= args.hold <= POINTER_MAX_DELAY_MS:
                p.error(f"--hold must be 0 to {POINTER_MAX_DELAY_MS} ms")
            steps = _click_steps(args.at, args.hold)
        else:
            if args.start is None or args.to is None:
                p.error("drag needs --from X,Y and --to X,Y")
            if not 50 <= args.duration <= 10000:
                p.error("--duration must be 50 to 10000 ms")
            if args.moves is not None and not 2 <= args.moves <= POINTER_MAX_STEPS - 4:
                p.error(f"--moves must be 2 to {POINTER_MAX_STEPS - 4}")
            scheduled = _pointer_moves_scheduled(args)
            moves = args.moves
            if moves is None and not scheduled:
                moves = max(2, min(POINTER_LEGACY_MOVES, round(args.duration / POINTER_FRAME_MS)))
            steps = _drag_steps([args.start, *args.via, args.to], args.duration, moves)
    _validate_steps(p, steps)
    if args.action == "steps":
        scheduled = _pointer_moves_scheduled(args)
    args.timeout = max(args.timeout, _gesture_timeout(steps, scheduled))
    # The browser requires a press for a frame bound; the press itself always
    # stays element-bound.
    pressed = any(step["type"] == "down" for step in steps)
    frame = args.action != "click" and pressed and not args.element_bound
    _send_input(args, "pointer-gesture", {
        "version": 1, "handle": handle, "bound": "frame" if frame else "element",
        "steps": steps})


def cmd_key_input(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} key-input", parents=[_parent(20.0)],
        description=(
            "Trusted key events into the frame of one input-region handle: printable "
            "text from stdin, or one named key"
        ),
        epilog=(
            "Mint the handle on the field. Its frame must be the tab's focused frame "
            "(click the field first) and the field must still be under the minted point. "
            "Keys reach only the page, never vimbrowser's own bindings. One trailing "
            "newline on stdin is dropped; send Enter with --key Enter."
        ),
    )
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("handle", help="ph1_ handle returned by input-region")
    p.add_argument("--key", choices=KEY_NAMES, help="Send one named key instead of text")
    p.add_argument("--pretty", action="store_true", help="Pretty-print response JSON")
    args, extras = p.parse_known_args(argv)
    handle = _region_handle(p, args.handle)
    payload = {"version": 1, "handle": handle}
    if args.key:
        if extras:
            p.error(f"unrecognized arguments: {' '.join(extras)}")
        payload["key"] = args.key
    else:
        _reject_inline_payload(p, extras, "text")
        text = _stdin_payload(p, "text")
        text = text[:-1] if text.endswith("\n") else text
        if not text or len(text) > 256 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            p.error("text must be 1 to 256 printable characters")
        payload["text"] = text
    _send_input(args, "key-input", payload)


def cmd_upload_file(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} upload-file",
        parents=[_parent()],
        description=(
            "Assign approved local files to one unambiguous page <input type=file>, "
            "or atomically activate a chooser control through the browser process"
        ),
        epilog=(
            "TARGET is a CSS selector (optionally prefixed css:) and must match "
            "exactly one element, or index:N for the explicit zero-based Nth "
            "input[type=file] in the main document. Use activate:SELECTOR to "
            "atomically native-activate one visible chooser control and supply "
            "the picker it opens. Use handle:HANDLE after inspect-controls for "
            "an exact control in any frame. Use chooser to arm the next native open-file "
            "chooser from the tab for 60 seconds."
        ),
    )
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("target",
                   help=("Unique CSS selector, css:SELECTOR, index:N, "
                         "activate:SELECTOR, handle:HANDLE, or chooser"))
    p.add_argument("paths", nargs="+", metavar="ABSOLUTE_PATH",
                   help="Absolute existing regular file path(s)")
    p.add_argument("--pretty", action="store_true", help="Pretty-print response JSON")
    args = p.parse_args(argv)

    try:
        target = _parse_upload_target(args.target)
    except ValueError as exc:
        _upload_error("invalid_target", str(exc))
    try:
        paths = _validated_upload_paths(args.paths)
    except ValueError as exc:
        _upload_error("invalid_path", str(exc))

    tabid = _resolve_tab(args, args.tab)
    try:
        command = _upload_ipc_command(tabid, target, paths)
    except ValueError as exc:
        _upload_error("request_too_large", str(exc))

    payload = _json_response(args, command, label="upload-file")
    _print_json(payload, pretty=args.pretty)
    if payload.get("ok") is not True:
        raise SystemExit(1)


def _upload_file_state_command(argv: list[str], *, name: str,
                               ipc_name: str, description: str) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} {name}", parents=[_parent()],
                                description=description)
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("--pretty", action="store_true", help="Pretty-print response JSON")
    args = p.parse_args(argv)
    tabid = _resolve_tab(args, args.tab)
    payload = _json_response(args, f"{ipc_name} {tabid}", label=ipc_name)
    _print_json(payload, pretty=args.pretty)
    if payload.get("ok") is not True:
        raise SystemExit(1)


def cmd_upload_file_status(argv: list[str]) -> None:
    _upload_file_state_command(
        argv,
        name="upload-file-status",
        ipc_name="upload-file-status",
        description="Show the state of a chooser-target upload for a tab",
    )


def cmd_upload_file_cancel(argv: list[str]) -> None:
    _upload_file_state_command(
        argv,
        name="upload-file-cancel",
        ipc_name="upload-file-cancel",
        description="Cancel an armed chooser-target upload for a tab",
    )


# ─── Toggles and passthroughs ───────────────────────────────────


def cmd_shader(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} shader", parents=[_parent()],
                                description="Toggle or set the native page shader")
    p.add_argument("setting", nargs="?", choices=["on", "off"],
                   help="Set shader on/off; omit to toggle")
    args = p.parse_args(argv)
    command = "shader" if args.setting is None else f"shader {args.setting}"
    print(_send(args, command), end="")


def cmd_showfps(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} showfps", parents=[_parent()],
                                description="Toggle or set the FPS overlay")
    p.add_argument("setting", nargs="?", choices=["on", "off"],
                   help="Set overlay on/off; omit to toggle")
    args = p.parse_args(argv)
    command = "showfps" if args.setting is None else f"showfps {args.setting}"
    print(_send(args, command), end="")


def cmd_network(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} network", parents=[_parent(35.0)],
                                description="Control exact-tab network capture, waiting, inspection, and replay")
    p.add_argument("parts", nargs=argparse.REMAINDER,
                   help=("<tabid|@active|@first|@last> capture|wait|list|detail|"
                         "body|replay|clear ..."))
    args = p.parse_args(argv)
    if not args.parts:
        p.error("missing network arguments")
    parts = list(args.parts)
    output = None
    if "--output" in parts:
        if (len(parts) != 5 or parts[1] != "body" or parts[3] != "--output"
                or not parts[2].isdigit()):
            p.error("binary output usage: network TAB body REQUEST_ID --output PATH")
        output = Path(parts[4]).expanduser()
        if output.exists():
            p.error("output path already exists; choose a new file")
        parts = parts[:3]
    if _looks_like_tab_spec(parts[0]):
        parts[0] = _resolve_tab(args, parts[0])
    if output is not None:
        try:
            data = ipc.send_bytes(
                "network " + " ".join(parts),
                socket_override=args.socket, profile_dir=args.profile_dir,
                timeout=args.timeout)
            if data.startswith(b"ERR "):
                raise ipc.IpcError(data.decode("utf-8", errors="replace").rstrip())
            with output.open("xb") as f:
                f.write(data)
        except (ipc.IpcError, OSError) as exc:
            ipc.die(str(exc))
        _print_json({"saved": str(output), "bytes": len(data),
                     "sha256": hashlib.sha256(data).hexdigest()})
        return
    print(_send(args, "network " + " ".join(parts)), end="")


def cmd_network_execute(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog=f"{PROG} network-execute",
        parents=[_parent(35.0)],
        description=(
            "Execute a same-origin request derived from a captured request in "
            "one exact tab request context"
        ),
        epilog=(
            "A version-1 JSON object is required on stdin. Sensitive URL, body, "
            "and header values are never accepted as command-line arguments."
        ),
    )
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    args, extras = p.parse_known_args(argv)
    _reject_inline_payload(p, extras, "network execute payload")
    payload = sys.stdin.buffer.read(MAX_NETWORK_EXECUTE_PAYLOAD_BYTES + 1)
    if not payload:
        p.error("network execute JSON payload is required on stdin")
    if len(payload) > MAX_NETWORK_EXECUTE_PAYLOAD_BYTES:
        p.error("network execute JSON payload exceeds the 700 KiB limit")
    try:
        value = json.loads(payload.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        p.error("network execute payload must be valid UTF-8 JSON")
    if (not isinstance(value, dict) or value.get("version") != 1 or
            type(value.get("templateRequestId")) is not int or
            value["templateRequestId"] <= 0):
        p.error("network execute payload must use version 1 and a positive templateRequestId")
    encoded = base64.b64encode(payload).decode("ascii")
    tab = _resolve_tab(args, args.tab)
    print(_send(args, f"network-execute-base64 {tab} {encoded}"), end="")


def cmd_cookies(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} cookies", parents=[_parent()],
                                description="List cookies visible to a tab URL or explicit URL")
    p.add_argument("parts", nargs="*",
                   help="[tabid|@active|@first|@last] [url]")
    p.add_argument("--url", help="Atomically list profile cookies visible to this URL without requiring a tab")
    p.add_argument("--values", action="store_true",
                   help=f"include cookie values (session secrets); also enabled by {COOKIE_VALUES_ENV}=1")
    args = p.parse_args(argv)
    show_values = args.values or os.environ.get(COOKIE_VALUES_ENV) == "1"

    tab_spec = None
    url = args.url
    parts = list(args.parts)
    if parts and _looks_like_tab_spec(parts[0]):
        tab_spec = parts.pop(0)

    if parts:
        if url is not None:
            p.error("unexpected positional URL when --url is already set")
        url = " ".join(parts)

    if url and tab_spec is None:
        print(_cookie_output(_send(args, f"cookies-url {url}"), show_values), end="")
        return

    command = f"cookies {_resolve_tab(args, _require_tab(p, tab_spec))}"
    if url:
        command += f" {url}"
    print(_cookie_output(_send(args, command), show_values), end="")


COOKIE_VALUES_ENV = "VIMBROWSER_CLI_COOKIE_VALUES"


def _cookie_output(response: str, show_values: bool) -> str:
    """Drop cookie values unless explicitly requested: they are live session secrets."""
    if show_values:
        return response
    try:
        payload = json.loads(response)
    except ValueError:
        return response
    cookies = payload.get("cookies") if isinstance(payload, dict) else None
    if not isinstance(cookies, list):
        return response
    for cookie in cookies:
        if isinstance(cookie, dict):
            cookie.pop("value", None)
    payload["values_hidden"] = True
    return json.dumps(payload) + "\n"


def cmd_cookie_delete(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} cookie-delete", parents=[_parent()],
                                description="Delete a cookie by name for a tab URL")
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("name", help="Cookie name")
    args = p.parse_args(argv)
    print(_send(args, f"cookie-delete {_resolve_tab(args, args.tab)} {args.name}"), end="")


def cmd_cookie_set(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} cookie-set", parents=[_parent()],
                                description="Set a cookie for a tab URL")
    p.add_argument("tab", help="Stable tab ID, @active, @first, or @last")
    p.add_argument("name", help="Cookie name")
    p.add_argument("value", help="Cookie value")
    p.add_argument("domain", nargs="?", help="Optional cookie domain")
    p.add_argument("path", nargs="?", help="Optional cookie path")
    args = p.parse_args(argv)
    command = f"cookie-set {_resolve_tab(args, args.tab)} {args.name} {args.value}"
    if args.domain is not None:
        command += f" {args.domain}"
    if args.path is not None:
        command += f" {args.path}"
    print(_send(args, command), end="")


def cmd_raw(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog=f"{PROG} raw", parents=[_parent()],
                                description="Send one exact raw IPC command line from stdin",
                                epilog="The command is required on stdin; inline payload is not accepted.")
    args, extras = p.parse_known_args(argv)
    _reject_inline_payload(p, extras, "raw command")
    command = _stdin_payload(p, "raw command", one_line=True)
    print(_send(args, command), end="")
