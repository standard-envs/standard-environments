#!/bin/sh
# The team's lane-ready tool runs this beside web's lockfile in place of its own install: the two targets mise run web starts with.
# lane-ready and mise both run it from web/, so make -C .. reaches the root, and -B repairs a half-made install on every run.
exec make -C .. -B web/node_modules services/zero/node_modules
