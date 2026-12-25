#!/bin/bash
# Runs inside the throwaway VM, in the admin user's GUI session, one phase per call.
# Prints RESULT<TAB>PASS|FAIL<TAB>name<TAB>detail lines for clean-install.sh to collect.
set -u

T="$HOME/vm-test"
REPO="$HOME/llmLibrarian"
NOTES="$HOME/sample-notes"
# macOS guards ~/Documents, ~/Desktop, ~/Downloads, iCloud and external disks.
GUARDED="$HOME/Documents/guarded-notes"
PENDING="$HOME/Desktop/pending-notes"
DB="$REPO/my_brain_db"
AGENTS="$HOME/Library/LaunchAgents"
APP=/Applications/llmLibrarian.app
APP_BIN=llmLibrarian.app/Contents/MacOS/llmLibrarian
export PATH="$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

pass() { printf 'RESULT\tPASS\t%s\t%s\n' "$1" "${2:-}"; }
fail() { printf 'RESULT\tFAIL\t%s\t%s\n' "$1" "${2:-}"; }
# check NAME CMD...: pass when CMD succeeds; its last output line is the detail.
check() {
  local name="$1" out rc; shift
  out="$("$@" 2>&1)"; rc=$?
  [[ -z "$out" ]] || printf '%s\n' "$out"
  if (( rc == 0 )); then pass "$name"; else fail "$name" "exit $rc: $(tail -1 <<<"$out" | tr '\t' ' ' | cut -c1-200)"; fi
  return "$rc"
}
# eventually SECONDS CMD...: retry quietly until CMD succeeds, then print its output.
eventually() {
  local deadline=$((SECONDS + $1)) out; shift
  until out="$("$@" 2>&1)"; do
    (( SECONDS < deadline )) || { printf '%s\n' "$out"; return 1; }
    sleep 2
  done
  printf '%s\n' "$out"
}
absent() { ! "$@" >/dev/null 2>&1; }

