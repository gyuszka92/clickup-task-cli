# Changelog

All notable changes to this project are recorded here. The project uses
[semantic versioning](https://semver.org/).

## Unreleased

### Changed
- The workspace id has no built-in default. Set `CLICKUP_WORKSPACE_ID` or pass `--workspace`;
  custom task ids, time entries and mentions by name stop with a usage error without it.

## 0.1.0 — 2026-10-21

First shared release.

### Added
- `task get|update` — read a task (description, tags, checklists, attachments) and update its description.
- `tags set|list|add|remove` — keep a saved list of the Space's tags, and add or remove tags on a task.
- `checklist create|edit|delete` and `item create|edit|delete` — manage checklists and their items.
- `comment list|thread|create|edit|delete` — read and write task comments, written as markdown.
- `attachment upload` — attach a file to a task.
- `time list|add|edit|delete` — log and correct your own time entries on a task.
- Installers for Windows PowerShell, Windows Git Bash, macOS / Linux and WSL.
