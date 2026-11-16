"""What a lane's runner and its plugins agree on, with no import of any of them, so
the plugins' folder brings nothing of the runner's checkout into a lane."""

#: A lane's share of the budget in MB, which `rss_budget` holds where no cap does.
SHARE = "GE_TEST_RSS_BUDGET_MB"
#: The exit status of a pytest process that went over its share.
OVER_BUDGET = 75
#: What each line of the `skip_report` plugin starts with, and the runner's recap reads.
SKIP_MARK = "bounded-suite: skipped"
