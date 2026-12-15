# vLLM workload-driver image for the Certus shared-memory (shmq) connector.
#
# This image is the CLIENT side only: vLLM + the pure-Python shmq connector +
# the multi-turn workload driver. It offloads KV blocks over a /dev/shm mailbox
# to a SEPARATELY-RUN certus-server (which owns SPDK/NVMe/hugepages on the
# host). The server is intentionally NOT built into this image — run it on the
# host (cargo build -p certus-server after deps/build_spdk.sh) and point
# this image at its mailbox via SHM_PATH.
#
# The mailbox lives on the host's /dev/shm; --ipc=host makes it (and the CUDA
# IPC handles) visible inside the container. There is NO network transport here:
# no grpcio, no protobuf, no wire codegen — just ctypes + mmap over /dev/shm.
#
# Build (context = repo root — needs certus-shmq-connector/ + the dataset):
#   podman build -f certus-shmq-connector/Dockerfile -t certus-shmq-connector .
#
# Run (server's mailbox reachable via --ipc=host; GPU exposed so the server can
# open the CUDA IPC handles this container's vLLM process exports):
#   podman run --rm --device nvidia.com/gpu=all --ipc=host \
#       -e SHM_PATH=/dev/shm/certus-shmq \
#       -e HF_TOKEN=<token> \
#       -v $HOME/.cache/huggingface:/root/.cache/huggingface \
#       certus-shmq-connector

# vLLM base-image version. The connector's compat matrix
# (certus_shmq_connector.compat SUPPORTED_VERSIONS) covers 0.20, 0.22, 0.23,
# 0.24, 0.26, 0.29, 0.30, 0.34, 0.35; it self-adapts at RUN time via version detection +
# capability predicates, so this arg only selects the base image — no code keys
# off it. Build another version (use a published vllm/vllm-openai:v<X> tag):
#   podman build --build-arg VLLM_VERSION=0.29.0 -f certus-shmq-connector/Dockerfile \
#       -t certus-shmq-connector:vllm0.29 .
ARG VLLM_VERSION=0.23.0
FROM docker.io/vllm/vllm-openai:v${VLLM_VERSION}
ENTRYPOINT []

# GPU is REQUIRED at run time: vLLM loads the model on the GPU and the connector
# exports CUDA IPC handles from the KV cache. WHICH GPU is a run-time choice —
# select it on the run command, not here (do NOT bake NVIDIA_VISIBLE_DEVICES
# into the image; that would pre-select all GPUs and defeat --gpus):
#   docker:  --gpus all   |  --gpus '"device=0"'
#   podman:  --device nvidia.com/gpu=all  |  --device nvidia.com/gpu=0
# Those flags set NVIDIA_VISIBLE_DEVICES and trigger the NVIDIA container
# runtime (nvidia-container-toolkit / CDI) to inject the chosen GPU + the host's
# libcuda.so. That runtime is a HOST prerequisite — it cannot be installed into
# the image, because libcuda.so is the host driver, matched to the host kernel.
#
# --ipc=host is ALSO required at run time: it shares the host IPC namespace so
# (a) the server can open this container's CUDA IPC handles and (b) this
# container sees the server's /dev/shm mailbox file.
LABEL org.certus.gpu-required="true" \
      org.certus.host-prereq="nvidia-container-toolkit (docker --gpus / podman CDI); --ipc=host"

# ── Bake in the vLLM 0.30.0 finished-KV-load scheduler fix (default ON) ───────
# Stock 0.30.0 deadlocks under sustained async KV loading (0 running, N waiting,
# forever): requests whose loads already finished sit behind a queue head that
# cannot be admitted because its reservation still counts their blocks. The fix
# schedules finished loads ahead of new admissions. apply.sh replaces
# vllm/v1/core/sched/scheduler.py only on a 0.30.0 base whose file is stock (md5
# checked; any other file fails the build), and is a no-op on other versions.
# Opt out: --build-arg VLLM_FIX_KVLOAD_HOL=0.
# See benchmarks/kv-offload-replay/vllm-fix-kvload-hol/PROVENANCE.md.
# Re-declare VLLM_VERSION after FROM so the RUN below can read the build-arg.
ARG VLLM_VERSION
ARG VLLM_FIX_KVLOAD_HOL=1
COPY benchmarks/kv-offload-replay/vllm-fix-kvload-hol/ /tmp/vllm-fix-kvload-hol/
RUN VLLM_FIX_KVLOAD_HOL="${VLLM_FIX_KVLOAD_HOL}" sh /tmp/vllm-fix-kvload-hol/apply.sh "${VLLM_VERSION}" \
    && rm -rf /tmp/vllm-fix-kvload-hol
