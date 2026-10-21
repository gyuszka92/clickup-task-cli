# clickup-cli

A small command-line client for the ClickUp REST API (v2): read and update tasks, tags, checklists,
comments, attachments and time entries. Output is compact text by default, raw JSON with `--json`.

## Requirements

- Python 3.7 or newer (`python3 --version`, or on Windows `python --version` / `py -3 --version`)
- `git`, to clone this repository

## Install

Clone the repository somewhere permanent (the launchers point at that folder):

```sh
git clone https://github.com/gyuszka92/clickup-cli.git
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
