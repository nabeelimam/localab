# Local AI Lab

Run a private inference cluster from a single always-on desktop. Add laptop, CPU, or Android workers as capacity becomes available. The controller runs on any host with Docker Compose or Python 3.10+. A worker needs Python and access to a local OpenAI-compatible chat server. Prompts, results, and model weights stay off GitHub and use local infrastructure at runtime.

```mermaid
flowchart LR
    Android["Android control app"] -->|Private HTTPS| Controller["Controller and SQLite queue"]
    Kindle["Kindle browser"] -->|LAN status only| Display["Read-only count display"]
    Display --> Controller
    Desktop["Desktop GPU or CPU"] -->|Pull jobs| Controller
    Laptop["Laptop GPU or CPU"] -->|Pull jobs| Controller
    Phone["Compatible Android worker"] -->|Pull jobs| Controller
```

Each worker loads its own model into that device's RAM or VRAM. More workers increase concurrency and add model profiles. Physical memory stays on each device, so every individual model must fit on its chosen host with runtime overhead. One machine can run the entire lab while every other device is offline.

## Start on the desktop

Install Python 3.10+ and Docker Compose v2. Clone the repository into your projects folder on the machine that will host the controller. On Windows use `py -3` wherever these examples use `python`, or run them from WSL. On Linux distributions with only `python3`, use that executable.

```sh
git clone https://github.com/nabeelimam/localab.git
cd localab
python -m lab.setup init
docker compose config --quiet
docker compose --profile smoke up --build --wait
python -m tools.smoke
```

