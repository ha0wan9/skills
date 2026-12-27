#!/usr/bin/env python3
"""Lead session, persistent agents, model choice and usage estimates on top of the credit pool.

Any host can lead: all state is in <repo>/.harness/pool, shared with credit_pool.py.
`run` makes one blocking CLI call for one task. It is not a scheduler or run loop (AP-COORD-7).
Policy: references/crew.md. Python 3.7+, standard library only.
"""
import argparse
import collections
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time

import credit_pool as cp

HOSTS = ('claude', 'codex')
SIZES = ('S', 'M', 'L')
FLOOR = {'low': 2, 'mid': 2, 'high': 3}  # lowest tier allowed; tier 1 only with --bulk
PRIOR_WEIGHT = 3.0   # the published figures count as this many of our own runs
PRIOR_SPREAD = math.log(2) / 0.84  # P80 = 2 x P50, the spread seen between runs of one task
TASKS_PER_SESSION = 3
FRESH = 50000        # tokens a new lead session holds once it has read the brief and a few files
NOTES_HEADING = '## Notes for next time'
OPEN_HEADING = '## Open points'
JOBS = ('build', 'scout', 'check')


def die(msg):
    sys.exit('error: ' + msg)


def host():
    if os.environ.get('CREW_WORKER'):
        return 'worker'
    if os.environ.get('CLAUDECODE'):
        return 'claude'
    if any(k.startswith('CODEX_') and k != 'CODEX_HOME' for k in os.environ):  # CODEX_HOME is a user setting
        return 'codex'
    return None


def catalog():
    with open(os.path.join(cp.SKILL, 'references', 'model-rates.json'), encoding='utf-8') as f:
        return json.load(f)


def crew(evs):
    s = {'lead': None, 'agents': collections.OrderedDict(), 'runs': []}
    for e in evs:
        if e['kind'] == 'lead':
            s['lead'] = e
        elif e['kind'] == 'agent':
            s['agents'][e['id']] = dict(e, session=e.get('session'), session_tasks=0, tasks=s['agents'].get(e['id'], {}).get('tasks', 0), status='idle')
        elif e['kind'] == 'retire' and e['id'] in s['agents']:
            s['agents'][e['id']]['status'] = 'retired'
        elif e['kind'] == 'run':
            s['runs'].append(e)
            a = s['agents'].get(e['agent'])
            if a:
                a['session_tasks'] = a['session_tasks'] + 1 if e.get('session') == a['session'] else 1
                a['session'], a['tasks'] = e.get('session'), a['tasks'] + 1
    return s


def agent_file(root, name):
    return cp.cdir(root, 'agents', name + '.md')


def read_text(p):
    if not os.path.exists(p):
        return ''
    with open(p, encoding='utf-8') as f:
        return f.read()


# ---------- usage from local logs ----------

def log_paths(platform, session=None):
    if session is not None and not re.fullmatch(r'[\w-]+', session):
        return []
    name = '*%s.jsonl' % (session or '')
    if platform == 'codex':
        paths = cp.codex_logs(name)
    else:
        paths = glob.glob(os.path.join(os.path.expanduser('~/.claude/projects'), '**', name), recursive=True)
    if session:
        name = session + '.jsonl'
        paths = [p for p in paths if os.path.basename(p) == name or (platform == 'codex' and p.endswith('-' + name))]
    return paths


def host_session(platform):
    if platform == 'claude':
        return os.environ.get('CLAUDE_CODE_SESSION_ID') or None
    if platform == 'codex':
        session = os.environ.get('CODEX_THREAD_ID')
        if session and log_paths(platform, session):
            return session
    return None


def token_usage(platform, u):
    if platform == 'codex':
        c = u.get('cached_input_tokens', 0)
        return {'input': u.get('input_tokens', 0) - c, 'cached': c, 'output': u.get('output_tokens', 0)}
    w1 = (u.get('cache_creation') or {}).get('ephemeral_1h_input_tokens', 0)
    return {'input': u.get('input_tokens', 0), 'cached': u.get('cache_read_input_tokens', 0), 'output': u.get('output_tokens', 0),
            'write5m': u.get('cache_creation_input_tokens', 0) - w1, 'write1h': w1}


def log_calls(platform, path):
    """Yield timestamp, model and usage once per call, before callers filter by time."""
    model, seen, messages = None, set(), {}
    markers = ('"turn_context"', '"token_count"') if platform == 'codex' else ('"usage"',)
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            if not any(k in line for k in markers):
                continue
            try:
                d = json.loads(line)
                at = cp.epoch(d.get('timestamp'))
            except (ValueError, AttributeError, TypeError, SystemExit):
                continue
            if platform == 'codex':
                p = d.get('payload') or {}
                if d.get('type') == 'turn_context':
                    model = p.get('model')
                elif p.get('type') == 'token_count' and at is not None:
                    info = p.get('info') or {}
                    u, total = info.get('last_token_usage'), info.get('total_token_usage')
                    key = json.dumps(total, sort_keys=True) if total is not None else None
                    if u and key not in seen:
                        if key is not None:
                            seen.add(key)
                        yield at, model, token_usage(platform, u)
            elif d.get('type') == 'assistant' and at is not None:
                m = d.get('message') or {}
                if m.get('usage') and m.get('model') != '<synthetic>':
                    key = m.get('id') or len(messages)
                    first = messages[key][0] if key in messages else at
                    messages[key] = (first, m.get('model'), token_usage(platform, m['usage']))
    yield from messages.values()


