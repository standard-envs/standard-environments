"""The map from code to tests, on shapes taken from real merged diffs."""

import ast
import subprocess
from pathlib import Path

import pytest

from scripts import surface_map as sm

SOURCE = "services/api/src/ge_api/visibility.py"

# PR 1641, ports/storage.py: a property added to a protocol nothing yet calls.
STORAGE = (
    "class ObjectStorage(Protocol):\n"
    "    async def extract(self, digest, target):\n"
    '        """Unpack a stored archive into `target`."""\n'
    "        ...\n\n"
    "    async def exists(self, digest): ...\n"
)
STORAGE_ADDED = STORAGE.replace(
    "    async def exists",
    "    @property\n    def upload_concurrency(self):\n"
    '        """How many objects may be in flight."""\n'
    "        ...\n\n    async def exists",
)
# PR 1641, config.py: the default of an existing settings field moved.
SETTINGS = "class StorageSettings(BaseModel):\n    upload_concurrency: int = 32\n"
# 074e827a1, run_visibility.py: a private helper changed, its public callers did not.
VISIBILITY = (
    "def _task_graded_job_conditions(principal):\n"
    "    return [job_visible_to(principal)]\n\n\n"
    "def task_graded_run_count(principal):\n"
    "    return select(_task_graded_job_conditions(principal))\n"
)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (STORAGE, STORAGE_ADDED),
        ("UPLOAD = 8\n", "UPLOAD = 8\nDEFAULT_UPLOAD_CONCURRENCY = 32\n"),
        ("def f():\n    return 1\n", "def f():\n    # why\n    return 1\n"),
        (
            'def f():\n    """Old."""\n    return 1\n',
            'def f():\n    """New."""\n    return 1\n',
        ),
        ('__all__ = ["a"]\n', '__all__ = ["a", "b"]\n'),
        (None, "def brand_new():\n    return 1\n"),
        ("A = 1\n", "A = 1\n\n\nclass Col:\n    width: int\n"),
    ],
)
def test_added_code_and_comments_change_no_behaviour(
    before: str | None, after: str
) -> None:
    """New code nothing calls and edits a test cannot see select no tests."""
    assert sm.change_in(SOURCE, before, after).behaves_differently is False


def test_new_code_is_selected_for_a_test_whose_computed_import_is_unknown() -> None:
    """A computed loader can reach code a push adds, so the unknown importer is kept."""
    current = _map(
        {SOURCE: "def count(): ...\n"},
        {
            "services/api/tests/test_a.py": (
                "import importlib\nimportlib.import_module(resolve_target())\n"
            ),
        },
    )
    change = sm.change_in(
        SOURCE, "def count(): ...\n", "def count(): ...\n\ndef added():\n    return 1\n"
    )
    assert not change.behaves_differently
    assert _chosen(current, change) == {"services/api/tests/test_a.py"}


def test_a_comment_only_change_selects_no_unknown_importer() -> None:
    """An edit a test cannot see does not select every computed loader in its root."""
    current = _map(
        {SOURCE: "A = 1\n"},
        {
            "services/api/tests/test_a.py": (
                "import importlib\nimportlib.import_module(resolve_target())\n"
            ),
        },
    )
    change = sm.change_in(SOURCE, "A = 1\n", "# a note\nA = 1\n")
    assert not change.behaves_differently and not change.adds_code
    assert _chosen(current, change) == set()


def test_two_supports_with_the_same_stem_both_link() -> None:
    """A nested support.py must not overwrite the root one's imports."""
    current = _map(
        {
            "services/api/src/ge_api/one.py": "def one(): ...\n",
            "services/api/src/ge_api/two.py": "def two(): ...\n",
        },
        {
            "services/api/tests/support.py": "from ge_api.one import one\n",
            "services/api/tests/nested/support.py": "from ge_api.two import two\n",
            "services/api/tests/test_a.py": "import support\n",
        },
    )
    test = "services/api/tests/test_a.py"
    one = sm.Change("services/api/src/ge_api/one.py", frozenset({"one"}), True)
    two = sm.Change("services/api/src/ge_api/two.py", frozenset({"two"}), True)
    assert _chosen(current, one) == {test}
    assert _chosen(current, two) == {test}


def test_a_helper_name_is_looked_up_only_in_the_tests_own_root() -> None:
    """A support.py in cli/tests must not link an API test that imports support."""
    current = _map(
        {"services/api/src/ge_api/one.py": "def one(): ...\n"},
        {
            "services/api/tests/support.py": "VALUE = 1\n",
            "cli/tests/support.py": "from ge_api.one import one\n",
            "services/api/tests/test_a.py": "import support\n",
        },
    )
    change = sm.Change("services/api/src/ge_api/one.py", frozenset({"one"}), True)
    assert _chosen(current, change) == set()


def test_a_root_conftest_survives_a_nested_conftest_in_the_same_suite() -> None:
    """A nested conftest must not hide the root one's unresolved loader."""
    current = _map(
        {SOURCE: "def count(): ...\n"},
        {
            "services/api/tests/conftest.py": (
                "import importlib\nimportlib.import_module(resolve_target())\n"
            ),
            "services/api/tests/nested/conftest.py": "VALUE = 1\n",
            "services/api/tests/test_a.py": "def test_it(): ...\n",
        },
    )
    assert _chosen(current, _names("count")) == {"services/api/tests/test_a.py"}


def test_a_repository_scripts_change_selects_a_loader_only_cli_test() -> None:
    """A CLI test with only a computed loader can still reach repository scripts."""
    current = _map(
        {"scripts/first.py": "VALUE = 1\n"},
        {
            "cli/tests/test_a.py": (
                "import importlib\nimportlib.import_module(resolve_target())\n"
            ),
        },
    )
    change = sm.change_in("scripts/first.py", "VALUE = 1\n", "VALUE = 2\n")
    assert _chosen(current, change) == {"cli/tests/test_a.py"}


def test_a_scripts_change_selects_its_unknown_importer_test() -> None:
    """A test importing one scripts file is an unknown importer of another."""
    current = _map(
        {
            "scripts/first.py": "VALUE = 1\n",
            "scripts/second.py": "OTHER = 2\n",
            "cli/tests/test_a.py": (
                "from scripts import second\n"
                "import importlib\nimportlib.import_module(resolve_target())\n"
            ),
        },
        {},
    )
    change = sm.change_in("scripts/first.py", "VALUE = 1\n", "VALUE = 2\n")
    assert _chosen(current, change) == {"cli/tests/test_a.py"}


