#!/usr/bin/env python3
"""NHL: dziennie dociaga statystyki 1. tercji (strzaly, kary) nowych meczow do nhl_p1_stats.json
i buduje nhl_shot_form.json (forma strzalowa druzyn uzywana przez strone do korekty prognozy Over 1,5).
SKIP_FETCH=1 pomija pobieranie (tylko przelicza forme z pliku)."""
import json, os, math, time, collections, requests

STATS = 'nhl_p1_stats.json'; FORM = 'nhl_shot_form.json'
SEASONS = [2022, 2023, 2024, 2025, 2026]
MAX_N = 1400; WIN = 30; PK = 8; BETA = 0.05
S = requests.Session(); S.headers.update({'User-Agent': 'Mozilla/5.0 (puckline)'})

def get(url, tries=4):
    for i in range(tries):
        try:
            r = S.get(url, timeout=25)
            if r.status_code == 404: return None
            if r.status_code == 200: return r.json()
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return 'ERR'

def parse(gid, d):
    if d.get('gameType') != 2: return None
    hid = d['homeTeam']['id']; aid = d['awayTeam']['id']
    blank = lambda: {'sog': 0, 'goals': 0, 'miss': 0, 'blk': 0, 'hd': 0, 'att': 0, 'pen': 0, 'pim': 0, 'sdist': 0.0, 'sn': 0}
    T = {hid: blank(), aid: blank()}; other = {hid: aid, aid: hid}
    side = {hid: 'h', aid: 'a'}
    names = {}
    for r in d.get('rosterSpots', []) or []:
        try:
            names[r['playerId']] = (r.get('firstName', {}).get('default', '') + ' ' + r.get('lastName', {}).get('default', '')).strip()
        except Exception:
            pass
    per = {'h': {'g': [0, 0, 0, 0], 's': [0, 0, 0, 0]}, 'a': {'g': [0, 0, 0, 0], 's': [0, 0, 0, 0]}}
    gl = {}
    for p in d.get('plays', []):
        pn = p.get('periodDescriptor', {}).get('number') or 0
        k = p.get('typeDescKey'); det = p.get('details', {}) or {}; tid = det.get('eventOwnerTeamId')
        if tid not in T: continue
        pi = min(max(pn, 1), 4) - 1
        if k in ('shot-on-goal', 'goal'):
            per[side[tid]]['s'][pi] += 1
            if k == 'goal': per[side[tid]]['g'][pi] += 1
            gid_ = det.get('goalieInNetId')
            if gid_:
                e = gl.setdefault(gid_, {'id': gid_, 'name': names.get(gid_, ''), 'team': side[other[tid]], 'sa1': 0, 'ga1': 0, 'sa': 0, 'ga': 0})
                e['sa'] += 1
                if k == 'goal': e['ga'] += 1
                if pn == 1:
                    e['sa1'] += 1
                    if k == 'goal': e['ga1'] += 1
        if pn != 1: continue
        if k in ('shot-on-goal', 'goal', 'missed-shot', 'blocked-shot'):
            sh = other[tid] if k == 'blocked-shot' else tid; t = T[sh]; t['att'] += 1
            if k == 'shot-on-goal': t['sog'] += 1
            elif k == 'goal': t['sog'] += 1; t['goals'] += 1
            elif k == 'missed-shot': t['miss'] += 1
            else: t['blk'] += 1
            x, y = det.get('xCoord'), det.get('yCoord')
            if x is not None and y is not None:
                dd = math.hypot(89 - abs(x), y); t['sdist'] += dd; t['sn'] += 1
                if dd <= 25: t['hd'] += 1
        elif k == 'penalty':
            T[tid]['pen'] += 1; T[tid]['pim'] += det.get('duration') or 0
    return {'v': 2, 'id': gid, 'date': d.get('gameDate'), 'home': d['homeTeam'].get('abbrev'), 'away': d['awayTeam'].get('abbrev'),
            'h': T[hid], 'a': T[aid], 'per': per, 'gl': list(gl.values()),
            'fin': [d['homeTeam'].get('score'), d['awayTeam'].get('score')]}

