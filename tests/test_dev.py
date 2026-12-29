import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dev.sh"


@pytest.fixture
def local_dev(tmp_path: Path):
    checkout = tmp_path / "checkout"
    (checkout / "accession").mkdir(parents=True)
    (checkout / "beetsplug").mkdir()
    (checkout / "accession" / "app.py").touch()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    tools = {
        "mkcert": """import pathlib, sys
args = sys.argv
pathlib.Path(args[args.index("-cert-file") + 1]).write_text("test certificate")
pathlib.Path(args[args.index("-key-file") + 1]).write_text("test key")
with open("mkcert-calls", "a") as log:
    log.write("certificate issued\\n")
""",
        "openssl": """import os, pathlib, sys
sys.exit(0 if pathlib.Path(".dev/tls/localhost.pem").is_file() and not os.getenv("EXPIRE_TEST_CERT") else 1)
""",
        "uv": """import json, os, pathlib, sys
pathlib.Path("started.json").write_text(json.dumps({
    "args": sys.argv[1:],
    "environment": {key: value for key, value in os.environ.items() if key.startswith("ACCESSION_")},
}))
""",
    }
    for name, source in tools.items():
        executable = binaries / name
        executable.write_text(f"#!{sys.executable}\n" + source)
        executable.chmod(0o755)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("ACCESSION_")}
    environment["PATH"] = os.pathsep.join(
        (str(binaries), str(Path(sys.executable).parent), environment.get("PATH", ""))
    )
    return checkout, environment


def run_dev(checkout: Path, environment: dict[str, str]):
    result = subprocess.run(
        [shutil.which("bash"), str(SCRIPT)], cwd=checkout, env=environment, capture_output=True, text=True, check=True
    )
    assert not result.stdout
    return json.loads((checkout / "started.json").read_text())


def test_local_https_uses_loopback_reload_and_private_separate_state(local_dev):
    checkout, environment = local_dev
    started = run_dev(checkout, environment)
    args = started["args"]
    for flag, value in (
        ("--host", "127.0.0.1"),
        ("--port", "8443"),
        ("--ssl-certfile", ".dev/tls/localhost.pem"),
        ("--ssl-keyfile", ".dev/tls/localhost-key.pem"),
    ):
        assert args[args.index(flag) + 1] == value
    assert args[:6] == ["run", "--frozen", "python", "-m", "uvicorn", "accession.app:create_app"]
    assert "--reload" in args and "--factory" in args and "--no-access-log" in args
    assert args.count("--reload-dir") == 2
    assert started["environment"] == {
        "ACCESSION_DATA": str(checkout / ".dev/data"),
        "ACCESSION_CONFIG": str(checkout / ".dev/config"),
    }
    assert (checkout / ".dev/tls/localhost-key.pem").stat().st_mode & 0o777 == 0o600
    assert not (checkout / ".dev/session-secret").exists()


def test_local_https_reuses_valid_certificate_and_renews_expiring_certificate(local_dev):
    checkout, environment = local_dev
    run_dev(checkout, environment)
    run_dev(checkout, environment)
    assert (checkout / "mkcert-calls").read_text().splitlines() == ["certificate issued"]
    run_dev(checkout, {**environment, "EXPIRE_TEST_CERT": "1"})
    assert len((checkout / "mkcert-calls").read_text().splitlines()) == 2


def test_local_oidc_creates_persistent_private_session_secret_and_sets_local_origin(local_dev):
    checkout, environment = local_dev
    environment.update(ACCESSION_OIDC_ISSUER="https://auth.test", ACCESSION_PUBLIC_URL="https://remote.test")
    started = run_dev(checkout, environment)
    values = started["environment"]
    assert values["ACCESSION_PUBLIC_URL"] == "https://localhost:8443"
    assert len(values["ACCESSION_SESSION_SECRET"]) >= 32
    assert (checkout / ".dev/session-secret").stat().st_mode & 0o777 == 0o600
    assert (
        run_dev(checkout, environment)["environment"]["ACCESSION_SESSION_SECRET"] == values["ACCESSION_SESSION_SECRET"]
    )


def test_local_dev_preserves_explicit_data_paths_and_session_secret(local_dev):
    checkout, environment = local_dev
    environment.update(
        ACCESSION_OIDC_ISSUER="https://auth.test",
        ACCESSION_SESSION_SECRET="test-session-secret",
        ACCESSION_DATA="/explicit/test-data",
        ACCESSION_CONFIG="/explicit/test-config",
    )
    values = run_dev(checkout, environment)["environment"]
    assert values["ACCESSION_DATA"] == "/explicit/test-data"
    assert values["ACCESSION_CONFIG"] == "/explicit/test-config"
    assert values["ACCESSION_SESSION_SECRET"] == "test-session-secret"
    assert not (checkout / ".dev/session-secret").exists()


def test_local_dev_requires_checkout_root(tmp_path: Path):
    result = subprocess.run([shutil.which("bash"), str(SCRIPT)], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert "checkout root" in result.stderr
    assert not (tmp_path / ".dev").exists()
