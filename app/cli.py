"""The lgw admin CLI. Talks to the database directly; no running gateway required.

Exit codes: 0 success, 1 operation failure, 2 usage or environment error.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError

from app.auth import generate_key
from app.config import get_settings, provider_api_key
from app.db import build_engine, session_scope, set_engine
from app.models import ModelRoute, Price, VirtualKey, utcnow
from app.services.cost import resolve_price
from app.services.usage import reconcile, usage_report

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2

PROVIDERS = ("openai", "anthropic", "gemini")


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def _iso(value: datetime | None) -> str:
    return "-" if value is None else f"{value.replace(microsecond=0).isoformat()}Z"


def _print_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    right_aligned: frozenset[int] = frozenset(),
) -> None:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def render(cells: Sequence[str]) -> str:
        parts = [
            cell.rjust(widths[index]) if index in right_aligned else cell.ljust(widths[index])
            for index, cell in enumerate(cells)
        ]
        return "  ".join(parts).rstrip()

    print(render(headers))
    for row in rows:
        print(render(row))


def _money(value: Decimal | None, places: str = "0.01") -> str:
    return "-" if value is None else str(Decimal(value).quantize(Decimal(places)))


def _parse_decimal(raw: str, field: str) -> Decimal:
    try:
        value = Decimal(raw)
    except InvalidOperation:
        _fail(f"{field} must be a number, got '{raw}'")
        raise SystemExit(EXIT_USAGE) from None
    if not value.is_finite():
        # Decimal accepts NaN and Infinity; stored, either breaks every later listing.
        _fail(f"{field} must be a finite number, got '{raw}'")
        raise SystemExit(EXIT_USAGE)
    if value < 0:
        _fail(f"{field} must not be negative")
        raise SystemExit(EXIT_USAGE)
    return value


def cmd_keys_create(args: argparse.Namespace) -> int:
    budget = None if args.budget is None else _parse_decimal(args.budget, "budget")
    raw_key, key_hash, last4 = generate_key()
    with session_scope() as session:
        if session.scalar(select(VirtualKey).where(VirtualKey.name == args.name)) is not None:
            _fail(f"key '{args.name}' already exists")
            return EXIT_FAILURE
        session.add(
            VirtualKey(
                name=args.name,
                key_hash=key_hash,
                key_last4=last4,
                monthly_budget_usd=budget,
                cache_enabled=bool(args.cache),
                active=True,
                created_at=utcnow(),
            )
        )
    print(f"key: {raw_key} (shown once, store it now)", file=sys.stderr)
    budget_text = "unlimited" if budget is None else f"${_money(budget)}/month"
    print(
        f"created key '{args.name}'  budget={budget_text}  "
        f"cache={'on' if args.cache else 'off'}"
    )
    return EXIT_OK


def cmd_keys_list(_: argparse.Namespace) -> int:
    with session_scope() as session:
        keys = list(session.scalars(select(VirtualKey).order_by(VirtualKey.created_at)))
    if not keys:
        print("no keys created yet")
        return EXIT_OK
    rows = [
        [
            key.name,
            key.key_last4,
            _money(key.monthly_budget_usd),
            "on" if key.cache_enabled else "off",
            "yes" if key.active and key.revoked_at is None else "no",
            _iso(key.created_at),
        ]
        for key in keys
    ]
    _print_table(
        ["NAME", "LAST4", "BUDGET_USD", "CACHE", "ACTIVE", "CREATED"], rows, frozenset({2})
    )
    return EXIT_OK


def cmd_keys_revoke(args: argparse.Namespace) -> int:
    if not args.yes:
        try:
            answer = input(f"Revoke key {args.name}? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in {"y", "yes"}:
            print("aborted")
            return EXIT_OK
    with session_scope() as session:
        key = session.scalar(select(VirtualKey).where(VirtualKey.name == args.name))
        if key is None:
            _fail(f"key '{args.name}' not found")
            return EXIT_FAILURE
        key.active = False
        key.revoked_at = utcnow()
    print(f"revoked key '{args.name}'")
    return EXIT_OK


def cmd_keys_set_budget(args: argparse.Namespace) -> int:
    budget = _parse_decimal(args.usd, "budget")
    with session_scope() as session:
        key = session.scalar(select(VirtualKey).where(VirtualKey.name == args.name))
        if key is None:
            _fail(f"key '{args.name}' not found")
            return EXIT_FAILURE
        key.monthly_budget_usd = budget
    print(f"budget for '{args.name}' set to ${_money(budget)}/month (applies immediately)")
    return EXIT_OK


def _parse_route_spec(spec: str) -> tuple[str, str]:
    provider, _, provider_model = spec.partition(":")
    if not provider or not provider_model:
        _fail(f"route must be PROVIDER:MODEL, got '{spec}'")
        raise SystemExit(EXIT_USAGE)
    if provider not in PROVIDERS:
        _fail(f"unknown provider '{provider}', expected one of {', '.join(PROVIDERS)}")
        raise SystemExit(EXIT_USAGE)
    return provider, provider_model


def _print_routes(routes: Sequence[ModelRoute]) -> None:
    current = None
    for route in routes:
        if route.model != current:
            current = route.model
            print(f"routes for '{route.model}':")
        suffix = "" if route.active else "  (inactive)"
        print(f"  {route.position}. {route.provider}:{route.provider_model}{suffix}")


def cmd_routes_set(args: argparse.Namespace) -> int:
    """Replace a model's routes in one transaction, or refuse without touching anything."""
    specs = [_parse_route_spec(spec) for spec in args.routes]
    with session_scope() as session:
        missing: list[str] = []
        for provider, provider_model in specs:
            if not provider_api_key(provider):
                missing.append(f"{provider.upper()}_API_KEY is not configured")
            if resolve_price(session, provider, provider_model) is None:
                missing.append(f"no price row for {provider}:{provider_model}")
        if missing:
            for message in dict.fromkeys(missing):
                _fail(message)
            return EXIT_FAILURE
        session.execute(delete(ModelRoute).where(ModelRoute.model == args.model))
        session.flush()
        for position, (provider, provider_model) in enumerate(specs, start=1):
            session.add(
                ModelRoute(
                    model=args.model,
                    position=position,
                    provider=provider,
                    provider_model=provider_model,
                    active=True,
                )
            )
    print(f"routes for '{args.model}':")
    for position, (provider, provider_model) in enumerate(specs, start=1):
        print(f"  {position}. {provider}:{provider_model}")
    return EXIT_OK


