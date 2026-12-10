"""Server-side half of the phone microphone diagnostics report.

The phone measures what it captures and sends; this module measures what the
server actually receives and how hard it works, so one report shows where the
signal is lost (phone, network or server).
"""

import logging
import os
import platform
import socket
import sys
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any

import psutil

from pikaraoke import VERSION
from pikaraoke.lib.get_platform import get_data_directory

LOG_RING_SIZE = 400
MAX_REPORT_CHARS = 600_000

_started_at = time.time()
_lock = threading.Lock()
_frames: dict[str, dict[str, Any]] = {}
_handler_ms: deque[float] = deque(maxlen=500)
_log_ring: deque[str] = deque(maxlen=LOG_RING_SIZE)
_cpu_samples: deque[tuple[float, float, float]] = deque(maxlen=120)


class _RingLogHandler(logging.Handler):
    """Keeps the latest log lines so the report shows server errors and spam."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stamp = datetime.fromtimestamp(record.created).strftime("%H:%M:%S.%f")[:-3]
            _log_ring.append(f"{stamp} {record.levelname} {record.name}: {record.getMessage()}")
        except Exception:  # pylint: disable=broad-except
            self.handleError(record)


def install_log_ring() -> None:
    """Attach the ring handler to the root logger once."""
    root = logging.getLogger()
    if not any(isinstance(h, _RingLogHandler) for h in root.handlers):
        handler = _RingLogHandler(level=logging.INFO)
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)


def record_frame(sid: str, data: dict, handler_seconds: float) -> None:
    """Count a pitch frame received from a phone and how long handling it took."""
    now = time.time()
    with _lock:
        entry = _frames.setdefault(
            sid,
            {"count": 0, "first": now, "last": now, "max_rms": 0.0, "silent": 0, "pitched": 0},
        )
        entry["count"] += 1
        entry["last"] = now
        rms = float(data.get("rms") or 0.0)
        entry["last_rms"] = rms
        entry["max_rms"] = max(entry["max_rms"], rms)
        entry["last_pitch_hz"] = data.get("pitch_hz")
        entry["singer"] = data.get("singer_name")
        if rms < 0.002:
            entry["silent"] += 1
        if float(data.get("pitch_hz") or 0.0) > 0:
            entry["pitched"] += 1
        _handler_ms.append(handler_seconds * 1000.0)


def forget_sid(sid: str) -> None:
    """Drop counters of a phone that disconnected."""
    with _lock:
        _frames.pop(sid, None)


def _sample_cpu() -> dict[str, float]:
    proc = psutil.Process()
    proc_cpu = proc.cpu_percent(interval=None)
    sys_cpu = psutil.cpu_percent(interval=None)
    _cpu_samples.append((time.time(), proc_cpu, sys_cpu))
    return {"process_cpu_percent": proc_cpu, "system_cpu_percent": sys_cpu}


def ping_reply(sid: str, client_sent_ms: float | None) -> dict[str, Any]:
    """Cheap live numbers returned on every diagnostic ping (acts as the RTT probe)."""
    with _lock:
        mine = dict(_frames.get(sid, {}))
        handler = list(_handler_ms)
    return {
        "server_time": time.time(),
        "client_sent_ms": client_sent_ms,
        "frames_from_you": mine.get("count", 0),
        "last_rms_from_you": mine.get("last_rms"),
        "max_rms_from_you": mine.get("max_rms"),
        "handler_ms_avg": round(sum(handler) / len(handler), 3) if handler else None,
        "handler_ms_max": round(max(handler), 3) if handler else None,
        **_sample_cpu(),
    }


def _connections_summary(ports: tuple[int, ...]) -> list[str]:
    lines = []
    try:
        conns = psutil.net_connections(kind="tcp")
    except (psutil.AccessDenied, OSError) as exc:
        return [f"nao foi possivel listar conexoes: {exc}"]
    for port in ports:
        listening = [c for c in conns if c.laddr and c.laddr.port == port and c.status == "LISTEN"]
        established = [
            c for c in conns if c.laddr and c.laddr.port == port and c.status == "ESTABLISHED"
        ]
        remotes = sorted({c.raddr.ip for c in established if c.raddr})
        lines.append(
            f"porta {port}: escutando={bool(listening)} conexoes={len(established)} "
            f"remotos={remotes}"
        )
    return lines


def _interfaces() -> list[str]:
    lines = []
    stats = psutil.net_if_stats()
    for name, addrs in psutil.net_if_addrs().items():
        ipv4 = [a.address for a in addrs if a.family == socket.AF_INET]
        st = stats.get(name)
        lines.append(f"{name}: ipv4={ipv4} ativa={getattr(st, 'isup', '?')}")
    return lines


def _children() -> list[str]:
    lines = []
    for child in psutil.Process().children(recursive=True):
        try:
            name = child.name()
            if name.lower().startswith(("ffmpeg", "ffprobe", "yt-dlp", "deno")):
                lines.append(f"{child.pid} {name} cpu={child.cpu_percent(interval=None)}%")
        except psutil.Error:
            continue
    return lines or ["nenhum ffmpeg/yt-dlp ativo"]


def _top_processes(limit: int = 8) -> list[str]:
    """Busiest processes over a short window (the first cpu_percent read is always 0)."""
    procs = [p for p in psutil.process_iter(["pid", "name"]) if p.info["pid"] != 0]
    for proc in procs:
        try:
            proc.cpu_percent(interval=None)
        except psutil.Error:
            continue
    time.sleep(0.4)
    rows = []
    for proc in procs:
        try:
            rows.append((proc.cpu_percent(interval=None), proc.info["pid"], proc.info["name"]))
        except psutil.Error:
            continue
    rows.sort(reverse=True)
    return [f"{pid} {name} cpu={cpu:.1f}%" for cpu, pid, name in rows[:limit]]


def _section(title: str, lines: list[str]) -> str:
    return f"\n===== {title} =====\n" + "\n".join(lines) + "\n"


def build_server_report(karaoke: Any, socketio_server: Any) -> str:
    """Everything the server can say about itself and the phones feeding it."""
    proc = psutil.Process()
    mem = psutil.virtual_memory()
    sample = _sample_cpu()
    with _lock:
        frames = {sid: dict(v) for sid, v in _frames.items()}
        handler = list(_handler_ms)
    now = time.time()

    info = [
        f"versao palco livre: {VERSION}",
        f"python: {sys.version.split()[0]} ({platform.python_implementation()})",
        f"sistema: {platform.platform()} | maquina: {platform.node()}",
        f"url publicada: {getattr(karaoke, 'url', '?')}",
        f"ffmpeg: {getattr(karaoke, 'ffmpeg_version', '?')}",
        f"ligado ha: {now - _started_at:.0f} s | pid {proc.pid}",
        f"threads: {proc.num_threads()} | memoria do processo: "
        f"{proc.memory_info().rss / 1_048_576:.0f} MB",
        f"cpu agora: processo={sample['process_cpu_percent']}% "
        f"sistema={sample['system_cpu_percent']}% nucleos={psutil.cpu_count()}",
        f"memoria do sistema: {mem.percent}% usada de {mem.total / 1_073_741_824:.1f} GB",
    ]
    try:
        info.append(f"async_mode do socketio: {socketio_server.async_mode}")
        info.append(f"clientes socket conectados: {len(socketio_server.eio.sockets)}")
    except AttributeError as exc:
        info.append(f"socketio indisponivel: {exc}")

    frame_lines = []
    for sid, f in frames.items():
        span = max(f["last"] - f["first"], 0.001)
        frame_lines.append(
            f"sid={sid[:8]} cantor={f.get('singer')!r} quadros={f['count']} "
            f"taxa={f['count'] / span:.1f}/s ultimo_ha={now - f['last']:.1f}s "
            f"rms_max={f['max_rms']:.4f} rms_ultimo={f.get('last_rms', 0):.4f} "
            f"quadros_silenciosos={f['silent']} com_tom={f['pitched']}"
        )
    if not frame_lines:
        frame_lines = ["NENHUM quadro de microfone recebido de nenhum celular"]
    if handler:
        frame_lines.append(
            f"tempo do servidor por quadro: medio={sum(handler) / len(handler):.2f} ms "
            f"max={max(handler):.2f} ms (amostras={len(handler)})"
        )

    cpu_series = [
        f"{datetime.fromtimestamp(t).strftime('%H:%M:%S')} processo={p}% sistema={s}%"
        for t, p, s in list(_cpu_samples)[-40:]
    ]

    report = (
        _section("SERVIDOR", info)
        + _section("QUADROS DE MICROFONE RECEBIDOS", frame_lines)
        + _section("CONEXOES", _connections_summary((5555, 5443)))
        + _section("INTERFACES DE REDE", _interfaces())
        + _section("PROCESSOS FILHOS (ffmpeg, yt-dlp)", _children())
        + _section("PROCESSOS MAIS PESADOS DO COMPUTADOR", _top_processes())
        + _section("CPU AO LONGO DO TEMPO (servidor)", cpu_series or ["sem amostras"])
        + _section("LOG DO SERVIDOR (ultimas linhas)", list(_log_ring) or ["vazio"])
    )
    return report[:MAX_REPORT_CHARS]


def save_report(text: str) -> str:
    """Write the combined report where the user can find it and return its path."""
    folder = os.path.join(get_data_directory(), "diagnosticos")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"microfone_{datetime.now():%Y%m%d_%H%M%S}.txt")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text[:MAX_REPORT_CHARS])
    return path
