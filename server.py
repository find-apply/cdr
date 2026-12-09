#!/usr/bin/env python3
"""CDR Pattern Reader web server (Python standard library only).

GET  /             -> index.html
GET  /api/health   -> {"ok": bool}  (cdr2xhtml available)
GET  /api/samples  -> {"samples": [{name, size}]}  (.cdr files in ./samples)
GET  /samples/NAME -> sample file bytes
POST /api/extract  -> raw .cdr bytes in the body; headers X-Filename (URL-encoded), X-Dpi (36-300);
                      or header X-Sample (URL-encoded sample name) and no body
"""
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BYTES = 200 * 1024 * 1024
TIMEOUT_S = 900
SAMPLES_DIR = os.path.join(HERE, "samples")
_sample_cache = {}  # (name, dpi, mtime) -> result; samples never change between restarts


def list_samples():
    if not os.path.isdir(SAMPLES_DIR):
        return []
    return [{"name": f, "size": os.path.getsize(os.path.join(SAMPLES_DIR, f))}
            for f in sorted(os.listdir(SAMPLES_DIR)) if f.lower().endswith(".cdr")]


def sample_path(name):
    """Return the path of a sample file, or None if the name is not a listed sample."""
    name = os.path.basename(unquote(name or ""))
    if name not in {s["name"] for s in list_samples()}:
        return None
    return os.path.join(SAMPLES_DIR, name)


def zip_dir(path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(path):
            for f in sorted(files):
                full = os.path.join(root, f)
                z.write(full, os.path.relpath(full, path))
    return buf.getvalue()


def run_extract(data, filename, dpi):
    tmp = tempfile.mkdtemp(prefix="cdrweb_")
    try:
        src = os.path.join(tmp, "input.cdr")
        out = os.path.join(tmp, "out")
        with open(src, "wb") as f:
            f.write(data)
        res = subprocess.run(
            [sys.executable, os.path.join(HERE, "cdr_extract.py"), src, out, "--dpi", str(dpi)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT_S)
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError(err[-1] if err else "extraction failed (exit %d)" % res.returncode)
        with open(os.path.join(out, "manifest.json"), encoding="utf-8") as f:
            manifest = json.load(f)
        manifest["source"] = filename
        with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        for p in manifest["pieces"]:
            with open(os.path.join(out, p["files"]["svg"]), encoding="utf-8") as f:
                p["svg"] = f.read()
            with open(os.path.join(out, p["files"]["mask_png"]), "rb") as f:
                p["mask_png_b64"] = base64.b64encode(f.read()).decode("ascii")
        manifest["zip_b64"] = base64.b64encode(zip_dir(out)).decode("ascii")
        return manifest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "CDRPatternReader/1.0"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/samples":
            self._send(200, {"samples": list_samples()})
        elif path.startswith("/samples/"):
            sp = sample_path(path[len("/samples/"):])
            if not sp:
                return self._send(404, {"error": "no such sample"})
            with open(sp, "rb") as f:
                self._send(200, f.read(), "application/octet-stream")
        elif path == "/api/health":
            self._send(200, {"ok": shutil.which("cdr2xhtml") is not None})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/api/extract":
            return self._send(404, {"error": "not found"})
        try:
            dpi = min(300, max(36, int(self.headers.get("X-Dpi") or 72)))
        except ValueError:
            dpi = 72
        if self.headers.get("X-Sample"):
            return self._extract_sample(self.headers["X-Sample"], dpi)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._send(400, {"error": "empty body: send the raw .cdr bytes"})
        if length > MAX_BYTES:
            return self._send(413, {"error": "file too large (max 200 MB)"})
        filename = os.path.basename(unquote(self.headers.get("X-Filename") or "upload.cdr"))
        data = self.rfile.read(length)
        try:
            result = run_extract(data, filename, dpi)
        except subprocess.TimeoutExpired:
            return self._send(500, {"error": "extraction timed out after %d s" % TIMEOUT_S})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        self._send(200, result)

    def _extract_sample(self, name, dpi):
        sp = sample_path(name)
        if not sp:
            return self._send(404, {"error": "no such sample"})
        key = (sp, dpi, os.path.getmtime(sp))
        if key not in _sample_cache:
            with open(sp, "rb") as f:
                data = f.read()
            try:
                _sample_cache[key] = run_extract(data, os.path.basename(sp), dpi)
            except subprocess.TimeoutExpired:
                return self._send(500, {"error": "extraction timed out after %d s" % TIMEOUT_S})
            except Exception as e:
                return self._send(500, {"error": str(e)})
        self._send(200, _sample_cache[key])

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main():
    port = int(os.environ.get("PORT", "8000"))
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("CDR Pattern Reader on http://127.0.0.1:%d" % port, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