def test_an_api_scripts_change_selects_its_unknown_importer_test() -> None:
    """An API test importing one scripts file can reach another through a loader."""
    current = _map(
        {
            "services/api/scripts/first.py": "VALUE = 1\n",
            "services/api/scripts/second.py": "OTHER = 2\n",
            "services/api/tests/test_a.py": (
                "from services.api.scripts import second\n"
                "import importlib\nimportlib.import_module(resolve_target())\n"
            ),
        },
        {},
    )
    change = sm.change_in("services/api/scripts/first.py", "VALUE = 1\n", "VALUE = 2\n")
    assert _chosen(current, change) == {"services/api/tests/test_a.py"}


def test_a_changed_field_names_itself_and_its_class() -> None:
    """A route is matched by the class, since field names repeat across schemas."""
    change = sm.change_in(
        SOURCE,
        SETTINGS,
        SETTINGS.replace("= 32", "= Field(default=DEFAULT, gt=0)"),
    )
    assert change.names == {"upload_concurrency"}
    assert change.classes == {"StorageSettings"}
    assert change.fields == {"upload_concurrency"}


def test_a_field_added_to_an_existing_class_names_the_class() -> None:
    """A new field changes how the class is built, unlike a new method."""
    after = SETTINGS + "    chunk_bytes: int = 8\n"
    change = sm.change_in(SOURCE, SETTINGS, after)
    assert change.behaves_differently is True
    assert change.names == {"StorageSettings"}


def test_a_private_helper_reaches_the_public_functions_calling_it() -> None:
    """No other file names a private helper, so its callers carry the change."""
    change = sm.change_in(
        SOURCE,
        VISIBILITY,
        VISIBILITY.replace("[job_visible_to(principal)]", "[~replaced_by_retry()]"),
    )
    assert "task_graded_run_count" in change.names


def test_a_new_bare_statement_runs_at_import() -> None:
    """An added statement that binds nothing still runs for every importer."""
    assert sm.change_in(SOURCE, "A = 1\n", "A = 1\nprint(A)\n").behaves_differently


def test_a_new_function_with_a_generic_name_runs_nothing_at_import() -> None:
    """`main` names no code a test is about, but defining it is still only new code."""
    after = "A = 1\n\n\ndef main():\n    return A\n"
    assert not sm.change_in(SOURCE, "A = 1\n", after).behaves_differently


def test_literal_dynamic_import_resolves_its_importlib_alias() -> None:
    """A literal dynamic import remains discoverable when its callable is aliased."""
    module = ast.parse(
        "from importlib import import_module as load\n"
        "load('ge_api.routers.prompt_workspaces')\n"
    )
    assert "ge_api.routers.prompt_workspaces" in sm.imported(
        module, "ge_api.routers.jobs"
    )


def test_literal_find_spec_names_the_module_it_probes() -> None:
    """find_spec names its target, so the probing test maps to that module."""
    module = ast.parse(
        "import importlib.util\n"
        "importlib.util.find_spec('ge_api.routers.prompt_workspaces')\n"
    )
    assert "ge_api.routers.prompt_workspaces" in sm.imported(
        module, "ge_api.routers.jobs"
    )


def test_unresolved_dynamic_import_is_marked_as_unknown() -> None:
    """A computed loader target must not disappear from the import graph."""
    module = ast.parse("import importlib\nimportlib.import_module(resolve_target())\n")
    assert "<unresolved dynamic import>" in sm.imported(module, "ge_api.routers.jobs")


@pytest.mark.parametrize(
    "call",
    [
        "importlib.import_module('.child', package_name)",
        "importlib.import_module('.child', package=package_name)",
    ],
)
def test_relative_dynamic_import_with_computed_package_is_unknown(call: str) -> None:
    """A computed package cannot resolve a literal relative dynamic import."""
    module = ast.parse(f"import importlib\n{call}\n")

    assert sm.UNRESOLVED_DYNAMIC_IMPORT in sm.imported(module, "ge_api.routers.jobs")


@pytest.mark.parametrize(
    ("test_source", "support"),
    [
        (
            "import importlib\nimportlib.import_module(resolve_target())\n",
            {},
        ),
        (
            "from loader_support import load\n",
            {
                "services/api/tests/loader_support.py": (
                    "import importlib\nimportlib.import_module(resolve_target())\n"
                )
            },
        ),
        (
            "def test_it(): ...\n",
            {
                "services/api/tests/conftest.py": (
                    "import importlib\nimportlib.import_module(resolve_target())\n"
                )
            },
        ),
    ],
)
def test_unresolved_dynamic_import_widens_source_selection(
    test_source: str, support: dict[str, str]
) -> None:
    """Unknown loaders in tests and helpers select that test on source changes."""
    test = "services/api/tests/test_dynamic_loader.py"
    current = _map({SOURCE: "def count(): ...\n"}, {test: test_source, **support})
    assert _chosen(current, _names("count")) == {test}


def test_unresolved_dynamic_import_stays_in_its_source_roots() -> None:
    """Unknown loaders widen within their package, not across unrelated suites."""
    plugin_source = "packages/plugins/demo-plugin/src/demo_plugin/runner.py"
    plugin_test = "packages/plugins/demo-plugin/tests/test_dynamic_loader.py"
    current = _map(
        {SOURCE: "def count(): ...\n", plugin_source: "def run(): ...\n"},
        {
            plugin_test: (
                "import importlib\nimportlib.import_module(resolve_target())\n"
            )
        },
    )
    api_change = _names("count")
    plugin_change = sm.Change(
        plugin_source, frozenset({"run"}), behaves_differently=True
    )
    assert _chosen(current, api_change) == set()
    assert _chosen(current, plugin_change) == {plugin_test}


@pytest.mark.parametrize(
    ("test_import", "support"),
    [
        ("from ge_api.settings import StorageSettings\n", {}),
        (
            "from settings_support import StorageSettings\n",
            {
                "packages/plugins/demo-plugin/tests/settings_support.py": (
                    "from ge_api.settings import StorageSettings\n"
                )
            },
        ),
        (
            "def test_it(): ...\n",
            {
                "packages/plugins/demo-plugin/tests/conftest.py": (
                    "from ge_api.settings import StorageSettings\n"
                    "import importlib\n"
                    "importlib.import_module(resolve_target())\n"
                )
            },
        ),
    ],
)
def test_unresolved_import_keeps_imported_roots_when_named(
    test_import: str, support: dict[str, str]
) -> None:
    """Named static and helper imports still scope unresolved loaders."""
    imported = "services/api/src/ge_api/settings.py"
    changed = "services/api/src/ge_api/workspaces.py"
    test = "packages/plugins/demo-plugin/tests/test_settings.py"
    current = _map(
        {
            imported: "class StorageSettings: ...\n",
            changed: "def route(): ...\n",
        },
        {
            test: (
                test_import
                + "import importlib\n"
                + "importlib.import_module(resolve_target())\n"
            ),
            **support,
        },
    )
    change = sm.Change(changed, frozenset({"route"}), behaves_differently=True)

    assert current.links[test][imported] == "named"
    assert _chosen(current, change) == {test}


