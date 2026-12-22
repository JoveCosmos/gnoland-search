"""Index reads in worker processes, so searches run on several cores at once (2026-12-06).

Read in the web server's own threads, each request opening its own SQLite connections, searches used at most about
four cores and got slower with more threads: Python runs one thread of Python at a time, and a fresh connection
reads the schema and starts with a cold cache. Worker processes keep their connections for their whole life and
run side by side, one per core (the numbers: AGENTS.md, Traps). The web server keeps the HTTP side (rate limits,
node reads, the query log) and hands each index read to a worker.

Turns are fair between visitors (Turns): one visitor may use every worker while nobody else asks, and anyone else
is next in line, never behind a crowd of one visitor's searches (a script's, or an agent service's whose users all
share one address).
"""
import itertools
import multiprocessing
import os
import threading
import time
import traceback

from . import auth, store


def _search(q, n, net, kind, offset):
    r = store.search(q, n, net, kind, offset)
    r["height"] = int(store.meta("height", net=net) or 0)
    return r


# what a worker may be asked; every argument comes from a request the server has already checked
CALLS = {"search": _search, "page": store.page, "importers": store.importers, "stats": store.stats,
         "candidates": auth.candidates}


NET = {"search": 2, "page": 1, "importers": 1, "stats": 0, "candidates": 1}  # which argument of a call names its network


def note(line, told={}):
    """A line in the server's log, the same one at most once a minute: a failure every visitor meets must be seen, and
    must not fill the disk. Never the visitor or what they asked for."""
    now = time.monotonic()
    if now - told.get(line, -60) >= 60:
        told[line] = now
        print(time.strftime("%Y-%m-%d %H:%M:%S"), line, flush=True)


def failure(what, e):
    """An error for note(): its kind and where it was raised, not its message, which can quote the search (2026-12-22:
    with a damaged text index every search answered 500, the log stayed empty and the health check saw nothing)."""
    kind = " ".join(x for x in (type(e).__name__, getattr(e, "sqlite_errorname", None)) if x)
    at = [f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in traceback.extract_tb(e.__traceback__)[-3:]]
    return f"{what} failed: {kind}, at {' < '.join(reversed(at)) or 'an unknown place'}"


class Busy(Exception):
    """No worker came free in time, or the one used died or ran past the timeout: try again."""


class Failed(Exception):
    """The call raised in the worker; the message is the exception's name."""


def _serve(conn):
    """A worker: one call at a time, answered with its result or the name of what it raised."""
    while True:
        try:
            name, args = conn.recv()
        except (EOFError, OSError):
            return  # the web server is gone
        try:
            out = (True, CALLS[name](*args))
        except Exception as e:
            note(failure(f"{name} ({args[NET[name]]})" if name in NET else str(name), e))
            out = (False, type(e).__name__)
        conn.send(out)


class Worker:
    # spawn, not fork: a fork copies the web server mid-thread, with any lock another thread held left held for good
    _ctx = multiprocessing.get_context("spawn")

    def __init__(self):
        self.conn, child = self._ctx.Pipe()
        self.proc = self._ctx.Process(target=_serve, args=(child,), daemon=True)
        self.proc.start()
        child.close()

    def stop(self):
        self.proc.kill()
        self.proc.join(5)
        self.conn.close()


class Turns:
    """Fair turns over a set of workers. A free worker goes to the waiting visitor that holds the fewest, then to the
    one served longest ago, and within one visitor to its oldest request; a request that waits longer than its wait
    gets Busy. Nobody waits while a worker is free."""

    def __init__(self, workers):
        self.lock, self.idle, self.waiting = threading.Lock(), list(workers), []
        self.held, self.last, self.seq = {}, {}, itertools.count()

    def take(self, who, wait):
        with self.lock:
            if self.idle:
                return self._grant(who, self.idle.pop())
            t = _Ticket(who, next(self.seq))
            self.waiting.append(t)
        t.ready.wait(wait)
        with self.lock:  # a grant sets the worker under this lock, so one that lands as the wait runs out is kept
            if t.worker is None:
                self.waiting.remove(t)
                self._forget(who)
                raise Busy
        return t.worker

    def give(self, who, worker):
        with self.lock:
            self.held[who] -= 1
            if not self.waiting:
                self.idle.append(worker)
                self._forget(who)
                return
            t = min(self.waiting, key=lambda x: (self.held.get(x.who, 0), self.last.get(x.who, -1), x.n))
            self.waiting.remove(t)
            t.worker = self._grant(t.who, worker)
            self._forget(who)
            t.ready.set()

    def _grant(self, who, worker):
        self.held[who] = self.held.get(who, 0) + 1
        self.last[who] = next(self.seq)
        return worker

    def _forget(self, who):
        # a visitor with nothing running and nothing waiting is dropped, so the maps hold only who is here now
        if not self.held.get(who) and not any(t.who == who for t in self.waiting):
            self.held.pop(who, None)
            self.last.pop(who, None)


class _Ticket:
    __slots__ = ("who", "n", "ready", "worker")

    def __init__(self, who, n):
        self.who, self.n, self.ready, self.worker = who, n, threading.Event(), None


class Pool:
    """n workers, started on first use (or start()), and the turns to use them."""

    def __init__(self, n, timeout):
        self.n, self.timeout, self.turns, self.lock = n, timeout, None, threading.Lock()

    def start(self):
        with self.lock:
            if self.turns is None:
                self.turns = Turns([Worker() for _ in range(self.n)])
        return self.turns

    def call(self, who, wait, name, *args):
        """CALLS[name](*args) in a worker, after waiting at most `wait` for a turn. A worker that dies or does not
        answer within the timeout is replaced, and the call is Busy."""
        turns = self.turns or self.start()
        w = turns.take(who, wait)
        try:
            w.conn.send((name, args))
            if not w.conn.poll(self.timeout):
                raise TimeoutError
            ok, out = w.conn.recv()
        except (OSError, EOFError, TimeoutError) as e:
            note(f"{name} ({args[NET[name]]}) " + (f"ran past {self.timeout:g} s" if isinstance(e, TimeoutError) else "lost its worker")
                 + ", a new worker took its place")
            w.stop()
            w = Worker()
            raise Busy from None
        finally:
            turns.give(who, w)
        if not ok:
            raise Failed(out)
        return out
