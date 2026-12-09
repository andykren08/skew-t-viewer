#!/usr/bin/env python3
"""Model visibility at the TAF sites from NOMADS GRIB2 files (replaces run_visibility.sh).

Same sources as the office script:
  HRRR  filter_hrrr_2d.pl        (VIS surface, small box)      f01-f18 (f01-f48 for 00/06/12/18Z runs)
  GFS   filter_gfs_0p25_1hr.pl   (VIS surface, small box)      f001-f051
  RRFS  rrfs.tHHz.2dfld.3km.fFFF.conus.grib2   (whole file)    f001-f036
  REFS  refs.tHHz.mean.fFF.conus.grib2         (whole file)    f01-f36
  RAP   rap.tHHz.awp130bgrbfFF.grib2           (whole file)    f01-f21 (f01-f51 for 03/09/15/21Z runs)
HRRR and GFS come as small subsets.  RRFS and REFS are whole files, so only the VIS
message is fetched, using the .idx file next to each one (HTTP byte range).

Values found are kept in aviation/vis_cache.json on the live site, so a normal build only
downloads forecast hours that are new.  Everything here is fail-soft: any problem leaves a
model's visibility as NA and never stops the rest of the aviation build.

Needs:  pip install pygrib numpy
"""
import datetime as dt
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

NOMADS = "https://nomads.ncep.noaa.gov"
BOX = "toplat=40&leftlon=278&rightlon=285&bottomlat=30"     # lat 30-40N, lon 82-75W (same as the NCL downloads)
M_TO_SM = 0.000621371
UA = "NWS-RAH-aviation/1.0 (GitHub Actions)"
THREADS = int(os.environ.get("GRIB_THREADS", "4"))
KEEP_RUNS = 3                                                # runs kept in the cache (current + 2 earlier)
BUDGET_S = int(os.environ.get("GRIB_BUDGET_S", "600"))       # stop downloading after this many seconds


def _hrrr_hours(run):
    return range(1, 49) if run.hour % 6 == 0 else range(1, 19)


MODELS = {
    "GFS": dict(
        mode="filter", hours=lambda r: range(1, 52),
        url=lambda r, h: (f"{NOMADS}/cgi-bin/filter_gfs_0p25_1hr.pl?dir=%2Fgfs.{r:%Y%m%d}%2F{r:%H}%2Fatmos"
                          f"&file=gfs.t{r:%H}z.pgrb2.0p25.f{h:03d}&var_VIS=on&lev_surface=on&subregion=&{BOX}"),
        runs=lambda now: _six_hourly(now)),
    "REFS": dict(
        mode="idx", hours=lambda r: range(1, 37),
        url=lambda r, h: (f"{NOMADS}/pub/data/nccf/com/refs/prod/refs.{r:%Y%m%d}/{r:%H}/ensprod/"
                          f"refs.t{r:%H}z.mean.f{h:02d}.conus.grib2"),
        runs=lambda now: _six_hourly(now)),
    "HRRR": dict(
        mode="filter", hours=_hrrr_hours,
        url=lambda r, h: (f"{NOMADS}/cgi-bin/filter_hrrr_2d.pl?dir=%2Fhrrr.{r:%Y%m%d}%2Fconus"
                          f"&file=hrrr.t{r:%H}z.wrfsfcf{h:02d}.grib2&var_VIS=on&lev_surface=on&subregion=&{BOX}"),
        runs=lambda now: [(now - dt.timedelta(hours=k)).replace(minute=0, second=0, microsecond=0) for k in (2, 3, 4)]),
    "RRFS": dict(
        mode="idx", hours=lambda r: range(1, 37),
        url=lambda r, h: (f"{NOMADS}/pub/data/nccf/com/rrfs/prod/rrfs.{r:%Y%m%d}/{r:%H}/"
                          f"rrfs.t{r:%H}z.2dfld.3km.f{h:03d}.conus.grib2"),
        runs=lambda now: _six_hourly(now)),
    "RAP": dict(
        mode="idx", hours=lambda r: range(1, 52) if r.hour % 6 == 3 else range(1, 22),   # 03/09/15/21Z runs go to f51
        # 13 km file first; if its .idx has no surface VIS message, the 32 km awip32 file (idx lists visibility)
        url=lambda r, h: [f"{NOMADS}/pub/data/nccf/com/rap/prod/rap.{r:%Y%m%d}/rap.t{r:%H}z.{f}f{h:02d}.grib2"
                          for f in ("awp130bgrb", "awip32")],
        runs=lambda now: [(now - dt.timedelta(hours=k)).replace(minute=0, second=0, microsecond=0) for k in (2, 3, 4)]),
}