@pytest.mark.parametrize("text", ["def broken(:\n", None])
def test_a_file_that_cannot_be_compared_counts_as_changed(text: str | None) -> None:
    """A syntax error or a deletion selects tests instead of hiding the change."""
    assert sm.change_in(SOURCE, "A = 1\n", text).behaves_differently is True


def _map(sources: dict[str, str], tests: dict[str, str]) -> sm.SurfaceMap:
    """The map of a tree holding *sources* and *tests*."""
    files = {
        path: sm.extract(text, sm.package_of(path))
        for path, text in {**sources, **tests}.items()
    }
    return sm.build(files)


def _chosen(current: sm.SurfaceMap, change: sm.Change) -> set[str]:
    """The tests *change* selects from *current*."""
    return set(sm.select(current, [change])[change.path])


def _names(*names: str) -> sm.Change:
    """A behaviour change to `SOURCE` touching *names*."""
    return sm.Change(SOURCE, frozenset(names), behaves_differently=True)


def test_an_importing_test_must_mention_a_changed_name() -> None:
    """Importing a file to build a fixture is not being aimed at the changed code."""
    current = _map(
        {SOURCE: "def count(): ...\n"},
        {
            "services/api/tests/test_a.py": "from ge_api.visibility import count\n",
            "services/api/tests/test_b.py": "from ge_api import visibility\n",
        },
    )
    assert _chosen(current, _names("count")) == {"services/api/tests/test_a.py"}


def test_a_test_named_after_the_file_runs_whatever_it_mentions() -> None:
    """A file's own test is aimed at it even when it never spells the changed name."""
    test = "services/api/tests/test_visibility.py"
    current = _map({SOURCE: "def count(): ...\n"}, {test: "def test_it(): ...\n"})
    assert _chosen(current, _names("count")) == {test}


def test_a_test_is_aimed_only_at_its_three_rarest_links() -> None:
    """One test linking to many files is aimed at the few only it and others share."""
    modules = {
        f"services/api/src/ge_api/m{index}.py": "VALUE = 1\n" for index in range(5)
    }
    imports = "".join(f"from ge_api.m{index} import VALUE\n" for index in range(5))
    tests = {"services/api/tests/test_wide.py": imports}
    # m0 and m1 are also imported elsewhere, so they are the common links.
    tests["services/api/tests/test_common.py"] = (
        "from ge_api.m0 import VALUE\nfrom ge_api.m1 import VALUE\n"
    )
    current = _map(modules, tests)
    aimed = current.aimed()["services/api/tests/test_wide.py"]
    assert aimed == {
        "services/api/src/ge_api/m2.py",
        "services/api/src/ge_api/m3.py",
        "services/api/src/ge_api/m4.py",
    }


def test_a_file_most_tests_link_to_is_scaffolding_unless_a_test_is_named_for_it() -> (
    None
):
    """Config-style files are read by nearly every test and aimed at by few."""
    hub = "services/api/src/ge_api/settings.py"
    tests = {
        f"services/api/tests/test_t{index}.py": "from ge_api.settings import VALUE\n"
        for index in range(sm.SCAFFOLD)
    }
    tests["services/api/tests/test_settings.py"] = "def test_it(): ...\n"
    current = _map({hub: "VALUE = 1\n"}, tests)
    change = sm.Change(hub, frozenset({"VALUE"}), behaves_differently=True)
    assert _chosen(current, change) == {"services/api/tests/test_settings.py"}
    whole = sm.Change(hub, frozenset(), behaves_differently=True, whole=True)
    assert _chosen(current, whole) == {"services/api/tests/test_settings.py"}


def test_a_named_source_stays_in_aim_beside_three_rarer_links() -> None:
    """`test_leaderboard_model_groups.py` links to one rarer named table and two
    rarer imports while other tests import its named service."""
    table = "services/api/src/ge_api/db/tables/leaderboard_model_groups.py"
    usage = "services/api/src/ge_api/services/leaderboard_usage.py"
    schemas = "services/api/src/ge_api/leaderboard_model_schemas.py"
    service = "services/api/src/ge_api/services/leaderboard_model_groups.py"
    test = "services/api/tests/test_leaderboard_model_groups.py"
    caller = "services/api/tests/test_leaderboard_model_catalog.py"
    sources = dict.fromkeys((table, usage, schemas, service), "def page(): ...\n")
    tests = {
        test: (
            "from ge_api.leaderboard_model_schemas import page\n"
            "from ge_api.services.leaderboard_usage import page\n"
        ),
        caller: "from ge_api.services.leaderboard_model_groups import page\n",
    }
    current = _map(sources, tests)
    change = sm.Change(service, frozenset({"page"}), behaves_differently=True)
    assert current.aimed()[test] == frozenset({table, usage, schemas, service})
    assert _chosen(current, change) == {test, caller}


def test_a_test_importing_the_file_itself_runs_beside_three_rarer_links() -> None:
    """#2537: test_creation_image_policy.py imports gcp_runner and names its class, but
    three rarer links kept gcp_runner out of its aim, so #2484 merged untested."""
    rare = {f"services/api/src/ge_api/r{n}.py": "def page(): ...\n" for n in range(3)}
    rarer = "".join(f"from ge_api.r{n} import page\n" for n in range(3))
    direct = "services/api/tests/test_direct.py"
    common = {f"services/api/tests/test_{n}.py" for n in ("one", "two")}
    importing = "from ge_api.visibility import count\n"
    tests = {
        direct: rarer + importing,
        # test_quiet names nothing changed; test_helped imports the file via a helper.
        "services/api/tests/test_quiet.py": rarer + "from ge_api import visibility\n",
        "services/api/tests/test_helped.py": rarer
        + "from visibility_support import count\n",
        "services/api/tests/visibility_support.py": importing,
        **dict.fromkeys(common, importing),
    }
    current = _map({SOURCE: "def count(): ...\n", **rare}, tests)
    assert SOURCE not in current.aimed()[direct]
    assert _chosen(current, _names("count")) == {direct, *common}
    # A change that names nothing adds no importer outside the tests' aim.
    assert _chosen(current, _names()) == common


