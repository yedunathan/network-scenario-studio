#!/bin/sh
# The app ships its own copy of the engine so job and app always solve the same model.
cp "$(dirname "$0")/../src/netopt_core.py" "$(dirname "$0")/../app/netopt_core.py"
