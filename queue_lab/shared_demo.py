"""Run a broker and three successive Windows client processes."""

import os
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

from . import SharedQueue


def worker():
    return ProcessPoolExecutor(1, mp_context=get_context("spawn"))


def call(process, operation, *args):
    return process.submit(operation, *args).result(timeout=8)


def require(condition):
    if not condition:
        raise RuntimeError("unexpected shared queue result")


def main():
    with SharedQueue() as host, worker() as peer:
        amber, indigo = host.client(), host.client()
        with worker() as first:
            first_pid = call(first, os.getpid)
            a = call(first, amber.submit, "alpha", "tree")
            call(first, amber.ready, a)
            pending = call(first, amber.submit, "alpha", "pass")
            b = call(peer, indigo.submit, "beta", "hold")
            call(peer, indigo.ready, b)
            require(call(first, amber.status, a)["state"] == "running")
            require(call(first, amber.status, pending)["state"] == "queued")
            print(
                f"Clients {first_pid} and {call(peer, os.getpid)}: alpha and beta running, next alpha queued."
            )

        # The first client is gone. Its authority, not its process ID, identifies it.
        require(call(peer, indigo.tickets) == [b])
        try:
            call(peer, indigo.cancel, a)
        except ValueError:
            print("Other client cannot cancel alpha even with its ticket ID.")
        else:
            raise RuntimeError("cross-client cancellation was not refused")

        with worker() as replacement:
            tickets = call(replacement, amber.tickets)
            require(tickets == [a, pending])
            active, waiting = tickets
            require(call(replacement, amber.status, active)["state"] == "running")
            require(call(replacement, amber.status, waiting)["state"] == "queued")
            print(
                f"New process {call(replacement, os.getpid)} recovered both alpha tickets."
            )
            require(call(replacement, amber.cancel, active))
            stopped = call(replacement, amber.wait, active, 5)
            finished = call(replacement, amber.wait, waiting, 5)
            require(
                stopped["state"] == "cancelled" and finished["state"] == "succeeded"
            )
            require(stopped["finished"] <= finished["started"])
            print(
                "Alpha cancelled and drained before the next alpha started and passed."
            )
        require(call(peer, indigo.status, b)["state"] == "running")
        call(peer, indigo.release, b)
        require(call(peer, indigo.wait, b, 5)["state"] == "succeeded")
    print("PASS: beta unaffected; clients and broker closed.")


if __name__ == "__main__":
    main()
