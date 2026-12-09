#!/usr/bin/env python3
"""LEF/DEF -> candidate reroutes -> LLM ranking -> OpenROAD ECO route -> OpenRCX extraction -> coupling report.

  python flow/run.py tempsense                      # all stages, LLM policy, route the model's best tree per net
  python flow/run.py tempsense --policy heuristic   # no GPU needed
  python flow/run.py tempsense --route all          # route every candidate (ground truth for ranking metrics)
  python flow/run.py tempsense --from s4_route      # re-run from one stage (earlier stages must be ok)
  python flow/run.py A.def B.lef                    # your own layout: routed DEF + LEF files or folders

Every stage writes out/<case>/<stage>/status.json and keeps every OpenROAD log next to its outputs.
s6_apply commits the accepted reroutes one after another into one layout: out/<case>/s6_apply/final.def.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import common as C                     # noqa: E402
from lib import spef, guides as G, candidates as K, features as F, proxy, proxyspef  # noqa: E402

STAGES = ['s0_check', 's1_import', 's2_candidates', 's3_score', 's4_route', 's5_extract', 's6_apply', 's7_report']


CU = 'fF'   # coupling unit shown in reports: 'um (proxy)' when no OpenRCX rules file is used


def pct(x):
    return f'{100. * (x["cc_after_fF"] - x["cc_before_fF"]) / x["cc_before_fF"]:+.1f}%' if x['cc_before_fF'] else '—'


def safe(name):
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', name).strip('_')[:40]


def def_nets(path):
    t = Path(path).read_text(errors='replace'); s = t[t.index('\nNETS'):t.index('END NETS')]
    out = {}
    for blk in s.split(';')[:-1]:
        blk = blk.strip(); m = re.match(r'-\s+(\S+)', blk)
        if m: out[m.group(1)] = ' '.join(blk.split())
    return out


def net_counts(ref):
    """counts only (no names): why no net qualifies"""
    conn = lambda t: len(re.findall(r'\(\s*\S+\s+\S+\s*\)', t.split('+')[0]))
    pg = [n for n, t in ref.items() if re.search(r'USE\s+(POWER|GROUND)', t)]
    wired = [n for n, t in ref.items() if n not in pg and re.search(r'\+\s*(ROUTED|FIXED|COVER)\s', t)]
    h = {'0-1': 0, '2-8': 0, '>8': 0}
    for n in wired:
        c = conn(ref[n]); h['0-1' if c < 2 else '2-8' if c <= 8 else '>8'] += 1
    return (f'NETS: {len(ref)} nets, {len(pg)} power/ground, {len(ref) - len(pg) - len(wired)} signal nets without wiring, '
            f'{len(wired)} with wiring (connections per wired net: 0-1: {h["0-1"]}, 2-8: {h["2-8"]}, >8: {h[">8"]})')


def tcl_list(nets):
    return ' '.join('{' + n + '}' for n in nets)


def route_job(case, state_def, nets, mode, rundir, guide_rects=None, env=None):
    rundir = Path(rundir); rundir.mkdir(parents=True, exist_ok=True)
    guide = rundir / ('targets.guide' if mode == 'guide' else 'grt.guide')
    if mode == 'guide':
        guide.write_text(''.join(f'{n}\n(\n' + ''.join(f'{a} {b} {c} {d} {l}\n' for a, b, c, d, l in guide_rects[n]) + ')\n' for n in nets))
    if case.get('router') == 'builtin':   # flow/lib/router.py in its own process (parallel jobs, crash isolation)
        log = rundir / 'route.log'
        cmd = [sys.executable, str(C.FLOW / 'lib' / 'router.py'), '--lefs', ','.join(case['lefs']), '--def', str(state_def),
               '--out', str(rundir / 'out.def'), '--nets', ' '.join(nets), '--layers', case['layers'], '--log', str(log),
               '--drc', str(rundir / 'drc.rpt'), '--guide-out', str(rundir / 'grt.guide')] + (['--guide', str(guide)] if mode == 'guide' else [])
        import time as _t
        t0 = _t.monotonic()
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=3600,
                           env=dict(os.environ, **env) if env else None)
        if r.returncode != 0 or not (rundir / 'out.def').exists():
            txt = log.read_text(errors='replace') if log.exists() else ''
            # the router's own error line first (the DIAG evidence after it is shown by route_diagnosis)
            er = next((x.strip() for x in txt.splitlines() if x.startswith('Error')), None)
            if er is None:   # it died before writing its error (crash, Python error, killed): keep its own output in the log
                outp = r.stdout.decode(errors='replace').strip()
                last = [x.strip() for x in outp.splitlines() if x.strip()]
                er = (f'Error: the built-in router process exited with code {r.returncode}: '
                      + (last[-1] if last else 'no output (killed, e.g. out of memory?)'))
                with open(log, 'a') as fh:
                    fh.write(outp[-3000:] + '\n' + er + '\n')
            raise C.StageError(f'built-in router failed: {er[:1500]} (log: {log})')
        return _t.monotonic() - t0
    sec = C.run_openroad(C.OR_DIR / 'route.tcl', dict(LEFS=' '.join(case['lefs']), STATE_DEF=state_def, OUT_DEF=rundir / 'out.def',
                         LAYERS=case['layers'], TARGETS=tcl_list(nets), MODE=mode, GUIDE=guide, DRC=rundir / 'drc.rpt',
                         SKIP_TRACKS=' '.join(case.get('skip_tracks', []))),
                         rundir / 'route.log', threads=ARGS.threads)
    return sec


def route_errors(logs):
    """the distinct error lines of these OpenROAD logs, with how many logs show each"""
    seen = {}
    for lg in logs:
        try:
            lines = Path(lg).read_text(errors='replace').splitlines()
        except OSError:
            continue
        for l in sorted({re.sub(r'(?<![-\w.])\d+(\.\d+)?\b', '#', x.strip()) for x in lines
                         if re.search(r'\[ERROR|^ERROR|^Error|FLOW_ERROR', x.strip())}):
            seen[l] = seen.get(l, 0) + 1
    if not seen:
        return '  (no error line in the logs: see the last lines of the first log)'
    return '  router errors (count of logs):\n' + '\n'.join(f'    {n:3d}x {l[:200]}' for l, n in
                                                         sorted(seen.items(), key=lambda kv: -kv[1])[:15])


def route_diagnosis(logs, out_file, show=4):
    """the built-in router's per-net diagnosis (DIAG lines): verdict counts, the first nets in full, all in out_file"""
    import textwrap
    rows = []
    for lg in logs:
        try:
            L = Path(lg).read_text(errors='replace').splitlines()
        except OSError:
            continue
        head = [x[5:] for x in L if x.startswith('DIAG ') and not x.startswith('DIAG   ')]
        if head:
            rows.append((head[0], [x[7:] for x in L if x.startswith('DIAG   ')], str(lg)))
    if not rows:
        return ''
    Path(out_file).write_text(''.join(f'{h}\n' + ''.join(f'    {e}\n' for e in ev) + f'    log: {lg}\n\n' for h, ev, lg in rows))
    cnt = {}
    for h, _, _ in rows:
        v = h.split(': ')[1] if ': ' in h else '?'
        cnt[v] = cnt.get(v, 0) + 1
    w = lambda t, ind: textwrap.fill(t, 150, initial_indent=ind, subsequent_indent=ind + '  ')
    out = ['  why these nets cannot be connected (TESTCASE = the input layout itself, LEF/DEF = the LEF does not match the DEF, '
           "a LEF OBS covers the pin, or the flow places cells wrongly, ROUTER = this flow's router): "
           + ', '.join(f'{n} {k}' for k, n in sorted(cnt.items(), key=lambda kv: -kv[1]))]
    out += [w(e[9:], '    ') for e in rows[0][1] if e.startswith('[design] ')]   # design-wide lines (same for every net)
    for h, ev, _ in rows[:show]:
        out.append(w(h, '    '))
        out += [w(e, '        ') for e in [e for e in ev if not e.startswith('[design] ')
                                         and not e.startswith('closest other shapes')][:3]]
    out.append(f'    all {len(rows)} net(s) with evidence: {out_file}')
    return '\n'.join(out)


def relaxation_note(logs, out_file):
    """nets the built-in router connected only by ignoring cell OBS (FLOW relaxation lines): a note, all in out_file"""
    rows = []
    for lg in logs:
        try:
            L = Path(lg).read_text(errors='replace').splitlines()
        except OSError:
            continue
        rows += [(x[len('FLOW relaxation '):], [y[8:] for y in L if y.startswith('RELAX   ')], str(lg))
                 for x in L if x.startswith('FLOW relaxation ')]
    if not rows:
        return ''
    Path(out_file).write_text(''.join(f'{h}\n' + ''.join(f'    {e}\n' for e in ev) + f'    log: {lg}\n\n' for h, ev, lg in rows))
    return (f'  note: {len(rows)} net(s) were connected only by ignoring the LEF cell OBS or DEF blockages over their pins (relaxation, '
            f'e.g. {rows[0][0][:220]}); all with the original cause: {out_file}')


def try_route(case, state_def, net, rundir):
    """Router-default reroute of one net; False (instead of stopping the flow) when OpenROAD fails on it."""
    try:
        route_job(case, state_def, [net], 'default', rundir); return True
    except C.StageError:
        return False


def extract_job(case, def_in, spef_out, log, def_out=''):
    """OpenRCX extraction into spef_out; with rules 'proxy' (no rules file) the geometric coupling proxy is written
    as the SPEF instead (lib/proxyspef.py), so the later stages work unchanged."""
    sec = C.run_openroad(C.OR_DIR / 'extract.tcl', dict(LEFS=' '.join(case['lefs']), DEF_IN=def_in, RULES=case['rules'],
                         SPEF_OUT=spef_out, DEF_OUT=def_out), log, threads=ARGS.threads)
    if case['rules'] == 'proxy':
        g = Path(str(spef_out) + '.geo.json')
        export_job(case, def_in, g, Path(str(log) + '.geo.log'))
        proxyspef.write_spef(json.loads(g.read_text()), spef_out)
    return sec


def export_job(case, def_in, out_json, log):
    return C.run_openroad(C.OR_DIR / 'export_geo.py', {}, log, python=True, args=[','.join(case['lefs']), def_in, out_json])


def design_metrics(geo, sp):
    sig = [v for v in geo['nets'].values() if v['signal_type'] in C.SIG]
    return dict(cc_fF=sp['total_cc'], wl_um=sum(v['wl_dbu'] for v in sig) / geo['dbu'], vias=sum(v['vias'] for v in sig))


def layer_wl(net, dbu):
    """Centreline wire length of one net per layer (um), counted the same way as wl_dbu in export_geo.py."""
    w = {}
    for s in net.get('shapes', []):
        r = s['rect']; dx, dy = r[2] - r[0], r[3] - r[1]
        w[s['layer']] = w.get(s['layer'], 0.) + (max(dx, dy) - min(dx, dy)) / dbu
    return w


def wire_by_net(base_geo, geo, targets, kept):
    """Every signal net whose wire length or via count differs between two layouts, largest decrease first.
    The rows add up to the design wire-length change (nets left out did not change)."""
    rows = []
    for n in sorted(set(base_geo['nets']) | set(geo['nets'])):
        b, a = base_geo['nets'].get(n, {}), geo['nets'].get(n, {})
        if (b or a).get('signal_type') not in C.SIG:
            continue
        wb, wa = b.get('wl_dbu', 0) / base_geo['dbu'], a.get('wl_dbu', 0) / geo['dbu']
        if abs(wa - wb) < 1e-6 and b.get('vias', 0) == a.get('vias', 0):
            continue
        lb, la = layer_wl(b, base_geo['dbu']), layer_wl(a, geo['dbu'])
        rows.append(dict(net=n, role='kept' if n in kept else ('target' if n in targets else 'other'),
                         wl_before_um=wb, wl_after_um=wa, vias_before=b.get('vias', 0), vias_after=a.get('vias', 0),
                         by_layer={l: [round(lb.get(l, 0.), 3), round(la.get(l, 0.), 3)] for l in sorted(set(lb) | set(la))
                                   if abs(la.get(l, 0.) - lb.get(l, 0.)) >= 1e-6}))
    return sorted(rows, key=lambda x: x['wl_after_um'] - x['wl_before_um'])


def pm_nets(geo):
    return {n: [(2 * geo['layers'][s['layer']]['level'], 0, s['rect']) for s in v['shapes']]
            for n, v in geo['nets'].items() if v['signal_type'] in C.SIG}


def fixed_nets(case):
    return {x.replace(chr(92), '') for x in case.get('fixed_nets', [])}


def net_ok(case, geo, n):
    v = geo['nets'][n]
    if v['signal_type'] not in C.SIG or not v['routed'] or not (2 <= len(v['pins']) <= case.get('max_pins', 8)):
        return False
    if n.replace(chr(92), '') in fixed_nets(case):   # touches a cell without a LEF: kept as it is
        return False
    if case.get('net_regex') and not re.search(case['net_regex'], n):
        return False
    if case.get('net_filter') == 'vco_macro_pin':   # analog VCO nets: at least one pin on a VCO macro instance
        return any(p.get('macro') and p['name'].split('/')[0].startswith('vco_') and not p['name'].split('/')[0].startswith('vco_adc')
                   for p in v['pins'])
    return True


