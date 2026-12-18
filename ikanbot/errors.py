class DownloaderError(Exception):
    """A user-facing error (bad URL, API failure, ffmpeg failure, ...)."""