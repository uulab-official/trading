use super::*;
use tokio::io::AsyncWriteExt;
use tokio::time::{timeout, Duration};

async fn send(stream: &mut UnixStream, message: WorkerMessage) {
    let body = serde_json::to_vec(&message).unwrap();
    stream
        .write_all(&(body.len() as u32).to_be_bytes())
        .await
        .unwrap();
    stream.write_all(&body).await.unwrap();
}

async fn make_receiving(stream: &mut UnixStream, symbol: &str, price: f64) {
    send(
        stream,
        WorkerMessage::SystemStatus {
            status: "observation_only".into(),
            message: "Public observations".into(),
        },
    )
    .await;
    send(stream, WorkerMessage::Heartbeat).await;
    send(
        stream,
        WorkerMessage::PriceUpdate {
            symbol: symbol.into(),
            price,
        },
    )
    .await;
}

async fn wait_healthy(dashboard: &WebDashboard, generation: u64) {
    timeout(Duration::from_secs(3), async {
        loop {
            let snapshot = dashboard.snapshot().await;
            if snapshot["connection_generation"] == generation && snapshot["healthy"] == true {
                break;
            }
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn socket_eof_marks_previously_observed_prices_unavailable() {
    let dashboard = Arc::new(WebDashboard::new(0));
    let generation = dashboard.begin_worker_connection().await.unwrap();
    let (master, mut worker) = UnixStream::pair().unwrap();
    let task = tokio::spawn(handle_worker_connection(
        master,
        dashboard.clone(),
        generation,
    ));
    make_receiving(&mut worker, "BTCUSDT", 100.0).await;
    wait_healthy(&dashboard, generation).await;
    worker.shutdown().await.unwrap();
    timeout(Duration::from_secs(3), task)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    let snapshot = dashboard.snapshot().await;
    assert_eq!(snapshot["healthy"], false);
    assert_eq!(snapshot["status"], "worker_disconnected");
    assert_eq!(snapshot["prices"]["BTCUSDT"]["stale"], true);
}

#[tokio::test]
async fn terminal_worker_status_survives_eof_without_a_browser() {
    for status in ["feed_unavailable", "feed_halted", "stopped"] {
        let dashboard = Arc::new(WebDashboard::new(0));
        let generation = dashboard.begin_worker_connection().await.unwrap();
        let (master, mut worker) = UnixStream::pair().unwrap();
        let task = tokio::spawn(handle_worker_connection(
            master,
            dashboard.clone(),
            generation,
        ));
        send(
            &mut worker,
            WorkerMessage::SystemStatus {
                status: status.into(),
                message: "Observations stopped".into(),
            },
        )
        .await;
        worker.shutdown().await.unwrap();
        task.await.unwrap().unwrap();
        let snapshot = dashboard.snapshot().await;
        assert_eq!(snapshot["status"], status);
        assert_eq!(snapshot["healthy"], false);
        assert_eq!(snapshot["connection_state"], "disconnected");
    }
}

#[tokio::test]
async fn old_connection_messages_and_eof_cannot_replace_new_worker_state() {
    let dashboard = Arc::new(WebDashboard::new(0));
    let old_generation = dashboard.begin_worker_connection().await.unwrap();
    let (old_master, mut old_worker) = UnixStream::pair().unwrap();
    let old_task = tokio::spawn(handle_worker_connection(
        old_master,
        dashboard.clone(),
        old_generation,
    ));
    make_receiving(&mut old_worker, "BTCUSDT", 100.0).await;
    wait_healthy(&dashboard, old_generation).await;
    let new_generation = dashboard.begin_worker_connection().await.unwrap();
    let (new_master, mut new_worker) = UnixStream::pair().unwrap();
    let new_task = tokio::spawn(handle_worker_connection(
        new_master,
        dashboard.clone(),
        new_generation,
    ));
    make_receiving(&mut new_worker, "ETHUSDT", 200.0).await;
    wait_healthy(&dashboard, new_generation).await;
    send(
        &mut old_worker,
        WorkerMessage::SystemStatus {
            status: "feed_halted".into(),
            message: "Old worker stopped".into(),
        },
    )
    .await;
    send(
        &mut old_worker,
        WorkerMessage::PriceUpdate {
            symbol: "BTCUSDT".into(),
            price: 1.0,
        },
    )
    .await;
    old_worker.shutdown().await.unwrap();
    old_task.await.unwrap().unwrap();
    let snapshot = dashboard.snapshot().await;
    assert_eq!(snapshot["healthy"], true);
    assert_eq!(snapshot["connection_generation"], new_generation);
    assert_eq!(snapshot["prices"]["ETHUSDT"]["price"], 200.0);
    assert!(snapshot["prices"].get("BTCUSDT").is_none());
    new_worker.shutdown().await.unwrap();
    new_task.await.unwrap().unwrap();
}

#[tokio::test]
async fn malformed_or_oversized_ipc_frames_latch_connection_failure() {
    for body in [
        vec![0xff, 0xff, 0xff, 0xff],
        vec![0, 0, 0, 10, b'{'],
        vec![0, 0, 0],
    ] {
        let dashboard = Arc::new(WebDashboard::new(0));
        let generation = dashboard.begin_worker_connection().await.unwrap();
        let (master, mut worker) = UnixStream::pair().unwrap();
        let task = tokio::spawn(handle_worker_connection(
            master,
            dashboard.clone(),
            generation,
        ));
        worker.write_all(&body).await.unwrap();
        worker.shutdown().await.unwrap();
        assert!(task.await.unwrap().is_err());
        let snapshot = dashboard.snapshot().await;
        assert_eq!(snapshot["healthy"], false);
        assert_eq!(snapshot["connection_state"], "error");
    }
}


#[tokio::test]
async fn private_socket_claim_refuses_second_master_and_preserves_existing_listener() {
    let directory = std::env::temp_dir().join(format!("obs-{}", uuid::Uuid::new_v4()));
    let (listener, owner) = ownership::SocketOwner::bind(&directory).unwrap();
    let socket = owner.path().to_path_buf();
    assert!(ownership::SocketOwner::bind(&directory).is_err());
    let worker = UnixStream::connect(&socket).await.unwrap();
    let (accepted, _) = listener.accept().await.unwrap();
    drop(worker);
    drop(accepted);
    drop(listener);
    drop(owner);
    assert!(!directory.exists());
}

#[tokio::test]
async fn socket_cleanup_does_not_remove_replacement_file() {
    let directory = std::env::temp_dir().join(format!("obs-{}", uuid::Uuid::new_v4()));
    let (listener, owner) = ownership::SocketOwner::bind(&directory).unwrap();
    let socket = owner.path().to_path_buf();
    std::fs::remove_file(&socket).unwrap();
    std::fs::write(&socket, b"unrelated").unwrap();
    drop(listener);
    drop(owner);
    assert_eq!(std::fs::read(&socket).unwrap(), b"unrelated");
    std::fs::remove_file(&socket).unwrap();
    std::fs::remove_dir(&directory).unwrap();
}

#[test]
fn existing_data_owner_is_never_removed_by_another_master() {
    let root = std::env::temp_dir().join(format!("obs-data-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir(&root).unwrap();
    let owner = ownership::claim_data_directory(&root).unwrap();
    let path = root.join(".observation-master-owner");
    assert!(ownership::claim_data_directory(&root).is_err());
    assert!(path.is_dir());
    drop(owner);
    assert!(!path.exists());
    std::fs::remove_dir(&root).unwrap();
}

#[tokio::test]
async fn child_shutdown_reaps_running_and_already_exited_processes() {
    let mut running = Command::new("/bin/sh")
        .args(["-c", "exec sleep 60"])
        .kill_on_drop(true)
        .spawn()
        .unwrap();
    timeout(Duration::from_secs(5), stop_child(&mut running))
        .await
        .unwrap()
        .unwrap();
    assert!(running.try_wait().unwrap().is_some());

    let mut exited = Command::new("/bin/sh")
        .args(["-c", "exit 0"])
        .spawn()
        .unwrap();
    exited.wait().await.unwrap();
    timeout(Duration::from_secs(5), stop_child(&mut exited))
        .await
        .unwrap()
        .unwrap();
    assert!(exited.try_wait().unwrap().unwrap().success());
}

#[tokio::test]
async fn legacy_deployment_is_explicitly_refused() {
    assert!(deploy::execute_deploy("unused-binary".into()).await.is_err());
}


#[cfg(any(target_os = "linux", target_os = "macos"))]
#[tokio::test]
async fn kernel_peer_identity_requires_the_expected_process() {
    let (master, _peer) = UnixStream::pair().unwrap();
    let pid = std::process::id();
    assert!(peer_matches(&master, Some(pid)));
    assert!(!peer_matches(&master, Some(pid + 1)));
    assert!(!peer_matches(&master, Some(0)));
    assert!(!peer_matches(&master, None));
}

#[tokio::test]
async fn partial_frame_deadline_latches_the_connection_unavailable() {
    for partial in [vec![0], vec![0, 0, 0, 20, b'{']] {
        let dashboard = Arc::new(WebDashboard::new(0));
        let generation = dashboard.begin_worker_connection().await.unwrap();
        let (master, mut worker) = UnixStream::pair().unwrap();
        let task = tokio::spawn(handle_worker_connection_with_deadline(
            master,
            dashboard.clone(),
            generation,
            Duration::from_millis(100),
        ));
        make_receiving(&mut worker, "BTCUSDT", 100.0).await;
        wait_healthy(&dashboard, generation).await;
        worker.write_all(&partial).await.unwrap();
        let error = timeout(Duration::from_secs(3), task)
            .await
            .unwrap()
            .unwrap()
            .unwrap_err();
        assert!(error.to_string().contains("frame deadline exceeded"));
        let snapshot = dashboard.snapshot().await;
        assert_eq!(snapshot["healthy"], false);
        assert_eq!(snapshot["connection_state"], "error");
        assert_eq!(snapshot["prices"]["BTCUSDT"]["stale"], true);
        drop(worker);
    }
}
