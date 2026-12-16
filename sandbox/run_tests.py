#!/usr/bin/env python3
"""Run the contract and behaviour tests against the sandbox. Needs: pip install pyyaml jsonschema"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "tests"))
suite = unittest.defaultTestLoader.discover(str(HERE / "tests"), pattern="test_*.py", top_level_dir=str(HERE / "tests"))
result = unittest.TextTestRunner(verbosity=1).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
