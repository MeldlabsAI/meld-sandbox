//! Per-VM network namespaces.
//!
//! Every networked VM runs inside its own network namespace that contains a TAP device with the
//! same name and the same guest addressing for all VMs (`tap0`, guest 169.254.200.2/30, gateway
//! .1). A veth pair links the namespace to the runner's namespace on a unique /30 from
//! 172.30.0.0/16, and NAT inside the namespace hides the guest address. Identical in-guest
//! addressing is what Firecracker requires to restore one snapshot into several VMs; it also means
//! guest addresses are never routable from other VMs.
//!
//! Root-namespace filtering hangs off the host-side veth: the per-VM FORWARD chain (egress policy,
//! see [`crate::egress`]) and a per-VM INPUT chain that only admits DNS to the runner's policy
//! forwarder.

use anyhow::{Result, anyhow};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    net::Ipv4Addr,
    path::{Path, PathBuf},
};

pub const TAP: &str = "tap0";
pub const PEER: &str = "veth0";
pub const GUEST_IP: Ipv4Addr = Ipv4Addr::new(169, 254, 200, 2);
pub const GATEWAY: Ipv4Addr = Ipv4Addr::new(169, 254, 200, 1);
pub const GUEST_MAC: &str = "06:00:a9:fe:c8:02";
/// Fixed so a guest restored from a snapshot finds its gateway in its (restored) ARP cache.
pub const GATEWAY_MAC: &str = "06:00:a9:fe:c8:01";
/// Number of /30 links available in 172.30.0.0/16.
pub const SLOTS: u32 = 16384;
/// Destinations VMs may never reach: other VMs' links and link-local space (cloud metadata).
pub const BLOCKED: [&str; 2] = ["172.30.0.0/16", "169.254.0.0/16"];
const NETNS_DIR: &str = "/run/netns";

/// Kernel-visible names for one VM, derived from a stable hash of its id.
#[derive(Debug, Clone, PartialEq)]
pub struct Names {
    pub netns: String,
    pub host_dev: String,
    pub forward_chain: String,
    pub input_chain: String,
}

pub fn names(id: &str) -> Names {
    let h = hex::encode(&Sha256::digest(id.as_bytes())[..6]);
    Names {
        netns: format!("msb{h}"),
        host_dev: format!("mv{h}"),
        forward_chain: format!("MF{}", h.to_uppercase()),
        input_chain: format!("MI{}", h.to_uppercase()),
    }
}

pub fn netns_path(netns: &str) -> PathBuf {
    Path::new(NETNS_DIR).join(netns)
}

/// Host and namespace ends of a VM's veth link.
pub fn link_addrs(index: u32) -> (Ipv4Addr, Ipv4Addr) {
    let third = (index / 64) as u8;
    let base = ((index % 64) * 4) as u8;
    (
        Ipv4Addr::new(172, 30, third, base + 1),
        Ipv4Addr::new(172, 30, third, base + 2),
    )
}

/// `ip -batch` commands run in the runner's namespace.
pub fn root_batch(n: &Names, host_ip: Ipv4Addr) -> String {
    format!(
        "link add {dev} type veth peer name {PEER} netns {ns}\n\
         addr add {host_ip}/30 dev {dev}\n\
         link set {dev} up\n",
        dev = n.host_dev,
        ns = n.netns,
    )
}

/// `ip -n <netns> -batch` commands that build the inside of the namespace.
pub fn netns_batch(host_ip: Ipv4Addr, ns_ip: Ipv4Addr) -> String {
    format!(
        "link set lo up\n\
         addr add {ns_ip}/30 dev {PEER}\n\
         link set {PEER} up\n\
         tuntap add dev {TAP} mode tap\n\
         link set {TAP} address {GATEWAY_MAC}\n\
         addr add {GATEWAY}/30 dev {TAP}\n\
         link set {TAP} up\n\
         route add default via {host_ip}\n"
    )
}

/// Shell script run inside the namespace: forwarding, NAT and (with a domain policy) DNAT of the
/// guest's resolver address to the runner-side DNS policy forwarder.
pub fn netns_script(host_ip: Ipv4Addr, dns_policy: bool) -> String {
    let mut s = format!(
        "echo 1 > /proc/sys/net/ipv4/ip_forward && \
         iptables -t nat -A POSTROUTING -o {PEER} -j MASQUERADE"
    );
    if dns_policy {
        for protocol in ["udp", "tcp"] {
            s.push_str(&format!(
                " && iptables -t nat -A PREROUTING -i {TAP} -d {GATEWAY} -p {protocol} --dport 53 \
                 -j DNAT --to-destination {host_ip}:53"
            ));
        }
    }
    s
}

/// The guest may only reach the runner itself for DNS, and only when a domain policy is active.
pub fn input_rules(chain: &str, dns_policy: bool) -> Vec<Vec<String>> {
    let mut rules = vec![];
    if dns_policy {
        for protocol in ["udp", "tcp"] {
            rules.push(
                ["-A", chain, "-p", protocol, "--dport", "53", "-j", "ACCEPT"]
                    .map(str::to_string)
                    .to_vec(),
            );
        }
    }
    rules.push(["-A", chain, "-j", "DROP"].map(str::to_string).to_vec());
    rules
}

