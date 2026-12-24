#!/bin/sh
# lane-ready runs this beside web's lockfile in place of its own install: the two targets mise run web starts with.
exec make -C .. -B web/node_modules services/zero/node_modules
