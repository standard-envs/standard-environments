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
