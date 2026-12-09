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
5. **Fallback mode** (no labels): closed outlines ≥ 40 mm per side that are not nested in a bigger one; the
   size is the nearest size token within 60 mm; parts are grouped by shape (aspect, fill ratio) into
   `shape_A`, `shape_B`, …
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

Copy the files to the server and run `sudo bash install.sh` (env: `DOMAIN`, `PORT`, `APP_DIR`, `CERTBOT_EMAIL`, `NO_TLS=1`).

## Optional: basic auth

```bash
apt install apache2-utils
htpasswd -c /etc/nginx/cdr-reader.htpasswd USERNAME
# in /etc/nginx/sites-available/cdr-reader, inside the 443 server's "location /":
#   auth_basic "CDR Pattern Reader";
#   auth_basic_user_file /etc/nginx/cdr-reader.htpasswd;
nginx -t && systemctl reload nginx
```
