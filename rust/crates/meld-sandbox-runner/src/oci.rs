//! OCI registry client and layer extraction for runner-built images.
//!
//! Layer contents are tenant-controlled and the runner extracts them as root. Every entry
//! is therefore resolved inside the target root filesystem as if it were a chroot: `..`
//! components are rejected, absolute paths are re-rooted, and symbolic links met in parent
//! directories are followed only within the root. The final path component is never
//! followed; whatever exists there is replaced.

use anyhow::{Context, Result, anyhow, bail};
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    ffi::{CString, OsStr, OsString},
    fmt, fs,
    io::{self, BufRead, BufReader, Read, Write},
    os::unix::{
        ffi::OsStrExt,
        fs::{OpenOptionsExt, PermissionsExt},
    },
    path::{Component, Path, PathBuf},
    time::Duration,
};
use tokio::io::AsyncWriteExt;
use uuid::Uuid;

const MANIFEST_ACCEPT: &str = "application/vnd.oci.image.index.v1+json, \
    application/vnd.docker.distribution.manifest.list.v2+json, \
    application/vnd.oci.image.manifest.v1+json, \
    application/vnd.docker.distribution.manifest.v2+json";
const MAX_DOCUMENT_BYTES: usize = 4 << 20;
const MAX_SYMLINK_HOPS: usize = 40;
/// Populated by the guest init at boot; image content there is never extracted.
const SKIPPED_ROOTS: [&str; 3] = ["dev", "proc", "sys"];

#[derive(Clone)]
pub struct RegistryAuth {
    pub username: String,
    pub password: String,
}

impl fmt::Debug for RegistryAuth {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RegistryAuth")
            .field("username", &self.username)
            .field("password", &"<redacted>")
            .finish()
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct ImageConfig {
    /// `KEY=value` entries.
    pub env: Vec<String>,
    pub workdir: Option<String>,
    pub entrypoint: Vec<String>,
    pub cmd: Vec<String>,
    pub user: Option<String>,
}

#[derive(Debug, Clone)]
pub struct PulledImage {
    /// Normalized reference, e.g. `docker.io/library/python:3.12-slim`.
    pub reference: String,
    /// Digest of the manifest the reference resolved to (the index for multi-platform
    /// images), i.e. the digest `docker pull` reports.
    pub digest: String,
    pub config: ImageConfig,
    pub compressed_bytes: u64,
}

/// Pull `reference` for linux/amd64 and apply its layers into the existing empty dir `rootfs`.
pub async fn pull_and_extract(
    client: &reqwest::Client,
    reference: &str,
    auth: Option<&RegistryAuth>,
    rootfs: &Path,
    max_bytes: u64,
    log: &(dyn Fn(String) + Send + Sync),
) -> Result<PulledImage> {
    let parsed = Reference::parse(reference)?;
    let normalized = parsed.normalized();
    if !fs::symlink_metadata(rootfs)
        .with_context(|| format!("rootfs {}", rootfs.display()))?
        .is_dir()
    {
        bail!("rootfs {} is not a directory", rootfs.display())
    }
    let mut registry = Registry::new(client, &parsed, auth);
    log(format!("resolving {normalized}"));
    let expected = parsed.digest.as_deref();
    let (body, digest, content_type) = registry
        .fetch_document(
            &format!("manifests/{}", parsed.reference()),
            Some(MANIFEST_ACCEPT),
            expected,
        )
        .await?;
    let mut manifest = parse_manifest(&body, &content_type)?;
    let mut depth = 0;
    let (config, layers) = loop {
        match manifest {
            Manifest::Image { config, layers } => break (config, layers),
            Manifest::Index(entries) => {
                depth += 1;
                if depth > 2 {
                    bail!("image index nesting is too deep")
                }
                let chosen = select_platform(&entries)?.clone();
                validate_digest(&chosen.digest)?;
                log(format!("selected linux/amd64 manifest {}", chosen.digest));
                let (body, _, content_type) = registry
                    .fetch_document(
                        &format!("manifests/{}", chosen.digest),
                        Some(MANIFEST_ACCEPT),
                        Some(&chosen.digest),
                    )
                    .await?;
                manifest = parse_manifest(&body, &content_type)?;
            }
        }
    };
    validate_digest(&config.digest)?;
    let (config_body, _, _) = registry
        .fetch_document(
            &format!("blobs/{}", config.digest),
            None,
            Some(&config.digest),
        )
        .await?;
    let image_config = parse_image_config(&config_body)?;
    for layer in &layers {
        validate_digest(&layer.digest)?;
        check_layer_media_type(layer)?;
    }
    let compressed_bytes = layers
        .iter()
        .try_fold(0u64, |total, l| total.checked_add(l.size))
        .ok_or_else(|| anyhow!("layer sizes overflow"))?;
    if compressed_bytes > max_bytes {
        bail!("image layers total {compressed_bytes} bytes, above the {max_bytes} byte limit")
    }
    let scratch = Scratch(
        rootfs
            .parent()
            .unwrap_or_else(|| Path::new("/tmp"))
            .join(format!(".oci-download-{}", Uuid::new_v4().simple())),
    );
    fs::create_dir(&scratch.0)
        .with_context(|| format!("create download directory {}", scratch.0.display()))?;
    let mut extracted = 0u64;
    for (index, layer) in layers.iter().enumerate() {
        log(format!(
            "layer {}/{} {} ({:.1} MiB)",
            index + 1,
            layers.len(),
            layer.digest,
            layer.size as f64 / 1048576.0
        ));
        let file = scratch.0.join(format!("layer-{index}"));
        registry.download_blob(layer, &file).await?;
        let root = rootfs.to_path_buf();
        extracted = tokio::task::spawn_blocking(move || -> Result<u64> {
            let used = apply_layer_file(&file, &root, extracted, max_bytes)?;
            let _ = fs::remove_file(&file);
            Ok(used)
        })
        .await
        .context("layer extraction task")?
        .with_context(|| format!("apply layer {}", layer.digest))?;
    }
    ensure_base_dirs(rootfs)?;
    log(format!(
        "extracted {normalized}: {compressed_bytes} compressed bytes, {extracted} file bytes"
    ));
    Ok(PulledImage {
        reference: normalized,
        digest,
        config: image_config,
        compressed_bytes,
    })
}

struct Scratch(PathBuf);

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

// ---------------------------------------------------------------- references

#[derive(Debug, Clone, PartialEq)]
struct Reference {
    registry: String,
    repository: String,
    tag: Option<String>,
    digest: Option<String>,
}

impl Reference {
    fn parse(input: &str) -> Result<Self> {
        let input = input.trim();
        if input.is_empty() || input.len() > 512 {
            bail!("invalid image reference {input:?}")
        }
        let (name, digest) = match input.split_once('@') {
            Some((name, digest)) => {
                validate_digest(digest)?;
                (name, Some(digest.to_string()))
            }
            None => (input, None),
        };
        let (name, tag) = match name.rfind(':') {
            Some(i) if !name[i + 1..].contains('/') => {
                (&name[..i], Some(name[i + 1..].to_string()))
            }
            _ => (name, None),
        };
        if let Some(tag) = &tag
            && !valid_tag(tag)
        {
            bail!("invalid image tag {tag:?}")
        }
        let (registry, repository) = match name.split_once('/') {
            Some((first, rest))
                if first.contains('.') || first.contains(':') || first == "localhost" =>
            {
                (first.to_string(), rest.to_string())
            }
            _ => ("docker.io".to_string(), name.to_string()),
        };
        let registry = if registry == "index.docker.io" {
            "docker.io".to_string()
        } else {
            registry
        };
        if !valid_registry(&registry) {
            bail!("invalid registry host {registry:?}")
        }
        let repository = if registry == "docker.io" && !repository.contains('/') {
            format!("library/{repository}")
        } else {
            repository
        };
        if !valid_repository(&repository) {
            bail!(
                "invalid repository {repository:?}: names must be lowercase [a-z0-9._-] path components"
            )
        }
        Ok(Self {
            registry,
            repository,
            tag,
            digest,
        })
    }

    fn api_host(&self) -> &str {
        if self.registry == "docker.io" {
            "registry-1.docker.io"
        } else {
            &self.registry
        }
    }

