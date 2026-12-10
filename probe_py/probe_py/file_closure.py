import json
import os
import pathlib
import random
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import typing
import warnings

import rich.console
import typer

from . import ptypes
from .headers import Exec, InitExecEpoch, Op, Open, PathArg
from .ptypes import InodeVersion, Pid, ProbeLog, initial_exec_no

type InodeKey = tuple[int, int, int]


def build_oci_image(
    probe_log: ProbeLog,
    image_name: str,
    console: rich.console.Console,
    *,
    push_docker: bool,
    verbose: bool,
) -> None:
    root_pid = get_root_pid(probe_log)
    if root_pid is None:
        console.print("Could not find root process; Are you sure this probe_log is valid?")
        raise typer.Exit(code=1)
    init_exec = get_root_init_exec(probe_log, root_pid, console)
    with tempfile.TemporaryDirectory() as _tmpdir:
        tmpdir = pathlib.Path(_tmpdir)
        copy_file_closure(
            probe_log,
            tmpdir,
            copy=True,
            verbose=verbose,
            console=console,
        )

        buildah = os.environ.get("PROBE_BUILDAH") or shutil.which("buildah")
        if buildah is None:
            console.print(
                "Buildah not found; should be included in probe-bundled? for other packages, please install Buildah separately",
                style="red",
            )
            raise typer.Exit(code=1)

        # Start container
        container_id = f"probe-{random.randint(0, 2**32 - 1):08x}"
        _run(
            [buildah, "from", "--name", container_id, "scratch"],
            console=console,
            verbose=verbose,
        )

        # Copy relevant files
        _run(
            [buildah, "copy", container_id, str(tmpdir), "/"],
            console=console,
            verbose=verbose,
        )

        # Set up other config (env, cmd, entrypoint)
        args = [os.fsdecode(arg) for arg in init_exec.argv]
        env = []
        for key_val in init_exec.env:
            if key_val.startswith(b"LD_PRELOAD="):
                continue
            if b"$" in key_val:
                # TODO: figure out how to escape money
                console.log(
                    f"Skipping {key_val.decode(errors='surrogate')} because $ confuses Buildah.",
                )
                continue
            env.append("--env")
            env.append(key_val.decode(errors="surrogate"))
        working_directory = os.fsdecode(probe_log.process_tree_context.working_directory)
        _run(
            [
                buildah,
                "config",
                "--workingdir",
                working_directory,
                # Passing a JSON array uses exec form, so the image does not
                # need a shell just to split the command into arguments.
                "--cmd",
                json.dumps(args),
                *env,
                container_id,
            ],
            console=console,
            verbose=verbose,
        )

        # Commit (exports OCI image; podman can read it from here)
        _run(
            [buildah, "commit", "--rm", container_id, image_name],
            console=console,
            verbose=verbose,
        )

        # Export to docker, if requested
        if push_docker:
            _run(
                [buildah, "push", image_name, f"docker-daemon:{image_name}"],
                console=console,
                verbose=verbose,
            )


def _run(
    cmd: list[str],
    *,
    console: rich.console.Console,
    verbose: bool,
) -> None:
    if verbose:
        console.print(shlex.join(cmd))
    subprocess.run(
        cmd,
        check=True,
        capture_output=not verbose,
        text=True,
    )


def get_root_init_exec(
    probe_log: ProbeLog,
    root_pid: Pid,
    console: rich.console.Console,
) -> InitExecEpoch:
    thread_ops = (
        probe_log.processes[root_pid].execs[initial_exec_no].threads[root_pid.main_thread()].ops
    )
    if not thread_ops or not isinstance(thread_ops[0].data, InitExecEpoch):
        console.print("First op is not InitExecEpoch. Are you sure this probe_log is valid?")
        raise typer.Exit(code=1)
    return thread_ops[0].data


def get_files(
    probe_log: ProbeLog,
    console: rich.console.Console,
) -> typing.Iterator[tuple[Op, pathlib.Path, PathArg | None]]:
    root_pid = get_root_pid(probe_log)
    if root_pid is None:
        console.print("Could not find root process; Are you sure this probe_log is valid?")
        raise typer.Exit(code=1)
    get_root_init_exec(probe_log, root_pid, console)

    cwd = pathlib.Path(os.fsdecode(probe_log.process_tree_context.working_directory))
    for _pid, process in sorted(probe_log.processes.items()):
        for _exec_epoch_no, exec_epoch in sorted(process.execs.items()):
            for _tid, thread in sorted(exec_epoch.threads.items()):
                for op in thread.ops:
                    data = op.data
                    if isinstance(data, InitExecEpoch):
                        for path in _init_exec_paths(data, cwd):
                            yield op, path, data.exe
                    elif isinstance(data, Open):
                        if op.ferrno != 0:
                            continue
                        # PROBE_RECORD_REALPATHS gives us the resolved path
                        # directly, so we do not need to track directory fds.
                        resolved_path = (
                            pathlib.Path(os.fsdecode(data.real_path))
                            if data.real_path is not None
                            else _path_from_path_arg(data.path, cwd)
                        )
                        yield op, resolved_path, data.path
                    elif isinstance(data, Exec) and op.ferrno == 0:
                        yield op, _path_from_path_arg(data.path, cwd), data.path


