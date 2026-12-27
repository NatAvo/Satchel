"""Validates addon ZIPs and swaps folders into AddOns with rollback.

Only folders in Interface/AddOns and Satchel's own _satchel folder are changed.
WTF, which holds settings and SavedVariables, is never touched.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

from satchel import wow
from satchel import log as activity
from satchel.log import folders as _names, log

MAX_ENTRIES = 100_000
MAX_UNPACKED_BYTES = 2 * 1024**3
BACKUPS_TO_KEEP = 10

# Called with (done, total) as long work moves along, so the window can show a progress bar.
Progress = Callable[[int, int], None]

_RESERVED_NAMES = {"con", "prn", "aux", "nul"} | {
    f"{device}{n}" for device in ("com", "lpt") for n in range(1, 10)
}


class SatchelError(Exception):
    """A problem to show the user as written."""


class NotMarkedForForever(SatchelError):
    """The package is valid but does not declare Forever support."""


@dataclass
class Entry:
    id: str
    name: str
    source: str  # "github", "wowinterface", or "local"
    version: str
    folders: list[str]
    repo: str = ""
    asset: str = ""
    installed_at: float = field(default_factory=time.time)
    # Uninstalled: its folders are kept in _satchel/uninstalled instead of AddOns.
    uninstalled: bool = False


@dataclass(frozen=True)
class Row:
    """One line in the addon list."""

    id: str
    name: str
    version: str
    source: str
    status: str
    folders: tuple[str, ...]
    managed: bool
    repo: str = ""


def _safe_parts(raw_name: str) -> tuple[str, ...]:
    name = raw_name.replace("\\", "/")
    path = PurePosixPath(name)
    parts = path.parts
    if path.is_absolute() or not parts:
        raise SatchelError(f"The ZIP contains an unsafe path: {raw_name}")
    for part in parts:
        stem = part.split(".")[0].lower()
        if part in ("..", ".") or ":" in part or part != part.rstrip(" .") or stem in _RESERVED_NAMES:
            raise SatchelError(f"The ZIP contains an unsafe path: {raw_name}")
    return parts


def inspect_zip(zip_path: Path, client_interface: int) -> dict[str, wow.FolderInfo]:
    """Validates a package without extracting it and describes its addon folders."""
    try:
        with zipfile.ZipFile(zip_path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ENTRIES:
                raise SatchelError("The ZIP contains too many files.")
            if sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES:
                raise SatchelError("The ZIP is too large when unpacked.")

            tocs: dict[str, dict[str, bytes]] = {}
            for info in infos:
                parts = _safe_parts(info.filename)
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise SatchelError(f"The ZIP contains a symbolic link: {info.filename}")
                if parts[0] == "__MACOSX" or (len(parts) == 1 and not info.is_dir()):
                    continue
                folder = tocs.setdefault(parts[0], {})
                if len(parts) == 2 and wow.toc_suffix(parts[0], parts[1]) is not None:
                    with archive.open(info) as toc:
                        folder[parts[1]] = wow.read_toc_head(toc.read)
    except zipfile.BadZipFile as exc:
        raise SatchelError(f"{zip_path.name} is not a valid ZIP file.") from exc

    if not tocs:
        raise SatchelError("The ZIP does not contain any addon folders.")
    for name, folder_tocs in tocs.items():
        if not folder_tocs:
            raise SatchelError(
                f'"{name}" has no matching TOC file, so it is not an installable addon. '
                "Source-code ZIPs from GitHub usually look like this; use a release ZIP."
            )
        if name.lower().startswith("blizzard_"):
            raise SatchelError(f'The ZIP tries to replace Blizzard\'s own "{name}" addon.')
    return {
        name: wow.classify_folder(name, folder_tocs, client_interface)
        for name, folder_tocs in tocs.items()
    }


def repackage_source(source: Path, destination: Path) -> None:
    """Turns a GitHub source-code ZIP into an addon ZIP.

    GitHub puts every file in one "owner-repo-commit" folder. An addon at the top of the
    repository goes in a folder named after its TOC instead. A repository of addon folders
    keeps their names, and loose files at its top are left out. Files and folders whose
    names start with "." (.github, .gitignore) are never included.
    """
    try:
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ENTRIES:
                raise SatchelError("The ZIP contains too many files.")
            if sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES:
                raise SatchelError("The ZIP is too large when unpacked.")
            files = []
            for info in infos:
                parts = _safe_parts(info.filename)
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise SatchelError(f"The ZIP contains a symbolic link: {info.filename}")
                if not info.is_dir() and len(parts) > 1:
                    files.append((parts[1:], info))
            tocs = [parts[0] for parts, _ in files if len(parts) == 1 and parts[0].lower().endswith(".toc")]
            prefix = (_addon_name(tocs),) if tocs else ()
            with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as output:
                for parts, info in files:
                    if any(part.startswith(".") for part in parts) or (not prefix and len(parts) == 1):
                        continue
                    with archive.open(info) as reader, output.open("/".join(prefix + parts), "w") as writer:
                        shutil.copyfileobj(reader, writer, 1024 * 1024)
    except zipfile.BadZipFile as exc:
        raise SatchelError(f"{source.name} is not a valid ZIP file.") from exc


def _addon_name(tocs: list[str]) -> str:
    """The folder name the game would load all of these TOC files from."""
    for stem in sorted((toc[:-4] for toc in tocs), key=len):
        if all(wow.toc_suffix(stem, toc) is not None for toc in tocs):
            return stem
    raise SatchelError(f"The TOC files at the top of the repository don't share one addon name: {', '.join(tocs)}")


def _extract(zip_path: Path, destination: Path, folders: set[str]) -> None:
    written = 0
    root = destination.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            parts = _safe_parts(info.filename)
            if parts[0] not in folders or (len(parts) == 1 and not info.is_dir()):
                continue
            target = root.joinpath(*parts)
            if not target.resolve().is_relative_to(root):
                raise SatchelError(f"The ZIP contains an unsafe path: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as output:
                while chunk := source.read(1024 * 1024):
                    written += len(chunk)
                    # Sizes in ZIP headers can lie, so count the real output.
                    if written > MAX_UNPACKED_BYTES:
                        raise SatchelError("The ZIP is too large when unpacked.")
                    output.write(chunk)


def make_work_dir(parent: Path, prefix: str) -> Path:
    """A new, empty folder for unpacking or copying addons.

    tempfile.mkdtemp isn't used: since Python 3.12.4 it gives the folder an ACL that only
    SYSTEM, Administrators and the owner can read, and folders moved out of it keep that
    ACL. The game can't read such a folder in AddOns, so it leaves the addon out of its
    list. A plain mkdir inherits the permissions of _satchel, like AddOns itself.
    """
    parent.mkdir(parents=True, exist_ok=True)
    while True:
        path = parent / f"{prefix}{uuid.uuid4().hex[:10]}"
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue


def _icacls(*args: str) -> subprocess.CompletedProcess | None:
    if sys.platform != "win32":
        return None
    try:
        return subprocess.run(["icacls", *args], capture_output=True, text=True, timeout=120,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None


def inherit_permissions(paths: list[Path]) -> None:
    """Resets the folders (and everything in them) to the permissions they inherit, so
    the game can read them wherever they came from."""
    for path in paths:
        result = _icacls(str(path), "/reset", "/T", "/C", "/Q")
        if result is not None and result.returncode != 0:
            log.warning("Couldn't reset permissions on %s: %s", path, (result.stderr or result.stdout).strip())


_ACE = re.compile(r"^\s*(.+?):((?:\([^)]*\))+)\s*$")


def _aces(path: Path) -> list[tuple[str, str]] | None:
    """(identity, flags) for each entry in the folder's ACL, or None if it can't be read."""
    result = _icacls(str(path))
    if result is None or result.returncode != 0:
        return None
    aces = []
    for number, line in enumerate(result.stdout.splitlines()):
        if number == 0:
            line = line[len(str(path)):] if line.startswith(str(path)) else line
        match = _ACE.match(line)
        if match:
            aces.append((match.group(1).strip(), match.group(2)))
    return aces


def locked_folders(directory: Path, progress: Progress | None = None) -> list[Path]:
    """Folders in `directory` missing someone `directory` passes access down to, such as
    Users, so the game may not be able to read them (Windows only)."""
    parent = _aces(directory)
    if not parent:
        return []
    handed_down = {who for who, flags in parent if "(OI)" in flags or "(CI)" in flags}
    folders = [path for path in sorted(directory.iterdir()) if path.is_dir()]
    locked = []
    for number, path in enumerate(folders, 1):
        aces = _aces(path)
        if aces is not None and handed_down - {who for who, _flags in aces}:
            locked.append(path)
        if progress is not None:
            progress(number, len(folders))
    return locked


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")[:60] or "addon"


class Store:
    def __init__(self, install: wow.Install):
        self.install = install
        self.addons_dir = install.addons_dir
        self.work_dir = install.path / "_satchel"
        self.backups_dir = self.work_dir / "backups"
        self.uninstalled_dir = self.work_dir / "uninstalled"
        self.manifest_path = self.work_dir / "manifest.json"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.addons_dir.mkdir(parents=True, exist_ok=True)

    # Manifest -----------------------------------------------------------------

    def entries(self) -> dict[str, Entry]:
        try:
            data = json.loads(self.manifest_path.read_text("utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise SatchelError(f"Could not read {self.manifest_path}: {exc}") from exc
        return {item["id"]: Entry(**item) for item in data["addons"]}

    def _save(self, entries: dict[str, Entry]) -> None:
        payload = {"addons": [asdict(entry) for entry in entries.values()]}
        temporary = self.manifest_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, indent=2), "utf-8")
        os.replace(temporary, self.manifest_path)

    # Install ------------------------------------------------------------------

    def install_zip(
        self,
        zip_path: Path,
        *,
        id: str,
        name: str,
        source: str,
        version: str,
        repo: str = "",
        asset: str = "",
        allow_unverified: bool = False,
    ) -> Entry:
        folders = inspect_zip(zip_path, self.install.interface)
        if not allow_unverified and all(
            info.status == wow.STATUS_UNKNOWN for info in folders.values()
        ):
            raise NotMarkedForForever(
                f"{name} does not declare support for Forever, so it may not work."
            )

        entries = self.entries()
        wanted = {folder.lower() for folder in folders}
        replaced = []
        for entry in entries.values():
            if not wanted & {folder.lower() for folder in entry.folders}:
                continue
            if entry.id != id and not (entry.source == "local" and source == "local"):
                raise SatchelError(
                    f'This package includes folders owned by "{entry.name}". Remove that addon first.'
                )
            replaced.append(entry)
        same = entries.get(id)
        if same is not None and same not in replaced:
            replaced.append(same)

        to_remove = {folder for entry in replaced for folder in entry.folders} | set(folders)
        staging = make_work_dir(self.work_dir, "staging-")
        try:
            try:
                _extract(zip_path, staging, set(folders))
            except OSError as exc:
                raise SatchelError(
                    f"Could not unpack {name}, so nothing was changed: {exc}. "
                    "Windows limits paths to 260 characters, so a very long install path can cause this."
                ) from exc
            entry = Entry(
                id=id,
                name=name,
                source=source,
                version=version,
                folders=sorted(folders),
                repo=repo,
                asset=asset,
            )
            remaining = {key: value for key, value in entries.items() if value not in replaced}
            remaining[id] = entry
            self._swap(to_remove, staging, remaining, label=name)
            previous = ", ".join(f"{old.name} {old.version}" + (" (uninstalled)" if old.uninstalled else "")
                                 for old in replaced)
            log.info("%s %s %s [%s] from %s: %s%s%s", "Updated" if replaced else "Installed", name, version, id,
                     asset or source, _names(folders), f"; replaced {previous}" if previous else "",
                     activity.auto_update_note())
            # A fresh install supersedes a kept uninstalled copy; it goes to backups.
            for old in replaced:
                if old.uninstalled:
                    self._discard_shelf(old)
            return entry
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _swap(
        self,
        to_remove: set[str],
        staging: Path | None,
        entries: dict[str, Entry],
        label: str,
    ) -> None:
        """Moves folders in and out of AddOns, undoing everything if a step fails."""
        backup = self._new_backup_path(label)
        moved_out: list[str] = []
        moved_in: list[str] = []
        try:
            for folder in sorted(to_remove):
                current = self.addons_dir / folder
                if current.exists():
                    backup.mkdir(parents=True, exist_ok=True)
                    os.replace(current, backup / folder)
                    moved_out.append(folder)
            if staging is not None:
                for incoming in sorted(staging.iterdir()):
                    os.replace(incoming, self.addons_dir / incoming.name)
                    moved_in.append(incoming.name)
                inherit_permissions([self.addons_dir / folder for folder in moved_in])
            self._save(entries)
        except OSError as exc:
            log.error("Changing %s failed, putting folders back: %s", label, exc)
            for folder in moved_in:
                shutil.rmtree(self.addons_dir / folder, ignore_errors=True)
            for folder in moved_out:
                os.replace(backup / folder, self.addons_dir / folder)
            if backup.exists() and not any(backup.iterdir()):
                backup.rmdir()
            raise SatchelError(
                f"Could not change the addon files, so nothing was changed: {exc}. "
                "If the game is running, close it and try again."
            ) from exc
        if moved_out:
            log.info("Moved %s out of AddOns to %s", _names(moved_out), backup)
        if moved_in:
            log.info("Put %s into AddOns", _names(moved_in))
        self._prune_backups()

    def _new_backup_path(self, label: str) -> Path:
        return self.backups_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}-{_slug(label)}"

    def _prune_backups(self) -> None:
        if not self.backups_dir.exists():
            return
        backups = sorted(path for path in self.backups_dir.iterdir() if path.is_dir())
        for old in backups[:-BACKUPS_TO_KEEP]:
            shutil.rmtree(old, ignore_errors=True)
            log.info("Deleted old backup %s", old.name)

    def repair_permissions(self, progress: Progress | None = None) -> list[str]:
        """Gives folders in AddOns that the game can't read their normal permissions back.
        Returns their names."""
        locked = locked_folders(self.addons_dir, progress)
        if locked:
            inherit_permissions(locked)
            log.info("Reset permissions on %s so the game can read them", _names(path.name for path in locked))
        return [path.name for path in locked]

    # Remove -------------------------------------------------------------------

    def remove(self, row: Row) -> None:
        """Removes the addon's folders (to backups) and stops managing it."""
        entries = self.entries()
        entry = entries.get(row.id) if row.managed else None
        if entry is not None and entry.uninstalled:
            self._discard_shelf(entry)
            entries.pop(entry.id, None)
            self._save(entries)
            log.info("Removed %s [%s] from the list; its kept files went to backups", row.name, row.id)
            return
        if row.managed:
            entries.pop(row.id, None)
        self._swap(set(row.folders), None, entries, label=row.name)
        log.info("Removed local files of %s [%s]: %s", row.name, row.id, _names(row.folders))

    def forget(self, row: Row) -> None:
        """Stops managing the addon. Its folders stay in AddOns and show as not managed."""
        if not row.managed:
            raise SatchelError(f"{row.name} isn't managed by Satchel, so there's nothing to remove from the list.")
        if row.status == "uninstalled":
            raise SatchelError(f"{row.name} is uninstalled. Reinstall it, or remove its files instead.")
        entries = self.entries()
        entries.pop(row.id, None)
        self._save(entries)
        log.info("Removed %s [%s] from the list; its files stay in AddOns", row.name, row.id)

    # Uninstall ----------------------------------------------------------------

    def shelf(self, addon_id: str) -> Path:
        """Where an uninstalled addon's folders are kept."""
        return self.uninstalled_dir / _slug(addon_id)

    def _move_all(self, folders: list[str], source: Path, target: Path) -> list[str]:
        """Moves folders between directories, putting them all back if one move fails."""
        moved = []
        try:
            target.mkdir(parents=True, exist_ok=True)
            for folder in folders:
                os.replace(source / folder, target / folder)
                moved.append(folder)
        except OSError as exc:
            for folder in moved:
                os.replace(target / folder, source / folder)
            raise SatchelError(
                f"Could not move the addon's folders, so nothing was changed: {exc}. "
                "If the game is running, close it and try again."
            ) from exc
        return moved

    def uninstall(self, row: Row) -> Entry:
        """Takes the addon out of AddOns, so the game stops loading it, but keeps its
        folders in _satchel/uninstalled and keeps it on the list so it can be reinstalled."""
        if row.status in ("missing", "uninstalled"):
            raise SatchelError(f"{row.name} isn't installed.")
        entries = self.entries()
        entry = entries.get(row.id) if row.managed else None
        if entry is None:
            # A folder Satchel doesn't manage gets a record just for keeping it.
            entry = Entry(id=row.id, name=row.name, source="manual", version=row.version, folders=list(row.folders))
        shelf = self.shelf(entry.id)
        if shelf.exists() and any(shelf.iterdir()):
            raise SatchelError(f"An uninstalled copy of {row.name} is already kept in {shelf}. Move it away first.")
        present = [folder for folder in entry.folders if (self.addons_dir / folder).is_dir()]
        self._move_all(present, self.addons_dir, shelf)
        entry.uninstalled = True
        entries[entry.id] = entry
        try:
            self._save(entries)
        except OSError as exc:
            self._move_all(present, shelf, self.addons_dir)
            raise SatchelError(f"Could not update Satchel's list, so nothing was changed: {exc}") from exc
        log.info("Uninstalled %s [%s]: moved %s to %s", entry.name, entry.id, _names(present), shelf)
        return entry

    def reinstall(self, row: Row) -> None:
        """Puts an uninstalled addon's kept folders back into AddOns."""
        entries = self.entries()
        entry = entries.get(row.id)
        if entry is None or not entry.uninstalled:
            raise SatchelError(f"{row.name} isn't uninstalled.")
        shelf = self.shelf(entry.id)
        kept = [folder for folder in entry.folders if (shelf / folder).is_dir()]
        if not kept:
            raise SatchelError(f"The kept files for {row.name} are gone, so it can't be reinstalled. Install it again instead.")
        clash = [folder for folder in kept if (self.addons_dir / folder).exists()]
        if clash:
            raise SatchelError(
                f"AddOns already has {', '.join(clash)}, so {row.name} can't go back. Remove that addon first."
            )
        self._move_all(kept, shelf, self.addons_dir)
        inherit_permissions([self.addons_dir / folder for folder in kept])
        if entry.source == "manual":
            entries.pop(entry.id)  # It was never managed; it goes back to Not managed.
        else:
            entry.uninstalled = False
        try:
            self._save(entries)
        except OSError as exc:
            self._move_all(kept, self.addons_dir, shelf)
            raise SatchelError(f"Could not update Satchel's list, so nothing was changed: {exc}") from exc
        log.info("Reinstalled %s [%s]: moved %s back from %s", entry.name, entry.id, _names(kept), shelf)
        if not any(shelf.iterdir()):
            shelf.rmdir()

    def _discard_shelf(self, entry: Entry) -> None:
        """Moves an uninstalled addon's kept folders to backups."""
        shelf = self.shelf(entry.id)
        if shelf.exists():
            self.backups_dir.mkdir(parents=True, exist_ok=True)
            backup = self._new_backup_path(f"uninstalled-{entry.name}")
            os.replace(shelf, backup)
            log.info("Moved the kept uninstalled copy of %s [%s] to %s", entry.name, entry.id, backup)
            self._prune_backups()

    # List ---------------------------------------------------------------------

    def rows(self, progress: Progress | None = None) -> list[Row]:
        """One row per managed addon and per folder Satchel doesn't manage. `progress`, if
        given, is called with (done, total) as folders are read."""
        entries = self.entries()
        on_disk = {
            path.name: path
            for path in self.addons_dir.iterdir()
            if path.is_dir() and not path.name.lower().startswith("blizzard_")
        }
        total = len(on_disk) + sum(entry.uninstalled for entry in entries.values())
        done = 0

        def step() -> None:
            nonlocal done
            done += 1
            if progress is not None:
                progress(min(done, total), total)

        rows = []
        claimed = set()
        for entry in entries.values():
            if entry.uninstalled:
                step()
                # Its folder names aren't claimed: a same-named folder in AddOns is another copy.
                shelf = self.shelf(entry.id)
                kept = all((shelf / folder).is_dir() for folder in entry.folders)
                rows.append(Row(entry.id, entry.name, entry.version, entry.source,
                                "uninstalled" if kept else "missing", tuple(entry.folders), True, entry.repo))
                continue
            infos = []
            missing = False
            for folder in entry.folders:
                claimed.add(folder)
                if folder in on_disk:
                    infos.append(wow.read_folder(on_disk[folder], self.install.interface))
                    step()
                else:
                    missing = True
            rows.append(
                Row(
                    entry.id,
                    entry.name,
                    entry.version,
                    entry.source,
                    "missing" if missing else _package_status(infos),
                    tuple(entry.folders),
                    True,
                    entry.repo,
                )
            )
        for folder, path in on_disk.items():
            if folder not in claimed:
                info = wow.read_folder(path, self.install.interface)
                step()
                rows.append(
                    Row(f"folder:{folder}", info.title, info.version, "manual", info.status, (folder,), False)
                )
        return sorted(rows, key=lambda row: row.name.lower())


def _package_status(infos: list[wow.FolderInfo]) -> str:
    statuses = {info.status for info in infos}
    for status in (wow.STATUS_OK, wow.STATUS_OUTDATED):
        if status in statuses:
            return status
    return wow.STATUS_UNKNOWN


def import_local_zip(store: Store, zip_path: Path, allow_unverified: bool = False) -> Entry:
    folders = inspect_zip(zip_path, store.install.interface)
    primary = min(folders, key=lambda folder: (len(folder), folder.lower()))
    info = folders[primary]
    return store.install_zip(
        zip_path,
        id=f"local:{primary.lower()}",
        name=info.title,
        source="local",
        version=info.version or zip_path.stem,
        asset=zip_path.name,
        allow_unverified=allow_unverified,
    )
