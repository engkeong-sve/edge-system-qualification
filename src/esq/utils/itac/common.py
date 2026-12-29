# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""
Shared pieces of ``esq install itac`` and ``esq uninstall itac``.

The ITAC Debian package (``intel-rtai-configurator``) is obtained separately by the user. ESQ only refers to the
names that the package publishes: its package name, the ``/usr/bin/intel_rtai_configurator`` command, the
``itac-install-testbench`` provisioner, the ``intel_rtai_configurator.service`` unit and the boot config that the
package seeds into ``/etc/intel_rtai_configurator/boot_configs``.

The install record (``install-record.json``) lives in the per-user ESQ state directory: ``$ESQ_STATE_DIR/itac`` when
that variable is set, otherwise ``$XDG_STATE_HOME/esq/itac`` (by default ``~/.local/state/esq/itac``). It lists
exactly what ESQ installed and changed, so that ``esq uninstall itac`` removes only that. The logs
``install.log`` and ``uninstall.log`` are kept in the same directory.
"""

import hashlib
import hmac
import json
import os
import platform
import re
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

# ---------------------------------------------------------------------------------------------------------------
# Names published by the ITAC Debian package
# ---------------------------------------------------------------------------------------------------------------
ITAC_PACKAGE = "intel-rtai-configurator"
ITAC_ARCH = "amd64"
ITAC_CLI = "/usr/bin/intel_rtai_configurator"
ITAC_SERVICE = "intel_rtai_configurator.service"
ITAC_TESTBENCH_INSTALLER = "/usr/bin/itac-install-testbench"
ITAC_RUNTIME_DIR = "/opt/intel_rtai_configurator"
# Created by itac-install-testbench. The package does not own it, so purging the package keeps it.
ITAC_TESTBENCH_PARENT = ITAC_RUNTIME_DIR + "/rtc-testbench-src"
ITAC_TESTBENCH_DIR = ITAC_TESTBENCH_PARENT + "/RTC-Testbench"
# Boot config for one DUT with two NICs, seeded by the package on installation.
ITAC_BOOT_CONFIG = "/etc/intel_rtai_configurator/boot_configs/1ms_ai_single_dut.yaml"
# Exit code of 'boot apply' and 'boot rollback' when the change takes effect only after a reboot.
ITAC_EXIT_REBOOT_REQUIRED = 4

# ---------------------------------------------------------------------------------------------------------------
# Host
# ---------------------------------------------------------------------------------------------------------------
SUPPORTED_OS_ID = "ubuntu"
SUPPORTED_OS_VERSION = "26.04"
SUPPORTED_ARCH = "x86_64"
# Ubuntu's real-time kernel metapackage, from the Ubuntu archive (no Ubuntu Pro subscription).
RT_KERNEL_PACKAGE = "ubuntu-realtime"
# Present and "1" only while a PREEMPT_RT kernel runs.
RT_KERNEL_SYSFS = "/sys/kernel/realtime"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ACTION_REQUIRED = 2

STATE_INSTALLING = "installing"
STATE_FAILED = "failed"
STATE_AWAITING_REBOOT = "awaiting-reboot"
STATE_INSTALLED = "installed"
STATE_UNINSTALL_KERNEL = "uninstall-awaiting-kernel"
_STATES = (STATE_INSTALLING, STATE_FAILED, STATE_AWAITING_REBOOT, STATE_INSTALLED, STATE_UNINSTALL_KERNEL)
RECORD_SCHEMA = 1
RECORD_FILE = "install-record.json"

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# A file name in the ITAC boot backup folder, as 'boot apply --json' reports it.
BACKUP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# The package file name carries the Ubuntu release it was built for, for example ``..._amd64_ubuntu26.04.deb``.
DEB_UBUNTU_RE = re.compile(r"_ubuntu(?P<version>\d{2}\.\d{2})\.deb$")
HASH_CHUNK_BYTES = 1024 * 1024
LOG_TAIL_LINES = 15
MAX_NOTES = 12

TIMEOUT_SHORT = 60
TIMEOUT_APT = 3600
TIMEOUT_TESTBENCH = 1800
TIMEOUT_BOOT = 600


class ItacError(Exception):
    """An error that stops ``esq install itac`` or ``esq uninstall itac`` with a message for the user."""


# ---------------------------------------------------------------------------------------------------------------
# Command execution
# ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class CommandResult:
    """Exit code and output of one command."""

    code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def output(self) -> str:
        """Standard output followed by standard error."""
        return self.stdout + self.stderr


class Runner(Protocol):
    """Runs one command given as an argument list. Replaced by a fake in tests."""

    def run(self, argv: Sequence[str], timeout: float, interactive: bool = False) -> CommandResult:
        """Run ``argv`` and return its result.

        :param argv: Command and arguments; never passed through a shell.
        :param timeout: Seconds before the command is stopped.
        :param interactive: Leave standard input and output on the terminal (used for the sudo password prompt).
        :return: The exit code and the captured output (empty when ``interactive``).
        """


class _DropSudoWarning:
    """Logging filter: the user consented to every sudo command after the preview, so the generic warning of the
    process helper about the word ``sudo`` is not repeated for each step."""

    def filter(self, record: Any) -> bool:
        return "Potentially dangerous command detected: sudo" not in str(record.getMessage())


class ProcessRunner:
    """:class:`Runner` backed by :func:`sysagent.utils.core.process.run_command` (argument lists, no shell).

    :param stream: Show the output of each command while it runs (``--verbose``).
    """

    def __init__(self, stream: bool = False) -> None:
        self.stream = stream
        self._filtered = False

    def run(self, argv: Sequence[str], timeout: float, interactive: bool = False) -> CommandResult:
        from sysagent.utils.core.process import run_command

        if not self._filtered:
            import logging

            logging.getLogger("sysagent.utils.core.process").addFilter(_DropSudoWarning())
            self._filtered = True
        result = run_command(
            list(argv),
            timeout=timeout,
            capture_output=not interactive,
            stream_output=self.stream and not interactive,
        )
        return CommandResult(result.returncode, result.stdout or "", result.stderr or "")


# ---------------------------------------------------------------------------------------------------------------
# Host information
# ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class HostInfo:
    """Operating system and architecture of this machine."""

    os_id: str
    os_version: str
    arch: str
    pretty_name: str = ""

    @property
    def label(self) -> str:
        """A readable name of the operating system."""
        return self.pretty_name or f"{self.os_id} {self.os_version}".strip()


def detect_host() -> HostInfo:
    """Read the operating system identity of this machine from ``/etc/os-release``.

    :return: The host identity; empty fields when ``/etc/os-release`` cannot be read.
    """
    values: dict[str, str] = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as handle:
            for line in handle:
                key, sep, value = line.strip().partition("=")
                if sep:
                    values[key] = value.strip().strip('"')
    except OSError:
        pass
    return HostInfo(
        os_id=values.get("ID", platform.system().lower()),
        os_version=values.get("VERSION_ID", ""),
        arch=platform.machine(),
        pretty_name=values.get("PRETTY_NAME", ""),
    )


def host_problems(host: HostInfo) -> list[str]:
    """Reasons why ITAC cannot be installed on ``host``.

    :param host: The host identity.
    :return: Problem texts; empty when the host is supported.
    """
    problems: list[str] = []
    if host.os_id != SUPPORTED_OS_ID or host.os_version != SUPPORTED_OS_VERSION:
        problems.append(f"Unsupported operating system '{host.label}'; supported: Ubuntu {SUPPORTED_OS_VERSION}.")
    if host.arch != SUPPORTED_ARCH:
        problems.append(f"Unsupported architecture '{host.arch}'; supported: {SUPPORTED_ARCH}.")
    return problems


def _read_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _rt_kernel_running() -> bool:
    try:
        if Path(RT_KERNEL_SYSFS).read_text(encoding="ascii").strip() == "1":
            return True
    except OSError:
        pass
    try:
        return "PREEMPT_RT" in Path("/proc/version").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _is_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


def _ask(question: str) -> str:
    return input(question)


# ---------------------------------------------------------------------------------------------------------------
# Package checksum
# ---------------------------------------------------------------------------------------------------------------
def normalize_sha256(value: str) -> str:
    """Return a lower-case SHA-256 hex digest.

    :param value: The checksum text supplied by the user.
    :return: The normalized digest.
    :raises ItacError: If the text is not a SHA-256 digest.
    """
    candidate = (value or "").strip().lower()
    if not SHA256_RE.match(candidate):
        raise ItacError("--sha256 must be the 64-character hexadecimal SHA-256 of the package.")
    return candidate


def hash_file(path: Path) -> str:
    """SHA-256 of a file.

    :param path: The file.
    :return: The hex digest.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_regular_file(path: Path) -> None:
    try:
        mode = os.stat(path).st_mode
    except OSError as exc:
        raise ItacError(f"The package file cannot be read: {exc}") from exc
    if not stat.S_ISREG(mode):
        raise ItacError(f"The package must be a regular file: {path}")


