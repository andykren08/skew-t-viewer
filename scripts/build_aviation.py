#!/usr/bin/env python3
"""Aviation quick-look tables (ceiling, visibility, surface wind, low-level wind shear)
for the TAF sites, built from the BUFKIT files that fetch_bufkit.py already downloaded.

This is a Python port of the NCL scripts aviation.ncl, visibility.ncl, wind-dir.ncl and
windshear.ncl.  The rules are the same; places where they differ are marked  # NOTE.

Usage:  python3 scripts/build_aviation.py site/data site/aviation [--now YYYYMMDDHH]

Reads   <data>/manifest.json and <data>/<MODEL>/<run>/<STN>.buf.gz
Writes  <out>/data.json   the current tables plus the previous snapshots (run history)

History: each build is one snapshot.  The previous snapshots are read back from the live
site (PAGES_URL/aviation/data.json), so nothing has to be committed to the repository.
"""
import datetime as dt
import gzip
import json
import math
import os
import pathlib
import re
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

SITES = ["INT", "GSO", "RDU", "FAY", "RWI"]          # TAF sites (K prefix is added)
MODELS = ["GFS", "RAP", "HRRR", "RRFS"]                      # column order in the tables
VMODELS = ["GFS", "REFS", "RAP", "HRRR", "RRFS"]           # visibility table also has REFS (GRIB only)
MAX_STEPS = 42                                        # first 42 forecast steps, like the NCL
KEEP_SNAPSHOTS = 5                                    # current + 4 earlier
MIN_GAP_MIN = 20                                      # a new snapshot only if the last is older than this
HUMIDITY_SETTING = 95.0                               # cloud where RH >= this (liquid or ice)
FT = 3.28084
KM_TO_SM = 0.621371

TIME_RE = re.compile(r"TIME\s*=\s*(\d{2})(\d{2})(\d{2})/(\d{2})(\d{2})")
SELV_RE = re.compile(r"SELV\s*=\s*(-?[\d.]+)")
NUM_RE = re.compile(r"^-?\d+(\.\d*)?$")


def rnd(x):
    """NCL round(): half away from zero."""
    return int(math.floor(x + 0.5)) if x >= 0 else -int(math.floor(-x + 0.5))


# ------------------------------------------------------------------ BUFKIT parsing
def tokens(lines):
    out = []
    for ln in lines:
        out.extend(ln.split())
    return out


def is_numeric_line(ln):
    t = ln.split()
    return bool(t) and all(NUM_RE.match(x) for x in t)


def parse_buf(txt):
    """-> dict(init, selv_ft, steps=[{label, levels:[{name:value}]}], sfc={'YYMMDD/HHMM':{name:value}})"""
    lines = txt.splitlines()
    names = None
    for ln in lines[:10]:
        if ln.startswith("SNPARM"):
            names = ln.split("=", 1)[1].strip().split(";")
    if not names:
        return None
    stid = [i for i, ln in enumerate(lines) if ln.startswith("STID")]
    sfc_i = next((i for i, ln in enumerate(lines) if ln.startswith("STN YYMMDD/HHMM")), len(lines))
    if not stid:
        return None
    steps, selv_m, init = [], None, None
    for n, i0 in enumerate(stid):
        i1 = stid[n + 1] if n + 1 < len(stid) else len(lines)
        i1 = min(i1, sfc_i)
        blk = lines[i0:i1]
        m = TIME_RE.search(blk[0])
        if not m:
            continue
        yy, mo, dd, hh, mi = map(int, m.groups())
        if init is None:
            init = dt.datetime(2000 + yy, mo, dd, hh, mi, tzinfo=dt.timezone.utc)
        if selv_m is None:
            for ln in blk[:4]:
                s = SELV_RE.search(ln)
                if s:
                    selv_m = float(s.group(1))
                    break
        h = next((k for k, ln in enumerate(blk) if ln.startswith("PRES TMPC")), None)
        if h is None:
            continue
        k = h + 1
        while k < len(blk) and not is_numeric_line(blk[k]):   # second header line(s)
            k += 1
        flat = [float(x) for x in tokens(l for l in blk[k:] if is_numeric_line(l))]
        nn = len(names)
        levels = [dict(zip(names, flat[j:j + nn])) for j in range(0, len(flat) - nn + 1, nn)]
        steps.append({"label": f"{dd:02d}/{hh:02d}", "key": f"{yy:02d}{mo:02d}{dd:02d}/{hh:02d}{mi:02d}",
                      "levels": levels})
    # hourly surface table (visibility is here for some models)
    sfc = {}
    if sfc_i < len(lines):
        k = sfc_i
        hdr = []
        while k < len(lines) and not re.match(r"^\d+\s+\d{6}/\d{4}", lines[k]):
            hdr += lines[k].split()
            k += 1
        flat = tokens(lines[k:])
        nn = len(hdr)
        for j in range(0, len(flat) - nn + 1, nn):
            row = dict(zip(hdr, flat[j:j + nn]))
            sfc[row.get("YYMMDD/HHMM")] = {a: (float(b) if NUM_RE.match(b) else None) for a, b in row.items()}
    if not steps or selv_m is None:
        return None
    return {"init": init, "selv_ft": selv_m * FT, "steps": steps, "sfc": sfc}


