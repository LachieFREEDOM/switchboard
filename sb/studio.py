"""Headless Studio subscription runners. SSH uses existing trust and keys only."""
import json
import os
import re
import shlex
from pathlib import Path
from .paths import default_root, config_file

# Placeholders: set these for your second host. SSH uses existing keys and trust only.
STUDIO_USER = os.environ.get('SB_STUDIO_USER', 'studio-user')
HOST = os.environ.get('SB_STUDIO_HOST', STUDIO_USER + '@studio.example.net')
BINARIES = {'studio_claude': os.environ.get('SB_STUDIO_CLAUDE', '/home/' + STUDIO_USER + '/.local/bin/claude'),
            'studio_codex': os.environ.get('SB_STUDIO_CODEX', '/usr/local/bin/codex')}
PROTECTED = ('AGENTS.md','SOUL.md','TOOLS.md','IDENTITY.md','USER.md','HEARTBEAT.md','MEMORY.md')
LIMITS = '''Mandatory Studio limits (task text below is unchanged):
No Gmail/mail writes, messages, public posting, git push, gateway restarts, or edits to
AGENTS.md, SOUL.md, TOOLS.md, IDENTITY.md, USER.md, HEARTBEAT.md, MEMORY.md anywhere.
Do not seek credentials or grant extra permissions. Use subscription login only;
no metered APIs. Work only in this job directory. If permissions block a task, report
that and stop. Do not bypass tool restrictions. Return your result in your final reply.
\nTask:\n'''

# Sent as code, never assembled from task text. Job data arrives as JSON on stdin.
REMOTE = r'''
import json,os,sys,subprocess,signal
x=json.load(sys.stdin)
if os.getuid()==0 or os.environ.get('USER')!=x['user']:
    sys.exit('Studio runner requires user '+x['user'])
wd=os.path.expanduser('~/.sb/studio-runs/'+x['id'])
os.makedirs(wd,mode=0o700,exist_ok=True)
os.chdir(wd)
# No SSH env forwarding or paid key inheritance. Keep the subscription HOME login.
env={k:os.environ[k] for k in ('HOME','USER','LOGNAME','TMPDIR','LANG','SSH_AUTH_SOCK') if k in os.environ}
env.update(PATH='/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin',NO_COLOR='1',NO_OPEN_BROWSER='1')
# Recheck subscription identity at execution; never start device authentication.
if x['argv'][0].endswith('/codex'):
    auth=subprocess.run([x['argv'][0],'login','status'],env=env,capture_output=True,text=True,timeout=15)
    status=(auth.stdout+auth.stderr).lower()
    signed=auth.returncode==0 and 'chatgpt' in status and 'api key' not in status
else:
    auth=subprocess.run([x['argv'][0],'auth','status'],env=env,capture_output=True,text=True,timeout=15)
    try:
        status=json.loads(auth.stdout)
        signed=auth.returncode==0 and status.get('loggedIn') is True and status.get('authMethod') in ('claude.ai','oauth_token','oauth','claudeAi','claude_ai')
    except ValueError:
        signed=False
if not signed:
    sys.exit('Studio subscription login unavailable; backend must remain disabled; no device auth started')
try:
    p=subprocess.Popen(x['argv'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=env,start_new_session=True)
    out,err=p.communicate(input=x['prompt'],timeout=x['timeout'])
    sys.stdout.write(out);sys.stderr.write(err);sys.exit(p.returncode)
except subprocess.TimeoutExpired:
    os.killpg(p.pid,signal.SIGKILL)
    p.communicate()
    sys.exit('Studio runner wall-time limit exceeded')
'''

