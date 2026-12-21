#!/usr/bin/env bash
# Install the yonclaw-toolkit on macOS or Linux. Mirrors install.ps1, minus the Windows parts.
#
#   ./install.sh --all
#   ./install.sh --status
#   ./install.sh --all --python /opt/homebrew/bin/python3.12
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(dirname "$root")
hook_name=yonclaw-runtime-bridge
db="$root/runtime/data/tasks.sqlite3"

workspace=${YONCLAW_WORKSPACE:-$repo}
python_arg=${YONCLAW_PYTHON:-}
do_register=0 do_hook=0 do_enable=0 do_verify=0 do_status=0 dry=0
export_file='' import_file=''

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
step() { printf '%-10s %s%s\n' "$1" "$2" "${3:+  ($3)}"; }
run() { if [ "$dry" = 1 ]; then printf 'would-run  %s\n' "$*"; else "$@"; fi; }

while [ $# -gt 0 ]; do
  case "$1" in
    --all) do_register=1 do_hook=1 do_enable=1 do_verify=1 ;;
    --register-mcp) do_register=1 ;;
    --install-hook) do_hook=1 ;;
    --enable-hook) do_enable=1 ;;
    --verify) do_verify=1 ;;
    --status) do_status=1 ;;
    --dry-run) dry=1 ;;
    --python) shift; python_arg=${1:-} ;;
    --workspace) shift; workspace=${1:-} ;;
    --export) shift; export_file=${1:-} ;;
    --import) shift; import_file=${1:-} ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
  shift
done

# --- interpreter ------------------------------------------------------------
works_here() {
  "$1" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] >= (3, 11) else 1)' >/dev/null 2>&1
}

if [ -n "$python_arg" ]; then
  works_here "$python_arg" || die "$python_arg is not Python 3.11+"
  python_path=$python_arg
else
  python_path=''
  for candidate in python3 python; do
    command -v "$candidate" >/dev/null 2>&1 || continue
    if works_here "$candidate"; then python_path=$(command -v "$candidate"); break; fi
    printf 'skip       %s: older than 3.11\n' "$candidate"
  done
  [ -n "$python_path" ] || die 'Python 3.11+ not found. Install it (brew install python@3.12) or pass --python <path>.'
fi
python_version=$("$python_path" -c 'import sys; print("%d.%d" % sys.version_info[:2])')

version() { "$python_path" -X utf8 "$root/runtime/app.py" --version; }

# --- skills -----------------------------------------------------------------
skills=(
  "yonclaw-tasks:$root/runtime/yonclaw-tasks"
  "skill-evaluation:$root/evaluation/skill-evaluation"
)
roots=(
  "$HOME/.codex/skills"
  "$HOME/.agents/skills"
  "$HOME/.workbuddy/skills"
  "$workspace/.claude/skills"
  "$workspace/.yonbuddy/skills"
)

printf 'python : %s (%s)\nrepo   : %s\nversion: %s\n\n' "$python_path" "$python_version" "$root" "$(version)"

for entry in "${skills[@]}"; do
  name=${entry%%:*}
  target=${entry#*:}
  if [ ! -d "$target" ]; then step missing "$target" 'source folder does not exist'; continue; fi
  for sr in "${roots[@]}"; do
    link="$sr/$name"
    if [ -L "$link" ]; then
      if [ "$(readlink "$link")" = "$target" ]; then step ok "$link" 'already linked'; continue; fi
      if [ "$dry" = 1 ]; then step would-fix "$link" "points at $(readlink "$link")"; continue; fi
      ln -sfn "$target" "$link"
      step linked "$link" "$target"
    elif [ -e "$link" ]; then
      step skip "$link" 'real folder, not a link; move it away first'
    else
      if [ "$dry" = 1 ]; then step would-add "$link" "$target"; continue; fi
      mkdir -p "$sr"
      ln -s "$target" "$link"
      step linked "$link" "$target"
    fi
  done
done

# --- MCP registration -------------------------------------------------------
if [ "$do_register" = 1 ]; then
  check=(); [ "$dry" = 1 ] && check=(--check)
  "$python_path" -X utf8 "$root/runtime/install_mcp.py" --workspace "$workspace" "${check[@]}"
else
  step info 'MCP server not registered' 're-run with --register-mcp'
fi

# --- hook -------------------------------------------------------------------
if [ "$do_hook" = 1 ]; then
  src="$root/hooks/$hook_name"
  dst="$HOME/.openclaw/hooks/$hook_name"
  if [ ! -f "$src/HOOK.md" ]; then
    step missing "$src" 'hook source not found'
  elif [ "$dry" = 1 ]; then
    step would-add "$dst" "copy from $src"
  else
    if [ -e "$dst" ] && [ ! -f "$dst/HOOK.md" ]; then die "refusing to overwrite $dst (no HOOK.md)"; fi
    rm -rf "$dst"
    mkdir -p "$(dirname "$dst")"
    cp -R "$src" "$dst"
    rm -f "$dst/test-handler.mjs"
    "$python_path" - "$dst/target.json" "$root/runtime" "$python_path" <<'PY'
import json, sys
path, runtime, python_path = sys.argv[1:4]
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"runtime": runtime, "python": python_path}, fh, indent=2)
    fh.write("\n")
