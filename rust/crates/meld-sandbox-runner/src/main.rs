/// Reject requests without the runner token (used by every handler module).
macro_rules! require_auth {
    ($a:expr, $h:expr) => {
        if !$crate::authorized(&$a, &$h) {
            return axum::response::IntoResponse::into_response(
                axum::http::StatusCode::UNAUTHORIZED,
            );
        }
    };
}

mod cow;
mod disks;
mod diskserve;
mod dns;
mod egress;
mod events;
mod fuse;
mod images;
mod netns;
mod objects;
mod oci;
mod telemetry;
mod templates;
mod volumes;

use anyhow::{Context, Result, anyhow, bail};
use axum::{
    Json, Router,
    body::Body,
    extract::{
        Path as AxumPath, Query, Request, State, WebSocketUpgrade,
        ws::{Message, WebSocket},
    },
    http::{HeaderMap, HeaderValue, Method, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{delete, get, post, put},
};
use clap::Parser;
use flate2::{Compression, read::GzDecoder, write::GzEncoder};
use futures_util::{SinkExt, StreamExt};
use hmac::{Hmac, Mac};
use http_body_util::{BodyExt, Full};
use hyper::Request as HyperRequest;
use hyper_util::rt::TokioIo;
use meld_sandbox_common::{
    ExecResult, GuestMount, Phases, SandboxMeta, SandboxSpec, SandboxStatus, SnapshotRuntime,
    StartInfo,
};
use nix::sys::signal::{Signal, kill};
use nix::unistd::Pid;
use opentelemetry::KeyValue;
use parking_lot::{Mutex, RwLock};
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet, hash_map::DefaultHasher},
    fs,
    hash::{Hash, Hasher},
    io,
    net::{Ipv4Addr, SocketAddr},
    path::{Path, PathBuf},
    process::Stdio,
    sync::Arc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::{
    io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt},
    net::{TcpListener, UnixStream},
    process::Command,
    sync::{OnceCell, OwnedMutexGuard},
};
use uuid::Uuid;

#[derive(Parser, Clone)]
struct Args {
    #[arg(long, default_value = "127.0.0.1:3003")]
    listen: SocketAddr,
    #[arg(long, env = "MELD_SANDBOX_API_URL")]
    api_url: Option<String>,
    #[arg(long, env = "MELD_SANDBOX_RUNNER_URL")]
    runner_url: Option<String>,
    #[arg(
        long,
        env = "MELD_SANDBOX_DATA",
        default_value = "/var/lib/meld-sandbox"
    )]
    data: PathBuf,
    #[arg(long, env = "MELD_SANDBOX_RUNNER_ID", default_value = "rust-runner-1")]
    runner_id: String,
    #[arg(
        long,
        env = "MELD_SANDBOX_RUNNER_TOKEN",
        default_value = "dev-runner-token"
    )]
    token: String,
    #[arg(long, env = "MELD_SANDBOX_RUNNER_TOKEN_FILE")]
    token_file: Option<PathBuf>,
    #[arg(
        long,
        env = "MELD_SANDBOX_FIRECRACKER_BIN",
        default_value = "/usr/local/bin/firecracker"
    )]
    firecracker: PathBuf,
    #[arg(long, env = "MELD_SANDBOX_JAILER_BIN")]
    jailer: Option<PathBuf>,
    #[arg(long, env = "MELD_SANDBOX_JAILER_UID", default_value_t = 10000)]
    jailer_uid: u32,
    #[arg(long, env = "MELD_SANDBOX_JAILER_GID", default_value_t = 10000)]
    jailer_gid: u32,
    #[arg(
        long,
        env = "MELD_SANDBOX_JAILER_BASE",
        default_value = "/var/lib/meld-sandbox/jailer"
    )]
    jailer_base: PathBuf,
    #[arg(
        long,
        env = "MELD_SANDBOX_KERNEL",
        default_value = "/var/lib/meld-sandbox/assets/vmlinux"
    )]
    kernel: PathBuf,
    #[arg(
        long,
        env = "MELD_SANDBOX_ROOTFS",
        default_value = "/var/lib/meld-sandbox/assets/rootfs.ext4"
    )]
    rootfs: PathBuf,
    #[arg(
        long,
        env = "MELD_SANDBOX_CGROUP_ROOT",
        default_value = "/sys/fs/cgroup/meld-sandbox"
    )]
    cgroup_root: PathBuf,
    #[arg(
        long,
        env = "MELD_SANDBOX_DEFAULT_BACKEND",
        default_value = "firecracker"
    )]
    default_backend: String,
    #[arg(
        long,
        env = "MELD_SANDBOX_RESOLV_CONF",
        default_value = "/etc/resolv.conf"
    )]
    resolv_conf: PathBuf,
    #[arg(long, default_value_t = 3001)]
    toolbox_port: u32,
    /// Static guest init and toolbox injected into every built image.
    #[arg(
        long,
        env = "MELD_SANDBOX_GUEST_BIN_DIR",
        default_value = "/usr/local/lib/meld-sandbox/guest"
    )]
    guest_bin_dir: PathBuf,
    /// Local image cache budget; only images with an object-storage copy are evicted.
    #[arg(long, env = "MELD_SANDBOX_IMAGE_CACHE_GIB", default_value_t = 50.0)]
    image_cache_gib: f64,
    /// Upper bound for the uncompressed size of a pulled image.
    #[arg(long, env = "MELD_SANDBOX_IMAGE_MAX_GIB", default_value_t = 32.0)]
    image_max_gib: f64,
    #[arg(long, env = "MELD_SANDBOX_S3_ENDPOINT")]
    s3_endpoint: Option<String>,
    #[arg(long, env = "MELD_SANDBOX_S3_BUCKET")]
    s3_bucket: Option<String>,
    #[arg(long, env = "MELD_SANDBOX_S3_REGION", default_value = "us-east-1")]
    s3_region: String,
    #[arg(long, env = "MELD_SANDBOX_S3_ACCESS_KEY")]
    s3_access_key: Option<String>,
    #[arg(long, env = "MELD_SANDBOX_S3_ACCESS_KEY_FILE")]
    s3_access_key_file: Option<PathBuf>,
    #[arg(long, env = "MELD_SANDBOX_S3_SECRET_KEY")]
    s3_secret_key: Option<String>,
    #[arg(long, env = "MELD_SANDBOX_S3_SECRET_KEY_FILE")]
    s3_secret_key_file: Option<PathBuf>,
    /// Start new sandboxes by restoring template snapshots (jailer mode only).
    #[arg(long, env = "MELD_SANDBOX_TEMPLATES", default_value_t = true, action = clap::ArgAction::Set)]
    templates: bool,
    #[arg(long, env = "MELD_SANDBOX_TEMPLATE_CACHE_GIB", default_value_t = 20.0)]
    template_cache_gib: f64,
    /// Pre-copied disks kept per template so restores skip the disk copy.
    #[arg(long, env = "MELD_SANDBOX_TEMPLATE_SPARE_DISKS", default_value_t = 2)]
    template_spare_disks: usize,
    /// Copy-on-write root disks over shared, lazily fetched bases (needs /dev/fuse).
    #[arg(long, env = "MELD_SANDBOX_COW_DISKS", default_value_t = true, action = clap::ArgAction::Set)]
    cow_disks: bool,
    /// Node cache of base-image chunks fetched from object storage.
    #[arg(long, env = "MELD_SANDBOX_CHUNK_CACHE_GIB", default_value_t = 50.0)]
    chunk_cache_gib: f64,
}

#[derive(Clone)]
struct App {
    args: Args,
    client: Client,
    items: Arc<RwLock<HashMap<String, SandboxMeta>>>,
    pools: Arc<RwLock<HashMap<String, PoolRecord>>>,
    pool_lock: Arc<tokio::sync::Mutex<()>>,
    /// Serializes lifecycle operations per sandbox id.
    locks: Arc<Mutex<HashMap<String, Arc<tokio::sync::Mutex<()>>>>>,
    events: Arc<Mutex<events::Ring>>,
    /// volume id -> sandbox holding the single read-write attachment on this node.
    rw_claims: Arc<Mutex<HashMap<String, String>>>,
    /// Per-VM DNS policy servers and the IPv4 addresses they have admitted.
    dns_tasks: Arc<Mutex<HashMap<String, tokio::task::AbortHandle>>>,
    admitted: Arc<Mutex<HashMap<String, HashSet<Ipv4Addr>>>>,
    /// /30 link slots of VMs that currently have a network namespace.
    net_slots: Arc<Mutex<netns::Slots>>,
    builds: Arc<Mutex<HashSet<String>>>,
    /// Template ids being built, and a cap on concurrent template builds.
    template_builds: Arc<Mutex<HashSet<String>>>,
    template_permits: Arc<tokio::sync::Semaphore>,
    /// Templates whose spare disks are being refilled.
    spare_refills: Arc<Mutex<HashSet<String>>>,
    fc_version: Arc<String>,
    kernel_sha: Arc<OnceCell<String>>,
}
#[derive(Clone, Serialize, Deserialize)]
struct PoolRecord {
    desired: usize,
    spec: SandboxSpec,
    #[serde(default)]
    available: Vec<String>,
}
#[derive(Deserialize)]
struct PoolReq {
    count: usize,
    spec: SandboxSpec,
}
#[derive(Deserialize)]
struct SnapReq {
    name: String,
}
#[derive(Deserialize)]
struct HotReq {
    name: Option<String>,
}
#[derive(Deserialize)]
struct LogQuery {
    #[serde(default)]
    offset: u64,
    #[serde(default)]
    follow: bool,
}
#[derive(Deserialize)]
struct EventQuery {
    #[serde(default)]
    since: u64,
}

/// Version of the on-disk hot snapshot layout (`manifest.json`).
/// 2: networked VMs run in per-VM namespaces (`tap0`, fixed guest address); format-1 snapshots
/// reference per-VM TAP names that no longer exist.
const HOT_SNAPSHOT_FORMAT: u64 = 2;
/// Prefix of temporary image-build VMs, which are never listed or reported as events.
const BUILD_PREFIX: &str = "build_";

/// An error that maps to a specific HTTP status instead of the handler default.
#[derive(Debug)]
struct HttpError {
    status: StatusCode,
    message: String,
}
impl HttpError {
    fn new(status: StatusCode, message: impl ToString) -> Self {
        Self {
            status,
            message: message.to_string(),
        }
    }
}
impl std::fmt::Display for HttpError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}
impl std::error::Error for HttpError {}
fn http_error(status: StatusCode, message: impl ToString) -> anyhow::Error {
    HttpError::new(status, message).into()
}

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
fn err(status: StatusCode, e: impl ToString) -> Response {
    (status, Json(json!({"detail":e.to_string()}))).into_response()
}
/// Respond with the status carried by an [`HttpError`], or `default`.
fn fail(default: StatusCode, e: anyhow::Error) -> Response {
    match e.downcast_ref::<HttpError>() {
        Some(h) => err(h.status, &h.message),
        None => err(default, format!("{e:#}")),
    }
}
fn sha256_file(path: &Path) -> Result<String> {
    let mut file = fs::File::open(path)?;
    let mut digest = Sha256::new();
    let mut buffer = vec![0u8; 1024 * 1024];
    loop {
        let count = std::io::Read::read(&mut file, &mut buffer)?;
        if count == 0 {
            break;
        }
        digest.update(&buffer[..count]);
    }
    Ok(hex::encode(digest.finalize()))
}

fn hmac_sha(key: &[u8], data: &[u8]) -> Vec<u8> {
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("HMAC accepts any key size");
    mac.update(data);
    mac.finalize().into_bytes().to_vec()
}

