"""Local stand-in for the jewellery try-on API (andes ADR 0008), for testing without paid jobs.

    python fake_tryon.py <port> <result image> <log path> [failure reason]

Follows the documented contract: POST /jobs answers a job id and one upload form per photo,
uploads are multipart POSTs (fields, then `file`) answered with 204, POST /jobs/{id}/start
answers 409 until both photos arrived, GET /jobs/{id} walks QUEUED -> PROCESSING -> COMPLETED
(or FAILED with the given reason) and links the result image. Logs what was sent.
"""
import json
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, RESULT, LOG = int(sys.argv[1]), sys.argv[2], sys.argv[3]
FAIL_REASON = sys.argv[4] if len(sys.argv) > 4 else None
JOBS: dict[str, dict] = {}
MIMES = {"image/png", "image/jpeg", "image/webp"}


def log(**kw):
    with open(LOG, "a") as fh:
        fh.write(json.dumps(kw) + "\n")


def sniff(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, status, body=None, ctype="application/json"):
        raw = json.dumps(body).encode() if isinstance(body, (dict, list)) else (body or b"")
        self.send_response(status)
        if raw:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_POST(self):
        path = self.path.rstrip("/")
        if path == "/jobs":
            req = json.loads(self.body() or b"{}")
            inputs, params = req.get("inputs") or {}, req.get("params") or {}
            problems = []
            if req.get("type") != "jewelry-tryon":
                problems.append("type")
            if set(inputs) != {"person", "jewelry"} or not set(inputs.values()) <= MIMES:
                problems.append("inputs")
            if params.get("jewelry_type") not in {"ring", "earring", "bracelet", "necklace"}:
                problems.append("jewelry_type")
            log(event="create", inputs=inputs, params=params, problems=problems)
            if problems:
                return self.reply(400, {"error": "bad request: " + ",".join(problems)})
            jid = uuid.uuid4().hex[:10]
            JOBS[jid] = {"inputs": inputs, "params": params, "photos": {}, "started": None}
            base = f"http://127.0.0.1:{PORT}/upload/{jid}"
            uploads = {s: {"url": f"{base}/{s}", "fields": {"key": f"{jid}/{s}", "Content-Type": inputs[s], "policy": "x"}}
                       for s in ("person", "jewelry")}
            return self.reply(201, {"jobId": jid, "uploads": uploads})
        if path.startswith("/upload/"):
            _, _, jid, slot = path.split("/")
            data = self.body()
            ctype = self.headers.get("Content-Type", "")
            boundary = ctype.split("boundary=")[-1].encode()
            parts = [p for p in data.split(b"--" + boundary) if b"Content-Disposition" in p]
            names = [p.split(b'name="')[1].split(b'"')[0].decode() for p in parts]
            file_part = next((p for p in parts if b'name="file"' in p), None)
            content = file_part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0] if file_part else b""
            job = JOBS.get(jid)
            ok = job and names and names[-1] == "file" and sniff(content) == job["inputs"][slot]
            log(event="upload", slot=slot, fields=names, bytes=len(content), sniffed=sniff(content), ok=bool(ok))
            if not ok:
                return self.reply(400, b"<Error>bad upload</Error>", "application/xml")
            job["photos"][slot] = len(content)
            return self.reply(204)
        if path.startswith("/jobs/") and path.endswith("/start"):
            jid = path.split("/")[2]
            job = JOBS.get(jid)
            if not job:
                return self.reply(404, {"error": "unknown job"})
            if set(job["photos"]) != {"person", "jewelry"}:
                return self.reply(409, {"error": "photo missing"})
            job["started"] = time.time()
            log(event="start", job=jid)
            return self.reply(202, {"jobId": jid, "status": "QUEUED"})
        self.reply(404, {"error": "not found"})

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/result/"):
            with open(RESULT, "rb") as fh:
                return self.reply(200, fh.read(), "image/png")
        if path.startswith("/jobs/"):
            jid = path.split("/")[2]
            job = JOBS.get(jid)
            if not job:
                return self.reply(404, {"error": "unknown job"})
            t = time.time() - job["started"] if job["started"] else -1
            if t < 0:
                status = "CREATED"
            elif t < 2:
                status = "QUEUED"
            elif t < 5:
                status = "PROCESSING"
            else:
                status = "FAILED" if FAIL_REASON else "COMPLETED"
            body = {"jobId": jid, "status": status}
            if status == "COMPLETED":
                body["outputs"] = {"image": f"http://127.0.0.1:{PORT}/result/{jid}.png?X-Amz-Signature=fake"}
            if status == "FAILED":
                body["error"] = FAIL_REASON
            log(event="status", job=jid, status=status)
            return self.reply(200, body)
        self.reply(404, {"error": "not found"})


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
