<p align="center">
  <a href="https://meldlabs.ai/">
    <img src="assets/meldlabs-icon.svg" alt="Meld Labs" width="112" />
  </a>
</p>

<h1 align="center">Meld Sandbox</h1>

<p align="center">
  <strong>Source-available cloud computer and execution infrastructure purpose-built for Personal Agents.</strong>
</p>

<p align="center">
  <a href="https://meldlabs.ai/"><strong>Meld Labs</strong></a> ·
  <a href="docs/api.md">REST API</a> ·
  <a href="docs/rust-firecracker.md">Firecracker Guide</a> ·
  <a href="examples/README.md">Examples</a> ·
  <a href="LICENSE">BSL 1.1 License</a>
</p>

---

Meld Sandbox is a source-available control and execution plane designed specifically for **Personal Agents**—giving every agent its own persistent cloud computer, live graphical desktop with human-in-the-loop takeover, and on-demand workstation for code execution, browser automation, and parallel rollouts.

> [!IMPORTANT]
> The **Rust + Firecracker backend** provides dedicated-kernel MicroVM isolation for untrusted code and production workloads. The **Python namespace backend** shares the host kernel and is intended only for local development and trusted workflows.

## Core Features

- **Persistent Personal Cloud Computer** — Long-lived workspaces that preserve files, installed tools, and browser profiles across pause/resume, stop/start, and idle sleep/wake cycles.
- **Fast MicroVM Startup** — Instant allocation from warm pools and template memory snapshots over copy-on-write root disks.
- **Live Desktop & Previews** — Shareable HTTP preview links, interactive WebSocket terminals, and VNC/noVNC desktop streaming with seamless human takeover.
- **Snapshots & Parallel Forks** — Cold filesystem snapshots, full memory hot-snapshots, and instant filesystem branching (`fork`) for parallel agent exploration.
- **Custom Images, Volumes & Secrets** — Build versioned images from OCI registries or Dockerfiles, attach persistent volumes, and mount encrypted secrets as in-memory files.
- **Network Isolation & Egress Control** — Per-sandbox network namespaces with DNS domain, CIDR, and port allowlists, or complete network air-gapping.

## Architecture

```mermaid
flowchart LR
    Client["Personal Agent · SDK · CLI · MCP"]

    subgraph Control["Control Plane"]
        API["Control Plane API<br/>Scheduling · Reconciler · Preview Proxy"]
        DB[("Metadata Store")]
        API --- DB
    end

    subgraph Node["Execution Node"]
        Runner["Rust Runner<br/>cgroups · Network · Snapshots · Pools"]
        VM["Firecracker MicroVM<br/>init · toolbox · agent workload"]
        Runner <-->|"Firecracker API + vsock"| VM
    end

    Client -->|"HTTP / WebSocket"| API
    API <-->|"Runner API + heartbeats"| Runner
```

1. **Control Plane** — Authenticates requests, tracks desired vs. observed state, schedules workloads onto runners, and proxies streaming toolbox and preview traffic.
2. **Runner** — Node-local agent that manages MicroVM lifecycles, cgroups, network namespaces, copy-on-write disks, image builds, snapshots, and warm pools.
3. **Guest** — Minimal static init and toolbox daemon inside each sandbox serving command execution, file I/O, PTY sessions, and port forwarding.

## Quick Start

### Local Development (Linux Namespaces, No KVM)

```bash
git clone https://github.com/MeldlabsAI/meld-sandbox.git
cd meld-sandbox
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
sudo -E make dev
```

Verify the control plane is up:

```bash
curl http://127.0.0.1:3000/health
```

### Production Isolation (Firecracker MicroVMs, Requires KVM)

Requires a Linux x86_64 host with `/dev/kvm`, `/dev/net/tun`, cgroup v2, Docker Compose, and Rust (`cargo`):

```bash
git clone https://github.com/MeldlabsAI/meld-sandbox.git
cd meld-sandbox
make firecracker-assets
make firecracker-up
```

The API listens on `http://127.0.0.1:3000` (OpenAPI docs at `/docs`). See the [Firecracker guide](docs/rust-firecracker.md) and [Configuration reference](docs/configuration.md) for host setup and custom port options.

## SDKs & CLI

### Python SDK

```python
from meldsandbox.sdk import Client

client = Client("http://127.0.0.1:3000", api_key="dev-key")

env = client.create(name="agent-workspace", cpu=1, memory=1, disk=2)
print(env.run_code("print('Hello from Meld Sandbox!')")["stdout"])

env.start_command("python3 -m http.server 8080")
print(env.create_preview(8080, expires_in=3600)["url"])

env.delete()
```

`AsyncClient` exposes the same interface for `asyncio`. Installing the package also provides the `meld-sandbox` command-line tool; see the [CLI reference](docs/cli.md) and [SDK & lifecycle recipes](docs/lifecycle.md).

### TypeScript SDK

Zero-dependency ESM client for Node.js 18+ in [`sdk/typescript`](sdk/typescript):

```ts
import { MeldSandbox } from "@meldlabs/sandbox";

const client = new MeldSandbox({ baseUrl: "http://127.0.0.1:3000", apiKey: "dev-key" });
const env = await client.create({ name: "ts-agent", cpu: 1, memory: 0.5, disk: 2 });
console.log((await env.runCode("console.log(2 + 2)", "javascript")).stdout);
await env.delete();
```

## MCP Server

`meld-sandbox-mcp` (`pip install -e ".[mcp]"`) exposes sandbox creation, code execution, file I/O, snapshots, forks, and preview links to MCP-compatible agents (Claude Desktop, Claude Code, Cursor):

```json
{
  "mcpServers": {
    "meld-sandbox": {
      "command": "meld-sandbox-mcp",
      "env": {
        "MELD_SANDBOX_URL": "http://127.0.0.1:3000",
        "MELD_SANDBOX_API_KEY": "dev-key"
      }
    }
  }
}
```

## Examples

- [Persistent Personal Agent Cloud Desktop](examples/personal_agent)
- [Personal Agent Cloud Workstations: 3D, CAD, EDA & GPU](examples/workstation)
- [SWE-Bench Coding Agent](examples/coding_agent)
- [CSV Data Analysis Code Interpreter](examples/data_analysis)
- [Parallel Rollout Evaluation](examples/evaluation)

## Documentation

- [REST API Reference](docs/api.md)
- [Firecracker & Rust Execution Guide](docs/rust-firecracker.md)
- [Sandbox Lifecycle & SDK Recipes](docs/lifecycle.md)
- [Configuration Reference](docs/configuration.md)
- [CLI Guide](docs/cli.md)
- [Internal Runner Protocol](docs/runner-api.md)
- [Contributing & Running Tests](CONTRIBUTING.md)

## License

Meld Sandbox is licensed under the [Business Source License 1.1](LICENSE). You can use it in production for free, including inside commercial products; the one thing you can't do without a commercial license is offer it to others as a hosted sandbox or agent-computer service that competes with Meld Labs. Each version converts to the [Apache License 2.0](LICENSE-APACHE) four years after it is published.

The SDKs — [`sdk/typescript/`](sdk/typescript) and [`meldsandbox/sdk.py`](meldsandbox/sdk.py) — are licensed under the [Apache License 2.0](LICENSE-APACHE), so you can embed them in any application.

See the [Licensing FAQ](FAQ.md) for details. For commercial licensing, contact [license@meldlabs.ai](mailto:license@meldlabs.ai). Contributions require agreeing to the [Contributor License Agreement](CLA.md).
