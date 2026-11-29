# Benchmark builder

A conversational GE plugin, not a Harbor task. It interviews a user about what they want to
measure, picks tasks from the public catalog and published Community benchmarks, and once they
confirm the list builds a private
custom benchmark of forks. It never launches anything. Admins choose the harness, model and credential in
Settings → Plugins.

The chat reaches GE through one `ge` tool, whose operations `plugin.toml` lists. A list is stored
before anything is written, and the server refuses a build in the turn that showed it, so a
benchmark always follows a user's reply. What each result means and the rules users see are in
[the architecture note](../../../okf/architectures/benchmark-builder.md).
