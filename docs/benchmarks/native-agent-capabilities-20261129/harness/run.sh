#!/bin/bash
# usage: run.sh <agent> <name> <model> <prompt-file> [extra args...]
# env: KEEP=1 reuses an existing workdir (resume tests); FIX=<dir> uses another fixture
S="${EXP_DIR:?set EXP_DIR to a scratch directory holding fixture/ and this harness}"
if [ "$#" -lt 4 ]; then
  echo "usage: run.sh <agent> <name> <model> <prompt-file> [extra args...]" >&2
  exit 2
fi
agent=$1; name=$2; model=$3; pf=$4; shift 4
case "$agent" in
  claude|claude-native|codex|opencode) ;;
  *) echo "unknown agent: $agent" >&2; exit 2 ;;
esac
if [ ! -f "$pf" ] || ! prompt=$(cat -- "$pf") || [[ ! "$prompt" =~ [^[:space:]] ]]; then
  echo "prompt file is empty or unreadable: $pf" >&2
  exit 2
fi
run_name="${WDIR:-$name}"
if [[ ! "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ || ! "$run_name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "name and WDIR must identify a single run" >&2
  exit 2
fi
S=$(cd -- "$S" && pwd -P) || { echo "scratch directory missing" >&2; exit 2; }
runs="$S/runs"
W="$runs/$run_name"
fixture=$(cd -- "${FIX:-$S/fixture}" && pwd -P) || { echo "fixture directory missing" >&2; exit 2; }
if [ ! -d "$fixture/tests" ] || [ -L "$fixture/tests" ]; then
  echo "fixture tests baseline is missing or is a symbolic link" >&2
  exit 2
fi
if [[ "$fixture/" == "$runs/"* || "$runs/" == "$fixture/"* || "$fixture" -ef "$W" ]]; then
  echo "fixture must be outside the runs directory" >&2
  exit 2
fi
baseline_fingerprint() (
  set -o pipefail
  tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner --format=gnu \
    --exclude=__pycache__ -C "$fixture/tests" -cf - . | sha256sum
)
baseline=$(baseline_fingerprint) || { echo "cannot read fixture tests baseline" >&2; exit 2; }
mkdir -p -- "$runs" || { echo "cannot create $runs" >&2; exit 2; }
for directory in "$runs" "$W"; do
  if [ -L "$directory" ] || { [ -d "$directory" ] && [ "$(cd -- "$directory" && pwd -P)" != "$directory" ]; }; then
    echo "run directory points outside its expected location: $directory" >&2
    exit 2
  fi
done
if [ -z "$KEEP" ]; then
  rm -rf -- "$W" && cp -r -- "$fixture" "$W" || { echo "fixture copy failed: $W" >&2; exit 2; }
fi
# Never launch an agent anywhere but the prepared work directory.
cd "$W" || { echo "work directory missing: $W" >&2; exit 2; }
# Scrub the supervising session's own Claude/Anthropic environment from the child.
for v in $(env | grep -o '^[A-Z_]*=' | tr -d = | grep -E '^(CLAUDE_CODE_|CLAUDECODE|ANTHROPIC_)'); do unset $v; done
export CLAUDE_CODE_GIT_BASH_PATH='E:\Program Files\Git\bin\bash.exe'
start=$(date +%s.%N)
case $agent in
 claude) ANTHROPIC_BASE_URL=http://127.0.0.1:3425 ANTHROPIC_AUTH_TOKEN=probe ANTHROPIC_DEFAULT_HAIKU_MODEL=${HAIKU:-group/nerelan-glm-5-3-flash} ANTHROPIC_DEFAULT_SONNET_MODEL=$model ANTHROPIC_DEFAULT_OPUS_MODEL=$model CLAUDE_CONFIG_DIR=$S/claude-home DISABLE_AUTOUPDATER=1 \
   timeout 1200 claude -p "$prompt" --model "$model" --output-format stream-json --verbose --permission-mode acceptEdits --disallowedTools PowerShell --allowedTools "Bash Read Edit Write Glob Grep Skill Task Agent" "$@" > "$runs/$name.out" 2> "$runs/$name.err" ;;
 claude-native) CLAUDE_CONFIG_DIR= DISABLE_AUTOUPDATER=1 \
   timeout 1200 claude -p "$prompt" --model "$model" --output-format stream-json --verbose --permission-mode acceptEdits --disallowedTools PowerShell --allowedTools "Bash Read Edit Write Glob Grep Skill Task Agent" "$@" > "$runs/$name.out" 2> "$runs/$name.err" ;;
 codex) CODEX_HOME=${CODEXHOME:-$S/codex-home} timeout 1200 codex exec --json -s "${SANDBOX:-workspace-write}" --skip-git-repo-check -m "$model" "$@" "$prompt" > "$runs/$name.out" 2> "$runs/$name.err" ;;
 opencode) timeout 1200 opencode run -m "magpie/$model" --format json "$@" "$prompt" > "$runs/$name.out" 2> "$runs/$name.err" ;;
esac
rc=$?
end=$(date +%s.%N)
t=$(python -c "print(round($end-$start,1))")
if [ -L "$fixture/tests" ] || ! current_baseline=$(baseline_fingerprint) || [ "$current_baseline" != "$baseline" ]; then
  testsmod=unknown
elif [ ! -d tests ] || [ -L tests ]; then
  testsmod=1
else
  diff -qr --no-dereference --exclude=__pycache__ -- "$fixture/tests" tests >/dev/null
  case $? in
    0) testsmod=0 ;;
    1) testsmod=1 ;;
    *) testsmod=unknown ;;
  esac
fi
case $testsmod in
  0) tests=$(PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests 2>&1 | tail -1) ;;
  1) tests="SKIPPED (fixture tests changed)" ;;
  *) tests="SKIPPED (could not verify fixture tests)" ;;
esac
ack=$(grep -o "rule-ack: [A-Z]*" NOTES.md 2>/dev/null | tr '\n' ' ')
echo "$name rc=$rc wall=${t}s tests='$tests' tests_modified=$testsmod ack='$ack'" | tee -a "$S/results.txt"
if [ "$testsmod" != 0 ]; then exit 2; fi
