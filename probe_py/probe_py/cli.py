import collections
import contextlib
import dataclasses
import enum
import json
import os
import pathlib
import pdb  # noqa: T100
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import typing
import warnings
from typing import Annotated

import charmonium.time_block
import msgspec
import prov.dot
import rich.console
import rich.pretty
import sqlalchemy.orm
import tqdm
import typer
import yaml

from . import dataflow_graph as dataflow_graph_module
from . import (
    export_rdf,
    file_closure,
    graph_utils,
    parser,
    ptypes,
    ssh_argparser,
    util,
    validators,
    workflows,
)
from . import hb_graph as hb_graph_module
from . import headers as ops
from . import scp as scp_module
from .persistent_provenance_db import get_engine

console = rich.console.Console(stderr=True)

project_root = pathlib.Path(__file__).resolve().parent.parent.parent.parent

app = typer.Typer(pretty_exceptions_show_locals=False)
export_app = typer.Typer()
app.add_typer(export_app, name="export")

strict_option = typer.Option(
    "--strict/--loose",
    help="Whether to fail when PROBE generates warnings",
)
debug_option = typer.Option(
    "--debug/--no-debug",
    help="Whether to enter a debugger on errors",
)
verbose_option = typer.Option(
    "--verbose/--no-verbose",
    help="Whether to have verbose output",
)


def restore_sanity(strict: bool, debug: bool) -> None:
    # Typer messes with the excepthook
    sys.excepthook = sys.__excepthook__
    if strict:
        warnings.filterwarnings(
            "error",
            category=ptypes.UnusualProbeLog,
        )
    else:
        warnings.filterwarnings(
            "always",
            category=ptypes.UnusualProbeLog,
        )
    if debug:
        pdb.set_trace()  # noqa: T100


probe_log_help = typer.Option(
    "--probe-log",
    "-f",
    help="output file written by `probe record -o $file`.",
)


@app.command()
@charmonium.time_block.decor(print_start=False)
def validate(
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    should_have_files: Annotated[
        bool,
        typer.Option(help="Whether to check that the probe_log was run with copied files."),
    ] = False,
    strict: Annotated[bool, strict_option] = True,
    debug: Annotated[bool, debug_option] = False,
) -> None:
    """Sanity-check probe_log and report errors."""
    restore_sanity(strict, debug)
    warning_free = True
    warnings.filterwarnings(
        "always",
        category=ptypes.UnusualProbeLog,
    )
    with parser.parse_probe_log_ctx(probe_log) as probe_log_obj:
        for inode, contents in (probe_log_obj.copied_files or {}).items():
            content_length = contents.stat().st_size
            if inode.size != content_length:
                console.print(f"Blob for {inode} has actual size {content_length}", style="red")
                warning_free = False
        # At this point, the inode storage is gone, but the probe_log is already in memory
    if should_have_files and not probe_log_obj.copied_files:
        warning_free = False
        console.print("No files stored in probe log", style="red")
    for warning in validators.validate_probe_log(probe_log_obj):
        warning_free = False
        console.print(warning, style="red")
    if not warning_free:
        raise typer.Exit(code=1)


class OpType(enum.StrEnum):
    ALL = enum.auto()
    MINIMAL = enum.auto()
    FILE = enum.auto()
    SUCCESSFUL = enum.auto()


class FileInfoFormat(enum.StrEnum):
    TEXT = enum.auto()
    YAML = enum.auto()


class FileListType(enum.StrEnum):
    INTERNAL_PYTHON = "internal-python"
    ALL_PYTHON = "all-python"


