import json
import sys
from pathlib import Path

import pytest

BFCL_ROOT = Path(__file__).resolve().parents[1]
if str(BFCL_ROOT) not in sys.path:
    sys.path.insert(0, str(BFCL_ROOT))

from bfcl_eval.eval_checker.multi_turn_eval.func_source_code.long_context import (
    CREDIT_CARD_EXTENSION,
)
from bfcl_eval.eval_checker.multi_turn_eval.func_source_code.travel_booking import (
    TravelAPI,
)

DATA_DIR = BFCL_ROOT / "bfcl_eval" / "data"


def _load_scenario_by_id(filename: str, entry_id: str) -> dict:
    with (DATA_DIR / filename).open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            item = json.loads(line)
            if item["id"] == entry_id:
                return item
    raise KeyError(f"Entry {entry_id} not found in {filename}")


def test_register_duplicate_card_number_rejected_and_rng_unchanged():
    api = TravelAPI()
    api._load_scenario({})
    auth = api.authenticate_travel(
        client_id="client_1",
        client_secret="secret_1",
        refresh_token="refresh_1",
        grant_type="read_write",
        user_first_name="Jane",
        user_last_name="Doe",
    )
    token = auth["access_token"]

    first = api.register_credit_card(
        access_token=token,
        card_number="1234567890123456",
        expiration_date="12/2028",
        cardholder_name="Jane Doe",
        card_verification_number=123,
    )
    assert "card_id" in first
    assert len(api.credit_card_list) == 1

    rng_state_before_dup = api._random.getstate()
    duplicate = api.register_credit_card(
        access_token=token,
        card_number="1234567890123456",
        expiration_date="12/2028",
        cardholder_name="Jane Doe",
        card_verification_number=123,
    )
    assert duplicate == {"error": "Card already registered"}
    assert len(api.credit_card_list) == 1
    assert api._random.getstate() == rng_state_before_dup

    second = api.register_credit_card(
        access_token=token,
        card_number="9999888877776666",
        expiration_date="11/2029",
        cardholder_name="Jane Doe",
        card_verification_number=456,
    )
    assert "card_id" in second
    assert second["card_id"] != first["card_id"]
    assert len(api.credit_card_list) == 2


def test_register_duplicate_against_preloaded_scenario_card():
    api = TravelAPI()
    api._load_scenario(
        {
            "credit_card_list": {
                "12345": {
                    "card_number": "123456",
                    "expiration_date": "12/2028",
                    "cardholder_name": "Michael Smith",
                    "card_verification_number": 465,
                    "balance": 50000.0,
                }
            },
            "access_token": "abc123xyz",
            "token_expires_in": 3600,
        }
    )

    dup = api.register_credit_card(
        access_token="abc123xyz",
        card_number="123456",
        expiration_date="12/2028",
        cardholder_name="Michael Smith",
        card_verification_number=465,
    )
    assert dup == {"error": "Card already registered"}
    assert len(api.credit_card_list) == 1

    ok = api.register_credit_card(
        access_token="abc123xyz",
        card_number="4012888888881881",
        expiration_date="12/2028",
        cardholder_name="Michael Smith",
        card_verification_number=465,
    )
    assert "card_id" in ok
    assert len(api.credit_card_list) == 2


def test_register_duplicate_against_long_context_extension():
    api = TravelAPI()
    api._load_scenario({"access_token": "tok", "token_expires_in": 3600}, long_context=True)
    initial_count = len(api.credit_card_list)
    existing_card_number = next(iter(CREDIT_CARD_EXTENSION.values()))["card_number"]

    dup = api.register_credit_card(
        access_token="tok",
        card_number=existing_card_number,
        expiration_date="12/2028",
        cardholder_name="Test User",
        card_verification_number=111,
    )
    assert dup == {"error": "Card already registered"}
    assert len(api.credit_card_list) == initial_count