def _six_hourly(now):
    """Newest cycle that is normally out (about 4 h after init), then the one before it."""
    t = now - dt.timedelta(hours=4)
    t = t.replace(hour=t.hour // 6 * 6, minute=0, second=0, microsecond=0)
    return [t, t - dt.timedelta(hours=6)]


# ------------------------------------------------------------------ network
def http(url, rng=None, tries=3):
    err = None
    for i in range(tries):
        try:
            h = {"User-Agent": UA}
            if rng:
                h["Range"] = f"bytes={rng[0]}-{'' if rng[1] is None else rng[1]}"
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=90) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 403):
                return None
            err = e
        except Exception as e:
            err = e
        time.sleep(2 * (i + 1))
    print(f"  ! {url[:110]}: {err}", file=sys.stderr)
    return None


def fetch_grib(spec, run, h):
    """Bytes of one GRIB2 message holding VIS, or None."""
    urls = spec["url"](run, h)
    for url in (urls if isinstance(urls, list) else [urls]):
        b = _fetch_one(spec, url)
        if b:
            return b
    return None


def _fetch_one(spec, url):
    if spec["mode"] == "filter":
        b = http(url)
    else:
        idx = http(url + ".idx")
        if not idx:
            return None
        ents = []
        for ln in idx.decode("utf-8", "replace").splitlines():
            p = ln.split(":")
            if len(p) > 3 and p[1].isdigit():
                ents.append((int(p[1]), ln))
        pick = [k for k, (_, ln) in enumerate(ents) if ":VIS:" in ln and ":surface" in ln]
        if not pick:
            return None
        k = next((k for k in pick if "mean" in ents[k][1].lower()), pick[0])
        end = ents[k + 1][0] - 1 if k + 1 < len(ents) else None
        b = http(url, rng=(ents[k][0], end))
    return b if b and b[:4] == b"GRIB" else None   # NOMADS returns an HTML page with status 200 when a file is missing


def decode(data, points):
    """-> [visibility in statute miles at the nearest grid point of each (lat, lon)], or None."""
    import numpy as np
    import pygrib
    with tempfile.NamedTemporaryFile(suffix=".grib2") as f:
        f.write(data)
        f.flush()
        g = pygrib.open(f.name)
        msgs = g.read()
        g.close()
    if not msgs:
        return None
    m = next((x for x in msgs if getattr(x, "shortName", "") == "vis" or "isib" in str(getattr(x, "name", ""))), msgs[0])
    lats, lons = m.latlons()
    vals = np.ma.filled(m.values.astype(float), np.nan)
    out = []
    for lat, lon in points:
        lon360 = lon % 360.0
        d = (lats - lat) ** 2 + ((np.mod(lons, 360.0) - lon360) * math.cos(math.radians(lat))) ** 2
        i = np.unravel_index(np.argmin(d), d.shape)
        v = vals[i]
        out.append(None if not np.isfinite(v) else float(v) * M_TO_SM)
    return out