    /// The manifest reference to request: digest when pinned, else tag (default `latest`).
    fn reference(&self) -> &str {
        self.digest
            .as_deref()
            .or(self.tag.as_deref())
            .unwrap_or("latest")
    }

    fn normalized(&self) -> String {
        let mut out = format!("{}/{}", self.registry, self.repository);
        match (&self.tag, &self.digest) {
            (Some(tag), _) => out.push_str(&format!(":{tag}")),
            (None, None) => out.push_str(":latest"),
            _ => {}
        }
        if let Some(digest) = &self.digest {
            out.push_str(&format!("@{digest}"));
        }
        out
    }
}

fn valid_registry(host: &str) -> bool {
    !host.is_empty()
        && host.len() <= 255
        && host
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b':'))
}

fn valid_repository(repository: &str) -> bool {
    !repository.is_empty()
        && repository.len() <= 255
        && repository.split('/').all(|c| {
            c.bytes().next().is_some_and(|b| b.is_ascii_alphanumeric())
                && c.bytes().all(|b| {
                    b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'.' | b'_' | b'-')
                })
        })
}

fn valid_tag(tag: &str) -> bool {
    tag.len() <= 128
        && tag
            .bytes()
            .next()
            .is_some_and(|b| b.is_ascii_alphanumeric() || b == b'_')
        && tag
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

fn validate_digest(digest: &str) -> Result<()> {
    let Some(hex) = digest.strip_prefix("sha256:") else {
        bail!("unsupported digest {digest:?}: only sha256 is supported")
    };
    if hex.len() != 64
        || !hex
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        bail!("invalid digest {digest:?}")
    }
    Ok(())
}

fn sha256_digest(data: &[u8]) -> String {
    format!("sha256:{}", hex::encode(Sha256::digest(data)))
}

// ---------------------------------------------------------------- registry client

enum Credential {
    Bearer(String),
    Basic,
}

struct Registry<'a> {
    client: &'a reqwest::Client,
    base: String,
    repository: String,
    auth: Option<&'a RegistryAuth>,
    credential: Option<Credential>,
}

async fn backoff(attempt: u32) {
    tokio::time::sleep(Duration::from_millis(250 << attempt)).await
}

impl<'a> Registry<'a> {
    fn new(client: &'a reqwest::Client, r: &Reference, auth: Option<&'a RegistryAuth>) -> Self {
        Self {
            client,
            base: format!("https://{}/v2/{}", r.api_host(), r.repository),
            repository: r.repository.clone(),
            auth,
            credential: None,
        }
    }

    /// GET with registry authentication: answers one 401 challenge and retries transient
    /// failures. Cross-host redirects (blob CDNs) drop the Authorization header in reqwest.
    async fn get(&mut self, path: &str, accept: Option<&str>) -> Result<reqwest::Response> {
        let url = format!("{}/{path}", self.base);
        let mut challenged = false;
        let mut attempt = 0;
        loop {
            let mut request = self.client.get(&url);
            if let Some(accept) = accept {
                request = request.header(reqwest::header::ACCEPT, accept);
            }
            request = match (&self.credential, self.auth) {
                (Some(Credential::Bearer(token)), _) => request.bearer_auth(token),
                (Some(Credential::Basic), Some(auth)) => {
                    request.basic_auth(&auth.username, Some(&auth.password))
                }
                _ => request,
            };
            let response = match request.send().await {
                Ok(response) => response,
                Err(_) if attempt < 2 => {
                    attempt += 1;
                    backoff(attempt).await;
                    continue;
                }
                Err(error) => return Err(anyhow::Error::new(error).context(format!("GET {url}"))),
            };
            let status = response.status();
            if status == reqwest::StatusCode::UNAUTHORIZED && !challenged {
                challenged = true;
                let challenge = response
                    .headers()
                    .get(reqwest::header::WWW_AUTHENTICATE)
                    .and_then(|v| v.to_str().ok())
                    .unwrap_or_default()
                    .to_string();
                self.credential = Some(self.authenticate(&challenge).await?);
                continue;
            }
            if status.is_server_error() && attempt < 2 {
                attempt += 1;
                backoff(attempt).await;
                continue;
            }
            if !status.is_success() {
                let body = response.text().await.unwrap_or_default();
                bail!(
                    "GET {url} returned {status}: {}",
                    body.chars().take(300).collect::<String>()
                )
            }
            return Ok(response);
        }
    }

    async fn authenticate(&self, challenge: &str) -> Result<Credential> {
        let (scheme, params) = parse_challenge(challenge);
        if scheme.eq_ignore_ascii_case("basic") {
            if self.auth.is_none() {
                bail!("registry requires credentials")
            }
            return Ok(Credential::Basic);
        }
        if !scheme.eq_ignore_ascii_case("bearer") {
            bail!("unsupported registry authentication challenge {challenge:?}")
        }
        let realm = params
            .get("realm")
            .ok_or_else(|| anyhow!("registry bearer challenge has no realm"))?;
        let mut url = reqwest::Url::parse(realm).context("invalid registry token realm")?;
        if url.scheme() != "https" && self.auth.is_some() {
            bail!("refusing to send registry credentials to non-HTTPS token endpoint {realm}")
        }
        let default_scope = format!("repository:{}:pull", self.repository);
        {
            let mut query = url.query_pairs_mut();
            if let Some(service) = params.get("service") {
                query.append_pair("service", service);
            }
            query.append_pair(
                "scope",
                params
                    .get("scope")
                    .map(String::as_str)
                    .unwrap_or(&default_scope),
            );
        }
        let mut request = self.client.get(url);
        if let Some(auth) = self.auth {
            request = request.basic_auth(&auth.username, Some(&auth.password));
        }
        let response = request.send().await.context("registry token request")?;
        let status = response.status();
        if !status.is_success() {
            bail!("registry token request returned {status}")
        }
        let body: Value = response
            .json()
            .await
            .context("invalid registry token response")?;
        let token = body
            .get("token")
            .or_else(|| body.get("access_token"))
            .and_then(Value::as_str)
            .filter(|t| !t.is_empty())
            .ok_or_else(|| anyhow!("registry token response has no token"))?;
        Ok(Credential::Bearer(token.to_string()))
    }

    /// Fetch a small JSON document (manifest or config) and verify its digest when known.
    async fn fetch_document(
        &mut self,
        path: &str,
        accept: Option<&str>,
        expected: Option<&str>,
    ) -> Result<(Vec<u8>, String, String)> {
        let response = self.get(path, accept).await?;
        let content_type = response
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.split(';').next())
            .unwrap_or_default()
            .trim()
            .to_string();
        let mut body = Vec::new();
        let mut stream = response.bytes_stream();
        while let Some(chunk) = stream.next().await {
            let chunk = chunk.with_context(|| format!("read {path}"))?;
            if body.len() + chunk.len() > MAX_DOCUMENT_BYTES {
                bail!("registry document {path} exceeds {MAX_DOCUMENT_BYTES} bytes")
            }
            body.extend_from_slice(&chunk);
        }
        let digest = sha256_digest(&body);
        if let Some(expected) = expected
            && digest != expected
        {
            bail!("digest mismatch for {path}: expected {expected}, got {digest}")
        }
        Ok((body, digest, content_type))
    }

    async fn download_blob(&mut self, desc: &Descriptor, dest: &Path) -> Result<()> {
        let mut last = None;
        for attempt in 0..3 {
            if attempt > 0 {
                backoff(attempt).await;
            }
            match self.download_once(desc, dest).await {
                Ok(()) => return Ok(()),
                Err(error) => {
                    let _ = tokio::fs::remove_file(dest).await;
                    last = Some(error);
                }
            }
        }
        Err(last.unwrap_or_else(|| anyhow!("download of {} failed", desc.digest)))
    }

    /// Stream one blob to disk with bounded memory, enforcing the declared size and digest.
    async fn download_once(&mut self, desc: &Descriptor, dest: &Path) -> Result<()> {
        let response = self.get(&format!("blobs/{}", desc.digest), None).await?;
        let mut file = tokio::fs::File::create(dest)
            .await
            .with_context(|| format!("create {}", dest.display()))?;
        let mut hasher = Sha256::new();
        let mut received = 0u64;
        let mut stream = response.bytes_stream();
        while let Some(chunk) = stream.next().await {
            let chunk = chunk.with_context(|| format!("download {}", desc.digest))?;
            received += chunk.len() as u64;
            if received > desc.size {
                bail!(
                    "blob {} is larger than its declared {} bytes",
                    desc.digest,
                    desc.size
                )
            }
            hasher.update(&chunk);
            file.write_all(&chunk).await?;
        }
        file.flush().await?;
        if received != desc.size {
            bail!(
                "blob {} has {received} bytes, expected {}",
                desc.digest,
                desc.size
            )
        }
        let actual = format!("sha256:{}", hex::encode(hasher.finalize()));
        if actual != desc.digest {
            bail!("digest mismatch for blob {}: got {actual}", desc.digest)
        }
        Ok(())
    }
}