def cmd_routes_list(_: argparse.Namespace) -> int:
    with session_scope() as session:
        routes = list(
            session.scalars(select(ModelRoute).order_by(ModelRoute.model, ModelRoute.position))
        )
    if not routes:
        print("no routes configured")
        return EXIT_OK
    _print_routes(routes)
    return EXIT_OK


def _price_text(value: Decimal) -> str:
    quantized = Decimal(value).quantize(Decimal("0.000001"))
    if quantized == quantized.quantize(Decimal("0.01")):
        return f"{quantized:.2f}"
    return f"{quantized:.6f}"


def _parse_effective_at(raw: str | None) -> datetime:
    if raw is None:
        return utcnow()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        _fail(f"--effective-at must be ISO-8601, got '{raw}'")
        raise SystemExit(EXIT_USAGE) from None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def cmd_prices_add(args: argparse.Namespace) -> int:
    input_price = _parse_decimal(args.input, "--input")
    output_price = _parse_decimal(args.output, "--output")
    cached_price = (
        None if args.cached_input is None else _parse_decimal(args.cached_input, "--cached-input")
    )
    write_price = (
        None if args.cache_write is None else _parse_decimal(args.cache_write, "--cache-write")
    )
    effective_at = _parse_effective_at(args.effective_at)
    with session_scope() as session:
        price = Price(
            provider=args.provider,
            provider_model=args.model,
            input_usd_per_mtok=input_price,
            output_usd_per_mtok=output_price,
            cached_input_usd_per_mtok=cached_price,
            cache_write_usd_per_mtok=write_price,
            effective_at=effective_at,
            created_at=utcnow(),
        )
        session.add(price)
        session.flush()
        price_id = price.id
    if args.effective_at is not None and effective_at < utcnow():
        print(
            "warning: effective_at is in the past; existing request rows are not re-costed",
            file=sys.stderr,
        )
    cached = "" if cached_price is None else f"cached=${_price_text(cached_price)}/Mtok "
    written = "" if write_price is None else f"write=${_price_text(write_price)}/Mtok "
    print(
        f"added price #{price_id}: {args.provider} {args.model} "
        f"in=${_price_text(input_price)}/Mtok out=${_price_text(output_price)}/Mtok {cached}"
        f"{written}effective {_iso(effective_at)}"
    )
    return EXIT_OK


