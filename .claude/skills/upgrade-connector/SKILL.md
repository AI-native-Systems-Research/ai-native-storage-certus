---
name: upgrade-connector
description: Support a new vLLM release in the certus-shmq KV offload connector. Checks whether the version is already supported, runs the connector-upgrader agent on a branch, runs the GPU performance regression test, and writes the pull request description.
argument-hint: "<vllm-version> [--device-pci <bdf>]"
---

Add support for a new vLLM version to `certus-shmq-connector/` and prepare a pull request.
The work itself is done by the `connector-upgrader` agent (`.claude/agents/connector-upgrader.md`);
this skill checks the preconditions, starts it, and checks its result.

## Arguments

- `vllm-version` (required): a full release version, e.g. `0.36.0`. vLLM publishes only full
  patch tags; `0.36` is not a tag.
- `--device-pci <bdf>` (optional): the NVMe device for the GPU performance regression test. It
  is **formatted on every run**. Without it, the GPU test is skipped and reported as not run.

## Workflow

### 1. Pre-flight
- Read `SUPPORTED_VERSIONS` in `certus-shmq-connector/certus_shmq_connector/compat.py`. If the
  version is already supported, stop and say so.
- Check that the release exists: `https://pypi.org/pypi/vllm/<version>/json` or the
  `v<version>` tag on `vllm-project/vllm`.
- If a branch `connector/vllm-<version>` or an open pull request for it already exists, stop
  and report it instead of starting a second one.
- Create `connector/vllm-<version>` from the current `unstable`.
- If `--device-pci` is given, confirm it is bound to `vfio-pci`, is on the GPU's NUMA node,
  and is not part of a mounted filesystem or RAID array. If any check fails, stop and ask.

### 2. Run the agent
Delegate to the `connector-upgrader` agent with: the target version, the newest previously
supported version (the A/B reference), the device for the performance test (or "none"), and
the branch name.

### 3. Check the result
Do not take the agent's report on trust. Re-run:
- `python -m pytest certus-shmq-connector/tests -q`
- `perf_regression.py` on the saved logs, to confirm the verdict and that the sampling lines and
  prompt-token counts match across sides.

### 4. Pull request description
Write the description to `PR-vllm-<version>.md` outside the repository, using the agent's
deliverables list (interface diff, risks, files, test results, perf summaries, unverified items,
changes outside the connector). Commit on the branch; push and open the pull request only when
the user asks. Never merge it.

## Unattended runs
To run on every new vLLM release, a scheduled job (Jenkins or GitHub Actions on a GPU runner)
compares the latest PyPI version with `SUPPORTED_VERSIONS`, and for a new one runs Claude Code
headless with this skill (`claude -p "/upgrade-connector <version> --device-pci <bdf>"`, an
explicit `--permission-mode`, an `--allowedTools` list and `--max-turns`). Then it opens the pull
request from the pushed branch with `gh pr create`. The same rules apply: one PR per version, a
dedicated test device, and a human merges.
