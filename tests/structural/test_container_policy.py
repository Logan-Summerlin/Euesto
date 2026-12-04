"""Container policy that the rendered Compose configuration cannot show.

The rendered hardening invariants (network mode, read-only root, no-new-privileges, capability,
user and mount sets, and the absence of the Docker socket) are asserted once, against the
rendered configuration, in ``tests/docker/test_runner_split.py``. These read the source files.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_gateway_publishes_only_on_loopback_and_gets_its_token_secret() -> None:
    compose = (ROOT / "docker" / "compose.yaml").read_text(encoding="utf-8")
    assert '"127.0.0.1:${LOCAL_CHAT_GATEWAY_PORT:-8765}:8765"' in compose
    assert "network_mode: host" not in compose
    assert "gateway_token" in compose


def test_gateway_image_runs_as_a_fixed_non_root_user_without_an_access_log() -> None:
    dockerfile = (ROOT / "docker" / "Dockerfile.gateway").read_text(encoding="utf-8")
    assert "USER 10001:10001" in dockerfile
    assert "--no-access-log" in dockerfile
