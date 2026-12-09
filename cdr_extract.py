#!/usr/bin/env python3
"""Extract garment pattern pieces from a CorelDRAW .cdr file.

Usage: python3 cdr_extract.py INPUT.cdr OUT_DIR [--dpi N] [--keep-bitmaps] [--font PATH]

Pipeline: (bitmap-stripped copy of) .cdr -> cdr2xhtml -> paths/texts ->
shapely polygons -> pieces (labelled CAD mode or unlabelled fallback) ->
per-piece SVG + PNG mask, manifest.json, overview.png.
"""
import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdr_svgparse import PT_TO_MM, is_filled, parse_xhtml, sample_path  # noqa: E402

MIN_PIECE_AREA_PT2 = 500.0
FALLBACK_MIN_SIDE_MM = 40.0
FALLBACK_SIZE_RADIUS_MM = 60.0
SIZE_TOKEN_RE = re.compile(r"^(XS|S|M|L|XL|XXL|XXXL|[2-6]XL|\d{2,3})$", re.I)
SIZE_ORDER = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "2XL", "XXXL", "3XL", "4XL", "5XL", "6XL"]
SIZE_ALIASES = {"2XL": "XXL", "3XL": "XXXL"}
FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
]


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- input prep

def strip_bitmaps(src, dst):
    """Copy the .cdr zip, zero-filling every Bitmaps*.dat entry (same length).

    libcdr decodes every embedded bitmap in memory; zeroing them keeps the
    stream offsets valid while dropping the payload. Returns bytes zeroed.
    """
    zeroed = 0
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for info in zin.infolist():
            name = os.path.basename(info.filename)
            if name.lower().startswith("bitmaps") and name.lower().endswith(".dat"):
                data = b"\0" * info.file_size
                zeroed += info.file_size
            else:
                data = zin.read(info)
            ni = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            ni.external_attr = info.external_attr
            ni.compress_type = zipfile.ZIP_STORED if info.filename == "mimetype" else (
                info.compress_type if info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                else zipfile.ZIP_DEFLATED)
            zout.writestr(ni, data)
    return zeroed


