# SPDX-FileCopyrightText: Copyright (c) 2024-2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
"""Objects for managing a port forward connection.

This module provides a class for managing a port forward connection to a Kubernetes Pod or Service.
"""

# Disable missing docstrings, these are inherited from the async version of the objects
# ruff: noqa: D102, D105
from __future__ import annotations

from ._async_utils import as_sync_func
from ._portforward import LocalPortType
from ._portforward import PortForward as _PortForward

__all__ = ["PortForward", "LocalPortType"]


class PortForward(_PortForward):
    def __enter__(self, *args, **kwargs):
        return as_sync_func(self.__aenter__)(*args, **kwargs)

    def __exit__(self, *args, **kwargs):
        return as_sync_func(self.__aexit__)(*args, **kwargs)

    def run_forever(self):
        return as_sync_func(self.async_run_forever)()  # type: ignore

    def start(self) -> int:  # type: ignore[override]
        """Start a background task with the port forward running.

        Returns:
            The local port the port forward listens on.

        Raises:
            OSError: If a local address cannot be bound.
        """
        return as_sync_func(self.async_start)()

    def stop(self):
        """Stop the background task."""
        return as_sync_func(self.async_stop)()
