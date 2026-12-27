#!/usr/bin/env python3
"""Cross-platform credit pool: quota readings, budget tiers, route nodes, decisions.

1 credit = 1% of one platform's 5-hour window. Policy: references/credit-pool.md.
State is local and git-ignored: <repo>/.harness/pool/{plan.json, ledger.jsonl}.
This records spend; it never launches agents or drives an engine budget (AP-COORD-7).
Python 3.7+, standard library only.
"""
import argparse
import collections
import fnmatch
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WINDOW = 5 * 3600
RESERVE = 0.15
SAME_WINDOW = 1800  # reset times jitter by seconds; real windows are hours apart
SKIP_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', 'dist', 'build', '.next'}
SKIP_FILES = ['.env', '.env.*', '*.pem', '*.key', '*credentials*', 'id_rsa*', 'id_ed25519*', '.npmrc', '.netrc', '.pypirc', '*.p12', '*.pfx', '*.env', '.envrc', 'secrets.*']
MAX_SNAPSHOT = 200 * 1024 * 1024
STATUSES = ['pass', 'partial', 'fail']


# ---------- basics ----------

def die(msg):
    sys.exit('error: ' + msg)


def epoch(v):
    """Accept epoch seconds or ISO 8601 (Z allowed). Empty -> None."""
    if v is None or v == '':
        return None
    try:
        return float(v)
    except ValueError:
        pass
    s = v.strip().replace('Z', '+00:00')
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        die('cannot read time %r; use ISO 8601' % v)
    return (d if d.tzinfo else d.astimezone()).timestamp()


def find_root(start=None):
    d = os.path.abspath(start or os.getcwd())
    while True:
        c = os.path.join(d, '.harness', 'pool')
        link = os.path.join(c, 'link')
        if os.path.isfile(link):  # a forked route points back to the shared ledger
            with open(link, encoding='utf-8') as f:
                shared = f.read().strip()
            if not os.path.isfile(cdir(shared, 'plan.json')):
                die('this route belongs to a pool at %s, which is not there' % shared)
            return shared
        if os.path.isfile(os.path.join(c, 'plan.json')):
            return d
        up = os.path.dirname(d)
        if up == d:
            die('no .harness/pool here; run init first')
        d = up


def cdir(root, *p):
    return os.path.join(root, '.harness', 'pool', *p)


def load_plan(root):
    with open(cdir(root, 'plan.json'), encoding='utf-8-sig') as f:
        plan = json.load(f)
    seen = set()
    for t in plan.get('tasks', []):
        for k in ('id', 'title', 'platform', 'credits', 'minutes'):
            if k not in t:
                die('task %s lacks "%s"' % (t.get('id', '?'), k))
        if not re.match(r'^[\w-]+$', str(t['id'])):  # ids become file names
            die('task id %r: use letters, digits, - and _ only' % t['id'])
        if t['id'] in seen:
            die('duplicate task id ' + t['id'])
        if not all(isinstance(x, (int, float)) and x >= 0 for x in list(t['credits']) + [t['minutes']]):
            die('task %s: credits and minutes must be numbers' % t['id'])
        if len(t['credits']) != 2 or t['credits'][0] > t['credits'][1]:
            die('task %s: credits must be [P50, P80]' % t['id'])
        for n in t.get('needs', []):
            if n not in seen:
                die('task %s needs %s, which must appear earlier in the list' % (t['id'], n))
        seen.add(t['id'])
    return plan


def events(root):
    p = cdir(root, 'ledger.jsonl')
    out = []
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            for n, line in enumerate(f, 1):
                if line.strip():
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        print('warning: ledger line %d is not valid JSON, skipped' % n, file=sys.stderr)
    return out


_lock_depth = 0


@contextmanager
def locked(root):
    """One writer at a time, across processes. Commands read the ledger, then add to it."""
    global _lock_depth
    if _lock_depth:
        yield
        return
    from dispatch_ledger import _open_claims_for_update
    with _open_claims_for_update(Path(cdir(root, 'lock'))):
        _lock_depth += 1
        try:
            yield
        finally:
            _lock_depth -= 1


def append(root, kind, **kw):
    e = {'kind': kind, 'at': kw.pop('at', None) or time.time()}
    e.update(kw)
    with locked(root), open(cdir(root, 'ledger.jsonl'), 'a', encoding='utf-8') as f:
        f.write(json.dumps(e, ensure_ascii=False) + '\n')
    return e


def fold(evs):
    s = {'readings': collections.defaultdict(list), 'calibration': {}, 'nodes': collections.OrderedDict(),
         'branches': collections.OrderedDict(main={'id': 'main', 'title': 'Main route', 'from': None, 'status': 'active', 'dir': None}),
         'open': collections.OrderedDict(), 'decisions': collections.OrderedDict()}
    for e in evs:
        k = e['kind']
        if k == 'reading':
            s['readings'][e['platform']].append(e)
        elif k == 'calibration':
            s['calibration'][e['platform']] = e
        elif k == 'start':
            s['open'][e['task']] = e
        elif k == 'node':
            s['open'].pop(e.get('task'), None)
            s['nodes'][e['id']] = e
        elif k == 'branch':
            s['branches'][e['id']] = dict(e, status='active')
        elif k == 'adopt':
            for b in s['branches'].values():
                b['status'] = 'adopted' if b['id'] == e['branch'] else 'parked'
        elif k == 'decision':
            s['decisions'][e['id']] = dict(e, actual=None)
        elif k == 'choice' and e['id'] in s['decisions']:
            s['decisions'][e['id']].update(chosen=e['chosen'], by=e['by'])
        elif k == 'outcome' and e['id'] in s['decisions']:
            s['decisions'][e['id']].update(actual=e['actual'], verdict=e['verdict'], closed=e['at'])
    return s


