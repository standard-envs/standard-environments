"""infra/terraform-roots.toml, scripts/terraform_roots.py and terraform_apply_root.sh:
every Terraform root is applied by Deploy or exempt with a reason."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from test_release_helpers_script import _api, _github, _last

ROOT = Path(__file__).resolve().parents[3]
APPLY = ROOT / "scripts" / "terraform_apply_root.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"


def _roots():
    """Load scripts/terraform_roots.py by path."""
    spec = importlib.util.spec_from_file_location(
        "terraform_roots", ROOT / "scripts" / "terraform_roots.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write(base: Path, files: dict[str, str]) -> Path:
    """Write each relative path's text under *base* and return *base*."""
    for path, text in files.items():
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return base


REGISTRY_TWO = """
[[roots]]
path = "infra/app"
job = "terraform"

[[roots]]
path = "infra/app/bootstrap"
exempt = "one-time state bucket on local state"
"""


def _repo(tmp_path: Path, registry: str = REGISTRY_TWO, **extra: str) -> Path:
    """A repo with one module, one applied root and one exempt root."""
    files = {
        "infra/terraform-roots.toml": registry,
        "infra/app/main.tf": 'module "db" {\n  source = "../modules/db"\n}\n',
        "infra/app/bootstrap/main.tf": 'resource "x" "y" {}\n',
        "infra/modules/db/main.tf": 'resource "x" "z" {}\n',
    }
    files.update(extra)
    return _write(tmp_path, files)


def test_this_repository_registers_every_root_it_has() -> None:
    """This repository's registry names every root and passes every check."""
    assert _roots().problems(ROOT) == []


def test_deploy_applies_the_live_roots_in_registry_order() -> None:
    """Deploy's terraform job gets control-plane/dev, then gcpbatch."""
    assert _roots().deployed(ROOT) == ["infra/control-plane/dev", "infra/gcpbatch"]


def test_a_module_is_not_a_root_and_registered_roots_pass(tmp_path: Path) -> None:
    """A directory another uses as a module is no root; named roots pass."""
    roots = _roots()
    repo = _repo(tmp_path)

    assert roots.find_roots(repo) == {"infra/app", "infra/app/bootstrap"}
    assert roots.problems(repo) == []


def test_an_unregistered_root_is_refused(tmp_path: Path) -> None:
    """A root the registry does not name is refused."""
    repo = _repo(tmp_path, **{"infra/new/main.tf": 'resource "x" "n" {}\n'})

    assert _roots().problems(repo) == [
        "infra/new is a Terraform root that infra/terraform-roots.toml does not name"
    ]


def test_an_entry_for_a_missing_root_is_refused(tmp_path: Path) -> None:
    """A registry entry whose path is not a root is refused."""
    registry = REGISTRY_TWO + '\n[[roots]]\npath = "infra/gone"\njob = "terraform"\n'

    assert _roots().problems(_repo(tmp_path, registry)) == [
        "infra/gone is in infra/terraform-roots.toml but is not a Terraform root"
    ]


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ('job = "terraform"\nexempt = "both"', "names both a job and exempt"),
        ("", "names neither a job nor exempt with its reason"),
        ('exempt = "  "', "names neither a job nor exempt with its reason"),
        ('job = "nightly"', "names job nightly, which does not apply it"),
        ('job = "build"', "names job build, which does not apply it"),
        ('job = "gateway"', "names job gateway, which does not apply it"),
    ],
)
def test_each_entry_is_applied_by_a_deploy_job_or_exempt_with_a_reason(
    tmp_path: Path, entry: str, problem: str
) -> None:
    """Each entry names a job that applies it, or only an exemption reason."""
    registry = (
        f'[[roots]]\npath = "infra/app"\n{entry}\n\n'
        '[[roots]]\npath = "infra/app/bootstrap"\nexempt = "one-time"\n'
    )
    repo = _repo(tmp_path, registry)
    _write(repo, {".github/workflows/deploy.yml": DEPLOY})

    assert _roots().problems(repo) == [f"infra/app {problem}"]


#: A deploy.yml with the registry's job, a job that applies no root, and a job that
#: applies one fixed root through its TF_ROOT.
DEPLOY = """
jobs:
  terraform:
    steps:
      - run: |
          uv run python scripts/terraform_roots.py deploy > roots.txt
          while read -r root; do
            scripts/terraform_apply_root.sh "$root" < /dev/null
          done < roots.txt
  build: {}
  gateway:
    env: {TF_ROOT: infra/other}
    steps:
      - run: terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan
"""


