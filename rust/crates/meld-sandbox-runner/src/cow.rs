//! Copy-on-write root disks: an immutable, chunked base plus a per-VM overlay.
//!
//! A *base* is described by an [`Index`]: the size of a reference ext4 image and the SHA-256 of
//! each 4 MiB chunk (`None` for holes and all-zero chunks). Base bytes come from a local file
//! with the same content when one exists (shared by hard links, never copied), otherwise from a
//! node-wide chunk cache that is filled on demand from object storage (`chunks/<sha256>`), so a
//! VM reads only what its guest touches. Every fetched chunk is verified against its hash.
//!
//! A VM's writes land in a sparse overlay file of the full disk size; a bitmap records which
//! 4 KiB blocks the overlay holds. Partial-block writes read the base block first. The bitmap
//! is persisted on [`CowDisk::sync`] after the overlay data is on disk.
//!
//! Files in a disk directory: `disk.index.json`, `disk.overlay`, `disk.bitmap`, and optionally
//! `disk.base` (the hard-linked local base).

use anyhow::{Context, Result, anyhow, bail};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    os::unix::fs::FileExt,
    path::{Path, PathBuf},
};

pub const CHUNK: u64 = 1 << 20;
pub const BLOCK: u64 = 4096;
pub const FORMAT: u32 = 1;
pub const INDEX: &str = "disk.index.json";
pub const OVERLAY: &str = "disk.overlay";
pub const BITMAP: &str = "disk.bitmap";
pub const BASE: &str = "disk.base";

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Index {
    pub format: u32,
    /// Size of the base image in bytes; the disk may be larger (the rest reads as zeros).
    pub size: u64,
    pub chunk_size: u64,
    /// SHA-256 (hex) per chunk; `None` for holes and all-zero chunks.
    pub chunks: Vec<Option<String>>,
}

impl Index {
    pub fn stored_chunks(&self) -> impl Iterator<Item = (usize, &String)> {
        self.chunks
            .iter()
            .enumerate()
            .filter_map(|(i, c)| c.as_ref().map(|h| (i, h)))
    }
    fn chunk_len(&self, index: usize) -> u64 {
        (self.size - index as u64 * self.chunk_size).min(self.chunk_size)
    }
}

/// Where a chunk's bytes are cached on this node.
pub fn chunk_path(cache: &Path, hash: &str) -> PathBuf {
    cache.join(&hash[..2]).join(hash)
}

fn data_ranges(file: &File, size: u64) -> Vec<(u64, u64)> {
    use std::os::fd::AsRawFd;
    let fd = file.as_raw_fd();
    let mut ranges = vec![];
    let mut offset = 0i64;
    while (offset as u64) < size {
        // SAFETY: lseek on a valid fd.
        let start = unsafe { libc::lseek(fd, offset, libc::SEEK_DATA) };
        if start < 0 {
            break;
        }
        let end = unsafe { libc::lseek(fd, start, libc::SEEK_HOLE) };
        let end = if end < 0 { size as i64 } else { end };
        ranges.push((start as u64, end as u64));
        offset = end;
    }
    ranges
}

/// Hash every chunk of `path` that holds data; holes and zero chunks are `None`.
/// `each` receives (chunk index, hash, bytes) for every stored chunk (e.g. to upload it).
pub fn build_index(
    path: &Path,
    mut each: impl FnMut(usize, &str, &[u8]) -> Result<()>,
) -> Result<Index> {
    let file = File::open(path).with_context(|| format!("open {}", path.display()))?;
    let size = file.metadata()?.len();
    let count = size.div_ceil(CHUNK) as usize;
    let mut has_data = vec![false; count];
    for (start, end) in data_ranges(&file, size) {
        for chunk in (start / CHUNK)..end.div_ceil(CHUNK).min(count as u64) {
            has_data[chunk as usize] = true;
        }
    }
    let mut chunks = vec![None; count];
    let mut buf = vec![0u8; CHUNK as usize];
    for (i, data) in has_data.into_iter().enumerate() {
        if !data {
            continue;
        }
        let len = (size - i as u64 * CHUNK).min(CHUNK) as usize;
        file.read_exact_at(&mut buf[..len], i as u64 * CHUNK)?;
        if buf[..len].iter().all(|b| *b == 0) {
            continue;
        }
        let hash = hex::encode(Sha256::digest(&buf[..len]));
        each(i, &hash, &buf[..len])?;
        chunks[i] = Some(hash);
    }
    Ok(Index {
        format: FORMAT,
        size,
        chunk_size: CHUNK,
        chunks,
    })
}

