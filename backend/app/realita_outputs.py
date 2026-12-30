"""Realita keeps private journals separate from the launcher's public-facing output folder."""
from __future__ import annotations

import re
import stat
from pathlib import Path

from . import realita_diagnostics as diagnostics


def _regular(path: Path, *, directory=False, allow_hardlink=False) -> bool:
    """A missing file can be normal; never traverse links or treat I/O errors as absence."""
    try:
        item = path.lstat()
    except FileNotFoundError:
        return False
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(item.st_mode)
            or getattr(item, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not directory and not allow_hardlink and item.st_nlink > 1):
        raise OSError('unsafe Realita path')
    return True


class Library:
    def __init__(self, private_root: Path, user: int):
        # A standalone storage root must remain self-contained (including tests
        # and custom deployments). OCV normally uses <root>/workspace/.realita.
        parent = private_root.parent
        self.root = parent.parent if parent.name.lower() == 'workspace' else parent
        self.home = private_root / str(user)
        self.output = self.root / 'output' / '数字人' / str(user)

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _folder(self, folder: Path, *, create=False) -> bool:
        base = self.root
        for name in folder.relative_to(base).parts:
            base = base / name
            if not _regular(base, directory=True):
                if not create:
                    return False
                base.mkdir(exist_ok=True)
                if not _regular(base, directory=True):
                    raise OSError('missing Realita folder')
        return True

    def prepare(self):
        self._folder(self.home, create=True)
        self._folder(self.output, create=True)

    def check_stage(self, staged: Path, *, cleanup=False) -> bool:
        # On POSIX, media._publish briefly links pending and final names.
        return (staged.parent == self.output and self._folder(self.output)
                and _regular(staged, allow_hardlink=cleanup))

    def _readable(self, folder: Path) -> bool:
        try:
            return self._folder(folder)
        except OSError:
            return False

    def clip(self, key: str) -> Path | None:
        if not re.fullmatch('[a-f0-9]{32}', key):
            return None
        for folder in (self.output, self.home):
            candidate = folder / f'{key}.mp4'
            try:
                if self._folder(folder) and _regular(candidate):
                    return candidate
            except OSError:
                continue
        return None

    def restore(self, key: str):
        if self._readable(self.home):
            return diagnostics.restore(self.home, key, clip_path=self.clip(key))
        return None

    def restored_job(self, key: str):
        path = self.clip(key)
        data = diagnostics.restore(self.home, key, clip_path=path) if self._readable(self.home) else None
        if data:
            job = diagnostics.summary(data)
        elif path:
            job = dict(id=key, status='completed', stage='已完成')
        else:
            return None
        if path and path.parent == self.output and job['status'] == 'completed':
            job['output_path'] = self.relative(path)
        return job

    def history(self, records) -> list:
        """Preserve active jobs and historical failures even when the MP4 is missing."""
        jobs = [r.copy() for r, _ in reversed(records.values())]
        seen = set(records)
        if len(jobs) < diagnostics.LIMIT and self._readable(self.home):
            for path in diagnostics.recent(self.home)[:diagnostics.LIMIT]:
                if path.stem not in seen and (job := self.restored_job(path.stem)):
                    jobs.append(job)
                    seen.add(path.stem)
                    if len(jobs) == diagnostics.LIMIT:
                        return jobs
        if len(jobs) >= diagnostics.LIMIT:
            return jobs
        # Before diagnostics existed, and after journal retention expires, the
        # MP4 itself is evidence of a completed task. Never list pending output.
        files = []
        for folder in (self.output, self.home):
            if self._readable(folder):
                for path in folder.glob('*.mp4'):
                    if (path.stem in seen or not re.fullmatch('[a-f0-9]{32}', path.stem)
                            or not diagnostics._regular(path)):
                        continue
                    try:
                        files.append((path.stat().st_mtime_ns, path.stem))
                    except OSError:
                        continue
                    seen.add(path.stem)
        for _, key in sorted(files, reverse=True)[:diagnostics.LIMIT - len(jobs)]:
            if job := self.restored_job(key):
                jobs.append(job)
        return jobs

    def remove(self, key: str):
        """Remove exact server-owned task names, never a directory or a submitted path."""
        if not re.fullmatch('[a-f0-9]{32}', key):
            raise OSError('invalid Realita key')
        candidates = []
        for folder in (self.output, self.home):
            if self._folder(folder):
                candidates.extend([folder / f'{key}.pending.mp4', folder / f'{key}.mp4'])
        journals = self.home / 'diagnostics'
        if self._folder(journals):
            candidates.append(journals / f'{key}.json')
        # Validate every path before deleting any. Delete the journal last so a
        # locked clip can be released and retried from the same history entry.
        present = [path for path in candidates if _regular(path)]
        if sum(path.name == f'{key}.mp4' for path in present) > 1:
            # We publish a single copy. Two files means a manual copy or a
            # collision; let the owner resolve that ambiguity before deleting.
            raise OSError('multiple Realita clips')
        for path in present:
            path.unlink()
