"""Exercise staging recovery using only disposable directories under project temp/."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from staging_lease import cleanup_abandoned, lease_subprocess_kwargs, leased_directory


def _command(mode: str, parent: Path) -> list[str]:
    return [sys.executable, "-B", str(Path(__file__).resolve()), mode, str(parent)]


def _wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for staging test process")
        time.sleep(0.02)


def _clean(parent: Path):
    cleanup_abandoned(parent, "stage-")
    cleanup_abandoned(parent, ".blob-")


def _holder(parent: Path, with_child: bool):
    with leased_directory(parent, "stage-") as stage, leased_directory(parent, ".blob-") as blob:
        (stage / "candidate").write_bytes(b"candidate")
        (blob / "pack").mkdir()
        (blob / "pack" / "payload").write_bytes(b"payload")
        if with_child:
            with lease_subprocess_kwargs(blob, stage, parent) as kwargs:
                child = subprocess.Popen(_command("child", parent), **kwargs)
            _wait_until((parent / "child-ready").is_file)
        (parent / "ready").touch()
        _wait_until((parent / "continue").is_file)
        if with_child:
            assert child.wait(timeout=5) == 0


def _crash(parent: Path, *, with_child: bool) -> tuple[Path, Path]:
    parent.mkdir()
    with subprocess.Popen(_command("holder-child" if with_child else "holder", parent)) as holder:
        try:
            _wait_until((parent / "ready").is_file)
            stage, = parent.glob("stage-*")
            blob, = parent.glob(".blob-*")
            # Try from two separate processes while the owner is still active.
            with subprocess.Popen(_command("clean", parent)) as other:
                _clean(parent)
                assert other.wait(timeout=5) == 0
            assert (stage / "candidate").read_bytes() == b"candidate"
            assert (blob / "pack" / "payload").read_bytes() == b"payload"
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)
    return stage, blob


def _test_recovery(parent: Path):
    stage, blob = _crash(parent, with_child=False)
    with subprocess.Popen(_command("clean", parent)) as other:
        _clean(parent)
        assert other.wait(timeout=5) == 0
    assert not stage.exists() and not blob.exists()


def _test_child_retains_both_leases(parent: Path):
    stage, blob = _crash(parent, with_child=True)
    try:
        _clean(parent)
        assert (stage / "candidate").is_file()
        assert (blob / "pack" / "payload").is_file()
    finally:
        (parent / "continue").touch()

    def reclaimed():
        _clean(parent)
        return not stage.exists() and not blob.exists()

    _wait_until(reclaimed)


def _link_directory(link: Path, target: Path):
    if os.name == "nt":
        # Junctions don't require Windows Developer Mode or elevation.
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _test_unowned_and_unsafe_preserved(parent: Path):
    stage, blob = _crash(parent, with_child=False)
    old_stage = parent / f"stage-{uuid4().hex}"
    old_stage.mkdir()
    (old_stage / "user-file").write_bytes(b"keep")
    fake = parent / f"stage-{uuid4().hex}"
    fake.mkdir()
    (fake / ".modelledger-lease").write_bytes(b"corrupt")

    # Copy a real marker with the same basename into a different directory.
    clone_parent = parent / "clone"
    clone = clone_parent / stage.name
    clone.mkdir(parents=True)
    shutil.copyfile(stage / ".modelledger-lease", clone / ".modelledger-lease")
    _clean(clone_parent)
    assert clone.is_dir()

    # A matching prefix at a link, a link inside staging and a linked marker
    # must each preserve all data, including entries unrelated to the link.
    alias = parent / f"stage-{uuid4().hex}"
    _link_directory(alias, old_stage)
    _link_directory(stage / "external", old_stage)
    os.link(blob / ".modelledger-lease", parent / "external-marker")
    _clean(parent)
    _clean(alias)
    assert alias.is_dir() and old_stage.is_dir() and fake.is_dir()
    assert (stage / "candidate").read_bytes() == b"candidate"
    assert (blob / "pack" / "payload").read_bytes() == b"payload"
    assert (old_stage / "user-file").read_bytes() == b"keep"


def _test_normal_exit(parent: Path):
    parent.mkdir()
    for prefix in ("stage-", ".blob-", ".gitstore-init-"):
        with leased_directory(parent, prefix) as staging:
            nested = staging / "nested"
            nested.mkdir()
            (nested / "bytes").write_bytes(b"test")
            cleanup_abandoned(parent, prefix)
            assert nested.is_dir()
        assert not staging.exists()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        mode, raw_parent = sys.argv[1:]
        parent = Path(raw_parent)
        if mode in ("holder", "holder-child"):
            _holder(parent, with_child=mode == "holder-child")
        elif mode == "child":
            (parent / "child-ready").touch()
            _wait_until((parent / "continue").is_file)
        else:
            assert mode == "clean"
            _clean(parent)
    else:
        (ROOT / "temp").mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="verify-staging-", dir=ROOT / "temp") as temporary:
            sandbox = Path(temporary)
            _test_normal_exit(sandbox / "normal")
            _test_recovery(sandbox / "crash")
            _test_child_retains_both_leases(sandbox / "inherited")
            _test_unowned_and_unsafe_preserved(sandbox / "unsafe")
        print("Staging lease verification passed")