/// Parse `Bearer realm="...",service="...",scope="..."`; quoted values may contain commas.
fn parse_challenge(header: &str) -> (String, HashMap<String, String>) {
    let header = header.trim();
    let (scheme, rest) = header.split_once(' ').unwrap_or((header, ""));
    let mut params = HashMap::new();
    let mut chars = rest.chars().peekable();
    loop {
        while chars.peek().is_some_and(|c| *c == ',' || c.is_whitespace()) {
            chars.next();
        }
        let mut key = String::new();
        while let Some(&c) = chars.peek() {
            if c == '=' {
                break;
            }
            key.push(c);
            chars.next();
        }
        if chars.next() != Some('=') {
            break;
        }
        let mut value = String::new();
        if chars.peek() == Some(&'"') {
            chars.next();
            while let Some(c) = chars.next() {
                match c {
                    '\\' => {
                        if let Some(next) = chars.next() {
                            value.push(next)
                        }
                    }
                    '"' => break,
                    _ => value.push(c),
                }
            }
        } else {
            while let Some(&c) = chars.peek() {
                if c == ',' {
                    break;
                }
                value.push(c);
                chars.next();
            }
        }
        params.insert(key.trim().to_ascii_lowercase(), value.trim().to_string());
    }
    (scheme.to_string(), params)
}

// ---------------------------------------------------------------- manifests

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Descriptor {
    #[serde(default)]
    media_type: String,
    digest: String,
    #[serde(default)]
    size: u64,
    #[serde(default)]
    platform: Option<Platform>,
    #[serde(default)]
    annotations: HashMap<String, String>,
}

#[derive(Clone, Debug, Deserialize)]
struct Platform {
    #[serde(default)]
    architecture: String,
    #[serde(default)]
    os: String,
    #[serde(default)]
    variant: Option<String>,
}

#[derive(Debug)]
enum Manifest {
    Index(Vec<Descriptor>),
    Image {
        config: Descriptor,
        layers: Vec<Descriptor>,
    },
}

fn parse_manifest(body: &[u8], content_type: &str) -> Result<Manifest> {
    let value: Value =
        serde_json::from_slice(body).context("registry returned an invalid manifest")?;
    let media_type = value
        .get("mediaType")
        .and_then(Value::as_str)
        .unwrap_or(content_type);
    if value.get("schemaVersion").and_then(Value::as_u64) == Some(1)
        || media_type.starts_with("application/vnd.docker.distribution.manifest.v1")
    {
        bail!(
            "Docker schema 1 manifests are not supported; push the image with a current Docker or OCI client"
        )
    }
    if let Some(entries) = value.get("manifests") {
        return Ok(Manifest::Index(
            serde_json::from_value(entries.clone()).context("invalid image index")?,
        ));
    }
    if let (Some(config), Some(layers)) = (value.get("config"), value.get("layers")) {
        return Ok(Manifest::Image {
            config: serde_json::from_value(config.clone()).context("invalid manifest config")?,
            layers: serde_json::from_value(layers.clone()).context("invalid manifest layers")?,
        });
    }
    bail!("unsupported manifest media type {media_type:?}")
}

fn select_platform(entries: &[Descriptor]) -> Result<&Descriptor> {
    let matches: Vec<&Descriptor> = entries
        .iter()
        .filter(|d| {
            d.annotations
                .get("vnd.docker.reference.type")
                .is_none_or(|t| t != "attestation-manifest")
                && d.platform
                    .as_ref()
                    .is_some_and(|p| p.os == "linux" && p.architecture == "amd64")
        })
        .collect();
    matches
        .iter()
        .find(|d| {
            d.platform
                .as_ref()
                .and_then(|p| p.variant.as_deref())
                .is_none_or(|v| v == "v1")
        })
        .or(matches.first())
        .copied()
        .ok_or_else(|| {
            let available = entries
                .iter()
                .filter_map(|d| d.platform.as_ref())
                .map(|p| format!("{}/{}", p.os, p.architecture))
                .collect::<Vec<_>>()
                .join(", ");
            anyhow!("image has no linux/amd64 variant (available: {available})")
        })
}

fn check_layer_media_type(layer: &Descriptor) -> Result<()> {
    let media_type = layer.media_type.as_str();
    if media_type.contains("zstd") {
        bail!(
            "layer {} uses zstd compression, which is not supported; rebuild the image with gzip layers",
            layer.digest
        )
    }
    if !media_type.is_empty() && !media_type.contains("tar") {
        bail!(
            "layer {} has unsupported media type {media_type}",
            layer.digest
        )
    }
    Ok(())
}

#[derive(Default, Deserialize)]
struct ConfigFile {
    #[serde(default)]
    architecture: Option<String>,
    #[serde(default)]
    os: Option<String>,
    #[serde(default)]
    config: Option<RuntimeConfig>,
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "PascalCase")]
struct RuntimeConfig {
    #[serde(default)]
    env: Option<Vec<String>>,
    #[serde(default)]
    working_dir: Option<String>,
    #[serde(default)]
    entrypoint: Option<Vec<String>>,
    #[serde(default)]
    cmd: Option<Vec<String>>,
    #[serde(default)]
    user: Option<String>,
}

fn parse_image_config(body: &[u8]) -> Result<ImageConfig> {
    let file: ConfigFile = serde_json::from_slice(body).context("invalid image configuration")?;
    if let (Some(os), Some(arch)) = (&file.os, &file.architecture)
        && (os != "linux" || arch != "amd64")
    {
        bail!("image is built for {os}/{arch}, not linux/amd64")
    }
    let config = file.config.unwrap_or_default();
    Ok(ImageConfig {
        env: config.env.unwrap_or_default(),
        workdir: config.working_dir.filter(|w| !w.is_empty()),
        entrypoint: config.entrypoint.unwrap_or_default(),
        cmd: config.cmd.unwrap_or_default(),
        user: config.user.filter(|u| !u.is_empty()),
    })
}

// ---------------------------------------------------------------- layer extraction

fn apply_layer_file(path: &Path, root: &Path, used: u64, limit: u64) -> Result<u64> {
    let file = fs::File::open(path).with_context(|| format!("open {}", path.display()))?;
    apply_compressed(BufReader::with_capacity(1 << 20, file), root, used, limit)
}

/// Detect the layer compression from its magic bytes and apply it.
fn apply_compressed<R: BufRead>(mut reader: R, root: &Path, used: u64, limit: u64) -> Result<u64> {
    let magic = reader.fill_buf()?;
    if magic.starts_with(&[0x28, 0xb5, 0x2f, 0xfd]) {
        bail!("zstd-compressed layers are not supported")
    }
    if magic.starts_with(&[0x1f, 0x8b]) {
        apply_layer(
            flate2::bufread::MultiGzDecoder::new(reader),
            root,
            used,
            limit,
        )
    } else {
        apply_layer(reader, root, used, limit)
    }
}

/// Apply one uncompressed layer tar. `used` is the file-data byte count from earlier
/// layers; the updated count is returned and may not exceed `limit`.
fn apply_layer<R: Read>(reader: R, root: &Path, used: u64, limit: u64) -> Result<u64> {
    let mut extractor = Extractor {
        root,
        privileged: nix::unistd::geteuid().is_root(),
        used,
        limit,
        created: HashSet::new(),
        dirs: Vec::new(),
        buffer: vec![0; 64 * 1024],
    };
    let mut archive = tar::Archive::new(reader);
    for entry in archive.entries().context("read layer")? {
        extractor.apply_entry(entry.context("read layer entry")?)?;
    }
    extractor.finish_dirs()?;
    Ok(extractor.used)
}

