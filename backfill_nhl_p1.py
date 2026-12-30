#!/usr/bin/env python3
"""Jednorazowy zbior statystyk 1. tercji NHL (strzaly, proby, kary, strzaly z bliska)
do testu, czy cos poza bramkami poprawia prognoze Over 1,5. NIE jest czescia codziennej aktualizacji.
Wynik: nhl_p1_stats.json (wznawialny - juz pobrane mecze sa pomijane)."""
import json, os, sys, time, math, requests

OUT = 'nhl_p1_stats.json'
SEASONS = [2022, 2023, 2024, 2025, 2026]   # start sezonu: 2022 = 2022/23 ...
MAX_N = 1400
S = requests.Session()
S.headers.update({'User-Agent': 'Mozilla/5.0 (puckline-research)'})

def get(url, tries=4):
    for i in range(tries):
        try:
            r = S.get(url, timeout=25)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return 'ERR'

def dist(x, y):
    if x is None or y is None:
        return None
    return math.hypot(89 - abs(x), y)

def parse(gid, d):
    if d.get('gameType') != 2:          # tylko sezon zasadniczy
        return None
    hid = d['homeTeam']['id']; aid = d['awayTeam']['id']
    def blank():
        return {'sog': 0, 'goals': 0, 'miss': 0, 'blk': 0, 'hd': 0, 'att': 0, 'pen': 0, 'pim': 0, 'sdist': 0.0, 'sn': 0}
    T = {hid: blank(), aid: blank()}
    other = {hid: aid, aid: hid}
    for p in d.get('plays', []):
        if p.get('periodDescriptor', {}).get('number') != 1:
            continue
        k = p.get('typeDescKey'); det = p.get('details', {}) or {}
        tid = det.get('eventOwnerTeamId')
        if tid not in T:
            continue
        if k in ('shot-on-goal', 'goal', 'missed-shot', 'blocked-shot'):
            # blocked-shot: eventOwnerTeamId = blokujacy; strzelajacy = druga druzyna
            shooter = other[tid] if k == 'blocked-shot' else tid
            t = T[shooter]
            t['att'] += 1
            if k == 'shot-on-goal': t['sog'] += 1
            elif k == 'goal': t['sog'] += 1; t['goals'] += 1
            elif k == 'missed-shot': t['miss'] += 1
            else: t['blk'] += 1
            dd = dist(det.get('xCoord'), det.get('yCoord'))
            if dd is not None:
                t['sdist'] += dd; t['sn'] += 1
                if dd <= 25: t['hd'] += 1
        elif k == 'penalty':
            t = T[tid]; t['pen'] += 1; t['pim'] += det.get('duration') or 0
    return {'id': gid, 'date': d.get('gameDate'), 'home': d['homeTeam'].get('abbrev'), 'away': d['awayTeam'].get('abbrev'),
            'h': T[hid], 'a': T[aid]}

def main():
    data = {}
    if os.path.exists(OUT):
        data = {str(g['id']): g for g in json.load(open(OUT))}
    new = 0; errs = 0
    for yr in SEASONS:
        miss_streak = 0
        for n in range(1, MAX_N + 1):
            gid = int(f'{yr}02{n:04d}')
            if str(gid) in data:
                continue
            d = get(f'https://api-web.nhle.com/v1/gamecenter/{gid}/play-by-play')
            if d is None:
                miss_streak += 1
                if miss_streak >= 25: break
                continue
            miss_streak = 0
            if d == 'ERR':
                errs += 1; continue
            if d.get('gameState') not in ('OFF', 'FINAL'):
                continue
            g = parse(gid, d)
            if g:
                data[str(gid)] = g; new += 1
            if new % 200 == 0 and new:
                json.dump(sorted(data.values(), key=lambda x: x['id']), open(OUT, 'w'), separators=(',', ':'))
                print(f'... {len(data)} meczow', flush=True)
            time.sleep(0.12)
        print(f'sezon {yr}: razem {len(data)}', flush=True)
    json.dump(sorted(data.values(), key=lambda x: x['id']), open(OUT, 'w'), separators=(',', ':'))
    print(f'GOTOWE: {len(data)} meczow, nowych {new}, bledow {errs}')

if __name__ == '__main__':
    main()