def run_cdr2xhtml(path):
    exe = shutil.which("cdr2xhtml")
    if not exe:
        raise RuntimeError("cdr2xhtml not found (install libcdr-tools)")
    res = subprocess.run([exe, path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError("cdr2xhtml failed (exit %s): %s" % (
            res.returncode, res.stderr.decode("utf-8", "replace")[-500:]))
    return res.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------- geometry

def build_shapes(parsed, step):
    """Turn parsed paths into closed polygons and open polylines."""
    from shapely.geometry import LineString, Polygon

    polys, lines = [], []
    for i, p in enumerate(parsed["paths"]):
        filled = is_filled(p["style"])
        for pts, closed in sample_path(p["d"], p["transform"], step):
            if len(pts) < 2:
                continue
            if closed and len(pts) >= 4:
                g = Polygon(pts)
                if not g.is_valid:
                    g = g.buffer(0)
                if g.geom_type == "MultiPolygon":
                    g = max(g.geoms, key=lambda q: q.area)
                if g.is_empty or g.area <= 0:
                    continue
                polys.append({"geom": g, "layer": p["layer"], "group": p["group"],
                              "filled": filled, "path": i})
            else:
                lines.append({"geom": LineString(pts), "layer": p["layer"],
                              "group": p["group"], "path": i})
    return polys, lines


def to_mm_coords(geom, ox, oy):
    return [((x - ox) * PT_TO_MM, (y - oy) * PT_TO_MM) for x, y in geom.exterior.coords]


def ring_d(coords):
    return "M" + " L".join("%.2f,%.2f" % c for c in coords) + " Z"


def seam_allowance_mm(cut, sew):
    if sew is None:
        return None
    ext = cut.exterior
    n = 200
    ds = [sew.exterior.distance(ext.interpolate(i / n, normalized=True)) for i in range(n)]
    return round(statistics.median(ds) * PT_TO_MM, 2)


# ---------------------------------------------------------------- text helpers

LABEL_RES = {
    "piece": re.compile(r"^Piece\s*Name\s*[:：]\s*(.+)$", re.I),
    "size": re.compile(r"^Size\s*[:：]\s*(.+)$", re.I),
    "quantity": re.compile(r"^Quantity\s*[:：]\s*(\d+)", re.I),
    "category": re.compile(r"^Category\s*[:：]\s*(\S+)", re.I),
    "annotation": re.compile(r"^Annotation\s*[:：]\s*(.*)$", re.I),
}


def classify_texts(texts):
    out = {k: [] for k in LABEL_RES}
    for t in texts:
        for k, rx in LABEL_RES.items():
            m = rx.match(t["text"])
            if m:
                out[k].append(dict(t, value=m.group(1).strip()))
                break
    return out


def parse_shrinkage(annotation):
    """'横:1.5，，直:1.5' -> {'horizontal_pct': 1.5, 'vertical_pct': 1.5} (candidate)."""
    if not annotation:
        return None
    res = {}
    for key, name in (("横", "horizontal_pct"), ("直", "vertical_pct")):
        m = re.search(key + r"\s*[:：]\s*(-?\d+(?:\.\d+)?)", annotation)
        if m:
            res[name] = float(m.group(1))
    return res or None


def nearest(items, x, y, layer=None):
    pool = [t for t in items if layer is None or t["layer"] == layer]
    if not pool and layer is not None:
        pool = items
    if not pool:
        return None
    return min(pool, key=lambda t: (t["x"] - x) ** 2 + (t["y"] - y) ** 2)


def size_key(s):
    u = (s or "").upper()
    u = SIZE_ALIASES.get(u, u)
    if u in SIZE_ORDER:
        return (0, SIZE_ORDER.index(u), u)
    if u.isdigit():
        return (1, int(u), u)
    return (2, 0, u)


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|\s]+', "-", s).strip("-") or "x"


# ---------------------------------------------------------------- modes

def count_marks(cut, sew, cut_idx, sew_idx, polys, lines, tree_polys, tree_lines):
    n = 0
    for j in tree_lines.query(cut, predicate="intersects"):
        if cut.contains(lines[j]["geom"].representative_point()):
            n += 1
    for j in tree_polys.query(cut, predicate="contains"):
        if j in (cut_idx, sew_idx):
            continue
        p = polys[j]
        if p["filled"] and p["geom"].area < MIN_PIECE_AREA_PT2:
            n += 1
    return n


def labelled_pieces(labels, polys, lines):
    from shapely.geometry import Point
    from shapely.strtree import STRtree

    tree = STRtree([p["geom"] for p in polys])
    ltree = STRtree([l["geom"] for l in lines]) if lines else None
    pieces = []
    for lab in labels["piece"]:
        pt = Point(lab["x"], lab["y"])
        hits = [i for i in tree.query(pt, predicate="within")
                if polys[i]["geom"].area > MIN_PIECE_AREA_PT2]
        same = [i for i in hits if polys[i]["layer"] == lab["layer"]]
        cand = sorted(same or hits, key=lambda i: polys[i]["geom"].area)
        if not cand:
            log("warning: no outline around label %r" % lab["text"])
            continue
        sew_i = cand[0] if len(cand) >= 2 else None
        cut_i = cand[1] if len(cand) >= 2 else cand[0]
        name = lab["value"]
        parts = [s.strip() for s in name.split(".")]
        garment = parts[0] if parts else name
        size = parts[-1] if len(parts) >= 3 else None
        part = ".".join(parts[1:-1]) if len(parts) >= 3 else (parts[1] if len(parts) == 2 else name)
        cut = polys[cut_i]["geom"]

        def near(kind):
            # nearest label of that type, preferring ones inside this cut line
            inside = [t for t in labels[kind] if cut.contains(Point(t["x"], t["y"]))]
            t = nearest(inside or labels[kind], lab["x"], lab["y"], lab["layer"])
            return t["value"] if t else None

        sz = near("size")
        if not size and sz:
            size = sz
        qty = near("quantity")
        cat = near("category")
        ann = near("annotation")
        pieces.append({
            "garment": garment, "part": part, "size": size or "?",
            "quantity": int(qty) if qty else 1,
            "category": cat, "annotation": ann,
            "shrinkage_candidate": parse_shrinkage(ann),
            "_cut": cut_i, "_sew": sew_i, "_layer": lab["layer"],
        })
    for p in pieces:
        p["marks"] = count_marks(polys[p["_cut"]]["geom"], None, p["_cut"], p["_sew"],
                                 polys, lines, tree, ltree) if ltree else 0
    return pieces


def shape_signature(g):
    minx, miny, maxx, maxy = g.bounds
    w, h = maxx - minx, maxy - miny
    return (min(w, h) / max(w, h), g.area / (w * h), w >= h)


def fallback_pieces(texts, polys, lines):
    from shapely.geometry import Point
    from shapely.strtree import STRtree

    min_side = FALLBACK_MIN_SIDE_MM / PT_TO_MM
    big = [i for i, p in enumerate(polys)
           if min(p["geom"].bounds[2] - p["geom"].bounds[0],
                  p["geom"].bounds[3] - p["geom"].bounds[1]) >= min_side]
    big.sort(key=lambda i: -polys[i]["geom"].area)
    kept = []
    for i in big:
        g = polys[i]["geom"]
        rp = g.representative_point()
        parent = next((k for k in kept if polys[k]["geom"].contains(rp)
                       and polys[k]["geom"].area > g.area), None)
        if parent is None:
            kept.append(i)

    size_texts = [t for t in texts if SIZE_TOKEN_RE.match(t["text"].strip())]
    radius = FALLBACK_SIZE_RADIUS_MM / PT_TO_MM
    tree = STRtree([p["geom"] for p in polys])
    ltree = STRtree([l["geom"] for l in lines]) if lines else None
    raw, skipped = [], 0
    for i in kept:
        g = polys[i]["geom"]
        best, bd = None, None
        for t in size_texts:
            d = g.distance(Point(t["x"], t["y"]))
            if d <= radius and (bd is None or d < bd):
                best, bd = t, d
        if best is None:
            skipped += 1
            continue
        inner = [k for k in tree.query(g, predicate="contains")
                 if k != i and polys[k]["geom"].area > MIN_PIECE_AREA_PT2]
        sew = max(inner, key=lambda k: polys[k]["geom"].area, default=None)
        raw.append({"_cut": i, "_sew": sew, "size": best["text"].strip().upper(),
                    "_sig": shape_signature(g), "_layer": polys[i]["layer"]})

    # group by shape signature (aspect ratio, fill ratio, orientation)
    groups = []
    for r in raw:
        a, f, o = r["_sig"]
        for grp in groups:
            ga, gf, go = grp["sig"]
            if go == o and abs(ga - a) < 0.08 and abs(gf - f) < 0.04:
                grp["items"].append(r)
                break
        else:
            groups.append({"sig": r["_sig"], "items": [r]})
    groups.sort(key=lambda g: -statistics.mean(polys[r["_cut"]]["geom"].area for r in g["items"]))

    pieces = []
    for gi, grp in enumerate(groups):
        label = "shape_" + (chr(65 + gi) if gi < 26 else str(gi))
        by_size = {}
        for r in grp["items"]:
            by_size.setdefault(r["size"], []).append(r)
        for size, items in by_size.items():
            r = items[0]
            pieces.append({
                "garment": None, "part": label, "size": size, "quantity": len(items),
                "category": None, "annotation": None, "shrinkage_candidate": None,
                "_cut": r["_cut"], "_sew": r["_sew"], "_layer": r["_layer"],
                "marks": count_marks(polys[r["_cut"]]["geom"], None, r["_cut"], r["_sew"],
                                     polys, lines, tree, ltree) if ltree else 0,
            })
    return pieces, skipped


# ---------------------------------------------------------------- outputs

def write_piece_files(piece, polys, out_dir, dpi):
    from PIL import Image, ImageDraw

    cut = polys[piece["_cut"]]["geom"]
    sew = polys[piece["_sew"]]["geom"] if piece["_sew"] is not None else None
    minx, miny, maxx, maxy = cut.bounds
    w_mm, h_mm = (maxx - minx) * PT_TO_MM, (maxy - miny) * PT_TO_MM
    cut_c = to_mm_coords(cut, minx, miny)
    base = "%s_%s_%s" % (piece["id"], safe_name(piece["part"]), safe_name(piece["size"]))
    svg_rel, png_rel = "pieces/%s.svg" % base, "pieces/%s_mask.png" % base

    sew_el = ""
    if sew is not None:
        sew_el = ('\n  <path id="sew_line" d="%s" fill="none" stroke="red" stroke-width="0.5" '
                  'stroke-dasharray="3,2"/>' % ring_d(to_mm_coords(sew, minx, miny)))
    svg = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<svg xmlns="http://www.w3.org/2000/svg" width="%.2fmm" height="%.2fmm" '
           'viewBox="0 0 %.2f %.2f">\n'
           '  <title>%s</title>\n'
           '  <path id="cut_line" d="%s" fill="black"/>%s\n</svg>\n') % (
        w_mm, h_mm, w_mm, h_mm, xml_escape("%s %s %s" % (piece.get("garment") or "", piece["part"], piece["size"])),
        ring_d(cut_c), sew_el)
    with open(os.path.join(out_dir, svg_rel), "w", encoding="utf-8") as f:
        f.write(svg)

    scale = dpi / 25.4
    W, H = max(1, int(math.ceil(w_mm * scale))), max(1, int(math.ceil(h_mm * scale)))
    img = Image.new("L", (W, H), 0)
    dr = ImageDraw.Draw(img)
    dr.polygon([(x * scale, y * scale) for x, y in cut_c], fill=255)
    for ring in cut.interiors:
        dr.polygon([((x - minx) * PT_TO_MM * scale, (y - miny) * PT_TO_MM * scale)
                    for x, y in ring.coords], fill=0)
    img.save(os.path.join(out_dir, png_rel), dpi=(dpi, dpi))

    return {
        "width_mm": round(w_mm, 1), "height_mm": round(h_mm, 1),
        "area_cm2": round(cut.area * PT_TO_MM ** 2 / 100.0, 1),
        "seam_allowance_mm_median": seam_allowance_mm(cut, sew),
        "files": {"svg": svg_rel, "mask_png": png_rel},
    }


