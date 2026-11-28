//! S3-compatible object storage (path-style URLs, AWS Signature Version 4).
//! Every helper is a no-op when no endpoint is configured; local files are the cache.
//!
//! [`Objects`] needs only configuration and an HTTP client, so the per-VM disk server process
//! (see [`crate::diskserve`]) uses the same code as the runner to fetch base-image chunks.

use crate::{App, Args, HttpError, hmac_sha, sha256_file};
use anyhow::{Result, anyhow};
use axum::http::StatusCode;
use futures_util::StreamExt;
use reqwest::Client;
use sha2::{Digest, Sha256};
use std::{fs, path::Path, time::Duration};
use tokio::io::AsyncWriteExt;
use uuid::Uuid;

#[derive(Clone, Copy)]
pub(crate) struct Objects<'a> {
    pub args: &'a Args,
    pub client: &'a Client,
}

impl App {
    pub(crate) fn objects(&self) -> Objects<'_> {
        Objects {
            args: &self.args,
            client: &self.client,
        }
    }
    pub(crate) fn s3_enabled(&self) -> bool {
        self.objects().enabled()
    }
    pub(crate) async fn object_put(&self, key: &str, path: &Path) -> Result<()> {
        self.objects().put(key, path).await
    }
    /// Download `key` unless `path` already exists.
    pub(crate) async fn object_get(&self, key: &str, path: &Path) -> Result<()> {
        if path.exists() || !self.s3_enabled() {
            return Ok(());
        }
        self.object_fetch(key, path).await
    }
    pub(crate) async fn object_fetch(&self, key: &str, path: &Path) -> Result<()> {
        self.objects().fetch(key, path).await
    }
    pub(crate) async fn object_get_json(&self, key: &str) -> Result<Option<serde_json::Value>> {
        self.objects().get_json(key).await
    }
    pub(crate) async fn object_put_json(&self, key: &str, value: &serde_json::Value) -> Result<()> {
        self.objects().put_json(key, value).await
    }
    pub(crate) async fn object_delete(&self, key: &str) -> Result<()> {
        self.objects().delete(key).await
    }
}