@pytest.mark.parametrize(("base", "moved"), [(None, ()), ("HEAD", (SOURCE,))])
def test_whole_file_change_selects_direct_importer_beyond_its_aim(
    monkeypatch: pytest.MonkeyPatch, base: str | None, moved: tuple[str, ...]
) -> None:
    """An unknown whole-file change can affect an importer outside its rarest links."""
    rare = {f"services/api/src/ge_api/r{n}.py": "VALUE = 1\n" for n in range(3)}
    imports = "".join(f"from ge_api.r{n} import VALUE\n" for n in range(3))
    test = "services/api/tests/test_consumer.py"
    common = "services/api/tests/test_other.py"
    importing = "from ge_api.visibility import count\n"
    current = _map(
        {SOURCE: "def count(): ...\n", **rare},
        {test: imports + importing, common: importing},
    )
    monkeypatch.setattr(sm, "read_facts", lambda *_: ({}, 0))
    monkeypatch.setattr(sm, "build", lambda *_: current)
    assert SOURCE not in current.aimed()[test]
    assert test in sm.pick(Path.cwd(), base, [SOURCE], moved).chosen[SOURCE]


def test_an_importer_leaves_the_fallback_when_no_test_is_aimed_at_the_file() -> None:
    """With no test aimed at the file, every test linking to it still runs, and so does
    the one importing it itself."""
    rare = {f"services/api/src/ge_api/r{n}.py": "def page(): ...\n" for n in range(3)}
    rarer = "".join(f"from ge_api.r{n} import page\n" for n in range(3))
    direct = "services/api/tests/test_direct.py"
    helped = "services/api/tests/test_helped.py"
    importing = "from ge_api.visibility import count\n"
    tests = {
        direct: rarer + importing,
        helped: rarer + "from visibility_support import count\n",
        "services/api/tests/visibility_support.py": importing,
    }
    current = _map({SOURCE: "def count(): ...\n", **rare}, tests)
    assert not any(SOURCE in aim for aim in current.aimed().values())
    assert _chosen(current, _names("count")) == {direct, helped}


def test_a_test_aimed_at_a_user_of_a_changed_name_runs_beside_the_files_own_test() -> (
    None
):
    """#3637: attempt_outcome.py had a test of its own, so the through-users rule never
    ran and the test aimed at the file calling the changed function merged red."""
    outcome = "packages/ge-core/src/ge_core/harbor/attempt_outcome.py"
    own = "packages/ge-core/tests/test_attempt_outcome.py"
    caller = "services/api/tests/test_cli_run_artifacts.py"
    current = _map(
        {
            outcome: "def collect_agent_model_call_evidence(trial_dir): ...\n",
            "services/api/src/ge_api/services/cli_run_import.py": (
                "def _validate_typed_call_source(artifact):\n"
                "    from ge_core.harbor.attempt_outcome import (\n"
                "        collect_agent_model_call_evidence,\n"
                "    )\n\n"
                "    return collect_agent_model_call_evidence(artifact.trial_dir)\n"
            ),
            # trials.py imports the file, not the changed name, so its test stays out.
            "services/api/src/ge_api/routers/trials.py": (
                "from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY\n\n\n"
                "async def list_trials(trial):\n"
                "    return trial.harbor_payload[ATTEMPT_OUTCOME_KEY]\n"
            ),
        },
        {
            own: "def test_it(): ...\n",
            caller: (
                "def test_admin_typed_call_binding_rejects_same_byte_symlink():\n"
                "    from ge_api.services.cli_run_import import (\n"
                "        _validate_typed_call_source,\n"
                "    )\n"
            ),
            "services/api/tests/test_trial_list.py": (
                "from ge_api.routers.trials import list_trials\n"
            ),
        },
    )
    change = sm.Change(
        outcome,
        frozenset({"collect_agent_model_call_evidence"}),
        behaves_differently=True,
    )
    chosen = sm.select(current, [change])[outcome]
    assert chosen == {own: "named", caller: "through-user"}


def test_an_import_of_a_shared_dotted_name_selects_only_the_file_it_links() -> None:
    """Two scripts named `run` share a dotted name, and a test importing `run` links to
    only one of them, so a change to the other neither selects it nor crashes."""
    first, second = "scripts/run.py", "cli/scripts/run.py"
    test = "cli/tests/test_launching.py"
    current = _map(
        {first: "def launch(): ...\n", second: "def launch(): ...\n"},
        {test: "from run import launch\n"},
    )
    linked = [path for path in (first, second) if path in current.links[test]]
    # The import resolves to exactly one of the two, so the other is unlinked.
    assert len(linked) == 1
    other = first if linked == [second] else second
    change = sm.Change(other, frozenset({"launch"}), behaves_differently=True)
    assert test not in _chosen(current, change)


def test_a_shared_name_import_is_no_import_of_the_file_a_helper_reaches() -> None:
    """`util` resolves to the second of two files sharing it, so a test importing `util`
    that reaches the first only through a helper is not one of the first's importers."""
    rare = {f"services/api/src/ge_api/r{n}.py": "def page(): ...\n" for n in range(3)}
    rarer = "".join(f"from ge_api.r{n} import page\n" for n in range(3))
    first, second = "cli/scripts/util.py", "packages/x/src/util.py"
    test, aimed = "cli/tests/test_launch.py", "cli/tests/test_launcher.py"
    current = _map(
        {first: "def launch(): ...\n", second: "def launch(): ...\n", **rare},
        {
            test: rarer + "from util import launch\nfrom util_support import launch\n",
            "cli/tests/util_support.py": "from scripts.util import launch\n",
            aimed: "from scripts.util import launch\n",
        },
    )
    # The helper links the test to the first file and its own import to the second.
    assert {first, second} <= current.links[test].keys()
    assert first not in current.aimed()[test]
    change = sm.Change(first, frozenset({"launch"}), behaves_differently=True)
    assert _chosen(current, change) == {aimed}


def test_a_changed_name_used_by_a_route_handler_runs_the_tests_calling_it() -> None:
    """074e827a1's shape: the fix is proven by a test calling the route."""
    router = "services/api/src/ge_api/routers/runs.py"
    current = _map(
        {
            SOURCE: "def task_graded_run_count(): ...\n",
            router: (
                "from ge_api.visibility import task_graded_run_count\n\n"
                "router = APIRouter()\n\n\n"
                '@router.get("/runs/{run_id}/rounds")\n'
                "def rounds(run_id):\n"
                "    return task_graded_run_count()\n"
            ),
        },
        {"services/api/tests/test_rounds_api.py": 'URL = "/runs/1/rounds"\n'},
    )
    assert _chosen(current, _names("task_graded_run_count")) == {
        "services/api/tests/test_rounds_api.py"
    }


