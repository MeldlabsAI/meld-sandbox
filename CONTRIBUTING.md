# Contributing to Meld Sandbox

Thank you for contributing. Discuss substantial API, isolation, storage, or networking changes in an issue before implementation.

## Contributor License Agreement

Before we can merge your first pull request, you need to agree to the [Contributor License Agreement](CLA.md). To agree, add this comment to your pull request:

> I have read the Meld Sandbox CLA and I agree to its terms.

You only need to do this once. The CLA lets Meld Labs keep offering Meld Sandbox under the [Business Source License 1.1](LICENSE), relicense each version to Apache 2.0 on its Change Date, and offer commercial licenses. You keep the copyright to your contribution.

## Development & Testing

Run the unit and API test suite (uses an in-memory fake runner over local sockets—no root or KVM required):

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[test,mcp]"

make check          # Syntax and bytecode verification across Python modules
make test           # Run pytest suite (API, SDK, reconciler, examples, workbench, workstation)
```

Run the TypeScript SDK test suite:

```bash
make ts-sdk
```

Check and test the Rust Firecracker workspace:

```bash
cargo fmt --manifest-path rust/Cargo.toml --all -- --check
cargo clippy --manifest-path rust/Cargo.toml --workspace --all-targets -- -D warnings
cargo test --manifest-path rust/Cargo.toml --workspace
```

Run end-to-end tests against the Linux namespace backend (requires root):

```bash
sudo -E make e2e
```

## Guidelines

- Rust changes must pass `cargo fmt`, `cargo clippy -D warnings`, and workspace tests. Firecracker changes must also be exercised on a KVM-capable Linux host and include cleanup/failure-path validation.
- Performance changes should include results from `scripts/benchmark-agent-workloads.py` with host, kernel, image, and Firecracker versions.
- Security-sensitive behavior must default to deny and document its trust boundary.
- Use focused commits and do not commit credentials, runtime images, benchmark host data, or generated build artifacts.
