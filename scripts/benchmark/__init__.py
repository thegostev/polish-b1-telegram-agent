"""FYR-194 benchmark harness — run every shortlisted model on both tasks and rank them.

Self-contained under ``scripts/`` on purpose: it consumes ``babciobot.llm`` and
``babciobot.config`` but changes neither, so the benchmark can be re-run against a future
client without becoming part of the bot's runtime surface.
"""
