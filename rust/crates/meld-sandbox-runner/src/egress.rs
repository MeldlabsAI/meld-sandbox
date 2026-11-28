//! Per-VM egress policy: an iptables chain per VM link (see [`crate::netns`]), optionally fed by
//! the policy-enforcing DNS forwarder in [`crate::dns`] for domain allowlists.

use crate::{App, dns, forward_chain, netns};
use anyhow::{Result, bail};
use futures_util::FutureExt;
use meld_sandbox_common::SandboxSpec;
use std::{
    net::{Ipv4Addr, SocketAddr},
    sync::Arc,
};

/// Any allowlist switches the VM to default-deny.
pub fn default_deny(spec: &SandboxSpec) -> bool {
    !spec.network_allow_cidrs.is_empty() || !spec.network_allow_domains.is_empty()
}

fn valid_cidr(value: &str) -> bool {
    let (ip, prefix) = value.split_once('/').unwrap_or((value, "32"));
    ip.parse::<Ipv4Addr>().is_ok() && prefix.parse::<u8>().is_ok_and(|p| p <= 32)
}

pub fn validate(spec: &SandboxSpec) -> Result<()> {
    for cidr in &spec.network_allow_cidrs {
        if !valid_cidr(cidr) {
            bail!("invalid IPv4 CIDR {cidr:?}");
        }
    }
    if spec.network_allow_ports.contains(&0) {
        bail!("port 0 is not a valid destination port");
    }
    if !spec.network_allow_domains.is_empty() {
        dns::DomainPolicy::new(&spec.network_allow_domains)?;
    }
    Ok(())
}

/// ACCEPT rules for one destination, honouring the port restriction for TCP and UDP.
fn accept(op: &[&str], chain: &str, destination: &str, ports: &[u16]) -> Vec<Vec<String>> {
    let base = |extra: &[&str]| {
        op.iter()
            .chain([&chain])
            .copied()
            .chain(extra.iter().copied())
            .map(str::to_string)
            .collect::<Vec<_>>()
    };
    if ports.is_empty() {
        return vec![base(&["-d", destination, "-j", "ACCEPT"])];
    }
    let mut rules = vec![];
    for port in ports {
        let port = port.to_string();
        for protocol in ["tcp", "udp"] {
            rules.push(base(&[
                "-p",
                protocol,
                "-d",
                destination,
                "--dport",
                &port,
                "-j",
                "ACCEPT",
            ]));
        }
    }
    rules
}

/// Rules appended to a freshly created chain at VM start. Other VMs' links and link-local space
/// (cloud metadata) are rejected first, whatever the policy.
pub fn chain_rules(chain: &str, spec: &SandboxSpec) -> Vec<Vec<String>> {
    let reject = |destination: &str| {
        [
            "-A",
            chain,
            "-d",
            destination,
            "-j",
            "REJECT",
            "--reject-with",
            "icmp-admin-prohibited",
        ]
        .map(str::to_string)
        .to_vec()
    };
    let mut rules: Vec<Vec<String>> = netns::BLOCKED.iter().map(|d| reject(d)).collect();
    if !default_deny(spec) {
        rules.push(["-A", chain, "-j", "ACCEPT"].map(str::to_string).to_vec());
        return rules;
    }
    rules.extend(
        spec.network_allow_cidrs
            .iter()
            .flat_map(|cidr| accept(&["-A"], chain, cidr, &spec.network_allow_ports)),
    );
    rules.push(
        [
            "-A",
            chain,
            "-j",
            "REJECT",
            "--reject-with",
            "icmp-admin-prohibited",
        ]
        .map(str::to_string)
        .to_vec(),
    );
    rules
}

/// Rules inserted at the top of the chain when the DNS forwarder admits an address. Only
/// [`netns::admissible`] addresses get here, so they cannot bypass the leading rejects.
pub fn admit_rules(chain: &str, ip: Ipv4Addr, ports: &[u16]) -> Vec<Vec<String>> {
    accept(&["-I"], chain, &format!("{ip}/32"), ports)
        .into_iter()
        .map(|mut r| {
            r.insert(2, "1".into());
            r
        })
        .collect()
}

