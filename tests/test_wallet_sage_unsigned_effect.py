from unittest.mock import Mock

import pytest

import wallet_sage


SOURCE = "11" * 32
FEE = "22" * 32
OUT_CAT = "33" * 32
OUT_CAT_2 = "44" * 32
OUT_FEE_CHANGE = "55" * 32
ASSET = "aa" * 32
ADDRESS = "xch1ownaddress"


def output(coin_id, amount, *, receiving=True, address=ADDRESS, burning=False):
    return {
        "coin_id": coin_id,
        "amount": str(amount),
        "address": address,
        "receiving": receiving,
        "burning": burning,
    }


def response(*, roots=None, fee=10):
    return {
        "summary": {
            "fee": str(fee),
            "inputs": roots
            or [
                {
                    "coin_id": SOURCE,
                    "amount": "100",
                    "address": ADDRESS,
                    "asset": {"asset_id": ASSET},
                    "outputs": [output(OUT_CAT, 40), output(OUT_CAT_2, 60)],
                },
                {
                    "coin_id": FEE,
                    "amount": "30",
                    "address": ADDRESS,
                    "asset": {"asset_id": None},
                    "outputs": [output(OUT_FEE_CHANGE, 20)],
                },
            ],
        },
        "coin_spends": [{"coin": {"amount": "100"}}],
    }


def contract():
    return {
        "source_asset": "cat",
        "source_coin_ids": [SOURCE],
        "fee_coin_ids": [FEE],
        "cat_asset_id": ASSET,
        "fee_mojos": 10,
        "outputs": [
            {
                "asset": "cat",
                "address": ADDRESS,
                "amount_mojos": 40,
                "purpose": "tier",
                "ordinal": 0,
            },
            {
                "asset": "cat",
                "address": ADDRESS,
                "amount_mojos": 60,
                "purpose": "change",
                "ordinal": -1,
            },
            {
                "asset": "xch",
                "address": ADDRESS,
                "amount_mojos": 20,
                "purpose": "fee_change",
                "ordinal": -1,
            },
        ],
    }


def test_unsigned_builder_never_signs_or_submits(monkeypatch):
    rpc = Mock(return_value=response())
    post = Mock()
    monkeypatch.setattr(wallet_sage, "_require_signing_capability", lambda: True)
    monkeypatch.setattr(wallet_sage, "rpc", rpc)
    monkeypatch.setattr(wallet_sage, "_sage_post", post)
    result = wallet_sage.build_transaction_rpc(
        [SOURCE, FEE], [{"type": "fee", "amount": "10"}]
    )
    assert result["coin_spends"]
    assert rpc.call_args.args[1]["auto_submit"] is False
    post.assert_not_called()


def test_unsigned_cost_uses_actual_chia_bundle_conditions():
    """A fee planner must price the real bundle, not output-count heuristics."""

    result = {
        "coin_spends": [
            {
                "coin": {
                    "parent_coin_info": "31" * 32,
                    "puzzle_hash": (
                        "a66b42db08e2951decefb2bfb1d0ed6254ac0293dbd2c06161106a194af24a95"
                    ),
                    "amount": 2000,
                },
                "puzzle_reveal": (
                    "ff01ffff33ffa032323232323232323232323232323232323232323232323232"
                    "32323232323232ff8203e88080"
                ),
                "solution": "80",
            }
        ]
    }

    assert wallet_sage.estimate_unsigned_transaction_cost(result) == 2_892_020


def test_validated_summary_seals_exact_distinct_effect():
    result = wallet_sage.validate_unsigned_transaction_effect(response(), contract())
    assert result["success"] is True
    assert result["constructed_output_ids"] == [OUT_CAT, OUT_CAT_2, OUT_FEE_CHANGE]
    assert result["constructed_outputs"] == [
        {
            "asset": "cat",
            "address": ADDRESS,
            "amount_mojos": 40,
            "purpose": "tier",
            "ordinal": 0,
            "coin_id": OUT_CAT,
        },
        {
            "asset": "cat",
            "address": ADDRESS,
            "amount_mojos": 60,
            "purpose": "change",
            "ordinal": -1,
            "coin_id": OUT_CAT_2,
        },
        {
            "asset": "xch",
            "address": ADDRESS,
            "amount_mojos": 20,
            "purpose": "fee_change",
            "ordinal": -1,
            "coin_id": OUT_FEE_CHANGE,
        },
    ]
    assert result["_catalyst_validated_unsigned"] is True


