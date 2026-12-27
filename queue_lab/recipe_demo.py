"""Run four real Switchyard recipes only on disposable generated projects."""

from concurrent.futures import ProcessPoolExecutor

from .recipes import RecipeHost


def main():
    with RecipeHost(vitest=True) as host, ProcessPoolExecutor(1) as sender:
        api, web = host.client(), host.client()
        python = sender.submit(api.submit, "api", "unittest").result()
        vite, test, build = [
            web.submit("web", recipe, timeout=15)
            for recipe in ("vitest", "npm-test", "npm-build")
        ]
        if (
            web.status(test)["state"] != "queued"
            or web.status(build)["state"] != "queued"
        ):
            raise RuntimeError("Same-project exclusion failed")
        print("Two slots reserved; npm test and build are waiting for web.", flush=True)
        for group in (((api, python), (web, vite)), ((web, test),), ((web, build),)):
            for owner, ticket in group:
                prompt = owner.approval(ticket)
                print("Isolated CLI approval (scripted once):", prompt, flush=True)
                owner.decide(ticket, "once")
            for owner, ticket in group:
                row = owner.wait(ticket, seconds=60)
                check = row.get("check", {})
                print(
                    row["fixture"],
                    row["state"],
                    "exit",
                    row["exit_code"],
                    "tree empty",
                    check.get("tree_empty"),
                    flush=True,
                )
                print(check.get("stdout", ""), check.get("stderr", ""), flush=True)
                if (
                    row["state"] != "succeeded"
                    or row["exit_code"] != 0
                    or not check.get("tree_empty")
                    or not check.get("output_complete")
                ):
                    raise RuntimeError("Unsuccessful or unverified workload")
        if (host.projects / "web/dist/total.txt").read_text() != "42":
            raise RuntimeError("Unexpected build output")
    if host.projects.exists():
        raise RuntimeError("Lab cleanup incomplete")
    print("PASS: verified checkout total 42; disposable profiles and projects removed.")


if __name__ == "__main__":
    main()