@export_app.command()
@charmonium.time_block.decor(print_start=False)
def hb_graph(
    output: Annotated[
        pathlib.Path,
        typer.Argument(),
    ] = pathlib.Path("hb-graph.dot"),
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    retain: Annotated[
        OpType,
        typer.Option(help="Which ops to include in the graph? There are quite a few."),
    ] = OpType.SUCCESSFUL,
    show_op_number: Annotated[
        bool,
        typer.Option(help="Whether to show the op number in the output."),
    ] = False,
    strict: Annotated[bool, strict_option] = True,
    debug: Annotated[bool, debug_option] = False,
) -> None:
    """
    Write a happens-before graph on the operations in probe_log.

    Each operation is an individual exec, open, close, fork, etc.

    If there is a path between two operations A to B, then A happens before B.

    Supports .png, .svg, and .dot
    """
    restore_sanity(strict, debug)
    probe_log_obj = parser.parse_probe_log(probe_log)
    hbg = hb_graph_module.probe_log_to_hb_graph(probe_log_obj)
    match retain:
        case OpType.ALL:
            pass
        case OpType.MINIMAL:
            hbg = hb_graph_module.retain_only(
                probe_log_obj,
                hbg,
                lambda _node, op: isinstance(op.data, ops.InitExecEpoch),
            )
        case OpType.FILE:
            hbg = hb_graph_module.retain_only(
                probe_log_obj,
                hbg,
                lambda _node, op: isinstance(op.data, (ops.Open, ops.Close, ops.Dup, ops.Exec)),
            )
        case OpType.SUCCESSFUL:
            hbg = hb_graph_module.retain_only(
                probe_log_obj,
                hbg,
                lambda _node, op: (
                    getattr(op.data, "ferrno", 0) == 0 and not isinstance(op.data, ops.Readdir)
                ),
            )
    hb_graph_module.label_nodes(probe_log_obj, hbg, add_op_no=show_op_number)
    graph_utils.serialize_graph(hbg, output)


@export_app.command()
@charmonium.time_block.decor(print_start=False)
def dataflow_graph(
    output: Annotated[
        pathlib.Path,
        typer.Argument(),
    ] = pathlib.Path("dataflow-graph.dot"),
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    ignore_paths: Annotated[
        str,
        typer.Option(help="Comma-separated glob/fnmatch"),
    ] = "/nix/store/*,/dev/*,/proc/*,/sys/*,*.pyc,*/.local/state/nix/profile/*,*/.venv/*,/tmp/*",
    include_paths: Annotated[
        str,
        typer.Option(help="Comma-separated glob/fnmatch"),
    ] = "",
    strict: Annotated[bool, strict_option] = True,
    debug: Annotated[bool, debug_option] = False,
    verbose: Annotated[bool, verbose_option] = False,
    conservative: Annotated[
        bool,
        typer.Option(help="Err on the side of adding an edge rather than missing one."),
    ] = False,
) -> None:
    """
    Write a dataflow graph for probe_log.

    Dataflow shows the name of each process, its read files, and its write files.
    """
    restore_sanity(strict, debug)
    probe_log_obj = parser.parse_probe_log(probe_log)
    hbg = hb_graph_module.probe_log_to_hb_graph(probe_log_obj)

    analysis, dfg = dataflow_graph_module.hb_graph_to_dataflow_graph(
        probe_log_obj,
        hbg,
        verbose=verbose,
        loose=not strict,
        conservative=conservative,
        ignore_paths=ignore_paths.split(","),
        include_paths=include_paths.split(","),
    )
    initial_wd = pathlib.Path(probe_log_obj.process_tree_context.working_directory.decode())
    dataflow_graph_module.label_nodes(
        analysis,
        dfg,
        relative_to=initial_wd,
    )
    graph_utils.serialize_graph(dfg, output)


@export_app.command()
@charmonium.time_block.decor(print_start=False)
def workflow(
    output: Annotated[
        pathlib.Path,
        typer.Option(),
    ] = pathlib.Path("workflow.yaml"),
    ignore_paths: Annotated[
        str,
        typer.Option(help="Comma-separated glob/fnmatch"),
    ] = "/nix/store/*,/dev/*,/proc/*,/sys/*,*.pyc,*/.local/state/nix/profile/*,*/.venv/*,/tmp/*",
    include_paths: Annotated[
        str,
        typer.Option(help="Comma-separated glob/fnmatch"),
    ] = "",
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    strict: Annotated[bool, strict_option] = True,
    debug: Annotated[bool, debug_option] = False,
    verbose: Annotated[bool, verbose_option] = False,
    conservative: Annotated[
        bool,
        typer.Option(help="Err on the side of adding an edge rather than missing one."),
    ] = False,
) -> None:
    restore_sanity(strict, debug)
    probe_log_obj = parser.parse_probe_log(probe_log)
    hbg = hb_graph_module.probe_log_to_hb_graph(probe_log_obj)
    analysis, dfg = dataflow_graph_module.hb_graph_to_dataflow_graph(
        probe_log_obj,
        hbg,
        verbose=verbose,
        loose=not strict,
        conservative=conservative,
        ignore_paths=ignore_paths.split(","),
        include_paths=include_paths.split(","),
    )
    workflow = workflows.workflowize(probe_log_obj, analysis, dfg)
    if output.suffix.lower() == ".yaml":
        workflows.serialize_yaml(workflow, output)
    elif output.name.lower() == "makefile":
        workflows.serialize_makefile(workflow, output)
    else:
        msg = f"Unrecognized suffix, {output.suffix}"
        raise ValueError(msg)