fn hash_u64(v: &str) -> u64 {
    let mut h = DefaultHasher::new();
    v.hash(&mut h);
    h.finish()
}
fn atomic_json(path: &Path, value: &impl serde::Serialize) -> Result<()> {
    let tmp = path.with_extension(format!("tmp-{}", Uuid::new_v4().simple()));
    fs::write(&tmp, serde_json::to_vec_pretty(value)?)?;
    fs::rename(tmp, path)?;
    Ok(())
}
fn pid_start(pid: u32) -> Option<u64> {
    fs::read_to_string(format!("/proc/{pid}/stat"))
        .ok()?
        .rsplit_once(')')?
        .1
        .split_whitespace()
        .nth(19)?
        .parse()
        .ok()
}
fn alive(m: &SandboxMeta) -> bool {
    m.pid
        .zip(m.pid_starttime)
        .map(|(p, s)| pid_start(p) == Some(s))
        .unwrap_or(false)
}
fn valid_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
}
fn pool_member_id() -> String {
    format!("env_{}", &Uuid::new_v4().simple().to_string()[..16])
}
/// How a root disk was prepared.
#[derive(Clone, Copy, Default)]
struct Prepared {
    /// Copy-on-write overlay (see [`disks`]) rather than a plain file.
    cow: bool,
    /// Larger than its filesystem; grown before the first cold boot.
    grow: bool,
}
fn disk_fits(spec: &SandboxSpec, source_size: u64) -> Result<()> {
    if ((spec.disk * 1024f64.powi(3)) as u64) < source_size {
        return Err(http_error(
            StatusCode::BAD_REQUEST,
            format!(
                "disk quota {:.2}GiB is smaller than base image {:.2}GiB",
                spec.disk,
                source_size as f64 / 1024f64.powi(3)
            ),
        ));
    }
    Ok(())
}
/// TAP devices in the runner namespace (`meld…`) predate per-VM namespaces; VMs started by an
/// older runner keep them until they stop.
fn legacy_network(m: &SandboxMeta) -> bool {
    m.tap.as_deref().is_some_and(|t| t.starts_with("meld"))
}
/// Egress chain of a VM, for both network layouts.
fn forward_chain(m: &SandboxMeta) -> String {
    if legacy_network(m) {
        net_chain(&m.id)
    } else {
        netns::names(&m.id).forward_chain
    }
}
/// Addressing of the legacy layout: (tap device, host IP, guest IP).
fn legacy_tap_addrs(id: &str) -> (String, Ipv4Addr, Ipv4Addr) {
    let index = (hash_u64(id) % 16000) as u32;
    let third = (index / 64) as u8;
    let base = ((index % 64) * 4) as u8;
    (
        format!("meld{:011x}", hash_u64(id) & 0x7ffffffffff),
        Ipv4Addr::new(172, 30, third, base + 1),
        Ipv4Addr::new(172, 30, third, base + 2),
    )
}
/// Root-device drive is `/dev/vda`; extra drives follow in attachment order.
fn guest_dev(index: usize) -> String {
    format!("/dev/vd{}", (b'b' + index as u8) as char)
}
fn active_state(state: &str) -> bool {
    matches!(state, "running" | "paused" | "starting")
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
struct HotManifest {
    format_version: u64,
    firecracker_version: String,
    kernel_sha256: String,
    jailer: bool,
    disk: String,
    #[serde(default)]
    volumes: Vec<String>,
    sandbox_id: String,
    vcpu_count: u32,
    mem_size_mib: u64,
    created_at: f64,
}
impl HotManifest {
    fn incompatibility(&self, fc_version: &str, kernel_sha: &str, jailer: bool) -> Option<String> {
        if self.format_version == 1 {
            Some(
                "snapshot predates per-VM network namespaces (format 1); take a new hot snapshot"
                    .into(),
            )
        } else if self.format_version != HOT_SNAPSHOT_FORMAT {
            Some(format!(
                "unsupported snapshot format {}",
                self.format_version
            ))
        } else if self.firecracker_version != fc_version {
            Some(format!(
                "snapshot was taken with {}, runner uses {fc_version}",
                self.firecracker_version
            ))
        } else if self.kernel_sha256 != kernel_sha {
            Some("snapshot was taken with a different guest kernel".into())
        } else if self.jailer != jailer {
            Some(format!(
                "snapshot was taken {} the jailer",
                if self.jailer { "with" } else { "without" }
            ))
        } else {
            None
        }
    }
}

/// Files placed next to a sandbox's disk for one start (volume clones/links, snapshot links).
struct Attached {
    drives: Vec<Value>,
    mounts: Vec<GuestMount>,
}

impl App {
    fn sb(&self, id: &str) -> PathBuf {
        self.args.data.join("sandboxes").join(id)
    }
    fn meta_path(&self, id: &str) -> PathBuf {
        self.sb(id).join("meta.json")
    }
    /// Persist metadata. This is the single choke point for state events.
    fn save(&self, m: &SandboxMeta) -> Result<()> {
        atomic_json(&self.meta_path(&m.id), m)?;
        let previous = self.items.write().insert(m.id.clone(), m.clone());
        if previous.is_none_or(|p| p.state != m.state) {
            self.emit(&m.id, "state", json!({"state": m.state}));
        }
        Ok(())
    }
    fn emit(&self, id: &str, kind: &str, extra: Value) {
        if id.starts_with(BUILD_PREFIX) {
            return;
        }
        let mut fields = extra.as_object().cloned().unwrap_or_default();
        fields.insert("sandbox_id".into(), id.into());
        fields.insert("type".into(), kind.into());
        self.events.lock().push(now(), fields);
    }
    fn get(&self, id: &str) -> Result<SandboxMeta> {
        self.items
            .read()
            .get(id)
            .cloned()
            .ok_or_else(|| http_error(StatusCode::NOT_FOUND, "sandbox not found"))
    }
    async fn lock(&self, id: &str) -> OwnedMutexGuard<()> {
        let m = self.locks.lock().entry(id.into()).or_default().clone();
        m.lock_owned().await
    }
    fn try_lock(&self, id: &str) -> Option<OwnedMutexGuard<()>> {
        let m = self.locks.lock().entry(id.into()).or_default().clone();
        m.try_lock_owned().ok()
    }
    fn pools_path(&self) -> PathBuf {
        self.args.data.join("pools.json")
    }
    fn save_pools(&self) -> Result<()> {
        atomic_json(&self.pools_path(), &*self.pools.read())
    }
    fn jail_id(&self, id: &str) -> String {
        id.replace('_', "-")
    }
    fn jail_root(&self, id: &str) -> PathBuf {
        self.args
            .jailer_base
            .join("firecracker")
            .join(self.jail_id(id))
            .join("root")
    }
    fn jailed(&self) -> bool {
        self.args.jailer.is_some()
    }
    /// Directory holding the VM's drive files as Firecracker sees them.
    fn drive_dir(&self, id: &str) -> PathBuf {
        if self.jailed() {
            self.jail_root(id)
        } else {
            self.sb(id)
        }
    }
    /// Path Firecracker is told to open for a file in [`Self::drive_dir`].
    fn drive_path(&self, id: &str, name: &str) -> PathBuf {
        if self.jailed() {
            PathBuf::from("/").join(name)
        } else {
            self.sb(id).join(name)
        }
    }
    fn disk(&self, id: &str) -> PathBuf {
        self.drive_dir(id).join("rootfs.ext4")
    }
    fn fc_sock(&self, id: &str) -> PathBuf {
        if self.jailed() {
            self.jail_root(id).join("run/firecracker.sock")
        } else {
            self.sb(id).join("firecracker.sock")
        }
    }
    fn vsock_sock(&self, id: &str) -> PathBuf {
        if self.jailed() {
            self.jail_root(id).join("run/vsock.sock")
        } else {
            self.sb(id).join("vsock.sock")
        }
    }
    fn log(&self, id: &str) -> PathBuf {
        self.sb(id).join("firecracker.log")
    }
    fn archive(&self, id: &str) -> PathBuf {
        self.args
            .data
            .join("objects/archives")
            .join(format!("{id}.tar.gz"))
    }
    fn dns_upstreams(&self) -> Vec<Ipv4Addr> {
        let text = fs::read_to_string(&self.args.resolv_conf).unwrap_or_default();
        let found = text
            .lines()
            .filter_map(|l| {
                let mut p = l.split_whitespace();
                if p.next() == Some("nameserver") {
                    p.next()?
                        .parse::<Ipv4Addr>()
                        .ok()
                        .filter(|x| !x.is_loopback())
                } else {
                    None
                }
            })
            .collect::<Vec<_>>();
        if found.is_empty() {
            vec![Ipv4Addr::new(1, 1, 1, 1), Ipv4Addr::new(8, 8, 8, 8)]
        } else {
            found
        }
    }
    fn dns_servers(&self) -> String {
        self.dns_upstreams()
            .iter()
            .map(|x| x.to_string())
            .collect::<Vec<_>>()
            .join(",")
    }
    fn snapshot_disk(&self, name: &str) -> PathBuf {
        self.args
            .data
            .join("objects/snapshots")
            .join(format!("{name}.ext4"))
    }
    async fn fc(&self, id: &str, method: Method, path: &str, body: Value) -> Result<()> {
        let c = Client::builder().unix_socket(self.fc_sock(id)).build()?;
        let url = format!("http://localhost{path}");
        let r = c.request(method, url).json(&body).send().await?;
        if !r.status().is_success() {
            bail!(
                "Firecracker {path}: {} {}",
                r.status(),
                r.text().await.unwrap_or_default()
            )
        }
        Ok(())
    }
    /// Run a program with `input` on stdin (e.g. `ip -batch -`).
    async fn sh_input(&self, program: &str, args: &[&str], input: &str) -> Result<String> {
        let mut child = Command::new(program)
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .with_context(|| format!("spawn {program}"))?;
        if let Some(mut stdin) = child.stdin.take() {
            stdin.write_all(input.as_bytes()).await?;
        }
        let o = child.wait_with_output().await?;
        if !o.status.success() {
            bail!(
                "{program} {}: {}",
                args.join(" "),
                String::from_utf8_lossy(&o.stderr)
            )
        }
        Ok(String::from_utf8_lossy(&o.stdout).into())
    }
    async fn sh(&self, program: &str, args: &[&str]) -> Result<String> {
        let o = Command::new(program).args(args).output().await?;
        if !o.status.success() {
            bail!("{program}: {}", String::from_utf8_lossy(&o.stderr))
        }
        Ok(String::from_utf8_lossy(&o.stdout).into())
    }
    async fn kernel_sha256(&self) -> Result<String> {
        let kernel = self.args.kernel.clone();
        self.kernel_sha
            .get_or_try_init(|| async move {
                tokio::task::spawn_blocking(move || sha256_file(&kernel)).await?
            })
            .await
            .cloned()
    }
    fn status(&self, m: &SandboxMeta) -> SandboxStatus {
        let running = alive(m);
        let state = if active_state(&m.state) && !running {
            "stopped".into()
        } else {
            m.state.clone()
        };
        let rss = m
            .pid
            .filter(|_| running)
            .and_then(|p| fs::read_to_string(format!("/proc/{p}/status")).ok())
            .and_then(|x| {
                x.lines()
                    .find(|l| l.starts_with("VmRSS:"))
                    .and_then(|l| l.split_whitespace().nth(1)?.parse::<u64>().ok())
            })
            .unwrap_or(0)
            * 1024;
        SandboxStatus {
            id: m.id.clone(),
            state,
            backend: m.backend.clone(),
            init_pid: m.pid.filter(|_| running),
            cpu: m.spec.cpu,
            memory: m.spec.memory,
            disk: m.spec.disk,
            disk_used: self.disk_used(m),
            rss,
            layers: m.spec.layers.clone(),
            network_block_all: m.spec.network_block_all,
            archive_bytes: m.archive_bytes,
            image: m.spec.image.clone(),
            pool: m.pool.clone(),
            last_start: m.last_start.clone(),
        }
    }
    fn validate(&self, spec: &SandboxSpec) -> Result<()> {
        let backend = spec
            .backend
            .as_deref()
            .unwrap_or(&self.args.default_backend);
        if backend != "firecracker" {
            return Err(http_error(
                StatusCode::BAD_REQUEST,
                "Rust runner currently supports backend=firecracker",
            ));
        }
        let sources = [
            spec.copy_from.is_some(),
            !spec.layers.is_empty(),
            spec.image.is_some(),
        ];
        if sources.iter().filter(|x| **x).count() > 1 {
            return Err(http_error(
                StatusCode::BAD_REQUEST,
                "copy_from, layers and image are mutually exclusive",
            ));
        }
        if let Some(image) = &spec.image
            && !valid_id(image)
        {
            return Err(http_error(StatusCode::BAD_REQUEST, "invalid image id"));
        }
        egress::validate(spec)
            .map_err(|e| http_error(StatusCode::BAD_REQUEST, format!("{e:#}")))?;
        volumes::validate_mounts(&spec.volumes)
            .map_err(|e| http_error(StatusCode::BAD_REQUEST, format!("{e:#}")))
    }
    async fn create(&self, id: &str, spec: SandboxSpec) -> Result<SandboxStatus> {
        self.create_with(id, spec, None, None).await
    }
    /// Create a stopped sandbox. `source` overrides the root filesystem (image builds);
    /// `pool` marks an unacquired warm-pool member from the first persisted record.
    async fn create_with(
        &self,
        id: &str,
        spec: SandboxSpec,
        pool: Option<String>,
        source: Option<PathBuf>,
    ) -> Result<SandboxStatus> {
        if let Ok(m) = self.get(id) {
            return Ok(self.status(&m));
        }
        if !valid_id(id) {
            return Err(http_error(StatusCode::BAD_REQUEST, "invalid sandbox id"));
        }
        self.validate(&spec)?;
        let dir = self.sb(id);
        fs::create_dir_all(&dir)?;
        fs::create_dir_all(self.drive_dir(id))?;
        // Sandboxes that may start from a template get their disk at first start, from the
        // template or (fallback) the image; only the size check happens now.
        let pending_disk = source.is_none() && self.template_key(id, &spec).await.is_some();
        let prepared = if pending_disk {
            self.check_disk_size(&spec)
                .await
                .map(|_| Prepared::default())
        } else {
            self.prepare_disk(id, &spec, source).await
        };
        let prepared = match prepared {
            Ok(p) => p,
            Err(e) => {
                self.remove_sandbox_dirs(id);
                return Err(e);
            }
        };
        let cid = 100 + (hash_u64(id) % 4_000_000) as u32;
        let m = SandboxMeta {
            id: id.into(),
            backend: "firecracker".into(),
            state: "stopped".into(),
            spec,
            created_at: now(),
            pid: None,
            pid_starttime: None,
            vsock_cid: Some(cid),
            tap: None,
            net_index: None,
            archive_bytes: None,
            snapshot: None,
            pool,
            pending_disk,
            last_start: None,
            cow: prepared.cow,
            disk_pid: None,
            disk_pid_start: None,
            grow_pending: prepared.grow,
        };
        self.save(&m)?;
        Ok(self.status(&m))
    }
    /// Prepare the root disk of a sandbox whose first start was deferred (before snapshots,
    /// archives or forks of a never-started sandbox).
    async fn materialize_disk(&self, id: &str) -> Result<()> {
        let mut m = self.get(id)?;
        if m.pending_disk {
            let p = self.prepare_disk(id, &m.spec, None).await?;
            m.pending_disk = false;
            m.cow = p.cow;
            m.grow_pending = p.grow;
            self.save(&m)?;
        }
        Ok(())
    }
    /// Reject a disk smaller than its source without preparing (or downloading) anything.
    async fn check_disk_size(&self, spec: &SandboxSpec) -> Result<()> {
        if let Some(image) = &spec.image
            && self.cow_enabled()
            && !self.image_file(image).exists()
            && let Some(index) = self.remote_image_index(image).await?
        {
            return disk_fits(spec, index.size);
        }
        self.disk_source(spec, None).await.map(|_| ())
    }
    async fn prepare_disk(
        &self,
        id: &str,
        spec: &SandboxSpec,
        source: Option<PathBuf>,
    ) -> Result<Prepared> {
        let requested = (spec.disk * 1024f64.powi(3)) as u64;
        // Forks of copy-on-write sandboxes: share the base, copy only the overlay.
        if let (None, Some(src)) = (&source, &spec.copy_from) {
            Box::pin(self.materialize_disk(src)).await?;
            let sm = self
                .get(src)
                .map_err(|_| http_error(StatusCode::CONFLICT, "fork source not found"))?;
            if sm.cow {
                let size = fs::metadata(self.sb(src).join(cow::OVERLAY))?.len();
                disk_fits(spec, size)?;
                if !alive(&sm) {
                    self.fork_cow_disk(&self.sb(src), id, requested).await?;
                    return Ok(Prepared {
                        cow: true,
                        grow: requested > size,
                    });
                }
                // A running source is read through its mount into a plain-file disk.
                self.copy_disk(&sm, &self.disk(id)).await?;
                self.grow_plain_disk(id, size, requested).await?;
                return Ok(Prepared::default());
            }
        }
        if source.is_none() && spec.copy_from.is_none() && self.cow_enabled() {
            // Images that only exist in object storage start lazily from their chunk index.
            if let Some(image) = &spec.image
                && !self.image_file(image).exists()
                && let Some(index) = self.remote_image_index(image).await?
            {
                disk_fits(spec, index.size)?;
                self.create_cow_disk(id, None, &index, requested).await?;
                return Ok(Prepared {
                    cow: true,
                    grow: requested > index.size,
                });
            }
            let (source, source_size, requested) = self.disk_source(spec, None).await?;
            let (base, index) = self.local_base(&source).await?;
            self.create_cow_disk(id, Some(&base), &index, requested)
                .await?;
            return Ok(Prepared {
                cow: true,
                grow: requested > source_size,
            });
        }
        let (source, source_size, requested) = self.disk_source(spec, source).await?;
        reflink_copy(&source, &self.disk(id)).await?;
        self.grow_plain_disk(id, source_size, requested).await?;
        Ok(Prepared::default())
    }
    async fn grow_plain_disk(&self, id: &str, size: u64, requested: u64) -> Result<()> {
        if requested > size {
            fs::OpenOptions::new()
                .write(true)
                .open(self.disk(id))?
                .set_len(requested)?;
            self.sh("resize2fs", &[self.disk(id).to_str().unwrap()])
                .await?;
        }
        Ok(())
    }
    /// The root disk source for a spec, checked against the requested disk size:
    /// (source path, source bytes, requested bytes).
    async fn disk_source(
        &self,
        spec: &SandboxSpec,
        source: Option<PathBuf>,
    ) -> Result<(PathBuf, u64, u64)> {
        let source = if let Some(source) = source {
            source
        } else if let Some(src) = &spec.copy_from {
            self.get(src)
                .map_err(|_| http_error(StatusCode::CONFLICT, "fork source not found"))?;
            Box::pin(self.materialize_disk(src)).await?;
            self.disk(src)
        } else if let Some(layer) = spec.layers.first() {
            self.object_get(
                &format!("snapshots/{layer}.ext4"),
                &self.snapshot_disk(layer),
            )
            .await?;
            self.snapshot_disk(layer)
        } else if let Some(image) = &spec.image {
            self.image_disk(image).await?
        } else {
            self.args.rootfs.clone()
        };
        if !source.exists() {
            return Err(http_error(
                StatusCode::CONFLICT,
                format!("rootfs source {} does not exist", source.display()),
            ));
        }
        let source_size = fs::metadata(&source)?.len();
        disk_fits(spec, source_size)?;
        Ok((source, source_size, (spec.disk * 1024f64.powi(3)) as u64))
    }
    fn remove_sandbox_dirs(&self, id: &str) {
        fs::remove_dir_all(self.sb(id)).ok();
        if self.jailed() {
            fs::remove_dir_all(
                self.args
                    .jailer_base
                    .join("firecracker")
                    .join(self.jail_id(id)),
            )
            .ok();
        }
    }
    /// Build the VM's network namespace, veth link, NAT and filtering (see [`netns`]).
    /// Returns whether the VM gets a network interface. Must run before the VMM is spawned,
    /// because Firecracker joins the namespace at exec time.
    async fn setup_network(&self, m: &mut SandboxMeta) -> Result<bool> {
        if m.spec.network_block_all {
            return Ok(false);
        }
        if !which("iptables") {
            bail!("iptables is required for VM networking")
        }
        // A crashed earlier start may have left the namespace or chains behind.
        self.teardown_network(m).await;
        let n = netns::names(&m.id);
        let index = self.net_slots.lock().allocate(&m.id)?;
        m.net_index = Some(index);
        m.tap = Some(n.host_dev.clone());
        let (host, inside) = netns::link_addrs(index);
        let dns_policy = !m.spec.network_allow_domains.is_empty();
        let built: Result<()> = async {
            self.sh("ip", &["netns", "add", &n.netns]).await?;
            self.sh_input("ip", &["-batch", "-"], &netns::root_batch(&n, host))
                .await?;
            self.sh_input(
                "ip",
                &["-n", &n.netns, "-batch", "-"],
                &netns::netns_batch(host, inside),
            )
            .await?;
            self.sh(
                "ip",
                &[
                    "netns",
                    "exec",
                    &n.netns,
                    "sh",
                    "-c",
                    &netns::netns_script(host, dns_policy),
                ],
            )
            .await?;
            // Dedicated chains make policy replacement and teardown deterministic.
            let chains = [
                (
                    &n.forward_chain,
                    "FORWARD",
                    egress::chain_rules(&n.forward_chain, &m.spec),
                ),
                (
                    &n.input_chain,
                    "INPUT",
                    netns::input_rules(&n.input_chain, dns_policy),
                ),
            ];
            for (chain, parent, rules) in chains {
                self.sh("iptables", &["-N", chain]).await?;
                for rule in rules {
                    let rule: Vec<&str> = rule.iter().map(String::as_str).collect();
                    self.sh("iptables", &rule).await?;
                }
                self.sh(
                    "iptables",
                    &["-I", parent, "1", "-i", &n.host_dev, "-j", chain],
                )
                .await?;
            }
            if dns_policy {
                self.start_dns(&m.id, &m.spec, host).await?;
            }
            Ok(())
        }
        .await;
        if let Err(e) = built {
            self.teardown_network(m).await;
            return Err(e);
        }
        Ok(true)
    }
    /// Remove a VM's namespace, link, chains and DNS forwarder (either layout). Idempotent.
    async fn teardown_network(&self, m: &SandboxMeta) {
        self.stop_dns(&m.id);
        if !which("iptables") {
            return;
        }
        if legacy_network(m) {
            let tap = m.tap.clone().unwrap_or_default();
            let chain = net_chain(&m.id);
            let _ = self
                .sh("iptables", &["-D", "FORWARD", "-i", &tap, "-j", &chain])
                .await;
            let _ = self.sh("iptables", &["-F", &chain]).await;
            let _ = self.sh("iptables", &["-X", &chain]).await;
            let _ = self.sh("ip", &["link", "del", "dev", &tap]).await;
            return;
        }
        let n = netns::names(&m.id);
        for (chain, parent) in [(&n.forward_chain, "FORWARD"), (&n.input_chain, "INPUT")] {
            while self
                .sh("iptables", &["-D", parent, "-i", &n.host_dev, "-j", chain])
                .await
                .is_ok()
            {}
            let _ = self.sh("iptables", &["-F", chain]).await;
            let _ = self.sh("iptables", &["-X", chain]).await;
        }
        if netns::netns_path(&n.netns).exists() {
            // Deleting the namespace destroys tap0 and the veth pair, including the host end.
            let _ = self.sh("ip", &["netns", "del", &n.netns]).await;
        }
        let _ = self.sh("ip", &["link", "del", "dev", &n.host_dev]).await;
        if let Some(index) = m.net_index {
            self.net_slots.lock().release(index, &m.id);
        }
    }
    async fn apply_cgroup(&self, m: &SandboxMeta, pid: u32) -> Result<()> {
        let d = self.args.cgroup_root.join(&m.id);
        fs::create_dir_all(&d).with_context(|| format!("create cgroup {}", d.display()))?;
        fs::write(
            d.join("memory.max"),
            ((m.spec.memory * 1024f64.powi(3)) as u64).to_string(),
        )?;
        fs::write(d.join("memory.swap.max"), "0").ok();
        fs::write(
            d.join("cpu.max"),
            format!("{} 100000", m.spec.cpu as u64 * 100000),
        )?;
        fs::write(d.join("pids.max"), "4096")?;
        fs::write(d.join("cgroup.procs"), pid.to_string())?;
        Ok(())
    }
    /// Launch Firecracker (directly or through the jailer), inside `netns` when given, and wait
    /// for its API socket.
    async fn spawn_vmm(&self, id: &str, netns: Option<&Path>) -> Result<u32> {
        let _ = fs::remove_file(self.fc_sock(id));
        let _ = fs::remove_file(self.vsock_sock(id));
        if self.jailed() {
            let root = self.jail_root(id);
            // The jailer refuses to start when its device nodes or binary already exist,
            // which is the case for every start after the first one.
            for stale in ["firecracker", "firecracker.pid"] {
                let _ = fs::remove_file(root.join(stale));
            }
            let _ = fs::remove_dir_all(root.join("dev"));
            fs::create_dir_all(root.join("run"))?;
            let kernel = root.join("vmlinux");
            if fs::metadata(&kernel).map(|m| m.len()).ok()
                != fs::metadata(&self.args.kernel).map(|m| m.len()).ok()
            {
                let _ = fs::remove_file(&kernel);
                reflink_copy(&self.args.kernel, &kernel).await?;
            }
            self.sh(
                "chown",
                &[
                    "-R",
                    &format!("{}:{}", self.args.jailer_uid, self.args.jailer_gid),
                    root.to_str().unwrap(),
                ],
            )
            .await?;
        }
        let log = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.log(id))?;
        // Held open until spawn so the child can join the namespace by file descriptor.
        let netns_file = netns.map(fs::File::open).transpose()?;
        let mut command = if let Some(jailer) = &self.args.jailer {
            let mut command = Command::new(jailer);
            command.args([
                "--id",
                &self.jail_id(id),
                "--exec-file",
                self.args.firecracker.to_str().unwrap(),
                "--uid",
                &self.args.jailer_uid.to_string(),
                "--gid",
                &self.args.jailer_gid.to_string(),
                "--chroot-base-dir",
                self.args.jailer_base.to_str().unwrap(),
            ]);
            if let Some(path) = netns {
                command.arg("--netns").arg(path);
            }
            command.args(["--", "--api-sock", "/run/firecracker.sock"]);
            command
        } else {
            let mut command = Command::new(&self.args.firecracker);
            command.args([
                "--api-sock",
                self.fc_sock(id).to_str().unwrap(),
                "--id",
                &self.jail_id(id),
            ]);
            if let Some(file) = &netns_file {
                use std::os::fd::AsRawFd;
                let fd = file.as_raw_fd();
                // SAFETY: runs in the forked child before exec and only calls the
                // async-signal-safe setns(2).
                unsafe {
                    command.pre_exec(move || {
                        if libc::setns(fd, libc::CLONE_NEWNET) != 0 {
                            return Err(io::Error::last_os_error());
                        }
                        Ok(())
                    });
                }
            }
            command
        };
        let child = command
            .stdin(Stdio::null())
            .stdout(Stdio::from(log.try_clone()?))
            .stderr(Stdio::from(log))
            .spawn()
            .context("spawn firecracker")?;
        let pid = child
            .id()
            .ok_or_else(|| anyhow!("firecracker has no pid"))?;
        drop(child);
        drop(netns_file);
        for _ in 0..200 {
            if self.fc_sock(id).exists() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await
        }
        if !self.fc_sock(id).exists() {
            let _ = kill(Pid::from_raw(pid as i32), Signal::SIGKILL);
            bail!(
                "Firecracker API socket timeout; see {}",
                self.log(id).display()
            )
        }
        Ok(pid)
    }
    fn boot_args(&self, m: &SandboxMeta, network: bool, mounts: &[GuestMount]) -> Result<String> {
        let id = &m.id;
        let hostname = format!("sandbox-{}", &id[..id.len().min(8)]);
        let init = if m.spec.image.is_some() {
            images::GUEST_INIT
        } else {
            "/sbin/meld-sandbox-init"
        };
        let env_hex = hex(&serde_json::to_vec(&m.spec.env)?);
        // With a domain policy the guest resolver is the namespace gateway, DNATed to the
        // runner's policy forwarder; otherwise the host's upstream resolvers are used directly.
        let dns = if network && !m.spec.network_allow_domains.is_empty() {
            netns::GATEWAY.to_string()
        } else {
            self.dns_servers()
        };
        let mut boot = format!(
            "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw init={init} random.trust_cpu=on meld_sandbox.hostname={hostname} meld_sandbox.env_hex={env_hex} meld_sandbox.dns={dns}"
        );
        if !mounts.is_empty() {
            boot.push_str(&format!(
                " meld_sandbox.mounts_hex={}",
                hex(&serde_json::to_vec(mounts)?)
            ));
        }
        if network {
            boot.push_str(&format!(
                " ip={}::{}:255.255.255.252::eth0:off",
                netns::GUEST_IP,
                netns::GATEWAY
            ));
        }
        if boot.len() > 3500 {
            return Err(http_error(
                StatusCode::BAD_REQUEST,
                "environment metadata is too large for kernel boot arguments",
            ));
        }
        Ok(boot)
    }
    async fn start(&self, id: &str) -> Result<SandboxStatus> {
        let mut m = self.get(id)?;
        if alive(&m) {
            if m.state == "paused" {
                self.resume(id).await?;
            }
            return Ok(self.status(&self.get(id)?));
        }
        if m.state == "archived" {
            self.restore_archive(&mut m).await?;
        }
        let started = std::time::Instant::now();
        let mut phases = Phases::default();
        let mut fallback = None;
        if m.pending_disk {
            match self.template_key(id, &m.spec).await {
                Some(key) => match self.ready_template(&key) {
                    Some(template) => match self
                        .start_from_template(&mut m, &template, &mut phases)
                        .await
                    {
                        Ok(()) => {
                            m.pending_disk = false;
                            m.last_start = Some(StartInfo {
                                mode: "template".into(),
                                ms: started.elapsed().as_secs_f64() * 1000.0,
                                fallback: None,
                                phases: phases.done,
                            });
                            self.save(&m)?;
                            return Ok(self.status(&m));
                        }
                        Err(e) => {
                            eprintln!("template restore of {id} failed, cold booting: {e:#}");
                            if let Some(pid) = m.pid.filter(|_| alive(&m)) {
                                let _ = kill(Pid::from_raw(pid as i32), Signal::SIGKILL);
                            }
                            self.cleanup_runtime(&m).await;
                            m.pid = None;
                            m.pid_starttime = None;
                            m.state = "stopped".into();
                            fallback = Some(format!("template restore failed: {e:#}"));
                            phases = Phases::default();
                        }
                    },
                    None => {
                        fallback = Some("template not built yet".into());
                        self.ensure_template(key);
                    }
                },
                None => fallback = Some("templates unavailable".into()),
            }
            // Cold boot from the image; also replaces a partially restored template disk.
            self.drop_cow_files(&mut m);
            let p = self.prepare_disk(id, &m.spec, None).await?;
            m.pending_disk = false;
            m.cow = p.cow;
            m.grow_pending = p.grow;
            self.save(&m)?;
            phases.mark("disk");
        }
        let attached = match self.attach_volumes(&m, None).await {
            Ok(a) => a,
            Err(e) => {
                self.cleanup_runtime(&m).await;
                return Err(e);
            }
        };
        let network = match self.setup_network(&mut m).await {
            Ok(network) => network,
            Err(e) => {
                self.cleanup_runtime(&m).await;
                return Err(e);
            }
        };
        self.save(&m)?; // persist the link slot so a crash can still be cleaned up
        phases.mark("network");
        // Copy-on-write disks are mounted on the disk path before Firecracker opens it.
        let mounted: Result<()> = async {
            self.mount_disk(&mut m).await?;
            if m.cow && m.grow_pending {
                self.sh("resize2fs", &[self.disk(id).to_str().unwrap()])
                    .await?;
                m.grow_pending = false;
            }
            Ok(())
        }
        .await;
        if let Err(e) = mounted {
            self.cleanup_runtime(&m).await;
            return Err(e);
        }
        self.save(&m)?;
        if m.cow {
            phases.mark("mount_disk");
        }
        let netns_path = network.then(|| netns::netns_path(&netns::names(id).netns));
        let pid = match self.spawn_vmm(id, netns_path.as_deref()).await {
            Ok(pid) => pid,
            Err(e) => {
                self.cleanup_runtime(&m).await;
                return Err(e);
            }
        };
        m.pid = Some(pid);
        m.pid_starttime = pid_start(pid);
        m.state = "starting".into();
        self.save(&m)?;
        phases.mark("spawn");
        let configured: Result<()> = async {
            self.apply_cgroup(&m, pid).await?;
            self.fc(id, Method::PUT, "/machine-config", json!({"vcpu_count":m.spec.cpu,"mem_size_mib":(m.spec.memory*1024.0) as u64,"smt":false,"track_dirty_pages":true})).await?;
            let boot = self.boot_args(&m, network, &attached.mounts)?;
            let kernel = if self.jailed() { PathBuf::from("/vmlinux") } else { self.args.kernel.clone() };
            self.fc(id, Method::PUT, "/boot-source", json!({"kernel_image_path":kernel,"boot_args":boot})).await?;
            self.fc(id, Method::PUT, "/drives/rootfs", json!({"drive_id":"rootfs","path_on_host":self.drive_path(id, "rootfs.ext4"),"is_root_device":true,"is_read_only":false,"cache_type":"Unsafe"})).await?;
            for drive in &attached.drives {
                let drive_id = drive["drive_id"].as_str().unwrap_or_default();
                self.fc(id, Method::PUT, &format!("/drives/{drive_id}"), drive.clone()).await?;
            }
            let vsock = if self.jailed() { PathBuf::from("/run/vsock.sock") } else { self.vsock_sock(id) };
            self.fc(id, Method::PUT, "/vsock", json!({"guest_cid":m.vsock_cid,"uds_path":vsock})).await?;
            if network {
                // Same device name and MAC in every namespace, so snapshots restore anywhere.
                self.fc(id, Method::PUT, "/network-interfaces/eth0", json!({"iface_id":"eth0","host_dev_name":netns::TAP,"guest_mac":netns::GUEST_MAC})).await?;
            }
            self.fc(id, Method::PUT, "/actions", json!({"action_type":"InstanceStart"})).await?;
            Ok(())
        }.await;
        if let Err(e) = configured {
            self.abort_start(&mut m, pid).await?;
            return Err(e);
        }
        phases.mark("configure");
        for _ in 0..500 {
            if self.toolbox_health(&m).await {
                m.state = "running".into();
                phases.mark("boot");
                m.last_start = Some(StartInfo {
                    mode: "cold".into(),
                    ms: started.elapsed().as_secs_f64() * 1000.0,
                    fallback,
                    phases: phases.done,
                });
                self.save(&m)?;
                return Ok(self.status(&m));
            }
            if !alive(&m) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await
        }
        self.abort_start(&mut m, pid).await?;
        bail!(
            "guest toolbox readiness failed; see {}",
            self.log(id).display()
        )
    }
    async fn abort_start(&self, m: &mut SandboxMeta, pid: u32) -> Result<()> {
        let _ = kill(Pid::from_raw(pid as i32), Signal::SIGKILL);
        self.cleanup_runtime(m).await;
        m.pid = None;
        m.pid_starttime = None;
        m.state = "stopped".into();
        self.save(m)
    }
    async fn connect_toolbox(&self, id: &str) -> Result<UnixStream> {
        // Firecracker multiplexes host-initiated vsock connections over its configured UDS.
        let mut stream = UnixStream::connect(self.vsock_sock(id)).await?;
        stream
            .write_all(format!("CONNECT {}\n", self.args.toolbox_port).as_bytes())
            .await?;
        let mut ack = Vec::with_capacity(32);
        let mut b = [0u8; 1];
        loop {
            if stream.read(&mut b).await? == 0 {
                bail!("vsock closed during handshake")
            }
            ack.push(b[0]);
            if b[0] == b'\n' || ack.len() > 64 {
                break;
            }
        }
        if !ack.starts_with(b"OK ") {
            bail!("vsock handshake: {}", String::from_utf8_lossy(&ack))
        }
        Ok(stream)
    }
    /// One HTTP/1 request to the guest toolbox with a buffered body.
    async fn toolbox_request(
        &self,
        id: &str,
        method: Method,
        uri: &str,
        body: Option<Value>,
        cx: &opentelemetry::Context,
    ) -> Result<hyper::Response<hyper::body::Incoming>> {
        let stream = self.connect_toolbox(id).await?;
        let (mut sender, conn) =
            hyper::client::conn::http1::handshake(TokioIo::new(stream)).await?;
        tokio::spawn(async move {
            let _ = conn.await;
        });
        let mut builder = HyperRequest::builder()
            .method(method)
            .uri(uri)
            .header("host", "toolbox");
        let data = match body {
            Some(v) => {
                builder = builder.header("content-type", "application/json");
                bytes::Bytes::from(serde_json::to_vec(&v)?)
            }
            None => bytes::Bytes::new(),
        };
        if let Some(h) = builder.headers_mut() {
            telemetry::inject(cx, h);
        }
        Ok(sender.send_request(builder.body(Full::new(data))?).await?)
    }
    async fn toolbox_json(
        &self,
        id: &str,
        method: Method,
        uri: &str,
        body: Option<Value>,
        cx: &opentelemetry::Context,
    ) -> Result<Value> {
        let response = self.toolbox_request(id, method, uri, body, cx).await?;
        let status = response.status();
        let data = response.into_body().collect().await?.to_bytes();
        if !status.is_success() {
            bail!("guest {uri}: {status} {}", String::from_utf8_lossy(&data));
        }
        Ok(serde_json::from_slice(&data)?)
    }
    async fn toolbox_health(&self, m: &SandboxMeta) -> bool {
        match tokio::time::timeout(
            Duration::from_secs(2),
            self.toolbox_request(&m.id, Method::GET, "/health", None, &Default::default()),
        )
        .await
        {
            Ok(Ok(r)) => r.status().is_success(),
            _ => false,
        }
    }
    async fn guest_exec(
        &self,
        id: &str,
        command: &str,
        timeout: f64,
        cx: &opentelemetry::Context,
    ) -> Result<ExecResult> {
        let v = self
            .toolbox_json(
                id,
                Method::POST,
                "/process/execute",
                Some(json!({"command": command, "timeout": timeout})),
                cx,
            )
            .await?;
        Ok(serde_json::from_value(v)?)
    }
    async fn guest_sync(&self, id: &str) -> Result<()> {
        let r = self
            .guest_exec(id, "sync", 30.0, &Default::default())
            .await?;
        if r.exit_code != 0 {
            bail!("guest filesystem sync failed: {}", r.result);
        }
        Ok(())
    }
    async fn stop(&self, id: &str) -> Result<SandboxStatus> {
        self.stop_vm(id, true).await
    }
    /// Stop the VM. With `sync`, a running guest flushes its filesystems first so
    /// disks and read-write volumes are consistent after the hard Firecracker exit.
    async fn stop_vm(&self, id: &str, sync: bool) -> Result<SandboxStatus> {
        let mut m = self.get(id)?;
        if alive(&m) {
            if sync {
                if m.state == "paused" {
                    let _ = self
                        .fc(id, Method::PATCH, "/vm", json!({"state":"Resumed"}))
                        .await;
                }
                let _ = tokio::time::timeout(Duration::from_secs(10), self.guest_sync(id)).await;
            }
            let _ = kill(Pid::from_raw(m.pid.unwrap() as i32), Signal::SIGTERM);
            for _ in 0..100 {
                if !alive(&m) {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(20)).await
            }
            if alive(&m) {
                let _ = kill(Pid::from_raw(m.pid.unwrap() as i32), Signal::SIGKILL);
                for _ in 0..100 {
                    if !alive(&m) {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await
                }
            }
        }
        self.cleanup_runtime(&m).await;
        if let Err(e) = self.persist_volumes(&m).await {
            eprintln!("volume upload for {id} failed: {e:#}");
        }
        m.pid = None;
        m.pid_starttime = None;
        if m.state != "archived" {
            m.state = "stopped".into();
        }
        self.save(&m)?;
        Ok(self.status(&m))
    }
    async fn cleanup_runtime(&self, m: &SandboxMeta) {
        if m.tap.is_some() || !m.spec.network_block_all {
            self.teardown_network(m).await;
        }
        // The VMM is gone: unmount the disk so its server persists the overlay and exits.
        self.unmount_disk(m).await;
        // cgroupfs directories are removed with rmdir once the killed VMM has left.
        let cgroup = self.args.cgroup_root.join(&m.id);
        for _ in 0..50 {
            if !cgroup.exists() || fs::remove_dir(&cgroup).is_ok() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let _ = fs::remove_file(self.fc_sock(&m.id));
        let _ = fs::remove_file(self.vsock_sock(&m.id));
        if self.jailed() {
            let root = self.jail_root(&m.id);
            for stale in ["firecracker", "firecracker.pid"] {
                let _ = fs::remove_file(root.join(stale));
            }
            let _ = fs::remove_dir_all(root.join("dev"));
            let _ = fs::remove_dir_all(root.join("snapshot"));
        }
        self.detach_volumes(m);
    }
    async fn pause(&self, id: &str) -> Result<SandboxStatus> {
        let mut m = self.get(id)?;
        if !alive(&m) {
            return Err(http_error(StatusCode::CONFLICT, "sandbox is not running"));
        }
        self.fc(id, Method::PATCH, "/vm", json!({"state":"Paused"}))
            .await?;
        m.state = "paused".into();
        self.save(&m)?;
        Ok(self.status(&m))
    }
    async fn resume(&self, id: &str) -> Result<SandboxStatus> {
        let mut m = self.get(id)?;
        if m.state != "paused" {
            return Err(http_error(StatusCode::CONFLICT, "sandbox is not paused"));
        }
        self.fc(id, Method::PATCH, "/vm", json!({"state":"Resumed"}))
            .await?;
        m.state = "running".into();
        self.save(&m)?;
        Ok(self.status(&m))
    }
    async fn cold_snapshot(&self, id: &str, name: &str) -> Result<Value> {
        if !valid_id(name) {
            return Err(http_error(StatusCode::BAD_REQUEST, "invalid snapshot name"));
        }
        self.materialize_disk(id).await?;
        let m = self.get(id)?;
        if m.state == "archived" {
            return Err(http_error(
                StatusCode::CONFLICT,
                "start the sandbox before snapshotting",
            ));
        }
        let running = alive(&m) && m.state == "running";
        if running {
            self.guest_sync(id).await?;
            self.fc(id, Method::PATCH, "/vm", json!({"state":"Paused"}))
                .await?;
        }
        let dest = self.snapshot_disk(name);
        if let Err(e) = self.copy_disk(&m, &dest).await {
            if running {
                let _ = self
                    .fc(id, Method::PATCH, "/vm", json!({"state":"Resumed"}))
                    .await;
            }
            return Err(e);
        }
        if running {
            self.fc(id, Method::PATCH, "/vm", json!({"state":"Resumed"}))
                .await?;
        }
        self.object_put(&format!("snapshots/{name}.ext4"), &dest)
            .await?;
        Ok(json!({"name":name,"size":fs::metadata(&dest)?.len(),"layers":[name]}))
    }
    fn hot_dir(&self, name: &str) -> PathBuf {
        self.args.data.join("objects/hot").join(name)
    }
    async fn hot_snapshot(&self, id: &str, name: Option<String>) -> Result<Value> {
        let mut m = self.get(id)?;
        if !alive(&m) {
            return Err(http_error(StatusCode::CONFLICT, "sandbox is not running"));
        }
        if m.spec.volumes.iter().any(|v| !v.read_only) {
            return Err(http_error(
                StatusCode::CONFLICT,
                "hot snapshots are not supported with read-write volumes",
            ));
        }
        let name = name.unwrap_or_else(|| format!("hot-{}", Uuid::new_v4().simple()));
        if !valid_id(&name) {
            return Err(http_error(StatusCode::BAD_REQUEST, "invalid snapshot name"));
        }
        let kernel_sha = self.kernel_sha256().await?;
        let d = self.hot_dir(&name);
        fs::create_dir_all(&d)?;
        let state = d.join("state");
        let memory = d.join("memory");
        let was_running = m.state == "running";
        if was_running {
            self.fc(id, Method::PATCH, "/vm", json!({"state":"Paused"}))
                .await?;
        }
        let captured: Result<()> = async {
            let (state_arg, memory_arg) = if self.jailed() {
                // Firecracker can only write inside its chroot; move the files out afterwards.
                let staging = self.jail_root(id).join("snapshot");
                let _ = fs::remove_dir_all(&staging);
                fs::create_dir_all(&staging)?;
                std::os::unix::fs::chown(&staging, Some(self.args.jailer_uid), Some(self.args.jailer_gid))?;
                (PathBuf::from("/snapshot/state"), PathBuf::from("/snapshot/memory"))
            } else {
                (state.clone(), memory.clone())
            };
            self.fc(id, Method::PUT, "/snapshot/create", json!({"snapshot_type":"Full","snapshot_path":state_arg,"mem_file_path":memory_arg})).await?;
            if self.jailed() {
                let staging = self.jail_root(id).join("snapshot");
                link_or_copy(&staging.join("state"), &state).await?;
                link_or_copy(&staging.join("memory"), &memory).await?;
                let _ = fs::remove_dir_all(&staging);
            }
            self.copy_disk(&m, &d.join("rootfs.ext4")).await?;
            for (index, _) in m.spec.volumes.iter().enumerate() {
                let clone = self.drive_dir(id).join(volumes::drive_file(index));
                reflink_copy(&clone, &d.join(volumes::drive_file(index))).await?;
            }
            Ok(())
        }
        .await;
        if was_running {
            let _ = self
                .fc(id, Method::PATCH, "/vm", json!({"state":"Resumed"}))
                .await;
        }
        if let Err(e) = captured {
            let _ = fs::remove_dir_all(&d);
            return Err(e);
        }
        let manifest = HotManifest {
            format_version: HOT_SNAPSHOT_FORMAT,
            firecracker_version: self.fc_version.to_string(),
            kernel_sha256: kernel_sha,
            jailer: self.jailed(),
            disk: "rootfs.ext4".into(),
            volumes: (0..m.spec.volumes.len()).map(volumes::drive_file).collect(),
            sandbox_id: id.into(),
            vcpu_count: m.spec.cpu,
            mem_size_mib: (m.spec.memory * 1024.0) as u64,
            created_at: now(),
        };
        atomic_json(&d.join("manifest.json"), &manifest)?;
        m = self.get(id)?;
        m.snapshot = Some(SnapshotRuntime {
            state_path: state.display().to_string(),
            memory_path: memory.display().to_string(),
            disk_path: d.join("rootfs.ext4").display().to_string(),
        });
        self.save(&m)?;
        Ok(
            json!({"name":name,"state":state,"memory":memory,"disk":d.join("rootfs.ext4"),"manifest":manifest}),
        )
    }
    async fn restore_hot(&self, id: &str) -> Result<SandboxStatus> {
        let snap = self
            .get(id)?
            .snapshot
            .ok_or_else(|| http_error(StatusCode::CONFLICT, "no hot snapshot for sandbox"))?;
        let dir = Path::new(&snap.state_path)
            .parent()
            .map(Path::to_path_buf)
            .ok_or_else(|| anyhow!("invalid snapshot path"))?;
        match fs::read(dir.join("manifest.json")) {
            Ok(data) => {
                let manifest: HotManifest = serde_json::from_slice(&data)?;
                let kernel_sha = self.kernel_sha256().await?;
                if let Some(reason) =
                    manifest.incompatibility(&self.fc_version, &kernel_sha, self.jailed())
                {
                    return Err(http_error(StatusCode::CONFLICT, reason));
                }
            }
            Err(_) if self.jailed() => {
                return Err(http_error(
                    StatusCode::CONFLICT,
                    "legacy hot snapshot without manifest cannot be restored under the jailer",
                ));
            }
            Err(_) => {}
        }
        self.stop_vm(id, false).await?;
        let mut m = self.get(id)?;
        // The snapshot's disk is a plain file; it replaces a copy-on-write disk entirely.
        if m.cow {
            self.drop_cow_files(&mut m);
            self.save(&m)?;
        }
        reflink_copy(Path::new(&snap.disk_path), &self.disk(id)).await?;
        let attached = self.attach_volumes(&m, Some(&dir)).await;
        if let Err(e) = attached {
            self.cleanup_runtime(&m).await;
            return Err(e);
        }
        let (state_arg, memory_arg) = if self.jailed() {
            let staging = self.jail_root(id).join("snapshot");
            let _ = fs::remove_dir_all(&staging);
            fs::create_dir_all(&staging)?;
            link_or_copy(Path::new(&snap.state_path), &staging.join("state")).await?;
            link_or_copy(Path::new(&snap.memory_path), &staging.join("memory")).await?;
            (
                PathBuf::from("/snapshot/state"),
                PathBuf::from("/snapshot/memory"),
            )
        } else {
            (
                PathBuf::from(&snap.state_path),
                PathBuf::from(&snap.memory_path),
            )
        };
        // The snapshot's NIC is `tap0` in the VM's namespace, recreated here before the VMM.
        let network = match self.setup_network(&mut m).await {
            Ok(network) => network,
            Err(e) => {
                self.cleanup_runtime(&m).await;
                return Err(e);
            }
        };
        self.save(&m)?;
        let netns_path = network.then(|| netns::netns_path(&netns::names(id).netns));
        let pid = match self.spawn_vmm(id, netns_path.as_deref()).await {
            Ok(pid) => pid,
            Err(e) => {
                self.cleanup_runtime(&m).await;
                return Err(e);
            }
        };
        m.pid = Some(pid);
        m.pid_starttime = pid_start(pid);
        m.state = "starting".into();
        self.save(&m)?;
        let loaded: Result<()> = async {
            self.apply_cgroup(&m, pid).await?;
            self.fc(id,Method::PUT,"/snapshot/load",json!({"snapshot_path":state_arg,"mem_backend":{"backend_path":memory_arg,"backend_type":"File"},"enable_diff_snapshots":false,"resume_vm":true})).await
        }
        .await;
        if let Err(e) = loaded {
            self.abort_start(&mut m, pid).await?;
            return Err(e);
        }
        for _ in 0..300 {
            if self.toolbox_health(&m).await {
                m.state = "running".into();
                self.save(&m)?;
                return Ok(self.status(&m));
            }
            if !alive(&m) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await
        }
        self.abort_start(&mut m, pid).await?;
        bail!("restored toolbox readiness timeout")
    }
    async fn archive_sb(&self, id: &str) -> Result<SandboxStatus> {
        let current = self.get(id)?;
        if current.state == "archived" {
            return Ok(self.status(&current));
        }
        self.materialize_disk(id).await?;
        if alive(&current) && current.state == "running" {
            self.guest_sync(id).await?;
        }
        self.stop_vm(id, true).await?;
        let mut m = self.get(id)?;
        // Archives hold a plain disk; flatten a copy-on-write disk first.
        self.uncow(&mut m).await?;
        self.save(&m)?;
        let disk = self.disk(id);
        let archive = self.archive(id);
        let bytes = tokio::task::spawn_blocking(move || -> Result<u64> {
            let out = fs::File::create(&archive)?;
            let mut tar = tar::Builder::new(GzEncoder::new(out, Compression::fast()));
            tar.append_path_with_name(&disk, "rootfs.ext4")?;
            let encoder = tar.into_inner()?;
            let archive_file = encoder.finish()?;
            archive_file.sync_all()?;
            Ok(fs::metadata(&archive)?.len())
        })
        .await??;
        m.archive_bytes = Some(bytes);
        self.object_put(&format!("archives/{id}.tar.gz"), &self.archive(id))
            .await?;
        fs::remove_file(self.disk(id))?;
        m.state = "archived".into();
        self.save(&m)?;
        Ok(self.status(&m))
    }
    async fn restore_archive(&self, m: &mut SandboxMeta) -> Result<()> {
        self.object_get(&format!("archives/{}.tar.gz", m.id), &self.archive(&m.id))
            .await?;
        let archive = self.archive(&m.id);
        let target = self.drive_dir(&m.id);
        tokio::task::spawn_blocking(move || -> Result<()> {
            let f = fs::File::open(&archive)?;
            let mut ar = tar::Archive::new(GzDecoder::new(f));
            ar.unpack(target)?;
            Ok(())
        })
        .await??;
        fs::remove_file(self.archive(&m.id))?;
        m.state = "stopped".into();
        self.save(m)
    }
    async fn delete(&self, id: &str) -> Result<Value> {
        if let Ok(m) = self.get(id) {
            let rw = m.spec.volumes.iter().any(|v| !v.read_only);
            let _ = self.stop_vm(id, rw).await;
            if let Ok(m) = self.get(id) {
                self.unmount_disk(&m).await; // also when the VM was never started
            }
            self.remove_sandbox_dirs(id);
            fs::remove_file(self.archive(id)).ok();
            self.items.write().remove(id);
            self.emit(id, "state", json!({"state": "absent"}));
            let app = self.clone();
            tokio::task::spawn_blocking(move || app.gc_disk_caches());
        }
        Ok(json!({"id":id,"state":"absent"}))
    }
    fn info(&self) -> Value {
        let all: Vec<_> = self.items.read().values().cloned().collect();
        let running: Vec<_> = all.iter().filter(|m| alive(m)).collect();
        let pools: HashMap<String, usize> = self
            .pools
            .read()
            .iter()
            .map(|(k, v)| (k.clone(), v.available.len()))
            .collect();
        json!({
            "id": self.args.runner_id,
            "url": self.args.runner_url.clone().unwrap_or_else(|| format!("http://{}", self.args.listen)),
            "capabilities": {
                "backend": "firecracker", "isolation": "microvm", "pause": true,
                "hot_snapshot": true, "jailer": self.jailed(), "pools": true, "images": true,
                "volumes": "block", "domain_egress": true, "events": true,
                "object_storage": if self.s3_enabled() { "s3" } else { "local" },
                "cold_snapshot": true, "fork": "filesystem", "archive": true,
                "vsock": true, "cgroup_v2": true,
                "templates": self.args.templates && self.jailed(),
                "cow_disks": self.cow_enabled()
            },
            "capacity": {
                "cpu": std::thread::available_parallelism().map(|x| x.get()).unwrap_or(1),
                "memory": host_memory_gib()
            },
            "allocated": {
                "cpu": running.iter().map(|x| x.spec.cpu).sum::<u32>(),
                "memory": running.iter().map(|x| x.spec.memory).sum::<f64>(),
                "disk": all.iter().filter(|x| x.state != "archived").map(|x| x.spec.disk).sum::<f64>()
            },
            "sandboxes": all.iter().filter(|m| !m.id.starts_with(BUILD_PREFIX)).count(),
            "running": running.len(),
            "images": self.local_images(),
            "volumes": self.local_volumes(),
            "pools": pools,
        })
    }
    /// Detect VMs that exited on their own and release their host resources.
    async fn reap_dead(&self) {
        let dead: Vec<String> = self
            .items
            .read()
            .values()
            .filter(|m| active_state(&m.state) && !alive(m))
            .map(|m| m.id.clone())
            .collect();
        for id in dead {
            let Some(_guard) = self.try_lock(&id) else {
                continue;
            };
            let Ok(mut m) = self.get(&id) else { continue };
            if !active_state(&m.state) || alive(&m) {
                continue;
            }
            self.cleanup_runtime(&m).await;
            if let Err(e) = self.persist_volumes(&m).await {
                eprintln!("volume upload for {id} failed: {e:#}");
            }
            m.pid = None;
            m.pid_starttime = None;
            m.state = "stopped".into();
            let _ = self.save(&m);
            self.emit(&id, "exit", json!({"detail": "virtual machine exited"}));
        }
    }
}
fn hex(data: &[u8]) -> String {
    data.iter().map(|b| format!("{b:02x}")).collect()
}
fn net_chain(id: &str) -> String {
    format!("MS{:012X}", hash_u64(id) & 0xffffffffffff)
}
fn which(name: &str) -> bool {
    std::env::var_os("PATH")
        .map(|p| std::env::split_paths(&p).any(|x| x.join(name).exists()))
        .unwrap_or(false)
}
async fn reflink_copy(src: &Path, dst: &Path) -> Result<()> {
    let o = Command::new("cp")
        .args([
            "--reflink=auto",
            "--sparse=always",
            src.to_str().unwrap(),
            dst.to_str().unwrap(),
        ])
        .output()
        .await?;
    if !o.status.success() {
        bail!(
            "copy {}: {}",
            src.display(),
            String::from_utf8_lossy(&o.stderr)
        )
    }
    Ok(())
}
/// Hard-link when source and destination share a filesystem, otherwise reflink/copy.
async fn link_or_copy(src: &Path, dst: &Path) -> Result<()> {
    let _ = fs::remove_file(dst);
    if fs::hard_link(src, dst).is_ok() {
        return Ok(());
    }
    reflink_copy(src, dst).await
}
/// Stream `file` from its current position; with `follow`, keep tailing until `done()`.
fn tail<F>(file: tokio::fs::File, follow: bool, done: F) -> Body
where
    F: Fn() -> bool + Send + 'static,
{
    let stream = futures_util::stream::unfold(
        (file, done, false),
        move |(mut file, done, finished)| async move {
            if finished {
                return None;
            }
            let mut buf = vec![0u8; 64 * 1024];
            loop {
                match file.read(&mut buf).await {
                    Ok(0) if !follow => return None,
                    Ok(0) => {
                        if done() {
                            return match file.read(&mut buf).await {
                                Ok(n) if n > 0 => {
                                    buf.truncate(n);
                                    Some((Ok(bytes::Bytes::from(buf)), (file, done, true)))
                                }
                                _ => None,
                            };
                        }
                        tokio::time::sleep(Duration::from_millis(200)).await;
                    }
                    Ok(n) => {
                        buf.truncate(n);
                        return Some((Ok(bytes::Bytes::from(buf)), (file, done, false)));
                    }
                    Err(e) => return Some((Err(e), (file, done, true))),
                }
            }
        },
    );
    Body::from_stream(stream)
}

async fn replenish_pool(a: &App, name: &str) -> Result<Vec<String>> {
    let _guard = a.pool_lock.lock().await;
    let record = a
        .pools
        .read()
        .get(name)
        .cloned()
        .ok_or_else(|| http_error(StatusCode::NOT_FOUND, "pool not found"))?;
    let mut available = Vec::new();
    for id in record.available {
        if a.get(&id)
            .map(|m| alive(&m) && m.state == "paused" && m.pool.as_deref() == Some(name))
            .unwrap_or(false)
        {
            available.push(id);
        } else {
            let _lock = a.lock(&id).await;
            let _ = a.delete(&id).await;
        }
    }
    while available.len() < record.desired {
        let id = pool_member_id();
        let _lock = a.lock(&id).await;
        a.create_with(&id, record.spec.clone(), Some(name.into()), None)
            .await?;
        if let Err(error) = a.start(&id).await {
            let _ = a.delete(&id).await;
            return Err(error);
        }
        if let Err(error) = a.pause(&id).await {
            let _ = a.delete(&id).await;
            return Err(error);
        }
        available.push(id);
        // Publish members as they become ready so acquisition need not wait for the whole pool.
        if let Some(pool) = a.pools.write().get_mut(name) {
            pool.available = available.clone();
        }
        a.save_pools()?;
    }
    let surplus = available.split_off(record.desired.min(available.len()));
    if let Some(pool) = a.pools.write().get_mut(name) {
        pool.available = available.clone();
    }
    a.save_pools()?;
    for id in surplus {
        let _lock = a.lock(&id).await;
        let _ = a.delete(&id).await;
    }
    Ok(available)
}

fn authorized(a: &App, headers: &HeaderMap) -> bool {
    headers.get("authorization").and_then(|x| x.to_str().ok())
        == Some(&format!("Bearer {}", a.args.token))
}
async fn info(State(a): State<App>, headers: HeaderMap) -> Response {
    require_auth!(a, headers);
    Json(a.info()).into_response()
}
fn host_memory_gib() -> f64 {
    fs::read_to_string("/proc/meminfo")
        .ok()
        .and_then(|x| {
            x.lines()
                .next()?
                .split_whitespace()
                .nth(1)?
                .parse::<f64>()
                .ok()
        })
        .unwrap_or(0.0)
        / 1024.0
        / 1024.0
}
async fn list(State(a): State<App>, headers: HeaderMap) -> Response {
    require_auth!(a, headers);
    let items: Vec<SandboxMeta> = a
        .items
        .read()
        .values()
        .filter(|m| !m.id.starts_with(BUILD_PREFIX))
        .cloned()
        .collect();
    Json(items.iter().map(|m| a.status(m)).collect::<Vec<_>>()).into_response()
}
async fn events(State(a): State<App>, headers: HeaderMap, Query(q): Query<EventQuery>) -> Response {
    require_auth!(a, headers);
    Json(a.events.lock().since(q.since)).into_response()
}
async fn create(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    Json(s): Json<SandboxSpec>,
) -> Response {
    require_auth!(a, headers);
    let cx = telemetry::start(
        "sandbox.create",
        Some(&headers),
        vec![KeyValue::new("sandbox.id", id.clone())],
    );
    let _lock = a.lock(&id).await;
    let r = a.create(&id, s).await;
    telemetry::finish(&cx, &r);
    match r {
        Ok(x) => Json(x).into_response(),
        Err(e) => fail(StatusCode::BAD_REQUEST, e),
    }
}
async fn get_sb(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    match a.get(&id) {
        Ok(m) if !id.starts_with(BUILD_PREFIX) => Json(a.status(&m)).into_response(),
        Ok(_) => err(StatusCode::NOT_FOUND, "sandbox not found"),
        Err(e) => fail(StatusCode::NOT_FOUND, e),
    }
}
async fn action(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath((id, action)): AxumPath<(String, String)>,
) -> Response {
    require_auth!(a, headers);
    let name: &'static str = match action.as_str() {
        "start" => "sandbox.start",
        "stop" => "sandbox.stop",
        "pause" => "sandbox.pause",
        "resume" => "sandbox.resume",
        "archive" => "sandbox.archive",
        "restore-hot" => "sandbox.restore_hot",
        _ => return err(StatusCode::NOT_FOUND, "unknown action"),
    };
    let cx = telemetry::start(
        name,
        Some(&headers),
        vec![KeyValue::new("sandbox.id", id.clone())],
    );
    let _lock = a.lock(&id).await;
    let r = match action.as_str() {
        "start" => a.start(&id).await,
        "stop" => a.stop(&id).await,
        "pause" => a.pause(&id).await,
        "resume" => a.resume(&id).await,
        "archive" => a.archive_sb(&id).await,
        _ => a.restore_hot(&id).await,
    };
    telemetry::finish(&cx, &r);
    match r {
        Ok(x) => Json(x).into_response(),
        Err(e) => fail(StatusCode::CONFLICT, e),
    }
}
async fn snapshot(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    Json(q): Json<SnapReq>,
) -> Response {
    require_auth!(a, headers);
    let cx = telemetry::start(
        "sandbox.snapshot",
        Some(&headers),
        vec![KeyValue::new("sandbox.id", id.clone())],
    );
    let _lock = a.lock(&id).await;
    let r = a.cold_snapshot(&id, &q.name).await;
    telemetry::finish(&cx, &r);
    match r {
        Ok(x) => Json(x).into_response(),
        Err(e) => fail(StatusCode::CONFLICT, e),
    }
}
async fn hot_snapshot(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    Json(q): Json<HotReq>,
) -> Response {
    require_auth!(a, headers);
    let cx = telemetry::start(
        "sandbox.hot_snapshot",
        Some(&headers),
        vec![KeyValue::new("sandbox.id", id.clone())],
    );
    let _lock = a.lock(&id).await;
    let r = a.hot_snapshot(&id, q.name).await;
    telemetry::finish(&cx, &r);
    match r {
        Ok(x) => Json(x).into_response(),
        Err(e) => fail(StatusCode::CONFLICT, e),
    }
}
async fn delete_sb(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    let cx = telemetry::start(
        "sandbox.delete",
        Some(&headers),
        vec![KeyValue::new("sandbox.id", id.clone())],
    );
    let _lock = a.lock(&id).await;
    let r = a.delete(&id).await;
    telemetry::finish(&cx, &r);
    match r {
        Ok(x) => Json(x).into_response(),
        Err(e) => fail(StatusCode::INTERNAL_SERVER_ERROR, e),
    }
}
async fn sandbox_logs(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    Query(q): Query<LogQuery>,
) -> Response {
    require_auth!(a, headers);
    if a.get(&id).is_err() {
        return err(StatusCode::NOT_FOUND, "sandbox not found");
    }
    let mut file = match tokio::fs::File::open(a.log(&id)).await {
        Ok(f) => f,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            return ([(header::CONTENT_TYPE, "text/plain")], "").into_response();
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, e),
    };
    if let Err(e) = file.seek(io::SeekFrom::Start(q.offset)).await {
        return err(StatusCode::INTERNAL_SERVER_ERROR, e);
    }
    let app = a.clone();
    let body = tail(file, q.follow, move || {
        app.get(&id).map(|m| !alive(&m)).unwrap_or(true)
    });
    ([(header::CONTENT_TYPE, "text/plain")], body).into_response()
}
async fn fill_pool(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(name): AxumPath<String>,
    Json(req): Json<PoolReq>,
) -> Response {
    require_auth!(a, headers);
    if !name
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        || name.is_empty()
    {
        return err(StatusCode::BAD_REQUEST, "invalid pool name");
    }
    if let Err(e) = a.validate(&req.spec) {
        return fail(StatusCode::BAD_REQUEST, e);
    }
    let stale = {
        let mut pools = a.pools.write();
        let stale = pools
            .get(&name)
            .filter(|p| p.spec != req.spec)
            .map(|p| p.available.clone())
            .unwrap_or_default();
        let available = pools
            .get(&name)
            .filter(|p| p.spec == req.spec)
            .map(|p| p.available.clone())
            .unwrap_or_default();
        pools.insert(
            name.clone(),
            PoolRecord {
                desired: req.count,
                spec: req.spec,
                available,
            },
        );
        stale
    };
    if let Err(e) = a.save_pools() {
        return err(StatusCode::INTERNAL_SERVER_ERROR, e);
    }
    for id in stale {
        let _lock = a.lock(&id).await;
        let _ = a.delete(&id).await;
    }
    match replenish_pool(&a, &name).await {
        Ok(available) => Json(json!({"name":name,"desired":req.count,"available":available.len()}))
            .into_response(),
        Err(e) => fail(StatusCode::INTERNAL_SERVER_ERROR, e),
    }
}
async fn list_pools(State(a): State<App>, headers: HeaderMap) -> Response {
    require_auth!(a, headers);
    let out: HashMap<String, Value> = a
        .pools
        .read()
        .iter()
        .map(|(k, p)| {
            (
                k.clone(),
                json!({"desired": p.desired, "available": p.available.len(), "spec": p.spec}),
            )
        })
        .collect();
    Json(out).into_response()
}
async fn delete_pool(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(name): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    let members = {
        let _guard = a.pool_lock.lock().await;
        let removed = a.pools.write().remove(&name);
        if let Err(e) = a.save_pools() {
            return err(StatusCode::INTERNAL_SERVER_ERROR, e);
        }
        removed.map(|p| p.available).unwrap_or_default()
    };
    for id in &members {
        let _lock = a.lock(id).await;
        let _ = a.delete(id).await;
    }
    Json(json!({"name": name, "deleted": members.len()})).into_response()
}
async fn acquire_pool(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(name): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    let cx = telemetry::start(
        "pool.acquire",
        Some(&headers),
        vec![KeyValue::new("pool", name.clone())],
    );
    let mut result = None;
    // Skip members that died while parked; replenishment replaces them.
    for _ in 0..8 {
        let id = {
            let _guard = a.pool_lock.lock().await;
            let id = a
                .pools
                .write()
                .get_mut(&name)
                .and_then(|p| p.available.pop());
            if id.is_some() {
                let _ = a.save_pools();
            }
            id
        };
        let Some(id) = id else { break };
        let _lock = a.lock(&id).await;
        match a.resume(&id).await {
            Ok(_) => {
                let acquired = a.get(&id).and_then(|mut m| {
                    m.pool = None;
                    a.save(&m)?;
                    Ok(a.status(&m))
                });
                result = Some(acquired);
                break;
            }
            Err(_) => {
                let _ = a.delete(&id).await;
            }
        }
    }
    let refill = a.clone();
    let pool_name = name.clone();
    tokio::spawn(async move {
        if let Err(e) = replenish_pool(&refill, &pool_name).await {
            eprintln!("pool {pool_name} replenishment failed: {e:#}");
        }
    });
    let result =
        result.unwrap_or_else(|| Err(http_error(StatusCode::NOT_FOUND, "warm pool is empty")));
    telemetry::finish(&cx, &result);
    match result {
        Ok(s) => Json(json!({"pool":name,"sandbox":s})).into_response(),
        Err(e) => fail(StatusCode::INTERNAL_SERVER_ERROR, e),
    }
}
async fn delete_snapshot(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(name): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    if !valid_id(&name) {
        return err(StatusCode::BAD_REQUEST, "invalid snapshot name");
    }
    match fs::remove_file(a.snapshot_disk(&name)) {
        Ok(_) => Json(json!({"deleted":name})).into_response(),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            Json(json!({"deleted":name})).into_response()
        }
        Err(e) => err(StatusCode::INTERNAL_SERVER_ERROR, e),
    }
}
async fn pty(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    ws: WebSocketUpgrade,
) -> Response {
    require_auth!(a, headers);
    match a.get(&id) {
        Ok(m) if alive(&m) => ws
            .on_upgrade(move |socket| pty_bridge(a, id, socket))
            .into_response(),
        Ok(_) => err(StatusCode::CONFLICT, "sandbox is not running"),
        Err(e) => fail(StatusCode::NOT_FOUND, e),
    }
}