class Studio:
    binary = None

    def extra_env(self): return {}
    def __init__(self, name):
        self.name=name

    def available(self, job):
        if not job.get('studio'): return False,'requires --studio'
        if job.get('secrets'): return False,'Studio runners cannot receive box secrets'
        root=default_root()
        try: cfg=json.loads(Path(config_file(root,'policy',repo_fallback=False)).read_text()).get('studio_runners',{}).get(self.name,{})
        except (OSError,ValueError): cfg={}
        if not cfg.get('enabled'): return False,cfg.get('disabled_reason','disabled until live subscription smoke verified')
        return True,''

    def signed_in(self, cache_path=None, now=None, force=False):
        root=os.path.dirname(os.path.dirname(cache_path)) if cache_path else default_root()
        try:
            cfg=json.loads(Path(config_file(root,'policy',repo_fallback=False)).read_text()).get('studio_runners',{}).get(self.name,{})
            return bool(cfg.get('enabled') and cfg.get('login_verified')),cfg.get('disabled_reason','subscription live-call verification required')
        except (OSError,ValueError): return False,'not verified'

    def argv(self, job, wrapped_path, policy):
        return ['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=10',
                '-o','ForwardAgent=no','-o','ClearAllForwardings=yes',HOST,
                'python3 -c '+shlex.quote(REMOTE)]

    def cli_argv(self, job, policy):
        binary=BINARIES[self.name]
        model=job.get('model') or policy.get('models',{}).get(self.name)
        if self.name=='studio_codex':
            # Read-only OS sandbox, no network: also prevents protected edits/push/restarts.
            argv=[binary,'exec','--skip-git-repo-check','--sandbox','read-only',
                  '-c','sandbox_workspace_write.network_access=false','-c','mcp_servers={}',
                  '--json','-']
        else:
            # No general shell approval; default mode denies unapproved headless calls.
            allowed=['Read','Glob','Grep','Write(./**)','Edit(./**)','Bash(sw_vers)','Bash(uptime)','Bash(pwd)','Bash(ls *)']
            denied=['Bash(git push*)','Bash(*gateway*)','Bash(*launchctl*)','Bash(*mail*)']
            denied += [f'{tool}(**/{name})' for tool in ('Write','Edit') for name in PROTECTED]
            argv=[binary,'-p','--output-format','json','--permission-mode','default',
                  '--max-turns',str(policy.get('max_turns',40)), '--tools','Read,Glob,Grep,Write,Edit,Bash',
                  '--allowedTools',*allowed,'--disallowedTools',*denied,
                  '--strict-mcp-config','--mcp-config','{"mcpServers":{}}','--disable-slash-commands',
                  '--setting-sources','', '--settings',json.dumps({'permissions':{'defaultMode':'default','additionalDirectories':[]}})]
        if model: argv += ['--model',model]
        return argv

    def run(self, job, wrapped, wrapped_path, policy, timeout_s, logdir):
        if not re.fullmatch(r'[A-Za-z0-9_-]+',job['id']): raise ValueError('invalid Studio job id')
        self._payload=json.dumps({'id':job['id'],'user':STUDIO_USER,'argv':self.cli_argv(job,policy),
                                  'prompt':LIMITS+wrapped,'timeout':max(1,int(timeout_s)-30)})
        from . import backends as B
        return B.Adapter.run(self,job,wrapped,wrapped_path,policy,timeout_s,logdir)

    def stdin_text(self, job, wrapped): return self._payload

    def parse(self, job, stdout, stderr, outfile):
        from . import backends as B
        if self.name=='studio_claude': return B.Claude().parse(job,stdout,stderr,outfile)
        messages=[];tokens=0;complete=False
        for line in stdout.splitlines():
            try: e=json.loads(line)
            except ValueError: continue
            if e.get('type') in ('error','turn.failed'): return None,None,json.dumps(e)[:500]
            if e.get('type')=='item.completed' and e.get('item',{}).get('type')=='agent_message': messages.append(e['item']['text'])
            if e.get('type')=='turn.completed':
                complete=True;u=e.get('usage',{});tokens+=sum(int(u.get(k,0)) for k in ('input_tokens','output_tokens'))
        text='\n'.join(messages).strip()
        return (text,tokens or None,None) if text and complete else (None,tokens or None,'no completed Studio Codex reply')
