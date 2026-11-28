//! Runner-built images: OCI pull → ext4 with the static guest init/toolbox injected,
//! optional `run` steps inside a temporary build MicroVM, then shrink and publish.

use crate::{
    App, BUILD_PREFIX, atomic_json, err, fail, http_error, now, oci, reflink_copy, telemetry,
    valid_id,
};
use anyhow::{Context, Result, anyhow, bail};
use axum::{
    Json,
    body::Body,
    extract::{Path as AxumPath, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use http_body_util::BodyExt;
use meld_sandbox_common::{GuestImageConfig, SandboxSpec};
use opentelemetry::KeyValue;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    fs,
    io::Write,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    time::Duration,
};
use uuid::Uuid;

/// Guest init path inside built images (the default rootfs uses /sbin/meld-sandbox-init).
pub const GUEST_INIT: &str = "/.meld-sandbox/bin/meld-sandbox-init";
const GIB: f64 = 1024.0 * 1024.0 * 1024.0;
const MIB: u64 = 1024 * 1024;

#[derive(Clone, Deserialize)]
pub struct Auth {
    username: String,
    password: String,
}
#[derive(Clone, Deserialize)]
pub struct Source {
    image: String,
    #[serde(default)]
    auth: Option<Auth>,
}
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
pub struct Step {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    run: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    env: Option<HashMap<String, String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    workdir: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    user: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    cmd: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    entrypoint: Option<Vec<String>>,
}
#[derive(Clone, Deserialize)]
pub struct BuildReq {
    source: Source,
    #[serde(default)]
    steps: Vec<Step>,
    /// Disk of the build VM in GiB when `run` steps are present.
    #[serde(default)]
    disk: Option<f64>,
}
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct ImageRecord {
    pub id: String,
    pub state: String,
    #[serde(default)]
    pub size: Option<u64>,
    #[serde(default)]
    pub digest: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
    #[serde(default)]
    pub config: GuestImageConfig,
    #[serde(default)]
    pub source: Option<String>,
    pub created_at: f64,
    #[serde(default)]
    pub last_used: f64,
    /// True once an object-storage copy exists, which makes the local file evictable.
    #[serde(default)]
    pub stored: bool,
}
impl ImageRecord {
    fn public(&self) -> Value {
        json!({"id": self.id, "state": self.state, "size": self.size, "digest": self.digest,
               "error": self.error, "config": self.config, "created_at": self.created_at})
    }
}

/// One `run` step with the environment and working directory in effect at that point.
#[derive(Debug, PartialEq)]
struct RunStep {
    command: String,
    env: HashMap<String, String>,
    workdir: Option<String>,
}

/// Apply metadata steps in order over the base image config and collect `run` steps.
fn plan(base: &oci::ImageConfig, steps: &[Step]) -> (GuestImageConfig, Vec<RunStep>) {
    let mut config = GuestImageConfig {
        hostname: None,
        env: base
            .env
            .iter()
            .filter_map(|kv| {
                kv.split_once('=')
                    .map(|(k, v)| (k.to_string(), v.to_string()))
            })
            .collect(),
        workdir: base.workdir.clone().filter(|w| !w.is_empty()),
        user: base.user.clone().filter(|u| !u.is_empty()),
        entrypoint: base.entrypoint.clone(),
        cmd: base.cmd.clone(),
    };
    let mut runs = vec![];
    for step in steps {
        if let Some(env) = &step.env {
            config.env.extend(env.clone());
        }
        if let Some(w) = &step.workdir {
            // Docker resolves a relative WORKDIR against the previous one.
            config.workdir = Some(if w.starts_with('/') {
                w.clone()
            } else {
                format!(
                    "{}/{w}",
                    config
                        .workdir
                        .as_deref()
                        .unwrap_or("")
                        .trim_end_matches('/')
                )
            });
        }
        if let Some(u) = &step.user {
            config.user = Some(u.clone());
        }
        if let Some(c) = &step.cmd {
            config.cmd = c.clone();
        }
        if let Some(e) = &step.entrypoint {
            config.entrypoint = e.clone();
            if step.cmd.is_none() {
                config.cmd.clear();
            }
        }
        if let Some(run) = &step.run {
            runs.push(RunStep {
                command: run.clone(),
                env: config.env.clone(),
                workdir: config.workdir.clone(),
            });
        }
    }
    (config, runs)
}

/// ext4 size and inode count for `mkfs.ext4 -d` with headroom for metadata.
fn filesystem_size(content_bytes: u64, entries: u64) -> (u64, u64) {
    let size = (content_bytes + content_bytes / 4 + 256 * MIB).max(512 * MIB);
    let size = size.div_ceil(MIB) * MIB;
    (size, entries * 2 + 16_384)
}

fn single_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}

