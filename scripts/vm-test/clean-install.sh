#!/usr/bin/env bash
# Test llmLibrarian's clean-install and first-run behaviour in a throwaway macOS VM.
#
#   scripts/vm-test/clean-install.sh               clone, test, delete the clone
#   scripts/vm-test/clean-install.sh --keep        leave the clone running afterwards
#   scripts/vm-test/clean-install.sh --ref COMMIT  test that commit instead of HEAD
#   scripts/vm-test/clean-install.sh --pull-image  allow the ~24 GB guest image download
#
# Tests a committed state of this checkout. Nothing else is copied into the VM:
# no index, no env files, no personal folders. Exit 0 only if every check passes.
# See scripts/vm-test/README.md.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
IMAGE="${LLMLI_VM_IMAGE:-ghcr.io/cirruslabs/macos-sequoia-vanilla:latest}"
CPUS="${LLMLI_VM_CPUS:-4}"
MEMORY_MB="${LLMLI_VM_MEMORY_MB:-8192}"
KEEP=false
PULL=false
REF=HEAD
while (( $# )); do
  case "$1" in
    --keep) KEEP=true ;;
    --pull-image) PULL=true ;;
    --ref) REF="${2:?--ref needs a commit}"; shift ;;
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

TART="${TART:-$(command -v tart || true)}"
[[ -n "$TART" ]] || TART="$HOME/.local/opt/tart/tart.app/Contents/MacOS/tart"
[[ -x "$TART" ]] || { echo "Tart not found. Install it or set TART=/path/to/tart (see README.md)." >&2; exit 2; }

if ! "$TART" list --source oci --quiet | grep -qxF "$IMAGE"; then
  $PULL || { echo "Guest image $IMAGE is not cached; re-run with --pull-image to download ~24 GB." >&2; exit 2; }
  "$TART" pull "$IMAGE"
fi

VM="llmli-clean-$(date +%Y%m%d-%H%M%S)-$$"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/llmli-vm.XXXXXX")"
RESULTS="$WORK/results.tsv"
: > "$RESULTS"
VM_PID=""

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if $KEEP; then
    echo "Kept VM $VM (ssh key and logs in $WORK). Delete with: $TART stop $VM; $TART delete $VM"
    exit "$rc"
  fi
  "$TART" stop "$VM" --timeout 15 >/dev/null 2>&1 || true
  [[ -z "$VM_PID" ]] || wait "$VM_PID" 2>/dev/null || true
  "$TART" delete "$VM" >/dev/null 2>&1 || true
  if "$TART" list --source local --quiet | grep -qxF "$VM"; then
    echo "WARNING: could not delete VM $VM" >&2
    rc=1
  fi
  rm -rf "$WORK"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

record() { # STATUS NAME DETAIL
  printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$RESULTS"
  printf '%-4s  %s%s\n' "$1" "$2" "${3:+  -- $3}"
}

SSH_OPTS=(-o StrictHostKeyChecking=no -o "UserKnownHostsFile=$WORK/known_hosts" -o LogLevel=ERROR
          -o ConnectTimeout=5 -o ServerAliveInterval=15 -o IdentitiesOnly=yes -i "$WORK/key")
guest() { ssh -n "${SSH_OPTS[@]}" "admin@$IP" "$@"; }

wait_for_ssh() {
  local deadline=$((SECONDS + 180))
  until guest true 2>/dev/null; do
    (( SECONDS < deadline )) || return 1
    sleep 2
  done
}

# Agents load into the GUI session, as they would from Terminal, not into SSH's.
wait_for_gui() {
  local deadline=$((SECONDS + 180))
  until guest 'pgrep -xq Dock && launchctl print gui/$(id -u) >/dev/null' 2>/dev/null; do
    (( SECONDS < deadline )) || return 1
    sleep 2
  done
}

