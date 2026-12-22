"""Measure a fixed set of local prompts without exporting model responses."""

import argparse
import json
import time
from urllib.error import HTTPError

from lab.controller import read_token
from lab.worker import Client

PROMPTS = (
    ("arithmetic", "What is 7 times 8? Reply with the number only.", "56"),
    ("routing", "Classify a request to summarize a paragraph. Reply with one word: summarize or translate.", "summarize"),
    ("code", "In Python, what does len([1, 2, 3]) return? Reply with the number only.", "3"),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller", default="http://127.0.0.1:8787")
    parser.add_argument("--operator-file", default="secrets/controller/operator.token")
    parser.add_argument("--ca-file")
    parser.add_argument("--profile", default="fast", choices=("auto", "fast", "reason", "cpu"))
    parser.add_argument("--deadline", default=360, type=int)
    args = parser.parse_args()
    auth = {"Authorization": "Bearer " + read_token(args.operator_file)}
    client = Client(args.controller, auth, args.ca_file)
    results = []
    for name, prompt, expected in PROMPTS:
        started = time.monotonic()
        job_id = client.request("/api/jobs", data={"prompt": prompt, "profile": args.profile})["id"]
        path = "/api/jobs/" + job_id
        while True:
            job = client.request(path)
            if job["status"] not in ("queued", "running"):
                break
            if time.monotonic() - started >= args.deadline:
                try:
                    client.request(path + "/cancel", data={})
                    job["status"] = "timeout"
                except HTTPError as error:
                    if error.code != 409:
                        raise
                    job = client.request(path)
                break
            time.sleep(2)
        results.append({
            "case": name, "status": job["status"], "worker": job["worker"],
            "exact_match": (job["output"] or "").strip().casefold() == expected,
            "wall_seconds": round(time.monotonic() - started, 3),
            "model_ms": job["duration_ms"], "input_tokens": job["input_tokens"],
            "output_tokens": job["output_tokens"],
        })
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