impl App {
    /// Serve guest DNS on the host end of the VM link and admit resolved addresses.
    pub(crate) async fn start_dns(
        &self,
        id: &str,
        spec: &SandboxSpec,
        host: Ipv4Addr,
    ) -> Result<()> {
        self.stop_dns(id);
        let policy = dns::DomainPolicy::new(&spec.network_allow_domains)?;
        let socket = tokio::net::UdpSocket::bind(SocketAddr::from((host, 53))).await?;
        let upstreams = self
            .dns_upstreams()
            .into_iter()
            .map(|ip| SocketAddr::from((ip, 53)))
            .collect();
        let app = self.clone();
        let sandbox = id.to_string();
        let ports = spec.network_allow_ports.clone();
        let admit = Arc::new(move |addresses: Vec<Ipv4Addr>| {
            let app = app.clone();
            let sandbox = sandbox.clone();
            let ports = ports.clone();
            async move { app.admit(&sandbox, addresses, &ports).await }.boxed()
        });
        let task = tokio::spawn(async move {
            if let Err(e) = dns::serve(socket, upstreams, policy, admit).await {
                eprintln!("DNS policy server failed: {e:#}");
            }
        });
        self.dns_tasks
            .lock()
            .insert(id.to_string(), task.abort_handle());
        Ok(())
    }

    pub(crate) fn stop_dns(&self, id: &str) {
        if let Some(task) = self.dns_tasks.lock().remove(id) {
            task.abort();
        }
        self.admitted.lock().remove(id);
    }

    async fn admit(&self, id: &str, addresses: Vec<Ipv4Addr>, ports: &[u16]) {
        let fresh: Vec<Ipv4Addr> = {
            let mut admitted = self.admitted.lock();
            let known = admitted.entry(id.to_string()).or_default();
            addresses
                .into_iter()
                .filter(|ip| netns::admissible(*ip) && known.insert(*ip))
                .collect()
        };
        let Ok(meta) = self.get(id) else { return };
        let chain = forward_chain(&meta);
        for ip in fresh {
            for rule in admit_rules(&chain, ip, ports) {
                let rule: Vec<&str> = rule.iter().map(String::as_str).collect();
                if let Err(e) = self.sh("iptables", &rule).await {
                    eprintln!("admit {ip} for {id}: {e:#}");
                    if let Some(known) = self.admitted.lock().get_mut(id) {
                        known.remove(&ip);
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn spec(cidrs: &[&str], domains: &[&str], ports: &[u16]) -> SandboxSpec {
        SandboxSpec {
            network_allow_cidrs: cidrs.iter().map(|x| x.to_string()).collect(),
            network_allow_domains: domains.iter().map(|x| x.to_string()).collect(),
            network_allow_ports: ports.to_vec(),
            ..Default::default()
        }
    }

    #[test]
    fn open_policy_accepts_everything_but_internal_ranges() {
        let rules = chain_rules("C", &spec(&[], &[], &[]));
        assert_eq!(rules.len(), 3);
        assert_eq!(&rules[0][2..6], ["-d", "172.30.0.0/16", "-j", "REJECT"]);
        assert_eq!(&rules[1][2..6], ["-d", "169.254.0.0/16", "-j", "REJECT"]);
        assert_eq!(rules[2], vec!["-A", "C", "-j", "ACCEPT"]);
    }

    #[test]
    fn allowlists_end_in_reject() {
        let rules = chain_rules("C", &spec(&["10.0.0.0/8"], &[], &[443]))[2..].to_vec();
        assert_eq!(rules.len(), 3);
        assert_eq!(
            rules[0],
            vec![
                "-A",
                "C",
                "-p",
                "tcp",
                "-d",
                "10.0.0.0/8",
                "--dport",
                "443",
                "-j",
                "ACCEPT"
            ]
        );
        assert_eq!(rules[2][3], "REJECT");
        // Domains alone still default-deny; addresses arrive through admit_rules.
        let rules = chain_rules("C", &spec(&[], &["pypi.org"], &[]));
        assert_eq!(rules.len(), 3);
        assert_eq!(rules[2][3], "REJECT");
    }

    #[test]
    fn admitted_addresses_go_first() {
        let rules = admit_rules("C", Ipv4Addr::new(1, 2, 3, 4), &[]);
        assert_eq!(
            rules,
            vec![vec!["-I", "C", "1", "-d", "1.2.3.4/32", "-j", "ACCEPT"]]
        );
        assert_eq!(
            admit_rules("C", Ipv4Addr::new(1, 2, 3, 4), &[80, 443]).len(),
            4
        );
    }

    #[test]
    fn validation() {
        assert!(
            validate(&spec(
                &["10.0.0.0/8", "1.2.3.4"],
                &["*.pythonhosted.org"],
                &[443]
            ))
            .is_ok()
        );
        assert!(validate(&spec(&["10.0.0.0/33"], &[], &[])).is_err());
        assert!(validate(&spec(&["example.com"], &[], &[])).is_err());
        assert!(validate(&spec(&[], &["exa mple.com"], &[])).is_err());
        assert!(validate(&spec(&[], &[], &[0])).is_err());
    }
}
