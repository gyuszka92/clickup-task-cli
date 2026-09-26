#!/usr/bin/env python3
"""clickup — a compact command-line client for the ClickUp REST API (v2)."""

import argparse
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_BASE = "https://api.clickup.com/api/v2"
DEFAULT_WORKSPACE = "1234567"
TOKEN_ENV = "CLICKUP_API_TOKEN"
WORKSPACE_ENV = "CLICKUP_WORKSPACE_ID"
TIMEOUT = 30

EXIT_OK = 0
EXIT_API = 1
EXIT_USAGE = 2
EXIT_NO_TOKEN = 3

CUSTOM_ID_RE = re.compile(r"^[A-Za-z]+-\d+$")

# Set once the token is loaded, so every error message can be scrubbed of it.
_token = None


def token_file_path():
    return Path.home() / ".config" / "clickup-cli" / "token"


class CliError(Exception):
    def __init__(self, message, exit_code=EXIT_API):
        super().__init__(message)
        self.exit_code = exit_code


class ApiError(CliError):
    def __init__(self, message, status=None, ecode=None):
        super().__init__(message, EXIT_API)
        self.status = status
        self.ecode = ecode


def scrub(text):
    text = str(text)
    if _token:
        text = text.replace(_token, "***")
    return text


def missing_token_message():
    return (
        "error: no ClickUp API token found.\n"
        "Provide your personal token (starts with pk_) in one of these ways:\n"
        f"  1. environment variable {TOKEN_ENV}\n"
        f"  2. the first line of the file {token_file_path()}\n"
        "     (Windows: %USERPROFILE%\\.config\\clickup-cli\\token,"
        " Git Bash / WSL / Linux: ~/.config/clickup-cli/token)\n"
        "Create a token in ClickUp: avatar > Settings > Apps > API Token."
    )


def load_token():
    global _token
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        path = token_file_path()
        try:
            with open(path, encoding="utf-8-sig") as fh:
                token = fh.readline().strip()
        except OSError:
            token = ""
    if not token:
        raise CliError(missing_token_message(), EXIT_NO_TOKEN)
    # urllib rejects such a header with a ValueError that quotes the whole value, token included.
    if any(ch.isspace() or not ch.isprintable() for ch in token):
        raise CliError("error: the ClickUp API token contains whitespace or control characters;"
                       f" check {TOKEN_ENV} or {token_file_path()} (it must be one line, pk_…)",
                       EXIT_NO_TOKEN)
    _token = token
    return token


def is_custom_id(task_id):
    return bool(CUSTOM_ID_RE.match(task_id))


def task_query(task_id, workspace):
    if is_custom_id(task_id):
        return {"custom_task_ids": "true", "team_id": workspace}
    return {}


def format_api_error(status, body, path):
    err, ecode = None, None
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            err, ecode = data.get("err"), data.get("ECODE")
    except ValueError:
        pass
    if err is None:
        snippet = " ".join(body.split())[:200] if body else "(empty response)"
        message = f"error: HTTP {status}: {snippet}"
    else:
        tag = f"{ecode}, HTTP {status}" if ecode else f"HTTP {status}"
        message = f"error: {err} [{tag}]"
    is_auth = (err and "Team not authorized" in err) or (ecode and str(ecode).startswith("OAUTH_"))
    if is_auth and path.startswith("/task/"):
        message += "\nhint: this usually means a wrong task id, not a credentials problem"
    return ApiError(message, status=status, ecode=ecode)


