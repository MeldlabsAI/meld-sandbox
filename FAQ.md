# Licensing FAQ

Meld Sandbox is licensed under the [Business Source License 1.1](LICENSE) (BSL). The SDKs are licensed under the [Apache License 2.0](LICENSE-APACHE). This page explains what that means in practice. If anything here conflicts with the license texts, the license texts win.

## Which parts use which license?

| Part | License |
|---|---|
| Everything in this repository, unless listed below | BSL 1.1 |
| TypeScript SDK: [`sdk/typescript/`](sdk/typescript) | Apache 2.0 |
| Python SDK module: [`meldsandbox/sdk.py`](meldsandbox/sdk.py) | Apache 2.0 |

## Can I use Meld Sandbox for free?

Yes, in almost every case. You can:

- Use it for development, testing, research, and learning.
- Run it in production, including inside commercial products and services.
- Modify it, fork it, and redistribute it, as long as the BSL travels with it.

## What isn't allowed without a commercial license?

You can't offer Meld Sandbox, or a substantial part of its functionality, to third parties as a hosted, managed, or embedded sandbox, code-execution, or agent cloud-computer service that competes with Meld Labs' products.

Some examples:

| Use | Allowed for free? |
|---|---|
| Your company runs Meld Sandbox so its own AI product can execute code | Yes |
| You build a coding-agent app and sell it; the app runs tasks on Meld Sandbox | Yes |
| A consultancy deploys Meld Sandbox on a client's own infrastructure | Yes |
| You sell "sandboxes for AI agents" as a cloud service, powered by Meld Sandbox | No, needs a commercial license |
| You rebrand Meld Sandbox and sell it as a managed agent cloud-computer platform | No, needs a commercial license |

If you aren't sure where your use falls, email [license@meldlabs.ai](mailto:license@meldlabs.ai) and we'll tell you.

## Does Meld Sandbox ever become open source?

Yes. Each version converts to the Apache License 2.0 four years after it is first published. After that date, that version has no BSL restrictions at all. Newer versions get their own four-year date.

## Can I use the SDKs in my own application?

Yes. The SDKs are Apache 2.0, so you can embed them in open-source or proprietary code, commercial or not, with no extra conditions beyond the Apache license itself.

## Who is Meld Labs?

Meld Labs is the independent lab that builds Meld Sandbox. It is reachable through the [MeldlabsAI GitHub organization](https://github.com/MeldlabsAI) and [meldlabs.ai](https://meldlabs.ai/). Meld Labs is not yet incorporated; its rights in Meld Sandbox will pass to its successor legal entity once one is formed, and existing licenses stay in effect.

## Earlier versions were released under GPL-3.0. What happens to those?

An early release of Meld Sandbox was briefly published under GPL-3.0. That release has been withdrawn and replaced by this repository, which is the only supported version. Copies obtained under GPL-3.0 while it was available remain under GPL-3.0; all new versions are under the licenses described above.

## How do I contribute?

See [CONTRIBUTING.md](CONTRIBUTING.md). Contributors agree to the [Contributor License Agreement](CLA.md) once, before their first pull request is merged.

## How do I get a commercial license?

Email [license@meldlabs.ai](mailto:license@meldlabs.ai).
