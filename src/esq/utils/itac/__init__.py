# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""
Installation of the optional ITAC backend (Intel Real Time & AI Performance Configurator).

ESQ never ships ITAC. The user obtains the ITAC Debian package separately, together with its SHA-256, and runs
``esq install itac --package <deb> --sha256 <hash>``. ``esq uninstall itac`` removes what that command installed.

Modules:

- :mod:`esq.utils.itac.common` constants, host checks, the install record, command execution helpers
- :mod:`esq.utils.itac.installer` the ``esq install itac`` flow
- :mod:`esq.utils.itac.uninstaller` the ``esq uninstall itac`` flow
- :mod:`esq.utils.itac.cli` the argument parsers of both commands

The modules use only the Python standard library at import time, so they can be tested without the ESQ runtime
dependencies. Commands run through :func:`sysagent.utils.core.process.run_command`, never through a shell.
"""
