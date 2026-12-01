"""Assemble prebuilt npm runtime files without compiling the standalone executor."""
import json
from pathlib import Path
import shutil
import stat


def binary_paths(spec):
    files = {"codex": f"bin/codex{spec.exe_suffix}",
             "codex-code-mode-host": f"bin/codex-code-mode-host{spec.exe_suffix}"}
    if spec.is_windows:
        files.update({name: f"codex-resources/{name}.exe" for name in
                      ("codex-command-runner", "codex-windows-sandbox-setup")})
    if spec.is_linux:
        files["bwrap"] = "codex-resources/bwrap"
    return files


def metadata(version, spec):
    return {"layoutVersion": 1, "version": version, "target": spec.target,
            "variant": "codex", "entrypoint": f"bin/codex{spec.exe_suffix}",
            "resourcesDir": "codex-resources", "pathDir": "codex-path"}


def assemble(package, version, spec, output_dir, rg_bin):
    """Keep upstream's resource layout; the CLI supplies `codux exec-server`."""
    inputs = {relative: output_dir / f"{name}{spec.exe_suffix}"
              for name, relative in binary_paths(spec).items()}
    inputs[f"codex-path/{spec.rg_name}"] = Path(rg_bin)
    for relative, source in inputs.items():
        if not source.is_file() or source.is_symlink():
            raise ValueError(f"Missing or unsafe prebuilt package input: {relative}")
    if package.exists() and (not package.is_dir() or any(package.iterdir())):
        raise ValueError(f"Package output is not empty: {package}")
    for directory in ("bin", "codex-resources", "codex-path"):
        (package / directory).mkdir(parents=True, exist_ok=True)
    for relative, source in inputs.items():
        destination = package / relative
        shutil.copyfile(source, destination)
        if not spec.is_windows:
            destination.chmod(destination.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    (package / "codex-package.json").write_text(
        json.dumps(metadata(version, spec), indent=2) + "\n", encoding="utf-8")
    validate(package, version, spec)


def validate(package, version, spec):
    if json.loads((package / "codex-package.json").read_bytes()) != metadata(version, spec):
        raise ValueError("Package metadata differs from the npm runtime layout")
    for relative in [*binary_paths(spec).values(), f"codex-path/{spec.rg_name}"]:
        path = package / relative
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing or unsafe package file: {relative}")
        if not spec.is_windows and not path.stat().st_mode & stat.S_IXUSR:
            raise ValueError(f"Package file is not executable: {relative}")
    if list((package / "bin").glob("codex-exec-server*")):
        raise ValueError("The standalone executor must not be bundled")
