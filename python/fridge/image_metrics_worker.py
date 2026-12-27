"""A compute worker's units of image metrics (``python -m fridge.worker --kinds map_refit,image_metrics``).

The server offers a run's unit to a free worker (contract g14b): the unit's file names the samples to read, the time
box, the longest one image may take, the longest wait for memory for one sample and how many reads through the server
may go at once. The worker computes the ids in order for about the time box, finishes the images it began, and
answers for the ids up to the last one it began (``through``); the server checks the answer and writes it as its own.

It computes as the server does (backend/image_metrics.py): the eight numbers of the SDK's own function
(fridge.image_metrics_compute), in a pool of processes, as many as the machine has CPUs, at the lowest priority. A
sample whose computing takes a process down (a crash, the out-of-memory killer, a MemoryError) makes the pool's
samples compute each alone, in a process of its own whose ending is read: a memory error or a kill the worker did not
send is too large (memory), any other ending could not be decoded. An image that outlasts ``image_seconds`` in the pool
is computed alone too, where its process, and so the processor time it used, is known: ended at its limit there, it is
too large (time) only if its computing used the time (image_metrics_compute.used_its_time). Otherwise it was starved:
this machine was busy. The worker has no word for that to the server: it begins no more samples and its answer ends
just before that image, so the next unit begins with it; and a unit whose first image is starved is given back, for the
server to compute. On a platform that gives no such reading, past its limit in the pool is too large (time) at once.

Memory is this machine's own: the most (``memory_most``: its memory less a fifth, never more than its container's
limit) and free now (``memory_free``: what is available less a fifth), read at each admission. An object's bytes are
judged by twice their length before they are read, then the picture by its pixels (26 bytes a pixel) from its
header. A sample over the most is too large; one between the two waits, holding nothing, at most
``memory_wait_seconds``, the job's message saying so, then is short of memory.

Each sample is read by a link the server signs for that object (asked 256 at a time, never used past half its life),
or through the server, at most ``server_reads`` at once. A link that fails for a reason not the object's own (its host
can't be reached, a redirect, the wrong region) reads that sample through the server, and after the first host that
can't be reached every sample of that host is read so. Storage failing as a whole (a server error, a slow-down, a
second token-expired answer) is not a sample's outcome: the unit is reported as a failure that may pass, and the
server computes it. A link is never printed, stored or sent: error texts are cleaned of addresses (``clean``).

Tests stand in ``memory_most``, ``memory_free``, ``compute_step`` and ``alone_step``, and image_metrics_compute's
``processor_seconds`` and ``can_read_processor_seconds`` (looked up each time they are used), and set
``LINK_CONNECT_SECONDS``."""

import json
import multiprocessing
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import CancelledError, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import requests

from . import image_metrics_compute
from .core.client import WorkerLeaseLost, _json_detail

KIND = "image_metrics"
UNIT_FILE = "unit.json"
ANSWER_FILE = "answer.json"
# The job's message from the claim on (the server sets it); a wait for memory adds to it, and its end puts it back.
COMPUTING_MESSAGE = "A compute worker is computing"
# A link's connect timeout: an endpoint only the server reaches costs one of these a unit.
LINK_CONNECT_SECONDS = 3.0
# How long a read (a link's or the server's) may go without a byte.
READ_SECONDS = 60.0
LINKS_AT_ONCE = 256
BYTES_PER_PIXEL = 26  # a picture's need while it is computed, as the server counts it
KEEP_FREE_FRACTION = 0.20
_CHUNK = 1024**2

# The computing steps handed to processes, looked up each time: the SDK's own (tests stand in their own).
compute_step = image_metrics_compute.compute
alone_step = image_metrics_compute.alone


# --- Memory: this machine's own ------------------------------------------------------------------------------------