/// One bit per overlay block.
#[derive(Clone, Debug, PartialEq)]
pub struct Bitmap {
    words: Vec<u64>,
    dirty: bool,
}

impl Bitmap {
    pub fn new(blocks: u64) -> Self {
        Self {
            words: vec![0; blocks.div_ceil(64) as usize],
            dirty: false,
        }
    }
    pub fn load(path: &Path, blocks: u64) -> Result<Self> {
        let mut b = Self::new(blocks);
        if let Ok(data) = fs::read(path) {
            for (word, bytes) in b.words.iter_mut().zip(data.chunks_exact(8)) {
                *word = u64::from_le_bytes(bytes.try_into().unwrap());
            }
        }
        Ok(b)
    }
    pub fn save(&mut self, path: &Path) -> Result<()> {
        let mut data = Vec::with_capacity(self.words.len() * 8);
        for w in &self.words {
            data.extend_from_slice(&w.to_le_bytes());
        }
        let tmp = path.with_extension("tmp");
        fs::write(&tmp, data)?;
        File::open(&tmp)?.sync_all()?;
        fs::rename(tmp, path)?;
        self.dirty = false;
        Ok(())
    }
    pub fn get(&self, block: u64) -> bool {
        self.words
            .get((block / 64) as usize)
            .is_some_and(|w| w >> (block % 64) & 1 == 1)
    }
    pub fn set(&mut self, block: u64) {
        if let Some(w) = self.words.get_mut((block / 64) as usize) {
            *w |= 1 << (block % 64);
            self.dirty = true;
        }
    }
    pub fn count(&self) -> u64 {
        self.words.iter().map(|w| w.count_ones() as u64).sum()
    }
}

/// Fetches a chunk from object storage into `dest` (atomically).
pub type Fetcher = Box<dyn Fn(&str, &Path) -> Result<()> + Send + Sync>;

pub struct CowDisk {
    pub size: u64,
    dir: PathBuf,
    index: Index,
    base: Option<File>,
    cache: PathBuf,
    fetch: Option<Fetcher>,
    overlay: File,
    bitmap: Bitmap,
    /// Bytes fetched from object storage by this process (for diagnostics).
    pub fetched: u64,
}

/// Create a disk directory over `index`. `base` (a local file with the base content) is hard
/// linked into the directory when given; `size` is the disk size the guest sees.
pub fn create(dir: &Path, index: &Index, base: Option<&Path>, size: u64) -> Result<()> {
    if size < index.size {
        bail!("disk size {size} is smaller than its base ({})", index.size);
    }
    fs::create_dir_all(dir)?;
    for name in [OVERLAY, BITMAP, BASE] {
        let _ = fs::remove_file(dir.join(name));
    }
    if let Some(base) = base {
        fs::hard_link(base, dir.join(BASE)).with_context(|| {
            format!(
                "link base {} (bases must be on the data filesystem)",
                base.display()
            )
        })?;
    }
    File::create(dir.join(OVERLAY))?.set_len(size)?;
    crate::atomic_json(&dir.join(INDEX), index)?;
    Bitmap::new(size.div_ceil(BLOCK)).save(&dir.join(BITMAP))
}

/// Copy a stopped disk (index, base link, overlay and bitmap) into a new directory.
pub fn fork(src: &Path, dst: &Path) -> Result<()> {
    fs::create_dir_all(dst)?;
    fs::copy(src.join(INDEX), dst.join(INDEX))?;
    fs::copy(src.join(BITMAP), dst.join(BITMAP))?;
    if src.join(BASE).exists() {
        let _ = fs::remove_file(dst.join(BASE));
        fs::hard_link(src.join(BASE), dst.join(BASE))?;
    }
    let status = std::process::Command::new("cp")
        .args(["--reflink=auto", "--sparse=always"])
        .arg(src.join(OVERLAY))
        .arg(dst.join(OVERLAY))
        .status()?;
    if !status.success() {
        bail!("copy overlay failed");
    }
    Ok(())
}

/// Bytes a disk directory holds on this node (overlay allocation).
pub fn used_bytes(dir: &Path) -> Option<u64> {
    use std::os::unix::fs::MetadataExt;
    fs::metadata(dir.join(OVERLAY))
        .ok()
        .map(|m| m.blocks() * 512)
}

