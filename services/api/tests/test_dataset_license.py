"""Unit tests for `dataset_license.extract_license` (ticket 134)."""

from ge_api.services.dataset_license import LicenseCandidate, extract_license


def test_extracts_spdx_from_readme_heading_marker() -> None:
    readmes = {"README.md": "# Example\n## License: MIT\n"}

    candidate = extract_license(readmes, {})

    assert candidate == LicenseCandidate("MIT", "readme.heading.license:README.md")


def test_extracts_spdx_from_readme_table_row() -> None:
    readmes = {"README.md": "| Field | Value |\n| License | Apache-2.0 |\n"}

    candidate = extract_license(readmes, {})

    assert candidate == LicenseCandidate("Apache-2.0", "readme.table.license:README.md")


def test_resolves_markdown_link_marker_to_spdx() -> None:
    readmes = {"README.md": "License: [MIT](LICENSE)\n"}

    candidate = extract_license(readmes, {})

    assert candidate is not None
    assert candidate.expression == "MIT"


def test_unrecognised_marker_value_is_not_a_match() -> None:
    readmes = {"README.md": "License: Proprietary, all rights reserved\n"}

    assert extract_license(readmes, {}) is None


def test_extracts_from_license_file_canonical_text() -> None:
    license_files = {
        "LICENSE": (
            "Apache License\nVersion 2.0, January 2004\n"
            "http://www.apache.org/licenses/\n"
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("Apache-2.0", "license_file:LICENSE")


def test_extracts_mit_from_license_file_body_without_heading() -> None:
    license_files = {
        "LICENSE": (
            "Permission is hereby granted, free of charge, to any person "
            "obtaining a copy of this software and associated documentation "
            'files (the "Software")...'
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("MIT", "license_file:LICENSE")


def test_marker_takes_priority_over_license_file_text() -> None:
    readmes = {"README.md": "License: MIT\n"}
    license_files = {"LICENSE": "Apache License\nVersion 2.0\n"}

    candidate = extract_license(readmes, license_files)

    assert candidate is not None
    assert candidate.expression == "MIT"


def test_readme_prose_mentioning_a_license_name_is_not_a_match() -> None:
    readmes = {
        "README.md": (
            "This benchmark's tasks were curated from repositories that use "
            "the MIT license, among others.\n"
        )
    }

    assert extract_license(readmes, {}) is None


def test_no_evidence_anywhere_returns_none() -> None:
    assert extract_license({"README.md": "# Just a benchmark.\n"}, {}) is None


def test_extracts_lgpl3_from_realistic_opening_paragraph() -> None:
    license_files = {
        "LICENSE": (
            "GNU LESSER GENERAL PUBLIC LICENSE\n"
            "Version 3, 29 June 2007\n\n"
            "This version of the GNU Lesser General Public License incorporates "
            "the terms and conditions of version 3 of the GNU General Public "
            "License, supplemented by the additional permissions listed below."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("LGPL-3.0", "license_file:LICENSE")


def test_extracts_lgpl21_from_realistic_opening_paragraph() -> None:
    license_files = {
        "LICENSE": (
            "GNU LESSER GENERAL PUBLIC LICENSE\n"
            "Version 2.1, February 1999\n\n"
            "This is the first released version of the Lesser GPL. It also "
            "counts as the successor of the GNU Library Public License, "
            "version 2, hence the version number 2.1."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("LGPL-2.1", "license_file:LICENSE")


def test_gpl3_still_resolves_correctly_after_lgpl_reordering() -> None:
    license_files = {
        "LICENSE": (
            "GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n\n"
            "Everyone is permitted to copy and distribute verbatim copies of "
            "this license document, but changing it is not allowed."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("GPL-3.0", "license_file:LICENSE")


def test_gpl2_still_resolves_correctly_after_lgpl_reordering() -> None:
    license_files = {
        "LICENSE": (
            "GNU GENERAL PUBLIC LICENSE\nVersion 2, June 1991\n\n"
            "Everyone is permitted to copy and distribute verbatim copies of "
            "this license document, but changing it is not allowed."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("GPL-2.0", "license_file:LICENSE")