activate() { cd "$REPO" && source .venv/bin/activate; }
label_running() { launchctl print "gui/$(id -u)/$1" 2>/dev/null | grep -q 'state = running'; }
watch_label() { ls "$AGENTS" 2>/dev/null | sed -n 's/^\(io\.llmlibrarian\.watch\..*\)\.plist$/\1/p' | head -1; }
watcher_running() { local l; l="$(watch_label)"; [[ -n "$l" ]] && label_running "$l"; }
chroma_up() { curl -fsS -m 3 http://127.0.0.1:8000/api/v2/heartbeat; }
mcp_up() { curl -fsS -m 3 http://127.0.0.1:8765/healthz; }
searchable() { "$REPO/.venv/bin/python" "$T/mcp_probe.py" search "$REPO/.env.mcp" "$1" "$2"; }
app_present() { pgrep -f "$APP_BIN"; }
# Gatekeeper starts a refused app suspended before its first instruction and
# leaves it there while the dialog is up, so a pid alone proves nothing. Such a
# process holds 32 KB of memory; a running app holds tens of MB. CPU time is a
# poor test: one tick, 0:00.01, would already count as running.
app_running() { ps -axo rss=,time=,command= | grep "$APP_BIN" | grep -v grep | awk '$1 > 1024 {print; n++} END {exit !n}'; }
app_not_running() { ! app_running; }  # unlike absent, shows which copy is running
gatekeeper_prompted() {
  log show --last 1m --style compact --predicate 'process == "syspolicyd"' | grep 'Prompt shown' | grep -o 'com\.llmlibrarian\.app' | tail -1 | grep .
}
app_stays_up() { eventually 30 app_running && sleep 5 && app_running; }
quit_app() { pkill -f "$APP_BIN"; eventually 10 absent app_present; }
service_logs() { tail -n 15 "$HOME"/.pal/logs/*.log 2>/dev/null; }

phase_baseline() {
  # The image ships with Gatekeeper off; a real Mac has it on.
  sudo spctl --global-enable
  check "Gatekeeper is on" bash -c 'spctl --status | grep "assessments enabled"'
  check "no earlier llmLibrarian state" bash -c '! ls -d ~/.pal ~/llmLibrarian ~/.config/llmLibrarian 2>/dev/null'
  check "Command Line Tools present (git, swift)" bash -c 'xcode-select -p && git --version && swift --version'
  echo "guest: macOS $(sw_vers -productVersion), system python: $(/usr/bin/python3 --version 2>&1), uv: $(command -v uv || echo none), brew: $(ls /opt/homebrew/bin/brew 2>/dev/null || echo none)"
}

phase_install() {
  mkdir -p "$NOTES"
  echo "The Quillfeather lighthouse keeper's supply list names marmalade batch QF-4417." > "$NOTES/lighthouse.md"
  echo "Synthetic meeting notes: the greenhouse pump is inspected every second Tuesday." > "$NOTES/greenhouse.txt"

  check "uv installs from its documented installer" bash -c 'set -o pipefail; curl -LsSf https://astral.sh/uv/install.sh | sh'
  check "git clone" git clone -q "$T/repo.bundle" "$REPO"
  cd "$REPO" || return
  check "uv venv" uv venv
  source .venv/bin/activate
  check "uv sync" uv sync
  check "pal is on PATH after activation" command -v pal
  check "pal pull indexes a folder" pal pull "$NOTES"
  check "pal ls lists the silo" bash -c 'pal ls | grep -i sample-notes'
}

phase_app() {
  cd "$REPO" || return
  check "macos/build.sh --install" macos/build.sh --install
  open "$APP"
  check "locally built app opens on first launch" app_stays_up
  quit_app

  # The same bundle as if a browser had downloaded it.
  local copy="$HOME/Downloads/llmLibrarian.app"
  mkdir -p "$HOME/Downloads"; rm -rf "$copy"; ditto "$APP" "$copy"
  xattr -w com.apple.quarantine "0081;$(printf %x "$(date +%s)");Safari;$(uuidgen)" "$copy"
  codesign -dv "$copy" 2>&1 | grep -E 'Signature|TeamIdentifier'
  # README: "a source build, not a standalone signed installer". An ad-hoc
  # signature must therefore be refused; a pass here means that has changed.
  check "quarantined copy is refused by Gatekeeper assessment" bash -c "! spctl --assess --type execute -vv '$copy'"
  open "$copy"; sleep 8
  check "quarantined copy never runs" app_not_running
  check "Gatekeeper shows its warning for it" eventually 20 gatekeeper_prompted
  killall CoreServicesUIAgent 2>/dev/null
  quit_app

  # Gatekeeper remembers the refusal for that path, even without the flag, so
  # clear a second download before its first launch.
  local cleared="$HOME/Downloads/cleared/llmLibrarian.app"
  mkdir -p "${cleared%/*}"; ditto "$copy" "$cleared"
  xattr -dr com.apple.quarantine "$cleared"
  open "$cleared"
  check "download opens if quarantine is cleared before first launch" app_stays_up
  quit_app
  rm -rf "$copy" "${cleared%/*}"
}

phase_services() {
  activate || return
  check "pal chroma install" pal chroma install
  check "Chroma answers" eventually 60 chroma_up
  check "pal mcp install" pal mcp install --allow-writes
  check "MCP answers /healthz" eventually 90 mcp_up
  check ".env.mcp is private" bash -c "[[ \$(stat -f %Lp '$REPO/.env.mcp') == 600 ]]"
  check "pal daemon install" pal daemon install
  check "watcher is running" eventually 60 watcher_running
  check "pre-existing file is searchable over MCP" eventually 90 searchable "Quillfeather lighthouse marmalade" QF-4417
  echo "The Brindlewood observatory calibration code is BW-9052." > "$NOTES/observatory.md"
  check "new file in the watched folder becomes searchable" eventually 150 searchable "Brindlewood observatory calibration" BW-9052
  service_logs
}

phase_after_reboot() {
  activate || return
  check "Chroma is back after reboot" eventually 120 chroma_up
  check "MCP is back after reboot" eventually 120 mcp_up
  check "watcher is back after reboot" eventually 60 watcher_running
  check "earlier files still searchable" eventually 90 searchable "Brindlewood observatory calibration" BW-9052
  echo "The Copperfinch ferry departs from pier CF-3186." > "$NOTES/ferry.md"
  check "file added after reboot becomes searchable" eventually 180 searchable "Copperfinch ferry pier" CF-3186
  service_logs
}

# A background service reading ~/Documents gets a permission prompt nobody here can
# click, so record the answer "Don't Allow" the way the prompt would.
deny_documents_to_python() {
  local py; py="$(readlink -f "$REPO/.venv/bin/python")"
  sqlite3 "$HOME/Library/Application Support/com.apple.TCC/TCC.db" \
    "insert or replace into access(service,client,client_type,auth_value,auth_reason,auth_version,indirect_object_identifier,flags)
     values('kTCCServiceSystemPolicyDocumentsFolder','$py',1,0,2,1,'UNUSED',0);" && { killall tccd || true; }
}
watcher_reported_denial() { grep -h "cannot read $GUARDED" "$HOME"/.pal/logs/watch-guarded-notes-*.stderr.log | tail -1 | grep .; }

phase_privacy() {
  activate || return
  mkdir -p "$GUARDED"
  echo "The Marrowstone archive shelf label is MS-7731." > "$GUARDED/archive.md"
  check "macOS denies Documents to background Python" deny_documents_to_python
  check "folder in ~/Documents indexes from the terminal" pal pull "$GUARDED"
  check "its text is searchable" eventually 60 searchable "Marrowstone archive shelf label" MS-7731
  check "watcher says it cannot read the folder" eventually 90 watcher_reported_denial
  sleep 45  # past the 30s debounce, after which queued deletes would run
  check "denied folder keeps its index" searchable "Marrowstone archive shelf label" MS-7731
  service_logs
}

# ~/Desktop has its own permission, so phase_privacy's recorded denial does not
# answer this one: the prompt stays up, as it does until a person clicks it.
mcp_label() { launchctl list | awk '/llmlibrarian.*mcp/{print $3; exit}'; }
mcp_pid() { launchctl print "gui/$(id -u)/$(mcp_label)" 2>/dev/null | awk '$1 == "pid" {print $3; exit}'; }
folder_open_is_waiting() {
  local pid; pid="$(mcp_pid)"; [[ -n "$pid" ]] || return 1
  sudo sample "$pid" 1 -mayDie 2>/dev/null | grep -m1 -E '__opendir2|__open_nocancel'
}

phase_prompt() {
  activate || return
  mkdir -p "$PENDING"
  echo "The Saltmarsh ledger reference is SL-5126." > "$PENDING/ledger.md"
  check "folder in ~/Desktop indexes from the terminal" pal pull "$PENDING"
  check "MCP restarts with that folder configured" launchctl kickstart -k "gui/$(id -u)/$(mcp_label)"
  check "MCP is waiting on the unanswered folder prompt" eventually 40 folder_open_is_waiting
  check "MCP answers /healthz while the prompt waits" eventually 20 mcp_up
  check "MCP tool calls work while the prompt waits" eventually 60 searchable "Saltmarsh ledger reference" SL-5126
  check "the prompt was still waiting" folder_open_is_waiting
  service_logs
}

phase_mcpb() {
  activate || return
  local dir="$T/mcpb"
  rm -rf "$dir"; mkdir -p "$dir"
  check "committed .mcpb unpacks" unzip -q "$REPO"/llmlibrarian-*.mcpb -d "$dir"
  check "committed .mcpb has manifest, entry point and pyproject" bash -c "cd '$dir' && ls manifest.json mcp_server.py pyproject.toml"
  check "committed .mcpb has this checkout's manifest" cmp "$dir/manifest.json" "$REPO/manifest.json"
  check "manifest uses only substitutions Claude Desktop defines" python - "$dir/manifest.json" <<'PY'
import json, re, sys
m = json.load(open(sys.argv[1]))
keys = set(m.get("user_config", {}))
bad = [v for v in re.findall(r"\$\{([^}]+)\}", json.dumps(m["server"]))
       if v not in {"__dirname", "HOME", "DESKTOP", "DOCUMENTS", "DOWNLOADS", "/", "pathSeparator"}
       and not (v.startswith("user_config.") and v[12:] in keys)]
print("undefined: " + ", ".join(bad) if bad else "ok")
sys.exit(bool(bad))
PY
  # What Claude Desktop would run, minus Claude Desktop (it needs a sign-in).
  deactivate
  check "bundled server starts and lists tools over stdio" env \
    LLMLIBRARIAN_DB="$DB" LLMLIBRARIAN_CHROMA_HOST=127.0.0.1 \
    /usr/bin/python3 "$T/mcp_probe.py" stdio "$dir" uv run --python '>=3.10,<3.14' mcp_server.py
}

no_llmli_labels() { ! launchctl list | grep -i llmlibrarian; }
no_llmli_plists() { ! ls "$AGENTS" 2>/dev/null | grep -i llmlibrarian; }
no_llmli_processes() { ! ps -axo pid=,command= | grep -E 'llmLibrarian-(chroma|mcp|watch|pal)|mcp_server\.py|run_(chroma|mcp)' | grep -v grep; }
ports_closed() { ! nc -z 127.0.0.1 8000 && ! nc -z 127.0.0.1 8765; }

nothing_left() {
  check "$1: no launchd jobs" eventually 20 no_llmli_labels
  check "$1: no plists" no_llmli_plists
  check "$1: no processes" eventually 20 no_llmli_processes
  check "$1: ports closed" ports_closed
}

phase_uninstall() {
  activate || return
  check "pal uninstall --yes" pal uninstall --yes
  nothing_left "uninstall"
  check "uninstall keeps the index, logs and env" ls -d "$DB/chroma.sqlite3" "$HOME/.pal/logs" "$HOME/.pal/registry.json" "$REPO/.env.mcp"
  # The first run's own output says to re-run with --purge-data.
  check "pal uninstall --purge-data after an uninstall" pal uninstall --purge-data --yes
  check "purge removes the index and logs" bash -c "! ls -d '$DB' '$HOME/.pal/logs' '$HOME/.pal/registry.json' '$HOME/.pal/daemon.json' 2>/dev/null"
  check "purge leaves the indexed folder alone" ls "$NOTES/lighthouse.md"
  nothing_left "purge"
}

name="${1:?phase name}"
"phase_${name//-/_}"
echo "PHASE-COMPLETE $name"