impl App {
    fn images_dir(&self) -> PathBuf {
        self.args.data.join("images")
    }
    pub(crate) fn image_file(&self, id: &str) -> PathBuf {
        self.images_dir().join(format!("{id}.ext4"))
    }
    fn image_record_path(&self, id: &str) -> PathBuf {
        self.images_dir().join(format!("{id}.json"))
    }
    fn image_log(&self, id: &str) -> PathBuf {
        self.images_dir().join(format!("{id}.log"))
    }
    fn image_record(&self, id: &str) -> Option<ImageRecord> {
        fs::read(self.image_record_path(id))
            .ok()
            .and_then(|d| serde_json::from_slice(&d).ok())
    }
    fn save_image(&self, r: &ImageRecord) -> Result<()> {
        atomic_json(&self.image_record_path(&r.id), r)
    }
    pub(crate) fn local_images(&self) -> Vec<String> {
        let mut out: Vec<String> = fs::read_dir(self.images_dir())
            .into_iter()
            .flatten()
            .flatten()
            .filter_map(|e| {
                let name = e.file_name().to_string_lossy().to_string();
                name.strip_suffix(".ext4").map(str::to_string)
            })
            .filter(|id| self.image_record(id).is_some_and(|r| r.state == "ready"))
            .collect();
        out.sort();
        out
    }
    /// Local path of a ready image, fetching it from object storage when needed.
    pub(crate) async fn image_disk(&self, id: &str) -> Result<PathBuf> {
        let _lock = self.lock(&format!("image:{id}")).await;
        let path = self.image_file(id);
        let mut record = self.image_record(id);
        if record.is_none()
            && let Some(remote) = self.object_get_json(&format!("images/{id}.json")).await?
        {
            record = serde_json::from_value(remote).ok();
        }
        let mut record = record.ok_or_else(|| {
            http_error(
                StatusCode::CONFLICT,
                format!("image {id} is not available on this runner"),
            )
        })?;
        if record.state != "ready" {
            return Err(http_error(
                StatusCode::CONFLICT,
                format!("image {id} is {}", record.state),
            ));
        }
        if !path.exists() {
            self.object_fetch(&format!("images/{id}.ext4"), &path)
                .await
                .map_err(|e| http_error(StatusCode::CONFLICT, format!("image {id}: {e:#}")))?;
        }
        record.last_used = now();
        self.save_image(&record)?;
        self.evict_images(Some(id));
        Ok(path)
    }
    /// Keep the local cache under budget by dropping least-recently-used images that can
    /// be fetched again from object storage and that no warm pool depends on.
    fn evict_images(&self, keep: Option<&str>) {
        if !self.s3_enabled() {
            return;
        }
        let pooled: Vec<String> = self
            .pools
            .read()
            .values()
            .filter_map(|p| p.spec.image.clone())
            .collect();
        let mut candidates: Vec<(f64, String, u64)> = self
            .local_images()
            .into_iter()
            .filter_map(|id| {
                let r = self.image_record(&id).filter(|r| r.stored)?;
                let size = fs::metadata(self.image_file(&id)).ok()?.len();
                Some((r.last_used.max(r.created_at), id, size))
            })
            .collect();
        let mut total: u64 = self
            .local_images()
            .iter()
            .filter_map(|id| fs::metadata(self.image_file(id)).ok())
            .map(|m| m.len())
            .sum();
        let budget = (self.args.image_cache_gib * GIB) as u64;
        candidates.sort_by(|a, b| a.0.total_cmp(&b.0));
        for (_, id, size) in candidates {
            if total <= budget {
                break;
            }
            if Some(id.as_str()) == keep || pooled.contains(&id) {
                continue;
            }
            if fs::remove_file(self.image_file(&id)).is_ok() {
                total = total.saturating_sub(size);
            }
        }
    }
    fn append_log(&self, id: &str, line: &str) {
        if let Ok(mut f) = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.image_log(id))
        {
            let _ = writeln!(f, "{line}");
        }
    }
    async fn build(&self, id: &str, req: BuildReq) -> Result<ImageRecord> {
        let cx = telemetry::child(
            "image.build",
            &Default::default(),
            vec![KeyValue::new("image.id", id.to_string())],
        );
        let result = self.build_inner(id, req, &cx).await;
        telemetry::finish(&cx, &result);
        result
    }
    async fn build_inner(
        &self,
        id: &str,
        req: BuildReq,
        cx: &opentelemetry::Context,
    ) -> Result<ImageRecord> {
        let staging = self.images_dir().join(format!(".build-{id}"));
        let _ = fs::remove_dir_all(&staging);
        let rootfs = staging.join("rootfs");
        fs::create_dir_all(&rootfs)?;
        let result = self.build_in(id, &req, &staging, &rootfs, cx).await;
        let _ = fs::remove_dir_all(&staging);
        result
    }
    async fn build_in(
        &self,
        id: &str,
        req: &BuildReq,
        staging: &Path,
        rootfs: &Path,
        cx: &opentelemetry::Context,
    ) -> Result<ImageRecord> {
        let auth = req.source.auth.as_ref().map(|a| oci::RegistryAuth {
            username: a.username.clone(),
            password: a.password.clone(),
        });
        let app = self.clone();
        let log_id = id.to_string();
        let log = move |line: String| app.append_log(&log_id, &line);
        let pulled = oci::pull_and_extract(
            &self.client,
            &req.source.image,
            auth.as_ref(),
            rootfs,
            (self.args.image_max_gib * GIB) as u64,
            &log,
        )
        .await
        .context("pull image")?;
        self.append_log(
            id,
            &format!(
                "pulled {} ({}, {} MiB compressed)",
                pulled.reference,
                pulled.digest,
                pulled.compressed_bytes.div_ceil(MIB)
            ),
        );
        let (mut config, runs) = plan(&pulled.config, &req.steps);
        config.hostname = Some("meld-sandbox".into());
        let rootfs_owned = rootfs.to_path_buf();
        let guest_bins = self.args.guest_bin_dir.clone();
        let config_for_inject = config.clone();
        let (content, entries) = tokio::task::spawn_blocking(move || {
            inject_guest(&rootfs_owned, &guest_bins, &config_for_inject)?;
            measure(&rootfs_owned)
        })
        .await??;
        // Size for the content only: inodes per group are fixed at mkfs time, so a build VM
        // grows this filesystem and the final shrink can drop the added groups again.
        let (size, inodes) = filesystem_size(content, entries);
        let image = staging.join("image.ext4");
        fs::File::create(&image)?.set_len(size)?;
        self.append_log(
            id,
            &format!("creating ext4 ({} MiB, {inodes} inodes)", size / MIB),
        );
        self.sh(
            "mkfs.ext4",
            &[
                "-q",
                "-F",
                "-L",
                "meld-image",
                "-N",
                &inodes.to_string(),
                "-E",
                "root_owner=0:0",
                "-d",
                rootfs.to_str().unwrap(),
                image.to_str().unwrap(),
            ],
        )
        .await
        .context("mkfs.ext4")?;
        // The extracted tree is no longer needed; free the space before the build VM runs.
        let _ = fs::remove_dir_all(rootfs);
        if !runs.is_empty() {
            self.run_steps(id, &image, req.disk.unwrap_or(4.0), &config, &runs, cx)
                .await?;
        }
        self.shrink(&image).await?;
        let final_path = self.image_file(id);
        fs::rename(&image, &final_path)?;
        let size = fs::metadata(&final_path)?.len();
        let mut record = self.image_record(id).unwrap_or_default();
        record.id = id.into();
        record.state = "ready".into();
        record.size = Some(size);
        record.digest = Some(pulled.digest.clone());
        record.config = config;
        record.source = Some(pulled.reference.clone());
        record.error = None;
        record.last_used = now();
        // Reported as ready only once other runners can fetch it (the control plane may place
        // sandboxes of this image anywhere as soon as it is ready).
        if self.s3_enabled() {
            self.append_log(id, "uploading to object storage");
            self.object_put(&format!("images/{id}.ext4"), &final_path)
                .await?;
            // Content-addressed chunks + index: other runners start the image lazily.
            let index = self.publish_image_chunks(id, &final_path).await?;
            self.append_log(
                id,
                &format!(
                    "published {} chunks for on-demand loading",
                    index.stored_chunks().count()
                ),
            );
            record.stored = true;
            self.object_put_json(
                &format!("images/{id}.json"),
                &serde_json::to_value(&record)?,
            )
            .await?;
        }
        self.save_image(&record)?;
        self.append_log(id, &format!("ready ({} MiB)", size.div_ceil(MIB)));
        self.evict_images(Some(id));
        Ok(record)
    }
    /// Boot the candidate image with networking, apply `run` steps, then copy its disk back.
    async fn run_steps(
        &self,
        id: &str,
        image: &Path,
        disk: f64,
        config: &GuestImageConfig,
        runs: &[RunStep],
        cx: &opentelemetry::Context,
    ) -> Result<()> {
        let vm = format!(
            "{BUILD_PREFIX}{}",
            &Uuid::new_v4().simple().to_string()[..12]
        );
        let spec = SandboxSpec {
            cpu: 2,
            memory: 2.0,
            disk: disk.max(fs::metadata(image)?.len() as f64 / GIB),
            image: Some(id.into()),
            ..Default::default()
        };
        let _lock = self.lock(&vm).await;
        let result: Result<()> = async {
            self.create_with(&vm, spec, None, Some(image.to_path_buf()))
                .await?;
            self.append_log(id, "starting build VM");
            self.start(&vm).await?;
            for (index, step) in runs.iter().enumerate() {
                self.append_log(id, &format!("step {}: RUN {}", index + 1, step.command));
                let code = self.run_streamed(id, &vm, step, cx).await?;
                if code != 0 {
                    bail!("step {} exited with status {code}", index + 1);
                }
            }
            // Record the final image configuration where the guest init reads it.
            let document = serde_json::to_string(config)?;
            let write = format!(
                "printf '%s' {} > /.meld-sandbox/config.json && sync",
                single_quote(&document)
            );
            let r = self.guest_exec(&vm, &write, 60.0, cx).await?;
            if r.exit_code != 0 {
                bail!("write image config: {}", r.result);
            }
            self.stop_vm(&vm, true).await?;
            reflink_copy(&self.disk(&vm), &image.with_extension("built")).await?;
            fs::rename(image.with_extension("built"), image)?;
            Ok(())
        }
        .await;
        let _ = self.delete(&vm).await;
        result
    }
    /// Run one step as a background command, streaming its output into the build log.
    async fn run_streamed(
        &self,
        id: &str,
        vm: &str,
        step: &RunStep,
        cx: &opentelemetry::Context,
    ) -> Result<i64> {
        let started = self
            .toolbox_json(
                vm,
                axum::http::Method::POST,
                "/process/commands",
                Some(json!({"command": step.command, "cwd": step.workdir, "env": step.env})),
                cx,
            )
            .await?;
        let cid = started["id"]
            .as_str()
            .ok_or_else(|| anyhow!("guest did not return a command id"))?
            .to_string();
        let response = self
            .toolbox_request(
                vm,
                axum::http::Method::GET,
                &format!("/process/commands/{cid}/logs?follow=true"),
                None,
                cx,
            )
            .await?;
        let mut body = response.into_body();
        let mut log = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.image_log(id))?;
        while let Some(frame) = body.frame().await {
            if let Ok(data) = frame?.into_data() {
                log.write_all(&data)?;
            }
        }
        for _ in 0..100 {
            let info = self
                .toolbox_json(
                    vm,
                    axum::http::Method::GET,
                    &format!("/process/commands/{cid}"),
                    None,
                    cx,
                )
                .await?;
            if let Some(code) = info["exit_code"].as_i64() {
                return Ok(code);
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        bail!("command {cid} did not report an exit status")
    }
    /// Shrink the filesystem to its minimum and truncate the file to match.
    async fn shrink(&self, image: &Path) -> Result<()> {
        let path = image.to_str().unwrap();
        let fsck = tokio::process::Command::new("e2fsck")
            .args(["-fy", path])
            .output()
            .await?;
        // Exit codes 1 and 2 mean errors were corrected.
        if fsck.status.code().unwrap_or(8) >= 4 {
            bail!("e2fsck: {}", String::from_utf8_lossy(&fsck.stdout));
        }
        self.sh("resize2fs", &["-M", path]).await?;
        let header = self.sh("dumpe2fs", &["-h", path]).await?;
        let field = |name: &str| {
            header
                .lines()
                .find_map(|l| l.strip_prefix(name))
                .and_then(|v| v.trim().parse::<u64>().ok())
        };
        if let (Some(blocks), Some(block_size)) = (field("Block count:"), field("Block size:")) {
            fs::OpenOptions::new()
                .write(true)
                .open(image)?
                .set_len(blocks * block_size)?;
        }
        Ok(())
    }
}