@pytest.mark.parametrize(
    ("job", "deploy"),
    [
        ("terraform", DEPLOY.replace('"$root" <', '--check "$root" <')),
        ("terraform", DEPLOY.replace("terraform_roots.py deploy", "true")),
        (
            "terraform",
            DEPLOY.replace("    scripts/terraform", "    # scripts/terraform"),
        ),
        ("gateway", DEPLOY.replace(" apply -input", " plan -input")),
        # A mention of apply that runs none.
        (
            "gateway",
            DEPLOY.replace('terraform -chdir="$TF_ROOT" apply', "echo terraform apply"),
        ),
        (
            "terraform",
            DEPLOY.replace(
                'root.sh "$root"', 'root.sh \\\n              --check "$root"'
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                "      - run: terraform", "      - if: false\n        run: terraform"
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          cat <<'EOF' > later.sh\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          EOF",
            ),
        ),
        # A registry listing that feeds no apply: discarded, or read from another file.
        (
            "terraform",
            DEPLOY.replace("deploy > roots.txt", "deploy > /dev/null").replace(
                'root.sh "$root"', "root.sh infra/app"
            ),
        ),
        ("terraform", DEPLOY.replace("done < roots.txt", "done < old-roots.txt")),
        # The listing read by a command that is not the loop applying each root.
        (
            "terraform",
            DEPLOY.replace("done < roots.txt", "done < old-roots.txt").replace(
                "          while", "          cat < roots.txt\n          while"
            ),
        ),
        (
            "terraform",
            DEPLOY.replace(
                "uv run python scripts/terraform_roots.py deploy",
                "echo ignored # terraform_roots.py deploy",
            ),
        ),
        ("terraform", DEPLOY.replace('"$root" <', '"$root" --check <')),
        ("gateway", DEPLOY.replace("  gateway:\n", "  gateway:\n    if: false\n")),
        (
            "gateway",
            DEPLOY.replace(
                "      - run: terraform",
                "      - if: ${{false}}\n        run: terraform",
            ),
        ),
        # Bash closes `<<EOF` only on an exact `EOF` line, so ` EOF` is still body.
        (
            "terraform",
            DEPLOY.replace(
                "          uv run",
                "          cat <<'EOF' > later.sh\n           EOF\n          uv run",
                1,
            ).replace("done < roots.txt", "done < roots.txt\n          EOF"),
        ),
        # The loop reads `root` but applies another variable.
        ("terraform", DEPLOY.replace('root.sh "$root"', 'root.sh "$other"')),
        # `root` is read's prompt, not a variable it sets.
        ("terraform", DEPLOY.replace("read -r root;", "read -p root -r line;")),
        ("terraform", DEPLOY.replace("read -r root;", "read -p 'a root' -r line;")),
        # A `read` whose input is another file or descriptor never reads the listing.
        ("terraform", DEPLOY.replace("read -r root;", "read -r < /dev/null root;")),
        ("terraform", DEPLOY.replace("read -r root;", "read -r -u 3 root;")),
        # `-n`, `-N` and a `-d` other than newline read part of a line, or (`''`) none.
        ("terraform", DEPLOY.replace("read -r root;", "read -r -n 3 root;")),
        ("terraform", DEPLOY.replace("read -r root;", "read -r -d / root;")),
        ("terraform", DEPLOY.replace("read -r root;", "read -r -d '' root;")),
        # `<<E'OF'` closes on `EOF`, so an `E` line is still body.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          cat <<E'OF' > later.sh\n          E\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          EOF",
            ),
        ),
        # `<<123` is a heredoc too, so its body is data.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          cat <<123 > later.sh\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          123",
            ),
        ),
        # `<<END-MARKER` closes only on `END-MARKER`, so an `END` line is still body.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          cat <<END-MARKER > later.sh\n          END\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          END-MARKER",
            ),
        ),
        # An apply line inside a quoted string that spans lines is text.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                '      - run: |\n          echo "later:\n'
                '          terraform -chdir=$TF_ROOT apply gateway.tfplan\n          "',
            ),
        ),
        # A quoted `((` is text, so the `<<EOF` after it still opens a heredoc.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          printf '%s\\n' '(('; cat <<EOF > later.sh\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          EOF",
            ),
        ),
        # A closed `$((...))` with nested parentheses leaves the `<<EOF` a heredoc.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          echo $(( ((1) + 2) + 3 )); cat <<EOF > x\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          EOF",
            ),
        ),
        # Bash reads the bodies of two heredocs on one line in turn, so the apply in
        # the second body is text too.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          cat <<A; cat <<B > x\n"
                "          a\n          A\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          B",
            ),
        ),
        # A `#` glued to a substitution's `)` or an escaped `;` is part of the word,
        # so the `<<EOF` after it opens a heredoc and the `'` opens a string.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          echo $(date)#<<EOF > x\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          EOF",
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          printf '%s' \\;#'\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          '",
            ),
        ),
        # `2 <` passes `2` to read and replaces its input; only `2<` is a descriptor.
        ("terraform", DEPLOY.replace("read -r root;", "read -r root 2 < /dev/null;")),
        # `<<$'é'` closes on `é` as written, so a mis-decoded `Ã©` line is still body.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          cat <<$'é' > x\n          Ã©\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          é",
            ),
        ),
        # `-a` puts every word in its array, so `root` stays empty.
        ("terraform", DEPLOY.replace("read -r root;", "read -ra roots root;")),
        # Bash fills only the last `-a` array.
        (
            "terraform",
            DEPLOY.replace("read -r root;", "read -r -a first -a second;").replace(
                '"$root" <', '"${first[0]}" <'
            ),
        ),
        # `-n 9` stops at the ninth character of `infra/app`, before its newline.
        ("terraform", DEPLOY.replace("read -r root;", "read -r -n 9 root;")),
        # Bash gives a one-word root to the first name, so `root` stays empty.
        ("terraform", DEPLOY.replace("read -r root;", "read -r a root;")),
        # `${root%/*}` passes a different root.
        ("terraform", DEPLOY.replace('"$root" <', '"${root%/*}" <')),
        # A `;` in quotes or in `${...}` ends no command.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                '      - run: echo "true; terraform -chdir=x apply gateway.tfplan"',
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: echo ${x:-; terraform -chdir=x apply gateway.tfplan}",
            ),
        ),
        # A `#` glued to `<(...)` is part of its word, so the `'` opens a string.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          printf '%s' <(true)#'\n"
                '          terraform -chdir="$TF_ROOT" apply gateway.tfplan\n'
                "          '",
            ),
        ),
        # `-N` reads its count past the newline, so a root runs into the next.
        ("terraform", DEPLOY.replace("read -r root;", "read -r -N 4096 root;")),
        # `IFS=/` splits `infra/app`, so `${roots[0]}` holds only `infra`.
        (
            "terraform",
            DEPLOY.replace("read -r root;", "IFS=/ read -ra roots;").replace(
                '"$root" <', '"${roots[0]}" <'
            ),
        ),
        # An assignment after `IFS=/` leaves it in force, so this splits the same.
        (
            "terraform",
            DEPLOY.replace("read -r root;", "IFS=/ LC_ALL=C read -ra roots;").replace(
                '"$root" <', '"${roots[0]}" <'
            ),
        ),
        # Inside `[[ ... ]]`, `&&` joins tests, so the apply there is a string.
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply -input=false '
                "gateway.tfplan",
                "      - run: |\n          [[ -x scripts/terraform_apply_root.sh && "
                "scripts/terraform_apply_root.sh ]]",
            ),
        ),
    ],
    ids=[
        "check-only",
        "no-registry-loop",
        "commented-out",
        "plan-only",
        "echo-only",
        "check-on-continuation",
        "step-off",
        "in-heredoc",
        "listing-discarded",
        "listing-unread",
        "listing-read-elsewhere",
        "listing-in-comment",
        "check-after-root",
        "job-off",
        "step-off-unspaced",
        "in-heredoc-indented-marker",
        "applies-another-variable",
        "applies-read-prompt",
        "applies-quoted-read-prompt",
        "read-from-another-file",
        "read-from-another-descriptor",
        "read-part-by-count",
        "read-part-by-delimiter",
        "read-to-nul-delimiter",
        "partly-quoted-heredoc-marker",
        "numeric-heredoc-marker",
        "hyphenated-heredoc-marker",
        "in-multiline-string",
        "after-quoted-parens",
        "after-nested-arithmetic",
        "in-second-heredoc",
        "comment-glued-to-substitution",
        "comment-glued-to-escape",
        "read-word-before-redirect",
        "non-ascii-marker",
        "array-read-with-other-name",
        "earlier-array-read",
        "read-count-equal-to-root",
        "applies-second-read-name",
        "applies-modified-root",
        "apply-after-quoted-semicolon",
        "apply-in-expansion",
        "comment-glued-to-process-substitution",
        "read-whole-count",
        "array-read-split-at-slash",
        "array-read-split-at-slash-before-assignment",
        "apply-inside-test",
    ],
)
def test_a_job_whose_apply_steps_were_removed_applies_nothing(
    tmp_path: Path, job: str, deploy: str
) -> None:
    """A job named for a root passed with no apply step, so a root could stay
    registered while nothing applied it."""
    path = "infra/other" if job == "gateway" else "infra/app"
    registry = (
        '[[roots]]\npath = "infra/app"\njob = "terraform"\n\n'
        '[[roots]]\npath = "infra/app/bootstrap"\nexempt = "one-time"\n'
    )
    files = {".github/workflows/deploy.yml": deploy}
    if job == "gateway":
        registry += f'\n[[roots]]\npath = "{path}"\njob = "gateway"\n'
        files[f"{path}/main.tf"] = 'resource "x" "o" {}\n'
    repo = _write(_repo(tmp_path, registry), files)

    assert _roots().problems(repo) == [
        f"{path} names job {job}, which does not apply it"
    ]


