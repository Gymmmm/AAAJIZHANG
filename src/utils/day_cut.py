"""Shared default daily cutoff (19:00 in the bot timezone) for the billing calculator and 当日排卡."""
from datetime import time

DEFAULT_DAY_CUT_HOUR = 19
DEFAULT_DAY_CUT_TIME = time(DEFAULT_DAY_CUT_HOUR, 0)
