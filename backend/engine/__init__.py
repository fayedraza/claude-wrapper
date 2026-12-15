"""Engine (Story 3.1b): stores approved plans, provisions runs, dispatches
agents through a LangGraph graph built from `depends_on`, and mirrors live
node fields to flat Redis keys for the Gateway to read."""
