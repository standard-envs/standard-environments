#!/bin/sh
# The team's lane-ready tool runs this beside web's lockfile in place of its own install: the two targets mise run web starts with.
# It runs from web/, so make -C .. reaches the root; -B repairs a half-made install.
exec make -C .. -B web/node_modules services/zero/node_modules
