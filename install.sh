#!/bin/sh
# Puts `clickup` on PATH.
#   macOS/Linux: writes the launcher `clickup` (sh) into ~/.local/bin.
#   Git Bash:    writes the launchers `clickup` (sh) and `clickup.cmd` (PowerShell/cmd) into
#                ~/.local/bin, which must be on the Windows user PATH.
#   WSL:         links ~/.config/clickup-cli/token to the Windows token file, so all shells share
#                one token, and checks that the Windows ~/.local/bin launcher is reachable.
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

# Prints the first candidate that actually runs Python 3.7+. Being on PATH is not enough:
# Windows ships python/python3 stubs that only point to the Microsoft Store.
find_python() {
    for candidate in "$@"; do
        out=$($candidate -c 'import sys; print(sys.version_info >= (3, 7))' 2>/dev/null) || continue
        case $out in True*) echo "$candidate"; return 0 ;; esac
    done
    return 1
}

no_python() {
    echo "error: no working Python 3.7 or newer found (tried: $1); install it and run install.sh again" >&2
    exit 1
}

windows=false
command -v cygpath >/dev/null 2>&1 && windows=true

if $windows; then
    sh_python=$(find_python python3 python "py -3") || no_python "python3, python, py -3"
    cmd_python=$(find_python python "py -3") || no_python "python, py -3 (for clickup.cmd)"
    # The same sh launcher also serves WSL (through /mnt/c), where python3 is the usual name.
    posix_python=python3
else
    sh_python=$(find_python python3 python) || no_python "python3, python"
    posix_python=$sh_python
fi

bin_dir=${1:-"$HOME/.local/bin"}
mkdir -p "$bin_dir"
bin_dir=$(cd "$bin_dir" && pwd)

# A relative path lets the one launcher work from Git Bash (/c/...) and WSL (/mnt/c/...).
# Fails across Windows drives (repo on D:, bin dir on C:), which has no relative path.
rel=$($sh_python -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]).replace(os.sep, "/"))' \
      "$(cygpath -w "$repo" 2>/dev/null || echo "$repo")" "$(cygpath -w "$bin_dir" 2>/dev/null || echo "$bin_dir")" 2>/dev/null) \
    || rel=
rel=$(printf '%s' "$rel" | tr -d '\r')
if [ -z "$rel" ]; then
    echo "error: cannot make a path from $bin_dir to $repo; keep the clone on the same drive as the bin dir" >&2
    exit 1
fi

cat > "$bin_dir/clickup" <<EOF
#!/bin/sh
here=\$(cd "\$(dirname "\$0")" && pwd)
case "\$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) exec $sh_python "\$here/$rel/clickup.py" "\$@" ;;
esac
exec $posix_python "\$here/$rel/clickup.py" "\$@"
EOF
chmod +x "$bin_dir/clickup"
echo "wrote $bin_dir/clickup (runs $sh_python)"

if $windows; then
    printf '@%s "%s\\clickup.py" %%*\r\n' "$cmd_python" "$(cygpath -w "$repo")" > "$bin_dir/clickup.cmd"
    echo "wrote $bin_dir/clickup.cmd (runs $cmd_python)"
fi

case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *)
        echo "warning: $bin_dir is not on PATH" >&2
        if $windows; then
            echo "  add it to the Windows user PATH with this command, then open a new terminal:" >&2
            echo "  powershell -NoProfile -Command \"[Environment]::SetEnvironmentVariable('Path'," \
                 "[Environment]::GetEnvironmentVariable('Path', 'User') + ';$(cygpath -w "$bin_dir")', 'User')\"" >&2
        else
            # macOS Terminal starts bash as a login shell, which reads ~/.bash_profile, not ~/.bashrc.
            case "${SHELL:-}:$(uname -s)" in
                *zsh:*) rc="$HOME/.zshrc" ;;
                *:Darwin) rc="$HOME/.bash_profile" ;;
                *) rc="$HOME/.bashrc" ;;
            esac
            case $bin_dir in
                "$HOME"/*) shown="\$HOME/${bin_dir#"$HOME"/}" ;;
                *) shown=$bin_dir ;;
            esac
            echo "  add this line to $rc, then open a new terminal:" >&2
            echo "  export PATH=\"$shown:\$PATH\"" >&2
        fi
        ;;
esac
