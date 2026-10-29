from gpu_broker.client import FALLBACK_URL, default_url


def test_default_url_order(tmp_path, monkeypatch):
    monkeypatch.delenv("GPU_BROKER_URL", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "none"))
    # No config at all (e.g. on a Spark): the MagicDNS name, never this host's IP.
    assert default_url() == FALLBACK_URL
    cfg = tmp_path / "c.toml"
    cfg.write_text('[server]\nbind = "127.0.0.1"\nport = 9000\n')
    assert default_url(cfg) == "http://127.0.0.1:9000"
    cfg.write_text('[client]\nurl = "http://example:1/"\n')
    assert default_url(cfg) == "http://example:1"
    monkeypatch.setenv("GPU_BROKER_URL", "http://env:2")
    assert default_url(cfg) == "http://env:2"
