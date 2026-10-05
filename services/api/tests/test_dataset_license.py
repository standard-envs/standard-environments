"""Unit tests for `dataset_license.extract_license` (ticket 134)."""

import time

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


def test_conflicting_readme_marker_and_license_file_is_unknown() -> None:
    """README says MIT, the LICENSE file says Apache-2.0: never guess (P2)."""
    readmes = {"README.md": "License: MIT\n"}
    license_files = {"LICENSE": "Apache License\nVersion 2.0\n"}

    assert extract_license(readmes, license_files) is None


def test_agreeing_readme_marker_and_license_file_resolves() -> None:
    readmes = {"README.md": "License: Apache-2.0\n"}
    license_files = {"LICENSE": "Apache License\nVersion 2.0\n"}

    candidate = extract_license(readmes, license_files)

    assert candidate is not None
    assert candidate.expression == "Apache-2.0"


def test_readme_marker_with_no_license_file_still_resolves() -> None:
    readmes = {"README.md": "License: MIT\n"}

    candidate = extract_license(readmes, {})

    assert candidate is not None
    assert candidate.expression == "MIT"


def test_license_file_with_no_readme_marker_still_resolves() -> None:
    license_files = {"LICENSE": "Apache License\nVersion 2.0\n"}

    candidate = extract_license({}, license_files)

    assert candidate is not None
    assert candidate.expression == "Apache-2.0"


def test_two_readmes_with_conflicting_markers_return_none() -> None:
    """The root and tasks README disagreeing is unknown, not a first-wins pick (P2)."""
    readmes = {
        "README.md": "License: MIT\n",
        "tasks/README.md": "License: Apache-2.0\n",
    }

    assert extract_license(readmes, {}) is None


def test_one_readme_with_two_conflicting_markers_returns_none() -> None:
    readmes = {"README.md": "License: MIT\n\n| License | Apache-2.0 |\n"}

    assert extract_license(readmes, {}) is None


def test_conflicting_readme_markers_are_not_outvoted_by_a_matching_license() -> None:
    """An ambiguous marker refuses even when a LICENSE agrees with one side (P2)."""
    readmes = {
        "README.md": "License: MIT\n",
        "tasks/README.md": "License: Apache-2.0\n",
    }
    license_files = {"LICENSE": "Apache License\nVersion 2.0, January 2004\n"}

    assert extract_license(readmes, license_files) is None


def test_conflicting_license_files_are_not_outvoted_by_a_readme_marker() -> None:
    """Two disagreeing LICENSE files refuse even with a clean marker present (P2)."""
    readmes = {"README.md": "License: MIT\n"}
    license_files = {
        "LICENSE": (
            "Permission is hereby granted, free of charge, to any person "
            "obtaining a copy of this software..."
        ),
        "tasks/LICENSE": "Apache License\nVersion 2.0, January 2004\n",
    }

    assert extract_license(readmes, license_files) is None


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


