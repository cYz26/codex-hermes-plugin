"""Materialize immutable read-only skill snapshots for host skill discovery."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

from .config import Settings
from .policy import published_resource
from .quality import proof_valid
from .store import atomic_json, digest

MANIFEST_NAME = ".hermes-learning-managed-skills.json"
_SKILL_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
_VERSION_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")


def export_root(settings: Settings) -> Path:
    return settings.state / "published-skills"


def snapshots_root(settings: Settings) -> Path:
    return export_root(settings) / "snapshots"


def catalog_root(settings: Settings) -> Path:
    return export_root(settings) / "catalog"


def external_snapshots_root(settings: Settings) -> Path:
    return export_root(settings) / "external-snapshots"


def readonly_agents_view_root(settings: Settings) -> Path:
    return export_root(settings) / "readonly-agents-view"


def list_readonly_view_skills(settings: Settings) -> set[str]:
    view = readonly_agents_view_root(settings)
    if not view.is_dir() or view.is_symlink():
        return set()
    return {entry.name for entry in view.iterdir()
            if not entry.name.startswith(".") and (entry.is_dir() or entry.is_symlink())}


def _swap_symlink(link_path: Path, target: Path | str) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    temp = link_path.with_name(f".{link_path.name}.{uuid.uuid4().hex}.tmp")
    temp.symlink_to(target, target_is_directory=True)
    temp.replace(link_path)


def _remove_readonly_tree(root: Path) -> None:
    if root.is_symlink() or not root.exists():
        root.unlink(missing_ok=True)
        return
    uid = os.getuid()
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        cur_path = Path(current)
        if cur_path.lstat().st_uid == uid:
            cur_path.chmod(0o700)
        for name in files:
            fp = cur_path / name
            if not fp.is_symlink() and fp.lstat().st_uid == uid:
                fp.chmod(0o600)
    shutil.rmtree(root)


def _snapshot_intact(snapshot_dir: Path, files: dict[str, str]) -> bool:
    if snapshot_dir.is_symlink() or not snapshot_dir.is_dir():
        return False
    observed = {}
    for path in sorted(snapshot_dir.rglob("*")):
        if path.is_symlink():
            return False
        if path.is_file():
            rel = str(path.relative_to(snapshot_dir))
            observed[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return observed == files and "SKILL.md" in observed


def materialize_snapshot(snapshots_dir: Path, version: str, source_root: Path, files: dict[str, str]) -> Path:
    if not _VERSION_RE.fullmatch(version):
        raise ValueError("Invalid skill artifact version")
    target = snapshots_dir / version
    if _snapshot_intact(target, files):
        return target
    if target.exists() or target.is_symlink():
        _remove_readonly_tree(target)
    snapshots_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    source_resolved = source_root.resolve()
    stage = Path(tempfile.mkdtemp(prefix=f".snap-{version[:12]}-", dir=snapshots_dir))
    try:
        stage.chmod(0o755)
        for relative, expected_sha in sorted(files.items()):
            src = source_resolved / relative
            if src.is_symlink() or not src.resolve().is_relative_to(source_resolved) or not src.is_file():
                raise ValueError("Published resource escapes its source snapshot")
            raw = src.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected_sha:
                raise ValueError("Published resource checksum mismatch")
            dst = stage / relative
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            if not dst.parent.resolve().is_relative_to(stage.resolve()):
                raise ValueError("Published resource path escapes stage")
            dst.write_bytes(raw)
            dst.chmod(0o444)
        for current, dirs, _ in os.walk(stage, topdown=False, followlinks=False):
            cur = Path(current)
            if cur != stage:
                cur.chmod(0o555)
        stage.replace(target)
        target.chmod(0o555)
    except BaseException:
        if stage.exists():
            _remove_readonly_tree(stage)
        raise
    return target


def eligible_publications(settings: Settings, store) -> dict[str, dict]:
    from .enterprise import MODE, boundary, is_trusted_local
    trusted_local = is_trusted_local(settings.data_policy)
    active = boundary(settings.data_policy)
    if settings.data_policy.get("mode") == MODE and not active:
        return {}
    active_id = active["id"] if active else None
    publications = store.get("publications-v1", {})
    if not isinstance(publications, dict):
        return {}
    attestations = store.get("semantic-skill-attestations", {})
    withheld = set()
    revoked = set()
    try:
        withheld = {(row[0], row[1]) for row in store.db.execute("SELECT name,version FROM withheld_versions")}
    except sqlite3.OperationalError:
        pass
    try:
        revoked = {row[0] for row in store.db.execute("SELECT name FROM shared_skill_removals")}
    except sqlite3.OperationalError:
        pass

    eligible: dict[str, dict] = {}
    for name, record in sorted(publications.items()):
        if not isinstance(name, str) or not _SKILL_NAME.fullmatch(name) or name.startswith(".") or name in revoked:
            continue
        if not isinstance(record, dict):
            continue
        check = record.get("check", {})
        audience = check.get("audience", "public")
        required = check.get("boundary_id") or attestations.get(name, {}).get("boundary_id")
        if not trusted_local and (audience == "enterprise" or required):
            if not active_id or required != active_id:
                continue
        artifact = record.get("artifact", {})
        version = artifact.get("version")
        files = artifact.get("files", {})
        resource_dir = artifact.get("resource_dir")
        if (not isinstance(version, str) or not _VERSION_RE.fullmatch(version)
                or not isinstance(files, dict) or "SKILL.md" not in files
                or not isinstance(resource_dir, str) or not Path(resource_dir).is_dir()):
            continue
        if (name, version) in withheld:
            continue
        if settings.quality_checks:
            proof = store.get("quality:" + digest([name, version]), {})
            try:
                if any(Path(rel).suffix in {".py", ".sh"}
                       and not proof_valid(published_resource(record, rel), proof) for rel in files):
                    continue
            except (OSError, ValueError):
                continue
        eligible[name] = {
            "name": name,
            "version": version,
            "files": files,
            "resource_dir": Path(resource_dir),
            "audience": "enterprise" if (audience == "enterprise" or required) else "public",
            "boundary_id": required,
        }
    return eligible


def _load_manifest(skills_dir: Path) -> dict:
    manifest_path = skills_dir / MANIFEST_NAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_managed_symlink(entry: Path, settings: Settings) -> bool:
    if not entry.is_symlink():
        return False
    try:
        target = entry.resolve()
        # A formerly managed name may have been replaced by a user-owned link.
        return target.parent == snapshots_root(settings).resolve() and bool(_VERSION_RE.fullmatch(target.name))
    except (OSError, RuntimeError):
        return False


def _is_managed_external_symlink(entry: Path, settings: Settings) -> bool:
    if not entry.is_symlink():
        return False
    try:
        target = entry.resolve()
        return target.parent == external_snapshots_root(settings).resolve() and bool(_VERSION_RE.fullmatch(target.name))
    except (OSError, RuntimeError):
        return False


def _collect_tree_files(source_root: Path) -> dict[str, str]:
    resolved = source_root.resolve()
    files: dict[str, str] = {}
    for current, dirs, names in os.walk(resolved, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in {".git", "__pycache__", "node_modules"})
        cur = Path(current)
        for fname in sorted(names):
            fp = cur / fname
            if fp.is_symlink() or not fp.is_file():
                continue
            rel = fp.relative_to(resolved).as_posix()
            files[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()
    return files


def _tree_stat_signature(source_root: Path) -> list:
    resolved = source_root.resolve()
    sig = []
    for current, dirs, names in os.walk(resolved, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in {".git", "__pycache__", "node_modules"})
        cur = Path(current)
        for fname in sorted(names):
            fp = cur / fname
            if fp.is_symlink():
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            if os.path.isfile(fp):
                sig.append([fp.relative_to(resolved).as_posix(), st.st_mtime_ns, st.st_size])
    return sig


def _bundled_skill_names(skills_root: Path) -> set[str]:
    manifest = skills_root / ".bundled_manifest"
    if not manifest.is_file() or manifest.is_symlink():
        return set()
    names: set[str] = set()
    for line in manifest.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            names.add(stripped.split(":", 1)[0].strip())
    return names


def _discover_hermes_native_skills(hermes_home: Path, *, exclude: set[str]) -> dict[str, Path]:
    skills_root = hermes_home / "skills"
    if not skills_root.is_dir() or skills_root.is_symlink():
        return {}
    bundled = _bundled_skill_names(skills_root)
    usage_path = skills_root / ".usage.json"
    usage = {}
    if usage_path.is_file() and not usage_path.is_symlink():
        try:
            loaded = json.loads(usage_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                usage = loaded
        except (OSError, ValueError):
            usage = {}
    discovered: dict[str, Path] = {}
    skip_dirs = {".archive", ".curator_backups", ".hub", ".locks", "node_modules", ".git"}
    for current, dirs, names in os.walk(skills_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not (Path(current) / d).is_symlink())
        if "SKILL.md" not in names:
            continue
        skill_dir = Path(current)
        if skill_dir == skills_root:
            continue
        name = skill_dir.name
        dirs[:] = []
        if not _SKILL_NAME.fullmatch(name) or name in exclude or name in bundled:
            continue
        rel = skill_dir.relative_to(skills_root).as_posix()
        rec = usage.get(name) if isinstance(usage.get(name), dict) else usage.get(rel)
        created_by = rec.get("created_by") if isinstance(rec, dict) else None
        if created_by not in {"agent", "learn"}:
            continue
        discovered[name] = skill_dir
    return discovered


def _sync_hermes_native_skills(settings: Settings, *, reserved: set[str], dry_run: bool) -> dict:
    hermes_home = settings.hermes_native_home
    if hermes_home is None or not hermes_home.is_dir():
        return {"enabled": False, "projected": [], "versions": {}}
    discovered = _discover_hermes_native_skills(hermes_home, exclude=reserved)
    ext_snaps = external_snapshots_root(settings)
    versions: dict[str, str] = {}
    materialized: dict[str, Path] = {}
    for name, src_dir in sorted(discovered.items()):
        files = _collect_tree_files(src_dir)
        if "SKILL.md" not in files:
            continue
        ver = "hermes-" + digest({"name": name, "files": files})[:32]
        versions[name] = ver
        if not dry_run:
            materialized[name] = materialize_snapshot(ext_snaps, ver, src_dir, files)
    projected_targets = [d for d in (settings.codex_skills_dir, settings.claude_skills_dir) if d is not None]
    shadowed: dict[str, str] = {}
    removed: list[str] = []
    for skills_dir in projected_targets:
        if skills_dir.is_symlink() or (skills_dir.exists() and not skills_dir.is_dir()):
            continue
        for name, snap in sorted(materialized.items()):
            entry = skills_dir / name
            if (entry.exists() or entry.is_symlink()) and not _is_managed_external_symlink(entry, settings):
                shadowed[name] = "unmanaged_host_entry"
                continue
            if not dry_run:
                if not entry.is_symlink() or Path(os.readlink(entry)) != snap.resolve():
                    _swap_symlink(entry, snap.resolve())
        if skills_dir.is_dir():
            for entry in sorted(skills_dir.iterdir()):
                if entry.name not in versions and _is_managed_external_symlink(entry, settings):
                    if not dry_run:
                        entry.unlink(missing_ok=True)
                    removed.append(entry.name)
    return {"enabled": True, "source_home": str(hermes_home), "projected": sorted(versions),
            "versions": versions, "shadowed": shadowed, "removed": sorted(set(removed))}


def _sync_readonly_agents_view(settings: Settings, *, keep_external_versions: set[str], dry_run: bool) -> dict:
    agents_dir = settings.codex_skills_dir
    view_dir = readonly_agents_view_root(settings)
    ext_snaps = external_snapshots_root(settings)
    if agents_dir is None or not agents_dir.is_dir() or agents_dir.is_symlink():
        return {"enabled": False, "directory": str(view_dir), "skills": []}
    cache_path = export_root(settings) / "external-fingerprints.json"
    prev_cache = {}
    if cache_path.is_file() and not cache_path.is_symlink():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev_cache = loaded
        except (OSError, ValueError):
            prev_cache = {}
    new_cache: dict[str, dict] = {}
    links: dict[str, Path] = {}
    used_ext_versions = set(keep_external_versions)
    snaps_resolved = snapshots_root(settings).resolve()
    ext_resolved = ext_snaps.resolve()
    for entry in sorted(agents_dir.iterdir()):
        name = entry.name
        if name.startswith(".") or not _SKILL_NAME.fullmatch(name):
            continue
        if entry.is_symlink():
            try:
                resolved = entry.resolve(strict=True)
            except OSError:
                continue
            if not (resolved / "SKILL.md").is_file():
                continue
            if resolved.is_relative_to(snaps_resolved) or resolved.is_relative_to(ext_resolved):
                links[name] = resolved
                if resolved.is_relative_to(ext_resolved):
                    used_ext_versions.add(resolved.name)
                continue
            src_dir = resolved
        elif entry.is_dir() and (entry / "SKILL.md").is_file():
            src_dir = entry
        else:
            continue
        sig = _tree_stat_signature(src_dir)
        cached = prev_cache.get(name)
        if (isinstance(cached, dict) and cached.get("sig") == sig
                and isinstance(cached.get("version"), str)
                and (ext_snaps / cached["version"] / "SKILL.md").is_file()):
            ver = cached["version"]
            snap = (ext_snaps / ver).resolve()
            new_cache[name] = cached
        else:
            files = _collect_tree_files(src_dir)
            if "SKILL.md" not in files:
                continue
            ver = "ext-" + digest({"name": name, "files": files})[:32]
            snap = (ext_snaps / ver).resolve()
            if not dry_run:
                snap = materialize_snapshot(ext_snaps, ver, src_dir, files).resolve()
            new_cache[name] = {"sig": sig, "version": ver}
        used_ext_versions.add(ver)
        links[name] = snap
    if not dry_run:
        view_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        for existing in sorted(view_dir.iterdir()):
            if existing.name not in links:
                if existing.is_symlink():
                    existing.unlink(missing_ok=True)
                elif existing.is_dir():
                    _remove_readonly_tree(existing)
        for name, target in sorted(links.items()):
            link = view_dir / name
            if not link.is_symlink() or Path(os.readlink(link)) != target:
                _swap_symlink(link, target)
        if ext_snaps.is_dir() and not ext_snaps.is_symlink():
            for child in sorted(ext_snaps.iterdir()):
                if child.name.startswith("."):
                    continue
                if child.name not in used_ext_versions:
                    _remove_readonly_tree(child)
        atomic_json(cache_path, new_cache)
    return {"enabled": True, "directory": str(view_dir), "skills": sorted(links), "count": len(links)}


def _host_projection(settings: Settings, skills_dir: Path, eligible: dict, *, dry_run: bool) -> dict:
    result = {"directory": str(skills_dir), "projected_skills": [], "shadowed": {}, "removed": []}
    if skills_dir.is_symlink() or (skills_dir.exists() and not skills_dir.is_dir()):
        result["shadowed"] = dict.fromkeys(eligible, "unmanaged_host_directory")
        return result
    manifest = _load_manifest(skills_dir)
    owner = str(settings.home.resolve())
    manifest_home = manifest.get("home")
    same_owner = manifest.get("owner") == "hermes-learning" and manifest_home == owner
    if (manifest.get("owner") == "hermes-learning" and not same_owner
            and isinstance(manifest_home, str) and Path(manifest_home).is_dir()):
        result["shadowed"] = dict.fromkeys(eligible, "owned_by_other_learning_home")
        return result

    projected = {}
    for name, info in sorted(eligible.items()):
        entry = skills_dir / name
        if (entry.exists() or entry.is_symlink()) and not _is_managed_symlink(entry, settings):
            result["shadowed"][name] = "unmanaged_host_entry"
            continue
        target = (snapshots_root(settings) / info["version"]).resolve()
        if not dry_run:
            if entry.is_symlink():
                if Path(os.readlink(entry)) != target:
                    _swap_symlink(entry, target)
            else:
                skills_dir.mkdir(parents=True, exist_ok=True)
                try:
                    entry.symlink_to(target, target_is_directory=True)
                except FileExistsError:
                    result["shadowed"][name] = "unmanaged_host_entry"
                    continue
        projected[name] = {"version": info["version"], "snapshot": str(target), "audience": info["audience"]}
    result["projected_skills"] = sorted(projected)
    if skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir()):
            if entry.name not in eligible and _is_managed_symlink(entry, settings):
                if not dry_run:
                    entry.unlink(missing_ok=True)
                result["removed"].append(entry.name)
    if not dry_run:
        path = skills_dir / MANIFEST_NAME
        updated = {"schema": 1, "owner": "hermes-learning", "home": owner,
                   "catalog_dir": str(catalog_root(settings).resolve()), "skills": projected}
        if projected and updated != {key: manifest.get(key) for key in updated}:
            atomic_json(path, {**updated, "updated_at": time.time()})
        elif not projected and same_owner and path.is_file():
            path.unlink(missing_ok=True)
    return result


def sync_published_skills(settings: Settings, store, *, dry_run: bool = False) -> dict:
    enabled = bool(settings.native_skill_projection and settings.checked_publication)
    eligible = eligible_publications(settings, store) if enabled else {}
    root = export_root(settings)
    snaps = snapshots_root(settings)
    cat = catalog_root(settings)
    if dry_run:
        return _projection_summary(settings, enabled, eligible, dry_run=True)

    materialized: dict[str, Path] = {}
    if enabled and eligible:
        root.mkdir(parents=True, exist_ok=True, mode=0o755)
        snaps.mkdir(parents=True, exist_ok=True, mode=0o755)
        cat.mkdir(parents=True, exist_ok=True, mode=0o755)
        for name, info in list(eligible.items()):
            try:
                snap = materialize_snapshot(snaps, info["version"], info["resource_dir"], info["files"])
                materialized[name] = snap
            except (OSError, ValueError):
                eligible.pop(name, None)

    if cat.is_dir() and not cat.is_symlink():
        for entry in sorted(cat.iterdir()):
            if entry.name not in materialized:
                if entry.is_symlink():
                    entry.unlink(missing_ok=True)
                elif entry.is_dir():
                    _remove_readonly_tree(entry)
        for name, snap in sorted(materialized.items()):
            rel_target = Path("..") / "snapshots" / snap.name
            link = cat / name
            if not link.is_symlink() or Path(os.readlink(link)) != rel_target:
                _swap_symlink(link, rel_target)
    elif materialized:
        cat.mkdir(parents=True, exist_ok=True, mode=0o755)
        for name, snap in sorted(materialized.items()):
            _swap_symlink(cat / name, Path("..") / "snapshots" / snap.name)

    summary = _projection_summary(settings, enabled, eligible, dry_run=False)
    if settings.hermes_native_home is not None:
        hermes_native = _sync_hermes_native_skills(settings, reserved=set(eligible), dry_run=False)
        readonly_view = _sync_readonly_agents_view(
            settings, keep_external_versions=set(hermes_native.get("versions", {}).values()), dry_run=False)
        summary["hermes_native_skills"] = hermes_native
        summary["readonly_agents_view"] = readonly_view
    active_versions = set(summary["versions"].values())
    if snaps.is_dir() and not snaps.is_symlink():
        for child in sorted(snaps.iterdir()):
            if child.name.startswith("."):
                continue
            if child.name not in active_versions:
                _remove_readonly_tree(child)

    summary["updated_at"] = time.time()
    if hasattr(store, "set"):
        try:
            store.set("native-skill-projection", summary)
        except sqlite3.OperationalError:
            pass
    return summary


def _projection_summary(settings, enabled, eligible, *, dry_run):
    codex = (_host_projection(settings, settings.codex_skills_dir, eligible, dry_run=dry_run)
             if settings.codex_skills_dir else {"projected_skills": sorted(eligible), "shadowed": {}, "removed": []})
    claude = (_host_projection(settings, settings.claude_skills_dir, eligible, dry_run=dry_run)
              if settings.claude_skills_dir else None)
    versions = {name: info["version"] for name, info in eligible.items()}
    return {**codex, "enabled": enabled, "catalog_dir": str(catalog_root(settings)),
            "codex_skills_dir": str(settings.codex_skills_dir) if settings.codex_skills_dir else None,
            "claude": claude, "catalog_skills": sorted(versions), "versions": versions,
            **({"dry_run": True} if dry_run else {})}


def projection_status(settings: Settings, store) -> dict:
    recorded = store.get("native-skill-projection") or _projection_summary(
        settings, bool(settings.native_skill_projection and settings.checked_publication), {}, dry_run=True)
    status = {**recorded, "catalog_exists": catalog_root(settings).is_dir()}
    for executor, directory in (("codex", settings.codex_skills_dir), ("claude", settings.claude_skills_dir)):
        links = []
        if directory and directory.is_dir() and not directory.is_symlink():
            links = sorted(entry.name for entry in directory.iterdir()
                           if _is_managed_symlink(entry, settings) and entry.exists())
        status[f"live_{executor}_symlinks"] = links
    return status


def configure_hermes_external_dir(settings: Settings, profile_home: Path, *, apply: bool = False) -> dict:
    profile_resolved = profile_home.expanduser().resolve()
    if profile_resolved == settings.home.resolve():
        raise ValueError("Do not mount published external_dirs back into the learning owner home")
    config_path = profile_resolved / "config.yaml"
    if not config_path.is_file() or config_path.is_symlink():
        raise FileNotFoundError(f"Hermes config.yaml not found at {config_path}")
    target_dir = str(catalog_root(settings).resolve())
    backup_dir = profile_resolved / "backups"
    sys_path_added = False
    if str(settings.source) not in os.sys.path and settings.source.is_dir():
        os.sys.path.insert(0, str(settings.source))
        sys_path_added = True
    try:
        try:
            import hermes_yaml as yaml
            from hermes_cli.config import atomic_config_write
        except ImportError:
            import subprocess
            if not settings.interpreter.is_file():
                raise
            helper = (
                "import json, pathlib, shutil, sys, time\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import hermes_yaml as yaml\n"
                "from hermes_cli.config import atomic_config_write\n"
                "config_path = pathlib.Path(sys.argv[2])\n"
                "target_dir = sys.argv[3]\n"
                "apply = sys.argv[4] == '1'\n"
                "parsed = yaml.safe_load(config_path.read_text(encoding='utf-8')) or {}\n"
                "if not isinstance(parsed, dict): raise ValueError('Hermes config.yaml root must be a mapping')\n"
                "skills_cfg = dict(parsed.get('skills') or {})\n"
                "existing = list(skills_cfg.get('external_dirs') or [])\n"
                "if not isinstance(existing, list) or any(not isinstance(x, str) for x in existing):\n"
                "    raise ValueError('skills.external_dirs must be a list of path strings')\n"
                "already = any(pathlib.Path(x).expanduser().resolve() == pathlib.Path(target_dir) for x in existing if x)\n"
                "updated_dirs = existing if already else [*existing, target_dir]\n"
                "out = {'profile': str(config_path.parent), 'config': str(config_path), 'catalog_dir': target_dir,\n"
                "       'already_configured': already, 'external_dirs': updated_dirs, 'applied': False, 'backup': None}\n"
                "if apply and not already:\n"
                "    bdir = config_path.parent / 'backups'\n"
                "    bdir.mkdir(parents=True, exist_ok=True, mode=0o700)\n"
                "    bpath = bdir / f'config.yaml.pre-hermes-projection-{int(time.time())}'\n"
                "    shutil.copy2(config_path, bpath); bpath.chmod(0o600)\n"
                "    atomic_config_write(config_path, {**parsed, 'skills': {**skills_cfg, 'external_dirs': updated_dirs}})\n"
                "    out.update(applied=True, backup=str(bpath))\n"
                "print(json.dumps(out, ensure_ascii=False))\n"
            )
            proc = subprocess.run(
                [str(settings.interpreter), "-I", "-B", "-c", helper,
                 str(settings.source), str(config_path), target_dir, "1" if apply else "0"],
                capture_output=True, text=True, check=True, timeout=15,
            )
            return json.loads(proc.stdout)
        raw = config_path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw) or {}
        if not isinstance(parsed, dict):
            raise ValueError("Hermes config.yaml root must be a mapping")
        skills_cfg = dict(parsed.get("skills") or {})
        existing = list(skills_cfg.get("external_dirs") or [])
        if not isinstance(existing, list) or any(not isinstance(item, str) for item in existing):
            raise ValueError("skills.external_dirs must be a list of path strings")
        already_present = any(Path(item).expanduser().resolve() == Path(target_dir) for item in existing if item)
        updated_dirs = existing if already_present else [*existing, target_dir]
        result = {
            "profile": str(profile_resolved),
            "config": str(config_path),
            "catalog_dir": target_dir,
            "already_configured": already_present,
            "external_dirs": updated_dirs,
            "applied": False,
            "backup": None,
        }
        if not apply or already_present:
            return result
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup_path = backup_dir / f"config.yaml.pre-hermes-projection-{int(time.time())}"
        shutil.copy2(config_path, backup_path)
        backup_path.chmod(0o600)
        updated_cfg = {**parsed, "skills": {**skills_cfg, "external_dirs": updated_dirs}}
        atomic_config_write(config_path, updated_cfg)
        return {**result, "applied": True, "backup": str(backup_path)}
    finally:
        if sys_path_added:
            try:
                os.sys.path.remove(str(settings.source))
            except ValueError:
                pass
