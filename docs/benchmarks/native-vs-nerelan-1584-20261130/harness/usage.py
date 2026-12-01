"""usage.py <out-file>...: sum fresh input / cache read / output / calls / tools from Claude stream-json or Codex jsonl."""
import json, sys
for path in sys.argv[1:]:
    seen = set(); fresh = cache = cw = out = calls = tools = 0; sub_tools = 0; sid = None; result = None
    for line in open(path, encoding="utf-8", errors="replace"):
        try: d = json.loads(line)
        except Exception: continue
        t = d.get("type")
        if t == "system" and d.get("session_id"): sid = sid or d["session_id"]
        if t == "assistant":
            m = d["message"]; mid = m.get("id")
            if d.get("parent_tool_use_id"): sub_tools += sum(1 for c in m.get("content", []) if c.get("type") == "tool_use")
            else: tools += sum(1 for c in m.get("content", []) if c.get("type") == "tool_use")
            if mid and mid not in seen:
                seen.add(mid); u = m.get("usage") or {}; calls += 1
                fresh += u.get("input_tokens", 0); cache += u.get("cache_read_input_tokens", 0)
                cw += u.get("cache_creation_input_tokens", 0); out += u.get("output_tokens", 0)
        if t == "result": result = d
        if t == "turn.completed":  # codex
            u = d.get("usage", {}); calls += 1
            c = u.get("cached_input_tokens", 0); fresh += u.get("input_tokens", 0) - c; cache += c; out += u.get("output_tokens", 0)
        if t == "item.completed" and d.get("item", {}).get("type") in ("command_execution", "file_change", "mcp_tool_call"): tools += 1
        if t == "thread.started": sid = d.get("thread_id")
    extra = ""
    if result:
        extra = f" result_turns={result.get('num_turns')} dur_api={result.get('duration_api_ms')} subtype={result.get('subtype')}"
        mu = result.get("modelUsage") or {}
        extra += " modelUsage=" + json.dumps({k: {kk: v.get(kk) for kk in ("inputTokens", "cacheReadInputTokens", "outputTokens")} for k, v in mu.items()})
    print(f"{path.split('/')[-1]} session={sid} calls={calls} fresh_in={fresh} cache_read={cache} cache_write={cw} out={out} tools_main={tools} tools_sub={sub_tools}{extra}")