@pytest.mark.parametrize(
    "call",
    [
        'URL = f"/runs/{run_id}/rounds"\n',
        'URL = f"{API}/runs/{run_id}/rounds"\n',
        'URL = "/runs/1/rounds"\n',
        'URL = "/runs/{run_id}/rounds"\n',
        'URL = f"/runs/{run_id}/rounds?limit=1"\n',
    ],
)
def test_a_route_with_an_id_in_the_middle_matches_how_tests_spell_it(call: str) -> None:
    """A route's key drops `{id}`, so a URL's own id has to be dropped to match it."""
    tokens = sm.extract(call, "")["paths"]
    assert "/runs/rounds" in tokens


def test_an_added_import_leaves_an_unchanged_bare_statement_alone() -> None:
    """A new import above a bare statement moves its position, not its behaviour."""
    change = sm.change_in(
        "scripts/a.py", 'import a\n\nprint("x")\n', 'import a\nimport b\n\nprint("x")\n'
    )
    assert not change.behaves_differently


def test_a_type_checking_block_changes_nothing() -> None:
    """An `if TYPE_CHECKING:` block never runs, so editing it runs no tests."""
    head = "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n"
    change = sm.change_in(
        "scripts/a.py", f"{head}    import a\n", f"{head}    import b\n"
    )
    assert not change.behaves_differently


def test_taking_a_name_from_another_module_names_it() -> None:
    """The same name imported from elsewhere is different code at every use."""
    change = sm.change_in(
        "scripts/a.py", "from a import thing\n", "from b import thing\n"
    )
    assert change.behaves_differently and change.names == {"thing"}


@pytest.mark.parametrize(
    "after",
    ["from a import (\n    other,\n    thing,\n)\n", "from a import other\n"],
)
def test_an_import_reformatted_or_dropped_changes_nothing(after: str) -> None:
    """A dropped import only matters where its use changed, which shows on its own."""
    change = sm.change_in("scripts/a.py", "from a import thing, other\n", after)
    assert not change.behaves_differently


def test_a_changed_constant_names_the_functions_using_it() -> None:
    """A test reaches a constant through the code reading it, as with a private one."""
    before = (
        "LIMIT = 1\n\n\ndef count():\n    return LIMIT\n\n\n"
        "def other():\n    return 2\n"
    )
    change = sm.change_in("scripts/a.py", before, before.replace("= 1", "= 2"))
    assert change.names == {"LIMIT", "count"}


def test_a_changed_constant_read_by_a_generic_method_names_its_class() -> None:
    """`run` says nothing about which code a test is about; its class does."""
    before = "LIMIT = 1\n\n\nclass Flow:\n    def run(self):\n        return LIMIT\n"
    change = sm.change_in("scripts/a.py", before, before.replace("= 1", "= 2"))
    assert change.names == {"LIMIT", "Flow"}


def test_a_changed_class_header_does_not_count_as_a_constant() -> None:
    """A new base changes the class itself, not every function that names it."""
    before = "class Flow:\n    pass\n\n\ndef build():\n    return Flow()\n"
    change = sm.change_in(
        "scripts/a.py", before, before.replace("Flow:", "Flow(Base):")
    )
    assert change.names == {"Flow"}


@pytest.mark.parametrize(
    "tail",
    [
        "def where():\n    return os.getcwd()\n",
        "HOME = os.environ\n",
        "class Spot(os.PathLike):\n    pass\n",
    ],
)
def test_a_dropped_import_the_file_still_uses_changes_behaviour(tail: str) -> None:
    """A name still in use now resolves to something else, or to nothing."""
    change = sm.change_in("scripts/a.py", f"import os\n\n{tail}", f"\n\n{tail}")
    assert change.behaves_differently and "os" in change.names


def test_deleting_a_module_of_only_imports_changes_behaviour() -> None:
    """A re-exporting `__init__.py` leaves its importers with nothing to import."""
    package = "services/api/src/ge_api/db/__init__.py"
    change = sm.change_in(package, "from .rows import R\n", None)
    assert change.behaves_differently and "R" in change.names


def test_a_head_route_is_a_route() -> None:
    """`routers/harnesses.py` serves HEAD handlers its tests call with `client.head`."""
    source = (
        'router = APIRouter(prefix="/harnesses")\n\n'
        '@router.head("/{name}/archive")\n'
        "async def source_archive_head(name): ...\n"
    )
    handlers = sm.extract(source, "ge_api.routers")["handlers"]
    assert handlers["source_archive_head"]["keys"] == ["/harnesses/archive"]


def test_a_route_handler_using_an_imported_alias_uses_the_original_name() -> None:
    """`routers/studio_control.py` imports `progress as studio_progress`."""
    source = (
        "from ge_core.control import progress as studio_progress\n\n"
        'router = APIRouter(prefix="/studio")\n\n'
        '@router.get("/status")\n'
        "async def status():\n    return studio_progress()\n"
    )
    uses = sm.extract(source, "ge_api.routers")["handlers"]["status"]["uses"]
    assert {"progress", "studio_progress"} <= set(uses)


def test_deleting_a_module_selects_every_test_still_importing_it() -> None:
    """Each of them now fails to collect, whether or not it is aimed at the module."""
    path = "services/api/src/ge_api/widget.py"
    tests = {
        "services/api/tests/test_widget.py": (
            "import ge_api.widget\n\nge_api.widget.Widget\n"
        ),
        "services/api/tests/test_other.py": "import ge_api.widget\n",
    }
    current = sm.build(
        {name: sm.extract(text, sm.package_of(name)) for name, text in tests.items()},
        [path],
    )
    change = sm.change_in(path, "class Widget:\n    pass\n", None)
    assert set(sm.select(current, [change])[path]) == set(tests)


def test_a_removed_package_re_export_changes_behaviour() -> None:
    """`from ge_core.models import TaskRecord` fails once the initializer drops it."""
    package = "packages/ge-core/src/ge_core/models/__init__.py"
    before = "from .rows import Row\nfrom .tasks import TaskRecord\n"
    change = sm.change_in(package, before, "from .rows import Row\n")
    assert change.behaves_differently and "TaskRecord" in change.names


def test_a_route_that_moved_still_selects_the_tests_calling_its_old_url() -> None:
    """The old URL now returns 404, and only the base version says who served it."""
    router = "services/api/src/ge_api/routers/authoring.py"
    caller = "services/api/tests/test_caller.py"
    before = (
        'router = APIRouter(prefix="/tasks")\n\n'
        '@router.get("/{task_id}/workspace")\n'
        "async def read_task_workspace(task_id): ...\n"
    )
    after = before.replace("/workspace", "/files")
    current = _map(
        {router: after},
        {caller: 'def test_it(client):\n    client.get(f"/tasks/{t}/workspace")\n'},
    )
    assert caller in _chosen(current, sm.change_in(router, before, after))


