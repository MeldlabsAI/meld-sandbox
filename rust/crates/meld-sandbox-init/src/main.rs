use anyhow::{Context, Result};
use clap::Parser;
use meld_sandbox_common::GuestMount;
use nix::{
    mount::{MsFlags, mount},
    sys::{
        signal::{self, SigHandler, Signal},
        wait::{WaitStatus, waitpid},
    },
    unistd::{Pid, sethostname},
};
use serde::Deserialize;
use std::{
    collections::HashMap,
    fs,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::atomic::{AtomicI32, Ordering},
};

static TOOLBOX_PID: AtomicI32 = AtomicI32::new(0);
const DEFAULT_PATH: &str = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";

#[derive(Parser)]
struct Args {
    /// Toolbox binary. Defaults to the binary next to this init, then /usr/local/bin.
    #[arg(long)]
    toolbox: Option<String>,
    #[arg(long, default_value_t = 3001)]
    vsock_port: u32,
}
#[derive(Default, Deserialize)]
struct GuestConfig {
    hostname: Option<String>,
    ip: Option<String>,
    gateway: Option<String>,
    dns: Option<String>,
    #[serde(default)]
    env: HashMap<String, String>,
    workdir: Option<String>,
    user: Option<String>,
    #[serde(skip)]
    mounts: Vec<GuestMount>,
}

extern "C" fn forward(sig: i32) {
    let pid = TOOLBOX_PID.load(Ordering::Relaxed);
    if pid > 0
        && let Ok(s) = Signal::try_from(sig)
    {
        let _ = signal::kill(Pid::from_raw(pid), s);
    }
}

fn install_signals() -> Result<()> {
    unsafe {
        for sig in [Signal::SIGTERM, Signal::SIGINT, Signal::SIGHUP] {
            signal::signal(sig, SigHandler::Handler(forward))?;
        }
    }
    Ok(())
}
fn mount_if(
    source: Option<&str>,
    target: &str,
    fstype: Option<&str>,
    flags: MsFlags,
    data: Option<&str>,
) {
    let _ = fs::create_dir_all(target);
    if !is_mounted(target)
        && let Err(e) = mount(source, target, fstype, flags, data)
    {
        eprintln!("meld-sandbox-init: mount {target}: {e}")
    }
}
fn is_mounted(target: &str) -> bool {
    fs::read_to_string("/proc/mounts")
        .map(|x| {
            x.lines()
                .any(|l| l.split_whitespace().nth(1) == Some(target))
        })
        .unwrap_or(false)
}
fn unhex(s: &str) -> Option<Vec<u8>> {
    if !s.len().is_multiple_of(2) {
        return None;
    }
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).ok())
        .collect()
}

/// Image configuration first, then the per-VM kernel command line, which wins.
fn parse_config(file: Option<&str>, cmdline: &str) -> GuestConfig {
    let mut c: GuestConfig = file
        .and_then(|x| serde_json::from_str(x).ok())
        .unwrap_or_default();
    for token in cmdline.split_whitespace() {
        if let Some(v) = token.strip_prefix("meld_sandbox.hostname=") {
            c.hostname = Some(v.into())
        } else if let Some(v) = token.strip_prefix("meld_sandbox.env_hex=") {
            if let Some(raw) = unhex(v)
                && let Ok(env) = serde_json::from_slice::<HashMap<String, String>>(&raw)
            {
                c.env.extend(env)
            }
        } else if let Some(v) = token.strip_prefix("meld_sandbox.dns=") {
            c.dns = Some(v.into())
        } else if let Some(v) = token.strip_prefix("meld_sandbox.mounts_hex=")
            && let Some(raw) = unhex(v)
            && let Ok(mounts) = serde_json::from_slice(&raw)
        {
            c.mounts = mounts
        }
    }
    c
}
fn config() -> GuestConfig {
    let file = [
        "/.meld-sandbox/config.json",
        "/etc/meld-sandbox/config.json",
    ]
    .iter()
    .find_map(|p| fs::read_to_string(p).ok());
    parse_config(
        file.as_deref(),
        &fs::read_to_string("/proc/cmdline").unwrap_or_default(),
    )
}

