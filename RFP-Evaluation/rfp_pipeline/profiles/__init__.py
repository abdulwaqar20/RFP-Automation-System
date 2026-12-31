"""Document profiles: template-aware extractors for known standard bidding documents (plan.md §4, Stage 5).
The first profile whose detect() matches is used; EPADS is checked first because it is the most specific."""
from . import bds_table, epads

PROFILES = [epads, bds_table]
