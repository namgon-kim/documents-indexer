"""pdfium is not thread-safe: every use of it in a process holds this lock, and nothing that waits on a network is done under it."""
import threading

PDFIUM_LOCK = threading.RLock()