# ------------------------------------------------------------------ stages
def s0_check(case, out, st):
    log = st.dir / 'openroad_check.log'
    probe = st.dir / 'probe.tcl'
    probe.write_text('foreach c {read_lef read_def read_guides global_route detailed_route extract_parasitics write_spef} '
                     '{ if {[llength [info commands $c]] == 0} { puts "MISSING $c" } }\nputs [ord::openroad_version]\nputs FLOW_DONE\n')
    C.run_openroad(probe, {}, log)
    txt = log.read_text()
    missing = re.findall(r'MISSING (\S+)', txt)
    if missing:
        raise C.StageError(f'OpenROAD lacks commands {missing}; log: {log}')
    st.info['openroad_version'] = [l for l in txt.splitlines() if l.strip() and 'FLOW_DONE' not in l][-1]
    # bundled inputs must be byte-identical to data/SOURCES.json (catches CRLF conversion or truncated downloads)
    src = {(C.REPO / s['path']).resolve(): s['sha256'] for s in json.loads((C.REPO / 'data/SOURCES.json').read_text())}
    for p in [case['def'], *([] if case['rules'] == 'proxy' else [case['rules']]), *case['lefs']]:
        want = src.get(Path(p).resolve())
        if want and C.sha256(p) != want:
            raise C.StageError(f'input file differs from data/SOURCES.json: {p}\n  (line-ending conversion on checkout? see README "Debugging")')
    st.info['inputs_verified'] = True
    st.info['cell_types_used'] = C.check_lef_def(case)
    if uses_llm():
        from lib.scorer import available
        ok, dev, why = available()
        if not ok:
            raise C.StageError(f'--policy {ARGS.policy} needs the LLM: {why}\n  (or run with --policy heuristic)')
        st.info['llm_device'] = why
    st.info['case'] = {k: case[k] for k in ('def', 'layers', 'rules', 'split', 'domain', 'normalize', 'tolerate_baseline_drc') if k in case}


def known_violations(case, out):
    """Violations not counted as new: the case's known_violations, plus (with tolerate_baseline_drc) the pre-existing ones
    found in s2_candidates/baseline_violations.json."""
    k = [tuple(v) for v in case.get('known_violations', [])]
    f = out / 's2_candidates/baseline_violations.json'
    if case.get('tolerate_baseline_drc') and f.exists():
        k += [tuple(v) for v in json.loads(f.read_text())['violations']]
    return k


def auto_normalize(case, d, base_def, st):
    """Some published DEFs are re-patched by OpenROAD's detailed router (a reroute then also changes other nets near
    the rerouted one). Check: reroute, one at a time and with the router default (exactly what the later stages do), the
    likely target nets (the pool_nets highest-coupling candidates of the input DEF, or the --nets matches) plus one short
    2-pin net elsewhere, and compare every other net. If nothing else changed, the DEF is used as it is. Otherwise the
    re-patched nets are rerouted (router default) into a new baseline and the check is repeated (at most 4 checks)."""
    ref = def_nets(base_def)
    conns = {n: len(re.findall(r'\(\s*\S+\s+\S+\s*\)', t.split('+')[0])) for n, t in ref.items()}
    sig = [n for n, t in ref.items() if 'ROUTED' in t and not re.search(r'USE\s+(POWER|GROUND)', t)]
    if not sig:   # layouts exported with FIXED / COVER wiring only
        sig = [n for n, t in ref.items() if re.search(r'\+\s*(FIXED|COVER)\s', t) and not re.search(r'USE\s+(POWER|GROUND)', t)]
    rx = case.get('net_regex')
    cc = spef.read(d / 'input.spef')['listed_cc']
    fx = fixed_nets(case)
    sig = [n for n in sig if n.replace(chr(92), '') not in fx]
    mine = [n for n in sig if not rx or re.search(rx, n)]
    if not any(2 <= conns[n] <= case.get('max_pins', 8) for n in mine) and any(conns[n] > 8 for n in mine):
        case['max_pins'] = 10 ** 6   # analog layouts (multi-finger devices): every net has > 8 connections
    pool = sorted((n for n in sig if 2 <= conns[n] <= case.get('max_pins', 8) and (not rx or re.search(rx, n))),
                  key=lambda n: (-cc.get(n, 0.), n))[:case.get('pool_nets', 20)]
    two_pin = [n for n in sig if conns[n] == 2 and n not in pool and not (rx and re.search(rx, n))]
    probe = min(two_pin, key=lambda n: (len(ref[n]), n)) if two_pin else None
    check = ([probe] if probe else []) + pool
    if not check:
        info = dict(mode='auto', skipped='no routed signal net to check with', patched=False, stable=None)
        (d / 'normalize.json').write_text(json.dumps(info, indent=1))
        print('  note: re-patch check skipped (no routed signal net to check with); the DEF is used as it is. ' + net_counts(ref))
        return base_def
    cur, rounds, dirs = base_def, [], {}
    for k in range(4):
        cd = d / f'normalize_check_{k + 1}'
        dirs = {n: cd / f'{j:02d}_{safe(n)}' for j, n in enumerate(check)}
        with ThreadPoolExecutor(ARGS.jobs) as ex:
            ok = dict(zip(check, ex.map(lambda n: try_route(case, cur, n, dirs[n]), check)))
        failed = [n for n in check if not ok[n]]
        dirs = {n: p for n, p in dirs.items() if ok[n]}
        old = def_nets(cur); changed = set(); per_net = {}
        for n in dirs:
            new = def_nets(dirs[n] / 'out.def')
            ch = sorted(x for x in old if x != n and old[x] != new.get(x))
            per_net[n] = len(ch); changed |= set(ch)
        changed = sorted(changed)
        rounds.append(dict(kind='check', base=str(cur), nets=len(check), other_nets_changed=len(changed),
                           examples=changed[:10], per_net=per_net, route_failed=failed))
        if not changed or k == 3:
            break
        pd = d / f'normalize_patch_{k + 1}'   # reroute the re-patched nets (router default) into a new baseline
        try:
            route_job(case, cur, changed, 'default', pd)
        except C.StageError:
            rounds.append(dict(kind='patch', nets=len(changed), route_failed=True, other_nets_changed=len(changed)))
            break   # keep the last good baseline; reported as not stable
        rounds.append(dict(kind='patch', nets=len(changed), drc_violations=len(G.violations(pd / 'drc.rpt'))))
        cur = pd / 'out.def'
    stable = rounds[-1]['other_nets_changed'] == 0 and bool(dirs)   # no check reroute succeeded: nothing verified
    info = dict(mode='auto', probe=probe, check_nets=check, patched=cur != base_def, stable=stable, rounds=rounds,
                drc=str(next(iter(dirs.values())) / 'drc.rpt') if stable and dirs else None,   # an unstable run's violations are not tolerated
                route_dirs={n: str(p) for n, p in dirs.items()} if stable else {})   # reused by s2_candidates
    (d / 'normalize.json').write_text(json.dumps(info, indent=1))
    st.info.update(def_repatched=info['patched'], normalize_stable=stable)
    if not dirs:   # nothing to compare: every check reroute failed (s2 prints the router's reasons)
        print(f'  note: the {len(check)} check reroutes all failed, so whether OpenROAD re-patches this DEF is unknown; '
              f'first logs: {d / "normalize_check_1"}/*/route.log')
    elif info['patched'] or not stable:
        first = rounds[0]
        print(f'  note: OpenROAD re-patches this DEF (rerouting {len(check)} nets one at a time changed '
              f'{first["other_nets_changed"]} other nets); '
              + (f'baseline = DEF with those nets rerouted by the router default ({sum(r["kind"] == "patch" for r in rounds)} '
                 'patch round(s))' if stable else
                 f'still not stable after {sum(r["kind"] == "patch" for r in rounds)} patch rounds '
                 f'({rounds[-1]["other_nets_changed"]} nets keep changing): expect few valid reroutes '
                 '(the DEF may not match these LEFs)'))
    return cur


def s1_import(case, out, st):
    d = st.dir
    extract_job(case, case['def'], d / 'input.spef', d / 'import.log', def_out=d / 'input_rewritten.def')
    base_def = d / 'input_rewritten.def'
    norm = case.get('normalize')
    if norm == 'auto':
        base_def = auto_normalize(case, d, base_def, st)
    elif norm:   # deterministic DRT patching of pre-existing defects in the public DEF (see README, "vco_macro")
        cur = base_def
        for i in range(norm['times']):
            rd = d / f'normalize_{i + 1}'
            route_job(case, cur, [norm['net']], 'default', rd); cur = rd / 'out.def'
        base_def = cur
        (d / 'normalize.json').write_text(json.dumps(dict(mode='net', net=norm['net'], drc=str(rd / 'drc.rpt')), indent=1))
    (d / 'base.def').write_bytes(Path(base_def).read_bytes())
    extract_job(case, d / 'base.def', d / 'base.spef', d / 'extract.log')
    export_job(case, d / 'base.def', d / 'geo.json', d / 'export.log')
    geo = json.loads((d / 'geo.json').read_text()); sp = spef.read(d / 'base.spef')
    m = design_metrics(geo, sp)
    m.update(instances=geo['instances'], signal_nets=sum(v['signal_type'] in C.SIG for v in geo['nets'].values()),
             coupling_caps=sp['n_coupling_caps'], base_def_sha256=C.sha256(d / 'base.def'))
    (d / 'baseline.json').write_text(json.dumps(m, indent=1))
    st.info.update(m)


def s2_candidates(case, out, st):
    d = st.dir; b = out / 's1_import'
    geo = json.loads((b / 'geo.json').read_text()); sp = spef.read(b / 'base.spef')
    base_def = b / 'base.def'
    eligible = [n for n in geo['nets'] if net_ok(case, geo, n)]
    if not eligible and 'max_pins' not in case:   # analog layouts: every net has > 8 connections; take them all
        case['max_pins'] = 10 ** 6
        eligible = [n for n in geo['nets'] if net_ok(case, geo, n)]
        if eligible:
            print(f'  note: no net has 2..8 connections (multi-finger devices); all {len(eligible)} routed signal nets '
                  'with >= 2 connections are candidates')
    if not eligible:
        raise C.StageError('no eligible net (signal, routed, 2..8 pins, case filter'
                           + (f'; {len(case["fixed_nets"])} nets touch cells without a LEF and are kept as they are: '
                              'give the LEF that defines those cells' if case.get('fixed_nets') else '') + '). '
                           + net_counts(def_nets(base_def)))
    nets = sorted(eligible, key=lambda n: (-sp['listed_cc'].get(n, 0.), n))[:case.get('pool_nets', 20)]
    # pin access: OpenROAD's own reroute of each pool net (its global-route guide gives the pin-access gcells;
    # the same run is also the "default" (router's choice) candidate of that net)
    pdirs = {n: d / 'pin_access' / f'{j:02d}_{safe(n)}' for j, n in enumerate(nets)}
    nj = out / 's1_import/normalize.json'
    plain = lambda s: s.replace('\\', '')   # DEF names may escape bus brackets, OpenDB names do not
    done = {plain(k): Path(v) for k, v in
            (json.loads(nj.read_text()).get('route_dirs') or {}).items()} if nj.exists() else {}
    for n in nets:   # the auto-normalize check already rerouted these nets, one at a time, on this same baseline
        if plain(n) in done and (done[plain(n)] / 'out.def').exists():
            pdirs[n] = done[plain(n)]
    todo = [n for n in nets if pdirs[n].parent.name == 'pin_access']
    with ThreadPoolExecutor(ARGS.jobs) as ex:
        ok = dict(zip(todo, ex.map(lambda n: try_route(case, base_def, n, pdirs[n]), todo)))
    bad = [n for n in todo if not ok[n]]
    if bad:   # OpenROAD could not reroute these nets at all: leave them out of the pool
        print(f'  note: {len(bad)} net(s) left out: the router-default reroute failed (e.g. {bad[0]}, log: '
              f'{pdirs[bad[0]] / "route.log"})')
        diag = route_diagnosis([pdirs[n] / 'route.log' for n in bad], d / 'diagnosis.txt')
        nets = [n for n in nets if n not in bad]
        if not nets:
            raise C.StageError(f'every router-default reroute failed; first log: {pdirs[bad[0]] / "route.log"}\n'
                               + (diag or route_errors([pdirs[n] / 'route.log' for n in bad])))
        if diag:
            print(diag)
    st.info['route_failed_nets'] = bad
    rx = relaxation_note([pdirs[n] / 'route.log' for n in nets], d / 'relaxation.txt')
    if rx:
        print(rx)
    st.info['obs_relaxed_nets'] = int(rx.split()[1]) if rx else 0
    # pre-existing DRC violations: reported by every router-default reroute (>= 2 nets) or by the last normalize run;
    # they are tolerated for your own layouts unless --strict (tolerate_baseline_drc in cases.json)
    sets = [set(G.violations(pdirs[n] / 'drc.rpt')) for n in nets]
    pre = set.intersection(*sets) if len(sets) >= 2 else set()
    if nj.exists() and json.loads(nj.read_text()).get('drc'):
        pre |= set(G.violations(json.loads(nj.read_text())['drc']))
    (d / 'baseline_violations.json').write_text(json.dumps(dict(violations=sorted(pre)), indent=1))
    st.info.update(baseline_violations=len(pre), tolerated=bool(case.get('tolerate_baseline_drc')))
    if pre and case.get('tolerate_baseline_drc'):
        kinds = {}
        for v in pre:
            kinds[v[0]] = kinds.get(v[0], 0) + 1
        print(f'  note: {len(pre)} pre-existing DRC violation(s) are not counted as new ('
              + ', '.join(f'{n} {k}' for k, n in sorted(kinds.items())) + f'; list: {d / "baseline_violations.json"}; --strict counts them)')
    grid = G.gcell_grid(pdirs[nets[0]] / 'route.log')
    if not grid:
        raise C.StageError(f'could not read GCELLGRID from {pdirs[nets[0]] / "route.log"}')
    hl, vl, minlev = G.corridor_layers(geo, case['layers'])
    F.setup_units(geo); pmn = pm_nets(geo)
    dm = design_metrics(geo, sp)
    block = dict(C=proxy.coupling(pmn, set())[0], WL=dm['wl_um'], vias=dm['vias'])   # design context line of the prompt
    margin = 10 * geo['dbu']; cands = []
    for n in nets:
        pins = [p['xy'] for p in geo['nets'][n]['pins']]
        pb = G.grt_pin_boxes(pdirs[n] / 'grt.guide', n, geo, minlev)
        cands.append(dict(candidate_id=f'{n}:default', net=n, kind='default', route_dir=str(pdirs[n])))
        for cd in K.pool_for_net(n, pins, ARGS.trees):
            g = cd['imported']['geometry']
            win = G.window_nets(pmn, [[min(s[0], s[2]), min(s[1], s[3]), max(s[0], s[2]), max(s[1], s[3])] for s in g]
                                + [r for _, _, r in pmn.get(n, [])], margin)
            win[n] = pmn.get(n, [])
            f = F.analyse(win, set(), 0, cd, block)
            cd.update(guides=G.guides_for(g, pins, pb, grid, hl, vl), prompt=F.render(f, case['name'], case['name']),
                      heuristic=f['removed_cpl_um'] - f['new_same_layer_um'], feature=f)
            cands.append(cd)
    (d / 'candidates.json').write_text(json.dumps(dict(case=case['name'], nets=nets, grid=grid, corridor=[hl, vl],
                                                       proxy_block=block, candidates=cands)) + '\n')
    st.info.update(nets=len(nets), candidates=len(cands), eligible_nets=len(eligible), corridor=[hl, vl])


