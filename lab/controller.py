"""Single-host controller for the lab's private HTTP API."""

import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
from pathlib import Path
import re
import sqlite3
import threading
from urllib.parse import urlsplit

from .queue import Queue, QueueError, ROLES

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("web")
PUBLIC_FILES = {
    "/": "index.html", "/app.js": "app.js", "/app.css": "app.css",
    "/manifest.webmanifest": "manifest.webmanifest", "/sw.js": "sw.js",
    "/icon-192.png": "icon-192.png", "/icon-512.png": "icon-512.png",
}
MAX_BODY = 512_000
NODE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
UUID = re.compile(r"[0-9a-f]{32}")
JOB_ROUTE = re.compile(r"/api/jobs/([0-9a-f]{32})(?:/(cancel|retry))?")
NODE_ROUTE = re.compile(r"/api/nodes/([a-z0-9][a-z0-9-]{0,47})/(pause|resume)")


class RequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def read_token(path):
    token = Path(path).read_text(encoding="utf-8").strip()
    if not 32 <= len(token) <= 128 or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise ValueError("Invalid token file. Generate credentials with lab.setup.")
    return token


def matches(supplied, secret):
    return hmac.compare_digest(supplied.encode("utf-8"), secret.encode("utf-8"))


def nonnegative(value):
    if type(value) is int and 0 <= value < 2**31:
        return value
    return None


def node_info(data):
    def label(field):
        value = data.get(field)
        return value[:120] if isinstance(value, str) else ""

    return {
        "model": label("model"), "arch": label("arch"),
        "cores": nonnegative(data.get("cores")),
        "memory_mib": nonnegative(data.get("memory_mib")),
        "ready": data.get("ready") is True,
    }


def model_result(data):
    output, error = data.get("output"), data.get("error")
    if error is not None:
        if not isinstance(error, str) or not 1 <= len(error) <= 200:
            raise RequestError(400, "Invalid model error.")
        output = None
    elif not isinstance(output, str) or len(output) > 100_000:
        raise RequestError(400, "Invalid model response.")
    return {
        "output": output, "error": error,
        "duration_ms": nonnegative(data.get("duration_ms")),
        "input_tokens": nonnegative(data.get("input_tokens")),
        "output_tokens": nonnegative(data.get("output_tokens")),
    }