/// Bring an interface up with SIOCSIFFLAGS so images without iproute2 still get loopback.
fn ifup(name: &str) -> std::io::Result<()> {
    unsafe {
        let fd = libc::socket(libc::AF_INET, libc::SOCK_DGRAM | libc::SOCK_CLOEXEC, 0);
        if fd < 0 {
            return Err(std::io::Error::last_os_error());
        }
        let mut req: libc::ifreq = std::mem::zeroed();
        for (dst, src) in req.ifr_name.iter_mut().zip(name.bytes()) {
            *dst = src as libc::c_char;
        }
        let mut result = libc::ioctl(fd, libc::SIOCGIFFLAGS as _, &mut req);
        if result == 0 {
            req.ifr_ifru.ifru_flags |= (libc::IFF_UP | libc::IFF_RUNNING) as libc::c_short;
            result = libc::ioctl(fd, libc::SIOCSIFFLAGS as _, &req);
        }
        let error = std::io::Error::last_os_error();
        libc::close(fd);
        if result != 0 { Err(error) } else { Ok(()) }
    }
}

fn network(c: &GuestConfig) {
    if let Some(dns) = &c.dns {
        let text = dns
            .split(',')
            .map(|x| format!("nameserver {x}\n"))
            .collect::<String>();
        // Images often ship resolv.conf as a symlink into a resolver that is not running.
        if fs::symlink_metadata("/etc/resolv.conf").is_ok_and(|m| m.file_type().is_symlink()) {
            let _ = fs::remove_file("/etc/resolv.conf");
        }
        let _ = fs::create_dir_all("/etc");
        let _ = fs::write("/etc/resolv.conf", text);
    }
    if let Err(e) = ifup("lo") {
        eprintln!("meld-sandbox-init: lo up: {e}");
    }
    // eth0 is configured by the kernel `ip=` argument; these are legacy config-file options.
    if let Some(ip) = &c.ip {
        let _ = Command::new("ip")
            .args(["link", "set", "eth0", "up"])
            .status();
        let _ = Command::new("ip")
            .args(["addr", "replace", ip, "dev", "eth0"])
            .status();
    }
    if let Some(gw) = &c.gateway {
        let _ = Command::new("ip")
            .args(["route", "replace", "default", "via", gw])
            .status();
    }
}

fn mount_volumes(mounts: &[GuestMount]) {
    for m in mounts {
        if !m.path.starts_with('/') || !m.dev.starts_with("/dev/") {
            eprintln!("meld-sandbox-init: invalid mount {m:?}");
            continue;
        }
        let _ = fs::create_dir_all(&m.path);
        let mut flags = MsFlags::MS_NOSUID | MsFlags::MS_NODEV;
        if m.ro {
            flags |= MsFlags::MS_RDONLY;
        }
        // A read-only clone may still need journal replay; noload skips it safely.
        let data = if m.ro { Some("noload") } else { None };
        if let Err(e) = mount(
            Some(m.dev.as_str()),
            m.path.as_str(),
            Some("ext4"),
            flags,
            data,
        ) {
            eprintln!("meld-sandbox-init: mount {} at {}: {e}", m.dev, m.path);
        }
    }
}

#[derive(Debug, PartialEq)]
struct Identity {
    uid: u32,
    gid: u32,
    home: String,
}

/// Resolve an OCI `user` value (`name`, `uid`, `name:group`, `uid:gid`) from the image's files.
fn resolve_user(spec: &str, passwd: &str, group: &str) -> Option<Identity> {
    let (user, grp) = spec
        .split_once(':')
        .map(|(u, g)| (u, Some(g)))
        .unwrap_or((spec, None));
    let entries = passwd
        .lines()
        .filter_map(|l| {
            let f: Vec<_> = l.split(':').collect();
            (f.len() >= 7).then(|| {
                (
                    f[0],
                    f[2].parse::<u32>().ok(),
                    f[3].parse::<u32>().ok(),
                    f[5],
                )
            })
        })
        .collect::<Vec<_>>();
    let found = entries
        .iter()
        .find(|(name, uid, _, _)| *name == user || uid.map(|u| u.to_string()) == Some(user.into()));
    let uid = match found {
        Some((_, Some(uid), _, _)) => *uid,
        _ => user.parse().ok()?,
    };
    let mut gid = found.and_then(|x| x.2).unwrap_or(uid);
    if let Some(g) = grp {
        gid = g.parse().ok().or_else(|| {
            group.lines().find_map(|l| {
                let f: Vec<_> = l.split(':').collect();
                (f.len() >= 3 && f[0] == g).then(|| f[2].parse().ok())?
            })
        })?;
    }
    let home = found
        .map(|x| x.3.to_string())
        .filter(|h| !h.is_empty())
        .unwrap_or_else(|| if uid == 0 { "/root".into() } else { "/".into() });
    Some(Identity { uid, gid, home })
}

