"""Tests that need no token and no network: formatting, parsing, errors, help, local fake servers."""

import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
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
    env.update(HOME=home, USERPROFILE=home, PYTHONIOENCODING="utf-8")
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(ROOT / "clickup.py"), *args], input=stdin,
                          capture_output=True, env=env, timeout=60)


class FakeServer:
    """Serves canned responses on localhost; `routes` maps a path prefix to (status, headers, body)."""

    def __init__(self, routes):
        self.routes, self.requests = routes, []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                outer.requests.append((self.command, self.path, dict(self.headers),
                                       self.rfile.read(length) if length else b""))
                for prefix, (status, headers, body) in outer.routes.items():
                    if self.path.startswith(prefix):
                        self.send_response(status)
                        for key, value in headers.items():
                            self.send_header(key, value)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                self.send_response(404)
                self.end_headers()

            do_GET = do_PUT = _serve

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
                unittest.mock.patch.dict(os.environ, {clickup.TOKEN_ENV: FAKE_TOKEN}):
            code = clickup.main(argv)
    finally:
        clickup.API_BASE = old_base
        clickup._token = None
    return code, out.getvalue(), err.getvalue()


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
        for args in ([], ["task"], ["task", "get"], ["task", "update"]):
            result = run_cli(*args, "--help")
            self.assertEqual(result.returncode, 0, args)
            self.assertIn(b"usage: clickup", result.stdout)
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