async fn tcp(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath((id, port)): AxumPath<(String, u16)>,
    ws: WebSocketUpgrade,
) -> Response {
    require_auth!(a, headers);
    if port == 0 {
        return err(StatusCode::BAD_REQUEST, "invalid TCP port");
    }
    match a.get(&id) {
        Ok(m) if alive(&m) => ws
            .protocols(["binary"])
            .on_upgrade(move |socket| {
                toolbox_ws_bridge(a, id, format!("/process/tcp/{port}"), socket)
            })
            .into_response(),
        Ok(_) => err(StatusCode::CONFLICT, "sandbox is not running"),
        Err(e) => fail(StatusCode::NOT_FOUND, e),
    }
}

async fn pty_bridge(a: App, id: String, socket: WebSocket) {
    toolbox_ws_bridge(a, id, "/process/pty".into(), socket).await;
}

async fn toolbox_ws_bridge(a: App, id: String, path: String, socket: WebSocket) {
    let Ok(stream) = a.connect_toolbox(&id).await else {
        return;
    };
    let Ok((upstream, _)) =
        tokio_tungstenite::client_async(format!("ws://toolbox{path}"), stream).await
    else {
        return;
    };
    let (mut down_tx, mut down_rx) = socket.split();
    let (mut up_tx, mut up_rx) = upstream.split();
    loop {
        tokio::select! {
            message = down_rx.next() => match message {
                Some(Ok(Message::Text(v))) => { if up_tx.send(tokio_tungstenite::tungstenite::Message::Text(v.as_str().into())).await.is_err() { break; } },
                Some(Ok(Message::Binary(v))) => { if up_tx.send(tokio_tungstenite::tungstenite::Message::Binary(v)).await.is_err() { break; } },
                Some(Ok(Message::Close(_))) | None | Some(Err(_)) => break,
                _ => {}
            },
            message = up_rx.next() => match message {
                Some(Ok(tokio_tungstenite::tungstenite::Message::Text(v))) => { if down_tx.send(Message::Text(v.as_str().into())).await.is_err() { break; } },
                Some(Ok(tokio_tungstenite::tungstenite::Message::Binary(v))) => { if down_tx.send(Message::Binary(v)).await.is_err() { break; } },
                Some(Ok(tokio_tungstenite::tungstenite::Message::Close(_))) | None | Some(Err(_)) => break,
                _ => {}
            }
        }
    }
}

