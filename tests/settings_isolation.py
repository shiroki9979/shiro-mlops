"""Importing this puts the suite on the default settings, ignoring the caller's.

A developer's or host's ``.env`` and shell override settings such as ``CWA_LOCATION_ALLOWLIST``,
which changes what the code under test does. Each conftest imports this before any other
``shiro_mlops`` module, because some read ``settings`` while they are imported. Tests can still
set a variable and build their own ``Settings``.

The database port is the exception: the default address is the production database on the host
that runs it, so the shared ``settings`` name a port nothing listens on (#653). Tests that need
TimescaleDB take its URI from their own variable, such as ``DATA_EXPLORER_TIMESCALE_URI``.
"""

import os

from shiro_mlops.core.config import Settings, settings

UNREACHABLE_PORT = 1

for variable in list(os.environ):
    if variable.upper() in Settings.model_fields:
        del os.environ[variable]
Settings.model_config["env_file"] = None
for field, default in Settings():
    setattr(settings, field, default)
settings.TIMESCALE_PORT = UNREACHABLE_PORT
