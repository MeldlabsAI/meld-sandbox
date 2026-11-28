# Security policy

## Reporting a vulnerability

Do not open a public issue for a suspected sandbox escape, authentication bypass, cross-tenant data exposure, or secret disclosure.

Report vulnerabilities privately through GitHub Security Advisories for this repository. Include the affected commit, deployment mode, reproduction steps, impact, and any proposed mitigation. Meld Labs will acknowledge a complete report as soon as practical and coordinate disclosure after a fix is available.

## Supported versions

Meld Sandbox is currently pre-1.0. Security fixes are applied to the latest `main` revision. Tagged release support windows will be published before the first stable release.

## Deployment scope

The Firecracker backend is the security boundary for untrusted workloads. The namespace development backend shares the host kernel and is not supported for hostile code. Operators must keep runner APIs private, rotate default credentials, and follow `docs/rust-firecracker.md`.
