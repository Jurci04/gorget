"""Tar archive creation/extraction helpers."""

from __future__ import annotations

import contextlib
import gzip
import tarfile
from pathlib import Path

from gorget.exceptions import GorgetConfigError

# gzip's container header embeds two things that would otherwise vary between
# runs with byte-identical tar content: a wall-clock mtime (`mtime=None`
# stamps `time.time()`) and the destination's own filename (the FNAME field,
# populated whenever `GzipFile` is given a nonempty `filename`). Pin mtime to
# a fixed epoch and suppress the filename (`filename=""`) so archives are
# fully reproducible regardless of when or under what path they're built.
_GZIP_MTIME = 0

GZIP_SUFFIXES = (".tar.gz", ".tgz")
BZ2_SUFFIXES = (".tar.bz2", ".tbz2")
XZ_SUFFIXES = (".tar.xz", ".txz")


def strip_archive_suffix(filename: str) -> str:
    """Strip a known tar/compression suffix (`.tar.gz`, `.tar.bz2`, `.tar.xz`,
    etc.) from `filename`, leaving the bare name -- e.g. `helm-4.2.3` from
    `helm-4.2.3.tar.gz`. Used to derive an archive's internal top-level
    directory from its own output filename, so the two always agree.
    """
    for suffix in (*GZIP_SUFFIXES, *BZ2_SUFFIXES, *XZ_SUFFIXES):
        if filename.endswith(suffix):
            return filename[: -len(suffix)]
    return filename


def compression_kind(path: Path) -> str:
    """Derive the compression scheme ("gz", "bz2", or "xz") from `path`'s
    extension, so an archive's actual bytes always match what its filename
    claims.
    """
    name = path.name
    if name.endswith(GZIP_SUFFIXES):
        return "gz"
    if name.endswith(BZ2_SUFFIXES):
        return "bz2"
    if name.endswith(XZ_SUFFIXES):
        return "xz"
    raise GorgetConfigError(
        f"Unrecognized archive extension for {path}: expected one of "
        f"{', '.join(GZIP_SUFFIXES + BZ2_SUFFIXES + XZ_SUFFIXES)}"
    )


