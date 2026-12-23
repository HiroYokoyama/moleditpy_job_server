"""Load immutable upstream wrapper code without JobService or Qt."""

import importlib.util
import re
import shlex
import sys
from pathlib import Path, PurePosixPath

UPSTREAM_REVISION = "a66d8d593f6b9ff202f01cd6029ea4cd6a8246fb"


def execution_core():
    name = "job_server._execution"
    if name not in sys.modules:
        source = Path(__file__).parent / "_execution"
        if not source.exists():
            source = (
                Path(__file__).resolve().parents[1] / "upstream" / "job_manager" / "job_manager"
            )
        if not (source / "__init__.py").exists():
            raise RuntimeError("Initialize upstream submodule or install the built distribution")
        spec = importlib.util.spec_from_file_location(
            name, source / "__init__.py", submodule_search_locations=[str(source)]
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    from ._execution.models import SubmitPreset
    from ._execution.schedulers import SHELL, WINDOWS

    return SubmitPreset, SHELL, WINDOWS


_TAG = re.compile(r"\{(\w+)\}|\[(\w+)\]")
#: Characters that may follow a placeholder and still belong to its word, so
#: ``{stem}.out`` is quoted as one ``'my mol.out'``. PowerShell reads a quoted
#: string followed by ``.out`` as a member access: ``'input'.out`` is $null,
#: and redirecting to it discards the output. A comma is PowerShell's array
#: operator and a backslash is the POSIX escape, so each stays outside there.
_POSIX_WORD = re.compile(r"[\w@%+=:,./-]*", re.ASCII)
_WINDOWS_WORD = re.compile(r"[\w%+=:./\\-]*", re.ASCII)
#: A word PowerShell passes on as it is, the counterpart of what shlex.quote
#: leaves bare. It starts with a letter, digit or underscore so it is never a
#: parameter, splat, dot-source or call.
_WINDOWS_BARE = re.compile(r"\w[\w%+=:./\\-]*", re.ASCII)


#: PowerShell reads the typographic single quotes U+2018-U+201B as ' too.
_WINDOWS_SINGLE_QUOTE = re.compile("['\u2018-\u201b]")


def _quote_windows(word):
    if _WINDOWS_BARE.fullmatch(word):
        return word
    return "'" + _WINDOWS_SINGLE_QUOTE.sub(lambda match: match.group(0) * 2, word) + "'"


def render_command(template, values, windows=False):
    quote = _quote_windows if windows else shlex.quote
    word_chars = _WINDOWS_WORD if windows else _POSIX_WORD

    def tag(match):
        return match.group(1) or match.group(2)

    # ``${1}`` is a shell parameter, never file 1, and ``[1]`` is a glob or an
    # index: numbered file tags are only ever written ``{N}``.
    known = [
        match
        for match in _TAG.finditer(template)
        if tag(match) in values
        and not (
            tag(match).isdigit()
            and (match.group(2) or (match.start() and template[match.start() - 1] == "$"))
        )
    ]
    markers = {match.start() for match in known}
    quoting, escaped = None, False
    for index, character in enumerate(template):
        if index in markers and (quoting or escaped):
            raise ValueError("Write placeholders without surrounding shell quotes or escapes")
        if escaped:
            escaped = False
        elif character == ("`" if windows else "\\") and quoting != "'":
            escaped = True
        elif character in {"'", '"'}:
            if quoting == character:
                quoting = None
            elif quoting is None:
                quoting = character
    # Each placeholder, with the literal characters and placeholders joined to
    # it, becomes one quoted word.
    rendered, position, index = [], 0, 0
    while index < len(known):
        rendered.append(template[position : known[index].start()])
        value, end = values[tag(known[index])], known[index].end()
        index += 1
        if isinstance(value, (list, tuple)):
            # {all}: one quoted word per file, so it cannot be glued to text.
            follows = word_chars.match(template, end).group(0)
            start = known[index - 1].start()
            precedes = (
                start and not template[start - 1].isspace() and template[start - 1] not in ";|&()<>"
            )
            if follows or precedes or (index < len(known) and known[index].start() == end):
                raise ValueError("Write {all} as a word of its own, with a space either side")
            rendered.append(" ".join(quote(str(item)) for item in value))
            position = end
            continue
        word = str(value)
        while True:
            literal = word_chars.match(template, end).group(0)
            end += len(literal)
            word += literal
            if index < len(known) and known[index].start() == end:
                word += str(values[tag(known[index])])
                end = known[index].end()
                index += 1
            else:
                break
        rendered.append(quote(word))
        position = end
    rendered.append(template[position:])
    return "".join(rendered)


def check_log_name(spec):
    """Refuse an input whose program would write its output over the job's own log."""
    names = [PurePosixPath(entry["path"]).name for entry in spec["files"]]
    # Gaussian names its output after the input: job.gjf gives job.log.
    clash = next((name for name in names if name.casefold() in {"job.gjf", "job.com"}), None)
    if clash is None and names and PurePosixPath(names[0]).stem.casefold() == "job":
        clash = names[0] if "{stem}.log" in spec["command"] else None
    if clash:
        raise ValueError(
            f"Rename the input {clash}: its output would be job.log, which is the server's "
            "own log of the job, so the result could not be downloaded."
        )


def _memory_text(megabytes):
    """8192 -> 8GB: a value with its unit, as Job Manager's {memory} gives it."""
    if not megabytes:
        return ""
    return f"{megabytes}MB" if megabytes % 1024 else f"{megabytes // 1024}GB"


def _walltime_text(seconds):
    """86400 -> 24:00:00."""
    if not seconds:
        return ""
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def build_wrapper(spec, workdir, windows=False, setup_commands=()):
    preset_type, shell, powershell = execution_core()
    files = spec["files"]
    input_name = files[0]["path"] if files else ""
    from ._execution.schedulers.base import (
        numbered_file_tags,
        placeholder_values,
        references_input,
        retired_tags_message,
    )

    retired = retired_tags_message(spec["command"])
    if retired:
        raise ValueError(retired)
    if not input_name and references_input(spec["command"]):
        raise ValueError("Input placeholders require an input file")
    resources = spec["resources"]
    preset = preset_type(
        command_template="",
        cpus_per_task=resources["cpus_per_task"],
        memory=_memory_text(resources["memory_mb"]),
        walltime=_walltime_text(resources["walltime_seconds"]),
    )
    values = placeholder_values(input_name, preset, spec["name"], str(workdir))
    # {1}, {2}, ... are the uploaded files in manifest order, as the paths they
    # have in the job folder (upstream flattens them to base names), and {all}
    # is every file, each its own argument.
    paths = [entry["path"] for entry in files]
    values = {key: value for key, value in values.items() if not key.isdigit()}
    values.update({str(number): path for number, path in enumerate(paths, 1)})
    values["all"] = paths
    missing = [number for number in numbered_file_tags(spec["command"]) if number > len(paths)]
    if missing or 0 in numbered_file_tags(spec["command"]):
        wanted = ", ".join("{%d}" % number for number in (missing or [0]))
        raise ValueError(
            f"The command uses {wanted}, but the job has {len(paths)} input file"
            + ("" if len(paths) == 1 else "s")
            + ". Files are numbered from {1} in the order they are listed."
        )
    # The administrator's setup lines are not a template, so they keep any literal braces.
    from .gpus import environment_line

    # Before the administrator's setup, which may itself read or narrow it.
    pinned = environment_line(resources.get("gpu_devices"), windows)
    rendered = "\n".join(
        [
            *([pinned] if pinned else []),
            *setup_commands,
            render_command(spec["command"], values, windows),
        ]
    )
    # Upstream substitution is bypassed after quoting, including literal braces in filenames.
    marker = "__MOLEDITPY_SERVER_PAYLOAD__"
    preset.command_template = marker
    wrapper = (powershell if windows else shell).build_script(
        spec["name"], preset, "", "job.log", remote_dir=str(workdir)
    )
    replacement = rendered
    if windows:
        # The upstream inline payload loses `exit N` in finally and non-terminating
        # cmdlet errors can report success. A separate payload preserves both.
        replacement = (
            "& powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File './payload.ps1'"
        )
    # Replace the standalone payload line only. The command may be '$null' or
    # '0', which also occurs in the supervisor, and the marker can be a job name.
    wrapper, substitutions = re.subn(
        rf"(?m)^([ \t]*){re.escape(marker)}([ \t]*\r?)$",
        lambda match: match.group(1) + replacement + match.group(2),
        wrapper,
    )
    if substitutions != 1:
        raise RuntimeError("Upstream wrapper payload boundary changed")
    if windows:
        # Windows PowerShell 5.1 turns what a program writes to a redirected stderr
        # into error records, and 'Stop' would end the job at the first one. So the
        # preference is 'Continue', and any other error still ends the job: cmdlets
        # are told to stop, and the catch takes the rest (an unknown command).
        head, body = "$ErrorActionPreference = 'Stop'\n", rendered
        # Commands that set the preference themselves keep the behaviour they were written for.
        if "$erroractionpreference" not in rendered.lower():
            head = (
                "$ErrorActionPreference = 'Continue'\n"
                "$PSDefaultParameterValues['*:ErrorAction'] = 'Stop'\n"
            )
            body = "try {\n" + rendered + "\n} catch {\n$_ | Out-String | Write-Host\nexit 1\n}"
        return (
            wrapper,
            head
            + "$PSDefaultParameterValues['Out-File:Encoding'] = 'ascii'\n"
            + body
            + "\nif ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }\n",
        )
    return wrapper, None
