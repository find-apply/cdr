# CDR Pattern Reader

Reads CorelDRAW 2017–2022 garment pattern files (`.cdr`) and extracts every pattern piece as a vector
mask (SVG + PNG) with its metadata (`manifest.json`, `overview.png`).

> **The deployed page is public.** Anyone with the URL can upload files. Uploads are processed in a temp
> folder and deleted right after, but nothing stops strangers from using it. To make it private, add HTTP
> basic auth in nginx (`auth_basic` + an `htpasswd` file) — see the end of this file.

## Files

| File | Purpose |
|---|---|
| `cdr_extract.py` | CLI engine: `python3 cdr_extract.py INPUT.cdr OUT_DIR [--dpi N] [--keep-bitmaps] [--font PATH]` |
| `cdr_svgparse.py` | Regex parser for `cdr2xhtml` output, path sampling |
| `server.py` | Standard-library web server (`PORT`, default 8000) |
| `index.html` | Web page (full mode with the server, preview mode when opened as a local file) |
| `install.sh` | Ubuntu install: apt packages, venv, systemd `cdr-reader`, nginx site, certbot |

## How it works

1. The `.cdr` (a zip) is copied to a temp file with every `Bitmaps*.dat` entry replaced by zero bytes of the
   same length. libcdr otherwise decodes every embedded bitmap in memory (8 GB+ for an 80 MB `Bitmaps.dat`).
   `--keep-bitmaps` turns this off. The original file is never modified.
2. `cdr2xhtml` (libcdr-tools) converts it to XHTML/SVG; paths and texts are read with regexes (units: points).
3. Paths are sampled (~2 pt step) into shapely polygons.
4. **Labelled mode** (CAD labels `Piece Name: garment.part.size`, `Quantity`, `Category`, `Annotation`):
   the two smallest closed outlines (> 500 pt²) around each label are the sew line (smaller) and the
   cut line (larger). Seam allowance is the median distance from 200 points on the cut line to the sew line.
5. **Graded fallback** (no CAD labels): top-level closed outlines ≥ 40 mm per side (an inner outline with
   ≥ 80 % of the area is the sew line) are grouped into piece types by grading (union-find: width/height within
   one grading step — 26 mm or 6 % — and fill ratio within 0.03). Identical outlines in a type are copies of one
   variant. Sizes come from the distinct size tokens in the file and are assigned by grading order (area rank),
   with repeated outlines covering several sizes (`L–3XL`), equal blocks (`S–M`), one outline for all sizes
   (`ALL`), or nearby size labels. Quantity is an estimate (copies ÷ sizes covered ÷ layout repeat).
   `--ignore-labels` forces this mode on labelled files, for validation.
   **Hybrid files** (labelled shirt + unlabelled shorts): labelled mode runs first, then the graded fallback
   runs on outlines the labels do not explain (not a labelled cut/sew line, not inside a labelled piece, not
   the same size ±1 mm as one). Mode `cad_labels+graded_fallback`. A single ungraded outline is kept as `ALL`
   with a "check whether this is a pattern piece" note.
6. `Annotation: 横:1.5，，直:1.5` is reported as `shrinkage_candidate` (presumed shrinkage %, horizontal/vertical — not confirmed).

## Run locally

```bash
sudo apt install libcdr-tools            # provides cdr2xhtml
python3 -m venv venv && venv/bin/pip install svgpathtools shapely numpy pillow
venv/bin/python server.py                # http://127.0.0.1:8000
```

## Example files

Put `.cdr` files in `samples/` next to `server.py` (not tracked in git). They appear as one-click
examples on the page and are **publicly downloadable** at `/samples/<name>`. Results are cached in memory per DPI.

## Deploy

Copy the files to the server and run `sudo bash install.sh` (env: `DOMAIN`, `PORT`, `APP_DIR`, `CERT_EMAIL`, `NO_TLS=1`).

## Optional: basic auth

```bash
apt install apache2-utils
htpasswd -c /etc/nginx/cdr-reader.htpasswd USERNAME
# in /etc/nginx/sites-available/cdr-reader, inside the 443 server's "location /":
#   auth_basic "CDR Pattern Reader";
#   auth_basic_user_file /etc/nginx/cdr-reader.htpasswd;
nginx -t && systemctl reload nginx
```