/// Request headers that must not be forwarded to the guest.
fn hop_header(name: &str) -> bool {
    matches!(
        name,
        "authorization"
            | "host"
            | "connection"
            | "keep-alive"
            | "proxy-authorization"
            | "proxy-authenticate"
            | "te"
            | "trailer"
            | "upgrade"
    )
}

/// Streams request and response bodies between the control plane and the guest toolbox.
async fn toolbox(
    State(a): State<App>,
    AxumPath((id, path)): AxumPath<(String, String)>,
    req: Request,
) -> Response {
    require_auth!(a, req.headers());
    let m = match a.get(&id) {
        Ok(m) => m,
        Err(e) => return fail(StatusCode::NOT_FOUND, e),
    };
    if !alive(&m) || m.state == "paused" {
        return err(StatusCode::CONFLICT, "sandbox is not running");
    }
    let cx = telemetry::start(
        "toolbox.proxy",
        Some(req.headers()),
        vec![
            KeyValue::new("sandbox.id", id.clone()),
            KeyValue::new("toolbox.path", path.clone()),
        ],
    );
    let stream = match a.connect_toolbox(&id).await {
        Ok(s) => s,
        Err(e) => return err(StatusCode::BAD_GATEWAY, e),
    };
    let (parts, body) = req.into_parts();
    let (mut sender, conn) =
        match hyper::client::conn::http1::handshake::<_, Body>(TokioIo::new(stream)).await {
            Ok(x) => x,
            Err(e) => return err(StatusCode::BAD_GATEWAY, e),
        };
    tokio::spawn(async move {
        let _ = conn.await;
    });
    let uri = format!(
        "/{}{}",
        path,
        parts
            .uri
            .query()
            .map(|q| format!("?{q}"))
            .unwrap_or_default()
    );
    let mut headers = HeaderMap::new();
    for (k, v) in parts.headers.iter() {
        if !hop_header(k.as_str()) {
            headers.append(k, v.clone());
        }
    }
    headers.insert(header::HOST, HeaderValue::from_static("toolbox"));
    telemetry::inject(&cx, &mut headers);
    let mut builder = HyperRequest::builder().method(parts.method).uri(uri);
    if let Some(h) = builder.headers_mut() {
        *h = headers;
    }
    let request = match builder.body(body) {
        Ok(r) => r,
        Err(e) => return err(StatusCode::BAD_REQUEST, e),
    };
    let result = sender.send_request(request).await;
    telemetry::finish(&cx, &result);
    let upstream = match result {
        Ok(r) => r,
        Err(e) => return err(StatusCode::BAD_GATEWAY, e),
    };
    let (parts, body) = upstream.into_parts();
    let mut out = Response::builder().status(parts.status);
    for (k, v) in parts.headers.iter() {
        if !matches!(
            k.as_str(),
            "transfer-encoding" | "connection" | "keep-alive"
        ) {
            out = out.header(k, v)
        }
    }
    out.body(Body::new(body)).unwrap()
}

