"""Server-owned, non-mutating runtime inputs for Coin Prep fee previews.

Inventory is selectable-only and complete or unavailable. No configured asset
fallback, balance-as-inventory assumption, claims, signing or prep launch occurs.
Economic recipes use the shared worker sizing. Staged cost/funding collection
and HTTP/native integration follow this boundary.
"""

import os
import re
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from coin_prep_batch_plan import CoinSnapshot, SelectableCoin
from config import cfg
import database
from sage_offer_wire import decode_wallet_puzzle_hash
import wallet


_PAGE_SIZE = 500
_MAX_COIN_PAGES = 20
_SAVED_PRICE_MAX_AGE = timedelta(minutes=15)
_CONTEXT_KEYS = (
    "WALLET_TYPE",
    "CAT_WALLET_ID",
    "WALLET_ID_XCH",
    "CAT_ASSET_ID",
    "CAT_TICKER_ID",
    "CAT_DECIMALS",
    "SAGE_FINGERPRINT",
    "WALLET_EXPECTED_NAME",
    "WALLET_EXPECTED_KEY_KIND",
    "XCH_RESERVE",
    "CAT_RESERVE",
    "TIER_ENABLED",
    "BUY_LADDER_REVERSED",
    "LIQUIDITY_MODE",
    "MAX_ACTIVE_BUY_OFFERS",
    "MAX_ACTIVE_SELL_OFFERS",
    "DEFAULT_TRADE_XCH",
    "COIN_PREP_HEADROOM_PCT",
    "COIN_PREP_BUY_HEADROOM_PCT",
    "SPREAD_BPS",
    "MIN_EDGE_BPS",
    "FEE_POOL_ENABLED",
    "FEE_PREP_COUNT",
    "FEE_COIN_SIZE_XCH",
    "BUY_INNER_SIZE_XCH",
    "BUY_MID_SIZE_XCH",
    "BUY_OUTER_SIZE_XCH",
    "BUY_EXTREME_SIZE_XCH",
    "SELL_INNER_SIZE_XCH",
    "SELL_MID_SIZE_XCH",
    "SELL_OUTER_SIZE_XCH",
    "SELL_EXTREME_SIZE_XCH",
    "INNER_SIZE_XCH",
    "MID_SIZE_XCH",
    "OUTER_SIZE_XCH",
    "EXTREME_SIZE_XCH",
    "TRANSACTION_FEE_MODE",
    "TRANSACTION_FEE_XCH",
    "MINIMUM_PROFIT_XCH",
    "EXPECTED_CANCEL_REQUOTES",
) + tuple(
    f"{side}_{tier}_TIER{suffix}_COUNT"
    for side in ("BUY", "SELL")
    for tier in ("INNER", "MID", "OUTER", "EXTREME")
    for suffix in ("", "_SPARE")
)


def _configuration() -> dict:
    return {
        **{key: getattr(cfg, key, None) for key in _CONTEXT_KEYS},
        "network": os.environ.get("CATALYST_NETWORK_ID")
        or os.environ.get("CHIA_NETWORK")
        or "mainnet",
    }


def _hex(value) -> str:
    if type(value) is not str or re.fullmatch(r"(?:0x)?[0-9a-fA-F]{64}", value) is None:
        raise ValueError("noncanonical coin identity")
    return value.removeprefix("0x").lower()


def _amount(value) -> int:
    if type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError("invalid atomic coin amount")
    return value


def _verified_identity(config: dict) -> dict:
    raw = wallet.get_wallet_identity()
    fp = config["SAGE_FINGERPRINT"]
    if (
        type(raw) is not dict
        or raw.get("success") is not True
        or raw.get("backend") != "sage"
        or config["WALLET_TYPE"] != "sage"
        or raw.get("has_secrets") is not True
        or type(raw.get("fingerprint")) is not int
        or not 1 <= raw["fingerprint"] <= 2**32 - 1
        or type(fp) is not str
        or not re.fullmatch(r"[1-9][0-9]{0,9}", fp)
        or int(fp) != raw["fingerprint"]
        or raw.get("network_id") != config["network"]
        or not re.fullmatch(r"mainnet|testnet[0-9]+", config["network"])
        or (
            config["WALLET_EXPECTED_NAME"]
            and config["WALLET_EXPECTED_NAME"] != raw.get("name")
        )
        or (
            config["WALLET_EXPECTED_KEY_KIND"]
            and config["WALLET_EXPECTED_KEY_KIND"] != raw.get("kind")
        )
    ):
        raise ValueError("FEE_WALLET_IDENTITY_UNAVAILABLE")
    return {
        "network": raw["network_id"],
        "wallet_type": "sage",
        "wallet_fingerprint": raw["fingerprint"],
    }


def _succeeded(result) -> bool:
    # Native Sage read schemas need not include success=true; require the exact
    # expected collection independently, and never accept explicit errors.
    return (
        type(result) is dict
        and result.get("success", True) is True
        and not result.get("error")
        and not result.get("error_message")
        and result.get("status") not in ("error", "failed", "failure")
    )


def _selectable_inventory(asset_id: str | None, network: str) -> list[dict]:
    rows, seen = [], set()
    total, previous_id = None, ""
    for page in range(_MAX_COIN_PAGES):
        response = wallet.rpc(
            "get_coins",
            {
                "asset_id": asset_id,
                "offset": page * _PAGE_SIZE,
                "limit": _PAGE_SIZE,
                "sort_mode": "coin_id",
                "filter_mode": "selectable",
                "ascending": True,
            },
            timeout=15,
        )
        if not _succeeded(response) or type(response.get("coins")) is not list:
            raise ValueError("FEE_WALLET_INVENTORY_UNAVAILABLE")
        values = response["coins"]
        reported = response.get("total")
        if (
            type(reported) is not int
            or not 0 <= reported <= _PAGE_SIZE * _MAX_COIN_PAGES
            or (total is not None and reported != total)
        ):
            raise ValueError("FEE_WALLET_INVENTORY_UNAVAILABLE")
        total = reported
        if len(values) != min(_PAGE_SIZE, total - len(rows)):
            raise ValueError("FEE_WALLET_INVENTORY_UNAVAILABLE")
        try:
            for raw in values:
                amount = _amount(raw["amount"])
                coin_id = _hex(raw["coin_id"])
                # Sage v0.13 CoinRecord exposes the P2 address, not the raw coin
                # parent/outer puzzle. Executable inspection later proves those
                # fields; do not invent them or call this inventory effect proof.
                decode_wallet_puzzle_hash(raw["address"])
                prefix = "xch1" if network == "mainnet" else "txch1"
                if (
                    coin_id in seen
                    or coin_id <= previous_id
                    or not raw["address"].startswith(prefix)
                    or raw["offer_id"] is not None
                    or raw["spent_height"] is not None
                    or raw["spent_timestamp"] is not None
                    or raw.get("spent", False) is not False
                    or raw.get("pending", False) is not False
                    or (
                        raw.get("asset_id") is not None
                        and _hex(raw["asset_id"]) != asset_id
                    )
                ):
                    raise ValueError("inconsistent selectable coin")
                seen.add(coin_id)
                previous_id = coin_id
                rows.append({"coin_id": coin_id, "amount_mojos": amount})
        except (KeyError, TypeError, ValueError):
            raise ValueError("FEE_WALLET_INVENTORY_UNAVAILABLE") from None
        if len(rows) == total:
            return rows
    raise ValueError("FEE_WALLET_INVENTORY_UNAVAILABLE")


