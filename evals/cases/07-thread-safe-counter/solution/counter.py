"""Bộ đếm dùng chung giữa nhiều thread."""
import sys
import threading
import time

# Làm race dễ xảy ra hơn khi test (không sửa dòng này).
sys.setswitchinterval(1e-6)


class Counter:
    def __init__(self):
        self.value = 0
        self._lock = threading.Lock()

    def increment(self, n=1):
        with self._lock:
            current = self.value
            time.sleep(0)  # nhường thread
            self.value = current + n
            return self.value

    def get(self):
        with self._lock:
            return self.value
