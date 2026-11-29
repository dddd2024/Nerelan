import json, subprocess, threading, time, sys, os, shutil
cwd = sys.argv[1]
env = dict(os.environ, CODEX_HOME=sys.argv[2])
p = subprocess.Popen([shutil.which("codex"), "app-server"], cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
msgs = []; nid = [0]
def rd():
    for line in p.stdout:
        try: msgs.append(json.loads(line))
        except Exception: pass
threading.Thread(target=rd, daemon=True).start()
def call(method, params, notify=False):
    m = {"jsonrpc": "2.0", "method": method, "params": params}
    if not notify: nid[0] += 1; m["id"] = nid[0]
    p.stdin.write(json.dumps(m) + "\n"); p.stdin.flush()
    if notify: return None
    for _ in range(600):
        for x in msgs:
            if x.get("id") == m["id"]: return x
        time.sleep(0.1)
call("initialize", {"clientInfo": {"name": "probe", "version": "1"}})
call("initialized", {}, notify=True)
r = call("thread/start", {"model": "group/nerelan-glm-5-3", "cwd": cwd, "approvalPolicy": "never", "sandbox": "workspace-write"})
print("thread", json.dumps(r)[:300]); tid = r["result"]["thread"]["id"]
r = call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": "Run the shell command: python -c \"import time; time.sleep(25); print(42)\" and then tell me its output."}]})
print("turn", json.dumps(r)[:300]); turn = r["result"]["turn"]["id"]
time.sleep(12)
r = call("turn/steer", {"threadId": tid, "expectedTurnId": turn, "input": [{"type": "text", "text": "Additional instruction while you work: end your final answer with the word BANANA."}]})
print("steer", json.dumps(r)[:300])
for _ in range(900):
    if any(x.get("method") == "turn/completed" for x in msgs): break
    time.sleep(0.1)
for x in msgs:
    if x.get("method") == "item/completed" and x["params"]["item"].get("type") in ("agentMessage", "commandExecution"):
        it = x["params"]["item"]; print("ITEM", it["type"], (it.get("text") or it.get("command") or "")[:200])
    if x.get("method") in ("turn/started", "turn/completed"): print(x["method"], x["params"].get("turn", {}).get("id"), x["params"].get("turn", {}).get("status"))
p.kill()
