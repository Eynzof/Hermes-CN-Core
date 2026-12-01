"""Load optional desktop components before any provider imports."""
import sys

from tools.frozen_hindsight import activate
from tools.frozen_speech import load_override

sys.dont_write_bytecode = True
load_override()
activate()
