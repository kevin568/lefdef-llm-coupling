"""Preflight: let OpenROAD read the LEFs (and the DEF) once, and repair what it rejects, before any stage runs.

OpenROAD discards a whole LEF when it reports errors in it (ODB-0289), e.g. a NONDEFAULTRULE that uses a via or a via
rule whose definition it could not build (USEVIA subTap / USEVIARULE M1_LiAct on device layers). For each LEF in order,
the preflight reads it; on errors it writes a copy (out/.cache/) without the reported vias / via rules: their
definitions and every USEVIA / USEVIARULE line naming them. It repeats until OpenROAD accepts the file (at most 6
rounds). Errors it cannot repair are all listed at once. Original files are never changed."""
import os
import re
import subprocess
import tempfile
from pathlib import Path

from . import common as C

CACHE = Path(os.environ.get('LEFDEF_CACHE') or C.REPO / 'out' / '.cache')
READ_TCL = r'''
set n 0
foreach l $::env(LEFS) {
  incr n
  if {[catch {read_lef $l} e]} { puts "FLOW_LEF_FAIL $n $e" }
}
if {[info exists ::env(DEF_IN)] && $::env(DEF_IN) != ""} {
  if {[catch {read_def $::env(DEF_IN)} e]} { puts "FLOW_DEF_FAIL $e" }
}
puts "FLOW_DONE"
'''