struct Meta {
    mode: u32,
    uid: u32,
    gid: u32,
    mtime: libc::time_t,
    xattrs: Vec<(Vec<u8>, Vec<u8>)>,
}

struct Extractor<'a> {
    root: &'a Path,
    privileged: bool,
    used: u64,
    limit: u64,
    /// Paths written by this layer. Whiteouts only hide content from lower layers.
    created: HashSet<PathBuf>,
    /// Directory metadata is applied after the layer so restrictive modes and mtimes
    /// are not disturbed by the directory's own children.
    dirs: Vec<(PathBuf, Meta)>,
    buffer: Vec<u8>,
}

fn display(raw: &[u8]) -> String {
    String::from_utf8_lossy(raw).into_owned()
}

/// Archive path → normal components. Leading `/` and `.` are dropped; `..` is rejected.
fn archive_components(raw: &[u8]) -> Result<Vec<OsString>> {
    let mut out = Vec::new();
    for component in Path::new(OsStr::from_bytes(raw)).components() {
        match component {
            Component::RootDir | Component::CurDir => {}
            Component::Normal(name) => out.push(name.to_os_string()),
            Component::ParentDir | Component::Prefix(_) => {
                bail!("layer entry {:?} escapes the image root", display(raw))
            }
        }
    }
    Ok(out)
}

fn is_skipped(components: &[OsString]) -> bool {
    components.len() > 1
        && SKIPPED_ROOTS
            .iter()
            .any(|r| components[0].as_os_str() == OsStr::new(r))
}

fn remove_any(path: &Path) -> Result<()> {
    match fs::symlink_metadata(path) {
        Ok(m) if m.is_dir() => {
            fs::remove_dir_all(path).with_context(|| format!("remove {}", path.display()))
        }
        Ok(_) => fs::remove_file(path).with_context(|| format!("remove {}", path.display())),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e).with_context(|| format!("inspect {}", path.display())),
    }
}

fn cstring(path: &Path) -> io::Result<CString> {
    Ok(CString::new(path.as_os_str().as_bytes())?)
}