phase() {
  local name="$1" log="$WORK/$1.log" start=$SECONDS rc=0
  echo "== $name"
  guest "sudo launchctl asuser \$(id -u) sudo -u admin -H /bin/bash /Users/admin/vm-test/guest-checks.sh $name" 2>&1 \
    | tee "$log" | while IFS= read -r line; do
        case "$line" in
          RESULT$'\t'*) IFS=$'\t' read -r _ st n d <<<"$line"; record "$st" "$n" "$d" ;;
          *) [[ -z "${VERBOSE:-}" ]] || printf '      %s\n' "$line" ;;
        esac
      done || true
  # A phase that dies early must not look like a phase with fewer checks.
  if ! grep -qx "PHASE-COMPLETE $name" "$log"; then
    record FAIL "$name: phase ran to completion" "last output: $(tail -1 "$log" | cut -c1-160)"
    rc=1
  fi
  if grep -q $'^RESULT\tFAIL' "$log" || (( rc )); then
    echo "   --- $name log tail"; grep -v '^RESULT' "$log" | tail -25 | sed 's/^/   | /'
  fi
  echo "   ($((SECONDS - start))s)"
}

[[ -z "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]] \
  || echo "note: uncommitted changes are not tested; the VM gets $REF." >&2
COMMIT="$(git -C "$REPO" rev-parse --verify "$REF^{commit}")"
git clone -q --bare --shared "$REPO" "$WORK/repo.git"
git -C "$WORK/repo.git" update-ref refs/heads/vm-test "$COMMIT"
git -C "$WORK/repo.git" symbolic-ref HEAD refs/heads/vm-test
git -C "$WORK/repo.git" bundle create -q "$WORK/repo.bundle" HEAD refs/heads/vm-test

echo "== clone $IMAGE -> $VM  (testing ${COMMIT:0:7})"
"$TART" clone "$IMAGE" "$VM"
"$TART" set "$VM" --cpu "$CPUS" --memory "$MEMORY_MB"
"$TART" run --no-graphics --no-audio --no-clipboard "$VM" >"$WORK/tart.log" 2>&1 &
VM_PID=$!
IP="$("$TART" ip --wait 180 "$VM")"

# The image's published throwaway login is used once, to install a per-run key.
ssh-keygen -q -t ed25519 -N '' -f "$WORK/key"
printf '#!/bin/sh\necho admin\n' > "$WORK/askpass"; chmod 700 "$WORK/askpass"
deadline=$((SECONDS + 180))
until SSH_ASKPASS="$WORK/askpass" SSH_ASKPASS_REQUIRE=force ssh -o StrictHostKeyChecking=no \
      -o "UserKnownHostsFile=$WORK/known_hosts" -o LogLevel=ERROR -o ConnectTimeout=5 -o PubkeyAuthentication=no \
      "admin@$IP" 'mkdir -p ~/.ssh ~/vm-test && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys' \
      < "$WORK/key.pub" 2>/dev/null; do
  (( SECONDS < deadline )) || { record FAIL "VM reachable over SSH" "$IP"; exit 1; }
  sleep 2
done
scp -q "${SSH_OPTS[@]}" "$WORK/repo.bundle" "$HERE/guest-checks.sh" "$HERE/mcp_probe.py" "admin@$IP:vm-test/"
wait_for_gui || { record FAIL "guest GUI session" "no Dock after 180s"; exit 1; }

phase baseline
phase install
phase app
phase services
echo "== reboot"
boot_before="$(guest sysctl -n kern.boottime)"
guest 'sudo shutdown -r now' >/dev/null 2>&1 || true
rebooted=false
for _ in $(seq 60); do
  sleep 3
  if boot_after="$(guest sysctl -n kern.boottime 2>/dev/null)" && [[ "$boot_after" != "$boot_before" ]]; then
    rebooted=true; break
  fi
done
if $rebooted && wait_for_gui; then
  record PASS "guest rebooted" ""
  phase after-reboot
else
  record FAIL "guest rebooted" "did not come back"
fi
phase privacy
phase prompt
phase mcpb
phase uninstall

pass=$(grep -c '^PASS' "$RESULTS" || true)
fail=$(grep -c '^FAIL' "$RESULTS" || true)
echo
echo "== $pass passed, $fail failed in $((SECONDS / 60))m$((SECONDS % 60))s"
grep '^FAIL' "$RESULTS" | cut -f2- | sed 's/^/   FAIL  /' || true
(( fail == 0 && pass > 0 ))
