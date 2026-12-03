use anyhow::Result;
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::process::Stdio;
use std::sync::Arc;
use tokio::io::AsyncReadExt;
use tokio::net::{UnixListener, UnixStream};
use tokio::process::{Child, Command};
use tokio::signal::unix::{signal, SignalKind};
use tokio::sync::RwLock;
use tokio::time::{timeout, Duration};
use tracing::{error, info, warn};

pub mod deploy;
mod ownership;
pub mod web;

use web::WebDashboard;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub enum WorkerMessage {
    PriceUpdate { symbol: String, price: f64 },
    OrderUpdate(crate::core::models::Order),
    PositionUpdate(crate::core::models::Position),
    TradeSignal { symbol: String, signal: String },
    SystemStatus { status: String, message: String },
    Heartbeat,
}

pub struct MasterProcess {
    config_path: String,
    web_port: u16,
    worker_port: u16,
    current_worker: Arc<RwLock<Option<Child>>>,
    web_dashboard: Arc<WebDashboard>,
}

impl MasterProcess {
    pub async fn new(config_path: String, web_port: u16, worker_port: u16) -> Result<Arc<Self>> {
        let config = crate::core::config::Config::from_file(&format!("{}/bot.toml", config_path))?;
        config.validate()?;

        let web_dashboard = Arc::new(WebDashboard::new(web_port));

        Ok(Arc::new(Self {
            config_path,
            web_port,
            worker_port,
            current_worker: Arc::new(RwLock::new(None)),
            web_dashboard,
        }))
    }

    pub async fn run(self: Arc<Self>) -> Result<()> {
        // Claim state before spawning the worker. Existing claims and socket
        // directories are refused, never removed or automatically repaired.
        let data_owner = ownership::claim_data_directory(Path::new("data"))?;
        let (unix_listener, ipc_owner) =
            ownership::SocketOwner::bind(Path::new("/tmp/trading-observation-master"))?;
        let mut terminate = signal(SignalKind::terminate())?;
        let mut interrupt = signal(SignalKind::interrupt())?;

        info!(
            web_port = self.web_port,
            worker_port = self.worker_port,
            "Observation master starting"
        );

        self.start_worker(ipc_owner.path()).await?;

        let web_dashboard = self.web_dashboard.clone();
        let web_task = async move { web_dashboard.run().await };
        let self_clone = self.clone();
        let unix_task = async move { self_clone.handle_unix_socket(unix_listener).await };

        // Every exit path reaps the worker, including bind errors and
        // SIGTERM. An unexpected server exit is not a successful deployment.
        let result: Result<()> = tokio::select! {
            result = web_task => {
                result.map_err(anyhow::Error::from).and_then(|_| {
                    Err(anyhow::anyhow!("Observation dashboard unexpectedly stopped"))
                })
            }
            result = unix_task => {
                result.and_then(|_| {
                    Err(anyhow::anyhow!("Observation IPC listener unexpectedly stopped"))
                })
            }
            _ = terminate.recv() => Ok(()),
            _ = interrupt.recv() => Ok(()),
        };

        // A child termination failure must leave ownership claims in place.
        if let Err(error) = self.shutdown().await {
            std::mem::forget(ipc_owner);
            std::mem::forget(data_owner);
            return Err(error);
        }
        drop(ipc_owner);
        drop(data_owner);
        result
    }

    async fn start_worker(&self, socket: &Path) -> Result<()> {
        let mut worker = self.current_worker.write().await;
        anyhow::ensure!(worker.is_none(), "Observation worker already exists");

        let child = Command::new(std::env::current_exe()?)
            .arg("worker")
            .arg("--config-path")
            .arg(&self.config_path)
            .arg("--master-socket")
            .arg(socket)
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit())
            .kill_on_drop(true)
            .spawn()?;

