"""Tests for which Deco a client is on, and how that was read."""

from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
from test_client_polling import _client_coordinator

from custom_components.tplink_deco import client_nodes
from custom_components.tplink_deco.client_nodes import GLOBAL_FALLBACK
from custom_components.tplink_deco.client_nodes import LAST_KNOWN
from custom_components.tplink_deco.client_nodes import PER_NODE
from custom_components.tplink_deco.coordinator import TpLinkDecoClient

MAIN = "DE:CO:01:00:00:01"
SATELLITE = "DE:CO:01:00:00:02"
OTHER = "DE:CO:01:00:00:03"
CAMERA = {"mac": "AA:BB:CC:DD:EE:01", "name": "Camera", "online": True}
PHONE = {"mac": "AA:BB:CC:DD:EE:02", "name": "Phone", "online": True}


def test_a_client_is_on_the_deco_whose_list_holds_it():
    read = client_nodes.assign(
        [(MAIN, [PHONE]), (OTHER, []), (SATELLITE, [CAMERA])], True, {}
    )
    assert read[CAMERA["mac"]] == (SATELLITE, PER_NODE, [SATELLITE], CAMERA)
    assert read[PHONE["mac"]] == (MAIN, PER_NODE, [MAIN], PHONE)


def test_two_decos_listing_one_client_are_both_named():
    read = client_nodes.assign(
        [(MAIN, []), (SATELLITE, [CAMERA]), (OTHER, [CAMERA])],
        True,
        {CAMERA["mac"]: SATELLITE},
    )
    deco, source, listed_by, _ = read[CAMERA["mac"]]
    assert (deco, source) == (OTHER, PER_NODE)
    assert listed_by == [SATELLITE, OTHER]


def test_a_client_in_no_list_is_not_in_the_read():
    read = client_nodes.assign(
        [(MAIN, [PHONE]), (SATELLITE, [])], True, {CAMERA["mac"]: SATELLITE}
    )
    assert CAMERA["mac"] not in read


def test_the_whole_mesh_list_never_moves_a_client_to_the_main_deco():
    read = client_nodes.assign(
        [(MAIN, [CAMERA, PHONE])],
        False,
        {CAMERA["mac"]: SATELLITE, PHONE["mac"]: OTHER},
    )
    assert read[CAMERA["mac"]] == (SATELLITE, GLOBAL_FALLBACK, [], CAMERA)
    assert read[PHONE["mac"]] == (OTHER, GLOBAL_FALLBACK, [], PHONE)


def test_a_client_never_read_per_node_gets_no_deco():
    read = client_nodes.assign([(MAIN, [CAMERA])], False, {})
    assert read[CAMERA["mac"]] == (None, GLOBAL_FALLBACK, [], CAMERA)


@pytest.mark.asyncio
async def test_global_fallback_keeps_each_client_on_its_last_deco():
    """Every per-node query fails: the client stays on its satellite."""
    coordinator = _client_coordinator()
    coordinator._deco_update_coordinator.data.decos = {
        MAIN: object(),
        SATELLITE: object(),
    }
    coordinator.data["AA:BB:CC:DD:EE:01"].deco_mac = SATELLITE
    coordinator._async_list_clients_per_deco = AsyncMock(
        return_value=([], {MAIN, SATELLITE})
    )
    coordinator._async_list_clients_global = AsyncMock(
        return_value=([MAIN], [[CAMERA]])
    )

    with patch(
        "custom_components.tplink_deco.coordinator.monotonic", return_value=1000.0
    ):
        data = await coordinator._async_update_data_internal()

    client = data[CAMERA["mac"]]
    assert client.deco_mac == SATELLITE
    assert client.deco_source == GLOBAL_FALLBACK
    assert client.listed_by == []


@pytest.mark.asyncio
async def test_per_node_read_names_the_deco_and_a_missing_client_is_last_known():
    coordinator = _client_coordinator()
    coordinator._deco_update_coordinator.data.decos = {
        MAIN: object(),
        SATELLITE: object(),
    }
    coordinator._async_list_clients_per_deco = AsyncMock(
        return_value=([(MAIN, []), (SATELLITE, [PHONE])], set())
    )

    with patch(
        "custom_components.tplink_deco.coordinator.monotonic", return_value=1000.0
    ):
        data = await coordinator._async_update_data_internal()

    assert (data[PHONE["mac"]].deco_mac, data[PHONE["mac"]].deco_source) == (
        SATELLITE,
        PER_NODE,
    )
    assert data[PHONE["mac"]].listed_by == [SATELLITE]
    assert data[CAMERA["mac"]].deco_source == LAST_KNOWN


def test_a_new_client_starts_as_last_known():
    assert TpLinkDecoClient("AA:BB:CC:DD:EE:09").deco_source == LAST_KNOWN
