//! Minimal FUSE server whose root inode is a single regular file: a VM's root disk.
//!
//! The filesystem is mounted *on the disk path itself* (`rootmode=100000`), inside the VM's
//! jail when the jailer is used, so Firecracker opens an ordinary file and snapshots keep
//! recording the same path. Only the operations a block-device backing file needs are
//! implemented; the rest answer `ENOSYS`. Opens use `FOPEN_DIRECT_IO`, so every guest write
//! reaches the overlay immediately and the host page cache holds no second copy.

use crate::cow::CowDisk;
use anyhow::{Context, Result, bail};
use nix::mount::{MsFlags, mount};
use std::{
    fs::{File, OpenOptions},
    io::{Read, Write},
    os::fd::AsRawFd,
    path::Path,
    sync::{Arc, Mutex},
    time::{SystemTime, UNIX_EPOCH},
};

const LOOKUP: u32 = 1;
const FORGET: u32 = 2;
const GETATTR: u32 = 3;
const SETATTR: u32 = 4;
const OPEN: u32 = 14;
const READ: u32 = 15;
const WRITE: u32 = 16;
const STATFS: u32 = 17;
const RELEASE: u32 = 18;
const FSYNC: u32 = 20;
const FLUSH: u32 = 25;
const INIT: u32 = 26;
const INTERRUPT: u32 = 36;
const DESTROY: u32 = 38;
const BATCH_FORGET: u32 = 42;

const IN_HEADER: usize = 40;
pub const MAX_WRITE: u32 = 1 << 20;
const FUSE_ASYNC_READ: u32 = 1 << 0;
const FUSE_BIG_WRITES: u32 = 1 << 5;
const FUSE_MAX_PAGES: u32 = 1 << 22;
const FOPEN_DIRECT_IO: u32 = 1 << 0;

/// Mount a FUSE filesystem over the regular file `target`; returns the `/dev/fuse` channel.
pub fn mount_file(target: &Path) -> Result<File> {
    let dev = OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/fuse")
        .context("open /dev/fuse")?;
    let options = format!(
        "fd={},rootmode=100000,user_id=0,group_id=0,allow_other,default_permissions,max_read={MAX_WRITE}",
        dev.as_raw_fd()
    );
    mount(
        Some("meld-disk"),
        target,
        Some("fuse"),
        MsFlags::MS_NOSUID | MsFlags::MS_NODEV,
        Some(options.as_str()),
    )
    .with_context(|| format!("mount FUSE disk on {}", target.display()))?;
    Ok(dev)
}

fn u32_at(b: &[u8], at: usize) -> u32 {
    u32::from_ne_bytes(b[at..at + 4].try_into().unwrap())
}
fn u64_at(b: &[u8], at: usize) -> u64 {
    u64::from_ne_bytes(b[at..at + 8].try_into().unwrap())
}

/// `struct fuse_attr` for the disk file.
pub fn attr(size: u64, used: u64, uid: u32, gid: u32) -> Vec<u8> {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    let mut a = Vec::with_capacity(88);
    for v in [1u64, size, used / 512, now, now, now] {
        a.extend_from_slice(&v.to_ne_bytes());
    }
    let mode = libc::S_IFREG | 0o600;
    for v in [0u32, 0, 0, mode, 1, uid, gid, 0, 4096, 0] {
        a.extend_from_slice(&v.to_ne_bytes());
    }
    a
}

/// `struct fuse_attr_out`.
fn attr_out(size: u64, used: u64, uid: u32, gid: u32) -> Vec<u8> {
    let mut out = Vec::with_capacity(104);
    out.extend_from_slice(&3600u64.to_ne_bytes());
    out.extend_from_slice(&[0u8; 8]);
    out.extend_from_slice(&attr(size, used, uid, gid));
    out
}

/// `struct fuse_init_out` (protocol 7.31) for the kernel's offered flags.
pub fn init_out(kernel_flags: u32, max_readahead: u32) -> Vec<u8> {
    let flags = kernel_flags & (FUSE_ASYNC_READ | FUSE_BIG_WRITES | FUSE_MAX_PAGES);
    let mut out = Vec::with_capacity(64);
    for v in [7u32, 31, max_readahead, flags] {
        out.extend_from_slice(&v.to_ne_bytes());
    }
    out.extend_from_slice(&16u16.to_ne_bytes()); // max_background
    out.extend_from_slice(&12u16.to_ne_bytes()); // congestion_threshold
    out.extend_from_slice(&MAX_WRITE.to_ne_bytes());
    out.extend_from_slice(&1u32.to_ne_bytes()); // time_gran
    out.extend_from_slice(&((MAX_WRITE / 4096) as u16).to_ne_bytes()); // max_pages
    out.extend_from_slice(&0u16.to_ne_bytes()); // map_alignment
    out.extend_from_slice(&[0u8; 32]); // flags2 + unused[7]
    out
}

