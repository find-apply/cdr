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
    """Sort key for sizes; graded-fallback labels "L–3XL" sort after "L", "ALL" after all sizes."""
    u = (s or "").upper()
    if "–" in u:
        return size_key(u.split("–")[0])[:2] + (1, u)
    if u == "ALL":
        return (3, 0, 0, u)
    if u == "UNKNOWN":
        return (4, 0, 0, u)
    u = SIZE_ALIASES.get(u, u)
    if u in SIZE_ORDER:
        return (0, SIZE_ORDER.index(u), 0, u)
    if u.isdigit():
        return (1, int(u), 0, u)
    return (2, 0, 0, u)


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
            "quantity": int(qty) if qty else 1, "quantity_estimated": False,
            "size_method": "CAD label",
            "category": cat, "annotation": ann,
            "shrinkage_candidate": parse_shrinkage(ann),
            "_cut": cut_i, "_sew": sew_i, "_layer": lab["layer"],
        })
    for p in pieces:
        p["marks"] = count_marks(polys[p["_cut"]]["geom"], None, p["_cut"], p["_sew"],
                                 polys, lines, tree, ltree) if ltree else 0
    return pieces


GRADE_STEP_MM = 26.0       # max size-to-size change of a graded piece (or 6 % of the side)
GRADE_STEP_PCT = 0.06
FILL_TOL = 0.03            # |Δ area / bbox area| between neighbouring sizes
SAME_TOL_MM = 0.6          # outlines this close in width and height are copies of one variant
SEW_MIN_AREA_RATIO = 0.80  # an inner outline this big is the sew line of its outer outline
NEST_TOL_MM = 0.5


def norm_size(s):
    """Fallback-mode size token: upper case, XXL -> 2XL, XXXL -> 3XL."""
    u = s.strip().upper()
    return {"XXL": "2XL", "XXXL": "3XL", "XXXXL": "4XL"}.get(u, u)


def _range_label(sizes):
    return sizes[0] if len(sizes) == 1 else "%s–%s" % (sizes[0], sizes[-1])


