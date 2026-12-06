"""Install the offline guard in every Python child process the test suite starts."""

import os

if os.environ.get("ENGRAM_OFFLINE_GUARD_LOG"):
    # Imported from this directory, which the conftest puts on PYTHONPATH.
    import engram_offline_guard  # type: ignore[import-not-found]

    engram_offline_guard.install()