def test_a_job_with_its_own_fixed_root_may_apply_that_root(tmp_path: Path) -> None:
    """A job whose TF_ROOT is the entry's path may be that entry's job."""
    registry = REGISTRY_TWO.replace('job = "terraform"', 'job = "gateway"')
    repo = _repo(tmp_path, registry)
    _write(repo, {".github/workflows/deploy.yml": DEPLOY.replace("other", "app")})

    assert _roots().problems(repo) == []


@pytest.mark.parametrize(
    "run",
    [
        'cd . && terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'true; terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'false || terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        '|\n          if true; then terraform -chdir="$TF_ROOT" apply x.tfplan; fi',
        "|\n          case a in\n"
        '            a|b) terraform -chdir="$TF_ROOT" apply x.tfplan ;;\n'
        "          esac",
        # `]]` ends the test, so the `&&` after it joins a command.
        "|\n          [[ -n x ]] && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A `]]` right after a grouping `)` closes the test too.
        "|\n          [[ ( x )]] && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
    ],
    ids=[
        "after-and",
        "after-semicolon",
        "after-or",
        "after-then",
        "in-case-pattern",
        "after-closed-test",
        "after-grouped-test",
    ],
)
def test_an_apply_joined_to_another_command_applies(tmp_path: Path, run: str) -> None:
    """Bash runs each command a `;`, `&&`, `||`, `then` or case pattern starts, so an
    apply there is the job's."""
    deploy = DEPLOY.replace("other", "app").replace(
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan', run
    )
    registry = REGISTRY_TWO.replace('job = "terraform"', 'job = "gateway"')
    repo = _write(_repo(tmp_path, registry), {".github/workflows/deploy.yml": deploy})

    assert _roots().problems(repo) == []


@pytest.mark.parametrize(
    "pipe",
    ["deploy | while read -r root; do", "deploy |\n          while read -r root; do"],
    ids=["same-line", "next-line"],
)
def test_a_listing_piped_into_the_apply_loop_applies_each_root(
    tmp_path: Path, pipe: str
) -> None:
    """Bash continues a line ending in `|` onto the next, so the loop opener may
    follow the piped listing on its own line."""
    deploy = DEPLOY.replace(
        "deploy > roots.txt\n          while read -r root; do", pipe
    ).replace("done < roots.txt", "done")
    repo = _write(
        _repo(tmp_path, REGISTRY_TWO), {".github/workflows/deploy.yml": deploy}
    )

    assert _roots().problems(repo) == []


@pytest.mark.parametrize(
    ("opener", "applied"),
    [
        ("while read -r root; do read -r skip < /dev/null", "$root"),
        ('while read -r "root"; do', "$root"),
        ("while read -r; do", "$REPLY"),
        # `-pRoot` carries its prompt, so `root` is the variable.
        ("while read -r -pRoot root; do", "$root"),
        # A redirection and its operand come before the variable, not after it.
        ("while read -r <&0 root; do", "$root"),
        # `read` assigns an array element the same way.
        ("while read -r roots[0]; do", "${roots[0]}"),
        # A descriptor touching its `<` redirects that descriptor, not the input.
        ("while read -r root 2</dev/null; do", "$root"),
        # A newline delimiter reads whole lines, the same as no `-d`.
        ("while read -r -d $'\\n' root; do", "$root"),
        # `-a` fills an array from index 0, so its first element is the root.
        ("while read -ra roots; do", "${roots[0]}"),
        # `-n` stops at the newline first when every listed root is shorter.
        ("while read -r -n 4096 root; do", "$root"),
        ("while read -r -n 10 root; do", "$root"),
        ("while read -r -a first -a second; do", "${second[0]}"),
    ],
    ids=[
        "first-read",
        "quoted-name",
        "implicit-reply",
        "attached-prompt",
        "redirect-first",
        "array-element",
        "descriptor-redirect",
        "explicit-newline-delimiter",
        "array-read",
        "read-count-longer-than-roots",
        "read-count-just-longer-than-roots",
        "last-array-read",
    ],
)
def test_the_loops_read_sets_its_root(
    tmp_path: Path, opener: str, applied: str
) -> None:
    """The loop's own `read` names the root as bash reads its words: the first `read`
    on the line, quotes removed, and `REPLY` when it names none."""
    deploy = DEPLOY.replace("while read -r root; do", opener).replace(
        '"$root" <', f'"{applied}" <'
    )
    repo = _write(_repo(tmp_path), {".github/workflows/deploy.yml": deploy})

    assert _roots().problems(repo) == []


