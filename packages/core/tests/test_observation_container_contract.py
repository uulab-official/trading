"""Verify the observation-only container's default exposure and probe contract."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
DOCKER = ROOT / "infra/docker"
PROBE = DOCKER / "observation-healthcheck.sh"


class ObservationContainerTests(unittest.TestCase):
    def test_compose_has_only_local_dashboard_and_unprivileged_runtime(self):
        compose = yaml.safe_load((DOCKER / "docker-compose.yml").read_text(encoding="utf-8"))
        service = compose["services"]["trading-server"]
        self.assertEqual(service["ports"], ["127.0.0.1:8080:8080"])
        self.assertEqual(service["user"], "10001:10001")
        self.assertIs(service["read_only"], True)
        self.assertIs(service["init"], True)
        self.assertEqual(service["restart"], "no")
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertEqual(service["security_opt"], ["no-new-privileges:true"])
        self.assertEqual(service["tmpfs"], ["/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777"])
        self.assertNotIn("healthcheck", service)
        self.assertEqual(
            service["volumes"],
            ["trading-data:/app/data", "../../apps/server/config:/app/config:ro"],
        )

    def test_image_requires_nonroot_user_and_actual_health_probe(self):
        text = (DOCKER / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("USER 10001:10001", text)
        self.assertIn("install -d -m 0700 -o 10001 -g 10001 /app/data", text)
        self.assertIn('CMD ["/app/observation-healthcheck"]', text)
        self.assertIn("EXPOSE 8080\n", text)
        self.assertNotIn("EXPOSE 8080 9000", text)
        self.assertNotIn("CMD ./trading-server --help", text)

    def test_probe_accepts_only_http_200_and_never_network_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            curl = root / "curl"
            recorded = root / "args"
            curl.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$@" > "$PROBE_ARGS"\n'
                'printf "%s" "$PROBE_STATUS"\nexit "$PROBE_EXIT"\n',
                encoding="utf-8",
            )
            curl.chmod(0o700)
            for code, exit_code, expected in (
                ("200", 0, 0),
                ("503", 0, 1),
                ("302", 0, 1),
                ("204", 0, 1),
                ("000", 7, 7),
                ("200", 28, 28),
            ):
                with self.subTest(code=code, exit_code=exit_code):
                    result = subprocess.run(
                        ["/bin/sh", str(PROBE)],
                        env={
                            **os.environ,
                            "PATH": directory,
                            "PROBE_ARGS": str(recorded),
                            "PROBE_STATUS": code,
                            "PROBE_EXIT": str(exit_code),
                        },
                        capture_output=True,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, expected)
                    self.assertEqual(
                        recorded.read_text(encoding="utf-8").splitlines(),
                        [
                            "-q",
                            "--noproxy",
                            "*",
                            "--silent",
                            "--connect-timeout",
                            "2",
                            "--max-time",
                            "5",
                            "--output",
                            "/dev/null",
                            "--write-out",
                            "%{http_code}",
                            "http://127.0.0.1:8080/health",
                        ],
                    )


if __name__ == "__main__":
    unittest.main()
