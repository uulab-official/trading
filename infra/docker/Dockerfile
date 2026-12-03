# Multi-stage build for Rust trading server
FROM rust:1.99.0-slim-trixie@sha256:01dd4f9c24801cfc8ba9cf8a5dd6dcca451cd17d1ae73574edc22591de6e6816 AS builder

WORKDIR /app

# Install dependencies
RUN apt-get update && apt-get install -y \
    pkg-config \
    libssl-dev \
    python3 \
    && rm -rf /var/lib/apt/lists/*

# Copy Cargo files
COPY apps/server/Cargo.toml apps/server/Cargo.toml
COPY apps/server/Cargo.lock apps/server/Cargo.lock
COPY apps/server/src apps/server/src
COPY apps/server/tests apps/server/tests
COPY apps/server/config apps/server/config

# Test and build the Rust server from the committed dependency lock.
WORKDIR /app/apps/server
RUN cargo test --locked && cargo build --release --locked

# Exercise actual Python collector/supervisor and Rust accounting together.
# Python is needed only in this builder stage, not in the final runtime image.
WORKDIR /app
COPY tools tools
RUN --network=none PYTHONPATH=/app python3 tools/binance_paper_recovery_lab.py --binary /app/apps/server/target/release/trading-server
RUN --network=none PYTHONPATH=/app python3 tools/binance_paper_recovery_lab.py --partitioned --binary /app/apps/server/target/release/trading-server

# Match the builder's Debian release for glibc/OpenSSL runtime compatibility.
FROM debian:trixie-slim@sha256:a99cfc517144bc59b1978475ec53b46ecabec7e43635402ee5b77cc54cd1b20a

WORKDIR /app

# Install runtime dependencies
RUN apt-get update && apt-get install -y \
    libssl3t64 \
    ca-certificates \
    curl \
    sqlite3 \
    && rm -rf /var/lib/apt/lists/*

# Keep the executable and configuration root-owned; only runtime data is writable.
RUN groupadd --gid 10001 trading \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin trading \
    && install -d -m 0700 -o 10001 -g 10001 /app/data

# Copy binary from builder
COPY --from=builder /app/apps/server/target/release/trading-server /app/trading-server

# Copy config
COPY apps/server/config /app/config

# The worker communicates using a container-local Unix socket, not TCP 9000.
EXPOSE 8080

COPY --chmod=0555 infra/docker/observation-healthcheck.sh /app/observation-healthcheck
ENV RUST_LOG=info
ENV RUST_BACKTRACE=0
USER 10001:10001

# HTTP 200 means fresh public observations only. Unavailable/stale is unhealthy.
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD ["/app/observation-healthcheck"]

# Run the observation-only master by default
CMD ["./trading-server", "master", "--config-path", "/app/config", "--web-port", "8080", "--worker-port", "9000"]
