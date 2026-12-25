from __future__ import annotations

import os
import plistlib
import shlex
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SERVICE_DEBOUNCE_DEFAULT = 30.0
SERVICE_INTERVAL_DEFAULT = 3600.0
SERVICE_RESTART_DELAY_DEFAULT = 15
# launchd has no StartLimitBurst, so unlike the systemd units it never gives up
# on a watcher that fails every start. Raise its restart floor from the default
# 10s instead: the systemd side is already capped by StartLimitIntervalSec /
# StartLimitBurst in render_systemd_unit.
WATCH_THROTTLE_SECONDS = 120
SERVICE_PREFIX_LAUNCHD = "io.llmlibrarian.watch."
SERVICE_PREFIX_SYSTEMD = "llmlibrarian-watch-"
# The shared MCP server unit a watcher's --watch preflight depends on. Ordered
# as a soft (Wants=) dependency so watchers start after it at boot instead of
# racing it; if the unit is absent under this name, systemd simply ignores it.
SERVICE_MCP_SYSTEMD = "llmlibrarian-mcp.service"
LOG_DIRNAME = "logs"
# Activating N watch daemons back-to-back means N processes all connect to
# Chroma within the same instant. Reproduced empirically: loading 8 daemons
# simultaneously against a freshly-started Chroma server reliably crashed it
# (SIGSEGV inside chromadb_rust_bindings.abi3.so); loading them one at a time
# never did. A small stagger between activations avoids the connection burst.
SERVICE_ACTIVATION_STAGGER_SECONDS = 0.75


@dataclass
class JobSpec:
    id: str
    kind: str
    slug: str
    source_path: str
    service_name: str
    log_path: str
    interval: float
    debounce: float
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def daemon_metadata_path(pal_home: Path) -> Path:
    return pal_home / "daemon.json"


def read_daemon_metadata(pal_home: Path) -> dict[str, Any] | None:
    path = daemon_metadata_path(pal_home)
    if not path.exists():
        return None
    try:
        import json

        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return raw if isinstance(raw, dict) else None


