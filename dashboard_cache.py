"""Independent backend refresh workers; requests never wait for collection."""
import threading
import time


class Snapshot:
    def __init__(self, collector, interval, initial=None, on_publish=None):
        self.collector = collector
        self.interval = interval
        self.on_publish = on_publish
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._value = initial
        self._updated = 0.0
        self._error = None
        self._requested = 0
        self._completed = 0
        self._running = False

    def read(self):
        with self._lock:
            return self._value, {
                "updated_at": self._updated, "error": self._error,
                "refreshing": self._running or self._requested > self._completed,
                "requested": self._requested, "completed": self._completed,
            }

    def request(self):
        with self._lock:
            self._requested += 1
            self._event.set()
            return self._requested

    def refresh_once(self):
        with self._lock:
            if self._running:
                return
            self._running = True
            ticket = self._requested
            self._event.clear()
        published = False
        try:
            value = self.collector()
            with self._lock:
                self._value = value
                self._updated = time.time()
                self._error = None
            published = True
        except Exception as exc:
            with self._lock:
                self._error = type(exc).__name__
        finally:
            with self._lock:
                self._completed = max(self._completed, ticket)
                self._running = False
                if self._requested > self._completed:
                    self._event.set()
        if published and self.on_publish:
            self.on_publish()

    def start(self):
        def loop():
            while True:
                self.refresh_once()
                self._event.wait(self.interval)
        threading.Thread(target=loop, daemon=True).start()
