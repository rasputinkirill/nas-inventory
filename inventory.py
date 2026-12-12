"""Create deterministic NAS directory inventories and publish them with Git."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import errno
from glob import escape as escape_glob
import json
import logging
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata


SUMMARY = "summary_log.txt"
COMMIT_MESSAGE = "Update NAS inventory"
COMMIT_TRAILER = "NAS-Inventory: 1"
GIT_OPERATION = "nas-inventory-ref-operation"
LOG = logging.getLogger("nas-inventory")
SUSPECT_NAME = re.compile(r"[\ufffd\udc80-\udcff]|\?{2,}")
UNDECODED_NAME = re.compile(r"[\udc80-\udcff]")
ENCODING_HINT = "check iocharset=utf8 on the CIFS mount"


class InventoryError(Exception):
    pass


@dataclass(frozen=True)
class Source:
    directory: PurePosixPath
    snapshot: str


@dataclass(frozen=True)
class Config:
    repository: Path
    mount: Path
    sources: tuple[Source, ...]
    commit_limit: int = 1000
    size_limit: int = 100_000_000
    git_timeout: int = 60
    push_timeout: int = 240


def load_config(path):
    with path.open("rb") as stream:
        data = tomllib.load(stream)

    def absolute(key):
        value = Path(data[key])
        if not value.is_absolute():
            raise InventoryError(f"{key} must be an absolute path")
        return value

    def positive(settings, key, default):
        value = settings.get(key, default)
        if type(value) is not int or value <= 0:
            raise InventoryError(f"{key} must be a positive integer")
        return value

    names = {SUMMARY, ".git", ".gitattributes", ".gitignore", ".gitmodules"}
    sources = []
    for item in data["sources"]:
        directory = PurePosixPath(item["directory"])
        if not directory.parts or directory.is_absolute() or ".." in directory.parts or any(
            "\\" in part or ":" in part for part in directory.parts
        ):
            raise InventoryError("source directory must be relative to the NAS mount")
        snapshot = item.get("snapshot", f"{directory.name}.txt")
        if (
            not snapshot or snapshot in {".", ".."} or snapshot[-1] in ". "
            or any(c in snapshot for c in '/\\:<>|?*"')
            or any(unicodedata.category(c).startswith("C") for c in snapshot)
            or snapshot.casefold() in names
        ):
            raise InventoryError("snapshot names must be distinct filenames in the repository root")
        names.add(snapshot.casefold())
        sources.append(Source(directory, snapshot))
    if not sources:
        raise InventoryError("configure at least one source")

    limits = data.get("limits", {})
    timeouts = data.get("timeouts", {})
    return Config(
        absolute("repository"), absolute("mount"), tuple(sources),
        positive(limits, "commits", 1000), positive(limits, "bytes", 100_000_000),
        positive(timeouts, "git", 60), positive(timeouts, "push", 240),
    )


def escaped(name):
    result = []
    for char in name:
        code = ord(char)
        if char == "\\":
            result.append("\\\\")
        elif unicodedata.category(char).startswith("C") or char in "\u2028\u2029":
            if code <= 0xff:
                result.append(f"\\x{code:02x}")
            elif code <= 0xffff:
                result.append(f"\\u{code:04x}")
            else:
                result.append(f"\\U{code:08x}")
        else:
            result.append(char)
    return "".join(result)


@contextmanager
def directory_handle(path, parent=None):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            yield fd
        finally:
            os.close(fd)
    else:
        directory = Path(path) if parent is None else parent / path
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise InventoryError("source is not a plain directory")
        yield directory


def cifs_mount(directory):
    with os.scandir(directory) as entries:
        next(entries, None)
    if os.name != "posix":
        raise InventoryError("CIFS verification requires Linux")
    # Идентификатор дескриптора указывает на фактическое монтирование поверх autofs
    mount_id = directory_mount_id(directory)
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
        for line in mounts:
            fields, filesystem = line.split(" - ", 1)
            kind, _, options = filesystem.split()
            if fields.split()[0] == mount_id and kind in ("cifs", "smb3"):
                charset = next((option[10:] for option in options.split(",")
                                if option.startswith("iocharset=")), None)
                return mount_id, charset
    raise InventoryError("NAS path is not on an active CIFS mount")


def directory_mount_id(directory):
    fdinfo = Path(f"/proc/self/fdinfo/{directory}").read_text(encoding="ascii")
    return next(line.split()[1] for line in fdinfo.splitlines() if line.startswith("mnt_id:"))


@contextmanager
def open_descendant(root, parts, mount_id):
    # При открытии каждого компонента проверяем ссылку и монтирование, удерживая только соседние дескрипторы
    current = root
    opened = None
    try:
        for part in parts:
            handle = directory_handle(part, current)
            current = handle.__enter__()
            if opened is not None:
                opened.__exit__(None, None, None)
            opened = handle
            if isinstance(current, int) and directory_mount_id(current) != mount_id:
                raise InventoryError(f"directory crosses the CIFS mount: {escaped('/'.join(parts))}")
        yield current
    finally:
        if opened is not None:
            opened.__exit__(None, None, None)


def open_mount(path):
    # Чтение точки монтирования запускает systemd automount до проверки CIFS
    with os.scandir(path) as entries:
        next(entries, None)
    return directory_handle(path)


def render_tree(directory, root_name, stream, mount_id, warn=None):
    stream.write(f"{escaped(root_name)}/\n")
    files = directories = 0

    def children(current):
        nonlocal problem
        problem = "/".join(parts) or "."
        with os.scandir(current) as entries:
            items = []
            seen = set()
            for entry in entries:
                name = entry.name
                if name in seen:
                    raise InventoryError(f"duplicate entry at {escaped('/'.join([*parts, name]))}; {ENCODING_HINT}")
                seen.add(name)
                if SUSPECT_NAME.search(name) and warn is not None:
                    warn("/".join([*parts, name]), bool(UNDECODED_NAME.search(name)))
                try:
                    is_directory = entry.is_dir(follow_symlinks=False)
                    if os.name == "nt" and is_directory:
                        is_directory = not (
                            entry.stat(follow_symlinks=False).st_file_attributes
                            & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        )
                except OSError:
                    problem = "/".join([*parts, name])
                    raise
                items.append((not is_directory, name))
        items.sort()
        return iter((leaf, name, index == len(items) - 1) for index, (leaf, name) in enumerate(items))

    parts = []
    problem = "."
    prefixes = []
    current = directory
    opened = None
    try:
        pending = [children(directory)]
        while pending:
            entry = next(pending[-1], None)
            if entry is None:
                pending.pop()
                if opened is not None:
                    opened.__exit__(None, None, None)
                    opened = None
                current = None
                if parts:
                    parts.pop()
                    prefixes.pop()
                continue
            is_leaf, name, last = entry
            branch = "└── " if last else "├── "
            stream.write(f"{''.join(prefixes)}{branch}{escaped(name)}{'' if is_leaf else '/'}\n")
            if is_leaf:
                files += 1
                continue
            directories += 1
            parts.append(name)
            problem = "/".join(parts)
            prefixes.append("    " if last else "│   ")
            handle = open_descendant(directory, parts, mount_id) if current is None else (
                open_descendant(current, (name,), mount_id)
            )
            current = handle.__enter__()
            if opened is not None:
                opened.__exit__(None, None, None)
            opened = handle
            pending.append(children(current))
    except OSError as error:
        hint = isinstance(error, FileNotFoundError) or SUSPECT_NAME.search(problem)
        raise InventoryError(scan_error(error, problem, hint)) from None
    finally:
        if opened is not None:
            opened.__exit__(None, None, None)
    return files, directories


def scan_error(error, path, hint):
    detail = type(error).__name__
    if error.errno is not None:
        detail += f", errno={error.errno}"
    if hint:
        detail += f"; {ENCODING_HINT}"
    return f"{escaped(path)}: {detail}"


def scan(config, destination):
    started = time.monotonic()
    messages = []

    def report(message, warning=False):
        messages.append(f"WARNING {message}" if warning else message)
        LOG.log(logging.WARNING if warning else logging.INFO, "%s", message)

    def check_charset(charset):
        normalized = charset.lower().replace("-", "") if charset else ""
        if normalized not in ("", "default", "utf8"):
            raise InventoryError(f"CIFS filename encoding is incompatible; {ENCODING_HINT}")
        return normalized == "utf8"

    counts = {False: 0, True: 0}

    def warn(path, undecoded):
        warning = undecoded or not verified
        counts[warning] += 1
        if counts[warning] <= 10:
            report(f"{label}/{escaped(path)}: possibly damaged filename; {ENCODING_HINT}", warning=warning)

    report(f"Scan started: {datetime.now().astimezone().isoformat(timespec='seconds')}")
    with open_mount(config.mount) as mount:
        mount_id, charset = cifs_mount(mount)
        verified = check_charset(charset)
        if not verified:
            report(f"CIFS filename encoding could not be determined; {ENCODING_HINT}", warning=True)
        for source in config.sources:
            label = escaped(str(source.directory))
            try:
                with open_descendant(mount, source.directory.parts, mount_id):
                    if SUSPECT_NAME.search(str(source.directory)):
                        warn(".", bool(UNDECODED_NAME.search(str(source.directory))))
            except OSError as error:
                hint = not verified or isinstance(error, FileNotFoundError)
                raise InventoryError(f"{label}: {scan_error(error, '.', hint)}") from None
            except InventoryError as error:
                raise InventoryError(f"{label}: {error}") from None
        for source in config.sources:
            label = escaped(str(source.directory))
            try:
                with open_descendant(mount, source.directory.parts, mount_id) as directory:
                    with (destination / source.snapshot).open("w", encoding="utf-8", newline="\n") as stream:
                        files, directories = render_tree(directory, source.directory.name, stream, mount_id, warn)
            except InventoryError as error:
                raise InventoryError(f"{label}: {error}") from None
            except OSError as error:
                raise InventoryError(f"{label}: {scan_error(error, '.', False)}") from None
            report(f"{label}: {files} files, {directories} directories")
        for warning, count in counts.items():
            if count > 10:
                kind = "warnings" if warning else "notices"
                report(f"{count - 10} additional suspicious filename {kind} omitted", warning=warning)
        with open_mount(config.mount) as current:
            current_id, current_charset = cifs_mount(current)
            if current_id != mount_id:
                raise InventoryError("CIFS mount changed during scanning")
            if not check_charset(current_charset) and verified:
                report(f"CIFS filename encoding could not be determined; {ENCODING_HINT}", warning=True)
    return messages, time.monotonic() - started


class Git:
    def __init__(self, config):
        self.config = config
        self.lock_fd = None

    def run(self, *args, index=None, allowed=(0,), lock_refs=None):
        env = os.environ.copy()
        for key in tuple(env):
            if key.upper() in {
                "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_PREFIX", "GIT_QUARANTINE_PATH",
                "GIT_REPLACE_REF_BASE", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
                "GIT_IMPLICIT_WORK_TREE", "GIT_NO_REPLACE_OBJECTS", "GIT_ATTR_SOURCE",
            } or key.upper().startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
                del env[key]
        env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never", GIT_OPTIONAL_LOCKS="0")
        env["GIT_NO_REPLACE_OBJECTS"] = "1"
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        timeout = self.config.push_timeout if args[0] == "push" else self.config.git_timeout
        command = ["git", "-c", "core.autocrlf=false"]
        operation = None
        if self.lock_fd is not None and lock_refs is not None:
            git_dir = (self.config.repository / ".git").resolve()
            check_git_locks(git_dir, lock_refs)
            if os.name == "posix" and lock_refs:
                operation = git_dir / GIT_OPERATION
                operation.mkdir(mode=0o700)
                if args[0] in {"update-ref", "push"}:
                    self.prepare_ref_hook(operation)
                    command += ["-c", f"include.path={operation / 'include'}"]
                    env.update(NAS_INVENTORY_PYTHON=sys.executable, NAS_INVENTORY_SOURCE=str(Path(__file__).resolve()),
                               NAS_INVENTORY_REF_OPERATION=str(operation))
                # В выделенном клоне ожидаемые lock-файлы должны отсутствовать перед запуском Git
                check_git_locks(git_dir, lock_refs)
                pending = operation / "pending.json"
                pending.write_text(json.dumps([ref + ".lock" for ref in lock_refs]), encoding="utf-8")
                os.replace(pending, operation / "expected.json")
        command += ["--literal-pathspecs", *args]
        # Git удерживает блокировку запуска, даже если управляющий Python завершён через SIGKILL
        inherited = {"pass_fds": (self.lock_fd,)} if os.name == "posix" and self.lock_fd is not None else {}
        with subprocess.Popen(
            command, cwd=self.config.repository, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
            **inherited,
        ) as process:
            try:
                output, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    try:
                        # SIGTERM даёт Git возможность убрать собственные lock-файлы
                        os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                raise InventoryError(f"git {args[0]} timed out after {timeout}s") from None
            if process.returncode not in allowed:
                if operation is not None and process.returncode > 0:
                    (operation / "expected.json").unlink(missing_ok=True)
                raise InventoryError(f"git {args[0]} failed (exit {process.returncode})")
            if operation is not None:
                shutil.rmtree(operation)
            return output

    def prepare_ref_hook(self, operation):
        git_dir = operation.parent
        original = Path(os.fsdecode(self.run(
            "rev-parse", "--path-format=absolute", "--git-path", "hooks",
        ).rstrip(b"\r\n")))
        hooks = operation / "hooks"
        hooks.mkdir()
        if original.is_dir():
            for hook in original.iterdir():
                if hook.name != "reference-transaction":
                    (hooks / hook.name).symlink_to(hook)
        (operation / "original-hook").write_bytes(os.fsencode(original / "reference-transaction"))
        wrapper = hooks / "reference-transaction"
        wrapper.write_text(
            '#!/bin/sh\nexec "$NAS_INVENTORY_PYTHON" -c '
            '\'import os, runpy; runpy.run_path(os.environ["NAS_INVENTORY_SOURCE"])["record_ref_locks"]()\' "$@"\n',
            encoding="ascii",
        )
        wrapper.chmod(0o700)
        # Условие ограничивает подмену хуков локальным клоном, включая push в локальный Git remote
        condition = json.dumps("gitdir:" + escape_glob(str(git_dir)), ensure_ascii=False)
        (operation / "include").write_text(
            f"[includeIf {condition}]\n\tpath = settings\n", encoding="utf-8",
        )
        (operation / "settings").write_text(
            f"[core]\n\thooksPath = {json.dumps(str(hooks), ensure_ascii=False)}\n", encoding="utf-8",
        )

    def head(self):
        return self.run("rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1)).decode().strip()

    def stage(self, directory, name, index):
        blob = self.run("hash-object", "-w", "--no-filters", "--", str(directory / name)).decode().strip()
        self.run("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", index=index)


@contextmanager
def exclusive_run(path):
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            acquire()
        except OSError:
            raise InventoryError("cannot acquire run lock; another instance may be running") from None
        yield lock.fileno()


def check_git_locks(git_dir, refs):
    locks = [*(ref + ".lock" for ref in refs), "packed-refs.lock"]
    if any(os.path.lexists(git_dir / lock) for lock in locks):
        raise InventoryError("Git lock exists; check Git processes and resolve the lock before retrying")


def record_ref_locks():
    operation = Path(os.environ["NAS_INVENTORY_REF_OPERATION"])
    original = Path(os.fsdecode((operation / "original-hook").read_bytes()))
    payload = sys.stdin.buffer.read()
    if sys.argv[1] == "prepared":
        refs = {line.rsplit(b" ", 1)[-1] for line in payload.splitlines()}
        head = (operation.parent / "HEAD").read_bytes().strip()
        if head.startswith(b"ref: ") and head[5:] in refs:
            # Backend files блокирует HEAD для reflog, даже если хук получил только имя ветки
            refs.add(b"HEAD")
        for name in sorted(refs):
            ref = Path(os.fsdecode(name))
            if (ref != Path("HEAD") and (not ref.parts or ref.parts[0] != "refs")) or ".." in ref.parts:
                continue
            lock = ref.with_name(ref.name + ".lock")
            pin = operation / "pins" / lock
            pin.parent.mkdir(parents=True, exist_ok=True)
            pin.unlink(missing_ok=True)
            try:
                # Жёсткая ссылка сохраняет идентичность lock-файла после завершения Git
                os.link(operation.parent / lock, pin, follow_symlinks=False)
            except FileNotFoundError:
                pass
    if os.access(original, os.X_OK) and original.is_file():
        with tempfile.TemporaryFile() as stream:
            stream.write(payload)
            stream.seek(0)
            os.dup2(stream.fileno(), sys.stdin.fileno())
            try:
                os.execv(original, [str(original), *sys.argv[1:]])
            except OSError as error:
                if error.errno != errno.ENOEXEC:
                    raise
                os.execv("/bin/sh", ["sh", str(original), *sys.argv[1:]])


def recover_git_locks(git_dir):
    operation = git_dir / GIT_OPERATION
    if not operation.exists():
        return
    pins = operation / "pins"
    expected_file = operation / "expected.json"
    expected = set(json.loads(expected_file.read_text(encoding="utf-8"))) if expected_file.exists() else set()
    recorded = {pin.relative_to(pins).as_posix() for pin in pins.rglob("*.lock")}
    for name in sorted(expected | recorded):
        relative = PurePosixPath(name)
        if relative not in (PurePosixPath("HEAD.lock"), PurePosixPath("index.lock")) and (
            relative.parts[:1] != ("refs",) or ".." in relative.parts or not relative.name.endswith(".lock")
        ):
            raise InventoryError("invalid Git lock recovery record")
        lock = git_dir / relative
        try:
            info = lock.lstat()
        except FileNotFoundError:
            continue
        # При наличии жёсткой ссылки совпадение inode обязательно
        owned = os.path.samestat(info, (pins / relative).lstat()) if name in recorded else (
            info.st_uid == os.geteuid() and info.st_nlink == 1
        )
        if stat.S_ISREG(info.st_mode) and owned:
            lock.unlink()
            LOG.info("Recovered Git lock %s", lock.relative_to(git_dir))
    shutil.rmtree(operation)


def check_snapshot_names(config):
    if os.name == "posix":
        limit = os.pathconf(config.repository, "PC_NAME_MAX")
    else:
        limit = 255
    for source in config.sources:
        name = os.fsencode(source.snapshot) if os.name == "posix" else source.snapshot.encode("utf-16-le")
        units = len(name) if os.name == "posix" else len(name) // 2
        if limit != -1 and units > limit:
            raise InventoryError(f"snapshot name is too long for {escaped(str(source.directory))}; set snapshot explicitly")


def tree_entry(git, commit, name):
    if commit:
        row = git.run("ls-tree", "-z", commit, "--", name)
        if row:
            mode, kind, oid = row.split(b"\t", 1)[0].decode("ascii").split()
            return mode, oid
    return None


def worktree_entry(git, name):
    path = git.config.repository / name
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise InventoryError(f"managed path must be a regular file: {name}")
    oid = git.run("hash-object", "--no-filters", "--", name).decode().strip()
    return "100644", oid


def check_managed_paths(git, head, names):
    attributes = git.run("check-attr", "-z", "filter", "ident", "text", "eol", "crlf",
                         "working-tree-encoding", "--", *names).split(b"\0")
    for name, attribute, value in zip(attributes[::3], attributes[1::3], attributes[2::3]):
        if value not in (b"unspecified", b"unset"):
            raise InventoryError(f"incompatible Git attribute {attribute.decode()} on {name.decode('utf-8')}")
    for name in names:
        existing = worktree_entry(git, name)
        tracked = tree_entry(git, head, name)
        if existing is None and tracked is None:
            continue
        if existing != tracked:
            raise InventoryError(f"managed path conflicts with an existing file: {name}")
        entry = git.run("log", "-1", "--format=%H%n%s%n%b", head, "--", name).decode().splitlines()
        commit, subject, *body = entry
        if subject != COMMIT_MESSAGE:
            raise InventoryError(f"existing file does not belong to NAS inventory: {name}")
        if COMMIT_TRAILER in body:
            continue
        # Старые коммиты утилиты распознаём по отчёту, сохранённому вместе со снимком
        report = git.run("show", f"{commit}:{SUMMARY}", allowed=(0, 128))
        if b"\nScan status: SUCCESS\n" not in report or (
            name != SUMMARY and f"\n  {name}\n".encode() not in report
        ):
            raise InventoryError(f"existing file does not belong to NAS inventory: {name}")


def finish_transaction(git, directory, git_dir):
    # Обновление ссылки ветки публикует весь коммит атомарно
    transaction = json.loads((directory / "transaction.json").read_text(encoding="utf-8"))
    branch = transaction["branch"]
    old, new = transaction["old"], transaction["new"]
    current = git.head()
    if git.run("symbolic-ref", "HEAD").decode().strip() != branch or current not in (old, new):
        raise InventoryError("data repository branch changed during publication")
    check_git_locks(git_dir, (branch, "HEAD", "index"))
    for name in transaction["files"]:
        old_entry, new_entry = tree_entry(git, old, name), tree_entry(git, new, name)
        indexed = git.run("ls-files", "--stage", "-z", "--", name)
        valid_index = [
            f"{mode} {oid} 0\t{name}\0".encode() if entry else b""
            for entry in (old_entry, new_entry) for mode, oid in (entry or ("", ""),)
        ]
        if indexed not in valid_index or worktree_entry(git, name) not in (old_entry, new_entry):
            raise InventoryError(f"managed path changed during publication: {name}")
    if current == old:
        git.run("update-ref", "-m", COMMIT_MESSAGE, branch, new, old or "0" * len(new),
                lock_refs=(branch, "HEAD"))
    for name in transaction["files"]:
        replacement = directory / "replacement"
        shutil.copyfile(directory / "snapshots" / name, replacement)
        os.replace(replacement, git.config.repository / name)
    git.run("reset", "--no-refresh", new, "--", *transaction["files"], lock_refs=("index",))
    (directory / "transaction.json").unlink()
    LOG.info("Git commit saved: %s", new)


def check_storage(git):
    count = int(git.run("rev-list", "--count", "HEAD"))
    size = 0
    for root, dirs, files in os.walk(git.config.repository, onerror=raise_error):
        for name in dirs + files:
            entry = (Path(root) / name).lstat()
            if stat.S_ISREG(entry.st_mode) or stat.S_ISLNK(entry.st_mode):
                size += entry.st_size
    if count >= git.config.commit_limit:
        LOG.warning("Commit count %d reached threshold %d", count, git.config.commit_limit)
    if size >= git.config.size_limit:
        LOG.warning("Repository size %d bytes reached threshold %d", size, git.config.size_limit)


def raise_error(error):
    raise error


def tracking_ref(git, branch):
    refspecs = git.run("config", "--get-all", "remote.origin.fetch", allowed=(0, 1)).decode().splitlines()

    def match(pattern):
        prefix, wildcard, suffix = pattern.partition("*")
        if not wildcard:
            return "" if pattern == branch else None
        end = len(branch) - len(suffix)
        if end >= len(prefix) and branch.startswith(prefix) and branch.endswith(suffix):
            return branch[len(prefix):end]
        return None

    for spec in refspecs:
        if spec.startswith("^") and match(spec[1:]) is not None:
            return None
    for spec in refspecs:
        source, sep, target = spec.lstrip("+").partition(":")
        if sep and target.startswith("refs/"):
            middle = match(source)
            if middle is not None:
                # Git обновляет только первое подходящее назначение
                return target.replace("*", middle)
    return None


def push(git, git_dir, branch):
    tracking = tracking_ref(git, branch)
    refs = (tracking, "HEAD") if tracking == branch else (tracking,) if tracking else ()
    git.run("push", "origin", f"HEAD:{branch}", lock_refs=refs)
    check_git_locks(git_dir, refs)
    if tracking:
        local = git.run("rev-parse", "--verify", "--quiet", tracking, allowed=(0, 1)).decode().strip()
        if local != git.head():
            raise InventoryError(f"Git push left {tracking} out of date")
    LOG.info("Git push succeeded")


def run(config):
    git = Git(config)
    root = Path(os.fsdecode(git.run("rev-parse", "--show-toplevel").rstrip(b"\r\n")))
    actual_git_dir, common_dir = (
        Path(os.fsdecode(path)) for path in
        git.run("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").splitlines()
    )
    git_dir = config.repository / ".git"
    if (root.resolve() != config.repository.resolve() or not git_dir.is_dir() or git_dir.is_symlink()
            or actual_git_dir.resolve() != git_dir.resolve() or common_dir.resolve() != git_dir.resolve()):
        raise InventoryError("repository must be a regular Git clone with its own .git directory")
    if config.repository.stat().st_dev != git_dir.stat().st_dev:
        raise InventoryError("data repository and .git must be on the same filesystem")
    with exclusive_run(git_dir / "nas-inventory.lock") as lock_fd:
        git.lock_fd = lock_fd
        recover_git_locks(git_dir)
        directory = git_dir / "nas-inventory"
        if (directory / "transaction.json").exists():
            LOG.info("Recovering interrupted Git publication")
            finish_transaction(git, directory, git_dir)
        check_snapshot_names(config)
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir()
        snapshots = directory / "snapshots"
        snapshots.mkdir()
        try:
            names = [source.snapshot for source in config.sources]
            managed = [*names, SUMMARY]
            branch = git.run("symbolic-ref", "HEAD").decode().strip()
            old = git.head()
            check_managed_paths(git, old, managed)
            if git.run("status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching", "--", *managed):
                raise InventoryError("managed snapshots or report have local changes")
            if git.run("ls-files", "--unmerged"):
                raise InventoryError("data repository has unresolved conflicts")
            if any((git_dir / state).exists() for state in (
                "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer",
                "index.lock", "HEAD.lock", branch + ".lock",
            )):
                raise InventoryError("data repository has an active Git operation or lock")

            messages, duration = scan(config, snapshots)
            commit_index = directory / "commit-index"
            git.run("read-tree", old or "--empty", index=commit_index)
            for name in names:
                git.stage(snapshots, name, commit_index)
            changed_paths = git.run("diff", "--cached", "--no-renames", "--name-only", "-z", "--", *names, index=commit_index)
            changed = set(changed_paths.decode("utf-8").split("\0"))
            changed = [name for name in names if name in changed]
            if changed:
                lines = ["Changed snapshots:", *(f"  {name}" for name in changed)]
            else:
                lines = ["No snapshot changes"]
            lines += [f"Scan duration: {duration:.1f}s", "Scan status: SUCCESS"]
            for line in lines:
                LOG.info("%s", line)
            if changed:
                (snapshots / SUMMARY).write_text(
                    "\n".join([messages[0], "", *messages[1:], "", *lines[:-2], "", *lines[-2:]]) + "\n",
                    encoding="utf-8", newline="\n",
                )
                git.stage(snapshots, SUMMARY, commit_index)
                tree = git.run("write-tree", index=commit_index).decode().strip()
                parent = ["-p", old] if old else []
                new = git.run("commit-tree", tree, *parent, "-m", COMMIT_MESSAGE, "-m", COMMIT_TRAILER).decode().strip()
                pending = directory / "pending.json"
                pending.write_text(json.dumps({
                    "branch": branch, "old": old, "new": new, "files": [*changed, SUMMARY],
                }), encoding="utf-8")
                # Сохраняем план восстановления до изменения ветки и рабочих файлов
                os.replace(pending, directory / "transaction.json")
                finish_transaction(git, directory, git_dir)
        finally:
            if not (directory / "transaction.json").exists():
                shutil.rmtree(directory)
        push(git, git_dir, branch)
        check_storage(git)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/nas-inventory/config.toml"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    started = time.monotonic()
    LOG.info("NAS inventory started")
    try:
        run(load_config(args.config))
    except InventoryError as error:
        LOG.error("%s", error)
        return 1
    except (OSError, ValueError, KeyError, TypeError, RecursionError, StopIteration, AttributeError) as error:
        LOG.error("Inventory failed (%s, errno=%s)", type(error).__name__, getattr(error, "errno", None))
        return 1
    finally:
        LOG.info("Run duration: %.1fs", time.monotonic() - started)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