impl CowDisk {
    pub fn open(dir: &Path, cache: &Path, fetch: Option<Fetcher>) -> Result<Self> {
        let index: Index = serde_json::from_slice(&fs::read(dir.join(INDEX))?)?;
        // Readers follow the index's chunk size, so the default for new indexes can change.
        if index.format != FORMAT
            || index.chunk_size == 0
            || !index.chunk_size.is_multiple_of(BLOCK)
        {
            bail!("unsupported disk index format");
        }
        let overlay = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(dir.join(OVERLAY))?;
        let size = overlay.metadata()?.len();
        let base = File::open(dir.join(BASE)).ok();
        if let Some(b) = &base
            && b.metadata()?.len() != index.size
        {
            bail!("base file does not match its index");
        }
        Ok(Self {
            size,
            dir: dir.to_path_buf(),
            bitmap: Bitmap::load(&dir.join(BITMAP), size.div_ceil(BLOCK))?,
            index,
            base,
            cache: cache.to_path_buf(),
            fetch,
            overlay,
            fetched: 0,
        })
    }

    pub fn written_blocks(&self) -> u64 {
        self.bitmap.count()
    }

    /// Read base bytes (never the overlay) for `[offset, offset + buf.len())`.
    fn read_base(&mut self, buf: &mut [u8], offset: u64) -> Result<()> {
        let mut done = 0usize;
        while done < buf.len() {
            let pos = offset + done as u64;
            let size = self.index.chunk_size;
            let chunk = (pos / size) as usize;
            let within = pos % size;
            let n = ((size - within) as usize).min(buf.len() - done);
            let out = &mut buf[done..done + n];
            if pos >= self.index.size {
                out.fill(0);
            } else {
                // Bytes past the base end within the last chunk read as zeros.
                let avail = (self.index.size - pos).min(n as u64) as usize;
                out[avail..].fill(0);
                match self.index.chunks.get(chunk).cloned().flatten() {
                    None => out[..avail].fill(0),
                    Some(hash) => {
                        if let Some(base) = &self.base {
                            base.read_exact_at(&mut out[..avail], pos)?;
                        } else {
                            let path = chunk_path(&self.cache, &hash);
                            if !path.exists() {
                                self.fetch_chunk(chunk, &hash, &path)?;
                            }
                            File::open(&path)?.read_exact_at(&mut out[..avail], within)?;
                        }
                    }
                }
            }
            done += n;
        }
        Ok(())
    }

    fn fetch_chunk(&mut self, chunk: usize, hash: &str, path: &Path) -> Result<()> {
        let fetch = self.fetch.as_ref().ok_or_else(|| {
            anyhow!("chunk {hash} is not cached and no object storage is configured")
        })?;
        fs::create_dir_all(path.parent().unwrap())?;
        let tmp = path.with_extension(format!("fetch-{}", std::process::id()));
        fetch(&format!("chunks/{hash}"), &tmp)?;
        let data = fs::read(&tmp)?;
        if data.len() as u64 != self.index.chunk_len(chunk)
            || hex::encode(Sha256::digest(&data)) != hash
        {
            let _ = fs::remove_file(&tmp);
            bail!("chunk {hash} failed verification");
        }
        fs::rename(&tmp, path)?;
        self.fetched += data.len() as u64;
        Ok(())
    }

    pub fn read_at(&mut self, buf: &mut [u8], offset: u64) -> Result<()> {
        if offset >= self.size {
            buf.fill(0);
            return Ok(());
        }
        let end = (offset + buf.len() as u64).min(self.size);
        buf[(end - offset) as usize..].fill(0);
        // Serve maximal runs of blocks that come from the same layer.
        let mut pos = offset;
        while pos < end {
            let block = pos / BLOCK;
            let in_overlay = self.bitmap.get(block);
            let mut run_end = ((block + 1) * BLOCK).min(end);
            while run_end < end && self.bitmap.get(run_end / BLOCK) == in_overlay {
                run_end = ((run_end / BLOCK + 1) * BLOCK).min(end);
            }
            let out = &mut buf[(pos - offset) as usize..(run_end - offset) as usize];
            if in_overlay {
                self.overlay.read_exact_at(out, pos)?;
            } else {
                self.read_base(out, pos)?;
            }
            pos = run_end;
        }
        Ok(())
    }

    pub fn write_at(&mut self, data: &[u8], offset: u64) -> Result<()> {
        let end = offset + data.len() as u64;
        if end > self.size {
            bail!("write past the end of the disk");
        }
        let first = offset / BLOCK;
        let last = (end - 1) / BLOCK;
        // Partial edge blocks not yet in the overlay start from their base content.
        for block in [first, last] {
            let (bs, be) = (block * BLOCK, ((block + 1) * BLOCK).min(self.size));
            let partial = offset > bs || end < be;
            if partial && !self.bitmap.get(block) {
                let mut buf = vec![0u8; (be - bs) as usize];
                self.read_base(&mut buf, bs)?;
                self.overlay.write_all_at(&buf, bs)?;
                self.bitmap.set(block);
            }
        }
        self.overlay.write_all_at(data, offset)?;
        for block in first..=last {
            self.bitmap.set(block);
        }
        Ok(())
    }

