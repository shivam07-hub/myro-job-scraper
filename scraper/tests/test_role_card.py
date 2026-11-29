"""Which postings are one role card (role_card.py) and how the key reaches jobs.json."""
from __future__ import annotations

from role_card import role_card_key
from schema import MISSING_JD_NOTE
from writer import to_canonical

TELLER = "Serve customers at the branch counter and handle cash. " * 4
OFFICER = "Grow relationships with branch customers across products. " * 4


def test_same_description_is_one_card_whatever_the_title_or_city():
    a = role_card_key("Premier Acquisition Manager-Business Banking_Sales-Sales_Mumbai", TELLER, "Mumbai")
    b = role_card_key("Premier Acquisition Manager-Business Banking-Sales-Sales", TELLER, "Pune, India")
    assert a == b and a.startswith("jd:")


def test_whitespace_and_case_do_not_split_a_card():
    assert role_card_key("Teller", TELLER, "Patratu") == role_card_key("Teller", "  " + TELLER.upper() + "\n", "Ranchi")


def test_different_descriptions_are_different_cards_even_under_one_title():
    # Wipro "DEVELOPER L3" covers Java, COBOL and Power Platform jobs.
    assert role_card_key("DEVELOPER L3", TELLER, "Pune") != role_card_key("DEVELOPER L3", OFFICER, "Pune")


def test_no_description_falls_back_to_the_title_without_its_place():
    thane = role_card_key("Sky Branch - RM_Sky Channel-Branch Omni_Thane", MISSING_JD_NOTE, "Thane, Maharashtra, India")
    plain = role_card_key("Sky Branch  - RM-Sky Channel-Branch Omni", MISSING_JD_NOTE, "Thane, Maharashtra, India")
    assert thane == plain == "title:sky branch rm sky channel branch omni"


def test_a_place_is_only_removed_when_it_is_the_postings_own():
    # "Mumbai" at a Thane posting is part of the role name, not a city tail.
    assert role_card_key("Team Member-Risk Policy_Mumbai", "", "Thane, Maharashtra, India") == (
        "title:team member risk policy mumbai"
    )


def test_different_levels_stay_different_cards_without_a_description():
    assert role_card_key("Premier Acquisition Manager", "", "Pune") != role_card_key("Acquisition Manager", "", "Pune")


def test_to_canonical_stamps_the_card_and_description_provenance():
    row = to_canonical(
        {"job_id": "1", "title": "Branch:Teller", "raw_jd_text": TELLER, "location_city": "Patratu",
         "description_source": "shared", "description_parser": "ripplehire/1"},
        "Axis Bank",
    )
    assert row["role_card_key"] == role_card_key("Branch:Teller", TELLER, "Patratu")
    assert (row["description_source"], row["description_parser"]) == ("shared", "ripplehire/1")


def test_a_short_description_is_a_placeholder_card_keyed_by_title():
    row = to_canonical({"job_id": "1", "title": "Branch:Teller", "raw_jd_text": "", "location_city": "Patratu"}, "Axis Bank")
    assert row["job_description"] == MISSING_JD_NOTE
    assert row["role_card_key"] == "title:branch teller"
    assert row["description_source"] == ""