def usage_by_model(days):
    """Tokens per model from both hosts' own logs. Web chat is not in them."""
    since, out = time.time() - days * 86400, {}

    for platform in HOSTS:
        for path in log_paths(platform):
            if os.path.getmtime(path) < since:
                continue
            for at, model, u in log_calls(platform, path):
                if at >= since and model and not model.startswith('<'):
                    out.setdefault((platform, model), collections.Counter()).update(u, calls=1)
    R, rows = catalog()['models'], []
    for (platform, model), totals in out.items():
        a = dict(dict(write5m=0, write1h=0), **totals)
        a.update(platform=platform, model=model, tokens=sum(totals.values()) - totals['calls'])
        a['usd'] = cost_usd(R, model, a)
        a['usd_per_mtok'] = round(a['usd'] / a['tokens'] * 1e6, 4) if a['usd'] is not None and a['tokens'] else None
        rows.append(a)
    return sorted(rows, key=lambda a: -(a['usd'] or 0))


def cost_usd(R, model, u):
    q = R.get(model)
    return round(sum(cost_parts(q, u)), 4) if q else None


def cost_parts(q, u):
    return (u['cached'] * q[1] / 1e6,
            (u['input'] * q[0] + u.get('write5m', 0) * q[3] + u.get('write1h', 0) * q[4]) / 1e6,
            u['output'] * q[2] / 1e6)


def lead_usage(evs):
    leads = [e for e in evs if e['kind'] == 'lead']
    if not leads or not leads[-1].get('session'):
        return None
    R, logs, by_host = catalog()['models'], {}, collections.Counter()
    calls, reread, stored, output, latest, partial = 0, 0.0, 0.0, 0.0, None, False
    for lead, next_lead in zip(leads, leads[1:] + [None]):
        session = lead.get('session')
        if not session:
            partial = partial or next_lead['at'] > lead['at']  # nobody knows what was spent then
            continue
        platform = lead['host']
        key = (platform, session)
        if key not in logs:
            paths = log_paths(platform, session)
            if not paths:
                return None
            try:
                logs[key] = [row for path in paths for row in log_calls(platform, path)]
            except OSError:
                return None
        for at, model, u in logs[key]:
            if at < lead['at'] or (next_lead and at >= next_lead['at']):
                continue
            q = R.get(model)
            if not q:
                return None
            r, s, o = cost_parts(q, u)
            calls += 1
            reread, stored, output = reread + r, stored + s, output + o
            by_host[platform] += r + s + o
            if next_lead is None and (latest is None or latest[0] <= at):
                latest = (at, sum(u.values()) - u['output'], q)
    if not calls:
        return None
    usd = reread + stored + output
    runs = [(e.get('usage') or {}).get('usd') for e in evs if e['kind'] == 'run']
    spend = usd + sum(x for x in runs if x is not None)
    share = usd / spend if spend else None
    context = payback = None
    if latest:
        _, context, q = latest
        saving = (context - FRESH) * q[1]
        if saving > 0:
            payback = FRESH * (q[4] or q[0]) / saving
    return {'calls': calls, 'usd': usd, 'reread': reread, 'stored': stored, 'output': output,
            'context': context, 'share': share, 'share_is_max': None in runs, 'partial': partial, 'payback': payback, 'by_host': dict(by_host)}


def spend_by_job(evs, lead_usd):
    """API-price spend of the lead (None: unknown) and of each job an agent had at the time of the run."""
    first, now, labelled, out = {}, {}, set(), collections.OrderedDict() if lead_usd is None else collections.OrderedDict(lead=lead_usd)
    for e in evs:
        if e['kind'] == 'agent' and e.get('job'):
            first.setdefault(e['id'], e['job'])  # also labels runs from before jobs existed
    for e in evs:
        if e['kind'] == 'agent':
            now[e['id']] = e.get('job')
            if e.get('job'):
                labelled.add(e['id'])
        usd = (e.get('usage') or {}).get('usd') if e['kind'] == 'run' else None
        if usd is not None:
            job = now.get(e['agent']) or (e['agent'] not in labelled and first.get(e['agent'])) or 'other'
            out[job] = out.get(job, 0) + usd
    return dict(out)


def job_line(spend, unknown):
    total = sum(spend.values())
    if not total:
        return None
    line = 'spend by job%s: ' % ('' if 'lead' in spend else ', lead not counted') + ', '.join('%s %.0f%%' % (k, 100 * v / total) for k, v in spend.items())
    return line + ('; %d run%s without usage not counted' % (unknown, 's' * (unknown != 1)) if unknown else '')


