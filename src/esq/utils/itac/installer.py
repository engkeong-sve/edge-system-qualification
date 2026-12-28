# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""
``esq install itac --package <deb> --sha256 <hash>``: install ITAC from its Debian package.

Nothing is installed or run before the package is verified and the user agreed to the preview:

1. check the host (Ubuntu 26.04, x86_64) and whether ITAC is already installed,
2. copy the package into the ESQ state directory and check the SHA-256 of the copy against ``--sha256``,
3. read the package identity with ``dpkg-deb --field`` (package name, version, architecture),
4. check with ``apt-cache policy`` that apt offers the real-time kernel, when it is needed,
5. show a preview and ask one question (``--yes`` answers it),
6. ask for the sudo password once, then, as root:

   a. ``apt-get install -y ubuntu-realtime``, when no real-time kernel runs and it is not installed yet,
   b. ``apt-get install -y <verified copy of the package>``, which also installs its dependencies,
   c. ``itac-install-testbench``, which downloads the pinned RTC-Testbench source,
   d. ``intel_rtai_configurator boot apply <boot config> --json``: ITAC owns the GRUB change and its backup,
   e. check that the ITAC command and service work,
   f. reboot once, only when every step passed and a reboot is needed.

After the reboot, the same command checks the result: the real-time kernel runs, ``boot status`` reports no pending
reboot and the parameters that ESQ applied, the service is active and the installed version is the recorded one.
Running the command again at any time repeats this check.