    /// Make overlay data durable, then the bitmap that refers to it.
    pub fn sync(&mut self) -> Result<()> {
        if self.bitmap.dirty {
            self.overlay.sync_data()?;
            self.bitmap.save(&self.dir.join(BITMAP))?;
        }
        Ok(())
    }

    /// Write the full disk to `dest` as a sparse file (holes for unwritten zero regions).
    pub fn flatten(&mut self, dest: &Path) -> Result<()> {
        let out = File::create(dest)?;
        out.set_len(self.size)?;
        let step = self.index.chunk_size;
        let mut buf = vec![0u8; step as usize];
        let mut offset = 0;
        while offset < self.size {
            let n = step.min(self.size - offset) as usize;
            let chunk = (offset / step) as usize;
            let base_empty = offset >= self.index.size
                || self.index.chunks.get(chunk).is_none_or(|c| c.is_none());
            let overlay_empty =
                (offset / BLOCK..(offset + n as u64).div_ceil(BLOCK)).all(|b| !self.bitmap.get(b));
            if !(base_empty && overlay_empty) {
                self.read_at(&mut buf[..n], offset)?;
                for (i, block) in buf[..n].chunks(BLOCK as usize).enumerate() {
                    if block.iter().any(|b| *b != 0) {
                        out.write_all_at(block, offset + (i as u64) * BLOCK)?;
                    }
                }
            }
            offset += n as u64;
        }
        out.sync_all()?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Mutex};

    fn tmp() -> PathBuf {
        let d = std::env::temp_dir().join(format!("cow-test-{}", uuid::Uuid::new_v4().simple()));
        fs::create_dir_all(&d).unwrap();
        d
    }

    /// A base file with data in chunk 0 and 2, a hole in chunk 1, zeros in chunk 3, partial chunk 4.
    fn base_file(dir: &Path) -> (PathBuf, Vec<u8>) {
        let size = 4 * CHUNK + 12345;
        let mut content = vec![0u8; size as usize];
        for (i, b) in content[..CHUNK as usize].iter_mut().enumerate() {
            *b = (i % 251) as u8 + 1;
        }
        for (i, b) in content[(2 * CHUNK) as usize..(2 * CHUNK + 5000) as usize]
            .iter_mut()
            .enumerate()
        {
            *b = (i % 13) as u8 + 7;
        }
        let tail = (4 * CHUNK) as usize;
        content[tail..tail + 100].fill(9);
        let path = dir.join("base.ext4");
        let f = File::create(&path).unwrap();
        f.set_len(size).unwrap();
        f.write_all_at(&content[..CHUNK as usize], 0).unwrap();
        f.write_all_at(
            &content[(2 * CHUNK) as usize..(2 * CHUNK + 5000) as usize],
            2 * CHUNK,
        )
        .unwrap();
        f.write_all_at(&vec![0u8; CHUNK as usize], 3 * CHUNK)
            .unwrap(); // allocated zeros
        f.write_all_at(&content[tail..tail + 100], 4 * CHUNK)
            .unwrap();
        (path, content)
    }

    #[test]
    fn index_skips_holes_and_zero_chunks() {
        let d = tmp();
        let (path, _) = base_file(&d);
        let mut seen = vec![];
        let index = build_index(&path, |i, _, data| {
            seen.push((i, data.len()));
            Ok(())
        })
        .unwrap();
        assert_eq!(index.chunks.len(), 5);
        assert!(
            index.chunks[0].is_some() && index.chunks[1].is_none() && index.chunks[2].is_some()
        );
        assert!(index.chunks[3].is_none(), "all-zero chunk stored");
        assert_eq!(
            seen,
            vec![(0, CHUNK as usize), (2, CHUNK as usize), (4, 12345)]
        );
        fs::remove_dir_all(d).unwrap();
    }

    fn reference_disk(base_content: &[u8], size: u64) -> Vec<u8> {
        let mut v = vec![0u8; size as usize];
        v[..base_content.len()].copy_from_slice(base_content);
        v
    }

