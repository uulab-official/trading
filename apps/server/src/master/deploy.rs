/// Retained CLI surface, deliberately refusing the old unauthenticated IPC command.
pub async fn execute_deploy(_binary_path: String) -> anyhow::Result<()> {
    anyhow::bail!("Hot swap is unavailable; stop and review the observation service first")
}
