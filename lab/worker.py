"""Pull inference jobs from the controller and run them on a local model."""

import argparse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import json
import logging
import os
from pathlib import Path
import platform
import random
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .controller import NODE_ID, read_token

LOG = logging.getLogger(__name__)
POLL_SECONDS = 5
MAX_RESPONSE = 2_000_000


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, base, headers=None, ca_file=None):
        address = urlsplit(base)
        if (address.scheme not in ("http", "https") or not address.hostname
                or address.username or address.password or address.query or address.fragment):
            raise ValueError("Use an HTTP(S) base URL without credentials, query or fragment.")
        self.base = base.rstrip("/")
        self.headers = headers or {}
        context = ssl.create_default_context()
        if ca_file:
            context.load_verify_locations(cafile=ca_file)
        self.opener = build_opener(ProxyHandler({}), NoRedirects(), HTTPSHandler(context=context))

    def request(self, route, *, data=None, timeout=12):
        payload = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        headers = dict(self.headers)
        if payload is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base + route, data=payload, headers=headers)
        with self.opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("Response is too large.")
        return json.loads(body)


def memory_mib():
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)
    except (AttributeError, OSError, ValueError):
        return None


def inference(backend, args, job):
    started = time.monotonic()
    result = {"output": None, "error": None, "input_tokens": None, "output_tokens": None}
    try:
        if args.diagnostic:
            result["output"] = "Diagnostic job received and returned successfully."
        else:
            reply = backend.request("/chat/completions", timeout=args.inference_timeout, data={
                "model": args.model,
                "messages": [{"role": "user", "content": job["prompt"]}],
                "stream": False,
                "max_tokens": args.max_tokens,
            })
            content = reply["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Missing completion content.")
            usage = reply.get("usage") or {}
            result.update(output=content[:100_000],
                          input_tokens=usage.get("prompt_tokens"),
                          output_tokens=usage.get("completion_tokens"))
    except HTTPError as error:
        result["error"] = f"Model server returned HTTP {error.code}."
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        result["error"] = "Model request failed. Inspect the inference server on the worker."
    result["duration_ms"] = round((time.monotonic() - started) * 1000)
    return result


def ready(backend, args):
    if args.diagnostic:
        return True
    try:
        models = backend.request("/models", timeout=4)
        return any(model.get("id") == args.model for model in models["data"])
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return False


def send_result(controller, handle, result):
    for attempt in range(3):
        try:
            controller.request("/api/worker/result", data={**handle, **result})
            return
        except HTTPError as error:
            if error.code == 409:
                return
            if error.code < 500:
                raise
        except OSError:
            pass
        if attempt < 2:
            time.sleep(2)
    LOG.warning("Unable to deliver result. The controller can recover the lease.")


def process(controller, executor, backend, args, job):
    handle = {"id": job["id"], "lease": job["lease"]}
    future = executor.submit(inference, backend, args, job)
    lease_valid = True
    while True:
        try:
            result = future.result(timeout=POLL_SECONDS)
            break
        except FutureTimeout:
            if not lease_valid:
                continue
        try:
            controller.request("/api/worker/renew", data=handle)
        except HTTPError as error:
            if error.code in (401, 409):
                lease_valid = False
            else:
                LOG.warning("Controller returned HTTP %s when renewing a job.", error.code)
        except OSError:
            LOG.warning("Controller temporarily unavailable while renewing a job.")
    if lease_valid:
        send_result(controller, handle, result)


def run(args):
    address = urlsplit(args.controller)
    if (address.scheme == "http" and address.hostname not in ("127.0.0.1", "localhost", "::1")
            and not args.allow_http):
        raise ValueError("Use HTTPS for the controller on another host.")
    token = read_token(args.token_file)
    controller = Client(args.controller, {
        "Authorization": "Bearer " + token, "X-Lab-Worker": args.node,
    }, args.ca_file)
    model_headers = {}
    if args.model_token_file:
        secret = Path(args.model_token_file).read_text(encoding="utf-8").strip()
        model_headers["Authorization"] = "Bearer " + secret
    backend = None if args.diagnostic else Client(args.backend, model_headers)
    info = {
        "model": "diagnostic" if args.diagnostic else args.model, "arch": platform.machine(),
        "cores": os.cpu_count(), "memory_mib": args.memory_mib or memory_mib(),
    }
    LOG.info("Worker %s polling the controller", args.node)
    with ThreadPoolExecutor(max_workers=1) as executor:
        while True:
            try:
                response = controller.request("/api/worker/claim", data={**info, "ready": ready(backend, args)})
                job = response["job"]
                if job is not None:
                    process(controller, executor, backend, args, job)
                    continue
            except HTTPError as error:
                LOG.warning("Controller returned HTTP %s to worker %s.", error.code, args.node)
            except (URLError, OSError, ValueError, KeyError):
                LOG.warning("Worker could not reach the controller or read its response.")
            time.sleep(POLL_SECONDS + random.uniform(0, 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--controller", default="http://127.0.0.1:8787")
    parser.add_argument("--ca-file")
    parser.add_argument("--allow-http", action="store_true", help="Only for a private container network.")
    parser.add_argument("--backend", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--model", default="fast")
    parser.add_argument("--model-token-file")
    parser.add_argument("--memory-mib", type=int, help="Optional installed RAM override.")
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--inference-timeout", type=int, default=300)
    parser.add_argument("--diagnostic", action="store_true")
    args = parser.parse_args()
    if not NODE_ID.fullmatch(args.node):
        parser.error("Invalid worker ID.")
    if not 1 <= args.max_tokens <= 8192 or not 1 <= args.inference_timeout <= 1800:
        parser.error("Invalid generation limit or timeout.")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        run(args)
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
