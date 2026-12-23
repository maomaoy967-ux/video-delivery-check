#!/usr/bin/env python3
"""Convenience entry point: python check.py <video.mp4> [options]."""
from video_delivery_check.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