class LabServer(ThreadingHTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(12)
        return connection, address


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Request URLs, credentials, prompts, and results stay out of access logs.
        pass

    @property
    def queue(self):
        return self.server.queue

    def send_bytes(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def send_json(self, status, payload):
        self.send_bytes(status, json.dumps(payload).encode(), "application/json")

    def operator(self):
        supplied = self.headers.get("Authorization", "")
        if not matches(supplied, "Bearer " + self.server.operator_token):
            raise RequestError(401, "Enter the operator token.")

    def worker(self):
        node = self.headers.get("X-Lab-Worker", "")
        if not NODE_ID.fullmatch(node):
            raise RequestError(401, "Unknown worker.")
        try:
            inventory = json.loads(self.server.inventory.read_text(encoding="utf-8"))
            entry = inventory.get(node, {})
            secret = entry.get("token")
            roles = entry.get("roles", [])
        except (OSError, ValueError, AttributeError):
            raise RequestError(503, "Worker inventory is unavailable.") from None
        supplied = self.headers.get("Authorization", "")
        if not secret or not isinstance(secret, str) or not matches(supplied, "Bearer " + secret):
            raise RequestError(401, "Invalid worker token.")
        if not isinstance(roles, list) or any(role not in ROLES for role in roles):
            raise RequestError(503, "Worker inventory contains invalid profiles.")
        return node, roles

    def body(self):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "Send application/json.")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise RequestError(400, "Invalid content length.") from None
        if not 0 < size <= MAX_BODY:
            raise RequestError(413, "Invalid request size.")
        try:
            data = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeError):
            raise RequestError(400, "Invalid JSON.") from None
        if not isinstance(data, dict):
            raise RequestError(400, "Expected a JSON object.")
        return data

    def do_GET(self):
        self.dispatch(self.read)

    def do_POST(self):
        self.dispatch(self.write)

    def dispatch(self, callback):
        try:
            callback(urlsplit(self.path).path)
        except RequestError as error:
            self.send_json(error.status, {"error": str(error)})
        except QueueError as error:
            self.send_json(400, {"error": str(error)})
        except sqlite3.Error:
            LOG.error("Queue operation failed.")
            self.send_json(503, {"error": "Queue temporarily unavailable."})
        except (OSError, ValueError):
            self.send_json(400, {"error": "Invalid request."})

    def read(self, path):
        if path in PUBLIC_FILES:
            file = STATIC / PUBLIC_FILES[path]
            mime = "application/manifest+json" if file.suffix == ".webmanifest" else (
                mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            )
            return self.send_bytes(200, file.read_bytes(), mime)
        if path == "/healthz":
            return self.send_json(200, {"ok": True})
        self.operator()
        if path == "/api/state":
            return self.send_json(200, self.queue.snapshot())
        job = JOB_ROUTE.fullmatch(path)
        if job and not job[2]:
            details = self.queue.job(job[1])
            if details:
                return self.send_json(200, details)
        raise RequestError(404, "Route or job not found.")

    def write(self, path):
        if path.startswith("/api/worker/"):
            return self.worker_action(path)
        self.operator()
        data = self.body()
        if path == "/api/jobs":
            job_id = self.queue.submit(data.get("prompt"), data.get("profile", "auto"))
            return self.send_json(201, {"id": job_id})
        job = JOB_ROUTE.fullmatch(path)
        if job and job[2]:
            if self.queue.change_job(job[1], job[2]):
                return self.send_json(200, {"ok": True})
            raise RequestError(409, "The job cannot change from its current status.")
        node = NODE_ROUTE.fullmatch(path)
        if node:
            if self.queue.set_paused(node[1], node[2] == "pause"):
                return self.send_json(200, {"ok": True})
            raise RequestError(404, "Worker not found.")
        raise RequestError(404, "Route not found.")

    def worker_action(self, path):
        node, roles = self.worker()
        data = self.body()
        if path == "/api/worker/claim":
            return self.send_json(200, {"job": self.queue.claim(node, roles, node_info(data))})
        if path not in ("/api/worker/renew", "/api/worker/result"):
            raise RequestError(404, "Route not found.")
        job_id, lease = data.get("id"), data.get("lease")
        if any(not isinstance(value, str) or not UUID.fullmatch(value) for value in (job_id, lease)):
            raise RequestError(400, "Invalid lease.")
        if path.endswith("/renew"):
            accepted = self.queue.renew(node, job_id, lease)
        else:
            accepted = self.queue.finish(node, job_id, lease, model_result(data))
        return self.send_json(200 if accepted else 409, {"accepted": accepted})


class Monitor(Handler):
    def read(self, path):
        if path != "/":
            raise RequestError(404, "Route not found.")
        counts = self.queue.counts()
        html = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="45">
<title>Lab status</title></head>
<body><h1>Lab status</h1><table cellpadding="10">
<tr><th scope="row">Workers online</th><td>{online}</td></tr>
<tr><th scope="row">Queued</th><td>{queued}</td></tr>
<tr><th scope="row">Running</th><td>{running}</td></tr>
<tr><th scope="row">Completed</th><td>{done}</td></tr>
</table><p>Refreshes every 45 seconds.</p></body></html>"""
        self.send_bytes(200, html.format(**counts).encode(), "text/html; charset=utf-8")

    def write(self, path):
        raise RequestError(405, "The status display is read-only.")


def serve(args):
    database = Path(args.database)
    database.parent.mkdir(parents=True, exist_ok=True)
    queue = Queue(database)
    controller = LabServer((args.bind, args.port), Handler)
    controller.queue = queue
    controller.operator_token = read_token(args.operator_file)
    controller.inventory = Path(args.inventory)
    status = LabServer((args.monitor_bind, args.monitor_port), Monitor)
    status.queue = queue
    threading.Thread(target=status.serve_forever, daemon=True).start()
    stopped = threading.Event()

    def recover():
        while not stopped.wait(5):
            try:
                queue.recover_expired()
            except sqlite3.Error:
                LOG.error("Lease cleanup could not access the queue.")

    threading.Thread(target=recover, daemon=True).start()
    LOG.info("Controller listening on %s:%s", args.bind, args.port)
    try:
        controller.serve_forever()
    finally:
        stopped.set()
        status.shutdown()
        status.server_close()
        controller.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--monitor-bind", default="127.0.0.1")
    parser.add_argument("--monitor-port", type=int, default=8788)
    parser.add_argument("--database", default="data/lab.sqlite3")
    parser.add_argument("--operator-file", default="secrets/controller/operator.token")
    parser.add_argument("--inventory", default="secrets/controller/workers.json")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        serve(parser.parse_args())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
