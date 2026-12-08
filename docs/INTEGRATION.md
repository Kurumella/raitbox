# Live integration testing & AWS setup

The unit suite (`pytest`) runs with in-memory fakes and needs no AWS. The
**integration** suite (`tests/integration/`, marker `integration`) exercises the
real services and **bills short live sessions**. It is skipped by default and
also skips per-module when the env vars a backend needs are absent.

```bash
# everything you have set up for; unconfigured backends skip themselves
AWS_PROFILE=raitbox-dev AWS_DEFAULT_REGION=us-west-2 pytest -m integration -v
```

Prereqs shared by all backends: AWS credentials on the standard chain, a region
where the target service is enabled, and boto3 ≥ 1.43.

---

## 1. `agentcore-ci` — Bedrock AgentCore Code Interpreter (lowest setup)

Only needs credentials + region.

IAM:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "bedrock-agentcore:StartCodeInterpreterSession",
      "bedrock-agentcore:InvokeCodeInterpreter",
      "bedrock-agentcore:StopCodeInterpreterSession"
    ],
    "Resource": "*"
  }]
}
```

Run:

```bash
AWS_DEFAULT_REGION=us-west-2 pytest -m integration \
    tests/integration/test_agentcore_ci_live.py -v
```

### Custom interpreters, file system mounts, CA certificates

The default `aws.codeinterpreter.v1` has fixed settings. For network control, an
execution role, or storage on every session, create a custom interpreter and
pass its id as `template=`:

```python
from raitbox import Sandbox, VolumeMount
from raitbox.tooling.code_interpreter import create_code_interpreter

# Mounts need network_mode="VPC": the service rejects them on SANDBOX / PUBLIC.
ci_id = create_code_interpreter(
    name="raitbox_ci", network_mode="VPC",
    subnets=["subnet-..."], security_groups=["sg-..."],  # SGs allowed by the EFS mount targets
    execution_role_arn="arn:aws:iam::ACCT:role/ci-efs",  # may mount the file system
)
sbx = Sandbox.create(
    template=ci_id,
    volume_mounts=[VolumeMount(
        "arn:aws:elasticfilesystem:REGION:ACCT:file-system/fs-...",   # file system ARN
        "/mnt/data",
        kind="efs",                                                     # or "s3files"
        access_point="arn:aws:elasticfilesystem:REGION:ACCT:access-point/fsap-...",
    )],
    certificates=["arn:aws:secretsmanager:REGION:ACCT:secret:corp-ca"],  # private CAs
)
```

`network_mode="SANDBOX"` (no network) is the default because these sessions run
model-written code. File system mounts are the exception: the service accepts
`filesystemConfigurations` only on a `VPC`-mode interpreter, and its security
groups must be allowed (TCP 2049) by the file system's mount targets. The
interpreter also needs an `execution_role_arn` (trusted by
`bedrock-agentcore.amazonaws.com`) with `elasticfilesystem:ClientMount`,
`ClientWrite` and `DescribeMountTargets` plus the EC2 network-interface
permissions; without it the session fails with "EFS mount failed: resource not
found". `files.read`/`files.write` on a mount path work: the native file tools
only accept workspace paths, so RaitBox routes other absolute paths through the
interpreter. Extra caller IAM: `bedrock-agentcore:CreateCodeInterpreter`,
`GetCodeInterpreter`, `DeleteCodeInterpreter`, plus `iam:PassRole` for
`execution_role_arn`. Mounted file systems and certificate secrets must allow
access from the interpreter (see the AgentCore Code Interpreter docs).

---

## 2. `agentcore-runtime` — Bedrock AgentCore Runtime

Needs a deployed runtime. `raitbox.tooling.deploy_runtime` creates one with
sandbox defaults: **platform V2** (snapshot-based starts, images up to 10 GB),
**session storage** at `/mnt/workspace` (so `pause()`/`resume()` keep files),
ARM64 (or `architecture="X86_64"`) and IAM (SigV4) inbound auth.

```bash
# 1. Build + push the sandbox image (snapshot-safe OpenSSL, /ping contract server)
python -m raitbox.tooling.deploy_runtime context ./runtime-image
docker buildx build --platform linux/arm64 -t ACCT.dkr.ecr.REGION.amazonaws.com/raitbox-runtime:latest \
    --push ./runtime-image