Open [the local control panel](http://127.0.0.1:8787) and paste the token from `secrets/controller/operator.token`. To verify through the interface, select **Diagnostic** and queue a prompt. The diagnostic worker returns a fixed health-check message and never receives ordinary inference jobs. See [the local monitor](http://127.0.0.1:8788) for the Kindle view.

For real inference, create `models/` and save a supported GGUF as `models/model.gguf`. Start with [Qwen3.5-4B Q4_K_M](https://huggingface.co/ggml-org/Qwen3.5-4B-GGUF/blob/main/Qwen3.5-4B-Q4_K_M.gguf) on the desktop. Use a much smaller model if testing on an older CPU. Configure the path, alias, and context in a local `.env` copied from `.env.example`.

```sh
# CPU
docker compose --profile inference up --build --wait

# NVIDIA, including the RTX 3070 when Docker GPU access is available
docker compose -f compose.yaml -f compose.gpu.yaml --profile inference up --build --wait
```

Select **Fast** and send a short prompt after the desktop worker displays **Ready**. Container startup and model readiness are separate. Wait for model loading and inspect `docker compose logs model worker` if needed. Check your Docker GPU configuration on [Linux](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) or [Windows with the Docker Desktop WSL 2 backend](https://docs.docker.com/desktop/features/gpu/). The GPU overlay uses the Compose `gpus` field from Compose v2.30+.

```sh
python -m unittest discover -s tests -v
python -m tools.benchmark --profile fast > benchmark-results.json
```

The benchmark records exact-match results, wall time, inference time, and token counts where the backend reports them. Establish the desktop baseline before increasing context length or assigning a bigger model to the laptop.

## Install the Android control app

1. Join the phone and desktop to the same private VPN. The [WireGuard templates](deploy/wireguard/) illustrate a split tunnel that routes only to the desktop. If the desktop is behind CGNAT, use an existing reachable private VPN or relay for connectivity.
2. Set `LAB_EDGE_BIND` and `LAB_EDGE_NAME` in the desktop's local `.env` to the reachable desktop VPN IPv4 address, for example `10.42.0.1`. A private DNS name also works for `LAB_EDGE_NAME` when it resolves to that address from all clients.
3. Start the TLS edge using the following command. If inference is already running with the GPU overlay, keep that overlay and profile in the command.

```sh
docker compose -f compose.yaml -f compose.edge.yaml up -d edge
docker compose -f compose.yaml -f compose.edge.yaml cp edge:/data/caddy/pki/authorities/local/root.crt ./lab-ca.crt
```

4. Transfer only `lab-ca.crt` to your phone over a trusted channel and trust it as a CA. It is the public certificate for your private lab TLS issuer. If the file has yet to appear, wait for Caddy to initialize and rerun the copy. Managed devices may require an administrator to install the trust certificate. An existing trusted HTTPS reverse proxy for the controller also works. [Caddy local HTTPS](https://caddyserver.com/docs/automatic-https#local-https)
5. In Chrome on Android, open `https://10.42.0.1:8443` using the address you configured. From Chrome's menu choose **Install app** or **Add to Home screen**, then open the app and unlock it with the operator token.

The app can queue prompts, inspect their status and output, cancel or retry jobs, and pause or resume a worker. Locking clears the in-memory operator token and the visible job. The service worker caches UI files only. Cancelling invalidates the active lease immediately. The underlying inference request may finish on its worker before the worker accepts another job.

## Use the Kindle as a status monitor

Set `LAB_STATUS_BIND` to the desktop's trusted LAN IPv4 address in `.env`. Recreate the controller with your chosen Compose files. On the Kindle, open `http://<desktop-lan-ip>:8788/` in its browser and bookmark it. Allow the Kindle to reach that port on the desktop firewall if needed. The page uses plain HTML and refreshes every 45 seconds. It shows aggregate counts for workers and jobs without credentials, prompts, or device identities. Exact browser and sleep behavior depends on the Kindle model.

## Add a laptop or another Linux, macOS, or Windows device

Authorize the machine on the controller. Give each worker its own ID and token. The controller reads the inventory on subsequent requests, so adding a worker does not require restarting it.

```sh
python -m lab.setup add-worker laptop reason
```

Clone the repository on the new device. Copy only `secrets/workers/laptop.token` to `node.token` and `lab-ca.crt` to that clone. Keep the controller's credential and inventory files on the controller. Use the private endpoint set up for Android.

For a containerized worker, set this in the new device's `.env`.

```dotenv
LAB_NODE_ID=laptop
LAB_CONTROLLER_URL=https://10.42.0.1:8443
LAB_MODEL_ALIAS=reason
LAB_GGUF=model.gguf
LAB_CONTEXT=4096
```

Put that worker's GGUF in `models/` and start the services. Use a distinct Compose project name for each instance if there is more than one on the same machine.

```sh
docker compose -p lab-laptop -f compose.node.yaml up --build -d
# To use an NVIDIA GPU, include -f compose.gpu.yaml before up.
```

For native inference, start any local OpenAI-compatible server and use the Python worker directly. For example, start a [llama.cpp server](https://github.com/ggml-org/llama.cpp/tree/master/tools/server) with a model that fits that device.

```sh
llama-server -m models/model.gguf --alias reason --host 127.0.0.1 --port 8080 --ctx-size 4096 --parallel 1 --jinja --no-webui
```

In a second terminal, use the same model alias.

```sh
python -m lab.worker --node laptop --token-file node.token --controller https://10.42.0.1:8443 --ca-file lab-ca.crt --backend http://127.0.0.1:8080/v1 --model reason
```

Windows can run a native `llama-server.exe` or the WSL-based containers. macOS can run a native build to access Metal. A Linux host can choose a backend compatible with its accelerator. If a device exposes a local API token, the worker supports `--model-token-file`.

### Use the desktop without Docker

On the controller host, run `python -m lab.setup init`, then start `python -m lab.controller`. The default API and monitor ports are `8787` and `8788`. Launch the model locally with `--alias fast`, then run `python -m lab.worker --node desktop --token-file secrets/workers/desktop.token`. Terminals must stay running, or you can supervise these commands with your OS service manager. Use a private HTTPS proxy for remote access in this mode. Set `--monitor-bind` to the desktop's trusted LAN IP for the Kindle.

### Add older Android phones as CPU workers

Use the same native worker procedure on a phone compatible with Termux, a working Python installation, the private VPN, and a [llama.cpp Termux build](https://github.com/ggml-org/llama.cpp/blob/master/docs/android.md#build-cli-on-android-using-termux). Authorize `phone-1` with `python -m lab.setup add-worker phone-1 cpu` on the controller. Put the new worker's token and the CA certificate in Termux's private storage. Start with a small quantized model, a short context, and one job at a time. Some older phones lack a supported runtime or usable RAM. Test sustained throughput and check whether Android keeps the process alive while the screen is off.

## Operations

- **Routing.** Explicit `fast`, `reason`, and `cpu` jobs wait for matching workers. **First available** can use any ready inference worker. A worker claims one job at a time and explicit profile jobs take priority over the general queue. Workers disconnected for long enough lose their lease. A compatible worker can pick up the queued job, and late results are rejected. After three lease failures, the job is marked failed for inspection or retry.
- **Network.** Expose only the private HTTPS edge and count-only monitor on the intended interfaces. The model sidecars attach to an internal Docker network without published ports. Runtime endpoints have no third-party model dependency. Initial image and model downloads need network access or pre-staged artifacts.
- **Data.** The single controller stores prompts and results in a SQLite volume. Keep the host volume or native `data/` on encrypted storage. To back up, stop the controller and copy the entire `/data` directory from its stopped container, along with the private secrets and any Caddy CA volume if you need to retain client trust. Preserve the files outside Git. Copy your data and credentials to migrate the controller, and update VPN/DNS if its address changes.
- **Reproducibility.** The examples use upstream image tags for initial setup. To freeze a validated installation, set `LAB_PYTHON_IMAGE`, `LAB_CADDY_IMAGE`, and `LAB_LLAMA_IMAGE` or `LAB_LLAMA_GPU_IMAGE` to tested digests in your local deployment inventory. Record the GGUF source revision and file checksum. Keep `.env`, model binaries, and credentials outside Git.
- **Scale.** This is a single-controller lab. Add pull workers without changing the controller image. For a substantially larger fleet, measure queue latency and SQLite write contention. This code does not distribute a single model across the network.

## Lab work after the baseline

1. Measure the 4B desktop model on CPU and GPU. Add the laptop as a `reason` worker once available and measure a model that fits its actual memory. Compare task accuracy, latency, and memory headroom before trying larger contexts or 35B MoE offload.
2. Add a separate coding project and sandboxed harness. Run OpenCode against a local model endpoint, then introduce repository-scoped execution, tool permissions, isolated worktrees, and human approval. The lab queue implemented here runs inference prompts and diagnostics.
3. Expand the benchmark cases and add per-run trace replay, controlled routing experiments, and hardware metrics. Keep evaluation data separate from examples used to tune prompts or tools.