def test_register_with_legacy_scenario_credit_card_shapes_no_keyerror():
    # Scenario shape where card_number is used as dict key without a "card_number" field
    api_keyed = TravelAPI()
    api_keyed._load_scenario(
        {
            "credit_card_list": {
                "1234-5678-9012-3456": {
                    "card_type": "Visa",
                    "expiry_date": "12/26",
                    "balance": 5000.0,
                }
            },
            "access_token": "tok",
            "token_expires_in": 3600,
        }
    )
    assert api_keyed.register_credit_card(
        access_token="tok",
        card_number="1234-5678-9012-3456",
        expiration_date="12/2026",
        cardholder_name="Evelyn Montgomery",
        card_verification_number=123,
    ) == {"error": "Card already registered"}

    added = api_keyed.register_credit_card(
        access_token="tok",
        card_number="9999-8888-7777-6666",
        expiration_date="12/2028",
        cardholder_name="Evelyn Montgomery",
        card_verification_number=456,
    )
    assert "card_id" in added

    # Scenario shape where entry uses "number" instead of "card_number"
    api_alt = TravelAPI()
    api_alt._load_scenario(
        {
            "credit_card_list": {
                "primary": {
                    "number": "4726351846298192",
                    "expiry": "12/25",
                    "cvv": "123",
                    "balance": 10000,
                }
            },
            "access_token": "tok",
            "token_expires_in": 3600,
        }
    )
    added_alt = api_alt.register_credit_card(
        access_token="tok",
        card_number="9999-8888-7777-6666",
        expiration_date="12/2028",
        cardholder_name="Michael Smith",
        card_verification_number=456,
    )
    assert "card_id" in added_alt


@pytest.mark.parametrize(
    ("filename", "prefix", "long_context"),
    [
        ("BFCL_v4_multi_turn_base.json", "multi_turn_base", False),
        ("BFCL_v4_multi_turn_long_context.json", "multi_turn_long_context", True),
    ],
)
def test_shipped_bfcl_travel_ground_truth_trajectories(filename, prefix, long_context):
    # Case 172: authenticate -> register_credit_card -> book_flight
    entry_172 = _load_scenario_by_id(filename, f"{prefix}_172")
    api_172 = TravelAPI()
    api_172._load_scenario(entry_172["initial_config"]["TravelAPI"], long_context=long_context)
    auth = api_172.authenticate_travel(
        client_id="trav3lMaxID2023",
        client_secret="M@xSecret!",
        refresh_token="r3freshM3n0w",
        grant_type="read_write",
        user_first_name="Maxwell",
        user_last_name="Edison",
    )
    assert auth["access_token"] == "251675"
    reg = api_172.register_credit_card(
        access_token="251675",
        card_number="2345-6789-1234-5678",
        expiration_date="08/2025",
        cardholder_name="Maxwell Edison",
        card_verification_number=567,
    )
    assert reg == {"card_id": "391310425148"}
    booked = api_172.book_flight(
        access_token="251675",
        card_id="391310425148",
        travel_date="2026-12-15",
        travel_from="SFO",
        travel_to="LAX",
        travel_class="business",
    )
    assert booked["booking_status"] is True

    # Case 178: pre-existing card 123456, registers new card 4012888888881881
    entry_178 = _load_scenario_by_id(filename, f"{prefix}_178")
    api_178 = TravelAPI()
    api_178._load_scenario(entry_178["initial_config"]["TravelAPI"], long_context=long_context)
    reg_178 = api_178.register_credit_card(
        access_token="abc123xyz",
        card_number="4012888888881881",
        expiration_date="12/2028",
        card_verification_number=465,
        cardholder_name="Michael Smith",
    )
    assert reg_178 == {"card_id": "262919693687"}

    # Case 197: empty card list, registers card 1432-7890-6543-9876
    entry_197 = _load_scenario_by_id(filename, f"{prefix}_197")
    api_197 = TravelAPI()
    api_197._load_scenario(entry_197["initial_config"]["TravelAPI"], long_context=long_context)
    reg_197 = api_197.register_credit_card(
        access_token="abc123xyz456",
        card_number="1432-7890-6543-9876",
        expiration_date="12/2025",
        card_verification_number=321,
        cardholder_name="Michael Thompson",
    )
    assert reg_197 == {"card_id": "262919693687"}
