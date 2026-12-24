#!/usr/bin/env python3
"""Exec a command as a new process-group leader for scoped cleanup."""

from __future__ import annotations

import os
import sys


if len(sys.argv) < 2:
    raise SystemExit("usage: process_group.py COMMAND [ARG ...]")

os.setsid()
os.execvp(sys.argv[1], sys.argv[1:])