def _init_exec_paths(
    init_exec: InitExecEpoch,
    cwd: pathlib.Path,
) -> list[pathlib.Path]:
    paths = list[pathlib.Path]()

    # Some versions of libprobe do not record ``exe`` as a usable path. The
    # command in ``argv`` is the path that the user actually invoked, so it is
    # a useful fallback (and it also resolves commands found on $PATH).
    argv0_path = _resolve_argv0(init_exec.argv, init_exec.env, cwd)
    if argv0_path is not None and argv0_path.exists():
        paths.append(argv0_path)

    exe_path = _path_from_path_arg(init_exec.exe, cwd)
    if exe_path.exists() and exe_path not in paths:
        paths.append(exe_path)

    if not paths:
        # Let copy_file_closure produce a useful error if the file really is
        # missing.
        if exe_path is not None:
            paths.append(exe_path)
        elif argv0_path is not None:
            paths.append(argv0_path)

    return paths


def _resolve_argv0(
    argv: typing.Sequence[bytes],
    env: typing.Sequence[bytes],
    cwd: pathlib.Path,
) -> pathlib.Path | None:
    if not argv:
        return None
    argv0 = os.fsdecode(argv[0])
    if argv0.startswith("/"):
        return pathlib.Path(os.path.normpath(argv0))
    if "/" in argv0:
        return pathlib.Path(os.path.normpath(cwd / argv0))

    path_value = next(
        (os.fsdecode(item[5:]) for item in env if item.startswith(b"PATH=")),
        "",
    )
    if not path_value:
        path_value = os.environ.get("PATH", "")
    for directory in path_value.split(os.pathsep):
        candidate = pathlib.Path(directory or cwd) / argv0
        if candidate.exists():
            return candidate
    return None


def copy_file_closure(
    probe_log: ProbeLog,
    destination: pathlib.Path,
    console: rich.console.Console,
    *,
    copy: bool,
    verbose: bool,
) -> None:
    """
    Extract files used by the application recorded in probe_log to destination.

    If the required files are recorded in probe_log, we will use those.
    However, probe_log only captures files that get mutated _during the $cmd_.
    We assume the rest of the files will not change between the time of `probe record $cmd` and `probe oci-image`.
    (so probably run those back-to-back).
    For the files not included in probe_log, we will use the current copy on-disk.
    However, we will test to ensure it is the same version as recorded in probe_log.

    `copy` refers to whether we should copy files from disk or symlink them.
    """
    to_copy: dict[pathlib.Path, list[InodeVersion | None]] = {}
    to_copy_exes: set[pathlib.Path] = set()

    def add(path: pathlib.Path, inode_version: InodeVersion | None) -> None:
        versions = to_copy.setdefault(path, [])
        if inode_version not in versions:
            versions.append(inode_version)
        # A symlink is not useful unless its target is in the image too. This
        # matters for shared libraries, whose SONAMEs are usually symlinks, as
        # well as for the dynamic loader.
        try:
            if path.is_symlink():
                target = path.readlink()
                target_path = pathlib.Path(
                    os.path.normpath(target if target.is_absolute() else path.parent / target),
                )
                if target_path not in to_copy and (
                    target_path.exists() or target_path.is_symlink()
                ):
                    add(target_path, None)
        except OSError:
            pass

    for op, resolved_path, _path in get_files(probe_log, console=console):
        data = op.data
        inode_version = (
            InodeVersion.from_ops_inode(data.inode) if isinstance(data, (Open, Exec)) else None
        )
        add(resolved_path, inode_version)
        if isinstance(data, (Exec, InitExecEpoch)) or (
            isinstance(data, Open) and stat.S_ISREG(data.inode.mode) and data.inode.mode & 0o111
        ):
            to_copy_exes.add(resolved_path)

    shell = os.environ.get("SHELL")
    if shell and pathlib.Path(shell).exists():
        add(pathlib.Path(shell), None)
        to_copy_exes.add(pathlib.Path(shell))

    # Make sure the working directory exists in the image even if no file under
    # it was ever opened.
    cwd = pathlib.Path(os.fsdecode(probe_log.process_tree_context.working_directory))
    if cwd.is_absolute():
        add(cwd, None)

    # For executables, we also have to use LDD to get the required dyn libs.
    # There is a task in tasks.md for pushing this into libprobe the same way we
    # do for searching for executables on $PATH.
    for executable in sorted(to_copy_exes):
        dependent_dlibs = set[str]()
        _get_dlibs(executable, dependent_dlibs)
        for dependent_dlib in sorted(dependent_dlibs):
            add(pathlib.Path(dependent_dlib), None)

    copied_files = probe_log.copied_files
    if copied_files is None:
        msg = "PROBE log appears to not contain inodes"
        raise ValueError(msg)
    copied_by_inode = dict[InodeKey, list[tuple[InodeVersion, pathlib.Path]]]()
    for inode_version, contents in copied_files.items():
        copied_by_inode.setdefault(_inode_key(inode_version), []).append(
            (inode_version, contents),
        )

    for resolved_path, inode_versions in to_copy.items():
        if any(resolved_path.is_relative_to(forbidden_path) for forbidden_path in forbidden_paths):
            if verbose:
                console.print(f"Skipping {resolved_path}")
            continue
        destination_path = destination / resolved_path.relative_to("/")
        destination_path.parent.mkdir(exist_ok=True, parents=True)

        copied_contents = None
        for inode_version in inode_versions:
            if (
                inode_version is not None
                and (copied_contents := _find_copied_contents(copied_by_inode, inode_version))
                is not None
            ):
                break

        if copied_contents is not None:
            if verbose:
                console.print(f"Copying {resolved_path} from probe_log")
            _copy_file(copied_contents, destination_path, copy=copy, symlink=False)
        elif resolved_path.is_dir():
            destination_path.mkdir(exist_ok=True, parents=True)
        elif resolved_path.exists() or resolved_path.is_symlink():
            if any(
                inode_version is not None
                and InodeVersion.from_local_path(resolved_path) != inode_version
                for inode_version in inode_versions
            ):
                warnings.warn(
                    ptypes.UnusualProbeLog(
                        f"{resolved_path} changed in between the time of `probe record` and now.",
                    ),
                    stacklevel=2,
                )
            if verbose:
                verb = "Copying" if copy else "Hardlinking"
                console.print(f"{verb} {resolved_path} from disk")
            _copy_file(resolved_path, destination_path, copy=copy, symlink=True)
        else:
            msg = f"{resolved_path} disappeared since `probe record`"
            raise RuntimeError(msg)


