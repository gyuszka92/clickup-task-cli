"""Tests that need no token and no network: formatting, parsing, errors, help, local fake servers."""

import contextlib
import http.server
import io
import json
import os
import posixpath
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import clickup  # noqa: E402

FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "task.json").read_text(encoding="utf-8"))
FAKE_TOKEN = "pk_1234567_FAKETOKENFORTESTS"


def run_cli(*args, env_extra=None, stdin=None):
    """Run clickup.py as a subprocess with no token configured anywhere."""
    home = tempfile.mkdtemp()
    env = {k: v for k, v in os.environ.items() if k != clickup.TOKEN_ENV}
    env.update({"HOME": home, "USERPROFILE": home, "PYTHONIOENCODING": "utf-8",
                clickup.WORKSPACE_ENV: "1234567"})
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(ROOT / "clickup.py"), *args], input=stdin,
                          capture_output=True, env=env, timeout=60)


class FakeServer:
    """Serves canned responses on localhost.

    A route key may be a method-specific prefix like ``"POST /task/"`` (matches a request only
    when the prefix is the start of "<METHOD> <PATH>") or a bare prefix like ``"/task/"``
    (matches any method, longest first). Method-specific keys are tried first.
    """

    def __init__(self, routes):
        self.routes, self.requests = routes, []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _respond(self):
                length = int(self.headers.get("Content-Length") or 0)
                outer.requests.append((self.command, self.path, dict(self.headers),
                                       self.rfile.read(length) if length else b""))
                method_key = f"{self.command} {self.path}"
                specific = [(k, v) for k, v in outer.routes.items()
                            if " " in k and method_key.startswith(k)]
                bare = [(k, v) for k, v in outer.routes.items()
                        if " " not in k and self.path.startswith(k)]
                specific.sort(key=lambda kv: len(kv[0]), reverse=True)
                bare.sort(key=lambda kv: len(kv[0]), reverse=True)
                for _, (status, headers, body) in specific + bare:
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            do_GET = do_POST = do_PUT = do_DELETE = _respond

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def run_main(argv, api_base):
    out, err = io.StringIO(), io.StringIO()
    old_base = clickup.API_BASE
    clickup.API_BASE = api_base
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch.dict(os.environ, {clickup.TOKEN_ENV: FAKE_TOKEN,
                                                     clickup.WORKSPACE_ENV: "1234567"}):
            code = clickup.main(argv)
    finally:
        clickup.API_BASE = old_base
        clickup._token = None
    return code, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def snapshot_output_at_delete():
    """Record what run_main's captured stdout/stderr held when the DELETE was sent."""
    seen = {}
    real = clickup.api_request

    def spy(method, *args, **kwargs):
        if method == "DELETE":
            seen["stdout"], seen["stderr"] = sys.stdout.getvalue(), sys.stderr.getvalue()
        return real(method, *args, **kwargs)

    with unittest.mock.patch.object(clickup, "api_request", spy):
        yield seen


class FormatTests(unittest.TestCase):
    def test_compact_view(self):
        text = clickup.format_task(FIXTURE)
        self.assertEqual(text.splitlines()[:6], [
            "DEV-1234 · 869abc123 · in progress",
            "Fix the invoice export",
            "https://app.clickup.com/t/869abc123",
            "List: Team backlog (901200000001) · Space: 90120000003",
            "Tags: app release, to discuss",
            "Checklists:",
        ])
        self.assertIn("  Notify  [checklist cl-1]\n"
                      "    [x] RO Slack  [item it-1]\n"
                      "    [ ] HU Slack  [item it-2]\n"
                      "      [ ] HU channel  [item it-3]\n", text)
        self.assertIn("  image.png  12.3 KB  image/png  [aaaa-1111.png]", text)
        self.assertTrue(text.endswith("--- description (markdown) ---\n" + FIXTURE["markdown_description"]))
        self.assertNotIn("authz_token", text)

    def test_empty_sections_say_none(self):
        text = clickup.format_task({"id": "1", "name": "t", "status": {"status": "open"}})
        for line in ("Tags: none", "Checklists: none", "Attachments: none"):
            self.assertIn(line, text)

    def test_no_description_and_attachment_urls(self):
        text = clickup.format_task(FIXTURE, show_description=False, attachment_urls=True)
        self.assertNotIn("--- description", text)
        self.assertIn("authz_token=SIGNED", text)
        self.assertIn("single-use", text)

    def test_nested_children_objects_are_not_duplicated(self):
        checklist = {"id": "c", "name": "n", "items": [
            {"id": "a", "name": "A", "orderindex": 0, "parent": None,
             "children": [{"id": "b", "name": "B", "orderindex": 0, "parent": "a", "children": []}]},
            {"id": "b", "name": "B", "orderindex": 0, "parent": "a", "children": []},
        ]}
        lines = clickup.format_checklist(checklist)
        self.assertEqual(lines[1:], ["    [ ] A  [item a]", "      [ ] B  [item b]"])


class ParsingTests(unittest.TestCase):
    def test_custom_id_detection(self):
        for value in ("DEV-1234", "dev-1", "ABC-99999"):
            self.assertTrue(clickup.is_custom_id(value), value)
        for value in ("869abc123", "DEV1234", "DEV-12a", "-12", "90120236657593"):
            self.assertFalse(clickup.is_custom_id(value), value)

    def test_task_query(self):
        self.assertEqual(clickup.task_query("DEV-1", "1234567"),
                         {"custom_task_ids": "true", "team_id": "1234567"})
        self.assertEqual(clickup.task_query("869abc123", "1234567"), {})


class ErrorTests(unittest.TestCase):
    def test_api_error_line(self):
        exc = clickup.format_api_error(404, '{"err":"Task not found","ECODE":"ITEM_013"}', "/task/x")
        self.assertEqual(str(exc), "error: Task not found [ITEM_013, HTTP 404]")

    def test_team_not_authorized_hint(self):
        exc = clickup.format_api_error(401, '{"err":"Team not authorized","ECODE":"OAUTH_027"}', "/task/DEV-1")
        self.assertIn("hint: this usually means a wrong task id", str(exc))
        exc = clickup.format_api_error(401, '{"err":"Token invalid","ECODE":"OAUTH_025"}', "/team")
        self.assertNotIn("hint", str(exc))

    def test_non_json_error_body(self):
        exc = clickup.format_api_error(502, "<html>\n Bad   gateway</html>", "/task/x")
        self.assertEqual(str(exc), "error: HTTP 502: <html> Bad gateway</html>")

    def test_scrub(self):
        clickup._token = FAKE_TOKEN
        try:
            self.assertEqual(clickup.scrub(f"bad header {FAKE_TOKEN}!"), "bad header ***!")
        finally:
            clickup._token = None