def test_every_copy_of_a_module_name_stays_a_source() -> None:
    """Baked copies of a script share its name; the graph draws a node for each."""
    first = "packages/plugins/x/evals/one/skills/y/scripts/tool.py"
    second = "packages/plugins/x/evals/two/skills/y/scripts/tool.py"
    assert {first, second} <= _map({first: "a = 1\n", second: "a = 1\n"}, {}).sources


@pytest.mark.parametrize(
    ("old_text", "new_text"),
    [
        ("/archive", "/download"),
        ('get("/versions/{version}/archive', 'post("/versions/{version}/archive'),
    ],
)
def test_a_moved_route_is_found_when_a_sibling_keeps_its_key(
    old_text: str, new_text: str
) -> None:
    """Two-segment keys repeat, so routes are compared whole before being reduced."""
    router = "services/api/src/ge_api/routers/harnesses.py"
    caller = "services/api/tests/test_caller.py"
    before = (
        'router = APIRouter(prefix="/harnesses")\n\n'
        '@router.get("/versions/{version}/archive")\n'
        "async def read_archive(version): ...\n\n"
        '@router.get("/versions/{version}/file")\n'
        "async def read_file(version): ...\n"
    )
    after = before.replace(old_text, new_text)

    def call(leaf: str) -> str:
        """A test calling one route under the shared key."""
        url = f"/harnesses/versions/{{v}}/{leaf}"
        return f'def test_it(client):\n    client.get(f"{url}")\n'

    rare = {f"services/api/src/ge_api/rare_{n}.py": "x = 1\n" for n in range(3)}
    imports = "".join(f"from ge_api import rare_{n}\n" for n in range(3))
    current = _map(
        {router: after, **rare},
        {
            caller: imports + call("archive"),
            "services/api/tests/test_one.py": call("file"),
            "services/api/tests/test_two.py": call("file"),
        },
    )
    assert router not in current.aimed()[caller]
    assert caller in _chosen(current, sm.change_in(router, before, after))


def test_swapping_registered_definitions_changes_behaviour() -> None:
    """A decorator runs where it is written, so route order picks the handler."""
    latest = '@router.get("/runs/latest")\ndef latest(): ...\n\n'
    one = '@router.get("/runs/{run_id}")\ndef one(run_id): ...\n\n'
    change = sm.change_in(SOURCE, latest + one, one + latest)
    assert change.behaves_differently and {"latest", "one"} <= change.names


def test_swapping_plain_definitions_changes_nothing() -> None:
    """Nothing runs when a plain function or a property is merely written elsewhere."""
    first = "@property\ndef first(self): ...\n\n"
    second = "def second(): ...\n\n"
    assert not sm.change_in(SOURCE, first + second, second + first).behaves_differently


def test_a_constant_behind_a_class_field_counts_as_changing_the_class() -> None:
    """A route naming the class serves the new default as surely as an edited field."""
    before = "LIMIT = 100\n\nclass Choices(Model):\n    limit: int = LIMIT\n"
    change = sm.change_in(SOURCE, before, before.replace("100", "200"))
    assert "Choices" in change.classes


def test_deleting_an_empty_module_changes_behaviour() -> None:
    """A test importing it now fails to collect, so it has to run."""
    assert sm.change_in("scripts/a.py", "# only a comment\n", None).behaves_differently


def test_a_changed_constant_reaches_the_constants_built_from_it() -> None:
    """`FINAL` is what a test reads; `BASE` is only how it is built."""
    before = "BASE = 1\nDERIVED = BASE + 1\nFINAL = DERIVED * 2\n"
    after = before.replace("BASE = 1", "BASE = 2")
    assert {"BASE", "DERIVED", "FINAL"} <= sm.change_in(SOURCE, before, after).names


def test_a_script_under_src_is_importable_by_its_bare_name() -> None:
    """The run-analysis tests put `src/scripts` on `sys.path` and `import ra_check`."""
    real = "packages/plugins/run-analysis/src/scripts/ra_check.py"
    assert sm.dotted_names(real) == ["ra_check", "scripts.ra_check"]


def test_a_module_under_a_plugin_include_folder_is_importable_from_that_folder() -> (
    None
):
    """alert-triage includes `src/graph`, which its tests put on `sys.path`, so an
    `import alert_triage.execute.pr_body` links to the file (nothing did before)."""
    plugin = "alert-triage"
    real = f"packages/plugins/{plugin}/src/graph/alert_triage/execute/pr_body.py"
    package = f"packages/plugins/{plugin}/src/graph/alert_triage/__init__.py"
    assert "alert_triage.execute.pr_body" in sm.dotted_names(real)
    assert "alert_triage" in sm.dotted_names(package)
    assert sm.dotted_names("packages/plugins/run-analysis/src/scripts/ra_check.py") == [
        "ra_check",
        "scripts.ra_check",
    ]


def test_reordering_statements_changes_behaviour() -> None:
    """`include_router` calls and model fields take effect in the order written."""
    before = "app.include_router(a)\napp.include_router(b)\n"
    after = "app.include_router(b)\napp.include_router(a)\n"
    assert sm.change_in(SOURCE, before, after).behaves_differently


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "def a():\n    return 1\n\n\ndef b():\n    return 2\n",
            "def b():\n    return 2\n\n\ndef a():\n    return 1\n",
        ),
        (
            "class A:\n    x: int\n\n\nclass B:\n    y: int\n",
            "class B:\n    y: int\n\n\nclass A:\n    x: int\n",
        ),
        ("import a\nimport b\n", "import b\nimport a\n"),
    ],
)
def test_reordering_definitions_changes_nothing(before: str, after: str) -> None:
    """Function, class and import order does not change what a test sees."""
    assert not sm.change_in(SOURCE, before, after).behaves_differently


def test_editing_a_property_getter_is_seen_beside_its_setter() -> None:
    """A setter repeats its getter's name; only the setter used to be compared."""
    before = (
        "class Endpoint:\n"
        "    @property\n    def sampling(self):\n        return self._s\n\n"
        "    @sampling.setter\n    def sampling(self, value):\n"
        "        self._s = value\n"
    )
    change = sm.change_in(SOURCE, before, before.replace("return self._s", "return 1"))
    assert change.behaves_differently and "sampling" in change.names