# 2. Create the runtime (prints its ARN = template=)
python -m raitbox.tooling.deploy_runtime deploy --name raitbox_sbx \
    --container-uri ACCT.dkr.ecr.REGION.amazonaws.com/raitbox-runtime:latest \
    --role-arn arn:aws:iam::ACCT:role/raitbox-runtime-exec --region us-west-2 \
    --allowed-port 8080          # optional: session endpoints for get_host/preview links
```

From Python, `deploy_runtime(...)` also takes `s3_bucket=` (a Mountpoint-for-S3
mount, per-session with the default `raitbox/{runtimeSessionId}/` prefix),
`volume_mounts=` (EFS / S3 Files access points), `minimum_memory_mib=` (a
committed V2 baseline with 4x burst), `warmup_path=` (a build warmup hook),
`idle_timeout=`/`max_lifetime=`, and Instances options (below).

**Caller IAM** (sandbox use):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "bedrock-agentcore:InvokeAgentRuntimeCommand",
      "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
      "bedrock-agentcore:InvokeAgentRuntimeProxy",
      "bedrock-agentcore:StopRuntimeSession",
      "bedrock-agentcore:GetAgentRuntime"
    ],
    "Resource": [
      "arn:aws:bedrock-agentcore:REGION:ACCT:runtime/RUNTIME_ID",
      "arn:aws:bedrock-agentcore:REGION:ACCT:runtime/RUNTIME_ID/runtime-endpoint/DEFAULT"
    ]
  }]
}
```

- `InvokeAgentRuntimeProxy` is only needed for session endpoints
  (`get_preview_link`). Every request to a session endpoint is SigV4-signed, and
  the URL alone grants nothing.
- `GetAgentRuntime` lets RaitBox detect session storage for native pause.
  Without it, pause falls back to the S3 snapshot. You can also pass
  `persistent_paths=["/mnt/workspace"]` to `Sandbox.create`.
- Deploying also needs `bedrock-agentcore:CreateAgentRuntime` and
  `iam:PassRole` on the execution role.

**Execution role: scope each session to its own S3 prefix.** On V2, session
credentials carry the `aws:AgentCoreRuntimeSourceSid` (session id) and
`aws:AgentCoreRuntimeSourceArn` context keys. Sandbox code that calls AWS (from
a new `boto3.Session()` inside the command, not one created at image build time)
can then be confined to its own data:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
      "Resource": "arn:aws:s3:::YOUR_BUCKET/raitbox/${aws:AgentCoreRuntimeSourceSid}/*" },
    { "Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::YOUR_BUCKET",
      "Condition": { "StringLike": { "s3:prefix": "raitbox/${aws:AgentCoreRuntimeSourceSid}/*" } } }
  ]
}
```

**V2 snapshot rules for custom images.** Every session restores one snapshot,
so anything a process creates *before* the snapshot is shared by all sessions.
RaitBox commands run in fresh processes, so they are unaffected. If you add
long-running services to the image, follow these rules:

- keep the snapshot-safe OpenSSL swap
  (`dnf swap -y openssl-libs openssl-snapsafe-libs`);
- don't start processes with their own random state (browsers, kernels) before
  `/ping` passes;
- create AWS clients, IDs and timestamps per request;
- pass `/ping` within 120 s.

**Instances (capacity providers).** These are EC2 hosts in your account.
Sessions can last up to 14 days, and you get GPUs (G7), nested KVM and an
opt-in privileged mode: `deploy_runtime(capacity_provider_arn=...,
privileged=True, capacity_provider_volumes={"work": "/mnt/work"},
max_lifetime=...)`. Instances run on platform V1 and have no session endpoints,
session storage or S3 bucket mounts. Their EBS volumes are kept after a session
stops, so create sandboxes with `capacity_provider_id=` so that `kill()` also
calls `DeleteCapacityProviderSession` (needs
`bedrock-agentcore:DeleteCapacityProviderSession`). `pause()` keeps the volume.

Env + run (interactive-shell test also needs `pip install 'raitbox[runtime]'`):

```bash
export RAITBOX_IT_RUNTIME_ARN=arn:aws:bedrock-agentcore:us-west-2:ACCT:runtime/NAME
AWS_DEFAULT_REGION=us-west-2 pytest -m integration \
    tests/integration/test_agentcore_runtime_live.py -v
