"""Two-level Shadow Mode paper-trading journal (Stage 3, Step 3.2).

100% local SQLite storage: zero blockchain writes, zero signing, zero real funds.
- L1 (`decisions`): raw immutable-append trade/offer/skip ledger with exact nanoTON math.
- L2 (`lessons`): distilled reflection rules linked to L1 decision IDs.
"""

from .store import (
    ACTIONS,
    CONFIDENCES,
    DEFAULT_BANKROLL_GRAM,
    DEFAULT_PATH,
    LESSON_CATEGORIES,
    OUTCOMES,
    STRATEGIES,
    STRATEGY_TIME_STOP_DAYS,
    PaperJournal,
    infer_strategy,
)
from .tools import JOURNAL_TOOLS, build_journal_tools

__all__ = [
    "ACTIONS",
    "CONFIDENCES",
    "DEFAULT_BANKROLL_GRAM",
    "DEFAULT_PATH",
    "JOURNAL_TOOLS",
    "LESSON_CATEGORIES",
    "OUTCOMES",
    "STRATEGIES",
    "STRATEGY_TIME_STOP_DAYS",
    "PaperJournal",
    "build_journal_tools",
    "infer_strategy",
]
