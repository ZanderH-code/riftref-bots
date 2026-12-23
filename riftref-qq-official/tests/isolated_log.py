"""Import ``setUpModule`` in modules whose bots log, so tests never write to the live interaction log."""
import os
import tempfile
import unittest
from unittest.mock import patch


def setUpModule():
    directory = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(directory.cleanup)
    environment = patch.dict(os.environ, {'RIFTREF_INTERACTION_LOG_DIR': directory.name})
    environment.start()
    unittest.addModuleCleanup(environment.stop)
