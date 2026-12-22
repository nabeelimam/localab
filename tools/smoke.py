"""Verify controller, diagnostic worker, and the separate status listener."""

import argparse
import time
from urllib.request import urlopen

from lab.controller import read_token
from lab.worker import Client


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller", default="http://127.0.0.1:8787")
    parser.add_argument("--monitor", default="http://127.0.0.1:8788")
    parser.add_argument("--operator-file", default="secrets/controller/operator.token")
    args = parser.parse_args()
    auth = {"Authorization": "Bearer " + read_token(args.operator_file)}
    client = Client(args.controller, auth)
    client.request("/healthz")
    job_id = client.request("/api/jobs", data={
        "prompt": "Deployment smoke test",
        "profile": "diagnostic",
    })["id"]
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        job = client.request("/api/jobs/" + job_id)
        if job["status"] == "done":
            if not job["output"].startswith("Diagnostic job received"):
                raise SystemExit("Diagnostic result differed from expected output.")
            with urlopen(args.monitor, timeout=8) as response:
                if b"Lab status" not in response.read(10_000):
                    raise SystemExit("Unexpected status page.")
            print("Smoke test passed: controller, persisted queue, worker, and status display.")
            return
        if job["status"] in ("failed", "cancelled"):
            raise SystemExit("Diagnostic job ended as " + job["status"])
        time.sleep(1)
    client.request("/api/jobs/" + job_id + "/cancel", data={})
    raise SystemExit("Timed out waiting for the diagnostic worker.")


if __name__ == "__main__":
    main()