def cmd_prices_list(args: argparse.Namespace) -> int:
    query = select(Price).order_by(Price.effective_at.desc(), Price.id.desc())
    if args.provider:
        query = query.where(Price.provider == args.provider)
    if args.model:
        query = query.where(Price.provider_model == args.model)
    with session_scope() as session:
        prices = list(session.scalars(query))
    if not prices:
        print("no prices recorded")
        return EXIT_OK
    rows = [
        [
            str(price.id),
            price.provider,
            price.provider_model,
            _price_text(price.input_usd_per_mtok),
            _price_text(price.output_usd_per_mtok),
            (
                "-"
                if price.cached_input_usd_per_mtok is None
                else _price_text(price.cached_input_usd_per_mtok)
            ),
            _iso(price.effective_at),
            (
                "-"
                if price.cache_write_usd_per_mtok is None
                else _price_text(price.cache_write_usd_per_mtok)
            ),
        ]
        for price in prices
    ]
    _print_table(
        [
            "ID",
            "PROVIDER",
            "MODEL",
            "IN_PER_MTOK",
            "OUT_PER_MTOK",
            "CACHED_PER_MTOK",
            "EFFECTIVE_AT",
            # Last, so scripts that read the earlier columns by position keep working.
            "WRITE_PER_MTOK",
        ],
        rows,
        frozenset({3, 4, 5, 7}),
    )
    return EXIT_OK