def test_validated_summary_accepts_official_sage_v013_asset_shape():
    """Sage 0.13 serializes TransactionInput.asset as Option<Asset>.

    CAT inputs therefore carry the complete public Asset record, while an XCH
    input may be JSON null.  This is the shape emitted by Sage itself rather
    than the minimal asset-id-only fixtures used by older CATalyst tests.
    """
    value = response()
    value["summary"]["inputs"][0]["asset"] = {
        "asset_id": ASSET,
        "name": "Monkeyzoo Token",
        "ticker": "MZ",
        "precision": 3,
        "icon_url": "https://icons.dexie.space/example.webp",
        "description": "Public display metadata",
        "is_sensitive_content": False,
        "is_visible": True,
        "revocation_address": None,
        "kind": "token",
    }
    value["summary"]["inputs"][1]["asset"] = None

    sealed = wallet_sage.validate_unsigned_transaction_effect(value, contract())

    assert sealed["success"] is True
    assert sealed["_catalyst_validated_unsigned"] is True


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (
            lambda data: data["summary"]["inputs"].append(
                {
                    "coin_id": "66" * 32,
                    "amount": "1",
                    "address": ADDRESS,
                    "asset": {"asset_id": None},
                    "outputs": [],
                }
            ),
            "UNCLAIMED_REMOVAL",
        ),
        (lambda data: data["summary"]["inputs"].pop(0), "SOURCE_COHORT_MISMATCH"),
        (lambda data: data["summary"].update(fee="11"), "FEE_MISMATCH"),
        (
            lambda data: data["summary"]["inputs"][0]["asset"].update(
                asset_id="bb" * 32
            ),
            "SOURCE_ASSET_MISMATCH",
        ),
        (
            lambda data: data["summary"]["inputs"][0]["outputs"][0].update(
                address="xch1other"
            ),
            "OUTPUT_MISMATCH",
        ),
        (lambda data: data["summary"]["inputs"][0]["outputs"].pop(), "OUTPUT_MISMATCH"),
        (
            lambda data: data["summary"]["inputs"][0]["outputs"][1].update(
                coin_id=OUT_CAT
            ),
            "DUPLICATE_OUTPUT_ID",
        ),
    ],
)
def test_unsigned_validation_refuses_changed_effect(mutate, reason):
    value = response()
    mutate(value)
    result = wallet_sage.validate_unsigned_transaction_effect(value, contract())
    assert result == {"success": False, "reason": reason}


def test_ephemeral_input_is_not_an_unclaimed_external_removal():
    value = response()
    ephemeral = "77" * 32
    value["summary"]["inputs"][0]["outputs"].append(output(ephemeral, 1))
    value["summary"]["inputs"].append(
        {
            "coin_id": ephemeral,
            "amount": "1",
            "address": ADDRESS,
            "asset": {"asset_id": ASSET},
            "outputs": [],
        }
    )
    # The ephemeral branch produces no final output, so remove it from the expected effect.
    assert (
        wallet_sage.validate_unsigned_transaction_effect(value, contract())["success"]
        is True
    )


def test_summary_without_inspectable_fields_is_refused_before_signing():
    assert wallet_sage.validate_unsigned_transaction_effect(
        {"coin_spends": [{}]}, contract()
    ) == {
        "success": False,
        "reason": "UNSIGNED_EFFECT_NOT_INSPECTABLE",
        "detail": "SUMMARY_MISSING",
    }


def test_malformed_summary_asset_is_not_silently_treated_as_xch():
    value = response()
    value["summary"]["inputs"][1]["asset"] = "xch"
    assert wallet_sage.validate_unsigned_transaction_effect(value, contract()) == {
        "success": False,
        "reason": "UNSIGNED_EFFECT_NOT_INSPECTABLE",
        "detail": "SUMMARY_ASSET_MALFORMED",
    }


def test_equal_outputs_are_bound_to_distinct_ids_deterministically():
    value = response()
    value["summary"]["inputs"][0]["outputs"] = [
        output(OUT_CAT_2, 40),
        output(OUT_CAT, 40),
    ]
    expected = contract()
    expected["outputs"][1].update(amount_mojos=40, purpose="tier", ordinal=1)
    sealed = wallet_sage.validate_unsigned_transaction_effect(value, expected)
    tier_outputs = [
        item for item in sealed["constructed_outputs"] if item["asset"] == "cat"
    ]
    assert [(item["ordinal"], item["coin_id"]) for item in tier_outputs] == [
        (0, OUT_CAT),
        (1, OUT_CAT_2),
    ]


