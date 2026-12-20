"""Use the verified V8 release pairs selected by upstream setup-rusty-v8 CI.

Keep Cargo builds independent of the upstream package builder's private Python
API and its Bazel source-build default. The trust root stays in pinned Codex.
"""
import hashlib
from pathlib import Path
import re
import shutil
import tempfile
import time
import tomllib
from urllib.request import urlopen


def checksums(data: bytes) -> dict[str, str]:
    result = {}
    for line in data.decode("utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_.-]+)", line)
        if not match or match[2] in result:
            raise RuntimeError("Invalid or duplicate V8 checksum entry")
        result[match[2]] = match[1]
    return result


def has_checksum(path: Path, expected: str) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def verified_file(path: Path, expected: str, url: str) -> None:
    if has_checksum(path, expected):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the old file until a complete, verified replacement is ready.
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".partial", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        # Avoid stale GitHub redirects with expired release-asset signatures.
        with urlopen(f"{url}?cache_bust={time.time_ns()}", timeout=120) as response, temporary.open("wb") as output:
            shutil.copyfileobj(response, output)
        if not has_checksum(temporary, expected):
            raise RuntimeError(f"V8 checksum mismatch: {path.name}")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def cargo_env(source: Path, target: str, cache_root: Path, environ: dict) -> dict[str, str]:
    if environ.get("V8_FROM_SOURCE") in {"1", "true", "yes"}:
        return {}
    archive_override = environ.get("RUSTY_V8_ARCHIVE")
    binding_override = environ.get("RUSTY_V8_SRC_BINDING_PATH")
    if bool(archive_override) != bool(binding_override):
        raise RuntimeError("Set RUSTY_V8_ARCHIVE and RUSTY_V8_SRC_BINDING_PATH together.")
    if environ.get("RUSTY_V8_SKIP_DOWNLOAD") in {"1", "true", "yes"}:
        raise RuntimeError("Unset RUSTY_V8_SKIP_DOWNLOAD to link the selected archive.")
    if archive_override:
        return {}
    if not re.fullmatch(r"[a-z0-9_]+(?:-[a-z0-9_]+)+", target):
        raise RuntimeError(f"Invalid V8 target: {target}")

    lock = tomllib.loads((source / "codex-rs/Cargo.lock").read_text(encoding="utf-8"))
    versions = {entry["version"] for entry in lock["package"] if entry["name"] == "v8"}
    if len(versions) != 1 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", next(iter(versions))):
        raise RuntimeError("Expected exactly one resolved V8 version in Cargo.lock")
    version = versions.pop()
    profile = "ptrcomp_sandbox_release"
    archive_name = (f"rusty_v8_{profile}_{target}.lib.gz" if target.endswith("-pc-windows-msvc")
                    else f"librusty_v8_{profile}_{target}.a.gz")
    binding_name = f"src_binding_{profile}_{target}.rs"
    manifest_name = f"rusty_v8_{profile}_{target}.sha256"
    trusted = source / f"third_party/v8/rusty_v8_{version.replace('.', '_')}_release_manifests.sha256"
    pins = checksums(trusted.read_bytes())
    if manifest_name not in pins:
        raise RuntimeError(f"No pinned V8 release manifest for {target}")
    directory = cache_root / f"rusty-v8-{version}-{target}"
    url = f"https://github.com/openai/codex/releases/download/rusty-v8-v{version}"
    manifest = directory / manifest_name
    verified_file(manifest, pins[manifest_name], f"{url}/{manifest_name}")
    pair = checksums(manifest.read_bytes())
    if pair.keys() != {archive_name, binding_name}:
        raise RuntimeError("V8 release manifest must contain exactly the archive and matching binding")
    for name, digest in pair.items():
        verified_file(directory / name, digest, f"{url}/{name}")
    return {"RUSTY_V8_ARCHIVE": str(directory / archive_name),
            "RUSTY_V8_SRC_BINDING_PATH": str(directory / binding_name)}