```

---

## 3. `microvm` — AWS Lambda MicroVMs

Two roles and one prebuilt image are needed.

**Build role** (assumed by `lambda.amazonaws.com`; used during image build):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow", "Action": ["s3:GetObject"], "Resource": "arn:aws:s3:::YOUR_BUILD_BUCKET/*" },
    { "Effect": "Allow",
      "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
      "Resource": "*" }
  ]
}
```

**Execution role** (runtime; optional but recommended) — CloudWatch Logs plus
any AWS access your sandbox workloads need.

**Caller** policy (build + run):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow", "Action": [
        "lambda:CreateMicrovmImage", "lambda:GetMicrovmImage",
        "lambda:RunMicrovm", "lambda:GetMicrovm", "lambda:ListMicrovms",
        "lambda:CreateMicrovmAuthToken", "lambda:TerminateMicrovm",
        "lambda:SuspendMicrovm", "lambda:ResumeMicrovm",
        "lambda:UpdateMicrovmImage", "lambda:ListMicrovmImageVersions",
        "lambda:ListManagedMicrovmImages", "lambda:ListManagedMicrovmImageVersions"
      ], "Resource": "*" },
    { "Effect": "Allow", "Action": ["iam:PassRole"],
      "Resource": ["arn:aws:iam::ACCT:role/raitbox-build-role",
                   "arn:aws:iam::ACCT:role/raitbox-exec"] },
    { "Effect": "Allow", "Action": ["s3:PutObject"],
      "Resource": "arn:aws:s3:::YOUR_BUILD_BUCKET/*" }
  ]
}
```

Build the image (bakes in the RaitBox agent server), then run the tests:

```bash
pip install -e '.[server]'
IMAGE_ARN=$(python -m raitbox.tooling.build_image \
    --name raitbox-sandbox \
    --code-bucket YOUR_BUILD_BUCKET \
    --build-role-arn arn:aws:iam::ACCT:role/raitbox-build-role \
    --region us-east-1)
    # add --egress-connector arn:aws:lambda:us-east-1:aws:network-connector:aws-network-connector:INTERNET_EGRESS
    # if your image's build steps fetch from the internet (dnf/pip/EPEL); repeatable

export RAITBOX_IT_MICROVM_IMAGE="$IMAGE_ARN"
export RAITBOX_IT_EXECUTION_ROLE=arn:aws:iam::ACCT:role/raitbox-exec   # optional
export RAITBOX_IT_EGRESS=arn:aws:lambda:us-east-1:aws:network-connector:aws-network-connector:INTERNET_EGRESS  # optional
AWS_DEFAULT_REGION=us-east-1 pytest -m integration \
    tests/integration/test_microvm_live.py -v
```

Images, versions and VM shape:

- `python -m raitbox.tooling.build_image --list-managed` lists the AWS-managed base
  images, their versions, and which CPU architectures each supports.
- `--architecture X86_64` / `--minimum-memory-mib N` set the VM shape.
- `--image-arn ARN` rebuilds an existing image as a **new version**. Sandboxes
  use the latest active version unless they pin one with
  `Sandbox.create(..., template_version="N")`. `list_image_versions(ARN)` shows
  them.

EFS volumes (`volume_mounts=[VolumeMount(fs_id, "/data")]`) are NFS-mounted
from inside the VM, which takes three things:

1. **The NFS client in the image** — `Image().dnf_install("nfs-utils")`.
2. **Mount privilege** — build with `os_capabilities=["ALL"]`
   (`--os-capability ALL` on the CLI).
3. **A route into the file system's VPC** — a VPC egress network connector,
   attached with `egress_connectors=[connector_arn]`:

```python
from raitbox import Sandbox, VolumeMount
from raitbox.tooling.network import create_network_connector

