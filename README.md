# clickup-cli

A command-line client for ClickUp tasks, written for two kinds of users: people in a terminal and
AI coding agents that work through a shell. It reads and updates tasks, tags, checklists, comments,
attachments and time entries through the ClickUp REST API (v2).

```console
$ clickup task get DEV-1234
DEV-1234 · 869abc123 · in progress
Export invoices as CSV
https://app.clickup.com/t/869abc123
List: Backlog (901200000001) · Space: 90120000003
Tags: backend, needs review
Checklists:
  Release  [checklist cl-1]
    [x] Changelog entry  [item it-1]
    [ ] Deploy to staging  [item it-2]
Attachments: none
--- description (markdown) ---
Finance wants a monthly CSV export.

- [ ] add the export button
- [ ] match the column order of the old report
```

## Why a CLI

An agent that can run shell commands can use this tool with no extra integration, and so can a
person. The design choices follow from that:

- **Compact text output.** A task, its checklists and its description fit in a few lines that are
  easy to read and cheap to put in a model's context. `--json` prints the raw API response when
  something needs the full object.
- **Help that is enough on its own.** `clickup --help` and `clickup <command> --help` cover every
  option with an example, so an agent can learn the tool from the tool.
- **Markdown in, markdown out.** Descriptions and comments are written and read as markdown; the CLI
  converts comments to and from ClickUp's rich-text format, including mentions and task links.
- **Careful writes.** `comment create` and `comment edit` take `--dry-run`, which prints the exact
  request body and sends nothing. Deletes print what they remove before removing it, so the output
  keeps a record.
- **Errors that say what to do.** One line per problem, a hint where there is a likely fix, and
  distinct exit codes for API errors (1), usage errors (2) and a missing token (3).
- **One file, standard library only.** `clickup.py` needs Python 3.7 or newer and nothing else.

## Commands

| Group | What it does |
|---|---|
| `task get`, `task update` | Read a task (description, tags, checklists, attachments); replace its description from a markdown file |
| `tags set`, `tags list`, `tags add`, `tags remove` | Keep a saved list of a Space's tags; add or remove tags on a task |
| `checklist`, `item` | Create, edit and delete checklists and their items |
| `comment list`, `thread`, `create`, `edit`, `delete` | Read and write comments and threaded replies, as markdown |
| `attachment upload` | Attach a file to a task |
| `time list`, `add`, `edit`, `delete` | Log and correct your own time entries on a task |

## Requirements

- Python 3.7 or newer (`python3 --version`, or on Windows `python --version` / `py -3 --version`)
- `git`, to clone this repository

## Install

Clone the repository somewhere permanent (the launchers point at that folder):

```sh
git clone https://github.com/gyuszka92/clickup-task-cli.git
```

Then run the installer for your shell from inside it. Each one writes a `clickup` launcher into
`~/.local/bin`, and if that folder is not on your `PATH` yet, it prints the exact command to add it.

| Shell | Command |
|---|---|
| Windows PowerShell | `powershell -ExecutionPolicy Bypass -File install.ps1` |
| Windows Git Bash | `sh install.sh` |
| macOS / Linux | `sh install.sh` |
| WSL | first install from Windows (above), then `sh install.sh` inside WSL to share the Windows token file |

After adding the folder to `PATH`, open a new terminal so it takes effect. On Windows both installers
write both launchers (`clickup.cmd` for PowerShell/cmd, `clickup` for Git Bash), so one run is enough.

**Updating:** run `git pull` in the clone. The launchers already point there, so no reinstall is needed.

## Add your API token

1. In ClickUp: your avatar → **Settings** → **Apps** → **API Token**. Copy the personal token (it
   starts with `pk_`).
2. Put it where the CLI looks for it — either the environment variable `CLICKUP_API_TOKEN`, or the
   first line of this file:
   - Windows: `%USERPROFILE%\.config\clickup-cli\token`
   - macOS / Linux / Git Bash: `~/.config/clickup-cli/token`

The token is yours: keep it out of this repository and never share it. The CLI never prints it.

## Set your workspace id

Custom task ids (such as `DEV-1234`), time entries and mentions by name need the id of your ClickUp
workspace. It is the number after `app.clickup.com/` in the URL of your ClickUp home page. Put it in
the environment variable `CLICKUP_WORKSPACE_ID`, or pass `--workspace ID` on each command. Internal
task ids (`869abc123`) work without it.

## Check that it works

```sh
clickup task get DEV-1234
```

Use any task id you can open in ClickUp: a custom id such as `DEV-1234`, or the id at the end of the
task's URL (`https://app.clickup.com/t/869abc123`).

Everything else — every command, its options and an example — is in `clickup --help` and
`clickup <command> --help`.

## Guest and member accounts

Some things a guest of the workspace cannot do through the API. `tags add` only adds tags from a
list you save once with `clickup tags set` (a guest's token cannot read a Space's tags), and a guest
mentions people in comments as `@[me]` or by numeric user id rather than by name or email. Full
members can mention by name or email; the saved tag list works the same for everyone.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

On Windows, use `python` (or `py -3`) in place of `python3`.

`tests/test_offline.py` needs no token or network. The live tests run only when
`tests/live.local.json` exists; see the top of `tests/test_live.py`.

## License

MIT, see [LICENSE](LICENSE).
