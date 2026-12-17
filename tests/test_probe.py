import subprocess

import pytest

from gpu_broker.config import parse
from gpu_broker.probe import Monitor, Proc, label_for, parse_probe, redact

CID = "cb7641681ead4143a02accd1121c490c68d4f470969b28140323e28fda286599"

LOCAL = f"""\
@@gpu
0, GPU-aaa, NVIDIA GeForce RTX 5090, 32607, 30634, 87, 61, 312.40
1, GPU-bbb, NVIDIA GeForce RTX 5060 Ti, 16311, 276, 0, 39, 5.56
@@gpu_rc 0
@@apps
GPU-aaa, 226840, VLLM::EngineCore, 30558
GPU-bbb, 2988, python3.13, 128
GPU-bbb, 4242, python, 2048
@@meminfo
MemTotal:       65291408 kB
MemAvailable:   38823384 kB
@@ps
 226840 root       83050 VLLM::EngineCore
   2988 alice     393864 python3.13 main.py --listen 127.0.0.1 --api-key hunter2
   4242 alice        120 env HF_TOKEN=hf_abcdefghijkl python train.py
@@proc
226840\t0::/system.slice/docker-{CID}.scope\t
2988\t0::/system.slice/comfyui.service\t/home/alice/projects/ComfyUI
4242\t0::/system.slice/paseo.service\t/home/alice/.paseo/worktrees/abc123/fix-thing/src
@@docker
{CID}\tlocal-model
@@end
"""

SPARK = """\
@@gpu
0, GPU-ccc, NVIDIA GB10, [N/A], [N/A], 96, 59, 19.19
@@gpu_rc 0
@@apps
GPU-ccc, 2185652, VLLM::Worker, 44070
@@meminfo
MemTotal:       127533484 kB
MemAvailable:    20481024 kB
@@ps
@@proc
@@docker
@@end
"""


def test_parse_local_host():
    r = parse_probe(LOCAL)
    assert [g.uuid for g in r.gpus] == ["GPU-aaa", "GPU-bbb"]
    g = r.gpus[0]
    assert (g.mem_total_mb, g.mem_used_mb, g.util_pct, g.temp_c, g.power_w) == (32607, 30634, 87, 61, 312.4)
    by_pid = {p.pid: p for p in r.procs}
    assert by_pid[226840].label == "docker:local-model"
    assert by_pid[226840].user == "root"
    assert by_pid[226840].elapsed_s == 83050
    assert by_pid[2988].label == "comfyui.service"
    assert by_pid[2988].cwd == "/home/alice/projects/ComfyUI"
    assert by_pid[4242].label == "paseo:abc123/fix-thing"
    assert "hunter2" not in by_pid[2988].cmd
    assert "hf_abcdefghijkl" not in by_pid[4242].cmd


def test_parse_spark_with_unified_memory():
    r = parse_probe(SPARK)
    g = r.gpus[0]
    assert g.mem_total_mb is None and g.mem_used_mb is None
    assert g.util_pct == 96
    assert r.mem_total_mb == pytest.approx(124544.4, abs=0.1)
    # ps/proc missing (e.g. no permission): still listed, just less detail.
    assert r.procs[0].label == "VLLM::Worker"
    assert r.procs[0].user is None


def test_nvidia_smi_failure_is_an_error():
    text = "@@gpu\nNVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.\n@@gpu_rc 9\n@@end\n"
    with pytest.raises(RuntimeError, match="couldn't communicate"):
        parse_probe(text)


@pytest.mark.parametrize(
    "cmd, secret",
    [
        ("vllm serve m --api-key sk-abcdefgh1234", "sk-abcdefgh1234"),
        ("x --hf-token=hf_zzzzzzzzzzzz", "hf_zzzzzzzzzzzz"),
        ("OPENAI_API_KEY=abc123 python run.py", "abc123"),
        ("curl -H token ghp_abcdefghijklmnop", "ghp_abcdefghijklmnop"),
        ("tool --password s3cret", "s3cret"),
        ("python train.py wandb.api_key=abc123secret", "abc123secret"),
        ("curl -H 'Authorization: Bearer abcdefghijk' x", "abcdefghijk"),
        ("psql postgres://u:hunter2@h/db", "hunter2"),
        ("mysql -u root -phunter2 db", "hunter2"),
        ("HF_TOKEN=abc python x.py", "abc"),
    ],
)
def test_redact(cmd, secret):
    assert secret not in redact(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "vllm serve Qwen/Qwen3-32B --max-tokens 4096 --tokenizer Qwen/Qwen3-32B",
        "python train.py --author alice --lr 1e-4 --keep-going",
        "ray::WorkerDict",
    ],
)
def test_redact_leaves_ordinary_commands_alone(cmd):
    assert redact(cmd) == cmd


def test_redact_truncates():
    assert len(redact("x" * 1000)) == 400


def test_label_falls_back_to_process_name():
    p = Proc(pid=1, gpu_uuid="g", name="/usr/bin/python3", mem_mb=1, cgroup="0::/user.slice/user-1000.slice/session-4.scope")
    assert label_for(p, {}) == "python3"
    p.cgroup = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/train-job.scope"
    assert label_for(p, {}) == "train-job.scope"


CFG = parse(
    {
        "hosts": [{"name": "local"}, {"name": "spark", "ssh": "alice@spark"}],
        "devices": [
            {"id": "big", "host": "local", "uuid": "GPU-aaa", "memory_gb": 32,
             "temp_warn_c": 83, "temp_critical_c": 92},
            {"id": "spark1", "host": "spark", "uuid": "GPU-ccc", "memory_gb": 120, "tags": ["spark"]},
        ],
    }
)


