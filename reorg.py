#!/usr/bin/env python3
"""Arrange the Discord server's categories and channels from discord_layout.json (through the Aurix bot)."""
import json

from apify_util import load_json, worker_call

print(json.dumps(worker_call("/reorg", load_json("discord_layout.json", {})), indent=1, ensure_ascii=False))
