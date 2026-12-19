from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator

from .files import validate_path


#: Longest job note accepted, in characters.
NOTE_MAX = 2000


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Resources(Model):
    # Zero reserves nothing: a script that only waits for something else takes no
    # share of the budget, though it still counts towards its owner's active jobs.
    cpus_per_task: StrictInt = Field(default=1, ge=0)
    memory_mb: StrictInt = Field(default=512, ge=0)
    walltime_seconds: StrictInt = Field(default=0, ge=0, le=30 * 86400)
    #: NVIDIA GPUs, reserved by count; the scheduler picks which ones.
    gpus: StrictInt = Field(default=0, ge=0, le=64)


class FileSpec(Model):
    path: StrictStr
    size: StrictInt = Field(ge=0)
    sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("path")
    @classmethod
    def path_safe(cls, value):
        return validate_path(value)


class JobSpec(Model):
    name: StrictStr = Field(default="job", min_length=1, max_length=128)
    executor: Literal["auto", "linux", "windows", "wsl"] = "auto"
    command: StrictStr = Field(min_length=1, max_length=65536)
    shell: Literal["native"] = "native"
    resources: Resources = Field(default_factory=Resources)
    files: list[FileSpec] = Field(default_factory=list, max_length=10000)
    fetch_globs: list[StrictStr] = Field(default_factory=lambda: ["*"], max_length=100)
    after_job: StrictStr | None = None
    chain_any: StrictBool = False
    auto_download: StrictBool = True
    #: Free text, for whatever the submitter wants to record. Shown with the job
    #: and in the shared queue; never executed or interpreted.
    note: StrictStr = Field(default="", max_length=NOTE_MAX)

    @field_validator("files")
    @classmethod
    def distinct_paths(cls, files):
        paths = sorted(file.path.casefold() for file in files)
        known = set()
        for path in paths:
            parts = path.split("/")
            if path in known or any(
                "/".join(parts[:index]) in known for index in range(1, len(parts))
            ):
                raise ValueError("Manifest has duplicate or overlapping paths")
            known.add(path)
        return files

    @field_validator("command", "name", "note")
    @classmethod
    def no_nul(cls, text):
        if "\0" in text:
            raise ValueError("NUL is forbidden")
        return text

    @field_validator("command")
    @classmethod
    def command_required(cls, text):
        if not text.strip():
            raise ValueError("A nonblank command is required")
        return text


class Login(Model):
    username: StrictStr = Field(max_length=64)
    password: StrictStr = Field(max_length=1024)


class Enrollment(Model):
    device_id: StrictStr = Field(max_length=64)
    public_key: StrictStr = Field(max_length=128)


class Challenge(Model):
    device_id: StrictStr = Field(max_length=64)


class Token(Challenge):
    nonce: StrictStr = Field(max_length=128)
    signature: StrictStr = Field(max_length=128)


class UserCreate(Login):
    role: Literal["user", "admin"] = "user"


class PasswordChange(Model):
    current_password: StrictStr = Field(max_length=1024)
    new_password: StrictStr = Field(min_length=4, max_length=1024)
    revoke_devices: StrictBool = False


class PasswordReset(Model):
    new_password: StrictStr = Field(min_length=4, max_length=1024)
    revoke_devices: StrictBool = False


class RoleChange(Model):
    role: Literal["user", "admin"]


class Pause(Model):
    paused: StrictBool = True


class Priority(Model):
    priority: StrictInt = Field(ge=-1000, le=1000)


class ForceRun(Model):
    force_run: StrictBool


class Hold(Model):
    held: StrictBool


class NoteChange(Model):
    note: StrictStr = Field(max_length=NOTE_MAX)

    @field_validator("note")
    @classmethod
    def no_nul(cls, text):
        if "\0" in text:
            raise ValueError("NUL is forbidden")
        return text


class OwnerChange(Model):
    user_id: StrictStr = Field(min_length=1, max_length=64)


class JobResources(Model):
    cpus_per_task: StrictInt = Field(ge=0)
    memory_mb: StrictInt = Field(ge=0)
    #: Absent leaves the GPU count alone, so a client that predates GPUs
    #: does not clear one by editing cores or memory.
    gpus: StrictInt | None = Field(default=None, ge=0, le=64)


class DependencyChange(Model):
    after_job: StrictStr | None = Field(default=None, max_length=64)
    chain_any: StrictBool = False
