#!/bin/bash
# usage: accept.sh <name> <label>  - acceptance of one experiment work tree; appends to results.txt
E=$(cd "$(dirname "$0")" && pwd)
name="$1"
label="$2"
W="$E/wt/$name"
cd "$W" || exit 2
g=$(git grep -n "host_validation\|HostValidationContract\|can_complete_host_claim" reverse_agent | wc -l)
if git diff --check > /dev/null 2>&1; then chk=ok; else chk=bad; fi
crlf=$(git diff --stat | tail -1)
files=$(git diff --ignore-cr-at-eol --shortstat)
tests=$(PYTHONDONTWRITEBYTECODE=1 timeout 1500 python -m pytest tests/platform_v1/test_goal_service.py tests/platform_v1/test_task_execution.py tests/platform_v1/test_unattended_coordinator.py tests/platform_v1/test_unknown_claim_isolation.py tests/platform_v1/test_contract_miss_fixup.py tests/platform_v1/test_agent_escalation.py tests/platform_v1/test_routing_evidence.py tests/platform_v1/test_provider_error_classification.py -q -p no:cacheprovider -n 4 2>&1 | tail -1)
git diff > "$E/runs/$name-$label.diff"
echo "$name $label grep_left=$g diffcheck=$chk raw='$crlf' logical='$files' tests='$tests'" | tee -a "$E/results.txt"
