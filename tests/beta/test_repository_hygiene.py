from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_no_live_order_or_vps_deployment_surface():
    assert not (ROOT / "services" / "live_bot").exists()
    assert not (ROOT / "services" / "live").exists()
    assert not (ROOT / "shared" / "execution" / "brokers").exists()
    assert not (ROOT / "tests" / "live_bot").exists()
    deploy_files = [path for path in (ROOT / "deploy").rglob("*") if path.is_file()]
    assert not any("vps" in path.name.lower() for path in deploy_files)


def test_active_configuration_contains_no_order_credentials():
    text = "\n".join(
        (ROOT / path).read_text(encoding="utf-8")
        for path in ["shared/core/config.py", "config/beta.env.example", "README.md"]
    ).lower()
    for forbidden in ("zerodha_api_key", "coindcx_api_key", "place_order", "live_bot"):
        assert forbidden not in text


def test_tracked_configuration_contains_no_notification_credentials():
    example = (ROOT / "config/beta.env.example").read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_TOKEN=\n" in example
    assert "TELEGRAM_CHAT_ID=\n" in example


def test_active_source_has_no_legacy_exchange_or_order_surface():
    files = [
        path for root in ("services", "shared", "config", "deploy")
        for path in (ROOT / root).rglob("*") if path.is_file()
    ]
    text = "\n".join(path.read_text(encoding="utf-8", errors="ignore") for path in files).lower()
    for forbidden in ("coindcx", "zerodha", "project-alpha", "place_order", "live_bot"):
        assert forbidden not in text


def test_repository_contains_no_runtime_database_or_environment_file():
    import subprocess

    data_dir = (ROOT / "data").resolve()
    stray_dbs = [
        db for db in ROOT.rglob("*.db")
        if data_dir not in db.resolve().parents
    ]
    assert not stray_dbs
    tracked = subprocess.run(
        ["git", "ls-files", "*.db", "*.sqlite*", ".env"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert tracked == ""
    assert not (ROOT / ".env").exists()


def test_local_compose_has_exact_three_service_order_and_read_only_mounts():
    compose = (ROOT / "deploy/docker/docker-compose.yml").read_text(encoding="utf-8")
    assert compose.index("beta-scanner:") < compose.index("beta-paper:") < compose.index("beta-learner:")
    assert compose.count(":ro") == 3
    assert "alpha-" not in compose.lower()
    assert "live" not in compose.lower()
