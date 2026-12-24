import http.server
import os
import socketserver
import subprocess
import sys
import threading

port = int(os.environ.get("PORT", "10000"))

class QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        pass

def start_http():
    with socketserver.TCPServer(("0.0.0.0", port), QuietHandler) as httpd:
        print(f"[health] Listening on 0.0.0.0:{port}", flush=True)
        httpd.serve_forever()

threading.Thread(target=start_http, daemon=True).start()

cmd = [
    sys.executable, "-m", "celery",
    "-A", "app.workers.celery_app",
    "worker",
    "--loglevel=info",
    "--pool=solo",
    "--concurrency=1",
    "--max-tasks-per-child=20",
    "-Q", "critical,emails,imports,documents,reports",
]
print(f"[worker] Starting: {' '.join(cmd)}", flush=True)
raise SystemExit(subprocess.call(cmd))