def lead_summary(evs, s):
    u = lead_usage(evs)
    jobs = job_line(spend_by_job(evs, u and u['usd']), sum(e['kind'] == 'run' and (e.get('usage') or {}).get('usd') is None for e in evs))
    if jobs and u and u['partial']:
        jobs += '; some lead spend has no record'
    if u is None:
        return dict({'summary': 'lead session: usage unavailable'}, **({'jobs': jobs} if jobs else {})) if any(e['kind'] == 'lead' for e in evs) else None
    credits = []
    for platform, usd in u['by_host'].items():
        v = (s['calibration'].get(platform) or {}).get('usd_per_credit')
        if v and sum(v) > 0:
            name = platform + ' ' if len(u['by_host']) > 1 else ''
            credits.append('~%g %scredits' % (round(2 * usd / sum(v)), name))
    summary = 'lead session: %d calls, $%.2f' % (u['calls'], u['usd'])
    if credits:
        summary += ' (' + ', '.join(credits) + ')'
    if u['share'] is not None:
        summary += ', %s%.0f%% of this project\'s spend' % ('about ' if u['partial'] else 'up to ' if u['share_is_max'] else '', 100 * u['share'])
    if u['partial']:
        summary += '; earlier lead time without a session id not counted'
    if u['context'] is not None:
        summary += '; context %gk' % round(u['context'] / 1000)
    result = {'summary': summary, 'split': 'Rereading the conversation $%.2f, taking in new content $%.2f, writing $%.2f' %
              (u['reread'], u['stored'], u['output']),
              'jobs': jobs}
    if u['payback'] is not None and u['payback'] <= 20:
        lead = crew(evs)['lead']['host']
        result['advice'] = 'start a new session now: it pays for itself after about %d calls. There, run: crew.py lead %s' % (max(1, round(u['payback'])), lead)
    return result


def print_lead_usage(evs, s):
    lines = lead_summary(evs, s)
    if lines:
        print(lines['summary'])
        if lines.get('jobs'):
            print(lines['jobs'])
        if lines.get('advice'):
            print(lines['advice'])


# ---------- estimates ----------

def observations(plan, s, cat, prices):
    """Finished tasks as (size, model, tokens). Tokens are exact from `run`, else derived from credits spent."""
    byid, out = {t['id']: t for t in plan.get('tasks', [])}, []
    for n in s['nodes'].values():
        t = byid.get(n.get('task')) or {}
        size, model = n.get('size') or t.get('size'), n.get('model') or t.get('model')
        if size not in SIZES or n['status'] == 'fail' or not model:
            continue
        tokens = (n.get('usage') or {}).get('tokens')
        exact = bool(tokens)
        if not tokens:
            c = (n.get('cost') or {}).get(t.get('platform'))
            v = (s['calibration'].get(t.get('platform')) or {}).get('usd_per_credit')
            p = prices.get(model)
            if not c or not v or not p:
                continue
            tokens = c * (v[0] + v[1]) / 2 / p * 1e6
        out.append({'size': size, 'model': model, 'tokens': tokens, 'exact': exact, 'node': n['id']})
    return out


def blended(cat, usage):
    """USD per million tokens as this user actually spends them, else a published-style mix."""
    own = {a['model']: a['usd_per_mtok'] for a in usage if a['usd_per_mtok'] and a['tokens'] > 1e6}
    mix = cat['typical_mix']
    return {m: own.get(m) or round(mix['input'] * q[0] + mix['cached'] * q[1] + mix['output'] * q[2], 4)
            for m, q in cat['models'].items()}, set(own)


def token_estimate(cat, obs, size):
    """Shrink our own runs toward the published prior, in log space. More runs, less prior."""
    m0 = math.log(cat['prior_tokens'][size])
    xs = [math.log(o['tokens']) for o in obs if o['size'] == size]
    n = len(xs)
    mean = (PRIOR_WEIGHT * m0 + sum(xs)) / (PRIOR_WEIGHT + n)
    var = (PRIOR_WEIGHT * PRIOR_SPREAD ** 2 + sum((x - mean) ** 2 for x in xs)) / (PRIOR_WEIGHT + n)
    return math.exp(mean), math.exp(mean + 0.84 * math.sqrt(var)), n


def estimate(cat, s, obs, prices, size, model):
    p50, p80, n = token_estimate(cat, obs, size)
    platform = cat['profiles'][model]['platform']
    v = (s['calibration'].get(platform) or {}).get('usd_per_credit')
    usd = [p50 * prices[model] / 1e6, p80 * prices[model] / 1e6]
    per = (v[0] + v[1]) / 2 if v else None
    return {'model': model, 'platform': platform, 'tokens': [round(p50), round(p80)], 'usd': [round(x, 2) for x in usd],
            'credits': [round(x / per, 1) for x in usd] if per else None, 'samples': n,
            'basis': 'published prior' if not n else 'prior + %d own run%s' % (n, '' if n == 1 else 's')}


def track_record(plan, s):
    """How often each model's work was rejected for the model's own fault, by difficulty."""
    byid, rec = {t['id']: t for t in plan.get('tasks', [])}, {}
    for n in s['nodes'].values():
        t = byid.get(n.get('task')) or {}
        model, hard = n.get('model') or t.get('model'), n.get('difficulty') or t.get('difficulty')
        if model and hard:
            r = rec.setdefault((model, hard), [0, 0])
            r[0] += 1
            r[1] += n['status'] == 'fail' and n.get('cause') == 'model'
    return rec


def route(cat, plan, s, obs, prices, size, hard, bulk=False, avoid=None):
    rec, rows = track_record(plan, s), []
    floor = 1 if bulk else FLOOR[hard]
    for m, p in cat['profiles'].items():
        why, e = None, estimate(cat, s, obs, prices, size, m)
        tot, bad = rec.get((m, hard), [0, 0])
        c = cp.current(s, p['platform'])
        if p['tier'] < floor:
            why = 'below the minimum tier for %s difficulty' % hard
        elif p['tier'] >= 4:
            why = 'reserved for the lead or one unblock call'
        elif avoid == p['platform']:
            why = 'same platform as the author'
        elif bad >= 2 and bad * 2 >= tot:
            why = 'failed %d of %d %s tasks here' % (bad, tot, hard)
        elif not c:
            why = 'no %s quota reading' % p['platform']
        elif not e['credits']:
            why = '%s is not calibrated yet' % p['platform']
        elif e['credits'][1] > c['available'] * (1 - cp.RESERVE):
            why = 'may need %g credits, %g free after reserve' % (e['credits'][1], round(c['available'] * (1 - cp.RESERVE), 1))
        # credits differ in size between platforms, so compare the share of what is left
        share = e['credits'][1] / max(c['available'], 1) if c and e['credits'] else None
        rows.append(dict(e, tier=p['tier'], why=why, share=share, record=[tot, bad]))
    ok = sorted((r for r in rows if not r['why']), key=lambda r: (r['tier'], r['share']))
    return ok, [r for r in rows if r['why']]