def stage_verified_copy(package: Path, expected_sha256: str, staging_dir: Path) -> Path:
    """Copy the package into a private directory and check the SHA-256 of the bytes that were copied.

    Every later step uses only the copy, so the original cannot be replaced between the check and its use.

    :param package: The package file supplied by the user.
    :param expected_sha256: The trusted SHA-256, from the package provider.
    :param staging_dir: A directory that only the current user can write.
    :return: The path of the verified copy.
    :raises ItacError: If the file cannot be read or its checksum differs.
    """
    _require_regular_file(package)
    staged = staging_dir / "package.deb"
    digest = hashlib.sha256()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(staged, flags, 0o600)
    try:
        with open(package, "rb") as source, os.fdopen(fd, "wb") as target:
            for chunk in iter(lambda: source.read(HASH_CHUNK_BYTES), b""):
                digest.update(chunk)
                target.write(chunk)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    actual = digest.hexdigest()
    if not hmac.compare_digest(actual, expected_sha256):
        staged.unlink(missing_ok=True)
        raise ItacError(
            "Checksum mismatch: the package does not match the SHA-256 you supplied. "
            f"Expected {expected_sha256}, computed {actual}. Nothing was installed."
        )
    return staged


def verify_staged(staged: Path, expected_sha256: str) -> None:
    """Check the staged copy again, right before it is installed with administrator rights.

    :param staged: The staged package.
    :param expected_sha256: The trusted SHA-256.
    :raises ItacError: If the copy changed.
    """
    if not hmac.compare_digest(hash_file(staged), expected_sha256):
        raise ItacError(f"The staged package {staged} changed after it was verified. Nothing more was installed.")


