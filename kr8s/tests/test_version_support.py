# SPDX-FileCopyrightText: Copyright (c) 2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
from datetime import datetime

from ci.version_support import (
    render_version_support_table,
    update_version_support_table,
)


def test_render_version_support_table():
    versions = [
        {"cycle": "1.35", "latest_version": "1.35.1", "eol": datetime(2027, 2, 1)},
        {"cycle": "1.34", "latest_version": "1.34.3", "eol": datetime(2026, 12, 1)},
    ]

    assert render_version_support_table(versions) == (
        "| Kubernetes version | Latest patch release | Expected support end date |\n"
        "| --- | --- | --- |\n"
        "| 1.35 | 1.35.1 | 2027-02-01 |\n"
        "| 1.34 | 1.34.3 | 2026-12-01 |"
    )


def test_update_version_support_table_is_idempotent(tmp_path):
    versions = [
        {"cycle": "1.35", "latest_version": "1.35.1", "eol": datetime(2027, 2, 1)}
    ]
    path = tmp_path / "version-support.md"
    path.write_text(
        "Before\n"
        "<!-- BEGIN GENERATED SUPPORTED VERSIONS -->\n"
        "<!-- END GENERATED SUPPORTED VERSIONS -->\n"
        "After\n"
    )

    update_version_support_table(versions, path)
    generated = path.read_text()
    update_version_support_table(versions, path)

    assert path.read_text() == generated
    assert render_version_support_table(versions) in generated