fn set_mtime(path: &Path, mtime: libc::time_t) -> io::Result<()> {
    let path = cstring(path)?;
    let time = libc::timespec {
        tv_sec: mtime,
        tv_nsec: 0,
    };
    let times = [time, time];
    // SAFETY: valid NUL-terminated path and a two-element timespec array.
    let rc = unsafe {
        libc::utimensat(
            libc::AT_FDCWD,
            path.as_ptr(),
            times.as_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    if rc == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

fn set_xattr(path: &Path, name: &[u8], value: &[u8]) -> io::Result<()> {
    let path = cstring(path)?;
    let name = CString::new(name)?;
    // SAFETY: valid NUL-terminated strings and a value buffer of the given length.
    let rc = unsafe {
        libc::lsetxattr(
            path.as_ptr(),
            name.as_ptr(),
            value.as_ptr().cast(),
            value.len(),
            0,
        )
    };
    if rc == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

fn parse_decimal(raw: &[u8]) -> Option<u64> {
    std::str::from_utf8(raw).ok()?.trim().parse().ok()
}

fn entry_meta<R: Read>(entry: &mut tar::Entry<'_, R>) -> Result<Meta> {
    let header = entry.header();
    let mode = header.mode()? & 0o7777;
    let mut uid = header.uid()?;
    let mut gid = header.gid()?;
    let mtime = header.mtime().unwrap_or(0) as libc::time_t;
    let mut xattrs = Vec::new();
    if let Some(extensions) = entry.pax_extensions()? {
        for extension in extensions {
            let extension = extension?;
            let Ok(key) = extension.key() else { continue };
            match key {
                "uid" => uid = parse_decimal(extension.value_bytes()).unwrap_or(uid),
                "gid" => gid = parse_decimal(extension.value_bytes()).unwrap_or(gid),
                _ => {
                    if let Some(name) = key.strip_prefix("SCHILY.xattr.")
                        && (name.starts_with("user.") || name == "security.capability")
                    {
                        xattrs.push((name.as_bytes().to_vec(), extension.value_bytes().to_vec()));
                    }
                }
            }
        }
    }
    Ok(Meta {
        mode,
        uid: u32::try_from(uid).context("uid out of range")?,
        gid: u32::try_from(gid).context("gid out of range")?,
        mtime,
        xattrs,
    })
}

impl Extractor<'_> {
    fn apply_entry<R: Read>(&mut self, mut entry: tar::Entry<'_, R>) -> Result<()> {
        use tar::EntryType::*;
        let kind = entry.header().entry_type();
        // Devices are never created; PAX/GNU metadata entries are consumed by `tar`.
        if !matches!(
            kind,
            Regular | Continuous | GNUSparse | Directory | Symlink | Link | Fifo
        ) {
            return Ok(());
        }
        let raw = entry.path_bytes().into_owned();
        let components = archive_components(&raw)?;
        let Some((name, parents)) = components.split_last() else {
            return Ok(());
        };
        if is_skipped(&components) {
            return Ok(());
        }
        if let Some(target) = name.as_bytes().strip_prefix(b".wh.") {
            return self.whiteout(parents, target);
        }
        let meta = entry_meta(&mut entry)?;
        let parent = self
            .resolve(parents, true)?
            .ok_or_else(|| anyhow!("cannot create parent of {}", display(&raw)))?;
        let dest = parent.join(name);
        if is_skipped(&self.relative(&dest)) {
            return Ok(());
        }
        match kind {
            Directory => {
                match fs::symlink_metadata(&dest) {
                    Ok(m) if m.is_dir() => {}
                    Ok(_) => {
                        remove_any(&dest)?;
                        fs::create_dir(&dest)
                            .with_context(|| format!("create {}", dest.display()))?;
                    }
                    Err(e) if e.kind() == io::ErrorKind::NotFound => {
                        fs::create_dir(&dest)
                            .with_context(|| format!("create {}", dest.display()))?;
                    }
                    Err(e) => return Err(e.into()),
                }
                self.created.insert(dest.clone());
                self.dirs.push((dest, meta));
            }
            Symlink => {
                let target = entry
                    .link_name_bytes()
                    .ok_or_else(|| anyhow!("symlink {} has no target", display(&raw)))?
                    .into_owned();
                if target.is_empty() {
                    bail!("symlink {} has an empty target", display(&raw))
                }
                remove_any(&dest)?;
                std::os::unix::fs::symlink(OsStr::from_bytes(&target), &dest)
                    .with_context(|| format!("symlink {}", dest.display()))?;
                self.created.insert(dest.clone());
                self.apply_meta(&dest, &meta, false)?;
            }
            Link => {
                let target = entry
                    .link_name_bytes()
                    .ok_or_else(|| anyhow!("hard link {} has no target", display(&raw)))?
                    .into_owned();
                self.hard_link(&target, &dest)?;
            }
            Fifo => {
                remove_any(&dest)?;
                let path = cstring(&dest)?;
                // SAFETY: valid NUL-terminated path.
                if unsafe { libc::mkfifo(path.as_ptr(), 0o600) } != 0 {
                    return Err(io::Error::last_os_error())
                        .with_context(|| format!("mkfifo {}", dest.display()));
                }
                self.created.insert(dest.clone());
                self.apply_meta(&dest, &meta, true)?;
            }
            _ => self.write_file(&mut entry, &dest, &meta)?,
        }
        Ok(())
    }

    fn relative(&self, path: &Path) -> Vec<OsString> {
        path.strip_prefix(self.root)
            .map(|rel| rel.iter().map(OsStr::to_os_string).collect())
            .unwrap_or_default()
    }

    /// Resolve directory components inside the root, following symlinks as if the root
    /// were `/` (absolute targets restart at the root, `..` stops at the root). Returns a
    /// path made only of real directories. With `create`, missing directories are created
    /// and a non-directory is an error; without it, either yields `None`.
    fn resolve(&mut self, components: &[OsString], create: bool) -> Result<Option<PathBuf>> {
        let mut queue: VecDeque<OsString> = components.iter().cloned().collect();
        let mut stack: Vec<OsString> = Vec::new();
        let mut hops = 0;
        while let Some(component) = queue.pop_front() {
            let bytes = component.as_bytes();
            if bytes.is_empty() || bytes == b"." {
                continue;
            }
            if bytes == b".." {
                stack.pop();
                continue;
            }
            let mut candidate = self.root.to_path_buf();
            candidate.extend(&stack);
            candidate.push(&component);
            match fs::symlink_metadata(&candidate) {
                Ok(m) if m.file_type().is_symlink() => {
                    hops += 1;
                    if hops > MAX_SYMLINK_HOPS {
                        bail!(
                            "too many levels of symbolic links below {}",
                            candidate.display()
                        )
                    }
                    let target = fs::read_link(&candidate)?;
                    let target = target.as_os_str().as_bytes();
                    if target.starts_with(b"/") {
                        stack.clear();
                    }
                    for part in target.split(|b| *b == b'/').rev() {
                        if !part.is_empty() {
                            queue.push_front(OsStr::from_bytes(part).to_os_string());
                        }
                    }
                }
                Ok(m) if m.is_dir() => stack.push(component),
                Ok(_) if create => bail!("{} is not a directory", candidate.display()),
                Ok(_) => return Ok(None),
                Err(e) if e.kind() == io::ErrorKind::NotFound => {
                    if !create {
                        return Ok(None);
                    }
                    fs::create_dir(&candidate)
                        .with_context(|| format!("create {}", candidate.display()))?;
                    fs::set_permissions(&candidate, fs::Permissions::from_mode(0o755))?;
                    self.created.insert(candidate);
                    stack.push(component);
                }
                Err(e) => {
                    return Err(e).with_context(|| format!("inspect {}", candidate.display()));
                }
            }
        }
        let mut path = self.root.to_path_buf();
        path.extend(stack);
        Ok(Some(path))
    }

    fn whiteout(&mut self, parents: &[OsString], target: &[u8]) -> Result<()> {
        let Some(dir) = self.resolve(parents, false)? else {
            return Ok(());
        };
        if target == b".wh..opq" {
            return self.clear_lower(&dir);
        }
        if target.is_empty() || target == b"." || target == b".." || target.contains(&b'/') {
            bail!("invalid whiteout entry .wh.{}", display(target))
        }
        let victim = dir.join(OsStr::from_bytes(target));
        if !self.created.contains(&victim) {
            remove_any(&victim)?;
        }
        Ok(())
    }

    /// Opaque directory: remove everything that this layer did not write.
    fn clear_lower(&self, dir: &Path) -> Result<()> {
        for entry in fs::read_dir(dir).with_context(|| format!("read {}", dir.display()))? {
            let path = entry?.path();
            if !self.created.contains(&path) {
                remove_any(&path)?;
            } else if fs::symlink_metadata(&path)?.is_dir() {
                self.clear_lower(&path)?;
            }
        }
        Ok(())
    }

    fn hard_link(&mut self, target: &[u8], dest: &Path) -> Result<()> {
        let components = archive_components(target)?;
        let Some((name, parents)) = components.split_last() else {
            bail!("hard link {} has an empty target", dest.display())
        };
        if is_skipped(&components) {
            return Ok(());
        }
        let source = self
            .resolve(parents, false)?
            .map(|parent| parent.join(name))
            .ok_or_else(|| anyhow!("hard link target {} does not exist", display(target)))?;
        let metadata = fs::symlink_metadata(&source)
            .with_context(|| format!("hard link target {} does not exist", display(target)))?;
        if metadata.is_dir() {
            bail!("hard link target {} is a directory", display(target))
        }
        if source == dest {
            return Ok(());
        }
        remove_any(dest)?;
        // linkat without AT_SYMLINK_FOLLOW: a symlink source links the symlink itself.
        fs::hard_link(&source, dest).with_context(|| format!("link {}", dest.display()))?;
        self.created.insert(dest.to_path_buf());
        Ok(())
    }

    fn write_file<R: Read>(
        &mut self,
        entry: &mut tar::Entry<'_, R>,
        dest: &Path,
        meta: &Meta,
    ) -> Result<()> {
        if self.used.saturating_add(entry.size()) > self.limit {
            bail!("image exceeds the {} byte extraction limit", self.limit)
        }
        remove_any(dest)?;
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(dest)
            .with_context(|| format!("create {}", dest.display()))?;
        loop {
            let count = entry.read(&mut self.buffer)?;
            if count == 0 {
                break;
            }
            self.used += count as u64;
            if self.used > self.limit {
                bail!("image exceeds the {} byte extraction limit", self.limit)
            }
            file.write_all(&self.buffer[..count])?;
        }
        drop(file);
        self.created.insert(dest.to_path_buf());
        self.apply_meta(dest, meta, true)
    }

    fn apply_meta(&self, path: &Path, meta: &Meta, chmod: bool) -> Result<()> {
        if let Err(error) = std::os::unix::fs::lchown(path, Some(meta.uid), Some(meta.gid)) {
            // Unprivileged extraction (unit tests, local experiments) cannot assign owners.
            // The runner extracts as root, where an ownership failure is fatal.
            if self.privileged {
                return Err(error).with_context(|| format!("chown {}", path.display()));
            }
        }
        if chmod {
            // After chown, which clears set-ID bits.
            fs::set_permissions(path, fs::Permissions::from_mode(meta.mode))
                .with_context(|| format!("chmod {}", path.display()))?;
        }
        if self.privileged {
            // After chown, which clears file capabilities. Best effort: the target
            // filesystem may not support every namespace.
            for (name, value) in &meta.xattrs {
                let _ = set_xattr(path, name, value);
            }
        }
        let _ = set_mtime(path, meta.mtime);
        Ok(())
    }

    /// True when every component below the root is a real directory (no symlinks).
    fn is_plain_dir(&self, path: &Path) -> bool {
        let Ok(rel) = path.strip_prefix(self.root) else {
            return false;
        };
        let mut current = self.root.to_path_buf();
        for component in rel.components() {
            let Component::Normal(name) = component else {
                return false;
            };
            current.push(name);
            if !fs::symlink_metadata(&current).is_ok_and(|m| m.is_dir()) {
                return false;
            }
        }
        true
    }

    fn finish_dirs(&mut self) -> Result<()> {
        for (path, mut meta) in std::mem::take(&mut self.dirs).into_iter().rev() {
            // A later entry may have replaced the directory, or a parent, with a symlink;
            // chmod would follow it.
            if !self.is_plain_dir(&path) {
                continue;
            }
            if !self.privileged {
                // Keep unprivileged extraction able to write into it in later layers.
                meta.mode |= 0o700;
            }
            self.apply_meta(&path, &meta, true)?;
        }
        Ok(())
    }
}

/// Mount points and scratch directories the guest init expects.
fn ensure_base_dirs(root: &Path) -> Result<()> {
    for (name, mode) in [
        ("dev", 0o755),
        ("proc", 0o555),
        ("sys", 0o555),
        ("run", 0o755),
        ("tmp", 0o1777),
    ] {
        let path = root.join(name);
        if let Err(e) = fs::symlink_metadata(&path)
            && e.kind() == io::ErrorKind::NotFound
        {
            fs::create_dir(&path).with_context(|| format!("create {}", path.display()))?;
            fs::set_permissions(&path, fs::Permissions::from_mode(mode))?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::MetadataExt;
    use tar::EntryType;

    struct TempDir(PathBuf);
    impl TempDir {
        fn new() -> Self {
            let path = std::env::temp_dir().join(format!(
                "moci-{}",
                &Uuid::new_v4().simple().to_string()[..8]
            ));
            fs::create_dir(&path).unwrap();
            Self(path)
        }
    }
    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    /// Fixture: `<tmp>/root` is the image root and `<tmp>/outside` stands in for the host.
    struct Fixture {
        _tmp: TempDir,
        root: PathBuf,
        outside: PathBuf,
    }
    impl Fixture {
        fn new() -> Self {
            let tmp = TempDir::new();
            let root = tmp.0.join("root");
            let outside = tmp.0.join("outside");
            fs::create_dir(&root).unwrap();
            fs::create_dir(&outside).unwrap();
            fs::write(outside.join("victim"), "host").unwrap();
            Self {
                _tmp: tmp,
                root,
                outside,
            }
        }
        fn apply(&self, layer: &[u8]) -> Result<u64> {
            apply_layer(layer, &self.root, 0, u64::MAX)
        }
        fn outside_bytes(&self) -> Vec<u8> {
            self.outside.as_os_str().as_bytes().to_vec()
        }
        fn outside_untouched(&self) {
            let names: Vec<_> = fs::read_dir(&self.outside)
                .unwrap()
                .map(|e| e.unwrap().file_name())
                .collect();
            assert_eq!(names, vec![OsString::from("victim")]);
            assert_eq!(fs::read(self.outside.join("victim")).unwrap(), b"host");
        }
    }

    enum E<'a> {
        Dir(&'a [u8]),
        File(&'a [u8], &'a [u8]),
        Sym(&'a [u8], &'a [u8]),
        Hard(&'a [u8], &'a [u8]),
        Dev(&'a [u8]),
    }

    /// Writes raw names so tests can include `..` and absolute paths, which
    /// `tar::Header::set_path` refuses.
    fn layer(entries: &[E<'_>]) -> Vec<u8> {
        let mut builder = tar::Builder::new(Vec::new());
        for entry in entries {
            let empty: &[u8] = &[];
            let (kind, path, link, data): (EntryType, &[u8], Option<&[u8]>, &[u8]) = match entry {
                E::Dir(p) => (EntryType::Directory, *p, None, empty),
                E::File(p, d) => (EntryType::Regular, *p, None, *d),
                E::Sym(p, l) => (EntryType::Symlink, *p, Some(*l), empty),
                E::Hard(p, l) => (EntryType::Link, *p, Some(*l), empty),
                E::Dev(p) => (EntryType::Char, *p, None, empty),
            };
            let mut header = tar::Header::new_gnu();
            header.set_entry_type(kind);
            header.set_size(data.len() as u64);
            header.set_mode(if kind == EntryType::Directory {
                0o755
            } else {
                0o644
            });
            header.set_mtime(1_700_000_000);
            header.set_uid(0);
            header.set_gid(0);
            let old = header.as_old_mut();
            old.name.fill(0);
            old.name[..path.len()].copy_from_slice(path);
            if let Some(link) = link {
                old.linkname.fill(0);
                old.linkname[..link.len()].copy_from_slice(link);
            }
            header.set_cksum();
            builder.append(&header, data).unwrap();
        }
        builder.into_inner().unwrap()
    }

    fn join(a: &[u8], b: &[u8]) -> Vec<u8> {
        [a, b].concat()
    }

    #[test]
    fn reference_parsing() {
        let cases = [
            (
                "python",
                "docker.io/library/python:latest",
                "registry-1.docker.io",
                "library/python",
                "latest",
            ),
            (
                "python:3.12-slim",
                "docker.io/library/python:3.12-slim",
                "registry-1.docker.io",
                "library/python",
                "3.12-slim",
            ),
            (
                "bitnami/redis:7",
                "docker.io/bitnami/redis:7",
                "registry-1.docker.io",
                "bitnami/redis",
                "7",
            ),
            (
                "index.docker.io/library/alpine",
                "docker.io/library/alpine:latest",
                "registry-1.docker.io",
                "library/alpine",
                "latest",
            ),
            (
                "ghcr.io/org/app:v1.2",
                "ghcr.io/org/app:v1.2",
                "ghcr.io",
                "org/app",
                "v1.2",
            ),
            (
                "localhost:5000/foo",
                "localhost:5000/foo:latest",
                "localhost:5000",
                "foo",
                "latest",
            ),
            (
                "registry.example.com:8443/a/b/c:dev",
                "registry.example.com:8443/a/b/c:dev",
                "registry.example.com:8443",
                "a/b/c",
                "dev",
            ),
            (
                "localhost/img",
                "localhost/img:latest",
                "localhost",
                "img",
                "latest",
            ),
        ];
        for (input, normalized, host, repo, reference) in cases {
            let r = Reference::parse(input).unwrap();
            assert_eq!(r.normalized(), normalized, "{input}");
            assert_eq!(r.api_host(), host, "{input}");
            assert_eq!(r.repository, repo, "{input}");
            assert_eq!(r.reference(), reference, "{input}");
        }
        let digest = format!("sha256:{}", "a".repeat(64));
        let r = Reference::parse(&format!("alpine@{digest}")).unwrap();
        assert_eq!(r.reference(), digest);
        assert_eq!(r.normalized(), format!("docker.io/library/alpine@{digest}"));
        let r = Reference::parse(&format!("alpine:3.20@{digest}")).unwrap();
        assert_eq!(r.reference(), digest);
        assert_eq!(
            r.normalized(),
            format!("docker.io/library/alpine:3.20@{digest}")
        );
        for bad in [
            "",
            "Python",
            "alpine:",
            "alpine:-x",
            "alpine@sha256:abc",
            "alpine@sha512:abcd",
            "foo//bar",
            "foo/../bar",
            "ghcr.io/org/app:v1/x",
            "a b",
        ] {
            assert!(Reference::parse(bad).is_err(), "{bad:?} should fail");
        }
    }

    #[test]
    fn challenge_parsing() {
        let (scheme, p) = parse_challenge(
            r#"Bearer realm="https://auth.docker.io/token",service="registry.docker.io",scope="repository:library/python:pull,push""#,
        );
        assert_eq!(scheme, "Bearer");
        assert_eq!(p["realm"], "https://auth.docker.io/token");
        assert_eq!(p["service"], "registry.docker.io");
        assert_eq!(p["scope"], "repository:library/python:pull,push");
        let (scheme, p) = parse_challenge(r#"Basic realm=Registry, charset="UTF-8""#);
        assert_eq!(scheme, "Basic");
        assert_eq!(p["realm"], "Registry");
        assert_eq!(p["charset"], "UTF-8");
        assert!(parse_challenge("").1.is_empty());
    }

    fn descriptor(
        digest_char: char,
        os: &str,
        arch: &str,
        variant: Option<&str>,
        attestation: bool,
    ) -> Value {
        let mut d = serde_json::json!({
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": format!("sha256:{}", digest_char.to_string().repeat(64)),
            "size": 100,
            "platform": {"os": os, "architecture": arch},
        });
        if let Some(v) = variant {
            d["platform"]["variant"] = v.into();
        }
        if attestation {
            d["annotations"] =
                serde_json::json!({"vnd.docker.reference.type": "attestation-manifest"});
        }
        d
    }

    #[test]
    fn index_platform_selection() {
        let index = serde_json::json!({
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                descriptor('a', "linux", "arm64", Some("v8"), false),
                descriptor('b', "unknown", "unknown", None, true),
                descriptor('c', "linux", "amd64", Some("v3"), false),
                descriptor('d', "linux", "amd64", None, false),
            ]
        });
        let Manifest::Index(entries) = parse_manifest(index.to_string().as_bytes(), "").unwrap()
        else {
            panic!("expected index")
        };
        assert!(select_platform(&entries).unwrap().digest.ends_with('d'));
        let entries: Vec<Descriptor> = serde_json::from_value(serde_json::json!([
            descriptor('c', "linux", "amd64", Some("v3"), false),
            descriptor('e', "linux", "amd64", None, true),
        ]))
        .unwrap();
        assert!(select_platform(&entries).unwrap().digest.ends_with('c'));
        let entries: Vec<Descriptor> = serde_json::from_value(serde_json::json!([
            descriptor('a', "linux", "arm64", None, false),
            descriptor('f', "windows", "amd64", None, false),
        ]))
        .unwrap();
        let error = select_platform(&entries).unwrap_err().to_string();
        assert!(
            error.contains("linux/arm64") && error.contains("windows/amd64"),
            "{error}"
        );
    }

    #[test]
    fn manifest_kinds() {
        let docker_list = serde_json::json!({
            "schemaVersion": 2,
            "mediaType": "application/vnd.docker.distribution.manifest.list.v2+json",
            "manifests": [descriptor('d', "linux", "amd64", None, false)]
        });
        assert!(matches!(
            parse_manifest(docker_list.to_string().as_bytes(), "").unwrap(),
            Manifest::Index(_)
        ));
        let image = serde_json::json!({
            "schemaVersion": 2,
            "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "digest": format!("sha256:{}", "1".repeat(64)), "size": 10},
            "layers": [{"mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip", "digest": format!("sha256:{}", "2".repeat(64)), "size": 20}]
        });
        let Manifest::Image { config, layers } = parse_manifest(
            image.to_string().as_bytes(),
            "application/vnd.docker.distribution.manifest.v2+json",
        )
        .unwrap() else {
            panic!("expected image")
        };
        assert_eq!(config.size, 10);
        assert_eq!(layers[0].size, 20);
        let schema1 = serde_json::json!({"schemaVersion": 1, "name": "x", "fsLayers": []});
        let error = parse_manifest(schema1.to_string().as_bytes(), "")
            .unwrap_err()
            .to_string();
        assert!(error.contains("schema 1"), "{error}");
        let error = parse_manifest(
            b"{}",
            "application/vnd.docker.distribution.manifest.v1+prettyjws",
        )
        .unwrap_err()
        .to_string();
        assert!(error.contains("schema 1"), "{error}");
        assert!(parse_manifest(b"not json", "").is_err());
        assert!(parse_manifest(b"{\"schemaVersion\":2}", "").is_err());
    }

    #[test]
    fn layer_media_types() {
        let d = |m: &str| Descriptor {
            media_type: m.into(),
            digest: String::new(),
            size: 0,
            platform: None,
            annotations: HashMap::new(),
        };
        assert!(check_layer_media_type(&d("application/vnd.oci.image.layer.v1.tar+gzip")).is_ok());
        assert!(
            check_layer_media_type(&d("application/vnd.docker.image.rootfs.diff.tar.gzip")).is_ok()
        );
        assert!(check_layer_media_type(&d("application/vnd.oci.image.layer.v1.tar")).is_ok());
        assert!(
            check_layer_media_type(&d("application/vnd.oci.image.layer.v1.tar+zstd"))
                .unwrap_err()
                .to_string()
                .contains("zstd")
        );
        assert!(check_layer_media_type(&d("application/vnd.in-toto+json")).is_err());
    }

    #[test]
    fn image_config_parsing() {
        let body = serde_json::json!({
            "architecture": "amd64", "os": "linux",
            "config": {"Env": ["PATH=/usr/bin", "LANG=C.UTF-8"], "WorkingDir": "", "Entrypoint": null, "Cmd": ["python3"], "User": "1000"}
        });
        let c = parse_image_config(body.to_string().as_bytes()).unwrap();
        assert_eq!(c.env, vec!["PATH=/usr/bin", "LANG=C.UTF-8"]);
        assert_eq!(c.workdir, None);
        assert!(c.entrypoint.is_empty());
        assert_eq!(c.cmd, vec!["python3"]);
        assert_eq!(c.user.as_deref(), Some("1000"));
        assert_eq!(parse_image_config(b"{}").unwrap(), ImageConfig::default());
        let arm = serde_json::json!({"architecture": "arm64", "os": "linux"});
        assert!(parse_image_config(arm.to_string().as_bytes()).is_err());
    }

    #[test]
    fn digests() {
        assert!(validate_digest(&sha256_digest(b"x")).is_ok());
        assert!(validate_digest("sha256:ABC").is_err());
        assert!(validate_digest(&format!("sha256:{}", "A".repeat(64))).is_err());
        assert!(validate_digest(&format!("sha256:{}/..", "a".repeat(62))).is_err());
    }

    #[test]
    fn extracts_files_dirs_links() {
        let f = Fixture::new();
        f.apply(&layer(&[
            E::Dir(b"./usr/"),
            E::Dir(b"usr/bin"),
            E::File(b"usr/bin/tool", b"#!/bin/sh\n"),
            E::Sym(b"bin", b"usr/bin"),
            E::Hard(b"usr/bin/tool2", b"usr/bin/tool"),
            E::File(b"/etc/hostname", b"img\n"),
        ]))
        .unwrap();
        assert_eq!(
            fs::read(f.root.join("usr/bin/tool")).unwrap(),
            b"#!/bin/sh\n"
        );
        assert_eq!(fs::read(f.root.join("bin/tool")).unwrap(), b"#!/bin/sh\n");
        assert_eq!(
            fs::read_link(f.root.join("bin")).unwrap(),
            Path::new("usr/bin")
        );
        assert_eq!(
            fs::metadata(f.root.join("usr/bin/tool")).unwrap().nlink(),
            2
        );
        assert_eq!(fs::read(f.root.join("etc/hostname")).unwrap(), b"img\n");
        assert_eq!(
            fs::metadata(f.root.join("usr/bin/tool")).unwrap().mtime(),
            1_700_000_000
        );
        // Writing through an in-root symlinked parent lands at the link's target.
        f.apply(&layer(&[E::File(b"bin/other", b"x")])).unwrap();
        assert!(f.root.join("usr/bin/other").is_file());
        f.outside_untouched();
    }

    #[test]
    fn rejects_parent_dir_entries() {
        let f = Fixture::new();
        for raw in [
            &b"../escape"[..],
            b"a/../../escape",
            b"./../escape",
            b"/../escape",
        ] {
            assert!(
                f.apply(&layer(&[E::File(raw, b"x")])).is_err(),
                "{}",
                display(raw)
            );
        }
        assert!(!f.root.parent().unwrap().join("escape").exists());
        f.outside_untouched();
    }

    #[test]
    fn absolute_entry_paths_are_rerooted() {
        let f = Fixture::new();
        let path = join(&f.outside_bytes(), b"/pwned");
        f.apply(&layer(&[E::File(&path, b"x")])).unwrap();
        f.outside_untouched();
        let rerooted = f
            .root
            .join(f.outside.strip_prefix("/").unwrap())
            .join("pwned");
        assert!(rerooted.is_file());
    }

    #[test]
    fn absolute_symlink_parent_stays_in_root() {
        let f = Fixture::new();
        let outside = f.outside_bytes();
        f.apply(&layer(&[
            E::Sym(b"link", &outside),
            E::File(b"link/pwned", b"x"),
            E::Sym(b"etc", b"/"),
            E::File(b"etc/passwd", b"root:x"),
        ]))
        .unwrap();
        f.outside_untouched();
        assert!(
            f.root
                .join(f.outside.strip_prefix("/").unwrap())
                .join("pwned")
                .is_file()
        );
        assert_eq!(fs::read(f.root.join("passwd")).unwrap(), b"root:x");
    }

    #[test]
    fn relative_symlink_parent_is_clamped_at_root() {
        let f = Fixture::new();
        f.apply(&layer(&[
            E::Dir(b"a"),
            E::Sym(b"a/up", b"../../../../../.."),
            E::File(b"a/up/pwned", b"x"),
            E::Sym(b"b", b"a/up/../.."),
            E::File(b"b/also", b"y"),
        ]))
        .unwrap();
        assert!(f.root.join("pwned").is_file());
        assert!(f.root.join("also").is_file());
        assert!(!f.root.parent().unwrap().join("pwned").exists());
        f.outside_untouched();
    }

    #[test]
    fn symlink_loops_fail() {
        let f = Fixture::new();
        let error = f
            .apply(&layer(&[
                E::Sym(b"a", b"b"),
                E::Sym(b"b", b"a"),
                E::File(b"a/x", b"x"),
            ]))
            .unwrap_err();
        assert!(
            format!("{error:#}").contains("too many levels"),
            "{error:#}"
        );
        let f = Fixture::new();
        assert!(
            f.apply(&layer(&[
                E::Sym(b"self", b"self/x"),
                E::File(b"self/y", b"")
            ]))
            .is_err()
        );
        f.outside_untouched();
    }

    #[test]
    fn final_component_symlink_is_replaced_not_followed() {
        let f = Fixture::new();
        let victim = join(&f.outside_bytes(), b"/victim");
        f.apply(&layer(&[E::Sym(b"f", &victim)])).unwrap();
        f.apply(&layer(&[E::File(b"f", b"data")])).unwrap();
        f.outside_untouched();
        assert!(
            !fs::symlink_metadata(f.root.join("f"))
                .unwrap()
                .file_type()
                .is_symlink()
        );
        assert_eq!(fs::read(f.root.join("f")).unwrap(), b"data");
        // Same layer, and a directory entry over a symlink.
        let f = Fixture::new();
        let outside = f.outside_bytes();
        f.apply(&layer(&[
            E::Sym(b"g", &victim),
            E::File(b"g", b"data"),
            E::Sym(b"d", &outside),
            E::Dir(b"d"),
            E::File(b"d/x", b"x"),
        ]))
        .unwrap();
        f.outside_untouched();
        assert!(f.root.join("d/x").is_file());
    }

    #[test]
    fn deferred_directory_metadata_does_not_follow_replacement_symlink() {
        let f = Fixture::new();
        let outside = f.outside_bytes();
        let before = fs::metadata(&f.outside).unwrap().mode();
        let mut tar = layer(&[E::Dir(b"d"), E::Sym(b"d", &outside)]);
        // Make the directory entry restrictive so a followed chmod would be visible.
        tar[100..108].copy_from_slice(b"0000500\0");
        let mut header = tar::Header::new_old();
        header.as_mut_bytes().copy_from_slice(&tar[..512]);
        header.set_cksum();
        tar[..512].copy_from_slice(header.as_bytes());
        f.apply(&tar).unwrap();
        assert_eq!(fs::metadata(&f.outside).unwrap().mode(), before);
        f.outside_untouched();
    }

    #[test]
    fn hard_links_cannot_escape() {
        let f = Fixture::new();
        let victim = join(&f.outside_bytes(), b"/victim");
        assert!(
            f.apply(&layer(&[E::Hard(b"hl", b"../outside/victim")]))
                .is_err()
        );
        // Absolute and symlink-parent targets resolve inside the root, where the file is absent.
        assert!(f.apply(&layer(&[E::Hard(b"hl", &victim)])).is_err());
        let outside = f.outside_bytes();
        assert!(
            f.apply(&layer(&[
                E::Sym(b"link", &outside),
                E::Hard(b"hl", b"link/victim")
            ]))
            .is_err()
        );
        assert_eq!(fs::metadata(f.outside.join("victim")).unwrap().nlink(), 1);
        // A hard link to a symlink links the symlink itself.
        f.apply(&layer(&[E::Sym(b"s", &victim), E::Hard(b"s2", b"s")]))
            .unwrap();
        assert!(
            fs::symlink_metadata(f.root.join("s2"))
                .unwrap()
                .file_type()
                .is_symlink()
        );
        assert_eq!(fs::metadata(f.outside.join("victim")).unwrap().nlink(), 1);
        f.outside_untouched();
    }

    #[test]
    fn whiteouts_cannot_escape() {
        let f = Fixture::new();
        let outside = f.outside_bytes();
        f.apply(&layer(&[
            E::Sym(b"link", &outside),
            E::File(b"link/.wh.victim", b""),
        ]))
        .unwrap();
        f.apply(&layer(&[E::File(b"link/.wh..wh..opq", b"")]))
            .unwrap();
        f.apply(&layer(&[
            E::Sym(b"up", b"../.."),
            E::File(b"up/outside/.wh.victim", b""),
        ]))
        .unwrap();
        f.outside_untouched();
        assert!(f.apply(&layer(&[E::File(b".wh...", b"")])).is_err());
        assert!(f.apply(&layer(&[E::File(b".wh.", b"")])).is_err());
    }

    #[test]
    fn whiteouts_apply_to_lower_layers_only() {
        let f = Fixture::new();
        f.apply(&layer(&[
            E::File(b"a/b", b"1"),
            E::File(b"a/c", b"1"),
            E::File(b"a/sub/deep", b"1"),
            E::File(b"d", b"1"),
            E::File(b"keep", b"1"),
        ]))
        .unwrap();
        f.apply(&layer(&[
            E::File(b".wh.d", b""),
            E::File(b"a/new", b"2"),
            E::File(b"a/.wh..wh..opq", b""),
            E::File(b"same", b"2"),
            E::File(b".wh.same", b""),
            E::File(b".wh.missing", b""),
            E::File(b"nodir/.wh.x", b""),
        ]))
        .unwrap();
        assert!(!f.root.join("d").exists());
        assert!(!f.root.join("a/b").exists() && !f.root.join("a/c").exists());
        assert!(!f.root.join("a/sub").exists());
        assert!(f.root.join("a/new").is_file());
        assert!(f.root.join("keep").is_file());
        assert!(
            f.root.join("same").is_file(),
            "same-layer whiteout must not hide"
        );
        assert!(!f.root.join("nodir").exists());
        // Opaque marker first, then new content.
        f.apply(&layer(&[
            E::File(b"a/.wh..wh..opq", b""),
            E::File(b"a/newer", b"3"),
        ]))
        .unwrap();
        assert!(!f.root.join("a/new").exists());
        assert!(f.root.join("a/newer").is_file());
        // Whiting out a directory removes its tree.
        f.apply(&layer(&[E::File(b".wh.a", b"")])).unwrap();
        assert!(!f.root.join("a").exists());
    }

    #[test]
    fn skips_devices_and_pseudo_filesystems() {
        let f = Fixture::new();
        f.apply(&layer(&[
            E::Dir(b"dev"),
            E::Dev(b"dev/null"),
            E::File(b"dev/shm/x", b"x"),
            E::File(b"proc/1/status", b"x"),
            E::File(b"sys/kernel", b"x"),
            E::Dev(b"evil-dev"),
            E::Sym(b"p", b"/proc"),
            E::File(b"p/self", b"x"),
        ]))
        .unwrap();
        assert!(f.root.join("dev").is_dir());
        assert_eq!(fs::read_dir(f.root.join("dev")).unwrap().count(), 0);
        // `p -> /proc` resolves inside the root; the directory may be created but stays empty.
        assert!(!f.root.join("proc/1").exists() && !f.root.join("proc/self").exists());
        assert!(!f.root.join("sys").exists());
        assert!(!f.root.join("evil-dev").exists());
        ensure_base_dirs(&f.root).unwrap();
        for d in ["dev", "proc", "sys", "run", "tmp"] {
            assert!(f.root.join(d).is_dir(), "{d}");
        }
        assert_eq!(
            fs::metadata(f.root.join("tmp")).unwrap().mode() & 0o7777,
            0o1777
        );
    }

    #[test]
    fn non_directory_parent_is_an_error() {
        let f = Fixture::new();
        assert!(
            f.apply(&layer(&[
                E::File(b"file", b"x"),
                E::File(b"file/child", b"y")
            ]))
            .is_err()
        );
    }

    #[test]
    fn extraction_budget() {
        let f = Fixture::new();
        let tar = layer(&[E::File(b"a", &[0u8; 600]), E::File(b"b", &[0u8; 600])]);
        let error = apply_layer(&tar[..], &f.root, 0, 1000).unwrap_err();
        assert!(error.to_string().contains("extraction limit"), "{error}");
        assert_eq!(apply_layer(&tar[..], &f.root, 0, 1200).unwrap(), 1200);
        assert!(
            apply_layer(&tar[..], &f.root, 100, 1200).is_err(),
            "earlier layers count"
        );
    }

    #[test]
    fn compression_detection() {
        let f = Fixture::new();
        let tar = layer(&[E::File(b"gz", b"compressed")]);
        let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        encoder.write_all(&tar).unwrap();
        let gz = encoder.finish().unwrap();
        apply_compressed(&gz[..], &f.root, 0, u64::MAX).unwrap();
        assert_eq!(fs::read(f.root.join("gz")).unwrap(), b"compressed");
        apply_compressed(&layer(&[E::File(b"plain", b"p")])[..], &f.root, 0, u64::MAX).unwrap();
        assert!(f.root.join("plain").is_file());
        let zstd = [0x28u8, 0xb5, 0x2f, 0xfd, 0, 0, 0, 0];
        let error = apply_compressed(&zstd[..], &f.root, 0, u64::MAX).unwrap_err();
        assert!(error.to_string().contains("zstd"));
    }
}
