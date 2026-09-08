#!/bin/bash
# rewardkit and ge-criteria are preinstalled in the platform verifier
# image, so this needs no network. See images/verifier/README.md.
exec ge-rewardkit /tests
