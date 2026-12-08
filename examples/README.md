# RaitBox examples — a guided tutorial series

Each file is a **self-contained Jupyter notebook** and a mini-tutorial: it opens
with *what you'll learn · key concepts · how it works · prerequisites* and ends
with a *recap & related notebooks*. They're ordered by **increasing complexity**
(and setup effort): work through them in order, or jump to a topic.

Every LLM-backed notebook uses **Amazon Bedrock** (`bedrock-runtime`) — no stubs,
no third-party model keys unless noted. Trivial API-only demos were merged into
`01-basics`; every remaining notebook has a genuine need for a sandbox.

New to the ideas here? Read [../docs/CONCEPTS.md](../docs/CONCEPTS.md) first — it
explains sandboxes, backends, the execution model, and the eval/RL concepts these
notebooks build on.

## Learning path

**Foundations** — AWS creds + region only
- `01-basics` — the whole sandbox API: run_code, files, commands, errors, async, backends

**Agents — LLMs driving sandboxes** — + Bedrock model access
- `02-agent-feedback-loop` — generate → run → feed errors back → retry
- `03-claude-code-interpreter` — a code-execution **tool** via Converse tool use
- `04-data-analysis-chart` — analyze data, download a generated chart

**Evaluation — scoring model code**
- `05-eval-harness` — hidden tests, one isolated sandbox per task
- `06-iterative-self-repair` — iterate against a real unit-test suite until green
- `07-pass-at-k` — pass@1 / pass@k with concurrent sandboxes

**Training data & environments — for RL/SFT**
- `08-verifiable-task-synthesis` — generate + sandbox-verify new coding tasks
- `09-reward-comparison` — SWE-RL similarity reward vs execution reward
- `10-parallel-eval-runner` — Harbor-style dataset × agent × parallel envs → report

**Frameworks & infrastructure** — extra setup (a key, or a MicroVM image)
- `11-langgraph-bedrock-code-interpreter` — LangChain/LangGraph agent (Responses API; needs a Bedrock API key)
- `12-background-and-snapshots` — background processes, `get_host`, pause/resume *(microvm)*
- `13-claude-code-cli-in-sandbox` — run the Claude Code **CLI** inside a MicroVM *(microvm)*
- `14-swebench-lite` — model diff → `git apply` → re-run suite *(microvm)*
- `15-swe-gym-env` — a Gym-style `reset`/`step` env, executable reward, trajectory JSONL *(microvm)*

**Beyond E2B — RaitBox extensions** (each showcases a distinct added capability)
- `16-full-stack-preview` — serve an agent-built web app via a signed preview link; `secrets` + volume *(microvm)*
- `17-lsp-guided-agent` — ground a coding agent with real `sbx.lsp` symbols before it edits *(microvm)*
- `18-computer-use-agent` — screenshot → model → mouse/keyboard loop with `sbx.computer_use` *(managed `agentcore-browser`, or microvm + desktop image)*
- `19-warm-pool-eval` — cut cold starts with `WarmPool`; read the win from OpenTelemetry spans
- `20-interactive-pdb-pty` — hold a live `pdb` session over `sbx.pty` *(microvm)*
- `21-custom-image-and-mcp` — declarative `Image` builder + registry, then expose sandboxes over MCP

**Platform features** — newer AgentCore / Lambda MicroVMs capabilities
- `22-native-pause-resume` — MicroVM suspend (memory + processes survive) vs Runtime session storage vs S3 *(microvm; runtime optional)*
- `23-runtime-v2-sandbox` — `deploy_runtime` (V2, session storage, x86_64), SigV4-signed session-endpoint previews, native pause *(agentcore-runtime)*
- `24-custom-code-interpreter` — custom interpreters: `SANDBOX` vs `PUBLIC` network, EFS mounts, CA certificates *(agentcore-ci)*

## Prerequisites at a glance
- **All:** AWS credentials on the standard chain. Every notebook sets
  `AWS_DEFAULT_REGION` to `us-west-2` if it isn't already set, so the SDK and
  boto3 always agree on the region.
- **Bedrock notebooks (02–11, 13–18):** model access for `RAITBOX_BEDROCK_MODEL`.
- **MicroVM notebooks (12–18, 20, 22):** an image ARN in `RAITBOX_MICROVM_IMAGE`.
  `21` builds one with everything the others need (desktop, LSP, NFS client);
  see `../docs/INTEGRATION.md`.
