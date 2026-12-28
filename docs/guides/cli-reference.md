# CLI Reference

The `esq` command runs profiles and manages the data that Intel® ESQ creates. Run `esq <command> --help` to view the available options for a command.

```bash
esq [--version] [--verbose] [--debug] [--force] <command> [options]
```

## Global Options

| Option | Description |
|--------|-------------|
| `--version` | Print the installed version |
| `-v`, `--verbose` | Show detailed execution logs |
| `-d`, `--debug` | Show debug logs with the full traceback |
| `-f`, `--force` | Force operations such as reinstalling dependencies |

Global options must precede the command (`esq --verbose run`). Each command also accepts `--verbose` and `--debug` after its name.

## Commands

| Command | Description |
|---------|-------------|
| [`run`](#run) | Run profiles or individual test cases |
| `list` | List the available profiles and tests |
| `info` | Show the hardware and software details of the system |
| [`clean`](#clean) | Delete results, logs, cache, and other `esq_data` content |
| `report` | Generate the Allure* report from existing results |
| `summary` | Generate the JSON summary from existing results |
| [`deps`](#deps) | Check the system dependencies |
| [`install`](#install) | Install an optional backend from a package that you obtained separately |
| [`uninstall`](#uninstall) | Remove what `esq install` installed |

## run

```bash
esq run [selection] [options]
```

### Selecting What to Run

| Option | Description |
|--------|-------------|
| No option | Choose one qualification profile from a numbered list. If the profile defines optional profiles, ESQ asks whether to run them as well. |
| `-a`, `--all` | Run all profile types (qualification, vertical, and horizontal) without prompts, for data collection. ESQ skips the qualification profiles if the system is not supported. |
| `-qo`, `--qualification-only` | Run the qualification profiles only. ESQ exits if the system does not meet the requirements. With `--profile` or `--tag`, ESQ skips the optional profiles of that profile. |
| `-p`, `--profile NAME` | Run one profile by its full dotted name, for example `profile.qualification.ai-edge-system`. Run `esq list` for the names. |
| `-t`, `--tag TAG` | Run the profiles that have the tag, for example `-t aes`. Repeat the option for several tags. Cannot be combined with `--profile`. |
| `-se`, `--select` | Pick profiles, and optionally individual test IDs, from a checkbox menu. The menu can save the selection to a file. |
| `-pf`, `--profiles-file FILE` | Run the profiles listed in a saved [profiles file](developer/profiles-file.md) |
| `--smoke SUITE/SUB_SUITE[/TEST]` | Run the quick smoke tests of a sub-suite, for example `ai/gen`, or of one test, for example `ai/gen/test_text_generation`. `all` runs the smoke tests of every sub-suite. Cannot be combined with `--profile`, `--tag`, `--profiles-file`, or `--suite`. See [Smoke Tests](developer/writing-tests.md#smoke-tests). |
| `--filter KEY=VALUE` | Run only the test cases with matching parameters, for example `--filter test_id=T0001`. Repeat the option to combine filters. `--filter tags=<tag>` selects test cases by tag. Requires `--profile` or `--tag`. |

Tags and profile names come from the profile YAML files. See the [Profile & Test Config](developer/configuration.md) guide.

### Selecting a Single Test Suite

| Option | Description |
|--------|-------------|
| `-s`, `--suite NAME` | Test suite name, for example `ai` |
| `-ss`, `--sub-suite NAME` | Test sub-suite name, for example `vision`. Requires `--suite`. |
| `-tn`, `--test NAME` | Test name, for example `test_dlstreamer`. Requires `--sub-suite`. |

### Other Options

| Option | Description |
|--------|-------------|
| `-nc`, `--no-cache` | Run the tests without cached results |
| `-f`, `--force` | Skip the interactive prompts. ESQ runs the vertical and horizontal profiles only. Add `--profile`, `--tag`, or `--qualification-only` to run a qualification profile. |
| `-nm`, `--no-mask` | Do not mask IP addresses, MAC addresses, and serial numbers in the results |
| `--telemetry-interval SECONDS` | Telemetry sampling interval in whole seconds (minimum `1`). Overrides `CORE_TELEMETRY_INTERVAL` and the profile value. See [Modular Telemetry](developer/telemetry.md). |
| `--set-prompt NAME=ANSWER` | Answer an interactive prompt in advance, for example `--set-prompt run_configuration=y`. Use it for non-interactive runs. |
| `--suites-dir DIRECTORY` | Use a custom test suite directory |

### Examples

```bash
# Choose a qualification profile interactively
esq run

# Run every profile type
esq run --all

# Run one profile, one test case, without cached results
esq -d run -nc --profile profile.horizontal.system.cpu-sku --filter test_id=CPU-SKU-002

# Run the profiles that have the aes tag
esq run -t aes

# Run the smoke tests of one sub-suite
esq -v run --smoke ai/gen
```

## clean

`esq clean` deletes the results, logs, and reports. Specify additional options to delete other data.

| Option | Also deletes |
|--------|--------------|
| `-c`, `--cache` | The test result cache |
| `-t`, `--thirdparty` | The `thirdparty` directory, which holds the Node.js* and Allure installations |
| `--data` | The `data` directory, which holds models, videos, and test data |
| `--venvs` | The isolated virtual environments of the test suites |
| `--docker` | The Docker* images that ESQ built (label `group=esq`) |
| `-a`, `--all` | The cache, `thirdparty` directory, `data` directory, virtual environments, and Docker* images built by ESQ |

Each of the `--cache-only`, `--thirdparty-only`, `--data-only`, `--venvs-only`, and `--docker-only` options deletes only its content and keeps the results and logs.

## report

| Option | Description |
|--------|-------------|
| `-n`, `--report-name NAME` | Name of the Allure* report. The default is `Edge System Qualification Report`. |
| `--report-version VERSION` | Version string for the report. The default is the installed ESQ version. |

## summary

| Option | Description |
|--------|-------------|
| `-o`, `--output-file FILE` | Name of the JSON summary file |

## info

| Option | Description |
|--------|-------------|
| `-nm`, `--no-mask` | Do not mask IP addresses, MAC addresses, and serial numbers in the output |

## deps

| Command | Description |
|---------|-------------|
| `esq deps` | Check all dependencies |
| `esq deps --list` | List the available dependencies |
| `esq deps --check NAME [NAME ...]` | Check specific dependencies |
| `esq deps --instructions` | Show installation instructions for missing dependencies |

## install

```bash
esq install itac --package <file.deb> --sha256 <checksum> [--yes] [--verbose]
```

Installs ITAC (Intel® Real Time & AI Performance Configurator) from its Debian package. ESQ does not include or download ITAC: you obtain the package and its SHA-256 checksum separately from the package provider. Supported hosts: Ubuntu* 26.04 on x86_64, one machine.

| Option | Description |
|--------|-------------|
| `--package FILE` | The ITAC Debian package (`.deb`) |
| `--sha256 CHECKSUM` | The SHA-256 checksum from the package provider. ESQ copies the package to a private folder and installs only that copy, and only when its checksum matches. |
| `-y`, `--yes` | Agree to the preview without a question, including the reboot at the end |
| `-v`, `--verbose` | Show the output of apt and the ITAC commands while they run |

ESQ shows a preview and asks one question before it changes anything. Then it asks for the `sudo` password once and runs these steps as root:

1. `apt-get install -y ubuntu-realtime`, when the real-time kernel is not installed. ESQ first checks with `apt-cache policy` that apt offers it. No Ubuntu Pro subscription is used.
2. `apt-get install -y` of the verified package, which installs ITAC and the packages it depends on.
3. `itac-install-testbench`, which downloads the pinned RTC-Testbench source.
4. `intel_rtai_configurator boot apply` with the boot configuration that the package provides. ITAC backs up `/etc/default/grub` and sets the kernel boot parameters.
5. A check of the ITAC command and service, then one reboot, only when every step passed.

After the reboot, run the same `esq install itac` command again. It checks that the real-time kernel runs, that ITAC reports no pending reboot for the boot parameters, and that the ITAC service is active. If a step fails, run the same command again to retry.

The steps need network access. The first ITAC benchmark downloads more packages (for example Docker* and build tools), so allow for network access and extra time on that run.

ESQ keeps a record of what it installed, and the logs `install.log` and `uninstall.log`, in `~/.local/state/esq/itac` (or `$XDG_STATE_HOME/esq/itac`, or `$ESQ_STATE_DIR/itac` when set). An ITAC installation that ESQ did not make is never changed.

Exit codes: `0` done, `1` error, `2` action required (cancelled, waiting for the reboot, or a check failed).

## uninstall

```bash
esq uninstall itac [--yes] [--verbose]
```

Undoes `esq install itac`, using its record. Only what ESQ installed is removed:

1. `intel_rtai_configurator boot rollback` sets the kernel boot parameters back to the ones before `esq install itac`. If they were changed after the installation, ESQ leaves them and names the ITAC backup.
2. The RTC-Testbench source that `itac-install-testbench` downloaded is deleted.
3. `apt-get purge` removes ITAC and the packages that its installation added. ITAC restores its OS tuning while it is removed. The ITAC package keeps its configuration, logs, and benchmark results.
4. `apt-get purge` removes the real-time kernel packages that ESQ installed.

Before each purge, ESQ checks with `apt-get -s purge` that apt removes nothing that ESQ did not install. A real-time kernel cannot be removed while it runs: reboot, select a kernel without `-realtime` in the boot menu (**Advanced options for Ubuntu**), and run `esq uninstall itac` again.

## Output Locations

ESQ writes to the `esq_data` folder of the current directory.

| Path | Content |
|------|---------|
| `esq_data/logs/` | Logs, for example `esq_run.log` |
| `esq_data/results/core/test_summary.json` | JSON summary of the run |
| `esq_data/reports/allure/` | Allure report, `<app>_report_<platform>_<timestamp>.html` |
| `esq_data/cache/` | Cached test results and system information |