fn reply(dev: &mut File, unique: u64, error: i32, body: &[u8]) -> std::io::Result<()> {
    let mut msg = Vec::with_capacity(16 + body.len());
    msg.extend_from_slice(&((16 + body.len()) as u32).to_ne_bytes());
    msg.extend_from_slice(&error.to_ne_bytes());
    msg.extend_from_slice(&unique.to_ne_bytes());
    msg.extend_from_slice(body);
    // A reply must be a single write; ENOENT means the request was interrupted meanwhile.
    match dev.write(&msg) {
        Ok(_) => Ok(()),
        Err(e) if e.raw_os_error() == Some(libc::ENOENT) => Ok(()),
        Err(e) => Err(e),
    }
}

/// Serve requests until the filesystem is unmounted.
pub fn serve(mut dev: File, disk: Arc<Mutex<CowDisk>>, uid: u32, gid: u32) -> Result<()> {
    let mut buf = vec![0u8; MAX_WRITE as usize + 64 * 1024];
    loop {
        let n = match dev.read(&mut buf) {
            Ok(n) => n,
            Err(e) => match e.raw_os_error() {
                Some(libc::ENODEV) => return Ok(()), // unmounted
                Some(libc::EINTR) | Some(libc::ENOENT) | Some(libc::EAGAIN) => continue,
                _ => return Err(e.into()),
            },
        };
        if n < IN_HEADER {
            bail!("short FUSE request ({n} bytes)");
        }
        let opcode = u32_at(&buf, 4);
        let unique = u64_at(&buf, 8);
        let body = &buf[IN_HEADER..n];
        let errno = |e: anyhow::Error| {
            eprintln!("disk I/O error: {e:#}");
            -libc::EIO
        };
        match opcode {
            FORGET | BATCH_FORGET | INTERRUPT => {} // no reply
            INIT => {
                let (major, max_readahead, flags) =
                    (u32_at(body, 0), u32_at(body, 8), u32_at(body, 12));
                if major < 7 {
                    reply(&mut dev, unique, -libc::EPROTO, &[])?;
                    bail!("kernel FUSE protocol {major} is too old");
                }
                reply(&mut dev, unique, 0, &init_out(flags, max_readahead))?;
            }
            GETATTR | SETATTR => {
                let d = disk.lock().unwrap();
                let used = d.written_blocks() * crate::cow::BLOCK;
                reply(&mut dev, unique, 0, &attr_out(d.size, used, uid, gid))?;
            }
            OPEN => {
                let mut out = Vec::with_capacity(16);
                out.extend_from_slice(&1u64.to_ne_bytes());
                out.extend_from_slice(&FOPEN_DIRECT_IO.to_ne_bytes());
                out.extend_from_slice(&0u32.to_ne_bytes());
                reply(&mut dev, unique, 0, &out)?;
            }
            READ => {
                let (offset, size) = (u64_at(body, 8), u32_at(body, 16) as u64);
                let mut d = disk.lock().unwrap();
                let len = size.min(d.size.saturating_sub(offset)) as usize;
                let mut data = vec![0u8; len];
                match d.read_at(&mut data, offset) {
                    Ok(()) => reply(&mut dev, unique, 0, &data)?,
                    Err(e) => reply(&mut dev, unique, errno(e), &[])?,
                }
            }
            WRITE => {
                let (offset, size) = (u64_at(body, 8), u32_at(body, 16) as usize);
                let data = &body[40..40 + size];
                let result = disk.lock().unwrap().write_at(data, offset);
                match result {
                    Ok(()) => {
                        let mut out = (size as u32).to_ne_bytes().to_vec();
                        out.extend_from_slice(&[0u8; 4]);
                        reply(&mut dev, unique, 0, &out)?
                    }
                    Err(e) => reply(&mut dev, unique, errno(e), &[])?,
                }
            }
            STATFS => {
                let d = disk.lock().unwrap();
                let blocks = d.size / 4096;
                let mut out = Vec::with_capacity(80);
                for v in [blocks, 0, 0, 1, 0] {
                    out.extend_from_slice(&v.to_ne_bytes());
                }
                for v in [4096u32, 255, 4096, 0] {
                    out.extend_from_slice(&v.to_ne_bytes());
                }
                out.extend_from_slice(&[0u8; 24]);
                reply(&mut dev, unique, 0, &out)?;
            }
            FSYNC | RELEASE | DESTROY => {
                let result = disk.lock().unwrap().sync();
                let code = result.map(|_| 0).unwrap_or_else(errno);
                reply(&mut dev, unique, code, &[])?;
            }
            FLUSH => reply(&mut dev, unique, 0, &[])?,
            LOOKUP => reply(&mut dev, unique, -libc::ENOENT, &[])?,
            _ => reply(&mut dev, unique, -libc::ENOSYS, &[])?,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wire_structs_have_kernel_sizes() {
        assert_eq!(attr(1, 0, 0, 0).len(), 88); // struct fuse_attr
        assert_eq!(attr_out(1, 0, 0, 0).len(), 104); // struct fuse_attr_out
        assert_eq!(init_out(u32::MAX, 0).len(), 64); // struct fuse_init_out
    }

    #[test]
    fn init_only_accepts_offered_flags() {
        let out = init_out(FUSE_BIG_WRITES, 4096);
        assert_eq!(u32_at(&out, 0), 7);
        assert_eq!(u32_at(&out, 12), FUSE_BIG_WRITES);
        assert_eq!(u32_at(&out, 20), MAX_WRITE);
    }
}