@pytest.mark.parametrize(
    ("marker", "line"),
    [
        ("$'\\c?'", "\x1f"),
        ("$'\\c?'", "\x7f"),
        ("$'\\x01'", "\x01"),
        ("'a\x7fb'", "a\x7fb"),
        ("a\x01'b'", "a\x01b"),
    ],
    ids=["control-del", "control-del-line", "hex-ctlesc", "quoted-del", "part-quoted"],
)
def test_a_quoted_marker_with_a_bash_quote_byte_closes_on_no_line(
    marker: str, line: str
) -> None:
    """Bash 5.3 keeps `\\x01` and `\\x7f` in a quoted marker, so the rest is body."""
    run = f"cat <<{marker} > later.sh\n{line}\nterraform apply plan\n"

    assert _roots()._commands(run) == [f"cat <<{marker} > later.sh"]


def test_an_unquoted_marker_with_a_bash_quote_byte_closes_on_its_line() -> None:
    """An unquoted marker keeps its bytes as written, so its own line closes it."""
    run = "cat <<a\x01b > later.sh\na\x01b\nterraform apply plan\n"

    assert _roots()._commands(run)[1] == "terraform apply plan"


@pytest.mark.parametrize(
    ("opener", "applied", "applies"),
    [
        ("while read -r root; do", "$root", True),
        ("while read -ra roots; do", "${roots[0]}", False),
        ("while read -r root rest; do", "$root", False),
        # An empty IFS splits nothing, so the array and the first name hold it whole.
        ("while IFS= read -ra roots; do", "${roots[0]}", True),
        ("while IFS= read -r root rest; do", "$root", True),
        # `$IFS` is the shell's own value, unknown here, so it may split the root.
        ("while IFS=$IFS read -ra roots; do", "${roots[0]}", False),
    ],
    ids=[
        "lone-name",
        "array-read",
        "first-of-two-names",
        "array-read-empty-ifs",
        "first-of-two-names-empty-ifs",
        "array-read-expanded-ifs",
    ],
)
def test_a_root_split_by_ifs_is_whole_only_in_a_lone_name(
    tmp_path: Path, opener: str, applied: str, applies: bool
) -> None:
    """Bash splits a line at IFS characters, so only a lone name reads a root
    holding one whole."""
    registry = (
        REGISTRY_TWO + '\n[[roots]]\npath = "infra/app config"\njob = "terraform"\n'
    )
    deploy = DEPLOY.replace("while read -r root; do", opener).replace(
        '"$root" <', f'"{applied}" <'
    )
    files = {
        ".github/workflows/deploy.yml": deploy,
        "infra/app config/main.tf": 'resource "x" "s" {}\n',
    }
    repo = _write(_repo(tmp_path, registry), files)

    assert _roots().problems(repo) == (
        []
        if applies
        else [
            f"{path} names job terraform, which does not apply it"
            for path in ("infra/app", "infra/app config")
        ]
    )


@pytest.mark.parametrize(
    "line",
    [
        'echo "<<EOF"',
        "echo 'a <<-EOF'",
        "true  # writes <<EOF later",
        "cat <<-EOF > notes\n          \tnote\n          \tEOF",
        "cat <<END-MARKER > notes\n          note\n          END-MARKER",
        # A quoted heredoc keeps its backslash-newline, so the next line closes it.
        "cat <<'EOF' > notes\n          note \\\n          EOF",
        # An unquoted one joins them, so the first `EOF` is body and the second closes.
        "cat <<EOF > notes\n          note \\\n          EOF\n          EOF",
        # `<<\EOF` quotes `EOF`, and `<<''` closes on an empty line.
        "cat <<\\EOF > notes\n          note \\\n          EOF",
        "cat <<'' > notes\n          note\n",
        # An arithmetic shift opens no heredoc, whatever its operand.
        "echo $((1<<2))",
        "echo $((x << y)); (( n << bits ))",
        # A command substitution quotes on its own, so its `'"'` closes no string.
        'echo "$(printf %s \'"\')"',
        # A `$((` spanning lines keeps `<<` a shift on its later lines.
        "echo $((\n          1 << 2\n          ))",
        # A heredoc inside `$(...)` ends at its own marker, before the `)`.
        "x=$(cat <<EOF\n          it's\n          EOF\n          )",
        # A `#` starting a word after an operator opens a comment, as after a space.
        "echo hi;# it's",
        "true|# <<EOF",
    ],
    ids=[
        "double-quoted",
        "single-quoted",
        "in-comment",
        "tab-indented-close",
        "hyphenated-marker",
        "quoted-body-ends-in-backslash",
        "unquoted-body-continues",
        "backslash-marker",
        "empty-quoted-marker",
        "arithmetic-shift",
        "arithmetic-variable-shift",
        "quote-in-substitution",
        "multiline-arithmetic-shift",
        "heredoc-in-substitution",
        "comment-after-semicolon",
        "comment-after-pipe",
    ],
)
def test_a_heredoc_marker_inside_quotes_or_a_comment_hides_no_apply(
    tmp_path: Path, line: str
) -> None:
    """Only an unquoted `<<` outside a comment opens a heredoc whose body is skipped."""
    deploy = DEPLOY.replace(
        "          uv run", f"          {line}\n          uv run", 1
    )
    repo = _write(_repo(tmp_path), {".github/workflows/deploy.yml": deploy})

    assert _roots().problems(repo) == []


