"""Custom Temporal search attributes, so the Web UI and `temporal workflow list` can filter runs by what Gardener did:

    temporal workflow list --query 'GardenerOutcome="suppressed-floor"'
    temporal workflow list --query 'GardenerJob="links" AND GardenerAction="add_link"'

They must be registered on the server BEFORE a workflow upserts them (an unregistered attribute fails the workflow task), so the
worker calls `ensure()` before it polls. Workflows only upsert when `search_attributes` is true in config.json."""
from __future__ import annotations
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
from temporalio.common import SearchAttributeKey

JOB = SearchAttributeKey.for_keyword("GardenerJob")
ACTIONS = SearchAttributeKey.for_keyword_list("GardenerAction")
OUTCOMES = SearchAttributeKey.for_keyword_list("GardenerOutcome")
ALL = {"GardenerJob": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD, "GardenerAction": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD_LIST,
       "GardenerOutcome": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD_LIST}


async def ensure(client, namespace: str = "default") -> list[str]:
    """Register the attributes that are missing; returns the names added. Safe to call on every start."""
    try:
        existing = (await client.operator_service.list_search_attributes(
            __import__("temporalio.api.operatorservice.v1", fromlist=["ListSearchAttributesRequest"]).ListSearchAttributesRequest(namespace=namespace))).custom_attributes
    except Exception:  # noqa: BLE001 - listing is a nicety; adding below tolerates "already exists"
        existing = {}
    missing = {k: v for k, v in ALL.items() if k not in existing}
    if not missing:
        return []
    try:
        await client.operator_service.add_search_attributes(AddSearchAttributesRequest(namespace=namespace, search_attributes=missing))
    except Exception as e:  # noqa: BLE001
        if "already exist" in str(e).lower():
            return []
        raise
    return sorted(missing)