async fn heartbeat(a: App) {
    let Some(base) = a.args.api_url.clone() else {
        return;
    };
    loop {
        let _ = a
            .client
            .post(format!("{base}/internal/runners/heartbeat"))
            .bearer_auth(&a.args.token)
            .timeout(Duration::from_secs(5))
            .json(&a.info())
            .send()
            .await;
        tokio::time::sleep(Duration::from_secs(2)).await
    }
}

async fn watcher(a: App) {
    loop {
        tokio::time::sleep(Duration::from_secs(1)).await;
        a.reap_dead().await;
    }
}

fn firecracker_version(bin: &Path) -> String {
    std::process::Command::new(bin)
        .arg("--version")
        .output()
        .ok()
        .and_then(|o| {
            String::from_utf8_lossy(&o.stdout)
                .lines()
                .next()
                .map(|l| l.trim().to_string())
        })
        .unwrap_or_else(|| "unknown".into())
}

#[tokio::main]
async fn main() -> Result<()> {
    let argv: Vec<String> = std::env::args().collect();
    if argv.get(1).is_some_and(|a| a == "disk-serve") {
        let rest = [vec![argv[0].clone()], argv[2..].to_vec()].concat();
        return tokio::task::spawn_blocking(move || diskserve::run(rest)).await?;
    }
    let mut args = Args::parse();
    if let Some(path) = &args.token_file {
        args.token = fs::read_to_string(path)
            .with_context(|| format!("read runner token from {}", path.display()))?
            .trim()
            .to_string();
    }
    if let Some(path) = &args.s3_access_key_file {
        args.s3_access_key = Some(fs::read_to_string(path)?.trim().to_string());
    }
    if let Some(path) = &args.s3_secret_key_file {
        args.s3_secret_key = Some(fs::read_to_string(path)?.trim().to_string());
    }
    telemetry::init();
    for d in [
        args.data.join("sandboxes"),
        args.data.join("objects/snapshots"),
        args.data.join("objects/archives"),
        args.data.join("objects/hot"),
        args.data.join("images"),
        args.data.join("volumes"),
    ] {
        fs::create_dir_all(d)?
    }
    let mut items = HashMap::new();
    for e in fs::read_dir(args.data.join("sandboxes"))?.flatten() {
        let p = e.path().join("meta.json");
        if let Some(m) = fs::read(&p)
            .ok()
            .and_then(|x| serde_json::from_slice::<SandboxMeta>(&x).ok())
        {
            items.insert(m.id.clone(), m);
        }
    }
    let pools: HashMap<String, PoolRecord> = fs::read(args.data.join("pools.json"))
        .ok()
        .and_then(|data| serde_json::from_slice(&data).ok())
        .unwrap_or_default();
    let a = App {
        fc_version: Arc::new(firecracker_version(&args.firecracker)),
        args: args.clone(),
        client: Client::new(),
        items: Arc::new(RwLock::new(items)),
        pools: Arc::new(RwLock::new(pools)),
        pool_lock: Arc::new(tokio::sync::Mutex::new(())),
        locks: Default::default(),
        events: Arc::new(Mutex::new(events::Ring::new(
            Uuid::new_v4().simple().to_string(),
            10_000,
        ))),
        rw_claims: Default::default(),
        dns_tasks: Default::default(),
        admitted: Default::default(),
        net_slots: Default::default(),
        builds: Default::default(),
        template_builds: Default::default(),
        template_permits: Arc::new(tokio::sync::Semaphore::new(2)),
        spare_refills: Default::default(),
        kernel_sha: Default::default(),
    };
    a.recover().await;
    for name in a.pools.read().keys().cloned().collect::<Vec<_>>() {
        let app = a.clone();
        tokio::spawn(async move {
            if let Err(e) = replenish_pool(&app, &name).await {
                eprintln!("pool {name} replenishment failed: {e:#}");
            }
        });
    }
    let router = Router::new()
        .route("/info", get(info))
        .route("/events", get(events))
        .route("/sandboxes", get(list))
        .route("/sandboxes/{id}", put(create).get(get_sb).delete(delete_sb))
        .route("/sandboxes/{id}/actions/{action}", post(action))
        .route("/sandboxes/{id}/snapshot", post(snapshot))
        .route("/sandboxes/{id}/hot-snapshot", post(hot_snapshot))
        .route("/sandboxes/{id}/logs", get(sandbox_logs))
        .route("/sandboxes/{id}/pty", get(pty))
        .route("/sandboxes/{id}/tcp/{port}", get(tcp))
        .route("/snapshots/{name}", delete(delete_snapshot))
        .route("/pools", get(list_pools))
        .route("/pools/{name}", put(fill_pool).delete(delete_pool))
        .route("/pools/{name}/acquire", post(acquire_pool))
        .route(
            "/templates",
            get(templates::list_handler).post(templates::prebuild_handler),
        )
        .route("/templates/{id}", delete(templates::delete_handler))
        .route(
            "/images/{id}",
            get(images::get_image).delete(images::delete_image),
        )
        .route("/images/{id}/build", post(images::build_image))
        .route("/images/{id}/logs", get(images::image_logs))
        .route(
            "/volumes/{id}",
            put(volumes::put_volume)
                .get(volumes::get_volume)
                .delete(volumes::delete_volume),
        )
        .route(
            "/sandboxes/{id}/toolbox/{*path}",
            axum::routing::any(toolbox),
        )
        .with_state(a.clone());
    tokio::spawn(heartbeat(a.clone()));
    tokio::spawn(watcher(a.clone()));
    println!(
        "Rust Firecracker runner listening on {} ({}, jailer={})",
        args.listen,
        a.fc_version,
        a.jailed()
    );
    let listener = TcpListener::bind(args.listen).await?;
    axum::serve(listener, router)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await?;
    telemetry::shutdown();
    Ok(())
}

