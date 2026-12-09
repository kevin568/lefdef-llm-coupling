#!/usr/bin/env python3
"""Run the flow several ways on one layout and compare them in one table.

    python3 flow/sweep.py A.def TECH.lef CELLS.lef [run.py options, e.g. --jobs 8]

Every way is a run of flow/run.py on the same output folder, so finished stages (the LLM scores) and routes made the
same way are reused: only what differs is routed and measured again. Ways (in this order; the last one is left in the
output folder, with its final layout and the probe printed):

  keep        the pin-layer (M1) wiring of a rerouted net is kept -- the flow before trimming
  low2, low2/heuristic, low2/random
              trim, but the reroutes use only the 2 lowest signal layers (M2-M3: the layers the layout itself uses; the
              empty layers above give every tree a free path, so this is where the choice of the tree counts)
  (every other way routes each tree twice, on all signal layers and on M2-M3 only, and keeps the better route:
   run.py --route-layers 0,2, the default)
  trim+cc4    keep / trim-safe / trim routes, with the router's coupling cost (weight 4) -- only with --cc 4
  trim/heuristic, trim/random   the trim way, final layout picked by the heuristic / at random (LLM comparison)
  trim        keep / trim-safe / trim routes, final layout picked by the LLM

keep and trim at every --levels DRC level (default none and spacing); the others at the first level only.
Results per way: out/<case>/sweep/<way>__<level>/ (apply.json, report.json, the run's printout, final.def);
table: out/<case>/sweep/sweep.txt."""
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

FLOW = Path(__file__).resolve().parent
REPO = FLOW.parent
TRIM = ['--pin-layer', 'trim-safe,trim']


def ways(levels, cc, main='llm', others=('heuristic', 'random')):
    first = levels[0]   # routes of the same way are reused from run to run
    out = [('keep', lv, ['--pin-layer', 'keep', '--cc-weight', '0', '--policy', main]) for lv in levels]
    out += [('low2' + ('' if p == main else '/' + p), first, TRIM + ['--cc-weight', '0', '--policy', p, '--route-layers', '2'])
            for p in [main] + [x for x in others if x != main]]
    out += [(f'trim+cc{w:g}', lv, TRIM + ['--cc-weight', f'{w:g}', '--policy', main]) for w in cc for lv in levels]
    out += [(f'trim/{p}', first, TRIM + ['--cc-weight', '0', '--policy', p]) for p in others if p != main]
    out += [('trim', lv, TRIM + ['--cc-weight', '0', '--policy', main]) for lv in levels[::-1]]   # the first level last
    return out


def out_dir(inputs, extra):
    if '--out' in extra:
        return Path(extra[extra.index('--out') + 1]).resolve()
    d = Path(inputs[0]).name
    for s in ('.gz', '.def', '.DEF'):
        d = d[:-len(s)] if d.endswith(s) else d
    return REPO / 'out' / d


def run(cmd, log):
    with open(log, 'w') as f:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, bufsize=1)
        for line in p.stdout:
            sys.stdout.write(line); f.write(line)
        return p.wait()