#: The gateway job since PR 3040: no TF_ROOT in its env, set by a step that plans the
#: merge's own archived tree.
EXPORTING = """
jobs:
  gateway:
    steps:
      - run: echo "TF_ROOT=$RUNNER_TEMP/target/infra/app" >> "$GITHUB_ENV"
      - run: terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan
"""


@pytest.mark.parametrize(
    ("root", "problems"),
    [("app", []), ("other", ["infra/app names job gateway, which does not apply it"])],
)
def test_a_job_that_exports_its_root_at_run_time_applies_that_root(
    tmp_path: Path, root: str, problems: list[str]
) -> None:
    """Rebased onto PR 3040, whose gateway job exports TF_ROOT to $GITHUB_ENV, the
    check said the job applied nothing; it now reads the root the step exports."""
    registry = REGISTRY_TWO.replace('job = "terraform"', 'job = "gateway"')
    repo = _repo(tmp_path, registry)
    _write(repo, {".github/workflows/deploy.yml": EXPORTING.replace("app", root)})

    assert _roots().problems(repo) == problems


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("out=$(", ")"),
        # `$'...'` lets `\'` escape the quote, so the string ends on its line.
        ("echo $'it\\'s'", ""),
        # A backtick substitution quotes on its own, so its `'"'` closes no string.
        ("echo \"`printf '%s' '\"'`\"", ""),
        # `<<$'EOF'` closes on `EOF`, its `$'...'` quoting removed.
        ("cat <<$'EOF' > notes\n          body\n          EOF", ""),
        # A `case` pattern's `)` inside `$(...)` leaves the substitution open.
        ('echo "$(case a in a) echo "\'";; esac)"', ""),
        # A `#` right after `$(` starts a comment, so its `'` opens no string.
        ("out=$(# it's a comment\n          printf hi\n          )", ""),
        # `do` passed to printf is an argument, so `case` there opens no `case`.
        ('echo "$(printf %s do case)"', ""),
        # In backticks `\` escapes a backtick even inside quotes, so it closes none.
        ("echo `printf '%s' '\\`'`", ""),
        # A heredoc inside `$(...)` is read before the one its line opened outside.
        (
            ': <<OUTER "$(cat <<INNER\n          inner\n          INNER\n          )"\n'
            "          outer\n          OUTER",
            "",
        ),
        # `$'...'` escapes are decoded, so `<<$'E\\x4fF'` closes on `EOF`.
        ("cat <<$'E\\x4fF' > notes\n          body\n          EOF", ""),
        # Inside backticks `\\` pairs first, so the backtick after it closes.
        ("echo `echo 'a\\\\`'b' 2>/dev/null", ""),
        # After a bare `((...))` a `#` starts a comment, as after any command.
        ("((1))# it's a comment", ""),
        # A pattern named `case` opens no nested `case`.
        ('echo "$(case case in\n          case) printf ok;;\n          esac)"', ""),
        ("cat <<$'é' > notes\n          body\n          é", ""),
        # `\x` and octal escapes are bytes, so `$'\xc3\xa9'` is the UTF-8 `é`.
        ("cat <<$'\\xc3\\xa9' > notes\n          body\n          é", ""),
        ("cat <<$'\\303\\251' > notes\n          body\n          é", ""),
        # `case` and `esac` count only as whole words, never in arithmetic.
        ('echo "$(case x in esac*) echo "\'";; esac)"', ""),
        ('echo "$(case=foo; printf ok)"', ""),
        ('echo "$(case-helper; printf ok)"', ""),
        ('case=1; echo "$((case + 1))"', ""),
        # `case` after `if`, or after a `then` glued to `;`, still opens a `case`.
        ('echo "$(if case a in a) echo "\'";; esac; then echo y; fi)"', ""),
        ('echo "$(if true;then case a in a) echo "\'";; esac; fi)"', ""),
        # In backticks a comment ends at the closing backtick.
        ("echo `echo a # x`\n          echo \"`echo it`\" 'x'", ""),
        # An escaped backtick in that comment ends neither it nor the substitution.
        ('echo "`echo a # x \\` y`"', ""),
    ],
    ids=[
        "in-substitution",
        "after-ansi-c-string",
        "after-backtick-quote",
        "after-ansi-c-heredoc-marker",
        "after-case-in-substitution",
        "after-comment-opening-substitution",
        "after-keyword-as-argument",
        "after-escaped-backtick-in-quotes",
        "after-heredoc-in-substitution",
        "after-ansi-c-escaped-marker",
        "after-backslash-pair-in-backticks",
        "after-comment-closing-arithmetic",
        "after-case-word-as-pattern",
        "after-non-ascii-marker",
        "after-hex-byte-marker",
        "after-octal-byte-marker",
        "after-esac-prefixed-pattern",
        "after-case-assignment",
        "after-case-prefixed-command",
        "after-case-in-arithmetic",
        "after-case-after-if",
        "after-case-after-glued-then",
        "after-comment-in-backticks",
        "after-escaped-tick-in-backtick-comment",
    ],
)
def test_an_apply_bash_runs_on_its_own_line_applies(
    tmp_path: Path, before: str, after: str
) -> None:
    """Bash runs each line inside `$(...)` and after a closed `$'...'` string as a
    command, so an apply there counts."""
    deploy = EXPORTING.replace(
        "      - run: terraform",
        f"      - run: |\n          {before}\n          terraform",
    ).replace("gateway.tfplan\n", f"gateway.tfplan\n          {after}\n")
    registry = REGISTRY_TWO.replace('job = "terraform"', 'job = "gateway"')
    repo = _write(_repo(tmp_path, registry), {".github/workflows/deploy.yml": deploy})

    assert _roots().problems(repo) == []


def test_a_secret_version_inside_a_module_is_checked_too(tmp_path: Path) -> None:
    """Review finding 2026-11-30: only roots were scanned, so a module's version could
    lack ABANDON and pass."""
    unsafe = (
        'resource "google_secret_manager_secret_version" "pw" {\n  secret = "a"\n}\n'
    )
    repo = _repo(tmp_path, **{"infra/modules/db/secrets.tf": unsafe})

    assert _roots().problems(repo) == [
        "infra/modules/db/secrets.tf: google_secret_manager_secret_version.pw "
        'strands a revision mounting it when replaced; set deletion_policy = "ABANDON"'
    ]