PY
    step installed "$dst" "runtime -> $root/runtime"
  fi
fi

if [ "$do_enable" = 1 ]; then
  if [ "$dry" = 1 ]; then
    step would-run "openclaw hooks enable $hook_name"
  elif command -v openclaw >/dev/null 2>&1; then
    openclaw hooks enable "$hook_name"
    step enabled "$hook_name" "$(command -v openclaw)"
  else
    step manual "$hook_name" 'openclaw CLI not found; either run:'
    printf '           openclaw hooks enable %s\n' "$hook_name"
    printf '           or set hooks.internal.enabled=true in openclaw.json\n'
  fi
fi

# --- data -------------------------------------------------------------------
if [ -n "$export_file" ]; then
  [ -f "$db" ] || die "no database at $db"
  if [ "$dry" = 1 ]; then
    step would-export "$export_file" "from $db"
  else
    mkdir -p "$(dirname "$export_file")"
    "$python_path" - "$db" "$export_file" <<'PY'
import os, sqlite3, sys, tempfile, zipfile
db, target = sys.argv[1:3]
with tempfile.TemporaryDirectory() as staging:
    copy = os.path.join(staging, "tasks.sqlite3")
    con = sqlite3.connect(db)
    con.execute("VACUUM INTO ?", (copy,))
    con.close()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(copy, "tasks.sqlite3")
PY
    step exported "$export_file" "$(wc -c <"$export_file" | tr -d ' ') bytes"
  fi
fi

if [ -n "$import_file" ]; then
  [ -f "$import_file" ] || die "bundle not found: $import_file"
  if [ "$dry" = 1 ]; then
    step would-import "$import_file" "into $db"
  else
    mkdir -p "$(dirname "$db")"
    if [ -f "$db" ]; then
      cp "$db" "$db.bak-$(date +%Y%m%d-%H%M%S)"
      step backup "$db.bak"
    fi
    "$python_path" - "$import_file" "$db" <<'PY'
import os, sys, tempfile, zipfile
bundle, db = sys.argv[1:3]
with tempfile.TemporaryDirectory() as staging:
    with zipfile.ZipFile(bundle) as archive:
        archive.extractall(staging)
    found = None
    for base, _, names in os.walk(staging):
        for name in names:
            if name.endswith(".sqlite3"):
                found = os.path.join(base, name)
                break
        if found:
            break
    if not found:
        raise SystemExit("bundle has no .sqlite3 file")
    with open(found, "rb") as src, open(db, "wb") as dst:
        dst.write(src.read())
PY
    step imported "$db"
  fi
fi

# --- status -----------------------------------------------------------------
if [ "$do_status" = 1 ]; then
  "$python_path" -X utf8 "$root/runtime/app.py" --version >/dev/null
  if [ -f "$db" ]; then
    "$python_path" - "$db" "$root/runtime/app.py" "$python_path" <<'PY'
import json, os, subprocess, sys
db, app, python_path = sys.argv[1:4]
out = subprocess.run([python_path, "-X", "utf8", app, "call", "state"], input="{}",
                     capture_output=True, text=True)
try:
    view = json.loads(out.stdout)["data"]
    note = "%s, %d open task(s), %d ready" % (f"{os.path.getsize(db):,} bytes", view["open_tasks"], view["ready"])
except Exception:
    note = "present, unreadable"
print("%-10s %s  (%s)" % ("database", db, note))
PY
  else
    step database "$db" 'absent (created on first use)'
  fi
  for entry in "${skills[@]}"; do
    name=${entry%%:*}; missing=0
    for sr in "${roots[@]}"; do [ -e "$sr/$name" ] || missing=$((missing + 1)); done
    status=ok; [ "$missing" -gt 0 ] && status=partial
    step "$status" "$name" "$(( ${#roots[@]} - missing ))/${#roots[@]} skill roots"
  done
  "$python_path" -X utf8 "$root/runtime/install_mcp.py" --workspace "$workspace" --check
  dst="$HOME/.openclaw/hooks/$hook_name"
  if [ -f "$dst/HOOK.md" ]; then step hook "$dst" installed; else step hook "$dst" 'absent (run with --install-hook)'; fi
fi

# --- verify -----------------------------------------------------------------
if [ "$do_verify" = 1 ]; then
  [ "$dry" = 1 ] && { step would-run 'runtime tests, evaluation tests, hook test, state smoke'; exit 0; }
  "$python_path" -X utf8 -m unittest discover -s "$root/runtime/tests"
  "$python_path" -X utf8 -m unittest discover -s "$root/evaluation/tests"
  if [ -f "$root/hooks/$hook_name/test-handler.mjs" ] && command -v node >/dev/null 2>&1; then
    node "$root/hooks/$hook_name/test-handler.mjs"
  fi
  echo '{}' | "$python_path" -X utf8 "$root/runtime/app.py" call state >/dev/null
  step ok state 'smoke call passed'
fi

printf '\nruntime: %s\nnext   : %s -X utf8 %s serve   # board on 127.0.0.1:9341\n' \
  "$root/runtime" "$python_path" "$root/runtime/app.py"