impl App {
    /// Rebuild in-memory runtime state for VMs that survived a runner restart.
    async fn recover(&self) {
        let live: Vec<SandboxMeta> = self
            .items
            .read()
            .values()
            .filter(|m| alive(m))
            .cloned()
            .collect();
        let mut namespaces = HashSet::new();
        for m in &live {
            for v in m.spec.volumes.iter().filter(|v| !v.read_only) {
                self.rw_claims.lock().insert(v.id.clone(), m.id.clone());
            }
            let host = if legacy_network(m) {
                Some(legacy_tap_addrs(&m.id).1)
            } else if let (Some(index), false) = (m.net_index, m.spec.network_block_all) {
                self.net_slots.lock().claim(index, &m.id);
                namespaces.insert(netns::names(&m.id).netns);
                Some(netns::link_addrs(index).0)
            } else {
                None
            };
            if let (Some(host), false) = (host, m.spec.network_allow_domains.is_empty())
                && let Err(e) = self.start_dns(&m.id, &m.spec, host).await
            {
                eprintln!("restart DNS policy for {}: {e:#}", m.id);
            }
        }
        // Namespaces of VMs that died while the runner was down; their chains were removed by
        // the dead-VM reaper or are recreated from scratch on the next start.
        for entry in fs::read_dir("/run/netns").into_iter().flatten().flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if name.starts_with("msb") && !namespaces.contains(&name) {
                let _ = self.sh("ip", &["netns", "del", &name]).await;
            }
        }
        // Unfinished builds from a previous process can never complete.
        images::fail_interrupted_builds(self);
        let app = self.clone();
        tokio::task::spawn_blocking(move || app.gc_disk_caches());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_and_namespaced_layouts_are_told_apart() {
        let (tap, host, guest) = legacy_tap_addrs("env_0123456789abcdef");
        assert!(tap.starts_with("meld") && tap.len() <= 15);
        assert_eq!(host.octets()[..3], guest.octets()[..3]);
        let mut m: SandboxMeta = serde_json::from_value(json!({
            "id": "env_0123456789abcdef", "backend": "firecracker", "state": "running",
            "spec": {}, "created_at": 0.0, "tap": tap}))
        .unwrap();
        assert!(legacy_network(&m));
        assert_eq!(forward_chain(&m), net_chain(&m.id));
        m.tap = Some(netns::names(&m.id).host_dev);
        assert!(!legacy_network(&m));
        assert_eq!(forward_chain(&m), netns::names(&m.id).forward_chain);
        assert_eq!(m.net_index, None); // old meta.json files load without the field
    }