def graded_pieces(texts, polys, lines, exclude=None):
    """Fallback for files without CAD labels, following the grading of each piece.

    1. top-level closed outlines (min side >= 40 mm); an inner outline with >= 80 % of the
       area is kept as the sew line
    2. piece types: union-find over outlines that look like neighbouring graded sizes
    3. variants: outlines of one type with the same width/height are copies (instances)
    4. sizes in file = distinct size tokens; a type with k x sizes variants is split into k parts
    5. variants -> sizes by grading order, repeated outlines covering several sizes, equal
       blocks, or nearby size labels (see _assign_sizes)
    exclude(outline) -> bool drops outlines first (hybrid files: those the CAD labels explain).
    Returns (pieces, sizes_in_file, layout_repeat, skipped).
    """
    from shapely.geometry import Point
    from shapely.strtree import STRtree

    k = PT_TO_MM
    outl = []
    for idx, p in enumerate(polys):
        minx, miny, maxx, maxy = p["geom"].bounds
        w, h = (maxx - minx) * k, (maxy - miny) * k
        if min(w, h) >= FALLBACK_MIN_SIDE_MM:
            outl.append({"idx": idx, "g": p["geom"], "w": w, "h": h, "a": p["geom"].area * k * k})
    if exclude is not None:
        outl = [o for o in outl if not exclude(o)]
    if not outl:
        return [], [], None, 0
    tree = STRtree([o["g"] for o in outl])
    nest_buf = NEST_TOL_MM / k
    top = []
    for oi, o in enumerate(outl):
        cands = [outl[j] for j in tree.query(o["g"]) if j != oi and outl[j]["a"] > o["a"]]
        if not any(q["g"].buffer(nest_buf).contains(o["g"]) for q in cands):
            top.append(o)
    for o in top:
        rp_inner = [outl[j] for j in tree.query(o["g"])
                    if outl[j] is not o and SEW_MIN_AREA_RATIO * o["a"] < outl[j]["a"] < o["a"]
                    and o["g"].contains(outl[j]["g"].representative_point())]
        o["sew"] = max(rp_inner, key=lambda q: q["a"])["idx"] if rp_inner else None
        o["fill"] = o["a"] / (o["w"] * o["h"])

    size_texts = [t for t in texts if SIZE_TOKEN_RE.match(t["text"].strip())]
    sizes_in_file = sorted({norm_size(t["text"]) for t in size_texts}, key=size_key)

    # piece types: union-find, linking outlines one grading step apart
    parent = list(range(len(top)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for i1, o1 in enumerate(top):
        for i2 in range(i1 + 1, len(top)):
            o2 = top[i2]
            if (abs(o1["w"] - o2["w"]) <= max(GRADE_STEP_MM, GRADE_STEP_PCT * o1["w"])
                    and abs(o1["h"] - o2["h"]) <= max(GRADE_STEP_MM, GRADE_STEP_PCT * o1["h"])
                    and abs(o1["fill"] - o2["fill"]) < FILL_TOL):
                parent[find(i1)] = find(i2)
    types = {}
    for i, o in enumerate(top):
        types.setdefault(find(i), []).append(o)
    types = sorted(types.values(), key=lambda T: -max(o["a"] for o in T))

    S = len(sizes_in_file)
    reach = FALLBACK_SIZE_RADIUS_MM / k
    parts = []  # (part name, variants)
    for ti, items in enumerate(types):
        variants = []
        for o in sorted(items, key=lambda o: o["a"]):
            for v in variants:
                if abs(v[0]["w"] - o["w"]) <= SAME_TOL_MM and abs(v[0]["h"] - o["h"]) <= SAME_TOL_MM:
                    v.append(o)
                    break
            else:
                variants.append([o])
        variants.sort(key=lambda v: v[0]["a"])
        name = "shape_" + (chr(65 + ti) if ti < 26 else str(ti))
        if S > 1 and len(variants) > S and len(variants) % S == 0:
            # front/back (or left/right) graded together: k variants per size, split by height
            kk = len(variants) // S
            groups = [sorted(variants[j * kk:(j + 1) * kk], key=lambda v: v[0]["h"]) for j in range(S)]
            for c in range(kk):
                parts.append((name + str(c + 1), [g[c] for g in groups]))
        else:
            parts.append((name, variants))

    raw = []
    for name, variants in parts:
        assigned, covers, method = _assign_sizes(variants, sizes_in_file, size_texts, reach)
        for v, size, cover in zip(variants, assigned, covers):
            o = next((x for x in v if x["sew"] is not None), v[0])  # prefer a copy with a sew line
            raw.append({"part": name, "size": size, "instances": len(v), "sizes_covered": cover,
                        "size_method": method, "_cut": o["idx"], "_sew": o["sew"],
                        "_layer": polys[o["idx"]]["layer"]})

    # a lone outline (one copy, no grading) is usually a frame or annotation box: keep it, flagged,
    # and keep it out of the layout repeat
    for r in raw:
        r["note"] = ("single outline without grading: check whether this is a pattern piece"
                     if r["size"] == "ALL" and r["instances"] == 1 else None)
    core = [r for r in raw if not r["note"]] or raw
    # layout repeat: the largest k dividing every piece's instances per size
    layout_repeat = 1
    per_size = [r["instances"] // max(1, r["sizes_covered"]) for r in core]
    if per_size and min(per_size) > 0:
        for kk in range(min(per_size), 0, -1):
            if all(n % kk == 0 for n in per_size):
                layout_repeat = kk
                break

    ptree = STRtree([p["geom"] for p in polys])
    ltree = STRtree([l["geom"] for l in lines]) if lines else None
    pieces = []
    for r in raw:
        qty = max(1, round(r["instances"] / max(1, r["sizes_covered"]) / layout_repeat))
        pieces.append({
            "garment": None, "part": r["part"], "size": r["size"], "quantity": qty,
            "quantity_estimated": True, "instances": r["instances"],
            "sizes_covered": r["sizes_covered"], "size_method": r["size_method"], "note": r["note"],
            "category": None, "annotation": None, "shrinkage_candidate": None,
            "_cut": r["_cut"], "_sew": r["_sew"], "_layer": r["_layer"],
            "marks": count_marks(polys[r["_cut"]]["geom"], None, r["_cut"], r["_sew"],
                                 polys, lines, ptree, ltree) if ltree else 0,
        })
    skipped = len(outl) - len(top)
    return pieces, sizes_in_file, layout_repeat, skipped


def graded_remainder(texts, polys, lines, labelled, tol_mm=1.0):
    """Hybrid files (a labelled shirt + unlabelled shorts): graded fallback on the outlines the
    CAD labels do not explain. An outline is explained when it is a labelled piece's cut or sew
    line, lies inside a labelled piece, or has the same width/height as a labelled piece (a layout
    or artwork copy). Returns graded_pieces(...) + ({"copies": n, "inside": n},)."""
    claimed = {i for p in labelled for i in (p["_cut"], p["_sew"]) if i is not None}
    dims = []
    for p in labelled:
        b = polys[p["_cut"]]["geom"].bounds
        dims.append(((b[2] - b[0]) * PT_TO_MM, (b[3] - b[1]) * PT_TO_MM))
    outers = [polys[p["_cut"]]["geom"].buffer(NEST_TOL_MM / PT_TO_MM) for p in labelled]
    absorbed = {"copies": 0, "inside": 0}

    def exclude(o):
        if o["idx"] in claimed:
            return True
        if any(abs(o["w"] - w) <= tol_mm and abs(o["h"] - h) <= tol_mm for w, h in dims):
            absorbed["copies"] += 1
            return True
        if any(G.contains(o["g"]) for G in outers):
            absorbed["inside"] += 1
            return True
        return False
    return graded_pieces(texts, polys, lines, exclude) + (absorbed,)


def _assign_sizes(variants, sizes, size_texts, reach):
    """Map a part's variants (sorted small -> large) to sizes. Returns (labels, covers, method)."""
    from shapely.geometry import Point

    n, S = len(variants), len(sizes)
    if n == 1 and S > 1:
        return ["ALL"], [S], "one variant for all sizes"
    if S == 0:
        return ["unknown"] * n, [1] * n, "no size information"
    base = min(len(v) for v in variants)
    cover = [max(1, round(len(v) / base)) for v in variants]
    # copies are (roughly) multiples of the smallest count: rounding tolerates a few stray copies
    if 1 < n < S and sum(cover) == S:
        out, k0 = [], 0
        for c in cover:
            out.append(_range_label(sizes[k0:k0 + c]))
            k0 += c
        return out, cover, "grading order; a repeated outline covers several sizes"
    if 1 < n < S and S % n == 0:
        b = S // n
        return ([_range_label(sizes[j * b:(j + 1) * b]) for j in range(n)], [b] * n,
                "grading order; equal size blocks")
    if n == S:
        return list(sizes), [1] * n, "grading order (area rank)"
    # anchor what nearby size labels say, fill the gaps in grading order
    anchors = {}
    for vi, v in enumerate(variants):
        votes = {}
        for o in v:
            for t in size_texts:
                if o["g"].distance(Point(t["x"], t["y"])) <= reach:
                    s = norm_size(t["text"])
                    votes[s] = votes.get(s, 0) + 1
        if votes:
            anchors[vi] = max(votes, key=votes.get)
    if not anchors:
        return ["unknown"] * n, [1] * n, "no size information"
    assigned = [anchors.get(vi) for vi in range(n)]
    free = [s for s in sizes if s not in assigned]
    for vi in range(n):
        if assigned[vi] is None:
            prev = max([size_key(assigned[j]) for j in range(vi) if assigned[j]] or [(-1,)])
            cand = [s for s in free if size_key(s) > prev]
            assigned[vi] = cand[0] if cand else "unknown"
            if cand:
                free.remove(cand[0])
    return assigned, [1] * n, "size labels + grading order"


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

def extract(src, out_dir, dpi=72, keep_bitmaps=False, font=None, step=2.0, ignore_labels=False):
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

    absorbed = None
    labelled = labelled_pieces(labels, polys, lines) if labels["piece"] and not ignore_labels else []
    if labelled:
        extra, sizes_in_file, layout_repeat, nested, absorbed = graded_remainder(
            parsed["texts"], polys, lines, labelled)
        # write graded sizes the way the CAD labels do (XXL, not 2XL) so they share size rows
        spell = {norm_size(p["size"]): p["size"] for p in labelled}
        for p in extra:
            p["size"] = "–".join(spell.get(x, x) for x in p["size"].split("–"))
        pieces = labelled + extra
        mode = "cad_labels+graded_fallback" if extra else "cad_labels"
        notes.append("Labelled outline copies absorbed: %d (same size as a labelled piece), %d inside a "
                     "labelled piece." % (absorbed["copies"], absorbed["inside"]))
    else:
        mode = "graded_fallback"
        extra, sizes_in_file, layout_repeat, nested = graded_pieces(parsed["texts"], polys, lines)
        pieces = extra
        if labels["piece"]:
            notes.append("CAD labels ignored (--ignore-labels).")
    if extra:
        notes.append(("Pieces without CAD labels" if labelled else "No CAD 'Piece Name' labels found. Pieces") +
                     " were grouped by grading (similar outlines one size step apart) and sizes assigned "
                     "by grading order, checked against the size text in the file (%s). Part names are "
                     "unknown (shape_A, shape_B, ...)." % (", ".join(sizes_in_file) or "none"))
        notes.append("Quantity of unlabelled pieces is an estimate: identical copies per size divided by "
                     "the layout repeat (%d)." % layout_repeat)
        lone = sum(1 for p in extra if p.get("note"))
        if lone:
            notes.append("%d single outline(s) without grading kept as size ALL — check whether they are "
                         "pattern pieces." % lone)
        if nested:
            notes.append("%d inner outline(s) (sew lines or nested shapes) were not counted as pieces." % nested)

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
    keys = ["id", "garment", "part", "size", "size_method", "quantity", "quantity_estimated",
            "instances", "note", "category", "annotation",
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
            "sizes_in_file": sizes_in_file, "layout_repeat": layout_repeat,
            "inner_outlines_skipped": nested if extra else None,
            "labelled_pieces": len(labelled), "graded_pieces": len(extra),
            "absorbed_outlines": absorbed,
            "seconds_cdr2xhtml": round(t_parse - t0, 1),
            "seconds_total": round(time.time() - t0, 1),
        },
        "notes": notes,
        "pieces": [{k: p.get(k) for k in keys} for p in pieces],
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
    ap.add_argument("--ignore-labels", action="store_true",
                    help="use the graded fallback even when CAD labels exist (for validation)")
    a = ap.parse_args()
    try:
        m = extract(a.input, a.out_dir, a.dpi, a.keep_bitmaps, a.font, ignore_labels=a.ignore_labels)
    except Exception as e:
        log("error: %s" % e)
        sys.exit(1)
    s = m["stats"]
    log("%s: %d pieces (%s mode), sizes %s, %.1fs" % (
        m["source"], s["pieces"], m["mode"], ",".join(s["sizes"]), s["seconds_total"]))


if __name__ == "__main__":
    main()