def load(data, model, rid, stn):
    p = data / model / rid / f"{stn}.buf.gz"
    if not p.exists():
        return None
    try:
        return parse_buf(gzip.decompress(p.read_bytes()).decode("utf-8", "replace"))
    except Exception as e:
        print(f"  ! {p}: {e}", file=sys.stderr)
        return None


# ------------------------------------------------------------------ physics helpers
def es_liq(tc):                      # hPa, Bolton
    return 6.112 * math.exp(17.67 * tc / (tc + 243.5))


def es_ice(tc):                      # hPa, Murphy & Koop (2005)
    t = tc + 273.15
    return math.exp(9.550426 - 5723.265 / t + 3.53068 * math.log(t) - 0.00728332 * t) / 100.0


def rh_max(tc, td):
    """Larger of RH with respect to water and to ice (the NCL combines both)."""
    e = es_liq(td)
    return max(100 * e / es_liq(tc), 100 * e / es_ice(tc))


def good(v):
    return v is not None and v > -9000


# ------------------------------------------------------------------ per-model products
def category_ceiling(h):
    if 3000 < h <= 30000:
        return "w"
    if 1000 <= h <= 3000:
        return "mvfr"
    if 500 <= h < 1000:
        return "ifr"
    if h < 500:
        return "lifr"
    return "w"   # above 30000 ft: stays VFR/white, as in the NCL


def ceilings(m):
    """{label: (text, color, ceiling_ft or None)}"""
    out = {}
    steps = m["steps"][:]
    first = steps[0]["levels"]
    hf = [lv["HGHT"] * FT - m["selv_ft"] for lv in first]
    idx0 = [i for i, h in enumerate(hf) if 200.0 <= h < 38000.0]
    for st in steps:
        lv = st["levels"]
        idx = idx0 if len(lv) == len(first) else [i for i, l in enumerate(lv) if 200.0 <= l["HGHT"] * FT - m["selv_ft"] < 38000.0]
        low = None
        for i in idx:
            l = lv[i]
            if not (good(l.get("TMPC")) and good(l.get("DWPC"))):
                continue
            if rh_max(l["TMPC"], l["DWPC"]) >= HUMIDITY_SETTING:
                h = 100 * rnd((l["HGHT"] * FT - m["selv_ft"]) / 100.0)
                low = h if low is None else min(low, h)
        if low is None:
            out[st["label"]] = ("--", "w", None)
        else:
            shown = 100 if low < 200 else low
            out[st["label"]] = (str(shown), category_ceiling(low), float(shown))
    return out


def sfc_winds(m):
    out = {}
    for st in m["steps"]:
        l = st["levels"][0]
        if not (good(l.get("DRCT")) and good(l.get("SKNT"))):
            continue
        s = rnd(l["SKNT"])
        d = rnd(rnd(l["DRCT"] / 10.0) * 10)
        if d % 360 == 0:
            d = 360 if s > 0 else 0
        txt = "00000KT" if s == 0 else f"{d:03d}{s:02d}KT"
        col = "org" if s >= 25 else "ylw" if s >= 15 else "w"
        out[st["label"]] = (txt, col, (d, s))
    return out


def shear_cat(mag):
    return "pur" if mag >= 40 else "red" if mag >= 30 else "gld" if mag >= 20 else "none"