LABEL org.certus.vllm-fix-kvload-hol="${VLLM_FIX_KVLOAD_HOL}"

WORKDIR /workspace

# Connector sources + the shared dataset (paths relative to the repo-root build
# context). torch/numpy/vllm come from the base image. NOTE: no grpcio/protobuf
# install here — the shmq connector's transport is pure ctypes + mmap.
COPY certus-shmq-connector/ /workspace/certus-shmq-connector/
# The shmq driver imports the shared workload modules from the sibling bench dir
# (sys.path insert of ../benchmarks/kv-offload-replay -> /workspace/benchmarks/...):
# run_multiturn_common (engine/telemetry setup), run_multiturn_sync_batched (the
# batched loop) and run_multiturn_async (WORKLOAD_MODE=async) — all three needed.
COPY benchmarks/kv-offload-replay/run_multiturn_common.py /workspace/benchmarks/kv-offload-replay/
COPY benchmarks/kv-offload-replay/run_multiturn_sync_batched.py /workspace/benchmarks/kv-offload-replay/
COPY benchmarks/kv-offload-replay/run_multiturn_async.py /workspace/benchmarks/kv-offload-replay/
# TRACE_OFFLOAD=1 wraps the connector in the generic tracer (tracing_connector.py).
# vLLM resolves kv_connector_module_path="tracing_connector" via importlib in the
# scheduler AND each worker subprocess; those spawned procs do NOT inherit the
# driver's runtime sys.path insert, so the module dir is put on PYTHONPATH below.
COPY benchmarks/kv-offload-replay/tracing_connector.py /workspace/benchmarks/kv-offload-replay/
COPY data/sharegpt_12turn_450.json /workspace/data/sharegpt_12turn_450.json
# synth-multiturn workload dataset (Claude-authored, gzip-compressed ~24MB; the
# WORKLOADS registry in run_multiturn_common resolves WORKLOAD_NAME=synth-multiturn
# to this path and load_convs decompresses it). Baked so the workload is
# self-contained — no per-run mount or DATASET_HOST needed.
COPY data/synth_multiturn.json.gz /workspace/data/synth_multiturn.json.gz

# Editable install of the pure-Python connector. --no-index + --no-build-isolation
# keep this offline-safe: the disconnected node has no PyPI, and the base image
# already ships pip/setuptools/wheel, so build isolation (which would fetch build
# deps from the index and hang) is neither needed nor possible here. --no-deps is
# REQUIRED: pyproject lists torch/numpy (they document what the connector needs),
# but the vLLM base already provides them. Without --no-deps, pip re-resolves
# torch's own transitive pins and, on CUDA-13 bases (vLLM >= 0.27), fails offline
# on nvidia-nccl-cu13 (not on any --no-index mirror). The package has no runtime
# deps beyond what the base provides, so skipping dep resolution is correct.
RUN pip install --no-build-isolation --no-index --no-deps --no-cache-dir -e /workspace/certus-shmq-connector

COPY certus-shmq-connector/docker-entrypoint.sh /usr/local/bin/certus-entrypoint
RUN chmod +x /usr/local/bin/certus-entrypoint

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/workspace/benchmarks/kv-offload-replay \
    SHM_PATH=/dev/shm/certus-shmq \
    NUM_CONVS=450 \
    MODEL=ibm-granite/granite-4.1-8b \
    DTYPE=bfloat16 \
    SLAB_SIZE_BYTES=2097152 \
    DATASET_PATH=/workspace/data/sharegpt_12turn_450.json \
    WORKLOAD=/workspace/certus-shmq-connector/run_multiturn_shmq_certus.py

# Waits for the SHM_PATH mailbox to reach READY, then runs the workload.
ENTRYPOINT ["/usr/local/bin/certus-entrypoint"]
