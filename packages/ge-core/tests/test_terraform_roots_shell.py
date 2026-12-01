"""scripts/terraform_roots.py's shell scanner: which Deploy job steps apply which
registered roots, with each step read the way bash runs it."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_terraform_roots import (
    DEPLOY,
    REGISTRY_TWO,
    _repo,
    _roots,
    _write,
)

# Review note: no repo rule caps a test file's length, and these cases stay grouped by
# the scanner behaviour each test names; splitting them is a refactor of its own.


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
        # So does a root with more of the word after it.
        ("terraform", DEPLOY.replace('"$root" <', '"$root/sub" <')),
        ("terraform", DEPLOY.replace('"$root" <', '"${root}-x" <')),
        ("terraform", DEPLOY.replace('"$root" <', '"$root"x <')),
        # Inside the quotes a space joins the root to the rest, as one argument.
        ("terraform", DEPLOY.replace('"$root" <', '"$root extra" <')),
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
        # A redirection after `IFS=/` leaves it in force too.
        (
            "terraform",
            DEPLOY.replace(
                "read -r root;", "IFS=/ 2>/dev/null read -ra roots;"
            ).replace('"$root" <', '"${roots[0]}" <'),
        ),
        # A redirection before `read` replaces its input as one after it does.
        ("terraform", DEPLOY.replace("read -r root;", "<other.txt read -r root;")),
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
        # Bash runs what `||` joins only when the command before it fails,
        # on this line or after a newline.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                'true || terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply '
                "-input=false gateway.tfplan",
                "      - run: |\n          true ||\n          "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
            ),
        ),
        # So does every command in the `if`, `{ }` or `( )` an `||` opens.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                'true || if true; then terraform -chdir="$TF_ROOT" apply '
                "-input=false gateway.tfplan; fi",
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                '      - run: terraform -chdir="$TF_ROOT" apply '
                "-input=false gateway.tfplan",
                "      - run: |\n          true ||\n          {\n            "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan'
                "\n          }",
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                'true || (cd . && terraform -chdir="$TF_ROOT" apply '
                "-input=false gateway.tfplan)",
            ),
        ),
        # A compound right after a case pattern is counted, so its `fi` closes it.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "true || case x in x) if true; then echo x; fi; "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac',
            ),
        ),
        # Bash skips what `&&` joins after `false`, and what an `||` opens.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                'false && terraform -chdir="$TF_ROOT" apply '
                "-input=false gateway.tfplan; true",
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                'true || while true; do terraform -chdir="$TF_ROOT" apply '
                "-input=false gateway.tfplan; break; done",
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                'true || case x in x) terraform -chdir="$TF_ROOT" apply '
                "-input=false gateway.tfplan;; esac",
            ),
        ),
        (
            "terraform",
            DEPLOY.replace(
                'scripts/terraform_apply_root.sh "$root" < /dev/null',
                "true || x=$(\n              "
                'scripts/terraform_apply_root.sh "$root" < /dev/null\n            )',
            ),
        ),
        # An unquoted `~` in `IFS` expands to a home directory, which may hold `/`.
        (
            "terraform",
            DEPLOY.replace("read -r root;", "IFS=~ read -ra roots;").replace(
                '"$root" <', '"${roots[0]}" <'
            ),
        ),
        # A `$(...)` case word is read whole, so the `if` after its pattern counts.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "true || case $(printf x) in x) if true; then echo x; fi; "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac',
            ),
        ),
        # A quoted `)` is part of the pattern, so the pattern ends at the next one.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "true || case x in 'a)'|x) if true; then echo x; fi; "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac',
            ),
        ),
        # A `$(...)` pattern is read whole, so its `)` does not end the pattern.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "true || case x in $(echo x)) if true; then echo x; fi; "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac',
            ),
        ),
        # A computed assignment before the read does not hide the `IFS` before it.
        (
            "terraform",
            DEPLOY.replace(
                "read -r root;", "IFS=/ LC_ALL=$(printf C) read -ra roots;"
            ).replace('"$root" <', '"${roots[0]}" <'),
        ),
        # `false` opening a group or subshell still fails, so `&&` skips the apply.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "false || { false && "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; }',
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "false || (false && "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan)',
            ),
        ),
        # A `(` inside `${...}` is text, so the `}` ends the pattern's word.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "true || case x in ${unset:-(}) if true; then :; fi; "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac',
            ),
        ),
        # `false` fails with an assignment before it, a redirection or an argument.
        *(
            (
                "gateway",
                DEPLOY.replace(
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                    f"{failing} && "
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                ),
            )
            for failing in ("FOO=bar false", "false >/dev/null", "false x")
        ),
        # A subshell or group ends with the status of its last command.
        *(
            (
                "gateway",
                DEPLOY.replace(
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                    f"|\n          {failing} && "
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                ),
            )
            for failing in ("(false)", "{ false; }", "{ true; false; }")
        ),
        # A `false` after a case pattern fails as any other does.
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "false || case x in x) false && "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac',
            ),
        ),
        (
            "gateway",
            DEPLOY.replace(
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                "case x in y) :;; x) false && "
                'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac',
            ),
        ),
        # A pipeline's last command decides its status.
        *(
            (
                "gateway",
                DEPLOY.replace(
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                    f"{joined}"
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                ),
            )
            for joined in ("true | false && ", "false | true || ")
        ),
        # The enclosing command decides, its substitutions' commands aside; one of
        # only assignments exits as its last substitution did.
        *(
            (
                "gateway",
                DEPLOY.replace(
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                    f"{joined}"
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                ),
            )
            for joined in (
                "false $(printf hi; true) && ",
                "x=$(false) && ",
                "x=$(printf hi; false) && ",
            )
        ),
        # A quoted `false` fails, `! true` and `! :` fail, and a `false` the step
        # defines as a function is unknown, so the `||` after it stays skipped.
        *(
            (
                "gateway",
                DEPLOY.replace(
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                    f"|\n          {joined}"
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                ),
            )
            for joined in (
                "'false' && ",
                '"false" && ',
                "! true && ",
                "! : && ",
                "false() { return 0; }; false || ",
                "function false { :; }; false || ",
            )
        ),
        # Review note: no repo rule caps this module's length, and these rows extend
        # the matrix their test names; moving them out is a refactor of its own.
        # A `then` or `do` body after a condition that fails never runs, and a group
        # closed on a later line keeps the status of its last command.
        *(
            (
                "gateway",
                DEPLOY.replace(
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
                    f"|\n          {before}"
                    'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan'
                    f"{after}",
                ),
            )
            for before, after in (
                ("false || if false; then ", "; fi"),
                ("if false; then ", "; fi"),
                ("while false; do ", "; done"),
                ("if false; then :; elif false; then ", "; fi"),
                ("if false\n          then ", "\n          fi"),
                ("{ false\n          } && ", ""),
                # A `!` before a pipeline inverts its last command's status.
                ("! false | false || ", ""),
                # A substitution in a skipped command runs nothing (Gitar's case).
                ("true || echo $(:; false) || ", ""),
                # An `if` ends with its body's status.
                ("if true; then false; fi && ", ""),
                # GitHub runs bash with -e, which exits on a failed command.
                ("false; ", ""),
                ("false\n          ", ""),
                ("set +e\n          set -e\n          false\n          ", ""),
                # With pipefail a failure anywhere in a pipeline fails it.
                ("set -o pipefail; false | tee /dev/null && ", ""),
                ("set -o pipefail; ! false | true || ", ""),
                # An `if` whose condition may fail may exit 0, so `||` may skip.
                ('if [ -n "$X" ]; then false; fi || ', ""),
                # A subshell's options apply inside it.
                ("(set -o pipefail; false | true && ", ")"),
                # A substitution's `if` ends with its known branch's status.
                ("x=$(if true; then false; fi) && ", ""),
                # After a branch known to run, a later `elif` or `else` never runs.
                ("if true; then :; else ", "; fi"),
                ("if true; then :; elif true; then ", "; fi"),
                ('if true; then false; elif [ -n "$X" ]; then :; else :; fi && ', ""),
                # A definition succeeds and a negated `set` still sets.
                ("f() {\n            false\n          } || ", ""),
                ("set +e; ! set -e; false; ", ""),
                # An assignment's substitution is one word, not the command.
                ("X=$(echo ", ") true"),
                # -e stops at a top-level compound that ends failed.
                ("if true; then false; fi; ", ""),
                ("{ false; }\n          ", ""),
                # An `if` on a substitution of several commands still ends with
                # its taken branch's status.
                ("if x=$(true; true); then false; fi && ", ""),
                # A subshell ends with its last command's status, under its own options.
                ("(set -o pipefail; false | true) && ", ""),
                ("(set -o pipefail; false | true)\n          ", ""),
                # A function redefines `false` when called, here through another one.
                ("f() { false() { :; }; }; g() { f; }; g; false || ", ""),
                # A group whose last command fails where -e holds stops the step.
                ("{ false || false; }; ", ""),
                # A substitution in single quotes is text.
                ("echo '$(", ")'"),
                # Bash finds a called function by its definition when the call runs.
                ("g() { f; }; f() { false() { :; }; }; g; false || ", ""),
                # A subshell's pipefail decides only its own status.
                ("(set -o pipefail; true) | false | true || ", ""),
                # A subshell's own definition holds inside it.
                ("(false() { :; }; false || ", ")"),
                # A pipeline in a quoted substitution ends at its `)`.
                ('echo "$(true) | ', '"'),
                # A group ends exempt only as a whole pipeline under -e.
                ("{ false && :; } | false; ", ""),
                ("false | { false && :; }; ", ""),
                # A function body runs only when called.
                ("f() { : | ", "; }"),
                ("f() { x=$(", "); }"),
                # A `${x:+...}` operand expands only while `x` is set.
                ('unset x; echo "${x:+$(', ')}"'),
                ("unset x; echo ${x:+$(true; ", ")}"),
                # -e stops the rest of a compound at a failure in it, and the step
                # once its close shows it ran alone, outside `&&`, `||` and `!`.
                ("{ false; ", "; }"),
                ("if true; then false; ", "; fi"),
                ("{ { false; :; }; ", "; }"),
                ("{ false; { :; } || :; ", "; }"),
                ("true | { false; ", "; }"),
                ("{ false; ", "; } | cat"),
                ("{ false; ", "; } &"),
                ("for a in b; do false; ", "; done"),
                ("true | { false; :; }; ", ""),
                # A `"` inside a quoted `${...}` opens a quote of its own.
                ('unset x; echo "${x:+"$(true; ', ')"}"'),
                # A subshell's status reads the builtins it defined itself.
                ("(false() { :; }; false) || ", ""),
                # A function's `set` takes effect when it is called.
                ("f() { set -o pipefail; }; f; false | true && ", ""),
                # A failure ends only its own branch, and the rest of that branch.
                ('if [ -n "$Z" ]; then false; ', "; else :; fi"),
                ("case $Z in a) false; ", ";; *) :;; esac"),
                # A group in a piped one runs plain; `||` ignores -e in all of it.
                ("true | { { false; :; }; } || ", ""),
                # -e ends a subshell at a failure in it, and `exit` ends the step.
                ("(false; ", ")"),
                ("(false; true); ", ""),
                ("exit 0; ", ""),
                ("{ exit 0; }; ", ""),
            )
        ),
        # The root is the apply's own argument, not another command's in its pipeline.
        (
            "terraform",
            DEPLOY.replace(
                'scripts/terraform_apply_root.sh "$root" < /dev/null',
                'echo scripts/terraform_apply_root.sh "$root" | terraform apply',
            ),
        ),
        # A skipped listing writes nothing, and a pipe feeds only the command after it.
        ("terraform", DEPLOY.replace("          uv run", "          true || uv run")),
        (
            "terraform",
            DEPLOY.replace(
                "deploy > roots.txt\n          while", "deploy | head -1 | while"
            ).replace("done < roots.txt", "done"),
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
        "applies-root-with-path-suffix",
        "applies-braced-root-with-suffix",
        "applies-root-glued-after-quote",
        "applies-root-with-quoted-suffix",
        "apply-after-quoted-semicolon",
        "apply-in-expansion",
        "comment-glued-to-process-substitution",
        "read-whole-count",
        "array-read-split-at-slash",
        "array-read-split-at-slash-before-assignment",
        "array-read-split-at-slash-before-redirection",
        "read-from-another-file-before-read",
        "apply-inside-test",
        "apply-after-or",
        "apply-after-or-on-next-line",
        "apply-in-if-after-or",
        "apply-in-group-after-or-on-next-line",
        "apply-in-subshell-after-or",
        "apply-in-case-pattern-if-after-or",
        "apply-after-and-after-false",
        "apply-in-loop-after-or",
        "apply-in-case-after-or",
        "apply-in-substitution-after-or",
        "array-read-tilde-ifs",
        "apply-in-case-with-substituted-word-after-or",
        "apply-in-quoted-paren-pattern-if-after-or",
        "apply-in-substituted-pattern-if-after-or",
        "array-read-split-at-slash-before-computed-assignment",
        "apply-after-and-after-false-in-group",
        "apply-after-and-after-false-in-subshell",
        "apply-in-paren-in-expansion-pattern-if-after-or",
        "apply-after-and-after-assigned-false",
        "apply-after-and-after-redirected-false",
        "apply-after-and-after-false-with-argument",
        "apply-after-and-after-false-subshell-closed",
        "apply-after-and-after-false-group-closed",
        "apply-after-and-after-group-ending-false",
        "apply-after-and-after-false-in-case-pattern",
        "apply-after-and-after-false-in-later-case-pattern",
        "apply-after-and-after-pipeline-ending-false",
        "apply-after-or-after-pipeline-ending-true",
        "apply-after-and-after-false-with-substituted-argument",
        "apply-after-and-after-assignment-from-false",
        "apply-after-and-after-assignment-from-substitution-ending-false",
        "apply-after-and-after-single-quoted-false",
        "apply-after-and-after-double-quoted-false",
        "apply-after-and-after-negated-true",
        "apply-after-and-after-negated-colon",
        "apply-after-or-after-false-defined-as-function",
        "apply-after-or-after-false-defined-with-function-keyword",
        "apply-in-if-false-after-or-after-false",
        "apply-in-if-false",
        "apply-in-while-false",
        "apply-in-elif-false",
        "apply-in-if-false-across-lines",
        "apply-after-and-after-group-ending-false-on-earlier-line",
        "apply-after-or-after-negated-pipeline-ending-false",
        "apply-after-or-after-skipped-echo-of-substitution",
        "apply-after-and-after-if-whose-body-fails",
        "apply-after-false-under-errexit",
        "apply-on-line-after-false-under-errexit",
        "apply-after-false-once-errexit-is-back-on",
        "apply-after-and-after-pipeline-with-false-under-pipefail",
        "apply-after-or-after-negated-pipeline-with-false-under-pipefail",
        "apply-after-or-after-if-with-unknown-condition",
        "apply-in-subshell-after-pipeline-under-its-pipefail",
        "apply-after-and-after-substituted-if-ending-false",
        "apply-in-else-after-true-condition",
        "apply-in-elif-after-true-condition",
        "apply-after-and-after-taken-branch-ending-false-before-elif",
        "apply-after-or-after-multiline-function-definition",
        "apply-after-false-once-negated-set-turns-errexit-on",
        "apply-inside-substitution-of-assignment",
        "apply-after-if-whose-body-fails-under-errexit",
        "apply-on-line-after-group-ending-false-under-errexit",
        "apply-after-and-after-if-on-substitution-whose-body-fails",
        "apply-after-and-after-subshell-ending-false-under-its-pipefail",
        "apply-on-line-after-subshell-ending-false-under-its-pipefail",
        "apply-after-or-after-false-redefined-by-function-called-through-another",
        "apply-after-group-ending-on-final-false-under-errexit",
        "apply-in-single-quoted-substitution-text",
        "apply-after-or-after-false-redefined-by-function-defined-after-caller",
        "apply-after-or-after-pipeline-led-by-subshell-with-own-pipefail",
        "apply-after-or-after-false-redefined-in-same-subshell",
        "apply-in-quoted-text-after-substitution",
        "apply-after-group-exempt-only-before-pipeline-ending-false",
        "apply-after-piped-group-failing-only-before-and",
        "apply-piped-in-uncalled-function-body",
        "apply-substituted-in-uncalled-function-body",
        "apply-in-substitution-of-alternate-expansion-of-unset-variable",
        "apply-after-command-in-substitution-of-alternate-expansion",
        "apply-in-group-after-false-under-errexit",
        "apply-in-taken-branch-after-false-under-errexit",
        "apply-after-inner-group-ending-false-under-errexit",
        "apply-after-false-and-inner-or-list-under-errexit",
        "apply-in-piped-group-after-false-under-errexit",
        "apply-in-group-piped-on-after-false-under-errexit",
        "apply-in-background-group-after-false-under-errexit",
        "apply-in-loop-after-false-under-errexit",
        "apply-after-piped-group-failing-before-its-end-under-errexit",
        "apply-after-command-in-substitution-in-nested-quote-of-alternate-expansion",
        "apply-after-or-after-subshell-ending-false-it-redefined",
        "apply-after-and-after-pipeline-under-pipefail-set-by-called-function",
        "apply-after-false-in-branch-that-may-not-run",
        "apply-after-false-in-case-clause",
        "apply-after-or-on-piped-group-whose-inner-group-recovered",
        "apply-in-subshell-after-false-under-errexit",
        "apply-after-subshell-false-ended-under-errexit",
        "apply-after-exit",
        "apply-after-group-that-exits",
        "root-only-in-another-command-of-the-apply-pipeline",
        "listing-in-skipped-command",
        "listing-piped-through-another-command",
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
        # `||` joins the echo, and `&&` the apply to that whole list.
        "true || echo x && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # The `||` holds only until the compound it opens closes.
        "true || { echo x; }; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "true || (echo x); "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A pattern such as `for)` is text, so it opens no loop.
        "|\n          true || case x in\n          for) : ;;\n          esac\n"
        '          terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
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
        # An `esac` after spaces closes the case, whatever its redirection holds.
        '|\n          true || case x in x) : ;; esac > "$(echo /dev/null)"; '
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          true || case x in x) : ;; esac > $(echo /dev/null); "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # `false` fails, so the `||` after it runs.
        'false || terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # The `||` holds only until the loop it opens closes.
        "true || while false; do x; done; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A pattern inside a `$(...)` is text there too, so `for)` opens no loop.
        "|\n          true || x=$(\n          case x in\n          for) : ;;\n"
        "          esac\n          )\n"
        '          terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # `! false` succeeds, so the `&&` after it runs.
        "false || { ! false && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; }',
        # A group ending in `false` fails, so the `||` after it runs.
        "|\n          { false; } || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A pipeline's last command decides its status, so these succeed.
        "false | tee /dev/null && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          { false; } | true && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "(false) | true && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # The command after a `&` runs on its own, and its status follows.
        'false & true && terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'false & wait && terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # The enclosing command decides, not the last command in its substitution.
        "echo $(printf hi; false) && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "echo `true; false` && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # `! true` fails, so the `||` after it runs.
        "|\n          ! true || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # After a condition that fails, bash runs the `else` or the next `elif`.
        "|\n          if false; then :; else "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; fi',
        "|\n          if false; then :; elif true; then "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; fi',
        "|\n          if false; then if true; then :; else :; fi; else "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; fi',
        "|\n          if false\n          then :\n          else "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan\n          fi',
        # `until` runs its body while the condition fails.
        "|\n          until false; do "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; break; done',
        # A process substitution runs apart, so its status is never the command's.
        'x=<(false) && terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "x=foo > >(false) && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A group closed on a later line ends with its last command's status.
        "|\n          false && :; {\n          true\n          } && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          false || {\n          true\n          } && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A substitution's commands run before the command holding it.
        "false $(true && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan)',
        "|\n          ! true | true || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # An `if` or `while` whose body never ran exits 0.
        "if false; then :; fi && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "while false; do :; done && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'case a in a|b) terraform -chdir="$TF_ROOT" apply -input=false x.tfplan;; esac',
        'FOO=1 terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'echo yes | terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'sleep 0 & terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # `((` with no `))` to close it is two subshells.
        '((cd . ; terraform -chdir="$TF_ROOT" apply -input=false x.tfplan) && true)',
        # -e skips a failure in an `&&` list, under `!`, in a function body or off.
        'false && :; terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          ! true; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          f() {\n            false\n          }\n          "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'set +e; false; terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # With pipefail an earlier `false` fails the pipeline, until `set +o` ends it.
        "set -o pipefail; false | true || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          set -o pipefail\n          set +o pipefail\n          "
        'false | true && terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A compound whose body may not run has an unknown status, as any command.
        'if [ -n "$X" ]; then false; fi && '
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "for r in $(ls); do false; done && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'x=$(if [ -n "$X" ]; then false; fi) && '
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        '(if [ -n "$X" ]; then false; fi) && '
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A definition counts only where it runs, never in a comment or after.
        "|\n          # false() is mentioned\n          "
        'false || terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          "
        "false || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan'
        "\n          false() { return 0; }",
        # A function definition succeeds, whatever its body ends with.
        "f() { false; } && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A subshell's or function body's options end with it.
        "(set -o pipefail); false | true && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          (\n            set -o pipefail\n          )\n          "
        'false | true && terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          f() {\n            set -o pipefail\n          }\n          "
        'false | true && terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          f() {\n            false\n          } && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # An `if` ends with the branch that ran, not with a later one.
        "if true; then :; else false; fi && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A subshell or a pipeline stage sets options for itself only.
        "set +e; (set -e); false; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "set +e; true | set -e; false; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "true | set -o pipefail; false | true && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A line ending in `|` pipes into the next one, which runs.
        "|\n          set -o pipefail\n          false |\n          "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A negated compound stops no -e shell.
        "|\n          ! { false; }; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A compound led by a substitution of several commands is still tracked.
        "|\n          f() {\n            if out=$(true; true); then true; fi\n"
        "            set -o pipefail\n          }\n          false | true && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A subshell's `set +o pipefail` holds for its own last pipeline.
        "|\n          set -o pipefail\n          (set +o pipefail; false | true) && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A function's own definitions run only when it is called.
        "|\n          f() { false() { :; }; }\n          false || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A compound that fails only where -e is ignored does not stop the step.
        "|\n          { false && :; }; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "if true; then ! true; fi; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          ! { true; }; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # Bash runs the first command of a substitution too.
        'X=$( terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan) true',
        'echo "$(terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan)"',
        # A subshell's pipefail decides only its own status.
        "(set -o pipefail; true) | false | true && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A replaced function no longer redefines what its old body did.
        "f() { g; }; g() { false() { :; }; }; g() { :; }; f; false || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A definition in a child shell defines nothing in the step's shell.
        "(false() { :; }); false || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          x=$(\n            false() { :; }\n            echo\n          )\n"
        "          false || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "f() { (false() { :; }); }; f; false || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # `$((` opens arithmetic only as a bare `((` does, else a subshell.
        'X=$((terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan) '
        "&& true) true",
        # A subshell, a backtick and a process substitution run their command.
        '(terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan)',
        'X=`terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan` true',
        'cat <(terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan)',
        'echo >(terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan)',
        # A closed `"${x}"` leaves the substitution after it unconditional.
        'echo "${x}$(terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan)"',
        # A quoted paren in arithmetic leaves it arithmetic, so `<<` is no heredoc.
        "|\n          (( $(printf 1 '(') << 1 ))\n          "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A group in a later pipeline stage is a compound, so its failure is inside.
        "true | { false; } || "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        # A leading redirection is a prefix word, and a backtick's text a script.
        '2>/dev/null terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'echo `echo $(terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan)`',
        # Bash ignores -e in a compound joined to `||` or negated.
        "|\n          { false; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; } || :',
        "|\n          ! { :; false; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; }',
        "|\n          { { false; :; } || :; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; }',
        "echo $(case x in x) "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac)',
        "(false() { :; }; false) && "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "f() { set +e; }; f; false; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        'if [ -n "$Z" ]; then false; else '
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; fi',
        "case $Z in a) false;; *) "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan;; esac',
        "|\n          { true | { false; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan; }; } || :',
        "|\n          ! { true; false; }; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
        "|\n          (false; "
        'terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan) || :',
        'true || exit 0; terraform -chdir="$TF_ROOT" apply -input=false gateway.tfplan',
    ],
    ids=[
        "after-and",
        "after-semicolon",
        "after-or-then-and",
        "after-group-after-or",
        "after-subshell-after-or",
        "after-keyword-pattern-case-after-or",
        "after-then",
        "in-case-pattern",
        "after-closed-test",
        "after-grouped-test",
        "after-spaced-esac-with-redirect-after-or",
        "after-spaced-esac-with-unquoted-redirect-after-or",
        "after-or-after-false",
        "after-loop-after-or",
        "after-case-in-substitution-after-or",
        "after-and-after-negated-false-in-group",
        "after-or-after-group-ending-false",
        "after-and-after-pipeline-starting-false",
        "after-and-after-group-piped-to-true",
        "after-and-after-subshell-piped-to-true",
        "after-and-after-backgrounded-false",
        "after-and-after-wait-after-backgrounded-false",
        "after-and-after-echo-of-substitution-ending-false",
        "after-and-after-echo-of-backticks-ending-false",
        "after-or-after-negated-true",
        "in-else-after-false-condition",
        "in-elif-after-false-condition",
        "in-else-after-if-in-skipped-branch",
        "in-else-across-lines-after-false-condition",
        "in-until-loop-after-false-condition",
        "after-and-after-assignment-of-input-process-substitution",
        "after-and-after-output-process-substitution-redirection",
        "after-and-after-group-closed-on-later-line-after-semicolon",
        "after-and-after-group-closed-on-later-line-after-or",
        "in-substitution-argument-of-false",
        "after-or-after-negated-pipeline-ending-true",
        "after-and-after-if-whose-body-never-ran",
        "after-and-after-while-whose-body-never-ran",
        "in-one-line-case",
        "after-assignment",
        "after-pipe",
        "after-background",
        "in-subshell-in-subshell",
        "after-false-in-and-list-under-errexit",
        "after-negated-true-under-errexit",
        "after-false-in-function-body-under-errexit",
        "after-false-with-errexit-off",
        "after-or-after-pipeline-with-false-under-pipefail",
        "after-and-after-pipeline-once-pipefail-is-off",
        "after-and-after-if-with-unknown-condition",
        "after-and-after-loop",
        "after-and-after-substituted-if-with-unknown-condition",
        "after-and-after-subshell-if-with-unknown-condition",
        "after-or-after-false-named-in-comment",
        "after-or-before-false-is-defined",
        "after-and-after-function-definition",
        "after-pipeline-once-subshell-pipefail-ended",
        "after-pipeline-once-multiline-subshell-pipefail-ended",
        "after-pipeline-after-function-setting-pipefail",
        "after-and-after-multiline-function-definition",
        "after-and-after-if-whose-else-never-ran",
        "after-false-once-subshell-set-e-ended",
        "after-false-once-piped-set-e-ended",
        "after-pipeline-once-piped-pipefail-ended",
        "piped-from-line-before-under-pipefail",
        "after-negated-group-ending-false-under-errexit",
        "after-pipeline-after-function-whose-if-holds-a-substitution",
        "after-and-after-subshell-whose-pipefail-is-off",
        "after-or-after-false-defined-only-in-uncalled-function",
        "after-group-failing-only-before-and-under-errexit",
        "after-if-ending-on-negated-true-under-errexit",
        "after-negated-group-under-errexit",
        "in-substitution-of-assignment",
        "in-double-quoted-substitution",
        "after-and-after-pipeline-led-by-subshell-with-own-pipefail",
        "after-or-after-false-whose-redefining-function-was-replaced",
        "after-or-after-false-defined-only-in-subshell",
        "after-or-after-false-defined-only-in-multiline-substitution",
        "after-or-after-false-defined-in-subshell-of-called-function",
        "in-subshell-of-substitution-opened-with-double-paren",
        "in-subshell",
        "in-backtick-substitution-of-assignment",
        "in-input-process-substitution",
        "in-output-process-substitution",
        "in-substitution-after-quoted-expansion",
        "on-line-after-arithmetic-holding-quoted-paren",
        "after-or-after-piped-group-ending-false-under-errexit",
        "after-leading-redirection",
        "in-substitution-inside-backticks",
        "in-group-after-false-joined-to-or-under-errexit",
        "in-negated-group-after-false-under-errexit",
        "after-inner-group-joined-to-or-under-errexit",
        "in-case-in-substitution",
        "after-and-after-subshell-ending-false-it-redefined",
        "after-false-once-called-function-turned-errexit-off",
        "in-else-after-false-in-branch-that-may-not-run",
        "in-later-case-pattern-after-false-in-earlier-one",
        "in-piped-group-after-false-in-group-joined-to-or-under-errexit",
        "after-negated-group-whose-last-command-fails",
        "in-subshell-joined-to-or-after-false",
        "after-exit-skipped-by-or",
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
    ("shell", "options"),
    [
        (None, (True, False)),
        ("bash", (True, True)),
        ("sh", (True, False)),
        ("bash --noprofile --norc -eo pipefail {0}", (True, True)),
        ("bash {0}", (False, False)),
        ("bash --noprofile {0}", (False, False)),
        ("bash -o errexit {0}", (True, False)),
        ("bash -o pipefail {0}", (False, True)),
        ("bash -e +e {0}", (False, False)),
        ("bash +e -o errexit {0}", (True, False)),
        ("bash --rcfile /dev/null -e {0}", (True, False)),
        ("bash --init-file /dev/null -o pipefail {0}", (False, True)),
        ("bash -O extglob -e {0}", (True, False)),
        ("bash +O extglob -o pipefail {0}", (False, True)),
    ],
    ids=[
        "default",
        "bash",
        "sh",
        "custom-with-e",
        "custom-without-e",
        "long-option",
        "named-errexit",
        "named-pipefail",
        "e-then-plus-e",
        "plus-e-then-named-errexit",
        "rcfile-file-then-e",
        "init-file-file-then-pipefail",
        "shopt-option-then-e",
        "unset-shopt-option-then-pipefail",
    ],
)
def test_a_step_shell_starts_with_errexit_as_github_runs_it(
    shell: str | None, options: tuple[bool, bool]
) -> None:
    """GitHub runs the default and `sh` shells with -e and `bash` with pipefail too;
    a custom command has each only by its own flags, read in order."""
    assert _roots()._shell_options(shell) == options


@pytest.mark.parametrize(
    ("workflow", "job", "step", "applies"),
    [
        (None, None, None, False),
        ("bash {0}", None, None, True),
        ("bash {0}", "bash -e {0}", None, False),
        (None, "bash {0}", None, True),
        ("bash -e {0}", "bash {0}", "bash -e {0}", False),
        (None, "bash -e {0}", "bash {0}", True),
    ],
    ids=[
        "default-shell",
        "workflow-shell-without-e",
        "job-shell-over-workflow",
        "job-shell-without-e",
        "step-shell-over-job",
        "step-shell-without-e",
    ],
)
def test_the_nearest_shell_setting_decides_whether_a_failure_stops_the_apply(
    tmp_path: Path,
    workflow: str | None,
    job: str | None,
    step: str | None,
    applies: bool,
) -> None:
    """A step's `shell`, else its job's `defaults.run.shell`, else the workflow's sets
    -e, so `false; apply` applies only when none of them turns -e on."""
    deploy = DEPLOY.replace("other", "app").replace(
        "      - run: terraform",
        (f"      - shell: {step}\n        " if step else "      - ")
        + "run: false; terraform",
    )
    if job:
        deploy = deploy.replace(
            "  gateway:\n",
            f"  gateway:\n    defaults:\n      run:\n        shell: {job}\n",
        )
    if workflow:
        deploy = f"defaults:\n  run:\n    shell: {workflow}\n" + deploy
    registry = REGISTRY_TWO.replace('job = "terraform"', 'job = "gateway"')
    repo = _write(_repo(tmp_path, registry), {".github/workflows/deploy.yml": deploy})

    assert _roots().problems(repo) == (
        [] if applies else ["infra/app names job gateway, which does not apply it"]
    )


@pytest.mark.parametrize(
    ("shell", "applies"),
    [(None, True), ("bash", False)],
    ids=["default-shell-without-pipefail", "bash-shell-with-pipefail"],
)
def test_a_shell_with_pipefail_stops_the_apply_after_a_failing_pipeline(
    tmp_path: Path, shell: str | None, applies: bool
) -> None:
    """GitHub's `bash` shell runs with pipefail as well as -e, so `false | true; apply`
    stops before the apply there, while the default shell applies."""
    deploy = DEPLOY.replace("other", "app").replace(
        "      - run: terraform",
        (f"      - shell: {shell}\n        " if shell else "      - ")
        + "run: false | true; terraform",
    )
    registry = REGISTRY_TWO.replace('job = "terraform"', 'job = "gateway"')
    repo = _write(_repo(tmp_path, registry), {".github/workflows/deploy.yml": deploy})

    assert _roots().problems(repo) == (
        [] if applies else ["infra/app names job gateway, which does not apply it"]
    )


@pytest.mark.parametrize(
    "pipe",
    [
        "deploy | while read -r root; do",
        "deploy |\n          while read -r root; do",
        "deploy | while read -r root; do\n            for f in a b; do echo $f; done",
    ],
    ids=["same-line", "next-line", "inner-loop-before-apply"],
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
        # `FOO=read` is an assignment, so the `read` after it is the command.
        ("while FOO=read read -r root; do", "$root"),
        # An assignment's `$(...)` value is one word, spaces and all.
        ("while LC_ALL=$(printf C) read -r root; do", "$root"),
        # A redirection operator ends the word before it, so no space is needed.
        ("while 2>/dev/null<&0 read -r root; do", "$root"),
        # A substitution keeps its own quotes, even inside a quoted assignment.
        ('while FOO="$(printf "a b")" read -r root; do', "$root"),
        # A `(` inside `${...}` is text, so the `}` ends the assignment.
        ("while IFS=${unset:-(} read -r root; do", "$root"),
        # A `>(...)` operand is a path, leaving the loop's input alone.
        ("while 2> >(cat >&2) read -r root; do", "$root"),
        # A `$'...'` string ends at a `'` no backslash escapes.
        ("while FOO=$'it\\'s' read -r root; do", "$root"),
        # `{fd}>` names a new descriptor, leaving the loop's input alone.
        ("while {fd}>/dev/null read -r root; do", "$root"),
        # A `$(` inside `$'...'` is text, so the assignment is one word.
        ("while IFS=$'$(' read -r root; do", "$root"),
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
        "read-in-assignment-before-read",
        "read-after-computed-assignment",
        "read-after-adjacent-redirections",
        "read-after-quoted-substitution-with-quotes",
        "read-after-paren-in-expansion",
        "read-after-process-substitution-redirection",
        "read-after-ansi-c-assignment-with-escaped-quote",
        "read-after-named-descriptor-redirection",
        "read-after-ansi-c-assignment-with-substitution-text",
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
        # A `$` that starts no expansion is literal, so the root stays whole.
        ('while IFS="$" read -ra roots; do', "${roots[0]}", True),
    ],
    ids=[
        "lone-name",
        "array-read",
        "first-of-two-names",
        "array-read-empty-ifs",
        "first-of-two-names-empty-ifs",
        "array-read-expanded-ifs",
        "array-read-literal-dollar-ifs",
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
        # `\u` and `\U` add their character in UTF-8.
        ("cat <<$'\\u00e9' > notes\n          body\n          é", ""),
        ("cat <<$'\\U0001F600' > notes\n          body\n          😀", ""),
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
        "after-unicode-escape-marker",
        "after-wide-unicode-escape-marker",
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
