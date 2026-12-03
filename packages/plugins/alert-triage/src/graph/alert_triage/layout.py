"""Where the trusted step and the sandboxed roles meet: names in a role's HOME and its report folder."""

#: What a child process inherits; a credential reaches one only through its own variable.
PASSED_TO_CHILD = (
    "PATH",
    "HOME",
    "LANG",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
    "COREPACK_HOME",
    "UV_PYTHON_INSTALL_DIR",
)

#: The plugin's roles, in the order its manifest runs them.
ROLE_TRIAGE = "triage"
ROLE_EXECUTOR = "executor"
#: Never runs on its own: its model reviews the fixer's change as triage's subagent.
ROLE_REVIEWER = "reviewer"

#: In a role's HOME, put there by `before`: the target's clone, and triage's run file.
REPO = "repo"
RUN_FILE = ".alert-triage/run.json"

#: In a role's report folder; the plugin's `[report]` records them.
TRIAGE = "SUMMARY.md"
GRADES = "grades.json"
EXECUTOR_PROMPT = "executor-prompt.md"
VALIDATION = "validation.json"
OUTCOME = "outcome.json"
#: The executor's pull request body, its verdict filled in, as it published it.
PR_BODY = "pr-body.md"
#: In the staged inputs: the intake's verdict for the alert.
EVENT = "event.json"
