"""CLI approval channel.
  python -m gardener.approve list <workflow_id>
  python -m gardener.approve yes|no <workflow_id> <proposal_id>...   (ids may be prefixes ending in '*', e.g. 'move:inbox/*')"""
import asyncio, os, sys
from temporalio.client import Client
from .workflows import Decision, ReorgPlanWorkflow


async def main(argv: list[str]) -> None:
    client = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    h = client.get_workflow_handle(argv[1])
    pending = await h.query(ReorgPlanWorkflow.pending)
    if argv[0] == "list":
        for p in pending:
            print(f"{p.id}\t{p.confidence}\t{p.reason}\t-> {p.payload.get('to')}")
        return
    ids = []
    for pat in argv[2:]:
        ids += [p.id for p in pending if (p.id.startswith(pat[:-1]) if pat.endswith("*") else p.id == pat)]
    await h.signal(ReorgPlanWorkflow.decide, Decision(ids, argv[0] == "yes"))
    print(f"sent {argv[0]} for {len(ids)} proposals")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
