//! Block volumes: ext4 images attached as extra Firecracker drives.
//!
//! A read-write attachment uses the volume file itself and is exclusive on the node.
//! A read-only attachment uses a reflink clone taken when the VM starts, so readers
//! never observe later writes. With S3 configured the RW holder uploads on stop and
//! other runners refresh their copy (by version) before attaching.

use crate::{
    App, Attached, active_state, alive, atomic_json, err, fail, guest_dev, http_error, now,
    reflink_copy, valid_id,
};
use anyhow::{Result, bail};
use axum::{
    Json,
    extract::{Path as AxumPath, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use meld_sandbox_common::{GuestMount, SandboxMeta, VolumeMount};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::HashSet, fs, os::unix::fs::MetadataExt, path::Path, time::Duration};

const MAX_MOUNTS: usize = 8;
const RESERVED: [&str; 5] = ["/proc", "/sys", "/dev", "/run", "/.meld-sandbox"];

pub fn drive_file(index: usize) -> String {
    format!("vol{index}.ext4")
}

pub fn validate_mounts(mounts: &[VolumeMount]) -> Result<()> {
    if mounts.len() > MAX_MOUNTS {
        bail!("at most {MAX_MOUNTS} volumes can be attached");
    }
    let mut paths = HashSet::new();
    for m in mounts {
        if !valid_id(&m.id) {
            bail!("invalid volume id {:?}", m.id);
        }
        let p = Path::new(&m.path);
        let normal = p.is_absolute()
            && m.path != "/"
            && !m.path.ends_with('/')
            && p.components().all(|c| {
                matches!(
                    c,
                    std::path::Component::RootDir | std::path::Component::Normal(_)
                )
            });
        if !normal {
            bail!(
                "volume path {:?} must be a normalized absolute path",
                m.path
            );
        }
        if RESERVED
            .iter()
            .any(|r| m.path == *r || m.path.starts_with(&format!("{r}/")))
        {
            bail!("volume path {:?} is reserved", m.path);
        }
        if !paths.insert(m.path.as_str()) {
            bail!("volume path {:?} is used twice", m.path);
        }
    }
    Ok(())
}

#[derive(Deserialize)]
pub struct VolumeReq {
    size: f64,
}
#[derive(Deserialize)]
pub struct PurgeQuery {
    #[serde(default)]
    purge: bool,
}

impl App {
    fn volume_path(&self, id: &str) -> std::path::PathBuf {
        self.args.data.join("volumes").join(format!("{id}.ext4"))
    }
    fn volume_meta_path(&self, id: &str) -> std::path::PathBuf {
        self.args.data.join("volumes").join(format!("{id}.json"))
    }
    fn volume_meta(&self, id: &str) -> Option<Value> {
        fs::read(self.volume_meta_path(id))
            .ok()
            .and_then(|d| serde_json::from_slice(&d).ok())
    }
    pub(crate) fn local_volumes(&self) -> Vec<String> {
        let mut out: Vec<String> = fs::read_dir(self.args.data.join("volumes"))
            .into_iter()
            .flatten()
            .flatten()
            .filter_map(|e| {
                let name = e.file_name().to_string_lossy().to_string();
                name.strip_suffix(".ext4").map(str::to_string)
            })
            .collect();
        out.sort();
        out
    }
    /// Sandbox currently holding the read-write attachment, if it is still active.
    fn rw_holder(&self, volume: &str) -> Option<String> {
        let holder = self.rw_claims.lock().get(volume).cloned()?;
        self.get(&holder)
            .ok()
            .filter(|m| alive(m) || m.state == "starting")
            .map(|m| m.id)
    }
    /// Make sure the newest copy of a volume is on this node.
    async fn ensure_volume(&self, id: &str) -> Result<std::path::PathBuf> {
        let path = self.volume_path(id);
        if self.s3_enabled() && self.rw_holder(id).is_none() {
            let local_version = self
                .volume_meta(id)
                .and_then(|m| m["version"].as_u64())
                .unwrap_or(0);
            if let Some(remote) = self.object_get_json(&format!("volumes/{id}.json")).await? {
                let remote_version = remote["version"].as_u64().unwrap_or(0);
                if !path.exists() || remote_version > local_version {
                    self.object_fetch(&format!("volumes/{id}.ext4"), &path)
                        .await?;
                    atomic_json(&self.volume_meta_path(id), &remote)?;
                }
            }
        }
        if !path.exists() {
            return Err(http_error(
                StatusCode::CONFLICT,
                format!("volume {id} is not available on this runner"),
            ));
        }
        Ok(path)
    }
    /// Prepare the extra drives for one VM start. `snapshot_dir` restores the read-only
    /// clones captured with a hot snapshot instead of taking fresh ones.
    pub(crate) async fn attach_volumes(
        &self,
        m: &SandboxMeta,
        snapshot_dir: Option<&Path>,
    ) -> Result<Attached> {
        let mut attached = Attached {
            drives: vec![],
            mounts: vec![],
        };
        for (index, v) in m.spec.volumes.iter().enumerate() {
            let file = drive_file(index);
            let local = self.drive_dir(&m.id).join(&file);
            let path_on_host = if v.read_only {
                match snapshot_dir {
                    Some(dir) => reflink_copy(&dir.join(&file), &local).await?,
                    None => {
                        let src = self.ensure_volume(&v.id).await?;
                        if let Some(holder) = self.rw_holder(&v.id) {
                            // Flush the writer so the clone sees a consistent filesystem.
                            let _ = tokio::time::timeout(
                                Duration::from_secs(5),
                                self.guest_sync(&holder),
                            )
                            .await;
                        }
                        let _ = fs::remove_file(&local);
                        reflink_copy(&src, &local).await?;
                    }
                }
                self.drive_path(&m.id, &file)
            } else {
                {
                    let mut claims = self.rw_claims.lock();
                    if let Some(holder) = claims.get(&v.id).cloned()
                        && holder != m.id
                        && self
                            .get(&holder)
                            .is_ok_and(|h| alive(&h) || h.state == "starting")
                    {
                        return Err(http_error(
                            StatusCode::CONFLICT,
                            format!("volume {} is attached read-write to {holder}", v.id),
                        ));
                    }
                    claims.insert(v.id.clone(), m.id.clone());
                }
                let src = self.ensure_volume(&v.id).await?;
                if self.jailed() {
                    // Only a hard link keeps writes on the shared volume inside the chroot.
                    let _ = fs::remove_file(&local);
                    fs::hard_link(&src, &local).map_err(|e| {
                        anyhow::anyhow!(
                            "read-write volumes require the jailer base and data directory on one filesystem: {e}"
                        )
                    })?;
                    self.drive_path(&m.id, &file)
                } else {
                    src
                }
            };
            attached.drives.push(json!({
                "drive_id": format!("vol{index}"),
                "path_on_host": path_on_host,
                "is_root_device": false,
                "is_read_only": v.read_only,
            }));
            attached.mounts.push(GuestMount {
                dev: guest_dev(index),
                path: v.path.clone(),
                ro: v.read_only,
            });
        }
        Ok(attached)
    }
    /// Remove per-start drive files and release read-write claims.
    pub(crate) fn detach_volumes(&self, m: &SandboxMeta) {
        for index in 0..m.spec.volumes.len() {
            let _ = fs::remove_file(self.drive_dir(&m.id).join(drive_file(index)));
        }
        self.rw_claims.lock().retain(|_, holder| holder != &m.id);
    }
    /// Publish read-write volumes to object storage after their holder stopped.
    pub(crate) async fn persist_volumes(&self, m: &SandboxMeta) -> Result<()> {
        if !self.s3_enabled() {
            return Ok(());
        }
        for v in m.spec.volumes.iter().filter(|v| !v.read_only) {
            if self.rw_holder(&v.id).is_some() {
                continue;
            }
            let mut meta = self
                .volume_meta(&v.id)
                .unwrap_or_else(|| json!({"id": v.id, "size": v.size, "created_at": now()}));
            meta["version"] = json!(meta["version"].as_u64().unwrap_or(0) + 1);
            self.object_put(&format!("volumes/{}.ext4", v.id), &self.volume_path(&v.id))
                .await?;
            self.object_put_json(&format!("volumes/{}.json", v.id), &meta)
                .await?;
            atomic_json(&self.volume_meta_path(&v.id), &meta)?;
        }
        Ok(())
    }
    fn volume_info(&self, id: &str) -> Value {
        let meta = self.volume_meta(id).unwrap_or_default();
        let used = fs::metadata(self.volume_path(id))
            .ok()
            .map(|m| m.blocks() * 512);
        json!({"id": id, "size": meta["size"], "used": used, "attached_rw": self.rw_holder(id)})
    }
    async fn create_volume(&self, id: &str, size: f64) -> Result<Value> {
        if self.volume_path(id).exists() {
            return Ok(self.volume_info(id));
        }
        if self.s3_enabled()
            && self
                .object_get_json(&format!("volumes/{id}.json"))
                .await?
                .is_some()
        {
            self.ensure_volume(id).await?;
            return Ok(self.volume_info(id));
        }
        let path = self.volume_path(id);
        let tmp = path.with_extension("creating");
        let file = fs::File::create(&tmp)?;
        file.set_len((size * 1024f64.powi(3)) as u64)?;
        drop(file);
        let made = self
            .sh(
                "mkfs.ext4",
                &[
                    "-q",
                    "-F",
                    "-m",
                    "0",
                    "-L",
                    "meld-volume",
                    tmp.to_str().unwrap(),
                ],
            )
            .await;
        if let Err(e) = made {
            let _ = fs::remove_file(&tmp);
            return Err(e);
        }
        fs::rename(&tmp, &path)?;
        let meta = json!({"id": id, "size": size, "version": 0, "created_at": now()});
        atomic_json(&self.volume_meta_path(id), &meta)?;
        self.object_put(&format!("volumes/{id}.ext4"), &path)
            .await?;
        self.object_put_json(&format!("volumes/{id}.json"), &meta)
            .await?;
        Ok(self.volume_info(id))
    }
    fn volume_attachments(&self, id: &str) -> Vec<String> {
        self.items
            .read()
            .values()
            .filter(|m| {
                (alive(m) || active_state(&m.state)) && m.spec.volumes.iter().any(|v| v.id == id)
            })
            .map(|m| m.id.clone())
            .collect()
    }
}

pub async fn put_volume(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    Json(req): Json<VolumeReq>,
) -> Response {
    require_auth!(a, headers);
    if !valid_id(&id) {
        return err(StatusCode::BAD_REQUEST, "invalid volume id");
    }
    if !(req.size > 0.0 && req.size <= 16384.0) {
        return err(
            StatusCode::BAD_REQUEST,
            "size must be between 0 and 16384 GiB",
        );
    }
    let _lock = a.lock(&format!("volume:{id}")).await;
    match a.create_volume(&id, req.size).await {
        Ok(v) => Json(v).into_response(),
        Err(e) => fail(StatusCode::INTERNAL_SERVER_ERROR, e),
    }
}

pub async fn get_volume(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    if !valid_id(&id) {
        return err(StatusCode::BAD_REQUEST, "invalid volume id");
    }
    if a.volume_path(&id).exists() {
        return Json(a.volume_info(&id)).into_response();
    }
    match a.object_get_json(&format!("volumes/{id}.json")).await {
        Ok(Some(meta)) => {
            Json(json!({"id": id, "size": meta["size"], "used": null, "attached_rw": null}))
                .into_response()
        }
        Ok(None) => err(StatusCode::NOT_FOUND, "volume not found"),
        Err(e) => fail(StatusCode::BAD_GATEWAY, e),
    }
}

pub async fn delete_volume(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    Query(q): Query<PurgeQuery>,
) -> Response {
    require_auth!(a, headers);
    if !valid_id(&id) {
        return err(StatusCode::BAD_REQUEST, "invalid volume id");
    }
    let _lock = a.lock(&format!("volume:{id}")).await;
    let attached = a.volume_attachments(&id);
    if !attached.is_empty() {
        return err(
            StatusCode::CONFLICT,
            format!("volume is attached to {}", attached.join(", ")),
        );
    }
    let _ = fs::remove_file(a.volume_path(&id));
    let _ = fs::remove_file(a.volume_meta_path(&id));
    if q.purge {
        for key in [format!("volumes/{id}.ext4"), format!("volumes/{id}.json")] {
            if let Err(e) = a.object_delete(&key).await {
                return fail(StatusCode::BAD_GATEWAY, e);
            }
        }
    }
    Json(json!({"id": id, "state": "absent"})).into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mount(id: &str, path: &str) -> VolumeMount {
        VolumeMount {
            id: id.into(),
            path: path.into(),
            read_only: false,
            size: None,
        }
    }

    #[test]
    fn mount_validation() {
        assert!(validate_mounts(&[mount("vol_a", "/data"), mount("vol_b", "/cache/x")]).is_ok());
        for bad in [
            "data",
            "/",
            "/data/",
            "/a/../b",
            "/proc",
            "/run/secrets",
            "/.meld-sandbox/x",
        ] {
            assert!(validate_mounts(&[mount("vol_a", bad)]).is_err(), "{bad}");
        }
        assert!(validate_mounts(&[mount("vol_a", "/d"), mount("vol_b", "/d")]).is_err());
        assert!(validate_mounts(&[mount("../x", "/d")]).is_err());
        let many: Vec<_> = (0..9).map(|i| mount("v", &format!("/d{i}"))).collect();
        assert!(validate_mounts(&many).is_err());
    }
}