def shears(m):
    """Max vector wind difference between any two levels below ~2000 ft AGL."""
    out = {}
    first = m["steps"][0]["levels"]
    idx0 = [i for i, l in enumerate(first) if l["HGHT"] * FT - m["selv_ft"] < 2100.0]
    for st in m["steps"]:
        lv = st["levels"]
        idx = idx0 if len(lv) == len(first) else [i for i, l in enumerate(lv) if l["HGHT"] * FT - m["selv_ft"] < 2100.0]
        idx = [i for i in idx if good(lv[i].get("SKNT")) and good(lv[i].get("DRCT"))]
        if len(idx) < 2:
            continue
        best = (-1.0, None)
        for a in range(len(idx) - 1):
            la = lv[idx[a]]
            for b in range(a + 1, len(idx)):
                lb = lv[idx[b]]
                sh = math.sqrt(max(0.0, la["SKNT"] ** 2 + lb["SKNT"] ** 2 -
                                   2 * la["SKNT"] * lb["SKNT"] * math.cos(math.radians(lb["DRCT"] - la["DRCT"]))))
                if sh > best[0]:
                    best = (sh, lb)
        mag, top = best
        mag_i = rnd(mag)
        spd = rnd(top["SKNT"])
        d = rnd(top["DRCT"]) % 360
        if d == 0 and spd > 0:
            d = 360
        h_ft = max(0, rnd(top["HGHT"] * FT - m["selv_ft"]))
        hund = h_ft // 100
        # NOTE: the NCL built the height/direction text from the first digits of the number,
        # which gives wrong text for heights < 100 ft or directions < 100 deg. Written out properly here.
        txt = f"WS{hund:03d}/{d:03d}{spd:02d}KT" if mag_i >= 20 else "--"
        out[st["label"]] = (txt, shear_cat(mag_i), (mag_i, hund, d, spd))
    return out


def vis_cat(v):
    return "w" if v > 5 else "mvfr" if v >= 3 else "ifr" if v >= 1 else "lifr"


def vis_text(v):
    if v >= 1:
        return str(v) if isinstance(v, int) else str(rnd(v))
    return "3/4" if v >= 0.75 else "1/2" if v >= 0.5 else "1/4"


def visibilities(m):
    """Model surface visibility (VSBK, km) from the hourly surface table, if the model has it."""
    out = {}
    for st in m["steps"]:
        row = m["sfc"].get(st["key"])
        v = row.get("VSBK") if row else None
        if v is None or v < 0 or v > 9000:
            continue
        sm = min(10.0, v * KM_TO_SM)
        if sm > 1:
            sm = float(rnd(sm))
        out[st["label"]] = (vis_text(sm), vis_cat(sm), sm)
    return out


# ------------------------------------------------------------------ summary tables
NA = ["NA", "w"]


def avg_ceiling(vals):
    v = [x[2] for x in vals if x and x[2] is not None]   # NOTE same as NCL: models with no cloud ("--") are left out
    if not v:
        return ["--", "w"]
    a = rnd(sum(v) / len(v) / 100.0) * 100
    return [str(a), "w" if a > 3000 else "mvfr" if a >= 1000 else "ifr" if a >= 500 else "lifr"]


def avg_vis(vals):
    v = [x[2] for x in vals if x]
    if not v:
        return NA[:]
    a = sum(v) / len(v)
    if a >= 1:
        a = rnd(a)
    return [str(a) if a >= 1 else vis_text(a), vis_cat(a)]


def vec_avg(pairs):
    u = sum(-s * math.sin(math.radians(d)) for d, s in pairs) / len(pairs)
    v = sum(-s * math.cos(math.radians(d)) for d, s in pairs) / len(pairs)
    spd = math.hypot(u, v)
    d = math.degrees(math.atan2(-u, -v)) % 360
    di = rnd(d / 10.0) * 10
    si = rnd(spd)
    if di % 360 == 0:
        di = 360 if si > 0 else 0
    return di, si


def avg_wind(vals):
    p = [x[2] for x in vals if x]
    if not p:
        return NA[:]
    d, s = vec_avg(p)
    if s == 0:
        return ["00000KT", "w"]
    return [f"{d:03d}{s:02d}KT", "org" if s >= 25 else "ylw" if s >= 15 else "w"]


def avg_shear(vals):
    p = [x[2] for x in vals if x and x[0] != "--"]     # NOTE same as NCL: only models that show >= 20 kt are averaged
    if not p:
        return ["--", "none"]
    mag = rnd(sum(x[0] for x in p) / len(p))
    if mag < 20:
        return ["--", "none"]
    hund = rnd(sum(x[1] for x in p) / len(p))
    d, s = vec_avg([(x[2], x[3]) for x in p])
    return [f"WS{hund:03d}/{d:03d}{s:02d}KT", shear_cat(mag)]


KINDS = {
    "ceil": (ceilings, avg_ceiling),
    "vis": (visibilities, avg_vis),
    "wind": (sfc_winds, avg_wind),
    "shear": (shears, avg_shear),
}


