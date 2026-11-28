//! Root disks as copy-on-write overlays over shared, chunked bases (see [`crate::cow`]).
//!
//! Sandboxes created from the default root filesystem, an image, a cold snapshot or a template
//! get a *cow* disk: nothing is copied at creation; the VM's disk path is a FUSE mount served by
//! a detached `disk-serve` process while the VM runs. A base is any ext4 file on the data
//! filesystem (hard-linked into each disk directory, so deleting an image or template never
//! breaks a sandbox), or — for images that only exist in object storage — an index whose chunks
//! are fetched on demand. Operations that need a plain file (cold and hot snapshots, archives,
//! forks of running VMs) read the disk through its mount or flatten it offline.

use crate::{App, alive, atomic_json, cow, diskserve, http_error, pid_start, reflink_copy};
use anyhow::{Context, Result, anyhow};
use axum::http::StatusCode;
use meld_sandbox_common::SandboxMeta;
use nix::sys::signal::{Signal, kill};
use nix::unistd::Pid;
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    process::Stdio,
    time::{Duration, Instant},
};
use tokio::process::Command;

impl App {
    /// Copy-on-write disks need FUSE; without it sandboxes keep plain-file disks.
    pub(crate) fn cow_enabled(&self) -> bool {
        self.args.cow_disks && Path::new("/dev/fuse").exists()
    }
    pub(crate) fn chunk_cache(&self) -> PathBuf {
        self.args.data.join("chunks")
    }
    fn disk_server_alive(&self, m: &SandboxMeta) -> bool {
        m.disk_pid
            .zip(m.disk_pid_start)
            .is_some_and(|(p, s)| pid_start(p) == Some(s))
    }

    /// A base for a local ext4 file: a hard-linkable path on the data filesystem and its index.
    pub(crate) async fn local_base(&self, source: &Path) -> Result<(PathBuf, cow::Index)> {
        let md = fs::metadata(source).with_context(|| format!("base {}", source.display()))?;
        let identity = format!(
            "{}:{}:{}:{}",
            fs::canonicalize(source)?.display(),
            md.len(),
            md.mtime(),
            md.mtime_nsec()
        );
        let key = hex::encode(&Sha256::digest(identity.as_bytes())[..12]);
        let _lock = self.lock(&format!("base:{key}")).await;
        let bases = self.args.data.join("bases");
        let indexes = self.args.data.join("indexes");
        fs::create_dir_all(&bases)?;
        fs::create_dir_all(&indexes)?;
        // Disks hard-link their base, which only works within one mount: link the source into
        // the data directory, or import a copy once (e.g. from the read-only assets mount).
        let base = bases.join(format!("{key}.ext4"));
        if !base.exists() && fs::hard_link(source, &base).is_err() {
            let partial = bases.join(format!("{key}.partial"));
            reflink_copy(source, &partial).await?;
            fs::rename(&partial, &base)?;
        }
        let index_path = indexes.join(format!("{key}.json"));
        if let Some(index) = fs::read(&index_path)
            .ok()
            .and_then(|d| serde_json::from_slice::<cow::Index>(&d).ok())
        {
            return Ok((base, index));
        }
        let path = base.clone();
        let index = tokio::task::spawn_blocking(move || cow::build_index(&path, |_, _, _| Ok(())))
            .await??;
        atomic_json(&index_path, &index)?;
        Ok((base, index))
    }

    /// Index of an image that exists only in object storage (chunks fetched on demand).
    pub(crate) async fn remote_image_index(&self, image: &str) -> Result<Option<cow::Index>> {
        Ok(self
            .object_get_json(&format!("images/{image}.index.json"))
            .await?
            .and_then(|v| serde_json::from_value(v).ok()))
    }

    /// Upload the chunks of a local image and its index, so other runners can start it lazily.
    pub(crate) async fn publish_image_chunks(
        &self,
        image: &str,
        path: &Path,
    ) -> Result<cow::Index> {
        let args = self.args.clone();
        let path = path.to_path_buf();
        let handle = tokio::runtime::Handle::current();
        let index = tokio::task::spawn_blocking(move || {
            let client = reqwest::Client::new();
            let objects = crate::objects::Objects {
                args: &args,
                client: &client,
            };
            cow::build_index(&path, |_, hash, data| {
                let key = format!("chunks/{hash}");
                handle.block_on(async {
                    // Content-addressed: an existing chunk is identical.
                    if !objects.exists(&key).await.unwrap_or(false) {
                        objects.put_bytes(&key, data.to_vec()).await?;
                    }
                    Ok(())
                })
            })
        })
        .await??;
        self.object_put_json(
            &format!("images/{image}.index.json"),
            &serde_json::to_value(&index)?,
        )
        .await?;
        Ok(index)
    }