def test_unvalidated_unsigned_result_cannot_reach_signing(monkeypatch):
    post = Mock()
    monkeypatch.setattr(wallet_sage, "_sage_post", post)
    result = wallet_sage.submit_built_transaction_rpc({"coin_spends": [{}]})
    assert result["success"] is False
    assert result["reason"] == "UNSIGNED_EFFECT_NOT_VALIDATED"
    assert result["_catalyst_effect_attempted"] is False
    post.assert_not_called()


def test_validated_result_rechecks_before_sign_and_submit(monkeypatch):
    events = []
    sealed = wallet_sage.validate_unsigned_transaction_effect(response(), contract())

    def post(endpoint, payload, timeout=30, *, _identity_recheck=None):
        if _identity_recheck is not None:
            _identity_recheck(f"rpc:{endpoint}:send")
        events.append(endpoint)
        if endpoint == "sign_coin_spends":
            return {"spend_bundle": {"aggregated_signature": "sig", "coin_spends": []}}
        return {"success": True, "transaction_id": "99" * 32}

    monkeypatch.setattr(wallet_sage, "_sage_post", post)
    result = wallet_sage.submit_built_transaction_rpc(
        sealed, _identity_recheck=lambda step: events.append(f"check:{step}")
    )
    assert result["success"] is True
    assert events == [
        "check:create_transaction:sign",
        "check:rpc:sign_coin_spends:send",
        "sign_coin_spends",
        "check:create_transaction:submit",
        "check:rpc:submit_transaction:send",
        "submit_transaction",
    ]


def test_validated_result_cannot_be_changed_between_validation_and_signing(monkeypatch):
    sealed = wallet_sage.validate_unsigned_transaction_effect(response(), contract())
    sealed["coin_spends"].append({"coin": {"amount": "1"}})
    post = Mock()
    monkeypatch.setattr(wallet_sage, "_sage_post", post)
    result = wallet_sage.submit_built_transaction_rpc(sealed)
    assert result["success"] is False
    assert result["reason"] == "UNSIGNED_EFFECT_NOT_VALIDATED"
    post.assert_not_called()


# --- Issue #289: Sage 0.13.1 response shape and precise refusals -------------


def _sage_0131_asset(asset_id):
    """Sage 0.13.1 ``Asset`` exactly as ``encode_asset`` serializes it."""
    return {
        "asset_id": asset_id,
        "name": "Example Token" if asset_id else "Chia",
        "ticker": "EXT" if asset_id else "XCH",
        "precision": 3 if asset_id else 12,
        "icon_url": None,
        "description": None,
        "is_sensitive_content": False,
        "is_visible": True,
        "revocation_address": None,
        "kind": "token",
    }


def _sage_0131_output(coin_id, amount):
    # Amount::u64 serializes as a JSON number up to 2^53 - 1.
    return {
        "coin_id": coin_id,
        "amount": amount,
        "address": ADDRESS,
        "receiving": True,
        "burning": False,
    }


def sage_0131_response():
    """Shape Sage 0.13.1 returns from /create_transaction (auto_submit=false).

    Numeric amounts, full CAT Asset records, the XCH fee coin's Asset with
    ``asset_id: null``, and a zero-amount intermediate coin. chia-wallet-sdk
    0.36 adds one when an input cannot create another identical output; it is
    created and spent in the same bundle.
    """
    intermediate = "66" * 32
    return {
        "summary": {
            "fee": 10,
            "inputs": [
                {
                    "coin_id": SOURCE,
                    "amount": 100,
                    "address": ADDRESS,
                    "asset": _sage_0131_asset(ASSET),
                    "outputs": [
                        _sage_0131_output(OUT_CAT, 40),
                        _sage_0131_output(intermediate, 0),
                    ],
                },
                {
                    "coin_id": intermediate,
                    "amount": 0,
                    "address": ADDRESS,
                    "asset": _sage_0131_asset(ASSET),
                    "outputs": [_sage_0131_output(OUT_CAT_2, 60)],
                },
                {
                    "coin_id": FEE,
                    "amount": 30,
                    "address": ADDRESS,
                    "asset": _sage_0131_asset(None),
                    "outputs": [_sage_0131_output(OUT_FEE_CHANGE, 20)],
                },
            ],
        },
        "coin_spends": [{"coin": {"amount": 100}}],
    }