def _reconcile_unsettled_confirmations(
    identity: dict, observed: dict, observed_at: datetime
) -> None:
    """Give Rule B the complete, identity-bracketed view this read just made.

    A confirmed Coin Prep effect whose sources are all selectable again long
    after it finalized never settled; the database journals that and releases
    its claim before protection is computed.  Never blocks the snapshot.
    """
    try:
        database.reconcile_unsettled_coin_prep_confirmations(
            {
                "fresh": True,
                "complete": True,
                "observed_at": observed_at.isoformat(timespec="microseconds").replace(
                    "+00:00", "Z"
                ),
                "wallet_fingerprint": identity["wallet_fingerprint"],
                "network": identity["network"],
                "selectable_coin_ids": {
                    asset: [row["coin_id"] for row in rows]
                    for asset, rows in observed.items()
                },
            }
        )
    except Exception as exc:
        database.log_event(
            "warning",
            "coin_prep_reversion_check_failed",
            "Unsettled Coin Prep confirmation check failed; claims stay fenced.",
            data={"error": str(exc)[:160]},
        )


def read_fee_wallet_snapshot() -> dict:
    """Derive fresh trusted identity, exact asset and complete coin inventory."""
    config = _configuration()
    identity = _verified_identity(config)
    try:
        asset_id = _hex(config["CAT_ASSET_ID"])
        if (
            config["CAT_ASSET_ID"] != asset_id
            or type(config["CAT_WALLET_ID"]) is not int
            or config["CAT_WALLET_ID"] != 2
            or type(config["WALLET_ID_XCH"]) is not int
            or config["WALLET_ID_XCH"] != 1
            or type(config["CAT_DECIMALS"]) is not int
            or not 0 <= config["CAT_DECIMALS"] <= 18
            or type(config["CAT_TICKER_ID"]) is not str
            or re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", config["CAT_TICKER_ID"]) is None
        ):
            raise ValueError("invalid configured asset scope")
        metadata = wallet.get_cat_metadata_snapshot()
        if not _succeeded(metadata) or type(metadata.get("cats")) is not list:
            raise ValueError("missing actual CAT metadata")
        matching = []
        for cat in metadata["cats"]:
            if type(cat) is not dict or "asset_id" not in cat:
                raise ValueError("malformed token metadata")
            # Sage's TokenRecord represents the native asset with null.
            if cat["asset_id"] is not None and _hex(cat["asset_id"]) == asset_id:
                matching.append(cat)
        if (
            len(matching) != 1
            or type(matching[0].get("precision")) is not int
            or matching[0]["precision"] != config["CAT_DECIMALS"]
        ):
            raise ValueError("actual CAT missing or ambiguous")
    except (KeyError, TypeError, ValueError):
        raise ValueError("FEE_WALLET_ASSET_UNAVAILABLE") from None
    observed = {
        asset: _selectable_inventory(aid, identity["network"])
        for asset, aid in (("xch", None), ("cat", asset_id))
    }
    observed_at = datetime.now(timezone.utc)
    address = wallet.get_next_address(config["WALLET_ID_XCH"], new_address=False)
    if not _succeeded(address) or type(address.get("address")) is not str:
        raise ValueError("FEE_WALLET_ADDRESS_UNAVAILABLE")
    try:
        decode_wallet_puzzle_hash(address["address"])
        prefix = "xch1" if identity["network"] == "mainnet" else "txch1"
        if not address["address"].startswith(prefix):
            raise ValueError("network address mismatch")
    except ValueError:
        raise ValueError("FEE_WALLET_ADDRESS_UNAVAILABLE") from None
    if config != _configuration():
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED")
    try:
        after = _verified_identity(config)
    except ValueError:
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED") from None
    if after != identity:
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED")
    ids = [row["coin_id"] for rows in observed.values() for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("FEE_WALLET_INVENTORY_UNAVAILABLE")
    _reconcile_unsettled_confirmations(identity, observed, observed_at)
    # The protection query returns norm_coin_id ('0x'-prefixed) ids while the
    # wallet rows are bare hex; compare in one canonical form.
    reconciliation = {
        _hex(coin_id) for coin_id in database.get_coin_reconciliation_protected_ids(ids)
    }
    coins = []
    for asset, rows in observed.items():
        # DB 'reserve' designations are top-up pool fuel that prep and the bot
        # sweeps move spare coins into; they are ordinary sources here. The
        # user's reserve is the configured floor, kept unspent by value.
        # Reconciliation claims (offers/wallet effects) stay untouchable.
        for row in rows:
            protected = row["coin_id"] in reconciliation
            purpose = "protected" if protected else ""
            coins.append(
                SelectableCoin(
                    asset, row["coin_id"], row["amount_mojos"], purpose, True, protected
                )
            )
    return {
        "identity": {
            **identity,
            "wallet_id": config["CAT_WALLET_ID"],
            "xch_wallet_id": config["WALLET_ID_XCH"],
            "asset_id": asset_id,
            "ticker": config["CAT_TICKER_ID"],
        },
        "configuration": config,
        "receive_address": address["address"],
        "snapshot": CoinSnapshot(tuple(coins)),
    }


def _saved_sizing_price(asset_id: str) -> dict | None:
    """Return the token's latest trusted price if it was saved recently.

    Smart Settings and the bot save this with their market confidence. Reading
    it never fetches a price or advances trading state. Only the newest record
    counts: a RED result is never bypassed by an older good one. ``saved_at`` is
    when the price was saved; a held price can itself be older than that.
    """
    saved = database.get_latest_market_confidence_snapshot(asset_id)
    if saved is None or saved["state"] not in ("GREEN", "AMBER"):
        return None
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(saved["derived_at"])
        price = Decimal(saved["trusted_midpoint"])
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not timedelta(0) <= age <= _SAVED_PRICE_MAX_AGE:
        return None
    if not price.is_finite() or price <= 0:
        return None
    return {
        "source": "saved",
        "price_xch": format(price, "f"),
        "saved_at": saved["derived_at"],
    }


def _sizing_price(asset_id: str) -> dict | None:
    """Prefer the live two-sided quote, then a recently saved trusted price."""
    import api_server

    from coin_sizing import current_sell_sizing_mid

    live = api_server._get_readonly_mid_price_str()
    quote = (
        {"source": "live", "price_xch": live, "saved_at": None}
        if live is not None
        else _saved_sizing_price(asset_id)
    )
    if quote is not None:
        # Thin-market sells are posted from the outside ask, not the midpoint.
        price = current_sell_sizing_mid(asset_id, quote["price_xch"])
        if price is not None:
            quote["price_xch"] = format(price, "f")
    return quote


def _campaign_is_stopped_for_fee_recovery(campaign: object) -> bool:
    """Recognize explicit and policy-materialized Bootstrap stop states."""

    return type(campaign) is dict and (
        campaign.get("status") == "stopped"
        or (campaign.get("status") == "active" and campaign.get("stage") == "stopped")
    )


def read_fee_economic_snapshot(request_options: dict) -> dict:
    """Read a current trusted wallet/configuration/campaign economic recipe.

    This boundary creates no approval, effect claim or spending authority. The
    preview service still needs exact staged inspection, fresh quotes and funding;
    execution must consume the frozen outputs instead of regenerating sizes.
    """
    from coin_prep_economics import (
        build_exact_prep_economics,
        build_standard_prep_economics,
        normalize_fee_prep_options,
        validate_fee_pool_configuration,
    )

    options = normalize_fee_prep_options(request_options)
    context = read_fee_wallet_snapshot()
    config, identity = context["configuration"], context["identity"]
    from blueprints.coin_prep import _active_bootstrap_coin_prep_context
    from tx_fees import get_fee_pool_plan

    validate_fee_pool_configuration(config)
    fee_pool = get_fee_pool_plan()
    recovery_action = options.get("cancellation_recovery_action")
    recovery_recipe = None
    recovery_execution_context = None
    try:
        stopped = (
            database.get_bootstrap_campaign(options["bootstrap_campaign_id"])
            if "bootstrap_campaign_id" in options
            else None
        )
        campaign_has_cleanup = False
        if (
            recovery_action is not None
            and type(stopped) is dict
            and stopped.get("status") in {"active", "stopped"}
        ):
            # A campaign can own live offers whose exact network cancellation
            # cost exceeds or outlives its old approval. Permit a read-only,
            # cancellation-only renewal quote whenever cleanup is genuinely
            # outstanding. This also covers an operator pressing wallet-wide
            # Cancel All before explicitly stopping an otherwise active campaign.
            from blueprints.bootstrap import _campaign_trade_ids

            campaign_has_cleanup = bool(
                _campaign_trade_ids(options["bootstrap_campaign_id"])
            )
        server_recovery_ready = campaign_has_cleanup or (
            recovery_action == "bootstrap_stop"
            and _campaign_is_stopped_for_fee_recovery(stopped)
        )
        if recovery_action is not None and not server_recovery_ready:
            raise ValueError("FEE_PREP_CAMPAIGN_UNAVAILABLE")
        if recovery_action is not None:
            raise ValueError("bootstrap_coin_prep_not_authorized:fee_reserve")
        bootstrap = _active_bootstrap_coin_prep_context(options)
    except ValueError as exc:
        if (
            str(exc) != "bootstrap_coin_prep_not_authorized:fee_reserve"
            or "bootstrap_campaign_id" not in options
            or recovery_action is None
        ):
            raise
        # Creation authority remains stopped after a campaign fee overrun or
        # while its offers still need cleanup, but the operator still needs a
        # truthful cancellation-only recovery quote.
        # Reuse only the last explicitly approved, frozen campaign recipe; do
        # not derive fresh outputs or turn the stopped campaign back on.
        approval_id = database.get_latest_coin_prep_fee_approval_for_campaign(
            options["bootstrap_campaign_id"]
        )
        if approval_id is None:
            raise ValueError("FEE_PREP_CAMPAIGN_UNAVAILABLE") from exc
        consent = database.get_coin_prep_fee_approval_context(approval_id)
        scope = json.loads(consent["scope_json"])
        plan = json.loads(consent["plan_json"])
        binding = json.loads(consent["quote_json"]).get("execution_context")
        from coin_prep_fee_execution import (
            cancellation_recovery_configuration_matches,
            encode_execution_configuration,
            validate_execution_context,
        )

        approved_revision = plan.get("campaign_revision")
        requested_revision = options["bootstrap_campaign_revision"]
        recovery_revision_matches = approved_revision == requested_revision or (
            (campaign_has_cleanup or _campaign_is_stopped_for_fee_recovery(stopped))
            and stopped.get("revision") == requested_revision
            and type(approved_revision) is int
            and requested_revision > approved_revision
        )

        if (
            scope.get("campaign_id") != options["bootstrap_campaign_id"]
            or not recovery_revision_matches
            or options["target_seconds"] != plan.get("target_seconds")
            or any(identity.get(key) != scope.get(key) for key in identity)
            or binding is None
            or type(binding.get("configuration")) is not dict
            or not cancellation_recovery_configuration_matches(
                encode_execution_configuration(config), binding.get("configuration")
            )
            or binding.get("receive_address") != context["receive_address"]
        ):
            raise ValueError("FEE_PREP_CAMPAIGN_UNAVAILABLE") from exc
        # A stopped campaign can be recovered after startup/session projection
        # has changed ordinary trading settings (for example, two-sided to
        # buy-only).  Cancellation-only renewal reuses the validated frozen
        # recipe and creates a fresh approval bound to the current wallet
        # snapshot, so old-vs-current trading configuration equality is not an
        # authority boundary here. Identity and receive-address equality above
        # remain mandatory.
        recovery_recipe = validate_execution_context(binding, scope, plan)
        recovery_execution_context = binding
        campaign = database.get_bootstrap_campaign(options["bootstrap_campaign_id"])
        if type(campaign) is not dict or campaign.get("status") not in {
            "active",
            "stopped",
        }:
            raise ValueError("FEE_PREP_CAMPAIGN_UNAVAILABLE") from exc
        bootstrap = {
            "campaign": campaign,
            "worker_args": dict(recovery_recipe["worker_args"]),
            "recovery_only": True,
        }
    campaign = None
    sizing_price = None
    if bootstrap is not None:
        campaign = bootstrap["campaign"]
        if (
            type(campaign) is not dict
            or campaign.get("status")
            not in (
                ("active", "stopped") if recovery_recipe is not None else ("active",)
            )
            or campaign.get("network") != identity["network"]
            or campaign.get("wallet_type") != identity["wallet_type"]
            or campaign.get("wallet_fingerprint") != identity["wallet_fingerprint"]
            or campaign.get("wallet_id") != identity["wallet_id"]
            or campaign.get("asset_id") != identity["asset_id"]
        ):
            raise ValueError("FEE_PREP_CAMPAIGN_UNAVAILABLE")
        if options["coin_multiplier"] != "1":
            raise ValueError("FEE_PREP_CAMPAIGN_MULTIPLIER_UNSUPPORTED")
        recipe = recovery_recipe or build_exact_prep_economics(
            configuration=config,
            worker_args=bootstrap["worker_args"],
            campaign_revision=campaign["revision"],
            target_seconds=options["target_seconds"],
        )
    else:
        if "bootstrap_campaign_id" in options:
            raise ValueError("FEE_PREP_CAMPAIGN_UNAVAILABLE")
        sizing_price = _sizing_price(identity["asset_id"])
        recipe = build_standard_prep_economics(
            configuration=config,
            fee_pool=fee_pool,
            live_price=sizing_price["price_xch"] if sizing_price else None,
            coin_multiplier=options["coin_multiplier"],
            target_seconds=options["target_seconds"],
        )
        if recipe["worker_args"]["cat_target"] == 0:
            sizing_price = None  # Only sell coins are sized from the price.
    if config != _configuration() or fee_pool != get_fee_pool_plan():
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED")
    try:
        after = _verified_identity(config)
    except ValueError:
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED") from None
    if any(after[key] != identity[key] for key in after):
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED")
    if (
        campaign is not None
        and database.get_bootstrap_campaign(campaign["campaign_id"]) != campaign
    ):
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED")
    return {
        **context,
        "recipe": recipe,
        "sizing_price": sizing_price,
        "campaign": campaign,
        "recovery_only": bool(
            type(bootstrap) is dict and bootstrap.get("recovery_only") is True
        ),
        "recovery_execution_context": recovery_execution_context,
        "request_options": options,
        "fee_pool": fee_pool,
        "dispatch_authorized": False,
    }


def read_approved_prep_fee_snapshot(
    approval_id: str, *, expected_recovery_action: str | None = None
) -> dict:
    """Read fresh selectable inventory under immutable approved economics.

    A later price or an expected change in source inventory cannot resize the
    approved targets. This does NOT prove intermediate transaction completion,
    price a bundle, claim inputs or authorize signing. Dispatch must inspect its
    exact executable effect, use authoritative operation evidence and reserve
    its fresh final fee. Changed configuration/identity/address/campaign requires
    new consent rather than silently substituting a new recipe.
    """
    from coin_prep_fee_approval import canonical_fee_contract, validate_fee_consent
    from coin_prep_fee_execution import (
        cancellation_recovery_configuration_matches,
        configurations_match,
        encode_execution_configuration,
        validate_execution_context,
    )

    consent = database.get_coin_prep_fee_approval_context(approval_id)
    from coin_prep_economics import normalize_fee_prep_options
    from coin_prep_fee_approval import fee_approval_authority

    request_options = normalize_fee_prep_options(
        json.loads(consent["request_options_json"])
    )
    recovery_action = request_options.get("cancellation_recovery_action")
    if expected_recovery_action is not None and expected_recovery_action not in {
        "cancel_all",
        "bootstrap_stop",
    }:
        raise ValueError("FEE_APPROVAL_RECOVERY_ACTION_INVALID")
    raw_scope = json.loads(consent["scope_json"])
    stored_authority = json.loads(consent["quote_json"]).get("approval_authority")
    if raw_scope.get(
        "campaign_id"
    ) is not None and stored_authority != fee_approval_authority(request_options):
        # Campaign approvals written by the buggy pre-marker candidate cannot
        # prove whether they were ordinary prep or cancellation-only consent.
        # Require a fresh displayed approval after upgrade instead of guessing.
        raise ValueError("FEE_APPROVAL_LEGACY_UNSCOPED")
    if recovery_action is not None and expected_recovery_action is None:
        raise ValueError("FEE_APPROVAL_RECOVERY_ONLY")
    if recovery_action is not None and recovery_action != expected_recovery_action:
        raise ValueError("FEE_APPROVAL_RECOVERY_ACTION_MISMATCH")
    allow_campaign_fee_recovery = expected_recovery_action is not None
    approved = canonical_fee_contract(raw_scope, json.loads(consent["plan_json"]))
    if any(
        approved[key] != consent[key]
        for key in ("scope_sha256", "plan_sha256", "scope_json", "plan_json")
    ):
        raise ValueError("FEE_APPROVAL_STALE")
    if consent["version"] != consent["latest_version"]:
        raise ValueError("FEE_APPROVAL_STALE")
    binding = json.loads(consent["quote_json"]).get("execution_context")
    if binding is None:
        raise ValueError("FEE_EXECUTION_CONTEXT_REQUIRED")
    recipe = validate_execution_context(binding, approved["scope"], approved["plan"])

    def configuration_matches(encoded):
        return configurations_match(encoded, binding["configuration"]) or (
            allow_campaign_fee_recovery
            and cancellation_recovery_configuration_matches(
                encoded, binding["configuration"]
            )
        )

    if not configuration_matches(encode_execution_configuration(_configuration())):
        raise ValueError("FEE_APPROVAL_STALE")
    context = read_fee_wallet_snapshot()
    scope = approved["scope"]
    if (
        any(context["identity"][key] != scope[key] for key in context["identity"])
        or not configuration_matches(
            encode_execution_configuration(context["configuration"])
        )
        or context["receive_address"] != binding["receive_address"]
    ):
        raise ValueError("FEE_APPROVAL_STALE")
    campaign = None
    if scope["session_id"] is not None:
        session = database.get_coin_prep_fee_session(scope["session_id"])
        identity_json = json.dumps(
            context["identity"], sort_keys=True, separators=(",", ":")
        )
        if (
            session["current_session_id"] != scope["session_id"]
            or session["identity_json"] != identity_json
            or database.list_active_bootstrap_campaigns_for_asset(scope["asset_id"])
        ):
            raise ValueError("FEE_APPROVAL_STALE")
    else:
        campaign = database.get_bootstrap_campaign(scope["campaign_id"])
        approved_revision = approved["plan"]["campaign_revision"]
        if (
            allow_campaign_fee_recovery
            and recovery_action is None
            and type(campaign) is dict
            and campaign.get("status") == "active"
            and campaign.get("stage") == "stopped"
        ):
            # An ordinary preparation approval may reserve its original
            # cancellation allowance, including an explicit manual stop. A
            # policy-materialized stop keeps the campaign active solely for
            # cleanup and needs newly displayed, action-bound consent.
            raise ValueError("FEE_APPROVAL_RECOVERY_ACTION_MISMATCH")
        campaign_has_cleanup = False
        if (
            allow_campaign_fee_recovery
            and type(campaign) is dict
            and campaign.get("status") in {"active", "stopped"}
        ):
            from blueprints.bootstrap import _campaign_trade_ids

            campaign_has_cleanup = bool(_campaign_trade_ids(scope["campaign_id"]))
        cleanup_recovery_revision = (
            allow_campaign_fee_recovery
            and type(campaign) is dict
            and (
                campaign_has_cleanup or _campaign_is_stopped_for_fee_recovery(campaign)
            )
            and type(approved_revision) is int
            and type(campaign.get("revision")) is int
            and campaign.get("revision") > approved_revision
        )
        if (
            type(campaign) is not dict
            or campaign.get("status")
            not in (
                ("active", "stopped") if allow_campaign_fee_recovery else ("active",)
            )
            or (
                campaign.get("revision") != approved_revision
                and not cleanup_recovery_revision
            )
            or any(
                campaign.get(key) != scope[key]
                for key in (
                    "network",
                    "wallet_type",
                    "wallet_fingerprint",
                    "wallet_id",
                    "asset_id",
                )
            )
        ):
            raise ValueError("FEE_APPROVAL_STALE")
        campaign_budget_mojos = int(
            Decimal(str(campaign["fee_budget_xch"])) * Decimal(10**12)
        )
        if (
            database.get_bootstrap_campaign_authoritative_fee_spent_mojos(
                campaign["campaign_id"]
            )
            > campaign_budget_mojos
            and not allow_campaign_fee_recovery
        ):
            # A recovery approval may fund cancellation, but must never revive
            # the frozen preparation plan after the immutable campaign budget
            # has already been exceeded.
            raise ValueError("FEE_CAMPAIGN_BUDGET_EXCEEDED")
    # A version change during wallet reads must not leave stale consent usable.
    approval = validate_fee_consent(
        approval_id=approval_id, scope=scope, economic_plan=approved["plan"]
    )
    if not configuration_matches(encode_execution_configuration(_configuration())):
        raise ValueError("FEE_APPROVAL_STALE")
    return {
        **context,
        "recipe": recipe,
        "campaign": campaign,
        "scope": scope,
        "request_options": request_options,
        "recovery_only": recovery_action is not None,
        "recovery_action": recovery_action,
        "approval": approval,
        "dispatch_authorized": False,
    }


def read_next_prep_fee_snapshot(request_options: dict) -> dict:
    """Collect retained funding and fresh exact cost/fee evidence for next batch.

    This internal read-only input is not a full multistage preview/approval API.
    Later stages still need honest projected costs/counts and cancellation cover;
    no caller receives a consent, reservation or dispatch permission here.
    """
    from coin_prep_fee_funding import prepare_fee_inventory
    from coin_prep_fee_pricing import is_current_fee_quote, price_next_prep_batch

    context = read_fee_economic_snapshot(request_options)
    recipe = context["recipe"]
    floors = recipe["economic_plan"]["reserve_floors_mojos"]
    recovery_only = context["recovery_only"] is True
    funding = prepare_fee_inventory(
        context["snapshot"], () if recovery_only else recipe["targets"], floors
    )
    if recovery_only:
        return {
            **context,
            "funding": funding,
            "pricing": None,
            "available": True,
            "reason": "cancellation_recovery",
            "dispatch_authorized": False,
        }
    if funding["principal_funded"] is not True:
        return {
            **context,
            "funding": funding,
            "available": False,
            "reason": "FEE_PREP_PRINCIPAL_UNFUNDED",
            "dispatch_authorized": False,
        }
    pricing = price_next_prep_batch(
        snapshot=funding["snapshot"],
        targets=recipe["targets"],
        reserve_floors=floors,
        receive_address=context["receive_address"],
        cat_asset_id=context["identity"]["asset_id"],
        target_seconds=recipe["economic_plan"]["target_seconds"],
    )
    # Re-read actual inventory/protection, not just a total or configuration flag.
    # A slow unsigned build/quote cannot leave a changed economic context usable.
    try:
        after = read_fee_economic_snapshot(context["request_options"])
    except ValueError:
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED") from None
    if any(
        after[key] != context[key]
        for key in (
            "identity",
            "configuration",
            "receive_address",
            "snapshot",
            "recipe",
            "campaign",
            "fee_pool",
        )
    ):
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED")
    if pricing["available"] is True and pricing["transaction_required"] is True:
        if pricing["plan"].fee_mojos > funding["fee_funding_mojos"]:
            return {
                **context,
                "funding": funding,
                "available": False,
                "reason": "FEE_PREP_FUNDING_INSUFFICIENT",
                "dispatch_authorized": False,
            }
        if not is_current_fee_quote(
            pricing["quote"],
            pricing["inspection"]["cost"],
            recipe["economic_plan"]["target_seconds"],
        ):
            return {
                **context,
                "funding": funding,
                "available": False,
                "reason": "FEE_ESTIMATE_UNAVAILABLE",
                "dispatch_authorized": False,
            }
    return {
        **context,
        "funding": funding,
        "pricing": pricing,
        "provider_failures": pricing.get("provider_failures", []),
        "available": pricing["available"],
        "reason": pricing["reason"],
        **(
            {"reason_detail": pricing["reason_detail"]}
            if type(pricing.get("reason_detail")) is str
            else {}
        ),
        "dispatch_authorized": False,
    }


def _confirmed_after(coins, plan, round_label):
    """Coins after ``plan`` confirms: its roots are gone, its outputs appear.

    Output identities are synthetic labels used only to replay the planner;
    they never become selectable evidence, claims or dispatch inputs.
    """
    from dataclasses import replace
    from hashlib import sha256

    spent = set(plan.source_coin_ids) | {plan.fee_source_id}
    remaining = [c for c in coins if c.coin_id not in spent]
    created = [
        SelectableCoin(
            output.asset,
            sha256(f"projected-{round_label}:{index}".encode("ascii")).hexdigest(),
            output.amount_mojos,
        )
        for index, output in enumerate(plan.outputs)
    ]
    # Classification decides reuse again each round, exactly as dispatch does.
    return [c if c.protected else replace(c, purpose="") for c in remaining] + created


def simulate_future_cat_rounds(
    snapshot, first_plan, targets, reserve_floors, fee, max_outputs=None
):
    """Replay the shared planner's greedy CAT rounds after ``first_plan``.

    A fragmented CAT wallet funds only the leading targets its 50 largest
    inputs can cover, so later rounds spend the remaining selectable CAT coins
    plus earlier CAT change. Each later CAT batch also consumes one separate
    XCH fee root (``fee``) and returns its change. Returns the later CAT plans
    and the projected coins left for the following native stage, or a reason.
    """
    from coin_prep_batch_plan import BatchRefusal, plan_batch
    from coin_prep_fee_funding import prepare_fee_inventory
    from coin_prep_fee_pricing import MAX_PREP_BATCHES, prep_batch_constraints

    coins = _confirmed_after(list(snapshot.coins), first_plan, "cat-1")
    rounds = []
    for number in range(2, MAX_PREP_BATCHES + 2):
        funded = prepare_fee_inventory(
            CoinSnapshot(tuple(coins)), targets, reserve_floors
        )
        plan = plan_batch(
            funded["snapshot"],
            targets,
            prep_batch_constraints(reserve_floors, fee, max_outputs),
        )
        if type(plan) is BatchRefusal:
            return {
                "available": False,
                "reason": "FEE_FUTURE_CAT_FEE_SOURCE_UNAVAILABLE"
                if plan.code == "FEE_SOURCE_REQUIRED"
                else "FEE_FUTURE_CAT_ROUNDS_NOT_CONVERGED",
            }
        if plan.transaction_required is False or plan.asset != "cat":
            return {
                "available": True,
                "rounds": rounds,
                "snapshot": funded["snapshot"],
                "next_plan": plan,
            }
        rounds.append(plan)
        coins = _confirmed_after(list(funded["snapshot"].coins), plan, f"cat-{number}")
    return {"available": False, "reason": "FEE_PREP_BATCH_LIMIT_EXCEEDED"}


def _cat_round_profile(rounds):
    """Componentwise maximum shape over every later CAT round (conservative)."""
    shapes = []
    for plan in rounds:
        cat_amounts = [o.amount_mojos for o in plan.outputs if o.asset == "cat"]
        shapes.append(
            (
                len(plan.source_coin_ids),
                len(cat_amounts),
                len(cat_amounts) - len(set(cat_amounts)),
                sum(o.asset == "xch" for o in plan.outputs),
            )
        )
    return {
        "cat_inputs": max(s[0] for s in shapes),
        "cat_outputs": max(s[1] for s in shapes),
        "cat_ephemeral_outputs": max(s[2] for s in shapes),
        # One XCH fee root, and at least one priced XCH output (its change).
        "xch_outputs": max(1, max(s[3] for s in shapes)),
    }


def read_staged_prep_fee_snapshot(request_options: dict, *, quote_provider) -> dict:
    """Collect exact current batch, future XCH stage and cancellation cover.

    Projections price observed standard wallet templates, never synthetic effect
    evidence. Cancellation protection covers one individually priced cancel per
    prepared replacement root; cheaper bulk cancellation does not enlarge this
    allowance. This is an estimate of cover, not a promise all cancels are needed.
    Bounded prerequisite/compatibility planning remains fail-closed when the
    shared exact batch planner cannot represent the current workflow.
    """
    from chia_rs import CoinSpend
    from coin_prep_batch_plan import BatchPlan, PlannedOutput
    from coin_prep_fee_projection import (
        PROJECTION_OVER_BLOCK_COST,
        project_standard_cost,
    )
    from coin_prep_fee_pricing import (
        MAX_PREP_BATCHES,
        MAX_PREP_TRANSACTION_COST,
        is_current_fee_quote,
    )
    from coin_prep_unsigned import inspect_batch_unsigned
    from fee_estimation import fee_failure_diagnostics

    context = read_next_prep_fee_snapshot(request_options)
    if context["available"] is not True:
        return context
    recovery_only = context["recovery_only"] is True
    plan = None if recovery_only else context["pricing"]["plan"]
    stages, quotes, profiles, templates = [], {}, {}, {}
    target_seconds = context["recipe"]["economic_plan"]["target_seconds"]

    def unavailable(reason):
        return {
            **context,
            "available": False,
            "reason": reason,
            "dispatch_authorized": False,
        }

    def remember(inspection):
        if inspection.get("available") is not True:
            return False
        validated = inspection["validated_unsigned"]
        assets = {
            row["coin_id"].removeprefix("0x").lower(): "cat"
            if row.get("asset") and row["asset"].get("asset_id")
            else "xch"
            for row in validated["summary"]["inputs"]
        }
        for raw in validated["coin_spends"]:
            # Sage permits bare hex; executable inspection already validated
            # this exact bundle. chia_rs JSON parsing additionally requires 0x.
            normalized = {**raw, "coin": dict(raw["coin"])}
            for key in ("puzzle_reveal", "solution"):
                normalized[key] = "0x" + normalized[key].removeprefix("0x")
            for key in ("parent_coin_info", "puzzle_hash"):
                normalized["coin"][key] = "0x" + normalized["coin"][key].removeprefix(
                    "0x"
                )
            spend = CoinSpend.from_json_dict(normalized)
            templates.setdefault(assets[spend.coin.name().hex()], spend.puzzle_reveal)
        return True

    native_prerequisite = (
        plan is not None
        and plan.transaction_required
        and plan.asset == "xch"
        and bool(plan.outputs)
        and all(o.ordinal < 0 and o.purpose == "change" for o in plan.outputs)
    )
    if plan is not None and plan.transaction_required:
        inspection = context["pricing"]["inspection"]
        remember(inspection)
        name = "prep_xch_consolidation" if native_prerequisite else f"prep_{plan.asset}"
        stages.append(
            {
                "stage_id": name,
                "cost": inspection["cost"],
                "cost_kind": "exact_unsigned",
                "transaction_count_min": 1,
                "transaction_count_max": 1,
                "cancellation": False,
            }
        )
        quotes[name] = context["pricing"]["quote"]

    cancellation_counts = {
        asset: sum(
            t.asset == asset and t.purpose == "replacement"
            for t in context["recipe"]["targets"]
        )
        for asset in ("xch", "cat")
    }
    # A batch trimmed under the cost cap prepares only its leading XCH
    # targets; the rest remain for later native batches.
    planned_native = (
        {(o.asset, o.ordinal) for o in plan.outputs if o.ordinal >= 0}
        if plan is not None and plan.transaction_required
        else set()
    )
    missing_native = [
        t
        for t in context["recipe"]["targets"]
        if plan is not None
        and t.asset == "xch"
        and (t.asset, t.ordinal) not in plan.reused_target_ids
        and (t.asset, t.ordinal) not in planned_native
    ]
    need_future_native = bool(
        plan is not None and plan.transaction_required and missing_native
    )
    floors = context["recipe"]["economic_plan"]["reserve_floors_mojos"]
    future_cat = None
    if plan is not None and plan.transaction_required and plan.asset == "cat":
        # Fee-independent first pass: CAT input selection never depends on the
        # fee, so this bounds the later CAT rounds before any of them is priced.
        future_cat = simulate_future_cat_rounds(
            context["funding"]["snapshot"],
            plan,
            context["recipe"]["targets"],
            floors,
            0,
        )
        if future_cat["available"] is not True:
            return unavailable(future_cat["reason"])
        if not future_cat["rounds"]:
            future_cat = None
    needed_templates = (
        {"xch"}
        if need_future_native or any(cancellation_counts.values()) or future_cat
        else set()
    )
    if cancellation_counts["cat"] or future_cat:
        needed_templates.add("cat")
    for asset in sorted(needed_templates - templates.keys()):
        coin = next(
            (
                c
                for c in context["funding"]["snapshot"].coins
                if c.asset == asset and c.selectable and not c.protected
            ),
            None,
        )
        if coin is None:
            return unavailable("FEE_PROJECTION_PUZZLE_UNSUPPORTED")
        # A read-only self-return probe learns the actual template, including
        # when a reused cohort needs no preparation transaction of its own.
        probe = BatchPlan(
            asset,
            (coin.coin_id,),
            None,
            (PlannedOutput(asset, "change", coin.amount_mojos, -1),),
            (),
            (),
            0,
        )
        try:
            inspected = inspect_batch_unsigned(
                probe, context["receive_address"], context["identity"]["asset_id"]
            )
            if not remember(inspected):
                return unavailable("FEE_PROJECTION_PUZZLE_UNSUPPORTED")
        except (ValueError, TypeError, KeyError):
            return unavailable("FEE_PROJECTION_PUZZLE_UNSUPPORTED")

    def add_projection(
        name,
        *,
        xch_inputs,
        cat_inputs,
        xch_outputs,
        count=1,
        count_min=1,
        cancellation=False,
        ephemerals=0,
        **cat_split,
    ):
        try:
            projection = project_standard_cost(
                native_puzzle=templates.get("xch"),
                cat_puzzle=templates.get("cat"),
                xch_inputs=xch_inputs,
                cat_inputs=cat_inputs,
                xch_outputs=xch_outputs,
                native_ephemeral_outputs=ephemerals,
                **cat_split,
            )
        except ValueError:
            return "FEE_PROJECTION_PROFILE_INVALID"
        if projection["available"] is not True:
            return projection["reason"]
        if projection["cost"] > MAX_PREP_TRANSACTION_COST:
            # Callers split oversized shapes first; never price a stage whose
            # single transaction the mempool would reject.
            return "FEE_PREP_COST_CAP_EXCEEDED"
        try:
            quote = quote_provider(projection["cost"], target_seconds=target_seconds)
        except Exception:
            return "FEE_ESTIMATE_UNAVAILABLE"
        if not is_current_fee_quote(quote, projection["cost"], target_seconds):
            context["provider_failures"] = fee_failure_diagnostics(quote)
            return "FEE_ESTIMATE_UNAVAILABLE"
        stages.append(
            {
                "stage_id": name,
                "cost": projection["cost"],
                "cost_kind": "projected",
                "transaction_count_min": count_min,
                "transaction_count_max": count,
                "cancellation": cancellation,
            }
        )
        quotes[name] = quote
        profiles[name] = {
            key: projection[key]
            for key in (
                "input_count_max",
                "output_count_max",
                "ephemeral_spend_count_max",
                "assumptions",
            )
        }
        if cancellation:
            profiles[name]["assumptions"].append(
                "one_individual_cancel_per_prepared_replacement"
            )
        return None

    def projected_cost(**profile):
        """Projected cost of a shape (int), or a refusal reason (str)."""
        try:
            projection = project_standard_cost(
                native_puzzle=templates.get("xch"),
                cat_puzzle=templates.get("cat"),
                **profile,
            )
        except ValueError:
            return "FEE_PROJECTION_PROFILE_INVALID"
        if projection["available"] is not True:
            if projection["reason"] == "FEE_PROJECTION_COST_EXCEEDS_BLOCK":
                # A lower bound on the true cost: one more than a block holds.
                # The loops below split or trim it like any over-cap shape (#289).
                return PROJECTION_OVER_BLOCK_COST
            return projection["reason"]
        return projection["cost"]

    cat_limit = None
    if future_cat is not None:
        # An oversized later CAT shape is replayed with the planner's own
        # output trimming until its projected transaction fits the cap. Each
        # step lowers the limit, so this ends within the output count.
        while True:
            shape = _cat_round_profile(future_cat["rounds"])
            cost = projected_cost(
                xch_inputs=1,
                cat_inputs=shape["cat_inputs"],
                xch_outputs=shape["xch_outputs"],
                cat_outputs=shape["cat_outputs"],
                cat_ephemeral_outputs=shape["cat_ephemeral_outputs"],
            )
            if type(cost) is str:
                return unavailable(cost)
            if cost <= MAX_PREP_TRANSACTION_COST:
                break
            current = shape["cat_outputs"] + shape["xch_outputs"]
            if current <= 3:
                return unavailable("FEE_PREP_COST_CAP_EXCEEDED")
            cat_limit = max(
                3, min(current - 1, current * MAX_PREP_TRANSACTION_COST // cost)
            )
            future_cat = simulate_future_cat_rounds(
                context["funding"]["snapshot"],
                plan,
                context["recipe"]["targets"],
                floors,
                0,
                cat_limit,
            )
            if future_cat["available"] is not True:
                return unavailable(future_cat["reason"])
        # Price every later CAT batch with the largest simulated shape: up to
        # 50 CAT roots plus one separate XCH fee root, creating its CAT targets,
        # CAT change and XCH fee change (repeated denominations as disclosed
        # intermediate CAT spends).
        rounds = len(future_cat["rounds"])
        shape = _cat_round_profile(future_cat["rounds"])
        reason = add_projection(
            "prep_cat_remaining",
            xch_inputs=1,
            cat_inputs=shape["cat_inputs"],
            xch_outputs=shape["xch_outputs"],
            count=rounds,
            count_min=rounds,
            cat_outputs=shape["cat_outputs"],
            cat_ephemeral_outputs=shape["cat_ephemeral_outputs"],
        )
        if reason:
            return unavailable(reason)
        profiles["prep_cat_remaining"]["assumptions"].append(
            "simulated_greedy_cat_rounds_max_shape"
        )
        # Replay with the priced fee so each later CAT batch claims its own
        # XCH fee root and the native stage sees only the remaining change.
        priced_cat = simulate_future_cat_rounds(
            context["funding"]["snapshot"],
            plan,
            context["recipe"]["targets"],
            floors,
            quotes["prep_cat_remaining"]["fee_mojos"],
            cat_limit,
        )
        if priced_cat["available"] is not True:
            return unavailable(priced_cat["reason"])
        if [r.source_coin_ids for r in priced_cat["rounds"]] != [
            r.source_coin_ids for r in future_cat["rounds"]
        ]:
            return unavailable("FEE_FUTURE_CAT_ROUNDS_NOT_CONVERGED")
        future_cat = priced_cat

    if need_future_native:
        # Confirmation changes the fee root to change, never a known selectable
        # future coin. Bound possible roots and explicitly include intermediate
        # spends for repeated denominations, plus possible change collision.
        inputs = sum(
            c.asset == "xch"
            and c.selectable
            and not c.protected
            and c.coin_id not in plan.reused_coin_ids
            for c in context["funding"]["snapshot"].coins
        )
        # A shape over the per-transaction cost cap is split into the fewest
        # equal native batches that each fit; dispatch trims by exact cost,
        # and its real batches are no larger in cost than this envelope.
        # An exact native batch trimmed under the cap is itself "prep_xch";
        # its leftover targets need their own stage identity.
        native_name = (
            "prep_xch_remaining"
            if plan.asset == "xch" and not native_prerequisite
            else "prep_xch"
        )
        native_parts = None
        for parts in range(1, MAX_PREP_BATCHES + 1):
            per_part = -(-len(missing_native) // parts)
            outputs = per_part + 1
            if outputs > 128:
                # One transaction creates at most 128 coins; a 100+ offer
                # ladder needs more native targets than that (live 2026-12-10).
                continue
            cost = projected_cost(
                xch_inputs=min(50, max(1, inputs)),
                cat_inputs=0,
                xch_outputs=outputs,
                native_ephemeral_outputs=outputs,
            )
            if type(cost) is str:
                return unavailable(cost)
            if cost <= MAX_PREP_TRANSACTION_COST:
                native_parts = parts
                break
        if native_parts is None:
            return unavailable("FEE_PREP_COST_CAP_EXCEEDED")
        reason = add_projection(
            native_name,
            xch_inputs=min(50, max(1, inputs)),
            cat_inputs=0,
            xch_outputs=outputs,
            ephemerals=outputs,
            count=native_parts,
        )
        if reason:
            return unavailable(reason)
        if native_parts > 1:
            profiles[native_name]["assumptions"].append(
                "split_under_per_transaction_cost_cap"
            )
        native_fees = quotes[native_name]["fee_mojos"] * native_parts
        # Inspect only future amounts, not invented selectable coin identities.
        # The CAT fee root is consumed; its validated change replaces it only
        # after confirmation. The later exact batch must refresh that evidence.
        future_amounts = [
            c.amount_mojos
            for c in context["funding"]["snapshot"].coins
            if c.asset == "xch"
            and c.selectable
            and not c.protected
            and c.coin_id not in plan.reused_coin_ids
            and c.coin_id not in plan.source_coin_ids
            and c.coin_id != plan.fee_source_id
        ]
        future_amounts += [
            o.amount_mojos
            for o in plan.outputs
            if o.asset == "xch" and o.purpose in {"change", "fee_change"}
        ]
        if future_cat is not None:
            # Later CAT batches each consume one XCH fee root; only their
            # projected fee change is left for the native stage.
            future_amounts = [
                c.amount_mojos
                for c in future_cat["snapshot"].coins
                if c.asset == "xch"
                and c.selectable
                and not c.protected
                and c.coin_id not in future_cat["next_plan"].reused_coin_ids
            ]
        principal = sum(t.amount_mojos for t in missing_native)
        largest = sum(sorted(future_amounts, reverse=True)[:50])
        if largest < principal + native_fees:
            if len(future_amounts) <= 50:
                return unavailable("FEE_FUTURE_NATIVE_FUNDING_UNAVAILABLE")
            native_stage = stages.pop()
            # Each bounded 50-root -> 1-root prerequisite reduces the number
            # of roots by 49. This upper cover includes every such fee even
            # when the target can be funded before all roots are consolidated.
            maximum = (len(future_amounts) - 50 + 48) // 49
            consolidation_name = (
                "prep_xch_consolidation_remaining"
                if native_prerequisite
                else "prep_xch_consolidation"
            )
            reason = add_projection(
                consolidation_name,
                xch_inputs=50,
                cat_inputs=0,
                xch_outputs=1,
                count=maximum,
                count_min=1 if largest < principal else 0,
            )
            if reason:
                return unavailable(reason)
            profiles[consolidation_name]["assumptions"].append(
                "bounded_native_50_to_1_prerequisites"
            )
            stages.append(native_stage)
            fee = quotes[consolidation_name]["fee_mojos"]
            for _ in range(maximum):
                future_amounts.sort(reverse=True)
                merged = sum(future_amounts[:50]) - fee
                if merged <= 0:
                    return unavailable("FEE_FUTURE_NATIVE_FUNDING_UNAVAILABLE")
                future_amounts = [merged, *future_amounts[50:]]
            if sum(future_amounts) < principal + native_fees:
                return unavailable("FEE_FUTURE_NATIVE_FUNDING_UNAVAILABLE")
    for asset in ("xch", "cat"):
        if cancellation_counts[asset]:
            reason = add_projection(
                f"cancel_{asset}",
                xch_inputs=2 if asset == "xch" else 1,
                cat_inputs=1 if asset == "cat" else 0,
                xch_outputs=2 if asset == "xch" else 1,
                count=cancellation_counts[asset],
                cancellation=True,
            )
            if reason:
                return unavailable(reason)
    # All network and unsigned construction has finished: do not persist a
    # confirmable preview if provider latency concealed a wallet/plan change.
    if (
        sum(s["transaction_count_max"] for s in stages if not s["cancellation"])
        > MAX_PREP_BATCHES
    ):
        return unavailable("FEE_PREP_BATCH_LIMIT_EXCEEDED")
    try:
        after = read_fee_economic_snapshot(context["request_options"])
    except ValueError:
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED") from None
    if any(
        after[key] != context[key]
        for key in (
            "identity",
            "configuration",
            "receive_address",
            "snapshot",
            "recipe",
            "campaign",
            "recovery_only",
            "fee_pool",
        )
    ):
        raise ValueError("FEE_WALLET_CONTEXT_CHANGED")
    if any(
        not is_current_fee_quote(quote, stage["cost"], target_seconds)
        for stage in stages
        for quote in (quotes[stage["stage_id"]],)
    ):
        return unavailable("FEE_ESTIMATE_UNAVAILABLE")
    return {
        **context,
        "stages": stages,
        "stage_quotes": quotes,
        "stage_profiles": profiles,
        "available": True,
        "dispatch_authorized": False,
    }