    #[test]
    fn pool_members_use_environment_ids() {
        let id = pool_member_id();
        assert!(id.starts_with("env_") && id.len() == 20);
        assert!(id[4..].chars().all(|c| c.is_ascii_hexdigit()));
        assert!(valid_id(&id));
        assert!(!valid_id("../x") && !valid_id(""));
    }

    #[test]
    fn guest_devices_follow_root() {
        assert_eq!(guest_dev(0), "/dev/vdb");
        assert_eq!(guest_dev(2), "/dev/vdd");
    }

    #[test]
    fn manifest_compatibility() {
        let m = HotManifest {
            format_version: HOT_SNAPSHOT_FORMAT,
            firecracker_version: "Firecracker v1.17.0".into(),
            kernel_sha256: "abc".into(),
            jailer: true,
            disk: "rootfs.ext4".into(),
            volumes: vec![],
            sandbox_id: "env_1".into(),
            vcpu_count: 1,
            mem_size_mib: 256,
            created_at: 0.0,
        };
        assert_eq!(m.incompatibility("Firecracker v1.17.0", "abc", true), None);
        assert!(
            m.incompatibility("Firecracker v1.18.0", "abc", true)
                .is_some()
        );
        assert!(
            m.incompatibility("Firecracker v1.17.0", "def", true)
                .is_some()
        );
        assert!(
            m.incompatibility("Firecracker v1.17.0", "abc", false)
                .is_some()
        );
        let json = serde_json::to_string(&m).unwrap();
        assert_eq!(serde_json::from_str::<HotManifest>(&json).unwrap(), m);
        let old = HotManifest {
            format_version: 1,
            ..m
        };
        assert!(
            old.incompatibility("Firecracker v1.17.0", "abc", true)
                .unwrap()
                .contains("network namespaces")
        );
    }

    #[test]
    fn http_errors_keep_status() {
        let e = http_error(StatusCode::CONFLICT, "busy");
        assert_eq!(
            fail(StatusCode::BAD_REQUEST, e).status(),
            StatusCode::CONFLICT
        );
        assert_eq!(
            fail(StatusCode::BAD_REQUEST, anyhow!("x")).status(),
            StatusCode::BAD_REQUEST
        );
        assert!(hop_header("authorization") && !hop_header("traceparent"));
    }
}
