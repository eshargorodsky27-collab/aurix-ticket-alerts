#!/usr/bin/env python3
"""#restocks feed: Target, Best Buy and GameStop restocks near the ZIP in feeds_config.json."""
from feeds import run_group

if __name__ == "__main__":
    run_group("restocks")
