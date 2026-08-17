#!/bin/bash
# No `uvx --with ...` -- rewardkit and ge-criteria are already in the image,
# which is what lets the verifier run with network_mode = "no-network".
exec rewardkit /tests