def head(s, branch):
    ns = [n['id'] for n in s['nodes'].values() if n['branch'] == branch]
    return ns[-1] if ns else s['branches'][branch].get('from')


def adopted(s):
    return next((b['id'] for b in s['branches'].values() if b['status'] == 'adopted'), None)


def adopted_nodes(s):
    branch = adopted(s)
    if not branch:
        return s['nodes'].values()
    keep, at = [], head(s, branch)
    while at in s['nodes']:
        keep.append(s['nodes'][at])
        at = s['nodes'][at].get('parent')
    return reversed(keep)


def done_tasks(s):
    """Tasks passed on the adopted route and the nodes it grew from; on any route while none is adopted."""
    return {n['task'] for n in adopted_nodes(s) if n['status'] == 'pass' and n.get('task')}


# ---------- reading quotas ----------

def codex_logs(name='*.jsonl'):
    """Codex session logs, under CODEX_HOME when that is set."""
    home = os.environ.get('CODEX_HOME') or os.path.expanduser('~/.codex')
    return glob.glob(os.path.join(glob.escape(home), 'sessions', '**', name), recursive=True)


def codex_reading():
    """Latest rate_limits with a real 5-hour window from local Codex logs."""
    best = None
    files = codex_logs()
    for f in sorted(files, key=os.path.getmtime, reverse=True)[:12]:
        with open(f, encoding='utf-8', errors='replace') as fh:
            for line in fh:
                if '"rate_limits"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                rl = (d.get('payload') or {}).get('rate_limits') or {}
                a, b = rl.get('primary') or {}, rl.get('secondary') or {}
                if a.get('window_minutes') != 300 or a.get('used_percent') is None:
                    continue
                t = epoch(d['timestamp'])
                if best is None or t > best['at']:
                    best = {'platform': 'codex', 'at': t, 'used': a['used_percent'], 'reset': a.get('resets_at'),
                            'weekly': b.get('used_percent'), 'weekly_reset': b.get('resets_at'),
                            'plan': rl.get('plan_type'), 'source': 'codex session log'}
    return best


def parse_agy(raw, now=None):
    """Pick the Gemini 5-hour and weekly buckets out of `agy -p /usage --output-format json`."""
    try:
        d = json.loads(raw)
        buckets = {b.get('id'): b for g in d['command']['data']['groups'] for b in g['buckets']}
        five, week = buckets.get('gemini-5h'), buckets.get('gemini-weekly') or {}
        if not five or five.get('remaining_fraction') is None:
            return None
        pct = lambda b: None if b.get('remaining_fraction') is None else round((1 - b['remaining_fraction']) * 100, 1)
        return {'platform': 'antigravity', 'at': now or time.time(), 'used': pct(five), 'reset': epoch(five.get('reset_time')),
                'weekly': pct(week), 'weekly_reset': epoch(week.get('reset_time')), 'source': 'agy /usage'}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def agy_reading():
    exe = shutil.which('agy')
    if not exe:
        return None
    try:
        p = subprocess.run([exe, '-p', '/usage', '--output-format', 'json'], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40)
    except (OSError, subprocess.SubprocessError) as e:
        print('antigravity: could not read usage (%s)' % e)
        return None
    r = parse_agy(p.stdout.decode('utf-8', 'replace'))
    if not r:
        print('antigravity: no 5-hour bucket in the answer; enter it with --set antigravity=5h%,weekly%,reset')
    return r


def manual(platform, spec):
    p = [x.strip() for x in spec.split(',')] + [''] * 4
    try:
        used = float(p[0])
        weekly = float(p[1]) if p[1] else None
    except ValueError:
        die('expected 5h%%,weekly%%,5h_reset,weekly_reset but got %r' % spec)
    if not 0 <= used <= 100 or (weekly is not None and not 0 <= weekly <= 100):
        die('percentages must be between 0 and 100')
    return {'platform': platform, 'used': used, 'weekly': weekly, 'reset': epoch(p[2]),
            'weekly_reset': epoch(p[3]), 'source': 'entered'}


def take_readings(root, a):
    got = []
    r = codex_reading()
    if r:
        old = fold(events(root))['readings'].get('codex')
        if not old or old[-1]['at'] < r['at']:
            got.append(r)
    r = agy_reading()
    if r:
        got.append(r)
    if getattr(a, 'claude', None):
        got.append(manual('claude', a.claude))
    for x in getattr(a, 'set', None) or []:
        if '=' not in x:
            die('--set needs platform=5h%,weekly%,reset')
        got.append(manual(*x.split('=', 1)))
    for g in got:
        append(root, 'reading', **g)
    return got