def _host_memory() -> tuple[int, int]:
    """(total, available) RAM in bytes: psutil where installed, else /proc/meminfo, else the page counts."""
    try:
        import psutil

        memory = psutil.virtual_memory()
        return int(memory.total), int(memory.available)
    except Exception:
        pass
    try:
        values = {}
        with open("/proc/meminfo") as meminfo:
            for line in meminfo:
                name, amount = line.split(":", 1)
                values[name] = int(amount.split()[0]) * 1024
        return values["MemTotal"], values["MemAvailable"]
    except Exception:
        pass
    try:
        page = os.sysconf("SC_PAGE_SIZE")
        return page * os.sysconf("SC_PHYS_PAGES"), page * os.sysconf("SC_AVPHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return 8 * 1024**3, 8 * 1024**3


def _cgroup_limit() -> Optional[int]:
    """This process's cgroup (v2) memory limit in bytes, or None without one."""
    try:
        with open("/proc/self/cgroup") as cgroup:
            path = next(line.split(":", 2)[2].strip() for line in cgroup if line.startswith("0::"))
        with open(os.path.join("/sys/fs/cgroup", path.lstrip("/"), "memory.max")) as limit:
            text = limit.read().strip()
        return None if text == "max" else int(text)
    except Exception:
        return None


def memory_most() -> int:
    """The most this worker's images can ever have: the machine's memory less a fifth, never more than its container's
    limit. A sample that alone needs more is too large for this worker."""
    total, _ = _host_memory()
    most = total - int(KEEP_FREE_FRACTION * total)
    limit = _cgroup_limit()
    return most if limit is None else min(most, limit)


def memory_free() -> int:
    """Free now: the memory available less a fifth of the machine's, never more than its container leaves."""
    from .core.dataset import _cgroup_headroom_bytes

    total, available = _host_memory()
    free = available - int(KEEP_FREE_FRACTION * total)
    headroom = _cgroup_headroom_bytes()
    return free if headroom is None else min(free, headroom)


# --- Words and outcomes --------------------------------------------------------------------------------------------

_ADDRESS = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_WITH_URL = re.compile(r"with url: \S+")  # how urllib3 prints a request's path and query, with no scheme
_SIGNED = re.compile(r"X-Amz-[A-Za-z0-9-]+=[^&\s]*")  # a link's signing, wherever it stands


def clean(text: Any) -> str:
    """`text` with every address taken out (an HTTP error's text holds its address, a link's included): a full
    address, the path and query after "with url: " (as a connection error prints them), and any X-Amz- parameter."""
    text = _ADDRESS.sub("<address>", str(text))
    text = _WITH_URL.sub("with url: <address>", text)
    return _SIGNED.sub("<signed>", text)


def _not_read(cause: str, code: Optional[str] = None) -> dict:
    return {"not_read": {"cause": cause, "code": code if cause == "refused" else None}}


def _too_large(reason: str, pixels: Optional[int] = None, length: Optional[int] = None) -> dict:
    return {"too_large": {"reason": reason, "pixels": pixels, "bytes": None if pixels is not None else length}}


class StorageWhole(Exception):
    """Storage failing as a whole (rule 5.8), with storage's code: the unit is reported as a failure that may pass."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Starved(Exception):
    """The unit's first sample reached its limit without its computing using the time: there is nothing to answer."""


class _Stopped(Exception):
    """The unit stops: the lease ended (lost or cancelled), or another sample failed the unit."""


def _cpus() -> int:
    return max(1, getattr(os, "process_cpu_count", os.cpu_count)() or 1)


# --- The computing processes ---------------------------------------------------------------------------------------

_pool: Optional[ProcessPoolExecutor] = None
_pool_lock = threading.Lock()


def _context():
    """forkserver where there is one, else spawn. Under forkserver the server process loads the SDK once, so each
    computing process forked from it starts with the SDK loaded and lowers its priority before it computes."""
    if "forkserver" in multiprocessing.get_all_start_methods():
        context = multiprocessing.get_context("forkserver")
        context.set_forkserver_preload(["fridge.image_metrics_compute"])  # no effect once the server runs
        return context
    return multiprocessing.get_context("spawn")


def _processes() -> ProcessPoolExecutor:
    """The computing processes, started on first use and kept, made again after one was lost."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(
                max_workers=_cpus(),
                mp_context=_context(),
                initializer=image_metrics_compute.start,
            )
        return _pool


def end_processes(pool: Optional[ProcessPoolExecutor] = None) -> None:
    """End the computing processes now, whatever they compute (all of them, or only if they are `pool`)."""
    global _pool
    with _pool_lock:
        if _pool is None or (pool is not None and _pool is not pool):
            return
        ending, _pool = _pool, None
    for process in list((getattr(ending, "_processes", None) or {}).values()):
        if process.is_alive():
            process.kill()
    ending.shutdown(wait=False, cancel_futures=True)


# --- Memory for the unit's samples ---------------------------------------------------------------------------------


class _Memory:
    """What the unit's samples hold, against free now read at each admission. A sample waits only holding nothing:
    for the others to give their memory back while they hold some, and, alone, for the machine's memory, at most the
    unit's wait, the job's message saying so."""

    def __init__(self, unit: "_Unit", wait_seconds: float):
        self.unit, self.wait_seconds = unit, wait_seconds
        self.held = 0
        self.waiting: dict[int, tuple[int, int]] = {}  # sample: (needed, free when its wait began)
        self.condition = threading.Condition()

    def try_take(self, need: int) -> bool:
        with self.condition:
            if self.held + need > memory_free():
                return False
            self.held += need
            return True

    def take(self, sample_id: int, need: int, size: dict) -> Optional[dict]:
        """None once `need` is taken; else the sample's outcome, short of memory, after its wait ran out."""
        since = None
        with self.condition:
            try:
                while True:
                    if self.unit.ended:
                        raise _Stopped()
                    free = memory_free()
                    if self.held + need <= free:
                        self.held += need
                        return None
                    if self.held == 0:  # alone, it does not fit the machine's memory now: its wait runs
                        if since is None:
                            since = time.monotonic()
                            self.waiting[sample_id] = (need, free)
                            self._say()
                        if time.monotonic() - since >= self.wait_seconds:  # what it needed, what was free at the end
                            return {"short_of_memory": {"needed": need, "free": max(0, free), **size}}
                    self.condition.wait(0.25)
            finally:
                if self.waiting.pop(sample_id, None) is not None:
                    self._say()

    def give(self, need: int) -> None:
        with self.condition:
            self.held -= need
            self.condition.notify_all()

    def _say(self) -> None:
        """The job's message: g14's words for the lowest sample waiting, or the worker's own message again."""
        if not self.waiting:
            self.unit.lease.message = COMPUTING_MESSAGE
            return
        sample_id = min(self.waiting)
        needed, free = self.waiting[sample_id]
        self.unit.lease.message = (
            f"{COMPUTING_MESSAGE}; waiting for memory for sample {sample_id}: it needs {-(-needed // 2**20)} MiB; "
            f"{max(0, free) // 2**20} MiB were free when it began to wait"
        )


# --- Reading a sample ----------------------------------------------------------------------------------------------


class _Opened:
    """A sample's file opened for reading: its length where the answer gave one, its body read when asked."""

    def __init__(self, response: requests.Response, done: Optional[Callable[[], None]] = None):
        self.response, self.done = response, done
        length = response.headers.get("Content-Length")
        self.length = int(length) if length is not None and length.isdigit() else None

    def read(self) -> bytes:
        data = b"".join(self.response.iter_content(_CHUNK))
        if self.length is not None and len(data) != self.length:
            raise requests.ConnectionError("the body ended short of its length")
        return data

    def close(self) -> None:
        try:
            self.response.close()
        finally:
            done, self.done = self.done, None
            if done is not None:
                done()


def _storage_code(response: requests.Response) -> Optional[str]:
    """Storage's error code from its answer's body (S3's `<Code>`), if any; the body is read and the answer closed."""
    try:
        match = re.search(rb"<Code>([^<]{1,100})</Code>", response.raw.read(8192) if response.raw else response.content)
        return match.group(1).decode(errors="replace") if match else None
    except Exception:
        return None
    finally:
        response.close()


class _Unit:
    """One unit's reading and computing, sample by sample, in threads, the computing in the processes."""

    def __init__(self, client, worker_id: str, job: dict, unit: dict, lease):
        self.client, self.worker_id, self.lease = client, worker_id, lease
        self.job_id, self.lease_token = job["id"], job["lease_token"]
        self.ids = [int(sample_id) for sample_id in unit["ids"]]
        self.seconds = float(unit["seconds"])
        self.image_seconds = float(unit["image_seconds"])
        self.memory = _Memory(self, float(unit["memory_wait_seconds"]))
        self.server_reads = threading.Semaphore(max(1, int(unit["server_reads"])))
        self.slots = threading.Semaphore(_cpus())
        self.links: dict[int, Any] = {}  # sample: (address, used no later than) or "server"
        self.links_lock = threading.Lock()
        # Each link host's first contact: "trying" while one sample makes it (the others wait), then "reached" or
        # "unreachable"; after it nothing waits for the host.
        self.hosts: dict[str, str] = {}
        self.hosts_changed = threading.Condition()
        self.starved: list[int] = []  # the samples that reached their limit without their computing using the time
        self.http = requests.Session()  # for links: it carries no token of this server
        self.stopped = threading.Event()
        from PIL import Image

        self.guard = Image.MAX_IMAGE_PIXELS  # Pillow's own size guard, judged here as the server judges it

    @property
    def ended(self) -> bool:
        return self.stopped.is_set() or self.lease.ended

    # The unit ---------------------------------------------------------------------------------------------------

    def run(self) -> dict:
        """The answer: the ids begun in the time box, in order, each with its entry, up to the first that was starved.
        Raises Starved where that is the unit's first, StorageWhole, WorkerLeaseLost, _Stopped, or another sample's
        error."""
        begun: dict[int, Any] = {}
        ahead = threading.Semaphore(_cpus() + 2)  # read ahead of the computing
        started = time.monotonic()
        threads = ThreadPoolExecutor(max_workers=_cpus() + 2, thread_name_prefix="fridge-image-metrics")

        def turn() -> bool:
            """A place to begin the next sample; False once the unit stops (ended, or a sample failed it or was
            starved)."""
            while not ahead.acquire(timeout=0.25):
                if self.ended or self.starved or _failed(begun):
                    return False
            if self.ended or self.starved or _failed(begun):
                ahead.release()
                return False
            return True

        try:
            for sample_id in self.ids:
                if begun and time.monotonic() - started >= self.seconds:  # the time box: begin no more
                    break
                if not turn():
                    break
                future = threads.submit(self._sample, sample_id)
                future.add_done_callback(lambda _: ahead.release())
                begun[sample_id] = future
            first: Optional[BaseException] = None
            for future in begun.values():
                try:
                    future.result()
                except BaseException as error:
                    if first is None or _rank(error) < _rank(first):
                        first = error
                    self.stopped.set()
            if first is not None:
                raise first
            if self.lease.ended:
                raise _Stopped()
        except BaseException:
            self.stopped.set()
            end_processes()
            raise
        finally:
            threads.shutdown(wait=True)
            self.http.close()
        if self.starved:  # not answered, nor what was begun after it: the next unit begins with it
            first_starved = min(self.starved)
            begun = {sample_id: future for sample_id, future in begun.items() if sample_id < first_starved}
            if not begun:
                raise Starved(f"the computing of sample {first_starved} got too little processor time on this machine")
        through = max(begun)
        return {"through": through, "samples": {str(sample_id): begun[sample_id].result() for sample_id in begun}}

    # One sample -------------------------------------------------------------------------------------------------

    def _sample(self, sample_id: int) -> dict:
        held = [0]
        try:
            return self._measured(sample_id, held)
        finally:
            if held[0]:
                self.memory.give(held[0])

    def _measured(self, sample_id: int, held: list) -> dict:
        opened = self._open(sample_id)
        if isinstance(opened, dict):
            return opened
        length = opened.length
        if length is not None:  # its bytes judged before they are read
            if 2 * length > memory_most():
                opened.close()
                return _too_large("memory", length=length)
            if not self.memory.try_take(2 * length):
                opened.close()
                waited = self.memory.take(sample_id, 2 * length, {"pixels": None, "bytes": length})
                if waited is not None:
                    return waited
                held[0] = 2 * length
                opened = self._open(sample_id)
                if isinstance(opened, dict):
                    return opened
            else:
                held[0] = 2 * length
        data = self._body(sample_id, opened)
        if isinstance(data, dict):
            return data
        length = len(data) if length is None else length
        header = self._computed(sample_id, "header", data, None, length)
        if isinstance(header, dict):
            return header
        width, height = header[1]
        pixels = int(width) * int(height)
        whole = pixels * BYTES_PER_PIXEL + 2 * length
        if whole > memory_most():
            return _too_large("memory", pixels=pixels)
        if self.guard and pixels > 2 * self.guard:
            return _not_read("size_guard")
        if not self.memory.try_take(whole - held[0]):  # nothing waits while it holds: give the bytes back first
            self.memory.give(held[0])
            held[0], data = 0, b""
            waited = self.memory.take(sample_id, whole, {"pixels": pixels, "bytes": None})
            if waited is not None:
                return waited
            held[0] = whole
            opened = self._open(sample_id)
            if isinstance(opened, dict):
                return opened
            data = self._body(sample_id, opened)
            if isinstance(data, dict):
                return data
        else:
            held[0] = whole
        computed = self._computed(sample_id, "compute", data, pixels, length)
        return computed if isinstance(computed, dict) else {"computed": computed[1]}

    def _computed(self, sample_id: int, step: str, data: bytes, pixels: Optional[int], length: int) -> Any:
        """The step's answer ('ok', value), or the sample's outcome: in the pool, or alone after a process was lost or
        the sample reached its limit in the pool, where the processor time it used is not known. (Where this platform
        gives no such time, the pool's limit decides, as there is nothing more to learn alone.) A starved sample's
        outcome is {}, which is never sent."""
        function = image_metrics_compute.header if step == "header" else compute_step
        answer = self._pooled(function, data)
        if answer == "limit" and not image_metrics_compute.can_read_processor_seconds():
            answer = ("limit", None)
        elif answer in ("lost", "limit"):
            if answer == "limit":
                self._say_limit(sample_id, "what it used is not known beside the others, so it is computed alone")
            answer = self._alone(step, data)
        status, value = answer
        if status == "ok":
            return answer
        if status == "error":
            known = ("unidentified", "missing", "refused", "undecodable")
            return _not_read(value if value in known else "undecodable")
        if status == "limit":
            no_reading = "there is no reading of the processor time it used"
            self._say_limit(sample_id, no_reading if value is None else f"it had used {value:.2f} s of processor time")
            if image_metrics_compute.used_its_time(value, self.image_seconds):
                return _too_large("time", pixels, length)
            self.starved.append(sample_id)
            return {}
        if status == "memory" or value == "kill":
            return _too_large("memory", pixels, length)
        return _not_read("undecodable")

    def _say_limit(self, sample_id: int, said: str) -> None:
        """The only record of what an image that reached its limit had used."""
        print(
            f"Job {self.job_id}: sample {sample_id} reached its limit of {self.image_seconds:g} s: {said}",
            file=sys.stderr,
        )

    def _pooled(self, function: Callable, data: bytes) -> Any:
        """The step's answer from the pool, 'lost' where a process of the pool was lost, or 'limit' where the step
        reached its limit."""
        with self.slots:
            pool = _processes()
            try:
                future = pool.submit(function, data)
            except (BrokenProcessPool, RuntimeError):
                end_processes(pool)
                return "lost"
            ends = time.monotonic() + self.image_seconds
            while True:
                if self.ended:
                    future.cancel()
                    raise _Stopped()
                try:
                    return future.result(timeout=min(0.25, max(0.0, ends - time.monotonic())))
                except FutureTimeout:
                    if time.monotonic() >= ends:  # the pool's processes are ended: the others go alone
                        end_processes(pool)
                        return "limit"
                except (BrokenProcessPool, MemoryError, CancelledError):
                    end_processes(pool)
                    return "lost"

    def _alone(self, step: str, data: bytes) -> tuple:
        """One step in a process of its own whose ending is read: its answer, ('ended', 'kill' | 'crash') where it gave
        none, or ('limit', the processor time it had used or None) where it reached its limit and was ended here."""
        with self.slots:
            context = _context()
            receiving, sending = context.Pipe(duplex=False)
            process = context.Process(target=alone_step, args=(sending, step, data), daemon=True)
            process.start()
            sending.close()
            answer: Any = None
            ends = time.monotonic() + self.image_seconds
            try:
                while answer is None:
                    if self.ended:
                        raise _Stopped()
                    if receiving.poll(0.25):
                        try:
                            answer = receiving.recv()
                        except EOFError:  # it ended without answering
                            break
                    elif not process.is_alive():
                        break
                    elif time.monotonic() >= ends:
                        able = image_metrics_compute.can_read_processor_seconds()
                        used = image_metrics_compute.processor_seconds(process.pid) if able else None
                        if able and used is None and time.monotonic() < ends + 30:
                            continue  # it ended by itself just now: its ending is read as any other's
                        answer = ("limit", used)
                        process.kill()
                process.join(30)
            finally:
                if process.is_alive():
                    process.kill()
                receiving.close()
        if answer is not None:
            return answer
        return ("ended", "kill" if process.exitcode == -getattr(signal, "SIGKILL", 9) else "crash")

    # Reading ----------------------------------------------------------------------------------------------------

    def _open(self, sample_id: int) -> Any:
        """The sample opened (_Opened), or its outcome: by its link, else through the server. A link past half its
        life when its request would go is not used: it is asked again (that is not the token-expired case)."""
        expired = False
        while True:
            link = self._link(sample_id, fresh=expired)
            if link == "server":
                break
            opened = self._open_link(*link)
            if opened == "stale":
                continue
            if opened == "expired":  # asked again once; a second is storage as a whole
                if expired:
                    raise StorageWhole("ExpiredToken")
                expired = True
                continue
            if opened is not None:
                return opened
            break
        return self._open_server(sample_id)

    def _link(self, sample_id: int, fresh: bool = False) -> Any:
        """(the sample's link, the moment after which it is not used: half its life) or "server", asked with the
        unit's next ones where it has none still to use, or `fresh` (a token-expired answer)."""
        with self.links_lock:
            link = self.links.get(sample_id)
            if not fresh and link is not None and (link == "server" or time.monotonic() < link[1]):
                return link
            if self.ended:
                raise _Stopped()
            following = self.ids[self.ids.index(sample_id) :][:LINKS_AT_ONCE]
            asked = time.monotonic()
            answer = self.client.worker_sample_links(self.worker_id, self.job_id, self.lease_token, following)
            for key, given in answer.items():
                if "url" in given:
                    self.links[int(key)] = (given["url"], asked + float(given["seconds"]) / 2)
                else:
                    self.links[int(key)] = "server"
            return self.links[sample_id]

    def _contact(self, host: str) -> Optional[bool]:
        """Whether this sample makes the host's first contact (True: it reports it, `_contacted`), may go on (None),
        or reads through the server (False: the host could not be reached). Only while another sample makes the first
        contact does it wait, so an unreachable host costs one timeout a unit."""
        with self.hosts_changed:
            while True:
                state = self.hosts.get(host)
                if state is None:
                    self.hosts[host] = "trying"
                    return True
                if state == "reached":
                    return None
                if state == "unreachable":
                    return False
                if self.ended:
                    raise _Stopped()
                self.hosts_changed.wait(0.25)

    def _contacted(self, host: str, state: Optional[str]) -> None:
        with self.hosts_changed:
            if state is None:
                self.hosts.pop(host, None)  # it made no contact: the next sample tries
            else:
                self.hosts[host] = state
            self.hosts_changed.notify_all()

    def _open_link(self, address: str, use_by: float) -> Any:
        """The object by its link: _Opened, its outcome (missing, refused), 'expired', 'stale' (past half its life when
        its request would go: ask again), or None where the link fails for a reason not the object's own (read it
        through the server)."""
        host = urlsplit(address).netloc
        first = self._contact(host)
        if first is False:
            return None
        reached: Optional[str] = None
        try:
            if time.monotonic() >= use_by:  # judged as the request goes, after any wait for the host
                return "stale"
            try:
                response = self.http.get(
                    address,
                    stream=True,
                    timeout=(LINK_CONNECT_SECONDS, READ_SECONDS),
                    allow_redirects=False,
                )
            except requests.ConnectionError:  # its host can't be reached (a connect timeout included)
                reached = "unreachable"
                return None
            except requests.RequestException:
                reached = "reached"
                return None
            reached = "reached"
        finally:
            if first:
                self._contacted(host, reached)
        if response.status_code == 200:
            return _Opened(response)
        status, code = response.status_code, _storage_code(response)
        if code == "ExpiredToken":
            return "expired"
        if status == 404:
            return _not_read("missing")
        if status == 403:
            return _not_read("refused", code or "403")
        if status >= 500 or status == 429:
            raise StorageWhole(code or str(status))
        return None  # a redirect, the wrong region: not the object's own

    def _open_server(self, sample_id: int) -> Any:
        """The sample through the server, at most `server_reads` at once (the read holds its turn until closed)."""
        while not self.server_reads.acquire(timeout=0.25):
            if self.ended:
                raise _Stopped()
        try:
            response = self.client.open_worker_sample(self.worker_id, self.job_id, self.lease_token, sample_id)
        except BaseException:
            self.server_reads.release()
            raise
        if response.status_code == 200:
            return _Opened(response, self.server_reads.release)
        try:
            detail = _json_detail(response)
        finally:
            response.close()
            self.server_reads.release()
        code = detail.get("code") if isinstance(detail, dict) else None
        storage_code = detail.get("storage_code") if isinstance(detail, dict) else None
        if code == "missing":
            return _not_read("missing")
        if code == "refused":
            return _not_read("refused", storage_code)
        if code == "storage":
            raise StorageWhole(storage_code or "storage")
        response.raise_for_status()
        raise requests.HTTPError(f"{response.status_code} reading sample {sample_id} through the server")

    def _body(self, sample_id: int, opened: _Opened) -> Any:
        """The opened file's bytes; a link's body that breaks off is read through the server instead."""
        through_server = opened.done is not None
        try:
            return opened.read()
        except requests.RequestException:
            if through_server:
                raise StorageWhole("read")
        finally:
            opened.close()
        again = self._open_server(sample_id)
        if isinstance(again, dict):
            return again
        try:
            return again.read()
        except requests.RequestException:
            raise StorageWhole("read") from None
        finally:
            again.close()


def _failed(begun: dict) -> bool:
    return any(future.done() and future.exception() is not None for future in begun.values())


def _rank(error: BaseException) -> int:
    """Which of several samples' errors the unit reports: a lost lease, then storage as a whole, then anything else,
    then a stop that only followed another."""
    if isinstance(error, WorkerLeaseLost):
        return 0
    if isinstance(error, StorageWhole):
        return 1
    return 3 if isinstance(error, _Stopped) else 2


# --- The unit, from claim to complete ------------------------------------------------------------------------------


def compute_unit(client, worker_id: str, job: dict, folder: Path, lease, retrying) -> None:
    """A claimed unit: its file, its samples computed, the answer uploaded and completed. Storage failing as a whole,
    or anything else that ends the unit, is reported as a failure that may pass (the server computes the unit); a unit
    whose first image is starved is given back, which counts no failed try and hands it to the server too; a lost
    lease stops without reporting; a cancel gives the job back. An answer the server refuses (422) is not followed by
    a failure, and an answer refused at upload (413) is never completed: it is reported as a failure."""
    job_id, lease_token = job["id"], job["lease_token"]

    def fail(kind: str, message: str) -> None:
        print(f"Job {job_id}: {clean(message)}", file=sys.stderr)
        retrying(lease, client.fail_worker_job, worker_id, job_id, lease_token, kind, clean(message), retryable=True)

    retrying(lease, client.download_worker_file, worker_id, job_id, lease_token, UNIT_FILE, folder / UNIT_FILE)
    unit = json.loads((folder / UNIT_FILE).read_text())
    print(f"Took job {job_id}: image metrics of {len(unit['ids']):,} samples, unit {unit['unit']}", flush=True)
    try:
        answer = _Unit(client, worker_id, job, unit, lease).run()
    except StorageWhole as whole:
        return fail("StorageUnavailable", f"storage did not answer as it should ({whole.code}); the server computes it")
    except Starved as starved:
        print(f"Job {job_id}: {starved}; given back, the server computes it", file=sys.stderr)
        retrying(lease, client.release_worker_job, worker_id, job_id, lease_token)
        return
    except _Stopped:
        answer = None
    except (WorkerLeaseLost, KeyboardInterrupt):
        raise
    except Exception as error:
        return fail(type(error).__name__[:100], f"the unit could not be computed here: {error}")
    if lease.lost.is_set():
        print(f"Stopped job {job_id}: {lease.reason}", file=sys.stderr)
        return
    if lease.cancelled.is_set() or answer is None:
        retrying(lease, client.release_worker_job, worker_id, job_id, lease_token)
        print(f"Job {job_id} was cancelled; given back")
        return
    path = folder / ANSWER_FILE
    path.write_text(json.dumps(answer, separators=(",", ":"), allow_nan=True))
    try:
        retrying(lease, client.upload_worker_file, worker_id, job_id, lease_token, ANSWER_FILE, path)
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 413:  # never completed (17.9)
            return fail("AnswerTooLarge", "the server took no answer this large")
        raise
    try:
        done = retrying(lease, client.complete_worker_job, worker_id, job_id, lease_token)
    except requests.HTTPError as error:
        detail = _json_detail(error.response) if error.response is not None else None
        if isinstance(detail, dict) and detail.get("code") == "answer_refused":  # the server has the unit now (4.2)
            print(f"Job {job_id}: the server refused the answer: {clean(detail.get('message'))}", file=sys.stderr)
            return
        raise
    print(
        f"Computed job {job_id} through sample {answer['through']} ({len(answer['samples']):,} samples); "
        f"the server writes them ({done.get('state')})",
        flush=True,
    )