def grib_cells(per_site):
    """GRIB visibility {label: statute miles} -> the same cells as visibilities()."""
    out = {}
    for lab, sm in per_site.items():
        sm = min(10.0, sm)
        if sm > 1:
            sm = float(rnd(sm))
        out[lab] = (vis_text(sm), vis_cat(sm), sm)
    return out


TREND_RUNS = 2        # earlier runs of each model drawn behind the charts
TREND_SERIES = {      # chart series -> (cell function, value taken from a cell)
    "ceil": (ceilings, lambda c: 250 if c[2] is None else c[2] / 100.0),          # hundreds of ft, 250 = no ceiling (as the page plots it)
    "wspd": (sfc_winds, lambda c: c[2][1]),
    "wdir": (sfc_winds, lambda c: c[2][0] if c[2][1] > 0 else None),
    "shear": (shears, lambda c: c[2][0]),
    "vis": (visibilities, lambda c: {"1/4": .25, "1/2": .5, "3/4": .75}.get(c[0]) or float(c[0])),
}


def build_trend(data, manifest, stn, site, rows_labels, gv):
    """Values from earlier runs of each model, aligned to the table's time rows."""
    cells = {}                                      # (model, k) -> {fn name: {label: cell}}
    tr = {"labels": rows_labels, "inits": {}, "s": {k: {} for k in TREND_SERIES}}
    for n in VMODELS:
        runs = manifest.get("models", {}).get(n, {}).get("runs", [])
        tr["inits"][n] = []
        for j in range(1, TREND_RUNS + 1):
            p = load(data, n, runs[j]["id"], stn) if n in MODELS and len(runs) > j else None
            grib = gv.get(n, {}).get("prior", [])
            g = grib[j - 1] if len(grib) >= j else None
            init = (p["init"] if p else g["init"] if g else None)
            tr["inits"][n].append(init.strftime("%m/%d/%y %HZ") if init else None)
            for k, (fn, pick) in TREND_SERIES.items():
                if k not in ("vis",) and n not in MODELS:
                    continue                        # REFS has no BUFKIT file: visibility only
                per = {}
                if p:
                    per = fn(p)
                if k == "vis" and g and g["vis"].get(site):
                    per = grib_cells(g["vis"][site])
                vals = [(pick(per[lab]) if lab in per else None) for lab in rows_labels]
                tr["s"][k].setdefault(n, []).append(vals if any(v is not None for v in vals) else None)
    return tr


def build_snapshot(data, manifest, now_hour, gv=None):
    gv = gv or {}
    runs = {}
    for name in MODELS:
        mi = manifest.get("models", {}).get(name)
        if mi and mi.get("runs"):
            runs[name] = mi["runs"][0]["id"]
    snap = {"built": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
            "inits": {}, "inits_vis": {}, "sites": {},
            "cols": {"ceil": MODELS, "vis": VMODELS, "wind": MODELS, "shear": MODELS}}
    # RAP is only a visibility column if its BUFKIT files carry a visibility value (HRRR/RRFS often don't)
    # RAP's BUFKIT VSBK looked unreliable (stuck at 1/4 SM in many hours), so RAP is a visibility column only
    # when its GRIB visibility was fetched (or RAP_BUFKIT_VIS=1 is set for testing).
    if "RAP" not in gv and not (os.environ.get("RAP_BUFKIT_VIS") == "1" and any(
            (p := load(data, "RAP", runs["RAP"], "K" + st)) and visibilities(p) for st in SITES)):
        snap["cols"]["vis"] = [n for n in VMODELS if n != "RAP"]
    for site in SITES:
        stn = "K" + site
        parsed = {n: load(data, n, rid, stn) for n, rid in runs.items()}
        for n, p in parsed.items():
            if p and n not in snap["inits"]:
                snap["inits"][n] = p["init"].strftime("%m/%d/%y %HZ")
        ok = {n: p for n, p in parsed.items() if p}
        if not ok:
            continue
        base = ok.get("GFS") or next(iter(ok.values()))
        labels = [s["label"] for s in base["steps"]]
        # rows start at the current hour and run MAX_STEPS hours, so an older GFS run
        # (the 00Z one is still the newest for several hours) doesn't shorten the table
        keys = [s["key"] for s in base["steps"]]
        want = now_hour.strftime("%y%m%d/%H00")
        start = next((i for i, k in enumerate(keys) if k >= want), len(keys))
        rows_labels = labels[start:start + MAX_STEPS]
        site_out = {}
        for kind, (fn, avgfn) in KINDS.items():
            cols = snap["cols"]["vis"] if kind == "vis" else MODELS
            per = {n: (fn(ok[n]) if n in ok else {}) for n in cols}
            if kind == "vis":
                for n in cols:        # GRIB visibility wins; the BUFKIT VSBK column is the fallback
                    g = gv.get(n, {}).get("vis", {}).get(site)
                    if g:
                        per[n] = grib_cells(g)
                    elif n == "RAP" and "RAP" in gv:
                        per[n] = {}           # RAP visibility is GRIB-only; never the suspect BUFKIT column
            rows = []
            for lab in rows_labels:
                cells, vals = [], []
                for n in cols:
                    v = per[n].get(lab)
                    if v is None:
                        # a model that is present but has no value here: "NA" (as the NCL does for missing times)
                        cells.append(NA[:])
                        vals.append(None)
                    else:
                        # shear cells also carry the real magnitude (kt) so the page can chart hours below 20 kt
                        cells.append([v[0], v[1]] + ([v[2][0]] if kind == "shear" else []))
                        vals.append(v)
                avg = avgfn(vals)
                if kind == "shear":   # chart average = mean over every model that has a value (the table average only uses >= 20 kt)
                    mags = [x[2][0] for x in vals if x]
                    avg = avg + [round(sum(mags) / len(mags), 1)] if mags else avg
                rows.append([lab] + cells + [avg])
            site_out[kind] = rows
        snap["sites"][site] = site_out
        snap.setdefault("trend", {})[site] = build_trend(data, manifest, stn, site, rows_labels, gv)
    for n in snap["cols"]["vis"]:
        if n in gv:
            snap["inits_vis"][n] = gv[n]["init"].strftime("%m/%d/%y %HZ")
        elif n in snap["inits"]:
            snap["inits_vis"][n] = snap["inits"][n]
    return snap