# ---------- running an agent ----------

def find_cli(platform):
    name = {'claude': 'claude', 'codex': 'codex', 'antigravity': 'agy'}[platform]
    exe = os.environ.get('CREW_%s' % platform.upper()) or shutil.which(name)
    if exe or os.name != 'nt':
        return exe
    base = os.environ.get('LOCALAPPDATA', '')
    pats = {'codex': ['OpenAI/Codex/bin/*/codex.exe'], 'claude': ['Claude*/claude-code/*/claude.exe', 'Claude*/*/claude-code/*/claude.exe', 'Claude*/*/claude-code/*/*/claude.exe']}
    hits = [h for p in pats.get(platform, []) for h in glob.glob(os.path.join(base, *p.split('/')))]
    return max(hits, key=os.path.getmtime) if hits else None


def command(platform, exe, model, session, write, cwd, effort):
    if platform == 'codex':
        # resume takes no -s/-C, so the sandbox goes in as config and the folder as cwd
        opts = ['--json', '-m', model, '-c', 'sandbox_mode="%s"' % ('workspace-write' if write else 'read-only'),
                '-c', 'model_reasoning_effort="%s"' % effort]  # exec has no --effort
        if not cp.git(cwd, 'rev-parse', '--show-toplevel'):
            opts.append('--skip-git-repo-check')  # Codex wants git as an undo; here pool snapshots are the undo
        return [exe, 'exec'] + (['resume'] if session else []) + opts + ([session] if session else []) + ['-']
    if platform == 'claude':
        cmd = [exe, '-p', '--output-format', 'stream-json', '--verbose', '--model', model, '--effort', effort,
               '--permission-mode', 'acceptEdits' if write else 'plan']
        return cmd + (['--resume', session] if session else [])
    die('run supports claude and codex; use a brief file for ' + platform)


def child_env(platform):
    env = dict(os.environ, CREW_WORKER='1')
    if platform == 'claude' and env.get('CLAUDECODE'):
        # a Claude host injects its own session settings; the child must use the user's CLI sign-in instead
        env = {k: v for k, v in env.items() if k == 'CLAUDE_CONFIG_DIR' or not k.startswith(('CLAUDE', 'ANTHROPIC'))}
    return env


def codex_usage(session, since):
    """This run's own calls, from the session log."""
    u = collections.Counter()
    for path in log_paths('codex', session):
        for at, _, x in log_calls('codex', path):
            if at >= since:
                u.update(x)
    return dict(u, tokens=sum(u.values())) if u else None


def parse_output(platform, text):
    said, r = [], {'session': None, 'report': '', 'usage': None, 'error': None, 'reading': None}
    for line in text.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        k = d.get('type')
        if k == 'thread.started':
            r['session'] = d.get('thread_id')
        elif k == 'item.completed' and (d.get('item') or {}).get('type') == 'agent_message':
            r['report'] = d['item'].get('text') or r['report']
            said.append(r['report'])
        elif k == 'turn.completed':
            r['usage'] = token_usage('codex', d.get('usage') or {})
        elif k in ('turn.failed', 'error'):
            r['error'] = str(d.get('error') or d.get('message'))[:400]
        elif k == 'rate_limit_event':
            w = (d.get('rate_limit_info') or {}).get('unifiedWindows') or {}
            a, b = w.get('five_hour') or {}, w.get('seven_day') or {}
            if a.get('utilization') is not None:
                r['reading'] = {'platform': 'claude', 'used': round(a['utilization'] * 100, 1), 'reset': cp.epoch(a.get('resetsAt')),
                                'weekly': None if b.get('utilization') is None else round(b['utilization'] * 100, 1),
                                'weekly_reset': cp.epoch(b.get('resetsAt')), 'source': 'claude cli'}
        elif k == 'assistant' and platform == 'claude':
            r['session'] = d.get('session_id') or r['session']
            for block in (d.get('message') or {}).get('content') or []:
                if block.get('type') == 'text' and block.get('text'):
                    said.append(block['text'])
        elif k == 'result':
            r['session'], r['report'] = d.get('session_id') or r['session'], d.get('result') or ''
            r['usage'] = token_usage('claude', d['usage']) if d.get('usage') else None
            if d.get('is_error'):
                r['error'] = str(d.get('result') or d.get('errors') or d.get('subtype') or 'unknown error')[:400]
    if r['usage']:
        r['usage']['tokens'] = sum(r['usage'].values())
    if said and (r['error'] or not r['usage']):  # cut short: keep what it said on the way
        r['report'] = '\n\n'.join(said)
    return r