def current(s, platform, now=None):
    """What is spendable now, after applying resets that passed since the last reading."""
    now = now or time.time()
    rs = s['readings'].get(platform)
    if not rs:
        return None
    r = rs[-1]
    used, weekly, reset = r['used'], r.get('weekly'), r.get('reset')
    assumed = False
    if reset and now >= reset:
        used, reset, assumed = 0, None, True
    if weekly is not None and r.get('weekly_reset') and now >= r['weekly_reset']:
        weekly, assumed = 0, True
    ratio = (s['calibration'].get(platform) or {}).get('weekly_per_credit')
    left = 100 - used
    wk_left = (100 - weekly) / ratio if ratio and weekly is not None else None
    if weekly is not None and weekly >= 100:
        wk_left = 0
    return {'platform': platform, 'plan': r.get('plan'), 'used': used, 'weekly': weekly, 'reset': reset,
            'weekly_reset': r.get('weekly_reset'), 'at': r['at'], 'assumed_reset': assumed, 'source': r.get('source'),
            'available': max(0, min(left, wk_left) if wk_left is not None else left),
            'weekly_left_credits': wk_left}


def share_of(lo, hi, me, others):
    """My part of what was burned from lo to hi: even burn over time, split among the tasks then running."""
    spans = [me] + list(others)
    cuts = sorted({lo, hi} | {x for sp in spans for x in sp if lo < x < hi})
    mine = busy = 0.0
    for x, y in zip(cuts, cuts[1:]):
        on = [sp[0] <= x and y <= sp[1] for sp in spans]
        if any(on):
            busy += y - x
        if on[0]:
            mine += (y - x) / sum(on)
    return mine / busy if busy else 1.0


def spent_between(readings, t0, t1, others=()):
    """Credits burned between two times. Adds up rises, and restarts the count when the window resets.

    `others` are (start, end) of the other tasks on the same platform."""
    before = [r for r in readings if r['at'] <= t0]
    seq = before[-1:] + [r for r in readings if t0 < r['at'] <= t1]
    if len(seq) < 2:
        return None, False
    total, approx = 0.0, False
    for a, b in zip(seq, seq[1:]):
        crossed = a.get('reset') and (b['at'] >= a['reset'] or
                                      (b.get('reset') and abs(b['reset'] - a['reset']) > SAME_WINDOW))
        share = share_of(a['at'], b['at'], (t0, t1), others)
        if crossed:
            total += b['used'] * share
            approx = True  # whatever was burned just before the reset is not visible
        else:
            total += max(0, b['used'] - a['used']) * share
    return total, approx


def shown_cost(cost):
    return {p: round(c, 1) if c is not None else None for p, c in cost.items()}


# ---------- calibration ----------

def rates():
    with open(os.path.join(SKILL, 'references', 'model-rates.json'), encoding='utf-8') as f:
        return json.load(f)['models']


def calibrate_codex(R):
    ev = []
    for f in codex_logs():
        model = None
        with open(f, encoding='utf-8', errors='replace') as fh:
            for line in fh:
                if '"turn_context"' not in line and '"token_count"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                p = d.get('payload') or {}
                if d.get('type') == 'turn_context':
                    model = p.get('model')
                elif p.get('type') == 'token_count':
                    i, rl = p.get('info') or {}, p.get('rate_limits') or {}
                    ev.append((d['timestamp'], model, i.get('last_token_usage'), rl.get('primary') or {},
                               rl.get('secondary') or {}, json.dumps(i.get('total_token_usage'))))
    ev.sort(key=lambda e: e[0])
    wins, key, seen = collections.OrderedDict(), None, set()
    for t, m, u, a, b, tot in ev:
        if a.get('resets_at') and a.get('window_minutes') == 300:
            if key is None or abs(a['resets_at'] - key) > SAME_WINDOW:
                key = a['resets_at']
        if key is None or not u or (m, tot) in seen:  # resumed sessions repeat old counters
            continue
        seen.add((m, tot))
        w = wins.setdefault(key, {'usd': 0.0, 'unpriced': 0, 'calls': 0, 'p': [], 's': []})
        w['calls'] += 1
        if m in R:
            c = u.get('cached_input_tokens', 0)
            w['usd'] += ((u['input_tokens'] - c) * R[m][0] + c * R[m][1] + u['output_tokens'] * R[m][2]) / 1e6
        else:
            w['unpriced'] += 1
        if a.get('used_percent') is not None:
            w['p'].append(a['used_percent'])
        if b.get('used_percent') is not None:
            w['s'].append(b['used_percent'])
    good = [w for w in wins.values() if w['p'] and max(w['p']) - min(w['p']) >= 5]
    if not good:
        return None
    per = [w['usd'] / (max(w['p']) - min(w['p'])) for w in good]
    # Ignore weeks that reset mid-window: the weekly figure would fall instead of rise.
    wk = [((w['s'][-1] - w['s'][0]), max(w['p']) - min(w['p'])) for w in good if w['s'] and w['s'][-1] >= w['s'][0]]
    pts = sum(x[1] for x in wk)
    calls, unpriced = sum(w['calls'] for w in good), sum(w['unpriced'] for w in good)
    return {'platform': 'codex', 'usd_per_credit': [round(min(per), 3), round(max(per), 3)],
            'weekly_per_credit': round(sum(x[0] for x in wk) / pts, 3) if pts else None, 'samples': len(good),
            'note': '%d windows; %d of %d calls used a model with no listed price, so the value is a lower bound' % (len(good), unpriced, calls)}