def _copy_file(
    source: pathlib.Path,
    destination: pathlib.Path,
    *,
    copy: bool,
    symlink: bool,
) -> None:
    if destination.exists() or destination.is_symlink():
        if destination.is_dir():
            shutil.rmtree(destination)
        else:
            destination.unlink()
    if copy:
        shutil.copy2(source, destination, follow_symlinks=not symlink)
    else:
        destination.hardlink_to(source)


def _inode_key(inode_version: InodeVersion) -> InodeKey:
    return (
        inode_version.inode.device.major_id,
        inode_version.inode.device.minor_id,
        inode_version.inode.number,
    )


def _find_copied_contents(
    copied_by_inode: typing.Mapping[InodeKey, list[tuple[InodeVersion, pathlib.Path]]],
    inode_version: InodeVersion,
) -> pathlib.Path | None:
    candidates = copied_by_inode.get(_inode_key(inode_version))
    if not candidates:
        return None
    for candidate_version, contents in candidates:
        if (
            candidate_version.mtime == inode_version.mtime
            and candidate_version.size == inode_version.size
        ):
            return contents
    # Files are normally copied at most once per inode, and the metadata in an
    # op may describe the file after it was modified. Fall back to the copy we
    # have for this inode.
    return candidates[0][1]


def _path_from_path_arg(path: PathArg, cwd: pathlib.Path) -> pathlib.Path:
    if not path.name:
        return cwd
    name = os.fsdecode(path.name)
    if name.startswith("/"):
        return pathlib.Path(os.path.normpath(name))
    return pathlib.Path(os.path.normpath(cwd / name))


def get_root_pid(probe_log: ProbeLog) -> Pid | None:
    possible_root = list[Pid]()
    for pid, process in probe_log.processes.items():
        first_op = process.execs[initial_exec_no].threads[pid.main_thread()].ops[0].data
        assert isinstance(first_op, InitExecEpoch)
        possible_root.append(pid)
    if possible_root:
        # TODO: Fix this; min works for Linux because PIDs are assigned sequentially
        return min(possible_root)
    return None


ldd_regex = re.compile(r"(?P<path>/\S+)")
ldd = shutil.which("ldd")


def _get_dlibs(exe_or_dlib: pathlib.Path, found: set[str]) -> None:
    if not ldd or not exe_or_dlib.exists():
        return
    proc = subprocess.run(
        [ldd, str(exe_or_dlib)],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        # Static executables, shell scripts, and non-ELF files do not have
        # dynamic library dependencies.
        return
    for match in ldd_regex.finditer(proc.stdout):
        path = match.group("path")
        if path is not None and path not in found:
            found.add(path)
            _get_dlibs(pathlib.Path(path), found)


forbidden_paths = [
    pathlib.Path("/dev"),
    pathlib.Path("/proc"),
    pathlib.Path("/sys"),
]