def s3_score(case, out, st):
    import numpy as np
    P = json.loads((out / 's2_candidates/candidates.json').read_text())
    trees = [c for c in P['candidates'] if c['kind'] != 'default']
    rnd = np.random.default_rng(121)
    rows = [dict(candidate_id=c['candidate_id'], net=c['net'], kind=c['kind'], heuristic=c['heuristic'], random=float(rnd.random()))
            for c in trees]
    if uses_llm():
        import hashlib
        adapter = Path(ARGS.adapter) if ARGS.adapter else C.REPO / 'models/llm_v2/adapter'
        # scores of prompts already scored by this adapter (out/<case>/llm_cache.json) are reused: a rerun that only
        # changes routing does not wait for the LLM again
        ad = hashlib.sha256(str(adapter.resolve()).encode())
        for f in sorted(adapter.glob('*')) if adapter.is_dir() else ():
            if f.is_file():
                ad.update(f'{f.name}:{f.stat().st_size}:{int(f.stat().st_mtime)}'.encode())
        ad = ad.hexdigest()[:16]
        cf = out / 'llm_cache.json'
        try:
            cache = json.loads(cf.read_text()) if cf.exists() else {}
        except ValueError:
            cache = {}
        cache = cache if cache.get('adapter') == ad else dict(adapter=ad, scores={})
        key = lambda c: hashlib.sha256(c['prompt'].encode()).hexdigest()
        todo = [c for c in trees if key(c) not in cache['scores']]
        if todo:
            from lib.scorer import Scorer
            print(f'  loading the LLM ({len(todo)} prompts to score'
                  + (f', {len(trees) - len(todo)} scored before' if len(todo) < len(trees) else '') + ') ...', flush=True)
            sc = Scorer(adapter); st.info['model'] = sc.identity
            print(f'  model: {sc.identity["base_model"]} + {Path(sc.identity["adapter"]).parent.name}, {sc.identity["device"]} '
                  f'{sc.identity["dtype"]}, threads {sc.identity["threads"]}, loaded in {sc.identity["load_s"]} s', flush=True)
            for c, s in zip(todo, sc.score([c['prompt'] for c in todo], groups=[c['net'] for c in todo])):
                cache['scores'][key(c)] = s
            st.info['llm_seconds'] = round(sc.seconds, 1)
            try:
                cf.write_text(json.dumps(cache))
            except OSError:
                pass
        else:
            print(f'  LLM scores of all {len(trees)} prompts reused (scored before by the same adapter)', flush=True)
            st.info['llm_seconds'] = 0.
        st.info['llm_reused'] = len(trees) - len(todo)
        for r, c in zip(rows, trees):
            r['llm'] = cache['scores'][key(c)]
        # hybrid: per net, z-scored LLM score + z-scored heuristic (the LLM re-ranks among geometrically similar trees)
        by = {}
        for r in rows:
            by.setdefault(r['net'], []).append(r)
        for rs in by.values():
            for r, a, b in zip(rs, zscore([r['llm'] for r in rs]), zscore([r['heuristic'] for r in rs])):
                r['hybrid'] = a + b
    (st.dir / 'scores.json').write_text(json.dumps(dict(policy=ARGS.policy, rows=rows), indent=1))
    st.info['scored'] = len(rows)


def zscore(xs):
    m = sum(xs) / len(xs); sd = (sum((x - m) ** 2 for x in xs) / len(xs)) ** .5
    return [(x - m) / sd if sd else 0. for x in xs]


def uses_llm():
    return ARGS.policy in ('llm', 'hybrid')


def policy_keys(S):
    """Rankers to compare: the chosen policy first, then the others that have scores."""
    some = next(iter(S.values()), {})
    return [ARGS.policy] + [k for k in ('llm', 'hybrid', 'heuristic', 'random') if k != ARGS.policy and k in some]


def top1(trees, S, key):
    best = {}
    for c in trees:
        s = S[c['candidate_id']][key]
        if c['net'] not in best or s > S[best[c['net']]['candidate_id']][key]:
            best[c['net']] = c
    return best


def s4_route(case, out, st):
    P = json.loads((out / 's2_candidates/candidates.json').read_text())
    S = {r['candidate_id']: r for r in json.loads((out / 's3_score/scores.json').read_text())['rows']}
    trees = [c for c in P['candidates'] if c['kind'] != 'default']
    if ARGS.route == 'all':
        pick = trees
    else:   # the policy's best tree per net; with --compare also the other rankers' best trees (each measured alone)
        keys = policy_keys(S) if ARGS.compare else [ARGS.policy]
        seen = {}
        for k in keys:
            best = top1(trees, S, k)
            for n in P['nets']:
                if n in best:
                    seen.setdefault(best[n]['candidate_id'], best[n])
        pick = list(seen.values())
        st.info['rankers'] = keys
    base_def = out / 's1_import/base.def'
    # built-in router: every tree is routed once per variant -- its pin-layer wiring kept / trimmed (--pin-layer) and,
    # when asked, with the router's coupling cost (--cc-weight); s5 keeps the best route of each tree
    vs = variants(case)
    jobs = [(i, c, st.dir / 'runs' / (f'{i:03d}_{safe(c["candidate_id"])}' + vsuffix(pm, w, L)), (pm, w, L))
            for i, c in enumerate(pick) for pm, w, L in vs]
    # a route left by an interrupted run is reused only when it was made the same way (router code, its settings,
    # the layout, the LEFs, the tree); anything else is routed and measured again
    same = dict(code=code_hashes()['s1_import'], env={k: os.environ.get(k, '') for k in ROUTER_ENV}, def_sha256=C.sha256(base_def),
                lefs=[C.sha256(l) for l in case['lefs']], router=case.get('router'), layers=case['layers'])

    def one(job):
        i, c, rd, (pm, w, L) = job
        key = dict(same, net=c['net'], guides=c['guides'], pin_layer=pm, cc_weight=w, route_layers=L)
        jf = rd / 'job.json'
        try:
            old = json.loads(jf.read_text()) if jf.exists() else None
        except ValueError:
            old = None
        if (old == json.loads(json.dumps(key)) and (rd / 'out.def').exists() and (rd / 'route.log').exists()
                and 'FLOW_DONE' in (rd / 'route.log').read_text(errors='replace')):
            return rd
        for f in ('out.def', 'route.log', 'drc.rpt', 'out.spef', 'geo.json', 'metrics.json', 'extract.log', 'export.log', 'job.json'):
            if (rd / f).exists():
                (rd / f).unlink()
        route_job(case, base_def, [c['net']], 'guide', rd, {c['net']: c['guides']}, env=venv(pm, w, L))
        jf.write_text(json.dumps(key)); return rd
    failures = []
    with ThreadPoolExecutor(ARGS.jobs) as ex:
        futs = [(j, ex.submit(one, j)) for j in jobs]
        for (i, c, rd, (pm, w, L)), fu in futs:
            try:
                fu.result()
            except C.StageError as e:
                failures.append(dict(candidate_id=c['candidate_id'], pin_layer=pm, cc_weight=w, route_layers=L, error=str(e).splitlines()[0],
                                     log=str(rd / 'route.log')))
    routed = [dict(candidate_id=c['candidate_id'], net=c['net'], kind=c['kind'], dir=str(rd), pin_layer=pm, cc_weight=w, route_layers=L)
              for i, c, rd, (pm, w, L) in jobs if (rd / 'out.def').exists()]
    routed += [dict(candidate_id=c['candidate_id'], net=c['net'], kind='default', dir=c['route_dir'], pin_layer='keep', cc_weight=0.)
               for c in P['candidates'] if c['kind'] == 'default']
    (st.dir / 'routed.json').write_text(json.dumps(dict(routed=routed, failures=failures), indent=1))
    st.info.update(routed=len(routed), failures=len(failures), variants=' '.join(vlabel(pm, w, L) for pm, w, L in vs))
    if failures:
        logs = [f['log'] for f in failures]
        diag = route_diagnosis(logs, st.dir / 'diagnosis.txt') or route_errors(logs)
        if len(failures) == len(jobs):
            raise C.StageError(f'every guided route failed ({len(failures)}); first log: {failures[0]["log"]}\n'
                               f'  first error: {failures[0]["error"][:1500]}\n{diag}')
        print(f'  note: {len(failures)} of {len(jobs)} guided route(s) failed (first log: {failures[0]["log"]})\n{diag}')


def strip_obs(src, dst, layers=None):
    """copy of a LEF without the cell OBS geometry on these layers (None: every layer) -> number of shapes removed"""
    lines = Path(src).read_text(errors='replace').splitlines(keepends=True)
    out, n, i = [], 0, 0
    while i < len(lines):
        if lines[i].strip().upper() != 'OBS':
            out.append(lines[i]); i += 1; continue
        j = i + 1
        while j < len(lines) and lines[j].strip().upper() != 'END':
            j += 1
        groups = [[None, []]]   # [layer, statements]
        for s in re.split(r'(?<=;)', ''.join(lines[i + 1:j])):
            tok = s.split()
            if not tok:
                continue
            if tok[0].upper() == 'LAYER':
                groups.append([tok[1] if len(tok) > 1 else None, []])
            groups[-1][1].append(' '.join(tok))
        keep = []
        for lay, st in groups:
            geo = sum(1 for s in st if s.split()[0].upper() in ('RECT', 'POLYGON', 'PATH', 'VIA'))
            if lay is not None and (layers is None or lay in layers):
                n += geo
            else:
                keep += st
        if any(s.split()[0].upper() != 'LAYER' for s in keep):
            ind = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
            out += [lines[i]] + [f'{ind}  {s}\n' for s in keep] + [lines[j] if j < len(lines) else f'{ind}END\n']
        i = j + 1
    if n:   # only a LEF that changes is copied (the disk may be nearly full)
        Path(dst).write_text(''.join(out))
    return n