def test_editing_the_first_of_two_statements_binding_one_name_is_seen() -> None:
    """Two top-level loops over `item` are two statements, not one."""
    before = "for item in A:\n    first(item)\n\nfor item in B:\n    second(item)\n"
    change = sm.change_in(SOURCE, before, before.replace("first", "changed"))
    assert change.behaves_differently


@pytest.mark.parametrize(
    "added",
    [
        "    def __init__(self):\n        self.ready = True\n",
        "    def __enter__(self):\n        return self\n",
        "    @field_validator('name')\n    def clean(cls, value):\n        return 1\n",
    ],
)
def test_a_method_existing_code_reaches_unnamed_changes_its_class(added: str) -> None:
    """Python calls a dunder and a decorator registers a validator, with no caller."""
    before = "class Model(BaseModel):\n    name: str\n"
    change = sm.change_in(SOURCE, before, f"{before}\n{added}")
    assert change.behaves_differently
    assert "Model" in change.names and change.classes == {"Model"}


@pytest.mark.parametrize(
    "added",
    [
        "    def describe(self):\n        return 1\n",
        "    @staticmethod\n    def build():\n        return 1\n",
        "    @cached_property\n    def size(self):\n        return 1\n",
    ],
)
def test_a_new_method_nothing_existing_can_reach_changes_nothing(added: str) -> None:
    """Only a caller written in this change, or later, reaches these."""
    before = "class Model(BaseModel):\n    name: str\n"
    assert not sm.change_in(SOURCE, before, f"{before}\n{added}").behaves_differently


def test_each_router_in_a_file_keeps_its_own_prefix() -> None:
    """`routers/analyses.py`: one handler serves `/analyses` and `/round-analyses`."""
    source = (
        'router = APIRouter(prefix="/analyses")\n'
        'legacy_router: APIRouter = APIRouter(prefix="/round-analyses")\n\n'
        '@router.get("/{analysis_id}")\n'
        '@legacy_router.get("/{analysis_id}")\n'
        "async def read(analysis_id): ...\n\n"
        '@router.post("/{analysis_id}/operator-cancel")\n'
        "async def cancel(analysis_id): ...\n"
    )
    handlers = sm.extract(source, "ge_api.routers")["handlers"]
    assert handlers["read"]["keys"] == ["/analyses", "/round-analyses"]
    assert handlers["cancel"]["keys"] == ["/analyses/operator-cancel"]


def _chain() -> dict[str, str]:
    """A file imported through two hops, with tests at each distance chosen below."""
    return {
        "services/api/src/ge_api/base.py": "VALUE = 1\n",
        "services/api/src/ge_api/mid.py": "from ge_api.base import VALUE\n",
        "services/api/src/ge_api/top.py": "from ge_api.mid import VALUE\n",
    }


def test_a_file_no_test_links_to_selects_the_nearest_tests() -> None:
    """The search goes up one importer at a time and stops at the first with tests."""
    current = _map(
        _chain(),
        {
            "services/api/tests/test_mid.py": "from ge_api.mid import VALUE\n",
            "services/api/tests/test_top.py": "from ge_api.top import VALUE\n",
        },
    )
    change = sm.Change(
        "services/api/src/ge_api/base.py", frozenset(), behaves_differently=True
    )
    assert _chosen(current, change) == {"services/api/tests/test_mid.py"}


def test_a_nested_conftest_importing_the_file_runs_its_folder() -> None:
    """A conftest applies to its folder, which no test's imports would show."""
    folder = "services/worker/tests/flows"
    current = _map(
        {SOURCE: "VALUE = 1\n"},
        {
            f"{folder}/conftest.py": "from ge_api.visibility import VALUE\n",
            f"{folder}/test_flow.py": "def test_flow(): ...\n",
        },
    )
    assert _chosen(current, _names("VALUE")) == {folder}


def test_a_root_conftest_does_not_select_its_whole_suite() -> None:
    """Running a suite whole because its conftest imports a file is the old fan-out."""
    current = _map(
        {SOURCE: "VALUE = 1\n"},
        {
            "services/worker/tests/conftest.py": (
                "from ge_api.visibility import VALUE\n"
            ),
            "services/worker/tests/test_flow.py": "def test_flow(): ...\n",
        },
    )
    assert _chosen(current, _names("VALUE")) == set()


def test_a_changed_initializer_reaches_tests_importing_its_submodules() -> None:
    """Importing `pkg.mod` runs `pkg/__init__.py` first."""
    package = "services/api/src/ge_api/db/__init__.py"
    current = _map(
        {package: "READY = 1\n", "services/api/src/ge_api/db/rows.py": "R = 1\n"},
        {
            "services/api/tests/test_rows.py": "from ge_api.db.rows import R\n",
            "services/api/tests/test_other.py": "import json\n",
        },
    )
    change = sm.Change(package, frozenset({"READY"}), behaves_differently=True)
    assert _chosen(current, change) == {"services/api/tests/test_rows.py"}


def test_a_changed_initializer_reaches_a_test_importing_exactly_its_package() -> None:
    """`import pkg` runs `pkg/__init__.py` as much as `import pkg.mod` does."""
    package = "services/api/src/ge_api/db/__init__.py"
    current = _map(
        {package: "READY = 1\n", "services/api/src/ge_api/db/rows.py": "R = 1\n"},
        {
            "services/api/tests/test_rows.py": "from ge_api.db.rows import R\n",
            "services/api/tests/test_package.py": "import ge_api.db\n",
        },
    )
    change = sm.Change(package, frozenset({"READY"}), behaves_differently=True)
    assert "services/api/tests/test_package.py" in _chosen(current, change)


def test_a_new_initializer_selects_the_tests_importing_its_folder() -> None:
    """Existing tests of `pkg.mod` now run the new `pkg/__init__.py` first."""
    package = "services/api/src/ge_api/db/__init__.py"
    change = sm.change_in(package, None, "register()\n")
    assert change.behaves_differently
    current = _map(
        {package: "register()\n", "services/api/src/ge_api/db/rows.py": "R = 1\n"},
        {"services/api/tests/test_rows.py": "from ge_api.db.rows import R\n"},
    )
    assert _chosen(current, change) == {"services/api/tests/test_rows.py"}


