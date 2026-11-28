//! Template snapshots: start sandboxes by restoring a pre-booted VM.
//!
//! A template is a full Firecracker snapshot (state, memory, disk) of a freshly booted VM of one
//! *shape*: image (or default root filesystem), vCPUs, memory and whether it has a NIC. The first
//! start of a shape cold boots and builds the template in the background with a hidden
//! `build_…` VM. Later first starts copy the template disk, restore the snapshot into the
//! sandbox's own jail and network namespace — both use fixed in-VM paths and addressing (see
//! [`crate::netns`]) — and then let the guest toolbox apply the sandbox's identity
//! (`POST /system/reconfigure`: clock, entropy, hostname, resolvers, environment, root size).
//! Any failure falls back to a cold boot.
//!
//! Restores need the jailer: the snapshot records the disk and vsock socket paths, which are
//! the same inside every jail but would collide outside one. Guest memory is mapped from the
//! template's memory file (`File` backend, MAP_PRIVATE through a hard link), so clones of one
//! template share its page cache.

use crate::{App, BUILD_PREFIX, cow, link_or_copy, netns, now, pid_start, reflink_copy};
use anyhow::{Context, Result, anyhow};
use axum::{
    Json,
    extract::{Path as AxumPath, State},
    http::{HeaderMap, Method, StatusCode},
    response::{IntoResponse, Response},
};
use meld_sandbox_common::{Phases, SandboxMeta, SandboxSpec};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::Read,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use uuid::Uuid;

/// Version of the template directory layout.
pub const FORMAT: u64 = 1;
/// Written last; a template directory without it is incomplete.
const READY: &str = "template.json";
const GIB: f64 = 1024.0 * 1024.0 * 1024.0;

/// Everything a restored VM inherits from its template.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Key {
    /// `image:<id>` or `rootfs:<size>:<mtime>:<mtime ns>` of the default root filesystem.
    pub base: String,
    pub cpu: u32,
    pub mem_mib: u64,
    pub network: bool,
    pub firecracker: String,
    pub kernel_sha256: String,
}

