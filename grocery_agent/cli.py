from __future__ import annotations

import argparse
import json
import os
from datetime import date
from pathlib import Path

from grocery_agent.agent import GroceryAgent
from grocery_agent.browser import AppleScriptChromeSession, BrowserAutomationError
from grocery_agent.costco import MockCostcoClient
from grocery_agent.costco_sameday import CostcoSameDayBrowserAgent, SafetyGateError, remember_product_rule
from grocery_agent.gemini_hosting import CalendarEvent
from grocery_agent.models import GroceryProfile, PantryEstimate, ProductRule
from grocery_agent.notifications import ReviewLinkBuilder, TelegramApiClient, TelegramCartBot, TelegramCostcoBot, TelegramNotifier
from grocery_agent.scheduler import BiweeklySundayScheduler
from grocery_agent.storage import JsonStore


def main() -> None:
    parser = argparse.ArgumentParser(description="Personal Costco grocery-ordering agent")
    subcommands = parser.add_subparsers(dest="command", required=True)

    subcommands.add_parser("init-demo", help="Create a demo household profile")
    cart_parser = subcommands.add_parser("cart", help="Generate a cart from a comma-separated list")
    cart_parser.add_argument("items")
    subcommands.add_parser("review", help="Review the latest cart")
    approve_parser = subcommands.add_parser("approve", help="Approve the latest cart")
    approve_parser.add_argument("--approver", default="user")
    reject_parser = subcommands.add_parser("reject", help="Reject the latest cart")
    reject_parser.add_argument("--reason", default="Rejected by user.")
    edit_parser = subcommands.add_parser("edit-qty", help="Edit a product quantity by SKU")
    edit_parser.add_argument("sku")
    edit_parser.add_argument("quantity", type=int)
    subcommands.add_parser("place-order", help="Place approved mocked Costco order")
    proactive_parser = subcommands.add_parser("proactive", help="Prepare cart if every-other-Sunday schedule is due")
    proactive_parser.add_argument("--today", default=date.today().isoformat())
    proactive_parser.add_argument("--anchor-sunday", default="2026-05-10")
    hosting_parser = subcommands.add_parser("gemini-hosting", help="Suggest dinner plan and grocery cart from upcoming calendar events")
    hosting_parser.add_argument("events_file", help="JSON file containing calendar events")
    hosting_parser.add_argument("--today", default=date.today().isoformat())
    hosting_parser.add_argument("--horizon-days", type=int, default=14)
    rule_parser = subcommands.add_parser("remember-rule", help="Remember an exact Costco Same Day product mapping")
    rule_parser.add_argument("item")
    rule_parser.add_argument("search_query")
    rule_parser.add_argument("product_name")
    rule_parser.add_argument("--quantity", type=int, default=1)
    rule_parser.add_argument("--max-price", type=float)
    policy_parser = subcommands.add_parser("set-policy", help="Set checkout policy defaults")
    policy_parser.add_argument("--address")
    policy_parser.add_argument("--zip")
    policy_parser.add_argument("--tip", type=float)
    policy_parser.add_argument("--max-total", type=float)
    browser_parser = subcommands.add_parser("browser-preflight", help="Check active Chrome Costco Same Day state")
    browser_parser.add_argument("--strict", action="store_true")
    browser_parser.add_argument("--target-url-substring", default="sameday.costco.com", help="Chrome tab URL substring to target")
    build_parser = subcommands.add_parser("browser-build-cart", help="Build a Costco Same Day cart in active Chrome")
    build_parser.add_argument("items", help="Comma-separated household grocery item names")
    build_parser.add_argument("--settle-seconds", type=float, default=4.0, help="Seconds to wait after each browser action")
    build_parser.add_argument("--target-url-substring", default="sameday.costco.com", help="Chrome tab URL substring to target")
    web_parser = subcommands.add_parser("serve-review", help="Run phone-friendly cart review web app")
    web_parser.add_argument("--host", default="127.0.0.1")
    web_parser.add_argument("--port", type=int, default=8765)
    link_parser = subcommands.add_parser("review-link", help="Print the remote phone review URL for the latest cart")
    link_parser.add_argument("--base-url", default=os.environ.get("GROCERY_AGENT_REVIEW_BASE_URL"))
    notify_parser = subcommands.add_parser("notify-review", help="Send the latest cart review link to Telegram")
    notify_parser.add_argument("--base-url", default=os.environ.get("GROCERY_AGENT_REVIEW_BASE_URL"))
    notify_parser.add_argument("--telegram-bot-token", default=os.environ.get("TELEGRAM_BOT_TOKEN"))
    notify_parser.add_argument("--telegram-chat-id", default=os.environ.get("TELEGRAM_CHAT_ID"))
    telegram_review_parser = subcommands.add_parser("telegram-review", help="Send the latest cart directly to Telegram with approve/reject buttons")
    telegram_review_parser.add_argument("--telegram-bot-token", default=os.environ.get("TELEGRAM_BOT_TOKEN"))
    telegram_review_parser.add_argument("--telegram-chat-id", default=os.environ.get("TELEGRAM_CHAT_ID"))
    telegram_bot_parser = subcommands.add_parser("telegram-bot", help="Run a Telegram polling bot for cart review")
    telegram_bot_parser.add_argument("--telegram-bot-token", default=os.environ.get("TELEGRAM_BOT_TOKEN"))
    telegram_bot_parser.add_argument("--allowed-chat-id", default=os.environ.get("TELEGRAM_CHAT_ID"))
    telegram_bot_parser.add_argument("--poll-seconds", type=float, default=2.0)
    telegram_costco_parser = subcommands.add_parser("telegram-costco-bot", help="Run a Telegram bot that builds and reviews a real Costco Same Day cart in Chrome")
    telegram_costco_parser.add_argument("--telegram-bot-token", default=os.environ.get("TELEGRAM_BOT_TOKEN"))
    telegram_costco_parser.add_argument("--allowed-chat-id", default=os.environ.get("TELEGRAM_CHAT_ID"))
    telegram_costco_parser.add_argument("--poll-seconds", type=float, default=2.0)
    telegram_costco_parser.add_argument("--settle-seconds", type=float, default=4.0)
    telegram_costco_parser.add_argument("--target-url-substring", default="sameday.costco.com")

    args = parser.parse_args()
    store = JsonStore(_data_path())
    agent = GroceryAgent(store=store, costco=MockCostcoClient())

    if args.command == "init-demo":
        profile = GroceryProfile()
        profile.preferences.preferred_brands = {"milk": ["Kirkland"], "eggs": ["Kirkland"], "baby": ["Huggies", "Kirkland"]}
        profile.preferences.always_buy = ["milk", "eggs", "bananas"]
        profile.preferences.never_buy = ["shellfish", "yellow onions"]
        profile.preferences.substitution_preferences = {"onions": ["red onions"]}
        profile.preferences.checkout_policy.delivery_address = "<DELIVERY_ADDRESS>"
        profile.preferences.checkout_policy.delivery_zip = "<ZIP_CODE>"
        profile.preferences.checkout_policy.preferred_tip = 0.0
        profile.preferences.product_rules = {
            "strawberries": ProductRule("strawberries", "strawberries fresh", "Kirkland Signature Organic Strawberries, 4 lbs"),
            "blueberries": ProductRule("blueberries", "blueberries", "Blueberries, 18 oz"),
            "raspberries": ProductRule("raspberries", "raspberries", "Raspberries, 12 oz"),
            "bananas": ProductRule("bananas", "bananas", "Bananas, 3 lbs"),
            "apples": ProductRule("apples", "apple", "Organic Fuji Apples, 4 lbs"),
            "watermelon": ProductRule("watermelon", "watermelon", "Seedless Watermelon"),
            "oranges": ProductRule("oranges", "naval oranges", "Naval Oranges, 8 lbs"),
            "onions": ProductRule("onions", "red onions", "Red Onions, 5 lbs", notes="Household prefers red onions; avoid yellow onions."),
            "tomatoes": ProductRule("tomatoes", "tomatoes", "Campari Tomatoes, 2 lbs"),
            "spinach": ProductRule("spinach", "spinach", "Organic Baby Spinach, 1 lb"),
            "carrots": ProductRule("carrots", "carrots", "Organic Carrots, 6 lbs"),
            "cherries": ProductRule("cherries", "cherries", "Sweet Red Cherries, 2 lbs"),
            "paneer": ProductRule("paneer", "paneer", "Paneer Cheese, 2 x 14 oz"),
            "olive oil": ProductRule("olive oil", "olive oil", "Kirkland Signature, Organic Extra Virgin Olive Oil, 2 L"),
            "scotch brite pads": ProductRule("scotch brite pads", "scotch brite pads", "Scotch-Brite Zero Scratch Sponge, 24-count"),
            "lamb chops": ProductRule("lamb chops", "lamb chops", "Kirkland Signature Lamb Loin Chops, Australian"),
            "chicken thighs": ProductRule("chicken thighs", "chicken thighs", "Kirkland Signature Fresh Boneless Skinless Chicken Thighs"),
        }
        profile.pantry = [
            PantryEstimate("milk", "milk", cadence_days=14, last_purchased=None, usual_quantity=1),
            PantryEstimate("eggs", "eggs", cadence_days=21, last_purchased=None, usual_quantity=1),
            PantryEstimate("paper towels", "household", cadence_days=45, last_purchased=None, usual_quantity=1),
        ]
        store.save_profile(profile)
        print(f"Demo profile saved to {_data_path()}")
    elif args.command == "cart":
        cart = agent.generate_cart(args.items.split(","))
        print(agent.review_summary(cart))
    elif args.command == "review":
        print(agent.review_summary())
    elif args.command == "approve":
        cart = agent.approve_cart(approver=args.approver)
        print(f"Approved cart {cart.id}.")
    elif args.command == "reject":
        cart = agent.reject_cart(reason=args.reason)
        print(f"Rejected cart {cart.id}.")
    elif args.command == "edit-qty":
        cart = agent.edit_quantity(None, args.sku, args.quantity)
        print(agent.review_summary(cart))
    elif args.command == "place-order":
        order = agent.place_order()
        print(f"Placed mocked Costco order {order.order_id} for ${order.total_cost:.2f}.")
    elif args.command == "proactive":
        scheduler = BiweeklySundayScheduler(anchor_sunday=date.fromisoformat(args.anchor_sunday))
        cart = scheduler.prepare_if_due(agent, date.fromisoformat(args.today))
        if cart is None:
            print("No proactive cart due today.")
        else:
            print(agent.review_summary(cart))
    elif args.command == "gemini-hosting":
        raw_events = json.loads(Path(args.events_file).read_text())
        events = [CalendarEvent.from_mapping(event) for event in raw_events]
        recommendation = agent.generate_gemini_hosting_cart(events, today=date.fromisoformat(args.today), horizon_days=args.horizon_days)
        if recommendation is None:
            print("No at-home hosting events detected in the selected window.")
        else:
            plan = recommendation.plan
            print(f"{plan.gemini_surface}: {plan.event.title} on {plan.event.start.isoformat()}")
            print(f"Occasion: {plan.occasion}; guests: about {plan.guest_count}")
            if plan.dietary_notes:
                print(f"Dietary notes: {', '.join(plan.dietary_notes)}")
            print("Menu:")
            for item in plan.menu:
                print(f"- {item}")
            print("")
            print(agent.review_summary(recommendation.cart))
    elif args.command == "remember-rule":
        profile = store.load_profile()
        remember_product_rule(
            profile,
            ProductRule(
                canonical_item=args.item,
                search_query=args.search_query,
                preferred_product_name=args.product_name,
                quantity=args.quantity,
                max_price=args.max_price,
            ),
        )
        store.save_profile(profile)
        print(f"Remembered {args.item} -> {args.product_name}")
    elif args.command == "set-policy":
        profile = store.load_profile()
        policy = profile.preferences.checkout_policy
        if args.address is not None:
            policy.delivery_address = args.address
        if args.zip is not None:
            policy.delivery_zip = args.zip
        if args.tip is not None:
            policy.preferred_tip = args.tip
        if args.max_total is not None:
            policy.max_total_without_reapproval = args.max_total
        store.save_profile(profile)
        print("Checkout policy saved.")
    elif args.command == "browser-preflight":
        try:
            profile = store.load_profile()
            report = CostcoSameDayBrowserAgent(AppleScriptChromeSession(target_url_substring=args.target_url_substring), profile).preflight()
        except BrowserAutomationError as exc:
            raise SystemExit(str(exc)) from exc
        print(f"OK: {report.ok}")
        print(f"URL: {report.url}")
        print(f"Signed in: {report.signed_in}")
        print(f"Delivery address: {report.delivery_address}")
        print(f"Cart count: {report.cart_count}")
        for issue in report.issues:
            print(f"Issue: {issue}")
        if args.strict and not report.ok:
            raise SystemExit(1)
    elif args.command == "browser-build-cart":
        try:
            profile = store.load_profile()
            browser_agent = CostcoSameDayBrowserAgent(
                AppleScriptChromeSession(settle_seconds=args.settle_seconds, target_url_substring=args.target_url_substring),
                profile,
            )
            result = browser_agent.build_cart([item.strip() for item in args.items.split(",") if item.strip()])
        except (BrowserAutomationError, SafetyGateError) as exc:
            raise SystemExit(str(exc)) from exc
        print("Added:")
        for item in result.added:
            print(f"- {item}")
        if result.missing_rules:
            print("Needs review:")
            for item in result.missing_rules:
                print(f"- {item}")
    elif args.command == "serve-review":
        from grocery_agent.web_app import run

        run(host=args.host, port=args.port)
    elif args.command == "review-link":
        cart = _latest_cart_or_exit(store)
        notification = ReviewLinkBuilder(_required(args.base_url, "GROCERY_AGENT_REVIEW_BASE_URL")).notification_for(cart)
        print(notification.review_url)
    elif args.command == "notify-review":
        cart = _latest_cart_or_exit(store)
        notification = ReviewLinkBuilder(_required(args.base_url, "GROCERY_AGENT_REVIEW_BASE_URL")).notification_for(cart)
        TelegramNotifier(
            bot_token=_required(args.telegram_bot_token, "TELEGRAM_BOT_TOKEN"),
            chat_id=_required(args.telegram_chat_id, "TELEGRAM_CHAT_ID"),
        ).send_review(notification)
        print(f"Sent Telegram review notification for cart {cart.id}.")
    elif args.command == "telegram-review":
        TelegramCartBot(
            TelegramApiClient(_required(args.telegram_bot_token, "TELEGRAM_BOT_TOKEN")),
            agent,
            allowed_chat_id=args.telegram_chat_id,
        ).send_latest_cart(_required(args.telegram_chat_id, "TELEGRAM_CHAT_ID"))
        print("Sent Telegram cart review.")
    elif args.command == "telegram-bot":
        print("Telegram grocery bot is polling. Send /cart to the bot from Telegram.")
        TelegramCartBot(
            TelegramApiClient(_required(args.telegram_bot_token, "TELEGRAM_BOT_TOKEN")),
            agent,
            allowed_chat_id=args.allowed_chat_id,
        ).run_polling(poll_seconds=args.poll_seconds)
    elif args.command == "telegram-costco-bot":
        profile = store.load_profile()
        browser_agent = CostcoSameDayBrowserAgent(
            AppleScriptChromeSession(settle_seconds=args.settle_seconds, target_url_substring=args.target_url_substring),
            profile,
        )
        print("Telegram live Costco bot is polling. Send /grocery item1, item2.")
        TelegramCostcoBot(
            TelegramApiClient(_required(args.telegram_bot_token, "TELEGRAM_BOT_TOKEN")),
            browser_agent,
            allowed_chat_id=args.allowed_chat_id,
        ).run_polling(poll_seconds=args.poll_seconds)


def _data_path() -> Path:
    return Path(os.environ.get("GROCERY_AGENT_DATA", ".grocery_agent/data.json"))


def _latest_cart_or_exit(store: JsonStore):
    cart = store.latest_cart()
    if cart is None:
        raise SystemExit("No cart found. Generate a cart before sending a review link.")
    return cart


def _required(value: str | None, name: str) -> str:
    if value:
        return value
    raise SystemExit(f"{name} is required.")


if __name__ == "__main__":
    main()