    /// Create a cow disk for `id` of `size` bytes over `index` (and its local `base`, if any).
    pub(crate) async fn create_cow_disk(
        &self,
        id: &str,
        base: Option<&Path>,
        index: &cow::Index,
        size: u64,
    ) -> Result<()> {
        let (dir, index, base) = (self.sb(id), index.clone(), base.map(Path::to_path_buf));
        tokio::task::spawn_blocking(move || cow::create(&dir, &index, base.as_deref(), size))
            .await??;
        self.disk_placeholder(id)
    }

    /// The (empty) regular file the disk is mounted on.
    fn disk_placeholder(&self, id: &str) -> Result<()> {
        let path = self.disk(id);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let _ = fs::remove_file(&path);
        fs::File::create(&path)?;
        Ok(())
    }

    /// Fork a stopped cow disk: the new disk shares the base and copies only the overlay.
    /// `src` is a stopped sandbox's directory or a template's captured disk.
    pub(crate) async fn fork_cow_disk(&self, src: &Path, dst: &str, size: u64) -> Result<()> {
        let (from, to) = (src.to_path_buf(), self.sb(dst));
        tokio::task::spawn_blocking(move || -> Result<()> {
            cow::fork(&from, &to)?;
            let overlay = fs::OpenOptions::new()
                .write(true)
                .open(to.join(cow::OVERLAY))?;
            if size > overlay.metadata()?.len() {
                overlay.set_len(size)?;
            }
            Ok(())
        })
        .await??;
        self.disk_placeholder(dst)
    }

    /// Make the disk server persist its written-block bitmap (FSYNC through the mount).
    pub(crate) fn sync_mounted_disk(&self, m: &SandboxMeta) -> Result<()> {
        if m.cow && self.disk_server_alive(m) {
            fs::File::open(self.disk(&m.id))?.sync_all()?;
        }
        Ok(())
    }