impl Key {
    pub fn id(&self) -> String {
        let digest = Sha256::digest(serde_json::to_vec(self).unwrap_or_default());
        format!("tpl{}", &hex::encode(digest)[..16])
    }
    fn image(&self) -> Option<&str> {
        self.base.strip_prefix("image:")
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Manifest {
    pub format: u64,
    pub key: Key,
    /// Size of the template's root disk; clones are grown from here online.
    pub disk_bytes: u64,
    pub created_at: f64,
    pub build_ms: f64,
}

/// Whether a spec may start from a template at all (independent of runner configuration).
pub fn eligible(id: &str, spec: &SandboxSpec) -> bool {
    !id.starts_with(BUILD_PREFIX)
        && spec.layers.is_empty()
        && spec.copy_from.is_none()
        && spec.volumes.is_empty()
}

fn host_entropy() -> Result<String> {
    let mut bytes = [0u8; 64];
    fs::File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(hex::encode(bytes))
}

impl App {
    fn templates_dir(&self) -> PathBuf {
        self.args.data.join("templates")
    }
    fn template_dir(&self, tid: &str) -> PathBuf {
        self.templates_dir().join(tid)
    }

    /// Template shape for a sandbox's first start, or `None` when restores cannot apply.
    pub(crate) async fn template_key(&self, id: &str, spec: &SandboxSpec) -> Option<Key> {
        if !self.args.templates || !self.jailed() || !eligible(id, spec) {
            return None;
        }
        let base = match &spec.image {
            Some(image) => format!("image:{image}"),
            None => {
                let md = fs::metadata(&self.args.rootfs).ok()?;
                format!("rootfs:{}:{}:{}", md.len(), md.mtime(), md.mtime_nsec())
            }
        };
        Some(Key {
            base,
            cpu: spec.cpu,
            mem_mib: (spec.memory * 1024.0) as u64,
            network: !spec.network_block_all,
            firecracker: self.fc_version.to_string(),
            kernel_sha256: self.kernel_sha256().await.ok()?,
        })
    }

    /// A complete template for `key`, marking it as recently used.
    pub(crate) fn ready_template(&self, key: &Key) -> Option<Manifest> {
        let marker = self.template_dir(&key.id()).join(READY);
        let manifest: Manifest = serde_json::from_slice(&fs::read(&marker).ok()?).ok()?;
        if manifest.format != FORMAT || &manifest.key != key {
            return None;
        }
        if let Ok(f) = fs::File::options().append(true).open(&marker) {
            let _ = f.set_modified(SystemTime::now()); // LRU clock for eviction
        }
        Some(manifest)
    }

    /// Build the template for `key` in the background unless it exists or is being built.
    pub(crate) fn ensure_template(&self, key: Key) {
        if self.ready_template(&key).is_some() || !self.template_builds.lock().insert(key.id()) {
            return;
        }
        let app = self.clone();
        tokio::spawn(async move {
            let _permit = app.template_permits.acquire().await;
            let tid = key.id();
            match app.build_template(&key).await {
                Ok(ms) => println!("template {tid} ({}) built in {ms:.0} ms", key.base),
                Err(e) => eprintln!("template {tid} ({}): {e:#}", key.base),
            }
            app.template_builds.lock().remove(&tid);
        });
    }

    /// Boot a hidden VM of the template's shape, capture it, and publish the template.
    async fn build_template(&self, key: &Key) -> Result<f64> {
        let started = Instant::now();
        let tid = key.id();
        let suffix = &Uuid::new_v4().simple().to_string()[..8];
        let vm = format!("{BUILD_PREFIX}{tid}_{suffix}");
        let cow = self.cow_enabled();
        let source_size = match key.image() {
            // Never download a remote image to build its template: the build VM's disk is lazy.
            Some(image) if cow && !self.image_file(image).exists() => {
                self.remote_image_index(image)
                    .await?
                    .ok_or_else(|| anyhow!("image {image} is not available"))?
                    .size
            }
            Some(image) => fs::metadata(self.image_disk(image).await?)?.len(),
            None => fs::metadata(&self.args.rootfs)?.len(),
        };
        let spec = SandboxSpec {
            cpu: key.cpu,
            memory: key.mem_mib as f64 / 1024.0,
            // Just above the source so float rounding never undercuts it; clones grow online.
            disk: (source_size + (1 << 20)) as f64 / GIB,
            image: key.image().map(str::to_string),
            network_block_all: !key.network,
            ..Default::default()
        };
        let name = format!("tpl-{tid}-{suffix}");
        let staging = self.templates_dir().join(format!(".{tid}.{suffix}"));
        let built: Result<u64> = async {
            fs::create_dir_all(self.templates_dir())?;
            self.create(&vm, spec).await?;
            self.start(&vm).await?;
            // Settle: flush boot-time writes and fault in the toolbox's exec path once.
            self.guest_sync(&vm).await?;
            self.guest_exec(&vm, "true", 10.0, &Default::default())
                .await?;
            if cow {
                return self.capture_cow_template(&vm, &staging).await;
            }
            self.hot_snapshot(&vm, Some(name.clone())).await?;
            fs::rename(self.hot_dir(&name), &staging).context("move snapshot into templates")?;
            Ok(fs::metadata(staging.join("rootfs.ext4"))?.len())
        }
        .await;
        let _ = self.delete(&vm).await;
        let disk_bytes = match built {
            Ok(bytes) => bytes,
            Err(e) => {
                let _ = fs::remove_dir_all(self.hot_dir(&name));
                let _ = fs::remove_dir_all(&staging);
                return Err(e);
            }
        };
        let build_ms = started.elapsed().as_secs_f64() * 1000.0;
        let manifest = Manifest {
            format: FORMAT,
            key: key.clone(),
            disk_bytes,
            created_at: now(),
            build_ms,
        };
        crate::atomic_json(&staging.join(READY), &manifest)?;
        let dir = self.template_dir(&tid);
        let _ = fs::remove_dir_all(&dir);
        fs::rename(&staging, &dir)?;
        self.evict_templates();
        if !cow {
            self.refill_spares(&tid);
        }
        Ok(build_ms)
    }

    /// Capture a running build VM as a copy-on-write template: Firecracker state and memory,
    /// and the VM's disk as overlay + base reference. Nothing is flattened, so a template of a
    /// lazily fetched image never pulls the whole image, and clones copy only the overlay.
    async fn capture_cow_template(&self, vm: &str, staging: &Path) -> Result<u64> {
        let m = self.get(vm)?;
        fs::create_dir_all(staging)?;
        self.fc(vm, Method::PATCH, "/vm", json!({"state": "Paused"}))
            .await?;
        self.sync_mounted_disk(&m)?;
        // Firecracker writes snapshot files inside its chroot; move them out afterwards.
        let jail = self.jail_root(vm).join("snapshot");
        let _ = fs::remove_dir_all(&jail);
        fs::create_dir_all(&jail)?;
        std::os::unix::fs::chown(
            &jail,
            Some(self.args.jailer_uid),
            Some(self.args.jailer_gid),
        )?;
        self.fc(
            vm,
            Method::PUT,
            "/snapshot/create",
            json!({"snapshot_type": "Full", "snapshot_path": "/snapshot/state",
                   "mem_file_path": "/snapshot/memory"}),
        )
        .await?;
        link_or_copy(&jail.join("state"), &staging.join("state")).await?;
        link_or_copy(&jail.join("memory"), &staging.join("memory")).await?;
        let (from, to) = (self.sb(vm), staging.join("disk"));
        tokio::task::spawn_blocking(move || cow::fork(&from, &to)).await??;
        Ok(fs::metadata(staging.join("disk").join(cow::OVERLAY))?.len())
    }

    fn spares_dir(&self, tid: &str) -> PathBuf {
        self.template_dir(tid).join("spares")
    }

    /// Move a pre-copied template disk to `dst`. Spares live on the same filesystem as jails,
    /// so this is a rename; concurrent starts can never take the same spare.
    fn take_spare(&self, tid: &str, dst: &std::path::Path) -> bool {
        for entry in fs::read_dir(self.spares_dir(tid))
            .into_iter()
            .flatten()
            .flatten()
        {
            let path = entry.path();
            if path.extension().is_some_and(|e| e == "ext4") && fs::rename(&path, dst).is_ok() {
                return true;
            }
        }
        false
    }

    /// Keep `MELD_SANDBOX_TEMPLATE_SPARE_DISKS` copies of a template's disk ready, so restores
    /// do not copy the disk on the critical path (no RAM is held, unlike warm pools).
    pub(crate) fn refill_spares(&self, tid: &str) {
        let want = if self.cow_enabled() {
            0 // clones overlay the template disk instead of copying it
        } else {
            self.args.template_spare_disks
        };
        if want == 0 || !self.spare_refills.lock().insert(tid.to_string()) {
            return;
        }
        let app = self.clone();
        let tid = tid.to_string();
        tokio::spawn(async move {
            let dir = app.spares_dir(&tid);
            let source = app.template_dir(&tid).join("rootfs.ext4");
            let ready = |dir: &PathBuf| {
                fs::read_dir(dir)
                    .into_iter()
                    .flatten()
                    .flatten()
                    .filter(|e| e.path().extension().is_some_and(|x| x == "ext4"))
                    .count()
            };
            while fs::create_dir_all(&dir).is_ok() && source.exists() && ready(&dir) < want {
                let name = Uuid::new_v4().simple().to_string();
                let partial = dir.join(format!("{name}.partial"));
                if reflink_copy(&source, &partial).await.is_err()
                    || fs::rename(&partial, dir.join(format!("{name}.ext4"))).is_err()
                {
                    let _ = fs::remove_file(&partial);
                    break;
                }
            }
            app.spare_refills.lock().remove(&tid);
        });
    }

    /// Restore a never-started sandbox from `t` into its own jail and network namespace.
    /// The caller cleans up and cold boots on error.
    pub(crate) async fn start_from_template(
        &self,
        m: &mut SandboxMeta,
        t: &Manifest,
        phases: &mut Phases,
    ) -> Result<()> {
        let id = m.id.clone();
        let tid = t.key.id();
        let dir = self.template_dir(&tid);
        // Disk: a copy-on-write overlay over the template's disk (nothing copied), or a
        // pre-copied spare / fresh copy; either way enlarged to the requested size and grown
        // online by the guest.
        let requested = (m.spec.disk * GIB) as u64;
        let grow = requested > t.disk_bytes;
        if self.cow_enabled() {
            let captured = dir.join("disk");
            if captured.join(cow::INDEX).exists() {
                self.fork_cow_disk(&captured, &id, requested).await?;
            } else {
                // A template captured as a plain disk (built without copy-on-write).
                let (base, index) = self.local_base(&dir.join("rootfs.ext4")).await?;
                self.create_cow_disk(&id, Some(&base), &index, requested)
                    .await?;
            }
            m.cow = true;
        } else {
            if !self.take_spare(&tid, &self.disk(&id)) {
                reflink_copy(&dir.join("rootfs.ext4"), &self.disk(&id)).await?;
            }
            self.refill_spares(&tid);
            if grow {
                fs::OpenOptions::new()
                    .write(true)
                    .open(self.disk(&id))?
                    .set_len(requested)?;
            }
        }
        phases.mark("disk");
        // Hard links keep one copy of the memory file in the page cache for all clones.
        let staging = self.jail_root(&id).join("snapshot");
        let _ = fs::remove_dir_all(&staging);
        fs::create_dir_all(&staging)?;
        link_or_copy(&dir.join("state"), &staging.join("state")).await?;
        link_or_copy(&dir.join("memory"), &staging.join("memory")).await?;
        phases.mark("link_snapshot");
        let network = self.setup_network(m).await?;
        if network != t.key.network {
            return Err(anyhow!("template network mismatch"));
        }
        self.save(m)?;
        phases.mark("network");
        if m.cow {
            self.mount_disk(m).await?;
            self.save(m)?;
            phases.mark("mount_disk");
        }
        let netns_path = network.then(|| netns::netns_path(&netns::names(&id).netns));
        let pid = self.spawn_vmm(&id, netns_path.as_deref()).await?;
        m.pid = Some(pid);
        m.pid_starttime = pid_start(pid);
        m.state = "starting".into();
        self.save(m)?;
        phases.mark("spawn");
        self.apply_cgroup(m, pid).await?;
        self.fc(
            &id,
            Method::PUT,
            "/snapshot/load",
            json!({
                "snapshot_path": "/snapshot/state",
                "mem_backend": {"backend_path": "/snapshot/memory", "backend_type": "File"},
                "enable_diff_snapshots": false,
                "resume_vm": true,
            }),
        )
        .await?;
        phases.mark("load");
        if grow {
            // Re-reads the backing file size and notifies the guest of the new capacity.
            self.fc(
                &id,
                Method::PATCH,
                "/drives/rootfs",
                json!({
                    "drive_id": "rootfs",
                    "path_on_host": self.drive_path(&id, "rootfs.ext4"),
                }),
            )
            .await?;
        }
        phases.mark("drive_resize");
        let deadline = Instant::now() + Duration::from_secs(5);
        while !self.toolbox_health(m).await {
            if Instant::now() > deadline || !crate::alive(m) {
                return Err(anyhow!("restored toolbox did not answer"));
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        phases.mark("toolbox");
        let nameservers: Vec<String> = if !network {
            vec![]
        } else if m.spec.network_allow_domains.is_empty() {
            self.dns_servers().split(',').map(str::to_string).collect()
        } else {
            vec![netns::GATEWAY.to_string()]
        };
        let time_ns = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos() as u64;
        self.toolbox_json(
            &id,
            Method::POST,
            "/system/reconfigure",
            Some(json!({
                "hostname": format!("sandbox-{}", &id[..id.len().min(8)]),
                "env": m.spec.env,
                "nameservers": nameservers,
                "time_ns": time_ns,
                "entropy_hex": host_entropy()?,
                "grow_root": grow,
            })),
            &Default::default(),
        )
        .await
        .context("reconfigure restored guest")?;
        phases.mark("reconfigure");
        m.state = "running".into();
        Ok(())
    }

    pub(crate) fn list_templates(&self) -> Vec<serde_json::Value> {
        let mut out = vec![];
        for entry in fs::read_dir(self.templates_dir())
            .into_iter()
            .flatten()
            .flatten()
        {
            let path = entry.path().join(READY);
            let Ok(data) = fs::read(&path) else { continue };
            let Ok(m) = serde_json::from_slice::<Manifest>(&data) else {
                continue;
            };
            let bytes: u64 = walkdir::WalkDir::new(entry.path())
                .into_iter()
                .flatten()
                .filter_map(|f| f.metadata().ok())
                .filter(|md| md.is_file())
                .map(|md| md.blocks() * 512)
                .sum();
            let spares = fs::read_dir(self.spares_dir(&m.key.id()))
                .into_iter()
                .flatten()
                .flatten()
                .filter(|e| e.path().extension().is_some_and(|x| x == "ext4"))
                .count();
            let used = fs::metadata(&path)
                .and_then(|md| md.modified())
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_secs_f64());
            out.push(
                json!({"id": m.key.id(), "key": m.key, "disk_bytes": m.disk_bytes,
                            "bytes": bytes, "spare_disks": spares, "created_at": m.created_at,
                            "build_ms": m.build_ms, "last_used": used}),
            );
        }
        out
    }

    pub(crate) fn delete_template(&self, tid: &str) -> bool {
        // Running clones keep their hard links, so removal never affects them.
        tid.starts_with("tpl") && fs::remove_dir_all(self.template_dir(tid)).is_ok()
    }

    /// Remove every template built from `base` (e.g. when an image is deleted).
    pub(crate) fn delete_templates_for(&self, base: &str) {
        for t in self.list_templates() {
            if t["key"]["base"] == base
                && let Some(tid) = t["id"].as_str()
            {
                self.delete_template(tid);
            }
        }
    }

    /// Keep the template cache under `MELD_SANDBOX_TEMPLATE_CACHE_GIB`, least recently used first.
    fn evict_templates(&self) {
        let mut templates = self.list_templates();
        templates.sort_by(|a, b| {
            a["last_used"]
                .as_f64()
                .partial_cmp(&b["last_used"].as_f64())
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        let limit = (self.args.template_cache_gib * GIB) as u64;
        let mut total: u64 = templates.iter().filter_map(|t| t["bytes"].as_u64()).sum();
        for t in templates {
            if total <= limit {
                break;
            }
            if let Some(tid) = t["id"].as_str()
                && self.delete_template(tid)
            {
                total = total.saturating_sub(t["bytes"].as_u64().unwrap_or(0));
                println!("evicted template {tid}");
            }
        }
    }
}

pub async fn list_handler(State(a): State<App>, headers: HeaderMap) -> Response {
    require_auth!(a, headers);
    Json(a.list_templates()).into_response()
}

/// Build the template for a spec ahead of its first sandbox (e.g. after an image build).
pub async fn prebuild_handler(
    State(a): State<App>,
    headers: HeaderMap,
    Json(spec): Json<SandboxSpec>,
) -> Response {
    require_auth!(a, headers);
    match a.template_key("prebuild", &spec).await {
        Some(key) => {
            let id = key.id();
            let ready = a.ready_template(&key).is_some();
            if !ready {
                a.ensure_template(key);
            }
            (
                StatusCode::ACCEPTED,
                Json(json!({"id": id, "ready": ready})),
            )
                .into_response()
        }
        None => crate::err(
            StatusCode::CONFLICT,
            "templates need the jailer and a spec without layers, forks or volumes",
        ),
    }
}

pub async fn delete_handler(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    a.delete_template(&id);
    Json(json!({"id": id, "state": "absent"})).into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key() -> Key {
        Key {
            base: "image:img_1".into(),
            cpu: 1,
            mem_mib: 512,
            network: true,
            firecracker: "Firecracker v1.17.0".into(),
            kernel_sha256: "abc".into(),
        }
    }

    #[test]
    fn template_ids_follow_every_key_field() {
        let k = key();
        assert_eq!(k.id(), key().id());
        assert!(k.id().starts_with("tpl") && k.id().len() == 19);
        for changed in [
            Key { cpu: 2, ..key() },
            Key {
                mem_mib: 1024,
                ..key()
            },
            Key {
                network: false,
                ..key()
            },
            Key {
                kernel_sha256: "def".into(),
                ..key()
            },
            Key {
                firecracker: "Firecracker v1.18.0".into(),
                ..key()
            },
            Key {
                base: "image:img_2".into(),
                ..key()
            },
        ] {
            assert_ne!(changed.id(), k.id());
        }
        assert_eq!(k.image(), Some("img_1"));
        assert_eq!(
            Key {
                base: "rootfs:1:2:3".into(),
                ..key()
            }
            .image(),
            None
        );
    }

    #[test]
    fn only_fresh_image_or_rootfs_sandboxes_are_eligible() {
        let spec = SandboxSpec::default();
        assert!(eligible("env_1", &spec));
        assert!(!eligible("build_x", &spec));
        assert!(!eligible(
            "env_1",
            &SandboxSpec {
                copy_from: Some("env_0".into()),
                ..spec.clone()
            }
        ));
        assert!(!eligible(
            "env_1",
            &SandboxSpec {
                layers: vec!["snap".into()],
                ..spec.clone()
            }
        ));
        let volume = meld_sandbox_common::VolumeMount {
            id: "vol_1".into(),
            path: "/data".into(),
            read_only: true,
            size: Some(1.0),
        };
        assert!(!eligible(
            "env_1",
            &SandboxSpec {
                volumes: vec![volume],
                ..spec
            }
        ));
    }

    #[test]
    fn entropy_is_fresh_hex() {
        let a = host_entropy().unwrap();
        assert_eq!(a.len(), 128);
        assert_ne!(a, host_entropy().unwrap());
    }
}
