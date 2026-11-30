#!/bin/bash
# usage: run.sh <arm: claude|claude-sub|codex> <name> [extra]
E=$(cd "$(dirname "$0")" && pwd); arm=$1; name=$2; shift 2
mkdir -p "$E/runs" "$E/wt"
CH="${CODEX_HOME:-$E/codex-home}"

BASE=$(git -C "${REPO:?set REPO to a Nerelan clone}" rev-parse aa90c43e)
W=$E/wt/${WDIR:-$name}
if [ -z "$KEEP" ]; then git -C "$REPO" worktree add --detach "$W" $BASE >/dev/null 2>&1 || { echo "worktree add failed"; exit 2; }; fi
cd "$W" || exit 2
for v in $(env | grep -o '^[A-Z_]*=' | tr -d = | grep -E '^(CLAUDE_CODE_|CLAUDECODE|ANTHROPIC_|CLAUDE_)'); do unset $v; done
export CLAUDE_CODE_GIT_BASH_PATH="${GIT_BASH:?set GIT_BASH to Git Bash's bash.exe}"
M=${MODEL:-group/nerelan-glm-5-3}
start=$(date +%s)
case $arm in
 claude|claude-sub)
   pf=$E/prompt_base.txt; tools="Bash Read Edit Write Glob Grep"; dis="PowerShell Agent Task"
   if [ $arm = claude-sub ]; then pf=$E/prompt_sub.txt; tools="Bash Read Edit Write Glob Grep Agent Task"; dis="PowerShell"; fi
   if [ -n "$RESUME" ]; then pf=$E/prompt_resume.txt; set -- --resume "$RESUME" "$@"; fi
   if [ -n "$FRESHCONT" ]; then pf=$E/prompt_fresh_cont.txt; fi
   ANTHROPIC_BASE_URL=http://127.0.0.1:3425 ANTHROPIC_AUTH_TOKEN=probe ANTHROPIC_DEFAULT_HAIKU_MODEL=$M ANTHROPIC_DEFAULT_SONNET_MODEL=$M ANTHROPIC_DEFAULT_OPUS_MODEL=$M CLAUDE_CODE_SUBAGENT_MODEL=$M CLAUDE_CONFIG_DIR=$E/claude-home DISABLE_AUTOUPDATER=1 \
   timeout ${TMO:-3600} claude -p "$(cat $pf)" --model "$M" --output-format stream-json --verbose --permission-mode acceptEdits --disallowedTools $dis --allowedTools "$tools" "$@" > "$E/runs/$name.out" 2> "$E/runs/$name.err" ;;
 codex)
   pf=$E/prompt_base.txt
   if [ -n "$FRESHCONT" ]; then pf=$E/prompt_fresh_cont.txt; fi
   if [ -n "$RESUME" ]; then CODEX_HOME=$CH timeout ${TMO:-3600} codex exec resume --json -m "$M" "$RESUME" "$(cat $E/prompt_resume.txt)" < /dev/null > "$E/runs/$name.out" 2> "$E/runs/$name.err"
   else CODEX_HOME=$CH timeout ${TMO:-3600} codex exec --json -s workspace-write --skip-git-repo-check -m "$M" "$@" "$(cat $pf)" < /dev/null > "$E/runs/$name.out" 2> "$E/runs/$name.err"; fi ;;
esac
rc=$?; wall=$(( $(date +%s) - start ))
# acceptance
g=$(git grep -n "host_validation\|HostValidationContract\|can_complete_host_claim" reverse_agent | wc -l)
chk=$(git diff --check >/dev/null 2>&1 && echo ok || echo bad)
files=$(git diff --stat | tail -1)
tests=$(PYTHONDONTWRITEBYTECODE=1 timeout 1500 python -m pytest tests/platform_v1/test_goal_service.py tests/platform_v1/test_task_execution.py tests/platform_v1/test_unattended_coordinator.py tests/platform_v1/test_unknown_claim_isolation.py tests/platform_v1/test_contract_miss_fixup.py tests/platform_v1/test_agent_escalation.py tests/platform_v1/test_routing_evidence.py tests/platform_v1/test_provider_error_classification.py -q -p no:cacheprovider -x -n 4 2>&1 | tail -1)
git diff > "$E/runs/$name.diff"
echo "$name arm=$arm rc=$rc wall=${wall}s grep_left=$g diffcheck=$chk files='$files' tests='$tests'" | tee -a "$E/results.txt"
