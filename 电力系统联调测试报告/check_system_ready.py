#!/usr/bin/env python3
"""
电力系统联调 · 全链路五层启动就绪自动巡检脚本（零第三方依赖，兼容 macOS / Linux / Windows）

功能：
  替代上电后人工逐台 ping 交换机、网关和 T4 服务器的低效操作，并发持续探测：
    L1 网络层    : 核心交换机 (10.157.64.100)、汇聚交换机 (10.157.64.200) ICMP 连通性
    L2 主机层    : 网关/仲裁机 (.14/.17/.18)、双 T4 服务器 (.27/.28) ICMP + SSH(:22)
    L3 网关 HA 层: VIP (.240:8080) & 双机 Web+API (:8000) /api/system-settings/branding、
                   3 节点 etcd (:12379/health)、Patroni PG18 选主 (:8008/cluster)
    L4 模型推理层: 双 T4 vLLM (:8000/health) + 可选 /metrics 队列与 KV Cache 摘要
    L5 端到端冒烟: 经网关 VIP (/v1/chat/completions) 发送极简请求验证成功输出 Token

  额外能力：
    - 自动记录每一检查项「首次就绪」的相对时间（T+XX.Xs），生成上电恢复时间线；
    - 支持 --report-json 导出结构化结果，直接用于回填测试报告；
    - 全绿后自动返回退出码 0（可串联后续持续带载压测脚本）。

用法示例：
  # 1. 上电后实时轮询，全绿自动退出（仅测 L1~L4，跳过 L5 Token 冒烟）
  python3 check_system_ready.py

  # 2. 含 L5 网关出 Token 端到端冒烟验证（推荐，上电后全自动盯屏）
  GATEWAY_API_KEY="sk-xxx" python3 check_system_ready.py --report-json boot-timeline.json

  # 3. 单次快速快照巡检（日常排查用）
  python3 check_system_ready.py --once

  # 4. 仅检测并导出 JSON，不退出（持续盯盘模式）
  python3 check_system_ready.py --no-exit-on-ready
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import re
import socket
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request


# ──────────────────────────────────────────────────────────────────────────────
# 默认现网拓扑配置（10.157.64.x，可通过命令行参数或环境变量覆盖）
# ──────────────────────────────────────────────────────────────────────────────
DEFAULT_SWITCHES = [
    ("核心交换机", "10.157.64.100"),
    ("汇聚交换机", "10.157.64.200"),
]

DEFAULT_GATEWAY_NODES = [
    ("仲裁/跳板机 (ha3)", "10.157.64.14", "etcd_only"),
    ("网关节点1 (ha1)", "10.157.64.17", "gateway"),
    ("网关节点2 (ha2)", "10.157.64.18", "gateway"),
]

DEFAULT_T4_NODES = [
    ("T4 推理机1", "10.157.64.27"),
    ("T4 推理机2", "10.157.64.28"),
]

DEFAULT_VIP = "10.157.64.240"
DEFAULT_VIP_PORT = 8080
DEFAULT_GW_WEB_PORT = 8000
DEFAULT_ETCD_PORT = 12379
DEFAULT_PATRONI_PORT = 8008
DEFAULT_VLLM_PORT = 8000
DEFAULT_MODEL_NAME = "qwen3.8-27b"

# 强制绕过系统/环境变量 HTTP 代理，防止内网 10.157.64.x 被本地代理拦截
NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class CheckResult:
    key: str
    layer: str
    name: str
    target: str
    ok: bool
    status: str  # OK / WAIT / WARN / SKIP / FAIL
    detail: str
    latency_ms: float | None = None
    first_ready_sec: float | None = None


@dataclass
class RunState:
    start_monotonic: float
    start_wall: str
    first_ready: dict[str, float] = field(default_factory=dict)
    layer_first_ready: dict[str, float] = field(default_factory=dict)
    last_smoke_result: CheckResult | None = None
    last_smoke_time: float = 0.0


def supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if platform.system() == "Windows":
        return bool(os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM"))
    return sys.stdout.isatty()


USE_COLOR = supports_color()


def colorize(text: str, code: str) -> str:
    if not USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def pad_cjk(text: str, width: int) -> str:
    pad = max(0, width - display_width(text))
    return text + (" " * pad)


def badge(status: str) -> str:
    mapping = {
        "OK": colorize("[  OK  ]", "32;1"),
        "WAIT": colorize("[ WAIT ]", "33;1"),
        "WARN": colorize("[ WARN ]", "33;1"),
        "SKIP": colorize("[ SKIP ]", "36"),
        "FAIL": colorize("[ FAIL ]", "31;1"),
    }
    return mapping.get(status, f"[{status:^6}]")


def icmp_ping(ip: str, timeout_sec: float = 1.0) -> tuple[bool, float | None, str]:
    """跨平台单包 ICMP ping。"""
    system = platform.system()
    if system == "Windows":
        cmd = ["ping", "-n", "1", "-w", str(max(100, int(timeout_sec * 1000))), ip]
    elif system == "Darwin":
        cmd = ["ping", "-c", "1", "-W", str(max(100, int(timeout_sec * 1000))), ip]
    else:
        cmd = ["ping", "-c", "1", "-W", str(max(1, int(round(timeout_sec)))), ip]

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_sec + 1.5,
            check=False,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if proc.returncode == 0:
            match = re.search(r"time[=<]\s*([0-9.]+)\s*ms", proc.stdout, re.IGNORECASE)
            rtt = float(match.group(1)) if match else elapsed_ms
            return True, rtt, f"RTT={rtt:.1f}ms"
        return False, None, "ICMP 无响应"
    except subprocess.TimeoutExpired:
        return False, None, "ICMP 超时"
    except FileNotFoundError:
        return False, None, "系统缺少 ping 命令"
    except Exception as exc:  # noqa: BLE001
        return False, None, f"ping 异常: {exc}"


def tcp_probe(ip: str, port: int, timeout_sec: float = 1.5) -> tuple[bool, float | None, str]:
    t0 = time.monotonic()
    try:
        with socket.create_connection((ip, port), timeout=timeout_sec):
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            return True, elapsed_ms, f"TCP:{port} 通 ({elapsed_ms:.0f}ms)"
    except OSError as exc:
        return False, None, f"TCP:{port} 未就绪 ({exc.strerror or type(exc).__name__})"


def http_get(url: str, timeout_sec: float = 2.5) -> tuple[int | None, str, float | None, str]:
    t0 = time.monotonic()
    req = urllib.request.Request(url, method="GET")
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout_sec) as resp:
            body = resp.read(65536).decode("utf-8", errors="replace")
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            return resp.status, body, elapsed_ms, ""
    except urllib.error.HTTPError as err:
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        body = err.read(4096).decode("utf-8", errors="replace")
        return err.code, body, elapsed_ms, f"HTTP {err.code}"
    except Exception as exc:  # noqa: BLE001
        return None, "", None, str(getattr(exc, "reason", exc))


def parse_vllm_metrics_brief(metrics_text: str) -> str:
    """从 vLLM /metrics 中提取核心运行摘要（兼容 DP 多引擎求和/均值）。"""
    running = 0.0
    waiting = 0.0
    kv_vals: list[float] = []
    for line in metrics_text.splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("vllm:num_requests_running"):
            try:
                running += float(line.rsplit(" ", 1)[-1])
            except ValueError:
                pass
        elif line.startswith("vllm:num_requests_waiting"):
            try:
                waiting += float(line.rsplit(" ", 1)[-1])
            except ValueError:
                pass
        elif line.startswith("vllm:kv_cache_usage_perc"):
            try:
                kv_vals.append(float(line.rsplit(" ", 1)[-1]))
            except ValueError:
                pass
    parts = [f"run={int(running)}", f"wait={int(waiting)}"]
    if kv_vals:
        avg_kv = sum(kv_vals) / len(kv_vals) * 100.0
        parts.append(f"dp={len(kv_vals)}")
        parts.append(f"kv={avg_kv:.1f}%")
    return " ".join(parts)


def check_switch(name: str, ip: str, timeout_sec: float) -> CheckResult:
    ok, rtt, detail = icmp_ping(ip, timeout_sec)
    return CheckResult(
        key=f"L1:{ip}",
        layer="L1 网络层",
        name=name,
        target=ip,
        ok=ok,
        status="OK" if ok else "WAIT",
        detail=detail,
        latency_ms=rtt,
    )


def check_host(name: str, ip: str, ssh_port: int, timeout_sec: float) -> CheckResult:
    ping_ok, rtt, ping_detail = icmp_ping(ip, timeout_sec)
    ssh_ok, ssh_ms, ssh_detail = tcp_probe(ip, ssh_port, timeout_sec)
    ok = ping_ok and ssh_ok
    if ok:
        detail = f"{ping_detail} | SSH:{ssh_port} OK"
    elif ping_ok and not ssh_ok:
        detail = f"{ping_detail} | {ssh_detail}（系统启动中）"
    elif not ping_ok and ssh_ok:
        # 兼容极少数禁 ICMP 但 SSH 已通的场景
        ok = True
        detail = f"ICMP 受限 | {ssh_detail}"
    else:
        detail = f"{ping_detail} | SSH:{ssh_port} 不通"
    return CheckResult(
        key=f"L2:{ip}",
        layer="L2 主机层",
        name=name,
        target=f"{ip}:{ssh_port}",
        ok=ok,
        status="OK" if ok else "WAIT",
        detail=detail,
        latency_ms=rtt if rtt is not None else ssh_ms,
    )


def check_gateway_branding(key: str, name: str, ip: str, port: int, timeout_sec: float) -> CheckResult:
    url = f"http://{ip}:{port}/api/system-settings/branding"
    code, _, elapsed_ms, err = http_get(url, timeout_sec)
    ok = code == 200
    detail = f"HTTP 200 ({elapsed_ms:.0f}ms)" if ok else (f"HTTP {code}" if code else f"未就绪 ({err})")
    return CheckResult(
        key=key,
        layer="L3 网关 HA 层",
        name=name,
        target=f"{ip}:{port}/branding",
        ok=ok,
        status="OK" if ok else "WAIT",
        detail=detail,
        latency_ms=elapsed_ms,
    )


def check_etcd_quorum(ips: list[str], port: int, timeout_sec: float) -> CheckResult:
    healthy_nodes: list[str] = []
    down_nodes: list[str] = []
    latencies: list[float] = []
    for ip in ips:
        url = f"http://{ip}:{port}/health"
        code, body, elapsed_ms, _ = http_get(url, timeout_sec)
        if code == 200 and '"true"' in body.replace(" ", ""):
            healthy_nodes.append(ip.rsplit(".", 1)[-1])
            if elapsed_ms is not None:
                latencies.append(elapsed_ms)
        else:
            down_nodes.append(ip.rsplit(".", 1)[-1])

    total = len(ips)
    healthy = len(healthy_nodes)
    quorum = total // 2 + 1
    if healthy == total:
        status = "OK"
        ok = True
        detail = f"{healthy}/{total} 节点健康 (.{', .'.join(healthy_nodes)})"
    elif healthy >= quorum:
        status = "WARN"
        ok = True  # 已满足仲裁法定人数，可提供写服务，但标记告警
        detail = f"{healthy}/{total} 满足仲裁，异常节点: .{', .'.join(down_nodes)}"
    else:
        status = "WAIT"
        ok = False
        detail = f"{healthy}/{total} 未达仲裁({quorum})，等待: .{', .'.join(down_nodes)}"
    avg_ms = sum(latencies) / len(latencies) if latencies else None
    return CheckResult(
        key="L3:etcd",
        layer="L3 网关 HA 层",
        name="3 节点 etcd 仲裁",
        target=f"*.{port}/health",
        ok=ok,
        status=status,
        detail=detail,
        latency_ms=avg_ms,
    )


def check_patroni_cluster(gw_ips: list[str], port: int, timeout_sec: float) -> CheckResult:
    """探测双机 Patroni REST API (:8008/cluster)，验证 1 leader + 1 streaming replica。"""
    cluster_data = None
    elapsed_ms = None
    last_err = "均不可达"
    for ip in gw_ips:
        url = f"http://{ip}:{port}/cluster"
        code, body, ms, err = http_get(url, timeout_sec)
        if code == 200 and body:
            try:
                cluster_data = json.loads(body)
                elapsed_ms = ms
                break
            except json.JSONDecodeError:
                last_err = "JSON 解析失败"
        else:
            last_err = f"HTTP {code}" if code else err

    if not cluster_data or "members" not in cluster_data:
        return CheckResult(
            key="L3:patroni",
            layer="L3 网关 HA 层",
            name="Patroni PG18 集群",
            target=f":{port}/cluster",
            ok=False,
            status="WAIT",
            detail=f"未就绪 ({last_err})",
        )

    members = cluster_data.get("members", [])
    leaders = [
        m for m in members
        if m.get("role") in ("leader", "primary") and m.get("state") in ("running", "streaming")
    ]
    replicas = [m for m in members if m.get("role") == "replica" and m.get("state") == "streaming"]
    lags = [m.get("lag", 0) for m in replicas if isinstance(m.get("lag"), (int, float))]

    if len(leaders) == 1 and len(replicas) >= 1:
        leader_host = leaders[0].get("host", "?")
        max_lag = max(lags) if lags else 0
        return CheckResult(
            key="L3:patroni",
            layer="L3 网关 HA 层",
            name="Patroni PG18 集群",
            target=f":{port}/cluster",
            ok=True,
            status="OK",
            detail=f"Leader={leader_host}, Replica={len(replicas)} streaming, max_lag={max_lag}",
            latency_ms=elapsed_ms,
        )
    if len(leaders) == 1:
        leader_host = leaders[0].get("host", "?")
        return CheckResult(
            key="L3:patroni",
            layer="L3 网关 HA 层",
            name="Patroni PG18 集群",
            target=f":{port}/cluster",
            ok=True,
            status="WARN",
            detail=f"单主 Leader={leader_host}，从库尚未 streaming (members={len(members)})",
            latency_ms=elapsed_ms,
        )
    return CheckResult(
        key="L3:patroni",
        layer="L3 网关 HA 层",
        name="Patroni PG18 集群",
        target=f":{port}/cluster",
        ok=False,
        status="WAIT",
        detail=f"选主中 (leaders={len(leaders)}, members={len(members)})",
        latency_ms=elapsed_ms,
    )


def check_vllm_node(name: str, ip: str, port: int, timeout_sec: float, fetch_metrics: bool) -> CheckResult:
    health_url = f"http://{ip}:{port}/health"
    code, _, elapsed_ms, err = http_get(health_url, timeout_sec)
    if code == 200:
        extra = ""
        if fetch_metrics:
            m_code, m_body, _, _ = http_get(f"http://{ip}:{port}/metrics", timeout_sec)
            if m_code == 200 and m_body:
                extra = " | " + parse_vllm_metrics_brief(m_body)
        return CheckResult(
            key=f"L4:{ip}",
            layer="L4 模型推理层",
            name=name,
            target=f"{ip}:{port}/health",
            ok=True,
            status="OK",
            detail=f"HTTP 200 ({elapsed_ms:.0f}ms){extra}",
            latency_ms=elapsed_ms,
        )
    detail = f"HTTP {code}（模型加载/warmup 中）" if code else f"启动/加载中 ({err})"
    return CheckResult(
        key=f"L4:{ip}",
        layer="L4 模型推理层",
        name=name,
        target=f"{ip}:{port}/health",
        ok=False,
        status="WAIT",
        detail=detail,
    )


def check_token_smoke(
    base_url: str,
    api_key: str,
    model_name: str,
    timeout_sec: float,
    label: str = "网关端到端出 Token",
    key: str = "L5:gateway-token",
) -> CheckResult:
    """发送极简推理请求，验证经网关真正吐出有效 Token。"""
    url = base_url.rstrip("/") + "/v1/chat/completions"
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": "请只回复OK两个字母"}],
        "temperature": 0,
        "max_tokens": 16,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    t0 = time.monotonic()
    short_target = base_url.replace("http://", "").replace("https://", "").rstrip("/") + "/v1/chat"
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout_sec) as resp:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            choices = data.get("choices") or []
            content = ""
            if choices:
                msg = choices[0].get("message") or {}
                content = (msg.get("content") or msg.get("reasoning_content") or "").strip()
            usage = data.get("usage") or {}
            comp_tokens = usage.get("completion_tokens", 0)
            if content or comp_tokens > 0:
                preview = content.replace("\n", " ")[:24]
                return CheckResult(
                    key=key,
                    layer="L5 端到端验证",
                    name=label,
                    target=short_target,
                    ok=True,
                    status="OK",
                    detail=f"出词成功 ({elapsed_ms:.0f}ms, tokens={comp_tokens}, 回复={preview!r})",
                    latency_ms=elapsed_ms,
                )
            return CheckResult(
                key=key,
                layer="L5 端到端验证",
                name=label,
                target=short_target,
                ok=False,
                status="FAIL",
                detail=f"HTTP 200 但返回内容为空 ({elapsed_ms:.0f}ms)",
                latency_ms=elapsed_ms,
            )
    except urllib.error.HTTPError as err:
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        body = err.read(300).decode("utf-8", errors="replace").replace("\n", " ")
        return CheckResult(
            key=key,
            layer="L5 端到端验证",
            name=label,
            target=short_target,
            ok=False,
            status="FAIL" if err.code in (401, 403, 404) else "WAIT",
            detail=f"HTTP {err.code} ({elapsed_ms:.0f}ms): {body[:80]}",
            latency_ms=elapsed_ms,
        )
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            key=key,
            layer="L5 端到端验证",
            name=label,
            target=short_target,
            ok=False,
            status="WAIT",
            detail=f"调用未就绪: {getattr(exc, 'reason', exc)}",
        )


def run_probe_round(args: argparse.Namespace, state: RunState) -> list[CheckResult]:
    """并发执行 L1~L4 探测，并在前置条件满足后执行 L5 出 Token 验证。"""
    tasks = []
    ordered_keys: list[str] = []

    with ThreadPoolExecutor(max_workers=16) as pool:
        # L1 交换机
        for name, ip in DEFAULT_SWITCHES:
            ordered_keys.append(f"L1:{ip}")
            tasks.append(pool.submit(check_switch, name, ip, args.ping_timeout))

        # L2 主机（网关 + T4）
        all_hosts = [(n, ip) for n, ip, _ in DEFAULT_GATEWAY_NODES] + list(DEFAULT_T4_NODES)
        for name, ip in all_hosts:
            ordered_keys.append(f"L2:{ip}")
            tasks.append(pool.submit(check_host, name, ip, args.ssh_port, args.ping_timeout))

        # L3 网关 HA
        ordered_keys.append("L3:vip")
        tasks.append(
            pool.submit(
                check_gateway_branding,
                "L3:vip",
                "网关浮动 VIP 入口",
                args.vip,
                args.vip_port,
                args.http_timeout,
            )
        )
        gw_data_ips = [ip for _, ip, role in DEFAULT_GATEWAY_NODES if role == "gateway"]
        if not args.basic:
            for name, ip, role in DEFAULT_GATEWAY_NODES:
                if role == "gateway":
                    k = f"L3:web:{ip}"
                    ordered_keys.append(k)
                    tasks.append(pool.submit(check_gateway_branding, k, f"{name} Web+API", ip, args.gw_web_port, args.http_timeout))

            ordered_keys.append("L3:etcd")
            tasks.append(
                pool.submit(
                    check_etcd_quorum,
                    [ip for _, ip, _ in DEFAULT_GATEWAY_NODES],
                    args.etcd_port,
                    args.http_timeout,
                )
            )
            ordered_keys.append("L3:patroni")
            tasks.append(pool.submit(check_patroni_cluster, gw_data_ips, args.patroni_port, args.http_timeout))

        # L4 双 T4 vLLM
        for name, ip in DEFAULT_T4_NODES:
            ordered_keys.append(f"L4:{ip}")
            tasks.append(pool.submit(check_vllm_node, name, ip, args.vllm_port, args.http_timeout, not args.no_metrics))

        result_map: dict[str, CheckResult] = {}
        for fut in as_completed(tasks):
            res = fut.result()
            result_map[res.key] = res

    results = [result_map[k] for k in ordered_keys if k in result_map]

    # L5 端到端出 Token 冒烟验证
    vip_ready = result_map.get("L3:vip") and result_map["L3:vip"].ok
    t4_ready_count = sum(1 for _, ip in DEFAULT_T4_NODES if result_map.get(f"L4:{ip}") and result_map[f"L4:{ip}"].ok)

    smoke_target = f"{args.vip}:{args.vip_port}/v1/chat"
    if args.skip_smoke:
        results.append(
            CheckResult(
                key="L5:gateway-token",
                layer="L5 端到端验证",
                name="网关端到端出 Token",
                target=smoke_target,
                ok=True,
                status="SKIP",
                detail="已通过 --skip-smoke 跳过",
            )
        )
    elif not args.gateway_key:
        results.append(
            CheckResult(
                key="L5:gateway-token",
                layer="L5 端到端验证",
                name="网关端到端出 Token",
                target=smoke_target,
                ok=True,
                status="SKIP",
                detail="未传 --gateway-key / GATEWAY_API_KEY（传参后可自动验证出 Token）",
            )
        )
    elif not (vip_ready and t4_ready_count > 0):
        results.append(
            CheckResult(
                key="L5:gateway-token",
                layer="L5 端到端验证",
                name="网关端到端出 Token",
                target=smoke_target,
                ok=False,
                status="WAIT",
                detail="等待 L3 VIP 与 L4 T4 /health 就绪后自动发起",
            )
        )
    else:
        now_m = time.monotonic()
        if (
            args.no_exit_on_ready
            and state.last_smoke_result is not None
            and state.last_smoke_result.ok
            and (now_m - state.last_smoke_time) < 60.0
        ):
            results.append(state.last_smoke_result)
        else:
            smoke_res = check_token_smoke(
                base_url=f"http://{args.vip}:{args.vip_port}",
                api_key=args.gateway_key,
                model_name=args.model,
                timeout_sec=args.smoke_timeout,
            )
            state.last_smoke_result = smoke_res
            state.last_smoke_time = now_m
            results.append(smoke_res)

    # 记录各项及各层首次就绪时间（跳过全 SKIP 的层级）
    elapsed_now = round(time.monotonic() - state.start_monotonic, 1)
    layer_ok_map: dict[str, bool] = {}
    layer_has_active: dict[str, bool] = {}
    for r in results:
        if r.status != "SKIP":
            layer_has_active[r.layer] = True
        if r.ok and r.status != "SKIP":
            if r.key not in state.first_ready:
                state.first_ready[r.key] = elapsed_now
            r.first_ready_sec = state.first_ready[r.key]
        layer_ok_map[r.layer] = layer_ok_map.get(r.layer, True) and r.ok

    for layer_name, all_ok in layer_ok_map.items():
        if all_ok and layer_has_active.get(layer_name) and layer_name not in state.layer_first_ready:
            state.layer_first_ready[layer_name] = elapsed_now

    return results


def render_dashboard(results: list[CheckResult], state: RunState, round_no: int, clear: bool) -> None:
    if clear and sys.stdout.isatty():
        sys.stdout.write("\033[2J\033[H")

    elapsed = time.monotonic() - state.start_monotonic
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ready_count = sum(1 for r in results if r.ok)
    total_count = len(results)

    print("=" * 94)
    print(
        f" 电力系统联调 · 全链路五层启动就绪巡检  |  第 {round_no} 轮  |  "
        f"当前时间: {now_str}  |  已计时: T+{elapsed:5.1f}s"
    )
    print(f" 就绪进度: {ready_count}/{total_count}  (按 Ctrl+C 随时退出)")
    print("=" * 94)

    current_layer = None
    for r in results:
        if r.layer != current_layer:
            current_layer = r.layer
            layer_t = state.layer_first_ready.get(current_layer)
            t_str = f"  [整层首次就绪: T+{layer_t:.1f}s]" if layer_t is not None else ""
            header = f"── {current_layer}{t_str} "
            print("\n" + header + "─" * max(4, 94 - display_width(header)))
        first_str = f"T+{r.first_ready_sec:5.1f}s" if r.first_ready_sec is not None else "   -   "
        print(f"  {badge(r.status)} {pad_cjk(r.name, 20)} {r.target:<28} {first_str:<9} {r.detail}")

    print("\n" + "-" * 94)
    sys.stdout.flush()


def export_report(path: Path, results: list[CheckResult], state: RunState, all_ready: bool) -> None:
    payload = {
        "started_at": state.start_wall,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "total_elapsed_sec": round(time.monotonic() - state.start_monotonic, 2),
        "all_ready": all_ready,
        "layer_first_ready_sec": state.layer_first_ready,
        "checks": [
            {
                "key": r.key,
                "layer": r.layer,
                "name": r.name,
                "target": r.target,
                "ok": r.ok,
                "status": r.status,
                "detail": r.detail,
                "latency_ms": round(r.latency_ms, 2) if r.latency_ms is not None else None,
                "first_ready_sec": r.first_ready_sec,
            }
            for r in results
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="电力系统联调全链路五层启动就绪自动巡检脚本（替代手工逐台 ping）"
    )
    p.add_argument("--once", action="store_true", help="仅执行一轮探测并输出结果后退出")
    p.add_argument("--interval", type=float, default=3.0, help="轮询间隔秒数（默认 3s）")
    p.add_argument("--timeout", type=float, default=900.0, help="最大等待总超时秒数（默认 900s = 15 分钟）")
    p.add_argument("--no-exit-on-ready", action="store_true", help="全部就绪后不退出，继续持续监控")
    p.add_argument("--no-clear", action="store_true", help="轮询刷新时不清空终端屏幕")
    p.add_argument("--ping-timeout", type=float, default=1.0, help="单次 ICMP/SSH 探测超时（默认 1.0s）")
    p.add_argument("--http-timeout", type=float, default=2.5, help="HTTP 探活超时（默认 2.5s）")
    p.add_argument("--smoke-timeout", type=float, default=45.0, help="L5 网关出 Token 冒烟请求超时（默认 45s）")
    p.add_argument("--ssh-port", type=int, default=22, help="主机 SSH 端口（默认 22）")
    p.add_argument("--vip", default=DEFAULT_VIP, help=f"网关浮动 VIP（默认 {DEFAULT_VIP}）")
    p.add_argument("--vip-port", type=int, default=DEFAULT_VIP_PORT, help=f"网关 VIP 端口（默认 {DEFAULT_VIP_PORT}）")
    p.add_argument("--gw-web-port", type=int, default=DEFAULT_GW_WEB_PORT, help=f"网关节点 Web 端口（默认 {DEFAULT_GW_WEB_PORT}）")
    p.add_argument("--etcd-port", type=int, default=DEFAULT_ETCD_PORT, help=f"ParaGateway etcd 端口（默认 {DEFAULT_ETCD_PORT}）")
    p.add_argument("--patroni-port", type=int, default=DEFAULT_PATRONI_PORT, help=f"Patroni API 端口（默认 {DEFAULT_PATRONI_PORT}）")
    p.add_argument("--vllm-port", type=int, default=DEFAULT_VLLM_PORT, help=f"T4 vLLM 端口（默认 {DEFAULT_VLLM_PORT}）")
    p.add_argument("--model", default=os.environ.get("SERVED_MODEL", DEFAULT_MODEL_NAME), help=f"冒烟测试模型名（默认 {DEFAULT_MODEL_NAME}）")
    p.add_argument("--gateway-key", default=os.environ.get("GATEWAY_API_KEY", ""), help="网关 API Key（提供后自动执行 L5 出 Token 验证）")
    p.add_argument("--skip-smoke", action="store_true", help="强制跳过 L5 端到端出 Token 冒烟验证")
    p.add_argument("--basic", action="store_true", help="精简模式：跳过网关内部节点 Web/etcd/Patroni 端口探活（适用于跨 ACL 网段）")
    p.add_argument("--no-metrics", action="store_true", help="跳过 T4 /metrics 指标摘要读取")
    p.add_argument("--report-json", default="", help="退出时导出恢复时间线与巡检结果到 JSON 文件")
    return p


def main() -> int:
    args = build_parser().parse_args()
    state = RunState(
        start_monotonic=time.monotonic(),
        start_wall=datetime.now().isoformat(timespec="seconds"),
    )

    round_no = 0
    results: list[CheckResult] = []
    all_ready = False

    try:
        while True:
            round_no += 1
            results = run_probe_round(args, state)
            all_ready = all(r.ok for r in results)
            render_dashboard(results, state, round_no, clear=(not args.once and not args.no_clear))

            if all_ready:
                total_sec = time.monotonic() - state.start_monotonic
                msg = f"全部检查项已就绪！总等待耗时: {total_sec:.1f}s"
                print(colorize(f"  >>> {msg} <<<", "32;1"))
                if state.layer_first_ready:
                    timeline = " -> ".join(f"{k}(T+{v:.1f}s)" for k, v in state.layer_first_ready.items())
                    print(f"  恢复时间线: {timeline}")
                if args.once or not args.no_exit_on_ready:
                    break

            if args.once:
                not_ready = [f"{r.name}({r.target})" for r in results if not r.ok]
                print(colorize(f"  未就绪项 ({len(not_ready)}): {', '.join(not_ready)}", "33;1"))
                break

            if (time.monotonic() - state.start_monotonic) >= args.timeout:
                print(colorize(f"  已达最大等待超时 {args.timeout:.0f}s，仍有未就绪项，退出。", "31;1"))
                break

            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，已停止巡检。")

    if args.report_json:
        out_path = Path(args.report_json)
        export_report(out_path, results, state, all_ready)
        print(f"已导出巡检与恢复时间线报告: {out_path}")

    return 0 if all_ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