def test_sage_0131_response_shape_is_inspectable():
    result = wallet_sage.validate_unsigned_transaction_effect(
        sage_0131_response(), contract()
    )
    assert result["success"] is True
    assert result["_catalyst_validated_unsigned"] is True
    assert result["constructed_output_ids"] == sorted(
        [OUT_CAT, OUT_CAT_2, OUT_FEE_CHANGE]
    )


def _drop(path):
    def mutate(value):
        target = value
        for key in path[:-1]:
            target = target[key]
        target.pop(path[-1])

    return mutate


def _set(path, new):
    def mutate(value):
        target = value
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = new

    return mutate


@pytest.mark.parametrize(
    "mutate,detail",
    [
        (_drop(["summary"]), "SUMMARY_MISSING"),
        (_set(["summary"], []), "SUMMARY_MISSING"),
        (_drop(["summary", "inputs"]), "SUMMARY_INPUTS_MISSING"),
        (_set(["summary", "inputs"], []), "SUMMARY_INPUTS_EMPTY"),
        (_drop(["coin_spends"]), "COIN_SPENDS_MISSING"),
        (_set(["coin_spends"], []), "COIN_SPENDS_MISSING"),
        (_set(["summary", "fee"], 1.5), "SUMMARY_FEE_MALFORMED"),
        (_set(["summary", "fee"], None), "SUMMARY_FEE_MALFORMED"),
        (_drop(["summary", "inputs", 0, "outputs"]), "SUMMARY_INPUT_MALFORMED"),
        (_set(["summary", "inputs", 0, "coin_id"], None), "SUMMARY_INPUT_MALFORMED"),
        (_set(["summary", "inputs", 2, "asset"], {}), "SUMMARY_ASSET_MALFORMED"),
        (
            _set(["summary", "inputs", 0, "asset", "asset_id"], "not-hex"),
            "SUMMARY_ASSET_MALFORMED",
        ),
        (
            _set(["summary", "inputs", 2, "outputs", 0, "amount"], "-5"),
            "SUMMARY_OUTPUT_MALFORMED",
        ),
    ],
)
def test_incomplete_response_names_the_failed_check(mutate, detail):
    value = sage_0131_response()
    mutate(value)
    result = wallet_sage.validate_unsigned_transaction_effect(value, contract())
    assert result == {
        "success": False,
        "reason": "UNSIGNED_EFFECT_NOT_INSPECTABLE",
        "detail": detail,
    }
    assert "_catalyst_validated_unsigned" not in result


def test_builder_refusal_keeps_its_stable_reason():
    """An identity-gate or RPC refusal must not be reported as a bad response."""
    refused = {
        "success": False,
        "error": "Wallet identity changed; mutation blocked for safety.",
        "reason": "WALLET_IDENTITY_STALE",
    }
    assert wallet_sage.validate_unsigned_transaction_effect(refused, contract()) == {
        "success": False,
        "reason": "UNSIGNED_EFFECT_NOT_INSPECTABLE",
        "detail": "UNSIGNED_BUILD_REFUSED",
        "upstream_reason": "WALLET_IDENTITY_STALE",
    }
    sage_failure = {
        "success": False,
        "error": "SAGE_HTTP_ERROR",
        "error_code": "SAGE_HTTP_ERROR",
        "message": "The Sage RPC service returned an HTTP error.",
    }
    result = wallet_sage.validate_unsigned_transaction_effect(sage_failure, contract())
    assert result["detail"] == "UNSIGNED_BUILD_REFUSED"
    assert result["upstream_reason"] == "SAGE_HTTP_ERROR"


def test_builder_free_text_is_never_copied_as_a_reason():
    result = wallet_sage.validate_unsigned_transaction_effect(
        {"success": False, "error": "coin 0xabc... at xch1secret failed"}, contract()
    )
    assert result == {
        "success": False,
        "reason": "UNSIGNED_EFFECT_NOT_INSPECTABLE",
        "detail": "UNSIGNED_BUILD_REFUSED",
    }


def test_missing_response_and_contract_are_named():
    assert (
        wallet_sage.validate_unsigned_transaction_effect(None, contract())["detail"]
        == "UNSIGNED_BUILD_NO_RESPONSE"
    )
    assert (
        wallet_sage.validate_unsigned_transaction_effect(sage_0131_response(), None)[
            "detail"
        ]
        == "EFFECT_CONTRACT_MALFORMED"
    )
