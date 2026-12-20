"""How much file and dependency content one agent call may carry. Shared by
the engine, which enforces it (`engine.agent_call.build_user_message`), and
the pre-run estimate, which copies it (`estimate.py`)."""

# Per-file cap on approved file content sent to Claude.
MAX_FILE_CHARS = 20_000

# Total cap across dependency results and file content in one prompt.
MAX_EMBEDDED_CHARS = 120_000