def fetch_previous(pages_url):
    if not pages_url:
        return []
    try:
        req = urllib.request.Request(f"{pages_url}/aviation/data.json", headers={"User-Agent": "NWS-RAH-aviation/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read()).get("snapshots", [])
    except Exception as e:
        print(f"no previous aviation history ({e})")
        return []


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    data = pathlib.Path(args[0] if args else "site/data")
    out = pathlib.Path(args[1] if len(args) > 1 else "site/aviation")
    now = dt.datetime.now(dt.timezone.utc)
    for a in sys.argv[1:]:
        if a.startswith("--now"):
            v = a.split("=", 1)[1] if "=" in a else sys.argv[sys.argv.index(a) + 1]
            now = dt.datetime.strptime(v, "%Y%m%d%H").replace(tzinfo=dt.timezone.utc)
    now_hour = now.replace(minute=0, second=0, microsecond=0)
    manifest = json.loads((data / "manifest.json").read_text())
    pages = os.environ.get("PAGES_URL", "").rstrip("/")
    gv, vcache = {}, {}
    if os.environ.get("AVIATION_GRIB", "1") != "0":
        try:
            import grib_vis
            coords = manifest.get("coords", {})
            sites_ok = [s for s in SITES if "K" + s in coords]
            if sites_ok:
                gv, vcache = grib_vis.collect(now, sites_ok, {s: coords["K" + s] for s in sites_ok},
                                              grib_vis.load_cache(pages))
            else:
                print("no station coordinates in the manifest; skipping GRIB visibility", file=sys.stderr)
        except Exception as e:
            print(f"GRIB visibility skipped: {type(e).__name__}: {e}", file=sys.stderr)
    snap = build_snapshot(data, manifest, now_hour, gv)
    if not snap["sites"]:
        sys.exit("No aviation data could be built; leaving the site as it is.")
    prev = fetch_previous(pages)
    hist = []
    if prev:
        newest = dt.datetime.fromisoformat(prev[0]["built"])
        age = (dt.datetime.fromisoformat(snap["built"]) - newest).total_seconds() / 60
        # same inputs and built a few minutes ago (e.g. a push-triggered rebuild): replace instead of adding
        hist = prev[1:] if age < MIN_GAP_MIN else prev
    for h in hist:
        h.pop("trend", None)          # prior-run lines are only kept for the newest snapshot
    snaps = ([snap] + hist)[:KEEP_SNAPSHOTS]
    out.mkdir(parents=True, exist_ok=True)
    (out / "vis_cache.json").write_text(json.dumps(vcache, separators=(",", ":")))
    (out / "data.json").write_text(json.dumps({"updated": snap["built"], "snapshots": snaps}, separators=(",", ":")))
    print(f"aviation: {len(snap['sites'])} sites, inits {snap['inits']}, {len(snaps)} snapshot(s)")


if __name__ == "__main__":
    main()


