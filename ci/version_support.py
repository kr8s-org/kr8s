# SPDX-FileCopyrightText: Copyright (c) 2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
from pathlib import Path


def render_version_support_table(versions):
    rows = [
        "| Kubernetes version | Latest patch release | Expected support end date |",
        "| --- | --- | --- |",
    ]
    rows.extend(
        f"| {version['cycle']} | {version['latest_version']} | {version['eol']:%Y-%m-%d} |"
        for version in versions
    )
    return "\n".join(rows)


def update_version_support_table(versions, filename="docs/version-support.md"):
    path = Path(filename)
    version_support = path.read_text()
    start_marker = "<!-- BEGIN GENERATED SUPPORTED VERSIONS -->"
    end_marker = "<!-- END GENERATED SUPPORTED VERSIONS -->"
    if (
        version_support.count(start_marker) != 1
        or version_support.count(end_marker) != 1
    ):
        raise ValueError(
            f"{path} must contain exactly one supported versions marker pair"
        )

    start = version_support.index(start_marker) + len(start_marker)
    end = version_support.index(end_marker)
    if start > end:
        raise ValueError(f"Supported versions markers are out of order in {path}")

    table = render_version_support_table(versions)
    version_support = (
        version_support[:start] + "\n\n" + table + "\n\n" + version_support[end:]
    )
    path.write_text(version_support)