def calibrate_claude(R, s):
    rs = [r for r in s['readings'].get('claude', []) if r.get('reset')]
    if not rs:
        return None
    r = rs[-1]
    if r['used'] < 2:
        return None
    t0, usd, calls = r['reset'] - WINDOW, 0.0, 0
    for f in glob.glob(os.path.expanduser('~/.claude/projects/**/*.jsonl'), recursive=True):
        msgs = {}
        with open(f, encoding='utf-8', errors='replace') as fh:
            for line in fh:
                if '"usage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                m = d.get('message') or {}
                if d.get('type') == 'assistant' and m.get('usage') and m.get('model') in R:
                    msgs[m.get('id')] = (epoch(d['timestamp']), m['model'], m['usage'])
        for t, model, u in msgs.values():
            if not t0 <= t <= r['at']:
                continue
            q, cw = R[model], u.get('cache_creation') or {}
            h1 = cw.get('ephemeral_1h_input_tokens', 0)
            m5 = u.get('cache_creation_input_tokens', 0) - h1
            usd += (u['input_tokens'] * q[0] + u.get('cache_read_input_tokens', 0) * q[1] + u['output_tokens'] * q[2]
                    + m5 * q[3] + h1 * q[4]) / 1e6
            calls += 1
    if not calls:
        return None
    same = [x for x in rs if abs(x['reset'] - r['reset']) < SAME_WINDOW and x.get('weekly') is not None]
    dp = same[-1]['used'] - same[0]['used'] if len(same) > 1 else 0
    dw = same[-1]['weekly'] - same[0]['weekly'] if len(same) > 1 else 0
    return {'platform': 'claude', 'usd_per_credit': [round(usd / (r['used'] + 1), 3), round(usd / (r['used'] - 1), 3)],
            'weekly_per_credit': round(dw / dp, 3) if dp >= 20 and dw >= 2 else None, 'samples': 1,
            'note': 'rough: 1 window at %g%% used (%d calls); web chat is not in local logs, so the value is a lower bound' % (r['used'], calls)}


# ---------- tiers ----------

def tiers(plan, s, hours, now=None):
    now = now or time.time()
    done = done_tasks(s)
    todo = [t for t in plan.get('tasks', []) if t['id'] not in done]
    out = []
    for h in hours:
        cap, ready_at, second = {}, {}, {}
        for p in {t['platform'] for t in todo}:
            c = current(s, p, now)
            if not c:
                cap[p] = None
                continue
            wait = (c['reset'] - now) / 60 if c['reset'] else None
            refresh = 0
            if wait is not None and wait < h * 60:
                refresh = 100 if c['weekly_left_credits'] is None else max(0, min(100, c['weekly_left_credits'] - c['available']))
            cap[p] = min(20 * h, c['available'] + refresh)
            ready_at[p], second[p] = c['available'], wait
        used, finish, lane = collections.Counter(), {i: 0 for i in done}, collections.Counter()
        inc, out_ = [], []
        for t in todo:
            p, need = t['platform'], t['credits'][1]
            why = None
            missing = [n for n in t.get('needs', []) if n not in finish]
            if missing:
                why = 'waits on ' + ', '.join(missing)
            elif cap[p] is None:
                why = p + ' has no quota reading'
            elif used[p] + need > cap[p] * (1 - RESERVE) + 1e-9:
                why = '%s credits short: needs %g, %g left' % (p, need, max(0, round(cap[p] * (1 - RESERVE) - used[p], 1)))
            else:
                begin = max([lane[p]] + [finish[n] for n in t.get('needs', [])])
                if used[p] + need > ready_at[p] and second[p]:  # must wait for the window to reset
                    begin = max(begin, second[p])
                if begin + t['minutes'] > h * 60:
                    why = 'out of time: earliest finish is minute %d' % (begin + t['minutes'])
            if why:
                out_.append({'id': t['id'], 'why': why})
                continue
            used[p] += need
            lane[p] = finish[t['id']] = begin + t['minutes']
            inc.append({'id': t['id'], 'from': round(begin), 'to': round(lane[p])})
        chosen = {x['id'] for x in inc} | done
        out.append({'hours': h, 'tasks': inc, 'left_out': out_, 'credits': dict(used),
                    'p50': dict(sum((collections.Counter({t['platform']: t['credits'][0]}) for t in todo if t['id'] in chosen), collections.Counter())),
                    'cap': {k: (None if v is None else round(v, 1)) for k, v in cap.items()},
                    'minutes': max([x['to'] for x in inc] or [0]),
                    'mvp': all(t['id'] in chosen for t in plan.get('tasks', []) if t.get('mvp'))})
    return out


def forecast(plan, s, now=None):
    """Can the credits free now finish the first delivery, given how estimates have held up so far?"""
    byid = {t['id']: t for t in plan.get('tasks', [])}
    done, spent, guess = done_tasks(s), collections.Counter(), {}
    for n in adopted_nodes(s):  # failed attempts count toward the task that finally passed
        t = byid.get(n.get('task'))
        c = (n.get('cost') or {}).get(t['platform']) if t else None
        if c is not None:
            spent[t['id']] += c
            guess.setdefault(t['id'], (n.get('estimate') or t['credits'])[0])
    ratios = [max(0.1, spent[i] / float(guess[i])) for i in spent if i in done and guess[i]]
    # one more vote for "the estimate was right", so a single odd task cannot swing the forecast
    ratio = math.exp(sum(map(math.log, ratios)) / (len(ratios) + 1))
    out = []
    todo = [t for t in byid.values() if t.get('mvp') and t['id'] not in done]
    for p in sorted({t['platform'] for t in todo}):
        c = current(s, p, now)
        mine = [t['credits'] for t in todo if t['platform'] == p]
        likely, high = sum(x[0] for x in mine) * ratio, sum(x[1] for x in mine) * max(1, ratio)
        have = c['available'] * (1 - RESERVE) if c else None
        state = 'unknown' if have is None else 'fits' if high <= have else 'tight' if likely <= have else 'short'
        out.append({'platform': p, 'likely': round(likely, 1), 'high': round(high, 1), 'state': state,
                    'have': None if have is None else round(have, 1), 'reset': c['reset'] if c else None})
    return {'ratio': round(ratio, 2), 'samples': len(ratios), 'platforms': out}


