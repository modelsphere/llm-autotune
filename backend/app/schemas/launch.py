"""Files mounted into an engine with a config: how many, how big, where."""

MAX_LAUNCH_FILES = 16
MAX_LAUNCH_FILE_BYTES = 512 * 1024


def check_launch_files(files: dict[str, str]) -> None:
    if len(files) > MAX_LAUNCH_FILES:
        raise ValueError(f"at most {MAX_LAUNCH_FILES} files")
    total = 0
    for path, content in files.items():
        parts = path.split("/")
        if not path.startswith("/") or path.endswith("/") or ".." in parts or "" in parts[1:]:
            raise ValueError(f"{path!r}: a file's path is absolute, normalized, and names a file")
        total += len(content.encode("utf-8"))
    if total > MAX_LAUNCH_FILE_BYTES:
        raise ValueError(f"the files come to {total} bytes; at most {MAX_LAUNCH_FILE_BYTES}")
