import os

# c80 leaves a daemon per folder for half an hour, and every test here makes a new folder.
os.environ["C80_IDLE_MS"] = "2000"

import rig  # noqa: E402, F401  It sets the batch size for every test, not only those that import it.