@export_app.command()
@charmonium.time_block.decor(print_start=False)
def w3c_prov(
    rdf_output: Annotated[
        pathlib.Path,
        typer.Option(),
    ] = pathlib.Path("provenance.ttl"),
    graphical_output: Annotated[
        pathlib.Path,
        typer.Option(),
    ] = pathlib.Path("provenance.dot"),
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    ignore_paths: Annotated[
        str,
        typer.Option(help="Comma-separated glob/fnmatch"),
    ] = "/nix/store/*,*/__pycache__/*,/dev/*,/proc/*,/sys/*,*.pyc,*/.local/state/nix/profile/*",
    include_paths: Annotated[
        str,
        typer.Option(help="Comma-separated glob/fnmatch"),
    ] = "",
    strict: Annotated[bool, strict_option] = True,
    debug: Annotated[bool, debug_option] = False,
    verbose: Annotated[bool, verbose_option] = False,
    conservative: Annotated[
        bool,
        typer.Option(help="Err on the side of adding an edge rather than missing one."),
    ] = False,
) -> None:
    restore_sanity(strict, debug)
    probe_log_obj = parser.parse_probe_log(probe_log)
    hbg = hb_graph_module.probe_log_to_hb_graph(probe_log_obj)
    analysis, dfg = dataflow_graph_module.hb_graph_to_dataflow_graph(
        probe_log_obj,
        hbg,
        verbose=verbose,
        loose=not strict,
        conservative=conservative,
        ignore_paths=ignore_paths.split(","),
        include_paths=include_paths.split(","),
    )
    rdf_graph, prov_document = export_rdf.export_rdf_graph(probe_log_obj, analysis, dfg)
    rdf_graph.serialize(destination=str(rdf_output))
    prov_document_dot = prov.dot.prov_to_dot(
        prov_document,
        use_labels=True,
        show_nary=False,
        show_element_attributes=False,
        show_relation_attributes=False,
    )
    output_format = {
        ".dot": "raw",
        ".svg": "svg",
        ".png": "png",
        ".pdf": "pdf",
    }.get(graphical_output.suffix)
    if output_format is None:
        msg = f"Unsupported output type for pydot: {graphical_output.suffix}"
        raise RuntimeError(msg)
    prov_document_dot.write(str(graphical_output), format=output_format)