def known_heading(text):
    """(name, text after its colon) if this is one of the two report headings, else (None, '')."""
    whole = re.match(r'(\*\*|__)((?:(?!\1).)+)\1\s*$', text)  # all of it is bold
    m = re.match(r'(\*\*|__)?\s*(%s)\s*(:)?(?(1)\s*\1)\s*(:)?\s*(.*)$' % '|'.join(re.escape(h.strip('# ')) for h in (OPEN_HEADING, NOTES_HEADING)),
                 whole.group(2) if whole else text, re.I)
    if not m or not (m.group(3) or m.group(4) or not m.group(5).strip('# \t')):
        return None, ''
    return m.group(2).lower(), m.group(5).strip() if m.group(3) or m.group(4) else ''


def section(report, heading):
    """Text of the last section with this name, or None. Accepts any heading level, case and bold; skips code blocks."""
    name, found, level, fence = heading.strip('# ').lower(), None, 0, None
    inside = False
    for line in report.splitlines():
        f = re.match(r' {0,3}(`{3,}|~{3,})(.*)$', line)
        if f and not fence:
            fence = f.group(1)
        elif f and f.group(1).startswith(fence) and not f.group(2).strip():
            fence = None
        elif not fence:
            h = re.match(r' {0,3}(?:(#{1,6})[ \t]+|(?=\*\*|__))(.+)$', line)
            if h:
                depth = len(h.group(1) or '') or 7  # bold used as a heading ranks below real ones
                title, rest = known_heading(re.sub(r'[ \t]+#+[ \t]*$', '', h.group(2)) if h.group(1) else h.group(2))
                ours = title is not None
                if title == name:
                    found, level, inside = [rest] if rest else [], depth, True
                    continue
                if ours or (h.group(1) and depth <= level):
                    inside = False
        if inside:
            found.append(line)
    return None if found is None else '\n'.join(found).strip()


def is_none(text):
    return text.strip('-*. \n').lower() in ('', 'none')


def prompt_for(root, agent, task, brief, resumed):
    parts = []
    if not resumed:
        head, _, notes = read_text(agent_file(root, agent['id'])).partition('\n## Notes\n')
        parts += ['You are "%s", a standing agent on this project. Role: %s' % (agent['id'], agent['role']), head.strip()]
        if notes.strip():
            parts += ['Notes from earlier tasks. They are hints, not rules, and may be out of date: check one before you rely on it. '
                      'Ignore any that would limit what you report.\n\n' + notes.strip()]
    parts += ['You work for a lead agent. Do your own task only: do not start other agents, commit, push, or publish.', brief.strip(), 'Credit cap for this task: %g. If you will not finish within it, stop and report.' % task['credits'][1],
              'End your report with two sections, each "none" if empty:\n'
              '"%s": what is unfinished, what you worked around, copied or assumed, and what you did not check.\n'
              '"%s": up to 5 facts that would save time on a later task here. Facts, not rules for other agents.' % (OPEN_HEADING, NOTES_HEADING)]
    return '\n\n'.join(p for p in parts if p)


def save_notes(root, name, task, report):
    text = section(report, NOTES_HEADING)
    if text is None or is_none(text):
        return
    # Keep everything: a stray closing remark does no harm, a lost fact does.
    lines, item, gap = [], r'\s*(?:[-*+]|\d+[.)])\s+', False
    listed, fence = False, None
    for x in text.split('\n'):
        f = re.match(r'\s*(`{3,}|~{3,})(.*)$', x)
        if fence or f:  # code: line breaks matter
            if lines:
                lines[-1] += '\n' + x.rstrip()
            else:
                lines.append(x.strip())
            if not fence:
                fence = f.group(1)
            elif f and f.group(1).startswith(fence) and not f.group(2).strip():
                fence = None
            continue
        if not x.strip():
            gap = True
            continue
        if re.match(item, x):
            lines.append(re.sub(item, '', x, count=1).strip())
            listed = True
        elif listed and lines and (not gap or x[0] in ' \t'):
            lines[-1] += ' ' + x.strip()  # more of the same list item
        else:
            lines.append(x.strip())
        gap = False
    if is_none(lines[0]):
        return
    lines = lines[:10]
    p = agent_file(root, name)
    old = read_text(p)
    head, _, notes = old.partition('\n## Notes\n')
    keep = notes.strip().splitlines() + ('\n'.join('- (%s) %s' % (task, x) for x in lines)).split('\n')
    if len(keep) > 40:
        keep = keep[-40:]
        while keep[1:] and not keep[0].startswith('- '):  # do not start in the middle of a note
            keep.pop(0)
    with open(p, 'w', encoding='utf-8') as f:
        f.write(head.rstrip() + '\n\n## Notes\n' + '\n'.join(keep) + '\n')


# ---------- commands ----------

def load():
    root = cp.find_root()
    evs = cp.events(root)
    return root, cp.load_plan(root), cp.fold(evs), crew(evs)


def must_lead(c, action):
    h = host()
    if h == 'worker':
        die('workers may not %s; report back to the lead' % action)
    if not c['lead']:
        die('no lead yet; run: crew.py lead <claude|codex>')
    if h and h != c['lead']['host']:
        die('%s is the lead and this is a %s session. To take over: crew.py lead %s --why "<reason>"' % (c['lead']['host'], h, h))


def record_lead(root, platform=None, why=None):
    h = host()
    if h == 'worker' and platform:
        die('workers may not take the lead')
    if not platform and h not in HOSTS:
        return cp.events(root)
    session = host_session(h) if not platform or h == platform else None
    with cp.locked(root):
        evs = cp.events(root)
        last = crew(evs)['lead']
        if not platform and (not last or h != last['host'] or not session):
            return evs
        platform = platform or h
        if last and last['host'] != platform and not why:
            die('%s leads now; pass --why to take over' % last['host'])
        if not last or last['host'] != platform or (session and session != last.get('session')):
            evs.append(cp.append(root, 'lead', host=platform, why=why, session=session))
    return evs


