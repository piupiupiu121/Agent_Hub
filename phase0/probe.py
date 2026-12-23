"""Windows smoke test. Only fixed synthetic inputs are accepted."""
import concurrent.futures as cf
import datetime as dt
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess as sp
import sys
import time

BASE = Path(__file__).resolve().parent
NAMES = ['codex', 'claude', 'deepseek', 'agy']

def command(name, prompt):
    if name == 'codex':
        cli = next((Path(os.environ['APPDATA'])/'npm/node_modules/@openai/codex').rglob('bin/codex.exe'), None)
        return [str(cli or shutil.which('codex.cmd')), 'exec', '--ephemeral', '--skip-git-repo-check',
                '--sandbox', 'read-only', '--json', '--ignore-user-config', '-c', 'model_reasoning_effort="low"', prompt]
    if name == 'claude':
        return ['claude.exe', '-p', prompt, '--no-session-persistence', '--tools', '',
                '--strict-mcp-config', '--output-format', 'stream-json', '--verbose']
    if name == 'deepseek':
        return [shutil.which('dsh.cmd') or 'D:/dsh/resources/runtime/cli/bin/dsh.cmd',
                '--profile','headless', '--patch', str(BASE/'account.yml'), '--json', prompt]
    return [str(BASE/'bin/agy.exe'), '--no-server', '--disable-slash-commands',
            '--print-timeout', '70s', '--output-format', 'stream-json', '-p', prompt]

def run(name, folder, numbers=None):
    work = folder/name
    work.mkdir(parents=True)
    a, b = numbers or [secrets.randbelow(400)+100 for _ in range(2)]
    prompt = f'Compute {a} plus {b}. Reply with only the decimal integer. Do not use tools or files.'
    start = time.monotonic()
    row = dict(agent=name, start=dt.datetime.now().isoformat(), operands=[a,b],
               expected=a+b, status='ERROR', events=[])
    env = os.environ.copy()
    for key in list(env):
        if key.startswith('CODEX_'):
            env.pop(key)
    if name in ('agy','codex'):
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Internet Settings') as k:
            if winreg.QueryValueEx(k, 'ProxyEnable')[0]:
                proxy=winreg.QueryValueEx(k,'ProxyServer')[0]
                if proxy=='127.0.0.1:7890':
                    env.setdefault('HTTPS_PROXY','http://'+proxy)
                    env.setdefault('NO_PROXY','localhost,127.0.0.1')
    try:
        proc = sp.Popen(command(name,prompt), cwd=work, env=env, stdin=sp.DEVNULL,
                        stdout=sp.PIPE, stderr=sp.PIPE, creationflags=sp.CREATE_NO_WINDOW)
        try:
            out, err = proc.communicate(timeout=100)
        except sp.TimeoutExpired:
            sp.run(['taskkill','/PID',str(proc.pid),'/T','/F'],capture_output=True)
            out, err = proc.communicate(timeout=8)
            row['status'] = 'TIMEOUT'
        row['exit']=proc.returncode
        answer = ''
        failed = False
        for line in out.decode(errors='replace').splitlines():
            try:
                obj=json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj,dict):
                continue
            kind=obj.get('type',obj.get('event','unknown'))
            row['events'].append(kind)
            if kind=='item.completed' and obj['item']['type']=='agent_message':
                answer=obj['item']['text']
            if kind in ('result','final'):
                answer=obj.get('result') or obj.get('answer') or obj.get('text') or obj.get('response')
                if isinstance(answer,dict):
                    answer=answer.get('response') or answer.get('text') or answer.get('result') or answer.get('answer')
                failed=bool(obj.get('is_error')) or obj.get('reason') in ('aborted','failed','error')
        terminal={'codex':'turn.completed','deepseek':'final','agy':'result','claude':'result'}[name]
        if row['status']!='TIMEOUT' and terminal in row['events'] and not failed and not proc.returncode and str(answer).strip()==str(a+b):
            row.update(status='PASS',answer=int(answer))
        else:
            import re
            data=(err+b'\n'+out).decode(errors='replace')
            row['signals']=sorted(set(re.findall(r'(?i)authentication required|not logged in|sign in|login required|unauthorized|invalid api key|api key|connection refused|ECONNREFUSED|unable to connect|timed out|quota|rate limit|permission denied|forbidden|\b(?:401|403|429|502|503)\b|未登录|余额不足',data)))
    except Exception as exc:
        row['exception']=type(exc).__name__
    row['seconds']=round(time.monotonic()-start,2)
    (work/'result.json').write_text(json.dumps(row,indent=2),encoding='utf8')
    print(json.dumps(row),flush=True)
    return row

if __name__=='__main__':
    names=sys.argv[1:] or NAMES
    if not set(names)<=set(NAMES) or len(set(names))!=len(names):
        raise SystemExit('Use distinct names from '+str(NAMES))
    folder=BASE/'runs'/dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    print(folder,flush=True)
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda n: run(n,folder),names))
    if 'deepseek' in names and 'agy' in names:
        by_name={r['agent']:r for r in results}
        deps=['deepseek','agy']
        if all(by_name[n]['status']=='PASS' for n in deps):
            merged=run('codex' if 'codex' in names else 'deepseek',folder/'merge',
                       [by_name[n]['answer'] for n in deps])
            merged['depends_on']=deps
            results.append(merged)
    (folder/'report.json').write_text(json.dumps(results,indent=2),encoding='utf8')
    sys.exit(int(any(r['status']!='PASS' for r in results)))
