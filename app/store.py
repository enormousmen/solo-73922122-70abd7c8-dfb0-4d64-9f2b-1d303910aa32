"""Session persistence and the fetch / merge-base state machine.

Each review session is one JSON document plus one bare cache repository.  The
two endpoint SHAs are pinned when the session is created, and every later
fetch uses those exact SHAs.  Advancing a branch in the sample repository
while a fetch is paused therefore cannot change what is being reviewed.

Trust rule for a merge base under shallow history
-------------------------------------------------
A shallow boundary commit is a commit whose parents were deliberately not
fetched, so its hidden ancestry is unknown.  A merge base ``B`` computed in
such a graph is trustworthy exactly when every shallow boundary is an ancestor
of ``B`` (reachable from ``B`` inside the truncated graph).

Why this is enough: every hidden commit descends from some boundary, and every
boundary is an ancestor of ``B``, so all hidden commits are ancestors of ``B``.
They therefore cannot be maximal common ancestors alongside ``B``, and cannot
be incomparable to ``B``.  ``B`` is consequently the unique merge base of the
real, untruncated history as well.

If any boundary lies outside ``B``'s ancestry, the cut-off history may hide a
second, incomparable merge base.  In that case we keep deepening while depth
remains, and otherwise recommend a full build.  The same applies when no base
is found at all while the repository is shallow.

Progress is committed all-or-nothing
------------------------------------
A step is fetched into a staging copy of the cache, never the committed one.
Only when both sides succeed is the staged tree promoted and the record --
depth, per-side state and analysis -- saved.  A failed side therefore cannot
leave a newer, half-fetched history behind for "分析当前状态" to draw a
conclusion from.  Cache generations are numbered and recorded inside the cache
and in the session document; a restart that finds a promoted generation which
the record never adopted rolls it back, so review and retry use the depth of
the last step that was both finished on both sides and recorded.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import gitops
from .config import Settings

PHASE_NEW = "new"
PHASE_PARTIAL = "partial"
PHASE_READY = "ready"
PHASE_FULL = "full"

SIDES = ("release", "candidate")
SIDE_LABELS = {"release": "发布端", "candidate": "候选端"}

PHASE_LABELS = {
    PHASE_NEW: "已记录两端提交，尚未拉取",
    PHASE_PARTIAL: "拉取中，合并基准尚未确认",
    PHASE_READY: "已确认唯一合并基准",
    PHASE_FULL: "建议全量构建",
}


class SessionNotFound(KeyError):
    pass


class SessionError(RuntimeError):
    pass


class _SimulatedCrash(RuntimeError):
    """Raised by the demo-only crash injection; the request is aborted."""

    def __init__(self, depth: int):
        super().__init__("模拟进程在保存进度前退出（深度 %d）" % depth)
        self.depth = depth


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_session_id(value: str) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(c in "0123456789abcdef" for c in value)
    )


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.settings.session_dir.mkdir(parents=True, exist_ok=True)
        self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
        self._locks_guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    # -- locking / files ---------------------------------------------------

    def lock_for(self, session_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._locks[session_id] = lock
            return lock

    def _path(self, session_id: str) -> Path:
        if not _valid_session_id(session_id):
            raise SessionNotFound(session_id)
        return self.settings.session_dir / (session_id + ".json")

    def cache_repo(self, session_id: str) -> Path:
        """The committed cache generation: only ever reflects a finished step."""
        return self.settings.cache_dir / (session_id + ".git")

    def staging_repo(self, session_id: str) -> Path:
        """Scratch cache generation used while a fetch step is running.

        A failed step throws this away, so the committed cache -- and any
        analysis derived from it -- never observes a half-fetched history.
        """
        return self.settings.cache_dir / (session_id + ".next")

    def _progress_path(self, session_id: str) -> Path:
        return self.settings.cache_dir / (session_id + ".progress.json")

    def list(self) -> list[dict]:
        sessions = []
        for path in self.settings.session_dir.glob("*.json"):
            try:
                sessions.append(json.loads(path.read_text()))
            except (OSError, json.JSONDecodeError):
                continue
        sessions.sort(key=lambda s: s.get("created_at", ""), reverse=True)
        return sessions

    def get(self, session_id: str) -> dict:
        path = self._path(session_id)  # validates the id first
        # Taking the per-session lock makes crash repair safe: it can never run
        # in the middle of another thread's fetch (which holds the same lock
        # while it promotes the cache and saves progress).
        with self.lock_for(session_id):
            try:
                session = json.loads(path.read_text())
            except FileNotFoundError as exc:
                raise SessionNotFound(session_id) from exc
            self.repair_after_crash(session)
            return session

    def save(self, session: dict) -> None:
        session["updated_at"] = utcnow()
        path = self._path(session["id"])
        tmp = path.with_name(path.name + ".tmp-%d" % os.getpid())
        tmp.write_text(json.dumps(session, ensure_ascii=False, indent=2))
        os.replace(tmp, path)
        self._write_progress_marker(session)

    def delete(self, session_id: str) -> None:
        with self.lock_for(session_id):
            self._path(session_id).unlink(missing_ok=True)
            self._progress_path(session_id).unlink(missing_ok=True)
            shutil.rmtree(self.cache_repo(session_id), ignore_errors=True)
            shutil.rmtree(self.staging_repo(session_id), ignore_errors=True)
            shutil.rmtree(
                self.cache_repo(session_id).with_name(session_id + ".git.prev"),
                ignore_errors=True,
            )

    def repair_after_crash(self, session: dict) -> bool:
        """Roll back a step that died between cache swap and progress save.

        A fetch step (1) writes the new cache generation to a staging tree,
        (2) promotes it over the committed tree, (3) saves the session record
        and (4) writes the progress marker.  Steps 3 and 4 own the same
        ``cache_generation`` number, which is also stored inside the promoted
        cache.  Therefore, on load:

        * record generation == cache generation -> the step was recorded;
        * progress marker == record generation    -> the step was recorded;
        * otherwise the promoted cache was never recorded (a crash in step 3)
          -> restore the last committed snapshot and put the previous cache
          generation back, so every later review uses the original depth.
        """
        generation = int(session.get("cache_generation", 0))
        cache = self.cache_repo(session["id"])
        marker = self._read_progress(session["id"])
        cache_generation = (
            gitops.read_cache_generation(cache) if (cache / "HEAD").exists() else None
        )
        session["progress_repair"] = None

        if cache_generation is not None and cache_generation != generation:
            if marker is not None and int(marker.get("generation", 0)) == cache_generation:
                # The record on disk was not the one that matched the cache but
                # the marker says this generation was saved: treat the record as
                # authoritative and only re-sync the marker.
                self._write_progress_marker(session)
                return False
            if gitops.rollback_cache_tree(cache):
                session["progress_repair"] = {
                    "at": utcnow(),
                    "rolled_back_to": int(session.get("depth", 0)),
                    "discarded_generation": cache_generation,
                }
                self._event(
                    session,
                    "crash-recovered",
                    "检测到缓存已更新但进度未保存；已恢复上一代缓存，复查与重试只用深度 %d 的历史"
                    % session.get("depth", 0),
                    rolled_back_to=session.get("depth", 0),
                    discarded_generation=cache_generation,
                )
                self.save(session)
                return True
            # No previous generation to fall back to: drop the unrecorded one.

        if cache_generation is None or cache_generation == generation:
            # The committed cache matches the record.  A leftover previous
            # generation can only come from a crash after the save; drop it.
            gitops.discard_previous_cache(cache)
            if marker is None:
                try:
                    self._write_progress_marker(session)
                except OSError:
                    pass
            return False

        committed = session.get("committed") or {}
        session["depth"] = int(committed.get("depth", 0))
        session["fetch"] = copy.deepcopy(
            committed.get("fetch")
            or {side: {"ok": None, "depth": 0, "error": None} for side in SIDES}
        )
        session["analysis"] = copy.deepcopy(committed.get("analysis"))
        session["phase"] = committed.get("phase", PHASE_NEW)
        session["cache_generation"] = int(committed.get("generation", 0))
        shutil.rmtree(cache, ignore_errors=True)
        shutil.rmtree(self.staging_repo(session["id"]), ignore_errors=True)
        session["progress_repair"] = {
            "at": utcnow(),
            "rolled_back_to": session["depth"],
            "discarded_generation": generation,
        }
        session["last_step"] = {
            "at": utcnow(),
            "from_depth": session["depth"],
            "attempted_depth": None,
            "ok": False,
            "from_committed": False,
            "failed_sides": [],
            "errors": {},
            "rolled_back_to": session["depth"],
        }
        self._event(
            session,
            "crash-recovered",
            "检测到未记入进度的缓存更新；已回退到深度 %d 并丢弃该缓存，重试从原深度继续"
            % session["depth"],
            rolled_back_to=session["depth"],
            discarded_generation=generation,
        )
        self.save(session)
        return True

    def _write_progress_marker(self, session: dict) -> None:
        marker = {
            "generation": int(session.get("cache_generation", 0)),
            "depth": int(session.get("depth", 0)),
            "updated_at": session.get("updated_at"),
        }
        path = self._progress_path(session["id"])
        tmp = path.with_name(path.name + ".tmp-%d" % os.getpid())
        tmp.write_text(json.dumps(marker))
        os.replace(tmp, path)

    def _read_progress(self, session_id: str) -> dict | None:
        try:
            return json.loads(self._progress_path(session_id).read_text())
        except (OSError, ValueError, json.JSONDecodeError):
            return None

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _event(session: dict, kind: str, message: str, **data) -> None:
        session["events"].append(
            {"at": utcnow(), "kind": kind, "message": message, "data": data}
        )
        session["events"] = session["events"][-120:]

    def _commit_info(self, cache: Path, sha: str) -> dict:
        out = gitops.git_text(
            ["show", "-s", "--format=%H%x00%h%x00%s%x00%an%x00%aI", sha],
            cwd=cache,
            timeout=30,
        )
        parts = out.strip("\n").split("\0")
        if len(parts) != 5:
            return {"sha": sha, "short": sha[:8], "subject": "", "author": "", "date": ""}
        return {
            "sha": parts[0],
            "short": parts[1],
            "subject": parts[2],
            "author": parts[3],
            "date": parts[4],
        }

    def refresh_live_tips(self, session: dict) -> None:
        try:
            branches = {
                b.name: b.sha
                for b in gitops.list_remote_branches(session["repo_url"])
            }
        except gitops.GitError:
            return
        session["live_tips"] = {
            session["release_branch"]: branches.get(session["release_branch"], ""),
            session["candidate_branch"]: branches.get(session["candidate_branch"], ""),
        }

    # -- creation ----------------------------------------------------------

    def create_session(
        self, release_branch: str, candidate_branch: str, max_depth: int
    ) -> dict:
        if not isinstance(max_depth, int) or max_depth < 1:
            raise SessionError("拉取深度上限必须是正整数")
        if max_depth > 100:
            raise SessionError("拉取深度上限不能超过 100")
        if not release_branch or not candidate_branch:
            raise SessionError("请选择发布分支和候选分支")
        if release_branch == candidate_branch:
            raise SessionError("发布分支与候选分支不能相同")

        repo_url = self.settings.repo_url
        try:
            release_sha = gitops.resolve_branch(repo_url, release_branch)
            candidate_sha = gitops.resolve_branch(repo_url, candidate_branch)
        except (gitops.GitError, ValueError) as exc:
            raise SessionError("无法解析分支：%s" % exc) from exc

        session_id = uuid.uuid4().hex
        now = utcnow()
        session = {
            "id": session_id,
            "created_at": now,
            "updated_at": now,
            "repo_url": repo_url,
            "release_branch": release_branch,
            "candidate_branch": candidate_branch,
            "pinned": {"release": release_sha, "candidate": candidate_sha},
            "max_depth": max_depth,
            "step": self.settings.fetch_step,
            "depth": 0,
            "paused": False,
            "phase": PHASE_NEW,
            "fetch": {
                "release": {"ok": None, "depth": 0, "error": None},
                "candidate": {"ok": None, "depth": 0, "error": None},
            },
            # Outcome of the most recent step, kept even when it failed so the
            # page can name the failed side.  ``depth`` above only moves when
            # every side succeeded and the whole step was committed.
            "last_step": None,
            "live_tips": {
                release_branch: release_sha,
                candidate_branch: candidate_sha,
            },
            "branch_advances": [],
            "analysis": None,
            "events": [],
        }
        self._event(
            session,
            "created",
            "记录发布提交 %s 与候选提交 %s"
            % (release_sha[:8], candidate_sha[:8]),
            release=release_sha,
            candidate=candidate_sha,
        )
        self.save(session)
        gitops.init_cache_repo(self.cache_repo(session_id))
        gitops.write_cache_generation(self.cache_repo(session_id), 0)
        return session

    # -- committed progress and crash recovery --------------------------------

    def _committed_snapshot(self, session: dict) -> dict:
        """The part of the record that a fully committed step owns."""
        return {
            "generation": session.get("cache_generation", 0),
            "depth": session.get("depth", 0),
            "phase": session.get("phase", PHASE_NEW),
            "fetch": copy.deepcopy(session.get("fetch")),
            "analysis": copy.deepcopy(session.get("analysis")),
        }

    def _load(self, session_id: str) -> dict:
        """Load a session, filling fields added after older documents were saved."""
        session = self.get(session_id)
        session.setdefault("last_step", None)
        session.setdefault("cache_generation", 0)
        session.setdefault("committed", None)
        for side in SIDES:
            session.setdefault(
                "fetch", {}
            ).setdefault(side, {"ok": None, "depth": 0, "error": None})
        # A staging directory is never part of committed progress: it is either
        # an interrupted attempt or the residue of a crash between promote and
        # save.  Either way it must not influence analysis.
        shutil.rmtree(self.staging_repo(session_id), ignore_errors=True)
        return session

    def commit_progress(self, session: dict) -> None:
        """Persist depth + fetch state + analysis + cache generation together."""
        session["cache_generation"] = session.get("cache_generation", 0) + 1
        session["committed"] = self._committed_snapshot(session)
        self.save(session)

    def fetch_step(self, session_id: str) -> dict:
        with self.lock_for(session_id):
            session = self._load(session_id)
            if session["paused"]:
                raise SessionError("拉取已暂停，请先点“继续拉取”")
            if session["phase"] == PHASE_READY:
                raise SessionError("合并基准已确认，无需继续拉取")
            if session["depth"] >= session["max_depth"]:
                raise SessionError("已达到拉取深度上限；可点“分析当前状态”查看结论")

            self.refresh_live_tips(session)
            previous_depth = session["depth"]
            new_depth = min(
                session["max_depth"], session["depth"] + session["step"]
            )
            cache = self.cache_repo(session_id)
            staged = self.staging_repo(session_id)
            # Any leftover staging directory is from an interrupted attempt and
            # was never committed; it must not be trusted or reused.
            shutil.rmtree(staged, ignore_errors=True)

            # Work on a private copy of the committed cache.  Only a fully
            # successful step is promoted to the committed path, so both a
            # failed step and a crash before ``commit_progress`` leave the old
            # history (and the analysis derived from it) intact.
            initialised = (cache / "HEAD").exists()
            gitops.copy_cache_tree(cache, staged)
            if not initialised:
                gitops.init_cache_repo(staged)

            errors: dict[str, str] = {}
            faulted: list[str] = []
            for side in SIDES:
                sha = session["pinned"][side]
                branch = session["%s_branch" % side]
                fault = self.settings.fault_for(side, new_depth)
                if fault:
                    # Demo-only: make exactly this side fail, as a flaky or
                    # misconfigured remote would, without touching the other.
                    faulted.append(side)
                    errors[side] = "%s(%s): 已启用故障注入，模拟无法取得记录提交" % (
                        branch,
                        sha[:8],
                    )
                    continue
                try:
                    gitops.fetch_commit(
                        staged,
                        session["repo_url"],
                        sha,
                        new_depth,
                        timeout=self.settings.fetch_timeout,
                    )
                except gitops.GitError as exc:
                    errors[side] = "%s(%s): %s" % (branch, sha[:8], exc)

            if errors:
                # Discard the half-fetched generation.  Session depth, the
                # committed cache and the last good analysis stay untouched,
                # so "分析当前状态" and a retry both use the previous depth.
                shutil.rmtree(staged, ignore_errors=True)
                session["last_step"] = {
                    "at": utcnow(),
                    "from_depth": session["depth"],
                    "attempted_depth": new_depth,
                    "ok": False,
                    "from_committed": True,
                    "failed_sides": sorted(errors),
                    "errors": errors,
                }
                for side in SIDES:
                    session["fetch"][side] = {
                        "ok": side not in errors,
                        "error": errors.get(side),
                        # Only the previous committed depth is known good.
                        "depth": session["depth"],
                    }
                self._event(
                    session,
                    "fetch-failed",
                    "限深 %d 拉取失败（%s）；保持深度 %d 与上一次可信分析，可重试"
                    % (
                        new_depth,
                        "、".join(SIDE_LABELS[s] for s in sorted(errors)),
                        session["depth"],
                    ),
                    failed_sides=sorted(errors),
                    attempted_depth=new_depth,
                    faulted=sorted(faulted),
                )
                self.save(session)
                raise SessionError(
                    "限深 %d 拉取失败：%s。会话深度仍为 %d，已丢弃本次暂存缓存，可重试。"
                    % (
                        new_depth,
                        "；".join(
                            "%s %s" % (SIDE_LABELS[s], errors[s])
                            for s in sorted(errors)
                        ),
                        session["depth"],
                    )
                )

            # Whole step succeeded: from here the step's progress is applied to
            # the in-memory record.  It is evaluated against the staged
            # generation and only persisted together with the promoted cache.
            for side in SIDES:
                session["fetch"][side] = {
                    "ok": True,
                    "error": None,
                    "depth": new_depth,
                }
            session["depth"] = new_depth
            self._evaluate(session, cache=staged)
            session["last_step"] = {
                "at": utcnow(),
                "from_depth": previous_depth,
                "attempted_depth": new_depth,
                "ok": True,
                "from_committed": True,
                "failed_sides": [],
                "errors": {},
            }
            # The new cache generation carries the number it will be recorded
            # under.  A restart compares it with the session record: a cache
            # whose number is not in the record was never committed.
            next_generation = int(session.get("cache_generation", 0)) + 1
            gitops.write_cache_generation(staged, next_generation)
            gitops.promote_cache_tree(staged, cache)
            if new_depth == self.settings.fault_crash_depth:
                # Demo-only crash between cache promotion and progress save.
                raise _SimulatedCrash(new_depth)
            self.commit_progress(session)
            gitops.discard_previous_cache(cache)
            self._event(
                session,
                "fetch",
                "按限深 %d 拉取两端记录提交（step=%d）"
                % (new_depth, session["step"]),
                depth=new_depth,
            )
            self.save(session)
            return session

    # -- pause / resume ----------------------------------------------------

    def pause(self, session_id: str) -> dict:
        with self.lock_for(session_id):
            session = self.get(session_id)
            if session["phase"] not in (PHASE_NEW, PHASE_PARTIAL):
                raise SessionError("当前阶段无法暂停拉取")
            if session["paused"]:
                raise SessionError("拉取已经处于暂停状态")
            session["paused"] = True
            self._event(
                session, "paused", "暂停拉取；期间推进样仓分支不会影响已记录提交"
            )
            self.save(session)
            return session

    def resume(self, session_id: str) -> dict:
        with self.lock_for(session_id):
            session = self.get(session_id)
            if not session["paused"]:
                raise SessionError("拉取未处于暂停状态")
            session["paused"] = False
            self.refresh_live_tips(session)
            self._event(session, "resumed", "继续拉取，仍按创建时记录的提交计算")
            self.save(session)
            return session

    # -- advance the sample repository -------------------------------------

    def advance_sample_branch(
        self,
        session_id: str,
        branch: str,
        file_path: str,
        content: str,
        message: str,
    ) -> dict:
        with self.lock_for(session_id):
            session = self.get(session_id)
            if not session["paused"]:
                raise SessionError("请先暂停拉取，再推进样仓分支")
            allowed = (session["release_branch"], session["candidate_branch"])
            if branch not in allowed:
                raise SessionError("只能推进本会话的发布或候选分支")
            try:
                result = gitops.advance_branch(
                    self.settings.sample_repo, branch, file_path, content, message
                )
            except (gitops.GitError, ValueError, RuntimeError) as exc:
                raise SessionError("推进分支失败：%s" % exc) from exc

            session["branch_advances"].append(
                {
                    "at": utcnow(),
                    "branch": branch,
                    "old_sha": result["old_sha"],
                    "new_sha": result["new_sha"],
                    "path": result["path"],
                }
            )
            self.refresh_live_tips(session)
            self._event(
                session,
                "advance",
                "样仓分支 %s 推进 %s -> %s（本会话仍按记录提交 %s 计算）"
                % (
                    branch,
                    result["old_sha"][:8],
                    result["new_sha"][:8],
                    session["pinned"][
                        "release" if branch == session["release_branch"] else "candidate"
                    ][:8],
                ),
                branch=branch,
                old_sha=result["old_sha"],
                new_sha=result["new_sha"],
            )
            self.save(session)
            return {"session": session, "advance": result}

    # -- analysis ----------------------------------------------------------

    def analyze(self, session_id: str) -> dict:
        with self.lock_for(session_id):
            session = self._load(session_id)
            self.refresh_live_tips(session)
            last_step = session.get("last_step")
            if last_step and not last_step.get("ok"):
                # A failed step must not replace the last trustworthy analysis.
                # Keep the stored basis (last step where both sides succeeded
                # and progress was recorded) and only annotate the failure.
                if session.get("analysis"):
                    self._event(
                        session,
                        "analyze",
                        "复查沿用深度 %d 的历史（上一次两端都成功并已记入进度）；"
                        "失败端见“最近一步”" % session["depth"],
                        failed_sides=last_step.get("failed_sides", []),
                    )
                elif self._committed_cache_or_none(session) is None:
                    session["analysis"] = None
                    self._event(
                        session,
                        "analyze",
                        "尚无两端都成功并已记入进度的历史，无法复查；请先重试本步",
                        failed_sides=last_step.get("failed_sides", []),
                    )
                else:
                    self._evaluate(session)
            else:
                self._evaluate(session)
            self.save(session)
            return session

    def retry_step(self, session_id: str) -> dict:
        """Retry from the committed depth using the pinned commits."""
        with self.lock_for(session_id):
            session = self._load(session_id)
            if session["phase"] == PHASE_READY:
                raise SessionError("合并基准已确认，无需继续拉取")
        return self.fetch_step(session_id)

    def view(self, session_id: str) -> dict:
        """Return the stored session with freshly detected branch tips only.

        Unlike :meth:`analyze` this does not re-evaluate the merge base, so a
        page refresh cannot change the phase on its own.
        """
        with self.lock_for(session_id):
            session = self._load(session_id)
            self.refresh_live_tips(session)
            self.save(session)
            return session

    def _committed_cache_or_none(self, session: dict) -> Path | None:
        """The cache holding only steps that were both finished and recorded."""
        cache = self.cache_repo(session["id"])
        if not (cache / "HEAD").exists():
            return None
        if self._read_progress(session["id"]) is None:
            return None
        if (session.get("last_step") or {}).get("ok") is False and not session.get(
            "committed"
        ):
            # The very first step failed: no history was ever recorded.
            return None
        return cache

    def _is_ancestor(self, cache: Path, ancestor: str, descendant: str) -> bool:
        proc = gitops.run_git(
            ["merge-base", "--is-ancestor", ancestor, descendant],
            cwd=cache,
            timeout=30,
        )
        if proc.returncode == 0:
            return True
        if proc.returncode == 1:
            return False
        raise gitops.GitError(
            ["merge-base", "--is-ancestor", ancestor, descendant],
            proc.returncode,
            proc.stderr.decode("utf-8", "replace"),
        )

    def _base_trusted(self, cache: Path, base: str, boundaries: set[str]) -> bool:
        # All truncated ancestry must lie below the base.  A boundary that is
        # not reachable from the base could hide an incomparable merge base.
        for boundary in boundaries:
            if not self._is_ancestor(cache, boundary, base):
                return False
        return True

    def _evaluate(
        self, session: dict, cache: Path | None = None, from_committed: bool = True
    ) -> None:
        """Recompute phase and analysis from the commits in the cache.

        ``cache`` defaults to the committed generation.  ``fetch_step`` passes
        the staged generation explicitly, but only after both sides succeeded,
        and marks the result as recorded because it promotes the cache directly
        afterwards.
        """
        cache = cache or self.cache_repo(session["id"])
        settings = self.settings
        release_sha = session["pinned"]["release"]
        candidate_sha = session["pinned"]["candidate"]
        images = settings.images
        common = settings.common_paths

        def info(sha: str) -> dict | None:
            try:
                return self._commit_info(cache, sha)
            except gitops.GitError:
                return None

        endpoints = {}
        for side in ("release", "candidate"):
            branch = session["%s_branch" % side]
            endpoints[side] = {
                "side": side,
                "label": "发布" if side == "release" else "候选",
                "branch": branch,
                "pinned_sha": session["pinned"][side],
                "live_sha": session["live_tips"].get(branch, ""),
                "commit": info(session["pinned"][side]),
                "fetch": session["fetch"][side],
            }

        boundaries = gitops.shallow_boundaries(cache)
        depth = session["depth"]
        at_limit = depth >= session["max_depth"]
        committed_cache = from_committed

        def snapshot(status: str, reason_code: str, reason: str, **extra) -> dict:
            data = {
                "status": status,
                "reason_code": reason_code,
                "reason": reason,
                "bases": [],
                "base": None,
                "base_commit": None,
                "boundaries": sorted(boundaries),
                "shallow": bool(boundaries),
                "depth": depth,
                "max_depth": session["max_depth"],
                "endpoints": endpoints,
                "selection": None,
                # True when this conclusion comes from a history that at least
                # one step finished on both sides and recorded in progress.
                "from_committed": committed_cache,
            }
            data.update(extra)
            return data

        missing = [side for side in ("release", "candidate") if endpoints[side]["commit"] is None]
        if missing:
            labels = "、".join(endpoints[s]["label"] for s in missing)
            reason = "记录的%s提交尚未取得（当前限深 %d）" % (labels, depth)
            last_step = session.get("last_step") or {}
            failed = [s for s in last_step.get("failed_sides", []) if s in missing]
            if failed:
                # Never turn a failed pull into a "full build" conclusion.  The
                # analysis keeps referring to the last recorded depth; the
                # failure itself is reported from ``last_step``.
                session["phase"] = (
                    PHASE_FULL
                    if session.get("analysis") and session["analysis"].get("status") == "full"
                    else PHASE_PARTIAL
                )
                session["analysis"] = None
                return
            if at_limit:
                session["phase"] = PHASE_FULL
                session["analysis"] = snapshot(
                    "full",
                    "commit-unavailable",
                    reason + "，已到深度上限",
                    selection=gitops.full_build_selection(
                        images, common, "无法取得记录提交：" + labels
                    ),
                )
                self._event(session, "analysis", session["analysis"]["reason"])
            else:
                session["phase"] = PHASE_PARTIAL
                session["analysis"] = snapshot(
                    "pending", "commit-unavailable", reason + "，可继续拉取"
                )
            return

        try:
            bases = gitops.merge_bases(cache, release_sha, candidate_sha)
        except gitops.GitError as exc:
            session["phase"] = PHASE_FULL
            session["analysis"] = snapshot(
                "full",
                "merge-base-failed",
                "无法计算合并基准：%s" % exc,
                selection=gitops.full_build_selection(
                    images, common, "合并基准计算失败"
                ),
            )
            return

        if len(bases) > 1:
            session["phase"] = PHASE_FULL
            session["analysis"] = snapshot(
                "full",
                "multiple-bases",
                "合并基准不唯一（%d 个：%s），不能确定目录变化的起点"
                % (len(bases), ", ".join(b[:8] for b in bases)),
                bases=bases,
                selection=gitops.full_build_selection(images, common, "合并基准不唯一"),
            )
            self._event(session, "analysis", session["analysis"]["reason"])
            return

        if not bases:
            if boundaries and not at_limit:
                session["phase"] = PHASE_PARTIAL
                session["analysis"] = snapshot(
                    "pending",
                    "shallow-limited",
                    "限深 %d 内尚未找到合并基准；可继续加深拉取" % depth,
                )
            elif boundaries:
                session["phase"] = PHASE_FULL
                session["analysis"] = snapshot(
                    "full",
                    "shallow-limited",
                    "限深 %d 内受浅历史限制，无法确认合并基准（可能存在更深的共同祖先）"
                    % depth,
                    selection=gitops.full_build_selection(
                        images, common, "受浅历史限制，基准无法确认"
                    ),
                )
                self._event(session, "analysis", session["analysis"]["reason"])
            else:
                session["phase"] = PHASE_FULL
                session["analysis"] = snapshot(
                    "full",
                    "no-base",
                    "两端提交没有共同祖先（合并基准缺失）",
                    selection=gitops.full_build_selection(
                        images, common, "合并基准缺失"
                    ),
                )
                self._event(session, "analysis", session["analysis"]["reason"])
            return

        base = bases[0]
        try:
            trusted = self._base_trusted(cache, base, boundaries)
        except gitops.GitError:
            trusted = False

        if not trusted:
            if not at_limit:
                session["phase"] = PHASE_PARTIAL
                session["analysis"] = snapshot(
                    "pending",
                    "shallow-limited",
                    "候选基准 %s 的浅历史截断范围无法在限深 %d 内确认；可继续加深"
                    % (base[:8], depth),
                    bases=bases,
                )
            else:
                session["phase"] = PHASE_FULL
                session["analysis"] = snapshot(
                    "full",
                    "shallow-limited",
                    "受浅历史限制，无法确认基准 %s 是否唯一（已到限深 %d）"
                    % (base[:8], depth),
                    bases=bases,
                    selection=gitops.full_build_selection(
                        images, common, "受浅历史限制，基准无法确认"
                    ),
                )
                self._event(session, "analysis", session["analysis"]["reason"])
            return

        try:
            changes = gitops.diff_commit_changes(cache, base, candidate_sha)
            selection = gitops.select_builds(changes, images, common)
            base_commit = self._commit_info(cache, base)
        except gitops.GitError as exc:
            session["phase"] = PHASE_FULL
            session["analysis"] = snapshot(
                "full",
                "diff-failed",
                "无法计算基准到候选提交的目录变化：%s" % exc,
                bases=bases,
                selection=gitops.full_build_selection(
                    images, common, "目录变化计算失败"
                ),
            )
            self._event(session, "analysis", session["analysis"]["reason"])
            return

        session["phase"] = PHASE_READY
        session["analysis"] = snapshot(
            "ready",
            "confirmed",
            "唯一合并基准 %s" % base[:8],
            bases=bases,
            base=base,
            base_commit=base_commit,
            changes=changes,
            selection=selection,
        )
        self._event(
            session,
            "analysis",
            "确认唯一合并基准 %s；%s" % (base[:8], selection["summary"]),
        )
