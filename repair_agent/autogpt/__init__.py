import os
import random
import sys

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is optional for isolated backend runs.
    def load_dotenv(*args, **kwargs):
        return False

if "pytest" in sys.argv or "pytest" in sys.modules or os.getenv("CI"):
    print("Setting random seed to 42")
    random.seed(42)

# Load the users .env file into environment variables
load_dotenv(verbose=True, override=True)

del load_dotenv
