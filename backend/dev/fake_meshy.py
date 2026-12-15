"""Local stand-in for the Meshy API, for testing the integration without a key.

Validates what the backend sends, then walks a task through PENDING -> IN_PROGRESS -> SUCCEEDED
(or FAILED when the first image is tiny), serving a real GLB from the project as the result.
Usage: python fake_meshy.py <port> <glb path> <log path>
"""
import base64
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, GLB, LOG = int(sys.argv[1]), sys.argv[2], sys.argv[3]
KEY = "msy_fake_test_key"
TASKS: dict[str, dict] = {}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def log(**kw):
    with open(LOG, "a") as fh:
        fh.write(json.dumps(kw) + "\n")


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            self.send(401, {"message": "Invalid API key"})
            return False
        return True

    def do_POST(self):
        if self.path != "/openapi/v1/multi-image-to-3d":
            return self.send(404, {"message": "not found"})
        if not self.authed():
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        imgs = body.get("image_urls") or []
        problems = []
        if not 1 <= len(imgs) <= 4:
            problems.append(f"image count {len(imgs)}")
        if any(not u.startswith(("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,")) for u in imgs):
            problems.append("image not a data URI")
        if body.get("texture_image_urls") != imgs:
            problems.append("texture_image_urls differ")
        log(event="create", n_images=len(imgs), sizes=[len(u) for u in imgs],
            options={k: v for k, v in body.items() if k not in ("image_urls", "texture_image_urls")}, problems=problems)
        if problems:
            return self.send(400, {"message": "; ".join(problems)})
        tid = f"task-{len(TASKS) + 1}"
        fail = len(base64.b64decode(imgs[0].split(",", 1)[1])) < 200  # tiny image -> simulate a failed task
        TASKS[tid] = {"t0": time.time(), "fail": fail}
        self.send(202, {"result": tid})

    def do_GET(self):
        base = f"http://127.0.0.1:{PORT}"
        if self.path.startswith("/assets/"):
            name = self.path.split("?")[0].rsplit("/", 1)[-1]
            if name == "model.glb":
                return self.send(200, open(GLB, "rb").read(), "model/gltf-binary")
            if name == "model.usdz":
                return self.send(200, b"PK\x03\x04fake-usdz", "model/vnd.usdz+zip")
            return self.send(200, PNG, "image/png")
        prefix = "/openapi/v1/multi-image-to-3d/"
        if not self.path.startswith(prefix):
            return self.send(404, {"message": "not found"})
        if not self.authed():
            return
        tid = self.path[len(prefix):]
        t = TASKS.get(tid)
        if not t:
            return self.send(404, {"message": "Task not found"})
        el = time.time() - t["t0"]
        task = {"id": tid, "type": "multi-image-to-3d", "preceding_tasks": 0, "task_error": None,
                "created_at": int(t["t0"] * 1000), "model_urls": {}, "progress": 0}
        if el < 2:
            task.update(status="PENDING", preceding_tasks=2)
        elif el < 6:
            task.update(status="IN_PROGRESS", progress=int((el - 2) / 4 * 100))
        elif t["fail"]:
            task.update(status="FAILED", task_error={"type": "invalid_input", "code": "image_too_complex",
                                                      "message": "Could not reconstruct a model from these images"})
        else:
            sig = "?Expires=9999999999&Signature=fake"
            task.update(status="SUCCEEDED", progress=100, consumed_credits=30,
                        model_urls={"glb": f"{base}/assets/{tid}/model.glb{sig}", "usdz": f"{base}/assets/{tid}/model.usdz{sig}"},
                        thumbnail_url=f"{base}/assets/{tid}/preview.png{sig}")
        log(event="get", task=tid, status=task["status"], progress=task["progress"])
        self.send(200, task)


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
