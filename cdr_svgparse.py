"""Parse the XHTML/SVG produced by libcdr's `cdr2xhtml` into paths and texts.

Coordinates in the output are points (1 pt = 25.4/72 mm). The parser is
regex based: it walks the tag stream once, tracking the <svg:g> stack so
every path and text knows the layer/group it lives in.
"""
import html
import math
import re

PT_TO_MM = 25.4 / 72.0

_TAG_RE = re.compile(r"<(/?)(svg:)?(g|path|text|tspan|svg)\b([^>]*?)(/?)>|([^<]+)", re.S)
_ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*"([^"]*)"')
_NUM_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_TRANSFORM_RE = re.compile(r"(matrix|translate|scale|rotate)\s*\(([^)]*)\)")


def _attrs(s):
    return {k: html.unescape(v) for k, v in _ATTR_RE.findall(s)}


def parse_style(attrs):
    """Merge style="a:b; c:d" with presentation attributes into one dict."""
    st = {}
    for k in ("fill", "stroke", "stroke-width", "stroke-dasharray", "fill-rule"):
        if k in attrs:
            st[k] = attrs[k]
    for part in attrs.get("style", "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            st[k.strip()] = v.strip()
    return st


def _mat_mul(m, n):
    a, b, c, d, e, f = m
    a2, b2, c2, d2, e2, f2 = n
    return (a * a2 + c * b2, b * a2 + d * b2,
            a * c2 + c * d2, b * c2 + d * d2,
            a * e2 + c * f2 + e, b * e2 + d * f2 + f)


def parse_transform(s):
    m = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    for name, args in _TRANSFORM_RE.findall(s or ""):
        v = [float(x) for x in _NUM_RE.findall(args)]
        if name == "matrix" and len(v) == 6:
            t = tuple(v)
        elif name == "translate" and v:
            t = (1, 0, 0, 1, v[0], v[1] if len(v) > 1 else 0)
        elif name == "scale" and v:
            t = (v[0], 0, 0, v[1] if len(v) > 1 else v[0], 0, 0)
        elif name == "rotate" and v:
            r = math.radians(v[0])
            cs, sn = math.cos(r), math.sin(r)
            t = (cs, sn, -sn, cs, 0, 0)
            if len(v) == 3:
                cx, cy = v[1], v[2]
                t = _mat_mul(_mat_mul((1, 0, 0, 1, cx, cy), t), (1, 0, 0, 1, -cx, -cy))
        else:
            continue
        m = _mat_mul(m, t)
    return m


def apply_transform(m, x, y):
    a, b, c, d, e, f = m
    return a * x + c * y + e, b * x + d * y + f


def parse_xhtml(text):
    """Return {"paths": [...], "texts": [...], "pages": n}.

    path: {"d", "style", "layer", "group", "page", "transform"}
    text: {"x", "y", "text", "layer", "group", "page"}
    "layer" is the outermost <svg:g id=...> (CorelDRAW layer), "group" the
    innermost <svg:g> (CorelDRAW group); both are stable string keys.
    """
    paths, texts = [], []
    gstack = []          # list of (key, id_or_None, transform)
    gcount = 0
    page = 0
    cur_text = None      # dict while inside <svg:text>
    for m in _TAG_RE.finditer(text):
        close, _, tag, rest, selfclose, chars = m.groups()
        if chars is not None:
            if cur_text is not None:
                # cdr2xhtml puts a newline before every tspan's text; drop those, keep spaces
                cur_text["parts"].append(html.unescape(chars).strip("\r\n"))
            continue
        if tag == "svg":
            if not close:
                page += 1
                gstack = []
            continue
        if tag == "g":
            if close:
                if gstack:
                    gstack.pop()
            elif not selfclose:
                a = _attrs(rest)
                gcount += 1
                gstack.append(("g%d" % gcount, a.get("id"), a.get("transform")))
            continue
        layer = next((gid for _, gid, _ in gstack if gid), gstack[0][0] if gstack else "root")
        group = gstack[-1][0] if gstack else "root"
        gtrans = [t for _, _, t in gstack if t]
        if tag == "path" and not close:
            a = _attrs(rest)
            if a.get("d"):
                tr = " ".join(gtrans + ([a["transform"]] if a.get("transform") else []))
                paths.append({"d": a["d"], "style": parse_style(a), "layer": layer,
                              "group": group, "page": page, "transform": tr})
        elif tag == "text":
            if close:
                if cur_text is not None:
                    s = "".join(cur_text.pop("parts")).strip()
                    if s:
                        texts.append(dict(cur_text, text=s))
                cur_text = None
            else:
                a = _attrs(rest)
                x = float((_NUM_RE.findall(a.get("x", "0")) or ["0"])[0])
                y = float((_NUM_RE.findall(a.get("y", "0")) or ["0"])[0])
                tr = " ".join(gtrans + ([a["transform"]] if a.get("transform") else []))
                if tr:
                    x, y = apply_transform(parse_transform(tr), x, y)
                cur_text = {"x": x, "y": y, "layer": layer, "group": group,
                            "page": page, "parts": []}
                if selfclose:
                    cur_text = None
    return {"paths": paths, "texts": texts, "pages": page}


def is_filled(style):
    f = style.get("fill", "black").lower()
    return f not in ("none", "transparent") and style.get("fill-opacity", "1") not in ("0", "0.0")


def sample_path(d, transform="", step=2.0):
    """Sample an SVG path into polylines, one per continuous subpath.

    Returns a list of (points, closed) with points as [(x, y), ...] in pt.
    """
    from svgpathtools import parse_path

    try:
        path = parse_path(d)
    except Exception:
        return []
    m = parse_transform(transform) if transform else None
    out = []
    try:
        subpaths = path.continuous_subpaths()
    except Exception:
        subpaths = [path]
    for sp in subpaths:
        if len(sp) == 0:
            continue
        pts = []
        for seg in sp:
            try:
                ln = seg.length(error=1e-3)
            except Exception:
                ln = abs(seg.end - seg.start)
            if type(seg).__name__ == "Line":
                n = 1
            else:
                n = max(1, int(math.ceil(ln / step)))
            for i in range(n):
                p = seg.point(i / n)
                pts.append((p.real, p.imag))
        end = sp[-1].end
        pts.append((end.real, end.imag))
        if m:
            pts = [apply_transform(m, x, y) for x, y in pts]
        closed = abs(sp[0].start - end) < 0.5  # "Z" adds a closing segment
        out.append((pts, closed))
    return out
