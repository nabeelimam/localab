"""Queue and HTTP API integration checks. Runs without Docker or a model."""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen

from lab.controller import Handler, LabServer, Monitor
from lab.queue import LEASE_SECONDS, Queue
from lab.worker import Client, inference, ready

INFO = {"model": "test-model", "ready": True, "arch": "test", "cores": 2, "memory_mib": 2048}
RESULT = {"output": "test answer", "error": None, "duration_ms": 57,
          "input_tokens": 3, "output_tokens": 2}


@contextmanager
def server(handler, **properties):
    with LabServer(("127.0.0.1", 0), handler) as http:
        for name, value in properties.items():
            setattr(http, name, value)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}"
        finally:
            http.shutdown()
            thread.join()


class QueueTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        self.now = 100.0
        self.queue = Queue(self.database, lambda: self.now)

    def test_claim_recovers_when_worker_disconnects_and_rejects_old_results(self):
        job_id = self.queue.submit("Private prompt", "auto")
        self.assertIsNone(self.queue.claim("smoke", ["diagnostic"], INFO))
        old = self.queue.claim("laptop", ["reason"], INFO)
        self.now += LEASE_SECONDS + 1
        reopened = Queue(self.database, lambda: self.now)
        new = reopened.claim("desktop", ["fast"], INFO)
        self.assertEqual(job_id, new["id"])
        self.assertFalse(reopened.finish("laptop", job_id, old["lease"], RESULT))
        self.assertTrue(reopened.finish("desktop", job_id, new["lease"], RESULT))
        self.assertEqual(reopened.job(job_id)["output"], RESULT["output"])

    def test_pause_and_cancel(self):
        job_id = self.queue.submit("Review", "reason")
        self.assertIsNone(self.queue.claim("desktop", ["fast"], INFO))
        self.assertIsNone(self.queue.claim("laptop", ["reason"], dict(INFO, ready=False)))
        self.assertTrue(self.queue.set_paused("laptop", True))
        self.assertIsNone(self.queue.claim("laptop", ["reason"], INFO))
        self.assertTrue(self.queue.set_paused("laptop", False))
        job = self.queue.claim("laptop", ["reason"], INFO)
        self.assertTrue(self.queue.renew("laptop", job_id, job["lease"]))
        self.assertTrue(self.queue.change_job(job_id, "cancel"))
        self.assertFalse(self.queue.renew("laptop", job_id, job["lease"]))
        self.assertFalse(self.queue.finish("laptop", job_id, job["lease"], RESULT))
        self.assertTrue(self.queue.change_job(job_id, "retry"))
        self.assertEqual(self.queue.job(job_id)["status"], "queued")

    def test_simultaneous_workers_cannot_claim_same_job(self):
        self.queue.submit("Concurrent job", "auto")
        with ThreadPoolExecutor(max_workers=8) as workers:
            claims = list(workers.map(
                lambda index: self.queue.claim(f"node-{index}", ["cpu"], INFO), range(8)
            ))
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_auth_worker_result_and_monitor(self):
        token = "test-operator-token"
        worker_token = "test-worker-token"
        inventory = self.database.with_name("workers.json")
        inventory.write_text(json.dumps({"cpu-1": {"roles": ["cpu"], "token": worker_token}}))
        with server(Handler, queue=self.queue, operator_token=token, inventory=inventory) as base:
            operator = Client(base, {"Authorization": "Bearer " + token})
            worker = Client(base, {"Authorization": "Bearer " + worker_token, "X-Lab-Worker": "cpu-1"})
            with self.assertRaises(HTTPError) as error:
                Client(base).request("/api/state")
            self.assertEqual(error.exception.code, 401)
            with self.assertRaises(HTTPError) as error:
                worker.request("/api/state")
            self.assertEqual(error.exception.code, 401)
            job_id = operator.request("/api/jobs", data={"prompt": "private prompt", "profile": "cpu"})["id"]
            claim = worker.request("/api/worker/claim", data=INFO)["job"]
            result = worker.request("/api/worker/result", data={
                "id": claim["id"], "lease": claim["lease"], **RESULT,
            })
            self.assertTrue(result["accepted"])
            self.assertEqual(operator.request("/api/jobs/" + job_id)["status"], "done")
            with urlopen(base + "/icon-192.png") as response:
                self.assertEqual(response.read(8), bytes([137, 80, 78, 71, 13, 10, 26, 10]))
        with server(Monitor, queue=self.queue) as base:
            with urlopen(base + "/") as response:
                page = response.read()
            self.assertIn(b"Completed", page)
            self.assertNotIn(b"private prompt", page)
            with self.assertRaises(HTTPError) as error:
                Client(base).request("/api/state")
            self.assertEqual(error.exception.code, 404)

    def test_openai_compatible_backend(self):
        class LocalModel(Handler):
            def read(self, path):
                if path == "/v1/models":
                    return self.send_json(200, {"data": [{"id": "test-model"}]})
                self.send_json(404, {})

            def write(self, path):
                data = self.body()
                if path != "/v1/chat/completions" or data["messages"][0]["content"] != "Hello":
                    return self.send_json(400, {})
                self.send_json(200, {
                    "choices": [{"message": {"content": "World"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 4},
                })

        with server(LocalModel) as base:
            backend = Client(base + "/v1")
            args = SimpleNamespace(diagnostic=False, model="test-model", inference_timeout=10, max_tokens=128)
            self.assertTrue(ready(backend, args))
            response = inference(backend, args, {"prompt": "Hello"})
            self.assertEqual(response["output"], "World")
            self.assertEqual(response["output_tokens"], 4)
            self.assertIsNone(response["error"])


if __name__ == "__main__":
    unittest.main()
