"""루트 conftest — 리포 루트를 import 경로에 추가해 'import harness'가
CI(bare pytest)와 로컬(python3 -m pytest) 어디서든 동작하게 한다."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