def print_forecast(plan, s):
    f = forecast(plan, s)
    for x in f['platforms']:
        when = '; more at ' + datetime.fromtimestamp(x['reset']).strftime('%H:%M') if x['state'] == 'short' and x['reset'] else ''
        print('first delivery on %-12s needs %g-%g credits, %s free after reserve: %s%s' % (
            x['platform'], x['likely'], x['high'], '?' if x['have'] is None else '%g' % x['have'], x['state'].upper(), when))
    if f['platforms']:
        print('  estimates scaled by %gx after %d finished task(s)' % (f['ratio'], f['samples']))


# ---------- snapshots ----------

def git(root, *args):
    if not shutil.which('git'):
        return None
    p = subprocess.run(['git', '-c', 'core.longpaths=true', '-C', root] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.stdout.decode('utf-8', 'replace').strip() if p.returncode == 0 else None


def long(p):
    """Windows refuses paths over 260 characters unless they carry this prefix."""
    p = os.path.abspath(p)
    return '\\\\?\\' + p if os.name == 'nt' and not p.startswith('\\\\') else p


def snapshot(src, root, nid):
    top = git(src, 'rev-parse', '--show-toplevel')
    if top and os.path.realpath(top) == os.path.realpath(src) and git(src, 'status', '--porcelain', '--', '.', ':!.harness/pool') == '':
        return {'type': 'git', 'ref': git(src, 'rev-parse', 'HEAD')}
    files, size, skipped = [], 0, []
    listed = git(src, 'ls-files', '-coz', '--exclude-standard') if top else None  # leaves out what git ignores
    tracked = set((git(src, 'ls-files', '-z') or '').split('\0')) if top else set()  # already in git, so no new leak
    src = long(src)
    if listed:
        walk = [(os.path.dirname(p), [], [os.path.basename(p)]) for p in (os.path.join(src, *x.split('/')) for x in listed.split('\0') if x)]
    else:
        walk = os.walk(src)
    for d, dirs, names in walk:
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not (x == 'pool' and os.path.basename(d) == '.harness')]
        skipped += [os.path.relpath(os.path.join(d, x), src) for x in dirs if os.path.islink(os.path.join(d, x))]  # walk does not enter these
        for n in names:
            p = os.path.join(d, n)
            name = os.path.relpath(p, src).replace(os.sep, '/')
            if os.path.islink(p) or (name not in tracked and any(fnmatch.fnmatch(n.lower(), g) for g in SKIP_FILES)):
                skipped.append(os.path.relpath(p, src))
                continue
            if not os.path.isfile(p):
                if os.path.isdir(p):  # git lists a submodule or nested repo as one entry
                    skipped.append(os.path.relpath(p, src))
                continue
            size += os.path.getsize(p)
            files.append(p)
    if size > MAX_SNAPSHOT:
        print('warning: project is over 200 MB; no snapshot taken. Commit to git to make this node restorable.')
        return None
    os.makedirs(cdir(root, 'snapshots'), exist_ok=True)
    rel = 'snapshots/%s.zip' % nid
    with zipfile.ZipFile(cdir(root, rel), 'w', zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.write(p, os.path.relpath(p, src))
    if skipped:
        print('not in snapshot (links, nested repos, or may hold secrets): ' + ', '.join(skipped[:8]))
    return {'type': 'zip', 'ref': rel, 'skipped': skipped}


# ---------- commands ----------

def c_init(a):
    root = os.path.abspath(a.dir)
    if os.path.exists(cdir(root, 'plan.json')):
        die('already initialised at ' + root)
    os.makedirs(cdir(root, 'briefs'), exist_ok=True)
    with open(cdir(root, '.gitignore'), 'w', encoding='utf-8') as f:
        f.write('*\n')  # quota readings are personal; keep them out of the repo
    plan = {'title': a.title, 'goal': a.goal, 'mvp': '', 'budget_hours': None, 'tasks': []}
    with open(cdir(root, 'plan.json'), 'w', encoding='utf-8') as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    print('created ' + cdir(root))


def c_read(a):
    root = find_root()
    take_readings(root, a)
    print_pool(fold(events(root)))


def c_calibrate(a):
    root = find_root()
    s, R = fold(events(root)), rates()
    for r, p in ((calibrate_claude(R, s), 'claude'), (calibrate_codex(R), 'codex')):
        if r:
            append(root, 'calibration', **r)
            lo, hi = r['usd_per_credit']
            print('%s: 1 credit ~ $%.2f-%.2f API-equivalent; full window ~ $%.0f-%.0f; weekly share per credit: %s (%s)'
                  % (p, lo, hi, lo * 100, hi * 100, r['weekly_per_credit'] or 'not yet measurable', r['note']))
        else:
            print(p + ': not enough data yet')


def c_tiers(a):
    root = find_root()
    plan, s = load_plan(root), fold(events(root))
    if not plan['tasks']:
        die('plan.json has no tasks yet')
    names = {t['id']: t['title'] for t in plan['tasks']}
    for t in tiers(plan, s, a.hours):
        print('\n%gh  MVP %s  ~%d min  P80 credits %s  cap %s' % (t['hours'], 'YES' if t['mvp'] else 'no', t['minutes'], t['credits'], t['cap']))
        for x in t['tasks']:
            print('  + %-4s %s  [%d-%d min]' % (x['id'], names[x['id']], x['from'], x['to']))
        for x in t['left_out']:
            print('  - %-4s %s  (%s)' % (x['id'], names[x['id']], x['why']))


def c_start(a):
    root = find_root()
    plan = load_plan(root)
    if a.task not in [t['id'] for t in plan['tasks']]:
        die('unknown task ' + a.task)
    s = fold(events(root))
    if a.task in s['open']:
        die(a.task + ' is already open')
    a.branch = a.branch or adopted(s) or 'main'
    if a.branch not in s['branches']:
        die('unknown branch ' + a.branch)
    take_readings(root, a)
    task = next(t for t in plan['tasks'] if t['id'] == a.task)
    c, need = current(fold(events(root)), task['platform']), task['credits'][1]
    why = None
    if not c:
        why = 'no %s quota reading' % task['platform']
    elif need > c['available'] * (1 - RESERVE) + 1e-9:
        why = '%s has %g credits free after the reserve and this task may need %g' % (
            task['platform'], round(c['available'] * (1 - RESERVE), 1), need)
    if why and not a.approved:
        die(why + '. Ask the user, then pass --approved "<what they said>", or choose another task or platform')
    append(root, 'start', task=a.task, branch=a.branch, approved=a.approved)
    print('started %s on %s' % (a.task, a.branch))


def c_done(a):
    root = find_root()
    plan = load_plan(root)
    s = fold(events(root))
    st = s['open'].get(a.task)
    if not st:
        die('%s was not started' % a.task)
    metrics = {}
    for m in a.metric or []:
        if '=' not in m:
            die('--metric needs name=value')
        k, v = m.split('=', 1)
        metrics[k] = v
    take_readings(root, a)
    s, now = fold(events(root)), time.time()
    task = next(t for t in plan['tasks'] if t['id'] == a.task)
    spans, began, ended = [], {}, []
    on = {t['id']: t['platform'] for t in plan['tasks']}
    reading_times = {p: sorted(r['at'] for r in rs) for p, rs in s['readings'].items()}
    evs = events(root)
    for e in evs:
        if e['kind'] == 'start':
            began[e['task']] = e['at']
        elif e['kind'] == 'node' and e['task'] in began:
            i = e['task']
            start = began.pop(i)
            ended.append((i, e['at']))
            # A settled task could only share credits through its last reading.
            times = reading_times.get(on.get(i), ())
            j = bisect_right(times, e['at'])
            if j and start <= times[j - 1]:
                spans.append((i, start, times[j - 1]))
    spans += [(i, x, now) for i, x in began.items() if (i, x) != (a.task, st['at'])]
    overlap = [i for i, y in ended if y > st['at']] + [i for i, x in began.items() if (i, x) != (a.task, st['at'])]
    shared = any(on.get(i) == task['platform'] for i in overlap)
    spans = [(x, y) for i, x, y in spans if on.get(i) == task['platform']]
    cost, approx = {}, False
    for p, rs in s['readings'].items():
        c, ap = spent_between(rs, st['at'], now, spans if p == task['platform'] else ())
        if p == task['platform'] or (c and not overlap):  # another platform's spend is ours only if nothing else ran
            cost[p] = c
            approx = approx or ap
    nid = 'n%d' % len(s['nodes'])
    snap = snapshot(os.path.abspath(a.dir) if a.dir else s['branches'][st['branch']].get('dir') or root, root, nid)
    runs = [e for e in evs if e['kind'] == 'run' and e['task'] == a.task and e['at'] >= st['at']]
    run, usage = runs[-1] if runs else {}, collections.Counter()
    for e in runs:  # retries are part of what the task cost
        usage.update({k: v for k, v in (e.get('usage') or {}).items() if v})
    append(root, 'node', at=now, id=nid, model=a.model or run.get('model') or task.get('model'), usage=dict(usage) or None, agent=run.get('agent'),
           size=task.get('size'), difficulty=task.get('difficulty'), estimate=task['credits'], cause=a.cause, parent=head(s, st['branch']), branch=st['branch'], task=a.task, title=a.title or task['title'],
           status=a.status, evidence=a.evidence, metrics=metrics, cost=cost, approx=approx or shared,
           minutes=round((now - st['at']) / 60, 1), snapshot=snap, by=a.by or task['platform'], checked_by=a.checked_by)
    print('%s %s %s cost %s%s' % (nid, a.task, a.status, shown_cost(cost), ' (approximate)' if approx or shared else ''))
    c = cost.get(task['platform'])
    if c is None:
        print('cost unknown: no %s reading on both sides of this task' % task['platform'])
    elif c > task['credits'][1]:
        print('over P80 (%g > %g): tell the user before continuing' % (round(c, 1), task['credits'][1]))
    evs = events(root)
    s = fold(evs)
    print_forecast(plan, s)
    return evs, s


def c_fork(a):
    root = find_root()
    s = fold(events(root))
    n = s['nodes'].get(a.node) or die('unknown node ' + a.node)
    if a.name in s['branches'] or not a.name.replace('-', '').replace('_', '').isalnum():
        die('branch name is taken or has characters other than letters, digits, - and _')
    snap = n.get('snapshot') or die(a.node + ' has no snapshot, so its files cannot be restored')
    dest = os.path.abspath(a.dir or root.rstrip('\\/') + '--' + a.name)
    if os.path.exists(dest):
        die('destination exists: ' + dest)
    if snap['type'] == 'git':
        if git(root, 'worktree', 'add', '-b', 'route/' + a.name, dest, snap['ref']) is None:
            die('git worktree add failed')
    else:
        os.makedirs(dest)
        with zipfile.ZipFile(cdir(root, snap['ref'])) as z:
            z.extractall(long(dest))
            for i in z.infolist():  # extractall drops the executable bit
                if os.name != 'nt' and i.external_attr >> 16:
                    os.chmod(os.path.join(dest, i.filename), i.external_attr >> 16 & 0o777)
    os.makedirs(cdir(dest), exist_ok=True)
    with open(cdir(dest, '.gitignore'), 'w', encoding='utf-8') as f:
        f.write('*\n')  # the link below holds a local path
    with open(cdir(dest, 'link'), 'w', encoding='utf-8') as f:
        f.write(root)
    append(root, 'branch', id=a.name, title=a.title or a.name, dir=dest, why=a.why, stop=a.stop, compare=a.compare, **{'from': a.node})
    print('new route %s from %s at %s (the original is untouched; secret files such as .env are not copied)' % (a.name, a.node, dest))
    if snap.get('skipped'):
        print('left out: ' + ', '.join(snap['skipped'][:20]))


def c_adopt(a):
    root = find_root()
    if a.branch not in fold(events(root))['branches']:
        die('unknown branch ' + a.branch)
    append(root, 'adopt', branch=a.branch, why=a.why)
    print('adopted %s; other routes are parked, nothing was deleted' % a.branch)


def c_decide(a):
    root = find_root()
    s = fold(events(root))
    if a.branch not in s['branches']:
        die('unknown branch ' + a.branch)
    did = 'd%d' % (len(s['decisions']) + 1)
    append(root, 'decision', id=did, node=a.node or head(s, a.branch), question=a.question, options=a.option,
           chosen=a.chosen, by=a.by, expect=a.expect)
    print(did + (' recorded' if a.chosen else ' is open, waiting for the user'))


def c_choose(a):
    root = find_root()
    d = fold(events(root))['decisions'].get(a.id) or die('unknown decision ' + a.id)
    if d['chosen']:
        die('%s was already decided: %s. Record a new decision instead' % (a.id, d['chosen']))
    if a.option not in d['options']:
        die('options are: ' + ' | '.join(d['options']))
    append(root, 'choice', id=a.id, chosen=a.option, by=a.by)
    print('%s decided: %s' % (a.id, a.option))


def c_outcome(a):
    root = find_root()
    if a.id not in fold(events(root))['decisions']:
        die('unknown decision ' + a.id)
    append(root, 'outcome', id=a.id, actual=a.actual, verdict=a.verdict)
    print('outcome recorded for ' + a.id)


def print_pool(s):
    if not s['readings']:
        print('no readings yet')
    for p in s['readings']:
        c = current(s, p)
        print('%-12s 5h used %3g%%  weekly %s  available %g credits  resets %s%s' % (
            p, c['used'], '?' if c['weekly'] is None else '%g%%' % c['weekly'], round(c['available'], 1),
            datetime.fromtimestamp(c['reset']).strftime('%m-%d %H:%M') if c['reset'] else 'on next use',
            '  (window has reset since the last reading)' if c['assumed_reset'] else ''))
        if c['weekly'] is not None and c['weekly'] >= 100:
            print('  weekly limit reached: nothing to spend until it resets')
        if c['reset'] and c['reset'] - time.time() < 3600 and c['available'] >= 20:
            print('  %g of these expire within the hour: use this platform first' % round(c['available'], 1))


def c_status(a):
    root = find_root()
    plan, s = load_plan(root), fold(events(root))
    print(plan['title'])
    print_pool(s)
    print_forecast(plan, s)
    for t in s['open'].values():
        print('running: %s on %s' % (t['task'], t['branch']))
    for n in s['nodes'].values():
        print('%s [%s] %s %s cost %s' % (n['id'], n['branch'], n['status'], n['title'], shown_cost(n['cost'])))
    for d in s['decisions'].values():
        if not d['chosen']:
            print('waiting for the user: %s %s' % (d['id'], d['question']))


def c_render(a):
    root = find_root()
    if a.out:
        d = os.path.dirname(os.path.abspath(a.out))
        while not os.path.isdir(d):
            d = os.path.dirname(d)
        if git(d, 'rev-parse', '--show-toplevel') and git(d, 'check-ignore', '-q', os.path.abspath(a.out)) is None:
            die('%s is not git-ignored, and this page holds personal quota data' % a.out)
    plan, s = load_plan(root), fold(events(root))
    now = time.time()
    data = {'now': now, 'plan': plan, 'root': root,
            'pool': [dict(current(s, p, now), cal=s['calibration'].get(p)) for p in s['readings']],
            'nodes': list(s['nodes'].values()), 'branches': list(s['branches'].values()),
            'open': list(s['open'].values()), 'decisions': list(s['decisions'].values()),
            'tiers': tiers(plan, s, a.hours, now) if plan['tasks'] else [], 'forecast': forecast(plan, s, now), 'reserve': RESERVE, 'done': sorted(done_tasks(s))}
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import crew
    data['crew'] = crew.dashboard(root, plan, s, events(root))
    import board  # same skill; owns the board store and the dashboard template
    r = Path(root)
    if board.paths(r)['items'].exists():
        page = board.dashboard_data(r)
    else:
        page = {'generated_at': board.utc_now(), 'source_reference': '.harness/pool',
                'store': {'items': '-', 'roadmap': '-', 'inbox': '-', 'dashboard': '-'},
                'counts': {'items': 0, 'active': 0, 'refined': 0, 'done': 0}, 'items': [],
                'roadmap': board.initial_roadmap(), 'docs': [], 'harness': board.collect_harness(r)}
    page['pool'] = data
    out = os.path.abspath(a.out) if a.out else cdir(root, 'dashboard.html')
    board.write_text_atomic(Path(out), board.fill_template(board.default_template(), page))
    print(out)


def main():
    for st in (sys.stdout, sys.stderr):
        if hasattr(st, 'reconfigure'):
            st.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd')
    sub.required = True

    def cmd(name, fn, help_, writes=True):
        p = sub.add_parser(name, help=help_)
        p.set_defaults(fn=fn, writes=writes)
        return p

    def quota(p):
        p.add_argument('--claude', metavar='5h%,weekly%,5h_reset,weekly_reset')
        p.add_argument('--set', action='append', metavar='platform=5h%,weekly%,5h_reset,weekly_reset')

    p = cmd('init', c_init, 'create .harness/pool in a repo')
    p.add_argument('--title', required=True)
    p.add_argument('--goal', required=True)
    p.add_argument('--dir', default='.')
    quota(cmd('read', c_read, 'record current quota'))
    cmd('calibrate', c_calibrate, 'estimate what one credit is worth')
    p = cmd('tiers', c_tiers, 'what fits in each budget', False)
    p.add_argument('hours', nargs='*', type=float, default=[2, 3, 4])
    p = cmd('start', c_start, 'open a task')
    p.add_argument('task')
    p.add_argument('--branch', help='route; default is the adopted one, else main')
    p.add_argument('--approved', metavar='REASON', help='the user agreed to go past the stop line')
    quota(p)
    p = cmd('done', c_done, 'close a task and create a node')
    p.add_argument('task')
    p.add_argument('--status', choices=STATUSES, required=True)
    p.add_argument('--evidence', required=True)
    p.add_argument('--title')
    p.add_argument('--metric', action='append', metavar='name=value')
    p.add_argument('--by')
    p.add_argument('--checked-by')
    p.add_argument('--model', help='model that did the work, if crew.py run did not record it')
    p.add_argument('--cause', choices=['model', 'brief', 'environment'], help='why it failed; only `model` counts against the model')
    p.add_argument('--dir', help='folder to snapshot, if not the route folder')
    quota(p)
    p = cmd('fork', c_fork, 'new route from a node; never overwrites')
    p.add_argument('node')
    p.add_argument('--name', required=True)
    p.add_argument('--title')
    p.add_argument('--why', required=True)
    p.add_argument('--stop', help='stop condition', required=True)
    p.add_argument('--compare', help='criteria for judging routes, fixed before work starts', required=True)
    p.add_argument('--dir')
    p = cmd('adopt', c_adopt, 'choose a route')
    p.add_argument('branch')
    p.add_argument('--why', required=True)
    p = cmd('decide', c_decide, 'record a decision; omit --chosen to leave it open')
    p.add_argument('question')
    p.add_argument('--option', action='append', required=True)
    p.add_argument('--chosen')
    p.add_argument('--by', choices=['user', 'agent'], default='user')
    p.add_argument('--expect', required=True)
    p.add_argument('--node')
    p.add_argument('--branch', default='main')
    p = cmd('choose', c_choose, 'settle an open decision')
    p.add_argument('id')
    p.add_argument('option')
    p.add_argument('--by', choices=['user', 'agent'], default='user')
    p = cmd('outcome', c_outcome, 'record what a decision led to')
    p.add_argument('id')
    p.add_argument('--actual', required=True)
    p.add_argument('--verdict', choices=['better', 'as-expected', 'worse'], required=True)
    cmd('status', c_status, 'text summary', False)
    p = cmd('render', c_render, 'write the dashboard', False)
    p.add_argument('--hours', nargs='*', type=float, default=[2, 3, 4])
    p.add_argument('--out')
    a = ap.parse_args()
    if not a.writes or a.fn is c_init:
        return a.fn(a)
    if os.environ.get('CREW_WORKER'):
        die('workers may not change the ledger; report back to the lead')
    with locked(find_root()):
        result = a.fn(a)
    if a.fn is c_done:
        import crew
        crew.print_lead_usage(*result)


if __name__ == '__main__':
    main()