def check_obs(case, out, which):
    """A/B test of the failed guided routes: the same net, guide and router, once as is and once with the LEF cell OBS
    on a layer (default: the lowest routing layer) removed, with every OBS removed and without the DEF BLOCKAGES"""
    rl = C.lef_routing_layers(case['lefs'])
    lay = rl[:1] if which in (None, 'auto') else [next((x for x in rl if x.lower() == w.lower()), w) for w in re.split(r'[,\s]+', which) if w]
    d = out / 'check_obs'; d.mkdir(parents=True, exist_ok=True)
    base_def = out / 's1_import/base.def'
    if not base_def.exists():
        print(f'ERROR: {base_def} is missing; run the flow up to s4_route first'); return 2
    rj = out / 's4_route/routed.json'
    fails = [Path(f['log']).parent for f in json.loads(rj.read_text())['failures']] if rj.exists() else []
    if not fails:
        fails = sorted(p for p in (out / 's4_route/runs').glob('*') if p.is_dir() and not (p / 'out.def').exists()) \
            if (out / 's4_route/runs').exists() else []
    fails = [p for p in fails if (p / 'targets.guide').exists()][:2]
    if not fails:
        print(f'ERROR: no failed guided route with a guide file under {out / "s4_route/runs"}'); return 2
    print(f'check-obs: router {case["router"]}, routing layers {" ".join(rl)}; removing the LEF cell OBS on {"/".join(lay)}')
    # what the LEF OBS is: shapes per layer, cells almost fully covered
    lefs = {}
    for tag, layers in ((f'no OBS on {"/".join(lay)}', set(lay)), ('no OBS at all', None)):
        ld = d / ('lef_' + safe(tag)); ld.mkdir(exist_ok=True)
        got = []; nrm = 0
        for i, l in enumerate(case['lefs']):
            p = ld / f'{i}_{Path(l).name}'
            k = strip_obs(l, p, layers); nrm += k
            got.append(str(p) if k else l)
        lefs[tag] = (got, nrm)
    print(f'  LEF cell OBS shapes on {"/".join(lay)}: {lefs[list(lefs)[0]][1]}; on every layer: {lefs["no OBS at all"][1]}')
    try:
        sys.path.insert(0, str(C.FLOW / 'lib'))
        import router as RT
        T = RT.Tech(case['lefs']); D = RT.Design(str(base_def), T); A = RT.obs_audit(D)
        for l in lay:
            cv = A['cov'].get(l, {})
            full = sorted(m for m, v in cv.items() if v >= .9)
            print(f'  {l}: {len(cv)} cell type(s) have OBS there, {len(full)} of them covered >= 90%'
                  + (f' ({", ".join(full[:8])}{" ..." if len(full) > 8 else ""})' if full else ''))
        print(f'  connected pins lying under their own cell\'s OBS: {len(A["under"])} of {A["pins"]}'
              + (f' (e.g. {", ".join(A["under"][:4])})' if A['under'] else ''))
    except Exception as e:   # noqa: BLE001  (the audit is extra evidence; the A/B below is the test)
        print(f'  (OBS audit skipped: {str(e)[:150]})')
    defs = {'as is': base_def}
    t = base_def.read_text(errors='replace')
    m = re.search(r'^\s*BLOCKAGES\b.*?^\s*END\s+BLOCKAGES\b[^\n]*\n', t, re.M | re.S)
    if m and re.search(r'-\s*LAYER\b', m.group(0)):
        (d / 'no_blockages.def').write_text(t[:m.start()] + t[m.end():]); defs['no DEF BLOCKAGES'] = d / 'no_blockages.def'
    variants = [('as is', case['lefs'], base_def)] + [(k, v[0], base_def) for k, v in lefs.items() if v[1]]
    if lefs['no OBS at all'][1] == lefs[list(lefs)[0]][1]:
        variants = [v for v in variants if v[0] != 'no OBS at all']
    if 'no DEF BLOCKAGES' in defs:
        variants.append(('no DEF BLOCKAGES', case['lefs'], defs['no DEF BLOCKAGES']))
    old = os.environ.get('ROUTER_DROP_OBS'); os.environ['ROUTER_DROP_OBS'] = 'off'   # the built-in router drops nothing itself

    def one(job):
        rd, (tag, lf, df) = job
        txt = (rd / 'targets.guide').read_text(errors='replace').splitlines()
        net = txt[0].strip(); rects = [tuple(x.split()[:5]) for x in txt[2:] if len(x.split()) >= 5]
        sd = d / 'runs' / f'{rd.name}__{safe(tag)}'
        for f in ('out.def', 'route.log'):
            if (sd / f).exists():
                (sd / f).unlink()
        try:
            route_job(dict(case, lefs=lf), df, [net], 'guide', sd, {net: rects})
            drc = sd / 'drc.rpt'
            nv = len([x for x in drc.read_text().splitlines() if x.strip()]) if drc.exists() and case['router'] == 'builtin' else None
            return net, tag, 'routed' + (f' ({nv} self-check violation(s))' if nv else ''), sd
        except Exception as e:   # noqa: BLE001
            lg = sd / 'route.log'; L = lg.read_text(errors='replace').splitlines() if lg.exists() else []
            er = next((x.strip() for x in L if re.search(r'\[ERROR|^Error|FLOW_ERROR', x.strip())), str(e).splitlines()[0])
            lim = f' [search limit hit in {er.count("[SEARCH LIMIT")} attempt(s)]' if '[SEARCH LIMIT' in er else ''
            return net, tag, 'FAILED: ' + er[:260] + lim, sd
    jobs = [(rd, v) for rd in fails for v in variants]
    try:
        with ThreadPoolExecutor(ARGS.jobs) as ex:
            res = list(ex.map(one, jobs))
    finally:
        if old is None:
            os.environ.pop('ROUTER_DROP_OBS', None)
        else:
            os.environ['ROUTER_DROP_OBS'] = old
    rows = []; ok = {}
    for net, tag, r, sd in res:
        rows.append(f'  {net:<28} {tag:<22} {r}   ({sd / "route.log"})'); ok.setdefault(tag, []).append(r.startswith('routed'))
    pas = {k: all(v) for k, v in ok.items()}; some = {k: any(v) for k, v in ok.items()}
    lt = f'no OBS on {"/".join(lay)}'
    if some.get('as is'):
        verdict = 'NOT REPRODUCED: the guided route passes as is now (the earlier failure came from something else, e.g. a timeout)'
    elif some.get(lt):
        verdict = (f'CONFIRMED: the LEF cell OBS on {"/".join(lay)} blocks these nets: the same net, guide and router fail with it '
                   f'and route without it. The flow can ignore it: --drop-obs {",".join(lay)} (or the default auto, which ignores '
                   'only the OBS over the blocked pins)')
    elif some.get('no OBS at all'):
        verdict = (f'OBS, but not only on {"/".join(lay)}: the nets route only when every cell OBS is removed '
                   '(try --check-obs with other layers to find which)')
    elif some.get('no DEF BLOCKAGES'):
        verdict = 'DEF BLOCKAGES: the nets route once the DEF routing blockages are removed (--drop-obs blockage)'
    else:
        verdict = ('NOT THE OBS: these nets fail even with every LEF cell OBS' + (' and DEF blockage' if 'no DEF BLOCKAGES' in ok else '')
                   + ' removed, so the OBS is not what stops them; the cause is in the error above')
    rep = '\n'.join(['  net                          variant                result'] + rows + ['', '  ' + verdict])
    print(rep); (d / 'report.txt').write_text(rep + '\n')
    print(f'  report: {d / "report.txt"}')
    return 0


def variants(case):
    """how s4 routes each tree: [(pin-layer way, router coupling weight, layer limit)] -- the pin-layer wiring kept and
    each way of --pin-layer, each with every --cc-weight and every --route-layers limit (built-in router; OpenROAD: one
    route). s5 keeps the best route of each tree (valid first, then U)."""
    if case.get('router') != 'builtin':
        return [('keep', 0., 0)]
    pms = list(dict.fromkeys(['keep'] + [m for m in ARGS.pin_layer.split(',') if m]))
    return [(pm, w, L) for L in layer_limits() for w in cc_weights() for pm in pms]


def layer_limits():
    """--route-layers as a list of ints (0 = every signal layer)"""
    return list(dict.fromkeys(int(x) for x in str(ARGS.route_layers).split(',') if x.strip() != '')) or [0]


def cc_weights():
    return list(dict.fromkeys(float(x) for x in str(ARGS.cc_weight).split(',') if x.strip() != ''))


def vlabel(pm, w, L=0):
    return pm + (f'+cc{w:g}' if w else '') + (f'/L{L}' if L else '')


def vsuffix(pm, w, L=0):
    return ('' if pm == 'keep' else '__pin_' + pm) + (f'__cc{w:g}' if w else '') + (f'__L{L}' if L else '')


def venv(pm, w, L=0):
    return dict(ROUTER_PIN_LAYER=pm, ROUTER_CC_WEIGHT=f'{float(w or 0):g}', ROUTER_MAX_LAYERS=str(int(L or 0)))


def layout_spacing(case):
    """{layer: um} the spacing the layout itself uses where it is smaller than the LEF number (--spacing layout,
    built-in router; see router.layout_spacing)"""
    if case.get('router') != 'builtin' or ARGS.spacing != 'layout':
        return {}
    sys.path.insert(0, str(C.FLOW / 'lib'))
    import router as RT
    os.environ['ROUTER_SPACING'] = ''
    return RT.layout_spacing(RT.Design(str(case['def']), RT.Tech(case['lefs'])))


def route_how(log):
    """what a built-in route really did (route.log): the pin-layer way used (a trim falls back to keep when no route is
    found that way) and how much pin-layer wire it removed"""
    try:
        t = Path(log).read_text(errors='replace')
    except OSError:
        return {}
    m = re.search(r'\bpin layer (keep|trim-safe|trim|between-cells|all): ', t)
    g = re.search(r'trimmed \((?:trim|trim-safe)\): (\d+) stretch\(es\) on (\d+) wire\(s\) removed, ([\d.]+) um', t)
    d = {}
    if m:
        d['pin_layer_used'] = m.group(1)
    elif 'full rip-up not possible' not in t and 'FLOW_DONE' in t:
        d['pin_layer_used'] = 'full rip-up'
    if g:
        d.update(trim_stretches=int(g.group(1)), trim_wires=int(g.group(2)), trim_um=float(g.group(3)))
    b = re.search(r'; (\d+) more stretch\(es\) not cut, ([\d.]+) um', t)
    if b:
        d.update(trim_back=int(b.group(1)), trim_back_um=float(b.group(2)))
    return d


RELAX_LEVELS = ['none', 'abstract', 'spacing', 'all']
PIN_WAYS = ('keep', 'trim-safe', 'trim', 'between-cells', 'all')


def pin_layer_arg(v):
    ws = [x.strip() for x in v.split(',') if x.strip()]
    bad = [x for x in ws if x not in PIN_WAYS]
    if bad or not ws:
        raise argparse.ArgumentTypeError(f'{v}: use a comma list of {", ".join(PIN_WAYS)}')
    return ','.join(ws)
ROUTER_ENV = ('ROUTER_DROP_OBS', 'ROUTER_PIN_LAYER', 'ROUTER_CC_WEIGHT', 'ROUTER_MODE', 'ROUTER_PIN_SNAP', 'ROUTER_MAX_EXPAND',
              'ROUTER_MAX_LAYERS', 'ROUTER_SPACING')


def viol_kind(v):
    """'Short|MetSpc' + ' vs ' + what it hits (net, special, pin, obs, iopin, blockage; net when the report says
    nothing, e.g. OpenROAD's own)"""
    m = re.search(r'obstacle:(net|special|pin|obs|iopin|blockage):', v[1] or '')
    return f'{v[0] or "?"} vs {m.group(1) if m else "net"}'


def relaxed(kind, level):
    """is a new violation of this kind tolerated at this --drc-relax level? abstract: clashes with other cells' LEF
    pins / OBS (abstracts that may not match the layout); spacing: also every spacing (MetSpc) violation; all: every
    violation (only connected and no other net changed then count)"""
    typ, what = kind.split(' vs ')
    if level == 'all':
        return True
    if level in ('abstract', 'spacing') and what in ('pin', 'obs'):
        return True
    return level == 'spacing' and typ == 'MetSpc'


def s5_extract(case, out, st):
    b = out / 's1_import'
    base = json.loads((b / 'baseline.json').read_text()); base_sp = spef.read(b / 'base.spef'); ref = def_nets(b / 'base.def')
    R = json.loads((out / 's4_route/routed.json').read_text())['routed']
    known = known_violations(case, out)

    def one(r):
        rd = Path(r['dir']); m = dict(r)
        try:
            if not (rd / 'out.spef').exists():
                extract_job(case, rd / 'out.def', rd / 'out.spef', rd / 'extract.log')
            if not (rd / 'geo.json').exists():
                export_job(case, rd / 'out.def', rd / 'geo.json', rd / 'export.log')
        except C.StageError as e:
            m.update(valid=False, error=str(e).splitlines()[0]); return m
        geo = json.loads((rd / 'geo.json').read_text()); sp = spef.read(rd / 'out.spef'); n = r['net']
        viol = G.violations(rd / 'drc.rpt'); new_viol = [v for v in viol if v not in known]
        new_nets = def_nets(rd / 'out.def')
        changed = sorted(x for x in ref if x != n and ref[x] != new_nets.get(x))
        m.update(design_metrics(geo, sp))
        m.update(target_routed=geo['nets'][n]['routed'], new_violations=len(new_viol), known_violations=len(viol) - len(new_viol),
                 other_nets_changed=len(changed), net_cc_before_fF=base_sp['per_net_cc'].get(n, 0.), net_cc_after_fF=sp['per_net_cc'].get(n, 0.),
                 design_dcc_fF=sp['total_cc'] - base['cc_fF'])
        # validity at each --drc-relax level (all four kept; 'valid' is the chosen one)
        kinds = [viol_kind(v) for v in new_viol]
        m['new_violation_kinds'] = {k: kinds.count(k) for k in sorted(set(kinds))}
        ok = bool(m['target_routed'] and not changed)
        m['valid_by_level'] = {lv: bool(ok and not [k for k in kinds if not relaxed(k, lv)]) for lv in RELAX_LEVELS}
        m['valid'] = m['valid_by_level'][ARGS.drc_relax]
        m['U'] = C.utility(m, base)
        m.update(route_how(rd / 'route.log'))
        (rd / 'metrics.json').write_text(json.dumps(m, indent=1))
        return m
    with ThreadPoolExecutor(ARGS.jobs) as ex:
        rows = list(ex.map(one, R))
    # a tree routed both with its pin-layer wiring kept and rerouted: the better route counts (valid first, then U)
    by = {}
    for m in rows:
        by.setdefault(m['candidate_id'], []).append(m)
    good = lambda m: (bool(m.get('valid')), sum(1 for v in (m.get('valid_by_level') or {}).values() if v), m.get('U', -1e9))
    rows = []
    for cid, ms in by.items():
        b = dict(max(ms, key=good))
        if len(ms) > 1:
            b['variants'] = [dict(pin_layer=m.get('pin_layer'), cc_weight=m.get('cc_weight', 0.), route_layers=m.get('route_layers', 0),
                                  pin_layer_used=m.get('pin_layer_used'),
                                  trim_um=m.get('trim_um', 0.), trim_back=m.get('trim_back', 0), trim_back_um=m.get('trim_back_um', 0.),
                                  new_violation_kinds=m.get('new_violation_kinds'), valid=m.get('valid'), valid_by_level=m.get('valid_by_level'), U=m.get('U'),
                                  new_violations=m.get('new_violations'), net_cc_after_fF=m.get('net_cc_after_fF'), wl_um=m.get('wl_um'),
                                  vias=m.get('vias'), dir=m['dir']) for m in ms]
        rows.append(b)
    st.info['pin_layer_rerouted_chosen'] = sum(1 for m in rows if m.get('pin_layer') not in (None, 'keep'))
    ch = {}
    for m in rows:
        if m['kind'] != 'default':
            k = vlabel(m.get('pin_layer') or 'keep', m.get('cc_weight', 0.), m.get('route_layers', 0)); ch[k] = ch.get(k, 0) + 1
    st.info['chosen_variant'] = ch
    (st.dir / 'measurements.json').write_text(json.dumps(dict(baseline=base, rows=rows), indent=1))
    st.info.update(measured=len(rows), valid=sum(bool(r.get('valid')) for r in rows), drc_relax=ARGS.drc_relax)
    st.info['valid_by_level'] = {lv: sum(1 for r in rows if (r.get('valid_by_level') or {}).get(lv)) for lv in RELAX_LEVELS}


