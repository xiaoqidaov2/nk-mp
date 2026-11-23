"""Independent scheduler monitor: heartbeats, overdue checks, ops report.

Runs as its own process next to api/worker/scheduler. Every tick it writes its
own heartbeat, rebuilds the health report and logs warnings when no scheduler
is live or a task is overdue past the grace window. It never dispatches or
executes anything: purely read-only observation plus its own heartbeat.
"""

from __future__ import annotations

import logging
import signal
import time

from app.config import get_settings
from app.db import SessionLocal
from app.services import monitor
from app.services.heartbeat import heartbeat as write_heartbeat
from app.services.process_identity import process_id
from app.services.retention import budget_state, observation_stats, prune_idle_slice, sweep_oldest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("nike_mp.monitor")

_running = True
#: 碎片告警的最小间隔（秒）：形态不会每小时变一次，别刷日志。
_FRAGMENT_WARN_INTERVAL = 3600
_last_fragment_warn = 0.0


def _stop(*_args: object) -> None:
    global _running
    _running = False


def main() -> None:
    settings = get_settings()
    instance_id = process_id()
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    logger.info("monitor %s started", instance_id)
    while _running:
        session = SessionLocal()
        try:
            write_heartbeat(
                session,
                service="monitor",
                instance_id=instance_id,
                detail={"interval_seconds": settings.monitor_interval_seconds},
            )
            report = monitor.build_report(session, settings)
            pruned = monitor.prune_stale_heartbeats(session, settings)
            if pruned:
                logger.info("pruned %s stale heartbeat row(s)", pruned)
            # 观测历史按 key 分片滚动清理：worker 只在空闲时跑，作业满载就永远轮不到
            # （2026-10-21 生产事故：62M 行 / 23GB，磁盘打满）。monitor 是单实例，
            # 每拍推进两片，保证清理速度不依赖 worker 空闲。
            for _ in range(2):
                removed = prune_idle_slice(keep=settings.observation_history_limit)
                if removed:
                    logger.info("pruned %s observation row(s)", removed)
            # 硬上限兜底：per-key 清理在积压时可能整片超时、游标永不前进（两次磁盘写满
            # 都是这个原因）。这里按**行数**兜底——以文件字节触发会永远为真（DELETE
            # 不缩小文件），只会白删数据；文件大但行数达标 = 碎片，告警并等压缩。
            global _last_fragment_warn
            size_bytes, rows = observation_stats(session)
            state = budget_state(size_bytes=size_bytes, rows=rows, settings=settings)
            if state == "prune_rows":
                for _ in range(3):
                    if not sweep_oldest(rows=settings.observation_sweep_rows):
                        break
                    size_bytes, rows = observation_stats(session)
                    if rows <= settings.observation_max_rows:
                        break
            elif state == "fragmented":
                moment = time.monotonic()
                if moment - _last_fragment_warn >= _FRAGMENT_WARN_INTERVAL:
                    _last_fragment_warn = moment
                    logger.warning(
                        "observation file is %.1fGB (limit %.1fGB) but rows=%s are within "
                        "budget: fragmentation, run prune-observations --compact to reclaim",
                        size_bytes / 1024**3,
                        settings.observation_max_bytes / 1024**3,
                        rows,
                    )
            stale = [item["instance_id"] for item in report["scheduler"] if not item["alive"]]
            if not report["scheduler"]:
                logger.warning("scheduler health: no scheduler instance has ever reported")
            elif stale:
                logger.warning("scheduler health: stale scheduler instance(s): %s", ", ".join(stale))
            if report["disk"]["warning"]:
                logger.warning(
                    "host disk is %.0f%% full (%.1fG free); prune images/logs before "
                    "Postgres runs out of space",
                    report["disk"]["used_percent"],
                    report["disk"]["free_gb"],
                )
                queued = monitor.notify_disk_warning(session, settings)
                if queued:
                    logger.warning("queued %s disk warning notice(s)", queued)
            if report["overdue_tasks"]:
                logger.warning(
                    "scheduler health: %s overdue task(s), oldest %ss",
                    len(report["overdue_tasks"]),
                    report["overdue_tasks"][0]["overdue_seconds"],
                )
        except Exception:  # noqa: BLE001 - keep the monitor alive
            session.rollback()
            logger.exception("monitor tick failed")
        finally:
            session.close()
        time.sleep(settings.monitor_interval_seconds)
    logger.info("monitor stopped")


if __name__ == "__main__":
    main()
