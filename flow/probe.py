#!/usr/bin/env python3
"""Probe: how much routing room the design really has, and where the reroutes lose it.

    python3 flow/probe.py A.def TECH.lef CELLS.lef        (after run.py / demo.py has run on it)

Reads the finished flow output (out/<case>/) and prints, without rerouting anything (run.py prints it at the end
of every run too; --no-probe there to skip):
  0. the cut layers in the technology LEF (WIDTH, ENCLOSURE, LEF58 properties), the via the flow uses on each and how
     it was made, the LEF text of two cut layers, and other files next to the inputs that define vias;
  1. the layers: direction, pitch, width, spacing, whether the built-in router may use them, and the via between
     every two adjacent layers (from the LEF, made from a VIARULE, the DEF's own, made from the cut layer, or none);
  2. room per layer inside the block (the box around all signal wiring and pins): tracks, and how much of the track
     length is still free for a new wire (spacing to every shape kept, as the router does), and what takes the rest
     (signal wiring, power, cell OBS, cell pins, other);
  3. per target net: where its wiring and its coupling are now, by layer, and where the candidate reroutes put theirs;
     how much coupling is on the pin layer (below the signal layers), inside one cell or between cells;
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
from lib import preflight as PF       # noqa: E402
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


def coupling_by_layer(geo, net, boxes=None, inside=None):
    """{layer: um of same-layer parallel run within 2 pitches of other nets}; with boxes (cell outlines, geo dbu),
    inside[layer] also gets the part whose middle lies inside a cell"""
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
                            if boxes is not None:   # the net's wire lies inside one cell (as the router decides)
                                t = (lo1 + hi1) / 2.
                                e = [(a1, t), (b1, t)] if key[1] == 'H' else [(t, a1), (t, b1)]
                                if any(all(bx[0] <= x <= bx[2] and bx[1] <= y <= bx[3] for x, y in e) for bx in boxes):
                                    inside[key[0]] = inside.get(key[0], 0.) + ov / float(dbu)
    return out


def _minus(rect, cuts):
    """parts of a wire rectangle outside the cut rectangles (along its long side)"""
    hor = (rect[2] - rect[0]) >= (rect[3] - rect[1])
    a0, a1 = (rect[0], rect[2]) if hor else (rect[1], rect[3])
    iv = sorted((max(a0, (c[0] if hor else c[1])), min(a1, (c[2] if hor else c[3]))) for c in cuts
                if c[0] < rect[2] and rect[0] < c[2] and c[1] < rect[3] and rect[1] < c[3])
    out, cur = [], a0
    for a, b in iv:
        if a > cur:
            out.append((cur, a))
        cur = max(cur, b)
    if cur < a1:
        out.append((cur, a1))
    return [((a, rect[1], b, rect[3]) if hor else (rect[0], a, rect[2], b)) for a, b in out]


def trim_ceiling(D, R, geo, nets, low, sc):
    """{net: dict(low=pin-layer coupling now, trim-safe / trim = dict(removed, gaps, um))}: the pin-layer coupling each
    target net would lose if its pin-layer wires were trimmed (router.trim_pin_layer, 3 pitches) and nothing replaced
    them -- the most a trim can gain for that net alone"""
    import os
    tol = int(round(float(os.environ.get('ROUTER_PIN_SNAP', '0.35')) * D.dbu))
    out = {}
    for n in nets:
        if n not in D.nets or n not in geo['nets']:
            continue
        pcs = D.net_pieces(n)
        pins = [((i, p), D.pin_shapes(i, p)) for i, p in D.nets[n]['conns']]
        pins = [x for x in pins if x[1]]
        now = coupling_by_layer(geo, n).get(low, 0.)
        x = dict(low=now)
        for mode in ('trim-safe', 'trim'):
            _, cut, st = RT.trim_pin_layer(D, R, n, pcs, pins, 3, mode == 'trim-safe', tol)
            cuts = [tuple(v * sc for v in r) for l, r in cut]
            shapes = []
            for s_ in geo['nets'][n]['shapes']:
                if s_['layer'] != low or not cuts:
                    shapes.append(s_); continue
                shapes += [dict(s_, rect=list(r)) for r in _minus(s_['rect'], cuts)]
            g2 = dict(geo, nets=dict(geo['nets'])); g2['nets'][n] = dict(geo['nets'][n], shapes=shapes)
            x[mode] = dict(removed=now - coupling_by_layer(g2, n).get(low, 0.), gaps=st['gaps'], um=st['um'])
        out[n] = x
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


# ------------------------------------------------------------------------------------------- cut layers, via files

def via_files(dirs, skip):
    """[(path, VIA count, VIARULE count, Virtuoso via defs, DEF VIAS count)] of text files in these folders (and one
    level below) that define vias"""
    seen, res, n = set(), [], 0
    for d in dirs:
        try:
            files = [f for f in Path(d).iterdir() if f.is_file()]
            files += [g for sub in Path(d).iterdir() if sub.is_dir() and not sub.name.startswith('.') for g in sub.iterdir() if g.is_file()]
        except OSError:
            continue
        for f in sorted(files):
            if f in seen or n >= 400 or any(str(f).startswith(str(x)) for x in skip):
                continue
            seen.add(f); n += 1
            try:
                if f.stat().st_size > 50 * 1024 ** 2 or f.suffix.lower() in ('.gz', '.zip', '.tar', '.png', '.jpg', '.pdf', '.gds', '.oas'):
                    continue
                t = f.read_text(errors='replace')
            except OSError:
                continue
            nv = len([1 for m in re.finditer(r'^[ \t]*VIA[ \t]+(\S+)([^\n]*)', t, re.M) if 'GENERATE' not in m.group(2)])
            nr = len(re.findall(r'^[ \t]*VIARULE[ \t]+\S+', t, re.M))
            nt = len(re.findall(r'\b(standardViaDefs|customViaDefs|viaDefs)\b', t))
            dv = re.search(r'^[ \t]*VIAS[ \t]+(\d+)', t, re.M)
            if nv or nr or nt or dv:
                res.append((f, nv, nr, nt, int(dv.group(1)) if dv else 0))
    return res


def cut_section(case, T, R):
    """section 0: cut layers and via definitions -> dict for probe.json"""
    orig = (case.get('lef_inputs') or case['lefs'])[0]
    t = Path(orig).read_text(errors='replace')
    nv = len([1 for m in re.finditer(r'^[ \t]*VIA[ \t]+(\S+)([^\n]*)', t, re.M) if 'GENERATE' not in m.group(2)])
    nr = len(re.findall(r'^[ \t]*VIARULE[ \t]+\S+', t, re.M))
    say('\n=== 0. cut layers and via definitions ===')
    say('  technology LEF %s: %d VIA, %d VIARULE definition(s)' % (orig, nv, nr))
    cv = PF.cut_layer_vias(t, case.get('def_input') or case.get('def'))
    flow_how = {m.group(1): m.group(2).strip() for m in re.finditer(r'^[ \t]*VIA[ \t]+(\S+)[^\n]*\n[ \t]*# flow-made via:([^\n]*)',
                                                                    Path(case['lefs'][0]).read_text(errors='replace'), re.M)}
    rows = {}
    for c, v in cv.items():
        i = v['info']
        props = [x for x in i['properties'] if x not in ('LEF58_CUTCLASS', 'LEF58_ENCLOSURE')]
        say('  %-6s %s-%s   WIDTH %s   SPACING %s   ENCLOSURE %s   LEF58_CUTCLASS %s   LEF58_ENCLOSURE %s%s'
            % (c, v['below'], v['above'], i['width'] or '-', i['spacing'] or '-', 'yes' if i['enclosure'] else '-',
               'yes' if i['lef58_cutclass'] else '-', 'yes' if i['lef58_enclosure'] else '-',
               ('   other: ' + ' '.join(props)) if props else ''))
        used = T.via_for(v['below'], v['above'])
        if not used:
            src = 'none (no layer change here)' + ((': ' + v['how']) if v['how'].startswith('none') else '')
        elif (v['below'], v['above']) in R.def_vias:
            src = "the DEF's own via (used %d times)" % R.def_vias[(v['below'], v['above'])][1]
        elif used.endswith('_SYN'):
            src = 'made by the flow: ' + flow_how.get(used, v['how'])
        elif used.endswith('_FLOW'):
            src = 'made from the LEF VIARULE'
        else:
            src = 'LEF via'
        say('         via used: %s, %s' % (used or '-', src))
        if used and used.endswith('_SYN'):
            sh = T.vias.get(used, [])
            say('         shapes (um): ' + '   '.join('%s %.4g x %.4g' % (l, r[2] - r[0], r[3] - r[1]) for l, r in sh))
        rows[c] = dict(v, via=used, source=src)
    dirs = list(dict.fromkeys(str(Path(x).parent) for x in (case.get('lef_inputs') or []) + [case.get('def_input') or case['def']]))
    vf = via_files(dirs, [str(C.REPO / 'out')])
    return dict(cut_layers=rows, via_files=[(str(f), a, b, c_, d) for f, a, b, c_, d in vf])


def rule_section(case, T, D, R, sig):
    """section 0b: what the LEF says about the spacing of the pin layer and the lowest signal layers, and the gaps the
    original layout has between wires of different nets there"""
    t = Path((case.get('lef_inputs') or case['lefs'])[0]).read_text(errors='replace')
    gaps = RT.layout_gaps(D); u = float(D.dbu); out = {}
    say('\n=== 0b. spacing rules and what the original layout uses ===')
    for l in ([R.below] if R.below else []) + list(sig)[:3]:
        m = re.search(r'^[ \t]*LAYER[ \t]+' + re.escape(l) + r'[ \t]*\r?\n(.*?)^[ \t]*END[ \t]+' + re.escape(l) + r'\b', t, re.M | re.S)
        rows = [re.sub(r'\s+', ' ', x).strip() for x in (m.group(1).splitlines() if m else ())]
        keep = [x for x in rows if re.match(r'(MASK|AREA|MINWIDTH|SPACING|SPACINGTABLE|MINENCLOSEDAREA|WIDTH \S+ ;)', x)
                or re.search(r'SAMEMASK|LEF58_SPACING|LEF58_MINSTEP|LEF58_AREA|LEF58_EOL|ENDOFLINE', x)]
        Rl = T.routing[l]
        g = sorted(gaps.get(l, {}).items())
        say('  %-5s spacing used %.4g um%s; gaps between wires of different nets in the original layout (um x pairs): %s'
            % (l, Rl['spacing'], ' (LEF %.4g)' % Rl['lef_spacing'] if 'lef_spacing' in Rl else '',
               ', '.join('%.4g x%d' % (k / u, v[0]) for k, v in g[:8]) or 'none close'))
        for x in keep[:7]:
            say('    | ' + x[:112])
        out[l] = dict(spacing=Rl['spacing'], lef_spacing=Rl.get('lef_spacing'), gaps={str(k / u): v for k, v in g}, lef=keep)
    return out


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
    report(name, out, case)


def report(name, out, case):
    """print the probe of a finished flow output and write out/<case>/probe/report.txt + probe.json"""
    del OUT[:]
    import os
    if case.get('spacing'):
        os.environ['ROUTER_SPACING'] = ','.join('%s=%g' % kv for kv in case['spacing'].items())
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
    try:
        sec0 = cut_section(case, T, R)
    except Exception as e:   # noqa: BLE001  (the rest of the probe does not depend on it)
        say('\n=== 0. cut layers and via definitions ===\n  could not read them: %s' % str(e)[:200]); sec0 = {}

    try:
        sec0['rules'] = rule_section(case, T, D, R, sig)
    except Exception as e:   # noqa: BLE001
        say('  (spacing rules: %s)' % str(e)[:200])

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
    sc = geo0['dbu'] / float(u)
    boxes = [tuple(v * sc for v in b) for b in RT.cell_boxes(D)]
    low = R.below; low_tot = low_in = 0.
    P = json.loads((out / 's2_candidates' / 'candidates.json').read_text())
    tnets = P['nets']
    routed = json.loads((out / 's4_route' / 'routed.json').read_text())['routed'] if (out / 's4_route' / 'routed.json').exists() else []
    M = json.loads((out / 's5_extract' / 'measurements.json').read_text())['rows'] if (out / 's5_extract' / 'measurements.json').exists() else []
    meas = {r['candidate_id']: r for r in M}
    if M:   # the route each tree is measured with (a tree routed two ways counts once, with the route s5 kept)
        routed = [dict(candidate_id=m['candidate_id'], net=m['net'], kind=m.get('kind'), dir=m['dir'], pin_layer=m.get('pin_layer'))
                  for m in M if m.get('dir')]
    say('\n=== 3. target nets: wiring and coupling by layer, now and in the candidate reroutes ===')
    two = [m for m in M if m.get('variants')]
    var_stats = {}
    if two:   # every tree routed several ways (s4 variants): what each way did and how often it gave the best route
        lab = lambda pm, w, L=0: (pm or 'keep') + ('+cc%g' % w if w else '') + ('/L%d' % L if L else '')
        for m in two:
            best = lab(m.get('pin_layer'), m.get('cc_weight', 0.), m.get('route_layers', 0))
            for v in m['variants']:
                k = lab(v.get('pin_layer'), v.get('cc_weight', 0.), v.get('route_layers', 0))
                x = var_stats.setdefault(k, dict(routes=0, valid=0, valid_none=0, best=0, fell_back=0, trimmed=0, trim_um=0., cc=0., back=0., kinds={}, valid_spacing=0))
                x['routes'] += 1; x['valid'] += bool(v.get('valid'))
                x['valid_none'] += bool((v.get('valid_by_level') or {}).get('none'))
                x['best'] += k == best
                x['fell_back'] += v.get('pin_layer') not in (None, 'keep') and v.get('pin_layer_used') == 'keep'
                x['trimmed'] += (v.get('trim_um') or 0) > 0; x['trim_um'] += v.get('trim_um') or 0.
                x['cc'] += v.get('net_cc_after_fF') or 0.; x['back'] += v.get('trim_back_um') or 0.
                x['valid_spacing'] += bool((v.get('valid_by_level') or {}).get('spacing'))
                for kd in (v.get('new_violation_kinds') or {}):
                    x['kinds'][kd] = x['kinds'].get(kd, 0) + 1
        say('  each tree routed %d ways; per way: routes, valid (none / spacing), best route of its tree, fell back to '
            'keeping M1, trimmed M1 (cut / wanted but put back), coupling of the net summed over the trees; new DRC (routes):'
            % len(var_stats))
        for k, x in sorted(var_stats.items()):
            say('    %-10s %4d routes  valid %3d/%3d  best %3d  fell back %3d  trimmed %3d (%.1f / %.1f um)  coupling %7.1f'
                % (k, x['routes'], x['valid_none'], x['valid_spacing'], x['best'], x['fell_back'], x['trimmed'], x['trim_um'], x['back'], x['cc']))
            if x['kinds']:
                say('               new DRC: ' + ', '.join('%s %d' % kv for kv in sorted(x['kinds'].items(), key=lambda kv: -kv[1])[:5]))
        say('  per net, the trim way: trees, M1 cut per tree / put back, valid none / spacing, coupling now -> best valid (none) / '
            'best valid (spacing) / best of all; new DRC:')
        pn = {}
        for m in two:
            for v in m['variants']:
                if v.get('pin_layer') == 'trim' and not v.get('cc_weight'):
                    pn.setdefault(m['net'], []).append((v, m))
        for n, vv in sorted(pn.items(), key=lambda kv: -kv[1][0][1].get('net_cc_before_fF', 0.)):
            lv = lambda v, k: (v.get('valid_by_level') or {}).get(k)
            cc = lambda k: min((v['net_cc_after_fF'] for v, _ in vv if v.get('net_cc_after_fF') is not None and (k is None or lv(v, k))), default=None)
            f1 = lambda c: '-' if c is None else '%.1f' % c
            kinds = {}
            for v, _ in vv:
                for kd in (v.get('new_violation_kinds') or {}):
                    kinds[kd] = kinds.get(kd, 0) + 1
            say('    %-10s %2d trees  cut %5.2f / back %5.2f um  valid %2d/%2d  %6.1f -> %s / %s / %s   %s'
                % (clean(n)[:10], len(vv), sum(v.get('trim_um') or 0. for v, _ in vv) / len(vv), sum(v.get('trim_back_um') or 0. for v, _ in vv) / len(vv),
                   sum(1 for v, _ in vv if lv(v, 'none')), sum(1 for v, _ in vv if lv(v, 'spacing')), vv[0][1].get('net_cc_before_fF', 0.),
                   f1(cc('none')), f1(cc('spacing')), f1(cc(None)), ', '.join('%s %d' % kv for kv in sorted(kinds.items(), key=lambda kv: -kv[1])[:2])))
    nets_out = {}
    tot_now = {}; tot_new = {}
    for n in tnets:
        if n not in geo0['nets']:
            continue
        v = geo0['nets'][n]
        cin = {}
        wl = len_by_layer(v['shapes'], geo0['dbu']); cc = coupling_by_layer(geo0, n, boxes, cin)
        low_tot += cc.get(low, 0.); low_in += cin.get(low, 0.)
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
                           coupling_inside_cells_by_layer=cin,
                           reroute_wire_by_layer=new, candidates=len(rows), valid_no_relax=len(val), best_valid=best)
        say('  %-18s %3d pins  coupling %6.1f  [%s]   wire now: %s   reroutes (%d): %s   valid %d/%d%s'
            % (clean(n)[:18], len(v.get('pins', [])), sum(cc.values()), pct_str(cc, top=3), pct_str(wl, top=3), nc,
               pct_str(new, top=3), len(val), len(rows), ('  best %.1f' % best) if best is not None else ''))
    say('  all target nets: wire now %s  ->  in the reroutes %s' % (pct_str(tot_now), pct_str(tot_new)))
    cc_all = sum(x['coupling'] for x in nets_out.values())
    if low and cc_all:
        say('  coupling of the target nets on the pin layer %s: %.1f of %.1f um (%.0f%%); of that, inside one cell %.0f%%, '
            'between cells %.0f%%' % (low, low_tot, cc_all, 100. * low_tot / cc_all, 100. * low_in / max(low_tot, 1e-9),
                                     100. * (low_tot - low_in) / max(low_tot, 1e-9)))

    # how much of the pin-layer coupling a trim could remove at most (each target net trimmed alone, original layout)
    trim_cap = {}
    if low:
        try:
            trim_cap = trim_ceiling(D, R, geo0, tnets, low, sc)
        except Exception as e:   # noqa: BLE001
            say('  (M1 trim estimate failed: %s)' % str(e)[:200])
    if trim_cap:
        tl = sum(x['low'] for x in trim_cap.values())
        for mode in ('trim-safe', 'trim'):
            rm = sum(x[mode]['removed'] for x in trim_cap.values())
            say('  %s could remove at most %.1f of the %.1f um coupling the target nets have on %s (%.0f%%; each net trimmed '
                'alone, %d stretch(es), %.1f um of wire)' % (mode, rm, tl, low, 100. * rm / max(tl, 1e-9),
                                                             sum(x[mode]['gaps'] for x in trim_cap.values()),
                                                             sum(x[mode]['um'] for x in trim_cap.values())))
        say('    per net (%s coupling -> after trim-safe / trim): ' % low + ', '.join(
            '%s %.1f -> %.1f / %.1f' % (clean(n)[:12], x['low'], x['low'] - x['trim-safe']['removed'], x['low'] - x['trim']['removed'])
            for n, x in sorted(trim_cap.items(), key=lambda kv: -kv[1]['low'])[:13]))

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
    stat = {}; byl = {}; ncand = {}; exs = {}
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
            ob = re.search(r'obstacle:\w+:(.*?):\(([-\d, ]+)\)', v[1] or '')
            if bb and lay in T.routing and ob:
                q = [int(x) for x in ob.group(2).split(',')]; w = [int(round(c * u)) for c in bb]
                dx = max(q[0] - w[2], w[0] - q[2], 0); dy = max(q[1] - w[3], w[1] - q[3], 0)
                key = (k, lay, '%.4g' % (max(dx, dy) / float(u)))
                e_ = exs.setdefault(key, [0, {}, set()]); e_[0] += 1; e_[2].add(clean(r['net']))
                who = re.sub(r'^(net_|pin_)', '', ob.group(1)); e_[1][who] = e_[1].get(who, 0) + 1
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
    if exs:
        say('  most frequent (kind, layer, gap um, spacing rule: shapes; against; nets):')
        for (k, lay, gap), e_ in sorted(exs.items(), key=lambda kv: -kv[1][0])[:10]:
            say('    %-18s %-4s gap %-6s rule %.4g: %4d; %s; nets %s'
                % (k, lay, gap, T.routing[lay]['spacing'], e_[0],
                   ', '.join('%s %d' % (clean(w)[:24], c) for w, c in sorted(e_[1].items(), key=lambda kv: -kv[1])[:2]), ', '.join(sorted(e_[2])[:5])))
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
    if low and cc_all and low_tot / cc_all > .5:
        say("  - %.0f%% of the target nets' coupling is on the pin layer %s (%.0f%% of it between cells): a reroute changes it "
            "only when that wiring is trimmed or rerouted too (run.py --pin-layer trim-safe,trim, the default)"
            % (100. * low_tot / cc_all, low, 100. * (low_tot - low_in) / max(low_tot, 1e-9)))
    ccw = sorted({v.get('cc_weight', 0.) for m in M for v in (m.get('variants') or [m])})
    if any(ccw):
        say('  - the router cost is length (wrong direction x3, via 4, off the chosen tree +3) plus, in the routes made with '
            '--cc-weight, that weight per pitch run within 2 pitches of another net (weights %s)' % ', '.join('%g' % w for w in ccw))
    else:
        say('  - the router cost is length (wrong direction x3, via 4, off the chosen tree +3); it has no cost for running next to'
            ' another net, so coupling is lowered only through which tree is chosen')
    d = out / 'probe'; d.mkdir(parents=True, exist_ok=True)
    (d / 'report.txt').write_text('\n'.join(OUT) + '\n')
    (d / 'probe.json').write_text(json.dumps(dict(case=name, layers=case['layers'], vias=vias, room=room, nets=nets_out, inputs=sec0,
                                                  pin_layer_coupling=dict(layer=low, total=low_tot, inside_cells=low_in),
                                                  variants=var_stats, trim_ceiling=trim_cap,
                                                  drc=stat, drc_layers=byl, reroute_wire_by_layer=tot_new,
                                                  wire_now_by_layer=tot_now), indent=1, default=str))
    print('\nfull report: %s' % (d / 'report.txt'))


if __name__ == '__main__':
    main()