def test_a_secret_version_an_apply_would_destroy_is_refused(tmp_path: Path) -> None:
    """A secret version on DELETE or DISABLE is refused; ABANDON passes."""
    deleting = (
        'resource "google_secret_manager_secret_version" "config" {\n'
        '  secret = "a"\n}\n'
    )
    kept = (
        'resource "google_secret_manager_secret_version" "key" {\n'
        '  secret          = "b"\n  deletion_policy = "ABANDON"\n}\n'
    )
    # A disabled version cannot be mounted either, so DISABLE strands the revision too.
    disabled = (
        'resource "google_secret_manager_secret_version" "url" {\n'
        '  secret          = "c"\n  deletion_policy = "DISABLE"\n}\n'
    )
    repo = _repo(tmp_path, **{"infra/app/secrets.tf": deleting + kept + disabled})

    assert _roots().problems(repo) == [
        f"infra/app/secrets.tf: google_secret_manager_secret_version.{name} strands a "
        'revision mounting it when replaced; set deletion_policy = "ABANDON"'
        for name in ("config", "url")
    ]


@pytest.mark.parametrize(
    "data",
    [
        'jsonencode({\n    deletion_policy = "ABANDON"\n  })',
        '<<EOT\ndeletion_policy = "ABANDON"\nEOT',
        '<<EO-T\ndeletion_policy = "ABANDON"\nEO-T',
        '"x"\n  /*\n  deletion_policy = "ABANDON"\n  */',
        '"x" /* deletion_policy = "ABANDON" */',
    ],
)
def test_only_the_versions_own_policy_keeps_it(tmp_path: Path, data: str) -> None:
    """A `deletion_policy` line inside secret_data's object, a heredoc or a block
    comment passed the scan, though the resource itself kept the default DELETE."""
    unsafe = (
        'resource "google_secret_manager_secret_version" "pw" {\n'
        f'  secret      = "a"\n  secret_data = {data}\n}}\n'
    )
    repo = _repo(tmp_path, **{"infra/app/secrets.tf": unsafe})

    assert _roots().problems(repo) == [
        "infra/app/secrets.tf: google_secret_manager_secret_version.pw strands a "
        'revision mounting it when replaced; set deletion_policy = "ABANDON"'
    ]


@pytest.mark.parametrize(
    "body",
    [
        # A `/*` in a string ran to a cron's `*/6` and took the policy with it.
        '  secret_data = "projects/*/secrets"\n'
        '  deletion_policy = "ABANDON"\n'
        '  labels = { cron = "17 */6 * * *" }\n',
        # A `}` in a real block comment ended the resource before its policy.
        '  /* } */\n  secret_data = "a"\n  deletion_policy = "ABANDON"\n',
        # A `/*` in a line comment opened nothing.
        '  # see /* below\n  deletion_policy = "ABANDON"\n  // done */\n',
        # A `/*` in a heredoc body is data.
        '  secret_data = <<EOT\n/*\nEOT\n  deletion_policy = "ABANDON"\n  # */\n',
        '  secret_data = <<EO-T\n/*\nEO-T\n  deletion_policy = "ABANDON"\n  # */\n',
    ],
    ids=[
        "in-string",
        "brace-in-comment",
        "in-line-comment",
        "in-heredoc",
        "in-hyphenated-heredoc",
    ],
)
def test_a_comment_marker_inside_a_string_or_comment_hides_no_policy(
    tmp_path: Path, body: str
) -> None:
    """Block comments were stripped by regex, so a `/*` that
    opened no comment hid the version's own ABANDON and failed the check."""
    kept = (
        'resource "google_secret_manager_secret_version" "pw" {\n'
        f'  secret = "a"\n{body}}}\n'
    )
    repo = _repo(tmp_path, **{"infra/app/secrets.tf": kept})

    assert _roots().problems(repo) == []


@pytest.mark.parametrize(
    "local",
    [
        'pattern = "${join("/*", ["a", "b"])}"',
        'pattern = "${format("%s/*", var.project_id)}"',
        'pattern = "%{ if true }${"/*"}%{ endif }"',
        'pattern = "${{ a = "}" }.a}/*"',
        'pattern = "${format(/* } */ "%s/*", "project")}"',
        'pattern = "${format( // } "/*\n    "%s", "project")}"',
        'pattern = "${format( # } "/*\n    "%s", "project")}"',
        # A heredoc in an interpolation: its `}` and `"/*` are body text.
        'pattern = "${<<EOT\n}"/*\nEOT\n}"',
        'pattern = "${<<EO-T\n}"/*\nEO-T\n}"',
        # Escaped template openers are literal text, so their braces open nothing.
        'pattern = "$${ /* }"',
        'pattern = "%%{ # } */"',
    ],
    ids=[
        "join",
        "format",
        "directive",
        "brace-in-inner-string",
        "brace-in-comment",
        "brace-in-slash-comment",
        "brace-in-hash-comment",
        "heredoc-in-interpolation",
        "hyphenated-heredoc-in-interpolation",
        "escaped-dollar",
        "escaped-percent",
    ],
)
def test_a_string_inside_an_interpolation_hides_no_later_resource(
    tmp_path: Path, local: str
) -> None:
    """An inner quote in `${...}` ended the outer string, so
    its literal `/*` blanked the rest of the file and a later unsafe version passed."""
    text = (
        f"locals {{\n  {local}\n}}\n"
        'resource "google_secret_manager_secret_version" "pw" {\n'
        '  secret = "a"\n}\n'
    )
    repo = _repo(tmp_path, **{"infra/app/secrets.tf": text})

    assert _roots().problems(repo) == [
        "infra/app/secrets.tf: google_secret_manager_secret_version.pw strands a "
        'revision mounting it when replaced; set deletion_policy = "ABANDON"'
    ]


