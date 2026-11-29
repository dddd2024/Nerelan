import json,sys
agent, path = sys.argv[1], sys.argv[2]
tools=[]; usage={}; models=set(); extra={}
for l in open(path,encoding='utf-8',errors='replace'):
    try: e=json.loads(l)
    except Exception: continue
    if agent=='claude':
        if e.get('type')=='assistant':
            models.add(e['message'].get('model'))
            for c in e['message']['content']:
                if c.get('type')=='tool_use': tools.append(c['name']+':'+json.dumps(c['input'],ensure_ascii=False)[:90])
        if e.get('type')=='user' and isinstance(e['message']['content'],list):
            for c in e['message']['content']:
                if c.get('type')=='tool_result' and c.get('is_error'): tools.append('  ERR '+str(c.get('content'))[:140].replace('\n',' '))
        if e.get('type')=='result':
            usage=e.get('usage'); extra={'turns':e.get('num_turns'),'result':e.get('result','')[:300],'modelUsage':e.get('modelUsage'),'session':e.get('session_id')}
    elif agent=='codex':
        t=e.get('type')
        if t=='item.completed':
            it=e['item'];
            if it.get('type')!='agent_message' and it.get('type')!='reasoning': tools.append(it.get('type')+':'+json.dumps({k:v for k,v in it.items() if k in('command','changes','server','tool','status','exit_code')},ensure_ascii=False)[:160])
            else: extra['last']=it.get('text','')[:300]
        if t=='turn.completed':
            for k,v in e.get('usage',{}).items(): usage[k]=usage.get(k,0)+v
        if t=='thread.started': extra['thread']=e.get('thread_id')
        if t in('error','turn.failed'): tools.append('ERR '+json.dumps(e)[:200])
    elif agent=='opencode':
        t=e.get('type'); p=e.get('part',{})
        if t=='tool_use': tools.append(p.get('tool','')+':'+json.dumps(p.get('state',{}).get('input',{}),ensure_ascii=False)[:100]+(' ERR' if p.get('state',{}).get('status')=='error' else ''))
        if t=='step_finish':
            tk=p.get('tokens',{});
            for k in('input','output','reasoning'): usage[k]=usage.get(k,0)+tk.get(k,0)
            c=tk.get('cache',{}); usage['cache_read']=usage.get('cache_read',0)+c.get('read',0); usage['steps']=usage.get('steps',0)+1
        if t=='text': extra['last']=p.get('text','')[:300]
        if t=='error': tools.append('ERR '+json.dumps(e)[:200])
        extra['session']=e.get('sessionID',extra.get('session'))
print('TOOLS(%d):'%len(tools)); [print(' ',x) for x in tools]
print('USAGE',json.dumps(usage)); print('MODELS',models); print('EXTRA',json.dumps(extra,ensure_ascii=False)[:800])