/// Whether a resolved address may be admitted into a VM's egress chain.
pub fn admissible(ip: Ipv4Addr) -> bool {
    !(ip.is_loopback()
        || ip.is_link_local()
        || ip.is_unspecified()
        || ip.is_broadcast()
        || ip.is_multicast()
        || ip.octets()[..2] == [172, 30])
}

/// Allocator for /30 link slots, keyed by owner so a repeated release cannot free another VM's slot.
#[derive(Default)]
pub struct Slots {
    owners: HashMap<u32, String>,
}

impl Slots {
    pub fn claim(&mut self, index: u32, id: &str) {
        self.owners.insert(index, id.to_string());
    }

    pub fn allocate(&mut self, id: &str) -> Result<u32> {
        if let Some((index, _)) = self.owners.iter().find(|(_, owner)| owner.as_str() == id) {
            return Ok(*index);
        }
        let index = (0..SLOTS)
            .find(|i| !self.owners.contains_key(i))
            .ok_or_else(|| anyhow!("all {SLOTS} network links on this runner are in use"))?;
        self.owners.insert(index, id.to_string());
        Ok(index)
    }

    pub fn release(&mut self, index: u32, id: &str) {
        if self.owners.get(&index).is_some_and(|owner| owner == id) {
            self.owners.remove(&index);
        }
    }

    #[cfg(test)]
    pub fn owned(&self) -> usize {
        self.owners.len()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_are_stable_and_fit_kernel_limits() {
        let n = names("env_0123456789abcdef");
        assert_eq!(n, names("env_0123456789abcdef"));
        assert_ne!(n.netns, names("env_0123456789abcdee").netns);
        assert!(n.host_dev.len() <= 15, "{}", n.host_dev); // IFNAMSIZ - 1
        assert!(n.forward_chain.len() <= 28 && n.input_chain.len() <= 28); // xtables limit
        assert!(n.netns.starts_with("msb") && n.host_dev.starts_with("mv"));
    }

    #[test]
    fn links_are_disjoint_point_to_point_subnets() {
        let (h0, n0) = link_addrs(0);
        assert_eq!(
            (h0, n0),
            (Ipv4Addr::new(172, 30, 0, 1), Ipv4Addr::new(172, 30, 0, 2))
        );
        let (h1, _) = link_addrs(1);
        assert_eq!(h1, Ipv4Addr::new(172, 30, 0, 5));
        let (hl, nl) = link_addrs(SLOTS - 1);
        assert_eq!(
            (hl, nl),
            (
                Ipv4Addr::new(172, 30, 255, 253),
                Ipv4Addr::new(172, 30, 255, 254)
            )
        );
    }

    #[test]
    fn slots_reuse_and_never_free_foreign_claims() {
        let mut s = Slots::default();
        let a = s.allocate("a").unwrap();
        assert_eq!(s.allocate("a").unwrap(), a); // idempotent per owner
        let b = s.allocate("b").unwrap();
        assert_ne!(a, b);
        s.release(a, "a");
        s.release(a, "a");
        let c = s.allocate("c").unwrap();
        assert_eq!(c, a);
        s.release(c, "a"); // stale release by the previous owner is ignored
        assert_eq!(s.owned(), 2);
        for i in 0..SLOTS {
            s.claim(i, &format!("x{i}"));
        }
        assert!(s.allocate("full").is_err());
    }

    #[test]
    fn scripts_reference_the_namespace_devices() {
        let n = names("env_x");
        let (host, ns) = link_addrs(7);
        let root = root_batch(&n, host);
        assert!(root.contains(&format!("peer name veth0 netns {}", n.netns)));
        assert!(root.contains(&format!("addr add {host}/30 dev {}", n.host_dev)));
        let inner = netns_batch(host, ns);
        assert!(inner.contains("tuntap add dev tap0 mode tap"));
        assert!(inner.contains(&format!("link set tap0 address {GATEWAY_MAC}")));
        assert!(inner.contains(&format!("route add default via {host}")));
        assert!(!netns_script(host, false).contains("DNAT"));
        assert!(netns_script(host, true).contains(&format!("--to-destination {host}:53")));
    }

    #[test]
    fn input_chain_admits_only_policy_dns() {
        assert_eq!(input_rules("C", false), vec![vec!["-A", "C", "-j", "DROP"]]);
        let rules = input_rules("C", true);
        assert_eq!(rules.len(), 3);
        assert_eq!(rules[0][5], "53");
        assert_eq!(rules[2][3], "DROP");
    }

    #[test]
    fn internal_addresses_are_never_admitted() {
        assert!(admissible(Ipv4Addr::new(151, 101, 0, 223)));
        assert!(!admissible(Ipv4Addr::new(169, 254, 169, 254)));
        assert!(!admissible(Ipv4Addr::new(172, 30, 4, 2)));
        assert!(!admissible(Ipv4Addr::new(127, 0, 0, 1)));
    }
}
