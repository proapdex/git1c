"""Метрики в формате OpenMetrics. Строятся из состояния в базе данных при каждом запросе.

Метрики хранилищ (версии, отставание, время последнего успеха) добавляются на этапах 4–5.
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry
from prometheus_client.core import GaugeMetricFamily, InfoMetricFamily
from prometheus_client.openmetrics.exposition import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import Engine, func, or_, select

from . import __version__
from .db.models import Base1c, Job, LicenseSource, Repository, RepositoryVersion, Worker

CONTENT_TYPE = CONTENT_TYPE_LATEST
JOB_STATES = ("queued", "running", "done", "failed", "cancelled")


class _DatabaseCollector:
    def __init__(self, engine: Engine):
        self.engine = engine

    def collect(self):
        yield InfoMetricFamily("git1c_build", "Версия git1c", value={"version": __version__})
        with self.engine.connect() as conn:
            workers = conn.execute(select(Worker.id, Worker.state, Worker.heartbeat_at)).all()
            jobs = conn.execute(select(Job.kind, Job.state, func.count()).group_by(Job.kind, Job.state)).all()
            sources = conn.execute(
                select(LicenseSource.id, LicenseSource.name, LicenseSource.max_concurrent)
            ).all()
            busy = dict(
                conn.execute(
                    select(Job.license_source_id, func.count())
                    .where(Job.license_slot.is_not(None))
                    .group_by(Job.license_source_id)
                ).all()
            )

        hb = GaugeMetricFamily(
            "git1c_worker_heartbeat_timestamp_seconds",
            "Время последнего heartbeat worker",
            labels=["worker", "state"],
        )
        for w in workers:
            hb.add_metric([w.id, w.state], w.heartbeat_at.timestamp())
        yield hb

        counts: dict[tuple[str, str], int] = {(kind, state): n for kind, state, n in jobs}
        kinds = sorted({kind for kind, _ in counts})
        g = GaugeMetricFamily("git1c_jobs", "Задания очереди по виду и состоянию", labels=["kind", "state"])
        for kind in kinds:
            for state in JOB_STATES:
                g.add_metric([kind, state], counts.get((kind, state), 0))
        yield g

        cap = GaugeMetricFamily(
            "git1c_license_slots", "Число одновременных запусков источника лицензий", labels=["source"]
        )
        used = GaugeMetricFamily(
            "git1c_license_slots_used", "Занятые слоты источника лицензий", labels=["source"]
        )
        for src in sources:
            cap.add_metric([src.name], src.max_concurrent)
            used.add_metric([src.name], busy.get(src.id, 0))
        yield cap
        yield used

        yield from self._repositories()

    def _repositories(self):
        v, j = RepositoryVersion, Job
        with self.engine.connect() as conn:
            repos = conn.execute(
                select(Repository.id, Repository.name, Base1c.name.label("base"), Repository.active).join(
                    Base1c, Base1c.id == Repository.base_id
                )
            ).all()
            versions = {
                row.repository_id: row
                for row in conn.execute(
                    select(
                        v.repository_id,
                        func.max(v.number).label("discovered"),
                        func.max(v.number)
                        .filter(or_(v.commit_sha.is_not(None), v.pushed_at.is_not(None)))
                        .label("committed"),
                        func.max(v.number).filter(v.pushed_at.is_not(None)).label("pushed"),
                    ).group_by(v.repository_id)
                )
            }
            success = dict(
                conn.execute(
                    select(j.repository_id, func.max(j.finished_at))
                    .where(j.kind == "sync", j.state == "done", j.repository_id.is_not(None))
                    .group_by(j.repository_id)
                ).all()
            )
        labels = ["base", "repository"]
        ver = GaugeMetricFamily(
            "git1c_repository_version",
            "Номер версии хранилища: обнаруженной, закоммиченной, опубликованной",
            labels=[*labels, "state"],
        )
        lag = GaugeMetricFamily(
            "git1c_repository_lag_versions", "Число обнаруженных, но не опубликованных версий", labels=labels
        )
        ok = GaugeMetricFamily(
            "git1c_repository_last_success_timestamp_seconds",
            "Время последнего успешного опроса хранилища",
            labels=labels,
        )
        active = GaugeMetricFamily("git1c_repository_active", "Хранилище включено", labels=labels)
        for r in repos:
            key = [r.base, r.name]
            row = versions.get(r.id)
            numbers = {
                "discovered": row.discovered if row else None,
                "committed": row.committed if row else None,
                "pushed": row.pushed if row else None,
            }
            for state, number in numbers.items():
                ver.add_metric([*key, state], number or 0)
            lag.add_metric(key, (numbers["discovered"] or 0) - (numbers["pushed"] or 0))
            if r.id in success:
                ok.add_metric(key, success[r.id].timestamp())
            active.add_metric(key, 1 if r.active else 0)
        yield from (ver, lag, ok, active)


def render(engine: Engine) -> bytes:
    registry = CollectorRegistry(auto_describe=False)
    registry.register(_DatabaseCollector(engine))
    return generate_latest(registry)
