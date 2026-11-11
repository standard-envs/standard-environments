"""What a lane's runner and its memory plugin agree on, with no import of either, so
the plugin's folder brings nothing of the runner's checkout into a lane."""

#: A lane's share of the budget in MB, which `rss_budget` holds where no cap does.
SHARE = "GE_TEST_RSS_BUDGET_MB"
#: The exit status of a pytest process that went over its share.
OVER_BUDGET = 75