        info!("Observation worker started with PID: {:?}", child.id());
        *worker = Some(child);
        Ok(())
    }

    async fn handle_unix_socket(&self, listener: UnixListener) -> Result<()> {
        info!("Unix socket handler started");

        let stream = loop {
            let (stream, _) = listener.accept().await?;
            // Bind IPC to the actual live child process using kernel peer
            // credentials. A local unrelated peer cannot change the dashboard
            // generation, including after the intended worker has exited.
            let allowed = {
                let mut current = self.current_worker.write().await;
                match current.as_mut() {
                    Some(child) => {
                        child.try_wait()?.is_none() && peer_matches(&stream, child.id())
                    }
                    _ => false,
                }
            };
            if allowed {
                break stream;
            }
            warn!("Unexpected observation IPC peer refused");
        };
        // The supported lifecycle has exactly one worker connection. Close
        // the listener before reading frames; there is no hot swap/reconnect.
        drop(listener);
        let dashboard = self.web_dashboard.clone();
        let generation = dashboard.begin_worker_connection().await?;
        if let Err(error) = handle_worker_connection(stream, dashboard, generation).await {
            error!("Worker observation connection stopped: {}", error);
        }
        // Preserve the terminal dashboard status until the operator stops the
        // master. Never accept a replacement connection or spawn a new child.
        std::future::pending::<Result<()>>().await
    }

    async fn shutdown(&self) -> Result<()> {
        info!("Stopping observation worker");
        let mut worker = self.current_worker.write().await;
        if let Some(mut child) = worker.take() {
            stop_child(&mut child).await?;
        }
        Ok(())
    }

    pub async fn perform_hot_swap(&self, _new_binary: &str) -> Result<()> {
        // The observation IPC protocol carries observations, not authenticated
        // deployment requests. Concurrent old/new workers are not supported.
        anyhow::bail!("Hot swap is unavailable; stop and review the observation service first")
    }
}

fn peer_matches(stream: &UnixStream, expected_pid: Option<u32>) -> bool {
    let actual = stream
        .peer_cred()
        .ok()
        .and_then(|credentials| credentials.pid())
        .and_then(|pid| u32::try_from(pid).ok());
    expected_pid.is_some_and(|pid| pid > 0 && actual == Some(pid))
}

async fn stop_child(child: &mut Child) -> Result<()> {
    if child.try_wait()?.is_none() {
        child.kill().await?;
    }
    child.wait().await?;
    Ok(())
}

const IPC_FRAME_TIMEOUT: Duration = Duration::from_secs(5);

async fn handle_worker_connection(
    stream: UnixStream,
    dashboard: Arc<WebDashboard>,
    generation: u64,
) -> Result<()> {
    handle_worker_connection_with_deadline(stream, dashboard, generation, IPC_FRAME_TIMEOUT).await
}

async fn handle_worker_connection_with_deadline(
    mut stream: UnixStream,
    dashboard: Arc<WebDashboard>,
    generation: u64,
    frame_timeout: Duration,
) -> Result<()> {
    let result = read_worker_messages(&mut stream, &dashboard, generation, frame_timeout).await;
    dashboard
        .end_worker_connection(generation, result.is_err())
        .await;
    result
}

async fn read_worker_messages(
    stream: &mut UnixStream,
    dashboard: &WebDashboard,
    generation: u64,
    frame_timeout: Duration,
) -> Result<()> {
    loop {
        // Read the first byte separately to distinguish orderly EOF from
        // a truncated frame. The rest of the frame shares one deadline.
        let mut length = [0_u8; 4];
        let count = stream
            .read(&mut length[..1])
            .await
            .map_err(|_| anyhow::anyhow!("Worker IPC header read failed"))?;
        if count == 0 {
            return Ok(());
        }
        let message: WorkerMessage = timeout(frame_timeout, async {
            stream
                .read_exact(&mut length[1..])
                .await
                .map_err(|_| anyhow::anyhow!("Worker IPC header is truncated"))?;
            let length = u32::from_be_bytes(length) as usize;
            anyhow::ensure!(
                (1..=65_536).contains(&length),
                "Worker IPC frame length is invalid"
            );
            let mut buffer = vec![0_u8; length];
            stream
                .read_exact(&mut buffer)
                .await
                .map_err(|_| anyhow::anyhow!("Worker IPC frame is truncated"))?;
            serde_json::from_slice(&buffer)
                .map_err(|_| anyhow::anyhow!("Worker IPC message is invalid"))
        })
        .await
        .map_err(|_| anyhow::anyhow!("Worker IPC frame deadline exceeded"))??;
        dashboard.record_worker_message(generation, message).await?;
    }
}

#[cfg(test)]
#[path = "connection_tests.rs"]
mod tests;
