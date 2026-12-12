"""Keep a test process alive until its parent closes the input pipe."""

import sys

if __name__ == "__main__":
    sys.stdin.buffer.read(1)
