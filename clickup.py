#!/usr/bin/env python3
"""clickup — a compact command-line client for the ClickUp REST API (v2)."""

import argparse
import difflib
import json
import mimetypes
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

API_BASE = "https://api.clickup.com/api/v2"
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


def tags_file_path():
    return Path.home() / ".config" / "clickup-cli" / "tags.json"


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


def need_workspace(workspace):
    if not workspace:
        raise CliError(f"error: no ClickUp workspace id; set {WORKSPACE_ENV} or pass --workspace ID\n"
                       "hint: it is the number after app.clickup.com/ in the URL of your ClickUp home page",
                       EXIT_USAGE)
    return workspace


def task_query(task_id, workspace):
    if is_custom_id(task_id):
        return {"custom_task_ids": "true", "team_id": need_workspace(workspace)}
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


def api_request(method, path, token, query=None, body=None, raw=None):
    """`body` is sent as JSON; `raw` is a ready-made `(bytes, content_type)` pair instead."""
    assert body is None or raw is None, "pass body or raw, not both"
    url = API_BASE + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = None
    headers = {"Authorization": token, "Accept": "application/json", "User-Agent": "clickup-cli"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif raw is not None:
        data, headers["Content-Type"] = raw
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


# ---------- shared helpers ----------

def add_task_id(parser):
    parser.add_argument("task_id", metavar="TASK_ID",
                        help="custom id (DEV-1234) or internal id (869abc123)")


def path_part(value):
    """URL-encode a value placed in a path segment; tag names contain spaces or '/'."""
    return urllib.parse.quote(str(value), safe="")


def print_json(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def print_delete_record(header, lines, as_json):
    # Flushed before the DELETE so a killed process still leaves the record; stderr under --json
    # keeps stdout a single JSON document.
    out = sys.stderr if as_json else sys.stdout
    print(header, file=out)
    for line in lines:
        print(line, file=out)
    out.flush()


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


# ---------- comment rich text ----------

# ClickUp comments are a list of segments `{text, attributes}`; list and code-block formatting sits
# on the "\n" segment that ends the line, mentions are `{"type": "tag", "user": {"id": N}}`.

_LIST_LINE = [
    (re.compile(r"[-*] \[ \] "), "unchecked"),
    (re.compile(r"[-*] \[[xX]\] "), "checked"),
    (re.compile(r"[-*] "), "bullet"),
    (re.compile(r"\d+\. "), "ordered"),
]
_LIST_PREFIX = {"unchecked": "- [ ] ", "checked": "- [x] ", "bullet": "- "}
_CODE_BLOCK = {"code-block": {"code-block": "plain"}}
_LINK = re.compile(r"\[([^\]]+)\]\((\S+?)\)")
_TASK_REF = re.compile(r"([@!])task\[([^\]\s][^\]]*)\]")


def _flanked(line, start, end):
    """True when a `*`/`_` pair opening at `start` and closing at `end` wraps a whole word run."""
    inner = line[start + 1:end]
    before = line[start - 1] if start else " "
    after = line[end + 1] if end + 1 < len(line) else " "
    return (inner and not inner[0].isspace() and not inner[-1].isspace()
            and not before.isalnum() and not after.isalnum())


def task_mention_segment(task_id, team_id):
    return {"text": task_id, "type": "task_mention",
            "task_mention": {"task_id": task_id, "team_id": str(team_id)}}


def task_preview_segment(task_id):
    # The UI's own shape; without `text` and `entity` ClickUp stores it but draws no card.
    return {"text": f"Task preview {task_id}", "type": "link_preview",
            "link_preview": {"url": f"https://app.clickup.com/t/{task_id}",
                             "entity": f"task:{task_id}"}}


def _inline(line, resolve, resolve_task):
    segments, plain, i = [], "", 0

    def emit(segment):
        nonlocal plain
        if plain:
            segments.append({"text": plain})
            plain = ""
        segments.append(segment)

    while i < len(line):
        ch = line[i]
        if ch == "`":
            end = line.find("`", i + 1)
            if end > i + 1:
                emit({"text": line[i + 1:end], "attributes": {"code": True}})
                i = end + 1
                continue
        elif line.startswith("**", i):
            end = line.find("**", i + 2)
            inner = line[i + 2:end]
            if end > i + 2 and not inner[0].isspace() and not inner[-1].isspace():
                emit({"text": inner, "attributes": {"bold": True}})
                i = end + 2
                continue
        elif ch in "*_":
            end = line.find(ch, i + 1)
            if end > i + 1 and _flanked(line, i, end):
                emit({"text": line[i + 1:end], "attributes": {"italic": True}})
                i = end + 1
                continue
        elif ch in "@!" and _TASK_REF.match(line, i):
            m = _TASK_REF.match(line, i)
            task_id, team_id = resolve_task(m.group(2).strip())
            emit(task_mention_segment(task_id, team_id) if m.group(1) == "@"
                 else task_preview_segment(task_id))
            i = m.end()
            continue
        elif line.startswith("@[", i):
            end = line.find("]", i + 2)
            if end > i + 2:
                emit({"type": "tag", "user": {"id": resolve(line[i + 2:end].strip())}})
                i = end + 1
                continue
        elif ch == "[" and not plain.endswith("!"):
            m = _LINK.match(line, i)
            if m:
                emit({"text": m.group(1), "attributes": {"link": m.group(2)}})
                i = m.end()
                continue
        plain += ch
        i += 1
    if plain:
        segments.append({"text": plain})
    return segments


def _closing_fence(lines, start):
    for j in range(start + 1, len(lines)):
        if lines[j].startswith("```"):
            return j
    return None


def markdown_to_blocks(text, resolve, resolve_task):
    """Convert a markdown subset to ClickUp comment segments; anything else stays literal text.

    `resolve(value) -> int` turns the inside of an `@[...]` mention into a ClickUp user id;
    `resolve_task(value) -> (task_id, team_id)` does the same for `@task[...]` / `!task[...]`.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    segments = []
    i = 0
    while i < len(lines):
        line = lines[i]
        end = _closing_fence(lines, i) if line.startswith("```") else None
        if end is not None:
            for code in lines[i + 1:end]:
                if code:
                    segments.append({"text": code})
                segments.append({"text": "\n", "attributes": dict(_CODE_BLOCK)})
            i = end + 1
            continue
        attributes = None
        for pattern, kind in _LIST_LINE:
            m = pattern.match(line)
            if m:
                line, attributes = line[m.end():], {"list": {"list": kind}}
                break
        segments.extend(_inline(line, resolve, resolve_task))
        segments.append({"text": "\n", "attributes": attributes} if attributes else {"text": "\n"})
        i += 1
    merged = []
    for seg in segments:
        if (merged and set(seg) == {"text"} and set(merged[-1]) == {"text"}):
            merged[-1] = {"text": merged[-1]["text"] + seg["text"]}
        else:
            merged.append(seg)
    return merged


def _tag_name(segment, fallback):
    user = segment.get("user") or {}
    if user.get("username"):
        return "@" + user["username"]
    if segment.get("text", "").startswith("@"):
        return segment["text"]
    if fallback:
        return "@" + fallback
    return f"@{user['id']}" if user.get("id") else "@(mention)"


def bare_tag_names(comment):
    """Names of mentions whose segment carries no user, read from the end of `comment_text`.

    ClickUp stores a mention posted on create as a bare `{"type": "tag"}` and appends
    "@<username>" per mention to `comment_text` after the plain text.
    """
    blocks = comment.get("comment") or []
    bare = sum(1 for b in blocks if b.get("type") == "tag" and not b.get("user") and not b.get("text"))
    plain = "".join(b.get("text", "") for b in blocks if b.get("type") != "tag")
    text = comment.get("comment_text") or ""
    if not bare or not text.startswith(plain):
        return []
    names = text[len(plain):].split("@")
    if names[0] != "" or len(names) - 1 != bare:
        return []
    return names[1:]


def _inline_markdown(segment, names):
    if segment.get("type") == "tag":
        bare = not segment.get("user") and not segment.get("text")
        return _tag_name(segment, names.pop(0) if bare and names else None)
    if segment.get("type") == "emoticon":
        try:
            return chr(int((segment.get("emoticon") or {}).get("code", ""), 16))
        except (TypeError, ValueError):
            return segment.get("text", "")
    if segment.get("type") == "task_mention":
        return f"@task[{(segment.get('task_mention') or {}).get('task_id') or segment.get('text', '?')}]"
    if segment.get("type") == "link_preview":
        preview = segment.get("link_preview") or {}
        entity = preview.get("entity") or ""
        if entity.startswith("task:"):
            return f"!task[{entity[len('task:'):]}]"
        return preview.get("url") or segment.get("text", "")
    text = segment.get("text", "")
    attrs = segment.get("attributes") or {}
    if not text:
        return ""
    if attrs.get("code"):
        text = f"`{text}`"
    if attrs.get("italic"):
        text = f"*{text}*"
    if attrs.get("bold"):
        text = f"**{text}**"
    if attrs.get("link"):
        text = f"[{text}]({attrs['link']})"
    return text


def blocks_to_text(segments, names=()):
    """Render comment segments back to the markdown subset `markdown_to_blocks` reads."""
    names = list(names)
    lines, current = [], ""
    for seg in segments or []:
        attrs = seg.get("attributes") or {}
        text = seg.get("text", "")
        if seg.get("type") is not None or "\n" not in text:
            current += _inline_markdown(seg, names)
            continue
        kind = None
        if "code-block" in attrs:
            kind = "code"
        elif isinstance(attrs.get("list"), dict):
            kind = attrs["list"].get("list")
        pieces = text.split("\n")
        for n, piece in enumerate(pieces[:-1]):
            current += _inline_markdown(dict(seg, text=piece), names)
            lines.append((kind if n == len(pieces) - 2 else None, current))
            current = ""
        current += _inline_markdown(dict(seg, text=pieces[-1]), names)
    out, ordered, in_code = [], 0, False
    for kind, content in lines:
        if in_code and kind != "code":
            out.append("```")
            in_code = False
        if kind == "code" and not in_code:
            out.append("```")
            in_code = True
        ordered = ordered + 1 if kind == "ordered" else 0
        if kind == "ordered":
            out.append(f"{ordered}. {content}")
        else:
            out.append(_LIST_PREFIX.get(kind, "") + content)
    if in_code:
        out.append("```")
    text = "".join(line + "\n" for line in out)
    return text + current


def _count(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def format_comment(comment):
    try:
        date = time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(comment.get("date")) / 1000)) + " UTC"
    except (TypeError, ValueError):
        date = "?"
    parts = [f"[comment {comment.get('id')}] {(comment.get('user') or {}).get('username', '?')}",
             date]
    if comment.get("resolved"):
        parts.append("resolved")
    if comment.get("assignee"):
        parts.append(f"assigned {comment['assignee'].get('username') or comment['assignee'].get('id')}")
    replies = _count(comment.get("reply_count"))
    if replies:
        parts.append(f"{replies} {'reply' if replies == 1 else 'replies'}")
    body = blocks_to_text(comment.get("comment"), bare_tag_names(comment))
    if not body.strip():
        body = comment.get("comment_text") or ""
    lines = [" · ".join(parts)]
    lines += [f"  {line}" if line else "" for line in body.rstrip("\n").split("\n")]
    return lines


# ---------- users ----------

USER_HINT = "hint: use @[me] or a numeric ClickUp user id"


def _describe_member(user):
    email = f" <{user['email']}>" if user.get("email") else ""
    return f"{user.get('username') or '?'}{email} (id {user.get('id')})"


def _cached_token(cache):
    if "token" not in cache:
        cache["token"] = load_token()
    return cache["token"]


def user_resolver(workspace):
    """Return `resolve(value) -> int` for `me`, a numeric id, or a member's email or username.

    The token is loaded, and GET /user and GET /team are called, only when a value needs them,
    and each at most once.
    """
    cache = {}

    def token():
        return _cached_token(cache)

    def members(value):
        if "members" not in cache:
            need_workspace(workspace)
            try:
                teams = (api_request("GET", "/team", token()) or {}).get("teams") or []
            except ApiError as exc:
                if exc.status not in (401, 403):
                    raise
                raise CliError(f"error: cannot look up user '{value}': the workspace member list"
                               f" was refused ({str(exc)[len('error: '):]})\n{USER_HINT}",
                               EXIT_USAGE)
            team = next((t for t in teams if str(t.get("id")) == str(workspace)), {})
            cache["members"] = [m["user"] for m in team.get("members") or []
                                if isinstance(m, dict) and isinstance(m.get("user"), dict)]
        if not cache["members"]:
            raise CliError(f"error: cannot look up user '{value}': this token sees no members of"
                           f" workspace {workspace} (a guest's token cannot list them)\n{USER_HINT}",
                           EXIT_USAGE)
        return cache["members"]

    def resolve(value):
        value = value.strip()
        if value.lower() == "me":
            if "me" not in cache:
                cache["me"] = int(api_request("GET", "/user", token())["user"]["id"])
            return cache["me"]
        if value.isdigit():
            return int(value)
        users = members(value)
        wanted = value.casefold()
        found = ([u for u in users if (u.get("email") or "").casefold() == wanted]
                 or [u for u in users if u.get("username") == value]
                 or [u for u in users if (u.get("username") or "").casefold() == wanted])
        if len(found) == 1:
            return int(found[0]["id"])
        if found:
            lines = [f"error: '{value}' matches {len(found)} members of workspace {workspace};"
                     " use the numeric id"]
            lines += [f"hint: {_describe_member(u)}" for u in found[:5]]
            raise CliError("\n".join(lines), EXIT_USAGE)
        by_key = {}
        for u in users:
            for key in (u.get("username"), u.get("email")):
                if key:
                    by_key.setdefault(key.casefold(), u)
        close = difflib.get_close_matches(wanted, list(by_key), n=5, cutoff=0.5)
        near = list({id(by_key[k]): by_key[k] for k in close}.values())
        lines = [f"error: no member of workspace {workspace} matches '{value}'"]
        lines += [f"hint: did you mean {_describe_member(u)}" for u in near]
        lines.append(USER_HINT.replace("hint: use", "hint: or use"))
        raise CliError("\n".join(lines), EXIT_USAGE)

    return resolve


# ---------- linked tasks ----------

def parse_task_ref(value):
    """`(task id, workspace or None)` from a task URL, a custom id or an internal id."""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https"):
        return value, None
    parts = [p for p in parsed.path.split("/") if p]
    rest = parts[parts.index("t") + 1:] if "t" in parts else []
    if len(rest) == 1:
        return rest[0], None
    if len(rest) == 2:  # /t/<workspace>/<custom id>
        return rest[1], rest[0]
    raise CliError(f"error: '{value}' is not a ClickUp task URL (https://app.clickup.com/t/...)",
                   EXIT_USAGE)


def task_resolver(workspace):
    """Return `resolve(value) -> (internal task id, workspace id)`, reading each task once.

    The task is always read, so a wrong id fails here instead of posting a broken link.
    """
    cache = {}

    def resolve(value):
        task_id, team = parse_task_ref(value)
        team = team or workspace
        key = (task_id, team)
        if key not in cache:
            try:
                task = api_request("GET", f"/task/{path_part(task_id)}", _cached_token(cache),
                                   query=task_query(task_id, team)) or {}
            except ApiError as exc:
                # Only "no such task" is the user's input; a rate limit or outage stays exit 1.
                code = EXIT_USAGE if exc.status in (401, 404) else EXIT_API
                raise CliError(f"error: cannot link task '{value}': {str(exc)[len('error: '):]}",
                               code)
            cache[key] = (str(task.get("id") or task_id), str(task.get("team_id") or team))
        return cache[key]

    return resolve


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


def build_multipart(field, filename, data, mime):
    """Return `(body, content_type)` for a multipart/form-data upload of one file."""
    boundary = uuid.uuid4().hex
    name = os.path.basename(filename).replace("\r", "").replace("\n", "").replace("\\", "\\\\").replace('"', '\\"')
    head = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n").encode("utf-8")
    body = head + data + f"\r\n--{boundary}--\r\n".encode("ascii")
    return body, f"multipart/form-data; boundary={boundary}"


def cmd_attachment_upload(args):
    path = Path(args.path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise CliError(f"error: cannot read {args.path}: {exc.strerror or exc}", EXIT_USAGE)
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    token = load_token()
    resp = api_request("POST", f"/task/{path_part(args.task_id)}/attachment", token,
                       query=task_query(args.task_id, args.workspace),
                       raw=build_multipart("attachment", path.name, data, mime))
    if args.json:
        print_json(resp)
        return
    resp = resp or {}
    print(f"uploaded {resp.get('title', path.name)} · attachment {resp.get('id', '?')}"
          f" · {resp.get('url', '(no url)')}")


# ---------- commands ----------

def find_checklist(task, checklist_id):
    for cl in task.get("checklists") or []:
        if cl.get("id") == checklist_id:
            return cl
    available = ", ".join(f"{cl.get('name', '')} [{cl.get('id')}]"
                          for cl in task.get("checklists") or [])
    hint = (f"\nhint: checklists on the task: {available}" if available
            else "\nhint: run `clickup task get TASK_ID` to find checklists")
    raise CliError(f"error: checklist {checklist_id} is not on the task{hint}", EXIT_USAGE)


def find_item(task, item_id):
    for cl in task.get("checklists") or []:
        for item in flatten_items(cl.get("items") or []):
            if item.get("id") == item_id:
                return cl, item
    raise CliError(
        f"error: item {item_id} is not on any checklist of the task"
        "\nhint: run `clickup task get TASK_ID` (item ids appear in the checklist listing)",
        EXIT_USAGE)


def item_subtree(checklist, item):
    """Wrap `item` and all of its descendants as a synthetic checklist for format_checklist."""
    all_items = flatten_items(checklist.get("items") or [])
    ids = {i.get("id") for i in all_items}
    children = {}
    for i in all_items:
        parent = i.get("parent") if i.get("parent") in ids else None
        children.setdefault(parent, []).append(i)
    for siblings in children.values():
        siblings.sort(key=lambda i: i.get("orderindex") or 0)
    subtree = []
    def walk(item_id):
        for child in children.get(item_id, []):
            subtree.append(child)
            walk(child.get("id"))
    walk(item.get("id"))
    rendered = dict(item)
    # The item's original parent is outside the subtree, so drop children and force parent=None
    # to make it render as a root in format_checklist.
    rendered["parent"] = None
    rendered["children"] = []
    return {"name": checklist.get("name", ""), "id": checklist.get("id"),
            "items": [rendered] + subtree}


def get_task(task_id, workspace, token):
    query = dict(task_query(task_id, workspace), include_markdown_description="true")
    return api_request("GET", f"/task/{urllib.parse.quote(task_id)}", token, query=query)


def cmd_task_get(args):
    token = load_token()
    task = get_task(args.task_id, args.workspace, token)
    machine_output = args.json or args.description_only
    if args.json:
        print_json(task)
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


def read_markdown(path, empty_message="error: refusing to push an empty description (it would"
                                      " wipe the task's description)"):
    try:
        raw = sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()
    except OSError as exc:
        raise CliError(f"error: cannot read {path}: {exc.strerror}", EXIT_USAGE)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CliError(f"error: {path if path != '-' else 'stdin'} is not valid UTF-8", EXIT_USAGE)
    if not text.strip():
        raise CliError(empty_message, EXIT_USAGE)
    return text


def cmd_task_update(args):
    text = read_markdown(args.markdown_file)
    token = load_token()
    # The API accepts a PUT by custom id (live-tested), so no lookup of the internal id is needed.
    task = api_request("PUT", f"/task/{urllib.parse.quote(args.task_id)}", token,
                       query=task_query(args.task_id, args.workspace),
                       body={"markdown_content": text})
    if args.json:
        print_json(task)
        return
    task = task or {}
    ids = " · ".join(x for x in (task.get("custom_id"), task.get("id")) if x) or args.task_id
    print(f"updated {ids} · {task.get('url', '')} · {len(text)} chars")


# ---------- tags commands ----------

# The Space's tag list is saved locally by the user (`tags set`) instead of read from
# GET /space/{id}/tag, because a guest's token gets ACCESS_015 on every Space endpoint.
# A member's token can read it, and `tags add` checks it there (see live_space_tags).

def set_hint(target):
    return (f"set it again with the current tags: clickup tags set {target} NAME [NAME ...]"
            f"  (or --file PATH, one name per line)")


def load_saved_tags():
    path = tags_file_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise CliError(f"error: cannot read the saved tags file {path}: {exc}"
                       f"\nhint: fix or delete it, then {set_hint('TASK_ID')}", EXIT_USAGE)
    spaces = data.get("spaces") if isinstance(data, dict) else None
    return spaces if isinstance(spaces, dict) else {}


def saved_tags_for(space_id, target):
    entry = load_saved_tags().get(str(space_id))
    if not isinstance(entry, dict) or not entry.get("tags"):
        raise CliError(f"error: no saved tag list for Space {space_id}"
                       f"\nhint: {set_hint(target)}", EXIT_USAGE)
    tags = entry["tags"]
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise CliError(f"error: the saved tag list for Space {space_id} in {tags_file_path()}"
                       f" is not a list of names\nhint: {set_hint(target)}", EXIT_USAGE)
    return entry


def live_space_tags(space_id, token):
    """Casefolded names of the Space's tags, or None when the token cannot read them.

    A member's token that adds a name the Space lacks makes ClickUp create that Space tag,
    so `tags add` must refuse such names before posting; a guest's token gets ACCESS_081 instead.
    """
    try:
        resp = api_request("GET", f"/space/{path_part(space_id)}/tag", token) or {}
    except ApiError as exc:
        if exc.ecode != "ACCESS_015":
            raise
        return None
    return {(t.get("name") or "").casefold() for t in resp.get("tags") or [] if isinstance(t, dict)}


def task_space_id(task):
    space_id = (task.get("space") or {}).get("id")
    if not space_id:
        raise CliError("error: the task has no Space id; can't resolve its tags", EXIT_API)
    return str(space_id)


def _stripped_names(raw):
    out = []
    seen = set()
    for n in (n.strip() for n in raw):
        if n and n.casefold() not in seen:
            seen.add(n.casefold())
            out.append(n)
    if not out:
        raise CliError("error: no tag names provided (empty after stripping)", EXIT_USAGE)
    return out


def cmd_tags_set(args):
    names = list(args.names)
    if args.file:
        try:
            raw = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
            names += raw.decode("utf-8-sig").splitlines()
        except OSError as exc:
            raise CliError(f"error: cannot read {args.file}: {exc.strerror}", EXIT_USAGE)
        except UnicodeDecodeError:
            raise CliError(f"error: {args.file} is not valid UTF-8", EXIT_USAGE)
    unique = {}
    for name in _stripped_names(names):
        unique.setdefault(name.casefold(), name)
    token = load_token()
    space_id = task_space_id(get_task(args.task_id, args.workspace, token))
    spaces = load_saved_tags()
    entry = {"tags": sorted(unique.values(), key=str.casefold),
             "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    spaces[space_id] = entry
    path = tags_file_path()
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"spaces": spaces}, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise CliError(f"error: cannot write {path}: {exc.strerror}", EXIT_USAGE)
    if args.json:
        print_json(dict(entry, space_id=space_id))
        return
    print(f"saved {len(entry['tags'])} tags for Space {space_id} in {path}")


def cmd_tags_list(args):
    if (args.task_id and args.space) or (not args.task_id and not args.space):
        raise CliError(
            "error: 'clickup tags list' takes exactly one of TASK_ID or --space ID",
            EXIT_USAGE)
    space_id = args.space
    if args.task_id:
        space_id = task_space_id(get_task(args.task_id, args.workspace, load_token()))
    entry = saved_tags_for(space_id, args.task_id or "TASK_ID")
    if args.json:
        print_json(dict(entry, space_id=str(space_id)))
        return
    print(f"Space {space_id}: {len(entry['tags'])} saved tags (saved {entry.get('saved_at', '?')})")
    for name in entry["tags"]:
        print(name)


def cmd_tags_add(args):
    cleaned = _stripped_names(args.names)
    token = load_token()
    task = get_task(args.task_id, args.workspace, token)
    space_id = task_space_id(task)
    saved = {n.casefold(): n for n in saved_tags_for(space_id, args.task_id)["tags"]}
    missing = [n for n in cleaned if n.casefold() not in saved]
    if missing:
        err = [f"error: no tag named '{n}' in the saved tag list for Space {space_id}"
               for n in missing]
        close = difflib.get_close_matches(missing[0], list(saved.values()), n=3, cutoff=0.5)
        if close:
            err.append(f"hint: closest: {', '.join(close)}"
                       f" · list all: clickup tags list {args.task_id}")
        err.append(f"hint: if the tag exists in ClickUp, the saved list is stale;"
                   f" {set_hint(args.task_id)}")
        raise CliError("\n".join(err), EXIT_USAGE)
    live = live_space_tags(space_id, token)
    if live is not None:
        gone = [saved[n.casefold()] for n in cleaned if n.casefold() not in live]
        if gone:
            err = [f"error: '{n}' is in the saved tag list but not among Space {space_id}'s tags"
                   for n in gone]
            err.append(f"hint: it was probably renamed or deleted in the Space, so the saved list"
                       f" is stale; {set_hint(args.task_id)}")
            raise CliError("\n".join(err), EXIT_API)
    responses = []
    try:
        for name in cleaned:
            canonical = saved[name.casefold()]
            path = f"/task/{path_part(args.task_id)}/tag/{path_part(canonical)}"
            try:
                resp = api_request("POST", path, token,
                                   query=task_query(args.task_id, args.workspace))
            except ApiError as exc:
                # ClickUp answers ACCESS_081 when a guest adds a tag the Space doesn't have.
                if exc.ecode != "ACCESS_081":
                    raise
                raise CliError(
                    f"{exc}\nhint: '{canonical}' is in the saved tag list but ClickUp refused"
                    f" it; it was probably renamed or deleted in the Space, so the saved list"
                    f" is stale; {set_hint(args.task_id)}", EXIT_API)
            responses.append(resp)
            if not args.json:
                print(f"added tag '{canonical}' to {args.task_id}")
    except CliError:
        if args.json and responses:
            print_json(responses)
        raise
    if args.json:
        print_json(responses)


def cmd_tags_remove(args):
    token = load_token()
    task = get_task(args.task_id, args.workspace, token)
    task_lookup = {}
    for t in (task.get("tags") or []):
        n = t.get("name")
        if n:
            task_lookup[n.casefold()] = n
    cleaned = _stripped_names(args.names)
    missing = [n for n in cleaned if n.casefold() not in task_lookup]
    if missing:
        current = ", ".join(sorted(task_lookup.values(), key=str.casefold)) or "(none)"
        err = [f"error: tag '{n}' is not on {args.task_id}" for n in missing]
        err.append(f"hint: current tags on {args.task_id}: {current}")
        raise CliError("\n".join(err), EXIT_USAGE)
    responses = []
    try:
        for name in cleaned:
            canonical = task_lookup[name.casefold()]
            path = f"/task/{path_part(args.task_id)}/tag/{path_part(canonical)}"
            resp = api_request("DELETE", path, token,
                               query=task_query(args.task_id, args.workspace))
            responses.append(resp)
            if not args.json:
                print(f"removed tag '{canonical}' from {args.task_id}")
    except CliError:
        if args.json and responses:
            print_json(responses)
        raise
    if args.json:
        print_json(responses)


# ---------- checklist commands ----------

def cmd_checklist_create(args):
    token = load_token()
    path = f"/task/{path_part(args.task_id)}/checklist"
    resp = api_request("POST", path, token,
                       query=task_query(args.task_id, args.workspace),
                       body={"name": args.name})
    if args.json:
        print_json(resp)
        return
    checklist_id = ((resp or {}).get("checklist") or {}).get("id")
    if checklist_id:
        print(f"created checklist '{args.name}' [checklist {checklist_id}] on {args.task_id}")
    else:
        print(f"created checklist '{args.name}' on {args.task_id}"
              " (id not returned; see clickup task get)")


def cmd_checklist_edit(args):
    body = {}
    if args.name is not None:
        body["name"] = args.name
    if args.position is not None:
        body["position"] = args.position
    if not body:
        raise CliError("error: at least one of --name or --position is required", EXIT_USAGE)
    token = load_token()
    resp = api_request("PUT", f"/checklist/{path_part(args.checklist_id)}", token, body=body)
    if args.json:
        print_json(resp)
        return
    parts = []
    if "name" in body:
        parts.append(f"name='{body['name']}'")
    if "position" in body:
        parts.append(f"position={body['position']}")
    print(f"updated checklist {args.checklist_id}: " + ", ".join(parts))


def cmd_checklist_delete(args):
    token = load_token()
    task = get_task(args.task_id, args.workspace, token)
    checklist = find_checklist(task, args.checklist_id)
    print_delete_record(f"deleting from {args.task_id}:", format_checklist(checklist), args.json)
    response = api_request("DELETE", f"/checklist/{path_part(args.checklist_id)}", token)
    if args.json:
        print_json({"deleted": checklist, "response": response})
        return
    print(f"deleted checklist {args.checklist_id}")


# ---------- item commands ----------

def _resolve_item_id(resp, name):
    items = flatten_items(((resp or {}).get("checklist") or {}).get("items") or [])
    matches = [i for i in items if i.get("name") == name]
    if not matches:
        return None
    return max(matches, key=lambda i: i.get("date_created") or 0).get("id")


def cmd_item_create(args):
    body = {"name": args.name}
    if args.assignee is not None:
        body["assignee"] = args.assignee
    token = load_token()
    path = f"/checklist/{path_part(args.checklist_id)}/checklist_item"
    resp = api_request("POST", path, token, body=body)
    if args.json:
        print_json(resp)
        return
    item_id = _resolve_item_id(resp, args.name)
    if item_id:
        print(f"created item '{args.name}' [item {item_id}] in checklist {args.checklist_id}")
    else:
        print(f"created item '{args.name}' in checklist {args.checklist_id}"
              " (id not returned; see clickup task get)")


def cmd_item_edit(args):
    body = {}
    parts = []
    if args.name is not None:
        body["name"] = args.name
        parts.append(f"name='{args.name}'")
    if args.resolved:
        body["resolved"] = True
        parts.append("resolved=true")
    elif args.unresolved:
        body["resolved"] = False
        parts.append("resolved=false")
    if args.parent is not None:
        body["parent"] = args.parent
        parts.append(f"parent={args.parent}")
    elif args.no_parent:
        body["parent"] = None
        parts.append("parent=null")
    if args.assignee is not None:
        body["assignee"] = str(args.assignee)
        parts.append(f"assignee={args.assignee}")
    elif args.no_assignee:
        body["assignee"] = None
        parts.append("assignee=null")
    if not body:
        raise CliError(
            "error: at least one change is required (--name, --resolved/--unresolved,"
            " --parent/--no-parent, --assignee/--no-assignee)", EXIT_USAGE)
    token = load_token()
    path = f"/checklist/{path_part(args.checklist_id)}/checklist_item/{path_part(args.item_id)}"
    resp = api_request("PUT", path, token, body=body)
    if args.json:
        print_json(resp)
        return
    print(f"updated item {args.item_id}: " + ", ".join(parts))


def cmd_item_delete(args):
    token = load_token()
    task = get_task(args.task_id, args.workspace, token)
    checklist, item = find_item(task, args.item_id)
    subtree = item_subtree(checklist, item)
    n_extra = max(0, len(subtree.get("items") or []) - 1)
    print_delete_record(f"deleting from {args.task_id}:", format_checklist(subtree), args.json)
    path =f"/checklist/{path_part(checklist.get('id'))}/checklist_item/{path_part(args.item_id)}"
    response = api_request("DELETE", path, token)
    if args.json:
        print_json({"deleted": subtree, "response": response})
        return
    extra = f" and {n_extra} sub-item(s)" if n_extra > 0 else ""
    print(f"deleted item {args.item_id}{extra}")


# ---------- comment commands ----------

COMMENT_PAGE = 25
MAX_COMMENT_PAGES = 400


def fetch_task_comments(task_id, workspace, token, all_pages):
    """A task's comments, newest first, and whether older ones were left unread."""
    path = f"/task/{path_part(task_id)}/comment"
    query = task_query(task_id, workspace)
    page = (api_request("GET", path, token, query=query) or {}).get("comments") or []
    comments = list(page)
    seen = {str(c.get("id")) for c in comments}
    for _ in range(MAX_COMMENT_PAGES):
        if not all_pages or len(page) < COMMENT_PAGE:
            break
        # ClickUp pages backwards from a comment: `start` and `start_id` must go together.
        last = page[-1]
        page = (api_request("GET", path, token,
                            query=dict(query, start=last.get("date"), start_id=last.get("id")))
                or {}).get("comments") or []
        new = [c for c in page if str(c.get("id")) not in seen]
        if not new:
            break
        seen.update(str(c.get("id")) for c in new)
        comments.extend(new)
    else:
        print(f"warning: stopped after {MAX_COMMENT_PAGES} pages; older comments were not read",
              file=sys.stderr)
    return comments, not all_pages and len(comments) >= COMMENT_PAGE


def fetch_replies(comment_id, token):
    path = f"/comment/{path_part(comment_id)}/reply"
    return (api_request("GET", path, token) or {}).get("comments") or []


def print_comments(comments):
    for n, comment in enumerate(reversed(comments)):
        if n:
            print()
        print("\n".join(format_comment(comment)))


def cmd_comment_list(args):
    token = load_token()
    comments, more = fetch_task_comments(args.task_id, args.workspace, token, args.all)
    if args.json:
        print_json({"comments": comments})
        return
    if not comments:
        print("(no comments)")
        return
    print_comments(comments)
    if more:
        print(f"\nshowing the newest {COMMENT_PAGE}; --all for older comments")


def cmd_comment_thread(args):
    replies = fetch_replies(args.comment_id, load_token())
    if args.json:
        print_json({"comments": replies})
        return
    if not replies:
        print("(no replies)")
        return
    print_comments(replies)


def read_comment_blocks(path, resolve, workspace):
    text = read_markdown(path, "error: refusing to post an empty comment")
    return markdown_to_blocks(text, resolve, task_resolver(workspace))


def dry_run(method, path, body):
    print_json(body)
    print(f"dry run: nothing sent ({method} {path})", file=sys.stderr)


def cmd_comment_create(args):
    if bool(args.task_id) == bool(args.reply_to):
        raise CliError("error: pass either TASK_ID (a new comment) or --reply-to COMMENT_ID"
                       " (a reply), not both or neither", EXIT_USAGE)
    resolve = user_resolver(args.workspace)
    # ClickUp appends a `comment_text` sent alongside `comment` as extra plain text.
    body = {"comment": read_comment_blocks(args.file, resolve, args.workspace),
            "notify_all": args.notify_all}
    if args.assign:
        body["assignee"] = resolve(args.assign)
    if args.reply_to:
        path, query = f"/comment/{path_part(args.reply_to)}/reply", None
    else:
        path, query = (f"/task/{path_part(args.task_id)}/comment",
                       task_query(args.task_id, args.workspace))
    if args.dry_run:
        dry_run("POST", path, body)
        return
    resp = api_request("POST", path, load_token(), query=query, body=body)
    if args.json:
        print_json(resp)
        return
    new_id = (resp or {}).get("id")
    target = f"replied to comment {args.reply_to}" if args.reply_to else f"commented on {args.task_id}"
    if new_id:
        print(f"{target} · comment {new_id}")
    else:
        where = (f"clickup comment thread {args.reply_to}" if args.reply_to
                 else f"clickup comment list {args.task_id}")
        print(f"{target} · comment id not returned; see {where}")


def cmd_comment_edit(args):
    # ClickUp's PUT leaves out-of-body fields as they are, so only the requested changes are sent.
    if args.assign and args.unassign:
        raise CliError("error: --assign and --unassign cannot be used together", EXIT_USAGE)
    resolve = user_resolver(args.workspace)
    body, changes = {}, []
    if args.file:
        body["comment"] = read_comment_blocks(args.file, resolve, args.workspace)
        changes.append("text")
    if args.resolve or args.unresolve:
        body["resolved"] = bool(args.resolve)
        changes.append(f"resolved={'true' if args.resolve else 'false'}")
    if args.assign:
        body["assignee"] = resolve(args.assign)
        changes.append(f"assignee={body['assignee']}")
    elif args.unassign:
        body["assignee"] = 0  # null is ignored; 0 clears the assignee
        changes.append("unassigned")
    if not body:
        raise CliError("error: nothing to change; pass --file, --resolve/--unresolve or"
                       " --assign/--unassign", EXIT_USAGE)
    path = f"/comment/{path_part(args.comment_id)}"
    if args.dry_run:
        dry_run("PUT", path, body)
        return
    resp = api_request("PUT", path, load_token(), body=body)
    if args.json:
        print_json(resp)
        return
    print(f"edited comment {args.comment_id}: " + ", ".join(changes))


def find_comment(args, token):
    """The comment to delete, from the task's comments (--task) or a comment's replies (--parent)."""
    if args.task:
        comments, _ = fetch_task_comments(args.task, args.workspace, token, all_pages=True)
        where = f"on {args.task}"
        hint = ("hint: a reply is not listed with the task's comments; pass --parent with the"
                " id of the comment it replies to")
    else:
        comments = fetch_replies(args.parent, token)
        where = f"under comment {args.parent}"
        hint = "hint: see clickup comment thread " + args.parent
    for comment in comments:
        if str(comment.get("id")) == args.comment_id:
            return comment, where
    raise CliError(f"error: comment {args.comment_id} not found {where}\n{hint}", EXIT_USAGE)


def cmd_comment_delete(args):
    token = load_token()
    comment, where = find_comment(args, token)
    print_delete_record(f"deleting {where}:", format_comment(comment), args.json)
    response = api_request("DELETE", f"/comment/{path_part(args.comment_id)}", token)
    if args.json:
        print_json({"deleted": comment, "response": response})
        return
    print(f"deleted comment {args.comment_id}")


# ---------- time tracking ----------

DURATION_RE = re.compile(r"^(?:(\d+(?:\.\d+)?)\s*h)?\s*(?:(\d+(?:\.\d+)?)\s*m)?$", re.IGNORECASE)
MAX_DURATION_MS = 24 * 3600 * 1000
START_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%H:%M")
EPOCH_FLOOR = datetime(1970, 1, 2)
ENTRY_HINT = "hint: time entry ids come from clickup time list"


def parse_duration(text):
    """'1h30m', '1h 30m', '90m', '1.5h' → milliseconds."""
    match = DURATION_RE.match(text.strip())
    if match and any(match.groups()):
        hours, minutes = (float(g) if g else 0.0 for g in match.groups())
        ms = round((hours * 3600 + minutes * 60) * 1000)
        if 60000 <= ms <= MAX_DURATION_MS:
            return ms
    raise CliError(f"error: bad duration '{text}' (at least 1m, at most 24h)\n"
                   "hint: use forms like 1h30m, 90m or 1.5h", EXIT_USAGE)


def _local_ms(dt):
    return int(dt.astimezone().timestamp() * 1000)


def parse_start(text):
    """Local time 'YYYY-MM-DD HH:MM', 'YYYY-MM-DDTHH:MM' or 'HH:MM' (today) → ms timestamp."""
    for fmt in START_FORMATS:
        try:
            dt = datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            dt = datetime.combine(datetime.now().date(), dt.time())
        if dt < EPOCH_FLOOR:
            break
        return _local_ms(dt)
    raise CliError(f"error: bad start time '{text}'\n"
                   "hint: local time as 'YYYY-MM-DD HH:MM', 'YYYY-MM-DDTHH:MM' or 'HH:MM' (today)",
                   EXIT_USAGE)


def parse_since(text):
    try:
        dt = datetime.strptime(text.strip(), "%Y-%m-%d")
    except ValueError:
        dt = None
    if dt is None or dt < EPOCH_FLOOR:
        raise CliError(f"error: bad --since date '{text}'\nhint: use YYYY-MM-DD", EXIT_USAGE)
    return _local_ms(dt)


def _ms(value):
    # The API sends start/end/duration as strings in reads and as ints in write responses.
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def format_ms_local(ms):
    ms = _ms(ms)
    if ms is None:
        return "?"
    try:
        return datetime.fromtimestamp(ms / 1000).astimezone().strftime("%Y-%m-%d %H:%M %z")
    except (OverflowError, OSError, ValueError):
        return "?"


def format_duration(ms):
    ms = _ms(ms)
    if ms is None:
        return "?"
    if ms < 0:
        return "running"  # a negative duration marks a timer that is still running
    if ms < 60000:
        return "<1m"
    hours, minutes = divmod(ms // 60000, 60)
    if hours and minutes:
        return f"{hours}h{minutes}m"
    return f"{hours}h" if hours else f"{minutes}m"


def entry_task_label(entry):
    task = entry.get("task") or {}
    return task.get("custom_id") or task.get("id") or "no task"


def format_time_entry(entry):
    user = (entry.get("user") or {}).get("username", "?")
    billable = "billable" if entry.get("billable") else "not billable"
    lines = [f"[entry {entry.get('id')}] {user} · {format_ms_local(entry.get('start'))}"
             f" · {format_duration(entry.get('duration'))} · {billable}"]
    if entry.get("description"):
        lines.append(f"  {entry['description']}")
    return lines


def entry_on_task(entry, task_id):
    task = entry.get("task") or {}
    if task_id == task.get("id"):
        return True
    return is_custom_id(task_id) and task_id.upper() == str(task.get("custom_id") or "").upper()


def timing_body(start, duration):
    # The ClickUp UI draws an entry's end right only after a PUT carrying all three fields;
    # the API reads back a correct end either way.
    if start + duration > time.time() * 1000 + 60000:
        raise CliError(f"error: the entry would end in the future ({format_ms_local(start + duration)})\n"
                       "hint: --start is local time; an HH:MM start means today", EXIT_USAGE)
    return {"start": start, "end": start + duration, "duration": duration}


def time_path(workspace, entry_id=None):
    path = f"/team/{path_part(need_workspace(workspace))}/time_entries"
    return f"{path}/{path_part(entry_id)}" if entry_id else path


def entry_not_found(entry_id):
    return CliError(f"error: time entry {entry_id} not found\n{ENTRY_HINT}", EXIT_USAGE)


def get_time_entry(entry_id, workspace, token):
    # A wrong or deleted entry id is HTTP 200 with "data": null, not an error.
    entry = (api_request("GET", time_path(workspace, entry_id), token) or {}).get("data")
    if not isinstance(entry, dict):
        raise entry_not_found(entry_id)
    return entry


def cmd_time_list(args):
    query = {"task_id": args.task_id, **task_query(args.task_id, args.workspace)}
    if args.since:
        query["start_date"] = parse_since(args.since)
        query["end_date"] = int(time.time() * 1000)
    resp = api_request("GET", time_path(args.workspace), load_token(), query=query)
    entries = (resp or {}).get("data") or []
    # ClickUp ignores a task_id filter it cannot resolve and returns all your entries instead.
    if entries and not any(entry_on_task(e, args.task_id) for e in entries):
        raise CliError(f"error: task {args.task_id} not found (ClickUp returned your entries on"
                       " other tasks)\nhint: check the id with clickup task get", EXIT_USAGE)
    if args.json:
        print_json(resp)
        return
    entries = [e for e in entries if entry_on_task(e, args.task_id)]
    window = f"since {args.since}" if args.since else "in the last 30 days"
    if not entries:
        print(f"no time entries by you on {args.task_id} {window}")
        return
    for entry in entries:
        for line in format_time_entry(entry):
            print(line)
    done = [_ms(e.get("duration")) or 0 for e in entries]
    running = sum(1 for d in done if d < 0)
    total = sum(d for d in done if d > 0)
    extra = f", {running} running" if running else ""
    print(f"total: {format_duration(total) if total else '0m'} in {len(entries)} entries {window}{extra}")


def cmd_time_add(args):
    duration = parse_duration(args.duration)
    if args.start:
        start = parse_start(args.start)
    else:
        # Ends at the current whole minute: `list` shows only entries ended by ClickUp's own
        # clock, and a local clock a few seconds ahead would hide a just-added entry.
        start = int(time.time() // 60) * 60000 - duration
    timing = timing_body(start, duration)
    body = {"tid": args.task_id, **timing}
    if args.description is not None:
        body["description"] = args.description
    if args.billable:
        body["billable"] = True
    token = load_token()
    try:
        resp = api_request("POST", time_path(args.workspace), token,
                           query=task_query(args.task_id, args.workspace), body=body)
    except ApiError as exc:
        if exc.ecode == "TIMEENTRY_053":
            raise CliError(f"{exc}\nhint: this usually means a wrong task id", EXIT_USAGE)
        raise
    entry_id = ((resp or {}).get("data") or {}).get("id")
    if entry_id:
        # A created entry shows in the ClickUp UI as ending at 2:00 am until this PUT.
        try:
            api_request("PUT", time_path(args.workspace, entry_id), token, body=timing)
        except ApiError as exc:
            raise CliError(f"{exc}\nhint: entry {entry_id} was created; the ClickUp UI may show"
                           f" its end wrong until clickup time edit {entry_id} --duration ...",
                           EXIT_API)
    if args.json:
        print_json(resp)
        return
    what = f"added {format_duration(duration)} to {args.task_id}, starting {format_ms_local(start)}"
    if entry_id:
        print(f"{what} [entry {entry_id}]")
    else:
        print(f"{what} (id not returned; see clickup time list {args.task_id})")


def cmd_time_edit(args):
    body, parts = {}, []
    duration = parse_duration(args.duration) if args.duration is not None else None
    start = parse_start(args.start) if args.start is not None else None
    if duration is not None:
        parts.append(f"duration={format_duration(duration)}")
    if start is not None:
        parts.append(f"start={format_ms_local(start)}")
    if args.description is not None:
        body["description"] = args.description
        parts.append(f"description='{args.description}'")
    if args.billable:
        body["billable"] = True
        parts.append("billable=true")
    elif args.no_billable:
        body["billable"] = False
        parts.append("billable=false")
    if not parts:
        raise CliError("error: at least one change is required (--duration, --start,"
                       " --description, --billable/--no-billable)", EXIT_USAGE)
    token = load_token()
    # ClickUp accepts a PUT to a deleted entry and reports success; only the GET refuses it.
    entry = get_time_entry(args.entry_id, args.workspace, token)
    if duration is not None or start is not None:
        old_duration, old_start = _ms(entry.get("duration")), _ms(entry.get("start"))
        if old_duration is None or old_duration < 0 or old_start is None:
            raise CliError(f"error: time entry {args.entry_id} is a running timer\n"
                           "hint: stop the timer in ClickUp first", EXIT_USAGE)
        body.update(timing_body(old_start if start is None else start,
                                old_duration if duration is None else duration))
    resp = api_request("PUT", time_path(args.workspace, args.entry_id), token, body=body)
    if args.json:
        print_json(resp)
        return
    print(f"updated entry {args.entry_id}: " + ", ".join(parts))


def cmd_time_delete(args):
    token = load_token()
    entry = get_time_entry(args.entry_id, args.workspace, token)
    print_delete_record(f"deleting time entry on {entry_task_label(entry)}:",
                        format_time_entry(entry), args.json)
    response = api_request("DELETE", time_path(args.workspace, args.entry_id), token)
    if args.json:
        print_json({"deleted": entry, "response": response})
        return
    print(f"deleted time entry {args.entry_id}")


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
  custom_task_ids=true&team_id=<workspace>, so it needs the workspace id
  ({WORKSPACE_ENV} or --workspace). Anything else, such as 869abc123
  (the id in https://app.clickup.com/t/869abc123), is sent as ClickUp's
  internal id.

tags:
  `tags add` only adds tags from the Space's saved tag list, which you type in
  once with `clickup tags set TASK_ID NAME...` (the list is typed in because
  a guest's token cannot read a Space's tags). When the list is stale, the
  error says how to set it again.

checklists:
  Checklist and checklist-item ids are UUIDs. They only come from `clickup
  task get` (in the checklist and item lines). To delete a checklist or an
  item you also pass the task id: the command reads the task, prints the
  name and items it is about to remove, then sends the DELETE — so a wrong
  id never causes a silent delete.

comments:
  Comments are written as markdown files and posted as ClickUp rich text;
  `clickup comment --help` lists the supported markdown and the @[...] mention
  syntax. Check a comment with --dry-run before posting it: it prints the
  exact request body and changes nothing in ClickUp.

time tracking:
  `clickup time` lists, adds, edits and deletes your own time entries on a
  task (only the token owner's; `time list` shows the last 30 days unless
  --since). Durations are written 1h30m, 90m or 1.5h; start times are local.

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
  clickup tags add DEV-1234 "app release" "to discuss"
  clickup item edit 9b1f... 7c4a... --resolved
  clickup comment list DEV-1234
  clickup comment create DEV-1234 --file note.md --dry-run
  clickup time add DEV-1234 --duration 1h30m --description "code review"
  clickup time list DEV-1234
  clickup attachment upload DEV-1234 ./screenshot.png
"""


HelpFormatter = argparse.RawDescriptionHelpFormatter

COMMENT_DESCRIPTION = """\
Read a task's comments and the replies under a comment; post, edit, resolve,
assign or delete a comment or reply. Comment ids are the numbers shown as
[comment N] by `comment list` and `comment thread`.

comment text:
  A comment is written as a UTF-8 markdown file and posted as ClickUp rich
  text. Supported: **bold**, *italic* or _italic_, `inline code`,
  [link text](https://url), fenced ``` code blocks, and lines starting with
  "- " or "* " (bullet), "1. " (numbered), "- [ ] " / "- [x] " (checkbox).
  Anything else (headings, tables, images, nested lists) is posted as the
  literal text, never dropped.

mentions:
  @[me], @[<numeric user id>] or @[<email or username>] mentions a person. A
  bare @word stays plain text. Names and emails need a token that can list the
  workspace's members: a full member's token can, a guest's cannot (a guest
  uses @[me] or the numeric id).
  --assign takes the same values without the brackets.
  On a task where no mention has yet been saved by an edit, ClickUp can show a
  posted mention as blank for a while; it appears once a comment on that task
  is edited with a mention in it.

task links:
  A ClickUp task can be linked three ways; each takes a task URL, a custom id
  (DEV-1234) or an internal id, and the task is read first so a wrong id fails:
    [text](https://app.clickup.com/t/...)   a plain link
    @task[DEV-1234]                         an inline chip with the task's name
    !task[DEV-1234]                         a preview card (put it on its own line)

Always check a comment with --dry-run first: it prints the exact request body
and changes nothing in ClickUp (it still reads the users and tasks the comment
mentions, so it needs the token). A posted comment notifies the task's assignees and watchers
(ClickUp always does); --notify-all also notifies the author."""

COMMENT_EPILOG = """\
examples:
  clickup comment list DEV-1234
  clickup comment thread 90120269517292
  clickup comment create DEV-1234 --file note.md --dry-run
  clickup comment create --reply-to 90120269517292 --file reply.md
  clickup comment edit 90120269517292 --resolve
  clickup comment delete 90120269517292 --task DEV-1234"""


TIME_DESCRIPTION = """\
List, add, edit or delete time entries on a task. Entry ids are the numbers
shown as [entry N] by `time list`.

whose entries:
  Only your own: the entries of the person whose API token is used. Adding
  time for someone else, or listing their entries, is not supported.

which dates:
  `time list` shows the last 30 days unless --since widens it (ClickUp's
  default window).

durations and times:
  Durations: 1h30m, 1h 30m, 90m, 1.5h or 0.25h (hours and minutes only; more
  than 0, at most 24h). Start times are local: 'YYYY-MM-DD HH:MM',
  'YYYY-MM-DDTHH:MM', or 'HH:MM' for today. Without --start, `time add` logs
  the time as ending now. Output shows local times with their UTC offset."""

TIME_EPILOG = """\
examples:
  clickup time list DEV-1234
  clickup time add DEV-1234 --duration 1h30m --description "code review"
  clickup time add DEV-1234 --duration 45m --start "2026-09-28 09:15"
  clickup time edit 5281448254700684646 --duration 2h
  clickup time delete 5281448254700684646"""


def entry_id_arg(value):
    if not value.isdigit():
        raise argparse.ArgumentTypeError(
            f"'{value}' is not a time entry id (a number, shown as [entry N] by `time list`)")
    return value


def add_entry_id(parser):
    parser.add_argument("entry_id", metavar="ENTRY_ID", type=entry_id_arg,
                        help="time entry id (a number, from `clickup time list`)")


def comment_id_arg(value):
    if not value.isdigit():
        raise argparse.ArgumentTypeError(
            f"'{value}' is not a comment id (a number, shown as [comment N] by `comment list`)")
    return value


def add_comment_id(parser):
    parser.add_argument("comment_id", metavar="COMMENT_ID", type=comment_id_arg,
                        help="comment id (a number, from `clickup comment list`)")


def add_comment_write_args(parser, file_required=True):
    parser.add_argument("--file", required=file_required, metavar="PATH",
                        help="UTF-8 markdown file with the comment text; - reads stdin")
    parser.add_argument("--assign", metavar="USER", default=None,
                        help="assign the comment to me, a numeric user id, or an email/username")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the exact request body and change nothing in ClickUp")


def add_common(parser):
    # SUPPRESS keeps a flag given at the root level from being reset by the subcommand default.
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="print the raw ClickUp API response as JSON instead of the compact view")
    parser.add_argument("--workspace", default=argparse.SUPPRESS, metavar="ID",
                        help=f"ClickUp workspace (team) id, needed for custom ids,"
                             f" time entries and mentions by name (default: env {WORKSPACE_ENV})")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="clickup",
        description="Read and update ClickUp tasks: tags, checklists, comments, attachments and"
                    " time entries (ClickUp API v2).",
        epilog=ROOT_EPILOG, formatter_class=HelpFormatter)
    parser.add_argument("--json", action="store_true", default=False,
                        help="print the raw ClickUp API response as JSON instead of the compact view")
    parser.add_argument("--workspace", default=os.environ.get(WORKSPACE_ENV),
                        metavar="ID",
                        help=f"ClickUp workspace (team) id, needed for custom ids,"
                             f" time entries and mentions by name (default: env {WORKSPACE_ENV})")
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
    add_task_id(get)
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
    add_task_id(update)
    update.add_argument("--markdown-file", required=True, metavar="PATH",
                        help="UTF-8 markdown file with the new description; - reads stdin")
    add_common(update)
    update.set_defaults(func=cmd_task_update)

    tags = groups.add_parser("tags", help="add or remove tags on a task; keep the saved tag list",
                             description="Add or remove tags on a task. Tags can only be added"
                                         " from the Space's saved tag list (a local file written"
                                         " by `tags set`), matched case-insensitively; the CLI"
                                         " never creates Space tags. When the saved list is"
                                         " stale, the error says so and how to set it again.",
                             epilog="examples:\n"
                                    "  clickup tags set DEV-1234 --file tags.txt\n"
                                    "  clickup tags list DEV-1234\n"
                                    "  clickup tags add DEV-1234 'app release' 'to discuss'\n"
                                    "  clickup tags remove DEV-1234 'to discuss'",
                             formatter_class=HelpFormatter)
    tags_cmds = tags.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    tags_set = tags_cmds.add_parser(
        "set", help="save the full tag list of a task's Space (replaces the saved one)",
        description="Save the complete list of tags that exist in the task's Space, typed in by"
                    " hand (the list is not read from ClickUp, because a guest's token cannot"
                    " read Space tags). It replaces any list saved earlier for that Space."
                    " Stored in ~/.config/clickup-cli/tags.json, keyed by Space id.",
        epilog="examples:\n"
               "  clickup tags set DEV-1234 'app release' 'to discuss' 'extra deploy steps'\n"
               "  clickup tags set DEV-1234 --file tags.txt",
        formatter_class=HelpFormatter)
    add_task_id(tags_set)
    tags_set.add_argument("names", nargs="*", metavar="NAME", help="tag names")
    tags_set.add_argument("--file", metavar="PATH",
                          help="UTF-8 file with one tag name per line; - reads stdin")
    add_common(tags_set)
    tags_set.set_defaults(func=cmd_tags_set)

    tags_list = tags_cmds.add_parser(
        "list", help="show the saved tag list of a task's Space (or of --space ID)",
        description="Show the saved tag list (see `tags set`) of a task's Space. Pass either the"
                    " task id (its Space is read from the task) or --space ID.",
        epilog="examples:\n"
               "  clickup tags list DEV-1234\n"
               "  clickup tags list --space 7654321",
        formatter_class=HelpFormatter)
    tags_list.add_argument("task_id", nargs="?", metavar="TASK_ID", default=None,
                           help="task whose Space is used; pass --space instead to skip the task read")
    tags_list.add_argument("--space", metavar="ID", default=None,
                           help="Space id whose saved list to show")
    add_common(tags_list)
    tags_list.set_defaults(func=cmd_tags_list)

    tags_add = tags_cmds.add_parser(
        "add", help="add one or more tags to a task (must be in the saved tag list)",
        description="Add one or more tags to a task. Each NAME is matched case-insensitively"
                    " against the saved tag list of the task's Space and sent in the saved"
                    " spelling. A name not in the list refuses the whole call (exit 2, no write)."
                    " If ClickUp refuses a name that is in the list, the tag no longer exists in"
                    " the Space: the saved list is stale and must be set again (exit 1).",
        epilog="examples:\n"
               "  clickup tags add DEV-1234 'app release' 'to discuss'",
        formatter_class=HelpFormatter)
    add_task_id(tags_add)
    tags_add.add_argument("names", nargs="+", metavar="NAME",
                          help="one or more tag names from the saved tag list")
    add_common(tags_add)
    tags_add.set_defaults(func=cmd_tags_add)

    tags_remove = tags_cmds.add_parser(
        "remove", help="remove one or more tags from a task (must currently be on it)",
        description="Remove one or more tags from a task. Each NAME is matched case-insensitively"
                    " against the task's current tags; an unknown name refuses the whole call"
                    " (exit 2, no write) with a hint listing the task's current tags.",
        epilog="examples:\n"
               "  clickup tags remove DEV-1234 'to discuss'",
        formatter_class=HelpFormatter)
    add_task_id(tags_remove)
    tags_remove.add_argument("names", nargs="+", metavar="NAME",
                             help="one or more tag names currently on the task")
    add_common(tags_remove)
    tags_remove.set_defaults(func=cmd_tags_remove)

    checklist = groups.add_parser("checklist", help="create, edit or delete a checklist",
                                   description="Create, rename/reorder, or delete a checklist."
                                               " Create takes a task id; edit and delete take the"
                                               " checklist id (UUID, from `clickup task get`)."
                                               " Delete also takes the task id and prints the"
                                               " checklist it is about to remove before sending"
                                               " the DELETE.",
                                   epilog="examples:\n"
                                          "  clickup checklist create DEV-1234 Notify\n"
                                          "  clickup checklist edit 9b1fc... --name Renamed\n"
                                          "  clickup checklist delete DEV-1234 9b1fc...",
                                   formatter_class=HelpFormatter)
    cl_cmds = checklist.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    cl_create = cl_cmds.add_parser(
        "create", help="create a checklist on a task",
        description="Create a checklist on a task (custom or internal id).",
        epilog="examples:\n  clickup checklist create DEV-1234 'Notify'",
        formatter_class=HelpFormatter)
    add_task_id(cl_create)
    cl_create.add_argument("name", metavar="NAME", help="checklist name")
    add_common(cl_create)
    cl_create.set_defaults(func=cmd_checklist_create)

    cl_edit = cl_cmds.add_parser(
        "edit", help="rename or reorder a checklist",
        description="Rename or change the position of an existing checklist.",
        epilog="examples:\n"
               "  clickup checklist edit 9b1fc... --name 'Notify'\n"
               "  clickup checklist edit 9b1fc... --position 0",
        formatter_class=HelpFormatter)
    cl_edit.add_argument("checklist_id", metavar="CHECKLIST_ID",
                         help="checklist id (UUID, from `clickup task get`)")
    cl_edit.add_argument("--name", metavar="NAME", default=None, help="new name")
    cl_edit.add_argument("--position", metavar="N", type=int, default=None,
                         help="new position in the task's checklist list (0 = first)")
    add_common(cl_edit)
    cl_edit.set_defaults(func=cmd_checklist_edit)

    cl_delete = cl_cmds.add_parser(
        "delete", help="delete a checklist (prints what it deletes, then asks ClickUp)",
        description="Delete a checklist. The task id is required so the command can print the"
                    " checklist it is about to remove (with its items) before sending the DELETE."
                    " A wrong checklist id is refused (exit 2, no DELETE) and the hint lists the"
                    " task's current checklists."
                    "\n--json prints `{\"deleted\": <checklist object>, \"response\": <raw body>}`;"
                    " the record still goes to stderr before the DELETE.",
        epilog="examples:\n"
               "  clickup checklist delete DEV-1234 9b1fc...",
        formatter_class=HelpFormatter)
    add_task_id(cl_delete)
    cl_delete.add_argument("checklist_id", metavar="CHECKLIST_ID",
                           help="checklist id (UUID, from `clickup task get`)")
    add_common(cl_delete)
    cl_delete.set_defaults(func=cmd_checklist_delete)

    item = groups.add_parser("item", help="create, edit or delete a checklist item",
                             description="Create, edit, or delete a checklist item. Every edit and"
                                         " the delete take the checklist id (and the item id for"
                                         " edit/delete), all UUIDs from `clickup task get`."
                                         " Delete also takes the task id and prints the item and"
                                         " any nested children it is about to remove before"
                                         " sending the DELETE.",
                             epilog="examples:\n"
                                    "  clickup item create 9b1fc... 'RO Slack'\n"
                                    "  clickup item edit 9b1fc... 7c4a... --resolved\n"
                                    "  clickup item delete DEV-1234 7c4a...",
                             formatter_class=HelpFormatter)
    item_cmds = item.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    i_create = item_cmds.add_parser(
        "create", help="create an item on a checklist",
        description="Create a new item on a checklist. Nesting happens via `item edit --parent`,"
                    " not on create.",
        epilog="examples:\n  clickup item create 9b1fc... 'RO Slack'",
        formatter_class=HelpFormatter)
    i_create.add_argument("checklist_id", metavar="CHECKLIST_ID",
                          help="checklist id (UUID, from `clickup task get`)")
    i_create.add_argument("name", metavar="NAME", help="item name")
    i_create.add_argument("--assignee", metavar="USER_ID", type=int, default=None,
                          help="assign to this ClickUp user id")
    add_common(i_create)
    i_create.set_defaults(func=cmd_item_create)

    i_edit = item_cmds.add_parser(
        "edit", help="rename, resolve/unresolve, (un)assign or (un)nest an item",
        description="Edit a checklist item. At least one of --name, --resolved/--unresolved,"
                    " --parent/--no-parent, --assignee/--no-assignee is required.",
        epilog="examples:\n"
               "  clickup item edit 9b1fc... 7c4a... --resolved\n"
               "  clickup item edit 9b1fc... 7c4a... --parent 1a2b...\n"
               "  clickup item edit 9b1fc... 7c4a... --no-parent\n"
               "  clickup item edit 9b1fc... 7c4a... --name 'RO Slack'",
        formatter_class=HelpFormatter)
    i_edit.add_argument("checklist_id", metavar="CHECKLIST_ID",
                        help="checklist id (UUID, from `clickup task get`)")
    i_edit.add_argument("item_id", metavar="ITEM_ID",
                        help="item id (UUID, from `clickup task get`)")
    i_edit.add_argument("--name", metavar="NAME", default=None, help="new name")
    resolved = i_edit.add_mutually_exclusive_group()
    resolved.add_argument("--resolved", action="store_true",
                         help="mark the item as resolved")
    resolved.add_argument("--unresolved", action="store_true",
                          help="mark the item as not resolved")
    parent = i_edit.add_mutually_exclusive_group()
    parent.add_argument("--parent", metavar="ITEM_ID", default=None,
                        help="nest under this item id (UUID)")
    parent.add_argument("--no-parent", action="store_true",
                        help="un-nest (only valid for a nested item)")
    assignee = i_edit.add_mutually_exclusive_group()
    assignee.add_argument("--assignee", metavar="USER_ID", default=None,
                          help="assign to this ClickUp user id")
    assignee.add_argument("--no-assignee", action="store_true",
                          help="clear the assignee")
    add_common(i_edit)
    i_edit.set_defaults(func=cmd_item_edit)

    i_delete = item_cmds.add_parser(
        "delete", help="delete an item (prints what it deletes, then asks ClickUp)",
        description="Delete a checklist item. The task id is required so the command can print the"
                    " item (with any nested children) it is about to remove before sending the"
                    " DELETE. A wrong item id is refused (exit 2, no DELETE) — see `clickup task"
                    " get`."
                    "\n--json prints `{\"deleted\": <subtree>, \"response\": <raw body>}`;"
                    " the record still goes to stderr before the DELETE.",
        epilog="examples:\n  clickup item delete DEV-1234 7c4a...",
        formatter_class=HelpFormatter)
    add_task_id(i_delete)
    i_delete.add_argument("item_id", metavar="ITEM_ID",
                          help="item id (UUID, from `clickup task get`)")
    add_common(i_delete)
    i_delete.set_defaults(func=cmd_item_delete)

    comment = groups.add_parser(
        "comment", help="read, post, edit or delete task comments and replies",
        description=COMMENT_DESCRIPTION, epilog=COMMENT_EPILOG, formatter_class=HelpFormatter)
    cm_cmds = comment.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    cm_list = cm_cmds.add_parser(
        "list", help="show a task's comments, oldest first",
        description="Show a task's comments, oldest first: id, author, date (UTC), resolved and"
                    " assigned state, reply count, and the text rendered as markdown. Replies are"
                    " not included; read them with `comment thread`. Without --all only the newest"
                    f" {COMMENT_PAGE} comments are read, and a last line says when there are more."
                    "\n--json prints `{\"comments\": [...]}` in ClickUp's order (newest first).",
        epilog="examples:\n"
               "  clickup comment list DEV-1234\n"
               "  clickup comment list DEV-1234 --all",
        formatter_class=HelpFormatter)
    add_task_id(cm_list)
    cm_list.add_argument("--all", action="store_true",
                         help=f"read every page, not only the newest {COMMENT_PAGE} comments")
    add_common(cm_list)
    cm_list.set_defaults(func=cmd_comment_list)

    cm_thread = cm_cmds.add_parser(
        "thread", help="show the replies under a comment, oldest first",
        description="Show the threaded replies under a comment, oldest first. The comment itself"
                    " is not repeated (see `comment list`)."
                    "\n--json prints `{\"comments\": [...]}` in ClickUp's order (newest first).",
        epilog="examples:\n  clickup comment thread 90120269517292",
        formatter_class=HelpFormatter)
    add_comment_id(cm_thread)
    add_common(cm_thread)
    cm_thread.set_defaults(func=cmd_comment_thread)

    cm_create = cm_cmds.add_parser(
        "create", help="post a comment on a task, or a reply under a comment",
        description="Post a comment on a task (TASK_ID), or a threaded reply under a comment"
                    " (--reply-to COMMENT_ID), from a markdown file. See `clickup comment --help`"
                    " for the supported markdown and the mention syntax. Check it with --dry-run"
                    " first: that prints the exact request body and changes nothing in ClickUp.",
        epilog="examples:\n"
               "  clickup comment create DEV-1234 --file note.md --dry-run\n"
               "  clickup comment create DEV-1234 --file note.md --assign me\n"
               "  clickup comment create --reply-to 90120269517292 --file reply.md",
        formatter_class=HelpFormatter)
    cm_create.add_argument("task_id", nargs="?", metavar="TASK_ID", default=None,
                           help="custom id (DEV-1234) or internal id (869abc123) to comment on")
    cm_create.add_argument("--reply-to", metavar="COMMENT_ID", type=comment_id_arg, default=None,
                           help="post a reply under this comment instead of a new comment")
    add_comment_write_args(cm_create)
    cm_create.add_argument("--notify-all", action="store_true",
                           help="also notify the comment's author (the token owner); the task's"
                                " assignees and watchers are notified either way")
    add_common(cm_create)
    cm_create.set_defaults(func=cmd_comment_create)

    cm_edit = cm_cmds.add_parser(
        "edit", help="replace a comment's text, resolve/unresolve, assign/unassign it",
        description="Change a comment or reply: replace its text from a markdown file, mark it"
                    " resolved or not, assign or unassign it. Only what you pass is changed; the"
                    " rest (text, resolved state, assignee) stays as it is. --dry-run prints the"
                    " exact request body and changes nothing in ClickUp.",
        epilog="examples:\n"
               "  clickup comment edit 90120269517292 --file note.md --dry-run\n"
               "  clickup comment edit 90120269517292 --resolve\n"
               "  clickup comment edit 90120269517292 --assign me\n"
               "  clickup comment edit 90120269517292 --unassign",
        formatter_class=HelpFormatter)
    add_comment_id(cm_edit)
    add_comment_write_args(cm_edit, file_required=False)
    state = cm_edit.add_mutually_exclusive_group()
    state.add_argument("--resolve", action="store_true", help="mark the comment resolved")
    state.add_argument("--unresolve", action="store_true", help="mark the comment not resolved")
    cm_edit.add_argument("--unassign", action="store_true", help="clear the comment's assignee")
    add_common(cm_edit)
    cm_edit.set_defaults(func=cmd_comment_edit)

    cm_delete = cm_cmds.add_parser(
        "delete", help="delete a comment or reply (prints what it deletes, then asks ClickUp)",
        description="Delete a comment or a reply. ClickUp cannot read a single comment, so pass"
                    " where it lives: --task TASK_ID for a comment, --parent COMMENT_ID for a"
                    " reply. The command finds it there and prints it before sending the DELETE;"
                    " an id not found there is refused (exit 2, no DELETE)."
                    "\n--json prints `{\"deleted\": <comment object>, \"response\": <raw body>}`;"
                    " the record still goes to stderr before the DELETE.",
        epilog="examples:\n"
               "  clickup comment delete 90120269517292 --task DEV-1234\n"
               "  clickup comment delete 90120269517296 --parent 90120269517292",
        formatter_class=HelpFormatter)
    add_comment_id(cm_delete)
    where = cm_delete.add_mutually_exclusive_group(required=True)
    where.add_argument("--task", metavar="TASK_ID", default=None,
                       help="the task the comment is on (custom or internal id)")
    where.add_argument("--parent", metavar="COMMENT_ID", type=comment_id_arg, default=None,
                       help="the comment a reply is under")
    add_common(cm_delete)
    cm_delete.set_defaults(func=cmd_comment_delete)

    time_group = groups.add_parser(
        "time", help="list, add, edit or delete time entries on a task",
        description=TIME_DESCRIPTION, epilog=TIME_EPILOG, formatter_class=HelpFormatter)
    time_cmds = time_group.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    t_list = time_cmds.add_parser(
        "list", help="show your time entries on a task, with a total",
        description="Show your own time entries on a task: entry id, user, start (local time),"
                    " duration, billable, and the description on the next line; then the total."
                    " Only the last 30 days unless --since is given. A running timer shows as"
                    " 'running' and is left out of the total."
                    "\n--json prints ClickUp's raw response `{\"data\": [...]}`.",
        epilog="examples:\n"
               "  clickup time list DEV-1234\n"
               "  clickup time list DEV-1234 --since 2026-01-01",
        formatter_class=HelpFormatter)
    add_task_id(t_list)
    t_list.add_argument("--since", metavar="YYYY-MM-DD", default=None,
                        help="show entries from this local date on, instead of the last 30 days")
    add_common(t_list)
    t_list.set_defaults(func=cmd_time_list)

    t_add = time_cmds.add_parser(
        "add", help="log time on a task",
        description="Log time on a task as your own entry. Without --start the entry ends now."
                    " Prints the new entry's id.",
        epilog="examples:\n"
               "  clickup time add DEV-1234 --duration 1h30m\n"
               "  clickup time add DEV-1234 --duration 90m --description \"code review\"\n"
               "  clickup time add DEV-1234 --duration 1.5h --start 09:15 --billable",
        formatter_class=HelpFormatter)
    add_task_id(t_add)
    t_add.add_argument("--duration", required=True, metavar="D",
                       help="how long: 1h30m, 90m, 1.5h (at least 1m, at most 24h)")
    t_add.add_argument("--start", metavar="TIME", default=None,
                       help="local start: 'YYYY-MM-DD HH:MM' or 'HH:MM' (today);"
                            " default: the entry ends now. The entry may not end in the future")
    t_add.add_argument("--description", metavar="TEXT", default=None,
                       help="what the time was spent on")
    t_add.add_argument("--billable", action="store_true", help="mark the entry billable")
    add_common(t_add)
    t_add.set_defaults(func=cmd_time_add)

    t_edit = time_cmds.add_parser(
        "edit", help="change an entry's duration, start, description or billable flag",
        description="Change one of your time entries. Only what you pass is changed. --start"
                    " moves the whole entry and keeps its duration; --duration keeps the start and"
                    " moves the end; the entry may not end in the future. A running timer's start"
                    " and duration cannot be changed. At least one change is required. A wrong"
                    " entry id changes nothing and exits 2.",
        epilog="examples:\n"
               "  clickup time edit 5281448254700684646 --duration 45m\n"
               "  clickup time edit 5281448254700684646 --start \"2026-09-28 09:15\"\n"
               "  clickup time edit 5281448254700684646 --description \"code review\" --billable",
        formatter_class=HelpFormatter)
    add_entry_id(t_edit)
    t_edit.add_argument("--duration", metavar="D", default=None,
                        help="new duration: 1h30m, 90m, 1.5h")
    t_edit.add_argument("--start", metavar="TIME", default=None,
                        help="new local start: 'YYYY-MM-DD HH:MM' or 'HH:MM' (today)")
    t_edit.add_argument("--description", metavar="TEXT", default=None,
                        help="new description (\"\" clears it)")
    billable = t_edit.add_mutually_exclusive_group()
    billable.add_argument("--billable", action="store_true", help="mark the entry billable")
    billable.add_argument("--no-billable", action="store_true",
                          help="mark the entry not billable")
    add_common(t_edit)
    t_edit.set_defaults(func=cmd_time_edit)

    t_delete = time_cmds.add_parser(
        "delete", help="delete a time entry (prints what it deletes, then asks ClickUp)",
        description="Delete one of your time entries. The entry is read and printed first, then"
                    " the DELETE is sent; a wrong entry id is refused (exit 2, no DELETE)."
                    "\n--json prints `{\"deleted\": <entry>, \"response\": <raw body>}`;"
                    " the record still goes to stderr before the DELETE.",
        epilog="examples:\n  clickup time delete 5281448254700684646",
        formatter_class=HelpFormatter)
    add_entry_id(t_delete)
    add_common(t_delete)
    t_delete.set_defaults(func=cmd_time_delete)

    attachment = groups.add_parser(
        "attachment", help="upload a file to a task",
        description="Upload a local file to a task as an attachment. (To list or download a"
                    " task's attachments, use `clickup task get`.)",
        epilog="examples:\n  clickup attachment upload DEV-1234 ./screenshot.png",
        formatter_class=HelpFormatter)
    att_cmds = attachment.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    att_upload = att_cmds.add_parser(
        "upload", help="upload a local file to a task as an attachment",
        description="Upload one local file to a task as an attachment. The attachment is named"
                    " after the file's base name; its type is guessed from the extension."
                    " Prints the new attachment's name, id and URL.",
        epilog="examples:\n"
               "  clickup attachment upload DEV-1234 ./screenshot.png\n"
               "  clickup attachment upload 869abc123 ./export.csv --json",
        formatter_class=HelpFormatter)
    add_task_id(att_upload)
    att_upload.add_argument("path", metavar="PATH", help="the local file to upload")
    add_common(att_upload)
    att_upload.set_defaults(func=cmd_attachment_upload)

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
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        # argparse exits on its own for usage errors (e.g. missing required flag,
        # mutually-exclusive flags, bad int value); convert that to a return code.
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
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