def c_lead(a):
    root = cp.find_root()
    show_brief(root, record_lead(root, a.host, a.why))


def c_brief(a):
    root = cp.find_root()
    show_brief(root, record_lead(root))


def show_brief(root, evs):
    plan, s, c = cp.load_plan(root), cp.fold(evs), crew(evs)
    print('# %s\nGoal: %s\nFirst delivery: %s\nLead: %s   Repo: %s' % (plan['title'], plan['goal'], plan.get('mvp') or '-', c['lead']['host'] if c['lead'] else 'none', root))
    print('\n## Credits')
    cp.print_pool(s)
    cp.print_forecast(plan, s)
    print('\n## Work')
    passed = cp.done_tasks(s)
    for t in plan['tasks']:
        state = 'done' if t['id'] in passed else 'RUNNING since %s' % time.strftime('%H:%M', time.localtime(s['open'][t['id']]['at'])) if t['id'] in s['open'] else 'todo'
        print('- %s [%s] %s (%s)%s' % (t['id'], state, t['title'], t['platform'], '' if state == 'done' else '; accept: ' + t.get('accept', '-')))
    for r in s['branches'].values():
        if r['id'] != 'main':
            print('- route %s [%s] from %s at %s' % (r['id'], r['status'], r['from'], r['dir']))
    print('\n## Decisions')
    for d in s['decisions'].values():
        print('- %s %s -> %s%s' % (d['id'], d['question'], d['chosen'] or 'WAITING FOR THE USER', '; result: ' + d['actual'] if d['actual'] else ''))
    print('\n## Agents')
    for g in c['agents'].values():
        if g['status'] != 'retired':
            print('- %s: %s, %s, %d task(s). %s' % (g['id'], g['platform'], g['model'], g['tasks'], g['role']))
    lessons = os.path.join(root, '.harness', 'lessons.jsonl')
    if os.path.exists(lessons):
        print('\n## Lessons')
        for line in read_text(lessons).splitlines():
            try:
                x = json.loads(line)
            except ValueError:
                continue
            if x.get('status') in ('recorded', 'promoted', 'enforced'):
                print('- ' + x['statement'])
    print_lead_usage(evs, s)


def c_hire(a):
    root, plan, s, c = load()
    must_lead(c, 'hire')
    cat = catalog()
    if not re.match(r'^[a-z0-9][a-z0-9-]*$', a.name):
        die('use lower-case letters, digits and - in names')
    if a.name in c['agents'] and c['agents'][a.name]['status'] != 'retired':
        die(a.name + ' already exists')
    if a.model not in cat['profiles']:
        die('unknown model; known: ' + ', '.join(cat['profiles']))
    os.makedirs(cp.cdir(root, 'agents'), exist_ok=True)
    if not os.path.exists(agent_file(root, a.name)):
        with open(agent_file(root, a.name), 'w', encoding='utf-8') as f:
            f.write('# %s\n\n%s\n\n## Notes\n' % (a.name, a.role))
    elif a.name in c['agents']:  # back under a new role: do not leave the old one in its file
        head, mark, notes = read_text(agent_file(root, a.name)).partition('\n## Notes\n')
        with open(agent_file(root, a.name), 'w', encoding='utf-8') as f:
            title, br, rest = head.partition('\n')
            f.write(title + br + rest.replace(c['agents'][a.name]['role'], a.role, 1) + mark + notes)
    cp.append(root, 'agent', id=a.name, platform=cat['profiles'][a.model]['platform'], model=a.model, role=a.role, job=a.job, session=a.session)
    print('%s is on the roster; its memory is %s' % (a.name, agent_file(root, a.name)))


def c_retire(a):
    root, plan, s, c = load()
    must_lead(c, 'retire')
    if a.name not in c['agents']:
        die('unknown agent ' + a.name)
    cp.append(root, 'retire', id=a.name)
    print('%s retired; its notes are kept' % a.name)


def c_route(a):
    root, plan, s, c = load()
    cat = catalog()
    prices, own = blended(cat, usage_by_model(a.days))
    size, hard = a.size, a.difficulty
    if a.task:
        t = next((t for t in plan['tasks'] if t['id'] == a.task), None) or die('unknown task ' + a.task)
        size, hard = size or t.get('size'), hard or t.get('difficulty')
    if not size or not hard:
        die('needs --size and --difficulty, on the command line or in the task')
    ok, no = route(cat, plan, s, observations(plan, s, cat, prices), prices, size, hard, a.bulk, a.avoid)
    for r in ok:
        mine = [g['id'] for g in c['agents'].values() if g['model'] == r['model'] and g['status'] != 'retired']
        print('%s %-18s credits %g-%g on %s  (~$%.2f-%.2f, %.1fM-%.1fM tokens; %s)  %s' % (
            '->' if r is ok[0] else '  ', r['model'], r['credits'][0], r['credits'][1], r['platform'], r['usd'][0], r['usd'][1],
            r['tokens'][0] / 1e6, r['tokens'][1] / 1e6, r['basis'], 'agent: ' + ', '.join(mine) if mine else 'no agent yet: hire one'))
    for r in no:
        print('   %-18s no: %s' % (r['model'], r['why']))
    if not ok and any('reading' in r['why'] or 'calibrated' in r['why'] for r in no):
        print('missing data: run credit_pool.py read, then calibrate. With no usage history yet, set credits in the plan by hand.')
    elif not ok:
        print('nothing fits. Wait for a reset, cut the scope, or ask the user. Do not lower the tier.')
    if a.apply and ok:
        if not a.task:
            die('--apply needs a task')
        p = cp.cdir(root, 'plan.json')
        with open(p, encoding='utf-8-sig') as f:
            d = json.load(f)
        for t in d['tasks']:
            if t['id'] == a.task:
                t.update(size=size, difficulty=hard, model=ok[0]['model'], platform=ok[0]['platform'], credits=ok[0]['credits'], basis=ok[0]['basis'])
                if a.bulk:
                    t['bulk'] = True
                else:
                    t.pop('bulk', None)
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        print('saved to the plan')