- **`18`** runs with no image on `RAITBOX_CU_BACKEND=agentcore-browser`.

### Environment variables

All notebook settings start with `RAITBOX_`, every IAM role variable ends in
`_ARN`, and each role variable names its service (`MICROVM`, `CI`, `RUNTIME`,
`BUILD`). Old names are still read for one release.

| Variable | Notebooks | Default | What it is |
|---|---|---|---|
| `AWS_DEFAULT_REGION` | all | `us-west-2` | Region for every AWS call |
| `RAITBOX_BACKEND` | 01 (and the SDK) | `agentcore-ci` | Default backend for `Sandbox()` |
| `RAITBOX_BEDROCK_MODEL` | 02–11, 13–18 | `us.anthropic.claude-opus-5-5` (`11`: `us.openai.gpt-6.2-sol`) | Bedrock model id |
| `OPENAI_API_KEY` | 11 | required | Bedrock API key for the OpenAI-compatible endpoint |
| `OPENAI_BASE_URL` | 11 | `https://bedrock-runtime.<region>.amazonaws.com/openai/v1` | Responses endpoint |
| `RAITBOX_PASS_AT_K` | 07 | `5` | Samples per task (old: `PASS_AT_K`) |
| `RAITBOX_MICROVM_IMAGE` | 12–18, 20, 22 | required | MicroVM image ARN |
| `RAITBOX_MICROVM_EXECUTION_ROLE_ARN` | 13, 14, 15 | required | Role the VM runs as, to call Bedrock (old: `RAITBOX_EXECUTION_ROLE`) |
| `RAITBOX_INTERNET_CONNECTOR` | 13, 14, 15 | managed `INTERNET_EGRESS` connector | Internet egress for the VM (old: `RAITBOX_EGRESS`) |
| `RAITBOX_VPC_CONNECTOR` | 16 | optional | VPC egress connector into the EFS file system's VPC |
| `RAITBOX_EFS_ARN` | 16, 24 | optional | EFS file system ARN (16's old `RAITBOX_EFS_ID` still works) |
| `RAITBOX_EFS_ACCESS_POINT` | 24 | optional | EFS access point ARN |
| `RAITBOX_SNAPSHOT_BUCKET` | 12 (and the SDK) | optional | S3 bucket for file-snapshot pause/resume |
| `RAITBOX_SWEGYM_BACKEND` | 15 | `microvm` | `microvm`, `agentcore-runtime` or `agentcore-ci` |
| `RAITBOX_SWEGYM_ACTION` | 15 | `patch` on microvm, else `overwrite` | How the agent's fix is applied |
| `RAITBOX_SWEGYM_EPISODES` | 15 | `2` | Episodes in the batch run (old: `SWE_GYM_EPISODES`) |
| `RAITBOX_CU_BACKEND` | 18 | `microvm` | `microvm` or `agentcore-browser` |
| `RAITBOX_BUILD_BUCKET` | 21 | optional | S3 bucket for the image build context |
| `RAITBOX_BUILD_ROLE_ARN` | 21 | optional | Image build role |
| `RAITBOX_RUNTIME_ARN` | 15, 22, 23 | optional | AgentCore runtime with session storage |
| `RAITBOX_RUNTIME_IMAGE` | 23 | optional | Container image URI to deploy a runtime |
| `RAITBOX_RUNTIME_ROLE_ARN` | 23 | optional | Runtime execution role (old: `RAITBOX_RUNTIME_ROLE`) |
| `RAITBOX_RUNTIME_ARCH` | 23 | `ARM64` | `ARM64` or `X86_64` |
| `RAITBOX_CI_SUBNETS` | 24 | optional | Comma-separated subnets for a VPC interpreter |
| `RAITBOX_CI_SECURITY_GROUPS` | 24 | optional | Comma-separated security groups for it |
| `RAITBOX_CI_EXECUTION_ROLE_ARN` | 24 | optional | Interpreter role that may mount EFS (old: `RAITBOX_CI_EXECUTION_ROLE`) |

`15` and `18` take their own backend switch because each supports only some
backends; `RAITBOX_BACKEND` doesn't change them. The SDK also reads
`RAITBOX_MAX_SESSIONS`, `RAITBOX_TRACING` and `RAITBOX_EVENT_BUS`
(`../docs/CONCEPTS.md`), and the integration tests use their own `RAITBOX_IT_*`
names (`../docs/INTEGRATION.md`).

Run with `pip install -e ..` (plus any in-cell `%pip install`), then open in Jupyter.
