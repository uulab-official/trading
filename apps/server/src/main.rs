use anyhow::Result;
use clap::Parser;
use std::sync::Arc;
use tracing::info;
use trading_server::{core, master, worker};

#[derive(Parser, Debug)]
#[command(name = "trading-server")]
#[command(about = "High-performance crypto trading engine")]
enum Cli {
    Master {
        #[arg(short, long, default_value = "config")]
        config_path: String,
        #[arg(short = 'p', long, default_value = "8080")]
        web_port: u16,
        #[arg(short = 'k', long, default_value = "9000")]
        worker_port: u16,
    },
    Worker {
        #[arg(short, long, default_value = "config")]
        config_path: String,
        #[arg(short, long)]
        master_socket: String,
    },
    Deploy {
        #[arg(short, long)]
        binary_path: String,
    },
    Migrate,
    /// Deterministic local historical experiment; never connects to a broker.
    PaperReplay {
        #[arg(long)]
        input: std::path::PathBuf,
        #[arg(long)]
        output_dir: std::path::PathBuf,
        /// Emit a self-contained HTML report instead of JSON.
        #[arg(long)]
        html: bool,
    },
    /// Initialize, advance or audit an append-only closed-bar paper experiment.
    PaperForward {
        /// Explicit partitioned paper backend (new or separately migrated directory).
        #[arg(long)]
        partitioned: bool,
        #[arg(long)]
        input: std::path::PathBuf,
        #[arg(long)]
        output_dir: std::path::PathBuf,
        #[arg(long, conflicts_with = "audit_only")]
        initialize: bool,
        #[arg(long, conflicts_with = "initialize")]
        audit_only: bool,
        #[arg(long)]
        html: bool,
    },
    /// Persistent local NDJSON closed-bar simulation; no broker or network.
    PaperForwardStream {
        #[arg(long)]
        partitioned: bool,
        #[arg(long)]
        output_dir: std::path::PathBuf,
        #[arg(long)]
        initialize: bool,
    },
    /// Export, verify or restore a segmented logical PAPER journal backup.
    PaperJournal {
        #[arg(long, value_enum)]
        mode: JournalTransferMode,
        /// JSON with independently retained config and exact checkpoint.
        #[arg(long)]
        input: std::path::PathBuf,
        #[arg(long)]
        archive: std::path::PathBuf,
        /// Existing database for export; new database for restore. Omit for verify.
        #[arg(long)]
        database: Option<std::path::PathBuf>,
    },
    /// Migrate or verify an experimental partitioned local PAPER journal.
    PaperPartition {
        #[arg(long, value_enum)]
        mode: PartitionMode,
        #[arg(long)]
        input: std::path::PathBuf,
        #[arg(long)]
        directory: std::path::PathBuf,
        #[arg(long)]
        database: Option<std::path::PathBuf>,
    },
    /// Verify persisted historical accounts without changing them.
    PaperAudit {
        #[arg(long)]
        input: std::path::PathBuf,
        #[arg(long)]
        output_dir: std::path::PathBuf,
        #[arg(long)]
        html: bool,
    },
    /// Freeze the candidate and future test boundaries using development data only.
    PaperHoldoutPlan {
        #[arg(long)]
        input: std::path::PathBuf,
        #[arg(long)]
        train_bars: usize,
        #[arg(long)]
        holdout_bars: usize,
        #[arg(long)]
        min_train_fills: usize,
        #[arg(long)]
        max_train_drawdown_bps: u16,
    },
    /// Evaluate one independently pinned plan on the exact reserved bars.
    PaperHoldoutEvaluate {
        #[arg(long)]
        input: std::path::PathBuf,
        #[arg(long)]
        plan: std::path::PathBuf,
        #[arg(long)]
        expected_plan_sha256: String,
    },
    /// Continuous bounded archive paper research; no orders or databases.
    PaperContinuousResearch {
        #[arg(long)]
        input: std::path::PathBuf,
        /// Add an independent one-attempt fixed-entry paper reference account.
        #[arg(long)]
        include_fixed_entry_reference: bool,
    },
    /// Rolling out-of-sample strategy research; no orders or databases.
    PaperWalkForward {
        #[arg(long)]
        input: std::path::PathBuf,
        /// Use a pinned archive research envelope (larger historical range).
        #[arg(long)]
        archive_input: bool,
        #[arg(long)]
        train_bars: usize,
        #[arg(long)]
        test_bars: usize,
        #[arg(long)]
        min_train_fills: usize,
        #[arg(long)]
        max_train_drawdown_bps: u16,
    },
}