The install record lists what ESQ installed (packages, the RTC-Testbench source, the boot change), so that
``esq uninstall itac`` removes only that. An ITAC that was installed without ESQ is never changed. A failed step can
be retried by running the same command again. Exit codes: 0 done, 1 error, 2 action required.
"""

import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from esq.utils.itac.common import (
    BACKUP_NAME_RE,
    DEB_UBUNTU_RE,
    EXIT_ACTION_REQUIRED,
    EXIT_ERROR,
    EXIT_OK,
    ITAC_ARCH,
    ITAC_BOOT_CONFIG,
    ITAC_CLI,
    ITAC_EXIT_REBOOT_REQUIRED,
    ITAC_PACKAGE,
    ITAC_SERVICE,
    ITAC_TESTBENCH_DIR,
    ITAC_TESTBENCH_INSTALLER,
    ITAC_TESTBENCH_PARENT,
    RT_KERNEL_PACKAGE,
    STATE_AWAITING_REBOOT,
    STATE_FAILED,
    STATE_INSTALLED,
    STATE_INSTALLING,
    STATE_UNINSTALL_KERNEL,
    TIMEOUT_APT,
    TIMEOUT_BOOT,
    TIMEOUT_SHORT,
    TIMEOUT_TESTBENCH,
    BootChange,
    Environment,
    InstallRecord,
    ItacError,
    Phase,
    Progress,
    apt_candidate,
    apt_get,
    host_problems,
    installed_packages,
    normalize_sha256,
    package_version,
    parse_json_object,
    read_deb_fields,
    read_record,
    run_logged,
    run_step,
    stage_verified_copy,
    verify_staged,
    write_record,
)

LOG_NAME = "install.log"
_VERSION_RE = re.compile(r"^[0-9][A-Za-z0-9.+~:-]*$")


@dataclass
class InstallOptions:
    """Options of ``esq install itac``.

    :param package: The ITAC Debian package file.
    :param sha256: Its SHA-256, from the package provider.
    :param assume_yes: Agree to the preview without a question (``--yes``).
    """

    package: Path
    sha256: str
    assume_yes: bool = False


@dataclass(frozen=True)
class _Package:
    """Identity of the verified package."""

    path: Path
    sha256: str
    version: str


def run_install(options: InstallOptions, env: Environment) -> int:
    """Run ``esq install itac``.

    :param options: Command options.
    :param env: The machine.
    :return: Exit code: 0 done, 1 error, 2 action required (declined, waiting for a reboot, checks failed).
    """
    try:
        return _run(options, env)
    except ItacError as exc:
        env.out(f"ERROR: {exc}")
        return EXIT_ERROR


def _run(options: InstallOptions, env: Environment) -> int:
    sha = normalize_sha256(options.sha256)
    problems = host_problems(env.host)
    if problems:
        raise ItacError("ITAC cannot be installed on this machine:\n  - " + "\n  - ".join(problems))

    record = read_record(env.directory)
    if record is not None:
        if record.state == STATE_UNINSTALL_KERNEL:
            raise ItacError(
                "'esq uninstall itac' has not finished: it still has to remove the real-time kernel. Finish it first "
                "(see its last message), then install ITAC again."
            )
        if record.package_sha256 != sha:
            raise ItacError(
                f"ESQ already installed another ITAC package on this machine (SHA-256 {record.package_sha256}). "
                "Run 'esq uninstall itac' first."
            )
        if record.state == STATE_AWAITING_REBOOT:
            if env.boot_id() and env.boot_id() == record.boot_id:
                env.out(
                    "The installation is waiting for a reboot of this machine. Reboot, then run this command again."
                )
                return EXIT_ACTION_REQUIRED
            env.out("Reboot detected. Checking the installation...")
            return _verify(env, record)
        if record.state == STATE_INSTALLED:
            env.out("ESQ already installed this package. Checking the installation...")
            return _verify(env, record)
        env.out("A previous attempt of 'esq install itac' did not finish. Its steps are run again.")

    existing = package_version(env, ITAC_PACKAGE)
    if existing and (record is None or not record.itac_installed):
        raise ItacError(
            f"ITAC ({ITAC_PACKAGE} {existing}) is already installed on this machine, but not by 'esq install itac'. "
            "ESQ does not change an installation that it did not make. Remove it with apt first, or keep using it."
        )

    env.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="stage-", dir=env.directory))
    try:
        package = _verify_package(env, Path(options.package).expanduser(), sha, staging)
        need_kernel, candidate = _plan_kernel(env)
        _print_preview(env, package, need_kernel, candidate)
        question = "Install ITAC as shown, and reboot this machine at the end? [y/N] "
        if not env.consent(options.assume_yes, question):
            env.out("Installation cancelled. Nothing was changed.")
            return EXIT_ACTION_REQUIRED
        env.prime_sudo()
        if record is None:
            record = InstallRecord(state=STATE_INSTALLING, package_sha256=sha)
        return _install(env, record, package, need_kernel)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _verify_package(env: Environment, source: Path, sha: str, staging: Path) -> _Package:
    """Check the checksum of a private copy and the identity of the package; nothing is installed or run."""
    env.out("Verifying the package checksum (nothing is installed or run)...")
    staged = stage_verified_copy(source, sha, staging)
    fields = read_deb_fields(env, staged)
    problems = []
    if fields.get("Package") != ITAC_PACKAGE:
        problems.append(f"the package is '{fields.get('Package', '')}', not {ITAC_PACKAGE}")
    if fields.get("Architecture") != ITAC_ARCH:
        problems.append(f"the package architecture is '{fields.get('Architecture', '')}', not {ITAC_ARCH}")
    version = fields.get("Version", "")
    if not _VERSION_RE.match(version):
        problems.append(f"the package version '{version}' is not valid")
    match = DEB_UBUNTU_RE.search(source.name)
    if match and match.group("version") != env.host.os_version:
        problems.append(
            f"the file name says it was built for Ubuntu {match.group('version')}, but this machine runs Ubuntu "
            f"{env.host.os_version}"
        )
    if problems:
        raise ItacError("This is not an ITAC package for this machine: " + "; ".join(problems) + ".")
    return _Package(path=staged, sha256=sha, version=version)


def _plan_kernel(env: Environment) -> tuple[bool, str]:
    """Whether the real-time kernel must be installed, and the version that apt offers."""
    installed = installed_packages(env)
    if installed is None:
        raise ItacError("The installed packages cannot be listed (dpkg-query failed).")
    if env.rt_kernel_running() or RT_KERNEL_PACKAGE in installed:
        return False, ""
    candidate = apt_candidate(env, RT_KERNEL_PACKAGE)
    if not candidate:
        raise ItacError(
            f"apt does not offer the real-time kernel package '{RT_KERNEL_PACKAGE}' ('apt-cache policy "
            f"{RT_KERNEL_PACKAGE}' shows no candidate). Check that the Ubuntu archive is in the apt sources, run "
            "'sudo apt-get update', then run this command again. Nothing was changed."
        )
    return True, candidate


def _print_preview(env: Environment, package: _Package, need_kernel: bool, candidate: str) -> None:
    how = "as root" if env.is_root else "as root through sudo (you may be asked for your password once)"
    lines = [
        "",
        "ITAC installation preview",
        "-------------------------",
        f"Package          : {ITAC_PACKAGE} {package.version} ({ITAC_ARCH})",
        f"Package SHA-256  : {package.sha256} (matches the checksum you supplied)",
        f"Host             : {env.host.label} ({env.host.arch})",
        f"Steps, run {how}:",
    ]
    step = 1
    if need_kernel:
        lines.append(
            f"  {step}. apt-get update; apt-get install -y {RT_KERNEL_PACKAGE}: installs the real-time kernel "
            f"({candidate}) from the Ubuntu archive; it becomes the default boot entry"
        )
        step += 1
    else:
        lines.append("     Real-time kernel: already installed or running; not changed")
    lines += [
        (
            f"  {step}. apt-get install -y <verified copy of the package>: installs ITAC and the packages it "
            f"depends on, and starts {ITAC_SERVICE}"
        ),
        f"  {step + 1}. {ITAC_TESTBENCH_INSTALLER}: downloads the pinned RTC-Testbench source to {ITAC_TESTBENCH_DIR}",
        (
            f"  {step + 2}. {ITAC_CLI} boot apply {ITAC_BOOT_CONFIG}: ITAC backs up /etc/default/grub, then sets "
            "GRUB_CMDLINE_LINUX to exactly the parameters in that file"
        ),
        f"  {step + 3}. check the ITAC command and service, then REBOOT this machine once, only if every step passed",
        (
            "Network          : needed (apt, and GitHub for RTC-Testbench). The first ITAC benchmark downloads more "
            "(Docker, build tools, AI packages)."
        ),
        (
            "After the reboot : run the same 'esq install itac' command again; it checks the real-time kernel, the "
            "boot parameters and the ITAC service."
        ),
        "Undo             : 'esq uninstall itac' rolls back the boot parameters and removes what ESQ installed.",
        "",
    ]
    env.out("\n".join(lines))


def _added(env: Environment, before: set[str] | None) -> list[str]:
    after = installed_packages(env)
    if before is None or after is None:
        raise ItacError("The installed packages cannot be listed (dpkg-query failed), so ESQ cannot record them.")
    return sorted(after - before)


def _note_added(phase: Phase, added: list[str]) -> None:
    for name in added:
        phase.note(f"+ {name}")


def _install(env: Environment, record: InstallRecord, package: _Package, need_kernel: bool) -> int:
    directory = env.directory
    log_path = directory / LOG_NAME
    record.state = STATE_INSTALLING
    record.package_version = package.version
    write_record(directory, record)
    progress = Progress(env.out, 4 + int(need_kernel), env.clock)
    try:
        if need_kernel:
            with progress.phase(f"Installing the real-time kernel ({RT_KERNEL_PACKAGE})") as phase:
                run_step(env, apt_get("update"), log_path, TIMEOUT_APT, privileged=True)
                before = installed_packages(env)
                run_step(env, apt_get("install", "-y", RT_KERNEL_PACKAGE), log_path, TIMEOUT_APT, privileged=True)
                added = _added(env, before)
                record.kernel_packages = sorted(set(record.kernel_packages) | set(added))
                write_record(directory, record)
                _note_added(phase, added)

        with progress.phase(f"Installing ITAC ({ITAC_PACKAGE} {package.version})") as phase:
            before = installed_packages(env)
            verify_staged(package.path, package.sha256)
            run_step(env, apt_get("install", "-y", str(package.path)), log_path, TIMEOUT_APT, privileged=True)
            added = _added(env, before)
            if package_version(env, ITAC_PACKAGE) != package.version:
                raise ItacError(f"{ITAC_PACKAGE} {package.version} is not installed after apt-get. See {log_path}.")
            record.itac_installed = True
            record.itac_packages = sorted(set(record.itac_packages) | set(added))
            write_record(directory, record)
            _note_added(phase, added)

        with progress.phase("Downloading the RTC-Testbench source (itac-install-testbench)") as phase:
            existed = env.exists(ITAC_TESTBENCH_DIR)
            parent_existed = env.exists(ITAC_TESTBENCH_PARENT)
            run_step(env, [ITAC_TESTBENCH_INSTALLER], log_path, TIMEOUT_TESTBENCH, privileged=True)
            if not existed and env.exists(ITAC_TESTBENCH_DIR):
                record.testbench_dir = ITAC_TESTBENCH_DIR
                record.testbench_parent_created = record.testbench_parent_created or not parent_existed
                write_record(directory, record)
            elif existed and not record.testbench_dir:
                phase.note(f"{ITAC_TESTBENCH_DIR} already existed; ESQ leaves it as it is.")

        with progress.phase("Setting the boot parameters (ITAC boot apply)") as phase:
            reboot_needed = _apply_boot(env, record, log_path, phase)

        with progress.phase("Checking ITAC"):
            problems = _itac_problems(env, record)
            if problems:
                raise ItacError("ITAC does not work after the installation:\n  - " + "\n  - ".join(problems))
    except ItacError as exc:
        record.state = STATE_FAILED
        write_record(directory, record)
        raise ItacError(
            f"{exc}\nRun the same command again to retry, or 'esq uninstall itac' to remove what was installed."
        ) from exc

    if reboot_needed or not env.rt_kernel_running():
        return _reboot(env, record, log_path)
    return _verify(env, record, sudo_ready=True)


def _apply_boot(env: Environment, record: InstallRecord, log_path: Path, phase: Phase) -> bool:
    """Run ITAC ``boot apply`` and record what it changed. Returns whether a reboot is needed."""
    if not env.exists(ITAC_BOOT_CONFIG):
        raise ItacError(f"The ITAC boot config {ITAC_BOOT_CONFIG} is missing after the installation.")
    argv = [ITAC_CLI, "boot", "apply", ITAC_BOOT_CONFIG, "--json"]
    result = run_step(env, argv, log_path, TIMEOUT_BOOT, privileged=True, ok=(0, ITAC_EXIT_REBOOT_REQUIRED))
    data = parse_json_object(result.stdout)
    backup = str(data.get("backup") or "")
    if backup and not BACKUP_NAME_RE.match(backup):
        raise ItacError(f"ITAC reported an unexpected backup name: {backup[:100]!r}")
    if backup and record.boot is None:
        record.boot = BootChange(
            config_id=str(data.get("config_id", "")),
            previous=str(data.get("previous", "")),
            target=str(data.get("target", "")),
            backup=backup,
        )
        write_record(env.directory, record)
    for warning in data.get("warnings") or []:
        phase.note(f"ITAC warning: {warning}")
    phase.note(f"ITAC result: {data.get('outcome', 'unknown')}")
    if record.boot is not None:
        phase.note(f"ITAC backup of /etc/default/grub: {record.boot.backup}")
    return result.code == ITAC_EXIT_REBOOT_REQUIRED


def _itac_problems(env: Environment, record: InstallRecord) -> list[str]:
    """Checks that need no reboot: the package version, the ITAC command and the service."""
    problems: list[str] = []
    version = package_version(env, ITAC_PACKAGE)
    if not version:
        problems.append(f"{ITAC_PACKAGE} is not installed")
    elif record.package_version and version != record.package_version:
        problems.append(f"{ITAC_PACKAGE} {version} is installed, but ESQ installed {record.package_version}")
    result = env.runner.run([ITAC_CLI, "--version"], TIMEOUT_SHORT)
    if result.code != 0:
        problems.append(f"'{ITAC_CLI} --version' failed (exit {result.code}): {result.output.strip()[:200]}")
    service = env.runner.run(["systemctl", "is-active", ITAC_SERVICE], TIMEOUT_SHORT)
    if service.stdout.strip() != "active":
        problems.append(f"{ITAC_SERVICE} is not active (systemctl: {service.stdout.strip() or service.code})")
    return problems


def _reboot(env: Environment, record: InstallRecord, log_path: Path) -> int:
    record.state = STATE_AWAITING_REBOOT
    record.boot_id = env.boot_id()
    write_record(env.directory, record)
    env.out("")
    env.out("All steps passed. Rebooting to start the real-time kernel with the new boot parameters.")
    env.out("After the machine is back, run the same 'esq install itac' command to check the installation.")
    result = run_logged(env, env.privileged(["systemctl", "reboot"]), log_path, TIMEOUT_SHORT)
    if result.code != 0:
        env.out(f"The reboot command failed ({result.output.strip()[:200]}). Reboot this machine yourself.")
        return EXIT_ACTION_REQUIRED
    return EXIT_OK


def _verify(env: Environment, record: InstallRecord, sudo_ready: bool = False) -> int:
    """The check after the reboot: real-time kernel, boot parameters, ITAC command and service."""
    log_path = env.directory / LOG_NAME
    if not sudo_ready:
        env.prime_sudo()
    problems = _itac_problems(env, record)
    if not env.rt_kernel_running():
        problems.append(
            "this machine does not run a real-time kernel. Select the '-realtime' kernel in the boot menu (GRUB: "
            "Advanced options for Ubuntu), then run this command again"
        )
    if package_version(env, ITAC_PACKAGE):
        result = run_logged(env, env.privileged([ITAC_CLI, "boot", "status", "--json"]), log_path, TIMEOUT_BOOT)
        if result.code != 0:
            problems.append(f"'{ITAC_CLI} boot status' failed (exit {result.code}): {result.output.strip()[:200]}")
        else:
            status = parse_json_object(result.stdout)
            if status.get("reboot_pending"):
                problems.append("ITAC reports that the boot parameters take effect only after a reboot")
            if record.boot is not None and str(status.get("configured", "")).split() != record.boot.target.split():
                problems.append(
                    "GRUB_CMDLINE_LINUX is not the line that ESQ applied with ITAC; it was changed afterwards"
                )
    env.out("")
    if problems:
        env.out("ITAC is installed, but the host is NOT READY:")
        for problem in problems:
            env.out(f"  - {problem}")
        env.out(f"Log              : {log_path}")
        return EXIT_ACTION_REQUIRED
    record.state = STATE_INSTALLED
    record.boot_id = ""
    write_record(env.directory, record)
    env.out(f"Installed        : {ITAC_PACKAGE} {record.package_version}")
    env.out(f"Kernel           : {env.kernel_release()} (real-time)")
    env.out("Boot parameters  : active (ITAC boot status: no reboot pending)")
    env.out(f"Service          : {ITAC_SERVICE} active")
    env.out("Ready            : yes")
    env.out(f"Log              : {log_path}")
    return EXIT_OK