impl Objects<'_> {
    pub(crate) fn enabled(&self) -> bool {
        self.args.s3_endpoint.is_some()
    }
    fn request(
        &self,
        method: reqwest::Method,
        key: &str,
        payload_hash: &str,
    ) -> Result<reqwest::RequestBuilder> {
        let endpoint = self
            .args
            .s3_endpoint
            .as_ref()
            .ok_or_else(|| anyhow!("S3 is not configured"))?
            .trim_end_matches('/');
        let bucket = self
            .args
            .s3_bucket
            .as_ref()
            .ok_or_else(|| anyhow!("S3 bucket is not configured"))?;
        let access = self
            .args
            .s3_access_key
            .as_ref()
            .ok_or_else(|| anyhow!("S3 access key is not configured"))?;
        let secret = self
            .args
            .s3_secret_key
            .as_ref()
            .ok_or_else(|| anyhow!("S3 secret key is not configured"))?;
        let url = format!("{endpoint}/{bucket}/{key}");
        let parsed = reqwest::Url::parse(&url)?;
        let host = parsed
            .host_str()
            .ok_or_else(|| anyhow!("invalid S3 endpoint"))?;
        let host = parsed
            .port()
            .map(|p| format!("{host}:{p}"))
            .unwrap_or_else(|| host.to_string());
        let now = chrono::Utc::now();
        let timestamp = now.format("%Y%m%dT%H%M%SZ").to_string();
        let date = now.format("%Y%m%d").to_string();
        let canonical_headers =
            format!("host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{timestamp}\n");
        let signed_headers = "host;x-amz-content-sha256;x-amz-date";
        let canonical = format!(
            "{}\n{}\n\n{}\n{}\n{}",
            method.as_str(),
            parsed.path(),
            canonical_headers,
            signed_headers,
            payload_hash
        );
        let scope = format!("{date}/{}/s3/aws4_request", self.args.s3_region);
        let string_to_sign = format!(
            "AWS4-HMAC-SHA256\n{timestamp}\n{scope}\n{}",
            hex::encode(Sha256::digest(canonical.as_bytes()))
        );
        let k_date = hmac_sha(format!("AWS4{secret}").as_bytes(), date.as_bytes());
        let k_region = hmac_sha(&k_date, self.args.s3_region.as_bytes());
        let k_service = hmac_sha(&k_region, b"s3");
        let signature = hex::encode(hmac_sha(
            &hmac_sha(&k_service, b"aws4_request"),
            string_to_sign.as_bytes(),
        ));
        let authorization = format!(
            "AWS4-HMAC-SHA256 Credential={access}/{scope}, SignedHeaders={signed_headers}, Signature={signature}"
        );
        Ok(self
            .client
            .request(method, url)
            .header("host", host)
            .header("x-amz-date", timestamp)
            .header("x-amz-content-sha256", payload_hash)
            .header("authorization", authorization))
    }
    pub(crate) async fn put(&self, key: &str, path: &Path) -> Result<()> {
        if !self.enabled() {
            return Ok(());
        }
        let path = path.to_path_buf();
        let hash_path = path.clone();
        let payload_hash = tokio::task::spawn_blocking(move || sha256_file(&hash_path)).await??;
        let length = fs::metadata(&path)?.len();
        let mut last_error = None;
        for attempt in 0..3 {
            let file = tokio::fs::File::open(&path).await?;
            let body = reqwest::Body::wrap_stream(tokio_util::io::ReaderStream::new(file));
            match self
                .request(reqwest::Method::PUT, key, &payload_hash)?
                .header("content-length", length)
                .body(body)
                .send()
                .await
            {
                Ok(response) if response.status().is_success() => return Ok(()),
                Ok(response) => {
                    last_error = Some(anyhow!(
                        "S3 PUT returned {}: {}",
                        response.status(),
                        response.text().await.unwrap_or_default()
                    ))
                }
                Err(error) => last_error = Some(error.into()),
            }
            tokio::time::sleep(Duration::from_millis(100 * (1 << attempt))).await;
        }
        Err(last_error.unwrap_or_else(|| anyhow!("S3 PUT failed")))
    }
    /// Upload a small in-memory object (e.g. one base-image chunk).
    pub(crate) async fn put_bytes(&self, key: &str, body: Vec<u8>) -> Result<()> {
        if !self.enabled() {
            return Ok(());
        }
        let hash = hex::encode(Sha256::digest(&body));
        let mut last_error = None;
        for attempt in 0..3 {
            match self
                .request(reqwest::Method::PUT, key, &hash)?
                .header("content-length", body.len())
                .body(body.clone())
                .send()
                .await
            {
                Ok(response) if response.status().is_success() => return Ok(()),
                Ok(response) => {
                    last_error = Some(anyhow!("S3 PUT {key} returned {}", response.status()))
                }
                Err(error) => last_error = Some(error.into()),
            }
            tokio::time::sleep(Duration::from_millis(100 * (1 << attempt))).await;
        }
        Err(last_error.unwrap_or_else(|| anyhow!("S3 PUT failed")))
    }
    pub(crate) async fn exists(&self, key: &str) -> Result<bool> {
        if !self.enabled() {
            return Ok(false);
        }
        let empty_hash = hex::encode(Sha256::digest([]));
        let response = self
            .request(reqwest::Method::HEAD, key, &empty_hash)?
            .send()
            .await?;
        Ok(response.status().is_success())
    }
    /// Always download `key`, replacing `path` atomically. A missing object is a 404
    /// [`HttpError`] and is not retried.
    pub(crate) async fn fetch(&self, key: &str, path: &Path) -> Result<()> {
        if !self.enabled() {
            return Err(HttpError::new(
                StatusCode::NOT_FOUND,
                format!("{key} is not available locally"),
            )
            .into());
        }
        let empty_hash = hex::encode(Sha256::digest([]));
        let temporary = path.with_extension(format!("download-{}", Uuid::new_v4().simple()));
        let mut last_error = None;
        for attempt in 0..3 {
            match self
                .request(reqwest::Method::GET, key, &empty_hash)?
                .send()
                .await
            {
                Ok(response) if response.status() == reqwest::StatusCode::NOT_FOUND => {
                    return Err(HttpError::new(
                        StatusCode::NOT_FOUND,
                        format!("object {key} not found"),
                    )
                    .into());
                }
                Ok(response) if response.status().is_success() => {
                    let mut file = tokio::fs::File::create(&temporary).await?;
                    let mut stream = response.bytes_stream();
                    let mut failed = None;
                    while let Some(chunk) = stream.next().await {
                        match chunk {
                            Ok(chunk) => {
                                if let Err(error) = file.write_all(&chunk).await {
                                    failed = Some(error.into());
                                    break;
                                }
                            }
                            Err(error) => {
                                failed = Some(error.into());
                                break;
                            }
                        }
                    }
                    if let Some(error) = failed {
                        last_error = Some(error);
                        let _ = tokio::fs::remove_file(&temporary).await;
                    } else {
                        file.sync_all().await?;
                        fs::rename(&temporary, path)?;
                        return Ok(());
                    }
                }
                Ok(response) => {
                    last_error = Some(anyhow!(
                        "S3 GET returned {}: {}",
                        response.status(),
                        response.text().await.unwrap_or_default()
                    ))
                }
                Err(error) => last_error = Some(error.into()),
            }
            tokio::time::sleep(Duration::from_millis(100 * (1 << attempt))).await;
        }
        let _ = tokio::fs::remove_file(&temporary).await;
        Err(last_error.unwrap_or_else(|| anyhow!("S3 GET failed")))
    }
    /// Small JSON documents stored next to large objects (image/volume metadata).
    pub(crate) async fn get_json(&self, key: &str) -> Result<Option<serde_json::Value>> {
        if !self.enabled() {
            return Ok(None);
        }
        let empty_hash = hex::encode(Sha256::digest([]));
        let response = self
            .request(reqwest::Method::GET, key, &empty_hash)?
            .send()
            .await?;
        if response.status() == reqwest::StatusCode::NOT_FOUND {
            return Ok(None);
        }
        if !response.status().is_success() {
            return Err(anyhow!("S3 GET {key} returned {}", response.status()));
        }
        Ok(Some(response.json().await?))
    }
    pub(crate) async fn put_json(&self, key: &str, value: &serde_json::Value) -> Result<()> {
        self.put_bytes(key, serde_json::to_vec(value)?).await
    }
    pub(crate) async fn delete(&self, key: &str) -> Result<()> {
        if !self.enabled() {
            return Ok(());
        }
        let empty_hash = hex::encode(Sha256::digest([]));
        let response = self
            .request(reqwest::Method::DELETE, key, &empty_hash)?
            .send()
            .await?;
        if !response.status().is_success() && response.status() != reqwest::StatusCode::NOT_FOUND {
            return Err(anyhow!("S3 DELETE {key} returned {}", response.status()));
        }
        Ok(())
    }
}
