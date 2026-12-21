"""One-shot local receiver for tools/moda/capture.js.

Listens on 127.0.0.1:8799 (this Mac only), saves the posts the browser
pane sends to exports/usmoda/fb_raw/moda_<UTC time>.json, then exits.
Gives up after 10 minutes if nothing arrives.
"""
import datetime, http.server, json, pathlib, threading

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "exports" / "usmoda" / "fb_raw"
PAGE = b"""<!doctype html><title>Moda capture</title><pre id=s>saving...</pre><script>
const d = decodeURIComponent(location.hash.slice(1));
fetch('/save', {method:'POST', body:d}).then(r=>r.text()).then(t=>{document.getElementById('s').textContent=t; history.replaceState(null,'','/done');});
</script>"""


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(PAGE)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        posts = json.loads(body)
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out = OUT_DIR / f"moda_{datetime.datetime.utcnow():%Y-%m-%dT%H%MZ}.json"
        out.write_bytes(body)
        msg = f"saved {len(posts)} posts to {out.relative_to(ROOT)}"
        self.send_response(200); self.end_headers(); self.wfile.write(msg.encode())
        print(msg, flush=True)
        threading.Thread(target=self.server.shutdown).start()

    def log_message(self, *a):
        pass


srv = http.server.HTTPServer(("127.0.0.1", 8799), H)
threading.Timer(600, srv.shutdown).start()
print("receiver listening on 127.0.0.1:8799", flush=True)
srv.serve_forever()
