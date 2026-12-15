"""The agent: a question goes in, a checked answer comes out.

The model only reasons and explains; the tool computes, and this code decides
what may run and what the reader is told. Parts:
- llm.py: one call to the model (provider and model are settings);
- prompt.py: what the model is told, and the tool description;
- guard.py: checks a tool call before it runs;
- loop.py: drives model and tool, enforces limits;
- check_answer.py: looks for facts in the answer that the tool never returned;
- trace.py: writes every run to a file.
"""

from .loop import Limits, Run, run

__all__ = ["Limits", "Run", "run"]
