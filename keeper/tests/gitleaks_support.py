"""Skip tests that need a real gitleaks scanner when none is installed.

Keeper fails closed without gitleaks, so tests that check real secret detection
or a successful snapshot cannot pass without it. Tests that mock a missing
scanner do not use this decorator and always run. Set
KEEPER_REQUIRE_GITLEAKS=1 (as CI does) to fail instead of skipping.
"""
import os
import sys
from pathlib import Path
import unittest

KEEPER_DIR = Path(__file__).resolve().parents[1]
if str(KEEPER_DIR) not in sys.path:
    sys.path.insert(0, str(KEEPER_DIR))

import keeper  # noqa: E402


def _gitleaks_available():
    try:
        keeper.gitleaks_executable()
    except RuntimeError:
        return False
    return True


HAS_GITLEAKS = _gitleaks_available()
if not HAS_GITLEAKS and os.environ.get('KEEPER_REQUIRE_GITLEAKS') == '1':
    raise RuntimeError('KEEPER_REQUIRE_GITLEAKS=1 but gitleaks is not installed')
requires_gitleaks = unittest.skipUnless(HAS_GITLEAKS, 'gitleaks is not installed')
