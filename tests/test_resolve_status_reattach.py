from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import resolve_timeline_sop_batch_worker as worker


def project(name='saved', status='Rendering', active=True, job='job-1'):
    return SimpleNamespace(
        GetName=lambda: name,
        GetRenderJobs=lambda: [{'JobId': job}],
        GetRenderJobStatus=lambda _: {'JobStatus': status},
        IsRenderingInProgress=lambda: active,
    )


def connection(current):
    manager = SimpleNamespace(GetCurrentProject=lambda: current)
    return SimpleNamespace(scriptapp=lambda _: SimpleNamespace(GetProjectManager=lambda: manager))


def test_reattaches_same_job_without_starting_or_modifying(monkeypatch):
    monkeypatch.setattr(worker.time, 'sleep', lambda _: None)
    stale = SimpleNamespace(GetRenderJobStatus=Mock(side_effect=ConnectionError('closed')))
    fresh = project()
    result, status, reattached = worker._read_observed_render_status(
        stale, 'job-1', dvr=connection(fresh), project_name='saved'
    )
    assert result is fresh and reattached and status['JobStatus'] == 'Rendering'


@pytest.mark.parametrize('fresh', [project(name='other'), project(job='other'), project(active=False)])
def test_does_not_attach_wrong_or_stale_job(monkeypatch, fresh):
    monkeypatch.setattr(worker.time, 'sleep', lambda _: None)
    stale = SimpleNamespace(GetRenderJobStatus=Mock(side_effect=ConnectionError('closed')))
    with pytest.raises(RuntimeError, match='could not be reattached'):
        worker._read_observed_render_status(stale, 'job-1', dvr=connection(fresh), project_name='saved')


def test_complete_status_does_not_require_active_render():
    complete = project(status='Render Complete', active=False)
    result, status, reattached = worker._read_observed_render_status(
        complete, 'job-1', dvr=connection(complete), project_name='saved'
    )
    assert result is complete and status['JobStatus'] == 'Render Complete' and not reattached
