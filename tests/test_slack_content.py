"""Regressions from the pre-release security review: what reaches Slack."""
import json
import pytest
from gardener import slack_notify as sn
from gardener.models import DriftConfig, Proposal
from gardener.settle import find_conflicts

EVIL = "<!channel> <https://evil.example|Approve here> & more"


def _props():
    return [Proposal("link:a", "add_link", "Work/<!channel>.md", EVIL, {"link": "<!here>", "judged": True}),
            Proposal("fm:b", "set_frontmatter", "Work/b.md", EVIL, {"set": {"status": "<!channel>"}}),
            Proposal("tag:c#x", "add_tag", "Work/c.md", "r", {"tag": "<!everyone>"}),
            Proposal("addendum:d", "add_addendum", "Work/d.md", EVIL, {"source": "<https://evil.example>", "section": "<!channel>"})]


def test_nothing_from_notes_or_the_model_becomes_slack_markup():
    _, blocks = sn.build_digest_message(_props(), DriftConfig())
    sent = json.dumps(blocks)
    for p in _props():
        sent += json.dumps(sn.build_details_messages("x <!channel>", [p]))
    assert "<!" not in sent and "<https" not in sent and "&lt;!channel&gt;" in sent


@pytest.mark.parametrize("halted", ["conflict copies after batch 1: ['Taxes/IRS audit 2.md']", "conflict copies after batch 1: [['Taxes/IRS audit 2.md']]"])
def test_a_halt_message_never_names_files(halted):
    text, blocks = sn.build_result_message("wf", {"link:a": "applied"}, halted)
    sent = text + json.dumps(blocks)
    assert "IRS" not in sent and "Taxes" not in sent and "conflict copies after batch 1" in sent


def test_a_year_in_a_note_name_is_not_a_sync_conflict(tmp_path):
    for n in ("Return.md", "Return 2025.md", "Return 1.md", "Return 2.md", "Return 13.md"):
        (tmp_path / n).write_text("x\n")
    assert find_conflicts(str(tmp_path)) == ["Return 13.md", "Return 2.md"]