# ------------------------------------------------------------------ one model
def collect_model(name, now, sites, coords, cache, deadline, fetcher=fetch_grib, decoder=decode):
    spec = MODELS[name]
    pts = [coords[s] for s in sites]
    runs_state = _norm(cache.get(name))["runs"]
    chosen = None
    for run in spec["runs"](now):
        rid = run.strftime("%Y%m%d%H")
        if runs_state.get(rid, {}).get("hours"):
            chosen = run
            break
        if fetcher(spec, run, min(spec["hours"](run))) is not None:   # is this run out yet?
            chosen = run
            break
    if chosen is None:
        print(f"{name} visibility: no run available", file=sys.stderr)
        return {"runs": runs_state, "cur": max(runs_state)} if runs_state else None
    rid = chosen.strftime("%Y%m%d%H")
    state = runs_state.setdefault(rid, {"hours": {}})
    # an hour counts as done only if every site is stored (so adding a site re-reads the stored hours)
    todo = [h for h in spec["hours"](chosen)
            if not all(s in state["hours"].get(str(h), {}) for s in sites)]

    def one(h):
        if time.time() > deadline:
            return h, None
        b = fetcher(spec, chosen, h)
        return h, (decoder(b, pts) if b else None)

    got = 0
    if todo:
        with ThreadPoolExecutor(THREADS) as ex:
            for h, vals in ex.map(one, todo):
                if vals is not None:
                    state["hours"][str(h)] = {s: v for s, v in zip(sites, vals)}
                    got += 1
    print(f"{name} visibility: run {rid[-2:]}Z, {got} new hours, {len(state['hours'])} stored"
          + (f", {len(todo) - got} not available yet" if len(todo) > got else ""))
    for old_rid in sorted(runs_state, reverse=True)[KEEP_RUNS:]:   # keep the newest few runs for the trend lines
        del runs_state[old_rid]
    return {"runs": runs_state, "cur": rid}


def _norm(c):
    """Cache format: {'runs': {rid: {'hours': {...}}}}; the first version stored {'run','hours'}."""
    c = c or {}
    if "runs" in c:
        return c
    return {"runs": {c["run"]: {"hours": c.get("hours", {})}}} if c.get("run") else {"runs": {}}


def _per(rid, state, sites):
    init = dt.datetime.strptime(rid, "%Y%m%d%H").replace(tzinfo=dt.timezone.utc)
    per = {s: {} for s in sites}
    for h, row in state["hours"].items():
        lab = (init + dt.timedelta(hours=int(h))).strftime("%d/%H")
        for s, v in row.items():
            if v is not None and s in per:
                per[s][lab] = v
    return {"init": init, "vis": per}


def collect(now, sites, coords, cache_in, skip=()):
    """-> (data, cache_out)
    data[model] = {'init': datetime, 'vis': {site: {'DD/HH': sm}}, 'prior': [same shape, older runs, newest first]}"""
    deadline = time.time() + BUDGET_S
    data, cache_out = {}, {}
    for name in MODELS:
        if name in skip:
            continue
        try:
            st = collect_model(name, now, sites, coords, cache_in, deadline)
        except Exception as e:   # includes ImportError for pygrib
            print(f"{name} visibility skipped: {type(e).__name__}: {e}", file=sys.stderr)
            c = _norm(cache_in.get(name))
            st = {"runs": c["runs"], "cur": max(c["runs"])} if c["runs"] else None
        if not st or not st["runs"] or not st["runs"].get(st["cur"], {}).get("hours"):
            continue
        cache_out[name] = {"runs": st["runs"]}
        cur = _per(st["cur"], st["runs"][st["cur"]], sites)
        cur["prior"] = [_per(r, st["runs"][r], sites) for r in sorted(st["runs"], reverse=True)
                        if r < st["cur"] and st["runs"][r].get("hours")][:KEEP_RUNS - 1]
        data[name] = cur
    return data, cache_out


def load_cache(pages_url):
    if not pages_url:
        return {}
    try:
        b = http(f"{pages_url}/aviation/vis_cache.json", tries=1)
        return json.loads(b) if b else {}
    except Exception:
        return {}