/// Place the guest binaries and configuration under a directory the runner creates
/// itself, never following anything the (untrusted) image put at that path.
fn inject_guest(rootfs: &Path, bins: &Path, config: &GuestImageConfig) -> Result<()> {
    let dir = rootfs.join(".meld-sandbox");
    match fs::symlink_metadata(&dir) {
        Ok(m) if m.is_dir() => fs::remove_dir_all(&dir)?,
        Ok(_) => fs::remove_file(&dir)?,
        Err(_) => {}
    }
    fs::create_dir(&dir)?;
    fs::create_dir(dir.join("bin"))?;
    for name in ["meld-sandbox-init", "meld-sandbox-toolbox"] {
        let target = dir.join("bin").join(name);
        fs::copy(bins.join(name), &target)
            .with_context(|| format!("copy guest binary {}", bins.join(name).display()))?;
        fs::set_permissions(&target, fs::Permissions::from_mode(0o755))?;
    }
    fs::write(dir.join("config.json"), serde_json::to_vec_pretty(config)?)?;
    Ok(())
}

/// Apparent content size and entry count, without following symlinks.
fn measure(rootfs: &Path) -> Result<(u64, u64)> {
    let mut bytes = 0;
    let mut entries = 0;
    for entry in walkdir::WalkDir::new(rootfs).follow_links(false) {
        let entry = entry?;
        entries += 1;
        if let Ok(m) = entry.metadata()
            && m.is_file()
        {
            bytes += m.len().div_ceil(4096) * 4096;
        }
    }
    Ok((bytes, entries))
}

