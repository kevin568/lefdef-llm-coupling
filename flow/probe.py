#!/usr/bin/env python3
"""Probe: how much routing room the design really has, and where the reroutes lose it.

    python3 flow/probe.py A.def TECH.lef CELLS.lef        (after run.py / demo.py has run on it)

Reads the finished flow output (out/<case>/) and prints, without rerouting anything:
  1. the layers: direction, pitch, width, spacing, whether the built-in router may use them, and the via between
     every two adjacent layers (from the LEF, made from a VIARULE, the DEF's own, made from the cut layer, or none);
  2. room per layer inside the block (the box around all signal wiring and pins): tracks, and how much of the track
     length is still free for a new wire (spacing to every shape kept, as the router does), and what takes the rest
     (signal wiring, power, cell OBS, cell pins, other);
  3. per target net: where its wiring and its coupling are now, by layer, and where the candidate reroutes put theirs;
  4. why candidates are not valid: each new DRC kind, split by where it happens (at a pin or along the new route);
  5. what happened to each net while building the final layout;
  6. a few plain observations from the numbers above.
Everything is also written to out/<case>/probe/report.txt (plus probe.json)."""
import argparse
import json
import re
import sys
from pathlib import Path

FLOW = Path(__file__).resolve().parent
sys.path.insert(0, str(FLOW))
from lib import common as C           # noqa: E402
from lib import guides as G           # noqa: E402
from lib import router as RT          # noqa: E402
from lib.proxyspef import _runs       # noqa: E402

OUT = []


def say(s=''):
    print(s); OUT.append(s)


def clean(n):
    return n.replace('\\', '')


def case_of(a):
    first = a.inputs[0]
    name = re.sub(r'\.def(\.gz)?$', '', Path(first).name, flags=re.I) if first.lower().endswith(('.def', '.def.gz')) else first
    out = Path(a.out).resolve() if a.out else C.REPO / 'out' / name
    cf = out / 'case.json'
    if cf.exists():
        return name, out, json.loads(cf.read_text())
    # an output folder from before case.json existed: set the case up the same way run.py does
    if first.lower().endswith(('.def', '.def.gz')):
        case = C.own_case(name, first, a.inputs[1:], a.layers, None, 20, 'auto', False, 'builtin')
    else:
        case = C.load_case(name, None)
    return name, out, case


# ------------------------------------------------------------------------------------------- room per layer

def union_len(iv):
    iv.sort(); tot = 0; cur = None
    for a, b in iv:
        if cur is None or a > cur[1]:
            if cur:
                tot += cur[1] - cur[0]
            cur = [a, b]
        else:
            cur[1] = max(cur[1], b)
    if cur:
        tot += cur[1] - cur[0]
    return tot


