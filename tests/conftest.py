"""Pin test environment before any test module imports config.

Without this, whichever test module imports ``config`` first decides BOT_TOKEN /
SUPER_ADMIN_ID / TIMEZONE / DATABASE_URL, so results depended on collection order
(e.g. tests/test_ledger.py lost its SUPER_ADMIN_ID=1 and Asia/Phnom_Penh settings).
"""
import os
import tempfile

_tmp = tempfile.TemporaryDirectory(prefix='aaajizhang-tests-')
os.environ.update(
    BOT_TOKEN='123456:TEST',
    SUPER_ADMIN_ID='1',
    TIMEZONE='Asia/Phnom_Penh',
    DATABASE_URL='sqlite+aiosqlite:///' + _tmp.name + '/ledger.db',
)
