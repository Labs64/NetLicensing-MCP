"""Regressions for argument handling that disagreed with the NetLicensing sandbox."""

from unittest.mock import AsyncMock, patch

import pytest

from netlicensing_mcp import app, server
from netlicensing_mcp.client import NetLicensingError
from netlicensing_mcp.tools import transactions


def test_instructions_spell_parent_feature_as_the_api_does():
    assert "`parentFeature` (Rental)" in app.INSTRUCTIONS


@pytest.mark.parametrize("source", ["SHOP", "AUTO_LICENSE_CREATE", "OBTAIN_BUNDLE"])
async def test_create_transaction_accepts_api_sources(source):
    with patch.object(transactions, "nl_post", AsyncMock(return_value={})) as post:
        await transactions.create_transaction("PENDING", source)
    assert post.call_args[0][1]["source"] == source


async def test_create_transaction_rejects_bare_auto_before_any_request():
    with patch.object(transactions, "nl_post", AsyncMock()) as post:
        with pytest.raises(NetLicensingError, match="AUTO_LICENSE_CREATE"):
            await transactions.create_transaction("PENDING", "AUTO")
    post.assert_not_called()


def test_delete_bundle_does_not_promise_a_cascade():
    doc = server.netlicensing_delete_bundle.__doc__ or ""
    assert "Force deletion even if dependencies exist" not in doc
    assert "NetLicensing ignores it for bundles" in doc
