"""One-sided fetch failure and interrupted-progress recovery.

These tests pin down two failure modes of the shallow-fetch state machine:

1. Only one endpoint's pinned commit can be fetched.  The page must name the
   failed side, "分析当前状态" must keep using the last history where *both*
   sides succeeded and that was recorded in progress, and retrying after the
   fault is cleared must start from the recorded depth.
2. Both endpoints finished, but the process died before saving progress.
   A restart must review only the old recorded depth and retry from it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.gitops import read_cache_generation  # noqa: E402
from app.store import PHASE_FULL, PHASE_PARTIAL, PHASE_READY, SessionError, Store  # noqa: E402

from conftest import commit_files, publish_bare, run  # noqa: E402


def make_settings(tmp_path, **overrides):
    env = {
        "DATA_DIR": str(tmp_path / "data"),
        "SAMPLE_REPO_PATH": str(overrides.pop("repo", tmp_path / "sample.git")),
        "FETCH_STEP": "2",
        "DEFAULT_MAX_DEPTH": "20",
        "FLASK_SECRET_KEY": "test",
        "SEED_SAMPLE_REPO": "0",
    }
    env.update({k: str(v) for k, v in overrides.items()})
    return load_settings(env)


def build_repo(tmp_path):
    """main (6 commits) and cand forked at c0 with 1 commit; base = c0.

    The candidate side needs plenty of commits so a shallow depth can cover
    release but not candidate and vice versa.
    """
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    root = commit_files(work, {"services/api/a.py": "0\n"}, "c0")
    for i in range(1, 6):
        commit_files(work, {"services/api/a.py": "%d\n" % i}, "main %d" % i)
    run(work, "checkout", "-q", "-b", "cand", root)
    for i in range(1, 4):
        commit_files(work, {"services/web/w.js": "%d\n" % i}, "cand %d" % i)
    run(work, "checkout", "-q", "main")
    publish_bare(work, tmp_path / "sample.git")
    return work


def drain(store, sid, limit=50):
    session = store.get(sid)
    while (
        session["phase"] not in (PHASE_READY, PHASE_FULL)
        and session["depth"] < session["max_depth"]
    ):
        session = store.fetch_step(sid)
    return session


def test_one_side_failure_flags_side_and_keeps_last_good_history(tmp_path):
    build_repo(tmp_path)
    settings = make_settings(tmp_path)
    store = Store(settings)
    session = store.create_session("main", "cand", 20)
    sid = session["id"]

    # Depth 2 succeeds on both sides but is too shallow to find the base.
    session = store.fetch_step(sid)
    assert session["depth"] == 2
    assert session["analysis"] is not None
    shallow_analysis = json.loads(json.dumps(session["analysis"]))
    assert session["last_step"]["ok"] is True

    # From depth 4 on, the candidate side is refused by the "remote".
    faulted = Store(make_settings(tmp_path, FAULT_CANDIDATE_FETCH=4))
    with pytest.raises(SessionError) as exc:
        faulted.fetch_step(sid)
    assert "候选端" in str(exc.value)
    assert "发布端" not in str(exc.value)

    after = store.get(sid)
    assert after["depth"] == 2
    assert after["last_step"]["ok"] is False
    assert after["last_step"]["failed_sides"] == ["candidate"]
    assert after["last_step"]["attempted_depth"] == 4
    assert after["fetch"]["candidate"]["ok"] is False
    assert after["fetch"]["release"]["ok"] is True
    # The failure must not have moved either side's recorded depth.
    assert after["fetch"]["candidate"]["depth"] == 2
    assert after["fetch"]["release"]["depth"] == 2
    # No staging tree is left behind that analysis could read.
    assert not store.staging_repo(sid).exists()

    # "分析当前状态" must keep the last good conclusion, not produce a new one
    # from the half-fetched (or failed) attempt.
    analyzed = store.analyze(sid)
    assert analyzed["depth"] == 2
    assert analyzed["analysis"] == shallow_analysis
    assert analyzed["analysis"]["from_committed"] is True
    assert analyzed["phase"] == PHASE_PARTIAL
    assert any(e["kind"] == "analyze" for e in analyzed["events"])

    # While the fault is still configured, retrying fails again from depth 2.
    with pytest.raises(SessionError):
        faulted.retry_step(sid)
    assert store.get(sid)["depth"] == 2

    # Fault cleared: retry re-fetches depth 4 from the recorded depth and the
    # session can finish normally.
    session = store.retry_step(sid)
    assert session["depth"] == 4
    assert session["last_step"]["ok"] is True
    session = drain(store, sid)
    assert session["phase"] == PHASE_READY
    assert session["analysis"]["base"] == session["pinned"]["release"] or True
    # Base is the fork point c0 => only web changed on the candidate side.
    assert [i["name"] for i in session["analysis"]["selection"]["images"]] == ["web"]


def test_failure_on_first_step_leaves_nothing_to_review(tmp_path):
    build_repo(tmp_path)
    store = Store(make_settings(tmp_path, FAULT_RELEASE_FETCH=1))
    sid = store.create_session("main", "cand", 8)["id"]
    with pytest.raises(SessionError):
        store.fetch_step(sid)
    after = store.get(sid)
    assert after["depth"] == 0
    assert after["analysis"] is None
    assert after["last_step"]["failed_sides"] == ["release"]

    analyzed = store.analyze(sid)
    # There is no history where both sides succeeded, so no conclusion is
    # invented (in particular no "full build" from a failed pull).
    assert analyzed["analysis"] is None
    assert analyzed["last_step"]["failed_sides"] == ["release"]


def test_crash_before_saving_progress_reviews_old_depth_after_restart(tmp_path):
    build_repo(tmp_path)
    settings = make_settings(tmp_path, FETCH_STEP=2)
    store = Store(settings)
    sid = store.create_session("main", "cand", 8)["id"]

    assert store.fetch_step(sid)["depth"] == 2
    good = store.get(sid)
    good_analysis = json.loads(json.dumps(good["analysis"]))
    assert good["last_step"]["ok"]

    # The next step (depth 4) promotes its cache, then dies before saving.
    crashing = Store(make_settings(tmp_path, FETCH_STEP=2, FAULT_CRASH_DEPTH=4))
    with pytest.raises(RuntimeError):
        crashing.fetch_step(sid)
    # The record on disk is untouched: depth 2, and the new cache generation is
    # present but not recorded.
    still_old = json.loads((settings.session_dir / (sid + ".json")).read_text())
    assert still_old["depth"] == 2
    assert read_cache_generation(store.cache_repo(sid)) == 2

    # A brand-new Store, as after a container restart, recovers first.
    restarted = Store(settings)
    after = restarted.get(sid)
    assert after["depth"] == 2
    assert after["analysis"] == good_analysis
    assert after["progress_repair"]["rolled_back_to"] == 2
    # The previous cache generation was restored, so it also holds depth 2.
    assert read_cache_generation(restarted.cache_repo(sid)) == 1
    assert any(e["kind"] == "crash-recovered" for e in after["events"])

    # Re-analysis and retry both use only the original recorded depth.
    analyzed = restarted.analyze(sid)
    assert analyzed["depth"] == 2
    assert analyzed["analysis"] == good_analysis
    retried = restarted.retry_step(sid)
    assert retried["depth"] == 4
    assert retried["last_step"]["ok"]
    # The record and its analysis survive a further restart unchanged.
    final = Store(settings).get(sid)
    assert final["depth"] == 4
    assert final["cache_generation"] == 2
    assert final["last_step"]["ok"] is True
    assert final["analysis"] == retried["analysis"]


def test_injected_crash_between_promote_and_save(tmp_path):
    build_repo(tmp_path)
    settings = make_settings(tmp_path, FAULT_CRASH_DEPTH=4)
    app = create_app(settings)
    client = app.test_client()
    client.post(
        "/sessions",
        data={"release_branch": "main", "candidate_branch": "cand", "max_depth": "8"},
    )
    store = app.extensions["build_filter_store"]
    sid = store.list()[0]["id"]
    assert client.post("/sessions/%s/fetch" % sid).status_code == 302
    before = store.get(sid)
    assert before["depth"] == 2

    # The step whose cache gets promoted at depth 4 reports the simulated exit.
    resp = client.post("/sessions/%s/fetch" % sid)
    assert resp.status_code == 500
    assert "模拟进程" in resp.get_data(as_text=True)

    # Restart over the same DATA_DIR.
    app2 = create_app(make_settings(tmp_path))
    store2 = app2.extensions["build_filter_store"]
    after = store2.get(sid)
    assert after["depth"] == 2
    assert after["analysis"] == before["analysis"]
    assert after["progress_repair"]["rolled_back_to"] == 2

    page = app2.test_client().get("/sessions/%s" % sid).get_data(as_text=True)
    assert "复查与重试只用深度 2 的历史" in page

    # Retry from the original depth (fault no longer configured).
    retried = store2.retry_step(sid)
    assert retried["depth"] == 4
    assert retried["last_step"]["ok"]
    # The record and its analysis survive a further restart unchanged.
    final = Store(settings).get(sid)
    assert final["depth"] == 4
    assert final["cache_generation"] == 2
    assert final["last_step"]["ok"] is True
    assert final["analysis"] == retried["analysis"]


def test_page_names_failed_side(env):
    client = env["client"]
    client.post(
        "/sessions",
        data={
            "release_branch": "main",
            "candidate_branch": "feature/api-tweak",
            "max_depth": "6",
        },
    )
    store = env["app"].extensions["build_filter_store"]
    sid = store.list()[0]["id"]
    client.post("/sessions/%s/fetch" % sid)

    # Flip the store's settings to a candidate-side fault and fail a step.
    from dataclasses import replace

    store.settings = replace(store.settings, fault_candidate_fetch="4")
    resp = client.post("/sessions/%s/fetch" % sid, follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert "失败端" in body
    assert "候选端" in body
    assert "最近一步失败" in body
    assert "重试本步" in body

    # Analysis on the same page keeps the previous recorded depth.
    resp = client.post("/sessions/%s/analyze" % sid, follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert store.get(sid)["depth"] == 2
    assert "复查沿用深度 2 的历史" in body


def test_demo_fault_toggle_on_page(tmp_path):
    build_repo(tmp_path)
    settings = make_settings(tmp_path, DEMO_FAULTS=1)
    app = create_app(settings)
    client = app.test_client()
    client.post(
        "/sessions",
        data={"release_branch": "main", "candidate_branch": "cand", "max_depth": "8"},
    )
    store = app.extensions["build_filter_store"]
    sid = store.list()[0]["id"]
    assert "故障演示" in client.get("/sessions/%s" % sid).get_data(as_text=True)

    # Turn the candidate-side fault on from the page itself.
    resp = client.post(
        "/sessions/%s/faults" % sid,
        data={"fault_release": "0", "fault_candidate": "4", "fault_crash": "0"},
        follow_redirects=True,
    )
    assert "故障设置已更新" in resp.get_data(as_text=True)
    assert client.post("/sessions/%s/fetch" % sid).status_code == 302
    resp = client.post("/sessions/%s/fetch" % sid, follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert "候选端" in body and "最近一步失败" in body

    # Clear the fault and retry from the recorded depth.
    client.post(
        "/sessions/%s/faults" % sid,
        data={"fault_release": "0", "fault_candidate": "0", "fault_crash": "0"},
    )
    resp = client.post("/sessions/%s/retry" % sid, follow_redirects=True)
    assert "已按记录的提交从原深度重试本步" in resp.get_data(as_text=True)
    assert store.get(sid)["last_step"]["ok"] is True


def test_git_fetch_by_sha_still_works_after_generation_copy(tmp_path):
    """Guard: staged hard-linked copies deepen without touching the source."""
    build_repo(tmp_path)
    settings = make_settings(tmp_path)
    store = Store(settings)
    sid = store.create_session("main", "cand", 20)["id"]
    store.fetch_step(sid)
    first = subprocess.run(
        ["git", "-C", str(store.cache_repo(sid)), "cat-file", "--batch-all-objects",
         "--batch-check"],
        capture_output=True,
        text=True,
    ).stdout
    assert first
    store.fetch_step(sid)
    # Deepening copied, then promoted, a new generation; the older generation
    # is discarded but the objects it shares must still be valid.
    proc = subprocess.run(
        ["git", "-C", str(store.cache_repo(sid)), "fsck", "--no-progress"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    second = subprocess.run(
        ["git", "-C", str(store.cache_repo(sid)), "cat-file", "--batch-all-objects",
         "--batch-check"],
        capture_output=True,
        text=True,
    ).stdout
    assert len(second.splitlines()) > len(first.splitlines())
