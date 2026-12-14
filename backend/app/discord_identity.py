"""Use the installer's Discord application, never the original operator's bot."""
import os
from pathlib import Path

from dotenv import dotenv_values

values = dotenv_values(Path(__file__).resolve().parents[2] / '.env', interpolate=False)
APPLICATION_ID = os.environ.get('DISCORD_APPLICATION_ID', values.get('DISCORD_APPLICATION_ID') or '')