# ---------------------------------------------------------------------------------------------------------------
# Install record
# ---------------------------------------------------------------------------------------------------------------
def state_dir() -> Path:
    """The per-user state directory of the ITAC integration (not created).

    :return: ``$ESQ_STATE_DIR/itac``, else ``$XDG_STATE_HOME/esq/itac``, else ``~/.local/state/esq/itac``.
    """
    base = os.environ.get("ESQ_STATE_DIR")
    if base:
        return Path(base).expanduser() / "itac"
    xdg = os.environ.get("XDG_STATE_HOME")
    root = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return root / "esq" / "itac"


@dataclass
class BootChange:
    """The ``boot apply`` that ESQ ran, as ITAC reported it (``--json``).

    :param config_id: Boot config id.
    :param previous: ``GRUB_CMDLINE_LINUX`` before the apply.
    :param target: ``GRUB_CMDLINE_LINUX`` after the apply.
    :param backup: Name of the backup file ITAC wrote; empty when ITAC did not change the file.
    """

    config_id: str = ""
    previous: str = ""
    target: str = ""
    backup: str = ""


@dataclass
class InstallRecord:
    """What ``esq install itac`` installed and changed. ``esq uninstall itac`` removes exactly this.

    :param state: Progress, one of the ``STATE_*`` values.
    :param package_sha256: SHA-256 of the installed package.
    :param package_version: Debian version of the installed package.
    :param boot_id: Boot id when a reboot is pending, so a later run can tell whether the machine rebooted.
    :param itac_installed: ESQ installed the ITAC package (it was not installed before).
    :param itac_packages: Packages that the package installation added, the ITAC package included.
    :param kernel_packages: Packages that the real-time kernel installation added.
    :param testbench_dir: The RTC-Testbench source directory that ``itac-install-testbench`` created for ESQ.
    :param testbench_parent_created: The parent directory of ``testbench_dir`` did not exist before.
    :param boot: The boot parameter change; ``None`` when ``boot apply`` changed nothing.
    :param boot_rolled_back: The uninstall already rolled back the boot parameters.
    """

    state: str
    package_sha256: str
    package_version: str = ""
    boot_id: str = ""
    itac_installed: bool = False
    itac_packages: list[str] = field(default_factory=list)
    kernel_packages: list[str] = field(default_factory=list)
    testbench_dir: str = ""
    testbench_parent_created: bool = False
    boot: BootChange | None = None
    boot_rolled_back: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON form of the record."""
        data: dict[str, Any] = {
            "schema": RECORD_SCHEMA,
            "state": self.state,
            "package": ITAC_PACKAGE,
            "package_sha256": self.package_sha256,
            "package_version": self.package_version,
            "boot_id": self.boot_id,
            "itac_installed": self.itac_installed,
            "itac_packages": sorted(set(self.itac_packages)),
            "kernel_packages": sorted(set(self.kernel_packages)),
            "testbench_dir": self.testbench_dir,
            "testbench_parent_created": self.testbench_parent_created,
            "boot": None if self.boot is None else self.boot.__dict__.copy(),
            "boot_rolled_back": self.boot_rolled_back,
        }
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "InstallRecord":
        """Validate and read a record.

        :param data: Parsed JSON.
        :return: The record.
        :raises ItacError: If the record is not one that this ESQ version wrote.
        """

        def names(key: str) -> list[str]:
            value = data.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
                raise ItacError(f"The ITAC install record has an invalid '{key}'.")
            return list(value)

        if data.get("schema") != RECORD_SCHEMA or data.get("state") not in _STATES:
            raise ItacError("The ITAC install record is not recognized.")
        sha = data.get("package_sha256")
        if not isinstance(sha, str) or not SHA256_RE.match(sha):
            raise ItacError("The ITAC install record has an invalid package checksum.")
        boot = data.get("boot")
        change = None
        if boot is not None:
            if not isinstance(boot, dict) or not all(isinstance(boot.get(k, ""), str) for k in BootChange().__dict__):
                raise ItacError("The ITAC install record has an invalid 'boot' entry.")
            change = BootChange(**{k: boot.get(k, "") for k in BootChange().__dict__})
            if change.backup and not BACKUP_NAME_RE.match(change.backup):
                raise ItacError("The ITAC install record has an invalid boot backup name.")
        testbench = data.get("testbench_dir", "")
        if testbench not in ("", ITAC_TESTBENCH_DIR):
            raise ItacError("The ITAC install record has an unexpected 'testbench_dir'.")
        return cls(
            state=data["state"],
            package_sha256=sha,
            package_version=str(data.get("package_version", "")),
            boot_id=str(data.get("boot_id", "")),
            itac_installed=bool(data.get("itac_installed", False)),
            itac_packages=names("itac_packages"),
            kernel_packages=names("kernel_packages"),
            testbench_dir=testbench,
            testbench_parent_created=bool(data.get("testbench_parent_created", False)),
            boot=change,
            boot_rolled_back=bool(data.get("boot_rolled_back", False)),
        )


def read_record(directory: Path) -> InstallRecord | None:
    """Read the install record.

    :param directory: The state directory.
    :return: The record, or ``None`` when there is none.
    :raises ItacError: If the record exists but cannot be used.
    """
    path = directory / RECORD_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ItacError(f"{path} cannot be read: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ItacError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ItacError(f"{path} must contain a JSON object.")
    return InstallRecord.from_dict(data)


def write_record(directory: Path, record: InstallRecord) -> None:
    """Write the install record atomically, readable only by the owner.

    :param directory: The state directory.
    :param record: The record.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / RECORD_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=RECORD_FILE + ".", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record.to_dict(), handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------------------------------------------
