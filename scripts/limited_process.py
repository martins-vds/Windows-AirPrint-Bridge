"""Exec Python with at most 1 GiB of address space, containing runaway mutants."""

import os
import sys


def main() -> None:
    if sys.platform == "win32":
        raise RuntimeError("Mutation resource limits require POSIX")
    import resource

    inherited = resource.getrlimit(resource.RLIMIT_AS)
    limit = min([1024**3, *(value for value in inherited if value != resource.RLIM_INFINITY)])
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])


if __name__ == "__main__":
    main()
