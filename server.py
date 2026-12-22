#!/usr/bin/env python3
"""GUI web lokal untuk CLI Disc Image Studio. Jalankan: python3 server.py"""
import json, os, re, shutil, subprocess, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8765"))
OUT_ROOT = Path.home() / "DiscImageOutput"
CONFIG = Path.home() / ".config" / "disc-gui.json"
PRESETS = json.loads((HERE / "presets.json").read_text(encoding="utf-8"))
MAX_UPLOAD = 100 * 1024 * 1024
# Perkiraan ruang kosong yang dibutuhkan per jenis disc (byte)
NEEDED = {"cd": 900_000_000, "dvd": 4_800_000_000, "bluRay": 25_100_000_000}

lock = threading.Lock()
job = {"state": "idle", "percent": 0, "log": [], "folder": "", "files": []}
proc = None


def find_cli():
    saved = ""
    try:
        saved = json.loads(CONFIG.read_text())["cli"]
    except Exception:
        pass
    for c in (saved, os.environ.get("DIS_CLI"), HERE / "disc-image-studio",
              Path.cwd() / "disc-image-studio", shutil.which("disc-image-studio")):
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return str(c)
    return ""


def build_command(cli, kind, p, dither, image, folder):
    def pitch():
        a = []
        for key, flag in (("pitchLinear", "--pitch-linear"), ("pitchQuadratic", "--pitch-quadratic"),
                          ("pitchCubic", "--pitch-cubic")):
            if key in p:
                a += [flag, repr(p[key])]
        return a

    tone = ["--tone-dither", str(dither)]
    r0, r1 = repr(p["innerRadiusMm"]), repr(p["outerRadiusMm"])
    if kind == "cd":
        return [cli, "cd-generate", "--input", image, "--output", str(folder / "disc.wav"),
                "--r0", r0, "--r1", r1, "--sectors", str(p["sectors"]),
                "--usable-sectors", str(p["usableSectors"]),
                "--velocity", str(p["linearVelocityMmPerSecond"])] + pitch() + tone
    if kind == "dvd":
        cmd = [cli, "solve", "--image", image, "--iso-output", str(folder / "disc.iso"),
               "--total-sectors", str(p["totalSectors"]), "--inner-radius-mm", r0,
               "--outer-radius-mm", r1, "--channel-bit-nm", str(p["channelBitLengthNm"])]
        # Tanpa --fill-sectors CLI cuma menulis 1 blok
        cmd += ["--fill-sectors", str(p["usableSectors"] // 16 * 16)]
        return cmd + pitch() + tone
    return [cli, "bd-generate", "--input", image, "--output", str(folder / "disc.iso"),
            "--total-sectors", str(p["totalSectors"]),
            "--r0", r0, "--r1", r1,
            "--invert", "true" if p.get("invertMapping") else "false"] + pitch() + tone


def run(cmd):
    global proc
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            m = re.search(r"([\d.]+)\s*%", line)
            done = re.search(r"(\d+)/(\d+) ", line)
            if m:
                job["percent"] = float(m.group(1))
            elif done and int(done.group(2)):
                job["percent"] = 100 * int(done.group(1)) / int(done.group(2))
            else:
                job["log"] = (job["log"] + [line])[-30:]
        code = proc.wait()
        if job["state"] == "cancelled":
            shutil.rmtree(job["folder"], ignore_errors=True)
        elif code == 0:
            folder = Path(job["folder"])
            job["files"] = [{"name": f.name, "size": f.stat().st_size} for f in sorted(folder.iterdir())
                            if f.suffix in (".wav", ".cue", ".iso")]
            job["state"], job["percent"] = "done", 100
        else:
            job["state"] = "error"
    except Exception as e:
        job["log"].append(str(e))
        job["state"] = "error"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, code=200, ctype="application/json"):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        # Tolak permintaan dari situs lain (DNS rebinding / CSRF)
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self):
        if not self.local():
            return self.reply({"error": "ditolak"}, 403)
        if self.path == "/":
            return self.reply((HERE / "index.html").read_bytes(), ctype="text/html; charset=utf-8")
        if self.path == "/info":
            return self.reply({"cli": find_cli(), "presets": PRESETS})
        if self.path == "/status":
            return self.reply(job)
        self.reply({"error": "tidak ada"}, 404)

    def do_POST(self):
        global job
        if not self.local() or self.headers.get("X-Disc-Gui") != "1":
            return self.reply({"error": "ditolak"}, 403)
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_UPLOAD:
            return self.reply({"error": "Gambar terlalu besar"}, 413)
        body = self.rfile.read(length)
        path, _, query = self.path.partition("?")

        if path == "/cli":
            p = Path(body.decode().strip()).expanduser()
            if p.is_dir():
                p = p / "disc-image-studio"
            if p.name != "disc-image-studio" or not p.is_file() or not os.access(p, os.X_OK):
                return self.reply({"error": "disc-image-studio tidak ketemu / belum chmod +x"}, 400)
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            CONFIG.write_text(json.dumps({"cli": str(p.resolve())}))
            return self.reply({"cli": str(p.resolve())})

        if path == "/cancel":
            if job["state"] == "running" and proc:
                job["state"] = "cancelled"
                proc.terminate()
            return self.reply({})

        if path == "/open":
            if job["folder"] and shutil.which("xdg-open"):
                subprocess.Popen(["xdg-open", job["folder"]])
            return self.reply({})

        if path == "/generate":
            try:
                q = dict(x.split("=", 1) for x in query.split("&"))
                kind = q["type"]
                preset = next(x for x in PRESETS[kind] if x["id"] == q["preset"])
                dither = min(1.0, max(0.0, float(q["dither"])))
            except Exception:
                return self.reply({"error": "Opsi tidak valid"}, 400)
            cli = find_cli()
            if not cli:
                return self.reply({"error": "Isi lokasi disc-image-studio dulu"}, 400)
            if not body.startswith(b"\x89PNG"):
                return self.reply({"error": "Gambar tidak valid"}, 400)
            with lock:
                if job["state"] == "running":
                    return self.reply({"error": "Masih ada proses jalan"}, 409)
                OUT_ROOT.mkdir(exist_ok=True)
                free = shutil.disk_usage(OUT_ROOT).free
                if free < NEEDED[kind]:
                    return self.reply({"error": f"Disk kurang: butuh {NEEDED[kind]/1e9:.1f} GB, sisa {free/1e9:.1f} GB"}, 400)
                folder = OUT_ROOT / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}"
                folder.mkdir(exist_ok=True)
                image = folder / "gambar.png"
                image.write_bytes(body)
                job = {"state": "running", "percent": 0, "log": [], "folder": str(folder), "files": []}
                threading.Thread(target=run, daemon=True,
                                 args=(build_command(cli, kind, preset, dither, str(image), folder),)).start()
            return self.reply({})
        self.reply({"error": "tidak ada"}, 404)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}"
    print(f"Buka {url}  (Ctrl+C untuk berhenti)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if proc and proc.poll() is None:
            proc.terminate()