#[derive(Debug, Clone, Copy, clap::ValueEnum)]
enum JournalTransferMode { Export, Verify, Restore }

#[derive(Debug, Clone, Copy, clap::ValueEnum)]
enum PartitionMode { Migrate, Verify }

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt::init();

    let cli = Cli::parse();

    match cli {
        Cli::Master {
            config_path,
            web_port,
            worker_port,
        } => {
            info!("Starting Trading Server Master process");
            let master = master::MasterProcess::new(config_path, web_port, worker_port).await?;
            Arc::clone(&master).run().await?;
        }
        Cli::Worker {
            config_path,
            master_socket,
        } => {
            info!("Starting Trading Server Worker process");
            let worker = worker::WorkerProcess::new(config_path, master_socket).await?;
            worker.run().await?;
        }
        Cli::Deploy { binary_path } => {
            info!("Initiating zero-downtime deployment");
            master::deploy::execute_deploy(binary_path).await?;
        }
        Cli::PaperReplay { input, output_dir, html } => {
            let input = core::paper_sim::read_input(&input)?;
            let report = core::paper_sim::persist(&input, &output_dir).await?;
            if html {
                println!("{}", core::paper_sim::html(&report)?);
            } else {
                println!("{}", serde_json::to_string_pretty(&report)?);
            }
        }
        Cli::PaperForward { input, output_dir, initialize, audit_only, html, partitioned } => {
            use core::paper_sim::{ForwardMode, ForwardStorage};
            let input = core::paper_sim::read_forward_input(&input)?;
            let mode = if initialize { ForwardMode::Initialize }
                else if audit_only { ForwardMode::Audit }
                else { ForwardMode::Advance };
            let storage = if partitioned { ForwardStorage::Partitioned } else { ForwardStorage::Sqlite };
            let report = core::paper_sim::forward_with_storage(&input, &output_dir, mode, storage).await?;
            if html {
                println!("{}", core::paper_sim::forward_html(&report)?);
            } else {
                println!("{}", serde_json::to_string_pretty(&report)?);
            }
        }
        Cli::PaperForwardStream { output_dir, initialize, partitioned } => {
            use core::paper_sim::ForwardStorage;
            let storage = if partitioned { ForwardStorage::Partitioned } else { ForwardStorage::Sqlite };
            core::paper_sim::run_forward_stream_with_storage(&output_dir, initialize,
                std::io::stdin().lock(), std::io::stdout().lock(), storage).await?;
        }
        Cli::PaperJournal { mode, input, archive, database } => {
            use core::paper_store::{PaperStore, read_journal_transfer_input};
            let input = read_journal_transfer_input(&input)?;
            let receipt = match mode {
                JournalTransferMode::Export => {
                    let db = database.as_ref().ok_or_else(|| anyhow::anyhow!("Export requires --database"))?;
                    let store = PaperStore::open_read_only_with_checkpoint(db, &input.checkpoint.ledger_id,
                        input.config.clone(), input.checkpoint.clone()).await?;
                    let receipt = store.export_segmented_backup(&archive, &input.checkpoint).await?;
                    store.close().await;
                    receipt
                }
                JournalTransferMode::Verify => {
                    anyhow::ensure!(database.is_none(), "Verify refuses --database");
                    PaperStore::verify_segmented_backup(&archive, &input.config, &input.checkpoint)?
                }
                JournalTransferMode::Restore => {
                    let db = database.as_ref().ok_or_else(|| anyhow::anyhow!("Restore requires --database"))?;
                    let (store, receipt) = PaperStore::restore_segmented_backup(db, &archive,
                        &input.config, &input.checkpoint).await?;
                    store.close().await;
                    receipt
                }
            };
            println!("{}", serde_json::to_string_pretty(&receipt)?);
        }
        Cli::PaperPartition { mode, input, directory, database } => {
            use core::paper_store::partitioned::{read_partition_input, migrate_v1, PartitionedPaperStore};
            let input = read_partition_input(&input)?;
            let state = match mode {
                PartitionMode::Migrate => {
                    let source = database.as_ref().ok_or_else(|| anyhow::anyhow!("Migration requires --database"))?;
                    migrate_v1(source,&directory,&input.config,&input.checkpoint).await?
                }
                PartitionMode::Verify => {
                    anyhow::ensure!(database.is_none(),"Verify refuses --database");
                    PartitionedPaperStore::verify(&directory,&input.config,&input.checkpoint).await?
                }
            };
            println!("{}",serde_json::to_string_pretty(&state.receipt)?);
        }
        Cli::PaperAudit { input, output_dir, html } => {
            let input = core::paper_sim::read_input(&input)?;
            let report = core::paper_sim::audit_persisted(&input, &output_dir).await?;
            if html {
                println!("{}", core::paper_sim::audit_html(&report)?);
            } else {
                println!("{}", serde_json::to_string_pretty(&report)?);
            }
        }
        Cli::PaperHoldoutPlan { input, train_bars, holdout_bars, min_train_fills, max_train_drawdown_bps } => {
            let input = core::paper_sim::read_archive_research_input(&input)?;
            let plan = core::paper_sim::holdout_plan(&input, core::paper_sim::WalkForwardConfig {
                train_bars, test_bars: holdout_bars, min_train_fills, max_train_drawdown_bps,
            })?;
            println!("{}", serde_json::to_string_pretty(&plan)?);
        }
        Cli::PaperHoldoutEvaluate { input, plan, expected_plan_sha256 } => {
            let plan = core::paper_sim::read_holdout_plan(&plan, &expected_plan_sha256)?;
            let input = core::paper_sim::read_archive_research_input(&input)?;
            let report = core::paper_sim::evaluate_holdout(&input, &plan)?;
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        Cli::PaperContinuousResearch { input, include_fixed_entry_reference } => {
            let input = core::paper_sim::read_archive_research_input(&input)?;
            let report = if include_fixed_entry_reference {
                core::paper_sim::continuous_research_with_reference(&input)?
            } else {
                core::paper_sim::continuous_research(&input)?
            };
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        Cli::PaperWalkForward {
            input, archive_input, train_bars, test_bars, min_train_fills, max_train_drawdown_bps,
        } => {
            let config = core::paper_sim::WalkForwardConfig {
                train_bars, test_bars, min_train_fills, max_train_drawdown_bps,
            };
            if archive_input {
                let input = core::paper_sim::read_archive_research_input(&input)?;
                let report = core::paper_sim::archive_research(&input, config)?;
                println!("{}", serde_json::to_string_pretty(&report)?);
            } else {
                let input = core::paper_sim::read_input(&input)?;
                let report = core::paper_sim::walk_forward(&input, config)?;
                println!("{}", serde_json::to_string_pretty(&report)?);
            }
        }
        Cli::Migrate => {
            info!("Running database migrations");
            core::database::run_migrations().await?;
        }
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::Cli;
    use clap::{error::ErrorKind, Parser};

    #[test]
    fn master_preserves_defaults() {
        let cli = Cli::try_parse_from(["trading-server", "master"]).unwrap();
        match cli {
            Cli::Master {
                config_path,
                web_port,
                worker_port,
            } => {
                assert_eq!(config_path, "config");
                assert_eq!(web_port, 8080);
                assert_eq!(worker_port, 9000);
            }
            parsed => panic!("Expected master command, got {parsed:?}"),
        }
    }

    #[test]
    fn master_accepts_explicit_configuration_and_ports() {
        for arguments in [
            [
                "trading-server",
                "master",
                "--config-path",
                "paper-config",
                "--web-port",
                "18080",
                "--worker-port",
                "19000",
            ],
            [
                "trading-server",
                "master",
                "-c",
                "paper-config",
                "-p",
                "18080",
                "-k",
                "19000",
            ],
        ] {
            match Cli::try_parse_from(arguments).unwrap() {
                Cli::Master {
                    config_path,
                    web_port,
                    worker_port,
                } => {
                    assert_eq!(config_path, "paper-config");
                    assert_eq!(web_port, 18080);
                    assert_eq!(worker_port, 19000);
                }
                parsed => panic!("Expected master command, got {parsed:?}"),
            }
        }
    }

    #[test]
    fn worker_requires_a_master_socket() {
        let error = Cli::try_parse_from(["trading-server", "worker"]).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::MissingRequiredArgument);
    }

    #[test]
    fn worker_preserves_default_and_explicit_configuration() {
        let cases: &[(&[&str], &str)] = &[
            (
                &[
                    "trading-server",
                    "worker",
                    "--master-socket",
                    "/tmp/trading-test.sock",
                ],
                "config",
            ),
            (
                &[
                    "trading-server",
                    "worker",
                    "-c",
                    "paper-config",
                    "-m",
                    "/tmp/trading-test.sock",
                ],
                "paper-config",
            ),
        ];
        for &(arguments, expected_config) in cases {
            match Cli::try_parse_from(arguments.iter().copied()).unwrap() {
                Cli::Worker {
                    config_path,
                    master_socket,
                } => {
                    assert_eq!(config_path, expected_config);
                    assert_eq!(master_socket, "/tmp/trading-test.sock");
                }
                parsed => panic!("Expected worker command, got {parsed:?}"),
            }
        }
    }

    #[test]
    fn deploy_requires_a_binary_path() {
        let error = Cli::try_parse_from(["trading-server", "deploy"]).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::MissingRequiredArgument);
    }

    #[test]
    fn deploy_accepts_a_binary_path() {
        for flag in ["--binary-path", "-b"] {
            match Cli::try_parse_from(["trading-server", "deploy", flag, "candidate-binary"])
                .unwrap()
            {
                Cli::Deploy { binary_path } => assert_eq!(binary_path, "candidate-binary"),
                parsed => panic!("Expected deploy command, got {parsed:?}"),
            }
        }
    }

    #[test]
    fn migrate_parses_without_running_migrations() {
        assert!(matches!(
            Cli::try_parse_from(["trading-server", "migrate"]).unwrap(),
            Cli::Migrate
        ));
    }

    #[test]
    fn help_is_available_for_root_and_every_subcommand() {
        for command in [
            None,
            Some("master"),
            Some("worker"),
            Some("deploy"),
            Some("migrate"),
            Some("paper-replay"),
            Some("paper-audit"),
            Some("paper-forward"),
            Some("paper-forward-stream"),
            Some("paper-journal"),
            Some("paper-partition"),
            Some("paper-holdout-plan"),
            Some("paper-holdout-evaluate"),
            Some("paper-walk-forward"),
            Some("paper-continuous-research"),
        ] {
            let mut arguments = vec!["trading-server"];
            if let Some(command) = command {
                arguments.push(command);
            }
            arguments.push("--help");
            let error = Cli::try_parse_from(arguments).unwrap_err();
            assert_eq!(error.kind(), ErrorKind::DisplayHelp);
            assert_eq!(error.exit_code(), 0);
        }
    }
}
