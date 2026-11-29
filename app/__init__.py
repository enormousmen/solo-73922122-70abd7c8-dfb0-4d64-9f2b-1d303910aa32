"""Flask application factory and routes."""

from __future__ import annotations

import os

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import gitops
from .config import MAX_DEPTH_LIMIT, Settings, load_settings
from .sampledata import ensure_sample_repo
from .store import (
    PHASE_LABELS,
    SessionError,
    SessionNotFound,
    Store,
    _SimulatedCrash,
    utcnow,
)


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or load_settings()
    app = Flask(__name__)
    app.config["SECRET_KEY"] = settings.secret_key
    app.config["SETTINGS"] = settings

    if os.environ.get("SEED_SAMPLE_REPO", "1") not in ("0", "false", "no"):
        ensure_sample_repo(settings.sample_repo)

    store = Store(settings)
    app.extensions["build_filter_store"] = store

    # -- helpers -------------------------------------------------------

    def get_session_or_404(session_id: str) -> dict:
        try:
            return store.get(session_id)
        except SessionNotFound:
            abort(404)

    @app.template_filter("dt")
    def format_dt(value: str | None) -> str:
        if not value:
            return "—"
        return value.replace("T", " ").replace("+00:00", " UTC")

    @app.template_filter("short")
    def short_sha(value: str | None) -> str:
        return (value or "—")[:10]

    @app.context_processor
    def inject_globals() -> dict:
        return {
            "settings": settings,
            # The store's copy can change in demo mode (fault toggles).
            "fault_settings": store.settings,
            "phase_labels": PHASE_LABELS,
            "max_depth_limit": MAX_DEPTH_LIMIT,
        }

    # -- pages ---------------------------------------------------------

    @app.get("/")
    def index():
        sessions = store.list()
        try:
            branches = gitops.list_remote_branches(settings.repo_url)
            branch_error = None
        except gitops.GitError as exc:
            branches = []
            branch_error = str(exc)
        return render_template(
            "index.html",
            sessions=sessions,
            branches=branches,
            branch_error=branch_error,
        )

    @app.post("/sessions")
    def create_session_route():
        release_branch = request.form.get("release_branch", "").strip()
        candidate_branch = request.form.get("candidate_branch", "").strip()
        raw_depth = request.form.get("max_depth", "").strip()
        try:
            max_depth = int(raw_depth)
        except ValueError:
            flash("拉取深度上限必须是整数", "error")
            return redirect(url_for("index"))
        try:
            session = store.create_session(
                release_branch, candidate_branch, max_depth
            )
        except SessionError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        flash("已记录两端提交，可开始限深拉取", "success")
        return redirect(url_for("session_detail", session_id=session["id"]))

    @app.get("/sessions/<session_id>")
    def session_detail(session_id: str):
        get_session_or_404(session_id)
        session = store.view(session_id)
        return render_template("session.html", session=session)

    @app.get("/sessions/<session_id>/status")
    def session_status(session_id: str):
        get_session_or_404(session_id)
        session = store.view(session_id)
        return render_template("_status.html", session=session)

    # -- actions -------------------------------------------------------

    def _action(session_id: str, func, success: str):
        try:
            func(session_id)
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        else:
            flash(success, "success")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/fetch")
    def fetch_step_route(session_id: str):
        try:
            store.fetch_step(session_id)
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        except _SimulatedCrash as exc:
            from flask import Response

            # With DEMO_CRASH_EXIT=1 the worker really dies here, as the
            # scenario requires ("process exits before saving progress").  The
            # cache has already been promoted but nothing was recorded.
            if os.environ.get("DEMO_CRASH_EXIT", "0") not in ("0", "false", "no"):
                os._exit(70)
            # In tests (and by default) report it as a 500 instead.
            return Response(
                "<!doctype html><meta charset='utf-8'>"
                "<p>模拟进程在保存进度前退出（深度 %s）。请重新启动服务后刷新会话页。</p>"
                % exc.depth,
                status=500,
                mimetype="text/html",
            )
        else:
            flash("完成一步限深拉取", "success")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/pause")
    def pause_route(session_id: str):
        return _action(session_id, store.pause, "已暂停拉取")

    @app.post("/sessions/<session_id>/resume")
    def resume_route(session_id: str):
        return _action(session_id, store.resume, "已继续拉取，仍按记录的提交计算")

    @app.post("/sessions/<session_id>/analyze")
    def analyze_route(session_id: str):
        try:
            session = store.analyze(session_id)
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        else:
            if session.get("last_step") and not session["last_step"].get("ok"):
                flash(
                    "上一步拉取失败（%s），复查沿用深度 %d 的历史；可点“重试本步”"
                    % (
                        "、".join(
                            "发布端" if s == "release" else "候选端"
                            for s in session["last_step"].get("failed_sides", [])
                        )
                        or "未记入进度",
                        session["depth"],
                    ),
                    "error",
                )
            else:
                flash("已重新分析当前状态", "success")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/retry")
    def retry_step_route(session_id: str):
        try:
            store.retry_step(session_id)
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        else:
            flash("已按记录的提交从原深度重试本步", "success")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/advance")
    def advance_route(session_id: str):
        branch = request.form.get("branch", "").strip()
        file_path = request.form.get("file_path", "").strip()
        content = request.form.get("content", "")
        message = request.form.get("message", "").strip()
        try:
            result = store.advance_sample_branch(
                session_id, branch, file_path, content, message
            )
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        else:
            advance = result["advance"]
            flash(
                "已在 %s 上提交 %s（%s）；本会话仍按记录提交计算"
                % (branch, advance["path"], advance["new_sha"][:8]),
                "success",
            )
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/faults")
    def faults_route(session_id: str):
        get_session_or_404(session_id)
        if not settings.demo_faults:
            abort(404)
        release = request.form.get("fault_release", "0").strip() or "0"
        candidate = request.form.get("fault_candidate", "0").strip() or "0"
        crash = request.form.get("fault_crash", "0").strip() or "0"
        try:
            for raw in (release, candidate, crash):
                if raw != "0" and int(raw) < 1:
                    raise ValueError
        except ValueError:
            flash("故障深度必须是 0（关闭）或正整数", "error")
            return redirect(url_for("session_detail", session_id=session_id))
        # Demo-only: the store shares this settings object, so the change takes
        # effect for the next fetch step without restarting the service.
        store.settings = settings.with_faults(release, candidate, int(crash))
        flash(
            "故障设置已更新：发布端 %s，候选端 %s，保存前进度崩溃深度 %s（0 表示关闭）"
            % (release, candidate, crash),
            "success",
        )
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/delete")
    def delete_route(session_id: str):
        get_session_or_404(session_id)
        store.delete(session_id)
        flash("已删除会话及其缓存仓库", "success")
        return redirect(url_for("index"))

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "time": utcnow()}

    return app