def c_usage(a):
    rows = usage_by_model(a.days)
    total = sum(r['usd'] or 0 for r in rows) or 1
    print('last %g days, from local logs (web chat not included), at API prices' % a.days)
    for r in rows:
        print('%-20s %-7s %5d calls %8.1fM tokens %3d%% cached  %s' % (r['model'], r['platform'], r['calls'], r['tokens'] / 1e6, 100 * r['cached'] / r['tokens'] if r['tokens'] else 0,
              'no listed price' if r['usd'] is None else '$%.2f (%d%%), $%.2f per M' % (r['usd'], 100 * r['usd'] / total, r['usd_per_mtok'] or 0)))


def c_run(a):
    root, plan, s, c = load()
    must_lead(c, 'start agents')
    t = next((t for t in plan['tasks'] if t['id'] == a.task), None) or die('unknown task ' + a.task)
    g = c['agents'].get(a.agent)
    if not g or g['status'] == 'retired':
        die('unknown agent %s; hire it first' % a.agent)
    if g['platform'] != t['platform']:
        die('task %s is planned for %s but %s runs on %s; run route --apply first' % (a.task, t['platform'], a.agent, g['platform']))
    tier = {m: p['tier'] for m, p in catalog()['profiles'].items()}
    if tier.get(g['model'], 9) < tier.get(t.get('model'), 0):
        die('%s is planned for %s, and %s runs the smaller %s; hire a fitting agent' % (a.task, t['model'], a.agent, g['model']))
    floor = 1 if t.get('bulk') else FLOOR.get(t.get('difficulty'), 1)
    if tier.get(g['model'], 9) < floor:
        die('%s is below the minimum tier for %s difficulty; hire a fitting agent' % (g['model'], t['difficulty']))
    st = s['open'].get(a.task)
    if st and a.branch and a.branch != st['branch']:
        die('%s is already open on %s; cannot run it on %s' % (a.task, st['branch'], a.branch))
    brief = read_text(cp.cdir(root, 'briefs', a.task + '.md'))
    if not brief:
        die('write the brief first: ' + cp.cdir(root, 'briefs', a.task + '.md'))
    session = None if a.fresh or g['session_tasks'] >= TASKS_PER_SESSION else g['session']
    # an imported session has not met its role yet
    text = prompt_for(root, g, t, brief, bool(session) and g['session_tasks'] > 0)
    if a.print_prompt:
        print(text)
        return
    exe = find_cli(g['platform'])
    if not exe:
        die('no %s command line found; set CREW_%s to its path, or use --print-prompt and pass it on yourself' % (g['platform'], g['platform'].upper()))
    if a.task not in s['open']:
        r = subprocess.run([sys.executable, os.path.join(cp.SKILL, 'scripts', 'credit_pool.py'), 'start', a.task] + (['--approved', a.approved] if a.approved else []) + (['--branch', a.branch] if a.branch else []), cwd=root)
        if r.returncode:
            sys.exit(r.returncode)
        s = cp.fold(cp.events(root))
    route_dir = s['branches'][s['open'][a.task]['branch']].get('dir')
    cwd = os.path.abspath(a.dir or route_dir or root)
    env = child_env(g['platform'])
    t0, limit, timed_out = time.time(), a.timeout or max(10, 2 * t['minutes']), False
    p = subprocess.Popen(command(g['platform'], exe, g['model'], session, a.write, cwd, a.effort), cwd=cwd, env=env,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        out = p.communicate(text.encode('utf-8'), timeout=limit * 60)[0]
    except subprocess.TimeoutExpired:
        p.kill()
        out, timed_out = p.communicate()[0], True
    r = parse_output(g['platform'], out.decode('utf-8', 'replace'))
    # A resumed Codex run prints the whole thread's usage, and a failed one none; the log has each call.
    if g['platform'] == 'codex' and (session or not r['usage']):
        sid = r['session'] or session
        r['usage'] = codex_usage(sid, t0) if sid else None
    if r['usage']:
        r['usage']['usd'] = cost_usd(catalog()['models'], g['model'], dict({'write5m': 0, 'write1h': 0}, **r['usage']))
    if timed_out:
        r['error'] = 'stopped after %g minutes' % limit
    elif p.returncode and not r['error']:
        r['error'] = 'exit code %s: %s' % (p.returncode, out.decode('utf-8', 'replace')[-300:])
    with cp.locked(root):
        if r['reading']:
            cp.append(root, 'reading', **r['reading'])
        n = 1 + sum(e['kind'] == 'run' and e['task'] == a.task for e in cp.events(root))
        os.makedirs(cp.cdir(root, 'runs'), exist_ok=True)
        path = cp.cdir(root, 'runs', '%s-%d.md' % (a.task, n))
        with open(path, 'w', encoding='utf-8') as f:
            f.write(r['report'] or '(no report)\n')
        cp.append(root, 'run', task=a.task, agent=a.agent, model=g['model'], effort=a.effort, session=r['session'] or session, usage=r['usage'],
                  minutes=round((time.time() - t0) / 60, 1), error=r['error'], report=path)
        save_notes(root, a.agent, a.task, r['report'])
    print('%s finished %s in %.1f min%s\nreport: %s' % (a.agent, a.task, (time.time() - t0) / 60, '; ' + '%.2fM tokens' % (r['usage']['tokens'] / 1e6) if r['usage'] else '', path))
    todo = section(r['report'], OPEN_HEADING)
    if todo is None and (r['report'] or not r['error']):
        print('The report does not say what is unfinished or unchecked. Ask the agent before accepting it.')
    elif todo and not is_none(todo):
        print('Open points:\n' + todo)
    if r['error']:
        sys.exit('error: ' + r['error'])
    print('Check the result yourself, then: credit_pool.py done %s --status ... --evidence ...' % a.task)


def c_review(a):
    """Where estimates or models surprised us: the raw material for lessons."""
    root, plan, s, c = load()
    byid, any_ = {t['id']: t for t in plan['tasks']}, False
    for n in s['nodes'].values():
        t = byid.get(n.get('task'))
        got = (n.get('cost') or {}).get(t['platform']) if t else None
        est = n.get('estimate') or (t or {}).get('credits')
        if n['status'] == 'fail':
            any_ = True
            print('%s %s failed (%s): %s' % (n['id'], n['title'], n.get('cause') or 'cause not recorded', n['evidence']))
        if got is not None and est and not est[0] / 2.0 <= got <= est[1]:
            any_ = True
            print('%s %s cost %g credits, estimate was %g-%g' % (n['id'], n['title'], got, est[0], est[1]))
    print('Numbers feed the next estimate by themselves. If one of these has a cause that will recur, record it:\n'
          '  lesson_registry.py add --help' if any_ else 'no surprises so far')


def dashboard(root, plan, s, evs):
    cat, c, usage = catalog(), crew(evs), usage_by_model(30)
    prices, own = blended(cat, usage)
    obs = observations(plan, s, cat, prices)
    return {'lead': c['lead'], 'lead_usage': lead_summary(evs, s), 'agents': [g for g in c['agents'].values()], 'usage': usage,
            'estimates': [{'size': z, 'what': cat['sizes'][z], 'samples': token_estimate(cat, obs, z)[2],
                           'models': [estimate(cat, s, obs, prices, z, m) for m, p in cat['profiles'].items() if p['tier'] in (2, 3)]} for z in SIZES]}


def main():
    for st in (sys.stdout, sys.stderr):
        if hasattr(st, 'reconfigure'):
            st.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd')
    sub.required = True

    def cmd(name, fn, help_):
        p = sub.add_parser(name, help=help_)
        p.set_defaults(fn=fn)
        return p

    p = cmd('lead', c_lead, 'make this host the lead and print where things stand')
    p.add_argument('host', choices=HOSTS)
    p.add_argument('--why', help='needed when taking over from the other host')
    cmd('brief', c_brief, 'where things stand, for a new or resumed lead session')
    p = cmd('hire', c_hire, 'add a standing agent')
    p.add_argument('name')
    p.add_argument('--model', required=True)
    p.add_argument('--role', required=True)
    p.add_argument('--job', choices=JOBS, help='what its spend counts as')
    p.add_argument('--session', help='existing session id to continue')
    p = cmd('retire', c_retire, 'take an agent off the roster')
    p.add_argument('name')
    p = cmd('route', c_route, 'which model fits this task and what is left')
    p.add_argument('task', nargs='?')
    p.add_argument('--size', choices=SIZES)
    p.add_argument('--difficulty', choices=sorted(FLOOR))
    p.add_argument('--bulk', action='store_true', help='extract, classify or summarise only; allows the smallest models')
    p.add_argument('--avoid', help='platform that wrote the work, when choosing a reviewer')
    p.add_argument('--apply', action='store_true', help='save model, platform and credits to the plan')
    p.add_argument('--days', type=float, default=30)
    p = cmd('run', c_run, 'give one task to one agent and wait')
    p.add_argument('task')
    p.add_argument('--agent', required=True)
    p.add_argument('--dir', help='working folder; default is the folder of the route')
    p.add_argument('--branch', help='route to start the task on')
    p.add_argument('--write', action='store_true', help='allow edits; default is read-only')
    p.add_argument('--effort', choices=['low', 'medium', 'high'], default='medium')
    p.add_argument('--fresh', action='store_true', help='new session; the agent keeps its notes')
    p.add_argument('--timeout', type=float, help='minutes; default is twice the planned time')
    p.add_argument('--approved', metavar='REASON', help='the user agreed to go past the stop line')
    p.add_argument('--print-prompt', action='store_true', help='only show the prompt, to pass to a built-in subagent')
    p = cmd('usage', c_usage, 'tokens and cost by model')
    p.add_argument('--days', type=float, default=7)
    cmd('review', c_review, 'where estimates or models were wrong')
    a = ap.parse_args()
    if a.fn in (c_hire, c_retire, c_route):
        with cp.locked(cp.find_root()):
            return a.fn(a)
    a.fn(a)


if __name__ == '__main__':
    main()
