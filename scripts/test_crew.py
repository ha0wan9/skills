#!/usr/bin/env python3
"""`crew.py run` against a stand-in Codex CLI. Dev-only, not shipped.

The stand-in refuses options `codex exec` does not have, and, like Codex, reports the whole
thread's usage in `turn.completed` while its session log keeps each call's own usage.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'skills', 'project-meta', 'scripts')

FAKE_CODEX = r'''
import datetime, json, os, sys
args = sys.argv[1:]
home = os.environ['HOME']
with open(os.path.join(home, 'argv.jsonl'), 'a') as f:
    f.write(json.dumps(args) + '\n')
assert args.pop(0) == 'exec'
resumed = args[:1] == ['resume']
if resumed:
    args.pop(0)
words = []
while args:
    a = args.pop(0)
    if a in ('-m', '-c'):
        args.pop(0)
    elif a == '-' or not a.startswith('-'):
        words.append(a)
    elif a not in ('--json', '--skip-git-repo-check'):
        print("error: unexpected argument '%s' found" % a)
        sys.exit(2)
sys.stdin.read()
folder = os.path.join(os.environ.get('CODEX_HOME') or os.path.join(home, '.codex'), 'sessions')
os.makedirs(folder, exist_ok=True)
log = os.path.join(folder, 'rollout-test-thread-1.jsonl')
calls = []
if os.path.exists(log):
    with open(log) as f:
        calls = [d['payload']['info'] for d in map(json.loads, f) if d['payload'].get('type') == 'token_count']
total = dict(calls[-1]['total_token_usage']) if calls else {'input_tokens': 0, 'cached_input_tokens': 0, 'output_tokens': 0}
last = {'input_tokens': 1000, 'cached_input_tokens': 600, 'output_tokens': 50}
total = {k: total[k] + last[k] for k in total}
now = datetime.datetime.now(datetime.timezone.utc).isoformat()
with open(log, 'a') as f:
    f.write(json.dumps({'timestamp': now, 'type': 'turn_context', 'payload': {'model': 'gpt-6.2-sol'}}) + '\n')
    f.write(json.dumps({'timestamp': now, 'type': 'event_msg', 'payload': {
        'type': 'token_count', 'info': {'last_token_usage': last, 'total_token_usage': total}}}) + '\n')
if os.environ.get('FAKE_LOSE_LOG'):
    os.remove(log)
print(json.dumps({'type': 'thread.started', 'thread_id': 'thread-1'}))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'ok\n\n## Open points\nnone'}}))
print(json.dumps({'type': 'turn.completed', 'usage': total}))
'''


class CrewRunCodex(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.join(tmp.name, 'home')
        self.repo = os.path.join(tmp.name, 'repo')
        os.makedirs(self.home)
        os.makedirs(self.repo)
        fake = os.path.join(tmp.name, 'codex')
        with open(fake, 'w') as f:
            f.write('#!%s\n%s' % (sys.executable, FAKE_CODEX))
        os.chmod(fake, 0o755)
        if os.name == 'nt':  # Windows starts no shebang scripts
            with open(fake + '.cmd', 'w') as f:
                f.write('@"%s" "%s" %%*\n' % (sys.executable, fake))
            fake += '.cmd'
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('CLAUDE', 'CODEX_', 'CREW_'))}
        self.env.update(HOME=self.home, USERPROFILE=self.home, CREW_CODEX=fake)
        self.run_script('credit_pool.py', 'init', '--title', 't', '--goal', 'g')
        plan = os.path.join(self.repo, '.harness', 'pool', 'plan.json')
        with open(plan) as f:
            d = json.load(f)
        d['tasks'] = [{'id': 'T1', 'title': 'probe', 'platform': 'codex', 'credits': [1, 2], 'minutes': 5}]
        with open(plan, 'w') as f:
            json.dump(d, f)
        with open(os.path.join(self.repo, '.harness', 'pool', 'briefs', 'T1.md'), 'w') as f:
            f.write('look')
        self.run_script('crew.py', 'lead', 'claude')
        self.run_script('crew.py', 'hire', 'scout', '--model', 'gpt-6.2-sol', '--role', 'checker')

    def run_script(self, script, *args, **env):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script)] + list(args), cwd=self.repo,
                           env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = p.stdout.decode('utf-8', 'replace')
        self.assertEqual(p.returncode, 0, out)
        return out

    def dispatch(self, *args, **env):
        self.run_script('crew.py', 'run', 'T1', '--agent', 'scout', '--approved', 'test', *args, **env)
        with open(os.path.join(self.repo, '.harness', 'pool', 'ledger.jsonl')) as f:
            return [e for e in map(json.loads, f) if e['kind'] == 'run'][-1]

    def last_argv(self):
        with open(os.path.join(self.home, 'argv.jsonl')) as f:
            return json.loads(f.readlines()[-1])

    def test_effort_reaches_codex_as_config(self):
        self.dispatch('--effort', 'high')
        self.assertIn('model_reasoning_effort="high"', self.last_argv())
        self.dispatch('--effort', 'low')  # resumes the session
        self.assertEqual(self.last_argv()[:2], ['exec', 'resume'])
        self.assertIn('model_reasoning_effort="low"', self.last_argv())

    def test_resumed_run_records_only_its_own_tokens(self):
        first = self.dispatch()
        second = self.dispatch()
        third = self.dispatch()
        for run in (first, second, third):
            self.assertEqual(run['usage']['tokens'], 1050)
            self.assertEqual((run['usage']['input'], run['usage']['cached'], run['usage']['output']), (400, 600, 50))

    def test_resumed_run_without_a_log_records_unknown_usage(self):
        self.dispatch()
        self.assertIsNone(self.dispatch(FAKE_LOSE_LOG='1')['usage'])

    def codex_home(self):
        self.env['CODEX_HOME'] = os.path.join(self.home, 'profiles', 'work [1]')  # brackets: a glob metacharacter
        return os.path.join(self.env['CODEX_HOME'], 'sessions')

    def test_codex_home_alone_is_not_a_codex_session(self):
        self.codex_home()
        self.assertEqual(self.dispatch()['usage']['tokens'], 1050)  # a plain terminal, with Claude as lead

    def test_resumed_run_finds_its_log_under_codex_home(self):
        folder = self.codex_home()
        self.dispatch()
        self.assertEqual(self.dispatch()['usage']['tokens'], 1050)
        self.assertTrue(os.listdir(folder))

    def test_quota_and_calibration_read_logs_under_codex_home(self):
        folder = self.codex_home()
        os.makedirs(folder)
        with open(os.path.join(folder, 'rollout-quota.jsonl'), 'w') as f:
            f.write(json.dumps({'timestamp': '2026-01-01T00:00:00Z', 'type': 'turn_context', 'payload': {'model': 'gpt-6.2-sol'}}) + '\n')
            for n, used in ((1, 1), (2, 11)):
                usage = {'input_tokens': 1000000 * n, 'cached_input_tokens': 0, 'output_tokens': 0}
                f.write(json.dumps({'timestamp': '2026-01-01T00:0%d:00Z' % n, 'type': 'event_msg', 'payload': {
                    'type': 'token_count', 'info': {'last_token_usage': usage, 'total_token_usage': usage},
                    'rate_limits': {'primary': {'used_percent': used, 'window_minutes': 300, 'resets_at': 1767243600}}}}) + '\n')
        self.run_script('credit_pool.py', 'read')
        self.run_script('credit_pool.py', 'calibrate')
        with open(os.path.join(self.repo, '.harness', 'pool', 'ledger.jsonl')) as f:
            events = [e for e in map(json.loads, f) if e.get('platform') == 'codex']
        self.assertEqual([e['used'] for e in events if e['kind'] == 'reading'], [11])
        self.assertEqual([e['samples'] for e in events if e['kind'] == 'calibration'], [1])


if __name__ == '__main__':
    unittest.main()
