"""Live tests against the real ClickUp API, run against a disposable task created for the run.

Skipped unless tests/live.local.json exists:
  {"workspace": "<workspace id>", "list_id": "<list to create the task in>", "tag": "<existing tag>",
   "status": "<optional status>"}
Set CLICKUP_TEST_KEEP=1 to keep the task for a look in the ClickUp UI; the task URL is printed.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import clickup  # noqa: E402

CONFIG_PATH = ROOT / "tests" / "live.local.json"

# 1x1 transparent PNG.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63f8ffff3f0005fe02fea7d6a4a00000000049454e44ae426082")

SEED = "Seed description for the clickup-cli live test.\n\n- [ ] seed box\n"
LONG_LINE = " ".join(["This sentence is one unwrapped paragraph that must stay on one line."] * 9)
BODY = (f"Updated by the clickup-cli live test őűăîș ĂÎȘȚ 🚗\n\n- [ ] first box\n- [x] second box\n\n"
        f"{LONG_LINE}\n")


def cli(*args, stdin=None, env=None):
    return subprocess.run([sys.executable, str(ROOT / "clickup.py"), *args], input=stdin,
                          capture_output=True, env=env, timeout=120)


def upload_attachment(token, task_id, filename, data):
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"attachment\"; filename=\"{filename}\"\r\n"
            f"Content-Type: image/png\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{clickup.API_BASE}/task/{task_id}/attachment", data=body, method="POST",
        headers={"Authorization": token, "Content-Type": f"multipart/form-data; boundary={boundary}",
                 "User-Agent": "clickup-cli-tests"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


@unittest.skipUnless(CONFIG_PATH.exists(), "tests/live.local.json not present")
class LiveTaskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        cls.token = clickup.load_token()
        cls.tag = config["tag"]
        os.environ[clickup.WORKSPACE_ENV] = config["workspace"]
        cls.time_entries = []
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        body = {"name": f"clickup-cli test {stamp} — safe to delete", "markdown_content": SEED,
                "tags": [cls.tag]}
        if config.get("status"):
            body["status"] = config["status"]
        created = clickup.api_request("POST", f"/list/{config['list_id']}/task", cls.token, body=body)
        cls.task_id = created["id"]
        cls.url = created.get("url") or f"https://app.clickup.com/t/{cls.task_id}"
        cls.custom_id = None
        try:
            # ClickUp assigns the custom id asynchronously: create and the first reads can say null.
            cls.custom_id = created.get("custom_id")
            for _ in range(10):
                if cls.custom_id:
                    break
                time.sleep(2)
                cls.custom_id = clickup.get_task(cls.task_id, "", cls.token).get("custom_id")
            cls.name = created["name"]
            print(f"\ncreated test task {cls.custom_id} {cls.url}", file=sys.stderr)
            checklist = clickup.api_request("POST", f"/task/{cls.task_id}/checklist", cls.token,
                                            body={"name": "clickup-cli checklist"})["checklist"]
            cls.checklist_id = checklist["id"]
            for name in ("done item", "open item"):
                checklist = clickup.api_request(
                    "POST", f"/checklist/{cls.checklist_id}/checklist_item", cls.token,
                    body={"name": name})["checklist"]
            items = {item["name"]: item["id"] for item in checklist["items"]}
            cls.done_item, cls.open_item = items["done item"], items["open item"]
            clickup.api_request("PUT", f"/checklist/{cls.checklist_id}/checklist_item/{cls.done_item}",
                                cls.token, body={"resolved": True})
            upload_attachment(cls.token, cls.task_id, "pixel.png", PNG)
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if os.environ.get("CLICKUP_TEST_KEEP") == "1":
            print(f"\nkept test task {cls.custom_id} for review: {cls.url}", file=sys.stderr)
            # Kept entries count in the owner's real time reports until deleted.
            for entry_id in cls.time_entries:
                print(f"KEPT TIME ENTRY - delete after review: clickup time delete {entry_id}",
                      file=sys.stderr)
            return
        # Deleting the task does not delete its time entries, so they go first.
        for entry_id in cls.time_entries:
            try:
                clickup.api_request("DELETE", clickup.time_path(os.environ[clickup.WORKSPACE_ENV], entry_id),
                                    cls.token)
            except clickup.CliError as exc:
                print(f"\nFAILED to delete test time entry {entry_id}: {exc}", file=sys.stderr)
        # Deletes only the task this run created, by the id its create call returned.
        try:
            clickup.api_request("DELETE", f"/task/{cls.task_id}", cls.token)
        except clickup.CliError as exc:
            print(f"\nFAILED to delete test task {cls.url}: {exc}", file=sys.stderr)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        return result.stdout.decode("utf-8")

    def check_compact_view(self, out):
        self.assertIn(self.name, out)
        self.assertIn(self.tag, out.splitlines()[4])
        self.assertIn(f"[checklist {self.checklist_id}]", out)
        self.assertIn(f"[x] done item  [item {self.done_item}]", out)
        self.assertIn(f"[ ] open item  [item {self.open_item}]", out)
        self.assertIn("pixel.png", out)
        self.assertIn("--- description (markdown) ---", out)

    def test_1_get_by_internal_id(self):
        out = self.assert_ok(cli("task", "get", self.task_id))
        self.check_compact_view(out)
        self.assertIn("seed box", out)

    def test_2_get_by_custom_id(self):
        if not self.custom_id:
            self.skipTest("the list's Space has no custom task ids")
        out = self.assert_ok(cli("task", "get", self.custom_id))
        self.assertTrue(out.startswith(f"{self.custom_id} · {self.task_id} · "), out[:80])
        self.check_compact_view(out)

    def test_3_json_is_raw_and_has_no_token(self):
        out = self.assert_ok(cli("task", "get", self.task_id, "--json"))
        self.assertEqual(json.loads(out)["id"], self.task_id)
        self.assertFalse(self.token in out, "the token appears in --json output")

    def test_4_download_attachments(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assert_ok(cli("task", "get", self.task_id, "--download-attachments", tmp))
            self.assertEqual((Path(tmp) / "pixel.png").read_bytes(), PNG)

    def roundtrip(self, task_id, via_stdin):
        if via_stdin:
            out = self.assert_ok(cli("task", "update", task_id, "--markdown-file", "-", stdin=BODY.encode("utf-8")))
        else:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "body.md"
                path.write_bytes(BODY.encode("utf-8"))
                out = self.assert_ok(cli("task", "update", task_id, "--markdown-file", str(path)))
        self.assertTrue(out.startswith("updated "), out)
        back = self.assert_ok(cli("task", "get", task_id, "--description-only"))
        self.assertEqual(back.rstrip("\n"), BODY.rstrip("\n"))

    def test_5_update_by_internal_id_from_file(self):
        self.roundtrip(self.task_id, via_stdin=False)

    def test_6_update_by_custom_id_from_stdin(self):
        if not self.custom_id:
            self.skipTest("the list's Space has no custom task ids")
        self.roundtrip(self.custom_id, via_stdin=True)

    def test_7_errors(self):
        bad = cli("task", "get", "ZZZ-999999999")
        self.assertEqual(bad.returncode, 1)
        self.assertTrue(bad.stderr.startswith(b"error: "), bad.stderr)
        self.assertFalse(self.token.encode() in bad.stderr, "the token appears in the error output")

        empty = cli("task", "update", self.task_id, "--markdown-file", "-", stdin=b"")
        self.assertEqual(empty.returncode, 2)

        home = tempfile.mkdtemp()
        env = {k: v for k, v in os.environ.items() if k != clickup.TOKEN_ENV}
        env.update(HOME=home, USERPROFILE=home)
        self.assertEqual(cli("task", "get", self.task_id, env=env).returncode, 3)

    # ---- helpers ----

    def _space_id(self):
        return clickup.get_task(self.task_id, "", self.token)["space"]["id"]

    def _space_tag_names(self):
        resp = clickup.api_request("GET", f"/space/{self._space_id()}/tag", self.token) or {}
        return sorted((t.get("name") or "") for t in resp.get("tags") or [])

    def _space_tags_readable(self):
        try:
            self._space_tag_names()
            return True
        except clickup.CliError as exc:
            if "ACCESS_015" in str(exc):
                return False
            raise

    def _task_tag_names(self):
        task = clickup.get_task(self.task_id, "", self.token)
        return [t.get("name") for t in task.get("tags") or []]

    @staticmethod
    def _extract_id(out, kind):
        # kind: "checklist" or "item"
        m = re.search(rf"\[{kind} (\S+)\]", out)
        return m.group(1) if m else None

    # ---- tags ----

    def tags_cli(self, *args):
        """Run the CLI with a throwaway home, so the user's own saved tag list is never touched."""
        if not hasattr(self, "_tags_env"):
            home = tempfile.mkdtemp()
            env = dict(os.environ, HOME=home, USERPROFILE=home)
            env[clickup.TOKEN_ENV] = self.token
            type(self)._tags_env = env
        return cli(*args, env=self._tags_env)

    def test_8_tags_set_and_list(self):
        self.assert_ok(self.tags_cli("tags", "set", self.task_id, self.tag, "zz other tag"))
        out = self.assert_ok(self.tags_cli("tags", "list", self.task_id))
        self.assertTrue(out.startswith(f"Space {self._space_id()}: 2 saved tags"), out)
        self.assertIn(self.tag, out.splitlines())

    def test_9_tags_remove_then_add_roundtrip(self):
        self.assert_ok(self.tags_cli("tags", "set", self.task_id, self.tag))
        self.assert_ok(self.tags_cli("tags", "remove", self.task_id, self.tag))
        get = self.assert_ok(cli("task", "get", self.task_id))
        self.assertNotIn(self.tag, get.splitlines()[4])
        self.assert_ok(self.tags_cli("tags", "add", self.task_id, self.tag.upper()))
        get = self.assert_ok(cli("task", "get", self.task_id))
        self.assertIn(self.tag, get.splitlines()[4])

    def test_10_tag_not_in_saved_list_is_refused(self):
        self.assert_ok(self.tags_cli("tags", "set", self.task_id, self.tag))
        result = self.tags_cli("tags", "add", self.task_id, "zz-this-tag-is-not-real-zz")
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"saved list is stale", result.stderr)
        get = self.assert_ok(cli("task", "get", self.task_id))
        self.assertNotIn("zz-this-tag-is-not-real-zz", get)

    def test_11_stale_saved_tag_is_reported(self):
        name = f"zz-clickup-cli-stale-{int(time.time())}"
        member = self._space_tags_readable()
        if member:
            # A member's POST of an unknown name creates the Space tag; if the CLI's check
            # ever lets one through, delete exactly that tag again.
            self.addCleanup(self._delete_space_tag_if_created, name)
        self.assert_ok(self.tags_cli("tags", "set", self.task_id, self.tag, name))
        result = self.tags_cli("tags", "add", self.task_id, name)
        err = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, err)
        self.assertIn("not among Space" if member else "ACCESS_081", err)
        self.assertIn("saved list is stale", err)
        self.assertNotIn(name, self._task_tag_names())
        if member:
            self.assertNotIn(name, self._space_tag_names())

    def _delete_space_tag_if_created(self, name):
        if name in self._space_tag_names():
            clickup.api_request("DELETE", f"/space/{self._space_id()}/tag/{clickup.path_part(name)}",
                                self.token)
            print(f"\ndeleted Space tag {name} that the test created", file=sys.stderr)

    # ---- checklist + items ----

    def test_12_checklist_and_item_lifecycle(self):
        stamp = int(time.time())
        out = self.assert_ok(cli("checklist", "create", self.task_id, f"live cl {stamp}"))
        cl_id = self._extract_id(out, "checklist")
        try:
            self.assert_ok(cli("checklist", "edit", cl_id, "--name", f"renamed {stamp}"))
            out = self.assert_ok(cli("checklist", "edit", cl_id, "--position", "0"))
            self.assertIn("position=0", out)
            out = self.assert_ok(cli("item", "create", cl_id, f"i-one {stamp}"))
            i_one = self._extract_id(out, "item")
            out = self.assert_ok(cli("item", "create", cl_id, f"i-two {stamp}"))
            i_two = self._extract_id(out, "item")
            out = self.assert_ok(cli("item", "edit", cl_id, i_one, "--resolved"))
            self.assertIn("resolved=true", out)
            get = self.assert_ok(cli("task", "get", self.task_id))
            self.assertIn(f"[x] i-one {stamp}  [item {i_one}]", get)
            self.assertIn(f"[ ] i-two {stamp}  [item {i_two}]", get)
            # Item delete with no children.
            out = self.assert_ok(cli("item", "delete", self.task_id, i_two))
            self.assertTrue(out.rstrip().endswith(f"deleted item {i_two}"),
                            out)
        finally:
            # Cleanup: record-then-delete the checklist (it still has i-one).
            out = self.assert_ok(cli("checklist", "delete", self.task_id, cl_id))
            self.assertIn(f"deleted checklist {cl_id}", out)

    def test_13_item_nest_unnest_assign_unassign(self):
        # A5: set parent: null on a nested item and confirm the rendered tree flattens.
        stamp = int(time.time())
        out = self.assert_ok(cli("checklist", "create", self.task_id, f"nest cl {stamp}"))
        cl_id = self._extract_id(out, "checklist")
        try:
            out = self.assert_ok(cli("item", "create", cl_id, f"parent {stamp}"))
            parent = self._extract_id(out, "item")
            out = self.assert_ok(cli("item", "create", cl_id, f"child {stamp}"))
            child = self._extract_id(out, "item")
            # Nest child under parent.
            self.assert_ok(cli("item", "edit", cl_id, child, "--parent", parent))
            get = self.assert_ok(cli("task", "get", self.task_id))
            self.assertRegex(get, rf"\n {{6}}\[ \] child {stamp}  \[item {child}\]")
            # Un-nest.
            self.assert_ok(cli("item", "edit", cl_id, child, "--no-parent"))
            get = self.assert_ok(cli("task", "get", self.task_id))
            self.assertNotRegex(get, rf"\n {{6}}\[ \] child {stamp}  \[item {child}\]")
            # Assign / unassign via the current user.
            user_id = str(clickup.api_request("GET", "/user", self.token)["user"]["id"])
            out = self.assert_ok(cli("item", "edit", cl_id, parent, "--assignee", user_id))
            self.assertIn(f"assignee={user_id}", out)
            out = self.assert_ok(cli("item", "edit", cl_id, parent, "--no-assignee"))
            self.assertIn("assignee=null", out)
        finally:
            self.assert_ok(cli("checklist", "delete", self.task_id, cl_id))

    def test_14_deleting_parent_with_a_child(self):
        # `item delete` reports sub-items as deleted: ClickUp deletes them with their parent.
        stamp = int(time.time())
        out = self.assert_ok(cli("checklist", "create", self.task_id, f"a6 cl {stamp}"))
        cl_id = self._extract_id(out, "checklist")
        try:
            out = self.assert_ok(cli("item", "create", cl_id, f"p {stamp}"))
            p = self._extract_id(out, "item")
            out = self.assert_ok(cli("item", "create", cl_id, f"c {stamp}"))
            c = self._extract_id(out, "item")
            self.assert_ok(cli("item", "edit", cl_id, c, "--parent", p))
            out = self.assert_ok(cli("item", "delete", self.task_id, p))
            self.assertIn(f"[item {c}]", out)
            self.assertIn(f"deleted item {p} and 1 sub-item(s)", out)
            get = self.assert_ok(cli("task", "get", self.task_id))
            self.assertNotIn(f"[item {c}]", get, "the child survived its parent's delete")
        finally:
            cli("checklist", "delete", self.task_id, cl_id)

    # ---- comments ----

    def md_file(self, text):
        path = Path(tempfile.mkdtemp()) / "comment.md"
        path.write_bytes(text.encode("utf-8"))
        return str(path)

    def post(self, text, *extra):
        out = self.assert_ok(cli("comment", "create", self.task_id, "--file", self.md_file(text),
                                 *extra))
        m = re.search(r"· comment (\d+)$", out.strip())
        self.assertTrue(m, out)
        return m.group(1)

    def raw_comments(self, task_id=None):
        out = self.assert_ok(cli("comment", "list", task_id or self.task_id, "--all", "--json"))
        return {str(c["id"]): c for c in json.loads(out)["comments"]}

    def me(self):
        return clickup.api_request("GET", "/user", self.token)["user"]

    def header(self, comment_id):
        out = self.assert_ok(cli("comment", "list", self.task_id, "--all"))
        for line in out.splitlines():
            if line.startswith(f"[comment {comment_id}] "):
                return line
        self.fail(f"comment {comment_id} not listed:\n{out}")

    def test_16_formatted_comment_with_mention(self):
        text = ("Live test: **bold**, *italic*, `inline code` and [a link](https://clickup.com/api).\n"
                "Mention: @[me] őűăîș\n"
                "- bullet one\n- bullet two\n"
                "1. first\n2. second\n"
                "- [ ] open box\n- [x] done box\n"
                "```\ncode line 1\n  code line 2\n```\n"
                "# not a heading, sent literally\n")
        comment_id = self.post(text)
        blocks = self.raw_comments()[comment_id]["comment"]
        kinds = set()
        for b in blocks:
            attrs = b.get("attributes") or {}
            kinds.update(k for k in ("bold", "italic", "code", "link", "code-block") if k in attrs)
            if isinstance(attrs.get("list"), dict):
                kinds.add(attrs["list"]["list"])
            if b.get("type") == "tag":
                kinds.add("tag")
        self.assertEqual(kinds, {"bold", "italic", "code", "link", "code-block", "bullet",
                                 "ordered", "unchecked", "checked", "tag"})
        out = self.assert_ok(cli("comment", "list", self.task_id, "--all"))
        for piece in ("**bold**", "*italic*", "`inline code`", "[a link](https://clickup.com/api)",
                      f"@{self.me()['username']}", "  - bullet two", "  2. second",
                      "  - [x] done box", "  ```\n  code line 1\n    code line 2\n  ```",
                      "# not a heading, sent literally", "őűăîș"):
            self.assertIn(piece, out)

    def test_17_reply_and_thread(self):
        parent = self.post("Parent comment for the reply thread.\n")
        out = self.assert_ok(cli("comment", "create", "--reply-to", parent, "--file",
                                 self.md_file("A threaded **reply**.\n")))
        m = re.search(r"^replied to comment (\d+) · comment (\d+)$", out.strip())
        self.assertTrue(m, out)
        reply = m.group(2)
        thread = self.assert_ok(cli("comment", "thread", parent))
        self.assertTrue(thread.startswith(f"[comment {reply}] "), thread)
        self.assertIn("A threaded **reply**.", thread)
        self.assertIn("· 1 reply", self.header(parent))
        self.assertNotIn(reply, self.raw_comments())

    def test_18_edit_keeps_what_it_was_not_asked_to_change(self):
        name = self.me()["username"]
        comment_id = self.post("Comment to edit.\n", "--assign", "me")
        self.assertIn(f"· assigned {name}", self.header(comment_id))
        self.assert_ok(cli("comment", "edit", comment_id, "--resolve"))
        header = self.header(comment_id)
        self.assertIn("· resolved", header)
        self.assertIn(f"· assigned {name}", header)
        self.assert_ok(cli("comment", "edit", comment_id, "--file",
                           self.md_file("Edited *text*, still resolved and assigned.\n")))
        header = self.header(comment_id)
        self.assertIn("· resolved", header)
        self.assertIn(f"· assigned {name}", header)
        self.assertEqual(self.raw_comments()[comment_id]["comment_text"].strip(),
                         "Edited text, still resolved and assigned.")
        self.assert_ok(cli("comment", "edit", comment_id, "--unresolve", "--unassign"))
        header = self.header(comment_id)
        self.assertNotIn("· resolved", header)
        self.assertNotIn("· assigned", header)
        self.assertIn("Edited *text*", self.assert_ok(cli("comment", "list", self.task_id)))
        # Left resolved and assigned for the look in the ClickUp UI.
        self.assert_ok(cli("comment", "edit", comment_id, "--resolve", "--assign", "me"))
        header = self.header(comment_id)
        self.assertIn("· resolved", header)
        self.assertIn(f"· assigned {name}", header)

    def test_19_delete_reply_then_comment(self):
        parent = self.post("Comment to delete.\n")
        out = self.assert_ok(cli("comment", "create", "--reply-to", parent, "--file",
                                 self.md_file("Reply to delete.\n")))
        reply = out.strip().rsplit(" ", 1)[-1]
        wrong = cli("comment", "delete", reply, "--task", self.task_id)
        self.assertEqual(wrong.returncode, 2, wrong.stderr)
        out = self.assert_ok(cli("comment", "delete", reply, "--parent", parent))
        self.assertIn("Reply to delete.", out)
        self.assertEqual(self.assert_ok(cli("comment", "thread", parent)), "(no replies)\n")
        out = self.assert_ok(cli("comment", "delete", parent, "--task", self.task_id))
        self.assertTrue(out.startswith(f"deleting on {self.task_id}:\n[comment {parent}] "), out)
        self.assertNotIn(parent, self.raw_comments())

    def test_20_delete_comment_with_a_reply(self):
        parent = self.post("Comment deleted while it has a reply.\n")
        out = self.assert_ok(cli("comment", "create", "--reply-to", parent, "--file",
                                 self.md_file("Orphaned reply?\n")))
        reply = out.strip().rsplit(" ", 1)[-1]
        self.assert_ok(cli("comment", "delete", parent, "--task", self.task_id))
        after = cli("comment", "thread", parent)
        print(f"\nthread of a deleted comment: exit {after.returncode}"
              f" {(after.stdout + after.stderr).decode('utf-8', 'replace').strip()}",
              file=sys.stderr)
        self.assertNotIn(reply.encode(), after.stdout)
        self.assertNotIn(reply, self.raw_comments())

    def test_21_dry_run_sends_nothing(self):
        comment_id = self.post("Comment for the dry runs.\n")
        before = self.raw_comments()
        out = self.assert_ok(cli("comment", "create", self.task_id, "--file",
                                 self.md_file("Never posted.\n"), "--dry-run"))
        self.assertEqual(json.loads(out)["comment"], [{"text": "Never posted.\n"}])
        self.assert_ok(cli("comment", "edit", comment_id, "--resolve", "--dry-run"))
        after = self.raw_comments()
        self.assertEqual(set(after), set(before))
        self.assertFalse(after[comment_id].get("resolved"))

    def test_22_upload_attachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cli-upload.png"
            path.write_bytes(PNG)
            out = self.assert_ok(cli("attachment", "upload", self.task_id, str(path)))
        self.assertTrue(out.startswith("uploaded cli-upload.png · attachment "), out)
        self.assertIn("cli-upload.png", self.assert_ok(cli("task", "get", self.task_id)))

    def test_23_task_links_three_ways(self):
        # Links the disposable task to itself, so no real task gets a "mentioned in" entry.
        ref = self.custom_id or self.task_id
        text = (f"Plain link: [this task]({self.url})\n"
                f"Inline chip: @task[{ref}]\n"
                f"!task[{self.url}]\n")
        comment_id = self.post(text)
        blocks = self.raw_comments()[comment_id]["comment"]
        mention = next(b for b in blocks if b.get("type") == "task_mention")
        preview = next(b for b in blocks if b.get("type") == "link_preview")
        self.assertEqual(mention["task_mention"]["task_id"], self.task_id)
        self.assertEqual(preview["link_preview"]["entity"], f"task:{self.task_id}")
        self.assertTrue(any((b.get("attributes") or {}).get("link") == self.url for b in blocks))
        out = self.assert_ok(cli("comment", "list", self.task_id, "--all"))
        self.assertIn(f"Inline chip: @task[{self.task_id}]", out)
        self.assertIn(f"  !task[{self.task_id}]", out)
        bad = cli("comment", "create", self.task_id, "--file", self.md_file("@task[ZZZ-999999999]\n"))
        self.assertEqual(bad.returncode, 2, bad.stderr)

    # ---- time entries ----

    def add_entry(self, *argv):
        out = self.assert_ok(cli("time", "add", *argv))
        entry_id = re.search(r"\[entry (\d+)\]", out).group(1)
        type(self).time_entries.append(entry_id)
        return entry_id

    def entry_line(self, entry_id, task):
        lines = self.assert_ok(cli("time", "list", task)).splitlines()
        found = [i for i, line in enumerate(lines) if line.startswith(f"[entry {entry_id}] ")]
        return (lines[found[0]], lines[found[0] + 1]) if found else (None, None)

    def test_24_time_entry_cycle(self):
        if not self.custom_id:
            self.skipTest("the list's Space has no custom task ids")
        entry_id = self.add_entry(self.custom_id, "--duration", "1h30m",
                                  "--description", "live cycle őű")
        line, desc = self.entry_line(entry_id, self.custom_id)
        self.assertIsNotNone(line, "new entry not listed")
        self.assertIn(" · 1h30m · not billable", line)
        self.assertEqual(desc, "  live cycle őű")
        self.assertIn("1h30m", self.entry_line(entry_id, self.task_id)[0])

        self.assert_ok(cli("time", "edit", entry_id, "--duration", "45m"))
        line, desc = self.entry_line(entry_id, self.custom_id)
        self.assertIn(" · 45m · ", line)
        self.assertEqual(desc, "  live cycle őű")

        start = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - 3 * 3600))
        self.assert_ok(cli("time", "edit", entry_id, "--start", start, "--billable"))
        line, _ = self.entry_line(entry_id, self.custom_id)
        self.assertIn(f" · {start} ", line)
        self.assertIn(" · 45m · billable", line)

        bad = cli("time", "edit", "999999999999", "--duration", "1h")
        self.assertEqual(bad.returncode, 2, bad.stderr)
        bad = cli("time", "list", "DEV-99999999")
        self.assertEqual(bad.returncode, 2, bad.stderr)

        out = self.assert_ok(cli("time", "delete", entry_id))
        self.assertTrue(out.startswith(f"deleting time entry on {self.custom_id}:\n[entry {entry_id}]"), out)
        type(self).time_entries.remove(entry_id)
        self.assertEqual(self.entry_line(entry_id, self.custom_id), (None, None))
        bad = cli("time", "delete", entry_id)
        self.assertEqual(bad.returncode, 2, bad.stderr)
        bad = cli("time", "edit", entry_id, "--duration", "1h")
        self.assertEqual(bad.returncode, 2, bad.stderr)

    def test_25_time_entry_kept_for_ui(self):
        start = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - 3 * 3600))
        entry_id = self.add_entry(self.task_id, "--duration", "2h", "--start", start,
                                  "--description", "clickup-cli live test")
        line, _ = self.entry_line(entry_id, self.task_id)
        self.assertIn(f" · {start} ", line)
        print(f"\ntime entry {entry_id}: 2h from {start} local, 'clickup-cli live test'",
              file=sys.stderr)

    # ---- custom-id variants ----

    def test_15_custom_id_variants(self):
        if not self.custom_id:
            self.skipTest("the list's Space has no custom task ids")
        stamp = int(time.time())
        self.assert_ok(self.tags_cli("tags", "set", self.custom_id, self.tag))
        self.assert_ok(self.tags_cli("tags", "remove", self.custom_id, self.tag))
        self.assert_ok(self.tags_cli("tags", "add", self.custom_id, self.tag))
        get = self.assert_ok(cli("task", "get", self.custom_id))
        self.assertIn(self.tag, get.splitlines()[4])
        out = self.assert_ok(cli("checklist", "create", self.custom_id, f"ci cl {stamp}"))
        cl_id = self._extract_id(out, "checklist")
        try:
            out = self.assert_ok(cli("item", "create", cl_id, f"ci i {stamp}"))
            i_id = self._extract_id(out, "item")
            self.assert_ok(cli("item", "delete", self.custom_id, i_id))
        finally:
            cli("checklist", "delete", self.custom_id, cl_id)
        out = self.assert_ok(cli("comment", "create", self.custom_id, "--file",
                                 self.md_file("Posted by custom id.\n")))
        self.assertTrue(out.startswith(f"commented on {self.custom_id} · comment "), out)
        self.assertIn("Posted by custom id.", self.assert_ok(cli("comment", "list", self.custom_id)))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom-id.txt"
            path.write_bytes(b"uploaded by custom id\n")
            out = self.assert_ok(cli("attachment", "upload", self.custom_id, str(path)))
        self.assertTrue(out.startswith("uploaded custom-id.txt · attachment "), out)


if __name__ == "__main__":
    unittest.main()