def api_request(method, path, token, query=None, body=None):
    url = API_BASE + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = None
    headers = {"Authorization": token, "Accept": "application/json", "User-Agent": "clickup-cli"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8")
    except UnicodeDecodeError:
        raise CliError(f"error: ClickUp returned a response to {method} {path} that is not UTF-8")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise format_api_error(exc.code, raw, path)
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise CliError(f"error: network failure calling {method} {path}: {reason}")
    if not raw.strip():
        return None
    return json.loads(raw)


# ---------- formatting ----------

def human_size(size):
    try:
        n = float(size)
    except (TypeError, ValueError):
        return "? B"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def flatten_items(items):
    """Collect checklist items, including any nested under `children`, deduplicated by id."""
    seen, out = set(), []

    def walk(entries):
        for item in entries or []:
            if not isinstance(item, dict) or item.get("id") in seen:
                continue
            seen.add(item.get("id"))
            out.append(item)
            walk(item.get("children"))

    walk(items)
    return out


def format_checklist(checklist):
    lines = [f"  {checklist.get('name', '')}  [checklist {checklist.get('id')}]"]
    items = flatten_items(checklist.get("items"))
    ids = {item.get("id") for item in items}
    children = {}
    for item in items:
        parent = item.get("parent") if item.get("parent") in ids else None
        children.setdefault(parent, []).append(item)
    for siblings in children.values():
        siblings.sort(key=lambda i: i.get("orderindex") or 0)

    def emit(parent, depth):
        for item in children.get(parent, []):
            mark = "x" if item.get("resolved") else " "
            lines.append(f"{'  ' * (depth + 2)}[{mark}] {item.get('name', '')}  [item {item.get('id')}]")
            emit(item.get("id"), depth + 1)

    emit(None, 0)
    if len(lines) == 1:
        lines.append("    (no items)")
    return lines


def attachment_mime(att):
    return att.get("mimetype") or att.get("mime") or att.get("extension") or "?"


def format_task(task, show_description=True, attachment_urls=False):
    lines = []
    status = (task.get("status") or {}).get("status", "?")
    ids = " · ".join(x for x in (task.get("custom_id"), task.get("id")) if x)
    lines.append(f"{ids} · {status}")
    lines.append(task.get("name", ""))
    lines.append(task.get("url") or f"https://app.clickup.com/t/{task.get('id')}")
    lst = task.get("list") or {}
    space = task.get("space") or {}
    lines.append(f"List: {lst.get('name', '?')} ({lst.get('id', '?')}) · Space: {space.get('id', '?')}")

    tags = [t.get("name", "") for t in task.get("tags") or []]
    lines.append("Tags: " + (", ".join(tags) if tags else "none"))

    checklists = task.get("checklists") or []
    if checklists:
        lines.append("Checklists:")
        for checklist in checklists:
            lines.extend(format_checklist(checklist))
    else:
        lines.append("Checklists: none")

    attachments = task.get("attachments") or []
    if attachments:
        lines.append("Attachments:")
        for att in attachments:
            lines.append(
                f"  {att.get('title', '')}  {human_size(att.get('size'))}  {attachment_mime(att)}  [{att.get('id')}]"
            )
            if attachment_urls:
                lines.append(f"    {att.get('url', '(no url)')}")
        if attachment_urls:
            lines.append("  (signed URLs are single-use and expire soon: download right away,"
                         " re-run `task get` for fresh ones)")
    else:
        lines.append("Attachments: none")

    if show_description:
        if "markdown_description" in task:
            lines.append("--- description (markdown) ---")
            lines.append(task.get("markdown_description") or "")
        else:
            lines.append("--- description (plain text; no markdown returned) ---")
            lines.append(task.get("description") or "")
    return "\n".join(lines)


# ---------- attachments ----------

_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_filename(name, fallback):
    name = _UNSAFE_NAME.sub("_", os.path.basename(str(name or ""))).strip(" .")
    return name or fallback


def download_attachments(task, directory, out):
    directory = Path(directory)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CliError(f"error: cannot create download directory {directory}: {exc.strerror}", EXIT_USAGE)
    used = set()
    failures = 0
    for att in task.get("attachments") or []:
        att_id = str(att.get("id", "attachment"))
        name = safe_filename(att.get("title"), att_id)
        if name.lower() in used:
            name = safe_filename(f"{att_id}-{name}", att_id)
        used.add(name.lower())
        target = directory / name
        url = att.get("url")
        if not url:
            print(f"FAILED {name}: attachment has no signed url", file=out)
            failures += 1
            continue
        try:
            written, content_type = _fetch_to_file(url, target)
        except CliError as exc:
            print(f"FAILED {name}: {exc}", file=out)
            failures += 1
            continue
        problem = None
        if "text/html" in (content_type or "").lower() and "html" not in attachment_mime(att).lower():
            problem = "got an HTML page instead of the file (expired or already-used signed URL?)"
        elif att.get("size") is not None and str(att.get("size")).isdigit() and int(att["size"]) != written:
            problem = f"size mismatch: wrote {written} bytes, ClickUp says {att['size']}"
        if problem:
            target.unlink(missing_ok=True)
            print(f"FAILED {name}: {problem}", file=out)
            failures += 1
        else:
            print(f"downloaded {target}  {human_size(written)}", file=out)
    if failures:
        raise CliError(f"error: {failures} attachment download(s) failed")


def _fetch_to_file(url, target):
    # Signed attachment URLs carry their own authz_token; the API token is never sent to them.
    req = urllib.request.Request(url, headers={"User-Agent": "clickup-cli"})
    try:
        resp = urllib.request.urlopen(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as exc:
        raise CliError(f"HTTP {exc.code} from the signed URL (expired or already used?)")
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        raise CliError(f"network failure: {getattr(exc, 'reason', exc)}")
    # Written beside the target and renamed on success, so a failed rerun never touches an earlier download.
    part = target.with_name(target.name + ".part")
    written = 0
    try:
        with resp, open(part, "wb") as fh:
            content_type = resp.headers.get("Content-Type", "")
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
        os.replace(part, target)
    except (socket.timeout, TimeoutError, OSError) as exc:
        part.unlink(missing_ok=True)
        raise CliError(f"download failed: {getattr(exc, 'strerror', None) or exc}")
    return written, content_type


# ---------- commands ----------

def get_task(task_id, workspace, token):
    query = dict(task_query(task_id, workspace), include_markdown_description="true")
    return api_request("GET", f"/task/{urllib.parse.quote(task_id)}", token, query=query)


def cmd_task_get(args):
    token = load_token()
    task = get_task(args.task_id, args.workspace, token)
    machine_output = args.json or args.description_only
    if args.json:
        print(json.dumps(task, indent=2, ensure_ascii=False))
    elif args.description_only:
        text = task.get("markdown_description")
        if text is None:
            text = task.get("description") or ""
        sys.stdout.write(text if text.endswith("\n") or not text else text + "\n")
    else:
        print(format_task(task, show_description=not args.no_description,
                          attachment_urls=args.attachment_urls))
    if args.download_attachments:
        download_attachments(task, args.download_attachments,
                             sys.stderr if machine_output else sys.stdout)


def read_markdown(path):
    try:
        raw = sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()
    except OSError as exc:
        raise CliError(f"error: cannot read {path}: {exc.strerror}", EXIT_USAGE)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CliError(f"error: {path if path != '-' else 'stdin'} is not valid UTF-8", EXIT_USAGE)
    if not text.strip():
        raise CliError("error: refusing to push an empty description (it would wipe the task's"
                       " description)", EXIT_USAGE)
    return text


def cmd_task_update(args):
    text = read_markdown(args.markdown_file)
    token = load_token()
    # The API accepts a PUT by custom id (live-tested), so no lookup of the internal id is needed.
    task = api_request("PUT", f"/task/{urllib.parse.quote(args.task_id)}", token,
                       query=task_query(args.task_id, args.workspace),
                       body={"markdown_content": text})
    if args.json:
        print(json.dumps(task, indent=2, ensure_ascii=False))
        return
    task = task or {}
    ids = " · ".join(x for x in (task.get("custom_id"), task.get("id")) if x) or args.task_id
    print(f"updated {ids} · {task.get('url', '')} · {len(text)} chars")


# ---------- argument parsing ----------

ROOT_EPILOG = f"""\
token setup:
  The tool needs a ClickUp personal API token (starts with pk_; ClickUp: avatar >
  Settings > Apps > API Token). It is looked up in this order:
    1. environment variable {TOKEN_ENV}
    2. first line of the file ~/.config/clickup-cli/token
         Windows (PowerShell/cmd): %USERPROFILE%\\.config\\clickup-cli\\token
         Git Bash:                 ~/.config/clickup-cli/token (the same file)
         WSL:                      ~/.config/clickup-cli/token (install.sh links it
                                   to the Windows file)
  The token is never printed, not even in errors or --json output.

task ids:
  A custom id such as DEV-1234 (letters, dash, digits) is sent with
  custom_task_ids=true&team_id=<workspace>. Anything else, such as 869abc123
  (the id in https://app.clickup.com/t/869abc123), is sent as ClickUp's
  internal id.

output:
  Default output is compact and human-readable. --json prints the raw API
  response instead (pretty-printed JSON).

exit codes:
  0 success · 1 ClickUp API or network error · 2 usage error or bad input
  3 no API token configured

examples:
  clickup task get DEV-1234
  clickup task get DEV-1234 --description-only > DEV-1234.md
  clickup task update DEV-1234 --markdown-file DEV-1234.md
"""


HelpFormatter = argparse.RawDescriptionHelpFormatter


def add_common(parser):
    # SUPPRESS keeps a flag given at the root level from being reset by the subcommand default.
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="print the raw ClickUp API response as JSON instead of the compact view")
    parser.add_argument("--workspace", default=argparse.SUPPRESS, metavar="ID",
                        help=f"ClickUp workspace (team) id used for custom ids"
                             f" (default {DEFAULT_WORKSPACE}, or env {WORKSPACE_ENV})")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="clickup",
        description="Read and update ClickUp tasks from the command line (ClickUp API v2).",
        epilog=ROOT_EPILOG, formatter_class=HelpFormatter)
    parser.add_argument("--json", action="store_true", default=False,
                        help="print the raw ClickUp API response as JSON instead of the compact view")
    parser.add_argument("--workspace", default=os.environ.get(WORKSPACE_ENV, DEFAULT_WORKSPACE),
                        metavar="ID",
                        help=f"ClickUp workspace (team) id used for custom ids"
                             f" (default {DEFAULT_WORKSPACE}, or env {WORKSPACE_ENV})")
    groups = parser.add_subparsers(dest="group", metavar="COMMAND", required=True)

    task = groups.add_parser("task", help="read or update a task",
                             description="Read or update a ClickUp task.",
                             epilog="examples:\n  clickup task get DEV-1234\n"
                                    "  clickup task update DEV-1234 --markdown-file desc.md",
                             formatter_class=HelpFormatter)
    task_cmds = task.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    get = task_cmds.add_parser(
        "get", help="show a task: status, tags, checklists, attachments, description",
        description="Show a task: ids, status, title, URL, list, tags, checklists (with checklist"
                    " and item ids), attachments and the markdown description.",
        epilog="examples:\n"
               "  clickup task get DEV-1234\n"
               "  clickup task get DEV-1234 --description-only > DEV-1234.md\n"
               "  clickup task get DEV-1234 --download-attachments ./attachments",
        formatter_class=HelpFormatter)
    get.add_argument("task_id", metavar="TASK_ID", help="custom id (DEV-1234) or internal id (869abc123)")
    view = get.add_mutually_exclusive_group()
    view.add_argument("--no-description", action="store_true", help="omit the description")
    view.add_argument("--description-only", action="store_true",
                      help="print only the markdown description (for piping into a file)")
    get.add_argument("--attachment-urls", action="store_true",
                     help="also print each attachment's pre-signed download URL"
                          " (single-use, expires soon)")
    get.add_argument("--download-attachments", metavar="DIR",
                     help="download every attachment into DIR (created if missing); fails if a"
                          " download is HTML or its size does not match")
    add_common(get)
    get.set_defaults(func=cmd_task_get)

    update = task_cmds.add_parser(
        "update", help="replace a task's description with markdown from a file or stdin",
        description="Replace a task's whole description with the given markdown. The text is sent"
                    " exactly as given; ClickUp treats every newline as a paragraph break, so do"
                    " not hard-wrap it.",
        epilog="examples:\n"
               "  clickup task update DEV-1234 --markdown-file DEV-1234.md\n"
               "  cat DEV-1234.md | clickup task update DEV-1234 --markdown-file -",
        formatter_class=HelpFormatter)
    update.add_argument("task_id", metavar="TASK_ID", help="custom id (DEV-1234) or internal id (869abc123)")
    update.add_argument("--markdown-file", required=True, metavar="PATH",
                        help="UTF-8 markdown file with the new description; - reads stdin")
    add_common(update)
    update.set_defaults(func=cmd_task_update)
    return parser


def configure_streams():
    for stream in (sys.stdout, sys.stderr):
        try:
            # newline="\n" keeps output identical on Windows, so a piped description round-trips.
            stream.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, ValueError):
            pass


def main(argv=None):
    configure_streams()
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except CliError as exc:
        print(scrub(exc), file=sys.stderr)
        return exc.exit_code
    except json.JSONDecodeError as exc:
        print(scrub(f"error: ClickUp returned invalid JSON: {exc}"), file=sys.stderr)
        return EXIT_API
    except KeyboardInterrupt:
        return 130
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
