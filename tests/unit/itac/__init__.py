# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""Unit tests of 'esq install itac' and 'esq uninstall itac'. Every command runs against a fake machine."""

import importlib
import sys
import types
from pathlib import Path


def _ensure_importable() -> None:
    """Import ``esq.utils.itac`` without the heavy ESQ runtime dependencies.

    ``esq.utils`` imports the AI and download packages eagerly. When they are not installed, a namespace stand-in
    is registered for ``esq.utils`` so the standard-library-only ``esq.utils.itac`` modules can be tested.
    """
    src = Path(__file__).resolve().parents[3] / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    try:
        importlib.import_module("esq.utils")
    except ImportError:
        for name in [n for n in sys.modules if n == "esq.utils" or n.startswith("esq.utils.")]:
            del sys.modules[name]
        esq = importlib.import_module("esq")
        stand_in = types.ModuleType("esq.utils")
        stand_in.__path__ = [str(Path(esq.__file__).parent / "utils")]
        sys.modules["esq.utils"] = stand_in
        esq.utils = stand_in


_ensure_importable()
