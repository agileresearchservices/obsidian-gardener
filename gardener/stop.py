"""Stop applying and stop the chat: the batch being written finishes, no further batch starts, and a chat turn is cancelled before its next step.

  gardener stop

Changes already applied stay (`gardener undo --list` reverses them); what was not reached is left for a later run."""
from __future__ import annotations
import argparse, asyncio, sys
from temporalio.client import Client
from .paths import temporal_address

CHATS = 'WorkflowType="ChatWorkflow" AND ExecutionStatus="Running"'
RUNNING = 'WorkflowType="ApplyBatchesWorkflow" AND ExecutionStatus="Running"'


async def stop() -> int:
    client = await Client.connect(temporal_address())
    ids = [w.id async for w in client.list_workflows(RUNNING)]
    for wid in ids:
        await client.get_workflow_handle(wid).signal("halt")
    chats = [w.id async for w in client.list_workflows(CHATS)]
    for wid in chats:
        await client.get_workflow_handle(wid).signal("cancel_turn")
    if chats:
        print(f"cancelled the turn in {len(chats)} chat conversation(s)")
    print(f"stopping {len(ids)} apply run(s) after the batch in progress; `gardener undo --list` shows what was applied"
          if ids else "nothing is being applied right now")
    return 0


def main(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="gardener stop", description=__doc__.splitlines()[0]).parse_args(argv)
    return asyncio.run(stop())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
