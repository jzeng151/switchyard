"""Interactive scheduling pilot for generated Windows projects only."""

import argparse
import ctypes
import msvcrt
import secrets
import sys
from ctypes import wintypes
from time import monotonic, sleep

from .recipes import RecipeHost
from .shared import SubmissionUncertain

HELP = """Disposable projects: api unittest | slow unittest | web npm-test | web npm-build
submit NAME PROJECT RECIPE [SECONDS]   (1-15, default 10)
jobs | review NAME | wait NAME | stop NAME | help | quit
Repeat an identical submission to recover its ticket. Use a new name for a new run."""


def _summary(name, row):
    text = f"{name}: {row['project']} / {row['fixture']} {row['state']}"
    if "admission" in row:
        text += f" (headroom: {row['admission']})"
    if row["state"] == "awaiting_approval":
        return f"{text}; use review {name}"
    if "finished" not in row:
        return text
    check = row.get("check", {})
    elapsed = (check.get("metrics") or {}).get("elapsed_seconds")
    execution = "n/a" if elapsed is None else f"{elapsed:.3f}s"
    start = row["started"]
    if start is None and row["state"] == "cancelled":
        text += f" queued_until_cancel={row['finished'] - row['submitted']:.3f}s"
    else:
        delay = "n/a" if start is None else f"{start - row['submitted']:.3f}s"
        text += f" queue={delay}"
    text += f" execution={execution}"
    if check.get("tree_empty") is True:
        text += " tree empty"
    if row["state"] in ("unconfirmed", "dispatch_failed", "cleanup_unverified"):
        text += " — outcome uncertain; do not retry automatically"
    return text


def _wait(client, ticket):
    # A pending decision needs operator input. Don't wait for it to expire.
    deadline = monotonic() + 10
    while True:
        row = client.status(ticket)
        remaining = deadline - monotonic()
        if "finished" in row or row["state"] == "awaiting_approval" or remaining <= 0:
            return row
        sleep(min(0.2, remaining))


def _review(client, name, ticket, read, write):
    row = client.status(ticket)
    if row["state"] not in ("preparing", "awaiting_approval"):
        write(_summary(name, row))
        return
    prompt = client.approval(ticket, seconds=15)
    write(prompt)
    # Tie the response to this display, not just a reusable request label.
    expected = f"once {name} {secrets.token_hex(3)}"
    write(f"Any other answer denies. To approve this check only, type: {expected}")
    choice = "once" if read("decision> ") == expected else "deny"
    client.decide(ticket, choice)
    write(f"{name}: sent {choice}; use wait {name} to confirm the outcome.")


def run_console(client, *, read=input, write=print):
    """One owner's console. The caller owns the host and its lifetime."""
    tickets = {}
    write(HELP)
    while True:
        try:
            parts = read("pilot> ").split()
            match parts:
                case ["quit"]:
                    return
                case ["jobs"]:
                    if not tickets:
                        write("No submissions in this console.")
                    for name, ticket in tickets.items():
                        write(_summary(name, client.status(ticket)))
                case ["submit", name, project, recipe, *args] if len(args) <= 1:
                    if args and args[0] not in {str(n) for n in range(1, 16)}:
                        raise ValueError("Use 1-15 whole seconds")
                    ticket = client.submit(
                        project,
                        recipe,
                        timeout=int(args[0]) if args else 10,
                        request_id=name,
                    )
                    tickets[name] = ticket
                    write(_summary(name, client.status(ticket)))
                case ["review" | "stop" | "wait" as action, name]:
                    if name not in tickets:
                        raise ValueError("Unknown name in this console")
                    ticket = tickets[name]
                    if action == "review":
                        _review(client, name, ticket, read, write)
                    elif action == "stop":
                        accepted = client.cancel(ticket)
                        write(
                            "Stop requested; wait for confirmation."
                            if accepted
                            else "No new stop requested."
                        )
                    else:
                        write(_summary(name, _wait(client, ticket)))
                case _:
                    write(HELP)
        except (EOFError, KeyboardInterrupt):
            return
        except SubmissionUncertain:
            write("Submission uncertain. Repeat only the identical submit command.")
        except TimeoutError:
            write("Caller wait ended. Check jobs; no decision or stop sent.")
        except ConnectionError:
            write("Reply unavailable. Check jobs; do not replay decisions.")
        except (ValueError, RuntimeError) as exc:
            write(f"Request declined: {exc}")


def _console(stream):
    # Windows NUL is a character device too: isatty alone accepts it.
    try:
        if stream is None or not stream.isatty():
            return False
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = wintypes.DWORD()
        return bool(
            ctypes.WinDLL("kernel32").GetConsoleMode(
                wintypes.HANDLE(handle), ctypes.byref(mode)
            )
        )
    except (OSError, ValueError):
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--disposable",
        required=True,
        action="store_true",
        help="create temporary projects for this session",
    )
    parser.add_argument(
        "--adaptive",
        action="store_true",
        help="limit new admissions by local CPU and available RAM",
    )
    args = parser.parse_args(argv)
    if not _console(sys.stdin) or not _console(sys.stdout):
        parser.error("Use an interactive terminal for input and output")
    with RecipeHost(adaptive=args.adaptive) as host:
        if args.adaptive:
            print("Adaptive admission: queued checks wait for CPU and RAM headroom.")
        run_console(host.client())


if __name__ == "__main__":
    main()