fn toolbox_path(arg: Option<String>) -> String {
    if let Some(path) = arg {
        return path;
    }
    std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.join("meld-sandbox-toolbox")))
        .filter(|p| p.exists())
        .map(|p| p.display().to_string())
        .unwrap_or_else(|| "/usr/local/bin/meld-sandbox-toolbox".into())
}

fn toolbox_env(c: &GuestConfig, identity: Option<&Identity>) -> HashMap<String, String> {
    let mut env = HashMap::from([
        ("PATH".to_string(), DEFAULT_PATH.to_string()),
        (
            "HOME".to_string(),
            identity
                .map(|i| i.home.clone())
                .unwrap_or_else(|| "/root".into()),
        ),
    ]);
    env.extend(c.env.clone());
    if let Some(i) = identity {
        env.insert("MELD_SANDBOX_UID".into(), i.uid.to_string());
        env.insert("MELD_SANDBOX_GID".into(), i.gid.to_string());
    }
    if let Some(w) = &c.workdir {
        env.insert("MELD_SANDBOX_WORKDIR".into(), w.clone());
    }
    env
}

fn main() -> Result<()> {
    if unsafe { libc::getpid() } != 1 {
        eprintln!("warning: meld-sandbox-init is intended to run as PID 1");
    }
    let args = Args::parse();
    mount_if(
        Some("proc"),
        "/proc",
        Some("proc"),
        MsFlags::MS_NOSUID | MsFlags::MS_NODEV | MsFlags::MS_NOEXEC,
        None,
    );
    mount_if(
        Some("sysfs"),
        "/sys",
        Some("sysfs"),
        MsFlags::MS_NOSUID | MsFlags::MS_NODEV | MsFlags::MS_NOEXEC,
        None,
    );
    mount_if(
        Some("devtmpfs"),
        "/dev",
        Some("devtmpfs"),
        MsFlags::MS_NOSUID,
        None,
    );
    mount_if(
        Some("devpts"),
        "/dev/pts",
        Some("devpts"),
        MsFlags::MS_NOSUID | MsFlags::MS_NOEXEC,
        Some("newinstance,ptmxmode=0666,mode=620"),
    );
    mount_if(
        Some("tmpfs"),
        "/run",
        Some("tmpfs"),
        MsFlags::MS_NOSUID | MsFlags::MS_NODEV,
        Some("mode=755,size=32m"),
    );
    mount_if(
        Some("tmpfs"),
        "/tmp",
        Some("tmpfs"),
        MsFlags::MS_NOSUID | MsFlags::MS_NODEV,
        Some("mode=1777,size=256m"),
    );
    fs::create_dir_all("/root")?;
    let cfg = config();
    sethostname(cfg.hostname.as_deref().unwrap_or("meld-sandbox"))?;
    network(&cfg);
    mount_volumes(&cfg.mounts);
    let identity = cfg.user.as_deref().and_then(|u| {
        let found = resolve_user(
            u,
            &fs::read_to_string("/etc/passwd").unwrap_or_default(),
            &fs::read_to_string("/etc/group").unwrap_or_default(),
        );
        if found.is_none() {
            eprintln!("meld-sandbox-init: unknown image user {u}; running as root");
        }
        found
    });
    if let Some(w) = &cfg.workdir {
        let _ = fs::create_dir_all(w);
        if let Some(i) = &identity {
            let _ = std::os::unix::fs::chown(w, Some(i.uid), Some(i.gid));
        }
    }
    install_signals()?;
    let toolbox = toolbox_path(args.toolbox);
    let cwd = [Path::new("/root"), Path::new("/")]
        .into_iter()
        .find(|p| p.is_dir())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/"));
    let mut child = Command::new(&toolbox)
        .args(["--listen", "vsock", "--port", &args.vsock_port.to_string()])
        .env_clear()
        .envs(toolbox_env(&cfg, identity.as_ref()))
        .current_dir(cwd)
        .stdin(Stdio::null())
        .spawn()
        .with_context(|| format!("start {toolbox}"))?;
    TOOLBOX_PID.store(child.id() as i32, Ordering::Relaxed);
    loop {
        match waitpid(Pid::from_raw(-1), None) {
            Ok(WaitStatus::Exited(pid, code))
                if pid.as_raw() == TOOLBOX_PID.load(Ordering::Relaxed) =>
            {
                eprintln!("toolbox exited {code}");
                break;
            }
            Ok(WaitStatus::Signaled(pid, sig, _))
                if pid.as_raw() == TOOLBOX_PID.load(Ordering::Relaxed) =>
            {
                eprintln!("toolbox killed {sig}");
                break;
            }
            Ok(_) => {}
            Err(nix::errno::Errno::EINTR) => continue,
            Err(nix::errno::Errno::ECHILD) => break,
            Err(e) => return Err(e.into()),
        }
    }
    let _ = child.wait();
    unsafe {
        libc::sync();
        libc::reboot(libc::LINUX_REBOOT_CMD_POWER_OFF);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hex(s: &str) -> String {
        s.bytes().map(|b| format!("{b:02x}")).collect()
    }

    #[test]
    fn cmdline_env_overrides_image_env() {
        let file = r#"{"env":{"A":"image","B":"image"},"workdir":"/app","user":"app"}"#;
        let cmdline = format!(
            "console=ttyS0 meld_sandbox.hostname=h meld_sandbox.env_hex={} meld_sandbox.mounts_hex={}",
            hex(r#"{"B":"vm"}"#),
            hex(r#"[{"dev":"/dev/vdb","path":"/data","ro":true}]"#)
        );
        let c = parse_config(Some(file), &cmdline);
        assert_eq!(c.env["A"], "image");
        assert_eq!(c.env["B"], "vm");
        assert_eq!(c.hostname.as_deref(), Some("h"));
        assert_eq!(c.workdir.as_deref(), Some("/app"));
        assert_eq!(
            c.mounts,
            vec![GuestMount {
                dev: "/dev/vdb".into(),
                path: "/data".into(),
                ro: true
            }]
        );
    }

    #[test]
    fn resolves_oci_user_forms() {
        let passwd = "root:x:0:0:root:/root:/bin/bash\napp:x:1000:1001::/home/app:/bin/sh\n";
        let group = "root:x:0:\nstaff:x:50:\n";
        let id = |u| resolve_user(u, passwd, group);
        assert_eq!(
            id("app"),
            Some(Identity {
                uid: 1000,
                gid: 1001,
                home: "/home/app".into()
            })
        );
        assert_eq!(id("1000").unwrap().gid, 1001);
        assert_eq!(id("app:staff").unwrap().gid, 50);
        assert_eq!(
            id("4242:4343"),
            Some(Identity {
                uid: 4242,
                gid: 4343,
                home: "/".into()
            })
        );
        assert_eq!(id("nobody-here"), None);
    }

    #[test]
    fn toolbox_env_layers() {
        let mut c = GuestConfig::default();
        c.env.insert("PATH".into(), "/opt/bin:/usr/bin".into());
        c.workdir = Some("/app".into());
        let i = Identity {
            uid: 1000,
            gid: 1000,
            home: "/home/app".into(),
        };
        let env = toolbox_env(&c, Some(&i));
        assert_eq!(env["PATH"], "/opt/bin:/usr/bin");
        assert_eq!(env["HOME"], "/home/app");
        assert_eq!(env["MELD_SANDBOX_UID"], "1000");
        assert_eq!(env["MELD_SANDBOX_WORKDIR"], "/app");
    }
}