def s6_apply(case, out, st):
    """Commit reroutes into one layout: for each net take the policy's top-scored routed tree, keep only those whose
    single-net U > 0, then reroute them one after another on the evolving DEF (largest U first). A step is kept when it
    is legal against the current layout and improves U again; otherwise it is skipped. Output: final.def / final.spef."""
    d = st.dir; b = out / 's1_import'
    M = json.loads((out / 's5_extract/measurements.json').read_text()); base = M['baseline']
    S = {r['candidate_id']: r for r in json.loads((out / 's3_score/scores.json').read_text())['rows']}
    cand = {c['candidate_id']: c for c in json.loads((out / 's2_candidates/candidates.json').read_text())['candidates']}
    key = ARGS.policy
    opts = {}   # net -> the trees to try, best first (the next one is tried when one is rejected while combining)
    if ARGS.route == 'all':   # the policy's valid trees per net, best-scored first
        for r in M['rows']:
            if r['kind'] != 'default' and r.get('valid') and r['U'] > 0:
                opts.setdefault(r['net'], []).append(r)
        for n in opts:
            opts[n].sort(key=lambda r: -S[r['candidate_id']][key])
            opts[n] = opts[n][:max(1, ARGS.apply_tries)]
    else:   # the policy's top tree per net (other rankers' picks, routed for --compare, are not used here)
        meas = {r['candidate_id']: r for r in M['rows']}
        for n, c in top1([c for c in cand.values() if c['kind'] != 'default'], S, key).items():
            r = meas.get(c['candidate_id'])
            if r and r.get('valid') and r['U'] > 0:
                opts[n] = [r]
    if ARGS.apply_default:   # the router's own reroute of a net (s2), tried after the policy's trees when it is valid
        for r in M['rows']:
            if r['kind'] == 'default' and r.get('valid') and r['U'] > 0:
                opts.setdefault(r['net'], []).append(r)
    order = sorted(opts, key=lambda n: -opts[n][0]['U'])
    known = known_violations(case, out)
    base_sp = spef.read(b / 'base.spef'); base_geo = json.loads((b / 'geo.json').read_text())
    cur_def, cur_spef, cur_m, cur_sp, cur_nets = b / 'base.def', b / 'base.spef', dict(base), base_sp, def_nets(b / 'base.def')
    cur_geo = base_geo
    steps = []; i = 0
    for n in order:
        for t, r in enumerate(opts[n]):
            sd = d / 'steps' / (f'{i:02d}_{safe(n)}' + ('' if t == 0 else f'_try{t + 1}')); i += 1
            rec = dict(step=i - 1, net=n, try_=t + 1, candidate_id=r['candidate_id'], kind=r['kind'], single_U=r['U'], dir=str(sd),
                       pin_layer=r.get('pin_layer') or 'keep', cc_weight=r.get('cc_weight', 0.), route_layers=r.get('route_layers', 0))
            try:
                if r['kind'] == 'default':   # no tree: the router picks the path itself, the same way as in s2
                    route_job(case, cur_def, [n], 'default', sd)
                else:
                    route_job(case, cur_def, [n], 'guide', sd, {n: cand[r['candidate_id']]['guides']},
                              env=venv(r.get('pin_layer') or 'keep', r.get('cc_weight', 0.), r.get('route_layers', 0)))
                extract_job(case, sd / 'out.def', sd / 'out.spef', sd / 'extract.log')
                export_job(case, sd / 'out.def', sd / 'geo.json', sd / 'export.log')
            except C.StageError as e:
                rec.update(accepted=False, reason=str(e).splitlines()[0]); steps.append(rec); continue
            geo = json.loads((sd / 'geo.json').read_text()); sp = spef.read(sd / 'out.spef'); m = design_metrics(geo, sp)
            all_new = [v for v in G.violations(sd / 'drc.rpt') if v not in known]
            new_viol = [v for v in all_new if not relaxed(viol_kind(v), ARGS.drc_relax)]
            tol = [viol_kind(v) for v in all_new if relaxed(viol_kind(v), ARGS.drc_relax)]
            new_nets = def_nets(sd / 'out.def')
            changed = sorted(x for x in cur_nets if x != n and cur_nets[x] != new_nets.get(x))
            step_u = C.utility(m, cur_m)
            why = [w for w, bad in [('target not routed', not geo['nets'][n]['routed']),
                                    (f'{len(new_viol)} new DRC violation(s) ({", ".join(sorted(set(viol_kind(v) for v in new_viol)))})', new_viol),
                                    (f'{len(changed)} other net(s) changed', changed), (f'no further gain (step U {step_u:+.4f})', step_u <= 0)] if bad]
            rec.update(accepted=not why, reason=', '.join(why), step_U=step_u, tolerated_violations={k: tol.count(k) for k in set(tol)}, **m)
            rec.update(route_how(sd / 'route.log'))
            steps.append(rec)
            if not why:
                cur_def, cur_spef, cur_m, cur_sp, cur_nets, cur_geo = sd / 'out.def', sd / 'out.spef', m, sp, new_nets, geo
                break
    ftxt = Path(cur_def).read_text(errors='replace'); flow_vias = []
    if case.get('router') == 'builtin':   # vias the flow made: defined in the DEF too, so it reads with the original LEFs
        try:
            sys.path.insert(0, str(C.FLOW / 'lib'))
            import router as RT
            ftxt, flow_vias = RT.add_flow_vias(ftxt, RT.Tech(case['lefs']))
        except Exception as e:   # noqa: BLE001
            print(f'  note: could not add the flow-made vias to the VIAS of final.def ({str(e)[:200]})')
    (d / 'final.def').write_text(ftxt); (d / 'final.spef').write_bytes(Path(cur_spef).read_bytes())
    st.info['flow_vias'] = flow_vias
    acc = [s for s in steps if s['accepted']]
    nwl = lambda g, n: g['nets'].get(n, {}).get('wl_dbu', 0) / g['dbu']
    nets = [dict(net=s['net'], candidate_id=s['candidate_id'], cc_before_fF=base_sp['per_net_cc'].get(s['net'], 0.),
                 cc_after_fF=cur_sp['per_net_cc'].get(s['net'], 0.), wl_before_um=nwl(base_geo, s['net']),
                 wl_after_um=nwl(cur_geo, s['net']), try_=s['try_'], pin_layer=s.get('pin_layer'), cc_weight=s.get('cc_weight', 0.),
                 pin_layer_used=s.get('pin_layer_used'), trim_um=s.get('trim_um', 0.), route_layers=s.get('route_layers', 0)) for s in acc]
    queue = order
    rel = lambda a, z: 100. * (a - z) / z if z else 0.
    summ = dict(policy=ARGS.policy, key_metrics=key_metrics(case, out, nets, cur_sp), baseline={k: base[k] for k in ('cc_fF', 'wl_um', 'vias')}, final=cur_m, U=C.utility(cur_m, base),
                cc_change_pct=rel(cur_m['cc_fF'], base['cc_fF']), wl_change_pct=rel(cur_m['wl_um'], base['wl_um']),
                via_change=cur_m['vias'] - base['vias'], tried=len(queue), attempts=len(steps), accepted=len(acc), nets=nets, drc_relax=ARGS.drc_relax,
                tolerated_violations=sum(sum(s.get('tolerated_violations', {}).values()) for s in acc),
                final_def=str(d / 'final.def'), final_spef=str(d / 'final.spef'), steps=steps,
                wire_by_net=wire_by_net(base_geo, cur_geo, set(json.loads((out / 's2_candidates/candidates.json').read_text())['nets']),
                                        {x['net'] for x in nets}))
    (d / 'apply.json').write_text(json.dumps(summ, indent=1))
    st.info.update(tried=len(queue), attempts=len(steps), accepted=len(acc), cc_before_fF=round(base['cc_fF'], 3), cc_after_fF=round(cur_m['cc_fF'], 3),
                   cc_change_pct=round(summ['cc_change_pct'], 2), drc_relax=ARGS.drc_relax, tolerated_violations=summ['tolerated_violations'])