@contextlib.contextmanager
def open_gzip_tar(dest: Path):
    """Open `dest` for writing as a tar stream wrapped in a gzip container
    whose header carries neither a wall-clock timestamp nor an embedded
    filename, so identical tar content always produces identical bytes.
    """
    with (
        open(dest, "wb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=_GZIP_MTIME) as gz,
        tarfile.open(fileobj=gz, mode="w:") as tar,
    ):
        yield tar


def _exclude_git(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if ".git" in Path(tarinfo.name).parts:
        return None
    return tarinfo


def _normalize_member(mtime: int):
    """Strip everything about a tar member that varies with *who's building
    it* rather than its actual content: `tarfile.add()` populates `uid`/`gid`/
    `uname`/`gname` from the local filesystem's owner and passwd/group
    lookups by default, so the same content built under two different users
    (or CI service accounts with different names) would otherwise emit
    different header bytes even with mtime already pinned.
    """

    def _filter(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
        filtered = _exclude_git(tarinfo)
        if filtered is None:
            return None
        filtered.mtime = mtime
        filtered.uid = 0
        filtered.gid = 0
        filtered.uname = ""
        filtered.gname = ""
        return filtered

    return _filter


def make_tar_gz(src_dir: Path, dest: Path, arcname: str, *, mtime: int | None = None) -> None:
    """Tar up `src_dir` (excluding `.git`) as `arcname`.

    The archive's compression is derived from `dest`'s extension (`.tar.gz`/
    `.tgz` for gzip, `.tar.bz2`/`.tbz2` for bzip2, `.tar.xz`/`.txz` for xz) so
    the bytes on disk always match what the filename claims.

    `mtime`, when given, is stamped onto every archive member in place of the
    checkout's live filesystem mtimes -- e.g. the commit's own timestamp -- so
    that re-fetching an unchanged ref produces byte-identical archives.
    """
    kind = compression_kind(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    filter_fn = _normalize_member(mtime) if mtime is not None else _exclude_git
    if kind == "gz":
        with open_gzip_tar(dest) as tar:
            tar.add(src_dir, arcname=arcname, filter=filter_fn)
    elif kind == "bz2":
        with tarfile.open(dest, "w:bz2") as tar:
            tar.add(src_dir, arcname=arcname, filter=filter_fn)
    else:
        with tarfile.open(dest, "w:xz") as tar:
            tar.add(src_dir, arcname=arcname, filter=filter_fn)


def extract_tar_gz(archive_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path) as tar:
        tar.extractall(dest_dir, filter="data")


def _reference_mtime(src_dir: Path) -> int:
    """The newest mtime among `src_dir`'s actual files.

    Directory mtimes aren't trustworthy here: removing an entry from a
    directory (e.g. `strip-tarball` deleting a matched path) bumps that
    directory's own mtime to wall-clock "now", which would otherwise leak
    into the repacked archive and make it non-deterministic across runs.
    Regular files are untouched by that and keep the mtime `extract_tar_gz`
    restored from the original archive, so deriving the reference from them
    instead keeps repacking reproducible.
    """
    mtimes = [p.stat().st_mtime for p in src_dir.rglob("*") if p.is_file()]
    return int(max(mtimes)) if mtimes else 0


def repack_tar_gz(src_dir: Path, dest: Path, *, mtime: int | None = None) -> None:
    """Tar up `src_dir`'s contents at their own top-level paths (no injected
    `arcname` wrapper like `make_tar_gz`) -- used to repack a tarball after
    stripping paths from it, preserving whatever internal layout it already had.

    The archive's compression is derived from `dest`'s extension (`.tar.gz`/
    `.tgz` for gzip, `.tar.bz2`/`.tbz2` for bzip2, `.tar.xz`/`.txz` for xz) so
    the bytes on disk always match what the filename claims.

    Every member is stamped with `_reference_mtime(src_dir)` so repacking the
    same stripped content twice always produces byte-identical output.
    """
    kind = compression_kind(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    filter_fn = _normalize_member(_reference_mtime(src_dir) if mtime is None else mtime)
    if kind == "gz":
        with open_gzip_tar(dest) as tar:
            for entry in sorted(src_dir.iterdir()):
                tar.add(entry, arcname=entry.name, filter=filter_fn)
    elif kind == "bz2":
        with tarfile.open(dest, "w:bz2") as tar:
            for entry in sorted(src_dir.iterdir()):
                tar.add(entry, arcname=entry.name, filter=filter_fn)
    else:
        with tarfile.open(dest, "w:xz") as tar:
            for entry in sorted(src_dir.iterdir()):
                tar.add(entry, arcname=entry.name, filter=filter_fn)


def pack_files(files: list[tuple[Path, str]], dest: Path, *, mtime: int = 0) -> None:
    """Tar up an explicit list of `(source_path, arcname)` pairs into `dest`,
    each at its own given arcname -- no wrapper directory injected like
    `make_tar_gz`, and no whole-directory walk like `repack_tar_gz`. Used for
    archives assembled from a handful of individually-named files rather than
    an entire checkout.

    The archive's compression is derived from `dest`'s extension, same as
    `make_tar_gz`/`repack_tar_gz`. Every member is stamped with a fixed
    mtime/uid/gid/uname/gname (epoch 0 by default, root, no name). Git only records
    whether a regular file is executable; a checkout's umask can otherwise
    make the same Git blob mode 0644 or 0666 (and 0755 or 0777).  Canonical
    modes therefore make the output independent of the checkout environment.
    """
    kind = compression_kind(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    normalize_member = _normalize_member(mtime)

    def filter_fn(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
        normalized = normalize_member(tarinfo)
        if normalized is None:
            return None
        if normalized.isdir():
            normalized.mode = 0o755
        elif normalized.isreg():
            normalized.mode = 0o755 if normalized.mode & 0o111 else 0o644
        return normalized
    if kind == "gz":
        with open_gzip_tar(dest) as tar:
            for src, arcname in files:
                tar.add(src, arcname=arcname, filter=filter_fn)
    elif kind == "bz2":
        with tarfile.open(dest, "w:bz2") as tar:
            for src, arcname in files:
                tar.add(src, arcname=arcname, filter=filter_fn)
    else:
        with tarfile.open(dest, "w:xz") as tar:
            for src, arcname in files:
                tar.add(src, arcname=arcname, filter=filter_fn)