pub fn fail_interrupted_builds(a: &App) {
    let Ok(dir) = fs::read_dir(a.images_dir()) else {
        return;
    };
    for e in dir.flatten() {
        let name = e.file_name().to_string_lossy().to_string();
        if name.starts_with(".build-") {
            let _ = fs::remove_dir_all(e.path());
        } else if let Some(id) = name.strip_suffix(".json")
            && let Some(mut r) = a.image_record(id)
            && r.state == "building"
        {
            r.state = "failed".into();
            r.error = Some("runner restarted during the build".into());
            let _ = a.save_image(&r);
        }
    }
    // Build VMs left behind by a crash are removed as well.
    let leftovers: Vec<String> = a
        .items
        .read()
        .keys()
        .filter(|id| id.starts_with(BUILD_PREFIX))
        .cloned()
        .collect();
    for id in leftovers {
        let app = a.clone();
        tokio::spawn(async move {
            let _lock = app.lock(&id).await;
            let _ = app.delete(&id).await;
        });
    }
}

pub async fn build_image(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    Json(req): Json<BuildReq>,
) -> Response {
    require_auth!(a, headers);
    if !valid_id(&id) {
        return err(StatusCode::BAD_REQUEST, "invalid image id");
    }
    {
        let mut builds = a.builds.lock();
        if builds.contains(&id) {
            return (
                StatusCode::ACCEPTED,
                Json(json!({"id": id, "state": "building"})),
            )
                .into_response();
        }
        if let Some(r) = a.image_record(&id)
            && r.state == "ready"
        {
            return (StatusCode::ACCEPTED, Json(r.public())).into_response();
        }
        builds.insert(id.clone());
    }
    let _ = fs::remove_file(a.image_log(&id));
    let record = ImageRecord {
        id: id.clone(),
        state: "building".into(),
        source: Some(req.source.image.clone()),
        created_at: now(),
        ..Default::default()
    };
    if let Err(e) = a.save_image(&record) {
        a.builds.lock().remove(&id);
        return err(StatusCode::INTERNAL_SERVER_ERROR, e);
    }
    let app = a.clone();
    let image = id.clone();
    tokio::spawn(async move {
        if let Err(e) = app.build(&image, req).await {
            app.append_log(&image, &format!("build failed: {e:#}"));
            let mut r = app.image_record(&image).unwrap_or_default();
            r.id = image.clone();
            r.state = "failed".into();
            r.error = Some(format!("{e:#}"));
            let _ = app.save_image(&r);
            let _ = fs::remove_file(app.image_file(&image));
        }
        app.builds.lock().remove(&image);
    });
    (
        StatusCode::ACCEPTED,
        Json(json!({"id": id, "state": "building"})),
    )
        .into_response()
}

