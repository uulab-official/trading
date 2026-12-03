# UULAB Trading — 설치 및 운영 안내

**현재 배포 범위: 연구 및 모의매매(PAPER). 실거래 운영은 승인되지 않았습니다.**

이 문서는 고객이 처음 실행할 때 확인할 수 있는 검증된 경로를 안내합니다.
이전 설치 가이드에 있던 거래 권한 API 키 발급, live 모드 전환, 레거시 실행 경로는
현재 배포 절차가 아닙니다. 컨테이너 이미지, 버전 태그, 백테스트 결과 또는 모의매매
완료가 실거래 승인을 의미하지 않습니다.

## 1. 설치 및 오프라인 실행

Linux 또는 macOS의 로컬 POSIX 파일시스템과 Python 3.10–3.12를 사용합니다.
다른 플랫폼·공유 파일시스템의 운영 호환성은 별도 검증이 필요합니다.
다음 명령은 저장소 루트에서 실행합니다. 검토된 릴리스 커밋을 확인한 뒤 사용하세요.

```sh
git clone https://github.com/uulab-official/trading.git
cd trading
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-offline.txt
./test-trading.sh
```

패키지 설치에는 인터넷이 필요할 수 있지만 재생에는 시장 데이터 요청, API 키,
Telegram, Docker가 필요하지 않습니다. 합성 90개 캔들에서 모의 체결 2건을 확인하는
테스트입니다. 표시 금액은 실제 자산이나 투자 수익이 아닙니다.
정확한 입력과 출력, 체크포인트 재실행 절차는
[개인용 체험 가이드](PERSONAL_TRADING_GUIDE.md)를 따릅니다.

## 2. 코드 검증 및 복구

```sh
python -m pip install 'setuptools>=61' wheel
python tools/offline_checks.py
```

회귀 검사에서는 소켓 연결과 DNS를 금지합니다. 결과가 성공이어도 거래소 인증,
실계좌 체결 또는 수익성은 검증되지 않습니다.

- [오프라인 재생 및 체크포인트 계약](docs/OFFLINE_PAPER_RUNNER.md)
- [합성 코인·주식 모의매매 실험](docs/PAPER_LAB.md)
- [오프라인 백업 및 수동 복구](docs/PAPER_BACKUP_RUNBOOK.md)

기존 체크포인트를 수정하거나 잠금 파일을 제거해 검사를 우회하지 않습니다.
새 입력이나 전략을 시험할 때는 기존 계좌를 덮어쓰지 않는 새 실험 경로를 사용합니다.

## 3. 실제 공개 시세 기반 모의운영

이 경로도 실자금 주문을 보내지 않습니다. 공개 시세, 모의 원장, 운영 증빙 및
백업을 분리하여 관리하는 별도 Rust/Python 운영 경로입니다.
검증된 커밋의 Rust 바이너리를 빌드하고, 운영자가 직접 검토한 템플릿과
고정 UTC 시작 시각을 사용합니다.

```sh
cargo test --locked --manifest-path apps/server/Cargo.toml
cargo build --release --locked --manifest-path apps/server/Cargo.toml
```

[모의운영 가이드](docs/BINANCE_PAPER_PILOT.md)의 사전 검사와 초기화 순서를 따릅니다.
실제 14일 샘플링, 보수적인 저장 용량 검사, 별도 백업 및 증빙 디렉터리, 운영자 STOP
정책은 모두 해당 가이드에서 관리합니다.

- [14일 관측 및 증빙](docs/BINANCE_PAPER_SOAK.md)
- [macOS 수동 시작 LaunchAgent](docs/BINANCE_PAPER_LAUNCHD.md)
- [Rust 공개 시세 관측 경계](docs/RUST_PUBLIC_FEED.md)

자동 재시작·거래 승인·실제 자금 사용은 이 설치 과정에 포함되지 않습니다.
운영자가 직접 장기간 관측할 호스트의 전원, 디스크, 시간 동기화 및 네트워크를
관리해야 합니다. 새로운 시세가 없거나 상태가 검증되지 않으면 운영을 중단하고
기록을 보존합니다.

## 4. 대시보드와 배포 범위

Python 오프라인 JSON 체크포인트와 Rust 서버, 레거시 SQLite 상태는 서로 다른
데이터 경로입니다. Docker Compose가 별도 Rust 관측 서버를 실행한다고 해서
Python 모의매매 기록이 연결되는 것은 아닙니다.

[현재 대시보드 경계](docs/WEB_DASHBOARD.md)와
[프로덕션 검증 체크리스트](PRODUCTION_CHECKLIST.md)를 먼저 확인합니다.
외부 공개 서비스나 무인 실거래 배포는 검증된 절차에 포함되지 않습니다.

## 5. 보안 및 운영 승인

이 가이드에는 API 키 생성·거래 권한 활성화·실거래 전환 단계가 없습니다.
키, 토큰, 거래소 비밀번호 또는 개인 재무 기록을 Git, CI 로그, 이슈,
공개 대시보드에 저장하지 않습니다. 별도 읽기 전용 또는 Testnet 실험은
해당 모듈의 문서와 명시적인 검증 범위에 따르며 일반 고객 설치 단계와 분리합니다.
거래 권한이 있는 키를 단순 설치 테스트에 사용하지 마세요.

운영 및 수익성 검증에는 실제 장기 모의매매, 수수료 차감 후 독립 연구,
거래소 Sandbox 인증·체결·잔고 대조, 장애 복구 훈련 및 보안 검토가 필요합니다.
이 조건을 코드 테스트나 합성 데이터로 대체할 수 없습니다.

## 6. 지원

실패 시 원본 데이터와 마지막 검증 결과를 보존하고 종료 코드, 사용한 커밋 SHA,
운영체제와 민감정보를 제거한 오류 문구를 기록하세요.

- [검증 체크리스트](PRODUCTION_CHECKLIST.md)
- [GitHub Issues](https://github.com/uulab-official/trading/issues)