def cmd_usage(args: argparse.Namespace) -> int:
    month = args.month or utcnow().strftime("%Y-%m")
    try:
        with session_scope() as session:
            if args.verify:
                checks = reconcile(session, month)
            else:
                usage = usage_report(session, month, args.key)
    except ValueError:
        _fail(f"--month must look like YYYY-MM, got '{month}'")
        return EXIT_USAGE

    if args.verify:
        if not checks:
            print(f"no budgeted keys for {month}")
            return EXIT_OK
        for check in checks:
            status = "ok" if check.ok else "MISMATCH"
            print(
                f"{check.name}  {month}  spent={_money(check.spent_usd, '0.0001')}  "
                f"sum(requests)={_money(check.requests_usd, '0.0001')}  "
                f"reserved={_money(check.reserved_usd, '0.0001')}  {status}"
            )
        return EXIT_OK if all(check.ok for check in checks) else EXIT_FAILURE

    if args.json:
        payload = {
            "month": month,
            "keys": [
                {
                    "name": row.name,
                    "requests": row.requests,
                    "cache_hits": row.cache_hits,
                    "prompt_tokens": row.prompt_tokens,
                    "completion_tokens": row.completion_tokens,
                    "cost_usd": _money(row.cost_usd, "0.0001"),
                }
                for row in usage
            ],
            "total_cost_usd": _money(sum((r.cost_usd for r in usage), Decimal("0")), "0.0001"),
        }
        print(json.dumps(payload, indent=2))
        return EXIT_OK
    if not usage:
        print(f"no usage recorded for {month}")
        return EXIT_OK
    rows = [
        [
            r.name,
            month,
            str(r.requests),
            str(r.cache_hits),
            str(r.prompt_tokens),
            str(r.completion_tokens),
            _money(r.cost_usd, "0.0001"),
        ]
        for r in usage
    ]
    rows.append(
        [
            "TOTAL",
            "",
            str(sum(r.requests for r in usage)),
            str(sum(r.cache_hits for r in usage)),
            str(sum(r.prompt_tokens for r in usage)),
            str(sum(r.completion_tokens for r in usage)),
            _money(sum((r.cost_usd for r in usage), Decimal("0")), "0.0001"),
        ]
    )
    _print_table(
        ["KEY", "MONTH", "REQUESTS", "CACHE_HITS", "PROMPT_TOK", "COMPL_TOK", "COST_USD"],
        rows,
        frozenset({2, 3, 4, 5, 6}),
    )
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lgw", description="llm-gateway admin CLI")
    parser.add_argument("--db", help="database URL, overrides DATABASE_URL")
    commands = parser.add_subparsers(dest="group", required=True)

    keys = commands.add_parser("keys", help="manage virtual keys").add_subparsers(
        dest="command", required=True
    )

    create = keys.add_parser("create", help="create a key and print it once")
    create.add_argument("--name", required=True)
    create.add_argument("--budget", help="monthly budget in USD")
    create.add_argument("--cache", action="store_true", help="opt this key into the cache")
    create.set_defaults(func=cmd_keys_create)

    listing = keys.add_parser("list", help="list keys")
    listing.set_defaults(func=cmd_keys_list)

    revoke = keys.add_parser("revoke", help="revoke a key immediately")
    revoke.add_argument("name")
    revoke.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    revoke.set_defaults(func=cmd_keys_revoke)

    set_budget = keys.add_parser("set-budget", help="set a key's monthly budget")
    set_budget.add_argument("name")
    set_budget.add_argument("usd")
    set_budget.set_defaults(func=cmd_keys_set_budget)

    routes = commands.add_parser("routes", help="manage model routes").add_subparsers(
        dest="command", required=True
    )

    set_routes = routes.add_parser("set", help="replace a model's routes in priority order")
    set_routes.add_argument("model")
    set_routes.add_argument("routes", nargs="+", metavar="PROVIDER:MODEL")
    set_routes.set_defaults(func=cmd_routes_set)

    list_routes = routes.add_parser("list", help="list routes by model and priority")
    list_routes.set_defaults(func=cmd_routes_list)

    prices = commands.add_parser(
        "prices", help="manage the append-only price table"
    ).add_subparsers(dest="command", required=True)

    add_price = prices.add_parser("add", help="append a price row")
    add_price.add_argument("provider", choices=PROVIDERS)
    add_price.add_argument("model")
    add_price.add_argument("--input", required=True, help="USD per million input tokens")
    add_price.add_argument("--output", required=True, help="USD per million output tokens")
    add_price.add_argument(
        "--cached-input",
        dest="cached_input",
        help="USD per million prompt tokens served from the provider's cache (default: --input)",
    )
    add_price.add_argument(
        "--cache-write",
        dest="cache_write",
        help="USD per million prompt tokens written to the provider's cache (default: --input)",
    )
    add_price.add_argument("--effective-at", dest="effective_at", help="ISO-8601, defaults to now")
    add_price.set_defaults(func=cmd_prices_add)

    list_prices = prices.add_parser("list", help="list price rows, newest first")
    list_prices.add_argument("--provider", choices=PROVIDERS)
    list_prices.add_argument("--model")
    list_prices.set_defaults(func=cmd_prices_list)

    usage = commands.add_parser("usage", help="monthly usage per key, or --verify spend")
    usage.add_argument("--month", help="YYYY-MM, defaults to the current UTC month")
    usage.add_argument("--key", help="only this key")
    usage.add_argument("--json", action="store_true", help="emit one JSON object")
    usage.add_argument(
        "--verify", action="store_true", help="reconcile committed spend with request costs"
    )
    usage.set_defaults(func=cmd_usage)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        engine = build_engine(args.db or get_settings().database_url)
    except (RuntimeError, SQLAlchemyError) as exc:
        _fail(str(exc))
        return EXIT_USAGE
    set_engine(engine)
    try:
        return int(args.func(args))
    except SystemExit as exc:
        return int(exc.code or EXIT_USAGE)
    except SQLAlchemyError as exc:
        _fail(f"database error: {exc}")
        return EXIT_FAILURE
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