def key_metrics(case, out, nets, final_sp=None):
    """Headline metrics: the rerouted nets, the target set (nets the flow examined: top coupling or --nets), worst net."""
    rel = lambda a, z: 100. * (a - z) / z if z else 0.
    base_sp = spef.read(out / 's1_import/base.spef'); final_sp = final_sp or spef.read(out / 's6_apply/final.spef')
    pool = json.loads((out / 's2_candidates/candidates.json').read_text())['nets']
    tb = {n: base_sp['per_net_cc'].get(n, 0.) for n in pool}; ta = {n: final_sp['per_net_cc'].get(n, 0.) for n in pool}
    rb, ra = sum(x['cc_before_fF'] for x in nets), sum(x['cc_after_fF'] for x in nets)
    per = sorted(rel(x['cc_after_fF'], x['cc_before_fF']) for x in nets if x['cc_before_fF'])
    wb = max(tb, key=tb.get) if tb else None; wa = max(ta, key=ta.get) if ta else None
    return dict(
        rerouted_nets=dict(n=len(nets), cc_before_fF=rb, cc_after_fF=ra, change_pct=rel(ra, rb),
                           median_net_change_pct=per[len(per) // 2] if per else None,
                           nets_freed=sum(x['cc_after_fF'] <= .01 * x['cc_before_fF'] for x in nets)),
        target_nets=dict(n=len(pool), cc_before_fF=sum(tb.values()), cc_after_fF=sum(ta.values()),
                         change_pct=rel(sum(ta.values()), sum(tb.values())), selection=case.get('net_regex') or f'top {len(pool)} by coupling'),
        worst_net=dict(before=[wb, tb.get(wb, 0.)], after=[wa, ta.get(wa, 0.)]))


def print_wire_by_net(A):
    W = A.get('wire_by_net')
    if W is None:
        return
    b, f = A['baseline'], A['final']; tot = f['wl_um'] - b['wl_um']
    print('')
    print(f'=== wire length by net: every net whose wire or vias changed, largest decrease first (rows add up to the design total) ===')
    print(f'  {"net":20s} {"role":6s} {"wire before -> after (um)":>26s} {"change":>9s} {"share":>6s} {"vias":>11s}   change per layer (um)')
    for x in W:
        dw = x['wl_after_um'] - x['wl_before_um']
        sh = f'{100. * dw / tot:5.0f}%' if abs(tot) > 1e-9 else '    -'
        lay = '  '.join(f'{l} {v[1] - v[0]:+.2f}' for l, v in x['by_layer'].items())
        print(f'  {x["net"][:20]:20s} {x["role"]:6s} {x["wl_before_um"]:11.2f} -> {x["wl_after_um"]:10.2f} {dw:+9.2f} {sh} '
              f'{x["vias_before"]:4d} -> {x["vias_after"]:<4d}   {lay}')
    sw = sum(x['wl_after_um'] - x['wl_before_um'] for x in W); sv = sum(x['vias_after'] - x['vias_before'] for x in W)
    print(f'  {"sum of the rows":27s} {sw:+30.2f}        {sv:+5d} vias')
    print(f'  {"design total":27s} {tot:+30.2f}        {f["vias"] - b["vias"]:+5d} vias   '
          f'({b["wl_um"]:.1f} -> {f["wl_um"]:.1f} um, {A["wl_change_pct"]:+.2f}%; roles: kept = rerouted and kept, '
          f'target = examined but not kept, other = not examined)')


def load_apply(case, out):
    ap = out / 's6_apply/apply.json'
    if not ap.exists():
        return None
    A = json.loads(ap.read_text())
    if 'key_metrics' not in A:   # outputs written before the headline metrics existed
        A['key_metrics'] = key_metrics(case, out, A['nets']); ap.write_text(json.dumps(A, indent=1))
    return A


def s7_report(case, out, st):
    from statistics import mean
    M = json.loads((out / 's5_extract/measurements.json').read_text()); base = M['baseline']; rows = M['rows']
    S = {r['candidate_id']: r for r in json.loads((out / 's3_score/scores.json').read_text())['rows']}
    pol = ARGS.policy
    trees = [r for r in rows if r['kind'] != 'default']; dflt = {r['net']: r for r in rows if r['kind'] == 'default'}
    lines = [f'# Coupling report: {case["name"]}', '',
             f'Baseline: total coupling {base["cc_fF"]:.3f} {CU}, wire length {base["wl_um"]:.1f} um, vias {base["vias"]}, '
             f'{base["instances"]} instances, {base["signal_nets"]} signal nets.', '']
    if CU != 'fF':
        lines += ['Coupling is the geometric proxy (no OpenRCX rules file for this technology): um that a net runs '
                  'parallel to another net on the same layer within 2 routing pitches. Reroutes, DRC and the other-net '
                  'checks are real (OpenROAD); for fF, extract the input DEF and s6_apply/final.def with your extractor '
                  'or pass --rules FILE.', '']
    A = load_apply(case, out)
    if A:
        f = A['final']; K = A['key_metrics']; r, t = K['rerouted_nets'], K['target_nets']
        wb, wa = K['worst_net']['before'], K['worst_net']['after']
        med = f'{r["median_net_change_pct"]:+.1f}%' if r['median_net_change_pct'] is not None else '—'
        lines += ['## Before / after (s6_apply: accepted reroutes combined in one layout)', '',
                  '| key metric | before | after | change |', '|---|---:|---:|---:|',
                  f'| **coupling of the {r["n"]} rerouted nets ({CU})** | {r["cc_before_fF"]:.3f} | {r["cc_after_fF"]:.3f} | **{r["change_pct"]:+.2f}%** |',
                  f'| coupling of the {t["n"]} target nets ({t["selection"]}) ({CU}) | {t["cc_before_fF"]:.3f} | {t["cc_after_fF"]:.3f} | {t["change_pct"]:+.2f}% |',
                  f'| worst target net ({CU}) | {wb[1]:.3f} `{wb[0]}` | {wa[1]:.3f} `{wa[0]}` | {100. * (wa[1] - wb[1]) / wb[1] if wb[1] else 0.:+.2f}% |',
                  f'| design total coupling ({CU}) | {base["cc_fF"]:.3f} | {f["cc_fF"]:.3f} | {A["cc_change_pct"]:+.2f}% |',
                  f'| wire length (um) | {base["wl_um"]:.1f} | {f["wl_um"]:.1f} | {A["wl_change_pct"]:+.2f}% |',
                  f'| vias | {base["vias"]} | {f["vias"]} | {A["via_change"]:+d} |', '',
                  f'Rerouted nets: median per-net change {med}, {r["nets_freed"]} of {r["n"]} nets lose ≥99% of their coupling. '
                  'Design total includes nets the flow does not touch (e.g. long chip-level IO lines), so it is a context row.', '',
                  f'U = {A["U"]:+.4f}. {A["accepted"]} of {A["tried"]} candidate reroutes accepted. Final layout: `{A["final_def"]}` '
                  f'(SPEF `{A["final_spef"]}`).', '']
        if A['nets']:
            lines += [f'| rerouted net | coupling before → after ({CU}) | change |', '|---|---|---:|']
            lines += [f'| {x["net"]} | {x["cc_before_fF"]:.2f} → {x["cc_after_fF"]:.2f} | {pct(x)} |' for x in A['nets']]
            lines += ['']
        sk = [s for s in A['steps'] if not s['accepted']]
        if sk:
            lines += ['Skipped while combining: ' + '; '.join(f'{s["net"]} ({s["reason"]}, `{s["dir"]}`)' for s in sk), '']
    lines += ['## Single-net reroutes (each measured alone against the baseline)', '',
              f'Policy `{ARGS.policy}`, route mode `{ARGS.route}`. One net rerouted per row (OpenROAD ECO), measured by '
              f'{"OpenRCX" if CU == "fF" else "the geometric coupling proxy"}.', '',
             f'| net | candidate | valid | net CC before → after ({CU}) | design ΔCC ({CU}) | U | router default: net CC after / U |',
             '|---|---|---|---|---:|---:|---|']
    shown = trees if ARGS.route != 'all' else sorted(trees, key=lambda r: -S[r['candidate_id']].get(pol, 0))
    for r in shown:
        d = dflt.get(r['net'], {})
        dtxt = f'{d.get("net_cc_after_fF", float("nan")):.2f} / {d.get("U", float("nan")):+.4f}' if d.get('valid') else 'invalid'
        if r.get('error'):
            lines.append(f'| {r["net"]} | {r["candidate_id"]} | ERROR | {r["error"]} | | | {dtxt} |'); continue
        lines.append(f'| {r["net"]} | {r["kind"]} | {"yes" if r["valid"] else "no"} | {r["net_cc_before_fF"]:.2f} → {r["net_cc_after_fF"]:.2f} '
                     f'| {r["design_dcc_fF"]:+.3f} | {r["U"]:+.4f} | {dtxt} |')
    v = [r for r in trees if r.get('valid')]
    summ = dict(case=case['name'], policy=ARGS.policy, route=ARGS.route, baseline=base, routed=len(trees), valid=len(v),
                improved=sum(r['U'] > 0 for r in v), mean_U=mean(r['U'] for r in v) if v else None,
                net_cc_before_fF=sum(r['net_cc_before_fF'] for r in v), net_cc_after_fF=sum(r['net_cc_after_fF'] for r in v))
    lines += ['', f'Valid {len(v)}/{len(trees)}, improved {summ["improved"]}, '
                  f'rerouted nets coupling {summ["net_cc_before_fF"]:.2f} → {summ["net_cc_after_fF"]:.2f} {CU}.']
    cmp_ = compare_rankers(out, S, rows)
    if len(cmp_) > 1:
        summ['rankers'] = cmp_
        lines += ['', "## Ranker comparison (same candidates; each ranker's top tree per net, each rerouted and measured alone)", '',
                  'A pick is kept when it is valid and improves U; otherwise the net keeps its route. '
                  '`hybrid` = per net, z-scored LLM score + z-scored heuristic.', '',
                  f'| ranker | nets | valid picks | kept (U>0) | coupling of the nets ({CU}) | change | mean U | same pick as heuristic |',
                  '|---|---:|---:|---:|---|---:|---:|---:|']
        lines += [f'| {k} | {x["nets"]} | {x["valid"]} | {x["kept"]} | {x["cc_before"]:.2f} → {x["cc_after"]:.2f} | '
                  f'{x["change_pct"]:+.2f}% | {x["mean_U"]:+.4f} | {x["same_as_heuristic"]} |' for k, x in cmp_.items()]
    if ARGS.route == 'all':
        cv = compare_valid(S, rows)
        if cv:
            summ['rankers_valid'] = cv
            lines += ['', f'## Ranker comparison among the valid trees (--drc-relax {ARGS.drc_relax}; how the final layout picks)', '',
                      "Each ranker takes its best-scored valid tree per net, measured alone; 'measured best' takes the valid "
                      'tree with the highest measured U (the most these candidates allow).', '',
                      f'| ranker | nets | nets with a valid tree | kept (U>0) | coupling of the nets ({CU}) | change | sum U |',
                      '|---|---:|---:|---:|---|---:|---:|']
            lines += [f'| {k} | {x["nets"]} | {x["with_valid"]} | {x["kept"]} | {x["cc_before"]:.2f} → {x["cc_after"]:.2f} | '
                      f'{x["change_pct"]:+.2f}% | {x["sum_U"]:+.4f} |' for k, x in cv.items()]
    if ARGS.route == 'all' and len(v) >= 3:   # ranking quality against measured U
        from scipy.stats import spearmanr
        rk = {}
        for k in [x for x in ('llm', 'heuristic', 'random') if x in S[v[0]['candidate_id']]]:
            o = sorted(v, key=lambda r: -S[r['candidate_id']][k]); bestU = max(r['U'] for r in v)
            rk[k] = dict(spearman=float(spearmanr([S[r['candidate_id']][k] for r in v], [r['U'] for r in v]).statistic),
                         p_at3=sum(r['U'] > 0 for r in o[:3]) / 3, top1_U=o[0]['U'], best_U=bestU)
        summ['ranking'] = rk
        lines += ['', '| ranker | Spearman vs measured U | precision@3 | top-1 U | best U |', '|---|---:|---:|---:|---:|']
        lines += [f'| {k} | {x["spearman"]:.3f} | {x["p_at3"]:.2f} | {x["top1_U"]:+.4f} | {x["best_U"]:+.4f} |' for k, x in rk.items()]
    bad = [r for r in rows if not r.get('valid')]
    if bad:
        lines += ['', '## Not valid (debug)', '', '| candidate | reason | run dir |', '|---|---|---|']
        for r in bad:
            why = r.get('error') or ', '.join(x for x, ok in [('target not routed', not r.get('target_routed', True)),
                                                               (f'{r.get("new_violations")} new DRC violation(s)', r.get('new_violations')),
                                                               (f'{r.get("other_nets_changed")} other net(s) changed', r.get('other_nets_changed'))] if ok)
            lines.append(f'| {r["candidate_id"]} | {why} | {r["dir"]} |')
    (out / 'report.md').write_text('\n'.join(lines) + '\n'); (out / 'report.json').write_text(json.dumps(summ, indent=1))
    st.info.update(valid=len(v), improved=summ['improved'])


def compare_rankers(out, S, rows):
    """Per ranker: its top tree per net, looked up in the single-net measurements. Coupling sums run over the nets whose
    pick is valid (an invalid pick leaves its net as it was); a valid pick that does not improve U is not kept."""
    P = json.loads((out / 's2_candidates/candidates.json').read_text())
    trees = [c for c in P['candidates'] if c['kind'] != 'default']
    meas = {r['candidate_id']: r for r in rows}
    some = next(iter(S.values()), {})
    hp = top1(trees, S, 'heuristic') if 'heuristic' in some else {}
    res = {}
    for k in policy_keys(S):
        best = top1(trees, S, k); got = [meas.get(c['candidate_id']) for c in best.values()]
        if not got or any(m is None for m in got):   # not routed (e.g. --no-compare): not comparable
            continue
        val = [m for m in got if m.get('valid')]; kept = [m for m in val if m['U'] > 0]
        before = sum(m['net_cc_before_fF'] for m in got if 'net_cc_before_fF' in m)
        after = before - sum(m['net_cc_before_fF'] - m['net_cc_after_fF'] for m in kept)
        res[k] = dict(nets=len(got), valid=len(val), kept=len(kept), cc_before=before, cc_after=after,
                      change_pct=100. * (after - before) / before if before else 0.,
                      mean_U=sum(m['U'] for m in kept) / len(got),
                      same_as_heuristic=sum(hp.get(n, {}).get('candidate_id') == c['candidate_id'] for n, c in best.items()))
    return res


def compare_valid(S, rows):
    """--route all: per ranker, its best-scored tree among the measured valid ones of each net (how the final layout
    picks), and 'measured best' = the valid tree with the highest measured U (the most the candidates allow).
    Each pick is measured alone; kept = U > 0; nets without a valid tree keep their route."""
    by = {}
    for r in rows:
        if r['kind'] != 'default' and 'net_cc_before_fF' in r:
            by.setdefault(r['net'], []).append(r)
    if not by:
        return {}
    before = sum(v[0]['net_cc_before_fF'] for v in by.values())
    some = next(iter(S.values()), {})
    res = {}
    for k in policy_keys(S) + ['measured best']:
        if k != 'measured best' and k not in some:
            continue
        kept = []; nv = 0
        for n, v in by.items():
            val = [r for r in v if r.get('valid')]
            if not val:
                continue
            nv += 1
            p = max(val, key=(lambda r: r['U']) if k == 'measured best' else (lambda r: S[r['candidate_id']][k]))
            if p['U'] > 0:
                kept.append(p)
        after = before - sum(m['net_cc_before_fF'] - m['net_cc_after_fF'] for m in kept)
        res[k] = dict(nets=len(by), with_valid=nv, kept=len(kept), cc_before=before, cc_after=after,
                      change_pct=100. * (after - before) / before if before else 0., sum_U=sum(m['U'] for m in kept))
    return res


CODE_STAGES = {   # flow code -> the first stage whose results depend on it
    's1_import': ['lib/router.py', 'lib/common.py', 'lib/preflight.py', 'lib/defcells.py', 'lib/defwires.py', 'lib/lefpins.py',
                  'lib/reduce.py', 'openroad/route.tcl', 'openroad/extract.tcl', 'openroad/export_geo.py'],
    's2_candidates': ['lib/candidates.py', 'lib/guides.py', 'lib/features.py'],
    's3_score': ['lib/scorer.py'],
    's5_extract': ['lib/spef.py', 'lib/proxy.py', 'lib/proxyspef.py'],
}


def code_hashes():
    import hashlib
    out = {}
    for s, fs in CODE_STAGES.items():
        h = hashlib.sha256()
        for f in fs:
            p = C.FLOW / f
            h.update(f.encode() + b'\0' + (p.read_bytes().replace(b'\r\n', b'\n') if p.exists() else b''))
        out[s] = h.hexdigest()[:16]
    return out


def disk_note(out):
    """print a warning when the output folder, the temp folder or home is almost full (a full disk makes routes /
    extractions fail with unrelated-looking errors)"""
    import shutil
    import tempfile
    seen = set()
    for what, p in (('output folder', out), ('temp folder', Path(tempfile.gettempdir())), ('home', Path.home())):
        try:
            u = shutil.disk_usage(str(p))
        except OSError:
            continue
        if (u.total, u.free) in seen:
            continue
        seen.add((u.total, u.free))
        if u.free < 2 * 1024 ** 3:
            print(f'WARNING: only {u.free / 1024 ** 2:.0f} MB free on the {what} ({p}); routes and extractions may fail '
                  'when it fills up. Free some space there (or set TMPDIR to a folder with space for the temp folder)')


def install_llm(why):
    """the LLM is missing: install the CPU build into local-tools/ (tools/install_llm_cpu.sh) into this Python, once
    -> True when it can be used now"""
    if os.environ.get('FLOW_LLM_TRIED') or not ARGS.llm_install:
        return False
    os.environ['FLOW_LLM_TRIED'] = '1'
    try:
        tot = next(int(l.split()[1]) / 1048576 for l in open('/proc/meminfo') if l.startswith('MemTotal:'))
    except (OSError, StopIteration, ValueError):
        tot = 0.
    if tot and tot < 12:
        print(f'LLM not available ({why}); not installing it: this machine has {tot:.0f} GB of RAM, scoring needs about 13 GB')
        return False
    print(f'LLM not available ({why}).\n  Installing the CPU build now: tools/install_llm_cpu.sh (PyTorch CPU, transformers, peft and the '
          f'2.1 GB base model; about 3.5 GB, all into {C.REPO / "local-tools"}; downloads only, nothing is uploaded; '
          'resumes if interrupted; skip with --no-llm-install)', flush=True)
    r = subprocess.run(['bash', str(C.REPO / 'tools' / 'install_llm_cpu.sh')], env=dict(os.environ, FLOW_PY=sys.executable))
    if r.returncode != 0:
        print('  LLM install failed (see the lines above); continuing without the LLM. Model files blocked here: copy them '
              'into a folder and run again with MODEL_FROM=that_folder (tcsh: setenv MODEL_FROM /that/folder); '
              'everything else: see the top of tools/install_llm_cpu.sh')
        return False
    import importlib
    importlib.invalidate_caches()
    from lib.scorer import available
    if available()[0]:
        return True
    print('  installed; starting the flow again so this Python picks the new packages up', flush=True)
    os.execv(sys.executable, [sys.executable] + sys.argv)


def default_policy():
    from lib.scorer import available
    ok, dev, why = available()
    if not ok and install_llm(why):
        ok, dev, why = available()
    if ok:
        print(f'LLM available ({why}): using --policy llm (the final layout takes the LLM choice; the other rankers '
              'are compared on the same candidates)')
        return 'llm'
    print(f'LLM not available: {why}\n  using --policy heuristic (geometric ranking)')
    return 'heuristic'


def main():
    global ARGS, CU
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('inputs', nargs='+', metavar='A.def B.lef',
                    help='your layout: the routed DEF, then its LEF files or folders (technology LEF found automatically); '
                         'or a case name from config/cases.json')
    own = ap.add_argument_group('options for your own layout (all optional)')
    own.add_argument('--nets', help='regular expression: only nets whose name matches are rerouted, e.g. "vco|clk"')
    own.add_argument('--layers', help='signal routing layers, e.g. met1-met5 (default: every LEF routing layer except the lowest)')
    own.add_argument('--rules', help='OpenRCX rules file (default: bundled SKY130 rules for SKY130 layers; other technologies: '
                     '"proxy", the geometric coupling proxy in um)')
    own.add_argument('--pool-nets', type=int, default=20, help='how many highest-coupling nets to try (default 20)')
    own.add_argument('--normalize', default='auto', metavar='auto|off|NET[:TIMES]',
                     help='published DEFs that OpenROAD re-patches on its first run are detected and patched first (default auto)')
    own.add_argument('--strict', action='store_true',
                     help='count pre-existing DRC violations (reported by every router-default reroute) as new')
    own.add_argument('--def', dest='def_file', help=argparse.SUPPRESS)
    own.add_argument('--lef', help=argparse.SUPPRESS)
    ap.add_argument('--policy', default=None, choices=['llm', 'hybrid', 'heuristic', 'random'],
                    help='default: hybrid (LLM + heuristic, z-scored per net) when the LLM can run (CUDA GPU, or CPU after '
                         'tools/install_llm_cpu.sh), else heuristic')
    ap.add_argument('--compare', action=argparse.BooleanOptionalAction, default=None,
                    help="also reroute and measure the other rankers' top tree per net (default: on with the LLM)")
    ap.add_argument('--adapter', help='LoRA adapter dir (default models/llm_v2/adapter)')
    ap.add_argument('--router', default='auto', choices=['auto', 'openroad', 'builtin'],
                    help='reroutes: OpenROAD detailed router, or the built-in track router (flow/lib/router.py); '
                         'auto: OpenROAD unless it rejects the design')
    ap.add_argument('--drop-obs', default='auto', metavar='auto|off|SPEC,...',
                    help='built-in router: LEF cell OBS to ignore. auto (default): when a net cannot be connected because '
                         'an OBS blocks its pins, ignore exactly those OBS for that net and report it (relaxation.txt); '
                         'off: never; or specs for every net: a layer (M1), own (OBS of the net\'s own cells), MACRO[:LAYER], '
                         'inst=NAME[:LAYER], all, blockage[:LAYER] (DEF BLOCKAGES)')
    ap.add_argument('--pin-layer', default='trim-safe,trim', type=pin_layer_arg,
                    help='built-in router, when a net is rerouted with its pin access kept: what happens to its wires on the '
                         'layer below the signal layers (e.g. M1); each tree is routed with that wiring kept and once per way '
                         'listed here (comma list), and the best route counts. trim: each wire is cut between its contact '
                         'points (pins, vias, stubs), the stretches that run next to another net are removed and reconnected '
                         'on the signal layers; trim-safe: only between parts that keep one of the net\'s own vias up (no new '
                         'pin access); between-cells / all: whole long wires not inside one cell / all of them; keep: only '
                         'kept. Default trim-safe,trim. A way that finds no route falls back to keeping the wiring.')
    ap.add_argument('--cc-weight', default='0', metavar='W[,W]',
                    help='built-in router: extra cost per pitch of wire that runs within 2 pitches of another net on the same '
                         'layer (the coupling proxy rule); 0 (default) = off, the router only looks at length. A comma list '
                         'routes every tree once per weight (e.g. 0,4).')
    ap.add_argument('--probe', action=argparse.BooleanOptionalAction, default=True,
                    help='at the end, print the routing-room probe (flow/probe.py: cut layers and vias, room per layer, '
                         'where the coupling is, why candidates are not valid); --no-probe to skip')
    ap.add_argument('--check-obs', nargs='?', const='auto', metavar='LAYER[,LAYER]',
                    help='after a failed s4_route: re-route (up to 2 of) the failed nets with the same guide once as is, once with '
                         'the LEF cell OBS on LAYER (default: the lowest routing layer) removed, once with every OBS removed and '
                         'once without the DEF BLOCKAGES, and say whether the OBS is what blocks them (out/<case>/check_obs/)')
    ap.add_argument('--no-llm-install', dest='llm_install', action='store_false',
                    help='do not install the CPU LLM when it is missing (default: install it into local-tools/ and use it)')
    ap.add_argument('--route', default='all', choices=['best', 'all'],
                    help='all (default): reroute and measure every candidate tree, the final layout takes the policy\'s best '
                         'valid tree per net; best: only each ranker\'s top tree per net (faster, fewer options)')
    ap.add_argument('--trees', type=int, default=6, metavar='N',
                    help='extra candidate trees per net besides the fixed 18 recipes: N Z-shaped trees and N/2 detours '
                         '(default 6; 0 = the fixed recipes only)')
    ap.add_argument('--drc-relax', default='spacing', choices=RELAX_LEVELS,
                    help='which new DRC violations a candidate may have and still count as valid: none (any makes it invalid); '
                         'abstract (clashes with other cells\' LEF pins / OBS are tolerated, as the abstracts may '
                         'not match the layout; clashes with other nets, power or I/O pins are not); spacing (default: also '
                         'every spacing violation; shorts with other nets / power still not); all (every violation). '
                         'Tolerated ones are counted in the report and in s6_apply/apply.json')
    ap.add_argument('--spacing', default='layout', choices=['layout', 'lef'],
                    help='built-in router: the wire spacing of a layer. layout (default): where the LEF pitch leaves less room '
                         'between neighbouring tracks than the LEF spacing and the original layout really has wires of different '
                         'nets that close (a multi-patterned layer), that gap; lef: the LEF number on every layer')
    ap.add_argument('--route-layers', default='0,2', metavar='N[,N]',
                    help='built-in router: every tree is routed once per value, using only the lowest N signal layers (0 = all; '
                         '2 = M2-M3 when the signal layers start at M2); s5 keeps the best route of each tree. Default 0,2: '
                         'all layers and the layers the layout itself uses (the vias made for the empty upper layers are bigger '
                         'and can block a pin access that works on M2-M3)')
    ap.add_argument('--no-apply-default', dest='apply_default', action='store_false',
                    help="final layout: do not fall back to the router's own reroute of a net (s2) when none of the "
                         "policy's trees for that net is kept (default: tried last, after the policy's trees)")
    ap.add_argument('--apply-tries', type=int, default=3, metavar='N',
                    help='final layout: when a net\'s best tree is rejected while combining (DRC against the reroutes kept '
                         'before it, other net changed, no further gain), try its next-best valid trees, up to N (default 3)')
    ap.add_argument('--from', dest='start', choices=STAGES, help='re-run from this stage')
    ap.add_argument('--only', choices=STAGES, help='run a single stage')
    ap.add_argument('--out', default=None, help='output dir (default out/<DEF name or case>)')
    ap.add_argument('--jobs', type=int, default=3); ap.add_argument('--threads', type=int, default=4)
    ap.add_argument('--cases', default=None, help='alternative cases.json')
    ARGS = ap.parse_args()
    os.environ['ROUTER_DROP_OBS'] = ARGS.drop_obs   # read by flow/lib/router.py (its own process)
    # s1 / s2 (router-default reroutes): the pin-layer wiring kept as before; only a net that cannot be rerouted that way
    # is tried with it trimmed (e.g. a net whose wiring is all on the pin layer). s4 / s6 pass their variant to each route
    os.environ['ROUTER_PIN_LAYER'] = 'keep,trim-safe,trim'
    os.environ['ROUTER_CC_WEIGHT'] = '0'
    try:
        cc_weights()
    except ValueError:
        print(f'ERROR: --cc-weight {ARGS.cc_weight}: give numbers, e.g. 0 or 0,4'); sys.exit(2)
    try:
        first = ARGS.inputs[0]
        if ARGS.def_file or first.lower().endswith(('.def', '.def.gz')):
            def_file = ARGS.def_file or first
            lefs = ARGS.inputs[1:] + ([ARGS.lef] if ARGS.lef else [])
            ARGS.case = first if ARGS.def_file else re.sub(r'\.def(\.gz)?$', '', Path(first).name, flags=re.I)
            case = C.own_case(ARGS.case, def_file, lefs, ARGS.layers, ARGS.rules, ARGS.pool_nets, ARGS.normalize, ARGS.strict,
                              ARGS.router)
        else:
            if len(ARGS.inputs) > 1:
                raise C.StageError(f'"{first}" is not a .def file; give the DEF first: python flow/run.py A.def B.lef')
            ARGS.case = first
            case = C.load_case(ARGS.case, ARGS.cases)
            case['router'] = 'builtin' if ARGS.router == 'builtin' else 'openroad'
        if ARGS.policy is None:
            ARGS.policy = default_policy()
        elif uses_llm():
            from lib.scorer import available
            ok_, _, why_ = available()
            if not ok_ and not install_llm(why_):
                raise C.StageError(f'--policy {ARGS.policy}: the LLM is not available ({why_})')
        if ARGS.compare is None:
            ARGS.compare = uses_llm()
        if ARGS.nets:
            case['net_regex'] = ARGS.nets
    except C.StageError as e:
        print(f'ERROR: {e}'); sys.exit(2)
    CU = 'um (proxy)' if case['rules'] == 'proxy' else 'fF'
    os.environ['ROUTER_MAX_LAYERS'] = '0'   # s1 / s2 use every signal layer; s4 / s6 pass --route-layers to each route
    try:
        case['spacing'] = layout_spacing(case)
    except Exception as e:   # noqa: BLE001
        case['spacing'] = {}
        print(f'  note: the spacing the layout uses could not be read ({str(e)[:200]}); the LEF spacing is used')
    os.environ['ROUTER_SPACING'] = ','.join(f'{l}={v:g}' for l, v in case['spacing'].items())
    if case['spacing']:
        print('  note: wires of different nets lie closer than the LEF spacing in the original layout (multi-patterned layers); '
              'the router and its check use the gap found there: ' + ', '.join(f'{l} {v:g} um' for l, v in case['spacing'].items())
              + '  (--spacing lef: use the LEF number)')
    out = Path(ARGS.out or C.REPO / 'out' / ARGS.case).resolve(); out.mkdir(parents=True, exist_ok=True)
    try:   # the setup this run uses (LEF copies, layers, router): read by flow/probe.py
        (out / 'case.json').write_text(json.dumps(case, indent=1, default=str))
    except (OSError, TypeError, ValueError):
        pass
    # an output folder belongs to one set of inputs: finished stages are reused only for the same inputs
    fp = dict(def_sha256=C.sha256(case['def']), lef_sha256=[C.sha256(l) for l in case.get('lef_inputs') or case['lefs']],
              layers=case['layers'],
              rules_sha256='proxy' if case['rules'] == 'proxy' else C.sha256(case['rules']), nets=case.get('net_regex'), pool_nets=case.get('pool_nets'),
              normalize=case.get('normalize'), tolerate_baseline_drc=bool(case.get('tolerate_baseline_drc')))
    if ARGS.drop_obs != 'auto':
        fp['drop_obs'] = ARGS.drop_obs
    fpf = out / 'inputs.json'
    old = json.loads(fpf.read_text()) if fpf.exists() else None
    if old is not None and old != fp and all(old.get(k) == fp[k] for k in fp if k != 'lef_sha256') and set(old) == set(fp):
        # only the LEF fingerprint differs: earlier versions took it from the flow's own LEF copies, which change with
        # the flow code (e.g. the vias it makes); the stages are made again from s1_import
        print('LEF fingerprint recorded differently by an earlier version of the flow: re-running from s1_import')
        if not ARGS.start and not ARGS.only:
            ARGS.start = 's1_import'
        old = fp
    if old is not None and old != fp:
        diff = ', '.join(k for k in fp if old.get(k) != fp[k]) or 'inputs'
        print(f'ERROR: the output folder {out} holds an earlier run with different {diff}.\n'
              f'  Start again in that folder (deletes the earlier results):  rm -rf {out}\n'
              f'  or keep them and write elsewhere: add  --out {out}_2  to the command'); sys.exit(2)
    fpf.write_text(json.dumps(fp, indent=1))
    if ARGS.check_obs:
        sys.exit(check_obs(case, out, ARGS.check_obs))
    # ranking settings: finished s3+ stages are reused only for the same policy / adapter / compare / route
    sel = dict(policy=ARGS.policy, adapter=ARGS.adapter, compare=ARGS.compare, route=ARGS.route, trees=ARGS.trees,
               drc_relax=ARGS.drc_relax, apply_tries=ARGS.apply_tries, apply_default=ARGS.apply_default, pin_layer=ARGS.pin_layer, cc_weight=ARGS.cc_weight,
               spacing=ARGS.spacing, route_layers=ARGS.route_layers)
    disk_note(out)
    self_f = out / 'selection.json'; old_sel = json.loads(self_f.read_text()) if self_f.exists() else None
    if not ARGS.start and not ARGS.only and C.stage_ok(out, 's2_candidates') and old_sel is not None and old_sel.get('trees') != ARGS.trees:
        ARGS.start = 's2_candidates'
        print(f'candidate trees per net changed ({old_sel.get("trees")} -> {ARGS.trees}): re-running from s2_candidates')
    elif not ARGS.start and not ARGS.only and C.stage_ok(out, 's2_candidates') and old_sel is not None and old_sel.get('spacing', ARGS.spacing) != ARGS.spacing:
        ARGS.start = 's2_candidates'
        print(f'spacing changed ({old_sel.get("spacing")} -> {ARGS.spacing}): re-running from s2_candidates')
    elif not ARGS.start and not ARGS.only and C.stage_ok(out, 's3_score') and old_sel != sel:
        sc_rows = json.loads((out / 's3_score/scores.json').read_text())['rows']
        need_llm = uses_llm() and (not sc_rows or 'llm' not in sc_rows[0] or (old_sel or {}).get('adapter') != ARGS.adapter)
        ARGS.start = 's3_score' if need_llm else 's4_route'
        print(f'ranking settings changed ({old_sel} -> {sel}): re-running from {ARGS.start}')
    self_f.write_text(json.dumps(sel, indent=1))
    # stages made by older flow code are made again: from the earliest stage whose code changed since the last
    # complete run (no record yet but earlier results: from s1_import)
    code_f = out / 'code.json'; code = code_hashes()
    old_code = json.loads(code_f.read_text()) if code_f.exists() else None
    if not ARGS.start and not ARGS.only and C.stage_ok(out, 's1_import'):
        ch = [s for s in code if old_code is None or old_code.get(s) != code[s]]
        if ch:
            first = min(ch, key=STAGES.index)
            print(f'flow code changed since the earlier results in {out} ({", ".join(ch) if old_code else "no record of it"}): '
                  f're-running from {first}')
            ARGS.start = first
    elif ARGS.start and C.stage_ok(out, 's1_import'):
        ch = [s for s in code if old_code is None or old_code.get(s) != code[s]]
        first = min(ch, key=STAGES.index) if ch else None
        if first and STAGES.index(first) < STAGES.index(ARGS.start):
            print(f'flow code changed ({", ".join(ch) if old_code else "no record of it"}): re-running from {first}, not {ARGS.start}')
            ARGS.start = first
    todo =[ARGS.only] if ARGS.only else STAGES[STAGES.index(ARGS.start):] if ARGS.start else STAGES
    redo = False   # once a stage is made again, every later stage is too (their inputs changed)
    for name in STAGES:
        if name not in todo:
            if STAGES.index(name) < STAGES.index(todo[0]) and not C.stage_ok(out, name) and name != 's0_check':
                print(f'ERROR: stage {name} has not completed; run it first (status: {out / name / "status.json"})'); sys.exit(2)
            continue
        if not redo and not ARGS.start and not ARGS.only and C.stage_ok(out, name) and name not in ('s0_check',):
            print(f'[skip] {name} (already ok)'); continue
        redo = redo or name != 's0_check'
        print(f'[run ] {name} ...', flush=True)
        try:
            with C.Stage(out, name) as st:
                globals()[name](case, out, st)
            print(f'[ ok ] {name}  {json.dumps({k: v for k, v in st.info.items() if not isinstance(v, (dict, list))})}')
        except C.StageError as e:
            print(f'\n[FAIL] {name}\n{e}\n  status: {out / name / "status.json"}'); sys.exit(1)
        except Exception:
            print(f'\n[FAIL] {name} (unexpected error)\n{traceback.format_exc()}  status: {out / name / "status.json"}'); sys.exit(1)
    if not ARGS.only:   # every stage from the start of this run passed: its results match this code
        code_f.write_text(json.dumps(code, indent=1))
    A = load_apply(case, out) if C.stage_ok(out, 's6_apply') else None
    if A:
        b, f = A['baseline'], A['final']; K = A['key_metrics']
        r, t, w = K['rerouted_nets'], K['target_nets'], K['worst_net']
        print(f'\n=== {case["name"]}: before -> after (policy {A["policy"]}, {A["accepted"]}/{A["tried"]} reroutes kept) ===')
        print(f'  rerouted nets   {r["cc_before_fF"]:10.3f} -> {r["cc_after_fF"]:10.3f} {CU}   {r["change_pct"]:+.2f}%  '
              f'({r["n"]} nets, {r["nets_freed"]} freed of >=99% coupling)')
        print(f'  target nets     {t["cc_before_fF"]:10.3f} -> {t["cc_after_fF"]:10.3f} {CU}   {t["change_pct"]:+.2f}%  ({t["n"]} nets: {t["selection"]})')
        print(f'  worst net       {w["before"][1]:10.3f} -> {w["after"][1]:10.3f} {CU}   ({w["before"][0]} -> {w["after"][0]})')
        print(f'  design total    {b["cc_fF"]:10.3f} -> {f["cc_fF"]:10.3f} {CU}   {A["cc_change_pct"]:+.2f}%  (includes nets not touched)')
        print(f'  wire length     {b["wl_um"]:10.1f} -> {f["wl_um"]:10.1f} um   {A["wl_change_pct"]:+.2f}%')
        print(f'  vias            {b["vias"]:10d} -> {f["vias"]:10d}      {A["via_change"]:+d}')
        print(f'  final layout    {A["final_def"]}  (--drc-relax {A.get("drc_relax", "?")}, '
              f'{A.get("tolerated_violations", 0)} tolerated new DRC violation(s) in it)')
        for x in A['nets']:
            wl = (f'   wire {x["wl_before_um"]:7.1f} -> {x["wl_after_um"]:7.1f} um' if 'wl_before_um' in x else '')
            print(f'    kept  {x["net"][:20]:<20} {x["cc_before_fF"]:9.2f} -> {x["cc_after_fF"]:9.2f} {CU}  {pct(x).replace(chr(8212), "-"):>8s}{wl}'
                  f'   ({x["candidate_id"].split(":")[-1]}' + (f', try {x["try_"]}' if x.get('try_', 1) > 1 else '') + ')')
        last = {}
        for s in A['steps']:
            last[s['net']] = s
        for n, s in last.items():
            if not s['accepted']:
                print(f'    not kept {n[:20]:<20} {s.get("try_", 1)} tree(s) tried, last: {s["reason"][:110]}')
        print_wire_by_net(A)
    R = json.loads((out / 'report.json').read_text()) if (out / 'report.json').exists() else {}
    if R.get('rankers'):
        print('\n=== rankers on the same candidates (top tree per net, each rerouted alone; kept = valid and U>0) ===')
        print(f'  {"ranker":10s} {"nets":>4s} {"valid":>5s} {"kept":>4s}   coupling of the nets ({CU})        change   mean U  same as heuristic')
        for k, x in R['rankers'].items():
            print(f'  {k:10s} {x["nets"]:4d} {x["valid"]:5d} {x["kept"]:4d}   {x["cc_before"]:10.3f} -> {x["cc_after"]:10.3f}   '
                  f'{x["change_pct"]:+7.2f}%  {x["mean_U"]:+.4f}  {x["same_as_heuristic"]}/{x["nets"]}')
    if R.get('rankers_valid'):
        print(f'\n=== rankers among the valid trees (--drc-relax {ARGS.drc_relax}: best-scored valid tree per net, each '
              f'rerouted alone; measured best = highest measured U) ===')
        print(f'  {"ranker":14s} {"nets":>4s} {"w/valid":>7s} {"kept":>4s}   coupling of the nets ({CU})        change    sum U')
        for k, x in R['rankers_valid'].items():
            print(f'  {k:14s} {x["nets"]:4d} {x["with_valid"]:7d} {x["kept"]:4d}   {x["cc_before"]:10.3f} -> {x["cc_after"]:10.3f}   '
                  f'{x["change_pct"]:+7.2f}%  {x["sum_U"]:+.4f}')
    why = explain(out, case)
    if why:
        print(why)
    print(f'\nfull report: {out / "report.md"}')
    if ARGS.probe and not ARGS.only and case.get('router') == 'builtin' and C.stage_ok(out, 's5_extract'):
        print('\n')
        try:   # the routing-room probe (flow/probe.py), on the results of this run
            import probe as PR
            PR.report(ARGS.case, out, case)
        except Exception as e:   # noqa: BLE001  (extra information; the run itself is done)
            print(f'note: the probe could not run ({str(e)[:300]}); try  python3 flow/probe.py {" ".join(ARGS.inputs)}')


def explain(out, case):
    """why few reroutes count: the nets s2 left out (first diagnosis line of each) and every measured candidate with
    the reason it is not valid; also written to out/why.txt"""
    L = []
    d2 = out / 's2_candidates'
    s2 = json.loads((d2 / 'status.json').read_text()) if (d2 / 'status.json').exists() else {}
    bad = s2.get('route_failed_nets') or []
    if s2:
        L.append(f'\n=== why: nets ({s2.get("eligible_nets", "?")} eligible, {s2.get("nets", "?")} kept for candidates, '
                 f'{len(bad)} left out because the router-default reroute failed) ===')
        heads = []
        if (d2 / 'diagnosis.txt').exists():
            heads = [x for x in (d2 / 'diagnosis.txt').read_text(errors='replace').splitlines() if x and not x.startswith(' ')]
        for h in heads[:20]:
            L.append('  ' + h[:170])
        if len(heads) > 20:
            L.append(f'  ... {len(heads) - 20} more in {d2 / "diagnosis.txt"}')
        if bad and not heads:
            L.append('  ' + ', '.join(bad[:20]))
    m5 = out / 's5_extract' / 'measurements.json'
    if m5.exists():
        rows = json.loads(m5.read_text())['rows']
        known = set(known_violations(case, out))
        lv = {k: sum(1 for r in rows if (r.get('valid_by_level') or {}).get(k)) for k in RELAX_LEVELS}
        L.append(f'\n=== why: candidates ({len(rows)} measured, {sum(1 for r in rows if r.get("valid"))} valid at --drc-relax '
                 f'{ARGS.drc_relax}; valid = connected, no other net changed, no new DRC that the level does not tolerate) ===')
        L.append('  valid at each level: ' + ', '.join(f'{k} {lv[k]}' for k in RELAX_LEVELS)
                 + '  (abstract: clashes with other cells\' LEF pins / OBS tolerated; spacing: also MetSpc; all: any DRC)')
        L.append('  per net:')
        full = []; per = {}
        for r in rows:
            kinds = []
            if r.get('error'):
                reason = 'measure failed: ' + r['error'][:80]; kinds = ['measure failed']
            elif not r.get('target_routed'):
                reason = 'not connected'; kinds = ['not connected']
            else:
                parts = []
                if r.get('new_violations'):
                    new = [v for v in G.violations(Path(r['dir']) / 'drc.rpt') if v not in known]
                    first = (new[0][0] + ' ' + new[0][1])[:70] if new else ''
                    parts.append(f'{r["new_violations"]} new DRC (first: {first})')
                    kinds += ['DRC ' + viol_kind(v) for v in new] or ['DRC']
                if r.get('other_nets_changed'):
                    parts.append(f'changes {r["other_nets_changed"]} other net(s)'); kinds.append('other net changed')
                reason = '; '.join(parts) or 'ok'
            ok = 'VALID' if r.get('valid') else 'no   '
            tree = str(r.get('candidate_id', '')).split(':')[-1]
            cb, ca = r.get('net_cc_before_fF', 0.) or 0., r.get('net_cc_after_fF', 0.) or 0.
            full.append(f'  {ok} {r["net"][:24]:<24} {tree:<10} {cb:8.2f} -> {ca:8.2f}  {reason}')
            p = per.setdefault(r['net'], dict(n=0, v=0, cb=cb, best=None, why={}, tol={}, routes=set()))
            p['n'] += 1
            if r.get('target_routed') and not r.get('error'):   # different trees often give the router the same route
                p['routes'].add((round(ca, 3), round(r.get('wl_um', 0.), 2), r.get('vias')))
            if r.get('valid'):
                p['v'] += 1; p['best'] = ca if p['best'] is None else min(p['best'], ca)
            for k in kinds:   # a valid candidate's DRC is tolerated by --drc-relax; an invalid one's is why it is out
                d_ = p['tol'] if r.get('valid') else p['why']
                d_[k] = d_.get(k, 0) + 1
        for n, p in sorted(per.items(), key=lambda kv: -kv[1]['cb']):
            best = f'best {p["best"]:.2f}' if p['best'] is not None else 'none valid'
            whys = ', '.join(f'{k} x{c}' for k, c in sorted(p['why'].items(), key=lambda kv: -kv[1]))
            tols = ', '.join(f'{k} x{c}' for k, c in sorted(p['tol'].items(), key=lambda kv: -kv[1]))
            L.append(f'  {n[:24]:<24} {p["cb"]:8.2f}  valid {p["v"]}/{p["n"]} ({best}, {len(p["routes"])} different route(s))'
                     + (f'  invalid: {whys}' if whys else '')
                     + (f'  tolerated: {tols}' if tols else ''))
        L.append(f'  every candidate: {out / "why.txt"}')
    txt = '\n'.join(L)
    if txt:
        (out / 'why.txt').write_text(txt.strip() + '\n' + ('\n' + '\n'.join(full) + '\n' if m5.exists() else ''))
    return txt


if __name__ == '__main__':
    main()
