import json
from pathlib import Path

import pytest

from bfcl_eval.constants.enums import Language
from bfcl_eval.eval_checker.ast_eval.ast_checker import ast_checker


DATA_DIR = Path(__file__).resolve().parents[1] / "bfcl_eval" / "data"


def load_entry(path, target_id):
    with path.open(encoding="utf-8") as f:
        for line in f:
            entry = json.loads(line)
            if entry["id"] == target_id:
                return entry

    raise ValueError(f"Entry not found: {target_id}")


def evaluate(category, target_id, model_output):
    filename = f"BFCL_v4_{category}.json"

    entry = load_entry(DATA_DIR / filename, target_id)
    answer = load_entry(
        DATA_DIR / "possible_answer" / filename,
        target_id,
    )

    return ast_checker(
        func_description=entry["function"],
        model_output=model_output,
        possible_answer=answer["ground_truth"],
        language=Language.PYTHON,
        test_category=category,
        model_name="gpt-4o",
    )


# 1. Parameter name mismatch

@pytest.mark.parametrize(
    "parameter, expected",
    [
        ("statement", True),
        ("question", False),
    ],
)
def test_human_agent_parameter(parameter, expected):
    model_output = [
        {
            "transfer_to_human_agent": {
                parameter: (
                    "Can you tell me what is the "
                    "minimum package arrival time?"
                )
            }
        }
    ]

    result = evaluate(
        "live_multiple",
        "live_multiple_964-207-0",
        model_output,
    )

    assert result["valid"] == expected, result["error"]


# 2. Empty array ground truth

@pytest.mark.parametrize("expected", [True, False])
def test_empty_bank_categories(expected):
    params = {
        "acc_routing_start": [
            "Please provide the routing number for my account.",
            "Which account number should I use for setting up eStatements?",
            "Please give me the account number for my business checking account.",
        ],
        "activate_card_start": [
            "Activate my new card for loyalty program enrollment",
            "Can you walk me through the activation process for my new bank card?",
        ],
        "atm_finder_start": [
            "Looking for the closest ATM for cash withdrawal, can you assist me in finding one?",
            "Locate ATM for immediate cash needs",
            "I urgently need to find an ATM for cash withdrawal, can you help me locate the nearest one?",
            "Searching for ATM for money withdrawal",
            "Find ATM for urgent cash needs",
            "Need to find ATM for quick cash emergency",
        ],
        "auto_loan_payment_start": [],
        "bank_hours_start": [],
        "cancel_card_start": [
            "I want to cancel my card and ensure the safety of my account."
        ],
        "card_rewards_start": [
            "What rewards are offered for my card?",
            "What rewards are available on my card?",
            "What are the benefits of using my rewards points for entertainment?",
        ],
        "cashier_check_start": [
            "Can I purchase a cashier's check through this chat service?",
            "I need a cashier's check, how can I get one?",
        ],
        "clean_goodbye_start": [
            "I'm done here. Goodbye!",
            "Thanks for your assistance. Goodbye!",
            "You're amazing. Goodbye!",
        ],
    }

    if not expected:
        params["auto_loan_payment_start"] = [
            "How do I pay my car loan?"
        ]

    result = evaluate(
        "live_simple",
        "live_simple_106-63-0",
        [{"record": params}],
    )

    assert result["valid"] == expected, result["error"]


@pytest.mark.parametrize("expected", [True, False])
def test_out_of_scope_classification(expected):
    params = {
        "acc_routing_start": [],
        "atm_finder_start": [],
        "faq_link_accounts_start": [],
        "get_balance_start": [],
        "get_transactions_start": [],
        "outofscope": ["what is the weather like"],
    }

    if not expected:
        params["get_balance_start"] = [
            "what is the weather like"
        ]
        params["outofscope"] = []

    result = evaluate(
        "live_simple",
        "live_simple_112-68-0",
        [{"record": params}],
    )

    assert result["valid"] == expected, result["error"]


# 3. Incorrect flight origin

@pytest.mark.parametrize(
    "origin, expected",
    [
        ("LA", True),
        ("Los Angeles", True),
        ("LAX", True),
        ("", False),
        ("Chicago", False),
        ("New York", False),
    ],
)
def test_flight_origin(origin, expected):
    model_output = [
        {
            "Flights_4_SearchOnewayFlight": {
                "origin_airport": origin,
                "destination_airport": "New York",
                "departure_date": "2023-03-14",
                "seating_class": "Economy",
                "number_of_tickets": 1,
                "airlines": "dontcare",
            }
        }
    ]

    result = evaluate(
        "live_multiple",
        "live_multiple_507-149-4",
        model_output,
    )

    assert result["valid"] == expected, result["error"]