//! Post-restore reconfiguration (`POST /system/reconfigure`).
//!
//! A VM restored from a template snapshot wakes up with the template's clock, hostname, process
//! environment and root filesystem size. The runner calls this endpoint once, right after the
//! restore, to make the clone its own. Everything here works without tools in the image: the
//! clock, entropy and filesystem growth use syscalls/ioctls directly.

use axum::{Json, http::StatusCode, response::IntoResponse, response::Response};
use serde::Deserialize;
use serde_json::json;
use std::{
    collections::HashMap,
    fs,
    os::fd::AsRawFd,
    sync::{LazyLock, RwLock},
    time::{Duration, Instant},
};

/// Environment applied to every user process; request `env` still takes precedence.
static OVERLAY: LazyLock<RwLock<HashMap<String, String>>> = LazyLock::new(Default::default);

pub fn overlay() -> HashMap<String, String> {
    OVERLAY.read().map(|o| o.clone()).unwrap_or_default()
}

#[derive(Deserialize)]
pub struct Reconfigure {
    hostname: Option<String>,
    #[serde(default)]
    env: HashMap<String, String>,
    #[serde(default)]
    nameservers: Vec<String>,
    /// Host wall-clock time in nanoseconds since the epoch.
    time_ns: Option<u64>,
    /// Host-generated random bytes credited to the kernel entropy pool.
    entropy_hex: Option<String>,
    /// Grow the root ext4 filesystem to the (enlarged) root block device.
    #[serde(default)]
    grow_root: bool,
}

/// `_IOW('f', 16, __u64)`
const EXT4_IOC_RESIZE_FS: libc::c_ulong = 0x4008_6610;
/// `_IOW('R', 0x03, int[2])`
const RNDADDENTROPY: libc::c_ulong = 0x4008_5203;

fn unhex(s: &str) -> Option<Vec<u8>> {
    if !s.len().is_multiple_of(2) {
        return None;
    }
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).ok())
        .collect()
}

fn set_clock(time_ns: u64) -> std::io::Result<()> {
    let ts = libc::timespec {
        tv_sec: (time_ns / 1_000_000_000) as libc::time_t,
        tv_nsec: (time_ns % 1_000_000_000) as libc::c_long,
    };
    // SAFETY: plain syscall with a valid timespec.
    if unsafe { libc::clock_settime(libc::CLOCK_REALTIME, &ts) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(())
}

fn add_entropy(bytes: &[u8]) -> std::io::Result<()> {
    let file = fs::OpenOptions::new().write(true).open("/dev/urandom")?;
    // struct rand_pool_info { int entropy_count; int buf_size; __u32 buf[]; }
    let mut info = Vec::with_capacity(8 + bytes.len());
    info.extend_from_slice(&((bytes.len() * 8) as i32).to_ne_bytes());
    info.extend_from_slice(&(bytes.len() as i32).to_ne_bytes());
    info.extend_from_slice(bytes);
    // SAFETY: `info` is a correctly laid out rand_pool_info that outlives the call.
    if unsafe { libc::ioctl(file.as_raw_fd(), RNDADDENTROPY as _, info.as_ptr()) } != 0 {
        // Without CAP_SYS_ADMIN, writing still mixes the bytes in (uncredited).
        std::io::Write::write_all(&mut &file, bytes)?;
    }
    Ok(())
}

fn root_device_bytes() -> Option<u64> {
    let sectors: u64 = fs::read_to_string("/sys/block/vda/size")
        .ok()?
        .trim()
        .parse()
        .ok()?;
    Some(sectors * 512)
}

/// Grow `/` online to fill /dev/vda, waiting briefly for the capacity-change notification.
fn grow_root() -> std::io::Result<u64> {
    let root = fs::File::open("/")?;
    // SAFETY: zeroed statvfs is valid output storage for fstatvfs.
    let mut st: libc::statvfs = unsafe { std::mem::zeroed() };
    // SAFETY: valid fd and pointer.
    if unsafe { libc::fstatvfs(root.as_raw_fd(), &mut st) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    let block = st.f_frsize.max(1);
    let current = st.f_blocks;
    let deadline = Instant::now() + Duration::from_secs(3);
    let target = loop {
        let blocks = root_device_bytes().unwrap_or(0) / block;
        if blocks > current || Instant::now() > deadline {
            break blocks;
        }
        std::thread::sleep(Duration::from_millis(10));
    };
    if target <= current {
        return Ok(current * block);
    }
    let mut count: u64 = target;
    // SAFETY: EXT4_IOC_RESIZE_FS takes a pointer to the new block count.
    if unsafe { libc::ioctl(root.as_raw_fd(), EXT4_IOC_RESIZE_FS as _, &mut count) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(target * block)
}

pub async fn reconfigure(Json(r): Json<Reconfigure>) -> Response {
    let result = tokio::task::spawn_blocking(move || -> Result<serde_json::Value, String> {
        let mut out = json!({});
        if let Some(ns) = r.time_ns {
            set_clock(ns).map_err(|e| format!("clock: {e}"))?;
        }
        if let Some(hex) = &r.entropy_hex {
            let bytes = unhex(hex).ok_or("entropy_hex is not hex")?;
            add_entropy(&bytes).map_err(|e| format!("entropy: {e}"))?;
        }
        if let Some(name) = &r.hostname {
            nix::unistd::sethostname(name).map_err(|e| format!("hostname: {e}"))?;
        }
        if !r.nameservers.is_empty() {
            let text: String = r
                .nameservers
                .iter()
                .map(|s| format!("nameserver {s}\n"))
                .collect();
            if fs::symlink_metadata("/etc/resolv.conf").is_ok_and(|m| m.file_type().is_symlink()) {
                let _ = fs::remove_file("/etc/resolv.conf");
            }
            fs::write("/etc/resolv.conf", text).map_err(|e| format!("resolv.conf: {e}"))?;
        }
        if let Ok(mut overlay) = OVERLAY.write() {
            *overlay = r.env;
        }
        if r.grow_root {
            out["root_bytes"] = grow_root().map_err(|e| format!("grow root: {e}"))?.into();
        }
        out["ok"] = true.into();
        Ok(out)
    })
    .await;
    match result {
        Ok(Ok(v)) => Json(v).into_response(),
        Ok(Err(e)) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"detail": e})),
        )
            .into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"detail": e.to_string()})),
        )
            .into_response(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ioctl_numbers_match_the_kernel_headers() {
        // _IOW(type, nr, size) = (1 << 30) | (size << 16) | (type << 8) | nr
        let iow = |t: u8, nr: u8, size: libc::c_ulong| -> libc::c_ulong {
            (1 << 30) | (size << 16) | (libc::c_ulong::from(t) << 8) | libc::c_ulong::from(nr)
        };
        assert_eq!(EXT4_IOC_RESIZE_FS, iow(b'f', 16, 8));
        assert_eq!(RNDADDENTROPY, iow(b'R', 3, 8));
    }

    #[test]
    fn hex_decoding() {
        assert_eq!(unhex("00ff10"), Some(vec![0, 255, 16]));
        assert_eq!(unhex("abc"), None);
        assert_eq!(unhex("zz"), None);
    }
}
