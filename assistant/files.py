"""Save files received over Telegram into the shared drive. Syncthing (set up
in the NixOS config) replicates that folder to Leo's phone and laptop.
"""

from __future__ import annotations

from pathlib import Path

from .errors import NotFound


def safe_name(name: str) -> str:
    """Strip any directory parts: a remote-supplied filename must not escape the
    drive (e.g. '../../etc/x' -> 'x')."""
    base = Path(name).name.strip()
    return base or "file"


def _unique(path: Path) -> Path:
    """Don't clobber: foo.pdf -> foo-1.pdf -> foo-2.pdf ..."""
    if not path.exists():
        return path
    i = 1
    while True:
        cand = path.with_name(f"{path.stem}-{i}{path.suffix}")
        if not cand.exists():
            return cand
        i += 1


def save(files_dir: Path, name: str, data: bytes) -> Path:
    files_dir.mkdir(parents=True, exist_ok=True)
    dest = _unique(files_dir / safe_name(name))
    dest.write_bytes(data)
    return dest


# --- listing ------------------------------------------------------------------


def list_dir(files_dir: Path) -> list[str]:
    """Absolute paths, so the agent can hand them straight to its Read tool."""
    if not files_dir.exists():
        return []
    return sorted(str(p.resolve()) for p in files_dir.rglob("*") if p.is_file() and ".stfolder" not in p.parts)


def _visible(root: Path, p: Path) -> bool:
    """A regular file inside the drive, no part of its path hidden. `p` must be
    resolved, so a link that points out of the drive is not inside it."""
    return (
        p.is_relative_to(root)
        and p.is_file()
        and not any(part.startswith(".") for part in p.relative_to(root).parts)
    )


def entries(files_dir: Path) -> list[Path]:
    """Every readable file, relative to the drive."""
    root = files_dir.resolve()
    found = (p for p in root.rglob("*") if not p.is_symlink())
    return sorted(p.relative_to(root) for p in found if _visible(root, p.resolve()))


def locate(files_dir: Path, name: str) -> Path:
    """The file `name` (relative to the drive), or NotFound; the same answer for a
    missing file and one outside the drive."""
    root = files_dir.resolve()
    try:
        p = (root / name).resolve()
        if _visible(root, p):
            return p
    except (OSError, ValueError):  # name too long, NUL byte, link loop
        pass
    raise NotFound("No such file.")
