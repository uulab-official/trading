//! Exclusive local ownership for the observation-only master.
//!
//! A crash deliberately leaves a stale claim. Never unlink an existing
//! listener or infer ownership from a PID file.

use anyhow::{ensure, Context, Result};
use std::fs::{self, DirBuilder, Metadata};
use std::io::ErrorKind;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt};
use std::path::{Path, PathBuf};
use tokio::net::UnixListener;
use tracing::warn;

fn identity(info: &Metadata) -> (u64, u64) {
    (info.dev(), info.ino())
}

pub(super) struct OwnedDirectory {
    path: PathBuf,
    identity: (u64, u64),
}

impl OwnedDirectory {
    pub(super) fn acquire(path: &Path) -> Result<Self> {
        DirBuilder::new()
            .mode(0o700)
            .create(path)
            .context("Observation ownership directory unavailable; preserve existing claim")?;
        let info = fs::symlink_metadata(path)?;
        ensure!(
            info.is_dir() && info.mode() & 0o077 == 0,
            "Observation ownership directory must be private"
        );
        Ok(Self {
            path: path.to_path_buf(),
            identity: identity(&info),
        })
    }

    fn still_owned(&self) -> bool {
        fs::symlink_metadata(&self.path)
            .map(|info| info.is_dir() && identity(&info) == self.identity)
            .unwrap_or(false)
    }
}

impl Drop for OwnedDirectory {
    fn drop(&mut self) {
        if self.still_owned() {
            if let Err(error) = fs::remove_dir(&self.path) {
                warn!("Observation ownership directory retained: {}", error);
            }
        }
    }
}

pub(super) fn claim_data_directory(data: &Path) -> Result<OwnedDirectory> {
    fs::create_dir_all(data)?;
    ensure!(
        fs::symlink_metadata(data)?.is_dir(),
        "Observation data directory cannot be a symlink"
    );
    OwnedDirectory::acquire(&data.join(".observation-master-owner"))
}

pub(super) struct SocketOwner {
    directory: OwnedDirectory,
    socket: PathBuf,
    identity: (u64, u64),
}

impl SocketOwner {
    pub(super) fn bind(directory: &Path) -> Result<(UnixListener, Self)> {
        let owner = OwnedDirectory::acquire(directory)?;
        let path = directory.join("worker.sock");
        let listener = UnixListener::bind(&path).context("Observation IPC bind failed")?;
        let info = fs::symlink_metadata(&path)?;
        ensure!(
            info.file_type().is_socket(),
            "Observation IPC path is not a socket"
        );
        let socket_owner = Self {
            directory: owner,
            socket: path,
            identity: identity(&info),
        };
        Ok((listener, socket_owner))
    }

    pub(super) fn path(&self) -> &Path {
        &self.socket
    }
}

impl Drop for SocketOwner {
    fn drop(&mut self) {
        if !self.directory.still_owned() {
            return;
        }
        match fs::symlink_metadata(&self.socket) {
            Ok(info) if info.file_type().is_socket() && identity(&info) == self.identity => {
                if let Err(error) = fs::remove_file(&self.socket) {
                    warn!("Observation IPC socket retained: {}", error);
                }
            }
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            _ => warn!("Observation IPC path changed; refusing cleanup"),
        }
    }
}
