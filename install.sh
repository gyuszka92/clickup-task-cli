#!/bin/sh
# Puts `clickup` on PATH.
#   Git Bash: writes the launchers `clickup` (sh) and `clickup.cmd` (PowerShell/cmd) into
#             ~/.local/bin, which must be on the Windows user PATH.
#   WSL:      links ~/.config/clickup-cli/token to the Windows token file, so all shells share
#             one token, and checks that the Windows ~/.local/bin launcher is reachable.
# Usage: sh install.sh [BIN_DIR]
set -eu

repo=$(cd "$(dirname "$0")" && pwd)

if grep -qi microsoft /proc/version 2>/dev/null; then
    win_home=$(wslpath "$(cmd.exe /c 'echo %USERPROFILE%' 2>/dev/null | tr -d '\r')")
    win_token="$win_home/.config/clickup-cli/token"
    mkdir -p "$HOME/.config/clickup-cli"
    ln -sfn "$win_token" "$HOME/.config/clickup-cli/token"
    echo "linked $HOME/.config/clickup-cli/token -> $win_token"
    [ -f "$win_token" ] || echo "note: $win_token does not exist yet; create it on Windows (see clickup --help)"
    if command -v clickup >/dev/null 2>&1; then
        echo "clickup is on PATH: $(command -v clickup)"
    else
        echo "warning: clickup is not on the WSL PATH; run install.sh from Git Bash (or install.ps1) first," \
             "and make sure $win_home/.local/bin is on PATH" >&2
    fi
    exit 0
fi

bin_dir=${1:-"$HOME/.local/bin"}
mkdir -p "$bin_dir"
bin_dir=$(cd "$bin_dir" && pwd)

# A relative path lets the one launcher work from Git Bash (/c/...) and WSL (/mnt/c/...).
rel=$(python -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]).replace(os.sep, "/"))' \
      "$(cygpath -w "$repo" 2>/dev/null || echo "$repo")" "$(cygpath -w "$bin_dir" 2>/dev/null || echo "$bin_dir")")

printf '#!/bin/sh\nhere=$(cd "$(dirname "$0")" && pwd)\nexec python3 "$here/%s/clickup.py" "$@"\n' "$rel" \
    > "$bin_dir/clickup"
chmod +x "$bin_dir/clickup"
echo "wrote $bin_dir/clickup"

if command -v cygpath >/dev/null 2>&1; then
    printf '@python "%s\\clickup.py" %%*\r\n' "$(cygpath -w "$repo")" > "$bin_dir/clickup.cmd"
    echo "wrote $bin_dir/clickup.cmd"
fi

case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *) echo "warning: $bin_dir is not on PATH" >&2 ;;
esac