def fetch_new(data):
    new = 0; errs = 0
    for yr in SEASONS:
        have = sum(1 for k, g in data.items() if int(k) // 1000000 == yr and g.get('v') == 2)
        if yr < max(SEASONS) and have >= 1230: continue          # zamkniete sezony juz kompletne
        nonfinal = 0
        for n in range(1, MAX_N + 1):
            gid = int(f'{yr}02{n:04d}')
            if str(gid) in data and data[str(gid)].get('v') == 2: continue
            d = get(f'https://api-web.nhle.com/v1/gamecenter/{gid}/play-by-play')
            if d is None:
                nonfinal += 1
                if nonfinal >= 30: break
                continue
            if d == 'ERR': errs += 1; continue
            if d.get('gameState') not in ('OFF', 'FINAL'):
                nonfinal += 1
                if nonfinal >= 30: break
                continue
            nonfinal = 0
            g = parse(gid, d)
            if g:
                data[str(gid)] = g; new += 1
                if new % 300 == 0:
                    json.dump(sorted(data.values(), key=lambda x: x['id']), open(STATS, 'w'), separators=(',', ':')); print('zapis posredni', len(data), flush=True)
            time.sleep(0.1)
    print(f'nowe mecze: {new}, bledy: {errs}')
    return new

KEYS = ('sog', 'pen')
def build_form(data):
    games = sorted(data.values(), key=lambda g: (g['date'], g['id']))
    st = collections.defaultdict(list); allg = []; pri = {}
    def prior():
        return {k + s: (sum(x[k + s] for x in allg[-1500:]) / len(allg[-1500:])) for k in KEYS for s in ('_f', '_a')} if len(allg) > 200 else None
    def avg(l, k, pr):
        v = [x[k] for x in l[-WIN:]]; return (sum(v) + pr[k] * PK) / (len(v) + PK)
    def quant(pr, h, a):
        sog = (avg(st[h], 'sog_f', pr) + avg(st[a], 'sog_a', pr)) + (avg(st[a], 'sog_f', pr) + avg(st[h], 'sog_a', pr))
        pen = (avg(st[h], 'pen_f', pr) + avg(st[a], 'pen_a', pr)) + (avg(st[a], 'pen_f', pr) + avg(st[h], 'pen_a', pr))
        return sog, pen
    cur = collections.defaultdict(list)   # sezon -> [(sog,pen)]
    days = collections.OrderedDict()
    for g in games: days.setdefault(g['date'], []).append(g)
    for d, gs in days.items():
        pr = prior()
        if pr:
            for g in gs:
                if min(len(st[g['home']]), len(st[g['away']])) >= 8:
                    cur[g['id'] // 1000000].append(quant(pr, g['home'], g['away']))
        for g in gs:
            for t, me, op in ((g['home'], g['h'], g['a']), (g['away'], g['a'], g['h'])):
                rec = {'sog_f': me['sog'], 'sog_a': op['sog'], 'pen_f': me['pen'], 'pen_a': op['pen']}
                st[t].append(rec); allg.append(rec)
    pr = prior()
    if not pr: return None
    yr = max((y for y in cur if len(cur[y]) >= 150), default=None)
    if yr is None: return None
    arr = cur[yr]; import statistics as s
    norm = {'sog_m': s.mean(a for a, b in arr), 'sog_s': s.pstdev(a for a, b in arr), 'pen_m': s.mean(b for a, b in arr), 'pen_s': s.pstdev(b for a, b in arr)}
    teams = {t: {k: round(avg(l, k, pr), 4) for k in ('sog_f', 'sog_a', 'pen_f', 'pen_a')} | {'n': len(l)} for t, l in st.items() if len(l) >= 8}
    return {'updated': time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime()), 'beta': BETA, 'normSeason': yr, 'norm': {k: round(v, 4) for k, v in norm.items()}, 'teams': teams}

def main():
    data = {}
    if os.path.exists(STATS):
        data = {str(g['id']): g for g in json.load(open(STATS))}
    if os.environ.get('SKIP_FETCH') != '1':
        try:
            if fetch_new(data):
                json.dump(sorted(data.values(), key=lambda x: x['id']), open(STATS, 'w'), separators=(',', ':'))
        except Exception as e:
            print('::warning::pobieranie statystyk NHL nie powiodlo sie:', e)
    f = build_form(data)
    if f:
        json.dump(f, open(FORM, 'w'), separators=(',', ':'), ensure_ascii=False)
        print(f'forma zapisana: {len(f["teams"])} druzyn, norma z sezonu {f["normSeason"]}')
    else:
        print('::warning::za malo danych na forme strzalowa')

if __name__ == '__main__':
    main()
