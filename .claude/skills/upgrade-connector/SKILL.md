---
name: upgrade-connector
description: Support a new vLLM release in the certus-shmq KV offload connector by running the connector-upgrader agent.
argument-hint: "<vllm-version> [--device-pci <bdf>]"
---

Run the `connector-upgrader` agent (`.claude/agents/connector-upgrader.md`) with these
arguments: $ARGUMENTS

That agent is the single definition of this workflow: its inputs, pre-flight checks, steps,
rules and deliverables. Do not restate or extend them here; change the agent instead.
