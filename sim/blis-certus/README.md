# blis-certus: the KV-store plugin prototype

A prototype of BLIS's external KV-store plugins, built for the RFC
[inference-sim#2898](https://github.com/inference-sim/inference-sim/issues/2898), with Certus as its
first plugin. It is a prototype, **not offered for merge**: the pieces below show the design and
reproduce the RFC's measurements, and each becomes its own pull request once the RFC is agreed.

The RFC will build on the shared plugin layer of
[inference-sim#2888](https://github.com/inference-sim/inference-sim/issues/2888). This prototype
predates that layer, so its contract package also holds pieces that will move there (see
[Where each piece will live](#where-each-piece-will-live)).

## The pieces

| Repository and branch | What it holds |
|---|---|
| BLIS fork `scott-guthridge-IBM/inference-sim`, branch `kvstore/contract` | H1 and H2: the store contract, its conformance suite and reference plugin, and the deployment and Result specification (one commit on `main` `a4207bedc`) |
| same, `kvstore/vllm` | H3: the vLLM `OffloadingManager` adapter (one commit on `kvstore/contract`) |
| same, `kvstore/host` | H4 and H5: the store host, per-node host memory, and the router-named pull (one commit on `kvstore/vllm`) |
| same, `a30/catalog` and `up/*` | the A30 catalog entry, and the fixes listed in the RFC's section 6, each its own branch |
| same, `certus-sim-m32b` | the integration the measurements ran on: `kvstore/host`, `a30/catalog` and the `up/*` fixes merged |
| router fork `scott-guthridge-IBM/llm-d-router`, branch `certus-sim-m32` | the router's KV source in a decision, p2p-source-producer hosted, and the approximate-index report (on `v1.0.0-blis.6`) |
| this repository, `sim/certus-blis` | the Certus model, the plugin |
| this repository, `sim/blis-certus` (here) | the plugin binary, the A30 scenarios, and the registry values the runs used |

To read one hole's change on its own, compare its branch with the one below it, for example
`kvstore/contract...kvstore/vllm` for H3.

## Build and reproduce

```bash
git clone -b sim/certus-blis-m32 https://github.com/AI-native-Systems-Research/ai-native-storage-certus
git clone -b certus-sim-m32b https://github.com/scott-guthridge-IBM/inference-sim
git clone -b certus-sim-m32  https://github.com/scott-guthridge-IBM/llm-d-router
# The A30 registry values the runs used: three step-time coefficients fitted on vLLM 0.34, the
# RoCE handoff efficiency (fitted, split P/D only) and the A30's host-to-GPU rate (measured).
git -C inference-sim apply "$PWD/ai-native-storage-certus/sim/blis-certus/registry-a30-local.patch"
cd ai-native-storage-certus/sim/blis-certus
BLIS=../../../inference-sim ROUTER=../../../llm-d-router ./build.sh
export BLIS_REGISTRY=$(cd ../../../inference-sim && pwd)/substrate/registry
./blis-certus run --scenarios scenarios --scenario a30-qwen3-8b-certus.yaml \
  --num-instances 4 --seed 403 --workload-spec scenarios/longdoc-interleaved-workload.yaml
```

`a30-qwen3-8b-certus.yaml` is the arm without fetch and `a30-qwen3-8b-certus-fetch.yaml` the arm with
it; the RFC's section 5 pools seeds 403 to 406 of each. A run built this way gives the same metrics,
requests and store reports as the runs the RFC quotes; only the registry's hash differs, from one
source note reworded in the patch. The build needs Go 1.27.2.

## Where each piece will live

| Prototype piece | Its home in the design |
|---|---|
| The plugin registry and the registration of a plugin's engine bindings | #2888 H1 (registration), with the store seam's engine bindings |
| The Result's per-plugin record: module, version, settings and parameters with their provenance | #2888 H2, extended by the store seam with the modelled store's release, its X9 surface and its VLM-3 configuration fields |
| `sim/blis-certus` (this binary) | #2888 H3: the plugin team's own binary |
| Next-wake and daemon-wake rules in the store host | #2888 H4 (hosting), which now uses the rule this prototype runs |
| The conformance suite's determinism, commuting-call and next-wake checks | #2888 H5's base laws; the rest of the suite (job completion, liveness, lookups, the store record) stays the store seam's |
| The `kv_stores` deployment block | #2888 H7 (configuration), as the store seam's `plugins` list |
| The store contract's calls and actions, the vLLM adapter, the store host's link and memory wiring, the router-named pull | #2898, the store seam |
