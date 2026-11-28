use serde::{Deserialize, Serialize};
use std::collections::HashMap;

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct SandboxSpec {
    #[serde(default)]
    pub layers: Vec<String>,
    #[serde(default = "one_u32")]
    pub cpu: u32,
    #[serde(default = "one_f64")]
    pub memory: f64,
    #[serde(default = "two_f64")]
    pub disk: f64,
    #[serde(default)]
    pub env: HashMap<String, String>,
    #[serde(default)]
    pub network_block_all: bool,
    #[serde(default)]
    pub network_allow_cidrs: Vec<String>,
    #[serde(default)]
    pub network_allow_ports: Vec<u16>,
    pub copy_from: Option<String>,
    #[serde(default)]
    pub backend: Option<String>,
    #[serde(default)]
    pub image: Option<String>,
    #[serde(default)]
    pub network_allow_domains: Vec<String>,
    #[serde(default)]
    pub volumes: Vec<VolumeMount>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct VolumeMount {
    pub id: String,
    pub path: String,
    #[serde(default)]
    pub read_only: bool,
    #[serde(default)]
    pub size: Option<f64>,
}
fn one_u32() -> u32 {
    1
}
fn one_f64() -> f64 {
    1.0
}
fn two_f64() -> f64 {
    2.0
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct SandboxMeta {
    pub id: String,
    pub backend: String,
    pub state: String,
    pub spec: SandboxSpec,
    pub created_at: f64,
    #[serde(default)]
    pub pid: Option<u32>,
    #[serde(default)]
    pub pid_starttime: Option<u64>,
    #[serde(default)]
    pub vsock_cid: Option<u32>,
    /// Host-side network device: the veth of the VM's namespace, or a legacy `meld…` TAP.
    #[serde(default)]
    pub tap: Option<String>,
    /// Slot of the VM's /30 link in 172.30.0.0/16 while it has a network namespace.
    #[serde(default)]
    pub net_index: Option<u32>,
    #[serde(default)]
    pub archive_bytes: Option<u64>,
    #[serde(default)]
    pub snapshot: Option<SnapshotRuntime>,
    /// Warm-pool name while this sandbox is an unacquired pool member.
    #[serde(default)]
    pub pool: Option<String>,
    /// The root disk has not been materialized yet: the first start restores it (and memory)
    /// from a template snapshot, or copies the image for a cold boot.
    #[serde(default)]
    pub pending_disk: bool,
    #[serde(default)]
    pub last_start: Option<StartInfo>,
    /// The root disk is a copy-on-write overlay served by a `disk-serve` process.
    #[serde(default)]
    pub cow: bool,
    #[serde(default)]
    pub disk_pid: Option<u32>,
    #[serde(default)]
    pub disk_pid_start: Option<u64>,
    /// The disk is larger than its filesystem; grow it before the next cold boot.
    #[serde(default)]
    pub grow_pending: bool,
}

/// How the most recent start was performed.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct StartInfo {
    /// `template` (restored from a template snapshot), `cold` (kernel boot) or `hot`.
    pub mode: String,
    /// Runner-side duration of the start in milliseconds.
    pub ms: f64,
    /// Why a template restore was not used, when one could have been.
    #[serde(default)]
    pub fallback: Option<String>,
    /// Milliseconds spent in each step, in order (`disk`, `network`, `spawn`, `load`, …).
    #[serde(default)]
    pub phases: Vec<(String, f64)>,
}

/// Collects [`StartInfo::phases`].
pub struct Phases {
    last: std::time::Instant,
    pub done: Vec<(String, f64)>,
}

impl Default for Phases {
    fn default() -> Self {
        Self {
            last: std::time::Instant::now(),
            done: vec![],
        }
    }
}

impl Phases {
    /// Close the current phase under `name` and start the next one.
    pub fn mark(&mut self, name: &str) {
        let now = std::time::Instant::now();
        let ms = (now - self.last).as_secs_f64() * 1000.0;
        self.done
            .push((name.to_string(), (ms * 10.0).round() / 10.0));
        self.last = now;
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct SnapshotRuntime {
    pub state_path: String,
    pub memory_path: String,
    pub disk_path: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct SandboxStatus {
    pub id: String,
    pub state: String,
    pub backend: String,
    pub init_pid: Option<u32>,
    pub cpu: u32,
    pub memory: f64,
    pub disk: f64,
    pub disk_used: Option<u64>,
    pub rss: u64,
    pub layers: Vec<String>,
    pub network_block_all: bool,
    pub archive_bytes: Option<u64>,
    pub image: Option<String>,
    pub pool: Option<String>,
    #[serde(default)]
    pub last_start: Option<StartInfo>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ExecRequest {
    pub command: String,
    pub cwd: Option<String>,
    #[serde(default)]
    pub env: HashMap<String, String>,
    pub timeout: Option<f64>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ExecResult {
    pub exit_code: i32,
    pub result: String,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
    pub duration: f64,
}

/// Guest configuration baked into a root filesystem at `/.meld-sandbox/config.json`
/// (images) or `/etc/meld-sandbox/config.json` (the default rootfs).
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct GuestImageConfig {
    #[serde(default)]
    pub hostname: Option<String>,
    #[serde(default)]
    pub env: HashMap<String, String>,
    #[serde(default)]
    pub workdir: Option<String>,
    #[serde(default)]
    pub user: Option<String>,
    #[serde(default)]
    pub entrypoint: Vec<String>,
    #[serde(default)]
    pub cmd: Vec<String>,
}

/// Additional block device mounted by the guest init (`meld_sandbox.mounts_hex`).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct GuestMount {
    pub dev: String,
    pub path: String,
    #[serde(default)]
    pub ro: bool,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn old_metadata_and_specs_still_load() {
        let spec: SandboxSpec =
            serde_json::from_str(r#"{"cpu":2,"memory":1.5,"disk":4,"copy_from":null}"#).unwrap();
        assert_eq!(spec.cpu, 2);
        assert!(
            spec.image.is_none()
                && spec.volumes.is_empty()
                && spec.network_allow_domains.is_empty()
        );
        let meta: SandboxMeta = serde_json::from_str(
            r#"{"id":"env_1","backend":"firecracker","state":"stopped","created_at":1.0,
                "spec":{"layers":[],"cpu":1,"memory":1,"disk":2,"env":{},"network_block_all":false,"copy_from":null}}"#,
        )
        .unwrap();
        assert!(meta.pool.is_none());
    }
}
