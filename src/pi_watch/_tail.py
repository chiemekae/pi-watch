import os, stat, sys, time

DEFAULT_HEADER_CAP = 256 * 1024


def safe_name(name):
    if not name.endswith(".jsonl"):
        return False
    try:
        name.encode("utf-8", "strict")
    except UnicodeEncodeError:
        return False
    return not any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in name)


def open_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
    except OSError:
        os.close(fd)
        raise
    return fd


def make_state(fd):
    return {"fd": fd, "at": 0, "done": 0, "buf": b"", "skip": None, "caught_up": False}


def drain(state, cap, on_line, on_skip):
    while True:
        chunk = os.pread(state["fd"], 1 << 20, state["at"])
        if not chunk:
            return
        state["at"] += len(chunk)
        while chunk:
            end = chunk.find(b"\n")
            if state["skip"] is not None:
                if end < 0:
                    state["skip"] += len(chunk)
                    break
                on_skip(state["skip"] + end)
                state["skip"] = None
            elif end < 0:
                state["buf"] += chunk
                if len(state["buf"]) > cap:
                    state["skip"], state["buf"] = len(state["buf"]), b""
                break
            else:
                line = state["buf"] + chunk[:end]
                state["buf"] = b""
                (on_skip(len(line)) if len(line) > cap else on_line(line))
            chunk = chunk[end + 1:]
            state["done"] = state["at"] - len(chunk)


def read_header_lines(path, cap=DEFAULT_HEADER_CAP):
    try:
        fd = open_regular(path)
    except OSError:
        return []
    try:
        data = b""
        while len(data) < cap:
            chunk = os.read(fd, cap - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    return data.rstrip(b"\n").split(b"\n") if data else []


def by_age(directory):
    found = []
    try:
        with os.scandir(directory) as entries:
            for e in entries:
                if e.is_file(follow_symlinks=False) and safe_name(e.name):
                    found.append((e.stat(follow_symlinks=False).st_mtime_ns, e.name))
    except OSError:
        pass
    return [name for _, name in sorted(found)]


def _main(argv):
    sessions, poll, cap, all_files = argv[0], float(argv[1]), int(argv[2]), argv[3] == "1"
    header = argv[4] if len(argv) > 4 and argv[4] else None
    header_cap = int(argv[5]) if len(argv) > 5 else DEFAULT_HEADER_CAP
    out, files, current, last_beat, parent = sys.stdout.buffer, {}, None, 0.0, os.getppid()
    emit = lambda tag, p=b"": (out.write(tag + (b" " + p if p else b"") + b"\n"), out.flush())
    on_l, on_s = lambda l: emit(b"L", l), lambda n: emit(b"S", str(n).encode())

    def open_name(name):
        if name not in files:
            files[name] = make_state(open_regular(os.path.join(sessions, name)))
        else:
            files[name].update(at=files[name]["done"], buf=b"", skip=None)
        return files[name]

    try:
        if header:
            for line in read_header_lines(header, header_cap):
                emit(b"P", line)
        if all_files:
            for name in by_age(sessions)[:-1]:
                try:
                    st = open_name(name)
                except OSError:
                    continue
                emit(b"F", name.encode("utf-8"))
                drain(st, cap, on_l, on_s)
        while True:
            if current is not None:
                drain(files[current], cap, on_l, on_s)
            names = by_age(sessions)
            name = names[-1] if names else None
            if name and name != current:
                try:
                    st = open_name(name)
                except OSError:
                    name = None
                else:
                    current = name
                    emit(b"F", name.encode("utf-8"))
                    drain(st, cap, on_l, on_s)
                    if not st["caught_up"]:
                        st["caught_up"] = True
                        emit(b"E")
            if time.monotonic() - last_beat > 5:
                last_beat = time.monotonic()
                emit(b"H")
            if os.getppid() != parent:
                break
            time.sleep(poll)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        for st in files.values():
            try:
                os.close(st["fd"])
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