def test_mpl2_resolves_despite_naming_gpl_in_its_secondary_license_clause() -> None:
    """MPL-2.0's own Secondary License definition names GPL-2.0/LGPL-2.1 (P2)."""
    license_files = {
        "LICENSE": (
            "Mozilla Public License Version 2.0\n"
            "==================================\n\n"
            "1. Definitions\n--------------\n\n"
            '1.12. "Secondary License"\n'
            "means either the GNU General Public License, Version 2.0, the GNU\n"
            "Lesser General Public License, Version 2.1, the GNU Affero General\n"
            "Public License, Version 3.0, or any later versions of those licenses."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("MPL-2.0", "license_file:LICENSE")


def test_mpl2_plus_a_bundled_gpl3_grant_returns_none() -> None:
    """MPL naming GPL in its own clause is not the same as a real bundle (P2)."""
    license_files = {
        "LICENSE": (
            "Mozilla Public License Version 2.0\n"
            "==================================\n\n"
            "1. Definitions\n--------------\n\n"
            '1.12. "Secondary License"\n'
            "means either the GNU General Public License, Version 2.0, the GNU\n"
            "Lesser General Public License, Version 2.1, the GNU Affero General\n"
            "Public License, Version 3.0, or any later versions of those licenses.\n"
            "\n---\n\n"
            "GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n\n"
            "Everyone is permitted to copy and distribute verbatim copies of "
            "this license document, but changing it is not allowed."
        )
    }

    assert extract_license({}, license_files) is None


def test_apache_license_mentioning_a_bundled_mit_component_is_not_mit() -> None:
    """A title mention is not a grant (P1-a): only MIT's own grant sentence counts."""
    license_files = {
        "LICENSE": (
            "Apache License\nVersion 2.0, January 2004\n"
            "http://www.apache.org/licenses/\n\n"
            "This product bundles a component distributed under the MIT License, "
            "see NOTICE for details."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("Apache-2.0", "license_file:LICENSE")


def test_one_license_file_with_two_bundled_grant_texts_returns_none() -> None:
    """A real MIT grant plus real Apache text in one file is a conflict (P2)."""
    license_files = {
        "LICENSE": (
            "Apache License\nVersion 2.0, January 2004\n\n"
            "---\n\n"
            "Permission is hereby granted, free of charge, to any person "
            "obtaining a copy of this software..."
        )
    }

    assert extract_license({}, license_files) is None


def test_an_ambiguous_file_is_not_outvoted_by_an_agreeing_one() -> None:
    """A bundled-grant LICENSE stays a conflict even if another file is clean (P2)."""
    license_files = {
        "LICENSE": (
            "Apache License\nVersion 2.0, January 2004\n\n"
            "---\n\n"
            "Permission is hereby granted, free of charge, to any person "
            "obtaining a copy of this software..."
        ),
        "tasks/LICENSE": (
            "Permission is hereby granted, free of charge, to any person "
            "obtaining a copy of this software..."
        ),
    }

    assert extract_license({}, license_files) is None


def test_conflicting_license_files_return_none() -> None:
    license_files = {
        "LICENSE": (
            "Permission is hereby granted, free of charge, to any person "
            "obtaining a copy of this software..."
        ),
        "tasks/LICENSE": "Apache License\nVersion 2.0, January 2004\n",
    }

    assert extract_license({}, license_files) is None


def test_agreeing_license_files_still_return_the_license() -> None:
    apache = (
        "Apache License\nVersion 2.0, January 2004\nhttp://www.apache.org/licenses/\n"
    )
    license_files = {"LICENSE": apache, "tasks/LICENSE": apache}

    candidate = extract_license({}, license_files)

    assert candidate is not None
    assert candidate.expression == "Apache-2.0"


def test_extracts_bsd3_from_unheaded_canonical_text() -> None:
    license_files = {
        "LICENSE": (
            "Redistribution and use in source and binary forms, with or "
            "without modification, are permitted provided that the following "
            "conditions are met...\n"
            "3. Neither the name of the copyright holder nor the names of its "
            "contributors may be used to endorse or promote products."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("BSD-3-Clause", "license_file:LICENSE")


def test_extracts_bsd3_from_a_line_wrapped_canonical_body() -> None:
    """A needle phrase split across a hard-wrapped line still matches (P2)."""
    license_files = {
        "LICENSE": (
            "Redistribution and use in source and binary\n"
            "forms, with or without modification, are permitted provided that\n"
            "the following conditions are met...\n"
            "3. Neither the name\n"
            "of the copyright holder nor the names of its contributors may be\n"
            "used to endorse or promote products."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("BSD-3-Clause", "license_file:LICENSE")


def test_extracts_bsd2_from_unheaded_canonical_text() -> None:
    license_files = {
        "LICENSE": (
            "Redistribution and use in source and binary forms, with or "
            "without modification, are permitted provided that the following "
            "conditions are met: redistributions of source code must retain "
            "the above copyright notice."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("BSD-2-Clause", "license_file:LICENSE")


def test_extracts_isc_from_unheaded_canonical_text() -> None:
    license_files = {
        "LICENSE": (
            "Permission to use, copy, modify, and/or distribute this software "
            "for any purpose with or without fee is hereby granted, provided "
            "that the above copyright notice and this permission notice "
            "appear in all copies."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("ISC", "license_file:LICENSE")


def test_extracts_isc_from_the_canonical_body_as_actually_wrapped() -> None:
    """The real ISC text wraps after "any" and "above" mid-phrase (P2)."""
    license_files = {
        "LICENSE": (
            "Permission to use, copy, modify, and/or distribute this software for any\n"
            "purpose with or without fee is hereby granted, provided that the above\n"
            "copyright notice and this permission notice appear in all copies."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("ISC", "license_file:LICENSE")


def test_0bsd_text_is_not_misdetected_as_isc() -> None:
    """0BSD opens like ISC but drops the notice-retention clause (P2)."""
    license_files = {
        "LICENSE": (
            "Permission to use, copy, modify, and/or distribute this software "
            "for any purpose with or without fee is hereby granted.\n\n"
            "THE SOFTWARE IS PROVIDED 'AS IS' AND THE AUTHOR DISCLAIMS ALL "
            "WARRANTIES."
        )
    }

    assert extract_license({}, license_files) is None


def test_extracts_bsd4_from_canonical_text_with_advertising_clause() -> None:
    license_files = {
        "LICENSE": (
            "Redistribution and use in source and binary forms, with or "
            "without modification, are permitted provided that the following "
            "conditions are met...\n"
            "3. All advertising materials mentioning features or use of this "
            "software must display the following acknowledgement.\n"
            "4. Neither the name of the copyright holder nor the names of its "
            "contributors may be used to endorse or promote products."
        )
    }

    candidate = extract_license({}, license_files)

    assert candidate == LicenseCandidate("BSD-4-Clause", "license_file:LICENSE")


def test_accepts_gpl_and_lgpl_only_and_or_later_forms() -> None:
    cases = {
        "GPL-2.0-only": "GPL-2.0-only",
        "GPL-2.0-or-later": "GPL-2.0-or-later",
        "GPL-3.0-only": "GPL-3.0-only",
        "GPL-3.0-or-later": "GPL-3.0-or-later",
        "LGPL-2.1-only": "LGPL-2.1-only",
        "LGPL-2.1-or-later": "LGPL-2.1-or-later",
        "LGPL-3.0-only": "LGPL-3.0-only",
        "LGPL-3.0-or-later": "LGPL-3.0-or-later",
    }
    for written, expected in cases.items():
        readmes = {"README.md": f"License: {written}\n"}

        candidate = extract_license(readmes, {})

        assert candidate is not None
        assert candidate.expression == expected, written


def test_extracts_spdx_from_readme_list_item_markers() -> None:
    """Bundle READMEs state the licence as a list item, often with a source note."""
    cases = {
        "- License: CC-BY-4.0 (dataset card)": "CC-BY-4.0",
        "- License: MIT (upstream `github.com/yiyihum/da-code`).": "MIT",
        "- License: Apache-2.0 (upstream repo LICENSE).": "Apache-2.0",
        "- License: `cc-by-nc-4.0` (dataset card)": "CC-BY-NC-4.0",
        "- License: CC-BY-NC-ND-4.0 (per the HF dataset card).": "CC-BY-NC-ND-4.0",
        "* License: MIT": "MIT",
        "+ License: MIT": "MIT",
        "- License: ODC-By-1.0 (dataset card)": "ODC-By-1.0",
        "- License: `odc-by` (HF dataset card)": "ODC-By-1.0",
        "- License: CC-BY-NC-SA-4.0 (per the dataset card).": "CC-BY-NC-SA-4.0",
        "- License: cdla-permissive-2.0": "CDLA-Permissive-2.0",
    }
    for line, expected in cases.items():
        readmes = {"README.md": f"# Bundle\n\n## Provenance\n\n{line}\n"}

        candidate = extract_license(readmes, {})

        assert candidate == LicenseCandidate(
            expected, "readme.heading.license:README.md"
        ), line


def test_marker_with_text_beyond_one_closed_note_is_not_a_match() -> None:
    """Only one id plus one closed note resolves; real lines that say more do not."""
    lines = (
        "- License: MIT (FeatBench benchmark); Apache 2.0 (Harbor adapter).",
        "- License: MIT (source README frontmatter). The source asks that the data not",
        "- License: MIT (both upstream sources; see the HF dataset's `ATTRIBUTION.md`/",
        "- License: Apache-2.0, no redistribution restriction; nothing gated.",
        "- License: MIT (code) (data differs)",
        "- License: MIT (see (the) card)",
        "- License: the dataset is CC-BY-NC-4.0",
    )
    for line in lines:
        readmes = {"README.md": f"{line}\n"}

        assert extract_license(readmes, {}) is None, line


def test_list_item_marker_conflicting_with_a_heading_marker_returns_none() -> None:
    """The list-item form joins the same conflict rule as every other marker."""
    readmes = {"README.md": "## License: MIT\n\n- License: CC-BY-4.0 (dataset card)\n"}

    assert extract_license(readmes, {}) is None


def test_list_item_marker_conflicting_with_a_license_file_returns_none() -> None:
    """A list-item marker never outvotes a LICENSE file that says otherwise."""
    readmes = {"README.md": "- License: Apache-2.0 (upstream repo LICENSE).\n"}
    license_files = {
        "LICENSE": (
            "Permission is hereby granted, free of charge, to any person "
            "obtaining a copy of this software.\n"
        )
    }

    assert extract_license(readmes, license_files) is None


def test_markdown_link_marker_keeps_its_target_when_a_note_follows() -> None:
    """A link target is not a source note, and a note after a link still strips."""
    for value in ("[MIT](LICENSE)", "[MIT](LICENSE) (upstream)"):
        readmes = {"README.md": f"- License: {value}\n"}

        candidate = extract_license(readmes, {})

        assert candidate is not None, value
        assert candidate.expression == "MIT", value


def test_note_that_names_a_license_is_not_a_match() -> None:
    """A source note may say where the id was read, never name a licence itself."""
    lines = (
        "- License: MIT (dual-licensed with GPL-3.0)",
        "- License: MIT (not MIT; see LICENSE)",
        "- License: Apache-2.0 (MIT-licensed code inside).",
        "- License: CC-BY-4.0 (code under the Apache License 2.0)",
    )
    for line in lines:
        readmes = {"README.md": f"{line}\n"}

        assert extract_license(readmes, {}) is None, line


def test_note_that_is_not_a_source_citation_is_not_a_match() -> None:
    """A note may only say where the id was read; a qualification is never dropped."""
    lines = (
        "- License: CC-BY-4.0 (non-commercial use only)",
        "- License: MIT (modified to forbid redistribution)",
        "- License: MIT (or a proprietary license)",
        "- License: MIT (see MIT-README.md)",
        "- License: `cc-by-nc-4.0` (declared on the dataset card, non-commercial use).",
    )
    for line in lines:
        readmes = {"README.md": f"{line}\n"}

        assert extract_license(readmes, {}) is None, line


def test_unbalanced_backticks_around_the_id_are_not_a_match() -> None:
    """One matching pair of backticks is a code span; anything else is malformed."""
    for value in ("`MIT", "MIT`", "``MIT``", "`MIT``", "`MIT` `"):
        readmes = {"README.md": f"- License: {value}\n"}

        assert extract_license(readmes, {}) is None, value


def test_an_oversized_marker_line_is_not_parsed_and_costs_linear_time() -> None:
    """A megabyte of padding in a marker or a table cell must not stall the read;
    the unread licence line still counts against the MIT beside it."""
    padding = " " * 1_000_000
    padded = f"License: x{padding}y\n| License | x{padding}y |\n"
    readmes = {"README.md": f"{padded}- License: MIT\n"}

    started = time.monotonic()
    candidate = extract_license(readmes, {})

    assert time.monotonic() - started < 2.0
    assert candidate is None


def test_code_span_in_a_note_must_cite_a_source_too() -> None:
    """A code span is a path or source words; it cannot smuggle in another licence."""
    lines = (
        "- License: MIT (upstream `GPL-3.0`)",
        "- License: MIT (dataset `CC-BY-NC`)",
        "- License: CC-BY-4.0 (`non-commercial`)",
    )
    for line in lines:
        assert extract_license({"README.md": f"{line}\n"}, {}) is None, line
    for line in (
        "- License: CC-BY-SA-4.0 (`data/futurehouse/lab-bench/LICENSE`)",
        "- License: MIT (upstream `LICENSE`)",
    ):
        assert extract_license({"README.md": f"{line}\n"}, {}) is not None, line


def test_note_text_outside_the_source_words_is_never_skipped() -> None:
    """Another script, a digit, a symbol or nothing at all is not a source citation."""
    lines = (
        "- License: MIT (仅供非商业用途)",
        "- License: MIT (только для исследований)",
        "- License: MIT (upstream, 仅供研究)",
        "- License: MIT (2024)",
        "- License: MIT (🚫)",
        "- License: MIT ()",
    )
    for line in lines:
        assert extract_license({"README.md": f"{line}\n"}, {}) is None, line


def test_a_path_span_must_point_at_a_readme_or_license_file() -> None:
    """A slash does not make a span a citation: it must end in an evidence file
    name or sit under a known host, with no licence id among its parts."""
    lines = (
        "- License: MIT (`non-commercial/research`)",
        "- License: MIT (`non.commercial/use`)",
        "- License: MIT (`GPL-3.0/LICENSE`)",
        "- License: MIT (`github.com/owner/GPL-3.0`)",
        "- License: MIT (`no resale/LICENSE`)",
    )
    for line in lines:
        assert extract_license({"README.md": f"{line}\n"}, {}) is None, line
    for line in (
        "- License: MIT (see `README.md`)",
        "- License: MIT (`upstream/repo/LICENSE.txt`)",
        "- License: MIT (upstream `huggingface.co/datasets/owner/name`)",
    ):
        assert extract_license({"README.md": f"{line}\n"}, {}) is not None, line


def test_a_symbol_inside_a_source_word_span_is_not_a_citation() -> None:
    """A code span is held to the same characters as the note around it."""
    for line in ("- License: MIT (`source🚫`)", "- License: MIT (`upstream ≠ data`)"):
        assert extract_license({"README.md": f"{line}\n"}, {}) is None, line


def test_an_unresolved_marker_beside_a_resolved_one_is_ambiguous() -> None:
    """A second licence line the extractor cannot read may contradict the first."""
    for second in (
        "- License: Proprietary",
        "- License: GPL-3.0 with exception",
        "License: see the data terms",
        "| License | research use only |",
    ):
        readmes = {"README.md": f"- License: MIT\n{second}\n"}
        assert extract_license(readmes, {}) is None, second
    split = {"README.md": "- License: MIT\n", "tasks/README.md": "- License: custom\n"}
    assert extract_license(split, {}) is None


def test_a_note_of_punctuation_alone_cites_nothing() -> None:
    """A note has to hold a source word or a locator; punctuation is neither."""
    for line in (
        "- License: MIT (-)",
        "- License: MIT (...)",
        "- License: MIT (`-`)",
        "- License: MIT (upstream `...`)",
    ):
        assert extract_license({"README.md": f"{line}\n"}, {}) is None, line
    listed = "- License: MIT (`a/LICENSE`, `b/LICENSE`)\n"
    assert extract_license({"README.md": listed}, {}) is not None


def test_an_oversized_marker_beside_a_resolved_one_is_ambiguous() -> None:
    """A licence line too long to read still counts as one that could not be read."""
    for long_line in (
        "- License: GPL-3.0" + " " * 500,
        "## License: GPL-3.0" + " " * 500,
        "| License | GPL-3.0" + " " * 500 + "|",
    ):
        readmes = {"README.md": f"- License: MIT\n{long_line}\n"}
        assert extract_license(readmes, {}) is None, long_line[:24]
    prose = {"README.md": "- License: MIT\n" + "x" * 600 + "\n"}
    assert extract_license(prose, {}) is not None


def test_a_locator_that_names_a_license_inside_a_part_is_not_a_citation() -> None:
    """An extension or a prefix around the id does not hide it; a longer word does."""
    for line in (
        "- License: MIT (see `github.com/org/GPL-3.0.txt`)",
        "- License: MIT (`docs/LICENSE-GPL-3.0/LICENSE`)",
        "- License: MIT (`github.com/org/repo-apache-2.0`)",
    ):
        assert extract_license({"README.md": f"{line}\n"}, {}) is None, line
    summit = "- License: MIT (upstream `github.com/summit-org/repo`)\n"
    assert extract_license({"README.md": summit}, {}) is not None


def test_a_marker_inside_a_fenced_block_is_an_example_not_a_declaration() -> None:
    """Fenced text shows what a licence line looks like; it declares nothing."""
    fenced = (
        "# Bundle\n\n```yaml\n- License: MIT\nlicense: mit\n| License | MIT |\n```\n"
    )
    assert extract_license({"README.md": fenced}, {}) is None
    tilde = "~~~\n- License: MIT\n```\n- License: MIT\n~~~\n"
    assert extract_license({"README.md": tilde}, {}) is None
    beside = "```\n- License: GPL-3.0\n```\n\n- License: MIT\n"
    assert extract_license({"README.md": beside}, {}) == LicenseCandidate(
        "MIT", "readme.heading.license:README.md"
    )


def test_a_fence_closes_only_on_a_bare_run_at_least_as_long() -> None:
    """A shorter run, or one carrying an info string, is still inside the block."""
    for readme in (
        "````markdown\n```yaml\n- License: MIT\n```\n- License: MIT\n````\n",
        "~~~~\n~~~\n- License: MIT\n~~~~\n",
        "```\n```python\n- License: MIT\n```\n",
    ):
        assert extract_license({"README.md": readme}, {}) is None, readme
    longer = "```\n- License: GPL-3.0\n`````\n- License: MIT\n"
    assert extract_license({"README.md": longer}, {}) is not None
