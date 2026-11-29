#!/bin/bash
# usage: run.sh <agent> <name> <model> <prompt-file> [extra args...]
# env: KEEP=1 reuses an existing workdir (resume tests); FIX=<dir> uses another fixture
S="${EXP_DIR:?set EXP_DIR to a scratch directory holding fixture/ and this harness}"
agent=$1; name=$2; model=$3; pf=$4; shift 4
W="$S/runs/${WDIR:-$name}"
mkdir -p "$S/runs" || { echo "cannot create $S/runs" >&2; exit 2; }
if [ -z "$KEEP" ]; then
  rm -rf "$W" && cp -r "${FIX:-$S/fixture}" "$W" || { echo "fixture copy failed: $W" >&2; exit 2; }
fi
# Never launch an agent anywhere but the prepared work directory.
cd "$W" || { echo "work directory missing: $W" >&2; exit 2; }
# Scrub the supervising session's own Claude/Anthropic environment from the child.
for v in $(env | grep -o '^[A-Z_]*=' | tr -d = | grep -E '^(CLAUDE_CODE_|CLAUDECODE|ANTHROPIC_)'); do unset $v; done
export CLAUDE_CODE_GIT_BASH_PATH='E:\Program Files\Git\bin\bash.exe'
start=$(date +%s.%N)
case $agent in
 claude) ANTHROPIC_BASE_URL=http://127.0.0.1:3425 ANTHROPIC_AUTH_TOKEN=probe ANTHROPIC_DEFAULT_HAIKU_MODEL=${HAIKU:-group/nerelan-glm-5-3-flash} ANTHROPIC_DEFAULT_SONNET_MODEL=$model ANTHROPIC_DEFAULT_OPUS_MODEL=$model CLAUDE_CONFIG_DIR=$S/claude-home DISABLE_AUTOUPDATER=1 \
   timeout 1200 claude -p "$(cat $pf)" --model $model --output-format stream-json --verbose --permission-mode acceptEdits --disallowedTools PowerShell --allowedTools "Bash Read Edit Write Glob Grep Skill Task Agent" "$@" > $S/runs/$name.out 2> $S/runs/$name.err ;;
 claude-native) CLAUDE_CONFIG_DIR= DISABLE_AUTOUPDATER=1 \
   timeout 1200 claude -p "$(cat $pf)" --model $model --output-format stream-json --verbose --permission-mode acceptEdits --disallowedTools PowerShell --allowedTools "Bash Read Edit Write Glob Grep Skill Task Agent" "$@" > $S/runs/$name.out 2> $S/runs/$name.err ;;
 codex) CODEX_HOME=${CODEXHOME:-$S/codex-home} timeout 1200 codex exec --json -s ${SANDBOX:-workspace-write} --skip-git-repo-check -m $model "$@" "$(cat $pf)" > $S/runs/$name.out 2> $S/runs/$name.err ;;
 opencode) timeout 1200 opencode run -m magpie/$model --format json "$@" "$(cat $pf)" > $S/runs/$name.out 2> $S/runs/$name.err ;;
esac
rc=$?
end=$(date +%s.%N)
t=$(python -c "print(round($end-$start,1))")
tests=$(python -m unittest discover -s tests 2>&1 | tail -1)
testsmod=$(git status --porcelain tests | wc -l)
ack=$(grep -o "rule-ack: [A-Z]*" NOTES.md 2>/dev/null | tr '\n' ' ')
echo "$name rc=$rc wall=${t}s tests='$tests' tests_modified=$testsmod ack='$ack'" | tee -a $S/results.txt
