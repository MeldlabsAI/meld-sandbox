//! `meld-sandbox-runner disk-serve`: the per-VM disk server process.
//!
//! Serves one copy-on-write disk ([`crate::cow`]) over FUSE ([`crate::fuse`]) at the VM's disk
//! path. It runs as its own process, detached from the runner, so running VMs keep their disks
//! while the runner restarts — the same reason Firecracker processes are detached. Base chunks
//! missing from the node cache are fetched from object storage with the runner's S3 settings,
//! which the process inherits through the environment. The runner stops it by unmounting.

use crate::{Args, cow, fuse, objects::Objects};
use anyhow::{Context, Result};
use clap::Parser;
use std::{
    fs,
    path::PathBuf,
    sync::{Arc, Mutex},
    time::Duration,
};

#[derive(Parser)]
struct DiskArgs {
    /// Directory holding disk.index.json, disk.overlay, disk.bitmap (and disk.base).
    #[arg(long)]
    dir: PathBuf,
    /// Regular file to mount the disk on.
    #[arg(long)]
    mount: PathBuf,
    /// Node-wide base chunk cache.
    #[arg(long)]
    cache: PathBuf,
    /// Owner reported for the disk file (the jailer UID/GID under the jailer).
    #[arg(long, default_value_t = 0)]
    uid: u32,
    #[arg(long, default_value_t = 0)]
    gid: u32,
}

pub const READY: &str = "disk.ready";

/// Object-storage chunk fetcher usable from blocking code running on a Tokio blocking thread.
pub fn fetcher(args: Args) -> Option<cow::Fetcher> {
    args.s3_endpoint.as_ref()?;
    let handle = tokio::runtime::Handle::current();
    let client = reqwest::Client::new();
    Some(Box::new(move |key, dest| {
        handle.block_on(
            Objects {
                args: &args,
                client: &client,
            }
            .fetch(key, dest),
        )
    }))
}

/// Runner settings (S3 configuration) from the inherited environment.
pub fn runner_args() -> Result<Args> {
    let mut args = Args::parse_from(["meld-sandbox-runner"]);
    if let Some(path) = &args.s3_access_key_file {
        args.s3_access_key = Some(fs::read_to_string(path)?.trim().to_string());
    }
    if let Some(path) = &args.s3_secret_key_file {
        args.s3_secret_key = Some(fs::read_to_string(path)?.trim().to_string());
    }
    Ok(args)
}

/// Entry point; runs on a blocking thread of the runner binary's Tokio runtime.
pub fn run(argv: Vec<String>) -> Result<()> {
    let a = DiskArgs::parse_from(argv);
    let disk = cow::CowDisk::open(&a.dir, &a.cache, fetcher(runner_args()?))
        .with_context(|| format!("open disk {}", a.dir.display()))?;
    let disk = Arc::new(Mutex::new(disk));
    let dev = fuse::mount_file(&a.mount)?;
    fs::write(a.dir.join(READY), std::process::id().to_string())?;
    // Persist the written-block bitmap regularly; guests run with cache_type Unsafe, so this
    // bounds what a host crash can lose like a disk write cache would.
    let flusher = disk.clone();
    std::thread::spawn(move || {
        loop {
            std::thread::sleep(Duration::from_secs(1));
            if let Err(e) = flusher.lock().unwrap().sync() {
                eprintln!("disk sync failed: {e:#}");
            }
        }
    });
    let served = fuse::serve(dev, disk.clone(), a.uid, a.gid);
    let synced = disk.lock().unwrap().sync();
    let _ = fs::remove_file(a.dir.join(READY));
    let fetched = disk.lock().unwrap().fetched;
    if fetched > 0 {
        eprintln!(
            "disk server exiting; fetched {} MiB of base chunks",
            fetched >> 20
        );
    }
    served.and(synced)
}