def read_with_openroad(lefs, def_in=''):
    """OpenROAD log text of reading the LEFs (and DEF)."""
    CACHE.mkdir(parents=True, exist_ok=True)
    tcl = CACHE / 'preflight_read.tcl'
    tcl.write_text(READ_TCL)
    env = dict(os.environ, LEFS=' '.join(map(str, lefs)), DEF_IN=str(def_in))
    r = subprocess.run([C.openroad_bin(), '-no_init', '-no_splash', '-exit', str(tcl)], env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
    return r.stdout.decode(errors='replace')


def _errors(log):
    return [l.strip() for l in log.splitlines() if re.search(r'\berror\b|\[ERROR', l, re.I) and 'FLOW_' not in l]


def _undefined_names(log):
    vias = set(re.findall(r'undefined VIA (?!GENERATE RULE)(\S+)', log))          # USEVIA of a via not built
    vias |= set(re.findall(r'in VIA \(([^)\s]+)\)', log))                          # ODB-0209: via on an unknown layer
    rules = set(re.findall(r'undefined VIA GENERATE RULE (\S+)', log))             # USEVIARULE of a rule not built
    rules |= set(re.findall(r'VIARULE \(([^)\s]+)\)', log))                        # ODB-0218: rule on an unknown layer
    return vias, rules


def _strip(text, vias, rules):
    """LEF text without the VIA / VIARULE blocks of these names and without USEVIA / USEVIARULE lines naming them"""
    lines = text.splitlines(); out = []; i = 0
    names = vias | rules
    while i < len(lines):
        m = re.match(r'^\s*(VIA|VIARULE)\s+(\S+)(?:\s+(?:DEFAULT|GENERATE)(?:\s+DEFAULT)?)?\s*$', lines[i])
        if m and m.group(2) in names:
            end = re.compile(r'^\s*END\s+' + re.escape(m.group(2)) + r'\s*$')
            j = i + 1
            while j < len(lines) and not end.match(lines[j]):
                j += 1
            i = j + 1
            continue
        u = re.match(r'^\s*(USEVIA|USEVIARULE)\s+(\S+)\s*;', lines[i])
        if u and u.group(2) in names:
            i += 1
            continue
        out.append(lines[i]); i += 1
    return '\n'.join(out) + '\n'


def fix_lefs(lefs):
    """-> (LEF paths OpenROAD accepts, notes). Reads each LEF in order (with the ones before it), repairs on errors."""
    lefs = [str(l) for l in lefs]; notes = []
    for k in range(len(lefs)):
        cur = lefs[k]; removed_v, removed_r = set(), set()
        for _ in range(6):
            log = read_with_openroad(lefs[:k] + [cur])
            fail = [l for l in log.splitlines() if l.startswith('FLOW_LEF_FAIL %d ' % (k + 1))]
            if not fail:
                break
            vias, rules = _undefined_names(log)
            vias -= removed_v; rules -= removed_r
            if not vias and not rules:
                errs = _errors(log)
                if k > 0:   # a cell LEF: leave it out (its cells are then left out of the DEF copy) and keep going
                    notes.append(f'{Path(lefs[k]).name}: OpenROAD rejects it ({errs[0] if errs else "error"}); left out')
                    cur = None
                    break
                raise C.StageError(f'OpenROAD rejects the technology LEF {Path(lefs[k]).name} and the errors are not ones '
                                   f'the flow can repair. All {len(errs)} error line(s):\n    ' + '\n    '.join(errs[:40]))
            removed_v |= vias; removed_r |= rules
            new = CACHE / C.sha256(lefs[k])[:16] / (Path(lefs[k]).stem + '.openroad.lef')
            new.parent.mkdir(parents=True, exist_ok=True)
            new.write_text(_strip(Path(cur).read_text(errors='replace'), vias, rules))
            cur = str(new)
        else:
            raise C.StageError(f'OpenROAD still rejects {Path(lefs[k]).name} after 6 repair rounds; errors:\n    '
                               + '\n    '.join(_errors(log)[:40]))
        if cur is not None and cur != lefs[k]:
            names = sorted(removed_v) + sorted(removed_r)
            notes.append(f'{Path(lefs[k]).name}: OpenROAD could not use {len(names)} via / via rule definition(s) '
                         f'({", ".join(names[:6])}{" ..." if len(names) > 6 else ""}); a copy without them is used')
        lefs[k] = cur
    return [l for l in lefs if l], notes


def check_def(lefs, def_in):
    """None when OpenROAD reads the DEF; otherwise the list of its error lines."""
    log = read_with_openroad(lefs, def_in)
    if any(l.startswith('FLOW_DEF_FAIL') for l in log.splitlines()) or 'DEF parser returns an error' in log:
        return _errors(log)
    return None


# ---------------------------------------------------------------- detailed router (TritonRoute) preflight
def _tech_copy(path, text, tag):
    new = CACHE / C.sha256(path)[:16] / (Path(path).stem + '.' + tag + '.lef')
    new.parent.mkdir(parents=True, exist_ok=True)
    new.write_text(text)
    return str(new)


def _vias_on_layers(text, layers):
    """names of the VIA / VIARULE blocks that use one of these layers"""
    out = set()
    for m in re.finditer(r'^\s*(VIA|VIARULE)\s+(\S+)[^\n]*\n(.*?)^\s*END\s+(\S+)\s*$', text, re.M | re.S):
        if m.group(4) == m.group(2) and any(re.search(r'^\s*LAYER\s+' + re.escape(l) + r'\s*;', m.group(3), re.M)
                                             for l in layers):
            out.add(m.group(2))
    return out


def unmark_mimcap(lefs):
    """The detailed router ignores LEF58_TYPE MIMCAP layers (e.g. a MIM capacitor top metal) and then stops on every
    via / via rule that uses one (DRT-0129 "Unknown layer CMT for viarule MT_CMT"); leaving those vias out instead
    leaves their cut layer without vias (DRT-0233). So a copy of the technology LEF drops only the MIMCAP mark: the
    layer is an ordinary metal layer for the router (signal routing still stops below it). -> (lefs, notes)"""
    lefs = [str(l) for l in lefs]
    text = Path(lefs[0]).read_text(errors='replace')
    mim = []

    def unmark(m):
        body = re.sub(r'^[ \t]*PROPERTY[ \t]+LEF58_TYPE[ \t]+"[^"]*\bMIMCAP\b[^"]*"[ \t]*;[ \t]*\r?\n', '', m.group(2), flags=re.M)
        if body != m.group(2):
            mim.append(m.group(1))
        return m.group(0).replace(m.group(2), body, 1)
    new = re.sub(r'^[ \t]*LAYER[ \t]+(\S+)[ \t]*\r?\n(.*?)^[ \t]*END[ \t]+\1\b', unmark, text, flags=re.M | re.S)
    if not mim:
        return lefs, [], []
    lefs[0] = _tech_copy(lefs[0], new, 'router')
    return lefs, mim, [f'MIM capacitor layer(s) {", ".join(mim)}: the detailed router ignores such layers and stops on '
                  'their vias, so the technology LEF copy drops the MIMCAP mark (no signal routing on them)']


LAST_PROBE_LOG = None


def router_probe(lefs, def_in, layers, skip_tracks=(), route_net=''):
    """Run the reroute script once with an empty guide (nothing is rerouted): the detailed router reads the whole
    technology and does pin access for every cell, which is where it stops on what it cannot use. -> error lines.
    route_net: instead really reroute this one net (global + detailed route), for designs without a gcell grid."""
    d = CACHE / ('router_probe' + ('_' + '_'.join(skip_tracks) if skip_tracks else '') + '_' + C.sha256(lefs[0])[:6]
                 + ('_net' if route_net else ''))
    d.mkdir(parents=True, exist_ok=True)
    (d / 'empty.guide').write_text('')
    log = d / 'route.log'
    global LAST_PROBE_LOG
    LAST_PROBE_LOG = log   # tools/diagnose.py prints what the router logged last
    try:
        C.run_openroad(C.OR_DIR / 'route.tcl', dict(LEFS=' '.join(map(str, lefs)), STATE_DEF=def_in, OUT_DEF=d / 'out.def',
                       LAYERS=layers, TARGETS='{' + route_net + '}' if route_net else '',
                       MODE='default' if route_net else 'probe', GUIDE=d / ('grt.guide' if route_net else 'empty.guide'),
                       DRC=d / 'drc.rpt', SKIP_TRACKS=' '.join(skip_tracks)), log, timeout=3600)
        return []
    except C.StageError:
        return [e for e in _errors(log.read_text(errors='replace')) if 'GRT-0253' not in e] or ['(no error line: see ' + str(log) + ')']


def fix_router(lefs, def_in, layers, skip_tracks=()):
    """Probe the detailed router; vias / via rules it rejects (DRT-0129 unknown layer) are left out of a copy of the
    technology LEF, together with every other via on that layer, and the probe repeats (at most 8 rounds).
    -> (lefs, notes, remaining error lines or [])"""
    lefs = [str(l) for l in lefs]; removed = set(); errs = []
    for _ in range(8):
        errs = router_probe(lefs, def_in, layers, skip_tracks)
        if not errs:
            break
        text = Path(lefs[0]).read_text(errors='replace')
        bad = re.findall(r'Unknown layer (\S+) for (?:viarule|via|VIA|VIARULE) (\S+?)\.?\s*$', '\n'.join(errs), re.M)
        names = ({v for _, v in bad} | _vias_on_layers(text, {l for l, _ in bad})) - removed
        if not names:
            break
        removed |= names
        lefs[0] = _tech_copy(lefs[0], _strip(text, names, names), 'router')
    notes = [f'the detailed router rejects {len(removed)} via / via rule(s) ({", ".join(sorted(removed)[:4])}'
             f'{" ..." if len(removed) > 4 else ""}): left out of the technology LEF copy'] if removed else []
    return lefs, notes, errs


# ---------------------------------------------------------------- MIM capacitor layers: let the router decide
TECH_TCL = r'''
foreach l $::env(LEFS) { if {[catch {read_lef $l} e]} { puts "FLOW_LEF_FAIL $e" } }
if {[catch {read_def $::env(DEF_IN)} e]} { puts "FLOW_DEF_FAIL $e" }
set f [open $::env(GUIDE) w]; close $f
catch {read_guides $::env(GUIDE)}
if {[catch {detailed_route -verbose 0} e]} { puts "FLOW_DRT_FAIL $e" }
puts FLOW_DONE
'''


def tech_probe(lefs):
    """technology errors of the detailed router for these LEFs (it parses the technology before anything else),
    using a tiny empty design: seconds. -> '[ERROR DRT-...' lines"""
    d = CACHE / 'tech_probe'; d.mkdir(parents=True, exist_ok=True)
    u = re.search(r'DATABASE\s+MICRONS\s+(\d+)', Path(lefs[0]).read_text(errors='replace'))
    u = int(u.group(1)) if u else 1000
    (d / 'probe.def').write_text(f'VERSION 5.8 ;\nDIVIDERCHAR "/" ;\nBUSBITCHARS "[]" ;\nDESIGN techprobe ;\n'
                                 f'UNITS DISTANCE MICRONS {u} ;\nDIEAREA ( 0 0 ) ( {100 * u} {100 * u} ) ;\nEND DESIGN\n')
    (d / 'probe.tcl').write_text(TECH_TCL)
    env = dict(os.environ, LEFS=' '.join(map(str, lefs)), DEF_IN=str(d / 'probe.def'), GUIDE=str(d / 'empty.guide'))
    try:
        r = subprocess.run([C.openroad_bin(), '-no_init', '-no_splash', '-exit', str(d / 'probe.tcl')], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
        log = r.stdout.decode(errors='replace')
    except subprocess.TimeoutExpired:
        return []
    (d / 'probe.log').write_text(log)
    return [l.strip() for l in log.splitlines() if re.search(r'\[ERROR (DRT|ODB)-\d+\]', l)]


def _mim_layers(text):
    return [n for n, b in ((m.group(1), m.group(2)) for m in
            re.finditer(r'^[ \t]*LAYER[ \t]+(\S+)[ \t]*\r?\n(.*?)^[ \t]*END[ \t]+\1\b', text, re.M | re.S))
            if re.search(r'LEF58_TYPE\s+"\s*TYPE\s+MIMCAP', b)]


def _drop_layer_geometry(text, layers):
    """MACRO PIN / OBS geometry on these layers left out ('LAYER x ;' and its shapes up to the next LAYER / END)"""
    out, skip = [], False
    for line in text.splitlines(True):
        m = re.match(r'^\s*LAYER\s+(\S+)\s*;', line)
        if m:
            skip = m.group(1) in layers
            if skip:
                continue
        elif skip and re.match(r'^\s*(RECT|POLYGON|PATH|WIDTH|ITERATE|\(|-?[\d.])', line):
            continue
        else:
            skip = False if re.match(r'^\s*(END|VIA|LAYER|PORT)\b', line) else skip
        out.append(line)
    return ''.join(out)


def mimcap_variants(lefs):
    """LEF58_TYPE MIMCAP layers (MIM capacitor metals): the old detailed router ignores them, which breaks either the
    via rules ON them (DRT-0129 unknown layer) or, with the mark dropped, the via rules that skip OVER them
    (DRT-0126 / DRT-0130 non-consecutive layers), or cell shapes on them (DRT-0094). Which way works depends on the
    PDK and the cells, so the flow setup tries these variants on the real design (router probe) and keeps the first
    one the router accepts:
      1 keep the mark, leave out the vias / via rules on the layer (and build no tracks on it)
      2 drop the mark (an ordinary metal layer for the router)
      3 remove the layer (and the cell geometry on it)
    -> [dict(desc, lefs, mim, skip, tech_errs)], technology-clean first; [] without MIMCAP layers"""
    lefs = [str(l) for l in lefs]
    text = Path(lefs[0]).read_text(errors='replace')
    mim = _mim_layers(text)
    if not mim:
        return []
    on = _vias_on_layers(text, mim)
    unmarked = re.sub(r'^[ \t]*PROPERTY[ \t]+LEF58_TYPE[ \t]+"[^"]*\bMIMCAP\b[^"]*"[ \t]*;[ \t]*\r?\n', '', text, flags=re.M)
    removed = re.sub(r'^[ \t]*LAYER[ \t]+(\S+)[ \t]*\r?\n.*?^[ \t]*END[ \t]+\1\b[^\n]*\n?',
                     lambda m: '' if m.group(1) in mim else m.group(0), _strip(text, on, on), flags=re.M | re.S)
    variants = [(f'keep the MIMCAP mark, leave out the {len(on)} via / via rule(s) on it', _strip(text, on, on), False),
                ('drop the MIMCAP mark', unmarked, False),
                ('remove the layer and the cell geometry on it', _drop_layer_geometry(removed, set(mim)), True)]
    out = []
    for k, (desc, new, cells_too) in enumerate(variants):
        cand = [_tech_copy(lefs[0], new, f'mim{k + 1}')]
        for l in lefs[1:]:
            if cells_too:
                t = Path(l).read_text(errors='replace')
                cand.append(_tech_copy(l, _drop_layer_geometry(t, set(mim)), f'nomim{k + 1}'))
            else:
                cand.append(l)
        # tracks are never built on a layer the router ignores (DRT-0094 "Cannot find layer")
        out.append(dict(desc=desc, lefs=cand, mim=mim, skip=mim if k == 0 else [], tech_errs=tech_probe(cand)))
    return sorted(out, key=lambda v: bool(v['tech_errs']))   # technology-clean variants first, in this order


def pick_mimcap(lefs):
    """the first technology-clean variant (see mimcap_variants) -> (lefs, MIM layer names, notes)"""
    v = mimcap_variants(lefs)
    if not v:
        return [str(l) for l in lefs], [], []
    return v[0]['lefs'], v[0]['mim'], [f'MIM capacitor layer(s) {", ".join(v[0]["mim"])}: "{v[0]["desc"]}"']


# ---------------------------------------------------------------- fixed vias for cut layers with only via rules
def add_default_vias(lefs, def_file=None):
    """The old detailed router needs at least one fixed VIA per cut layer between two metal layers (DRT-0233
    "V1 does not have any vias"); LEFs that give only VIARULE ... GENERATE for a cut layer get, in a copy of the
    technology LEF, one fixed VIA <rule>_FLOW DEFAULT built from that rule: its cut RECT, and the bottom / top
    metal rectangles grown by the rule's ENCLOSURE values. -> (lefs, notes)"""
    lefs = [str(l) for l in lefs]
    t = Path(lefs[0]).read_text(errors='replace')
    types = {m.group(1): (re.search(r'^\s*TYPE\s+(\S+)', m.group(2), re.M) or [None, ''])[1]
             for m in re.finditer(r'^[ \t]*LAYER[ \t]+(\S+)[ \t]*\r?\n(.*?)^[ \t]*END[ \t]+\1\b', t, re.M | re.S)}
    order = list(types)
    blocks = list(re.finditer(r'^[ \t]*(VIA|VIARULE)[ \t]+(\S+)([^\n]*)\n(.*?)^[ \t]*END[ \t]+\2\b[^\n]*\n?', t, re.M | re.S))

    def layers_of(body):
        out, cur = [], None
        for line in body.splitlines():
            m = re.match(r'^\s*LAYER\s+(\S+)\s*;', line)
            if m:
                cur = [m.group(1), []]; out.append(cur)
            elif cur is not None and line.strip():
                cur[1].append(line.strip())
        return out
    fixed_cuts = set()
    for b in blocks:
        if b.group(1) == 'VIA':
            fixed_cuts |= {l for l, _ in layers_of(b.group(4)) if types.get(l) == 'CUT'}
    new, made = [], []
    mim = set(_mim_layers(t))   # rules on a MIM capacitor layer last (the MIM handling may leave them out)
    for b in sorted(blocks, key=lambda b: any(l in mim for l, _ in layers_of(b.group(4)))):
        if b.group(1) != 'VIARULE' or 'GENERATE' not in b.group(3):
            continue
        ls = layers_of(b.group(4))
        cuts = [x for x in ls if types.get(x[0]) == 'CUT']
        mets = [x for x in ls if types.get(x[0]) == 'ROUTING']
        if len(cuts) != 1 or len(mets) != 2 or cuts[0][0] in fixed_cuts:
            continue
        cut = cuts[0]
        r = next((re.findall(r'-?[\d.]+', s) for s in cut[1] if s.startswith('RECT')), None)
        if not r or len(r) < 4:
            continue
        x1, y1, x2, y2 = (float(v) for v in r[:4])
        mets.sort(key=lambda x: order.index(x[0]))
        lines = [f'VIA {b.group(2)}_FLOW DEFAULT']
        for name, stmts in (mets[0], cut, mets[1]):
            lines.append(f'  LAYER {name} ;')
            if name == cut[0]:
                lines.append(f'    RECT {x1:g} {y1:g} {x2:g} {y2:g} ;')
                continue
            e = next((re.findall(r'-?[\d.]+', s) for s in stmts if s.startswith('ENCLOSURE')), ['0', '0'])
            ex, ey = (float(e[0]), float(e[1])) if len(e) >= 2 else (0., 0.)
            lines.append(f'    RECT {x1 - ex:g} {y1 - ey:g} {x2 + ex:g} {y2 + ey:g} ;')
        lines.append(f'END {b.group(2)}_FLOW\n')
        new.append('\n'.join(lines)); made.append(f'{b.group(2)}({cut[0]})'); fixed_cuts.add(cut[0])
    # a cut layer between two routing layers with neither a fixed VIA nor a usable VIARULE GENERATE: a via made by the
    # flow (cut_layer_vias), named <cut>_SYN so the router prefers real vias (the LEF's, then the design's own DEF
    # vias) over it
    syn = []
    for c, v in cut_layer_vias(t, def_file).items():
        if c in fixed_cuts or not v.get('rects'):
            continue
        lines = [f'VIA {c}_SYN DEFAULT', f'  # flow-made via: {v["how"]}']
        for name, r in v['rects']:
            lines += [f'  LAYER {name} ;', f'    RECT {r[0]:g} {r[1]:g} {r[2]:g} {r[3]:g} ;']
        lines.append(f'END {c}_SYN\n')
        new.append('\n'.join(lines)); syn.append(f'{c}_SYN({v["below"]}-{v["above"]}: {v["how"]})'); fixed_cuts.add(c)
    if not new:
        return lefs, []
    k = t.rfind('\nEND LIBRARY')
    k = k if k >= 0 else len(t)
    lefs[0] = _tech_copy(lefs[0], t[:k] + '\n' + '\n'.join(new) + t[k:], 'vias')
    notes = []
    if made:
        notes.append(f'{len(made)} cut layer(s) have only via rules, no fixed via (the router needs one: DRT-0233): '
                     f'a fixed via is made from each rule ({", ".join(made[:8])})')
    if syn:
        notes.append(f'{len(syn)} cut layer(s) have no via at all in the LEF (no VIA, no usable VIARULE GENERATE): the flow '
                     f'makes one ({"; ".join(syn[:10])}); routes use the vias of the design itself (DEF VIAS) first where '
                     'there are some')
    return lefs, notes


# ---------------------------------------------------------------- vias made from the cut layer rules
def _lef58(body, prop):
    """the text of PROPERTY <prop> "..." ; (it may span lines)"""
    m = re.search(r'PROPERTY\s+' + prop + r'\s+"(.*?)"\s*;', body, re.S)
    return m.group(1) if m else ''


def _enclosure(body, cls, side):
    """(kind, a, b) of the cut layer's metal overhang on one side (BELOW / ABOVE), from ENCLOSURE or LEF58_ENCLOSURE;
    kind 'ov' (two overhangs, either way round), 'endside' (along the metal, across it) or 'hv' (x, y); None if none.
    Statements without a WIDTH / LENGTH / EOL condition are preferred (they hold for a plain wire)."""
    stm = re.findall(r'^\s*(ENCLOSURE\b[^;]*);', body, re.M)
    stm += [s.strip() for s in _lef58(body, 'LEF58_ENCLOSURE').split(';') if s.strip().startswith('ENCLOSURE')]
    best = None
    for s in stm:
        m = re.search(r'\bCUTCLASS\s+(\S+)', s)
        if m and cls and m.group(1) != cls:
            continue
        sd = 'BELOW' if re.search(r'\bBELOW\b', s) else 'ABOVE' if re.search(r'\bABOVE\b', s) else None
        if sd not in (None, side):
            continue
        m = re.search(r'\bEND\s+([\d.]+)\s+SIDE\s+([\d.]+)', s)
        hv = re.search(r'\bHORIZONTAL\s+([\d.]+)\s+VERTICAL\s+([\d.]+)', s)
        rest = re.sub(r'\b(ENCLOSURE|BELOW|ABOVE)\b|\bCUTCLASS\s+\S+', ' ', s).split()
        if m:
            e = ('endside', float(m.group(1)), float(m.group(2)))
        elif hv:
            e = ('hv', float(hv.group(1)), float(hv.group(2)))
        elif len(rest) >= 2 and all(re.match(r'^[\d.]+$', x) for x in rest[:2]):
            e = ('ov', float(rest[0]), float(rest[1]))
        else:
            continue
        rank = (bool(re.search(r'\b(WIDTH|LENGTH|EOL|EXTRACUT|REDUNDANTCUT|PARALLEL|CONCAVECORNERS)\b', s)), sd is None)
        if best is None or rank < best[0]:
            best = (rank, e)
    return best[1] if best else None


def _def_cut_vias(def_file):
    """[(via name, {layer: (x1, y1, x2, y2 um, number of rects)})] of the DEF's own vias (VIAS section)"""
    try:
        t = Path(def_file).read_text(errors='replace')
    except (OSError, TypeError):
        return []
    m = re.search(r'^\s*UNITS\s+DISTANCE\s+MICRONS\s+(\d+)', t, re.M); u = float(m.group(1)) if m else 1000.
    s = re.search(r'^[ \t]*VIAS[ \t]+\d+[ \t]*;[^\n]*\n(.*?)^[ \t]*END[ \t]+VIAS\b', t, re.M | re.S)
    if not s:
        return []
    from .router import Design
    out = []
    for st in re.split(r'(?<=;)\s*\n', s.group(1)):
        st = st.strip()
        if not st.startswith('-'):
            continue
        sh = Design._def_via(None, st)
        by = {}
        for l, r in sh:
            by.setdefault(l, []).append(r)
        out.append((st.split()[1], {l: (min(r[0] for r in rs) / u, min(r[1] for r in rs) / u,
                                                          max(r[2] for r in rs) / u, max(r[3] for r in rs) / u, len(rs))
                                                      for l, rs in by.items()}))
    return out


def cut_layer_vias(tech_text, def_file=None):
    """{cut layer: dict(below, above, info, how, rects [(layer, (x1, y1, x2, y2) um)])} for every cut layer between
    two routing layers: the via the flow would make there. The cut size comes from the cut layer WIDTH, else its
    LEF58_CUTCLASS (smallest class), else the DEF's own via on that cut layer, else the DEF via on the nearest cut
    layer (not wider than the two metals), else the narrower metal WIDTH; the metal overhang from ENCLOSURE /
    LEF58_ENCLOSURE, else the shape of that DEF via (overhang along the metal direction / across it), else 0.3 x cut
    along the metal and none across. Each metal is at least its routing WIDTH wide, the longer side along the layer
    direction. Cut layers next to a MIM capacitor layer get none."""
    t = tech_text
    blocks = [(m.group(1), m.group(2)) for m in re.finditer(r'^[ \t]*LAYER[ \t]+(\S+)[ \t]*\r?\n(.*?)^[ \t]*END[ \t]+\1\b', t, re.M | re.S)]
    order = []; types = {}; body = {}
    for n, b in blocks:
        ty = re.search(r'^\s*TYPE\s+(\S+)', b, re.M)
        if ty and n not in types:
            order.append(n); types[n] = ty.group(1); body[n] = b
    mim = set(_mim_layers(t))
    mg = re.search(r'^\s*MANUFACTURINGGRID\s+([\d.]+)', t, re.M); mg = float(mg.group(1)) if mg else 0.0005
    grid = lambda v: round(round(v / mg) * mg, 6)
    width = lambda l: float((re.search(r'^\s*WIDTH\s+([\d.]+)\s*;', body.get(l, ''), re.M) or [0, 0])[1])
    hor = lambda l: (re.search(r'^\s*DIRECTION\s+(\S+)', body.get(l, ''), re.M) or [0, 'HORIZONTAL'])[1].upper().startswith('H')
    dv = _def_cut_vias(def_file) if def_file else []
    pat = {}   # cut layer -> (via name, cut (w, h), along, across) from the DEF's own single-cut vias
    for name, by in dv:
        cuts = [l for l in by if types.get(l) == 'CUT']
        mets = [l for l in by if types.get(l) == 'ROUTING']
        if len(cuts) != 1 or len(mets) != 2 or by[cuts[0]][4] != 1:
            continue
        c = by[cuts[0]]; cw, ch = c[2] - c[0], c[3] - c[1]
        al, ac = [], []
        for l in mets:
            r = by[l]; ex, ey = ((r[2] - r[0]) - cw) / 2., ((r[3] - r[1]) - ch) / 2.
            al.append(ex if hor(l) else ey); ac.append(ey if hor(l) else ex)
        p = (name, (cw, ch), max(0., max(al)), max(0., min(ac)))
        if cuts[0] not in pat or cw * ch < pat[cuts[0]][1][0] * pat[cuts[0]][1][1]:
            pat[cuts[0]] = p
    out = {}
    for i, c in enumerate(order):
        if types[c] != 'CUT':
            continue
        # the routing layers next to it; a MASTERSLICE mark layer between them is skipped, but not another cut layer
        # (a cut that only touches device layers, e.g. a poly contact, gets none)
        lo = next((x for x in reversed(order[:i]) if types.get(x) in ('ROUTING', 'CUT')), None)
        hi = next((x for x in order[i + 1:] if types.get(x) in ('ROUTING', 'CUT')), None)
        if types.get(lo) != 'ROUTING' or types.get(hi) != 'ROUTING':
            continue
        b = body[c]
        info = dict(width=(re.search(r'^\s*WIDTH\s+([\d.]+)\s*;', b, re.M) or [0, None])[1],
                    spacing=(re.search(r'^\s*SPACING\s+([\d.]+)', b, re.M) or [0, None])[1],
                    enclosure=bool(re.search(r'^\s*ENCLOSURE\b', b, re.M)), lef58_cutclass=bool(_lef58(b, 'LEF58_CUTCLASS')),
                    lef58_enclosure=bool(_lef58(b, 'LEF58_ENCLOSURE')), lef58_spacing=bool(re.search(r'LEF58_SPACING', b)),
                    properties=sorted(set(re.findall(r'PROPERTY\s+(\S+)', b))))
        v = dict(below=lo, above=hi, info=info, how='', rects=[])
        out[c] = v
        if lo in mim or hi in mim or c in mim:
            v['how'] = 'none: next to a MIM capacitor layer'; continue
        # cut size
        cls = None; how = []
        near = sorted(pat, key=lambda k: (abs(order.index(k) - i), order.index(k) > i))
        if info['width']:
            cw = ch = float(info['width']); how.append(f'cut {cw:g} from the cut layer WIDTH')
        else:
            cc = re.findall(r'CUTCLASS\s+(\S+)\s+WIDTH\s+([\d.]+)(?:\s+LENGTH\s+([\d.]+))?', _lef58(b, 'LEF58_CUTCLASS'))
            if cc:
                cls, w_, l_ = min(cc, key=lambda x: float(x[1]) * float(x[2] or x[1]))
                cw, ch = float(w_), float(l_ or w_); how.append(f'cut {cw:g} x {ch:g} from LEF58_CUTCLASS {cls}')
            elif near:
                p = pat[near[0]]; m_ = min(width(lo), width(hi)) or max(p[1])
                cw, ch = min(p[1][0], m_), min(p[1][1], m_)
                how.append(f'cut {cw:g} x {ch:g} from the DEF via {p[0]} on {near[0]}')
            else:
                cw = ch = min(width(lo), width(hi)); how.append(f'cut {cw:g} = the narrower metal width (nothing else given)')
        if not cw:
            v['how'] = 'none: no cut size found'; continue
        rects = []
        enc_how = None
        for l, side in ((lo, 'BELOW'), (hi, 'ABOVE')):
            e = _enclosure(b, cls, side)
            h_ = hor(l)
            if e is None:
                if near:
                    p = pat[near[0]]; e = ('endside', p[2], p[3]); enc_how = enc_how or f'overhang like the DEF via {p[0]} ({p[2]:g} along, {p[3]:g} across)'
                else:
                    e = ('endside', 0.3 * min(cw, ch), 0.); enc_how = enc_how or 'overhang 0.3 x cut along the metal (nothing given)'
            else:
                enc_how = enc_how or 'overhang from the LEF ENCLOSURE'
            if e[0] == 'hv':
                ex, ey = e[1], e[2]
            else:
                al, ac = (max(e[1], e[2]), min(e[1], e[2])) if e[0] == 'ov' else (e[1], e[2])
                ex, ey = (al, ac) if h_ else (ac, al)
            mw = width(l) / 2.
            hx, hy = max(cw / 2. + ex, mw), max(ch / 2. + ey, mw)
            rects.append((l, (grid(-hx), grid(-hy), grid(hx), grid(hy))))
        v['rects'] = [rects[0], (c, (grid(-cw / 2.), grid(-ch / 2.), grid(cw / 2.), grid(ch / 2.))), rects[1]]
        v['how'] = ', '.join(how + [enc_how])
    return out