class SubprocessTests(unittest.TestCase):
    def test_help_exits_zero(self):
        cases = (
            [], ["task"], ["task", "get"], ["task", "update"],
            ["tags"], ["tags", "set"], ["tags", "list"], ["tags", "add"], ["tags", "remove"],
            ["checklist"], ["checklist", "create"], ["checklist", "edit"], ["checklist", "delete"],
            ["item"], ["item", "create"], ["item", "edit"], ["item", "delete"],
            ["comment"], ["comment", "list"], ["comment", "thread"], ["comment", "create"],
            ["comment", "edit"], ["comment", "delete"],
            ["time"], ["time", "list"], ["time", "add"], ["time", "edit"], ["time", "delete"],
            ["attachment"], ["attachment", "upload"],
        )
        for args in cases:
            result = run_cli(*args, "--help")
            self.assertEqual(result.returncode, 0, args)
            self.assertIn(b"usage: clickup", result.stdout)
            if args and args != []:
                self.assertIn(b"examples:", result.stdout, args)
        self.assertIn(b"CLICKUP_API_TOKEN", run_cli("--help").stdout)

    def test_missing_token(self):
        result = run_cli("task", "get", "DEV-1")
        self.assertEqual(result.returncode, 3)
        self.assertIn(b"CLICKUP_API_TOKEN", result.stderr)
        self.assertIn(b".config", result.stderr)

    def test_token_file_is_read(self):
        home = tempfile.mkdtemp()
        (Path(home) / ".config" / "clickup-cli").mkdir(parents=True)
        (Path(home) / ".config" / "clickup-cli" / "token").write_text(FAKE_TOKEN + "\n", encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            os.environ.pop(clickup.TOKEN_ENV, None)
            try:
                self.assertEqual(clickup.load_token(), FAKE_TOKEN)
            finally:
                clickup._token = None

    def test_token_with_control_characters_is_refused_unechoed(self):
        result = run_cli("task", "get", "DEV-1", env_extra={clickup.TOKEN_ENV: "pk_abc\ndef"})
        self.assertEqual(result.returncode, 3)
        self.assertNotIn(b"pk_abc", result.stderr + result.stdout)
        self.assertNotIn(b"Traceback", result.stderr)

    def test_empty_markdown_refused(self):
        self.assertEqual(run_cli("task", "update", "DEV-1", "--markdown-file", "-", stdin=b" \n").returncode, 2)

    def test_usage_error_exits_2(self):
        self.assertEqual(run_cli("task", "update", "DEV-1").returncode, 2)


class FakeApiTests(unittest.TestCase):
    def test_get_by_custom_id_sends_query_and_token(self):
        body = json.dumps(FIXTURE).encode()
        with FakeServer({"/task/": (200, {"Content-Type": "application/json"}, body)}) as srv:
            code, out, err = run_main(["task", "get", "DEV-1234"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("DEV-1234 · 869abc123 · in progress\n"))
        method, path, headers, _ = srv.requests[0]
        self.assertEqual(method, "GET")
        self.assertIn("custom_task_ids=true", path)
        self.assertIn("team_id=1234567", path)
        self.assertIn("include_markdown_description=true", path)
        self.assertEqual(headers["Authorization"], FAKE_TOKEN)

    def test_json_and_description_only(self):
        body = json.dumps(FIXTURE).encode()
        with FakeServer({"/task/": (200, {}, body)}) as srv:
            code, out, _ = run_main(["task", "get", "869abc123", "--json"], srv.base)
            self.assertEqual(json.loads(out), FIXTURE)
            self.assertNotIn("custom_task_ids", srv.requests[0][1])
            code, out, _ = run_main(["--json", "task", "get", "869abc123"], srv.base)
            self.assertEqual(json.loads(out), FIXTURE)
            code, out, _ = run_main(["task", "get", "869abc123", "--description-only"], srv.base)
            self.assertEqual(out, FIXTURE["markdown_description"] + "\n")

    def test_update_sends_markdown_content(self):
        text = "Line one őűăîș\n\n- [ ] box\n" + "x" * 600 + "\n"
        with tempfile.NamedTemporaryFile("wb", suffix=".md", delete=False) as fh:
            fh.write(text.encode("utf-8"))
        response = json.dumps(FIXTURE).encode()
        try:
            with FakeServer({"/task/": (200, {}, response)}) as srv:
                code, out, err = run_main(["task", "update", "DEV-1234", "--markdown-file", fh.name], srv.base)
        finally:
            os.unlink(fh.name)
        self.assertEqual(code, 0, err)
        method, path, _, sent = srv.requests[0]
        self.assertEqual(method, "PUT")
        self.assertIn("custom_task_ids=true", path)
        self.assertEqual(json.loads(sent.decode("utf-8")), {"markdown_content": text})
        self.assertEqual(out, f"updated DEV-1234 · 869abc123 · https://app.clickup.com/t/869abc123 · {len(text)} chars\n")

    def test_api_error_is_scrubbed_and_exits_1(self):
        body = json.dumps({"err": f"echo {FAKE_TOKEN}", "ECODE": "X_1"}).encode()
        with FakeServer({"/task/": (400, {}, body)}) as srv:
            code, out, err = run_main(["task", "get", "DEV-1"], srv.base)
        self.assertEqual(code, 1)
        self.assertNotIn(FAKE_TOKEN, err)
        self.assertIn("***", err)

    def test_network_failure_exits_1(self):
        code, _, err = run_main(["task", "get", "DEV-1"], "http://127.0.0.1:9")
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("error: network failure"), err)


# A minimal task fixture with a Space and two tags, used by tags/tests below.
TASK_WITH_TAGS = {
    "id": "869abc123",
    "custom_id": "DEV-1234",
    "name": "Tagged",
    "status": {"status": "open"},
    "url": "https://app.clickup.com/t/869abc123",
    "tags": [{"name": "app release"}, {"name": "to discuss"}],
    "space": {"id": "90120000003"},
    "list": {"id": "901200000001", "name": "Team backlog"},
    "checklists": [{
        "id": "9b1fc...-cl-1", "task_id": "869abc123", "name": "Notify", "orderindex": 0,
        "items": [
            {"id": "it-2", "name": "HU Slack", "orderindex": 1, "resolved": False, "parent": None, "children": []},
            {"id": "it-1", "name": "RO Slack", "orderindex": 0, "resolved": True, "parent": None, "children": []},
            {"id": "it-3", "name": "HU channel", "orderindex": 0, "resolved": False, "parent": "it-2", "children": []},
        ],
    }],
}

# GET /space/{id}/tag as a guest's token sees it: refused, so `tags add` relies on the saved list.
GUEST_SPACE_TAGS = {"GET /space/": (401, {}, json.dumps(
    {"err": "You do not have access to this Space", "ECODE": "ACCESS_015"}).encode())}


def member_space_tags(*names):
    return {"GET /space/90120000003/tag": (200, {}, json.dumps(
        {"tags": [{"name": n} for n in names]}).encode())}


class TagsTests(unittest.TestCase):
    def setUp(self):
        self.tags_file = Path(tempfile.mkdtemp()) / "clickup-cli" / "tags.json"
        patcher = unittest.mock.patch.object(clickup, "tags_file_path", lambda: self.tags_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def save(self, *names, space="90120000003"):
        self.tags_file.parent.mkdir(parents=True, exist_ok=True)
        self.tags_file.write_text(json.dumps({"spaces": {space: {
            "tags": list(names), "saved_at": "2026-09-27 10:00:00"}}}), encoding="utf-8")

    def test_set_saves_deduplicated_sorted_list_for_the_task_space(self):
        task = json.dumps(TASK_WITH_TAGS).encode()
        names_file = self.tags_file.parent.parent / "names.txt"
        names_file.write_text("to discuss\n\n  extra deploy steps \n", encoding="utf-8")
        with FakeServer({"/task/": (200, {}, task)}) as srv:
            code, out, err = run_main(["tags", "set", "DEV-1234", "Approved", "app release",
                                       "APP RELEASE", "--file", str(names_file)], srv.base)
        self.assertEqual(code, 0, err)
        self.assertIn("saved 4 tags for Space 90120000003", out)
        saved = json.loads(self.tags_file.read_text(encoding="utf-8"))["spaces"]["90120000003"]
        self.assertEqual(saved["tags"], ["app release", "Approved", "extra deploy steps", "to discuss"])
        self.assertEqual([r[0] for r in srv.requests], ["GET"])

    def test_set_replaces_only_that_space(self):
        self.save("old tag")
        other = json.loads(self.tags_file.read_text(encoding="utf-8"))
        other["spaces"]["777"] = {"tags": ["kept"], "saved_at": "x"}
        self.tags_file.write_text(json.dumps(other), encoding="utf-8")
        with FakeServer({"/task/": (200, {}, json.dumps(TASK_WITH_TAGS).encode())}) as srv:
            code, _, err = run_main(["tags", "set", "DEV-1234", "new tag"], srv.base)
        self.assertEqual(code, 0, err)
        spaces = json.loads(self.tags_file.read_text(encoding="utf-8"))["spaces"]
        self.assertEqual(spaces["90120000003"]["tags"], ["new tag"])
        self.assertEqual(spaces["777"]["tags"], ["kept"])

    def test_set_without_names_is_a_usage_error(self):
        with FakeServer({}) as srv:
            code, _, err = run_main(["tags", "set", "DEV-1234"], srv.base)
        self.assertEqual(code, 2)
        self.assertEqual(srv.requests, [])

    def test_list_by_task_id(self):
        self.save("app release", "Approved", "to discuss")
        with FakeServer({"/task/": (200, {}, json.dumps(TASK_WITH_TAGS).encode())}) as srv:
            code, out, err = run_main(["tags", "list", "DEV-1234"], srv.base)
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(lines[0], "Space 90120000003: 3 saved tags (saved 2026-09-27 10:00:00)")
        self.assertEqual(lines[1:], ["app release", "Approved", "to discuss"])
        self.assertFalse(any("/space/" in r[1] for r in srv.requests))

    def test_list_by_space_needs_no_api_call(self):
        self.save("Approved", "zzz")
        with FakeServer({}) as srv:
            code, out, err = run_main(["tags", "list", "--space", "90120000003"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Space 90120000003: 2 saved tags"), out)
        self.assertEqual(srv.requests, [])

    def test_list_without_saved_list_says_how_to_set_it(self):
        with FakeServer({}) as srv:
            code, out, err = run_main(["tags", "list", "--space", "90120000003"], srv.base)
        self.assertEqual(code, 2)
        self.assertIn("no saved tag list for Space 90120000003", err)
        self.assertIn("clickup tags set", err)

    def test_list_requires_exactly_one_target(self):
        with FakeServer({}) as srv:
            code, out, err = run_main(["tags", "list"], srv.base)
            self.assertEqual(code, 2)
            self.assertIn("exactly one", err)
            code, _, err = run_main(["tags", "list", "DEV-1234", "--space", "9"], srv.base)
            self.assertEqual(code, 2)
            self.assertIn("exactly one", err)

    def test_add_uses_saved_spelling_for_differently_cased_input(self):
        self.save("app release", "to discuss")
        routes = {
            "/task/DEV-1234": (200, {}, json.dumps(TASK_WITH_TAGS).encode()),
            "POST /task/DEV-1234/tag/app%20release": (200, {}, b""),
            **GUEST_SPACE_TAGS,
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(["tags", "add", "DEV-1234", "APP Release"], srv.base)
        self.assertEqual(code, 0, err)
        post = [r for r in srv.requests if r[0] == "POST"]
        self.assertEqual(len(post), 1)
        self.assertTrue(post[0][1].startswith("/task/DEV-1234/tag/app%20release?"), post[0][1])
        self.assertIn("custom_task_ids=true", post[0][1])
        self.assertIn("team_id=1234567", post[0][1])
        self.assertIn("added tag 'app release' to DEV-1234", out)
        self.assertEqual([r[1] for r in srv.requests if "/space/" in r[1]],
                         ["/space/90120000003/tag"])

    def test_add_without_saved_list_refuses_with_set_hint(self):
        with FakeServer({"/task/": (200, {}, json.dumps(TASK_WITH_TAGS).encode())}) as srv:
            code, _, err = run_main(["tags", "add", "DEV-1234", "app release"], srv.base)
        self.assertEqual(code, 2)
        self.assertIn("no saved tag list for Space 90120000003", err)
        self.assertIn("clickup tags set DEV-1234", err)
        self.assertFalse(any(r[0] == "POST" for r in srv.requests))

    def test_add_unknown_tag_refuses_with_stale_hint_and_no_post(self):
        self.save("app release", "extra deploy steps")
        with FakeServer({"/task/": (200, {}, json.dumps(TASK_WITH_TAGS).encode())}) as srv:
            code, out, err = run_main(["tags", "add", "DEV-1234", "app release", "rlease"],
                                      srv.base)
        self.assertEqual(code, 2, err)
        self.assertIn("no tag named 'rlease' in the saved tag list for Space 90120000003", err)
        self.assertIn("closest: app release", err)
        self.assertIn("saved list is stale", err)
        self.assertIn("clickup tags set DEV-1234", err)
        self.assertEqual(out, "")
        self.assertFalse(any(r[0] == "POST" for r in srv.requests))

    def test_add_refused_by_clickup_reports_stale_saved_list(self):
        self.save("app release", "gone tag")
        refused = json.dumps({"err": "You do not have permission to do this action",
                              "ECODE": "ACCESS_081"}).encode()
        routes = {
            "/task/DEV-1234": (200, {}, json.dumps(TASK_WITH_TAGS).encode()),
            "POST /task/DEV-1234/tag/app%20release": (200, {}, b""),
            "POST /task/DEV-1234/tag/gone%20tag": (401, {}, refused),
            **GUEST_SPACE_TAGS,
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(["tags", "add", "DEV-1234", "app release", "gone tag"],
                                      srv.base)
        self.assertEqual(code, 1, err)
        self.assertIn("added tag 'app release' to DEV-1234", out)
        self.assertIn("ACCESS_081", err)
        self.assertIn("'gone tag' is in the saved tag list but ClickUp refused it", err)
        self.assertIn("clickup tags set DEV-1234", err)

    def test_member_token_refuses_a_saved_name_the_space_lacks_before_any_post(self):
        self.save("app release", "gone tag")
        routes = {
            "/task/DEV-1234": (200, {}, json.dumps(TASK_WITH_TAGS).encode()),
            "POST /task/": (200, {}, b"{}"),
            **member_space_tags("App Release", "to discuss"),
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(["tags", "add", "DEV-1234", "app release", "gone tag"],
                                      srv.base)
        self.assertEqual(code, 1, err)
        self.assertEqual(out, "")
        self.assertIn("'gone tag' is in the saved tag list but not among Space 90120000003's tags",
                      err)
        self.assertNotIn("'app release'", err)
        self.assertIn("saved list is stale", err)
        self.assertIn("clickup tags set DEV-1234", err)
        self.assertFalse(any(r[0] == "POST" for r in srv.requests))

    def test_member_token_adds_names_the_space_has_with_one_space_read(self):
        self.save("app release", "to discuss")
        routes = {
            "/task/DEV-1234": (200, {}, json.dumps(TASK_WITH_TAGS).encode()),
            "POST /task/": (200, {}, b"{}"),
            **member_space_tags("App Release", "to discuss"),
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(["tags", "add", "DEV-1234", "app release", "to discuss"],
                                      srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(len([r for r in srv.requests if r[0] == "POST"]), 2)
        self.assertEqual(len([r for r in srv.requests if "/space/" in r[1]]), 1)

    def test_space_tag_read_failing_otherwise_is_reported_and_nothing_is_posted(self):
        self.save("app release")
        routes = {
            "/task/DEV-1234": (200, {}, json.dumps(TASK_WITH_TAGS).encode()),
            "POST /task/": (200, {}, b"{}"),
            "GET /space/": (500, {}, json.dumps({"err": "boom", "ECODE": "X_1"}).encode()),
        }
        with FakeServer(routes) as srv:
            code, _, err = run_main(["tags", "add", "DEV-1234", "app release"], srv.base)
        self.assertEqual(code, 1, err)
        self.assertIn("X_1", err)
        self.assertFalse(any(r[0] == "POST" for r in srv.requests))

    def test_remove_unknown_tag_is_a_usage_error_with_no_delete(self):
        task = json.dumps(TASK_WITH_TAGS).encode()
        with FakeServer({"/task/": (200, {}, task)}) as srv:
            code, out, err = run_main(
                ["tags", "remove", "DEV-1234", "missing"], srv.base)
        self.assertEqual(code, 2, err)
        self.assertIn("is not on DEV-1234", err)
        self.assertIn("current tags on DEV-1234:", err)
        self.assertNotIn("app release", out)  # nothing has been removed yet
        self.assertFalse(any(r[0] == "DELETE" for r in srv.requests))

    def test_malformed_saved_list_is_a_usage_error_with_no_post(self):
        self.save("placeholder")
        data = json.loads(self.tags_file.read_text(encoding="utf-8"))
        data["spaces"]["90120000003"]["tags"] = "abc"
        self.tags_file.write_text(json.dumps(data), encoding="utf-8")
        with FakeServer({"/task/": (200, {}, json.dumps(TASK_WITH_TAGS).encode())}) as srv:
            code, out, err = run_main(["tags", "add", "DEV-1234", "a"], srv.base)
        self.assertEqual(code, 2, err)
        self.assertIn("is not a list of names", err)
        self.assertFalse(any(r[0] == "POST" for r in srv.requests))

    def test_duplicate_names_are_sent_once(self):
        self.save("app release")
        routes = {
            "/task/DEV-1234": (200, {}, json.dumps(TASK_WITH_TAGS).encode()),
            "POST /task/DEV-1234/tag/": (200, {}, b"{}"),
            **GUEST_SPACE_TAGS,
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(
                ["tags", "add", "DEV-1234", "app release", "APP RELEASE"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(len([r for r in srv.requests if r[0] == "POST"]), 1)

    def test_tag_name_with_slash_is_url_encoded(self):
        self.save("qa/dev")
        task = json.dumps(TASK_WITH_TAGS).encode()
        routes = {
            "/task/DEV-1234": (200, {}, task),
            "POST /task/DEV-1234/tag/qa%2Fdev": (200, {}, b""),
            **GUEST_SPACE_TAGS,
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(["tags", "add", "DEV-1234", "qa/dev"], srv.base)
        self.assertEqual(code, 0, err)
        post = [r for r in srv.requests if r[0] == "POST"]
        self.assertEqual(len(post), 1)
        self.assertTrue(post[0][1].startswith("/task/DEV-1234/tag/qa%2Fdev"),
                        post[0][1])

    def test_partial_failure_prints_added_lines_and_exits_1(self):
        self.save("first", "second")
        task = json.dumps(TASK_WITH_TAGS).encode()
        routes = {
            "/task/DEV-1234": (200, {}, task),
            "POST /task/DEV-1234/tag/first": (200, {}, b""),
            "POST /task/DEV-1234/tag/second": (
                400, {}, json.dumps({"err": "Tag not in Space", "ECODE": "X_1"}).encode()),
            **GUEST_SPACE_TAGS,
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(
                ["tags", "add", "DEV-1234", "first", "second"], srv.base)
        self.assertEqual(code, 1, err)
        self.assertIn("added tag 'first' to DEV-1234", out)
        self.assertNotIn("added tag 'second'", out)
        self.assertIn("Tag not in Space", err)


class ChecklistTests(unittest.TestCase):
    def test_create_sends_post(self):
        body = json.dumps({"checklist": {"id": "cl-x", "name": "Notify"}}).encode()
        routes = {"POST /task/DEV-1234/checklist": (200, {}, body)}
        with FakeServer(routes) as srv:
            code, out, err = run_main(
                ["checklist", "create", "DEV-1234", "Notify"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "created checklist 'Notify' [checklist cl-x] on DEV-1234\n")
        method, path, _, sent = [r for r in srv.requests if r[0] == "POST"][0]
        self.assertIn("custom_task_ids=true", path)
        self.assertEqual(json.loads(sent.decode("utf-8")), {"name": "Notify"})

    def test_edit_requires_a_flag(self):
        code, _, err = run_main(["checklist", "edit", "cl-x"], "http://127.0.0.1:9")
        self.assertEqual(code, 2)
        self.assertIn("--name or --position", err)

    def test_edit_position_must_be_int(self):
        code, _, err = run_main(["checklist", "edit", "cl-x", "--position", "abc"],
                                "http://127.0.0.1:9")
        self.assertEqual(code, 2)

    def test_edit_sends_body(self):
        routes = {"PUT /checklist/cl-x": (200, {}, b"{}")}
        with FakeServer(routes) as srv:
            code, out, err = run_main(
                ["checklist", "edit", "cl-x", "--name", "Renamed", "--position", "0"],
                srv.base)
        self.assertEqual(code, 0, err)
        method, path, _, sent = srv.requests[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(path, "/checklist/cl-x")
        self.assertEqual(json.loads(sent.decode("utf-8")), {"name": "Renamed", "position": 0})
        self.assertIn("name='Renamed'", out)
        self.assertIn("position=0", out)

    def test_delete_prints_record_before_404_for_unknown_id(self):
        task = json.dumps(TASK_WITH_TAGS).encode()
        routes = {"/task/DEV-1234": (200, {}, task)}
        with FakeServer(routes) as srv:
            code, out, err = run_main(
                ["checklist", "delete", "DEV-1234", "cl-unknown"], srv.base)
        self.assertEqual(code, 2, err)
        self.assertIn("error: checklist cl-unknown is not on the task", err)
        # None of the requests should have been a DELETE.
        self.assertFalse(any(r[0] == "DELETE" for r in srv.requests))

    def test_delete_happy_path_records_then_sends(self):
        task = json.dumps(TASK_WITH_TAGS).encode()
        routes = {
            "/task/DEV-1234": (200, {}, task),
            "DELETE /checklist/9b1fc...-cl-1": (200, {}, b""),
        }
        with FakeServer(routes) as srv, snapshot_output_at_delete() as seen:
            code, out, err = run_main(
                ["checklist", "delete", "DEV-1234", "9b1fc...-cl-1"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertIn("[checklist 9b1fc...-cl-1]", seen["stdout"])
        self.assertIn("deleting from DEV-1234:", out)
        self.assertIn("[checklist 9b1fc...-cl-1]", out)
        self.assertTrue(out.endswith("deleted checklist 9b1fc...-cl-1\n"))
        delete = [r for r in srv.requests if r[0] == "DELETE"]
        self.assertEqual(len(delete), 1)
        get = [r for r in srv.requests if r[0] == "GET"]
        self.assertEqual(len(get), 1)
        # The GET happened before the DELETE so the record is correct.
        self.assertLess(srv.requests.index(get[0]), srv.requests.index(delete[0]))

    def test_json_delete_records_on_stderr_before_sending(self):
        task = json.dumps(TASK_WITH_TAGS).encode()
        routes = {
            "/task/DEV-1234": (200, {}, task),
            "DELETE /checklist/9b1fc...-cl-1": (200, {}, b"{}"),
        }
        with FakeServer(routes) as srv, snapshot_output_at_delete() as seen:
            code, out, err = run_main(
                ["checklist", "delete", "DEV-1234", "9b1fc...-cl-1", "--json"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertIn("[checklist 9b1fc...-cl-1]", seen["stderr"])
        self.assertEqual(seen["stdout"], "")
        self.assertEqual(json.loads(out)["response"], {})


class ItemTests(unittest.TestCase):
    def test_create_picks_most_recent_when_multiple_match(self):
        body = json.dumps({"checklist": {
            "items": [
                {"id": "old", "name": "RO Slack", "orderindex": 0, "date_created": "1000"},
                {"id": "newer", "name": "RO Slack", "orderindex": 1, "date_created": "2000"},
            ],
        }}).encode()
        routes = {"POST /checklist/cl-x/checklist_item": (200, {}, body)}
        with FakeServer(routes) as srv:
            code, out, err = run_main(["item", "create", "cl-x", "RO Slack"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "created item 'RO Slack' [item newer] in checklist cl-x\n")

    def test_create_without_id_falls_back_to_task_get_hint(self):
        body = json.dumps({"checklist": {"items": [{"id": "other", "name": "Other"}]}}).encode()
        routes = {"POST /checklist/cl-x/checklist_item": (200, {}, body)}
        with FakeServer(routes) as srv:
            code, out, err = run_main(["item", "create", "cl-x", "RO Slack"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertIn("(id not returned; see clickup task get)", out)

    def test_edit_resolved_and_unresolved_together_is_a_usage_error(self):
        code, _, err = run_main(
            ["item", "edit", "cl-x", "it-1", "--resolved", "--unresolved"],
            "http://127.0.0.1:9")
        self.assertEqual(code, 2)

    def test_edit_no_parent_sends_null(self):
        routes = {"PUT /checklist/cl-x/checklist_item/it-1": (200, {}, b"{}")}
        with FakeServer(routes) as srv:
            code, out, err = run_main(
                ["item", "edit", "cl-x", "it-1", "--no-parent"], srv.base)
        self.assertEqual(code, 0, err)
        _, _, _, sent = srv.requests[0]
        self.assertEqual(json.loads(sent.decode("utf-8")), {"parent": None})
        self.assertIn("parent=null", out)

    def test_edit_assignee_send_string_and_clear(self):
        routes = {
            "PUT /checklist/cl-x/checklist_item/it-1": (200, {}, b"{}"),
        }
        with FakeServer(routes) as srv:
            code, _, err = run_main(
                ["item", "edit", "cl-x", "it-1", "--assignee", "12345"], srv.base)
            self.assertEqual(code, 0, err)
            _, _, _, sent = srv.requests[0]
            self.assertEqual(json.loads(sent.decode("utf-8")), {"assignee": "12345"})
        with FakeServer(routes) as srv:
            code, _, err = run_main(
                ["item", "edit", "cl-x", "it-1", "--no-assignee"], srv.base)
            self.assertEqual(code, 0, err)
            _, _, _, sent = srv.requests[0]
            self.assertEqual(json.loads(sent.decode("utf-8")), {"assignee": None})

    def test_edit_no_flags_is_a_usage_error(self):
        code, _, err = run_main(["item", "edit", "cl-x", "it-1"], "http://127.0.0.1:9")
        self.assertEqual(code, 2)

    def test_delete_nested_item_prints_subtree_first(self):
        task = json.dumps(TASK_WITH_TAGS).encode()
        routes = {
            "/task/DEV-1234": (200, {}, task),
            "DELETE /checklist/9b1fc...-cl-1/checklist_item/it-2": (200, {}, b""),
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(
                ["item", "delete", "DEV-1234", "it-2"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertIn("deleting from DEV-1234:", out)
        # The parent (it-2) and its child (it-3) both appear in the record.
        self.assertIn("[ ] HU Slack  [item it-2]", out)
        self.assertIn("[ ] HU channel  [item it-3]", out)
        self.assertTrue(out.endswith("deleted item it-2 and 1 sub-item(s)\n"))

    def test_delete_unknown_item_is_a_usage_error_without_delete(self):
        task = json.dumps(TASK_WITH_TAGS).encode()
        with FakeServer({"/task/": (200, {}, task)}) as srv:
            code, out, err = run_main(
                ["item", "delete", "DEV-1234", "it-missing"], srv.base)
        self.assertEqual(code, 2, err)
        self.assertIn("is not on any checklist of the task", err)
        self.assertFalse(any(r[0] == "DELETE" for r in srv.requests))


class LookupTests(unittest.TestCase):
    def test_find_checklist_returns_it_or_lists_options(self):
        task = {"checklists": [{"id": "cl-x", "name": "X"}, {"id": "cl-y", "name": "Y"}]}
        self.assertEqual(clickup.find_checklist(task, "cl-y")["id"], "cl-y")
        with self.assertRaises(clickup.CliError) as ctx:
            clickup.find_checklist(task, "cl-missing")
        self.assertEqual(ctx.exception.exit_code, clickup.EXIT_USAGE)
        self.assertIn("cl-x", str(ctx.exception))

    def test_find_item_returns_checklist_and_item(self):
        cl, item = clickup.find_item(TASK_WITH_TAGS, "it-3")
        self.assertEqual(cl["id"], "9b1fc...-cl-1")
        self.assertEqual(item["id"], "it-3")

    def test_item_subtree_wraps_a_nested_item_with_descendants(self):
        cl = TASK_WITH_TAGS["checklists"][0]
        item = next(i for i in cl["items"] if i["id"] == "it-2")
        wrapped = clickup.item_subtree(cl, item)
        names = [i["id"] for i in wrapped["items"]]
        self.assertEqual(names, ["it-2", "it-3"])
        # The wrapped item is rendered as a root, so its original parent is dropped.
        self.assertIsNone(wrapped["items"][0]["parent"])
        # And its children list is cleared (format_checklist rebuilds from parent ids).
        self.assertEqual(wrapped["items"][0]["children"], [])
        # The whole subtree still renders through format_checklist without surprises.
        lines = clickup.format_checklist(wrapped)
        self.assertEqual(lines[1:], ["    [ ] HU Slack  [item it-2]",
                                     "      [ ] HU channel  [item it-3]"])


def no_users(value):
    raise AssertionError(f"unexpected mention lookup: {value}")


def ids(value):
    return {"me": 7}.get(value) or int(value)


def tasks(value):
    return {"DEV-1": "869abc123"}.get(value, value), "1234567"


BULLET = {"list": {"list": "bullet"}}
CODE_BLOCK = {"code-block": {"code-block": "plain"}}


class ConverterTests(unittest.TestCase):
    CASES = [
        ("plain line\n", [{"text": "plain line\n"}]),
        ("a **bold** b\n", [{"text": "a "}, {"text": "bold", "attributes": {"bold": True}},
                            {"text": " b\n"}]),
        ("*it* and _it_\n", [{"text": "it", "attributes": {"italic": True}}, {"text": " and "},
                             {"text": "it", "attributes": {"italic": True}}, {"text": "\n"}]),
        ("run `x **y**`\n", [{"text": "run "}, {"text": "x **y**", "attributes": {"code": True}},
                             {"text": "\n"}]),
        ("see [docs](https://e.x/a?b=1)\n",
         [{"text": "see "}, {"text": "docs", "attributes": {"link": "https://e.x/a?b=1"}},
          {"text": "\n"}]),
        ("- one\n* two\n", [{"text": "one"}, {"text": "\n", "attributes": BULLET},
                            {"text": "two"}, {"text": "\n", "attributes": BULLET}]),
        ("1. one\n12. two\n", [{"text": "one"}, {"text": "\n", "attributes": {"list": {"list": "ordered"}}},
                               {"text": "two"}, {"text": "\n", "attributes": {"list": {"list": "ordered"}}}]),
        ("- [ ] open\n- [x] done\n",
         [{"text": "open"}, {"text": "\n", "attributes": {"list": {"list": "unchecked"}}},
          {"text": "done"}, {"text": "\n", "attributes": {"list": {"list": "checked"}}}]),
        ("```python\nx = 1\n\n  y\n```\n",
         [{"text": "x = 1"}, {"text": "\n", "attributes": CODE_BLOCK},
          {"text": "\n", "attributes": CODE_BLOCK},
          {"text": "  y"}, {"text": "\n", "attributes": CODE_BLOCK}]),
        ("hi @[me] and @[42]\n", [{"text": "hi "}, {"type": "tag", "user": {"id": 7}},
                                  {"text": " and "}, {"type": "tag", "user": {"id": 42}},
                                  {"text": "\n"}]),
        ("link @task[DEV-1]\n!task[DEV-1]\n",
         [{"text": "link "},
          {"text": "869abc123", "type": "task_mention",
           "task_mention": {"task_id": "869abc123", "team_id": "1234567"}},
          {"text": "\n"},
          {"text": "Task preview 869abc123", "type": "link_preview",
           "link_preview": {"url": "https://app.clickup.com/t/869abc123",
                            "entity": "task:869abc123"}},
          {"text": "\n"}]),
        ("no final newline", [{"text": "no final newline\n"}]),
        ("crlf\r\nline\r\n", [{"text": "crlf\nline\n"}]),
        ("trailing blank lines\n\n\n", [{"text": "trailing blank lines\n"}]),
    ]

    LITERAL = ["# heading", "a*b", "2 * 3 * 4", "snake_case_name", "user@example.com",
               "@word stays", "**unclosed", "`unclosed", "[no](link with space)",
               "| a | b |", "![img](x.png)", "```", "  - nested", "@[] empty",
               "@task[] empty", "!task[ spaced]", "mytask[x]"]

    def test_each_construct(self):
        for text, expected in self.CASES:
            with self.subTest(text=text):
                self.assertEqual(clickup.markdown_to_blocks(text, ids, tasks), expected)

    def test_unsupported_syntax_arrives_literally(self):
        for text in self.LITERAL:
            with self.subTest(text=text):
                blocks = clickup.markdown_to_blocks(text + "\n", no_users, no_users)
                self.assertEqual("".join(b.get("text", "") for b in blocks), text + "\n")

    def test_round_trip(self):
        text = ("Intro **bold**, *italic*, `code` and [a link](https://e.x).\n"
                "\n"
                "- bullet\n- [ ] open\n- [x] done\n"
                "1. first\n2. second\n"
                "```\nline one\n\n  indented\n```\n"
                "after\n")
        self.assertEqual(clickup.blocks_to_text(clickup.markdown_to_blocks(text, no_users, tasks)),
                         text)

    def test_task_links_round_trip_by_internal_id(self):
        text = "See @task[869abc123] and\n!task[869abc123]\n"
        blocks = clickup.markdown_to_blocks(text, no_users, tasks)
        self.assertEqual(clickup.blocks_to_text(blocks), text)

    def test_ui_made_link_preview_of_a_non_task_renders_its_url(self):
        blocks = [{"text": "x", "type": "link_preview",
                   "link_preview": {"url": "https://e.x/doc", "entity": "doc:1"}}, {"text": "\n"}]
        self.assertEqual(clickup.blocks_to_text(blocks), "https://e.x/doc\n")

    def test_render_tags_and_emoji(self):
        blocks = [{"text": "hi "}, {"type": "tag", "user": {"id": 5, "username": "Ann"}},
                  {"text": " "}, {"type": "tag", "user": {"id": 6}}, {"text": " "},
                  {"type": "tag"}, {"text": " "},
                  {"type": "emoticon", "text": "U0001F60A", "emoticon": {"code": "1f60a"}},
                  {"type": "future-kind"}, {"text": "\n"}]
        self.assertEqual(clickup.blocks_to_text(blocks), "hi @Ann @6 @(mention) \U0001F60A\n")

    def test_bare_tag_names_come_from_comment_text(self):
        comment = {"comment": [{"text": "hi "}, {"type": "tag"}, {"text": " end\n"}],
                   "comment_text": "hi  end\n@Jane Doe"}
        self.assertEqual(clickup.bare_tag_names(comment), ["Jane Doe"])
        self.assertEqual(clickup.blocks_to_text(comment["comment"], ["Jane Doe"]),
                         "hi @Jane Doe end\n")
        comment["comment_text"] = "something else"
        self.assertEqual(clickup.bare_tag_names(comment), [])


TEAMS = {"teams": [
    {"id": "999", "members": [{"user": {"id": 1, "username": "Other", "email": "o@x.io"}}]},
    {"id": "1234567", "members": [
        {"user": {"id": 11, "username": "Ann Smith", "email": "ann@x.io"}},
        {"user": {"id": 12, "username": "ann smith", "email": "ann2@x.io"}},
        {"user": {"id": 13, "username": "Bob", "email": "Bob.Jones@x.io"}},
    ]},
]}


class ResolverTests(unittest.TestCase):
    def resolve(self, routes, *values):
        results = []
        with FakeServer(routes) as srv:
            old = clickup.API_BASE
            clickup.API_BASE = srv.base
            try:
                with unittest.mock.patch.dict(os.environ, {clickup.TOKEN_ENV: FAKE_TOKEN}):
                    resolve = clickup.user_resolver("1234567")
                    for value in values:
                        try:
                            results.append(resolve(value))
                        except clickup.CliError as exc:
                            results.append(exc)
            finally:
                clickup.API_BASE = old
                clickup._token = None
        return results, srv.requests

    def test_numeric_ids_need_no_request_or_token(self):
        with unittest.mock.patch.object(clickup, "load_token", no_users):
            self.assertEqual(clickup.user_resolver("1")("42"), 42)

    def test_me_is_looked_up_once(self):
        routes = {"GET /user": (200, {}, json.dumps({"user": {"id": 77}}).encode())}
        results, requests = self.resolve(routes, "me", "ME")
        self.assertEqual(results, [77, 77])
        self.assertEqual(len(requests), 1)

    def test_email_username_and_team_read_once(self):
        routes = {"GET /team": (200, {}, json.dumps(TEAMS).encode())}
        results, requests = self.resolve(routes, "bob.jones@X.io", "Ann Smith", "bob")
        self.assertEqual(results, [13, 11, 13])
        self.assertEqual(len(requests), 1)

    def test_ambiguous_and_unknown_are_usage_errors_with_candidates(self):
        routes = {"GET /team": (200, {}, json.dumps(TEAMS).encode())}
        (ambiguous, unknown), _ = self.resolve(routes, "ANN SMITH", "Bobb")
        self.assertEqual(ambiguous.exit_code, 2)
        self.assertIn("matches 2 members", str(ambiguous))
        self.assertIn("hint: Ann Smith <ann@x.io> (id 11)", str(ambiguous))
        self.assertEqual(unknown.exit_code, 2)
        self.assertIn("no member of workspace 1234567 matches 'Bobb'", str(unknown))
        self.assertIn("did you mean Bob <Bob.Jones@x.io> (id 13)", str(unknown))
        self.assertNotIn("Other", str(unknown))

    def test_guest_without_members_gets_a_clear_error(self):
        teams = {"teams": [{"id": "1234567", "members": []}]}
        (err,), _ = self.resolve({"GET /team": (200, {}, json.dumps(teams).encode())}, "Ann")
        self.assertEqual(err.exit_code, 2)
        self.assertIn("sees no members of workspace 1234567", str(err))
        self.assertIn("@[me] or a numeric", str(err))

    def test_refused_team_read_is_a_usage_error(self):
        refused = json.dumps({"err": "Nope", "ECODE": "ACCESS_1"}).encode()
        (err,), _ = self.resolve({"GET /team": (401, {}, refused)}, "Ann")
        self.assertEqual(err.exit_code, 2)
        self.assertIn("was refused (Nope [ACCESS_1, HTTP 401])", str(err))

    def test_rate_limited_team_read_stays_an_api_error(self):
        limited = json.dumps({"err": "Rate limit reached", "ECODE": "APP_002"}).encode()
        (err,), _ = self.resolve({"GET /team": (429, {}, limited)}, "Ann")
        self.assertEqual(err.exit_code, 1)
        self.assertNotIn("refused", str(err))


COMMENTS = json.loads((ROOT / "tests" / "fixtures" / "comments.json").read_text(encoding="utf-8"))


def comment_page(start, count):
    """`count` comments, newest first, with ids and dates counting down from `start`."""
    return {"comments": [{"id": str(start - n), "date": str(1790000000000 + start - n),
                          "comment": [{"text": f"c{start - n}\n"}],
                          "user": {"username": "U"}} for n in range(count)]}


class CommentReadTests(unittest.TestCase):
    def test_list_prints_oldest_first_with_markdown(self):
        routes = {"GET /task/DEV-1234/comment": (200, {}, json.dumps(COMMENTS).encode())}
        with FakeServer(routes) as srv:
            code, out, err = run_main(["comment", "list", "DEV-1234"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, (
            "[comment 90120269517292] Test User · 2026-09-27 18:56 UTC · 2 replies\n"
            "  rich **bold** @Test User\n"
            "  - item\n"
            "  ```\n"
            "  x = 1\n"
            "  ```\n"
            "\n"
            "[comment 90120269517295] Test User · 2026-09-27 18:56 UTC · resolved"
            " · assigned Other Person\n"
            "  plain only\n"))
        self.assertIn("custom_task_ids=true", srv.requests[0][1])

    def test_list_flags_a_full_page(self):
        routes = {"GET /task/869abc123/comment": (200, {}, json.dumps(comment_page(100, 25)).encode())}
        with FakeServer(routes) as srv:
            code, out, err = run_main(["comment", "list", "869abc123"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("[comment 76] U"), out[:40])
        self.assertTrue(out.endswith("\nshowing the newest 25; --all for older comments\n"))
        self.assertEqual(len(srv.requests), 1)

    def test_list_all_follows_pages_until_a_short_one(self):
        routes = {
            "GET /task/869abc123/comment?start=1790000000076&start_id=76":
                (200, {}, json.dumps(comment_page(76, 25)).encode()),
            "GET /task/869abc123/comment?start=1790000000052&start_id=52":
                (200, {}, json.dumps(comment_page(51, 3)).encode()),
            "GET /task/869abc123/comment": (200, {}, json.dumps(comment_page(100, 25)).encode()),
        }
        with FakeServer(routes) as srv:
            code, out, err = run_main(["comment", "list", "869abc123", "--all"], srv.base)
            self.assertEqual(code, 0, err)
            self.assertEqual(len(srv.requests), 3)
            self.assertNotIn("showing the newest", out)
            # The repeated boundary comment (76) is shown once; 100..49 minus nothing = 52 ids.
            self.assertEqual(out.count("[comment "), 52)
            self.assertTrue(out.startswith("[comment 49] U"), out[:40])
            code, out, _ = run_main(["comment", "list", "869abc123", "--all", "--json"], srv.base)
        self.assertEqual(len(json.loads(out)["comments"]), 52)

    def test_list_all_stops_when_a_page_brings_nothing_new(self):
        page = json.dumps(comment_page(100, 25)).encode()
        with FakeServer({"GET /task/869abc123/comment": (200, {}, page)}) as srv:
            code, out, err = run_main(["comment", "list", "869abc123", "--all"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(srv.requests), 2)

    def test_empty_list_and_thread(self):
        empty = json.dumps({"comments": []}).encode()
        with FakeServer({"GET /": (200, {}, empty)}) as srv:
            self.assertEqual(run_main(["comment", "list", "DEV-1"], srv.base)[1], "(no comments)\n")
            self.assertEqual(run_main(["comment", "thread", "5"], srv.base)[1], "(no replies)\n")

    def test_thread_prints_replies_oldest_first(self):
        routes = {"GET /comment/5/reply": (200, {}, json.dumps(comment_page(9, 2)).encode())}
        with FakeServer(routes) as srv:
            code, out, err = run_main(["comment", "thread", "5"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "[comment 8] U · 2026-09-21 14:13 UTC\n  c8\n\n"
                              "[comment 9] U · 2026-09-21 14:13 UTC\n  c9\n")

    def test_comment_id_must_be_a_number(self):
        with FakeServer({}) as srv:
            code, _, err = run_main(["comment", "thread", "DEV-1"], srv.base)
        self.assertEqual(code, 2)
        self.assertIn("is not a comment id", err)
        self.assertEqual(srv.requests, [])


CREATED = json.dumps({"id": 901, "hist_id": "h", "date": 1}).encode()


class TempMarkdown:
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def md(self, text):
        path = self.dir / "c.md"
        path.write_bytes(text.encode("utf-8"))
        return str(path)


class CommentWriteTests(TempMarkdown, unittest.TestCase):
    def test_create_posts_rich_text_without_notifying(self):
        routes = {"POST /task/DEV-1234/comment": (200, {}, CREATED)}
        with FakeServer(routes) as srv:
            code, out, err = run_main(["comment", "create", "DEV-1234", "--file",
                                       self.md("hi **there** @[42]\n")], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "commented on DEV-1234 · comment 901\n")
        _, path, _, sent = srv.requests[0]
        self.assertIn("custom_task_ids=true", path)
        self.assertEqual(json.loads(sent.decode("utf-8")), {
            "comment": [{"text": "hi "}, {"text": "there", "attributes": {"bold": True}},
                        {"text": " "}, {"type": "tag", "user": {"id": 42}}, {"text": "\n"}],
            "notify_all": False})

    def test_reply_with_assign_me_and_notify_all(self):
        routes = {"GET /user": (200, {}, b'{"user": {"id": 7}}'),
                  "POST /comment/55/reply": (200, {}, CREATED)}
        with FakeServer(routes) as srv:
            code, out, err = run_main(["comment", "create", "--reply-to", "55", "--file",
                                       self.md("ok\n"), "--assign", "me", "--notify-all"],
                                      srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "replied to comment 55 · comment 901\n")
        self.assertEqual(json.loads(srv.requests[-1][3].decode("utf-8")),
                         {"comment": [{"text": "ok\n"}], "notify_all": True, "assignee": 7})

    def test_reply_without_id_points_to_the_thread(self):
        with FakeServer({"POST /comment/55/reply": (200, {}, b"{}")}) as srv:
            code, out, err = run_main(["comment", "create", "--reply-to", "55", "--file",
                                       self.md("ok\n")], srv.base)
        self.assertEqual(code, 0, err)
        self.assertIn("see clickup comment thread 55", out)

    def test_dry_run_prints_body_and_sends_nothing(self):
        with FakeServer({}) as srv:
            code, out, err = run_main(["comment", "create", "DEV-1234", "--file",
                                       self.md("- a\n"), "--dry-run"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"comment": [
            {"text": "a"}, {"text": "\n", "attributes": {"list": {"list": "bullet"}}}],
            "notify_all": False})
        self.assertEqual(err, "dry run: nothing sent (POST /task/DEV-1234/comment)\n")
        self.assertEqual(srv.requests, [])

    def test_dry_run_needs_no_token_without_lookups(self):
        result = run_cli("comment", "create", "DEV-1", "--file", self.md("x\n"), "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_custom_id_without_workspace_is_a_usage_error(self):
        # An internal id needs no workspace; a custom id cannot be resolved without one.
        md = self.md("x\n")
        ok = run_cli("comment", "create", "869abc123", "--file", md, "--dry-run",
                     env_extra={clickup.WORKSPACE_ENV: ""})
        self.assertEqual(ok.returncode, 0, ok.stderr)
        missing = run_cli("comment", "create", "DEV-1", "--file", md, "--dry-run",
                          env_extra={clickup.WORKSPACE_ENV: ""})
        self.assertEqual(missing.returncode, 2)
        self.assertIn(b"no ClickUp workspace id; set CLICKUP_WORKSPACE_ID", missing.stderr)
        flag = run_cli("--workspace", "42", "comment", "create", "DEV-1", "--file", md, "--dry-run",
                       env_extra={clickup.WORKSPACE_ENV: ""})
        self.assertEqual(flag.returncode, 0, flag.stderr)

    def test_dry_run_still_resolves_mentions_with_reads_only(self):
        routes = {"GET /user": (200, {}, b'{"user": {"id": 7}}')}
        with FakeServer(routes) as srv:
            code, out, err = run_main(["comment", "create", "DEV-1", "--file",
                                       self.md("@[me]\n"), "--dry-run"], srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["comment"][0], {"type": "tag", "user": {"id": 7}})
        self.assertEqual([r[0] for r in srv.requests], ["GET"])

    def test_target_errors_and_empty_file(self):
        with FakeServer({}) as srv:
            for argv in (["comment", "create", "--file", self.md("x")],
                         ["comment", "create", "DEV-1", "--reply-to", "5", "--file", self.md("x")],
                         ["comment", "create", "DEV-1", "--file", self.md(" \n")],
                         ["comment", "create", "DEV-1"]):
                code, _, err = run_main(argv, srv.base)
                self.assertEqual(code, 2, argv)
            self.assertIn("empty comment", run_main(
                ["comment", "create", "DEV-1", "--file", self.md("\n")], srv.base)[2])
        self.assertEqual(srv.requests, [])


class CommentEditTests(TempMarkdown, unittest.TestCase):
    def edit(self, *argv, routes=None):
        with FakeServer(routes or {"PUT /comment/55": (200, {}, b"{}")}) as srv:
            code, out, err = run_main(["comment", "edit", "55", *argv], srv.base)
        return code, out, err, srv.requests

    def test_resolve_sends_only_resolved(self):
        code, out, err, requests = self.edit("--resolve")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "edited comment 55: resolved=true\n")
        self.assertEqual(len(requests), 1)
        self.assertEqual(json.loads(requests[0][3].decode("utf-8")), {"resolved": True})

    def test_text_unresolve_and_unassign(self):
        code, out, err, requests = self.edit("--file", self.md("*new*\n"), "--unresolve",
                                             "--unassign")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "edited comment 55: text, resolved=false, unassigned\n")
        self.assertEqual(json.loads(requests[0][3].decode("utf-8")), {
            "comment": [{"text": "new", "attributes": {"italic": True}}, {"text": "\n"}],
            "resolved": False, "assignee": 0})

    def test_assign_numeric(self):
        code, out, err, requests = self.edit("--assign", "42")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(requests[0][3].decode("utf-8")), {"assignee": 42})

    def test_dry_run_sends_nothing(self):
        code, out, err, requests = self.edit("--resolve", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"resolved": True})
        self.assertEqual(err, "dry run: nothing sent (PUT /comment/55)\n")
        self.assertEqual(requests, [])

    def test_usage_errors_send_nothing(self):
        for argv in ([], ["--resolve", "--unresolve"], ["--assign", "me", "--unassign"]):
            code, _, _, requests = self.edit(*argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(requests, [], argv)

    def test_unknown_comment_is_an_api_error(self):
        missing = json.dumps({"err": "Comment not found", "ECODE": "OAUTH_066"}).encode()
        code, _, err, _ = self.edit("--resolve", routes={"PUT /comment/55": (404, {}, missing)})
        self.assertEqual(code, 1)
        self.assertIn("Comment not found", err)


class CommentDeleteTests(unittest.TestCase):
    ROUTES = {
        "GET /task/DEV-1234/comment": (200, {}, json.dumps(COMMENTS).encode()),
        "GET /comment/90120269517292/reply": (200, {}, json.dumps(comment_page(9, 2)).encode()),
        "DELETE /comment/": (200, {}, b"{}"),
    }

    def run_delete(self, *argv):
        with FakeServer(self.ROUTES) as srv, snapshot_output_at_delete() as seen:
            code, out, err = run_main(["comment", "delete", *argv], srv.base)
        return code, out, err, seen, srv.requests

    def test_task_comment_record_is_out_before_the_delete(self):
        code, out, err, seen, requests = self.run_delete("90120269517295", "--task", "DEV-1234")
        self.assertEqual(code, 0, err)
        self.assertTrue(seen["stdout"].startswith(
            "deleting on DEV-1234:\n[comment 90120269517295] Test User"), seen["stdout"])
        self.assertIn("  plain only\n", seen["stdout"])
        self.assertTrue(out.endswith("deleted comment 90120269517295\n"))
        self.assertEqual(requests[-1][:2], ("DELETE", "/comment/90120269517295"))

    def test_reply_json_record_goes_to_stderr(self):
        code, out, err, seen, _ = self.run_delete("8", "--parent", "90120269517292", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(seen["stdout"], "")
        self.assertIn("deleting under comment 90120269517292:\n[comment 8] U", seen["stderr"])
        self.assertEqual(json.loads(out), {"deleted": comment_page(9, 2)["comments"][1],
                                           "response": {}})

    def test_not_found_is_a_usage_error_without_delete(self):
        code, _, err, _, requests = self.run_delete("8", "--task", "DEV-1234")
        self.assertEqual(code, 2)
        self.assertIn("comment 8 not found on DEV-1234", err)
        self.assertIn("pass --parent", err)
        self.assertFalse(any(r[0] == "DELETE" for r in requests))

    def test_needs_exactly_one_location(self):
        for argv in (["8"], ["8", "--task", "DEV-1", "--parent", "9"]):
            code, _, _, _, requests = self.run_delete(*argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(requests, [])


class TimeParseTests(unittest.TestCase):
    def test_durations(self):
        for text, ms in (("1h30m", 5400000), ("1h 30m", 5400000), ("90m", 5400000),
                         ("1.5h", 5400000), ("0.25h", 900000), ("2h", 7200000), ("24h", 86400000)):
            self.assertEqual(clickup.parse_duration(text), ms, text)

    def test_bad_durations(self):
        for text in ("", "abc", "0m", "25h", "90", "30m1h", "1h foo", "1s", "-30m", "1h1h",
                     "0.01h", "0.5m"):
            with self.assertRaises(clickup.CliError) as ctx:
                clickup.parse_duration(text)
            self.assertEqual(ctx.exception.exit_code, 2, text)
            self.assertIn("hint: use forms like 1h30m", str(ctx.exception))

    def test_start_forms_are_local_time(self):
        expected = int(datetime(2026, 9, 28, 9, 15).astimezone().timestamp() * 1000)
        self.assertEqual(clickup.parse_start("2026-09-28 09:15"), expected)
        self.assertEqual(clickup.parse_start("2026-09-28T09:15"), expected)
        today = datetime.combine(datetime.now().date(), datetime.min.time()).replace(hour=9, minute=15)
        self.assertEqual(clickup.parse_start("09:15"), int(today.astimezone().timestamp() * 1000))

    def test_bad_start(self):
        for text in ("bad", "2026-09-28", "25:00", "1969-12-31 10:00", "28.09.2026 09:15"):
            with self.assertRaises(clickup.CliError) as ctx:
                clickup.parse_start(text)
            self.assertEqual(ctx.exception.exit_code, 2, text)

    def test_format_duration(self):
        self.assertEqual([clickup.format_duration(v) for v in
                          (5400000, "2700000", 7200000, 59999, -1790000000000, None)],
                         ["1h30m", "45m", "2h", "<1m", "running", "?"])

    def test_format_entry_tolerates_strings_and_ints(self):
        entry = dict(ENTRY, start=int(ENTRY["start"]), duration=int(ENTRY["duration"]))
        self.assertEqual(clickup.format_time_entry(entry), clickup.format_time_entry(ENTRY))
        self.assertEqual(clickup.format_time_entry(ENTRY)[1], "  code review")
        self.assertRegex(clickup.format_time_entry(ENTRY)[0],
                         r"^\[entry 5281448254700684646\] Test User · \d{4}-\d\d-\d\d \d\d:\d\d "
                         r"[+-]\d{4} · 1h30m · not billable$")


def entry_record(entry_id, duration, **extra):
    return {"id": entry_id, "task": {"id": "869abc123", "custom_id": "DEV-1234"},
            "user": {"id": 1, "username": "Test User"}, "billable": False,
            "start": "1790591387651", "end": "0", "duration": str(duration),
            "description": "", **extra}


ENTRY = entry_record("5281448254700684646", 5400000, description="code review")
ENTRIES = {"data": [ENTRY, entry_record("5281448254700684647", 900000, billable=True),
                    entry_record("5281448254700684648", -1790591387651)]}
TIME_PATH = "/team/1234567/time_entries"


class TimeCommandTests(unittest.TestCase):
    def run_time(self, routes, *argv):
        with FakeServer(routes) as srv, snapshot_output_at_delete() as seen:
            code, out, err = run_main(["time", *argv], srv.base)
        self.assertNotIn(FAKE_TOKEN, out + err)
        return code, out, err, srv.requests, seen

    @staticmethod
    def query(request):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request[1]).query))

    @staticmethod
    def body(request):
        return json.loads(request[3].decode("utf-8"))

    def test_list_by_custom_id(self):
        routes = {f"GET {TIME_PATH}": (200, {}, json.dumps(ENTRIES).encode())}
        code, out, err, requests, _ = self.run_time(routes, "list", "DEV-1234")
        self.assertEqual(code, 0, err)
        self.assertEqual(urllib.parse.urlsplit(requests[0][1]).path, TIME_PATH)
        self.assertEqual(self.query(requests[0]), {"task_id": "DEV-1234", "custom_task_ids": "true",
                                                   "team_id": "1234567"})
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("[entry 5281448254700684646] Test User · "))
        self.assertTrue(lines[0].endswith(" · 1h30m · not billable"))
        self.assertEqual(lines[1], "  code review")
        self.assertTrue(lines[2].endswith(" · 15m · billable"))
        self.assertIn(" · running · ", lines[3])
        self.assertEqual(lines[-1], "total: 1h45m in 3 entries in the last 30 days, 1 running")

    def test_list_by_internal_id_with_since(self):
        routes = {f"GET {TIME_PATH}": (200, {}, json.dumps(ENTRIES).encode())}
        before = int(time.time() * 1000)
        code, out, err, requests, _ = self.run_time(routes, "list", "869abc123", "--since", "2026-01-01")
        self.assertEqual(code, 0, err)
        query = self.query(requests[0])
        self.assertEqual(query["task_id"], "869abc123")
        self.assertNotIn("custom_task_ids", query)
        self.assertEqual(int(query["start_date"]),
                         int(datetime(2026, 1, 1).astimezone().timestamp() * 1000))
        self.assertGreaterEqual(int(query["end_date"]), before)
        self.assertTrue(out.endswith("since 2026-01-01, 1 running\n"))

    def test_list_empty_and_json(self):
        routes = {f"GET {TIME_PATH}": (200, {}, b'{"data": []}')}
        code, out, err, _, _ = self.run_time(routes, "list", "DEV-1234")
        self.assertEqual((code, out), (0, "no time entries by you on DEV-1234 in the last 30 days\n"))
        routes = {f"GET {TIME_PATH}": (200, {}, json.dumps(ENTRIES).encode())}
        code, out, err, _, _ = self.run_time(routes, "list", "DEV-1234", "--json")
        self.assertEqual((code, json.loads(out)), (0, ENTRIES))

    def test_list_filter_ignored_by_clickup_is_a_wrong_task_id(self):
        routes = {f"GET {TIME_PATH}": (200, {}, json.dumps(ENTRIES).encode())}
        for argv in (["DEV-9999"], ["DEV-9999", "--json"]):
            code, out, err, _, _ = self.run_time(routes, "list", *argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(out, "")
            self.assertIn("error: task DEV-9999 not found", err)

    def test_add_default_start_ends_now(self):
        routes = {f"POST {TIME_PATH}": (200, {}, json.dumps({"data": ENTRY}).encode()),
                  f"PUT {TIME_PATH}/": (200, {}, json.dumps({"data": [ENTRY]}).encode())}
        now = int(time.time() * 1000)
        code, out, err, requests, _ = self.run_time(
            routes, "add", "DEV-1234", "--duration", "1h30m", "--description", "code review")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.query(requests[0]), {"custom_task_ids": "true", "team_id": "1234567"})
        body = self.body(requests[0])
        self.assertEqual({k: body[k] for k in ("tid", "duration", "description")},
                         {"tid": "DEV-1234", "duration": 5400000, "description": "code review"})
        self.assertNotIn("billable", body)
        self.assertEqual(body["start"] % 60000, 0)
        self.assertLess(abs(body["start"] + body["duration"] - now), 65000)
        self.assertEqual(body["end"], body["start"] + body["duration"])
        self.assertEqual(requests[1][:2], ("PUT", f"{TIME_PATH}/5281448254700684646"))
        self.assertEqual(self.body(requests[1]),
                         {k: body[k] for k in ("start", "end", "duration")})
        self.assertTrue(out.startswith("added 1h30m to DEV-1234, starting "))
        self.assertTrue(out.endswith(" [entry 5281448254700684646]\n"))

    def test_add_start_and_billable(self):
        routes = {f"POST {TIME_PATH}": (200, {}, b'{"data": {}}')}
        code, out, err, requests, _ = self.run_time(
            routes, "add", "869abc123", "--duration", "45m", "--start", "2026-09-28 09:15", "--billable")
        self.assertEqual(code, 0, err)
        body = self.body(requests[0])
        start = clickup.parse_start("2026-09-28 09:15")
        self.assertEqual(body, {"tid": "869abc123", "duration": 2700000, "billable": True,
                                "start": start, "end": start + 2700000})
        self.assertEqual(self.query(requests[0]), {})
        self.assertEqual(len(requests), 1)
        self.assertIn("(id not returned; see clickup time list 869abc123)", out)

    def test_add_failed_follow_up_put_names_the_created_entry(self):
        routes = {f"POST {TIME_PATH}": (200, {}, json.dumps({"data": ENTRY}).encode()),
                  f"PUT {TIME_PATH}/": (500, {}, b'{"err": "boom", "ECODE": "X"}')}
        code, out, err, _, _ = self.run_time(routes, "add", "DEV-1234", "--duration", "1h")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("hint: entry 5281448254700684646 was created", err)

    def test_add_bad_input_sends_nothing(self):
        for argv in (["--duration", "90"], ["--duration", "1h", "--start", "tomorrow"],
                     ["--duration", "1h", "--start", "2099-01-01 09:00"]):
            code, out, err, requests, _ = self.run_time({}, "add", "DEV-1234", *argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(requests, [])
            self.assertEqual(err.splitlines()[0][:7], "error: ")

    def test_add_wrong_task_is_a_usage_error(self):
        body = b'{"err": "You do not have access to this task", "ECODE": "TIMEENTRY_053"}'
        code, _, err, _, _ = self.run_time({f"POST {TIME_PATH}": (400, {}, body)},
                                           "add", "DEV-9999", "--duration", "1h")
        self.assertEqual(code, 2)
        self.assertIn("TIMEENTRY_053", err)
        self.assertIn("hint: this usually means a wrong task id", err)

    def test_edit_sends_only_what_changed(self):
        routes = {f"GET {TIME_PATH}/": (200, {}, json.dumps({"data": ENTRY}).encode()),
                  f"PUT {TIME_PATH}/": (200, {}, json.dumps({"data": [ENTRY]}).encode())}
        old_start, new_start = int(ENTRY["start"]), clickup.parse_start("2026-09-28 09:15")
        cases = ((["--duration", "45m"],
                  {"start": old_start, "end": old_start + 2700000, "duration": 2700000}),
                 (["--start", "2026-09-28 09:15"],
                  {"start": new_start, "end": new_start + 5400000, "duration": 5400000}),
                 (["--start", "2026-09-28 09:15", "--duration", "45m"],
                  {"start": new_start, "end": new_start + 2700000, "duration": 2700000}),
                 (["--description", ""], {"description": ""}),
                 (["--no-billable"], {"billable": False}))
        for argv, expected in cases:
            code, out, err, requests, _ = self.run_time(routes, "edit", "5281448254700684646", *argv)
            self.assertEqual(code, 0, err)
            self.assertEqual([r[:2] for r in requests],
                             [("GET", f"{TIME_PATH}/5281448254700684646"),
                              ("PUT", f"{TIME_PATH}/5281448254700684646")])
            self.assertEqual(self.body(requests[1]), expected, argv)
            self.assertTrue(out.startswith("updated entry 5281448254700684646: "))

    def test_edit_without_change_or_with_bad_input_sends_nothing(self):
        for argv in ([], ["--duration", "abc"], ["--start", "x"], ["--billable", "--no-billable"]):
            code, _, _, requests, _ = self.run_time({}, "edit", "5281448254700684646", *argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(requests, [])
        code, _, _, requests, _ = self.run_time({}, "edit", "abc", "--duration", "1h")
        self.assertEqual((code, requests), (2, []))

    def test_edit_timing_of_running_or_into_future_sends_no_put(self):
        running = entry_record("5281448254700684648", -1790591387651)
        cases = ((running, ["--duration", "1h"], "is a running timer"),
                 (ENTRY, ["--start", "2099-01-01 09:00"], "would end in the future"))
        for entry, argv, message in cases:
            routes = {f"GET {TIME_PATH}/": (200, {}, json.dumps({"data": entry}).encode())}
            code, _, err, requests, _ = self.run_time(routes, "edit", entry["id"], *argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual([r[0] for r in requests], ["GET"])
            self.assertIn(message, err)

    def test_edit_wrong_or_deleted_id_sends_no_put(self):
        routes = {f"GET {TIME_PATH}/": (200, {}, b'{"data": null}'),
                  f"PUT {TIME_PATH}/": (200, {}, json.dumps({"data": [ENTRY]}).encode())}
        code, out, err, requests, _ = self.run_time(routes, "edit", "999", "--duration", "1h")
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(any(r[0] == "PUT" for r in requests))
        self.assertIn("error: time entry 999 not found", err)
        self.assertIn("hint: time entry ids come from clickup time list", err)

    def test_delete_record_is_out_before_the_delete(self):
        routes = {f"GET {TIME_PATH}/": (200, {}, json.dumps({"data": ENTRY}).encode()),
                  f"DELETE {TIME_PATH}/": (200, {}, json.dumps({"data": [ENTRY]}).encode())}
        code, out, err, requests, seen = self.run_time(routes, "delete", "5281448254700684646")
        self.assertEqual(code, 0, err)
        self.assertTrue(seen["stdout"].startswith(
            "deleting time entry on DEV-1234:\n[entry 5281448254700684646] Test User"), seen["stdout"])
        self.assertIn("  code review\n", seen["stdout"])
        self.assertEqual(requests[-1][:2], ("DELETE", f"{TIME_PATH}/5281448254700684646"))
        self.assertTrue(out.endswith("deleted time entry 5281448254700684646\n"))

    def test_delete_json_record_goes_to_stderr(self):
        routes = {f"GET {TIME_PATH}/": (200, {}, json.dumps({"data": ENTRY}).encode()),
                  f"DELETE {TIME_PATH}/": (200, {}, json.dumps({"data": [ENTRY]}).encode())}
        code, out, err, _, seen = self.run_time(routes, "delete", "5281448254700684646", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(seen["stdout"], "")
        self.assertIn("deleting time entry on DEV-1234:", seen["stderr"])
        self.assertEqual(json.loads(out), {"deleted": ENTRY, "response": {"data": [ENTRY]}})

    def test_delete_wrong_id_sends_no_delete(self):
        routes = {f"GET {TIME_PATH}/": (200, {}, b'{"data": null}'),
                  f"DELETE {TIME_PATH}/": (200, {}, b'{"data": null}')}
        code, out, err, requests, _ = self.run_time(routes, "delete", "999")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("hint: time entry ids come from clickup time list", err)
        self.assertFalse(any(r[0] == "DELETE" for r in requests))


class TaskLinkTests(TempMarkdown, unittest.TestCase):
    def test_parse_task_ref(self):
        self.assertEqual(clickup.parse_task_ref("https://app.clickup.com/t/869abc123"),
                         ("869abc123", None))
        self.assertEqual(clickup.parse_task_ref(
            "https://app.clickup.com/t/1234567/DEV-6528?comment=9"), ("DEV-6528", "1234567"))
        self.assertEqual(clickup.parse_task_ref("DEV-6528"), ("DEV-6528", None))
        with self.assertRaises(clickup.CliError) as ctx:
            clickup.parse_task_ref("https://app.clickup.com/v/l/abc")
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_create_looks_up_each_linked_task_once(self):
        task = json.dumps({"id": "869abc123", "team_id": "1234567"}).encode()
        routes = {"GET /task/DEV-1234": (200, {}, task),
                  "POST /task/DEV-9/comment": (200, {}, CREATED)}
        text = ("@task[https://app.clickup.com/t/1234567/DEV-1234?comment=1]\n"
                "!task[DEV-1234]\n")
        with FakeServer(routes) as srv:
            code, out, err = run_main(["comment", "create", "DEV-9", "--file", self.md(text)],
                                      srv.base)
        self.assertEqual(code, 0, err)
        gets = [r for r in srv.requests if r[0] == "GET"]
        self.assertEqual(len(gets), 1)
        self.assertIn("custom_task_ids=true", gets[0][1])
        sent = json.loads(srv.requests[-1][3].decode("utf-8"))["comment"]
        self.assertEqual(sent[0]["task_mention"], {"task_id": "869abc123", "team_id": "1234567"})
        self.assertEqual(sent[2]["link_preview"]["entity"], "task:869abc123")

    def test_unknown_linked_task_is_a_usage_error_before_posting(self):
        wrong = json.dumps({"err": "Team not authorized", "ECODE": "OAUTH_027"}).encode()
        with FakeServer({"GET /task/": (401, {}, wrong)}) as srv:
            code, _, err = run_main(["comment", "create", "DEV-9", "--file",
                                     self.md("@task[DEV-404]\n")], srv.base)
        self.assertEqual(code, 2)
        self.assertIn("cannot link task 'DEV-404': Team not authorized", err)
        self.assertIn("wrong task id", err)
        self.assertFalse(any(r[0] == "POST" for r in srv.requests))

    def test_rate_limited_task_lookup_stays_an_api_error(self):
        limited = json.dumps({"err": "Rate limit reached", "ECODE": "APP_002"}).encode()
        with FakeServer({"GET /task/": (429, {}, limited)}) as srv:
            code, _, err = run_main(["comment", "create", "DEV-9", "--file",
                                     self.md("@task[DEV-1]\n")], srv.base)
        self.assertEqual(code, 1, err)
        self.assertFalse(any(r[0] == "POST" for r in srv.requests))


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.file = self.dir / "shot 1.png"
        self.data = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
        self.file.write_bytes(self.data)

    def test_upload_sends_multipart_by_custom_id(self):
        resp = json.dumps({"id": "att-1.png", "title": "shot 1.png",
                           "url": "https://t.example/att-1.png"}).encode()
        with FakeServer({"POST /task/DEV-1234/attachment": (200, {}, resp)}) as srv:
            code, out, err = run_main(["attachment", "upload", "DEV-1234", str(self.file)],
                                      srv.base)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "uploaded shot 1.png · attachment att-1.png"
                              " · https://t.example/att-1.png\n")
        method, path, headers, sent = srv.requests[0]
        self.assertIn("custom_task_ids=true", path)
        self.assertIn("team_id=1234567", path)
        content_type = headers["Content-Type"]
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="), content_type)
        boundary = content_type.split("boundary=", 1)[1].encode()
        self.assertTrue(sent.startswith(b"--" + boundary + b"\r\n"))
        self.assertTrue(sent.endswith(b"\r\n--" + boundary + b"--\r\n"))
        self.assertIn(b'name="attachment"; filename="shot 1.png"', sent)
        self.assertIn(b"Content-Type: image/png\r\n\r\n" + self.data + b"\r\n", sent)
        self.assertNotIn(str(self.dir).encode(), sent)

    def test_upload_by_internal_id_has_no_custom_id_query(self):
        with FakeServer({"POST /task/869abc123/attachment": (200, {}, b"{}")}) as srv:
            code, _, err = run_main(["attachment", "upload", "869abc123", str(self.file)],
                                    srv.base)
        self.assertEqual(code, 0, err)
        self.assertNotIn("custom_task_ids", srv.requests[0][1])

    def test_missing_file_is_a_usage_error_without_request(self):
        with FakeServer({}) as srv:
            code, _, err = run_main(["attachment", "upload", "DEV-1234",
                                     str(self.dir / "missing.png")], srv.base)
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)
        self.assertEqual(srv.requests, [])

    def test_missing_file_is_checked_before_the_token(self):
        result = run_cli("attachment", "upload", "DEV-1", str(self.dir / "missing.png"))
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_multipart_filename_is_quoted_safely(self):
        body, _ = clickup.build_multipart("attachment", 'dir/a\r\n"b".txt', b"x", "text/plain")
        self.assertIn(b'filename="a\\"b\\".txt"', body)
        # A backslash is a legal filename character on POSIX (on Windows it is a separator).
        with unittest.mock.patch.object(clickup.os.path, "basename", posixpath.basename):
            body, _ = clickup.build_multipart("attachment", "odd\\", b"x", "text/plain")
        self.assertIn(b'filename="odd\\\\"', body)


class DownloadTests(unittest.TestCase):
    def _task(self, base, size, path="/file"):
        return {"attachments": [{"id": "a1.png", "title": "shot.png", "mimetype": "image/png",
                                 "size": size, "url": base + path}]}

    def test_download_ok_and_name_clash(self):
        data = b"\x89PNG" + b"0" * 100
        with FakeServer({"/file": (200, {"Content-Type": "image/png"}, data)}) as srv, \
                tempfile.TemporaryDirectory() as tmp:
            task = self._task(srv.base, len(data))
            task["attachments"].append(dict(task["attachments"][0], id="a2.png"))
            out = io.StringIO()
            clickup.download_attachments(task, Path(tmp) / "new", out)
            self.assertEqual((Path(tmp) / "new" / "shot.png").read_bytes(), data)
            self.assertEqual((Path(tmp) / "new" / "a2.png-shot.png").read_bytes(), data)
            self.assertEqual(len(out.getvalue().splitlines()), 2)
            # The API token must never be sent to the attachment host.
            self.assertNotIn("Authorization", srv.requests[0][2])

    def test_size_mismatch_fails(self):
        with FakeServer({"/file": (200, {"Content-Type": "image/png"}, b"abc")}) as srv, \
                tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(clickup.CliError):
                clickup.download_attachments(self._task(srv.base, 999), tmp, io.StringIO())
            self.assertFalse((Path(tmp) / "shot.png").exists())

    def test_failed_rerun_keeps_earlier_download(self):
        with FakeServer({"/file": (403, {"Content-Type": "text/plain"}, b"expired")}) as srv, \
                tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "shot.png").write_bytes(b"earlier")
            with self.assertRaises(clickup.CliError):
                clickup.download_attachments(self._task(srv.base, 7), tmp, io.StringIO())
            self.assertEqual((Path(tmp) / "shot.png").read_bytes(), b"earlier")
            self.assertFalse((Path(tmp) / "shot.png.part").exists())

    def test_directory_that_is_a_file_is_a_usage_error(self):
        with tempfile.NamedTemporaryFile(delete=False) as fh:
            path = fh.name
        try:
            with self.assertRaises(clickup.CliError) as ctx:
                clickup.download_attachments(self._task("http://127.0.0.1:9", 1), path, io.StringIO())
            self.assertEqual(ctx.exception.exit_code, clickup.EXIT_USAGE)
        finally:
            os.unlink(path)

    def test_html_response_fails(self):
        page = b"<html>login</html>"
        with FakeServer({"/file": (200, {"Content-Type": "text/html; charset=utf-8"}, page)}) as srv, \
                tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with self.assertRaises(clickup.CliError):
                clickup.download_attachments(self._task(srv.base, len(page)), tmp, out)
            self.assertIn("HTML", out.getvalue())

    def test_unsafe_title_is_sanitised(self):
        self.assertEqual(clickup.safe_filename("../../evil:name?.png", "x"), "evil_name_.png")
        self.assertEqual(clickup.safe_filename("", "fallback"), "fallback")


if __name__ == "__main__":
    unittest.main()