connector = create_network_connector(          # waits until ACTIVE (up to ~10 min)
    name="raitbox-vpc",
    subnets=["subnet-..."],                     # in the file system's VPC
    security_groups=["sg-..."],                 # allowed by the mount targets on TCP 2049
    operator_role_arn="arn:aws:iam::ACCT:role/lambda-network-operator",
)
sbx = Sandbox.create(backend="microvm", template=IMAGE_ARN,
                     egress_connectors=[connector],
                     volume_mounts=[VolumeMount("fs-...", "/data")])
```

The operator role is trusted by `lambda.amazonaws.com` and needs
`ec2:CreateNetworkInterface`, `ec2:DeleteNetworkInterface` and the related
`ec2:Describe*` calls; the caller also needs `iam:PassRole` on it. Not every
Availability Zone supports MicroVM connectors (in us-east-1, `use1-az3` and
`use1-az5` were rejected), and the service says which one it rejects. Mounts run
in the background after the VM boots: `Sandbox.create` waits for them, and if
one fails it terminates the VM and raises with the cause. A connector stays in
the account until `delete_network_connector(arn)`.

Pause/resume: `sbx.pause()` calls `SuspendMicrovm` (memory and disk preserved).
`Sandbox.resume(id, backend="microvm")` or `Sandbox.connect(id)` calls
`ResumeMicrovm`. A suspended VM terminates after `suspendedDurationSeconds`
(RaitBox default 3600; set `idle_policy=` to keep it longer).

Notes:
- The `lambda-microvms` client requires boto3 ≥ 1.43; the Lambda/runtime-bundled
  boto3 does not include it.
- MicroVMs are a newer service — confirm availability in your region and that
  the feature is enabled for your account.
- Sessions bill until stopped. Tests kill their sandboxes in `finally`, and the
  process-exit guard stops any leak (cap with `RAITBOX_MAX_SESSIONS`).

### Running the example notebooks (`examples/12–18, 20`)

- Point the notebooks at your built image via **`RAITBOX_MICROVM_IMAGE`** (the
  `RAITBOX_IT_*` variables above are only for the integration test suite):
  ```bash
  export RAITBOX_MICROVM_IMAGE="$IMAGE_ARN"
  ```
- **No ingress connector needed for previews.** `get_preview_link(port)` and
  `get_host(port)` reach a port in the VM over the managed endpoint using a
  short-lived, port-scoped auth token — you do not attach an ingress connector.
- **Computer use (`18-computer-use-agent`) needs a desktop stack in the image.**
  The AWS-managed base is **aarch64**, so build a custom image (see
  `examples/21-custom-image-and-mcp`) that adds: `xorg-x11-server-Xvfb` + `xterm`
  + `xorg-x11-fonts-misc` + `ImageMagick` (all from the base repos — `ImageMagick`'s `import` is the
  screenshot tool), plus `xdotool` from **EPEL 9 (aarch64)** via a repo file
  pinned to `.../9/Everything/aarch64/`. `scrot` isn't packaged for aarch64; the
  agent server uses `import` when `scrot` is absent. The notebook preflights the
  tools and skips its live loop only if they're missing.
- Declarative `Image()` layers may set their own `WORKDIR`/`ENV` freely — the
  agent server is resolved via `PYTHONPATH`, so custom layers don't break startup.

---

## 4. `agentcore-browser` — Bedrock AgentCore Browser

A managed, isolated Chromium session driven through `sbx.computer_use`
(`InvokeBrowser`: mouse, keyboard, screenshots, including dialogs CDP can't
reach). There is no image to build, and no shell or filesystem.

```python
sbx = Sandbox.create(backend="agentcore-browser", viewport=(1280, 800))
sbx.computer_use.mouse.click(640, 400)
png = sbx.computer_use.screenshot.take()
sbx.get_info().metadata["automation_stream_endpoint"]  # CDP for Playwright (SigV4)
```

IAM: `bedrock-agentcore:StartBrowserSession`, `InvokeBrowser`,
`StopBrowserSession`, `ListBrowserSessions` (attaching Playwright to the
automation stream needs the stream permission listed in the AgentCore Browser docs). Optional: `volume_mounts=`,
`certificates=`, `profile_identifier=` (a saved browser profile).

---

## Cost & safety

Every integration test creates a short-lived session and tears it down. Prefer a
dedicated dev account/region. Set `RAITBOX_MAX_SESSIONS` to cap concurrency.
