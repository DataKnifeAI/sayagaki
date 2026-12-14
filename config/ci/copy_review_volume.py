"""Copy review state onto the shared claim without chmod on the NFS mount root."""

from __future__ import annotations

import os
import pathlib
import shutil
import sys


def copy_tree(src: pathlib.Path, dst: pathlib.Path) -> None:
    if src.name == "lost+found":
        return
    if src.is_symlink():
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        os.symlink(os.readlink(src), dst)
        return
    if src.is_dir():
        dst.mkdir(exist_ok=True)
        for child in src.iterdir():
            copy_tree(child, dst / child.name)
        return
    if not src.is_file():
        return
    shutil.copyfile(src, dst)
    try:
        os.chmod(dst, src.stat().st_mode)
    except OSError:
        pass


def main() -> None:
    src = pathlib.Path("/from")
    dst = pathlib.Path("/to")
    if not src.is_dir():
        sys.exit("missing /from")
    dst.mkdir(exist_ok=True)
    for child in src.iterdir():
        copy_tree(child, dst / child.name)


if __name__ == "__main__":
    main()