def _commit(repo: Path, files: dict[str, str]) -> str:
    """Write *files* into *repo*, commit them and return the commit."""
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run(
        [*git, "-c", "commit.gpgsign=false", "commit", "-qm", "c"], check=True
    )
    done = [*git, "rev-parse", "HEAD"]
    return subprocess.run(
        done, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repository holding one source file and the test aimed at it."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


TEST = "services/api/tests/test_a.py"
IMPORTS = "from ge_api.visibility import count\n"


def test_only_python_files_are_sources() -> None:
    """A TypeScript or JSON file under `src/` has no imports for the map to read."""
    assert sm.is_source("web/src/data/analyses-client.ts") is False
    assert sm.is_source("services/api/src/ge_api/docs_seed/results.json") is False
    assert sm.is_source(SOURCE) is True


def test_a_moved_file_counts_as_changed_throughout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Moving a module changes the import path of everything using it."""
    facts = {
        SOURCE: sm.extract("def count(): ...\n", sm.package_of(SOURCE)),
        TEST: sm.extract(IMPORTS, sm.package_of(TEST)),
    }
    monkeypatch.setattr(sm, "cache_path", lambda tree: tree / ".git" / sm.MAP_NAME)
    monkeypatch.setattr(sm, "read_facts", lambda *_args: (facts, 0))
    monkeypatch.setattr(sm, "_show", lambda _tree, _rev, _path: "def count(): ...\n")
    picked = sm.pick(tmp_path, "BASE", [SOURCE], moved=[SOURCE])
    assert picked.chosen[SOURCE] == {TEST: "import"}
    assert sm.pick(tmp_path, "BASE", [SOURCE]).chosen[SOURCE] == {}


def test_a_rename_changes_both_its_old_and_new_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename's new name must join the changed paths, not only its old one."""

    class Done:
        """Stand in for a completed git read."""

        stdout = b"R\0old.py\0new.py\0"

    monkeypatch.setattr(sm.subprocess, "run", lambda *_args, **_kwargs: Done())
    _start, paths, moved = sm.changed_since(tmp_path, "base")
    assert paths == ["old.py", "new.py"]
    assert moved == ["new.py"]


def test_a_push_of_no_source_files_builds_no_map(tmp_path: Path) -> None:
    """A docs-only push asks git for nothing, even outside a repository."""
    picked = sm.pick(tmp_path, None, ["README.md"])
    assert (picked.changes, picked.chosen) == ([], {})


def test_a_tracked_symlink_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link can point at `/dev/zero`, and the graph hook runs on any branch."""
    (tmp_path / "services/api/src/ge_api").mkdir(parents=True)
    (tmp_path / SOURCE).write_text("A = 1\n")
    (tmp_path / "services/api/tests").mkdir(parents=True)
    (tmp_path / TEST).write_text(IMPORTS)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/linked.py").symlink_to(tmp_path / SOURCE)
    monkeypatch.setattr(
        sm, "_tracked", lambda _tree: [SOURCE, TEST, "scripts/linked.py"]
    )
    files, _parsed = sm.read_facts(tmp_path, tmp_path / ".git" / sm.MAP_NAME)
    assert "scripts/linked.py" not in files


def test_only_changed_files_are_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The map stays current on every push because unchanged text is reused."""
    (tmp_path / "services/api/src/ge_api").mkdir(parents=True)
    (tmp_path / SOURCE).write_text("A = 1\n")
    (tmp_path / "services/api/tests").mkdir(parents=True)
    (tmp_path / TEST).write_text(IMPORTS)
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(sm, "cache_path", lambda tree: tree / ".git" / sm.MAP_NAME)
    monkeypatch.setattr(sm, "_tracked", lambda _tree: [SOURCE, TEST])
    cache = tmp_path / ".git" / sm.MAP_NAME
    assert sm.read_facts(tmp_path, cache)[1] == 2
    assert sm.read_facts(tmp_path, cache)[1] == 0
    (tmp_path / SOURCE).write_text("A = 2\n")
    assert sm.read_facts(tmp_path, cache)[1] == 1


def test_the_picture_names_what_changed_chosen_and_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every push prints this, so a wrong selection can be read before it runs."""
    facts = {
        SOURCE: sm.extract(
            "def count():\n    return 3\n\n\ndef other():\n    return 2\n",
            sm.package_of(SOURCE),
        ),
        TEST: sm.extract(IMPORTS, sm.package_of(TEST)),
        "services/api/tests/test_b.py": sm.extract(
            "from ge_api.visibility import other\n",
            sm.package_of("services/api/tests/test_b.py"),
        ),
    }
    monkeypatch.setattr(sm, "cache_path", lambda tree: tree / ".git" / sm.MAP_NAME)
    monkeypatch.setattr(sm, "read_facts", lambda *_args: (facts, 0))
    monkeypatch.setattr(
        sm,
        "_show",
        lambda _tree, rev, _path: (
            "def count():\n    return 1\n\n\ndef other():\n    return 2\n"
            if rev == "BASE"
            else "def count():\n    return 3\n\n\ndef other():\n    return 2\n"
        ),
    )
    text = sm.explain(sm.pick(tmp_path, "BASE", [SOURCE]))
    assert f"{SOURCE}  [count]  -> 1 tests" in text
    assert f"import           {TEST}" in text
    assert "1 test files chosen in services/api/tests (1)" in text
    assert "1 tests only pass through this code: left out" in text


def test_a_damaged_cache_is_rebuilt(repo: Path) -> None:
    """A lost write costs a reparse and never a wrong map."""
    _commit(repo, {SOURCE: "A = 1\n", TEST: IMPORTS})
    cache = repo / ".git" / sm.MAP_NAME
    cache.write_text("{not json")
    files, parsed = sm.read_facts(repo, cache)
    assert (parsed, sorted(files)) == (2, sorted([SOURCE, TEST]))


def test_include_roots_come_from_the_tree_being_mapped(tmp_path) -> None:
    """The hook runs the root checkout's script on a worktree, so a manifest include the
    worktree adds names its modules while that tree is mapped (PR 1773 review)."""
    plugin = tmp_path / "packages" / "plugins" / "new-plugin"
    plugin.mkdir(parents=True)
    (plugin / "plugin.toml").write_text('[skill]\ninclude = ["src/agent"]\n')
    path = "packages/plugins/new-plugin/src/agent/new_agent/run.py"
    assert "new_agent.run" not in sm.dotted_names(path)
    with sm.mapping(tmp_path):
        assert "new_agent.run" in sm.dotted_names(path)
    assert "new_agent.run" not in sm.dotted_names(path)


def test_an_include_outside_src_still_names_its_modules(tmp_path) -> None:
    """A manifest may include any plugin folder, so one with no `src` or `scripts`
    segment still names its modules from that folder (PR 1773 review)."""
    plugin = tmp_path / "packages" / "plugins" / "new-plugin"
    plugin.mkdir(parents=True)
    (plugin / "plugin.toml").write_text('[skill]\ninclude = ["agent"]\n')
    with sm.mapping(tmp_path):
        assert sm.dotted_names(
            "packages/plugins/new-plugin/agent/new_agent/run.py"
        ) == ["new_agent.run"]