pub async fn get_image(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    if !valid_id(&id) {
        return err(StatusCode::BAD_REQUEST, "invalid image id");
    }
    if let Some(r) = a.image_record(&id) {
        return Json(r.public()).into_response();
    }
    match a.object_get_json(&format!("images/{id}.json")).await {
        Ok(Some(v)) => match serde_json::from_value::<ImageRecord>(v) {
            Ok(r) => Json(r.public()).into_response(),
            Err(e) => err(StatusCode::BAD_GATEWAY, e),
        },
        Ok(None) => err(StatusCode::NOT_FOUND, "image not found"),
        Err(e) => fail(StatusCode::BAD_GATEWAY, e),
    }
}

pub async fn image_logs(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
) -> Response {
    require_auth!(a, headers);
    if !valid_id(&id) {
        return err(StatusCode::BAD_REQUEST, "invalid image id");
    }
    match tokio::fs::File::open(a.image_log(&id)).await {
        Ok(f) => (
            [(header::CONTENT_TYPE, "text/plain")],
            Body::from_stream(tokio_util::io::ReaderStream::new(f)),
        )
            .into_response(),
        Err(_) if a.image_record(&id).is_some() => {
            ([(header::CONTENT_TYPE, "text/plain")], "").into_response()
        }
        Err(_) => err(StatusCode::NOT_FOUND, "image not found"),
    }
}

