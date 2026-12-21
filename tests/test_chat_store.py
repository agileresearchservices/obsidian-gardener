"""The chat transcript stays valid for the model and is written once, whatever is retried, cancelled or decided while a turn runs."""
from gardener import chat_store

CONVO = "chat-12345678-1234-1234-1234-123456789012"


def test_a_keyed_message_is_added_once(tmp_path):
    assert chat_store.append(tmp_path, CONVO, {"role": "user", "content": "hi"}, "k1")
    assert not chat_store.append(tmp_path, CONVO, {"role": "user", "content": "hi"}, "k1")
    assert len(chat_store.load(tmp_path, CONVO)) == 1


def test_tokens_are_summed_from_the_transcript(tmp_path):
    chat_store.append(tmp_path, CONVO, {"role": "assistant", "content": [], "tokens": 30})
    chat_store.append(tmp_path, CONVO, {"role": "assistant", "content": [], "tokens": 12})
    assert chat_store.tokens_used(tmp_path, CONVO) == 42


def test_an_unanswered_tool_request_gets_an_error_result(tmp_path):
    chat_store.append(tmp_path, CONVO, {"role": "user", "content": "q"})
    chat_store.append(tmp_path, CONVO, {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "search_notes", "input": {}}]})
    chat_store.append(tmp_path, CONVO, {"role": "user", "content": "[Gardener] note"})
    sent = chat_store.for_model(chat_store.load(tmp_path, CONVO))
    assert sent[2]["content"][0]["tool_use_id"] == "t1" and sent[2]["content"][0]["is_error"]
    assert sent[1]["role"] == "assistant" and sent[3]["content"] == "[Gardener] note"


def test_old_tool_results_are_shortened(tmp_path):
    for i in range(4):
        chat_store.append(tmp_path, CONVO, {"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "read_note", "input": {}}]})
        chat_store.append(tmp_path, CONVO, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "x" * 5000}]})
    sent = chat_store.for_model(chat_store.load(tmp_path, CONVO))
    sizes = [len(m["content"][0]["content"]) for m in sent if m["role"] == "user"]
    assert sizes[-2:] == [5000, 5000] and all(n < 900 for n in sizes[:-2])