    #[test]
    fn reads_writes_and_flatten_match_a_plain_file_model() {
        let d = tmp();
        let (path, content) = base_file(&d);
        let index = build_index(&path, |_, _, _| Ok(())).unwrap();
        let size = 6 * CHUNK;
        create(&d.join("vm"), &index, Some(&path), size).unwrap();
        let mut disk = CowDisk::open(&d.join("vm"), &d.join("cache"), None).unwrap();
        let mut model = reference_disk(&content, size);
        // Aligned, unaligned, cross-chunk and past-base writes.
        let writes: [(u64, usize, u8); 5] = [
            (0, 4096, 0xaa),
            (CHUNK - 100, 300, 0xbb),
            (2 * CHUNK + 4095, 2, 0xcc),
            (4 * CHUNK + 12000, 9000, 0xdd),
            (5 * CHUNK + 7, 1, 0xee),
        ];
        for (offset, len, value) in writes {
            let data = vec![value; len];
            disk.write_at(&data, offset).unwrap();
            model[offset as usize..offset as usize + len].fill(value);
        }
        for (offset, len) in [
            (0, 9000),
            (CHUNK - 4096, 8192 + 7),
            (2 * CHUNK, 10000),
            (4 * CHUNK, CHUNK as usize),
            (size - 10, 10),
        ] {
            let mut buf = vec![0u8; len];
            disk.read_at(&mut buf, offset).unwrap();
            assert_eq!(
                buf,
                model[offset as usize..offset as usize + len],
                "read at {offset}+{len}"
            );
        }
        disk.sync().unwrap();
        // Reopen: the persisted bitmap still points at the overlay.
        let mut again = CowDisk::open(&d.join("vm"), &d.join("cache"), None).unwrap();
        let mut buf = vec![0u8; 300];
        again.read_at(&mut buf, CHUNK - 100).unwrap();
        assert_eq!(buf, vec![0xbb; 300]);
        again.flatten(&d.join("flat")).unwrap();
        assert_eq!(fs::read(d.join("flat")).unwrap(), model);
        // Forks diverge independently.
        fork(&d.join("vm"), &d.join("fork")).unwrap();
        let mut f = CowDisk::open(&d.join("fork"), &d.join("cache"), None).unwrap();
        f.write_at(&[1u8; 10], 0).unwrap();
        let mut a = vec![0u8; 10];
        again.read_at(&mut a, 0).unwrap();
        assert_eq!(a, vec![0xaa; 10]);
        fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn remote_chunks_are_fetched_once_and_verified() {
        let d = tmp();
        let (path, content) = base_file(&d);
        let store = Arc::new(Mutex::new(std::collections::HashMap::new()));
        let s = store.clone();
        let index = build_index(&path, |_, hash, data| {
            s.lock()
                .unwrap()
                .insert(format!("chunks/{hash}"), data.to_vec());
            Ok(())
        })
        .unwrap();
        create(&d.join("vm"), &index, None, 5 * CHUNK).unwrap();
        let calls = Arc::new(Mutex::new(0));
        let (s, c) = (store.clone(), calls.clone());
        let fetch: Fetcher = Box::new(move |key, dest| {
            *c.lock().unwrap() += 1;
            fs::write(
                dest,
                s.lock()
                    .unwrap()
                    .get(key)
                    .ok_or_else(|| anyhow!("missing {key}"))?,
            )?;
            Ok(())
        });
        let mut disk = CowDisk::open(&d.join("vm"), &d.join("cache"), Some(fetch)).unwrap();
        let mut buf = vec![0u8; 4096];
        disk.read_at(&mut buf, 8192).unwrap();
        disk.read_at(&mut buf, 0).unwrap();
        assert_eq!(buf, content[..4096]);
        assert_eq!(*calls.lock().unwrap(), 1, "chunk fetched twice");
        assert_eq!(disk.fetched, CHUNK);
        let mut hole = vec![1u8; 4096];
        disk.read_at(&mut hole, CHUNK + 4096).unwrap();
        assert_eq!(hole, vec![0; 4096]);
        assert_eq!(*calls.lock().unwrap(), 1, "holes must not be fetched");
        // A tampered chunk is rejected.
        let key = format!("chunks/{}", index.chunks[2].as_ref().unwrap());
        store.lock().unwrap().insert(key, vec![0u8; CHUNK as usize]);
        assert!(disk.read_at(&mut buf, 2 * CHUNK).is_err());
        fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn bitmap_roundtrip() {
        let d = tmp();
        let mut b = Bitmap::new(1000);
        for i in [0, 63, 64, 999] {
            b.set(i);
        }
        b.save(&d.join("bm")).unwrap();
        let l = Bitmap::load(&d.join("bm"), 1000).unwrap();
        assert!(l.get(0) && l.get(63) && l.get(64) && l.get(999) && !l.get(1));
        assert_eq!(l.count(), 4);
        fs::remove_dir_all(d).unwrap();
    }
}
