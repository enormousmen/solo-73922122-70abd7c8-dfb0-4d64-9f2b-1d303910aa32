"""Runtime configuration, loaded from environment variables."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_IMAGES = [
    {
        "name": "api",
        "dirs": ["services/api"],
        "description": "后端 API 镜像",
    },
    {
        "name": "web",
        "dirs": ["services/web"],
        "description": "前端 Web 镜像",
    },
]

DEFAULT_COMMON_PATHS = ["shared", "deploy"]

MAX_DEPTH_LIMIT = 100


class ConfigError(ValueError):
    pass


def _clean_rel_path(value: str, field: str) -> str:
    value = value.strip().strip("/")
    if not value:
        raise ConfigError("%s must not be empty" % field)
    parts = value.split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise ConfigError("%s contains an unsafe path: %r" % (field, value))
    if "\0" in value or "\n" in value:
        raise ConfigError("%s contains control characters" % field)
    return value


def _parse_images(raw: str | None) -> list[dict]:
    if not raw:
        return [dict(item) for item in DEFAULT_IMAGES]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError("IMAGES_JSON is not valid JSON: %s" % exc) from exc
    if not isinstance(data, list) or not data:
        raise ConfigError("IMAGES_JSON must be a non-empty JSON array")
    images: list[dict] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            raise ConfigError("each image entry must be an object")
        name = str(item.get("name", "")).strip()
        if not name or "/" in name or "\0" in name:
            raise ConfigError("each image needs a simple non-empty name")
        if name in seen:
            raise ConfigError("duplicate image name %r" % name)
        seen.add(name)
        dirs = item.get("dirs")
        if not isinstance(dirs, list) or not dirs:
            raise ConfigError("image %r needs a non-empty dirs array" % name)
        clean_dirs = [_clean_rel_path(str(d), "image dir") for d in dirs]
        images.append(
            {
                "name": name,
                "dirs": clean_dirs,
                "description": str(item.get("description", "")).strip(),
            }
        )
    return images


def _parse_common_paths(raw: str | None) -> list[str]:
    if not raw:
        return list(DEFAULT_COMMON_PATHS)
    parts = [part for part in raw.split(",") if part.strip()]
    if not parts:
        raise ConfigError("COMMON_PATHS must not be empty")
    return [_clean_rel_path(part, "common path") for part in parts]


def _int_env(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError("%s must be an integer" % name) from exc
    if value < minimum:
        raise ConfigError("%s must be >= %d" % (name, minimum))
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    sample_repo: Path
    images: list[dict]
    common_paths: list[str]
    fetch_step: int
    default_max_depth: int
    fetch_timeout: int
    secret_key: str
    # Demo-only fault injection: side -> the depth at which it starts failing
    # ("0" or "" is off).  Not meant for real deployments.
    fault_release_fetch: str = "0"
    fault_candidate_fetch: str = "0"
    # Demo-only: abort the process at that depth right after the step's cache
    # is promoted but before its progress is saved.
    fault_crash_depth: int = 0
    # Enables the on-page demo controls that toggle the faults above at runtime.
    demo_faults: bool = False

    @property
    def session_dir(self) -> Path:
        return self.data_dir / "sessions"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "caches"

    @property
    def repo_url(self) -> str:
        return self.sample_repo.as_uri()

    def image_names(self) -> list[str]:
        return [img["name"] for img in self.images]

    def with_faults(
        self,
        release: str | None = None,
        candidate: str | None = None,
        crash_depth: int | None = None,
    ) -> "Settings":
        """Demo helper: return a copy with different fault settings."""
        from dataclasses import replace

        return replace(
            self,
            fault_release_fetch=(
                self.fault_release_fetch if release is None else release
            ),
            fault_candidate_fetch=(
                self.fault_candidate_fetch if candidate is None else candidate
            ),
            fault_crash_depth=(
                self.fault_crash_depth if crash_depth is None else crash_depth
            ),
        )

    def fault_for(self, side: str, depth: int) -> bool:
        """True if the demo fault injection should fail this side at ``depth``.

        ``FAULT_RELEASE_FETCH`` / ``FAULT_CANDIDATE_FETCH`` hold a depth.  At
        that depth (and deeper) the named side fails as if the remote refused
        its pinned commit, while the other side is fetched normally.
        """
        raw = str(getattr(self, "fault_%s_fetch" % side, "0")).strip()
        if raw in ("", "0"):
            return False
        try:
            start = int(raw)
        except ValueError:
            return False
        return start > 0 and depth >= start


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    data_dir = Path(env.get("DATA_DIR", str(PROJECT_ROOT / "data"))).expanduser().resolve()
    sample_repo = Path(
        env.get("SAMPLE_REPO_PATH", str(data_dir / "sample-repo"))
    ).expanduser().resolve()
    settings = Settings(
        data_dir=data_dir,
        sample_repo=sample_repo,
        images=_parse_images(env.get("IMAGES_JSON")),
        common_paths=_parse_common_paths(env.get("COMMON_PATHS")),
        fetch_step=_int_env(env, "FETCH_STEP", 2, 1),
        default_max_depth=_int_env(env, "DEFAULT_MAX_DEPTH", 20, 1),
        fetch_timeout=_int_env(env, "FETCH_TIMEOUT", 180, 5),
        secret_key=env.get("FLASK_SECRET_KEY", "dev-only-change-me"),
        fault_release_fetch=env.get("FAULT_RELEASE_FETCH", "0"),
        fault_candidate_fetch=env.get("FAULT_CANDIDATE_FETCH", "0"),
        fault_crash_depth=_int_env(env, "FAULT_CRASH_DEPTH", 0, 0),
        demo_faults=env.get("DEMO_FAULTS", "0") not in ("0", "false", "no", ""),
    )
    if settings.default_max_depth > MAX_DEPTH_LIMIT:
        raise ConfigError("DEFAULT_MAX_DEPTH must be <= %d" % MAX_DEPTH_LIMIT)
    return settings