def layer_room(T, D, area, items):
    """{layer: dict(tracks, length_um, free_pct, by={kind: pct})}: track length inside `area` that a new wire of that
    layer could use (keeping spacing + half width to every shape), and the share each kind of shape blocks on its own"""
    u = D.dbu; x0, y0, x1, y1 = area
    by_layer = {}
    for it in items:
        by_layer.setdefault(it[0], []).append(it)
    res = {}
    for l in T.rorder:
        R = T.routing[l]
        if not R['pitch']:
            continue
        p = max(1, int(round(R['pitch'] * u)), int(-(-(R['width'] + R['spacing']) * u // 1)))
        hor = R['dir'].startswith('H')
        off = int(round(R['offset'] * u)) % p if R.get('offset') is not None else p // 2
        base = (D.die[1] if hor else D.die[0]) + off
        lo, hi = (y0, y1) if hor else (x0, x1)
        a0, a1 = (x0, x1) if hor else (y0, y1)
        k0 = -(-(lo - base) // p); k1 = (hi - base) // p
        if k1 < k0:
            continue
        nt = k1 - k0 + 1
        g = int(round(R['spacing'] * u)) + int(round(R['width'] * u / 2)) - 1
        allv = {}; kinds = {}
        for it in by_layer.get(l, ()):
            r, kind = it[1], it[3]
            t0, t1 = (r[1] - g, r[3] + g) if hor else (r[0] - g, r[2] + g)
            s0, s1 = (r[0] - g, r[2] + g) if hor else (r[1] - g, r[3] + g)
            s0, s1 = max(s0, a0), min(s1, a1)
            if s1 <= s0:
                continue
            for k in range(max(k0, -(-(t0 - base) // p)), min(k1, (t1 - base) // p) + 1):
                allv.setdefault(k, []).append((s0, s1)); kinds.setdefault(kind, {}).setdefault(k, []).append((s0, s1))
        L = float(nt * (a1 - a0))
        used = sum(union_len(v) for v in allv.values())
        res[l] = dict(tracks=nt, length_um=L / u, free_pct=100. * (1 - used / L) if L else 0.,
                      by={kd: 100. * sum(union_len(v) for v in d.values()) / L for kd, d in kinds.items()})
    return res


# ------------------------------------------------------------------------------------------- per net

def len_by_layer(shapes, dbu):
    out = {}
    for s in shapes:
        r = s['rect'] if isinstance(s, dict) else s[1]; l = s['layer'] if isinstance(s, dict) else s[0]
        w, h = r[2] - r[0], r[3] - r[1]
        out[l] = out.get(l, 0.) + (max(w, h) - min(w, h)) / float(dbu)
    return out


def coupling_by_layer(geo, net):
    dbu = geo['dbu']
    pitch = {k: v['pitch'] / float(dbu) for k, v in geo['layers'].items() if v.get('pitch')}
    mine = _runs(geo['nets'][net]['shapes'], pitch, dbu)
    if not mine:
        return {}
    keys = set(mine)
    out = {}
    for n, v in geo['nets'].items():
        if n == net:
            continue
        other = _runs(v['shapes'], pitch, dbu)
        for key in keys & set(other):
            g = 2.0 * pitch[key[0]] * dbu
            for lo1, hi1, a1, b1 in mine[key]:
                for lo2, hi2, a2, b2 in other[key]:
                    gap = max(lo2 - hi1, lo1 - hi2)
                    if 0 < gap <= g:
                        ov = min(b1, b2) - max(a1, a2)
                        if ov > 0:
                            out[key[0]] = out.get(key[0], 0.) + ov / float(dbu)
    return out


def pct_str(d, tot=None, top=4):
    tot = tot if tot is not None else sum(d.values())
    if not tot:
        return '-'
    return ' '.join('%s %d%%' % (k, round(100. * v / tot)) for k, v in sorted(d.items(), key=lambda kv: -kv[1])[:top])


def bbox_line(s):
    m = re.search(r'\(\s*([-\d.]+)\s*,\s*([-\d.]+)\s*\)\s*-\s*\(\s*([-\d.]+)\s*,\s*([-\d.]+)\s*\)(?:\s*on Layer\s*(\S+))?', s or '')
    return (tuple(float(v) for v in m.groups()[:4]), m.group(5)) if m else (None, None)


def viol_kind(v):
    m = re.search(r'obstacle:(net|special|pin|obs|iopin|blockage):', v[1] or '')
    return '%s vs %s' % (v[0] or '?', m.group(1) if m else 'net')


# ------------------------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0], usage='python3 flow/probe.py A.def TECH.lef CELLS.lef [--out DIR]')
    ap.add_argument('inputs', nargs='+')
    ap.add_argument('--out', default=None)
    ap.add_argument('--layers', default=None)
    a = ap.parse_args()
    name, out, case = case_of(a)
    if not (out / 's1_import' / 'base.def').exists():
        print('no flow output in %s yet: run  python3 flow/run.py %s  first' % (out, ' '.join(a.inputs))); sys.exit(1)
    T = RT.Tech(case['lefs'])
    D = RT.Design(str(out / 's1_import' / 'base.def'), T)
    u = D.dbu
    lo, hi = case['layers'].split('-'); sig = T.rorder[T.rorder.index(lo):T.rorder.index(hi) + 1]
    R = RT.Router(T, D, sig)   # also registers the DEF vias the router uses
    say('=== probe: %s ===' % name)
    say('router: built-in, signal layers %s (%s); LEF routing layers: %s' % (case['layers'], ' '.join(sig), ' '.join(T.rorder)))
    # block area: box around the signal wiring and the pins of signal nets
    xs = []
    for n, v in D.nets.items():
        xs += [r for _, r in v['shapes']]
        for inst, pin in v['conns']:
            xs += [r for _, r in D.pin_shapes(inst, pin)]
    area = (min(r[0] for r in xs), min(r[1] for r in xs), max(r[2] for r in xs), max(r[3] for r in xs)) if xs else D.die
    say('block area (around all signal wiring and pins): %.1f x %.1f um; die %.1f x %.1f um'
        % ((area[2] - area[0]) / u, (area[3] - area[1]) / u, (D.die[2] - D.die[0]) / u, (D.die[3] - D.die[1]) / u))

    # 1. layers and vias
    say('\n=== 1. layers and vias ===')
    say('  %-8s %-4s %7s %7s %7s  %s' % ('layer', 'dir', 'pitch', 'width', 'space', 'router'))
    for l in T.rorder:
        r = T.routing[l]
        say('  %-8s %-4s %7.3f %7.3f %7.3f  %s' % (l, r['dir'][:1], r['pitch'], r['width'], r['spacing'],
                                                'yes' if l in sig else ('pins only (below)' if l == R.below else 'no')))
    stack = T.rorder
    vias = {}
    for x, y in zip(stack, stack[1:]):
        v = T.via_for(x, y)
        if not v:
            src = 'NONE: no layer change possible here'
        elif v.endswith('_FLOW'):
            src = 'made from the LEF VIARULE'
        elif v.endswith('_SYN'):
            src = 'made from the cut layer WIDTH/ENCLOSURE (no via in LEF or DEF)'
        elif (x, y) in R.def_vias:
            src = 'the DEF\'s own via (used %d times)' % R.def_vias[(x, y)][1]
        else:
            src = 'LEF via'
        vias['%s-%s' % (x, y)] = dict(via=v, source=src)
        say('  via %-14s %-18s %s' % ('%s-%s' % (x, y), v or '-', src))

    # 2. room per layer
    items = D.obstacle_items(None)
    room = layer_room(T, D, area, items)
    say('\n=== 2. room per layer inside the block (track length free for a new wire, spacing kept) ===')
    kinds = ['net', 'special', 'obs', 'pin', 'iopin', 'blockage']
    lab = dict(net='signal', special='power', obs='cell OBS', pin='cell pins', iopin='I/O pins', blockage='blockage')
    say('  %-8s %6s %8s %6s   blocked by (each alone): %s' % ('layer', 'tracks', 'length', 'free', '  '.join(lab[k] for k in kinds)))
    for l, x in room.items():
        say('  %-8s %6d %7.0fu %5.0f%%   %s%s' % (l, x['tracks'], x['length_um'], x['free_pct'],
                                              '  '.join('%s %.0f%%' % (lab[k], x['by'].get(k, 0.)) for k in kinds if x['by'].get(k, 0.) >= 0.5),
                                              '' if l in sig else '   (router does not use it)'))

    # 3. target nets
    geo0 = json.loads((out / 's1_import' / 'geo.json').read_text())
    P = json.loads((out / 's2_candidates' / 'candidates.json').read_text())
    tnets = P['nets']
    routed = json.loads((out / 's4_route' / 'routed.json').read_text())['routed'] if (out / 's4_route' / 'routed.json').exists() else []
    M = json.loads((out / 's5_extract' / 'measurements.json').read_text())['rows'] if (out / 's5_extract' / 'measurements.json').exists() else []
    meas = {r['candidate_id']: r for r in M}
    say('\n=== 3. target nets: wiring and coupling by layer, now and in the candidate reroutes ===')
    nets_out = {}
    tot_now = {}; tot_new = {}
    for n in tnets:
        if n not in geo0['nets']:
            continue
        v = geo0['nets'][n]
        wl = len_by_layer(v['shapes'], geo0['dbu']); cc = coupling_by_layer(geo0, n)
        for k, x in wl.items():
            tot_now[k] = tot_now.get(k, 0.) + x
        new = {}; nc = 0
        for r in routed:
            if r['net'] != n or r.get('kind') == 'default':
                continue
            g = Path(r['dir']) / 'geo.json'
            if not g.exists():
                continue
            gg = json.loads(g.read_text())
            if n in gg['nets']:
                nc += 1
                for k, x in len_by_layer(gg['nets'][n]['shapes'], gg['dbu']).items():
                    new[k] = new.get(k, 0.) + x; tot_new[k] = tot_new.get(k, 0.) + x
        rows = [m for m in M if m['net'] == n and m.get('kind') != 'default']
        val = [m for m in rows if (m.get('valid_by_level') or {}).get('none', m.get('valid'))]
        best = min((m['net_cc_after_fF'] for m in val), default=None)
        nets_out[n] = dict(pins=len(v.get('pins', [])), coupling=sum(cc.values()), wire_by_layer=wl, coupling_by_layer=cc,
                           reroute_wire_by_layer=new, candidates=len(rows), valid_no_relax=len(val), best_valid=best)
        say('  %-18s %3d pins  coupling %6.1f  [%s]   wire now: %s   reroutes (%d): %s   valid %d/%d%s'
            % (clean(n)[:18], len(v.get('pins', [])), sum(cc.values()), pct_str(cc, top=3), pct_str(wl, top=3), nc,
               pct_str(new, top=3), len(val), len(rows), ('  best %.1f' % best) if best is not None else ''))
    say('  all target nets: wire now %s  ->  in the reroutes %s' % (pct_str(tot_now), pct_str(tot_new)))

    # 4. why candidates are not valid
    say('\n=== 4. new DRC in the candidate reroutes, by kind and where (counted once per candidate and kind) ===')
    known = set(tuple(x) for x in case.get('known_violations', []))
    bf = out / 's2_candidates' / 'baseline_violations.json'
    if case.get('tolerate_baseline_drc') and bf.exists():
        known |= set(tuple(x) for x in json.loads(bf.read_text())['violations'])
    pin_boxes = {}
    for n in tnets:
        if n in D.nets:
            pin_boxes[n] = [r for inst, pin in D.nets[n]['conns'] for _, r in D.pin_shapes(inst, pin)]
    near = 0.5 * u
    stat = {}; byl = {}; ncand = {}
    for r in routed:
        if r.get('kind') == 'default':
            continue
        vs = [v for v in G.violations(Path(r['dir']) / 'drc.rpt') if tuple(v) not in known]
        seen = set()
        for v in vs:
            k = viol_kind(v); bb, lay = bbox_line(v[2])
            where = 'route'
            if bb:
                b = [int(round(c * u)) for c in bb]
                if any(b[0] < p[2] + near and p[0] < b[2] + near and b[1] < p[3] + near and p[1] < b[3] + near for p in pin_boxes.get(r['net'], ())):
                    where = 'pin'
            s = stat.setdefault(k, dict(pin=0, route=0, cands=0))
            s[where] += 1
            if lay:
                byl.setdefault(k, {}); byl[k][lay] = byl[k].get(lay, 0) + 1
            if k not in seen:
                s['cands'] += 1; seen.add(k)
        ncand[r['net']] = ncand.get(r['net'], 0) + 1
    nc_all = sum(ncand.values())
    for k, s in sorted(stat.items(), key=lambda kv: -kv[1]['cands']):
        tot = s['pin'] + s['route']
        say('  %-22s in %3d of %d candidates   %5d shapes: at a pin %3.0f%%, along the route %3.0f%%   layers: %s'
            % (k, s['cands'], nc_all, tot, 100. * s['pin'] / tot, 100. * s['route'] / tot, pct_str(byl.get(k, {}), top=3)))
    if not stat:
        say('  none')
    oc = sum(1 for m in M if m.get('kind') != 'default' and m.get('other_nets_changed'))
    nr = sum(1 for m in M if m.get('kind') != 'default' and not m.get('target_routed', True))
    if oc or nr:
        say('  also: %d candidate(s) change another net, %d leave the net not connected' % (oc, nr))

    # 5. final layout
    say('\n=== 5. building the final layout ===')
    A = json.loads((out / 's6_apply' / 'apply.json').read_text()) if (out / 's6_apply' / 'apply.json').exists() else None
    if A:
        say('  --drc-relax %s: %d net(s) tried, %d kept' % (A.get('drc_relax', '?'), A.get('tried', 0), A.get('accepted', 0)))
        last = {}
        for s in A['steps']:
            last.setdefault(s['net'], []).append(s)
        for n, ss in last.items():
            s = ss[-1]
            say('  %-18s %s after %d tree(s)%s' % (clean(n)[:18], 'KEPT ' if s['accepted'] else 'not kept', len(ss),
                                                  '' if s['accepted'] else ': ' + s['reason'][:110]))
        no = [clean(n) for n in tnets if n not in last]
        if no:
            say('  not tried (no valid tree that lowers coupling on its own): %s' % ', '.join(no))
    else:
        say('  no s6_apply result')

    # 6. observations
    say('\n=== 6. observations ===')
    free_unused = [l for l in room if l not in sig and l != R.below and room[l]['free_pct'] > 80]
    if free_unused:
        say('  - %s: more than 80%% of their tracks are free, but the router may not use them (signal layers %s)'
            % (', '.join(free_unused), case['layers']))
    nov = [k for k, x in vias.items() if not x['via']]
    if nov:
        say('  - no via at all between %s: nothing can change layer there' % ', '.join(nov))
    syn = [k for k, x in vias.items() if x['via'] and x['via'].endswith('_SYN')]
    if syn:
        say('  - vias made only from cut-layer rules between %s (not in the LEF or DEF; check they are legal)' % ', '.join(syn))
    if tot_new:
        tt = sum(tot_new.values())
        say('  - the candidate reroutes put their wire on: %s' % pct_str(tot_new))
        unused = [l for l in sig if tot_new.get(l, 0.) / tt < .02]
        if unused:
            say('  - signal layers the reroutes hardly use (<2%% of their wire): %s' % ', '.join(unused))
    if stat:
        ap_ = sum(x['pin'] for x in stat.values()); ar_ = sum(x['route'] for x in stat.values())
        say('  - new DRC shapes in the candidate reroutes: %.0f%% within 0.5 um of the pins of the net (pin access), %.0f%% along the route'
            % (100. * ap_ / max(1, ap_ + ar_), 100. * ar_ / max(1, ap_ + ar_)))
        k0, s0 = max(stat.items(), key=lambda kv: kv[1]['cands'])
        say('  - most common reason a candidate is not valid: %s (%d of %d candidates; %.0f%% of these shapes at a pin)'
            % (k0, s0['cands'], nc_all, 100. * s0['pin'] / max(1, s0['pin'] + s0['route'])))
    say('  - the router cost is length (wrong direction x3, via 4, off the chosen tree +3); it has no cost for running next to'
        ' another net, so coupling is lowered only through which tree is chosen')
    d = out / 'probe'; d.mkdir(parents=True, exist_ok=True)
    (d / 'report.txt').write_text('\n'.join(OUT) + '\n')
    (d / 'probe.json').write_text(json.dumps(dict(case=name, layers=case['layers'], vias=vias, room=room, nets=nets_out,
                                                  drc=stat, drc_layers=byl, reroute_wire_by_layer=tot_new,
                                                  wire_now_by_layer=tot_now), indent=1, default=str))
    print('\nfull report: %s' % (d / 'report.txt'))


if __name__ == '__main__':
    main()