def test_the_release_waits_for_the_terraform_apply() -> None:
    """The release reads the main VM's metadata (ge-zero-instance) that the terraform
    job writes, so it starts only once that job ends, whatever its result."""
    apply = yaml.safe_load(WORKFLOW.read_text())["jobs"]["apply"]

    assert "terraform" in apply["needs"]
    assert apply["if"].startswith("always()")


def test_check_exits_red_with_an_annotation(tmp_path: Path) -> None:
    """`check` exits 1 and prints an error annotation per problem."""
    repo = _repo(tmp_path, **{"infra/new/main.tf": 'resource "x" "n" {}\n'})
    done = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "terraform_roots.py"),
            "check",
            "--repo",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 1
    assert done.stdout.startswith(
        "::error title=Terraform root not deployed::infra/new"
    )


# -- terraform_apply_root.sh, against a fake terraform -------------------------


def _fake_terraform(tmp_path: Path, plans: list[int], apply_code: int = 0) -> Path:
    """A `terraform` that logs each call and answers successive plans with *plans*."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    plan_codes = tmp_path / "plans"
    plan_codes.write_text("".join(f"{code}\n" for code in plans))
    script = bin_dir / "terraform"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{tmp_path}/calls"\n'
        'case "$*" in\n'
        '  *" plan "*)\n'
        f'    code="$(head -n 1 "{plan_codes}")"; sed -i.bak 1d "{plan_codes}"\n'
        '    exit "$code" ;;\n'
        f'  *" apply "*) exit {apply_code} ;;\n'
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _fake_gcloud(bin_dir: Path, tmp_path: Path, code: int = 0) -> None:
    """A `gcloud` that logs each token it mints as `gcloud mint` and exits *code*."""
    script = bin_dir / "gcloud"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "gcloud mint" >> "{tmp_path}/calls"\n'
        f"[ {code} -eq 0 ] && echo token-$RANDOM\n"
        f"exit {code}\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)


def _apply(
    tmp_path: Path,
    plans: list[int],
    apply_code: int = 0,
    gcloud: int = 0,
    *flags: str,
):
    """Run the apply script on a root in *tmp_path* with a fake terraform and gcloud,
    passing *flags* before the root."""
    _write(tmp_path, {"infra/app/x.auto.tfvars": 'project_id = "proj-1"\n'})
    bin_dir = _fake_terraform(tmp_path, plans, apply_code)
    _fake_gcloud(bin_dir, tmp_path, gcloud)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path / "rt"),
    }
    done = subprocess.run(
        ["bash", str(APPLY), *flags, "infra/app"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (tmp_path / "calls").read_text().splitlines()
    return done, [call.split()[1] for call in calls]


def test_an_empty_plan_applies_nothing(tmp_path: Path) -> None:
    """With no changes planned, the root is neither applied nor re-planned."""
    done, calls = _apply(tmp_path, [0])

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == ["mint", "init", "plan"]


def test_a_non_empty_plan_is_applied_and_checked_by_a_fresh_plan(
    tmp_path: Path,
) -> None:
    """A plan with changes is applied, then planned again from the state bucket."""
    done, calls = _apply(tmp_path, [2, 0])

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == ["mint", "init", "plan", "mint", "apply", "mint", "plan"]
    lines = (tmp_path / "calls").read_text().splitlines()
    assert "-backend-config=bucket=proj-1-tfstate" in lines[1]
    # The apply takes the saved plan the first plan wrote, never a fresh one.
    saved = next(arg for arg in lines[2].split() if arg.startswith("-out="))
    assert lines[4].split()[-1] == saved.removeprefix("-out=")
    assert "-out=" not in lines[6]


def test_each_token_is_masked_in_the_log(tmp_path: Path) -> None:
    """Review finding 2026-11-30: one token for every root could expire mid-apply."""
    done, _ = _apply(tmp_path, [2, 0])

    masks = [line for line in done.stdout.splitlines() if "::add-mask::" in line]
    assert len(masks) == 3 and all(m.startswith("::add-mask::token-") for m in masks)


def test_no_token_stops_the_root_before_terraform_runs(tmp_path: Path) -> None:
    """Without a gcloud token the root stops red before Terraform runs."""
    done, calls = _apply(tmp_path, [0], gcloud=1)

    assert done.returncode == 1
    assert calls == ["mint"]
    assert "no gcloud access token" in done.stdout


def test_changes_left_after_the_apply_turn_the_step_red(tmp_path: Path) -> None:
    """Changes a fresh plan still shows after the apply turn the step red."""
    done, calls = _apply(tmp_path, [2, 2])

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan", "mint", "apply", "mint", "plan"]
    assert "::error title=Terraform drift::infra/app" in done.stdout


def test_a_failed_plan_after_the_apply_turns_the_step_red(tmp_path: Path) -> None:
    """Review finding 2026-11-30: an apply the fresh plan cannot check stays red."""
    done, calls = _apply(tmp_path, [2, 1])

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan", "mint", "apply", "mint", "plan"]
    assert "::error title=Terraform drift::infra/app" in done.stdout
    assert "the root is unverified" in done.stdout


@pytest.mark.parametrize(("plan", "code"), [(0, 0), (2, 1), (1, 1)])
def test_a_check_only_plans_and_turns_red_on_what_remains(
    tmp_path: Path, plan: int, code: int
) -> None:
    """`--check`, which the gateway job runs after its targeted apply, applies nothing
    and fails as Terraform drift when a fresh plan shows changes or fails."""
    done, calls = _apply(tmp_path, [plan], 0, 0, "--check")

    assert done.returncode == code, done.stdout + done.stderr
    assert calls == ["mint", "init", "mint", "plan"]
    assert "-out=" not in (tmp_path / "calls").read_text().splitlines()[-1]
    assert ("::error title=Terraform drift::infra/app" in done.stdout) == bool(code)


def test_a_failed_apply_turns_the_step_red(tmp_path: Path) -> None:
    """A failed apply turns the step red without a fresh plan."""
    done, calls = _apply(tmp_path, [2], apply_code=1)

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan", "mint", "apply"]
    assert "::error title=Terraform not applied::infra/app" in done.stdout


def test_a_failed_plan_turns_the_step_red(tmp_path: Path) -> None:
    """A failed first plan turns the step red without an apply."""
    done, calls = _apply(tmp_path, [1])

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan"]
    assert "::error title=Terraform not applied::infra/app" in done.stdout


# -- deploy.yml's terraform job ------------------------------------------------


def _job() -> dict:
    """deploy.yml's terraform job."""
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["terraform"]