def format_duration(seconds: float) -> str:
    """``12s`` or ``3m05s``."""
    total = int(seconds + 0.5)
    if total < 60:
        return f"{total}s"
    minutes, rest = divmod(total, 60)
    return f"{minutes}m{rest:02d}s"


class Phase:
    """Handle of a running step: notes are printed under its result line."""

    def __init__(self) -> None:
        self.result = "ok"
        self.notes: list[str] = []

    def note(self, text: str) -> None:
        """Add a line that is printed when the step ends."""
        self.notes.append(text)


class Progress:
    """Numbered steps: ``[2/5] Installing ITAC ...`` when a step starts, and its result when it ends.

    :param out: Line printer.
    :param total: Number of steps.
    :param clock: Monotonic clock, replaced in tests.
    """

    def __init__(self, out: Callable[[str], None], total: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._out = out
        self._total = total
        self._clock = clock
        self._index = 0

    @contextmanager
    def phase(self, title: str) -> Iterator[Phase]:
        """Run one numbered step.

        :param title: What the step does.
        """
        self._index += 1
        label = f"[{self._index}/{max(self._total, self._index)}] {title}"
        self._out(f"{label} ...")
        handle = Phase()
        start = self._clock()
        try:
            yield handle
        except Exception:
            self._out(f"{label}: FAILED")
            raise
        elapsed = self._clock() - start
        self._out(f"{label}: {handle.result} ({format_duration(elapsed)})")
        for note in handle.notes[:MAX_NOTES]:
            self._out(f"      {note}")
        if len(handle.notes) > MAX_NOTES:
            self._out(f"      ... and {len(handle.notes) - MAX_NOTES} more (see the log)")


# ---------------------------------------------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------------------------------------------
@dataclass
class Environment:
    """Everything the commands read from or change on the machine. Every member is replaced in tests."""

    runner: Runner = field(default_factory=ProcessRunner)
    host: HostInfo = field(default_factory=detect_host)
    is_root: bool = field(default_factory=_is_root)
    interactive: bool = field(default_factory=lambda: sys.stdin.isatty() and sys.stdout.isatty())
    prompt: Callable[[str], str] = _ask
    out: Callable[[str], None] = print
    boot_id: Callable[[], str] = _read_boot_id
    rt_kernel_running: Callable[[], bool] = _rt_kernel_running
    kernel_release: Callable[[], str] = platform.release
    exists: Callable[[str], bool] = os.path.lexists
    directory: Path = field(default_factory=state_dir)
    clock: Callable[[], float] = time.monotonic

    def privileged(self, argv: Sequence[str]) -> list[str]:
        """``argv`` run as root: directly when ESQ runs as root, otherwise through sudo.

        :param argv: Command and arguments.
        :return: The command to run.
        """
        if self.is_root:
            return list(argv)
        return ["sudo"] + ([] if self.interactive else ["-n"]) + ["--", *argv]

    def consent(self, assume_yes: bool, question: str) -> bool:
        """Ask the one question of the command.

        :param assume_yes: ``--yes`` was given.
        :param question: The question.
        :return: True when the user agreed.
        :raises ItacError: When there is no terminal to ask and ``--yes`` was not given.
        """
        if assume_yes:
            return True
        if not self.interactive:
            raise ItacError(
                "Consent is required. Run the command in a terminal, or pass --yes after reading the preview."
            )
        return self.prompt(question).strip().lower() in ("y", "yes")

    def prime_sudo(self) -> None:
        """Ask for the sudo password once, before the first step.

        :raises ItacError: If sudo cannot authenticate.
        """
        if self.is_root:
            return
        if not self.interactive:
            result = self.runner.run(["sudo", "-n", "true"], TIMEOUT_SHORT)
            if result.code != 0:
                raise ItacError(
                    "Administrator rights are needed and sudo cannot run without a password here. Run the command in "
                    "a terminal, or run 'sudo -v' first."
                )
            return
        self.out("Administrator rights are needed. sudo may ask for your password.")
        result = self.runner.run(["sudo", "-v"], 300, interactive=True)
        if result.code != 0:
            raise ItacError("sudo could not authenticate.")


# ---------------------------------------------------------------------------------------------------------------
# Command helpers
# ---------------------------------------------------------------------------------------------------------------
def append_log(log_path: Path, text: str) -> None:
    """Append text to a log file that only the owner can read.

    :param log_path: The log file.
    :param text: The text.
    """
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8", errors="replace") as log:
        log.write(text if text.endswith("\n") or not text else text + "\n")


def run_logged(env: Environment, argv: Sequence[str], log_path: Path, timeout: float) -> CommandResult:
    """Run a command and copy the command line and its output to the log.

    :param env: The environment.
    :param argv: The command, already wrapped with :meth:`Environment.privileged` when needed.
    :param log_path: The log file.
    :param timeout: Seconds before the command is stopped.
    :return: The result.
    """
    append_log(log_path, f"\n$ {' '.join(argv)}")
    result = env.runner.run(argv, timeout)
    append_log(log_path, result.output)
    append_log(log_path, f"[exit {result.code}]")
    return result


def tail(text: str, lines: int = LOG_TAIL_LINES) -> str:
    """The last non-empty lines of a command output, indented.

    :param text: The output.
    :param lines: How many lines.
    :return: The indented lines.
    """
    kept = [line for line in text.splitlines() if line.strip()][-lines:]
    return "\n".join("    " + line for line in kept)


def run_step(
    env: Environment, argv: Sequence[str], log_path: Path, timeout: float, *, privileged: bool, ok: Sequence[int] = (0,)
) -> CommandResult:
    """Run one command of a step and stop the command with an explanation when it fails.

    :param env: The environment.
    :param argv: The command.
    :param log_path: The log file.
    :param timeout: Seconds before the command is stopped.
    :param privileged: Run it as root.
    :param ok: Exit codes that mean success.
    :return: The result.
    :raises ItacError: If the exit code is not in ``ok``.
    """
    command = env.privileged(argv) if privileged else list(argv)
    result = run_logged(env, command, log_path, timeout)
    if result.code not in ok:
        detail = tail(result.output)
        raise ItacError(
            f"'{' '.join(argv)}' failed with exit code {result.code}. See {log_path}."
            + (f"\nLast lines of the output:\n{detail}" if detail else "")
        )
    return result


def apt_get(*args: str) -> list[str]:
    """An ``apt-get`` command that never asks questions."""
    return ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", *args]


def installed_packages(env: Environment) -> set[str] | None:
    """Names of the installed packages.

    :param env: The environment.
    :return: The names, or ``None`` when dpkg cannot be queried.
    """
    result = env.runner.run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}\\t${Package}\\n"], TIMEOUT_SHORT)
    if result.code != 0:
        return None
    names: set[str] = set()
    for line in result.stdout.splitlines():
        status, _, name = line.partition("\t")
        if name.strip() and status.strip() == "ii":
            names.add(name.strip())
    return names


