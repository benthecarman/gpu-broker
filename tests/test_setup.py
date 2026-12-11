import tomllib

import pytest

from gpu_broker import config as config_mod
from gpu_broker.config import HostConfig
from gpu_broker.setup import (
    clean_gpu_name,
    generate_config,
    parse_ssh_spec,
    render_systemd_unit,
    suggest_device_id,
)

LOCAL_PROBE = """\
@@gpu
0, GPU-1111, NVIDIA GeForce RTX 5090, 32607, 100, 0, 40, 10.0
1, GPU-2222, NVIDIA RTX PRO 6000 Max-Q Workstation Edition, 97887, 200, 5, 45, 25.0
@@gpu_rc 0
@@apps
@@meminfo
MemTotal: 65536000 kB
MemAvailable: 50000000 kB
@@ps
@@proc
@@docker
@@end
"""

SPARK_PROBE = """\
@@gpu
0, GPU-3333, NVIDIA GB10, [N/A], [N/A], 0, 41, 7.5
@@gpu_rc 0
@@apps
@@meminfo
MemTotal: 127533484 kB
MemAvailable: 120000000 kB
@@ps
@@proc
@@docker
@@end
"""


def test_parse_ssh_spec():
    assert parse_ssh_spec("alice@spark-alpha") == ("spark-alpha", "alice@spark-alpha")
    assert parse_ssh_spec("alice@spark-alpha.tail.ts.net") == ("spark-alpha", "alice@spark-alpha.tail.ts.net")
    assert parse_ssh_spec("alpha=alice@100.64.0.10") == ("alpha", "alice@100.64.0.10")
    with pytest.raises(ValueError):
        parse_ssh_spec("=bad")


def test_device_naming_and_deduplication():
    taken: set[str] = set()
    assert suggest_device_id("NVIDIA GeForce RTX 5090", "srv", False, taken) == "rtx5090"
    assert suggest_device_id("NVIDIA GeForce RTX 5090", "srv", False, taken) == "rtx5090-1"
    assert suggest_device_id("NVIDIA RTX PRO 6000 Max-Q Workstation Edition", "srv", False, taken) == "rtxpro6000"
    assert suggest_device_id("NVIDIA H100 80GB HBM3", "srv", False, taken) == "h100"
    assert suggest_device_id("NVIDIA GB10", "spark-alpha", True, taken) == "spark-alpha"

    assert clean_gpu_name("NVIDIA GeForce RTX 5090", "srv", False) == "RTX 5090"
    assert clean_gpu_name("NVIDIA RTX PRO 6000 Max-Q Workstation Edition", "srv", False) == "RTX PRO 6000 Max-Q"
    assert clean_gpu_name("NVIDIA GB10", "spark-alpha", True) == "DGX Spark (spark-alpha)"


def test_generate_config_produces_valid_parseable_toml():
    hosts = [
        HostConfig(name="gpu-server", poll_seconds=5),
        HostConfig(name="spark-alpha", ssh="alice@spark-alpha", poll_seconds=15),
    ]
    outputs = {"gpu-server": LOCAL_PROBE, "spark-alpha": SPARK_PROBE}

    toml_text, warnings = generate_config(
        hosts,
        bind="127.0.0.1",
        port=7878,
        allowed_hosts=["gpu-broker.example.ts.net"],
        runner=lambda h: outputs[h.name],
    )
    assert warnings == []

    parsed = config_mod.parse(tomllib.loads(toml_text))
    assert parsed.bind == "127.0.0.1"
    assert parsed.port == 7878
    assert parsed.allowed_hosts == ["gpu-broker.example.ts.net"]
    assert [h.name for h in parsed.hosts] == ["gpu-server", "spark-alpha"]
    assert [d.id for d in parsed.devices] == ["rtx5090", "rtxpro6000", "spark-alpha"]
    assert [d.memory_gb for d in parsed.devices] == [32, 96, 114]


def test_generate_config_warns_when_probe_fails():
    hosts = [HostConfig(name="broken", ssh="alice@broken", poll_seconds=15)]

    def fail(_h):
        raise RuntimeError("permission denied")

    toml_text, warnings = generate_config(hosts, runner=fail)
    assert len(warnings) == 1
    assert "permission denied" in warnings[0]
    parsed = config_mod.parse(tomllib.loads(toml_text))
    assert [h.name for h in parsed.hosts] == ["broken"]
    assert parsed.devices == []


def test_render_systemd_unit():
    unit = render_systemd_unit("/usr/local/bin/gpu-broker serve")
    assert "ExecStart=/usr/local/bin/gpu-broker serve" in unit
    assert "WantedBy=default.target" in unit
