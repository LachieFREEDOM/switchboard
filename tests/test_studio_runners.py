import json
import tempfile
import unittest
from pathlib import Path
from sb import core, ledger, backends, capabilities
from sb import pools

class PoolRouting(unittest.TestCase):
    def test_pool_identity(self):
        for name in ('grok', 'cursor_cli', 'cursor_cloud'):
            self.assertEqual(pools.pool_for(name), 'x')
        self.assertEqual(pools.pool_for('studio_codex'), pools.pool_for('codex'))
        self.assertEqual(pools.pool_for('studio_claude'), pools.pool_for('claude'))

    def test_high_usage_moves_entire_x_pool(self):
        with tempfile.TemporaryDirectory() as d:
            state=Path(d); (state/'x_usage.json').write_text(json.dumps({'pct_used':95,'updated':__import__('time').time()}))
            led=ledger.Ledger(d)
            order=pools.reorder([('cursor_cloud',None),('grok',None),('claude',None),('codex',None)],
                                {'kind':'coding'}, {}, led, 'write a parser')[0]
            self.assertEqual(set(b for b,_ in order[:2]), {'claude','codex'})

    def test_claude_pool_consumption_includes_both_hosts(self):
        with tempfile.TemporaryDirectory() as d:
            led=ledger.Ledger(d)
            for i in range(4):led.record('studio_claude','start',str(i))
            policy={'capacity_pools':{'daily_job_budgets':{'claude':4,'chatgpt':4}}}
            self.assertEqual(pools.headroom('claude',policy,led)[0],0)
            order,_=pools.reorder([('claude',None),('codex',None)],{'kind':'coding'},policy,led,'task')
            self.assertEqual(order[0][0],'codex')

    def test_forced_backend_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            items=[('studio_claude',None)]
            self.assertEqual(pools.reorder(items,{'backend':'studio_claude'}, {},ledger.Ledger(d),'task')[0],items)

    def test_studio_cli_does_not_select_relay(self):
        reg=capabilities.load_registry(str(Path(__file__).resolve().parents[1]))
        with tempfile.TemporaryDirectory() as d:
            agent,_=capabilities.choose_agent({'studio':True,'backend':'studio_codex'},'',reg,{},ledger.Ledger(d))
            self.assertIsNone(agent)

    def test_disabled_until_verified(self):
        self.assertFalse(backends.ADAPTERS['studio_codex'].available({'studio':True})[0])


class RunnerSafety(unittest.TestCase):
    def test_command_permissions(self):
        claude=backends.ADAPTERS['studio_claude'].cli_argv({'kind':'file'}, {})
        self.assertIn('--strict-mcp-config',claude)
        self.assertNotIn('--dangerously-skip-permissions',claude)
        self.assertNotIn('Bash',claude[claude.index('--allowedTools')+1:claude.index('--disallowedTools')])
        for name in ('AGENTS.md','SOUL.md','TOOLS.md','IDENTITY.md','USER.md','HEARTBEAT.md','MEMORY.md'):
            self.assertIn('Write(**/'+name+')',claude)
            self.assertIn('Edit(**/'+name+')',claude)
        codex=backends.ADAPTERS['studio_codex'].cli_argv({'kind':'file','model':'example-model'}, {})
        self.assertIn('read-only',codex)
        self.assertEqual(codex[-2:],['--model','example-model'])

    def test_completed_result_required(self):
        a=backends.ADAPTERS['studio_codex']
        reply=json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'macOS uptime'}})
        self.assertIsNone(a.parse({},reply,'','')[0])
        self.assertEqual(a.parse({},reply+'\n'+json.dumps({'type':'turn.completed'}),'','')[0],'macOS uptime')

    def test_no_fixed_tie_preference(self):
        with tempfile.TemporaryDirectory() as d:
            led=ledger.Ledger(d)
            seen={pools.reorder([('studio_claude',None),('studio_codex',None)],{'kind':'coding'}, {},led,str(i))[0][0][0] for i in range(30)}
            self.assertEqual(seen,{'studio_claude','studio_codex'})

    def test_shared_quota_block(self):
        import time
        with tempfile.TemporaryDirectory() as d:
            led=ledger.Ledger(d);led.block('studio_claude',time.time()+100,'quota','quota')
            self.assertEqual(pools.headroom('claude',{},led)[0],0)

    def test_core_router_respects_x_snapshot(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            Path(d,'x_usage.json').write_text(json.dumps({'pct_used':99,'updated':__import__('time').time()}))
            led=ledger.Ledger(d)
            class Available:
                def available(self,job):return True,''
            pol={'routes':{'coding':['grok','codex']}}
            with patch.dict(backends.ADAPTERS,{'grok':Available(),'codex':Available()}):
                self.assertEqual(core.route({'kind':'coding'},pol,led,check_auth=False)[0][0],'codex')

class RemoteBoundary(unittest.TestCase):
    def test_remote_uses_job_directory_and_strips_keys(self):
        import os, subprocess, sys
        from sb.studio import REMOTE
        with tempfile.TemporaryDirectory() as d:
            binary=Path(d,'codex')
            binary.write_text('#!'+sys.executable+'\nimport os,sys,json\nif sys.argv[1:]==["login","status"]: print("Logged in using ChatGPT");sys.exit()\nprint(json.dumps({"prompt":sys.stdin.read(),"cwd":os.getcwd(),"key":os.environ.get("OPENAI_API_KEY")}))\n')
            binary.chmod(0o700)
            payload={'id':'smoke-test','user':'studio-user','argv':[str(binary),'exec'],'prompt':'unchanged task $() `literal`\nline 2','timeout':5}
            env=dict(os.environ,HOME=d,USER='studio-user',OPENAI_API_KEY='sentinel-test-only')
            r=subprocess.run([sys.executable,'-c',REMOTE],input=json.dumps(payload),text=True,capture_output=True,env=env,timeout=10)
            self.assertEqual(r.returncode,0,r.stderr)
            data=json.loads(r.stdout)
            self.assertEqual(data['prompt'],payload['prompt'])
            self.assertEqual(data['cwd'],str(Path(d,'.sb/studio-runs/smoke-test')))
            self.assertIsNone(data['key'])

if __name__=='__main__':unittest.main()