#[derive(Deserialize)]
pub struct PurgeQuery {
    #[serde(default)]
    purge: bool,
}

pub async fn delete_image(
    State(a): State<App>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<String>,
    Query(q): Query<PurgeQuery>,
) -> Response {
    require_auth!(a, headers);
    if !valid_id(&id) {
        return err(StatusCode::BAD_REQUEST, "invalid image id");
    }
    if a.builds.lock().contains(&id) {
        return err(StatusCode::CONFLICT, "image is still building");
    }
    if a.pools
        .read()
        .values()
        .any(|p| p.spec.image.as_deref() == Some(id.as_str()))
    {
        return err(StatusCode::CONFLICT, "image is used by a warm pool");
    }
    let _lock = a.lock(&format!("image:{id}")).await;
    for path in [
        a.image_file(&id),
        a.image_record_path(&id),
        a.image_log(&id),
    ] {
        let _ = fs::remove_file(path);
    }
    a.delete_templates_for(&format!("image:{id}"));
    if q.purge {
        // Chunks are content-addressed and may be shared with other images; only the index goes.
        for key in [
            format!("images/{id}.ext4"),
            format!("images/{id}.json"),
            format!("images/{id}.index.json"),
        ] {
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

    #[test]
    fn steps_layer_over_base_config() {
        let base = oci::ImageConfig {
            env: vec!["PATH=/usr/local/bin:/usr/bin".into(), "LANG=C.UTF-8".into()],
            workdir: Some("".into()),
            entrypoint: vec![],
            cmd: vec!["python3".into()],
            user: None,
        };
        let steps: Vec<Step> = serde_json::from_value(json!([
            {"env": {"PIP_NO_CACHE_DIR": "1"}},
            {"workdir": "/app"},
            {"run": "pip --version"},
            {"workdir": "src"},
            {"user": "nobody"},
            {"entrypoint": ["/bin/sh", "-c"]},
            {"run": "true"}
        ]))
        .unwrap();
        let (config, runs) = plan(&base, &steps);
        assert_eq!(config.env["PIP_NO_CACHE_DIR"], "1");
        assert_eq!(config.env["LANG"], "C.UTF-8");
        assert_eq!(config.workdir.as_deref(), Some("/app/src"));
        assert_eq!(config.user.as_deref(), Some("nobody"));
        assert_eq!(config.entrypoint, vec!["/bin/sh", "-c"]);
        assert!(config.cmd.is_empty(), "ENTRYPOINT resets CMD");
        assert_eq!(runs.len(), 2);
        assert_eq!(runs[0].workdir.as_deref(), Some("/app"));
        assert_eq!(runs[0].env["PIP_NO_CACHE_DIR"], "1");
        assert_eq!(runs[1].workdir.as_deref(), Some("/app/src"));
    }

    #[test]
    fn sizing_has_headroom() {
        let (size, inodes) = filesystem_size(0, 10);
        assert_eq!(size, 512 * MIB);
        assert_eq!(inodes, 16_404);
        let (size, _) = filesystem_size(1024 * MIB, 0);
        assert_eq!(size, 1024 * MIB + 256 * MIB + 256 * MIB);
        assert_eq!(size % MIB, 0);
    }

    #[test]
    fn injection_replaces_hostile_paths() {
        let root = std::env::temp_dir().join(format!("meld-inject-{}", Uuid::new_v4().simple()));
        let bins = root.join("bins");
        let rootfs = root.join("rootfs");
        let outside = root.join("outside");
        fs::create_dir_all(&bins).unwrap();
        fs::create_dir_all(&rootfs).unwrap();
        fs::create_dir_all(&outside).unwrap();
        for b in ["meld-sandbox-init", "meld-sandbox-toolbox"] {
            fs::write(bins.join(b), b"bin").unwrap();
        }
        // A malicious image points /.meld-sandbox at a host directory.
        std::os::unix::fs::symlink(&outside, rootfs.join(".meld-sandbox")).unwrap();
        inject_guest(&rootfs, &bins, &GuestImageConfig::default()).unwrap();
        assert!(
            fs::symlink_metadata(rootfs.join(".meld-sandbox"))
                .unwrap()
                .is_dir()
        );
        assert!(rootfs.join(".meld-sandbox/bin/meld-sandbox-init").exists());
        assert!(fs::read_dir(&outside).unwrap().next().is_none());
        let (bytes, entries) = measure(&rootfs).unwrap();
        assert!(bytes >= 3 * 4096 && entries >= 4);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn quoting_survives_single_quotes() {
        assert_eq!(single_quote("it's"), "'it'\\''s'");
    }
}
