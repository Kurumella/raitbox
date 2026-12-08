# Changelog

All notable changes to RaitBox are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/) and RaitBox adheres to
[Semantic Versioning](https://semver.org/).

## [0.1.0] - Unreleased

### Added (AgentCore and Lambda MicroVMs updates, 2026-12)
- **Native pause/resume.** On `microvm`, `pause()` calls `SuspendMicrovm`, so
  memory, processes and disk all survive. `Sandbox.resume(id)` and
  `Sandbox.connect(id)` call `ResumeMicrovm`. On `agentcore-runtime` with
  session storage (or a per-session S3 mount, or a capacity-provider volume),
  `pause()` stops the session and `resume(id)` reuses the same
  `runtimeSessionId`, so files under the persistent mount survive. Everything
  else, or `pause(bucket=...)`, still uses the S3 file snapshot. Exiting a
  `with` block no longer kills a natively paused sandbox.
- **`raitbox.tooling.deploy_runtime`** creates a sandbox runtime with platform
  V2, session storage, IAM auth and ARM64 or X86_64. Options: `allowed_ports`
  (session endpoints), an `s3BucketMount` (per-session `{runtimeSessionId}`
  prefix), EFS and S3 Files access points, a V2 committed memory baseline, a
  build warmup hook, lifecycle limits, and Instances (capacity provider,
  privileged mode, EBS volumes, up to 14-day sessions). It ships with
  `agent_server/Dockerfile.runtime` (AL2023 with snapshot-safe OpenSSL) and a
  stdlib `/ping` contract server.
- **Runtime session endpoints.** `get_host(port)` and `get_preview_link(port)`
  on `agentcore-runtime` return the session URL for the port.
  `PreviewLink.headers` and `PreviewLink.sign_request()` produce a fresh SigV4
  signature for each request.
- **Instances cleanup.** With `capacity_provider_id=`, `kill()` also deletes the
  capacity-provider session and its retained EBS volume.
- **Code Interpreter:** per-session `volume_mounts=` (EFS / S3 Files access
  points; `VolumeMount.access_point`), `certificates=` (Secrets Manager CA
  certificates), and `raitbox.tooling.code_interpreter.create_code_interpreter`
  for custom interpreters (network mode `SANDBOX` by default, or `PUBLIC`/`VPC`).
- **New `agentcore-browser` backend:** `computer_use.*` on a managed AgentCore
  Browser session through `InvokeBrowser`. `get_info()` exposes the CDP
  automation and live-view stream endpoints.
- **MicroVM images:** `template_version=` pins an image version.
  `build_image(image_arn=...)` builds a new version. Also adds `architecture=`,
  `minimum_memory_mib=` and `base_image_version=`, plus `list_image_versions`,
  `list_managed_images`, `list_managed_image_versions` and the
  `--list-managed` CLI flag.
- **`raitbox.tooling.network`**: `create_network_connector` creates a Lambda
  VPC egress connector for MicroVMs. It waits until the connector is ACTIVE and
  deletes it if it fails. Also adds `delete_network_connector` and
  `list_network_connectors`. Pass the connector as `egress_connectors=[arn]` to
  reach private VPC resources such as EFS.
- `build_image(os_capabilities=["ALL"])` (`--os-capability ALL`) grants the
  sandbox extra OS capabilities, such as the mount privilege EFS volumes need.
- **Docs:** V2 snapshot-safety rules for custom runtime images, an IAM example
  that scopes each session to its own S3 prefix with session context keys, and
  updated IAM for every feature.

- **Examples:** new `22-native-pause-resume`, `23-runtime-v2-sandbox` and
  `24-custom-code-interpreter`. `18-computer-use-agent` runs on
  `agentcore-browser` with no image to build (`RAITBOX_CU_BACKEND`). `01` and
  `12` are updated for the new backends and pause modes.

### Changed
- `pause()` on `microvm` no longer copies files to S3 unless you pass `bucket=`.
- `is_running()` on `microvm` is `False` while the VM is suspended.
- `list_images()` entries include `latest_version`.
- `volume_mounts=` is now accepted by `agentcore-ci` and `agentcore-browser`.
- A bare `pytest` works (`pythonpath = ["."]`); `python -m pytest` is no longer
  required.
- Example notebooks default to the newest Bedrock models: Claude Sonnet 4.5 →
  Claude Opus 5.5 (`us.anthropic.claude-opus-5-5`) everywhere, and `us.openai.gpt-6.2-sol` in `11`
  (the old `us.openai.gpt-oss-120b` id is rejected by the Responses endpoint).
  All read `RAITBOX_BEDROCK_MODEL` (some read `ANTHROPIC_BEDROCK_MODEL`, which
  the README never documented). `temperature` is gone from every call: Claude
  5.x and GPT-6.x on Bedrock reject it.
- Notebook variables are consistent: all start with `RAITBOX_` and role variables
  end in `_ARN`. Renamed: `PASS_AT_K` → `RAITBOX_PASS_AT_K`,
  `SWE_GYM_EPISODES` → `RAITBOX_SWEGYM_EPISODES`, `RAITBOX_EXECUTION_ROLE` →
  `RAITBOX_MICROVM_EXECUTION_ROLE_ARN`, `RAITBOX_RUNTIME_ROLE` →
  `RAITBOX_RUNTIME_ROLE_ARN`, `RAITBOX_CI_EXECUTION_ROLE` →
  `RAITBOX_CI_EXECUTION_ROLE_ARN`, `RAITBOX_EGRESS` →
  `RAITBOX_INTERNET_CONNECTOR`, and `16` takes `RAITBOX_EFS_ARN` like `24`
  (was `RAITBOX_EFS_ID`). The old names are still read for one release. Every
  notebook now defaults `AWS_DEFAULT_REGION` to `us-west-2` the same way;
  `01`, `12`, `19`, `20` and `22` used to leave it unset. `examples/README.md`
  has the full variable table.
- `11` uses LangChain v1 `create_agent` (LangGraph's `create_react_agent` is
  deprecated) and prints the answer text, not the raw content blocks.
- `06` grades with stdlib `unittest`: the managed Code Interpreter no longer
  ships `pytest`, so every attempt used to fail.

### Fixed
- `raitbox[mcp]` works with mcp 2.x (`MCPServer`), falling back to `FastMCP`
  on 1.x. Before, `build_server()` and `python -m raitbox.mcp` failed on any
  fresh install.
- A configured `RAITBOX_SNAPSHOT_BUCKET` no longer overrides a native pause.
  The S3 snapshot only covers the working directory, so on `agentcore-runtime`
  it dropped the session-storage files a native pause keeps.
- `microvm` EFS volumes work. The agent server used to mount inside the `/run`
  hook, whose service-side timeout (a few seconds) killed the VM ("Run lifecycle
  hook timed out") before any NFS mount could finish. Mounts now run in the
  background, and `Sandbox.create` waits for them on `/health`. Verified live:
  a file written in one sandbox is read in the next.
- A MicroVM that dies while starting now raises with the service's
  `stateReason`, not just "entered TERMINATED".
- `microvm` volume mounts fail fast. The agent server used to swallow mount
  errors, so a sandbox came back with `/data` as a plain local directory. Now
  it reports each mount on `/health`, and `Sandbox.create` terminates the VM
  and raises with the cause. The mount address also falls back to the client's
  region when `region_name` isn't given (it used to be `fs-….efs..amazonaws.com`).
- `agentcore-ci` rejects `volume_mounts` on the default interpreter, and
  `create_code_interpreter` rejects them outside `network_mode="VPC"`. The
  service only mounts in VPC mode.
- `files.write`/`files.read` on `agentcore-ci` work on absolute paths outside
  the workspace, such as a volume mount (`/mnt/data/...`). The native file
  tools reject them as path traversal, so RaitBox falls back to the interpreter.
- `create_code_interpreter` deletes an interpreter that ends in a failed state
  instead of leaving it in the account.
- `computer_use.start()` on `microvm` waits for the X display socket instead of
  sleeping 1 s, so the first `display.get_info()` no longer reports 0×0.
- `16` mounts a real EFS volume through a VPC connector
  (`RAITBOX_VPC_CONNECTOR`) and proves that a second sandbox sees the saved file.
  `18` checks that the task happened: a file the typed command wrote on
  `microvm`, the tab title on `agentcore-browser`. It also waits for the
  terminal window instead of sleeping. `21` adds a new version when the image
  already exists (re-running used to fail on the name), boots the image and
  checks every tool, and does a real MCP stdio round trip.
- `16` no longer prints the live `X-aws-proxy-auth` token, and `24`'s mount
  section uses a VPC-mode interpreter with an execution role
  (`RAITBOX_CI_EXECUTION_ROLE_ARN`) and always cleans up.

### Added
- E2B-compatible `Sandbox` and `AsyncSandbox` with `files`, `commands`, `pty`,
  `run_code`, context managers, and the E2B model/exception classes.
- Three pluggable backends: `agentcore-ci` (Bedrock AgentCore Code Interpreter,
  default), `agentcore-runtime` (Bedrock AgentCore Runtime), and `microvm`
  (AWS Lambda MicroVMs).
- Background commands with a real `CommandHandle` (stream/`wait`/`kill`/stdin),
  backed by an in-VM process registry for the `microvm` backend.
- `files.watch_dir` (generic polling `WatchHandle`), `write` overload, and the
  full E2B filesystem surface.
- Static-or-instance `kill`/`set_timeout`/`is_running`/`get_info`, and
  `Sandbox.list()`.
- `pause()`/`resume()` via S3 file snapshots.
- Interactive async shell (`open_shell`) for the `agentcore-runtime` backend.
- In-VM FastAPI agent server + `raitbox.tooling.build_image` to build a MicroVM
  image.
- Cost guardrails: atexit session reclamation and `RAITBOX_MAX_SESSIONS`.
- `run_code(envs=...)` honored on all backends.
- `agentcore-ci`: `files.rename`/`make_dir` (via the session shell), `Sandbox.list()`
  (Code Interpreter sessions), and secret/env injection into `commands.run`.

### Added — extensions beyond the E2B surface (additive)
- Preview links (`get_preview_link`) and web terminals (`get_terminal_link`) — microvm.
- Volumes (`create_volume` / `list_volumes` / `volume_mounts=`, EFS) — microvm.
- Secret injection (`secrets={...}` resolving Secrets Manager / SSM / literals).
- Language servers (`sbx.lsp`), interactive sync PTY (`sbx.pty`), and computer use
  (`sbx.computer_use`) — microvm.
- Warm pools (`WarmPool`), a declarative image builder (`tooling.image.Image`) +
  snapshot registry (`list_images`/`delete_image`), and an MCP server
  (`python -m raitbox.mcp`).
- OpenTelemetry tracing (`observability.configure`), EventBridge webhooks
  (`events.configure`), CloudTrail audit (`audit.lookup_events`), and
  deny-by-default network limits (`internet_access=`).
- `--egress-connector` flag on the image-build CLI.

### Notes
- API shapes validated against the live botocore service models, and all backends
  plus the extensions were exercised end-to-end against a live AWS account.
- The 2026-12 features were exercised live in us-east-1: the Code Interpreter,
  Browser, MicroVM (including suspend/resume) and Runtime V2 (x86_64, session
  storage pause/resume, signed session-endpoint previews with anonymous requests
  denied) integration suites, plus notebooks 18 (browser), 22, 23 and 24.
- Pre-release: APIs may change before 1.0.
