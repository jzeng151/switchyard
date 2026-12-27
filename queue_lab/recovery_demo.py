"""Kill a disposable scheduler, then recover through a new host."""

import os
import tempfile
from multiprocessing import get_context
from unittest.mock import patch

from . import SharedQueue
from .coordinator import scratch_root


def _host(pipe):
    with SharedQueue(recovery="example") as host:
        pipe.send(host.client())
        if pipe.poll(15) and pipe.recv() == "crash":
            os._exit(17)  # Skip context exit; Windows owns process-tree cleanup.


def _crash():
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_host, args=(child,))
    process.start()
    child.close()
    try:
        if not parent.poll(8):
            raise TimeoutError("Host startup timed out")
        owner = parent.recv()
        done = owner.submit("alpha", "pass")
        success = owner.wait(done)
        active = owner.submit("alpha", "tree")
        owner.ready(active)
        queued = owner.submit("alpha", "pass")
        if owner.status(queued)["state"] != "queued":
            raise RuntimeError("Expected a blocked successor")
        print(f"Host {process.pid}: finished, running and queued. Forcing exit.")
        parent.send("crash")
        process.join(5)
        if process.exitcode != 17:
            raise RuntimeError("Did not observe the expected scheduler crash")
        return owner, success
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()
            process.join(5)
        process.close()


def main():
    with (
        tempfile.TemporaryDirectory(dir=scratch_root()) as root,
        patch.dict(os.environ, QUEUE_LAB_SCRATCH=root),
    ):
        previous, success = _crash()
        with SharedQueue(recovery="example") as host:
            owner = host.reconnect(previous)
            done, lost, pending = owner.tickets()
            if owner.wait(done) != success or success["state"] != "succeeded":
                raise RuntimeError("Lost the completed result")
            if owner.wait(lost)["state"] != "interrupted":
                raise RuntimeError("Did not record the interruption")
            if owner.wait(pending)["state"] != "succeeded":
                raise RuntimeError("Waiting job did not resume")
            print(
                f"Replacement {os.getpid()}: preserved success, interrupted tree, resumed successor."
            )
            retry = owner.submit("alpha", "tree")
            owner.ready(retry)
            owner.release(retry)
            if retry == lost or owner.wait(retry)["state"] != "succeeded":
                raise RuntimeError("Fresh submission failed")
    print("PASS: only the explicit retry reran the tree. Demo storage removed.")


if __name__ == "__main__":
    main()