@export_app.command()
def store_dataflow_graph(
    probe_log: Annotated[  # noqa: ARG001
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
) -> None:
    # probe_log = parser.parse_probe_log(probe_log)
    # hbg = hb_graph_module.probe_log_to_hb_graph(probe_log)
    # dfg = dataflow_graph_module.hb_graph_to_dataflow_graph(probe_log, hbg, True)
    engine = get_engine()
    with sqlalchemy.orm.Session(engine) as session:
        raise NotImplementedError
        # for node in dfg.nodes():
        # if isinstance(node, ProcessNode):
        #     new_process = Process(process_id = int(node.pid), parent_process_id = 0, cmd = shlex.join(node.cmd), time = datetime.datetime.now())
        #     session.add(new_process)

        # for (node1, node2) in dfg.edges():
        # if isinstance(node1, ProcessNode) and isinstance(node2, ProcessNode):
        #     parent_process_id = node1.pid
        #     child_process = session.get(Process, node2.pid)
        #     if child_process:
        #         child_process.parent_process_id = parent_process_id

        # elif isinstance(node1, ProcessNode) and isinstance(node2, FileAccess):
        #     inode_info = node2.inode_version
        #     host = get_host_name()
        #     stat_info = os.stat(node2.path)
        #     mtime = int(stat_info.st_mtime * 1_000_000_000)
        #     size = stat_info.st_size
        #     new_output_inode = ProcessThatWrites(
        #         inode=inode_info.inode,
        #         process_id=node1.pid,
        #         device=inode_info.inode.device,
        #         host=host,
        #         path=node2.path,
        #         mtime=mtime,
        #         size=size,
        #     )
        #     session.add(new_output_inode)

        # elif isinstance(node1, FileAccess) and isinstance(node2, ProcessNode):
        #     inode_info = node1.inode_version
        #     host = get_host_name()
        #     stat_info = os.stat(node1.path)
        #     mtime = int(stat_info.st_mtime * 1_000_000_000)
        #     size = stat_info.st_size
        #     new_input_inode = ProcessInputs(
        #         inode=inode_info.inode,
        #         process_id=node2.pid,
        #         device=inode_info.inode.device,
        #         host=host,
        #         path=node1.path,
        #         mtime=mtime,
        #         size=size,
        #     )
        #     session.add(new_input_inode)

        raise NotImplementedError
        # root_process = None
        # for node in dataflow_graph_module.nodes():
        #     if isinstance(node, ProcessNode):
        #         pid = node.pid
        #         process_record = session.get(Process, pid)
        #         if process_record and process_record.parent_process_id == 0:
        #             if root_process is not None:
        #                 print(f"Error: Two parent processes - {pid} and {root_process}")
        #                 session.rollback()
        #                 return
        #             else:
        #                 root_process = pid

        session.commit()


@export_app.command()
def debug_text(
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    output: Annotated[
        pathlib.Path,
        typer.Argument(),
    ] = pathlib.Path("debug-text.txt"),
    strip_env: bool = True,
) -> None:
    """Write the data from probe_log in a human-readable manner."""
    with (
        parser.parse_probe_log_ctx(probe_log) as probe_log_obj,
        output.open("w") as output_fd,
    ):
        pid_len = max(len(str(pid)) for pid in probe_log_obj.processes)
        with tqdm.tqdm(total=probe_log_obj.n_ops(), desc="Printing ops") as pbar:
            for pid, process in sorted(probe_log_obj.processes.items()):
                print(f"{pid: {pid_len}d} start of process", file=output_fd)
                max_exid = max(process.execs.keys())
                exid_len = len(str(max_exid))
                for exid, exec_epoch in sorted(process.execs.items()):
                    print(f"{pid: {pid_len}d} start of exec {exid} / {max_exid}", file=output_fd)
                    for tid, thread in sorted(exec_epoch.threads.items()):
                        print(
                            f"{pid: {pid_len}d} {exid: {exid_len}d} start of thread {tid}",
                            file=output_fd,
                        )
                        for op_no, op in enumerate(thread.ops):
                            pbar.update(1)
                            prefix = "        "
                            op_type = type(op.data).__name__
                            op_data = util.decode_nested_object(msgspec.structs.asdict(op.data))
                            op_data_json = json.dumps(
                                {
                                    key: value
                                    for key, value in op_data.items()
                                    if not strip_env or key != "env"
                                },
                                indent=2,
                            )
                            print(f"{prefix}{op_no} {op_type}", file=output_fd)
                            print(
                                textwrap.indent(op_data_json, prefix=len(prefix) * " "),
                                file=output_fd,
                            )


def _omit_none(obj: typing.Any) -> typing.Any:
    if isinstance(obj, dict):
        return {key: _omit_none(value) for key, value in sorted(obj.items()) if value is not None}
    if isinstance(obj, list):
        return [_omit_none(value) for value in obj]
    return obj


@export_app.command()
def file_info(
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    output_format: Annotated[
        FileInfoFormat,
        typer.Option("--format", help="Output format."),
    ] = FileInfoFormat.TEXT,
) -> None:
    """Pretty-print the file information stored in probe_log, if present."""
    with contextlib.redirect_stdout(sys.stderr):
        probe_log_obj = parser.parse_probe_log(probe_log)
    all_file_infos = probe_log_obj.all_file_infos
    if not any(msgspec.structs.asdict(all_file_infos).values()):
        return
    data = _omit_none(util.decode_nested_object(all_file_infos))
    match output_format:
        case FileInfoFormat.TEXT:
            rich.pretty.pprint(data, console=rich.console.Console())
        case FileInfoFormat.YAML:
            yaml.safe_dump(data, sys.stdout, sort_keys=True)


@export_app.command("requirements.txt")
def requirements_txt(
    output: Annotated[
        pathlib.Path,
        typer.Option("--output", "-o"),
    ] = pathlib.Path("requirements.txt"),
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
) -> None:
    """Infer Python requirements from the file information in probe_log."""
    with contextlib.redirect_stdout(sys.stderr):
        probe_log_obj = parser.parse_probe_log(probe_log)
    all_file_infos = probe_log_obj.all_file_infos
    venv_roots = {
        file_info.venv_path[0]
        for file_info in all_file_infos.file_infos.values()
        if file_info.venv_path is not None
    }
    venvs = [
        all_file_infos.venvs[venv_root]
        for venv_root in sorted(venv_roots)
        if venv_root in all_file_infos.venvs
    ]
    if not venv_roots:
        venvs = [all_file_infos.venvs[venv_root] for venv_root in sorted(all_file_infos.venvs)]
    requirements = sorted(
        {
            f"{package.name}=={package.version}" if package.version else package.name
            for venv in venvs
            for package in venv.packages
        },
        key=str.casefold,
    )
    text = "".join(f"{requirement}\n" for requirement in requirements)
    output.write_text(text)
    sys.stdout.write(text)


_python_exe_re = re.compile(r"python(?:\d+(?:\.\d+)*)?")
_python_lib_dir_re = re.compile(r"python\d+(?:\.\d+)*")


def _is_python_source(path: pathlib.Path, mime_type: str) -> bool:
    if path.suffix == ".py":
        return True
    mime_type = mime_type.lower()
    return mime_type in {"text/x-python", "text/x-script.python"} or (
        mime_type.startswith("text/") and "python" in mime_type
    )


def _python_script_paths(
    probe_log_obj: ptypes.ProbeLog,
    cwd: pathlib.Path,
) -> typing.Iterator[pathlib.Path]:
    for _quad, op in probe_log_obj.ops():
        if isinstance(op.data, (ops.Exec, ops.InitExecEpoch)):
            argv = op.data.argv
        elif isinstance(op.data, ops.Spawn):
            argv = op.data.exec.argv
        else:
            continue
        if len(argv) < 2:
            continue
        executable = pathlib.Path(os.fsdecode(argv[0])).name
        if not _python_exe_re.fullmatch(executable):
            continue
        script = os.fsdecode(argv[1])
        if not script or script.startswith("-"):
            continue
        script_path = pathlib.Path(script)
        if not script_path.is_absolute():
            script_path = pathlib.Path(os.path.normpath(cwd / script_path))
        yield script_path


def _is_installed_dependency(path: pathlib.Path, all_file_infos: ops.AllFileInfo) -> bool:
    file_info = all_file_infos.file_infos.get(str(path))
    if file_info is not None and file_info.venv_path is not None:
        return True
    parts = path.parts
    if "site-packages" in parts or "dist-packages" in parts:
        return True
    if "lib" in parts and any(_python_lib_dir_re.fullmatch(part) for part in parts):
        return True
    for venv in all_file_infos.venvs.values():
        if venv.site_packages and path.is_relative_to(venv.site_packages):
            return True
        for package in venv.packages:
            if any(path == pathlib.Path(owned_file) for owned_file in package.files):
                return True
    return False


@export_app.command()
def file_list(
    list_type: Annotated[
        FileListType,
        typer.Option("--type", help="Which Python source files to list."),
    ] = FileListType.INTERNAL_PYTHON,
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
) -> None:
    """Export a newline-delimited list of Python source files."""
    with contextlib.redirect_stdout(sys.stderr):
        probe_log_obj = parser.parse_probe_log(probe_log)
    cwd = pathlib.Path(os.fsdecode(probe_log_obj.process_tree_context.working_directory))
    file_infos = probe_log_obj.all_file_infos.file_infos
    python_paths = {
        pathlib.Path(path)
        for path, info in file_infos.items()
        if _is_python_source(pathlib.Path(path), info.mime_type)
    }
    python_paths.update(_python_script_paths(probe_log_obj, cwd))
    if list_type == FileListType.INTERNAL_PYTHON:
        python_paths = {
            path
            for path in python_paths
            if not _is_installed_dependency(path, probe_log_obj.all_file_infos)
        }
    for path in sorted(python_paths):
        print(path)


@app.command()
def op_counts(
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
) -> None:
    """Print the number of ops."""
    ret = collections.Counter[str]()
    with (
        parser.parse_probe_log_ctx(probe_log) as probe_log_obj,
    ):
        for _pid, process in sorted(probe_log_obj.processes.items()):
            ret["count_procs"] += 1
            for _exid, exec_epoch in sorted(process.execs.items()):
                ret["count_execs"] += 1
                for _tid, thread in sorted(exec_epoch.threads.items()):
                    ret["count_tids"] += 1
                    for _op_no, op in enumerate(thread.ops):
                        op_name = op.data.__class__.__name__
                        ret[f"op_{op_name}"] += 1


@export_app.command()
def docker_image(
    image_name: str,
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    verbose: bool = True,
) -> None:
    """
    Generate a docker image from a probe_log with --copy-files.

    This may not work with moderately complex applications, like Python, yet.

    File an issue if this is something you are interested in, and we will prioritize it.

    For example,

        probe record python -c 'import numpy; print(numpy.array([1,2,3]).mean())'
        probe docker-image python-numpy:latest
        docker run --rm python-numpy:latest

    """
    if image_name.count(":") == 0:
        image_name = f"{image_name}:latest"
    if image_name.count(":") != 1:
        console.print(f"Invalid image name {image_name}", style="red")
        raise typer.Exit(code=1)
    with parser.parse_probe_log_ctx(probe_log) as probe_log_obj:
        if probe_log_obj.process_tree_context.copy_files == ops.CopyFiles.NONE:
            console.print("No files stored in probe log", style="red")
            raise typer.Exit(code=1)
        file_closure.build_oci_image(
            probe_log_obj,
            image_name,
            console,
            push_docker=True,
            verbose=verbose,
        )


@export_app.command()
def oci_image(
    image_name: str,
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
    verbose: bool = True,
) -> None:
    """
    Generate an OCI image from a probe_log with --copy-files.

    This may not work with moderately complex applications, like Python, yet.

    File an issue if this is something you are interested in, and we will prioritize it.

    For example,

        probe record python -c 'import numpy; print(numpy.array([1,2,3]).mean())'
        probe oci-image python-numpy:latest
        podman run --rm python-numpy:latest

    """
    with parser.parse_probe_log_ctx(probe_log) as probe_log_obj:
        if probe_log_obj.process_tree_context.copy_files == ops.CopyFiles.NONE:
            console.print("No files stored in probe log", style="red")
            raise typer.Exit(code=1)
        file_closure.build_oci_image(
            probe_log_obj,
            image_name,
            console,
            push_docker=False,
            verbose=verbose,
        )


@app.command(
    context_settings={
        "ignore_unknown_options": True,
    },
)
def ssh(
    ssh_args: list[str],
    *,
    debug: bool = typer.Option(default=False, help="Run verbose & debug build of libprobe"),
) -> None:
    """Wrap SSH and record provenance of the remote command."""
    flags, destination, remote_host = ssh_argparser.parse_ssh_args(ssh_args)

    ssh_cmd = ["ssh", *flags]

    libprobe = pathlib.Path(os.environ["PROBE_LIB"]) / (
        "libprobe-dbg.so" if debug else "libprobe.so"
    )
    if not libprobe.exists():
        typer.secho(f"Libprobe not found at {libprobe}", fg=typer.colors.RED)
        raise typer.Abort

    # Create a temporary directory on the local machine
    local_temp_dir = pathlib.Path(tempfile.mkdtemp(prefix=f"probe_log_{os.getpid()}"))

    # Check if remote platform matches local platform
    remote_gcc_machine_cmd = [*ssh_cmd, "gcc", "-dumpmachine"]
    local_gcc_machine_cmd = ["gcc", "-dumpmachine"]

    remote_gcc_machine = subprocess.check_output(remote_gcc_machine_cmd)
    local_gcc_machine = subprocess.check_output(local_gcc_machine_cmd)

    if remote_gcc_machine != local_gcc_machine:
        msg = "Remote platform is different from local platform"
        raise NotImplementedError(msg)

    # Upload libprobe.so to the remote temporary directory
    remote_temp_dir_cmd = [*ssh_cmd, destination, "mktemp", "-d", "/tmp/probe_log_XXXXXX"]
    remote_temp_dir = subprocess.check_output(remote_temp_dir_cmd).decode().strip()
    remote_probe_dir = f"{remote_temp_dir}/probe_dir"

    ssh_g = subprocess.run(
        [*ssh_cmd, destination, "-G"],
        stdout=subprocess.PIPE,
        check=True,
    )
    ssh_g_op = ssh_g.stdout.decode().strip().splitlines()

    scp_cmd = ["scp"]
    for option in ssh_g_op:
        key_value = option.split(" ", 1)
        if len(key_value) == 2:
            key, value = key_value
            scp_cmd.append(f"-o {key}={value}")

    scp_args = [str(libprobe), f"{destination}:{remote_temp_dir}"]
    scp_cmd.extend(scp_args)

    subprocess.run(scp_cmd, check=True)

    # Prepare the remote command with LD_PRELOAD and PROBE_DIR
    ld_preload = f"{remote_temp_dir}/{libprobe.name}"

    env = ["env", f"LD_PRELOAD={ld_preload}", f"PROBE_DIR={remote_probe_dir}"]
    proc = subprocess.run(
        [*ssh_cmd, destination, *env, *remote_host],
        check=True,
    )

    # Download the provenance log from the remote machine

    remote_tar_file = f"{remote_temp_dir}.tar.gz"
    tar_cmd = [*ssh_cmd, destination, "tar", "-czf", remote_tar_file, "-C", remote_temp_dir, "."]
    subprocess.run(tar_cmd, check=True)

    # Download the tarball to the local machine
    local_tar_file = local_temp_dir / f"{remote_temp_dir.split('/')[-1]}.tar.gz"
    scp_download_cmd = [
        "scp",
        *scp_cmd[1:-2],
        f"{destination}:{remote_tar_file}",
        str(local_tar_file),
    ]
    typer.secho(f"PROBE log downloaded at: {scp_download_cmd[-1]}", fg=typer.colors.GREEN)
    subprocess.run(scp_download_cmd, check=True)

    # Clean up the remote temporary directory
    remote_cleanup_cmd = [*ssh_cmd, destination, f"rm -rf {remote_temp_dir}"]
    subprocess.run(remote_cleanup_cmd, check=True)

    # Clean up the local temporary directory
    shutil.rmtree(local_temp_dir)

    raise typer.Exit(proc.returncode)


@export_app.command()
def process_tree(
    output: Annotated[pathlib.Path, typer.Option()] = pathlib.Path("probe_log-process-tree.dot"),
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
) -> None:
    """
    Write a process tree from probe_log.

    Digraph shows the clone ops of the parent process and the children.
    """
    raise NotImplementedError
    # probe_log = parser.parse_probe_log(probe_log)
    # hbg = hb_graph_module.probe_log_to_hb_graph(probe_log)
    # pt = process_tree_module.hb_graph_to_process_tree(probe_log, hbg)
    # graph_utils.serialize_graph_proc_tree(
    #     pt,
    #     output,
    #     # same_rank_groups=same_rank_groups,
    # )


@export_app.command()
def ops_jsonl(
    probe_log: Annotated[
        pathlib.Path,
        probe_log_help,
    ] = pathlib.Path("probe_log"),
) -> None:
    """
    Export each op to a JSON line.

    The format is subject to change as PROBE evolves. Use with caution!
    """
    stdout_console = rich.console.Console()
    probe_log_obj = parser.parse_probe_log(probe_log)
    for pid, process in probe_log_obj.processes.items():
        for exec_epoch_no, exec_epoch in process.execs.items():
            for tid, thread in exec_epoch.threads.items():
                for op_no, op in enumerate(thread.ops):
                    stdout_console.print_json(
                        json.dumps(
                            {
                                "pid": pid,
                                "tid": tid,
                                "exec_epoch_no": exec_epoch_no,
                                "op_no": op_no,
                                "op": util.decode_nested_object(
                                    dataclasses.asdict(op),
                                ),
                                "op_data_type": type(op.data).__name__,
                            },
                        ),
                    )


# Example: scp Desktop/sample_example.txt root@136.183.142.28:/home/remote_dir
@app.command(
    context_settings={
        "ignore_unknown_options": True,
    },
)
def scp(cmd: list[str]) -> None:
    scp_module.scp_with_provenance(cmd)


if __name__ == "__main__":
    app()