    /// Start the disk server for a cow sandbox and wait until its disk is mounted.
    pub(crate) async fn mount_disk(&self, m: &mut SandboxMeta) -> Result<()> {
        if !m.cow || self.disk_server_alive(m) {
            return Ok(());
        }
        let dir = self.sb(&m.id);
        let _ = fs::remove_file(dir.join(diskserve::READY));
        self.disk_placeholder(&m.id)?;
        let (uid, gid) = if self.jailed() {
            (self.args.jailer_uid, self.args.jailer_gid)
        } else {
            (0, 0)
        };
        let log = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(dir.join("disk-server.log"))?;
        let child = Command::new(std::env::current_exe()?)
            .arg("disk-serve")
            .arg("--dir")
            .arg(&dir)
            .arg("--mount")
            .arg(self.disk(&m.id))
            .arg("--cache")
            .arg(self.chunk_cache())
            .args(["--uid", &uid.to_string(), "--gid", &gid.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::from(log.try_clone()?))
            .stderr(Stdio::from(log))
            .process_group(0) // survives the runner, like the VMs it serves
            .spawn()
            .context("spawn disk server")?;
        let pid = child
            .id()
            .ok_or_else(|| anyhow!("disk server has no pid"))?;
        drop(child);
        let deadline = Instant::now() + Duration::from_secs(10);
        while !dir.join(diskserve::READY).exists() {
            if Instant::now() > deadline || pid_start(pid).is_none() {
                let _ = kill(Pid::from_raw(pid as i32), Signal::SIGKILL);
                let tail = fs::read_to_string(dir.join("disk-server.log")).unwrap_or_default();
                let tail = &tail[tail.len().saturating_sub(1000)..];
                return Err(anyhow!("disk server did not start: {tail}"));
            }
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
        m.disk_pid = Some(pid);
        m.disk_pid_start = pid_start(pid);
        Ok(())
    }

    /// Unmount a cow disk and wait for its server to persist and exit. Idempotent.
    pub(crate) async fn unmount_disk(&self, m: &SandboxMeta) {
        if !m.cow {
            return;
        }
        let _ = nix::mount::umount2(&self.disk(&m.id), nix::mount::MntFlags::MNT_DETACH);
        if let Some(pid) = m.disk_pid.filter(|_| self.disk_server_alive(m)) {
            for _ in 0..250 {
                if !self.disk_server_alive(m) {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            let _ = kill(Pid::from_raw(pid as i32), Signal::SIGKILL);
        }
    }

    /// Write the sandbox's disk to `dest` as a plain sparse file.
    pub(crate) async fn copy_disk(&self, m: &SandboxMeta, dest: &Path) -> Result<()> {
        if !m.cow || self.disk_server_alive(m) {
            // Plain files, and mounted cow disks (writes reach the overlay immediately).
            return reflink_copy(&self.disk(&m.id), dest).await;
        }
        let (dir, cache, dest) = (self.sb(&m.id), self.chunk_cache(), dest.to_path_buf());
        let fetch = diskserve::fetcher(self.args.clone());
        tokio::task::spawn_blocking(move || cow::CowDisk::open(&dir, &cache, fetch)?.flatten(&dest))
            .await?
    }

    /// Turn a stopped cow sandbox into one with a plain-file disk (e.g. before archiving).
    pub(crate) async fn uncow(&self, m: &mut SandboxMeta) -> Result<()> {
        if !m.cow {
            return Ok(());
        }
        if alive(m) || self.disk_server_alive(m) {
            return Err(http_error(StatusCode::CONFLICT, "disk is still in use"));
        }
        let flat = self.sb(&m.id).join("rootfs.flat");
        self.copy_disk(m, &flat).await?;
        fs::rename(&flat, self.disk(&m.id))?;
        self.drop_cow_files(m);
        Ok(())
    }

    /// Forget a stopped sandbox's cow disk (its plain-file disk is about to be replaced).
    pub(crate) fn drop_cow_files(&self, m: &mut SandboxMeta) {
        for name in [
            cow::INDEX,
            cow::OVERLAY,
            cow::BITMAP,
            cow::BASE,
            diskserve::READY,
        ] {
            let _ = fs::remove_file(self.sb(&m.id).join(name));
        }
        m.cow = false;
        m.disk_pid = None;
        m.disk_pid_start = None;
    }

    /// Drop bases no disk or source links to any more, and keep the chunk cache under
    /// `MELD_SANDBOX_CHUNK_CACHE_GIB` (least recently used first; object storage has every chunk).
    pub(crate) fn gc_disk_caches(&self) {
        let idle = |md: &fs::Metadata| {
            md.modified()
                .ok()
                .and_then(|t| t.elapsed().ok())
                .is_some_and(|age| age > Duration::from_secs(600))
        };
        for entry in fs::read_dir(self.args.data.join("bases"))
            .into_iter()
            .flatten()
            .flatten()
        {
            if let Ok(md) = entry.metadata()
                && md.nlink() == 1
                && idle(&md)
            {
                let _ = fs::remove_file(entry.path());
            }
        }
        let mut chunks: Vec<(i64, u64, PathBuf)> = walkdir::WalkDir::new(self.chunk_cache())
            .into_iter()
            .flatten()
            .filter_map(|e| {
                let md = e.metadata().ok()?;
                md.is_file()
                    .then(|| (md.atime(), md.blocks() * 512, e.into_path()))
            })
            .collect();
        let limit = (self.args.chunk_cache_gib * 1024f64.powi(3)) as u64;
        let mut total: u64 = chunks.iter().map(|c| c.1).sum();
        chunks.sort();
        for (_, bytes, path) in chunks {
            if total <= limit {
                break;
            }
            if fs::remove_file(path).is_ok() {
                total -= bytes;
            }
        }
    }

    pub(crate) fn disk_used(&self, m: &SandboxMeta) -> Option<u64> {
        if m.cow {
            cow::used_bytes(&self.sb(&m.id))
        } else {
            fs::metadata(self.disk(&m.id))
                .ok()
                .map(|x| x.blocks() * 512)
        }
    }
}