def xml_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def load_font(path, size):
    from PIL import ImageFont

    for p in ([path] if path else []) + FONT_CANDIDATES:
        if p and os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def write_overview(pieces, polys, out_path, font_path):
    from PIL import Image, ImageDraw

    if not pieces:
        Image.new("RGB", (400, 100), "white").save(out_path)
        return
    sizes = sorted({p["size"] for p in pieces}, key=size_key)
    cols = sorted({(p["part"], p["category"]) for p in pieces},
                  key=lambda c: (str(c[1]) if c[1] is not None else "", c[0]))
    max_w = max(p["width_mm"] for p in pieces)
    max_h = max(p["height_mm"] for p in pieces)
    cell = 220
    pad, cap, head = 10, 34, 40
    sc = (cell - 2 * pad) / max(max_w, max_h)  # one scale for all, so grading is visible
    W = 70 + cell * len(cols)
    H = head + (cell + cap) * len(sizes)
    img = Image.new("RGB", (W, H), "white")
    dr = ImageDraw.Draw(img)
    f_head, f_cap = load_font(font_path, 15), load_font(font_path, 12)
    for ci, (part, cat) in enumerate(cols):
        t = part + ("" if cat is None else " (cat %s)" % cat)
        dr.text((70 + ci * cell + 6, 12), t, fill=(30, 30, 30), font=f_head)
    for ri, size in enumerate(sizes):
        y0 = head + ri * (cell + cap)
        dr.text((10, y0 + cell // 2 - 8), size, fill=(30, 30, 30), font=f_head)
        dr.line([(0, y0), (W, y0)], fill=(225, 225, 225))
        for ci, col in enumerate(cols):
            ps = [p for p in pieces if p["size"] == size and (p["part"], p["category"]) == col]
            if not ps:
                continue
            p = ps[0]
            x0 = 70 + ci * cell
            cut = polys[p["_cut"]]["geom"]
            minx, miny, maxx, maxy = cut.bounds
            ox = x0 + (cell - (maxx - minx) * PT_TO_MM * sc) / 2
            oy = y0 + (cell - (maxy - miny) * PT_TO_MM * sc) / 2

            def tr(g):
                return [(ox + (x - minx) * PT_TO_MM * sc, oy + (y - miny) * PT_TO_MM * sc)
                        for x, y in g.exterior.coords]
            dr.polygon(tr(cut), fill=(190, 215, 245), outline=(40, 90, 170))
            if p["_sew"] is not None:
                dr.line(tr(polys[p["_sew"]]["geom"]), fill=(210, 40, 40), width=1)
            dr.text((x0 + 6, y0 + cell + 4), "%.0fx%.0fmm x%d" % (p["width_mm"], p["height_mm"], p["quantity"]),
                    fill=(60, 60, 60), font=f_cap)
    img.save(out_path)


# ---------------------------------------------------------------- main

def extract(src, out_dir, dpi=72, keep_bitmaps=False, font=None, step=2.0):
    t0 = time.time()
    os.makedirs(os.path.join(out_dir, "pieces"), exist_ok=True)
    notes = []
    with tempfile.TemporaryDirectory(prefix="cdrx_") as tmp:
        work = os.path.join(tmp, "input.cdr")
        zeroed = 0
        if keep_bitmaps or not zipfile.is_zipfile(src):
            shutil.copyfile(src, work)
            if not zipfile.is_zipfile(src):
                notes.append("Input is not a zip-based .cdr (pre-X4 format); parsed as-is.")
        else:
            zeroed = strip_bitmaps(src, work)
            if zeroed:
                notes.append("Embedded bitmaps skipped (%.1f MB zero-filled) to keep memory low; "
                             "vector outlines are unaffected." % (zeroed / 1e6))
        log("running cdr2xhtml ...")
        xhtml = run_cdr2xhtml(work)
    t_parse = time.time()
    parsed = parse_xhtml(xhtml)
    del xhtml
    log("parsed %d paths, %d texts in %d page(s)" % (
        len(parsed["paths"]), len(parsed["texts"]), parsed["pages"]))
    polys, lines = build_shapes(parsed, step)
    labels = classify_texts(parsed["texts"])

    if labels["piece"]:
        mode = "labelled"
        pieces = labelled_pieces(labels, polys, lines)
        skipped = 0
    else:
        mode = "fallback"
        pieces, skipped = fallback_pieces(parsed["texts"], polys, lines)
        notes.append("No CAD 'Piece Name' labels found: pieces were detected from outlines, "
                     "sizes from nearby size text, and parts named by shape (shape_A, shape_B, ...). "
                     "Quantity = number of identical copies of that shape and size found in the file.")
        if skipped:
            notes.append("%d outline(s) without a nearby size label were skipped." % skipped)

    pieces.sort(key=lambda p: (str(p["category"] or ""), p["part"], size_key(p["size"])))
    for n, p in enumerate(pieces, 1):
        p["id"] = "p%02d" % n
        p.update(write_piece_files(p, polys, out_dir, dpi))

    anns = sorted({p["annotation"] for p in pieces if p["annotation"]})
    if anns:
        notes.append("Annotation (presumed shrinkage % horizontal/vertical — candidate, please verify): "
                     + "; ".join(anns))
    if any(p["_sew"] is None for p in pieces):
        notes.append("%d piece(s) have no inner sew line." % sum(p["_sew"] is None for p in pieces))

    write_overview(pieces, polys, os.path.join(out_dir, "overview.png"), font)

    seams = [p["seam_allowance_mm_median"] for p in pieces if p["seam_allowance_mm_median"] is not None]
    keys = ["id", "garment", "part", "size", "quantity", "category", "annotation",
            "shrinkage_candidate", "width_mm", "height_mm", "area_cm2",
            "seam_allowance_mm_median", "marks", "files"]
    manifest = {
        "source": os.path.basename(src),
        "mode": mode,
        "units": "mm",
        "dpi": dpi,
        "stats": {
            "pieces": len(pieces),
            "sizes": sorted({p["size"] for p in pieces}, key=size_key),
            "parts": sorted({p["part"] for p in pieces}),
            "piece_types": len({(p["part"], p["category"]) for p in pieces}),
            "seam_allowance_mm_range": [min(seams), max(seams)] if seams else None,
            "paths": len(parsed["paths"]), "texts": len(parsed["texts"]),
            "closed_outlines": len(polys), "open_lines": len(lines),
            "bitmaps_zeroed_bytes": zeroed,
            "seconds_cdr2xhtml": round(t_parse - t0, 1),
            "seconds_total": round(time.time() - t0, 1),
        },
        "notes": notes,
        "pieces": [{k: p[k] for k in keys} for p in pieces],
    }
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("input")
    ap.add_argument("out_dir")
    ap.add_argument("--dpi", type=int, default=72)
    ap.add_argument("--keep-bitmaps", action="store_true",
                    help="do not zero embedded bitmaps (may need many GB of RAM)")
    ap.add_argument("--font", help="TTF/TTC font with CJK glyphs for overview.png")
    a = ap.parse_args()
    try:
        m = extract(a.input, a.out_dir, a.dpi, a.keep_bitmaps, a.font)
    except Exception as e:
        log("error: %s" % e)
        sys.exit(1)
    s = m["stats"]
    log("%s: %d pieces (%s mode), sizes %s, %.1fs" % (
        m["source"], s["pieces"], m["mode"], ",".join(s["sizes"]), s["seconds_total"]))


if __name__ == "__main__":
    main()