def jload(p):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return {}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('inputs', nargs='+', help='the DEF, then its LEF files (as for run.py)')
    ap.add_argument('--levels', default='none,spacing', help='--drc-relax levels to run each way at (default none,spacing)')
    ap.add_argument('--cc', default='', help='router coupling-cost weights to try as well (default none; e.g. 4)')
    ap.add_argument('--only', help='comma list of ways to run (names as in the table, e.g. keep,trim)')
    ap.add_argument('--main', default='llm', help='policy that picks the final layout in every way (default llm)')
    ap.add_argument('--others', default='heuristic,random', help='policies compared on the trim way (default heuristic,random)')
    a, extra = ap.parse_known_args()
    levels = [x for x in a.levels.split(',') if x]
    cc = [float(x) for x in a.cc.split(',') if x.strip()]
    own = ('--drc-relax', '--policy', '--pin-layer', '--cc-weight', '--route-layers')   # set by the sweep itself
    extra = [x for i, x in enumerate(extra) if x not in own + ('--probe', '--no-probe') and (i == 0 or extra[i - 1] not in own)]
    W = ways(levels, cc, a.main, [x for x in a.others.split(',') if x])
    if a.only:
        keepw = set(a.only.split(','))
        W = [w for w in W if w[0] in keepw]
    out = out_dir(a.inputs, extra); sw = out / 'sweep'; sw.mkdir(parents=True, exist_ok=True)
    rows = []
    for k, (name, lv, opts) in enumerate(W):
        last = k == len(W) - 1
        d = sw / f'{name.replace("/", "_")}__{lv}'; d.mkdir(parents=True, exist_ok=True)
        print(f'\n######## sweep {k + 1}/{len(W)}: {name}  --drc-relax {lv} ########', flush=True)
        cmd = [sys.executable, str(FLOW / 'run.py')] + a.inputs + extra + opts + ['--drc-relax', lv, '--compare'] \
            + ([] if last else ['--no-probe'])
        rc = run(cmd, d / 'run.log')
        for f in ('s6_apply/apply.json', 'report.json', 'report.md', 's5_extract/status.json', 's6_apply/final.def'):
            if (out / f).exists() and rc == 0:
                shutil.copy(str(out / f), str(d / Path(f).name))
        rows.append((name, lv, rc, d))
        table(rows, sw / 'sweep.txt')
    print('\n' + (sw / 'sweep.txt').read_text())


def table(rows, path):
    L = ['=== sweep: the same layout routed different ways (coupling = proxy, um of parallel run) ===',
         f'  {"way":16s} {"DRC":8s} {"target nets":>24s} {"design":>8s} {"kept":>6s} {"wire":>8s} {"vias":>6s} {"tol.DRC":>7s}'
         f'   per-net picks among valid trees: llm / heuristic / random / measured best']
    for name, lv, rc, d in rows:
        if rc:
            L.append(f'  {name:16s} {lv:8s} FAILED (exit {rc}): {d / "run.log"}'); continue
        A, R = jload(d / 'apply.json'), jload(d / 'report.json')
        if not A:
            L.append(f'  {name:16s} {lv:8s} no final layout: {d / "run.log"}'); continue
        t = A['key_metrics']['target_nets']
        rv = R.get('rankers_valid') or {}
        pk = ' / '.join(f'{rv[k]["change_pct"]:+.1f}%' if k in rv else '-' for k in ('llm', 'heuristic', 'random', 'measured best'))
        L.append(f'  {name:16s} {lv:8s} {t["cc_before_fF"]:8.1f} -> {t["cc_after_fF"]:7.1f} {t["change_pct"]:+6.1f}% '
                 f'{A["cc_change_pct"]:+7.1f}% {A["accepted"]:>2d}/{A["tried"]:<3d} {A["wl_change_pct"]:+7.1f}% {A["via_change"]:+6d} '
                 f'{A.get("tolerated_violations", 0):7d}   {pk}')
        S = jload(d / 'status.json')
        if S.get('chosen_variant'):
            L.append(f'  {"":16s} {"":8s} best route per tree from: ' + ', '.join(f'{k} {v}' for k, v in sorted(S['chosen_variant'].items())))
        used = [x for x in A['nets'] if (x.get('trim_um') or 0) > 0]
        if used:
            L.append(f'  {"":16s} {"":8s} kept nets rerouted with M1 trimmed: ' + ', '.join(
                f'{x["net"]} ({x.get("pin_layer_used") or x["pin_layer"]}, {x.get("trim_um", 0):.2f} um cut)' for x in used))
        W = A.get('wire_by_net')
        if W:   # largest wire-length decreases first; the full table is in the way's run.log
            dw = [(x['net'], x['wl_after_um'] - x['wl_before_um']) for x in W]
            L.append(f'  {"":16s} {"":8s} wire change by net (um): ' + ', '.join(f'{n} {v:+.1f}' for n, v in dw[:5])
                     + (f', {len(dw) - 5} more nets {sum(v for _, v in dw[5:]):+.1f}' if len(dw) > 5 else ''))
    Path(path).write_text('\n'.join(L) + '\n')


if __name__ == '__main__':
    main()
