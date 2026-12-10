"""Golden set tests (>= 30 varied spoken-English texts) for the deterministic parser."""

from __future__ import annotations

import pytest

from app.compiler.deterministic import compile_rule_deterministic

GOLDEN_CASES: list[tuple[str, dict, dict, bool]] = [
    # 1. Night 0 R-1 R-ATO-02 (outcome last, "on top of both of those")
    (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
        {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                {
                    "any": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    ]
                },
            ]
        },
        {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        True,
    ),
    # 2. Night 0 R-2 R-ATO-02 (outcome first, "three things come together:")
    (
        "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules.",
        {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                {
                    "any": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    ]
                },
            ]
        },
        {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        True,
    ),
    # 3. Night 0 R-2 R-ATO-03
    (
        "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
        {
            "all": [
                {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            ]
        },
        {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        False,
    ),
    # 4. Outcome first with approve & no fraud reason
    (
        "Approve it with no fraud reason when the amount is less than 500 Taka. Keep checking the rest.",
        {"fact": "event.amount", "op": "lt", "value": 500},
        {"decision": "APPROVE", "reason": "NONE", "freeze": False},
        False,
    ),
    # 5. Bangla quoted contains_any
    (
        'If the memo contains any of these, ignoring case: "বিনিয়োগ", "bonus", and "Cash", then hold it for the analysts as a social engineering scam, and keep checking the rest.',
        {"fact": "event.memo", "op": "contains_any", "value": ["বিনিয়োগ", "bonus", "Cash"]},
        {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        False,
    ),
    # 6. Type mismatch explicit: "the number 1"
    (
        "If whether the payee is new equals the number 1, then hold it as mule activity, and keep checking the rest.",
        {"fact": "counterparty.is_new", "op": "eq", "value": 1},
        {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        False,
    ),
    # 7. Type mismatch explicit: 'the string "7000"'
    (
        'If the amount is equal to the string "7000", then decline it as card testing, and don\'t check any further rules.',
        {"fact": "event.amount", "op": "eq", "value": "7000"},
        {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False},
        True,
    ),
    # 8. Empty list in `in`
    (
        "If the merchant's country is one of an empty list of values, which is never true, then approve it with no fraud reason, and keep checking the rest.",
        {"fact": "event.merchant.country", "op": "in", "value": []},
        {"decision": "APPROVE", "reason": "NONE", "freeze": False},
        False,
    ),
    # 9. Empty list of conditions (`all`)
    (
        "If all of an empty list of conditions are met, which is always true, then hold it as dormant reactivation, and don't check any further rules.",
        {"all": []},
        {"decision": "HOLD", "reason": "DORMANT_REACTIVATION", "freeze": False},
        True,
    ),
    # 10. Negation ("it is not the case that ...")
    (
        'If it is not the case that the merchant\'s country is none of these: "BD", then hold it as card testing, and keep checking the rest.',
        {"not": {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]}},
        {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
        False,
    ),
    # 11. is_missing + neq
    (
        'If the memo is missing or null, and the payee\'s bank is something other than "Byte City Bank", then hold it as mule activity, and keep checking the rest.',
        {
            "all": [
                {"fact": "event.memo", "op": "is_missing", "value": None},
                {"fact": "event.counterparty.bank", "op": "neq", "value": "Byte City Bank"},
            ]
        },
        {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        False,
    ),
    # 12. both ... and ... + either ... or ...
    (
        "If both the customer is elderly and it's sent by RTGS, and either the amount is more than 20000 Taka or the account's available balance is no more than 5000 Taka, then hold it for the analysts as a social engineering scam, and keep checking the rest.",
        {
            "all": [
                {
                    "all": [
                        {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
                        {"fact": "event.rail", "op": "eq", "value": "RTGS"},
                    ]
                },
                {
                    "any": [
                        {"fact": "event.amount", "op": "gt", "value": 20000},
                        {"fact": "account.balance", "op": "lte", "value": 5000},
                    ]
                },
            ]
        },
        {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        False,
    ),
    # 13. Card testing small_card_10m + card_max_120m
    (
        "If the number of earlier card payments of the same card whose amount is at most 100 in the 10 minutes before this event is 3 or more, and the largest card payment of the same card in the 120 minutes before this event is more than 5000 Taka, then decline it as card testing, freeze the account, and don't check any further rules.",
        {
            "all": [
                {"fact": "f.small_card_10m", "op": "gte", "value": 3},
                {"fact": "f.card_max_120m", "op": "gt", "value": 5000},
            ]
        },
        {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True},
        True,
    ),
    # 14. Mule cp_senders_30m + confirmed_fraud
    (
        "If the number of different accounts sending transfers to the same payee in the 30 minutes before this event is at least 4, or the payee is a confirmed fraudster, then decline it as mule activity, freeze the account, and don't check any further rules.",
        {
            "any": [
                {"fact": "f.cp_senders_30m", "op": "gte", "value": 4},
                {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
            ]
        },
        {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
        True,
    ),
    # 15. Dormant reactivation: last_active_days + out_sum_30m_inc + pct_of_monthly_avg
    (
        "If days since the customer was last active before tonight is 90 or more, and the amount as a percentage of the customer's monthly average is more than 300, then hold it as dormant reactivation, and keep checking the rest.",
        {
            "all": [
                {"fact": "event.customer.last_active_days", "op": "gte", "value": 90},
                {"fact": "txn.amount_pct_of_monthly_avg", "op": "gt", "value": 300},
            ]
        },
        {"decision": "HOLD", "reason": "DORMANT_REACTIVATION", "freeze": False},
        False,
    ),
    # 16. Negative number & 0 in Dhaka hour
    (
        "If the hour in Dhaka is at least 0, and the hour in Dhaka is no more than 5, then hold it as account takeover, and keep checking the rest.",
        {
            "all": [
                {"fact": "txn.hour", "op": "gte", "value": 0},
                {"fact": "txn.hour", "op": "lte", "value": 5},
            ]
        },
        {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        False,
    ),
    # 17. txn.geo_is_home = false
    (
        "If whether the event was made in the customer's home city is equal to false, then hold it as account takeover, and keep checking the rest.",
        {"fact": "txn.geo_is_home", "op": "eq", "value": False},
        {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        False,
    ),
    # 18. counterparty.first_seen_days + mins_since_beneficiary_add
    (
        "If how many days ago the customer first paid this payee is less than 2, and full minutes passed since the customer last added this payee as a beneficiary is 10 minutes or less, then hold it as social engineering scam, and keep checking the rest.",
        {
            "all": [
                {"fact": "counterparty.first_seen_days", "op": "lt", "value": 2},
                {"fact": "counterparty.mins_since_beneficiary_add", "op": "lte", "value": 10},
            ]
        },
        {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        False,
    ),
    # 19. MFS cashout f.agents_90m + f.cash_max_45m + f.cashouts_10m
    (
        "Decline it as mule activity when any one of these: the number of different MFS agents in the 90 minutes before this event is 3 or more, the largest MFS cash-out in the 45 minutes before this event is at least 20000 Taka, or the number of earlier MFS cash-outs of the same account in the 10 minutes before this event is 2 or more. Once that matches, don't check any further rules.",
        {
            "any": [
                {"fact": "f.agents_90m", "op": "gte", "value": 3},
                {"fact": "f.cash_max_45m", "op": "gte", "value": 20000},
                {"fact": "f.cashouts_10m", "op": "gte", "value": 2},
            ]
        },
        {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
        True,
    ),
    # 20. f.out_sum_30m_inc vs f.out_sum_60m
    (
        "If the sum of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this event, including this event, is 100000 Taka or more, then decline it as account takeover, freeze the account, and don't check any further rules.",
        {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 100000},
        {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        True,
    ),
    # 21. f.out_new_sum_90m
    (
        "If the sum of earlier transfers to payees the customer has never paid before in the 90 minutes before this event is more than 30000 Taka, then hold it as social engineering scam, and keep checking the rest.",
        {"fact": "f.out_new_sum_90m", "op": "gt", "value": 30000},
        {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        False,
    ),
    # 22. Device features: f.dev_big_60m, f.dev_fail_30m, f.dev_people_60m, f.devices_60m
    (
        "If all of these: the number of earlier transfers or MFS cash-outs of the same device of at least 10000 in the 60 minutes before this event is 2 or more, the number of earlier failed logins of the same device in the 30 minutes before this event is 3 or more, the number of different customers on the same device in the 60 minutes before this event is 2 or more, and the number of different devices of the same customer in the 60 minutes before this event is 2 or more, then decline it as account takeover, and don't check any further rules.",
        {
            "all": [
                {"fact": "f.dev_big_60m", "op": "gte", "value": 2},
                {"fact": "f.dev_fail_30m", "op": "gte", "value": 3},
                {"fact": "f.dev_people_60m", "op": "gte", "value": 2},
                {"fact": "f.devices_60m", "op": "gte", "value": 2},
            ]
        },
        {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        True,
    ),
    # 23. Reset & device change features
    (
        'If the customer\'s password was reset 30 minutes ago or less, and the latest password reset method is equal to "CALL_CENTER", and the customer\'s device change was 15 minutes ago or less, then hold it as account takeover, and keep checking the rest.',
        {
            "all": [
                {"fact": "f.mins_since_reset", "op": "lte", "value": 30},
                {"fact": "f.last_reset_method", "op": "eq", "value": "CALL_CENTER"},
                {"fact": "f.mins_since_device_change", "op": "lte", "value": 15},
            ]
        },
        {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        False,
    ),
    # 24. f.last_memo + f.last_out_memo + f.new_device
    (
        'If the latest earlier transfer memo contains any of these, ignoring case: "gift", and the latest earlier outgoing memo is not equal to "rent", and the new device from the latest device change is equal to "D-NEW", then hold it as mule activity, and keep checking the rest.',
        {
            "all": [
                {"fact": "f.last_memo", "op": "contains_any", "value": ["gift"]},
                {"fact": "f.last_out_memo", "op": "neq", "value": "rent"},
                {"fact": "f.new_device", "op": "eq", "value": "D-NEW"},
            ]
        },
        {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        False,
    ),
    # 25. f.senders_15m, f.payers_60m, f.senders_to_cp_60m
    (
        "If the number of different accounts sending transfers to the same payee in the 15 minutes before this event is 2 or more, and the number of different accounts sending transfers to the same payee in the 60 minutes before this event is 3 or more, and the number of different accounts sending transfers to the same payee in the 60 minutes before this event, including this event, is 4 or more, then decline it as mule activity, and don't check any further rules.",
        {
            "all": [
                {"fact": "f.senders_15m", "op": "gte", "value": 2},
                {"fact": "f.payers_60m", "op": "gte", "value": 3},
                {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 4},
            ]
        },
        {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
        True,
    ),
    # 26. Card counts 5m, 10m, 15m, 30m, card_max_30m
    (
        "If the number of earlier card payments of the same card in the 5 minutes before this event is 2 or more, or the number of earlier card payments of the same card in the 15 minutes before this event is 4 or more, then hold it as card testing, and keep checking the rest.",
        {
            "any": [
                {"fact": "f.card_cnt_5m", "op": "gte", "value": 2},
                {"fact": "f.card_txn_15m", "op": "gte", "value": 4},
            ]
        },
        {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
        False,
    ),
    # 27. f.bills_20m, f.tr_max_60m, f.mins_since_out, f.mins_since_login, f.mins_since_fail
    (
        "If the number of earlier bill payments of the same account in the 20 minutes before this event is 3 or more, and the largest transfer of the same account in the 60 minutes before this event is more than 10000 Taka, and the latest outgoing payment was 5 minutes ago or less, then hold it as account takeover, and keep checking the rest.",
        {
            "all": [
                {"fact": "f.bills_20m", "op": "gte", "value": 3},
                {"fact": "f.tr_max_60m", "op": "gt", "value": 10000},
                {"fact": "f.mins_since_out", "op": "lte", "value": 5},
            ]
        },
        {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        False,
    ),
    # 28. Negative integer literal (-5)
    (
        "If the customer's account age in days is less than -5, then approve it with no fraud reason, and keep checking the rest.",
        {"fact": "event.customer.account_age_days", "op": "lt", "value": -5},
        {"decision": "APPROVE", "reason": "NONE", "freeze": False},
        False,
    ),
    # 29. Age band 60+ & entry_mode ONLINE & biller_category list
    (
        'If the customer is aged 60 or more, and it is an online card payment, and the merchant\'s category is one of these: "GAMBLING" or "CRYPTO", then decline it as social engineering scam, and don\'t check any further rules.',
        {
            "all": [
                {"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
                {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"},
                {"fact": "event.merchant.category", "op": "in", "value": ["GAMBLING", "CRYPTO"]},
            ]
        },
        {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        True,
    ),
    # 30. f.failed_25m + f.out_cnt_60m + f.cash_count_60m + f.cust_amt_60m
    (
        "If the customer has failed to log in 2 or more times in the 25 minutes before this event, and the account has sent 5 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 60 minutes before this event, and the customer has made 2 or more MFS cash-outs in the 60 minutes before this event, and the sum of earlier transfers or logins of the same customer in the 60 minutes before this event is at least 40000 Taka, then decline it as account takeover, freeze the account, and don't check any further rules.",
        {
            "all": [
                {"fact": "f.failed_25m", "op": "gte", "value": 2},
                {"fact": "f.out_cnt_60m", "op": "gte", "value": 5},
                {"fact": "f.cash_count_60m", "op": "gte", "value": 2},
                {"fact": "f.cust_amt_60m", "op": "gte", "value": 40000},
            ]
        },
        {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        True,
    ),
    # 31. Unknown concept maps to unknown.*
    (
        "If the external risk score is 80 or more, then hold it as account takeover, and keep checking the rest.",
        {"fact": "unknown.external_risk_score", "op": "gte", "value": 80},
        {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        False,
    ),
    # 32. Unlisted window maps to unknown.*
    (
        "If the customer has failed to log in 3 or more times in the 15 minutes before this event, then hold it as account takeover, and keep checking the rest.",
        {"fact": "unknown.failed_logins_15m", "op": "gte", "value": 3},
        {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        False,
    ),
    # 33. Non-possessive "payee name" + "merchant country" + "point of sale" + plural "students" + "the transfer is sent by BEFTN"
    (
        'If the payee name equals "Rakib Traders" and the customer segment is students and the card entry mode is point of sale and the merchant country is not equal to "BD" and the transfer is sent by BEFTN, then hold it for the analysts as mule activity, and keep checking the rest.',
        {
            "all": [
                {"fact": "event.counterparty.name", "op": "eq", "value": "Rakib Traders"},
                {"fact": "event.customer.segment", "op": "eq", "value": "STUDENT"},
                {"fact": "event.entry_mode", "op": "eq", "value": "POS"},
                {"fact": "event.merchant.country", "op": "neq", "value": "BD"},
                {"fact": "event.rail", "op": "eq", "value": "BEFTN"},
            ]
        },
        {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        False,
    ),
    # 34. Device + fan-in phrasing with "logins or transfers" and inner "at least 10000 Taka ... is 99 or more"
    (
        "If all of these: the number of earlier transfers or MFS cash-outs of the same device with amount at least 10000 Taka in the 60 minutes before this event is 99 or more, the number of different customers on the same device across earlier logins or transfers in the 60 minutes before this event is 99 or more, and the number of different devices used by the same customer across earlier logins in the 60 minutes before this event is 99 or more, then decline it as mule activity, and keep checking the rest.",
        {
            "all": [
                {"fact": "f.dev_big_60m", "op": "gte", "value": 99},
                {"fact": "f.dev_people_60m", "op": "gte", "value": 99},
                {"fact": "f.devices_60m", "op": "gte", "value": 99},
            ]
        },
        {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
        False,
    ),
    # 35. Outcome-first with "whenever three things happen together", SIM replaced, outside usual home city
    (
        "Decline it as an account takeover and freeze the account whenever three things happen together: the customer's SIM card was replaced no more than 30 minutes ago, the event is taking place outside the customer's usual home city, and the amount is at least 15000 Taka. Once that matches, don't check any further rules.",
        {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 30},
                {"fact": "txn.geo_is_home", "op": "eq", "value": False},
                {"fact": "event.amount", "op": "gte", "value": 15000},
            ]
        },
        {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        True,
    ),
    # 36. Outcome-first with "when both ... and any one of these is true: (1) ...; (2) ..."
    (
        'Hold it for the analysts as mule activity, and don\'t check any further rules, when both the amount is more than 1000 Taka and any one of these is true: (1) both the customer is aged 60 or more and it is not the case that the transfer rail is one of these: "NPSB", "BEFTN"; (2) both the payee has never been paid by this customer before and either the customer\'s account age in days is less than 30 or it is not the case that the event took place in the customer\'s home city.',
        {
            "all": [
                {"fact": "event.amount", "op": "gt", "value": 1000},
                {
                    "any": [
                        {
                            "all": [
                                {"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
                                {"not": {"fact": "event.rail", "op": "in", "value": ["NPSB", "BEFTN"]}},
                            ]
                        },
                        {
                            "all": [
                                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                                {
                                    "any": [
                                        {"fact": "event.customer.account_age_days", "op": "lt", "value": 30},
                                        {"not": {"fact": "txn.geo_is_home", "op": "eq", "value": True}},
                                    ]
                                },
                            ]
                        },
                    ]
                },
            ]
        },
        {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        True,
    ),
    # 37. Outcome-first with "whenever" and average monthly outgoing
    (
        "Hold it for the analysts as mule activity, and keep checking the rest, whenever the amount is at least 3100 Taka and the customer's average monthly outgoing is no more than 50000 Taka.",
        {
            "all": [
                {"fact": "event.amount", "op": "gte", "value": 3100},
                {"fact": "event.customer.avg_monthly_out", "op": "lte", "value": 50000},
            ]
        },
        {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        False,
    ),
    # 38. Outcome-last starting with "Whenever"
    (
        "Whenever the amount is 3200 Taka or less, approve it with no fraud reason, and don't check any further rules.",
        {"fact": "event.amount", "op": "lte", "value": 3200},
        {"decision": "APPROVE", "reason": "NONE", "freeze": False},
        True,
    ),
    # 39. Two-sentence "Look for transfers sent by RTGS where ... . When that is true, ..."
    (
        'Look for transfers sent by RTGS where the customer belongs to the expat family segment and the memo contains any of these, ignoring case: "জরুরি", "OTP", "family help". When that is true, hold it for the analysts as a social engineering scam, and keep checking the rest.',
        {
            "all": [
                {"fact": "event.rail", "op": "eq", "value": "RTGS"},
                {"fact": "event.customer.segment", "op": "eq", "value": "EXPAT_FAMILY"},
                {"fact": "event.memo", "op": "contains_any", "value": ["জরুরি", "OTP", "family help"]},
            ]
        },
        {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        False,
    ),
]


@pytest.mark.parametrize("idx,case", list(enumerate(GOLDEN_CASES, start=1)))
def test_deterministic_parser_golden_set(
    idx: int, case: tuple[str, dict, dict, bool]
) -> None:
    text, expected_when, expected_then, expected_stop = case
    compiled = compile_rule_deterministic(
        {"id": f"G-{idx:02d}", "priority": idx, "enabled": True, "text": text}
    )
    assert compiled.when == expected_when, f"Case {idx} when mismatch"
    assert compiled.then == expected_then, f"Case {idx} then mismatch"
    assert compiled.stop is expected_stop, f"Case {idx} stop mismatch"