def package_version(env: Environment, name: str) -> str:
    """Installed version of a package.

    :param env: The environment.
    :param name: Package name.
    :return: The version, or an empty string when the package is not installed.
    """
    result = env.runner.run(["dpkg-query", "-W", "-f=${db:Status-Status} ${Version}", name], TIMEOUT_SHORT)
    status, _, version = result.stdout.strip().partition(" ")
    if result.code != 0 or status != "installed":
        return ""
    return version.strip()


def apt_candidate(env: Environment, name: str) -> str:
    """The version that apt would install, from ``apt-cache policy``.

    :param env: The environment.
    :param name: Package name.
    :return: The candidate version, or an empty string when apt does not offer the package.
    """
    result = env.runner.run(["apt-cache", "policy", name], TIMEOUT_SHORT)
    if result.code != 0:
        return ""
    for line in result.stdout.splitlines():
        key, _, value = line.strip().partition(":")
        if key == "Candidate":
            value = value.strip()
            return "" if value in ("", "(none)") else value
    return ""


_APT_REMOVAL_RE = re.compile(r"^(?:Remv|Purg) (\S+)", re.MULTILINE)


def apt_removals(simulation_output: str) -> list[str]:
    """Package names that ``apt-get -s purge`` says it would remove.

    :param simulation_output: The output of the simulation.
    :return: The names.
    """
    return _APT_REMOVAL_RE.findall(simulation_output)


def parse_json_object(text: str) -> dict[str, Any]:
    """The JSON object that a ``--json`` command printed.

    :param text: Standard output of the command.
    :return: The object.
    :raises ItacError: If the output holds no JSON object.
    """
    start = text.find("{")
    if start >= 0:
        try:
            data = json.loads(text[start:])
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
    raise ItacError("ITAC did not print the expected JSON result: " + text.strip()[:300])


def read_deb_fields(env: Environment, deb: Path) -> dict[str, str]:
    """Read the control fields of a Debian package without installing or running anything.

    :param env: The environment.
    :param deb: The package file.
    :return: ``Package``, ``Version`` and ``Architecture``.
    :raises ItacError: If ``dpkg-deb`` cannot read the package.
    """
    result = env.runner.run(["dpkg-deb", "--field", str(deb), "Package", "Version", "Architecture"], TIMEOUT_SHORT)
    if result.code != 0:
        raise ItacError("dpkg-deb cannot read the package: " + result.output.strip()[:300])
    fields: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip():
            fields[key.strip()] = value.strip()
    return fields
