"""User-installed, hash-pinned pure Python wheels for desktop Hindsight memory."""
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

from hermes_constants import get_default_hermes_root


INSTALL_HINT = "请运行 hermes memory install hindsight 安装外部记忆组件，然后重启 Hermes。"


_INSTALL_LOCK = threading.local()


def extension_dir() -> Path:
    return get_default_hermes_root() / "extensions" / "hindsight"


def _wheel_lock() -> dict:
    return json.loads(Path(__file__).with_name("hindsight-wheels.json").read_text(encoding="utf-8-sig"))


def _verified_paths(folder: Path, lock: dict) -> list[Path]:
    import csv
    import io
    from zipfile import ZipFile

    if {file.name for file in folder.iterdir()} != set(lock):
        raise ValueError("Hindsight 扩展文件与版本清单不符")
    wheels = []
    for name, artifact in lock.items():
        wheel = folder / name
        if not name.endswith("-py3-none-any.whl") or wheel.is_symlink():
            raise ValueError(f"不支持的 Hindsight 扩展文件：{name}")
        if wheel.stat().st_size != artifact["size"]:
            raise ValueError(f"Hindsight 扩展长度不符：{name}")
        with wheel.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != artifact["sha256"]:
                raise ValueError(f"Hindsight 扩展校验失败：{name}")
        if str(wheel) not in sys.path:
            with ZipFile(wheel) as archive:
                record, = (p for p in archive.namelist() if p.endswith(".dist-info/RECORD"))
                with archive.open(record) as data:
                    roots = {row[0].split("/", 1)[0].removesuffix(".py") for row in
                             csv.reader(io.TextIOWrapper(data, encoding="utf-8", newline=""))}
            for root in roots:
                spec = importlib.util.find_spec(root) if root.isidentifier() else None
                if spec is not None and not Path(spec.origin or "").is_relative_to(extension_dir()):
                    raise ValueError(f"Hindsight 扩展与现有 Python 模块重名：{root}")
        wheels.append(wheel)
    return wheels


def activate() -> bool:
    folder = extension_dir()
    if not folder.exists():
        return False
    try:
        wheels = _verified_paths(folder, _wheel_lock())
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning("%s。%s", exc, INSTALL_HINT)
        return False
    for wheel in wheels:
        if str(wheel) not in sys.path:
            sys.path.append(str(wheel))
    return True


def install() -> None:
    from urllib.request import urlopen

    folder = extension_dir()
    lock = _wheel_lock()
    from hermes_cli.auth import _file_lock

    with _file_lock(folder.parent / ".hindsight-install.lock", _INSTALL_LOCK, 120, "另一个 Hindsight 安装操作仍在运行"):
        previous = folder.with_name(".hindsight-previous")
        if previous.exists() and not folder.exists():
            previous.rename(folder)
        if folder.is_symlink():
            raise ValueError(f"Hindsight 扩展目录不能是符号链接：{folder}")
        if folder.exists():
            try:
                _verified_paths(folder, lock)
            except (ValueError, FileNotFoundError):
                pass  # Replace an incomplete install or a previous release's lock.
            else:
                if previous.is_dir():
                    shutil.rmtree(previous)
                return
        with tempfile.TemporaryDirectory(dir=folder.parent) as scratch:
            stage = Path(scratch) / "hindsight"
            stage.mkdir()
            for name, artifact in lock.items():
                with urlopen(artifact["url"], timeout=45) as response:
                    data = response.read(artifact["size"] + 1)
                if len(data) != artifact["size"]:
                    raise ValueError(f"Hindsight 下载长度不符：{name}")
                with (stage / name).open("wb") as out:
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
            _verified_paths(stage, lock)
            if previous.is_dir():
                shutil.rmtree(previous)
            if folder.exists():
                folder.rename(previous)
            try:
                stage.rename(folder)
            except OSError:
                if previous.exists():
                    previous.rename(folder)
                raise
            if previous.exists():
                shutil.rmtree(previous)