def fake_runner(outputs):
    def run(host):
        out = outputs[host.name]
        if isinstance(out, Exception):
            raise out
        return out

    return run


def test_monitor_merges_config_and_live_data():
    clock = lambda: 1000.0  # noqa: E731
    m = Monitor(CFG, runner=fake_runner({"local": LOCAL, "spark": SPARK}), clock=clock)
    for h in CFG.hosts:
        m.poll(h)
    devs = {d["id"]: d for d in m.devices()}
    assert set(devs) == {"big", "local-gpu1", "spark1"}
    big = devs["big"]
    assert big["online"] and big["memory_gb"] == 32 and big["util_pct"] == 87
    assert [p["label"] for p in big["processes"]] == ["docker:local-model"]
    extra = devs["local-gpu1"]
    assert extra["memory_gb"] == 16 and len(extra["processes"]) == 2
    spark = devs["spark1"]
    assert spark["unified_memory"] is True
    assert spark["mem_used_mb"] == pytest.approx((127533484 - 20481024) / 1024)
    assert "spark" in spark["tags"] and "spark" in spark["tags"]
    # Temperature thresholds come from the config, or the defaults.
    assert (big["temp_warn_c"], big["temp_critical_c"]) == (83, 92)
    assert (spark["temp_warn_c"], spark["temp_critical_c"]) == (80, 90)
    assert (extra["temp_warn_c"], extra["temp_critical_c"]) == (80, 90)
    infos = {i.id: i for i in m.device_infos()}
    assert infos["spark1"].matches("spark", 64)


def test_monitor_leaves_out_ignored_processes():
    cfg = parse({"hosts": [{"name": "local", "ignore_processes": ["comfyui.service", "paseo:*"]}]})
    m = Monitor(cfg, runner=fake_runner({"local": LOCAL}), clock=lambda: 1000.0)
    m.poll(cfg.hosts[0])
    devs = {d["id"]: d for d in m.devices()}
    assert devs["local-gpu1"]["processes"] == []
    assert devs["local-gpu1"]["mem_used_mb"] == 276
    assert [p["label"] for p in devs["local-gpu0"]["processes"]] == ["docker:local-model"]


def test_monitor_marks_failed_host_offline_but_keeps_device():
    m = Monitor(
        CFG,
        runner=fake_runner({"local": LOCAL, "spark": subprocess.TimeoutExpired("ssh", 25)}),
        clock=lambda: 1000.0,
    )
    for h in CFG.hosts:
        m.poll(h)
    spark = next(d for d in m.devices() if d["id"] == "spark1")
    assert spark["online"] is False
    assert spark["error"] == "probe timed out"
    assert spark["memory_gb"] == 120


def test_monitor_goes_offline_when_data_is_stale():
    t = [1000.0]
    m = Monitor(CFG, runner=fake_runner({"local": LOCAL, "spark": SPARK}), clock=lambda: t[0])
    m.poll(CFG.hosts[0])
    assert next(d for d in m.devices() if d["id"] == "big")["online"]
    t[0] += 3600
    assert not next(d for d in m.devices() if d["id"] == "big")["online"]


def test_config_rejects_device_on_unknown_host():
    with pytest.raises(ValueError):
        parse({"hosts": [{"name": "a"}], "devices": [{"id": "x", "host": "b", "index": 0}]})


@pytest.mark.parametrize("temps", [{"temp_warn_c": 90, "temp_critical_c": 85}, {"temp_warn_c": 0},
                                   {"temp_critical_c": 70}])
def test_config_rejects_bad_temperature_thresholds(temps):
    with pytest.raises(ValueError, match="temp_warn_c"):
        parse({"hosts": [{"name": "a"}], "devices": [{"id": "x", "host": "a", "index": 0, **temps}]})


def test_describe_state_without_used_memory():
    from gpu_broker.mcp import describe_state

    dev = {"id": "s", "name": "S", "memory_gb": 120, "host": "s", "status": "free", "lease": None,
           "unleased": False, "processes": [], "util_pct": 5, "mem_total_mb": 1000, "mem_used_mb": None}
    assert "FREE" in describe_state({"devices": [dev], "queue": []})


def test_unified_memory_falls_back_to_rss_when_nvidia_smi_reports_na():
    spark_na = """\
@@gpu
0, GPU-ccc, NVIDIA GB10, [N/A], [N/A], 0, 42, 11.0
@@gpu_rc 0
@@apps
GPU-ccc, 12345, mesh-llm, [N/A]
@@meminfo
MemTotal:       127533484 kB
MemAvailable:    82000000 kB
@@ps
 12345 ben 600 /home/ben/.local/bin/mesh-llm serve --auto
@@rss
 12345 37748736
@@proc
12345\t0::/system.slice/mesh-llm.service\t/var/lib/mesh-llm
@@docker
@@end
"""
    cfg = parse(
        {
            "hosts": [{"name": "spark-alpha", "ssh": "ben@spark-alpha"}],
            "devices": [
                {
                    "id": "spark-alpha",
                    "host": "spark-alpha",
                    "uuid": "GPU-ccc",
                    "memory_gb": 120,
                    "idle_service": {"unit": "mesh-llm.service"},
                }
            ],
        }
    )
    m = Monitor(cfg, runner=fake_runner({"spark-alpha": spark_na}), clock=lambda: 1000.0)
    m.poll(cfg.hosts[0])
    dev = m.devices()[0]
    assert dev["unified_memory"] is True
    assert dev["processes"][0]["idle_service"] is True
    assert dev["processes"][0]["mem_mb"] == pytest.approx(36864.0, abs=0.1)
    info = m.device_infos()[0]
    assert info.idle_service_gb == pytest.approx(36.0, abs=0.1)
    assert info.procs == ()