def test_the_job_applies_merges_only_one_at_a_time_and_pauses_with_deploy() -> None:
    """The job runs one apply at a time, after pending, and pauses with Deploy."""
    job = _job()

    assert job["needs"] == "pending"
    assert (
        job["if"]
        == "github.event_name == 'workflow_run' && vars.DEPLOY_PAUSED != 'true'"
    )
    assert job["concurrency"] == {
        "group": "terraform-apply",
        "cancel-in-progress": False,
    }
    assert job["environment"] == "production"


def test_the_job_refuses_unregistered_roots_before_it_applies_any() -> None:
    """The registry check runs before any root is planned."""
    runs = [step.get("run", "") for step in _job()["steps"]]
    check = next(i for i, run in enumerate(runs) if "terraform_roots.py check" in run)
    apply = next(i for i, run in enumerate(runs) if "terraform_apply_root.sh" in run)

    assert check < apply
    assert "terraform_roots.py deploy" in runs[apply]


def _steps() -> dict[str, dict]:
    """The terraform job's steps by name."""
    return {step.get("name", ""): step for step in _job()["steps"]}


def test_an_older_merge_is_skipped_only_when_a_newer_apply_attempt_carries_it() -> None:
    """Review finding 2026-11-30: applying only main's tip left nothing applied
    when the tip's own Deploy never reached this job (a failed Migrate, say)."""
    job, steps = _job(), _steps()
    order = steps["Skip a merge a newer Terraform apply already carries"]["run"]

    assert job["steps"][0]["with"]["fetch-depth"] == 0
    assert 'last="$(infra/main-vm/last-release.sh terraform-sha)"' in order
    assert (
        'scripts/deploy_decide.py superseded --commit "$COMMIT" --last "$last"'
        ' >> "$GITHUB_ENV"' in order
    )
    gated = [step for step in job["steps"] if "if" in step]
    assert "commits/main" not in WORKFLOW.read_text().split("  terraform:")[1]
    assert {step["if"] for step in gated} == {
        "env.SUPERSEDED != 'true'",
        "always() && env.DEPLOYMENT_ID != ''",
        "always()",
    }


def test_a_merge_from_before_the_registry_is_skipped_before_any_script_runs(
    tmp_path: Path,
) -> None:
    """Greptile P1 (PR 3044): Deploy runs main's workflow, so a delayed Deploy for a
    merge older than the registry checked out none of the scripts this job calls."""
    steps = _job()["steps"]
    skip = steps[1]
    gitenv = tmp_path / "github_env"

    assert skip["name"] == "Skip a merge from before Deploy applied Terraform roots"
    for tree, registry, expected in (
        ("old", False, "SUPERSEDED=true\n"),
        ("new", True, ""),
    ):
        checkout = tmp_path / tree
        checkout.mkdir()
        if registry:
            _write(checkout, {"infra/terraform-roots.toml": ""})
        gitenv.write_text("")
        subprocess.run(
            ["bash", "-euo", "pipefail", "-c", skip["run"]],
            cwd=checkout,
            env={**os.environ, "GITHUB_ENV": str(gitenv)},
            check=True,
        )
        assert gitenv.read_text() == expected
    scripted = [
        s
        for s in steps[2:]
        if any(p in s.get("run", "") for p in ("scripts/", "infra/"))
    ]
    assert len(scripted) == 3
    assert all(step.get("if") == "env.SUPERSEDED != 'true'" for step in scripted)


def test_each_apply_is_recorded_as_a_terraform_release_deployment() -> None:
    """Each apply opens a terraform-release Deployment and records its outcome."""
    job, steps = _job(), _steps()
    opened = steps["Open the Deployment"]["run"]
    record = steps["Record the outcome"]

    assert job["permissions"] == {"contents": "read", "deployments": "write"}
    assert 'task: "terraform-release"' in opened
    assert 'echo "DEPLOYMENT_ID=$id" >> "$GITHUB_ENV"' in opened
    assert record["if"] == "always() && env.DEPLOYMENT_ID != ''"
    assert 'state="$OUTCOME"' in record["run"]


def test_each_root_gets_its_own_tokens_and_no_stdin() -> None:
    """Review finding 2026-11-30: a root could read the loop's root list as stdin."""
    run = _steps()["Plan, apply and re-plan each root"]["run"]

    assert 'scripts/terraform_apply_root.sh "$root" < /dev/null' in run
    assert "gcloud" not in run


# -- last-release.sh terraform-sha, against the fake gh ------------------------


def _attempts(tmp_path: Path, runs: list[tuple[int, str, str]]) -> None:
    """Terraform apply attempts ahead of the recorded releases, newest first."""
    repo = "repos/davidbzyk/general-environments"
    listed = tmp_path / "api" / f"{repo.replace('/', '_')}_deployments.json"
    attempts = [{"id": i, "sha": sha, "task": task} for i, sha, task in runs]
    _api(tmp_path, f"{repo}/deployments", attempts + json.loads(listed.read_text()))


def test_the_newest_terraform_attempt_counts_even_when_it_failed(
    tmp_path: Path,
) -> None:
    """A failed apply may have changed part of its commit; an older merge must not
    undo it."""
    github = _github(tmp_path)
    _attempts(
        tmp_path,
        [(42, "e" * 40, "gateway-release"), (41, "c" * 40, "terraform-release")],
    )
    _api(
        tmp_path,
        "repos/davidbzyk/general-environments/deployments/41/statuses",
        [{"state": "failure"}],
    )

    done = _last(github, "terraform-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "c" * 40


def test_with_no_terraform_attempt_on_record_the_answer_is_empty(
    tmp_path: Path,
) -> None:
    """Empty means nothing on record, so the first merge applies; a VM release is
    not an attempt."""
    done = _last(_github(tmp_path), "terraform-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout == ""