def write_daemon_metadata(pal_home: Path, payload: dict[str, Any]) -> Path:
    import json

    path = daemon_metadata_path(pal_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path


def remove_daemon_metadata(pal_home: Path) -> None:
    path = daemon_metadata_path(pal_home)
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def supported_service_manager(platform_name: str | None = None) -> str | None:
    name = (platform_name or sys.platform).lower()
    if name.startswith("darwin"):
        return "launchd"
    if name.startswith("linux"):
        return "systemd"
    return None


def safe_service_suffix(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in str(value))
    cleaned = cleaned.strip("-_")
    return cleaned or "default"


def watch_log_dir(pal_home: Path) -> Path:
    return pal_home / LOG_DIRNAME


def watch_log_path(pal_home: Path, slug: str) -> Path:
    return watch_log_dir(pal_home) / f"watch-{safe_service_suffix(slug)}.log"


def watch_stderr_log_path(pal_home: Path, slug: str) -> Path:
    return watch_log_dir(pal_home) / f"watch-{safe_service_suffix(slug)}.stderr.log"


def rotate_log_if_large(path: Path, max_bytes: int = 10_000_000) -> bool:
    """Rotate ``path`` to ``path`` + ``.1`` (single backup) if it exceeds max_bytes.

    A crash-looping service under KeepAlive/Restart can otherwise append to the
    same log file forever. Called before a service (re)starts, not on a timer,
    so a healthy service never pays for it.
    """
    try:
        if not path.exists() or path.stat().st_size <= max_bytes:
            return False
        backup = Path(str(path) + ".1")
        try:
            backup.unlink()
        except FileNotFoundError:
            pass
        path.rename(backup)
        return True
    except OSError:
        return False


def launchd_agents_dir(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / "Library" / "LaunchAgents"


def systemd_user_dir(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".config" / "systemd" / "user"


def _launchd_label(slug: str) -> str:
    return f"{SERVICE_PREFIX_LAUNCHD}{safe_service_suffix(slug)}"


def _systemd_unit_name(slug: str) -> str:
    return f"{SERVICE_PREFIX_SYSTEMD}{safe_service_suffix(slug)}.service"


def desired_service_path(manager: str, slug: str, home: Path | None = None) -> Path:
    if manager == "launchd":
        return launchd_agents_dir(home) / f"{_launchd_label(slug)}.plist"
    if manager == "systemd":
        return systemd_user_dir(home) / _systemd_unit_name(slug)
    raise ValueError(f"Unsupported service manager: {manager}")


def desired_service_name(manager: str, slug: str) -> str:
    if manager == "launchd":
        return _launchd_label(slug)
    if manager == "systemd":
        return _systemd_unit_name(slug)
    raise ValueError(f"Unsupported service manager: {manager}")


def _env_for_service(env: dict[str, str] | None = None) -> dict[str, str]:
    allowed = {
        "PATH",
        "HOME",
        "SHELL",
        "TMPDIR",
        "VIRTUAL_ENV",
        "OLLAMA_HOST",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "LLMLIBRARIAN_DB",
        "LLMLIBRARIAN_MCP_URL",
        "LLMLIBRARIAN_MCP_HOST",
        "LLMLIBRARIAN_MCP_PORT",
        "LLMLIBRARIAN_MCP_PATH",
        "LLMLIBRARIAN_MCP_BEARER_TOKEN",
        "LLMLIBRARIAN_CHROMA_HOST",
        "LLMLIBRARIAN_CHROMA_PORT",
        "LLMLIBRARIAN_CHROMA_SSL",
        # Watchers must write the same vector space as the foreground/MCP client.
        "LLMLIBRARIAN_EMBEDDING",
        "LLMLIBRARIAN_EMBEDDING_MODEL",
        "LLMLIBRARIAN_EMBEDDING_DEVICE",
        "LLMLIBRARIAN_EMBEDDING_BATCH_SIZE",
        # Without these the watcher re-ingests a changed photo with no location,
        # silently stripping the place name a foreground `llmli add` resolved.
        "LLMLIBRARIAN_REVERSE_GEOCODE",
        "LLMLIBRARIAN_NEARBY_CATEGORIES",
        "LLMLIBRARIAN_GEOCODE_CACHE",
        "PAL_HOME",
    }
    source = env if env is not None else os.environ
    out: dict[str, str] = {}
    for key, value in source.items():
        if key in allowed:
            out[key] = str(value)
    # Tells the watcher something will restart it, so a fatal startup error
    # holds the process open instead of exiting into a supervisor hot-loop
    # (pal._watch_startup_hold). A foreground run has no such marker and keeps
    # failing fast.
    out["LLMLIBRARIAN_WATCH_SUPERVISED"] = "1"
    return out


def render_launchd_plist(
    job: JobSpec,
    *,
    python_executable: str,
    pal_path: str,
    workdir: str,
    env: dict[str, str] | None = None,
    stderr_path: str | None = None,
) -> str:
    payload = {
        "Label": job.service_name,
        "ProgramArguments": [
            python_executable,
            pal_path,
            "pull",
            job.source_path,
            "--watch",
            "--interval",
            str(int(job.interval)),
            "--debounce",
            str(int(job.debounce)),
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        # launchd's default throttle is 10s. A watcher that cannot reach the
        # shared MCP server, or whose writes are refused, would otherwise
        # re-attempt six times a minute indefinitely — across the whole fleet
        # that is thousands of calls an hour, enough to trip the server's own
        # rate limit and to fill the stderr log with one repeated line. pal
        # also holds a failed startup open (_watch_startup_hold); this is the
        # supervisor-side floor for the cases that exit before reaching it.
        "ThrottleInterval": WATCH_THROTTLE_SECONDS,
        "WorkingDirectory": workdir,
        "EnvironmentVariables": _env_for_service(env),
        # launchd's default soft limit (256) is shared across every launchd
        # process a user runs; N watch daemons each holding a Chroma HTTP
        # connection can exhaust it. Match the systemd units' LimitNOFILE.
        "SoftResourceLimits": {"NumberOfFiles": 8192},
        "HardResourceLimits": {"NumberOfFiles": 8192},
        "StandardOutPath": job.log_path,
        "StandardErrorPath": stderr_path or job.log_path,
        # Group the watchers under the macOS app (com.llmlibrarian.app, built by
        # macos/build.sh) in System Settings > Login Items instead of
        # "pal.py — unidentified developer". Harmless if the app is absent.
        "AssociatedBundleIdentifiers": ["com.llmlibrarian.app"],
    }
    return plistlib.dumps(payload).decode("utf-8")


def _escape_systemd_env_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def render_systemd_unit(
    job: JobSpec,
    *,
    python_executable: str,
    pal_path: str,
    workdir: str,
    env: dict[str, str] | None = None,
    stderr_path: str | None = None,
    restart_sec: int = SERVICE_RESTART_DELAY_DEFAULT,
) -> str:
    exec_start = shlex.join(
        [
            python_executable,
            pal_path,
            "pull",
            job.source_path,
            "--watch",
            "--interval",
            str(int(job.interval)),
            "--debounce",
            str(int(job.debounce)),
        ]
    )
    env_lines = [
        f'Environment="{key}={_escape_systemd_env_value(value)}"'
        for key, value in sorted(_env_for_service(env).items())
    ]
    lines = [
        "[Unit]",
        f"Description=llmLibrarian watch silo {job.slug}",
        f"After=default.target {SERVICE_MCP_SYSTEMD}",
        f"Wants={SERVICE_MCP_SYSTEMD}",
        "StartLimitIntervalSec=300",
        "StartLimitBurst=3",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={workdir}",
        *env_lines,
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        f"RestartSec={int(restart_sec)}",
        "LimitNOFILE=8192",
        # A watcher carries ~440 MB of private memory and idles almost always.
        # Measured 2026-12-16: that is import cost, present ~37 s after startup
        # and before any ingest -- not an ingest ratchet -- so these caps bound
        # it rather than remove it. MemorySwapMax is the one that matters:
        # without a swap cap the footprint drains quietly into swap instead of
        # tripping anything (three watchers held 1.3 GB of swap for a 65 MB
        # resident set after 12 days). The in-process memory guard
        # (LLMLIBRARIAN_WATCH_RESTART_ABOVE_MB) is the gentle path; this is the
        # backstop. The hard cap stays generous so that turning image vision on
        # for a silo -- which also loads OpenCLIP, ~600 MB -- cannot start an
        # OOM-restart loop mid-ingest.
        "MemoryHigh=1536M",
        "MemoryMax=3G",
        "MemorySwapMax=512M",
        f"StandardOutput=append:{job.log_path}",
        f"StandardError=append:{stderr_path or job.log_path}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _resolve_silo_by_path(llmli_registry: dict[str, Any], path: Path) -> tuple[str | None, dict[str, Any] | None]:
    target = str(path.resolve())
    matches: list[tuple[str, dict[str, Any]]] = []
    for slug, data in llmli_registry.items():
        if not isinstance(data, dict):
            continue
        raw = data.get("path")
        if not raw:
            continue
        try:
            candidate = str(Path(str(raw)).resolve())
        except Exception:
            candidate = str(raw)
        if candidate == target:
            matches.append((str(slug), data))
    if not matches:
        return None, None
    return max(matches, key=lambda item: len(item[0]))


def _resolve_silo_by_hint(llmli_registry: dict[str, Any], hint: str | None) -> tuple[str | None, str | None]:
    """
    Resolve bookmark silo hint to a slug in llmli registry.

    Returns (slug, warning). warning is set for ambiguous hints.
    """
    raw = str(hint or "").strip()
    if not raw:
        return None, None
    if raw in llmli_registry:
        return raw, None

    lower = raw.lower()
    lower_slug = [slug for slug in llmli_registry.keys() if str(slug).lower() == lower]
    if len(lower_slug) == 1:
        return str(lower_slug[0]), None

    display_matches = []
    for slug, data in llmli_registry.items():
        if not isinstance(data, dict):
            continue
        display = str(data.get("display_name") or "")
        if display.lower() == lower:
            display_matches.append(str(slug))
    if len(display_matches) == 1:
        return display_matches[0], None
    if len(display_matches) > 1:
        return None, f"Ambiguous silo_hint '{raw}' matches multiple display names."

    prefix_matches = [str(slug) for slug in llmli_registry.keys() if str(slug).startswith(raw)]
    if len(prefix_matches) == 1:
        return prefix_matches[0], None
    if len(prefix_matches) > 1:
        return None, f"Ambiguous silo_hint prefix '{raw}' matches multiple slugs."
    return None, None


def _resolve_registry_source_path(llmli_registry: dict[str, Any], slug: str) -> Path | None:
    data = llmli_registry.get(slug)
    if not isinstance(data, dict):
        return None
    raw = data.get("path")
    if not raw:
        return None
    try:
        return Path(str(raw)).expanduser().resolve()
    except Exception:
        return None


def derive_watch_jobs(
    source_registry: dict[str, Any],
    llmli_registry: dict[str, Any],
    *,
    pal_home: Path,
    db_path: str | Path,
    manager: str,
) -> tuple[list[JobSpec], list[str]]:
    jobs: list[JobSpec] = []
    warnings: list[str] = []
    seen: set[str] = set()
    sources = source_registry.get("bookmarks") or source_registry.get("sources") or []
    for raw in sources:
        if not isinstance(raw, dict):
            continue
        path_value = raw.get("path")
        hint_value = raw.get("silo")

        path: Path | None = None
        path_exists = False
        if path_value:
            try:
                path = Path(str(path_value)).expanduser().resolve()
                path_exists = path.exists() and path.is_dir()
            except Exception:
                warnings.append(f"Skipping unreadable source path: {path_value}")
                continue

        slug_hint, hint_warning = _resolve_silo_by_hint(llmli_registry, str(hint_value) if hint_value else None)
        if hint_warning:
            warnings.append(hint_warning)
        slug_path = None
        if path is not None and path_exists:
            slug_path, _entry = _resolve_silo_by_path(llmli_registry, path)

        slug: str | None = None
        if slug_hint and slug_path and slug_hint != slug_path:
            warnings.append(
                f"Bookmark hint/path conflict for {path}: hint={slug_hint} path={slug_path}; using path match."
            )
            slug = slug_path
        else:
            slug = slug_hint or slug_path

        if not slug:
            if path is not None and not path_exists:
                warnings.append(f"Skipping missing source: {path}")
            elif path is not None:
                warnings.append(f"Skipping unindexed source: {path}")
            elif hint_value:
                warnings.append(f"Skipping bookmark with unresolved silo_hint: {hint_value}")
            continue

        canonical_path = _resolve_registry_source_path(llmli_registry, slug)
        if canonical_path is None:
            warnings.append(f"Skipping silo with missing registry path: {slug}")
            continue
        if not canonical_path.exists() or not canonical_path.is_dir():
            warnings.append(f"Skipping missing registry source for silo {slug}: {canonical_path}")
            continue

        if path is not None and path_exists and path != canonical_path:
            warnings.append(
                f"Bookmark path mismatch for silo {slug}: bookmark={path} registry={canonical_path}; using registry path."
            )
        if (path is None or not path_exists) and slug_hint:
            warnings.append(f"Bookmark path missing for silo {slug}; using registry path {canonical_path}.")

        if str(canonical_path) in seen:
            continue
        seen.add(str(canonical_path))

        service_name = desired_service_name(manager, slug)
        jobs.append(
            JobSpec(
                id=f"watch_silo:{slug}",
                kind="watch_silo",
                slug=slug,
                source_path=str(canonical_path),
                service_name=service_name,
                log_path=str(watch_log_path(pal_home, slug)),
                interval=SERVICE_INTERVAL_DEFAULT,
                debounce=SERVICE_DEBOUNCE_DEFAULT,
                enabled=True,
            )
        )
    jobs.sort(key=lambda item: item.slug)
    return jobs, warnings


def _run_command(cmd: list[str]) -> tuple[int, str]:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except Exception as exc:
        return 1, str(exc)
    output = (result.stdout or "").strip() or (result.stderr or "").strip()
    return int(result.returncode), output


class PlatformManager:
    def __init__(self, manager: str, home: Path | None = None) -> None:
        self.manager = manager
        self.home = home or Path.home()

    def service_dir(self) -> Path:
        if self.manager == "launchd":
            return launchd_agents_dir(self.home)
        if self.manager == "systemd":
            return systemd_user_dir(self.home)
        raise ValueError(f"Unsupported service manager: {self.manager}")

    def desired_path(self, slug: str) -> Path:
        return desired_service_path(self.manager, slug, self.home)

    def existing_service_paths(self) -> list[Path]:
        directory = self.service_dir()
        if not directory.exists():
            return []
        if self.manager == "launchd":
            return sorted(directory.glob(f"{SERVICE_PREFIX_LAUNCHD}*.plist"))
        return sorted(directory.glob(f"{SERVICE_PREFIX_SYSTEMD}*.service"))

    def write_service(
        self,
        job: JobSpec,
        *,
        python_executable: str,
        pal_path: str,
        workdir: str,
        env: dict[str, str] | None = None,
    ) -> Path:
        path = self.desired_path(job.slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        watch_log_dir(Path(env.get("PAL_HOME")) if env and env.get("PAL_HOME") else Path.home() / ".pal").mkdir(
            parents=True, exist_ok=True
        )
        stderr_path = str(watch_stderr_log_path(Path(env.get("PAL_HOME")) if env and env.get("PAL_HOME") else Path.home() / ".pal", job.slug))
        rotate_log_if_large(Path(job.log_path))
        rotate_log_if_large(Path(stderr_path))
        if self.manager == "launchd":
            payload = render_launchd_plist(
                job,
                python_executable=python_executable,
                pal_path=pal_path,
                workdir=workdir,
                env=env,
                stderr_path=stderr_path,
            )
        else:
            payload = render_systemd_unit(
                job,
                python_executable=python_executable,
                pal_path=pal_path,
                workdir=workdir,
                env=env,
                stderr_path=stderr_path,
            )
        path.write_text(payload, encoding="utf-8")
        return path

    def activate(self, job: JobSpec) -> tuple[bool, str | None]:
        path = self.desired_path(job.slug)
        if self.manager == "launchd":
            _run_command(["launchctl", "unload", str(path)])
            rc, out = _run_command(["launchctl", "load", str(path)])
            return rc == 0, out or None
        rc_reload, out_reload = _run_command(["systemctl", "--user", "daemon-reload"])
        if rc_reload != 0:
            return False, out_reload or None
        rc_enable, out_enable = _run_command(["systemctl", "--user", "enable", "--now", job.service_name])
        return rc_enable == 0, out_enable or None

    def deactivate_slug(self, slug: str) -> tuple[bool, str | None]:
        path = self.desired_path(slug)
        service_name = desired_service_name(self.manager, slug)
        if self.manager == "launchd":
            rc, out = _run_command(["launchctl", "unload", str(path)])
            return rc == 0 or not path.exists(), out or None
        _run_command(["systemctl", "--user", "disable", "--now", service_name])
        rc_reload, out_reload = _run_command(["systemctl", "--user", "daemon-reload"])
        return rc_reload == 0, out_reload or None

    def remove_service_path(self, path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def sync(
        self,
        jobs: list[JobSpec],
        *,
        python_executable: str,
        pal_path: str,
        workdir: str,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        # Deduplicate jobs by source_path: keep the longest slug (newest format with hash suffix)
        path_to_job: dict[str, JobSpec] = {}
        for job in jobs:
            if not job.enabled:
                continue
            path = str(Path(job.source_path).resolve())
            existing = path_to_job.get(path)
            if existing and len(job.slug) > len(existing.slug):
                path_to_job[path] = job
            elif not existing:
                path_to_job[path] = job
        desired = {job.slug: job for job in path_to_job.values()}
        written: list[str] = []
        activated: list[str] = []
        removed: list[str] = []
        errors: list[str] = []
        for job in desired.values():
            self.write_service(
                job,
                python_executable=python_executable,
                pal_path=pal_path,
                workdir=workdir,
                env=env,
            )
            written.append(job.service_name)
            ok, detail = self.activate(job)
            if ok:
                activated.append(job.service_name)
            elif detail:
                errors.append(f"{job.service_name}: {detail}")
            time.sleep(SERVICE_ACTIVATION_STAGGER_SECONDS)
        desired_paths = {self.desired_path(slug) for slug in desired.keys()}
        for path in self.existing_service_paths():
            if path in desired_paths:
                continue
            slug = path.stem.removeprefix(SERVICE_PREFIX_LAUNCHD)
            if self.manager == "systemd":
                slug = path.name.removeprefix(SERVICE_PREFIX_SYSTEMD).removesuffix(".service")
            self.deactivate_slug(slug)
            self.remove_service_path(path)
            removed.append(path.name)
        if self.manager == "systemd":
            rc_reload, out_reload = _run_command(["systemctl", "--user", "daemon-reload"])
            if rc_reload != 0 and out_reload:
                errors.append(out_reload)
        return {
            "written": written,
            "activated": activated,
            "removed": removed,
            "errors": errors,
        }

    def uninstall_all(self) -> dict[str, Any]:
        removed: list[str] = []
        errors: list[str] = []
        for path in self.existing_service_paths():
            slug = path.stem.removeprefix(SERVICE_PREFIX_LAUNCHD)
            if self.manager == "systemd":
                slug = path.name.removeprefix(SERVICE_PREFIX_SYSTEMD).removesuffix(".service")
            ok, detail = self.deactivate_slug(slug)
            if not ok and detail:
                errors.append(detail)
            self.remove_service_path(path)
            removed.append(path.name)
        if self.manager == "systemd":
            rc_reload, out_reload = _run_command(["systemctl", "--user", "daemon-reload"])
            if rc_reload != 0 and out_reload:
                errors.append(out_reload)
        return {"removed": removed, "errors": errors}
