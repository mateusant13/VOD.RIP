#!/usr/bin/env bash
# one entry point so hidden-py.py can wrap node with a CPU cap and no console
exec node "$@"
